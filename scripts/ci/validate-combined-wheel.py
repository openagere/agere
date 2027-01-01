"""Validate the installed Agere wheel and its bundled Unified Harness."""

from __future__ import annotations

from importlib import metadata
from pathlib import Path
import subprocess
import sys

import agere_local_harness._native as harness_native
import agere_local_harness.protocol as harness_protocol


def main() -> None:
    distribution = metadata.distribution("agere")
    try:
        metadata.distribution("agere-local-harness")
    except metadata.PackageNotFoundError:
        pass
    else:
        raise RuntimeError("standalone Harness distribution is installed")

    files = distribution.files or []
    license_files = {file.name for file in files if file.parent.name == "licenses"}
    if not {"LICENSE", "NOTICE"} <= license_files:
        raise RuntimeError(f"license files are missing: {sorted(license_files)}")

    print(f"agere {distribution.version}")
    owned = {Path(file.locate()) for file in files}
    for name, module in (
        ("Harness extension", harness_native),
        ("Harness protocol", harness_protocol),
    ):
        path = Path(module.__file__ or "")
        if not path.is_file() or path not in owned:
            raise RuntimeError(f"{name} is not installed by the Agere wheel: {path}")
        print(f"{name}: {path.name}")

    # The wheel supplies the launcher. The Rust TUI ships separately.
    scripts = {
        entry.name: entry
        for entry in distribution.entry_points
        if entry.group == "console_scripts"
    }
    for command in ("agere", "agere-app-server"):
        if command not in scripts or not callable(scripts[command].load()):
            raise RuntimeError(f"Missing or invalid entry point: {command}")
        print(f"{command}: {scripts[command].value}")

    from agere._thread_stack import interpreter_uses_musl

    if interpreter_uses_musl():
        subprocess.run(
            [sys.executable, str(Path(__file__).with_name("agere-musl-turn-smoke.py"))],
            check=True,
            timeout=210,
        )


if __name__ == "__main__":
    main()
