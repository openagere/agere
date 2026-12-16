from __future__ import annotations

import asyncio
import os
from pathlib import Path
import stat
import subprocess
import threading
import tomllib
from typing import Any, cast
from unittest.mock import MagicMock
from uuid import UUID

from git import Actor, Repo
import pytest
import tomli_w

from agere.app_server._connection_protocol import ClientInfo
from agere.app_server._dispatch import RequestFailure
from agere.app_server._host import HostRequestHandler
from agere.app_server._local_projects import (
    CloudBacking,
    CloudOwner,
    LocalProject,
    LocalProjectError,
    LocalProjectNotFound,
    LocalProjectStore,
    stamped_project,
)
from agere.app_server._session_backend_port import SessionBackendHost
from agere.app_server._session_hosts import NO_SESSION_HOSTS
from agere.app_server._unified_harness_backend_adapter import _folder_stamps
from agere.app_server.models import PublicSession, PublicSessionProject
from agere.app_server.protocol import (
    SERVER_METHODS,
    LocalProjectCloudOwner,
    LocalProjectCloudView,
    LocalProjectView,
    ProjectMutationResponse,
    ProjectsListResponse,
    ProtocolErrorCode,
)
from agere.app_server.server import AppServer
from agere.app_server.transport import memory_transport_pair
from agere.core.config.harness_files import HarnessFilesManager
from agere.core.paths import WORKTREES_DIR
from agere.core.types import SessionProject
from tests.stubs.process_services import fake_process_services

_CLIENT = ClientInfo(name="test-client", version="0.0.0")


def _handler() -> HostRequestHandler:
    return HostRequestHandler(
        HarnessFilesManager(sources=("user",)),
        builtin_plugin_roots=[],
        worktrees=fake_process_services().worktrees,
        session_configs=fake_process_services().session_configs,
    )


def _store_file(config_dir: Path) -> Path:
    return config_dir / "local_projects.toml"


def _read_store(config_dir: Path) -> dict[str, Any]:
    with _store_file(config_dir).open("rb") as file:
        return tomllib.load(file)


def _write_store(config_dir: Path, data: dict[str, Any]) -> None:
    _store_file(config_dir).write_text(tomli_w.dumps(data), encoding="utf-8")


async def _list() -> list[LocalProjectView]:
    result = await _handler().dispatch("projects/list", {})
    return cast(ProjectsListResponse, result.response).projects


async def _mutate(method: str, params: dict[str, Any]) -> LocalProjectView:
    result = await _handler().dispatch(method, params)
    return cast(ProjectMutationResponse, result.response).project


async def _failure(method: str, params: dict[str, Any]) -> ProtocolErrorCode:
    with pytest.raises(RequestFailure) as caught:
        await _handler().dispatch(method, params)
    return caught.value.code


def _entry(project_id: str, root: Path, **extra: Any) -> dict[str, Any]:
    return {
        "id": project_id,
        "name": root.name,
        "root_paths": [str(root)],
        "created_at": 1,
        "updated_at": 1,
        **extra,
    }


def _links_file(config_dir: Path) -> Path:
    return config_dir / "projects.toml"


def _backed(cloud_id: str) -> LocalProjectCloudView:
    return LocalProjectCloudView(project_id=cloud_id, state="backed")


def test_project_methods_are_advertised() -> None:
    assert {
        "projects/create",
        "projects/link",
        "projects/list",
        "projects/remove",
        "projects/rename",
        "projects/retireCloud",
        "projects/setCloud",
        "projects/setRoots",
    }.issubset(SERVER_METHODS)


@pytest.mark.asyncio
async def test_list_without_a_store_file_is_empty_and_only_marks_the_import_done(
    config_dir: Path,
) -> None:
    assert await _list() == []
    assert _read_store(config_dir) == {
        "version": 1,
        "projects": [],
        "links_imported": True,
    }


@pytest.mark.asyncio
async def test_create_writes_the_project_and_lists_it(
    config_dir: Path, tmp_path: Path
) -> None:
    root = tmp_path / "textual"
    root.mkdir()

    created = await _mutate(
        "projects/create", {"rootPath": str(root), "name": "Textual"}
    )

    assert str(UUID(created.id)) == created.id
    assert created.name == "Textual"
    assert created.root_paths == [str(root.resolve())]
    assert created.cloud is None
    assert created.created_at == created.updated_at
    assert await _list() == [created]
    assert _read_store(config_dir) == {
        "version": 1,
        "projects": [
            {
                "id": created.id,
                "name": "Textual",
                "root_paths": [str(root.resolve())],
                "created_at": created.created_at,
                "updated_at": created.updated_at,
            }
        ],
        "links_imported": True,
    }


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
@pytest.mark.asyncio
async def test_store_file_is_owner_only(config_dir: Path, tmp_path: Path) -> None:
    await _mutate("projects/create", {"rootPath": str(tmp_path)})

    mode = stat.S_IMODE(_store_file(config_dir).stat().st_mode)
    assert mode == 0o600


