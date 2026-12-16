#!/usr/bin/env bash
set -euo pipefail

if [ "$#" -eq 0 ]; then
  echo "Usage: $0 <pyinstaller-spec> [<pyinstaller-spec> ...]" >&2
  exit 2
fi

# AGERE_NO_INSTALL_PROJECT=1: a wheel is already pip-installed; any uv sync
# (plain or implicit via uv run) would prune it from the venv.
uv_run_args=(--no-dev --group build)
if [ "${AGERE_NO_INSTALL_PROJECT:-0}" = "1" ]; then
  uv_run_args+=(--no-sync)
else
  uv sync --no-dev --group build
fi

if [ -n "${AGERE_PYINSTALLER_WITH:-}" ]; then
  uv_run_args+=(--with "$AGERE_PYINSTALLER_WITH")
fi

# A fresh checkout stamps every file with now, which would always
# invalidate the cached TOCs; pin to a fixed epoch so they look current.
# The touches run in bash-built batches, not through find -exec or xargs:
# on the msys-based Windows agents those findutils exec paths compute
# their spawn against sysconf(_SC_ARG_MAX), the CD job environment leaves
# that below their floors, and they abort themselves
# (find: The environment is too large for exec(); xargs: assertion
# "bc_ctl.arg_max >= LINE_MAX"). Bash's own spawns carry the same
# environment without that math — every other command in this script
# (uv, cargo, PyInstaller) spawns through it — so the batched touch does
# too. Plain bash, no GNU-isms: the same loop runs on Linux, macOS and
# msys alike. 64 paths a batch, ~100 spawns on the ~6.5k-file tree.
if [ -n "${AGERE_PIN_MTIMES:-}" ]; then
  batch=()
  while IFS= read -r -d '' f; do
    batch+=("$f")
    if [ "${#batch[@]}" -eq 64 ]; then
      touch -t 202001010000 "${batch[@]}"
      batch=()
    fi
  done < <(find agere -type f -print0)
  if [ "${#batch[@]}" -gt 0 ]; then
    touch -t 202001010000 "${batch[@]}"
  fi
fi

# PyInstaller stages/codesigns collected binaries in a single platform-wide
# cache dir; concurrent builds race there, so each spec gets its own
# PYINSTALLER_CONFIG_DIR. AGERE_SERIAL_PYINSTALLER=1 keeps the old
# one-at-a-time behavior.
#
# PYTHONDONTWRITEBYTECODE: every spec imports the Unified Runtime package to
# probe it, which writes __pycache__/*.pyc.<random> temp files into the venv,
# while another spec's collect_all lists that same package as data. A temp
# name does not end in .pyc, so it gets collected, then vanishes before
# PyInstaller copies it ("Unable to find ... .pyc.<n>"). PyInstaller compiles
# the bytecode it bundles itself, so the venv never needs these files.
pids=()
specs=("$@")
run_spec() {
  local spec="$1"
  mkdir -p ".native-build/pyinstaller-work/${spec%.spec}"
  PYTHONDONTWRITEBYTECODE=1 \
    PYINSTALLER_CONFIG_DIR="$PWD/.native-build/pyinstaller-config/${spec%.spec}" \
    uv run "${uv_run_args[@]}" pyinstaller \
    --workpath ".native-build/pyinstaller-work/${spec%.spec}" \
    "${spec}"
}
if [ "${AGERE_SERIAL_PYINSTALLER:-0}" = "1" ]; then
  for spec in "${specs[@]}"; do
    run_spec "$spec"
  done
else
  for spec in "${specs[@]}"; do
    run_spec "$spec" &
    pids+=("$!")
  done
  failed=0
  for pid in "${pids[@]}"; do
    if ! wait "$pid"; then
      failed=1
    fi
  done
  if [ "$failed" -ne 0 ]; then
    echo "At least one pyinstaller build failed" >&2
    exit 1
  fi
fi
