"""Name the Windows failure where the user's account cannot open the Agere home.

On Windows, a folder that Python created with ``mkdir(mode=0o700)`` from an
elevated process belongs to Administrators, and the same user without
elevation is then denied everything in it. Every request that touches the
folder fails the same way, so clients need one error they can explain, with
the folder to repair, rather than a generic failure per request.
"""

from __future__ import annotations

import os
from pathlib import Path

from agere.app_server._session_backend_port import SessionBackendError
from agere.app_server.protocol import ProtocolErrorCode
from agere.utils.agere_home import get_agere_home
from agere.utils.platform import is_windows

AGERE_HOME_ACCESS_DENIED = "agere_home_access_denied"


def agere_home_access_denied(exc: BaseException) -> SessionBackendError | None:
    """The error to answer with when ``exc`` comes from a denied Agere home path."""
    if not is_windows():
        return None
    denied = _denied_path(exc)
    if denied is None:
        return None
    agere_home = get_agere_home()
    if not denied.is_relative_to(agere_home):
        return None
    return SessionBackendError(
        ProtocolErrorCode.FORBIDDEN,
        f"Windows denies this account access to {denied}",
        {
            "harnessCode": AGERE_HOME_ACCESS_DENIED,
            "path": str(denied),
            "agereHome": str(agere_home),
        },
        expected=True,
    )


def _denied_path(exc: BaseException) -> Path | None:
    # The session store and lease code wrap the OS error in their own, so the
    # denial is found along the cause chain.
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, PermissionError) and current.filename:
            return Path(os.fsdecode(current.filename))
        current = current.__cause__ or current.__context__
    return None