@pytest.mark.asyncio
async def test_create_names_the_project_after_its_folder(tmp_path: Path) -> None:
    root = tmp_path / "widgets"
    root.mkdir()

    created = await _mutate("projects/create", {"rootPath": str(root)})

    assert created.name == "widgets"


@pytest.mark.asyncio
async def test_projects_report_whether_their_folder_has_commits(tmp_path: Path) -> None:
    plain, empty, committed = (tmp_path / name for name in ("plain", "empty", "repo"))
    plain.mkdir()
    Repo.init(empty).close()
    repo = Repo.init(committed)
    tester = Actor("Tester", "t@example.com")
    repo.index.commit("initial", author=tester, committer=tester)
    repo.close()

    for root in (plain, empty, committed):
        await _mutate("projects/create", {"rootPath": str(root)})

    assert [(p.name, p.has_commits) for p in await _list()] == [
        ("plain", False),
        ("empty", False),
        ("repo", True),
    ]


@pytest.mark.asyncio
async def test_listing_projects_again_starts_no_git_and_sees_a_first_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty, committed = tmp_path / "empty", tmp_path / "repo"
    Repo.init(empty).close()
    repo = Repo.init(committed)
    tester = Actor("Tester", "t@example.com")
    repo.index.commit("initial", author=tester, committer=tester)
    repo.close()
    for root in (empty, committed):
        await _mutate("projects/create", {"rootPath": str(root)})
    await _list()
    started: list[object] = []
    execute_child = subprocess.Popen._execute_child  # type: ignore[attr-defined]

    def counting(self: subprocess.Popen[bytes], args: object, *rest: Any) -> None:
        started.append(args)
        execute_child(self, args, *rest)

    monkeypatch.setattr(subprocess.Popen, "_execute_child", counting)

    assert [(p.name, p.has_commits) for p in await _list()] == [
        ("empty", False),
        ("repo", True),
    ]
    assert started == []

    repo = Repo(empty)
    repo.index.commit("initial", author=tester, committer=tester)
    repo.close()

    assert [(p.name, p.has_commits) for p in await _list()] == [
        ("empty", True),
        ("repo", True),
    ]


@pytest.mark.asyncio
@pytest.mark.skipif(not hasattr(os, "geteuid"), reason="POSIX owners")
async def test_a_repository_of_another_owner_is_listed_as_git_sees_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = Repo.init(tmp_path / "repo")
    tester = Actor("Tester", "t@example.com")
    repo.index.commit("initial", author=tester, committer=tester)
    repo.close()
    await _mutate("projects/create", {"rootPath": str(tmp_path / "repo")})
    asked: list[object] = []
    execute_child = subprocess.Popen._execute_child  # type: ignore[attr-defined]

    def counting(self: subprocess.Popen[bytes], args: object, *rest: Any) -> None:
        asked.append(args)
        execute_child(self, args, *rest)

    monkeypatch.setattr(subprocess.Popen, "_execute_child", counting)
    checkout = os.path.realpath(tmp_path / "repo")
    stat = Path.stat

    def checkout_of_another_owner(path: Path, **kwargs: Any) -> os.stat_result:
        info = stat(path, **kwargs)
        if os.path.realpath(path) != checkout:
            return info
        return os.stat_result((*info[:4], info.st_uid + 1, *info[5:]))

    # Only the checkout, not its .git, belongs to someone else.
    monkeypatch.setattr(Path, "stat", checkout_of_another_owner)

    [listed] = await _list()

    assert any("rev-parse" in cast(list[str], args) for args in asked)
    # This user is the owner after all, so git reads it.
    assert listed.has_commits


@pytest.mark.asyncio
async def test_list_answers_while_the_default_executor_is_busy(tmp_path: Path) -> None:
    await _mutate("projects/create", {"rootPath": str(tmp_path)})
    loop = asyncio.get_running_loop()
    release = threading.Event()
    # More than the default executor ever runs at once.
    busy = [loop.run_in_executor(None, release.wait) for _ in range(64)]
    try:
        async with asyncio.timeout(5):
            listed = await _list()
    finally:
        release.set()
        await asyncio.gather(*busy)

    assert [project.root_paths for project in listed] == [[str(tmp_path.resolve())]]


@pytest.mark.asyncio
async def test_a_folder_can_belong_to_several_projects(tmp_path: Path) -> None:
    first = await _mutate("projects/create", {"rootPath": str(tmp_path)})
    second = await _mutate("projects/create", {"rootPath": str(tmp_path)})

    assert first.id != second.id
    assert [project.id for project in await _list()] == [first.id, second.id]


@pytest.mark.asyncio
@pytest.mark.parametrize("root_path", ["relative/path", "/no/such/folder"])
async def test_create_rejects_a_path_that_is_not_an_absolute_folder(
    config_dir: Path, root_path: str
) -> None:
    code = await _failure("projects/create", {"rootPath": root_path})

    assert code is ProtocolErrorCode.INVALID_PARAMS
    assert await _list() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("name", [None, "Root"])
