from __future__ import annotations

from functools import lru_cache
import os
from pathlib import Path

# Stdlib-only: the `agere` launcher imports this before choosing the Rust or Python TUI.
_DEFAULT_AGERE_HOME = Path.home() / ".agere"


def get_agere_home() -> Path:
    if agere_home := os.getenv("AGERE_HOME"):
        return _resolve(agere_home)
    return _DEFAULT_AGERE_HOME


# Every path under the Agere home is derived from this, many times per request.
@lru_cache(maxsize=8)
def _resolve(agere_home: str) -> Path:
    return Path(agere_home).expanduser().resolve()
