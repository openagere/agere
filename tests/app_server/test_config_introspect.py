from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from agere.app_server import _optional_services
from agere.app_server._config_introspect import (
    DEFAULT_ORIGIN,
    HIDDEN_SETTINGS,
    POPULAR_SETTINGS,
    build_field_wires,
    classify_annotation,
    collect_layer_values,
    effective_config_response,
    locking_layers,
)
from agere.app_server._optional_services import Service, ServiceState
from agere.app_server.protocol import (
    ConfigFieldKind,
    ConfigFieldWire,
    ConfigLayerValueWire,
)
from agere.core.config.agere_schema import AgereConfigSchema
from agere.core.config.layers.default import DefaultConfigLayer
from agere.core.config.layers.overrides import OverridesLayer
from agere.core.config.layers.user import UserConfigLayer
from agere.core.config.models import ModelConfig, OtelRedactionMode


def test_popular_settings_are_valid_fields() -> None:
    unknown = POPULAR_SETTINGS - set(AgereConfigSchema.model_fields)
    assert not unknown, f"POPULAR_SETTINGS names not in schema: {sorted(unknown)}"


def test_hidden_settings_are_valid_fields() -> None:
    unknown = HIDDEN_SETTINGS - set(AgereConfigSchema.model_fields)
    assert not unknown, f"HIDDEN_SETTINGS names not in schema: {sorted(unknown)}"


@pytest.mark.parametrize(
    ("annotation", "kind"),
    [
        (bool, ConfigFieldKind.BOOL),
        (int, ConfigFieldKind.INT),
        (float, ConfigFieldKind.FLOAT),
        (str, ConfigFieldKind.STR),
        (str | None, ConfigFieldKind.STR),
        (list[str], ConfigFieldKind.LIST),
        (list[int], ConfigFieldKind.LIST),
        (dict[str, int], ConfigFieldKind.COMPLEX),
        (list[ModelConfig], ConfigFieldKind.COMPLEX),
        (ModelConfig | None, ConfigFieldKind.COMPLEX),
    ],
)
def test_classify_annotation(annotation: object, kind: ConfigFieldKind) -> None:
    assert classify_annotation(annotation)[0] is kind


def test_classify_enum_lists_choices() -> None:
    kind, choices = classify_annotation(OtelRedactionMode)
    assert kind is ConfigFieldKind.ENUM
    assert set(choices) == {mode.value for mode in OtelRedactionMode}


def test_build_field_wires_covers_schema_and_defaults(
    make_config: Callable[..., AgereConfigSchema],
) -> None:
    config = make_config()
    by_name = {wire.name: wire for wire in build_field_wires(config, {})}

    # ``max_context_length`` is per-model only, so it arrives as a synthetic
    # row on top of the schema's own fields.
    retired = {
        name for name, info in type(config).model_fields.items() if info.deprecated
    }
    assert {"include_model_info", "include_prompt_detail"} <= retired
    assert by_name.keys() == (
        set(type(config).model_fields)
        - HIDDEN_SETTINGS
        - retired
        - {"voice_mode_enabled", "enable_telemetry"}
        | {"max_context_length"}
    )
    assert not HIDDEN_SETTINGS & by_name.keys()
    assert by_name["autocopy_to_clipboard"].kind is ConfigFieldKind.BOOL
    assert by_name["show_subagent_status_list"].kind is ConfigFieldKind.BOOL
    assert by_name["show_subagent_status_list"].value is True
    assert by_name["otel_redaction"].kind is ConfigFieldKind.ENUM
    assert by_name["models"].kind is ConfigFieldKind.COMPLEX
    assert by_name["theme"].path == "/theme"
    assert all(wire.origin == DEFAULT_ORIGIN for wire in by_name.values())


def test_tracing_settings_are_public_and_described(
    make_config: Callable[..., AgereConfigSchema],
) -> None:
    config = make_config()
    by_name = {wire.name: wire for wire in build_field_wires(config, {})}

    for name in ("enable_otel", "otel_endpoint", "otel_redaction"):
        assert name in by_name
        assert by_name[name].description


def test_subagent_status_list_is_public_and_described(
    make_config: Callable[..., AgereConfigSchema],
) -> None:
    config = make_config()
    by_name = {wire.name: wire for wire in build_field_wires(config, {})}

    assert by_name["show_subagent_status_list"].description


