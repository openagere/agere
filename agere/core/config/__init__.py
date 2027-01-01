from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from agere.core.config._defaults import (
        AUTO_THEME,
        DEFAULT_API_RETRY_MAX_ELAPSED_TIME,
        DEFAULT_API_TIMEOUT,
        DEFAULT_THEME,
    )
    from agere.core.config.agere_schema import (
        DEFAULT_ACTIVE_MODEL_CONFIG,
        DEFAULT_MODELS,
        DEFAULT_PROVIDERS,
        AgereConfigSchema,
        EnvValueOrigin,
        create_default_config,
        env_value_origin,
        get_persisted_config,
        load_dotenv_values,
        record_env_value_origin,
        values_loaded_from_env_file,
    )
    from agere.core.config.default_orchestrator import (
        build_default_orchestrator,
        build_user_config_orchestrator,
    )
    from agere.core.config.layer import (
        ConfigLayer,
        ConfigLayerError,
        ConfigPatchApplicationError,
        EmptyLayerError,
        LayerImplementationError,
        LayerNotLoadedError,
        RawConfig,
        TrustResolutionError,
        UntrustedLayerError,
    )
    from agere.core.config.layers.agent_profile import AgentProfileLayer
    from agere.core.config.layers.default import DefaultConfigLayer
    from agere.core.config.layers.discovered import DiscoveredConfigLayer
    from agere.core.config.models import (
        THINKING_LEVELS,
        AcpAdapterConfig,
        MCPHttp,
        MCPOAuth,
        MCPServer,
        MCPStaticAuth,
        MCPStdio,
        MCPStreamableHttp,
        MissingAPIKeyError,
        ModelConfig,
        OtelRedactionMode,
        OtelSpanExporterConfig,
        ProjectContextConfig,
        ProviderConfig,
        SessionLoggingConfig,
        ThinkingLevel,
        UtilityFeature,
        UtilityModelsConfig,
    )
    from agere.core.config.patch import (
        AddOperationPatch,
        ConfigPatch,
        PatchOp,
        RemoveOperationPatch,
        ReplaceOperationPatch,
    )
    from agere.core.config.schema import (
        ConfigDefinitionError,
        ConfigFragment,
        ConfigSchema,
        DuplicateMergeMetadataError,
        MergeFieldMetadata,
        WithConcatMerge,
        WithConflictMerge,
        WithDeepMerge,
        WithReplaceMerge,
        WithShallowMerge,
        WithUnionMerge,
    )
    from agere.core.config.types import (
        MISSING_BACKING_STORE_DATA_FINGERPRINT,
        ConfigChangeCallback,
        ConfigChangeEvent,
        LayerConfigSnapshot,
    )
    from agere.core.prompts import MissingPromptFileError

    type AgereConfigSchemaType = type[AgereConfigSchema]

__all__ = [
    "AUTO_THEME",
    "DEFAULT_ACTIVE_MODEL_CONFIG",
    "DEFAULT_API_RETRY_MAX_ELAPSED_TIME",
    "DEFAULT_API_TIMEOUT",
    "DEFAULT_MODELS",
    "DEFAULT_PROVIDERS",
    "DEFAULT_THEME",
    "MISSING_BACKING_STORE_DATA_FINGERPRINT",
    "THINKING_LEVELS",
    "AcpAdapterConfig",
    "AddOperationPatch",
    "AgentProfileLayer",
    "AgereConfigSchema",
    "AgereConfigSchemaType",
    "ConfigChangeCallback",
    "ConfigChangeEvent",
    "ConfigDefinitionError",
    "ConfigFragment",
    "ConfigLayer",
    "ConfigLayerError",
    "ConfigPatch",
    "ConfigPatchApplicationError",
    "ConfigSchema",
    "DefaultConfigLayer",
    "DiscoveredConfigLayer",
    "DuplicateMergeMetadataError",
    "EmptyLayerError",
    "EnvValueOrigin",
    "LayerConfigSnapshot",
    "LayerImplementationError",
    "LayerNotLoadedError",
    "MCPHttp",
    "MCPOAuth",
    "MCPServer",
    "MCPStaticAuth",
    "MCPStdio",
    "MCPStreamableHttp",
    "MergeFieldMetadata",
    "MissingAPIKeyError",
    "MissingPromptFileError",
    "ModelConfig",
    "OtelRedactionMode",
    "OtelSpanExporterConfig",
    "PatchOp",
    "ProjectContextConfig",
    "ProviderConfig",
    "RawConfig",
    "RemoveOperationPatch",
    "ReplaceOperationPatch",
    "SessionLoggingConfig",
    "ThinkingLevel",
    "TrustResolutionError",
    "UntrustedLayerError",
    "UtilityFeature",
    "UtilityModelsConfig",
    "WithConcatMerge",
    "WithConflictMerge",
    "WithDeepMerge",
    "WithReplaceMerge",
    "WithShallowMerge",
    "WithUnionMerge",
    "build_default_orchestrator",
    "build_user_config_orchestrator",
    "create_default_config",
    "env_value_origin",
    "get_persisted_config",
    "load_dotenv_values",
    "record_env_value_origin",
    "values_loaded_from_env_file",
]

