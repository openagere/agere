# [Agere](https://openagere.com)

Open-source CLI coding agent: the [`agere-tui`](https://github.com/openagere/agere-tui)
terminal UI over a local Python app server built on the Unified Harness.

## Install

```sh
npm install -g @openagere/agere
agere
```

Set `DEEPSEEK_API_KEY` in your shell or `~/.agere/.env` before the first
model request. Agere defaults to `deepseek-flash`. You can select
`deepseek-v4-pro` or [configure another provider](docs/reference/configuration.md).
Sessions and plugins stay local. Model requests go to the configured provider.
No OpenAgere sign-in is required. See [optional services](docs/platform-services.md).

The npm package bundles `agere-tui` and a standalone `agere-app-server` for
Linux, macOS and Windows (x64 and arm64). It requires Node.js 18+.
See [npm installation and updates](scripts/npm/README.md).

- User configuration lives in `~/.agere/` (`config.toml`, sessions, skills);
  set `AGERE_HOME` to move it.
- Project configuration lives in `.agere/` at the root of a project.
- `agere --help` lists the options.

## Run from source

Requires [uv](https://docs.astral.sh/uv/) and [Rust](https://rustup.rs), with
`openagere/agere-tui` checked out next to this repository (`../agere-tui`):

```sh
uv sync --all-extras
make start            # builds agere-tui, then runs it over `uv run agere-app-server`
```

Entry points:

- `uv run agere` — launches `agere-tui` (set `AGERE_TUI_BIN` to pick a binary)
- `uv run agere-app-server` — the app server the terminal UI talks to
- `uv run agere-acp` — Agent Client Protocol stdio bridge

Standalone builds:

- `make app-server` — PyInstaller onedir in `dist/agere-app-server-dir/`
- `make npm` — npm tarballs for this machine in `dist/npm/`

The [npm workflow](.github/workflows/release-npm.yml) reads the Agere
version from `pyproject.toml` and the independent GitHub TUI release from
[`scripts/ci/tui.lock`](scripts/ci/tui.lock). Update its version, commit
and archive SHA-256 values together. CI builds from that commit when a
release archive is unavailable for a target or incompatible with manylinux.

See [CONTRIBUTING.md](CONTRIBUTING.md) and [AGENTS.md](AGENTS.md).

## License

Licensed under the [Apache License, Version 2.0](LICENSE). [NOTICE](NOTICE) holds
the third-party notices and the changes Agere makes to
[Mistral Vibe](https://github.com/mistralai/mistral-vibe), Copyright Mistral AI,
from which Agere is derived.
