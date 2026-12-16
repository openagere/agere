from __future__ import annotations

import subprocess
import sys
import textwrap


def test_shared_server_helpers_do_not_import_legacy_execution() -> None:
    """Unified and historical-session reads must survive deletion of the loop."""
    script = textwrap.dedent(
        """
        import importlib
        import sys
        from importlib.abc import MetaPathFinder

        forbidden = (
            "agere.core.agent_loop",
            "agere.core.agent_loop_hooks",
            "agere.core.session.session_logger",
            "agere.core.session.last_session_pointer",
            "agere.app_server._legacy_composition",
            "agere.app_server._legacy_session_backend",
            "agere.app_server._legacy_session_runtime",
            "agere.app_server._legacy_projection",
            "agere.app_server._legacy_state",
            "agere.app_server._legacy_workspace",
            "agere.app_server._legacy_root_session",
            "agere.app_server._legacy_agere_code",
        )

        class Blocker(MetaPathFinder):
            def find_spec(self, fullname, path=None, target=None):
                if any(
                    fullname == name or fullname.startswith(name + ".")
                    for name in forbidden
                ):
                    raise ImportError(f"legacy execution dependency: {fullname}")
                return None

        sys.meta_path.insert(0, Blocker())
        for module in (
            "agere.app_server._runtime",
            "agere.app_server.local",
            "agere.app_server.stdio",
            "agere.app_server.server",
            "agere.app_server._projection",
            "agere.app_server._state",
            "agere.app_server._workspace",
            "agere.app_server._root_session",
            "agere.app_server._utils",
            "agere.app_server._legacy_import",
            "agere.app_server._unified_harness_backend_adapter",
        ):
            importlib.import_module(module)
        """
    )
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
