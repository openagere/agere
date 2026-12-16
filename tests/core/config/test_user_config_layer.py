from __future__ import annotations

import asyncio
import os
from pathlib import Path
import tomllib
from uuid import uuid4

import pytest

from agere.core.config.agere_schema import AgereConfigSchema
from agere.core.config.fingerprint import create_file_fingerprint
from agere.core.config.layer import (
    ConfigStorageError,
    LayerImplementationError,
    LayerNotLoadedError,
)
from agere.core.config.layers import _base
from agere.core.config.layers.default import DefaultConfigLayer
from agere.core.config.layers.user import UserConfigLayer
from agere.core.config.orchestrator import ConfigOrchestrator
from agere.core.config.patch import (
    AddOperationPatch,
    ConfigPatch,
    RemoveOperationPatch,
    ReplaceOperationPatch,
)
from agere.core.config.types import (
    MISSING_BACKING_STORE_DATA_FINGERPRINT,
    ConcurrencyConflictError,
    ConfigChangeEvent,
    ConflictStrategy,
)


def random_config_file_name() -> str:
    return f"config-{uuid4().hex}.toml"


@pytest.mark.asyncio
async def test_reads_toml_file(tmp_working_directory: Path) -> None:
    path = tmp_working_directory / random_config_file_name()
    path.write_text('active_model = "mistral-large"\ncount = 42\n')

    layer = UserConfigLayer(path=path)
    data = await layer.load()
    assert data.model_extra == {"active_model": "mistral-large", "count": 42}
    fingerprint = layer.fingerprint
    assert isinstance(fingerprint, str)
    assert fingerprint


# PowerShell 5.1 saves UTF-8 with a BOM (`Set-Content -Encoding UTF8`) and
# UTF-16 (`Out-File`, `>`); tomllib alone fails at line 1, column 1.
@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16", "utf-32"])
@pytest.mark.asyncio
async def test_reads_a_file_saved_with_a_byte_order_mark(
    tmp_working_directory: Path, encoding: str
) -> None:
    path = tmp_working_directory / random_config_file_name()
    path.write_bytes('active_model = "mistral-large"\r\n'.encode(encoding))

    data = await UserConfigLayer(path=path).load()

    assert data.model_extra == {"active_model": "mistral-large"}


@pytest.mark.asyncio
async def test_saving_a_file_read_from_utf_16_writes_it_as_utf_8(
    tmp_working_directory: Path,
) -> None:
    path = tmp_working_directory / random_config_file_name()
    path.write_bytes('active_model = "old"\r\n'.encode("utf-16"))
    layer = UserConfigLayer(path=path)
    await layer.load()
    fingerprint = layer.fingerprint
    assert isinstance(fingerprint, str)

    await layer.apply(
        ConfigPatch(
            ReplaceOperationPatch(path="/active_model", value="new"),
            fingerprint=fingerprint,
        )
    )

    assert tomllib.loads(path.read_bytes().decode("utf-8")) == {"active_model": "new"}


@pytest.mark.asyncio
async def test_a_file_that_is_not_utf_8_still_fails_to_load(
    tmp_working_directory: Path,
) -> None:
    path = tmp_working_directory / random_config_file_name()
    path.write_bytes('active_model = "\u00e9t\u00e9"\n'.encode("cp1252"))

    with pytest.raises(LayerImplementationError) as excinfo:
        await UserConfigLayer(path=path).load()

    assert isinstance(excinfo.value.__cause__, UnicodeDecodeError)


@pytest.mark.asyncio
async def test_always_trusted(tmp_working_directory: Path) -> None:
    path = tmp_working_directory / random_config_file_name()
    path.write_text('key = "value"\n')

    layer = UserConfigLayer(path=path)
    assert layer.is_trusted is None
    data = await layer.load()
    assert layer.is_trusted is True
    assert data.model_extra == {"key": "value"}


