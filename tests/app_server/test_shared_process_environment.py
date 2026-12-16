from __future__ import annotations

from agere.app_server._shared_process_environment import (
    strip_shared_process_environment,
)


def test_a_shared_server_keeps_every_process_wide_setting() -> None:
    """*Prepare*: A starting terminal that sets every process-wide setting.
    *Do*: Strip its environment.
    *Assert*: All are kept: every session reads them from the process.
    """
    from agere.utils.session_environment import PROCESS_WIDE_SETTINGS

    environ = {f"AGERE_{name}": "value" for name in PROCESS_WIDE_SETTINGS}

    removed = strip_shared_process_environment(
        provider_key_variables=[], environ=environ
    )

    assert removed == ()
    assert set(environ) == {f"AGERE_{name}" for name in PROCESS_WIDE_SETTINGS}
    assert "AGERE_CLIENT_KEY_PASSPHRASE" in environ
