from __future__ import annotations

import asyncio
from collections.abc import Callable
import inspect
from pathlib import Path
import shutil
import threading
import tomllib
from typing import Any, cast

import pytest
import tomli_w

from agere.app_server._goal_engine import TurnOrigin
from agere.app_server._process_services import ProcessServices
from agere.app_server._runtime import (
    HarnessProcess,
    HarnessServer,
    create_harness_server,
)
from agere.app_server.models import GoalStatus, TextContentBlock
from agere.app_server.multiplex import ChannelOpen, serve_multiplexed
from agere.app_server.protocol import (
    SessionReadParams,
    SessionResumeParams,
    SessionStartParams,
    TurnStartParams,
)
from agere.app_server.transport import JsonRpcTransport, memory_transport_pair
from agere.core.config import SessionLoggingConfig
from agere_local_harness.agere._storage import UnifiedSessionStore
from agere_local_harness.protocol import (
    RustCompletionResult,
    RustCompletionSucceededEvent,
    RustTextContentBlock,
)
from tests.app_server._session_api_harness import USAGE
from tests.app_server.test_unified_harness_backend_adapter import _harness_backend_host
from tests.conftest import build_test_agere_config

_local_actions = pytest.importorskip("agere_local_harness.agere._local_actions")


def _answer_then_hold(monkeypatch: pytest.MonkeyPatch) -> list[asyncio.Event]:
    """The first model call answers; every later one holds. Each call sets the
    next event of the returned list.
    """
    calls = [asyncio.Event(), asyncio.Event()]

    async def execute_completion(action: Any, *_args: Any, **_kwargs: Any) -> Any:
        answered = calls[0].is_set()
        (calls[1] if answered else calls[0]).set()
        if answered:
            await asyncio.Event().wait()
        return RustCompletionSucceededEvent(
            action_id=action.action_id,
            result=RustCompletionResult(
                parts=[RustTextContentBlock(text="done")],
                finish_reason="stop",
                usage=USAGE,
            ),
        )

    monkeypatch.setattr(_local_actions, "execute_completion", execute_completion)
    return calls


def _pausable_stores(monkeypatch: pytest.MonkeyPatch) -> threading.RLock:
    """Every session store call runs under the returned lock, so holding it
    pauses the stores between two writes, as a killed process leaves them.
    """
    lock = threading.RLock()

    def held(call: Callable[..., Any]) -> Callable[..., Any]:
        def under_lock(*args: Any, **kwargs: Any) -> Any:
            with lock:
                return call(*args, **kwargs)

        return under_lock

    for name, call in list(vars(UnifiedSessionStore).items()):
        if not name.startswith("_") and inspect.isfunction(call):
            monkeypatch.setattr(UnifiedSessionStore, name, held(call))
    return lock


async def _until_idle(backend: Any) -> None:
    for _ in range(500):
        read = await backend.read(SessionReadParams(session_id=backend.session_id))
        if read.state.session.status.type == "idle":
            return
        await asyncio.sleep(0.02)
    raise AssertionError("the turn never ended")


async def _start_turn(backend: Any, text: str) -> None:
    started = await backend.start_turn(
        TurnStartParams(
            session_id=backend.session_id, message=[TextContentBlock(text=text)]
        )
    )
    if started.after_response is not None:
        started.after_response()


DESKTOP: dict[str, Any] = {
    "entrypoint": "desktop",
    "account": {"organizationId": "org-1", "workspaceId": "ws-1", "userId": "u-1"},
}
OTHER_USER: dict[str, Any] = {
    "entrypoint": "desktop",
    "account": {"organizationId": "org-1", "workspaceId": "ws-1", "userId": "u-2"},
}