async def test_create_rejects_a_disk_root(
    config_dir: Path, tmp_path: Path, name: str | None
) -> None:
    params: dict[str, Any] = {"rootPath": tmp_path.anchor}
    if name is not None:
        params["name"] = name

    with pytest.raises(RequestFailure) as caught:
        await _handler().dispatch("projects/create", params)

    assert caught.value.code is ProtocolErrorCode.INVALID_PARAMS
    assert "disk root" in str(caught.value)
    assert await _list() == []


@pytest.mark.asyncio
async def test_create_rejects_a_blank_name(tmp_path: Path) -> None:
    code = await _failure("projects/create", {"rootPath": str(tmp_path), "name": " "})

    assert code is ProtocolErrorCode.INVALID_PARAMS


@pytest.mark.asyncio
async def test_rename_keeps_everything_else_including_unknown_fields(
    config_dir: Path, tmp_path: Path
) -> None:
    cloud = {"project_id": "cloud-1", "state": "backed"}
    _write_store(
        config_dir,
        {
            "version": 1,
            "projects": [
                _entry("lp_1", tmp_path, cloud=cloud, archived_at=5),
                _entry("lp_2", tmp_path),
            ],
        },
    )

    renamed = await _mutate("projects/rename", {"id": "lp_1", "name": " Renamed "})

    assert renamed.name == "Renamed"
    assert renamed.root_paths == [str(tmp_path)]
    assert renamed.created_at == 1
    assert renamed.updated_at > 1
    assert renamed.cloud is not None
    assert renamed.cloud.project_id == "cloud-1"
    assert renamed.cloud.state == "backed"
    stored = _read_store(config_dir)["projects"]
    assert stored[0] == {
        **_entry("lp_1", tmp_path, cloud=cloud, archived_at=5),
        "name": "Renamed",
        "updated_at": renamed.updated_at,
    }
    assert stored[1] == _entry("lp_2", tmp_path)


@pytest.mark.asyncio
async def test_remove_deletes_the_project_and_keeps_its_folder(
    config_dir: Path, tmp_path: Path
) -> None:
    keep = await _mutate("projects/create", {"rootPath": str(tmp_path)})
    gone = await _mutate("projects/create", {"rootPath": str(tmp_path)})

    await _handler().dispatch("projects/remove", {"id": gone.id})

    assert await _list() == [keep]
    assert tmp_path.is_dir()
    assert [entry["id"] for entry in _read_store(config_dir)["projects"]] == [keep.id]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "params"),
    [
        ("projects/rename", {"name": "x"}),
        ("projects/remove", {}),
        ("projects/setCloud", {"cloudProjectId": "cloud-1"}),
    ],
)
async def test_a_removed_project_is_not_found(
    tmp_path: Path, method: str, params: dict[str, Any]
) -> None:
    gone = await _mutate("projects/create", {"rootPath": str(tmp_path)})
    await _handler().dispatch("projects/remove", {"id": gone.id})

    assert (
        await _failure(method, {"id": gone.id, **params}) is ProtocolErrorCode.NOT_FOUND
    )


