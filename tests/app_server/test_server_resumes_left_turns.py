"""A client that opts in at ``initialize`` has the app server resume the turns
its owner left mid-flight, with no ``session/resume`` of its own.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import json
from pathlib import Path
import shutil
from typing import Any

import pytest

from agere.app_server import _left_turns
from agere.app_server._connection_protocol import InitializeParams
from agere.app_server._left_turns import (
    LeftKind,
    LeftTurnAction,
    list_on_own_channel,
    resume_on_own_channel,
)
from agere.app_server._process_services import ProcessServices
from agere.app_server._runtime import HarnessProcess, create_harness_server
from agere.app_server._scheduled_loop_registry import (
    LoopWakeResult,
    fire_loop_on_own_channel,
)
from agere.app_server.multiplex import ChannelOpen, serve_multiplexed
from agere.app_server.transport import JsonRpcTransport, memory_transport_pair
from agere.core.config.agere_schema import AgereConfigSchema
from agere.core.trusted_folders import trusted_folders_manager
from agere_local_harness.protocol import (
    RustCompletionResultToolCallPart,
    RustTextContentBlock,
)
from tests.app_server._session_api_harness import model_answer
from tests.app_server.test_interrupted_session_listing import (
    DESKTOP,
    _answer_at_once,
    _answer_then_hold,
    _left_mid_turn_by,
    _Multiplexed,
    _persist_sessions,
)
from tests.stubs.subagent_programs import spawn_only

_local_actions = pytest.importorskip("agere_local_harness.agere._local_actions")


class _Resuming(_Multiplexed):
    """A multiplexed app server whose channels resume their owner's left
    turns, as the production entry point builds them.
    """

    def __init__(
        self,
        process_services: ProcessServices,
        gate: asyncio.Event | None = None,
        *,
        stuck: bool = False,
    ) -> None:
        self.client, transport = memory_transport_pair()
        self.resuming = asyncio.Event()
        self.listing = asyncio.Event()
        self.servers: list[Any] = []
        self.answered_when_listing: bool | None = None

        async def factory(
            channel: JsonRpcTransport,
            _options: ChannelOpen | None,
            left_turn_session: str | None = None,
        ) -> Any:
            server = await create_harness_server(
                channel,
                transport_kind="stdio",
                process=HarnessProcess(services=process_services),
                open_sessions=process_services.open_sessions,
                left_turns=process_services.left_turns,
                scheduled_loops=process_services.scheduled_loops,
                open_left_turn_channel=open_channel,
                open_loop_channel=open_loop_channel,
                list_on_own_channel=list_left,
                left_turn_session=left_turn_session,
            )
            self.servers.append(server)
            return server

        async def create_own(channel: JsonRpcTransport, session_id: str) -> Any:
            return await factory(channel, None, session_id)

        async def serve_own(channel: JsonRpcTransport, session_id: str) -> None:
            server = await create_own(channel, session_id)
            await server.serve()

        async def serve_listing(channel: JsonRpcTransport) -> None:
            server = await factory(channel, None)
            await server.serve()

        async def list_left(params: InitializeParams, kind: LeftKind) -> list[str]:
            if self.answered_when_listing is None:
                self.answered_when_listing = self.servers[
                    0
                ]._server._first_listing_answered.is_set()
            self.listing.set()
            return await list_on_own_channel(serve_listing, params, kind)

        async def open_channel(
            params: InitializeParams, session_id: str, left_turn: LeftTurnAction
        ) -> None:
            self.resuming.set()
            while gate is not None and not gate.is_set():
                try:
                    await gate.wait()
                except asyncio.CancelledError:
                    # A stuck resume does not even end at its deadline.
                    if not stuck:
                        raise
            await resume_on_own_channel(serve_own, params, session_id, left_turn)

        async def open_loop_channel(
            params: InitializeParams,
            session_id: str,
            *,
            interrupt_left_turn: bool = False,
        ) -> LoopWakeResult:
            self.resuming.set()
            while gate is not None and not gate.is_set():
                try:
                    await gate.wait()
                except asyncio.CancelledError:
                    if not stuck:
                        raise
            return await fire_loop_on_own_channel(
                create_own, params, session_id, interrupt_left_turn=interrupt_left_turn
            )

        self._started = asyncio.Event()

        async def serve() -> None:
            # As the multiplexed entry point does, before any channel.
            await process_services.turns_in_flight_peers.start()
            self._started.set()
            await serve_multiplexed(transport, factory)

        self._serving = asyncio.create_task(serve())
        self._incoming = self.client.messages()
        self._request_id = 0

    async def started(self) -> None:
        await asyncio.wait_for(self._started.wait(), 10)


async def _open_resuming(
    server: _Multiplexed,
    channel: str,
    owner: dict[str, Any],
    credentials: str | None = None,
    client_tools: dict[str, Any] | None = None,
) -> None:
    capabilities: dict[str, Any] = {"resumeLeftTurns": True, **(client_tools or {})}
    if credentials is not None:
        capabilities["platformCredentials"] = {
            "version": 1,
            "kind": "oauth_access_token",
            "lifetime": credentials,
        }
    await server.rpc(
        channel,
        "initialize",
        {
            "clientInfo": {
                "name": "restart-test",
                "version": "1",
                "entrypoint": owner["entrypoint"],
            },
            "account": owner["account"],
            "capabilities": capabilities,
        },
    )
    await server.client.send({
        "channelId": channel,
        "message": {"jsonrpc": "2.0", "method": "initialized", "params": {}},
    })


async def _until_completed(server: _Multiplexed, channel: str, session_id: str) -> Any:
    for _ in range(500):
        read = await server.rpc(channel, "session/read", {"sessionId": session_id})
        turns = read["state"].get("turns") or []
        if turns and turns[-1]["status"] == "completed":
            return read
        await asyncio.sleep(0.02)
    raise AssertionError("the left turn was never carried on")


def _hold_in_startup_grace(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hold LeftTurns in startup grace: it waits for the channel's first
    listing to be answered, then for a stop, and lists nothing meanwhile.

    The grace only starts if that listing is answered within
    ``LISTING_GRACE_S``, which the autouse fixture zeroes, so this sets both.
    """
    monkeypatch.setattr(_left_turns, "STARTUP_GRACE_S", 60.0)
    monkeypatch.setattr(_left_turns, "LISTING_GRACE_S", 60.0)