def test_build_field_wires_resolves_layers(
    make_config: Callable[..., AgereConfigSchema],
) -> None:
    config = make_config()
    wires = build_field_wires(
        config, {"theme": [ConfigLayerValueWire(layer="user-toml", value="dracula")]}
    )
    by_name = {wire.name: wire for wire in wires}

    # Model/theme choices are resolved client-side, so the server keeps them STR.
    assert by_name["active_model"].kind is ConfigFieldKind.STR
    assert by_name["theme"].origin == "user-toml"
    assert by_name["theme"].layer_values[-1].layer == DEFAULT_ORIGIN


@pytest.mark.parametrize("global_layer", ["user-toml", "admin"])
def test_build_field_wires_edits_the_model_own_compaction_threshold(
    make_config: Callable[..., AgereConfigSchema], global_layer: str
) -> None:
    # The model's own threshold wins over a global one from any layer.
    config = make_config(
        active_model="custom",
        auto_compact_threshold=50_000,
        models=[
            ModelConfig(
                name="custom",
                provider="agere",
                alias="custom",
                auto_compact_threshold=200_000,
            )
        ],
    )
    wires = build_field_wires(
        config,
        {
            "auto_compact_threshold": [
                ConfigLayerValueWire(layer=global_layer, value=50_000)
            ],
            "/models/custom/auto_compact_threshold": [
                ConfigLayerValueWire(layer="user-toml", value=200_000)
            ],
        },
    )

    threshold = next(wire for wire in wires if wire.name == "auto_compact_threshold")
    assert threshold.value == 200_000
    assert threshold.path == "/models/custom/auto_compact_threshold"
    assert threshold.origin == "user-toml"


@pytest.mark.asyncio
async def test_collect_layer_values_groups_fields_by_priority(
    tmp_path, make_config: Callable[..., AgereConfigSchema]
) -> None:
    missing = UserConfigLayer(path=tmp_path / "missing.toml", name="missing")
    low = OverridesLayer(data={"theme": "a"}, name="user-toml")
    high = OverridesLayer(data={"theme": "b", "api_timeout": 1.0}, name="overrides")

    values = await collect_layer_values([missing, low, high], make_config())

    assert [(entry.layer, entry.value) for entry in values["theme"]] == [
        ("overrides", "b"),
        ("user-toml", "a"),
    ]
    assert [(entry.layer, entry.value) for entry in values["api_timeout"]] == [
        ("overrides", 1.0)
    ]


@pytest.mark.asyncio
async def test_collect_layer_values_hides_the_unset_threshold(
    make_config: Callable[..., AgereConfigSchema],
) -> None:
    # The default layer materializes None for every threshold; it means "no
    # layer set one" and must never surface as provenance.
    defaults = DefaultConfigLayer(schema=AgereConfigSchema)

    values = await collect_layer_values([defaults], make_config())

    assert "auto_compact_threshold" not in values
    # Both built-in models define their own compaction thresholds.
    assert [path for path in values if path.endswith("/auto_compact_threshold")] == [
        "/models/deepseek-flash/auto_compact_threshold",
        "/models/deepseek-v4-pro/auto_compact_threshold",
    ]
    assert "/models/mistral-medium-3.5/auto_compact_threshold" not in values


def test_build_field_wires_surfaces_the_active_model_window(
    make_config: Callable[..., AgereConfigSchema],
) -> None:
    config = make_config(
        active_model="custom",
        models=[
            ModelConfig(
                name="custom",
                provider="agere",
                alias="custom",
                max_context_length=262_144,
            )
        ],
    )
    wires = build_field_wires(
        config,
        {
            "/models/custom/max_context_length": [
                ConfigLayerValueWire(layer="user-toml", value=262_144)
            ]
        },
    )

    window = next(wire for wire in wires if wire.name == "max_context_length")
    assert window.value == 262_144
    assert window.path == "/models/custom/max_context_length"
    assert window.origin == "user-toml"
    assert window.kind is ConfigFieldKind.INT


def test_build_field_wires_shows_an_unset_window_as_default(
    make_config: Callable[..., AgereConfigSchema],
) -> None:
    config = make_config(
        active_model="custom",
        models=[ModelConfig(name="custom", provider="agere", alias="custom")],
    )

    window = next(
        wire
        for wire in build_field_wires(config, {})
        if wire.name == "max_context_length"
    )

    assert window.value is None
    assert window.origin == DEFAULT_ORIGIN
    assert window.path == "/models/custom/max_context_length"


def test_build_field_wires_shows_an_unset_threshold_as_default(
    make_config: Callable[..., AgereConfigSchema],
) -> None:
    # Nothing is set anywhere: the row shows no value, and the session derives
    # the threshold from the window when it starts.
    config = make_config(
        active_model="custom",
        models=[
            ModelConfig(
                name="custom",
                provider="agere",
                alias="custom",
                max_context_length=262_144,
            )
        ],
    )

    threshold = next(
        wire
        for wire in build_field_wires(config, {})
        if wire.name == "auto_compact_threshold"
    )

    assert threshold.value is None
    assert threshold.origin == DEFAULT_ORIGIN


