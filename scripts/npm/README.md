# Agere

Agere is a CLI coding assistant: a terminal UI over a local app server.

```sh
npm install -g @openagere/agere
agere
```

The package bundles the `agere-tui` terminal UI and a standalone
`agere-app-server`, so no Python or uv installation is needed. npm installs
only the binaries for your platform (Linux, macOS and Windows on x64 and arm64).

Run `agere --version` for the installed npm package and `agere --tui-version`
for its terminal UI. They have independent release schedules.

Interactive launches without arguments use the TUI's cached
`enable_update_checks` setting. When enabled, Agere prompts with the last
cached newer stable version on launch (like Codex) and refreshes the cache
from npm in the background whenever it is missing or older than 20 hours.
The prompt offers three choices: update now, skip, or skip until the next
version. Choosing update now runs `npm install -g @openagere/agere@latest`
and exits so you can restart `agere`. No upgrade runs without confirmation.
Set `AGERE_NO_UPDATE_CHECK=1` to skip the check immediately, or set
`enable_update_checks = false` in `config.toml` for subsequent launches.

- User configuration lives in `~/.agere/` (`config.toml`, sessions, skills);
  set `AGERE_HOME` to move it.
- Project configuration lives in `.agere/` at the root of a project.
- `agere --help` lists the command-line options.

Source and issues: https://github.com/openagere/agere

Licensed under the Apache License, Version 2.0. `NOTICE` in this package holds
the third-party notices and the changes Agere makes to
[Mistral Vibe](https://github.com/mistralai/mistral-vibe), Copyright Mistral AI,
from which Agere is derived.