@pytest.mark.asyncio
async def test_missing_file_returns_empty(tmp_working_directory: Path) -> None:
    path = tmp_working_directory / random_config_file_name()
    layer = UserConfigLayer(path=path)
    data = await layer.load()
    assert data.model_extra == {}
    assert layer.fingerprint == MISSING_BACKING_STORE_DATA_FINGERPRINT


@pytest.mark.asyncio
async def test_apply_creates_file_when_it_does_not_exist(
    tmp_working_directory: Path,
) -> None:
    path = tmp_working_directory / random_config_file_name()
    layer = UserConfigLayer(path=path)

    await layer.load()
    assert layer.fingerprint == MISSING_BACKING_STORE_DATA_FINGERPRINT

    await layer.apply(
        ConfigPatch(
            AddOperationPatch(path="/active_model", value="mistral-large"),
            fingerprint=MISSING_BACKING_STORE_DATA_FINGERPRINT,
        )
    )

    with path.open("rb") as file:
        assert tomllib.load(file) == {"active_model": "mistral-large"}
        assert layer.fingerprint == create_file_fingerprint(file)


@pytest.mark.asyncio
async def test_apply_writes_through_symlinked_config(
    tmp_working_directory: Path,
) -> None:
    target = tmp_working_directory / "dotfiles" / random_config_file_name()
    target.parent.mkdir()
    target.write_text('active_model = "old"\n')
    link = tmp_working_directory / random_config_file_name()
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("this host cannot create symlinks")
    layer = UserConfigLayer(path=link)
    await layer.load()
    fingerprint = layer.fingerprint
    assert isinstance(fingerprint, str)

    await layer.apply(
        ConfigPatch(
            ReplaceOperationPatch(path="/active_model", value="new"),
            fingerprint=fingerprint,
        )
    )

    assert link.is_symlink()
    with target.open("rb") as file:
        assert tomllib.load(file) == {"active_model": "new"}
        assert layer.fingerprint == create_file_fingerprint(file)


@pytest.mark.asyncio
async def test_apply_sets_field_and_refreshes_cache(
    tmp_working_directory: Path,
) -> None:
    path = tmp_working_directory / random_config_file_name()
    path.write_text("""\
active_model = "old"

[tools]
disabled_tools = ["bash", "python"]
deprecated_setting = true
""")
    layer = UserConfigLayer(path=path)

    await layer.load()
    fingerprint = layer.fingerprint
    assert isinstance(fingerprint, str)

    await layer.apply(
        ConfigPatch(
            ReplaceOperationPatch(path="/active_model", value="new"),
            AddOperationPatch(path="/tools/enabled_tools", value=["read"]),
            AddOperationPatch(path="/tools/disabled_tools/-", value="node"),
            RemoveOperationPatch(path="/tools/disabled_tools/0"),
            RemoveOperationPatch(path="/tools/deprecated_setting"),
            fingerprint=fingerprint,
        )
    )

    expected_data = {
        "active_model": "new",
        "tools": {"disabled_tools": ["python", "node"], "enabled_tools": ["read"]},
    }
    with path.open("rb") as file:
        assert tomllib.load(file) == expected_data

    cached_data = layer._state.data
    assert cached_data is not None
    assert cached_data.model_extra == expected_data
    assert layer.fingerprint != fingerprint


_HAND_ADDED_MODEL = """\
[[models]]
name = "mistral-small-2603"
provider = "mistral"
alias = "mistral-small-4"
"""


