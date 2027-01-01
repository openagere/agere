# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.1.1] - 2027-01-01

### Changed

- Local-first DeepSeek defaults, optional platform services gating (including `platformCredentials/headers` and `agerebot/*`), explicit CLI `cliAuthMechanism` (`"api_key"`) in `initialize`, and cross-platform perf checks.
- `scripts/ci/tui.lock` remains on `v0.1.0` until `agere-tui` publishes `v0.1.1`.

### Fixed

- Provider replay-scope isolation in the generic harness adapter execution path.

## [0.1.0] - 2026-12-30

### Changed

- The project version and the `agere-tui` pin move to `v0.1.0` (`d311f06`), unifying ACP rail/child session views, incremental transcript reconciliation, approval folding, and failure-first tool groups. Its core CLI surface is unchanged, so the command reference still holds.

### Added

- Supervised ACP child-agent orchestration, native main handoff receipts, launcher-bound session approvals, and plugin planning commands.
- Updated architecture, ACP child-session, plugin/skill, and approval/security documentation under `docs/`.

## [0.0.9] - 2026-12-27

### Changed

- The project version and the `agere-tui` pin move to `v0.0.9` (`ab02197`), which reports live agent status on the loading line, tool groups and tasks, keeps animations running while the terminal is unfocused, and polishes the popups, CJK wrapping and the rail. Its CLI surface is unchanged, so the command reference still holds.

## [0.0.8] - 2026-12-23

### Changed

- The project version and the `agere-tui` pin move to `v0.0.8` (`c58b5b2`), whose chat code blocks drop their borders and language labels and whose code fence selection copies the fenced code again. Its CLI surface is unchanged, so the command reference still holds.

## [0.0.7] - 2026-12-23

### Changed

- The project version and the `agere-tui` pin move to `v0.0.7` (`d9d591b`), whose footer and details show the selected subagent's usage. Its CLI surface is unchanged, so the command reference still holds.

## [0.0.6] - 2026-12-23

### Changed

- The project version and the `agere-tui` pin move to `v0.0.6` (`ee03e42`), whose footer shows the session's token usage and cache hit rate. Its CLI surface is unchanged, so the command reference still holds.

## [0.0.5] - 2026-12-23

### Changed

- The project version now follows the pinned `agere-tui` release, `v0.0.5` (`d205369`).

### Added

- The pinned `agere-tui` gains the `/usage`, `/scratchpad` and `/btw` slash commands.
- The config orchestrator reads the MDM-deployed local managed TOML as its own layer, and the harness files manager picks up a read-only managed hooks file and drop-in dir. Symlinked, junctioned and user-replaceable Windows managed paths are refused, and a managed `allowed_models` fails closed.
- The `attach_pull_request` and `detach_pull_request` tools manage a session's pull request list, and the `artifacts/dismissed` notification reports an artifact that left the session.
- The app server gains `commands/list`, `diagnostics/logLevel/read` and `diagnostics/logLevel/write`, and `session/clientLoss/update` for the shared server's keep-running switch.
- Approval decisions carry `allow_outside_default_scope`, and approval callbacks carry the resolved path and whether it sits outside the default scope.
- Every npm package and the PyInstaller bundle ship `NOTICE` alongside `LICENSE`; `NOTICE` states what Agere changes in Mistral Vibe.
- Port of Vibe 3.2.7 harness, session and ACP updates, with the Chinese Harness guide under `docs/harness-guide/`.

### Fixed

- An MCP app request is no longer refused as changed when the app server's folder differs from the session's: the check reads the catalog with the session's stdio defaults.
- Session store temporaries use short random names, so a session stored deep in a Windows profile no longer fails with `ENOENT`.
- The release workflows wait for the published npm versions before verifying the install, and `download-tui.sh` extracts the Windows TUI zip without `unzip`.

## [0.0.1] - 2026-12-15

### Added

- First Agere release: the `agere-app-server` Python app server over the Unified Harness, and the external `agere-tui` terminal UI.
- `npm install -g @openagere/agere` installs a standalone `agere` command with no Python or Rust needed: each platform package bundles the `agere-tui` binary and a frozen `agere-app-server`.
- User configuration lives in `~/.agere` (override with `AGERE_HOME`), and project configuration in `.agere/` at the project root.
- The welcome banner shows Agere's animated braille puppy.