@pytest.mark.asyncio
async def test_set_roots_replaces_the_folders_and_the_first_becomes_the_working_folder(
    config_dir: Path, tmp_path: Path
) -> None:
    root = tmp_path.resolve()
    first, second = root / "first", root / "second"
    first.mkdir()
    second.mkdir()
    created = await _mutate("projects/create", {"rootPath": str(first)})

    updated = await _mutate(
        "projects/setRoots",
        {"id": created.id, "rootPaths": [str(second), str(first), str(second)]},
    )

    assert updated.root_paths == [str(second), str(first)]
    assert updated.updated_at >= created.updated_at
    assert await _list() == [updated]
    assert _read_store(config_dir)["projects"][0]["root_paths"] == [
        str(second),
        str(first),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("root_paths", [["relative/path"], ["/no/such/folder"]])
async def test_set_roots_rejects_anything_but_absolute_folders(
    config_dir: Path, tmp_path: Path, root_paths: list[str]
) -> None:
    created = await _mutate("projects/create", {"rootPath": str(tmp_path)})

    code = await _failure(
        "projects/setRoots", {"id": created.id, "rootPaths": root_paths}
    )

    assert code is ProtocolErrorCode.INVALID_PARAMS
    assert await _list() == [created]


@pytest.mark.asyncio
async def test_set_roots_of_a_removed_project_is_not_found(tmp_path: Path) -> None:
    gone = await _mutate("projects/create", {"rootPath": str(tmp_path)})
    await _handler().dispatch("projects/remove", {"id": gone.id})

    code = await _failure(
        "projects/setRoots", {"id": gone.id, "rootPaths": [str(tmp_path)]}
    )

    assert code is ProtocolErrorCode.NOT_FOUND


@pytest.mark.asyncio
async def test_set_roots_keeps_a_folder_that_went_missing(
    config_dir: Path, tmp_path: Path
) -> None:
    root = tmp_path.resolve()
    first, gone, added = root / "first", root / "gone", root / "added"
    for folder in (first, gone, added):
        folder.mkdir()
    created = await _mutate("projects/create", {"rootPath": str(first)})
    await _mutate(
        "projects/setRoots", {"id": created.id, "rootPaths": [str(first), str(gone)]}
    )
    gone.rmdir()

    updated = await _mutate(
        "projects/setRoots",
        {"id": created.id, "rootPaths": [str(first), str(gone), str(added)]},
    )

    assert updated.root_paths == [str(first), str(gone), str(added)]


@pytest.mark.asyncio
async def test_set_roots_refuses_a_missing_folder_as_primary(
    config_dir: Path, tmp_path: Path
) -> None:
    root = tmp_path.resolve()
    first, gone = root / "first", root / "gone"
    first.mkdir()
    gone.mkdir()
    created = await _mutate("projects/create", {"rootPath": str(first)})
    await _mutate(
        "projects/setRoots", {"id": created.id, "rootPaths": [str(first), str(gone)]}
    )
    gone.rmdir()

    code = await _failure(
        "projects/setRoots", {"id": created.id, "rootPaths": [str(gone), str(first)]}
    )

    assert code is ProtocolErrorCode.INVALID_PARAMS
    assert [project.root_paths for project in await _list()] == [
        [str(first), str(gone)]
    ]


@pytest.mark.asyncio
async def test_link_refuses_another_projects_other_folder(
    config_dir: Path, tmp_path: Path
) -> None:
    root = tmp_path.resolve()
    app, shared = root / "app", root / "shared"
    app.mkdir()
    shared.mkdir()
    created = await _mutate("projects/create", {"rootPath": str(app)})
    await _mutate(
        "projects/setRoots", {"id": created.id, "rootPaths": [str(app), str(shared)]}
    )

    code = await _failure(
        "projects/link",
        {"rootPath": str(shared), "cloudProjectId": "cloud-D", "name": "D"},
    )

    assert code is ProtocolErrorCode.CONFLICT
    [project] = await _list()
    assert project.root_paths == [str(app), str(shared)]


def test_a_removed_projects_sessions_join_the_project_on_their_folder(
    config_dir: Path, tmp_path: Path
) -> None:
    root = tmp_path.resolve()
    store = LocalProjectStore(_store_file(config_dir))
    removed = store.create(name="Removed", root_path=root)
    store.remove(removed.id)
    live = store.create(name="Live", root_path=root)
    stamped = PublicSession.model_construct(
        id="stamped",
        cwd=str(root),
        project=PublicSessionProject(kind="local", id=removed.id),
    )

    stamps = _folder_stamps(store.list_projects(), store.project_ids(), [stamped])

    assert stamps == {"stamped": SessionProject(kind="local", id=live.id)}


@pytest.mark.asyncio
async def test_set_cloud_backs_the_project(tmp_path: Path) -> None:
    created = await _mutate("projects/create", {"rootPath": str(tmp_path)})

    backed = await _mutate(
        "projects/setCloud", {"id": created.id, "cloudProjectId": "cloud-1"}
    )

    assert backed.id == created.id
    assert backed.cloud == _backed("cloud-1")
    assert [(project.id, project.cloud) for project in await _list()] == [
        (created.id, _backed("cloud-1"))
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "params"),
    [
        ("projects/rename", {"id": "lp_missing", "name": "x"}),
        ("projects/remove", {"id": "lp_missing"}),
        ("projects/setCloud", {"id": "lp_missing", "cloudProjectId": "cloud-1"}),
    ],
)
async def test_unknown_project_is_not_found(
    method: str, params: dict[str, Any]
) -> None:
    assert await _failure(method, params) is ProtocolErrorCode.NOT_FOUND


@pytest.mark.asyncio
async def test_invalid_entries_are_hidden_but_kept(
    config_dir: Path, tmp_path: Path
) -> None:
    broken = {"id": "lp_broken", "name": "no roots"}
    _write_store(config_dir, {"version": 1, "projects": [broken]})

    assert await _list() == []
    created = await _mutate("projects/create", {"rootPath": str(tmp_path)})

    assert [project.id for project in await _list()] == [created.id]
    assert _read_store(config_dir)["projects"][0] == broken
    assert await _failure("projects/remove", {"id": "lp_broken"}) is (
        ProtocolErrorCode.NOT_FOUND
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("content", [b"not = [valid toml", b'x = "\xff"\n'])
async def test_an_unreadable_store_is_reported_and_never_overwritten(
    config_dir: Path, tmp_path: Path, content: bytes
) -> None:
    _store_file(config_dir).write_bytes(content)

    assert await _failure("projects/list", {}) is ProtocolErrorCode.INTERNAL_ERROR
    assert (
        await _failure("projects/create", {"rootPath": str(tmp_path)})
        is ProtocolErrorCode.INTERNAL_ERROR
    )
    assert _store_file(config_dir).read_bytes() == content


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "data",
    [
        {"version": 2, "projects": []},
        {"version": 1, "projects": {"lp_1": {"name": "table"}}},
        {"version": 1, "projects": ["lp_ref"]},
    ],
)
async def test_an_unsupported_store_is_never_overwritten(
    config_dir: Path, tmp_path: Path, data: dict[str, Any]
) -> None:
    _write_store(config_dir, data)
    before = _store_file(config_dir).read_text(encoding="utf-8")

    assert (
        await _failure("projects/create", {"rootPath": str(tmp_path)})
        is ProtocolErrorCode.INTERNAL_ERROR
    )
    assert _store_file(config_dir).read_text(encoding="utf-8") == before