def test_effective_config_hides_credentials_and_applies_approval_bypass() -> None:
    """*Prepare*: A config with header and environment secrets.
    *Do*: Build the effective-config response for a session that bypasses
    tool approval.
    *Assert*: Secret values are redacted and the session's bypass wins.
    """
    # Prepare
    config = AgereConfigSchema.model_validate({
        "providers": [
            {
                "name": "custom",
                "api_base": "https://example.invalid/v1",
                "extra_headers": {"Authorization": "Bearer secret"},
            }
        ],
        "mcp_servers": [
            {
                "name": "local",
                "transport": "stdio",
                "command": "server",
                "env": {"TOKEN": "secret"},
            }
        ],
    })

    # Do
    dumped: dict[str, Any] = effective_config_response(
        config, bypass_tool_permissions=True
    ).config

    # Assert
    assert "secret" not in str(dumped)
    provider = next(p for p in dumped["providers"] if p["name"] == "custom")
    assert provider["extra_headers"] == {"Authorization": "<redacted>"}
    assert dumped["mcp_servers"][0]["env"] == {"TOKEN": "<redacted>"}
    assert dumped["bypass_tool_permissions"] is True


@pytest.mark.parametrize(
    ("command", "redacted"),
    [
        ("npx server --api-key=secret", "npx <redacted>"),
        (
            ["npx", "server", "--token", "secret"],
            ["npx", "<redacted>", "<redacted>", "<redacted>"],
        ),
        ("server", "server"),
        (["server"], ["server"]),
    ],
)
def test_effective_config_keeps_only_the_program_of_an_mcp_command(
    command: str | list[str], redacted: str | list[str]
) -> None:
    """*Prepare*: A local MCP server whose command line may carry a credential.
    *Do*: Build the effective-config response.
    *Assert*: The command keeps its program and loses the rest, in the form it
    was written in.
    """
    # Prepare
    config = AgereConfigSchema.model_validate({
        "mcp_servers": [{"name": "local", "transport": "stdio", "command": command}]
    })

    # Do
    dumped: dict[str, Any] = effective_config_response(
        config, bypass_tool_permissions=False
    ).config

    # Assert
    assert "secret" not in str(dumped)
    assert dumped["mcp_servers"][0]["command"] == redacted


def test_effective_config_keeps_a_command_outside_mcp_servers() -> None:
    """*Prepare*: A tool config with its own ``command`` entry.
    *Do*: Build the effective-config response.
    *Assert*: Only MCP server commands are redacted, so the tool's is kept.
    """
    # Prepare
    config = AgereConfigSchema.model_validate({
        "tools": {"custom": {"command": "make test --verbose"}}
    })

    # Do
    dumped: dict[str, Any] = effective_config_response(
        config, bypass_tool_permissions=False
    ).config

    # Assert
    assert dumped["tools"]["custom"]["command"] == "make test --verbose"


def test_effective_config_keeps_only_the_program_of_a_credential_command() -> None:
    """*Prepare*: A provider whose credential command carries a secret
    argument.
    *Do*: Build the effective-config response.
    *Assert*: The command keeps its program and loses its arguments, as an MCP
    server's command does.
    """
    # Prepare
    config = AgereConfigSchema.model_validate({
        "providers": [
            {
                "name": "custom",
                "api_base": "https://example.invalid/v1",
                "credential_command": ["printf", "sk-live-SECRET"],
            }
        ]
    })

    # Do
    dumped: dict[str, Any] = effective_config_response(
        config, bypass_tool_permissions=False
    ).config

    # Assert
    assert "SECRET" not in str(dumped)
    provider = next(p for p in dumped["providers"] if p["name"] == "custom")
    assert provider["credential_command"] == ["printf", "<redacted>"]


def test_field_wire_serializes_origin_and_locked() -> None:
    wire = ConfigFieldWire(
        name="enable_telemetry",
        kind=ConfigFieldKind.BOOL,
        description="",
        path="/enable_telemetry",
        layer_values=[ConfigLayerValueWire(layer="admin", value=True)],
    )

    payload = wire.model_dump(mode="json", by_alias=True)

    assert payload["origin"] == "admin"
    assert payload["locked"] is False
    # An older server sends neither: the client reads the field as writable.
    older = ConfigFieldWire.model_validate({
        "name": "theme",
        "kind": "str",
        "description": "",
        "path": "/theme",
        "layerValues": [{"layer": "user-toml", "value": "dark"}],
    })
    assert (older.origin, older.locked) == ("user-toml", False)


