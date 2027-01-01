"""Build the npm tarballs of `@openagere/agere`.

The main package carries the `agere` launcher and names one platform package
per target as an aliased optional dependency, so npm installs only the one
matching the machine. Each platform package is published under the same name
with a `-<platform>` version suffix and carries:

    vendor/agere-tui(.exe)
    vendor/agere-app-server-dir/   (the PyInstaller onedir of agere-app-server)

Usage:
    uv run --no-project python scripts/build_npm_package.py main \\
        --version "$(uv version --short)" --out dist/npm
    uv run --no-project python scripts/build_npm_package.py platform \\
        --version "$(uv version --short)" --platform win32-x64 \\
        --tui path/to/agere-tui.exe --app-server-dir dist/agere-app-server-dir \\
        --out dist/npm
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import runpy
import shutil
import sys
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parents[1]
NPM_DIR = ROOT / "scripts" / "npm"
PACKAGE_NAME = "@openagere/agere"
# npm platform key -> (package.json os, package.json cpu)
PLATFORMS = {
    "linux-x64": ("linux", "x64"),
    "linux-arm64": ("linux", "arm64"),
    "darwin-x64": ("darwin", "x64"),
    "darwin-arm64": ("darwin", "arm64"),
    "win32-x64": ("win32", "x64"),
    "win32-arm64": ("win32", "arm64"),
}


def _tarball_name(version: str) -> str:
    return f"openagere-agere-{version}.tgz"


def _pack(staging: Path, output: Path) -> None:
    """Write `staging` as an npm tarball, its files under `package/`.

    Symlinks are dereferenced: npm does not extract links from a tarball, and
    PyInstaller bundles (the macOS Python.framework) contain some.
    """
    output.parent.mkdir(parents=True, exist_ok=True)

    def _normalize(info: tarfile.TarInfo) -> tarfile.TarInfo:
        info.uid = info.gid = 0
        info.uname = info.gname = ""
        if info.isdir():
            info.mode = 0o755
        elif info.mode & 0o111 or info.name.endswith(".exe"):
            info.mode = 0o755
        else:
            info.mode = 0o644
        return info

    with tarfile.open(output, "w:gz", dereference=True) as tar:
        tar.add(staging, arcname="package", filter=_normalize)
    print(f"wrote {output} ({output.stat().st_size / 1e6:.1f} MB)")


def _copy_common(staging: Path) -> None:
    shutil.copy2(NPM_DIR / "README.md", staging / "README.md")
    # Apache-2.0 sections 4(a) and 4(d): every package carries the license and
    # the notices, the platform packages included.
    for name in ("LICENSE", "NOTICE"):
        shutil.copy2(ROOT / name, staging / name)


def build_main(version: str, out: Path) -> Path:
    with tempfile.TemporaryDirectory() as tmp:
        staging = Path(tmp)
        (staging / "bin").mkdir()
        for script in ("agere.js", "platform.js", "postinstall.js", "update.mjs"):
            shutil.copy2(NPM_DIR / "bin" / script, staging / "bin" / script)
        _copy_common(staging)
        template = (NPM_DIR / "package-main.json").read_text(encoding="utf-8")
        (staging / "package.json").write_text(
            template.replace("{{VERSION}}", version), encoding="utf-8"
        )
        output = out / _tarball_name(version)
        _pack(staging, output)
        return output


def build_platform(
    version: str, platform: str, tui: Path, app_server_dir: Path, out: Path
) -> Path:
    os_name, cpu = PLATFORMS[platform]
    exe = ".exe" if os_name == "win32" else ""
    if not tui.is_file():
        sys.exit(f"agere-tui binary not found: {tui}")
    if not (app_server_dir / f"agere-app-server{exe}").is_file():
        sys.exit(f"{app_server_dir} has no agere-app-server{exe}")
    with tempfile.TemporaryDirectory() as tmp:
        staging = Path(tmp)
        vendor = staging / "vendor"
        vendor.mkdir()
        shutil.copy2(tui, vendor / f"agere-tui{exe}")
        shutil.copytree(app_server_dir, vendor / "agere-app-server-dir", symlinks=False)
        _copy_common(staging)
        manifest = {
            "name": PACKAGE_NAME,
            "version": f"{version}-{platform}",
            "description": f"Agere binaries for {platform}",
            "os": [os_name],
            "cpu": [cpu],
            "files": ["vendor", "README.md", "LICENSE", "NOTICE"],
            "repository": {
                "type": "git",
                "url": "git+https://github.com/openagere/agere.git",
            },
            "license": "Apache-2.0",
        }
        (staging / "package.json").write_text(
            json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
        )
        output = out / _tarball_name(f"{version}-{platform}")
        _pack(staging, output)
        return output


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Build the npm tarballs of @openagere/agere."
    )
    sub = parser.add_subparsers(dest="kind", required=True)
    main_parser = sub.add_parser("main", help="the launcher package")
    platform_parser = sub.add_parser("platform", help="one platform package")
    for p in (main_parser, platform_parser):
        p.add_argument("--version", required=True)
        p.add_argument("--out", type=Path, default=ROOT / "dist" / "npm")
    platform_parser.add_argument("--platform", required=True, choices=PLATFORMS)
    platform_parser.add_argument("--tui", type=Path, required=True)
    platform_parser.add_argument("--app-server-dir", type=Path, required=True)
    args = parser.parse_args()
    if (
        args.version
        != runpy.run_path(str(ROOT / "agere" / "__init__.py"))["__version__"]
    ):
        parser.error("npm version must match the Agere server version")
    if args.kind == "main":
        build_main(args.version, args.out)
    else:
        build_platform(
            args.version, args.platform, args.tui, args.app_server_dir, args.out
        )


if __name__ == "__main__":
    main()