@pytest.mark.asyncio
async def test_the_server_routes_project_calls_while_a_session_is_attached(
    tmp_path: Path,
) -> None:
    _, server_transport = memory_transport_pair()
    server = AppServer(
        server_transport,
        session_backend_host_factory=lambda _: cast(SessionBackendHost, object()),
        host_handler=_handler(),
        session_hosts=NO_SESSION_HOSTS,
    )
    server._client_info = _CLIENT
    server._root = cast(Any, MagicMock(session_id="attached-session"))

    created = await server._dispatch_request(
        "projects/create", {"rootPath": str(tmp_path)}
    )
    listed = await server._dispatch_request("projects/list", {})

    project = cast(ProjectMutationResponse, created.response).project
    assert cast(ProjectsListResponse, listed.response).projects == [project]


def test_unlink_cloud_drops_the_backing_of_the_projects_holding_the_folder(
    config_dir: Path, tmp_path: Path
) -> None:
    root = tmp_path.resolve()
    context = _entry(
        "lp_context", root / "app", cloud={"project_id": "cloud-2", "state": "backed"}
    )
    context["root_paths"].append(str(root))
    other_cloud = {"project_id": "cloud-3", "state": "backed"}
    _write_store(
        config_dir,
        {
            "version": 1,
            "projects": [
                _entry(
                    "lp_1",
                    root,
                    cloud={"project_id": "cloud-1", "state": "backed"},
                    future="kept",
                ),
                context,
                _entry("lp_other", root / "other", cloud=other_cloud),
            ],
        },
    )
    store = LocalProjectStore(_store_file(config_dir))

    store.unlink_cloud(root)

    assert [(p.id, p.root_paths, p.cloud) for p in store.list_projects()] == [
        ("lp_1", (root,), None),
        ("lp_context", (root / "app", root), None),
        (
            "lp_other",
            (root / "other",),
            CloudBacking(project_id="cloud-3", state="backed"),
        ),
    ]
    stored = _read_store(config_dir)["projects"][0]
    assert (stored["future"], stored["updated_at"] > 1) == ("kept", True)


def test_a_store_backing_a_cloud_project_twice_is_merged_into_its_first_project(
    config_dir: Path, tmp_path: Path
) -> None:
    root = tmp_path.resolve()
    backed = {"project_id": "cloud-1", "state": "backed"}
    second = _entry("lp_second", root / "b", cloud=backed)
    second["root_paths"].append(str(root / "a"))
    _write_store(
        config_dir,
        {
            "version": 1,
            "projects": [
                _entry("lp_first", root / "a", cloud=backed),
                _entry("lp_local", root / "c"),
                second,
            ],
        },
    )

    listed = LocalProjectStore(_store_file(config_dir)).list_projects()

    assert [(p.id, p.root_paths) for p in listed] == [
        ("lp_first", (root / "a", root / "b")),
        ("lp_local", (root / "c",)),
    ]
    # Saved by the one-time import.
    assert [entry["id"] for entry in _read_store(config_dir)["projects"]] == [
        "lp_first",
        "lp_local",
    ]


def test_a_worktree_session_of_a_merged_project_follows_it(
    config_dir: Path, tmp_path: Path
) -> None:
    root = tmp_path.resolve()
    backed = {"project_id": "cloud-1", "state": "backed"}
    _write_store(
        config_dir,
        {
            "version": 1,
            "projects": [
                _entry("lp_first", root / "a", cloud=backed),
                _entry("lp_second", root / "b", cloud=backed),
            ],
        },
    )
    store = LocalProjectStore(_store_file(config_dir))
    # A worktree matches no project folder: only its stamp names its project.
    session = PublicSession.model_construct(
        id="session-1",
        cwd=str(WORKTREES_DIR.path / "b-feature"),
        project=PublicSessionProject(kind="local", id="lp_second"),
    )

    stamps = _folder_stamps(store.list_projects(), store.project_ids(), [session])

    assert stamps == {"session-1": SessionProject(kind="local", id="lp_first")}