@pytest.mark.asyncio
@pytest.mark.parametrize("position", ["end", "top"])
async def test_a_model_added_by_hand_beside_saved_thinking_levels_is_its_own_entry(
    tmp_working_directory: Path, position: str
) -> None:
    path = tmp_working_directory / random_config_file_name()
    path.write_text('active_model = "glm-5-3"\n')
    layer = UserConfigLayer(path=path)
    for alias, thinking in [("glm-5-3", "high"), ("mistral-medium-3.5", "off")]:
        await layer.load(force=True)
        assert layer.fingerprint is not None
        await layer.apply(
            ConfigPatch(
                AddOperationPatch(path=f"/models/{alias}/thinking", value=thinking),
                fingerprint=layer.fingerprint,
            )
        )
    written = path.read_text()
    if position == "end":
        path.write_text(f"{written}\n{_HAND_ADDED_MODEL}")
    else:
        first_line, rest = written.split("\n", 1)
        path.write_text(f"{first_line}\n\n{_HAND_ADDED_MODEL}{rest}")

    data = await layer.load(force=True)

    assert data.model_extra is not None
    assert data.model_extra["models"] == {
        "glm-5-3": {"alias": "glm-5-3", "thinking": "high"},
        "mistral-medium-3.5": {"alias": "mistral-medium-3.5", "thinking": "off"},
        "mistral-small-4": {
            "alias": "mistral-small-4",
            "name": "mistral-small-2603",
            "provider": "mistral",
        },
    }


@pytest.mark.asyncio
async def test_a_model_added_by_hand_after_the_last_saved_one_is_removed_loads(
    tmp_working_directory: Path,
) -> None:
    path = tmp_working_directory / random_config_file_name()
    path.write_text('[[models]]\nthinking = "high"\nalias = "glm-5-3"\n')
    layer = UserConfigLayer(path=path)
    await layer.load()
    assert layer.fingerprint is not None
    await layer.apply(
        ConfigPatch(
            RemoveOperationPatch(path="/models/glm-5-3"), fingerprint=layer.fingerprint
        )
    )
    path.write_text(f"{path.read_text()}\n{_HAND_ADDED_MODEL}")

    data = await layer.load(force=True)

    assert data.model_extra is not None
    assert list(data.model_extra["models"]) == ["mistral-small-4"]


