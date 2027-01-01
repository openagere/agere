from __future__ import annotations

from agere.app_server.config import ConfigView, ModelConfigView


def build_test_app_config(
    *,
    voice_mode_enabled: bool = False,
    show_thinking_nodes: bool = True,
    show_subagent_status_list: bool = True,
) -> ConfigView:
    return ConfigView(
        active_model=ModelConfigView(
            name="test-model",
            alias="test-model",
            thinking="off",
            supports_images=False,
            display_name="test-model",
        ),
        active_model_pinned=True,
        default_model_alias="test-model",
        theme="textual-dark",
        log_level=None,
        disable_welcome_banner_animation=False,
        autocopy_to_clipboard=True,
        enable_file_autocomplete=True,
        file_watcher_for_autocomplete=False,
        ask_confirmation_on_exit=True,
        voice_mode_enabled=voice_mode_enabled,
        show_thinking_nodes=show_thinking_nodes,
        show_subagent_status_list=show_subagent_status_list,
        worktree_limit=15,
        enable_update_checks=True,
        enable_notifications=True,
        experimental_enable_tab_status=False,
        models=[
            ModelConfigView(
                name="test-model",
                alias="test-model",
                thinking="off",
                supports_images=False,
                display_name="test-model",
            )
        ],
        validation_warnings=[],
    )