_MAPPING: dict[str, tuple[str, str]] = {
    "AUTO_THEME": ("agere.core.config._defaults", "AUTO_THEME"),
    "DEFAULT_API_RETRY_MAX_ELAPSED_TIME": (
        "agere.core.config._defaults",
        "DEFAULT_API_RETRY_MAX_ELAPSED_TIME",
    ),
    "DEFAULT_API_TIMEOUT": ("agere.core.config._defaults", "DEFAULT_API_TIMEOUT"),
    "DEFAULT_THEME": ("agere.core.config._defaults", "DEFAULT_THEME"),
    "build_default_orchestrator": (
        "agere.core.config.default_orchestrator",
        "build_default_orchestrator",
    ),
    "build_user_config_orchestrator": (
        "agere.core.config.default_orchestrator",
        "build_user_config_orchestrator",
    ),
    "ConfigLayer": ("agere.core.config.layer", "ConfigLayer"),
    "ConfigLayerError": ("agere.core.config.layer", "ConfigLayerError"),
    "ConfigPatchApplicationError": (
        "agere.core.config.layer",
        "ConfigPatchApplicationError",
    ),
    "EmptyLayerError": ("agere.core.config.layer", "EmptyLayerError"),
    "LayerImplementationError": ("agere.core.config.layer", "LayerImplementationError"),
    "LayerNotLoadedError": ("agere.core.config.layer", "LayerNotLoadedError"),
    "RawConfig": ("agere.core.config.layer", "RawConfig"),
    "TrustResolutionError": ("agere.core.config.layer", "TrustResolutionError"),
    "UntrustedLayerError": ("agere.core.config.layer", "UntrustedLayerError"),
    "AgentProfileLayer": (
        "agere.core.config.layers.agent_profile",
        "AgentProfileLayer",
    ),
    "DefaultConfigLayer": ("agere.core.config.layers.default", "DefaultConfigLayer"),
    "DiscoveredConfigLayer": (
        "agere.core.config.layers.discovered",
        "DiscoveredConfigLayer",
    ),
    "THINKING_LEVELS": ("agere.core.config.models", "THINKING_LEVELS"),
    "AcpAdapterConfig": ("agere.core.config.models", "AcpAdapterConfig"),
    "MCPHttp": ("agere.core.config.models", "MCPHttp"),
    "MCPOAuth": ("agere.core.config.models", "MCPOAuth"),
    "MCPServer": ("agere.core.config.models", "MCPServer"),
    "MCPStaticAuth": ("agere.core.config.models", "MCPStaticAuth"),
    "MCPStdio": ("agere.core.config.models", "MCPStdio"),
    "MCPStreamableHttp": ("agere.core.config.models", "MCPStreamableHttp"),
    "MissingAPIKeyError": ("agere.core.config.models", "MissingAPIKeyError"),
    "ModelConfig": ("agere.core.config.models", "ModelConfig"),
    "OtelRedactionMode": ("agere.core.config.models", "OtelRedactionMode"),
    "OtelSpanExporterConfig": ("agere.core.config.models", "OtelSpanExporterConfig"),
    "ProjectContextConfig": ("agere.core.config.models", "ProjectContextConfig"),
    "ProviderConfig": ("agere.core.config.models", "ProviderConfig"),
    "SessionLoggingConfig": ("agere.core.config.models", "SessionLoggingConfig"),
    "ThinkingLevel": ("agere.core.config.models", "ThinkingLevel"),
    "UtilityFeature": ("agere.core.config.models", "UtilityFeature"),
    "UtilityModelsConfig": ("agere.core.config.models", "UtilityModelsConfig"),
    "AddOperationPatch": ("agere.core.config.patch", "AddOperationPatch"),
    "ConfigPatch": ("agere.core.config.patch", "ConfigPatch"),
    "PatchOp": ("agere.core.config.patch", "PatchOp"),
    "RemoveOperationPatch": ("agere.core.config.patch", "RemoveOperationPatch"),
    "ReplaceOperationPatch": ("agere.core.config.patch", "ReplaceOperationPatch"),
    "ConfigDefinitionError": ("agere.core.config.schema", "ConfigDefinitionError"),
    "ConfigFragment": ("agere.core.config.schema", "ConfigFragment"),
    "ConfigSchema": ("agere.core.config.schema", "ConfigSchema"),
    "DuplicateMergeMetadataError": (
        "agere.core.config.schema",
        "DuplicateMergeMetadataError",
    ),
    "MergeFieldMetadata": ("agere.core.config.schema", "MergeFieldMetadata"),
    "WithConcatMerge": ("agere.core.config.schema", "WithConcatMerge"),
    "WithConflictMerge": ("agere.core.config.schema", "WithConflictMerge"),
    "WithDeepMerge": ("agere.core.config.schema", "WithDeepMerge"),
    "WithReplaceMerge": ("agere.core.config.schema", "WithReplaceMerge"),
    "WithShallowMerge": ("agere.core.config.schema", "WithShallowMerge"),
    "WithUnionMerge": ("agere.core.config.schema", "WithUnionMerge"),
    "MISSING_BACKING_STORE_DATA_FINGERPRINT": (
        "agere.core.config.types",
        "MISSING_BACKING_STORE_DATA_FINGERPRINT",
    ),
    "ConfigChangeCallback": ("agere.core.config.types", "ConfigChangeCallback"),
    "ConfigChangeEvent": ("agere.core.config.types", "ConfigChangeEvent"),
    "LayerConfigSnapshot": ("agere.core.config.types", "LayerConfigSnapshot"),
    "DEFAULT_ACTIVE_MODEL_CONFIG": (
        "agere.core.config.agere_schema",
        "DEFAULT_ACTIVE_MODEL_CONFIG",
    ),
    "DEFAULT_MODELS": ("agere.core.config.agere_schema", "DEFAULT_MODELS"),
    "DEFAULT_PROVIDERS": ("agere.core.config.agere_schema", "DEFAULT_PROVIDERS"),
    "AgereConfigSchema": ("agere.core.config.agere_schema", "AgereConfigSchema"),
    "create_default_config": (
        "agere.core.config.agere_schema",
        "create_default_config",
    ),
    "EnvValueOrigin": ("agere.core.config.agere_schema", "EnvValueOrigin"),
    "env_value_origin": ("agere.core.config.agere_schema", "env_value_origin"),
    "record_env_value_origin": (
        "agere.core.config.agere_schema",
        "record_env_value_origin",
    ),
    "get_persisted_config": ("agere.core.config.agere_schema", "get_persisted_config"),
    "load_dotenv_values": ("agere.core.config.agere_schema", "load_dotenv_values"),
    "values_loaded_from_env_file": (
        "agere.core.config.agere_schema",
        "values_loaded_from_env_file",
    ),
    "MissingPromptFileError": ("agere.core.prompts", "MissingPromptFileError"),
}


def __getattr__(name: str) -> object:
    if name == "AgereConfigSchemaType":
        from agere.core.config.agere_schema import AgereConfigSchema

        return type[AgereConfigSchema]
    if name in _MAPPING:
        import importlib

        module_name, attr_name = _MAPPING[name]
        module = importlib.import_module(module_name)
        value = getattr(module, attr_name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