@pytest.mark.asyncio
async def test_apply_raises_config_storage_error_when_write_fails(
    tmp_working_directory: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A read-only config.toml (e.g. symlinked read-only from the Nix store)
    # makes the atomic write raise OSError. It must surface as a typed
    # ConfigStorageError, not an uncaught traceback. chmod is unreliable under
    # root, so raise the OSError from the write path directly.
    path = tmp_working_directory / random_config_file_name()
    path.write_text('active_model = "old"\n')
    layer = UserConfigLayer(path=path)
    await layer.load()
    fingerprint = layer.fingerprint
    assert isinstance(fingerprint, str)

    def deny_write(*_args: object, **_kwargs: object) -> None:
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(_base.tempfile, "NamedTemporaryFile", deny_write)

    with pytest.raises(ConfigStorageError) as excinfo:
        await layer.apply(
            ConfigPatch(
                ReplaceOperationPatch(path="/active_model", value="new"),
                fingerprint=fingerprint,
            )
        )

    assert excinfo.value.path == path
    assert excinfo.value.operation == "write"
    assert isinstance(excinfo.value.__cause__, PermissionError)


@pytest.mark.asyncio
async def test_load_raises_config_storage_error_when_read_fails(
    tmp_working_directory: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_working_directory / random_config_file_name()
    path.write_text('active_model = "old"\n')
    layer = UserConfigLayer(path=path)

    original_open = Path.open

    def deny_open(self: Path, *args: object, **kwargs: object):  # type: ignore[no-untyped-def]
        if self == path:
            raise PermissionError(13, "Permission denied", str(path))
        return original_open(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "open", deny_open)

    with pytest.raises(ConfigStorageError) as excinfo:
        await layer.load()

    assert excinfo.value.path == path
    assert excinfo.value.operation == "read"
    assert isinstance(excinfo.value.__cause__, PermissionError)


@pytest.mark.asyncio
async def test_apply_cache_fingerprint_matches_written_file(
    tmp_working_directory: Path,
) -> None:
    path = tmp_working_directory / random_config_file_name()
    path.write_text("")
    layer = UserConfigLayer(path=path)

    await layer.load()
    fingerprint = layer.fingerprint
    assert isinstance(fingerprint, str)

    await layer.apply(
        ConfigPatch(
            AddOperationPatch(path="/active_model", value="mistral-large"),
            fingerprint=fingerprint,
        )
    )

    with path.open("rb") as file:
        assert layer.fingerprint == create_file_fingerprint(file)


@pytest.mark.asyncio
async def test_apply_uses_unique_temp_file(tmp_working_directory: Path) -> None:
    path = tmp_working_directory / random_config_file_name()
    fixed_tmp_path = tmp_working_directory / f".{path.name}.tmp"
    path.write_text("")
    fixed_tmp_path.write_text("stale")
    layer = UserConfigLayer(path=path)

    await layer.load()
    fingerprint = layer.fingerprint
    assert isinstance(fingerprint, str)

    await layer.apply(
        ConfigPatch(
            AddOperationPatch(path="/active_model", value="mistral-large"),
            fingerprint=fingerprint,
        )
    )

    assert fixed_tmp_path.read_text() == "stale"
    assert list(tmp_working_directory.glob(f".{path.name}.*.tmp")) == []
    with path.open("rb") as file:
        assert tomllib.load(file) == {"active_model": "mistral-large"}


def test_atomic_replace_preserves_replacement_fingerprint(
    tmp_working_directory: Path,
) -> None:
    path = tmp_working_directory / random_config_file_name()
    replacement = tmp_working_directory / f".{path.name}.tmp"
    path.write_text("key = 1")
    replacement.write_text("key = 2")

    with replacement.open("rb") as file:
        replacement_fingerprint = create_file_fingerprint(file)

    os.replace(replacement, path)

    with path.open("rb") as file:
        assert create_file_fingerprint(file) == replacement_fingerprint


@pytest.mark.asyncio
async def test_apply_raises_when_layer_is_not_loaded(
    tmp_working_directory: Path,
) -> None:
    path = tmp_working_directory / random_config_file_name()
    layer = UserConfigLayer(path=path)

    with pytest.raises(LayerNotLoadedError, match="loaded before applying patches"):
        await layer.apply(
            ConfigPatch(
                AddOperationPatch(path="/active_model", value="mistral-large"),
                fingerprint=MISSING_BACKING_STORE_DATA_FINGERPRINT,
            )
        )


@pytest.mark.asyncio
async def test_apply_raises_when_cache_is_invalidated(
    tmp_working_directory: Path,
) -> None:
    path = tmp_working_directory / random_config_file_name()
    path.write_text('active_model = "old"\n')
    layer = UserConfigLayer(path=path)

    await layer.load()
    fingerprint = layer.fingerprint
    assert isinstance(fingerprint, str)
    await layer.invalidate_cache()

    with pytest.raises(LayerNotLoadedError, match="loaded before applying patches"):
        await layer.apply(
            ConfigPatch(
                ReplaceOperationPatch(path="/active_model", value="new"),
                fingerprint=fingerprint,
            )
        )


@pytest.mark.asyncio
async def test_apply_creates_parent_directory_when_it_does_not_exist(
    tmp_working_directory: Path,
) -> None:
    path = tmp_working_directory / "nested" / random_config_file_name()
    layer = UserConfigLayer(path=path)

    await layer.load()

    await layer.apply(
        ConfigPatch(
            AddOperationPatch(path="/active_model", value="mistral-large"),
            fingerprint=MISSING_BACKING_STORE_DATA_FINGERPRINT,
        )
    )

    with path.open("rb") as file:
        assert tomllib.load(file) == {"active_model": "mistral-large"}


@pytest.mark.asyncio
async def test_commit_sets_missing_nested_field(tmp_working_directory: Path) -> None:
    path = tmp_working_directory / random_config_file_name()
    path.write_text("[models]\n")
    layer = UserConfigLayer(path=path)

    await layer.load()
    fingerprint = layer.fingerprint
    assert isinstance(fingerprint, str)

    await layer.apply(
        ConfigPatch(
            AddOperationPatch(path="/models/active_model", value="mistral-large"),
            fingerprint=fingerprint,
        )
    )

    with path.open("rb") as file:
        assert tomllib.load(file) == {"models": {"active_model": "mistral-large"}}


@pytest.mark.asyncio
async def test_apply_cancel_rejects_a_file_changed_since_it_was_read(
    tmp_working_directory: Path,
) -> None:
    path = tmp_working_directory / random_config_file_name()
    path.write_text('active_model = "old"\n')
    layer = UserConfigLayer(path=path)

    await layer.load()
    fingerprint = layer.fingerprint
    assert isinstance(fingerprint, str)
    path.write_text('active_model = "external"\n')

    with pytest.raises(ConcurrencyConflictError):
        await layer.apply(
            ConfigPatch(
                ReplaceOperationPatch(path="/active_model", value="new"),
                fingerprint=fingerprint,
            )
        )

    with path.open("rb") as file:
        assert tomllib.load(file) == {"active_model": "external"}


@pytest.mark.asyncio
async def test_apply_replace_keeps_external_changes_to_other_keys(
    tmp_working_directory: Path,
) -> None:
    path = tmp_working_directory / random_config_file_name()
    path.write_text('active_model = "old"\n')
    layer = UserConfigLayer(path=path)

    await layer.load()
    fingerprint = layer.fingerprint
    assert isinstance(fingerprint, str)
    path.write_text('active_model = "external"\nenable_mcp = false\n')

    await layer.apply(
        ConfigPatch(
            ReplaceOperationPatch(path="/active_model", value="new"),
            fingerprint=fingerprint,
        ),
        on_conflict=ConflictStrategy.REPLACE,
    )

    with path.open("rb") as file:
        assert tomllib.load(file) == {"active_model": "new", "enable_mcp": False}
    data = await layer.load()
    assert data.model_extra == {"active_model": "new", "enable_mcp": False}


async def _session_orchestrator(path: Path) -> ConfigOrchestrator[AgereConfigSchema]:
    layer = UserConfigLayer(path=path)
    return await ConfigOrchestrator.create(
        schema=AgereConfigSchema,
        layers=[DefaultConfigLayer(schema=AgereConfigSchema), layer],
        default_layer_resolver=lambda: layer,
    )


@pytest.mark.asyncio
async def test_set_field_keeps_what_another_session_saved_meanwhile(
    tmp_working_directory: Path,
) -> None:
    path = tmp_working_directory / random_config_file_name()
    first = await _session_orchestrator(path)
    second = await _session_orchestrator(path)

    assert await first.set_field("/enable_mcp", False) == []
    assert await second.set_field("/auto_worktree", True) == []

    with path.open("rb") as file:
        assert tomllib.load(file) == {"enable_mcp": False, "auto_worktree": True}
    assert second.config.enable_mcp is False


@pytest.mark.asyncio
async def test_auto_worktree_round_trips_through_the_user_layer(
    tmp_working_directory: Path,
) -> None:
    """The default is False (edit the checkout in place); a set persists in
    the TOML and reads back the same on a fresh orchestrator.
    """
    path = tmp_working_directory / random_config_file_name()
    orchestrator = await _session_orchestrator(path)
    assert orchestrator.config.auto_worktree is False

    assert await orchestrator.set_field("/auto_worktree", True) == []
    assert orchestrator.config.auto_worktree is True
    with path.open("rb") as file:
        assert tomllib.load(file) == {"auto_worktree": True}

    reloaded = await _session_orchestrator(path)
    assert reloaded.config.auto_worktree is True
    assert await reloaded.set_field("/auto_worktree", False) == []
    with path.open("rb") as file:
        assert tomllib.load(file) == {"auto_worktree": False}
    assert (await _session_orchestrator(path)).config.auto_worktree is False


@pytest.mark.asyncio
async def test_mutate_field_builds_on_what_another_session_saved_meanwhile(
    tmp_working_directory: Path,
) -> None:
    path = tmp_working_directory / random_config_file_name()
    first = await _session_orchestrator(path)
    second = await _session_orchestrator(path)

    path_in_config = "/tools/edit/allowlist"
    first_write = await first.mutate_field(
        path_in_config, lambda c: [*c, "a"], default=[]
    )
    second_write = await second.mutate_field(
        path_in_config, lambda c: [*c, "b"], default=[]
    )

    assert first_write.failures == second_write.failures == []
    assert second_write.previous == ["a"]
    with path.open("rb") as file:
        assert tomllib.load(file)["tools"]["edit"]["allowlist"] == ["a", "b"]


@pytest.mark.asyncio
async def test_mutate_field_leaves_the_file_untouched_when_nothing_changes(
    tmp_working_directory: Path,
) -> None:
    path = tmp_working_directory / random_config_file_name()
    original = '# my comment\n[tools.edit]\nallowlist = ["a"]\n'
    path.write_text(original)
    inode = path.stat().st_ino
    orchestrator = await _session_orchestrator(path)

    mutation = await orchestrator.mutate_field(
        "/tools/edit/allowlist", lambda current: current, default=[]
    )

    assert mutation.failures == []
    assert path.read_text() == original
    assert path.stat().st_ino == inode


@pytest.mark.asyncio
async def test_mutate_field_adopts_a_value_another_session_already_saved(
    tmp_working_directory: Path,
) -> None:
    path = tmp_working_directory / random_config_file_name()
    first = await _session_orchestrator(path)
    second = await _session_orchestrator(path)
    events: list[ConfigChangeEvent] = []
    second.subscribe(events.append)
    previewed: list[list[str]] = []

    async def preflight(candidate: AgereConfigSchema) -> None:
        previewed.append(candidate.disabled_skills)

    await first.mutate_field("/disabled_skills", lambda c: [*c, "review"], default=[])
    inode = path.stat().st_ino
    mutation = await second.mutate_field(
        "/disabled_skills",
        lambda c: c if "review" in c else [*c, "review"],
        default=[],
        preflight=preflight,
    )

    assert mutation.failures == []
    assert path.stat().st_ino == inode
    assert previewed == [["review"]]
    assert second.config.disabled_skills == ["review"]
    assert [event.changed_keys for event in events] == [frozenset({"disabled_skills"})]


@pytest.mark.asyncio
async def test_apply_patch_across_layers_keeps_what_another_session_saved(
    tmp_working_directory: Path,
) -> None:
    first_path = tmp_working_directory / random_config_file_name()
    second_path = tmp_working_directory / random_config_file_name()
    first = UserConfigLayer(path=first_path, name="first")
    second = UserConfigLayer(path=second_path, name="second")
    orchestrator = await ConfigOrchestrator.create(
        schema=AgereConfigSchema,
        layers=[DefaultConfigLayer(schema=AgereConfigSchema), first, second],
        default_layer_resolver=lambda: second,
    )
    first_path.write_text("enable_mcp = false\n")

    failures = await orchestrator.apply_patch(
        [
            AddOperationPatch(
                path="/auto_worktree", value=True, target_layer_name="first"
            ),
            AddOperationPatch(
                path="/vim_keybindings", value=True, target_layer_name="second"
            ),
        ],
        reason="write both layers",
    )

    assert failures == []
    with first_path.open("rb") as file:
        assert tomllib.load(file) == {"enable_mcp": False, "auto_worktree": True}


@pytest.mark.asyncio
async def test_config_writes_keep_their_lock_out_of_the_config_directory(
    tmp_working_directory: Path,
) -> None:
    path = tmp_working_directory / ".agere" / "config.toml"
    orchestrator = await _session_orchestrator(path)

    assert await orchestrator.set_field("/enable_mcp", False) == []

    assert sorted(entry.name for entry in path.parent.iterdir()) == ["config.toml"]


@pytest.mark.asyncio
async def test_simultaneous_sessions_all_save_their_writes(
    tmp_working_directory: Path,
) -> None:
    path = tmp_working_directory / random_config_file_name()
    sessions = [await _session_orchestrator(path) for _ in range(32)]

    results = await asyncio.gather(
        *(
            session.set_field(f"/tools/tool{i}/permission", "always")
            if i % 2
            else session.mutate_field(
                "/tools/edit/allowlist", lambda c, i=i: [*c, str(i)], default=[]
            )
            for i, session in enumerate(sessions)
        )
    )

    assert [
        result if isinstance(result, list) else result.failures for result in results
    ] == [[]] * len(sessions)
    with path.open("rb") as file:
        tools = tomllib.load(file)["tools"]
    assert sorted(tools.pop("edit")["allowlist"]) == sorted(
        str(i) for i in range(0, len(sessions), 2)
    )
    assert tools == {
        f"tool{i}": {"permission": "always"} for i in range(1, len(sessions), 2)
    }


@pytest.mark.asyncio
async def test_upsert_field_returns_the_error_when_the_file_turned_invalid(
    tmp_working_directory: Path,
) -> None:
    path = tmp_working_directory / random_config_file_name()
    orchestrator = await _session_orchestrator(path)
    path.write_text("enable_mcp = tru\n")

    failures = await orchestrator.upsert_field(
        "/providers", key_field="name", value={"name": "acme"}
    )

    assert [type(f) for f in failures] == [LayerImplementationError]
    assert path.read_text() == "enable_mcp = tru\n"


@pytest.mark.asyncio
async def test_nested_toml_structure(tmp_working_directory: Path) -> None:
    path = tmp_working_directory / random_config_file_name()
    path.write_text("""\
[models]
active_model = "test"

[[models.items]]
alias = "a"
provider = "p"
""")
    layer = UserConfigLayer(path=path)
    data = await layer.load()
    assert data.model_extra == {
        "models": {"active_model": "test", "items": [{"alias": "a", "provider": "p"}]}
    }


@pytest.mark.asyncio
async def test_invalid_toml_raises(tmp_working_directory: Path) -> None:
    path = tmp_working_directory / random_config_file_name()
    path.write_text("this is not valid = = = toml [[[")
    layer = UserConfigLayer(path=path)
    with pytest.raises(LayerImplementationError, match="_build_config_snapshot"):
        await layer.load()


@pytest.mark.asyncio
async def test_force_reload_reads_fresh_data(tmp_working_directory: Path) -> None:
    path = tmp_working_directory / random_config_file_name()
    path.write_text('value = "first"\n')
    layer = UserConfigLayer(path=path)

    data1 = await layer.load()
    fp1 = layer.fingerprint
    assert data1.model_extra == {"value": "first"}
    assert isinstance(fp1, str)
    assert fp1

    path.write_text('value = "second"\n')
    data2 = await layer.load(force=True)
    fp2 = layer.fingerprint
    assert data2.model_extra == {"value": "second"}
    assert isinstance(fp2, str)
    assert fp2
    assert fp1 != fp2

    path.unlink()
    data3 = await layer.load(force=True)
    assert data3.model_extra == {}
    assert layer.fingerprint == MISSING_BACKING_STORE_DATA_FINGERPRINT


@pytest.mark.asyncio
async def test_empty_toml_file(tmp_working_directory: Path) -> None:
    path = tmp_working_directory / random_config_file_name()
    path.write_text("")
    layer = UserConfigLayer(path=path)
    data = await layer.load()
    assert data.model_extra == {}