def test_set_cloud_replaces_the_backing(config_dir: Path, tmp_path: Path) -> None:
    cloud = {"project_id": "cloud-1", "state": "retired", "retired_at": 5}
    _write_store(
        config_dir, {"version": 1, "projects": [_entry("lp_1", tmp_path, cloud=cloud)]}
    )
    store = LocalProjectStore(_store_file(config_dir))

    project = store.set_cloud(
        "lp_1", CloudBacking(project_id="cloud-2", state="requested")
    )

    assert project.cloud == CloudBacking(project_id="cloud-2", state="requested")
    assert project.updated_at > 1
    assert _read_store(config_dir)["projects"][0]["cloud"] == {
        "project_id": "cloud-2",
        "state": "requested",
    }


def test_set_cloud_never_backs_a_cloud_project_twice(
    config_dir: Path, tmp_path: Path
) -> None:
    backed = {"project_id": "cloud-1", "state": "backed"}
    _write_store(
        config_dir,
        {
            "version": 1,
            "projects": [
                _entry("lp_1", tmp_path / "a", cloud=backed),
                _entry("lp_2", tmp_path / "b"),
            ],
            "links_imported": True,
        },
    )
    before = _store_file(config_dir).read_bytes()
    store = LocalProjectStore(_store_file(config_dir))

    with pytest.raises(LocalProjectError):
        store.set_cloud("lp_2", CloudBacking(project_id="cloud-1", state="backed"))
    assert _store_file(config_dir).read_bytes() == before


_OWNER = CloudOwner(organization_id="org-a", workspace_id="ws-a", user_id="user-a")
_OTHER_OWNER = CloudOwner(
    organization_id="org-b", workspace_id="ws-b", user_id="user-a"
)
_STORED_OWNER = {
    "organization_id": "org-a",
    "workspace_id": "ws-a",
    "user_id": "user-a",
}


@pytest.mark.asyncio
async def test_set_cloud_keeps_the_account_that_made_the_backing(
    config_dir: Path, tmp_path: Path
) -> None:
    created = await _mutate("projects/create", {"rootPath": str(tmp_path)})
    owner = {"organizationId": "org-a", "workspaceId": "ws-a", "userId": "user-a"}

    backed = await _mutate(
        "projects/setCloud",
        {"id": created.id, "cloudProjectId": "cloud-1", "owner": owner},
    )

    expected = LocalProjectCloudView(
        project_id="cloud-1",
        state="backed",
        owner=LocalProjectCloudOwner(
            organization_id="org-a", workspace_id="ws-a", user_id="user-a"
        ),
    )
    assert backed.cloud == expected
    assert [project.cloud for project in await _list()] == [expected]
    assert _read_store(config_dir)["projects"][0]["cloud"] == {
        "project_id": "cloud-1",
        "state": "backed",
        "owner": _STORED_OWNER,
    }


def test_set_cloud_gives_a_backing_made_before_owners_its_account(
    config_dir: Path, tmp_path: Path
) -> None:
    backed = {"project_id": "cloud-1", "state": "backed"}
    _write_store(
        config_dir, {"version": 1, "projects": [_entry("lp_1", tmp_path, cloud=backed)]}
    )
    store = LocalProjectStore(_store_file(config_dir))

    project = store.set_cloud(
        "lp_1", CloudBacking(project_id="cloud-1", state="backed", owner=_OWNER)
    )

    assert project.cloud == CloudBacking(
        project_id="cloud-1", state="backed", owner=_OWNER
    )


def test_set_cloud_without_an_account_keeps_the_backings_account(
    config_dir: Path, tmp_path: Path
) -> None:
    backed = {"project_id": "cloud-1", "state": "backed", "owner": _STORED_OWNER}
    _write_store(
        config_dir, {"version": 1, "projects": [_entry("lp_1", tmp_path, cloud=backed)]}
    )
    store = LocalProjectStore(_store_file(config_dir))

    project = store.set_cloud(
        "lp_1", CloudBacking(project_id="cloud-1", state="backed")
    )

    assert project.cloud == CloudBacking(
        project_id="cloud-1", state="backed", owner=_OWNER
    )


@pytest.mark.parametrize(
    "cloud",
    [
        CloudBacking(project_id="cloud-2", state="backed", owner=_OWNER),
        CloudBacking(project_id="cloud-1", state="backed", owner=_OTHER_OWNER),
    ],
    ids=["another cloud project", "another account"],
)
def test_set_cloud_never_takes_a_backed_project_from_its_cloud_project(
    config_dir: Path, tmp_path: Path, cloud: CloudBacking
) -> None:
    backed = {"project_id": "cloud-1", "state": "backed", "owner": _STORED_OWNER}
    _write_store(
        config_dir,
        {
            "version": 1,
            "projects": [_entry("lp_1", tmp_path, cloud=backed)],
            "links_imported": True,
        },
    )
    before = _store_file(config_dir).read_bytes()
    store = LocalProjectStore(_store_file(config_dir))

    with pytest.raises(LocalProjectError):
        store.set_cloud("lp_1", cloud)
    assert _store_file(config_dir).read_bytes() == before