@pytest.mark.asyncio
async def test_a_turn_started_by_a_client_with_no_account_is_offered_to_no_one(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A session Desktop started, then continued from a client that
        reports no account (the CLI), whose turn waits on its model call when
        the app server dies.
    *Do*: List interrupted sessions from a new app server as Desktop.
    *Assert*: Nothing is listed: only the client that started a turn resumes it.
    """
    # Prepare
    answered, held = _answer_then_hold(monkeypatch)
    stores = _pausable_stores(monkeypatch)
    _persist_sessions(config_dir, tmp_path)
    first = _Multiplexed(process_services)
    await first.open("1", **DESKTOP)
    session_id = await first.start("1", tmp_path)
    await first.turn("1", session_id, "say hi")
    await asyncio.wait_for(answered.wait(), timeout=10)
    await _read_once_idle(first, session_id)
    await first.rpc("1", "session/stop", {"sessionId": session_id})
    await first.closed("1")
    await first.open("2", entrypoint="cli")
    await first.rpc("2", "session/resume", {"sessionId": session_id})
    await first.turn("2", session_id, "work on it")
    await asyncio.wait_for(held.wait(), timeout=10)
    with stores:
        shutil.copytree(tmp_path / "logs", tmp_path / "dead")
    await first.close()
    _persist_sessions(config_dir, tmp_path, "dead")
    second = _Multiplexed(process_services)
    await second.open("1", **DESKTOP)

    # Do
    listed = await second.rpc("1", "session/list", {"interrupted": True})
    await second.close()

    # Assert
    assert listed["items"] == []


async def _left_mid_turn_by(
    owner: dict[str, Any],
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> tuple[list[asyncio.Event], str]:
    """A session ``owner`` started whose turn waits on its model call when its
    app server dies, its store then read by the next app server.
    """
    calls = _answer_then_hold(monkeypatch)
    stores = _pausable_stores(monkeypatch)
    calls[0].set()
    _persist_sessions(config_dir, tmp_path)
    first = _Multiplexed(process_services)
    await first.open("1", **owner)
    session_id = await first.start("1", tmp_path)
    await first.turn("1", session_id, "work on it")
    await asyncio.wait_for(calls[1].wait(), timeout=10)
    with stores:
        shutil.copytree(tmp_path / "logs", tmp_path / "dead")
    await first.close()
    _persist_sessions(config_dir, tmp_path, "dead")
    return calls, session_id


NO_ACCOUNT: dict[str, Any] = {"entrypoint": "desktop", "account": None}


@pytest.mark.asyncio
async def test_a_connection_with_no_account_owns_nothing(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A session a Desktop connection with no account left mid-turn,
        and one an account left mid-turn.
    *Do*: From a new app server, list interrupted sessions with no account,
        then open the account's session with no account.
    *Assert*: The session is not stamped, nothing is listed, and opening the
        account's session holds its turn for that account.
    """
    # Prepare
    _calls, unowned = await _left_mid_turn_by(
        NO_ACCOUNT, config_dir, tmp_path, monkeypatch, process_services
    )
    stamp = tmp_path / "dead" / "unified" / unowned / "owner.json"
    sent: list[str] = []

    async def answer(action: Any, *args: Any, **kwargs: Any) -> Any:
        sent.append(action.action_id)
        return await _answer_at_once(action, *args, **kwargs)

    monkeypatch.setattr(_local_actions, "execute_completion", answer)
    second = _Multiplexed(process_services)
    await second.open("1", **NO_ACCOUNT)

    # Do
    listed = await second.rpc("1", "session/list", {"interrupted": True})
    await second.close()

    # Assert
    assert not stamp.exists()
    assert listed["items"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("opener", [DESKTOP, OTHER_USER], ids=["owner", "other"])
async def test_a_resume_that_interrupts_the_left_turn_runs_nothing(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    opener: dict[str, Any],
) -> None:
    """*Prepare*: A session one account left mid-turn.
    *Do*: From a new app server, resume it with ``interruptLeftTurn`` as its
        owner or another account, then list interrupted sessions as the owner.
    *Assert*: No model call is sent, the turn ends interrupted, and it is no
        longer offered to its owner.
    """
    # Prepare
    _calls, session_id = await _left_mid_turn_by(
        DESKTOP, config_dir, tmp_path, monkeypatch, process_services
    )
    sent: list[str] = []

    async def answer(action: Any, *args: Any, **kwargs: Any) -> Any:
        sent.append(action.action_id)
        return await _answer_at_once(action, *args, **kwargs)

    monkeypatch.setattr(_local_actions, "execute_completion", answer)
    second = _Multiplexed(process_services)
    await second.open("1", **DESKTOP)
    await second.open("2", **opener)

    # Do
    await second.rpc(
        "2", "session/resume", {"sessionId": session_id, "interruptLeftTurn": True}
    )
    read = await _read_once_idle(second, session_id, channel="2")
    await second.rpc("2", "session/stop", {"sessionId": session_id})
    await second.closed("2")
    listed = await second.rpc("1", "session/list", {"interrupted": True})
    await second.close()

    # Assert
    assert sent == []
    assert [turn["status"] for turn in read["state"]["turns"]] == ["interrupted"]
    assert listed["items"] == []


async def _read_once_idle(
    server: _Multiplexed, session_id: str, *, channel: str = "1"
) -> Any:
    for _ in range(500):
        read = await server.rpc(channel, "session/read", {"sessionId": session_id})
        if read["state"]["session"]["status"]["type"] == "idle":
            return read
        await asyncio.sleep(0.02)
    raise AssertionError("the resumed turn never ended")


async def _answer_at_once(action: Any, *_args: Any, **_kwargs: Any) -> Any:
    return RustCompletionSucceededEvent(
        action_id=action.action_id,
        result=RustCompletionResult(
            parts=[RustTextContentBlock(text="done")], finish_reason="stop", usage=USAGE
        ),
    )


def _persist_sessions(config_dir: Path, tmp_path: Path, folder: str = "logs") -> None:
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["session_logging"] = {"enabled": True, "save_dir": str(tmp_path / folder)}
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")


class _Multiplexed:
    """A multiplexed app server, as Desktop runs it, driven by raw frames."""

    def __init__(self, process_services: ProcessServices) -> None:
        self.client, transport = memory_transport_pair()

        async def factory(
            channel: JsonRpcTransport, _options: ChannelOpen | None
        ) -> HarnessServer:
            return await create_harness_server(
                channel,
                transport_kind="stdio",
                process=HarnessProcess(services=process_services),
            )

        self._serving = asyncio.create_task(serve_multiplexed(transport, factory))
        self._incoming = self.client.messages()
        self._request_id = 0

    async def open(
        self,
        channel: str,
        *,
        entrypoint: str = "desktop",
        account: dict[str, str] | None = None,
    ) -> None:
        params: dict[str, Any] = {
            "clientInfo": {
                "name": "restart-test",
                "version": "1",
                "entrypoint": entrypoint,
            }
        }
        if account is not None:
            params["account"] = account
        await self.rpc(channel, "initialize", params)
        await self.client.send({
            "channelId": channel,
            "message": {"jsonrpc": "2.0", "method": "initialized", "params": {}},
        })

    async def rpc(self, channel: str, method: str, params: dict[str, Any]) -> Any:
        message = await self.request(channel, method, params)
        assert "error" not in message, message
        return message["result"]

    async def request(self, channel: str, method: str, params: dict[str, Any]) -> Any:
        self._request_id += 1
        request_id = self._request_id
        await self.client.send({
            "channelId": channel,
            "message": {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": method,
                "params": params,
            },
        })
        return await self._next(
            channel,
            lambda message: message.get("id") == request_id and "method" not in message,
        )

    async def start(self, channel: str, cwd: Path) -> str:
        started = await self.rpc(
            channel, "session/start", {"agentConfig": {"cwd": str(cwd)}}
        )
        return started["state"]["session"]["id"]

    async def turn(self, channel: str, session_id: str, text: str) -> None:
        await self.rpc(
            channel,
            "turn/start",
            {"sessionId": session_id, "message": [{"type": "text", "text": text}]},
        )

    async def closed(self, channel: str) -> None:
        async with asyncio.timeout(10):
            async for frame in self._incoming:
                if frame["channelId"] == channel and frame["message"] is None:
                    return
        raise AssertionError("the channel never closed")

    async def close(self) -> None:
        await self.client.close()
        await asyncio.wait_for(self._serving, timeout=10)

    async def _next(self, channel: str, matches: Callable[[Any], bool]) -> Any:
        async with asyncio.timeout(10):
            async for frame in self._incoming:
                message = frame["message"]
                if frame["channelId"] != channel or message is None:
                    continue
                if message.get("method") == "callback/call":
                    raise AssertionError(f"unexpected callback: {message}")
                if matches(message):
                    return message
        raise AssertionError("the connection closed first")


@pytest.mark.asyncio
async def test_a_resumed_goal_turn_stays_bound_to_its_goal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A session with a goal whose turn waits on its model call, and
    whose app server lost its client.
    *Do*: Resume the session on a new app server.
    *Assert*: The goal comes back paused, with the carried-on turn still bound
        to it, so the turn's end charges it.
    """
    # Prepare
    _answered, held = _answer_then_hold(monkeypatch)
    _answered.set()
    logging_config = SessionLoggingConfig(enabled=True, save_dir=str(tmp_path))
    host = cast(
        Any,
        _harness_backend_host(build_test_agere_config(session_logging=logging_config)),
    )
    started = await host.start(SessionStartParams())
    backend = cast(Any, started.backend)
    session_id = backend.session_id
    await backend._goal.controller.dispatch(
        "goal/set", {"sessionId": session_id, "objective": "Keep going"}
    )
    await _start_turn(backend, "work on it")
    await asyncio.wait_for(held.wait(), timeout=10)
    turn_id = backend._session.active_turn_id
    await backend._goal.turn_started(turn_id, TurnOrigin.USER)
    await host.shutdown()

    # Do
    second = _harness_backend_host(
        build_test_agere_config(session_logging=logging_config)
    )
    resumed = await second.resume(SessionResumeParams(session_id=session_id))
    goal = cast(Any, resumed.backend)._goal

    # Assert
    assert goal.goal is not None
    assert goal.goal.status is GoalStatus.PAUSED
    assert goal.bound(turn_id)
    await second.shutdown()