async def _until_running_with_no_client(server: _Multiplexed, channel: str) -> Any:
    for _ in range(500):
        read = await server.rpc(channel, "session/leftTurns/read", {})
        if [turn["state"] for turn in read["turns"]] == ["running"]:
            return read
        await asyncio.sleep(0.02)
    raise AssertionError("the left turn never ran with no client")


_PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
    "1f15c4890000000d49444154789c6360000002000001e221bc330000000049454e44ae426082"
)


def _model_reads_images(monkeypatch: pytest.MonkeyPatch) -> None:
    # No image description: the image reaches the session as Desktop's
    # default model gets it.
    monkeypatch.setattr(
        AgereConfigSchema, "get_vision_fallback_model", lambda _self: None
    )


def _image_entry(session_id: str, image: Path) -> dict[str, Any]:
    return {
        "sessionId": session_id,
        "entries": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "look"},
                    {
                        "type": "image",
                        "uri": image.as_uri(),
                        "mediaType": "image/png",
                        "altText": image.name,
                    },
                ],
            }
        ],
    }


async def _left_mid_turn_in(
    project: Path,
    agent_config: dict[str, Any],
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> str:
    """A session Desktop opened in ``project`` with ``agent_config``, whose
    turn waits on its model call when its app server dies.
    """
    calls = _answer_then_hold(monkeypatch)
    calls[0].set()
    _persist_sessions(config_dir, tmp_path)
    first = _Multiplexed(process_services)
    await first.open("1", **DESKTOP)
    started = await first.rpc(
        "1", "session/start", {"agentConfig": {"cwd": str(project), **agent_config}}
    )
    session_id = started["state"]["session"]["id"]
    await first.turn("1", session_id, "work on it")
    await asyncio.wait_for(calls[1].wait(), timeout=10)
    shutil.copytree(tmp_path / "logs", tmp_path / "dead")
    await first.close()
    _persist_sessions(config_dir, tmp_path, "dead")
    # The dead process's session-scoped trust died with it.
    monkeypatch.setattr(trusted_folders_manager, "_session_trusted", [])
    return session_id


def _recording_model_calls(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    calls: list[Any] = []

    async def answer(
        action: Any, _messages: Any, _tools: Any, config: Any, **_: Any
    ) -> Any:
        calls.append(config)
        return await _answer_at_once(action)

    monkeypatch.setattr(_local_actions, "execute_completion", answer)
    return calls


def _project(tmp_path_factory: pytest.TempPathFactory) -> Path:
    project = tmp_path_factory.mktemp("project").resolve()
    (project / ".agere").mkdir()
    (project / ".agere" / "config.toml").write_text(
        '[[models]]\nname = "mistral-agere-cli-latest"\nprovider = "mistral"\n'
        'alias = "devstral-latest"\ntemperature = 0.37\n'
    )
    return project


class _Process:
    """One app-server process: its services, and a multiplexed server on them."""

    def __init__(self, services: ProcessServices) -> None:
        self.services = services
        self.server = _Resuming(services)

    async def close(self) -> None:
        from agere.app_server._left_turns import close_left_turns_first

        await self.server.close()
        await close_left_turns_first(
            self.services.left_turns, self.services.open_sessions
        )


def _counting_model_calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    sent: list[str] = []
    held = _local_actions.execute_completion

    async def counting(action: Any, *args: Any, **kwargs: Any) -> Any:
        sent.append(action.action_id)
        return await held(action, *args, **kwargs)

    monkeypatch.setattr(_local_actions, "execute_completion", counting)
    return sent


async def _until_read(
    processes: list[_Process], channel: str, expected: list[list[str]]
) -> list[Any]:
    reads: list[Any] = []
    for _ in range(150):
        reads = [
            await process.server.rpc(channel, "session/leftTurns/read", {})
            for process in processes
        ]
        if sorted([turn["state"] for turn in read["turns"]] for read in reads) == (
            sorted(expected)
        ):
            return reads
        await asyncio.sleep(0.02)
    raise AssertionError(f"the left turn never read as {expected}: {reads}")


async def _until_read_as(server: _Multiplexed, states: list[str]) -> None:
    read: Any = None
    for _ in range(150):
        read = await server.rpc("1", "session/leftTurns/read", {})
        if [turn["state"] for turn in read["turns"]] == states:
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"the left turn never read as {states}: {read}")


_DELEGATE = "Delegate to a reader"
_ASK = "What did the reader find?"


class _ParentAndHeldReader:
    """The model of a parent that spawns subagent ``reader`` and, if
    ``parent_waits``, waits for it in the same turn.

    The reader's model call holds until ``reader_release`` is set, so an app
    server that stops finds the reader mid-turn; the call sent again holds
    until ``reader_release_again`` is set. A parent request the test does not
    expect is recorded in ``unexpected``.
    """

    def __init__(self, *, parent_waits: bool) -> None:
        self.parent_waits = parent_waits
        self.reader_calls = 0
        self.reader_started = asyncio.Event()
        self.reader_asked_again = asyncio.Event()
        self.reader_answered_again = asyncio.Event()
        self.reader_release = asyncio.Event()
        self.reader_release_again = asyncio.Event()
        self.unexpected: list[str] = []

    async def __call__(
        self, action: Any, messages: Any, *_args: Any, **_kwargs: Any
    ) -> Any:
        if action.turn_id is not None and action.turn_id.startswith("child-"):
            self.reader_calls += 1
            again = self.reader_started.is_set()
            if again:
                self.reader_asked_again.set()
            self.reader_started.set()
            await (self.reader_release_again if again else self.reader_release).wait()
            if again:
                self.reader_answered_again.set()
            return model_answer(action, [RustTextContentBlock(text="reader findings")])
        last = messages[-1].model_dump(mode="json")
        said = json.dumps(last)
        if last.get("role") == "user" and _DELEGATE in said:
            spawn = spawn_only("reader", "Read the notes")
            return _call(action, "run_typescript", {"code": spawn})
        if last.get("name") == "run_typescript":
            if self.parent_waits:
                return _call(action, "wait", {"timeout_ms": 60_000})
            return model_answer(action, [RustTextContentBlock(text="done")])
        before = messages[-2].model_dump(mode="json")
        woken = before.get("name") == "wait" and "reader findings" in said
        asked = _ASK in said and "reader findings" in json.dumps([
            message.model_dump(mode="json") for message in messages
        ])
        if last.get("role") == "user" and (woken or asked):
            return model_answer(
                action, [RustTextContentBlock(text="used the reader findings")]
            )
        self.unexpected.append(said)
        return model_answer(action, [RustTextContentBlock(text="unexpected")])


def _call(action: Any, name: str, arguments: dict[str, Any]) -> Any:
    part = RustCompletionResultToolCallPart(
        id=f"{name}-{action.action_id}", name=name, arguments_json=json.dumps(arguments)
    )
    return model_answer(action, [part], finish_reason="tool_call")


async def _until(
    server: _Multiplexed,
    method: str,
    session_id: str,
    done: Callable[[Any], bool],
    what: str,
) -> Any:
    for _ in range(1500):
        read = await server.rpc("1", method, {"sessionId": session_id})
        if done(read):
            return read
        await asyncio.sleep(0.02)
    raise AssertionError(f"{what} never happened")


async def _until_resumed(server: _Multiplexed) -> None:
    for _ in range(1500):
        read = await server.rpc("1", "session/leftTurns/read", {})
        if "resuming" not in [turn["state"] for turn in read["turns"]]:
            return
        await asyncio.sleep(0.02)
    raise AssertionError("the server's resume never ended")


def _waiting(read: Any) -> bool:
    return any(
        str(entry.get("toolCallId")).startswith("wait-")
        and entry["state"]["status"] == "running"
        for entry in read["state"]["history"]
    )


def _answered(read: Any) -> bool:
    state = read["state"]
    final = [{"type": "text", "text": "used the reader findings"}]
    idle = state["session"]["status"]["type"] == "idle"
    return idle and state["history"][-1].get("content") == final


def _reader_settled(read: Any) -> bool:
    statuses = [agent["status"] for agent in read["subagents"]]
    return len(statuses) == 1 and statuses != ["running"]


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_a_worktree_session_reopened_never_gets_its_checkout_back(
    config_dir: Path,
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A session Desktop started in a worktree of a repository,
        then closed.
    *Do*: Reopen it naming the repository's folder and the folder that
        holds it, and run a turn.
    *Assert*: The turn runs in the worktree without either folder.
    """
    repo = _repository(tmp_path_factory)
    monkeypatch.setattr(_local_actions, "execute_completion", _answer_at_once)
    _persist_sessions(config_dir, tmp_path)
    server = _Multiplexed(process_services)
    await server.open("1", **DESKTOP)
    started = await server.rpc(
        "1",
        "session/start",
        {
            "agentConfig": {
                "cwd": str(repo),
                "worktree": {"kind": "create", "name": "wt", "branch": "agere/wt"},
            }
        },
    )
    session_id = started["state"]["session"]["id"]
    await server.turn("1", session_id, "work on it")
    await _until_completed(server, "1", session_id)
    await server.rpc("1", "session/stop", {"sessionId": session_id})
    calls = _recording_model_calls(monkeypatch)

    await server.open("2", **DESKTOP)
    await server.rpc(
        "2",
        "session/resume",
        {
            "sessionId": session_id,
            "agentConfig": {
                "cwd": str(repo),
                "workspaceRoots": [str(repo), str(repo.parent)],
            },
        },
    )
    await server.turn("2", session_id, "and on")
    await _until_completed(server, "2", session_id)
    await server.close()

    roots = calls[-1].workspace.roots
    assert calls[-1].workspace.cwd != repo
    assert repo not in roots
    assert repo.parent not in roots


def _saved_roots(session_dir: Path) -> list[str]:
    saved = json.loads((session_dir / "open_options.json").read_text())
    return saved["options"]["workspace_roots"]


def _stored_metadata(session_dir: Path) -> dict[str, Any]:
    from agere_local_harness.agere._storage import UnifiedSessionStore

    stored = UnifiedSessionStore(session_dir.parent.parent, session_dir.name).load()
    return stored.runtime_state.session_metadata.model_dump()


def _repository(tmp_path_factory: pytest.TempPathFactory) -> Path:
    from git import Repo

    repo_root = _project(tmp_path_factory)
    repo = Repo.init(repo_root, initial_branch="main")
    with repo.config_writer() as git_config:
        git_config.set_value("user", "name", "Tester")
        git_config.set_value("user", "email", "t@example.com")
        git_config.set_value("commit", "gpgsign", "false")
    repo.index.add([".agere/config.toml"])
    repo.index.commit("initial")
    return repo_root


@pytest.mark.asyncio
async def test_relocating_to_an_unseen_folder_drops_saved_trust_on_cwd_less_fork(
    config_dir: Path,
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: Desktop opens a trusted session in project A with an access
        root, relocates it to unseen project B, and stops it.
    *Do*: Desktop forks it naming nothing and runs a turn in the fork.
    *Assert*: The fork in project B does not receive project A's trust or
        access roots.
    """
    project_a = _project(tmp_path_factory)
    project_b = tmp_path_factory.mktemp("project-b").resolve()
    (project_b / ".agere").mkdir()
    (project_b / ".agere" / "config.toml").write_text(
        '[[models]]\nname = "mistral-agere-cli-latest"\nprovider = "mistral"\n'
        'alias = "devstral-latest"\ntemperature = 0.23\n'
    )
    shared = tmp_path_factory.mktemp("shared-docs").resolve()
    monkeypatch.setattr(_local_actions, "execute_completion", _answer_at_once)
    _persist_sessions(config_dir, tmp_path)
    server = _Multiplexed(process_services)
    await server.open("1", **DESKTOP)
    started = await server.rpc(
        "1",
        "session/start",
        {
            "agentConfig": {
                "cwd": str(project_a),
                "accessRoots": [str(shared)],
                "trustWorkspace": True,
            }
        },
    )
    source_id = started["state"]["session"]["id"]
    await server.turn("1", source_id, "start in A")
    await _until_completed(server, "1", source_id)
    await server.rpc(
        "1", "session/relocate", {"sessionId": source_id, "cwd": str(project_b)}
    )
    await server.rpc("1", "session/stop", {"sessionId": source_id})
    monkeypatch.setattr(trusted_folders_manager, "_session_trusted", [])

    recorded = _recording_model_calls(monkeypatch)
    await server.open("2", **DESKTOP)
    forked = await server.rpc("2", "session/fork", {"sourceSessionId": source_id})
    fork_id = forked["state"]["session"]["id"]
    await server.turn("2", fork_id, "work in B")
    await _until_completed(server, "2", fork_id)
    await server.close()

    assert recorded
    assert recorded[-1].temperature != 0.23
    assert shared not in recorded[-1].workspace.roots


@pytest.mark.asyncio
async def test_cursor_pagination_reuses_first_page_merge_when_left_turns_state_changes(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: Two stored sessions, one left mid-turn waiting in startup grace.
    *Do*: Fetch page 1 (limit=1), the first listing, while LeftTurns waits
        for it in grace, let LeftTurns settle via interrupt, then fetch page 2
        using page 1's cursor.
    *Assert*: Page 2 reuses page 1's merged listing without rebuilding and
        returns the remaining session.
    """
    _calls, first_id = await _left_mid_turn_by(
        DESKTOP, config_dir, tmp_path, monkeypatch, process_services
    )
    monkeypatch.setattr(_local_actions, "execute_completion", _answer_at_once)
    seeder = _Resuming(process_services)
    try:
        await seeder.open("9", **DESKTOP)
        second_started = await seeder.rpc(
            "9", "session/start", {"agentConfig": {"cwd": str(tmp_path)}}
        )
        second_id = second_started["state"]["session"]["id"]
        await seeder.rpc(
            "9",
            "turn/start",
            {"sessionId": second_id, "message": [{"type": "text", "text": "hi"}]},
        )
        await _until_completed(seeder, "9", second_id)
    finally:
        await seeder.close()

    await process_services.left_turns.close()
    _hold_in_startup_grace(monkeypatch)
    from agere.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendHostAdapter,
    )
    from tests.stubs.process_services import fake_process_services

    services = fake_process_services()
    server = _Resuming(services)
    builds = 0
    orig_build = UnifiedHarnessBackendHostAdapter._build_merged_listing

    async def counting_build(self: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal builds
        if not args[0].interrupted:
            builds += 1
        return await orig_build(self, *args, **kwargs)

    monkeypatch.setattr(
        UnifiedHarnessBackendHostAdapter, "_build_merged_listing", counting_build
    )
    try:
        await _open_resuming(server, "1", DESKTOP)
        builds = 0
        page1 = await server.rpc("1", "session/list", {"limit": 1})
        assert len(page1["items"]) == 1
        assert page1["nextCursor"] is not None
        assert builds == 1
        assert not server.listing.is_set()
        assert not server.resuming.is_set()

        await server.rpc("1", "session/leftTurns/interrupt", {})
        builds = 0
        page2 = await server.rpc(
            "1", "session/list", {"limit": 1, "cursor": page1["nextCursor"]}
        )
        assert builds == 0
        assert {page1["items"][0]["id"], page2["items"][0]["id"]} == {
            first_id,
            second_id,
        }
    finally:
        await server.close()
        await services.close()
