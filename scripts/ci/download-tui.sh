#!/usr/bin/env bash
set -euo pipefail

# openagere/agere-tui release assets. Verify before extracting.
version=v$(awk '$1 == "version" {print $2}' scripts/ci/tui.lock | tr -d '\r')
case "$1" in
  linux-x64)
    target=linux-x86_64 ;;
  darwin-arm64)
    target=macos-arm64 ;;
  win32-x64)
    target=windows-x86_64 ;;
  *) echo "No pinned TUI archive for $1" >&2; exit 1 ;;
esac

sha=$(tr -d '\r' < scripts/ci/tui.lock | awk -v target="$target" '$2 == target {print $1}')
[[ "$sha" =~ ^[a-f0-9]{64}$ ]] || { echo "Missing checksum for $version/$target" >&2; exit 1; }
name=agere-tui-$version-$target
asset=$name.tar.gz
if [[ "$1" == win32-* ]]; then asset=$name.zip; fi
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
curl -fsSL --retry 3 --max-time 180 "https://github.com/openagere/agere-tui/releases/download/$version/$asset" -o "$tmp/$asset"
(
  cd "$tmp"
  if command -v sha256sum >/dev/null; then
    echo "$sha  $asset" | sha256sum -c -
  else
    echo "$sha  $asset" | shasum -a 256 -c -
  fi
  if [[ "$asset" == *.zip ]]; then
    # The Windows runner's Git Bash has no unzip, and its GNU tar cannot read a
    # zip, so fall back to the Python that uv already provides there.
    if command -v unzip >/dev/null; then
      unzip -p "$asset" "$name/agere-tui.exe" > binary
    else
      uv run --no-project python -I - "$asset" binary "$name/agere-tui.exe" <<'PY'
import sys
import zipfile

with zipfile.ZipFile(sys.argv[1]) as archive, open(sys.argv[2], "wb") as out:
    out.write(archive.read(sys.argv[3]))
PY
    fi
  else
    tar -xOzf "$asset" "$name/agere-tui" > binary
  fi
  chmod +x binary
)
mkdir -p "$(dirname "$2")"
mv "$tmp/binary" "$2"