@pytest.mark.asyncio
async def test_retire_cloud_keeps_the_backings_account(
    config_dir: Path, tmp_path: Path
) -> None:
    backed = {"project_id": "cloud-gone", "state": "backed", "owner": _STORED_OWNER}
    _write_store(
        config_dir, {"version": 1, "projects": [_entry("lp_1", tmp_path, cloud=backed)]}
    )

    await _handler().dispatch("projects/retireCloud", {"cloudProjectId": "cloud-gone"})

    [project] = LocalProjectStore(_store_file(config_dir)).list_projects()
    assert project.cloud == CloudBacking(
        project_id="cloud-gone", state="retired", owner=_OWNER
    )


def test_set_cloud_on_an_unknown_project_is_not_found(config_dir: Path) -> None:
    store = LocalProjectStore(_store_file(config_dir))

    with pytest.raises(LocalProjectNotFound):
        store.set_cloud("lp_missing", CloudBacking(project_id="c", state="backed"))
    assert store.list_projects() == []


def _link_params(root: Path, cloud_id: str = "cloud-1") -> dict[str, Any]:
    return {"rootPath": str(root), "cloudProjectId": cloud_id, "name": "Team project"}


@pytest.mark.asyncio
async def test_link_keeps_the_account_that_links_the_folder(
    config_dir: Path, tmp_path: Path
) -> None:
    root = tmp_path / "widgets"
    root.mkdir()
    owner = {"organizationId": "org-a", "workspaceId": "ws-a", "userId": "user-a"}

    linked = await _mutate("projects/link", {**_link_params(root), "owner": owner})

    assert linked.cloud == LocalProjectCloudView(
        project_id="cloud-1",
        state="backed",
        owner=LocalProjectCloudOwner(
            organization_id="org-a", workspace_id="ws-a", user_id="user-a"
        ),
    )
    assert _read_store(config_dir)["projects"][0]["cloud"]["owner"] == _STORED_OWNER


@pytest.mark.asyncio
async def test_link_creates_a_backed_project_for_a_new_folder(
    config_dir: Path, tmp_path: Path
) -> None:
    root = tmp_path / "widgets"
    root.mkdir()

    linked = await _mutate("projects/link", _link_params(root))

    assert str(UUID(linked.id)) == linked.id
    assert (linked.name, linked.root_paths, linked.cloud) == (
        "Team project",
        [str(root.resolve())],
        _backed("cloud-1"),
    )
    assert _read_store(config_dir)["projects"] == [
        {
            "id": linked.id,
            "name": "Team project",
            "root_paths": [str(root.resolve())],
            "created_at": linked.created_at,
            "updated_at": linked.updated_at,
            "cloud": {"project_id": "cloud-1", "state": "backed"},
        }
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cloud",
    [
        pytest.param(None, id="local-only"),
        pytest.param({"project_id": "cloud-old", "state": "retired"}, id="retired"),
    ],
)
async def test_link_backs_the_unbacked_project_on_the_folder(
    config_dir: Path, tmp_path: Path, cloud: dict[str, str] | None
) -> None:
    root = tmp_path.resolve()
    extra: dict[str, Any] = {"future": "kept"} if cloud is None else {"cloud": cloud}
    _write_store(
        config_dir,
        {
            "version": 1,
            "projects": [
                _entry(
                    "lp_secondary",
                    root / "primary",
                    root_paths=[str(root / "primary"), str(root)],
                ),
                _entry("lp_mine", root, **extra),
            ],
        },
    )

    linked = await _mutate("projects/link", _link_params(root))

    assert (linked.id, linked.name, linked.cloud) == (
        "lp_mine",
        "Team project",
        _backed("cloud-1"),
    )
    assert linked.updated_at > 1
    stored = _read_store(config_dir)["projects"]
    assert [(entry["id"], entry.get("cloud")) for entry in stored] == [
        ("lp_secondary", None),
        ("lp_mine", {"project_id": "cloud-1", "state": "backed"}),
    ]
    if cloud is None:
        assert stored[1]["future"] == "kept"


@pytest.mark.asyncio
async def test_link_keeps_a_folder_already_backed_by_the_cloud_project(
    config_dir: Path, tmp_path: Path
) -> None:
    root = tmp_path.resolve()
    cloud = {"project_id": "cloud-1", "state": "backed"}
    _write_store(
        config_dir,
        {
            "version": 1,
            "links_imported": True,
            "projects": [_entry("lp_1", root, cloud=cloud)],
        },
    )
    before = _store_file(config_dir).read_bytes()

    linked = await _mutate("projects/link", _link_params(root))

    assert (linked.id, linked.name, linked.cloud) == (
        "lp_1",
        root.name,
        _backed("cloud-1"),
    )
    assert _store_file(config_dir).read_bytes() == before


