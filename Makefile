# Agere helpers. The terminal UI lives in its own repository (openagere/agere-tui);
# point AGERE_TUI_DIR at a checkout of it (default: a sibling ../agere-tui).
AGERE_TUI_DIR ?= ../agere-tui
TUI_MANIFEST = --manifest-path $(AGERE_TUI_DIR)/Cargo.toml
ifeq ($(OS),Windows_NT)
EXE = .exe
endif
TUI_TARGET_DIR ?= $(shell cargo metadata --format-version 1 --no-deps $(TUI_MANIFEST) 2>/dev/null | sed -n 's/.*"target_directory":"\([^"]*\)".*/\1/p' | sed 's#\\\\#/#g')
TUI_BIN = $(TUI_TARGET_DIR)/release/agere-tui$(EXE)
VERSION = $(shell uv version --short 2>/dev/null)
export AGERE_APP_SERVER_CWD = .

# Local overrides
-include Makefile.local

.PHONY: help install start tui app-server npm test lint clean

help:           ## List the targets
	@grep -E '^[a-z_-]+:.*## ' $(MAKEFILE_LIST) | sed 's/:.*## /\t/'

install:        ## Sync the Python environment (app server + dev tools)
	uv sync --all-extras

tui:            ## Release build of agere-tui from $(AGERE_TUI_DIR)
	cargo build $(TUI_MANIFEST) --release --bin agere-tui

start: tui      ## Run agere from source: agere-tui over `uv run agere-app-server`
	AGERE_TUI_BIN="$(TUI_BIN)" uv run agere $(ARGS)

app-server:     ## Standalone agere-app-server (PyInstaller onedir in dist/agere-app-server-dir)
	bash ./scripts/ci/build-pyinstaller-binaries.sh agere-app-server.spec

NPM_PLATFORM = $(shell node -p 'process.platform+"-"+process.arch')
ifneq ($(filter npm npm-tui,$(MAKECMDGOALS)),)
ifneq ($(filter linux-x64 darwin-arm64 win32-x64,$(NPM_PLATFORM)),)
NPM_TUI = dist/tui/agere-tui$(EXE)
npm-tui:
	bash scripts/ci/download-tui.sh $(NPM_PLATFORM) $(NPM_TUI)
else
NPM_TUI = $(TUI_BIN)
npm-tui: tui
endif
endif
.PHONY: npm-tui

npm: npm-tui app-server ## npm tarballs of @openagere/agere for this machine, in dist/npm
	uv run --no-project python -I scripts/build_npm_package.py main --version $(VERSION) --out dist/npm
	uv run --no-project python -I scripts/build_npm_package.py platform --version $(VERSION) \
		--platform $(NPM_PLATFORM) \
		--tui "$(NPM_TUI)" --app-server-dir dist/agere-app-server-dir --out dist/npm

test:           ## Python test suite
	uv run pytest

lint:           ## Ruff and pyright
	uv run ruff check .
	uv run ruff format --check .
	uv run pyright

clean:
	rm -rf dist build .native-build/pyinstaller-work .native-build/pyinstaller-config