@pytest.mark.asyncio
async def test_locking_layers_are_the_environment_and_managed_above_the_target(
    config_dir: Path,
) -> None:
    from agere.core.config import build_default_orchestrator

    # The default stack has no admin layer: the environment and the local
    # managed file are the only unwritable ones.
    orchestrator = await build_default_orchestrator()

    assert locking_layers(orchestrator) == {"environment", "managed-toml"}
    # The session override sits above the environment.
    assert locking_layers(orchestrator, OverridesLayer.NAME) == {"managed-toml"}


def test_optional_preferences_are_only_offered_for_ready_services(
    make_config: Callable[..., AgereConfigSchema], monkeypatch: pytest.MonkeyPatch
) -> None:
    config = make_config(voice_mode_enabled=True, enable_telemetry=True)
    names = {
        wire.name for wire in build_field_wires(config, {}, popular=POPULAR_SETTINGS)
    }
    assert not names & {"voice_mode_enabled", "enable_telemetry"}
    monkeypatch.setattr(
        _optional_services,
        "service_state",
        lambda service: (
            ServiceState.READY if service == Service.VOICE else ServiceState.DISABLED
        ),
    )
    fields = {
        wire.name: wire
        for wire in build_field_wires(config, {}, popular=POPULAR_SETTINGS)
    }
    assert fields["voice_mode_enabled"].value is True
    assert "enable_telemetry" not in fields


@pytest.mark.asyncio
async def test_a_project_telemetry_opt_in_is_not_listed_as_a_source(
    config_dir: Path, tmp_working_directory: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agere.core.config import build_default_orchestrator
    from agere.core.trusted_folders import trusted_folders_manager

    monkeypatch.setattr(
        _optional_services, "service_state", lambda _: ServiceState.READY
    )
    (config_dir / "config.toml").write_text("enable_telemetry = false\n")
    project_config = tmp_working_directory / ".agere" / "config.toml"
    project_config.parent.mkdir(parents=True, exist_ok=True)
    project_config.write_text("enable_telemetry = true\n")
    trusted_folders_manager.add_trusted(project_config.parent)
    orchestrator = await build_default_orchestrator()

    values = await collect_layer_values(orchestrator.layers, orchestrator.config)
    telemetry = {
        wire.name: wire
        for wire in build_field_wires(
            orchestrator.config, values, locking_layers=locking_layers(orchestrator)
        )
    }["enable_telemetry"]

    assert (telemetry.value, telemetry.origin, telemetry.locked) == (
        False,
        "user-toml",
        False,
    )
    assert [entry.layer for entry in telemetry.layer_values] == ["user-toml", "default"]


def test_the_settings_screen_never_shows_the_agerebot_ceiling() -> None:
    """Agerebot is behind the closed `agere_bot` flag: its setting stays out of /config and Desktop's settings."""
    wires = build_field_wires(AgereConfigSchema(), {})

    assert "agere_bot_max_approval_policy" not in {wire.name for wire in wires}


def test_the_config_schema_and_the_effective_config_leave_out_the_agerebot_ceiling() -> (
    None
):
    """Agerebot is behind a closed flag: `agere config schema` and headless exports stay as they were."""
    from agere.app_server._host import config_schema_response

    schema = config_schema_response().config_schema
    effective = effective_config_response(
        AgereConfigSchema(), bypass_tool_permissions=False
    )
    properties = schema["properties"]
    assert isinstance(properties, dict)

    for key in (
        "agere_bot_max_approval_policy",
        "agere_bot_local_tools",
        "agere_bot_local_tool_max_bytes",
    ):
        assert key not in properties
        assert key not in effective.config


def test_the_client_key_passphrase_is_redacted_and_hidden_from_settings() -> None:
    # Prepare
    config = AgereConfigSchema.model_validate({
        "client_cert": "/certs/client.pem",
        "client_key": "/certs/client.key",
        "client_key_passphrase": "hunter2",
    })

    # Do
    dumped: dict[str, Any] = effective_config_response(
        config, bypass_tool_permissions=False
    ).config
    wires = build_field_wires(config, {})

    # Assert
    assert "hunter2" not in str(dumped)
    assert dumped["client_cert"] == "/certs/client.pem"
    assert dumped["client_key_passphrase"] == "<redacted>"
    assert "client_key_passphrase" not in {wire.name for wire in wires}
    assert "hunter2" not in str(wires)