@pytest.mark.asyncio
async def test_link_refuses_a_folder_another_cloud_project_backs(
    config_dir: Path, tmp_path: Path
) -> None:
    root = tmp_path.resolve()
    cloud = {"project_id": "cloud-other", "state": "backed"}
    _write_store(
        config_dir,
        {
            "version": 1,
            "links_imported": True,
            "projects": [_entry("lp_1", root, cloud=cloud)],
        },
    )
    before = _store_file(config_dir).read_bytes()

    code = await _failure("projects/link", _link_params(root))

    assert code is ProtocolErrorCode.CONFLICT
    assert _store_file(config_dir).read_bytes() == before


@pytest.mark.asyncio
async def test_link_adds_a_second_folder_to_the_cloud_projects_local_project(
    config_dir: Path, tmp_path: Path
) -> None:
    first = tmp_path.resolve() / "first"
    second = tmp_path.resolve() / "second"
    first.mkdir()
    second.mkdir()
    _write_store(config_dir, {"version": 1, "projects": [_entry("lp_2", second)]})
    existing = await _mutate("projects/link", _link_params(first))
    await _mutate("projects/rename", {"id": existing.id, "name": "Renamed"})

    linked = await _mutate("projects/link", _link_params(second))

    assert (linked.id, linked.name, linked.root_paths, linked.cloud) == (
        existing.id,
        "Renamed",
        [str(first), str(second)],
        _backed("cloud-1"),
    )
    # The folder's own project merges in, so its sessions follow.
    [stored] = _read_store(config_dir)["projects"]
    assert stored["merged_ids"] == ["lp_2"]


@pytest.mark.asyncio
async def test_link_rejects_a_path_that_is_not_a_folder(config_dir: Path) -> None:
    code = await _failure("projects/link", _link_params(Path("/no/such/folder")))

    assert code is ProtocolErrorCode.INVALID_PARAMS
    assert await _list() == []


@pytest.mark.asyncio
async def test_retire_cloud_retires_the_backing_by_the_gone_cloud_project(
    config_dir: Path, tmp_path: Path
) -> None:
    gone = {"project_id": "cloud-gone", "state": "backed"}
    other = {"project_id": "cloud-other", "state": "backed"}
    first = _entry("lp_1", tmp_path / "a", cloud=gone, archived_at=5)
    first["root_paths"].append(str(tmp_path / "b"))
    _write_store(
        config_dir,
        {
            "version": 1,
            "projects": [
                first,
                _entry("lp_3", tmp_path / "c", cloud=other),
                _entry("lp_4", tmp_path / "d"),
            ],
        },
    )

    await _handler().dispatch("projects/retireCloud", {"cloudProjectId": "cloud-gone"})

    retired = CloudBacking(project_id="cloud-gone", state="retired")
    projects = LocalProjectStore(_store_file(config_dir)).list_projects()
    # The context folder stays with the project.
    assert [(p.id, p.root_paths, p.cloud) for p in projects] == [
        ("lp_1", (tmp_path / "a", tmp_path / "b"), retired),
        (
            "lp_3",
            (tmp_path / "c",),
            CloudBacking(project_id="cloud-other", state="backed"),
        ),
        ("lp_4", (tmp_path / "d",), None),
    ]
    stored = _read_store(config_dir)["projects"][0]
    assert stored["archived_at"] == 5
    assert stored["updated_at"] > 1


@pytest.mark.asyncio
async def test_retiring_a_cloud_project_nothing_backs_writes_nothing(
    config_dir: Path, tmp_path: Path
) -> None:
    retired = {"project_id": "cloud-gone", "state": "retired"}
    _write_store(
        config_dir,
        {
            "version": 1,
            "links_imported": True,
            "projects": [_entry("lp_1", tmp_path, cloud=retired)],
        },
    )
    before = _store_file(config_dir).read_bytes()

    await _handler().dispatch("projects/retireCloud", {"cloudProjectId": "cloud-gone"})

    assert _store_file(config_dir).read_bytes() == before


def test_stamped_project_resolves_stamps_like_the_runner(tmp_path: Path) -> None:
    def project(project_id: str, cloud: CloudBacking | None) -> LocalProject:
        return LocalProject(
            id=project_id,
            name=project_id,
            root_paths=(tmp_path,),
            created_at=1,
            updated_at=1,
            cloud=cloud,
        )

    backed = project("lp_backed", CloudBacking(project_id="cloud-1", state="backed"))
    requested = project(
        "lp_requested", CloudBacking(project_id="cloud-2", state="requested")
    )
    projects = [backed, requested]

    assert stamped_project(projects, "local", "lp_backed") == backed
    assert stamped_project(projects, "local", "lp_requested") == requested
    # A local stamp holds a store id, never a cloud one.
    assert stamped_project(projects, "local", "cloud-1") is None
    assert stamped_project(projects, "cloud", "cloud-1") == backed
    # Not backed yet, the project does not claim its cloud project's sessions.
    assert stamped_project(projects, "cloud", "cloud-2") is None
