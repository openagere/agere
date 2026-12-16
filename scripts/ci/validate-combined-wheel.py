"""Validate an installed Agere wheel owns both native delivery components.

It also checks that the target runtime dependency installed with it loads its
native extension in the same process as the bundled Harness.
"""

from __future__ import annotations

from importlib import metadata
import os
from pathlib import Path
import subprocess
import sys

import agere.harness.core._native as target_runtime_native

import agere_local_harness._native as harness_native
import agere_local_harness.protocol as harness_protocol
import agere


def main() -> None:
    agere_version = metadata.version("agere")
    installed_distributions = {
        distribution.metadata["Name"] for distribution in metadata.distributions()
    }
    if "agere-local-harness" in installed_distributions:
        raise RuntimeError("standalone Harness distribution is installed")

    license_files = {
        file.name
        for file in metadata.distribution("agere").files or []
        if file.parent.name == "licenses"
    }
    if not {"LICENSE", "NOTICE"} <= license_files:
        raise RuntimeError(f"license files are missing: {sorted(license_files)}")

    native_path = Path(harness_native.__file__ or "")
    if not native_path.is_file():
        raise RuntimeError("Harness native extension is missing")

    protocol_path = Path(harness_protocol.__file__ or "")
    if not protocol_path.is_file():
        raise RuntimeError("Harness Python runtime is missing")

    target_native_path = Path(target_runtime_native.__file__ or "")
    if not target_native_path.is_file():
        raise RuntimeError("Target runtime native extension is missing")

    agere_module_path = agere.__file__
    if agere_module_path is None:
        raise RuntimeError("Agere package location is unavailable")

    rust_cli_name = "agere-tui.exe" if os.name == "nt" else "agere-tui"
    rust_cli_path = Path(agere_module_path).parent / "_bin" / rust_cli_name
    if not rust_cli_path.is_file():
        raise RuntimeError("Rust CLI is missing")
    if os.name != "nt" and not os.access(rust_cli_path, os.X_OK):
        raise RuntimeError("Rust CLI is not executable")

    print(f"agere {agere_version}")
    print(f"Harness extension: {native_path.name}")
    print(f"Harness runtime: {protocol_path.name}")
    print(
        f"Target runtime {metadata.version('agere-harness')}: "
        f"{target_native_path.name}"
    )
    print(f"Rust CLI: {rust_cli_path.name}")

    from agere._thread_stack import interpreter_uses_musl

    if interpreter_uses_musl():
        subprocess.run(
            [sys.executable, str(Path(__file__).with_name("agere-musl-turn-smoke.py"))],
            check=True,
            timeout=210,
        )


if __name__ == "__main__":
    main()
