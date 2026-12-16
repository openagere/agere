# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.0.1] - 2026-12-15

### Added

- First Agere release: the `agere-app-server` Python app server over the Unified Harness, and the external `agere-tui` terminal UI.
- `npm install -g @openagere/agere` installs a standalone `agere` command with no Python or Rust needed: each platform package bundles the `agere-tui` binary and a frozen `agere-app-server`.
- User configuration lives in `~/.agere` (override with `AGERE_HOME`), and project configuration in `.agere/` at the project root.
- The welcome banner shows Agere's animated braille puppy.
