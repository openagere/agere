"""Regenerate the local runtime's Session API from the Agere contract."""

from __future__ import annotations

import argparse
from pathlib import Path
import shutil

_HARNESS = Path(__file__).resolve().parents[1] / "harness"
SOURCE = _HARNESS / "session_api"
RUNTIME = _HARNESS / "runtimes/python/python/agere_local_harness/session_api"


def _files(root: Path) -> set[Path]:
    return {
        path.relative_to(root)
        for path in root.rglob("*")
        if path.is_file() and (path.suffix == ".py" or path.name == "ruff.toml")
    }


def differences(source: Path, runtime: Path) -> list[Path]:
    expected = _files(source)
    if Path("app_server/session/models/events.py") not in expected:
        msg = f"Missing Session API source in {source}"
        raise ValueError(msg)
    actual = _files(runtime)
    changed = {
        name
        for name in expected & actual
        if (source / name).read_bytes() != (runtime / name).read_bytes()
    }
    return sorted((expected ^ actual) | changed)


def refresh(source: Path, runtime: Path) -> None:
    for name in differences(source, runtime):
        target = runtime / name
        if not target.resolve().is_relative_to(runtime.resolve()):
            msg = f"Session API destination escapes {runtime}: {name}"
            raise ValueError(msg)
        if (source / name).is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source / name, target)
        else:
            target.unlink()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check", action="store_true", help="report drift without writing"
    )
    if not parser.parse_args().check:
        refresh(SOURCE, RUNTIME)
    if changed := differences(SOURCE, RUNTIME):
        names = "\n".join(name.as_posix() for name in changed)
        raise SystemExit(f"Run uv run scripts/refresh_session_api.py to sync\n{names}")


if __name__ == "__main__":
    main()
