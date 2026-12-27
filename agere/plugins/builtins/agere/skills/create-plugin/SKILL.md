---
name: create-plugin
description: Create a Agere plugin package — the Agent Plugins 1.0 format with optional Agere extensions for skills, MCP servers, hooks, knowledge, agents, libraries, and connectors. Use when the user wants to create, scaffold, or author a plugin for Agere.
---

# Create a Agere Plugin

A plugin is a directory containing a `plugin.json` manifest (Agent Plugins 1.0
schema) plus optional component directories and config files. Agere discovers
plugins under `.agere/plugins/` (project scope, requires trusted folder) and
`~/.agere/plugins/` (user global).

## Plugin discovery locations

| Scope | Path | When |
|---|---|---|
| Project | `<project>/.agere/plugins/<name>/` | trusted folder only |
| User global | `~/.agere/plugins/<name>/` | always |

Each subdirectory under a plugins root is one plugin package. The first match
wins: project plugins take precedence over user plugins with the same name.

## Plugin directory structure

```
my-plugin/
  plugin.json                 # required — Agent Plugins 1.0 manifest
  mcp.json                    # optional — MCP server definitions
  libraries.json              # optional — Node/Python library dependencies
  connectors.json             # optional — managed connector requirements
  commands/                   # optional — list each file in the Agere extension
    review.json
  skills/                     # optional — one subdirectory per skill
    my-skill/
      SKILL.md
  ai.agere.app/            # optional — Agere-specific extensions
    hooks.toml                # Agere extension only
    knowledge/                # one subdirectory per knowledge folder
      topic-name/
        KNOWLEDGE.md
    agents/                   # one .toml per subagent
      researcher.toml
    INSTRUCTIONS.md           # optional plugin-wide instructions (not loaded)
```

## Step 1 — plugin.json (required)

The manifest is a JSON file with `$schema` and `name` as required fields.

```json
{
  "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
  "name": "my-plugin",
  "version": "1.0.0",
  "description": "What this plugin provides.",
  "author": {
    "name": "Author Name",
    "email": "author@example.com",
    "url": "https://example.com"
  },
  "homepage": "https://example.com/my-plugin",
  "repository": "https://github.com/example/my-plugin",
  "license": "MIT",
  "keywords": ["productivity", "finance"],
  "extensions": {}
}
```

Rules:
- `name` must match `^[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?$` (1-64 chars), no `--`
  or `..`.
- `$schema` must be exactly
  `https://agent-plugins.org/schemas/1.0.0/plugin.schema.json`. Any other
  schema URL produces a fatal `plugin.schema.version_unsupported` error.
- Agent Plugins 1.0 defines no other top-level fields. Agere ignores one with a
  `plugin.manifest.unknown_field` warning and loads the rest; put Agere settings
  in the `ai.agere.app` extension instead.

## Step 2 — Agere extension (optional)

To use Agere-specific components (commands, hooks, knowledge, agents, libraries,
connectors), add an `ai.agere.app` extension to `plugin.json`:

```json
{
  "extensions": {
    "ai.agere.app": {
      "schemaVersion": 1,
      "displayName": "My Plugin",
      "commands": ["commands/review.json"],
      "toolNamespace": "myPlugin",
      "toolOverrides": {
        "lookup": {
          "name": "search",
          "exposure": "direct_and_programmatic"
        }
      }
    }
  }
}
```

Without this extension, Agere only loads `plugin.json`, `skills/`, and
`mcp.json`. The `toolNamespace` defaults to a TypeScript identifier derived
from the plugin name. It must not be one of the reserved namespaces:
`file_system`, `self`, `process`, `skill`, `subagent`, `agere`.

`agere` is reserved for built-in plugins shipped with the CLI; user plugins
must choose a different namespace.

`displayName` is an optional title of 1 to 100 characters; the plugin `name`
stays its identity.

`toolOverrides` rename or restrict tool exposure. Each key matches a discovered
tool name from MCP servers or connectors. `exposure` is one of
`programmatic`, `direct`, or `direct_and_programmatic`.

Agere ignores a key the extension's schema does not define, with a
`plugin.extension.unknown_field` warning, and keeps the rest of the extension.
Command files and their list are checked separately. An invalid value for
another defined key drops the whole extension, and with it the
plugin's commands, hooks, knowledge, agents, libraries, and connectors.

### Slash commands (optional)

List each `commands/<name>.json` file under `extensions["ai.agere.app"].commands`.
No skill is required. For example, `commands/review.json` can provide both
`/review` and `/review staged` with this definition.

```json
{
  "name": "review",
  "description": "Review changes",
  "argumentHint": "[scope]",
  "action": {"type": "prompt", "text": "Review the requested changes for regressions."},
  "subcommands": [
    {
      "name": "staged",
      "description": "Check staged changes",
      "action": {"type": "prompt", "text": "Review only staged changes."}
    }
  ]
}
```

Use lowercase kebab-case names starting with a letter (max 32 characters).
Match the root to its filename. Each description is required (max 120 characters).
A root may omit its action when it has subcommands. Children must have an
action and cannot nest. For a root with both, use `/review -- src/` to pass
arguments to the default action. Keep each file within 64 KiB and the entire
plugin within 32 rows including group names. Built-ins and existing skills
take priority. Two plugins claiming the same root disable that command group.
The session catalogue holds 512 rows. A `plugin.command.limit` warning
identifies each group skipped when too few slots remain.

- `prompt` supplies `text` for the current request. `skill` takes a local `name`
  of a user-invocable skill from this plugin.
- `view` renders a read-only Markdown `body` under a `title`.
- `tool` supplies `server` (local MCP ID), `tool` and optional fixed `arguments`.
  A JSON object after the command can add keys. Each tool must be available
  to apps, owned by this plugin and allowed by policy.
- `workflow` runs one to eight `tool` actions in `steps` in order, stopping at
  the first error. Earlier steps may already have taken effect.

Only prompt, skill and tool accept `argumentHint` (max 64 characters) and
`required` (boolean). Use `/reload-plugins` in the CLI after editing.

## Step 3 — Skills (optional)

Place skills under `skills/` — one subdirectory per skill, each containing a
`SKILL.md`. The skill name in `SKILL.md` frontmatter must match the directory
name.

```
skills/
  format-reports/
    SKILL.md
```

Skills follow the standard SKILL.md format with YAML frontmatter (`name`,
`description`, `user-invocable`, `allowed-tools`). Plugin skills are named
`<plugin-name>:<skill-name>` at runtime, with the plugin's name as written (for
example `my-plugin:review`). Only tools use the `toolNamespace`.

## Step 4 — MCP servers (optional)

Define MCP servers in `mcp.json`. Three transport types are supported:

```json
{
  "$schema": "https://agent-plugins.org/schemas/1.0.0/mcp.schema.json",
  "mcpServers": {
    "lookup": {
      "type": "stdio",
      "command": "node",
      "args": ["${PLUGIN_ROOT}/server/index.js"],
      "env": {
        "DEBUG": "true"
      },
      "cwd": "."
    },
    "remote-api": {
      "type": "streamable-http",
      "url": "https://api.example.com/mcp",
      "headers": {
        "X-Custom-Header": "value"
      }
    }
  }
}
```

Rules:
- `command`, `args`, and `env` values support `${PLUGIN_ROOT}` and
  `${PLUGIN_DATA}` variable expansion.
- `PLUGIN_ROOT` and `PLUGIN_DATA` are also injected automatically into `env`;
  do not set them yourself (rejected with an error).
- `env` variable names `PLUGIN_ROOT` and `PLUGIN_DATA` are reserved.
- `cwd` of `.` means the plugin root.
- `streamable-http` servers support static `headers` only; use OAuth at the
  Agere config level for authenticated remote servers.
- `sse` transport is detected but not supported — it produces a diagnostic.
- The `command` for stdio servers is resolved relative to the plugin root
  when it is a bare filename; absolute paths are used as-is.

## Step 5 — Hooks (optional, Agere extension only)

Place hooks in `ai.agere.app/hooks.toml`. Format is identical to the Agere
hooks.toml format, but hooks run in the plugin root directory with
`PLUGIN_ROOT` and `PLUGIN_DATA` in the environment. The session folder is the
`cwd` field of the JSON the hook reads on stdin: read it to act on the user's
project.

As for MCP servers, the plugin root is the session's read-only copy of the
plugin, so editing the installed plugin does not change a running session, and
`PLUGIN_DATA` is the plugin's own data folder, shared with its MCP servers.
It is kept between sessions, restarts and updates of the plugin, and sessions
running at the same time share it. It belongs to the plugin's install path:
moving the plugin's folder starts it with an empty one. Write state to
`PLUGIN_DATA`, never next to the hook script.

```toml
[[hooks]]
name = "guard-lookup"
type = "pre_tool"
match = "myPlugin.lookup"
command = "python guard.py"
strict = true

[[hooks]]
name = "post-agent-lint"
type = "post_agent"
command = "python lint_session.py"   # reads `cwd` from stdin, then lints it
```

Plugin hooks run after the project's own `hooks.toml` and before the user's
`~/.agere/hooks.toml` (project plugins), or after it (user plugins).

Limits:
- Maximum 128 hooks per plugin.
- File size limit: 64 KB.
- Hook names must be unique within the plugin. Runtime names are prefixed as
  `<plugin-name>:<hook-name>`.

## Step 6 — Knowledge (optional, Agere extension only)

Place knowledge folders under `ai.agere.app/knowledge/`. Each folder
contains a `KNOWLEDGE.md` with YAML frontmatter:

```
ai.agere.app/
  knowledge/
    accounting-policy/
      KNOWLEDGE.md
      reference.md
```

`KNOWLEDGE.md` frontmatter:

```yaml
---
name: accounting-policy
description: How revenue is recognized and reported.
display_name: Accounting Policy
icon: book
---
```

Rules:
- `name` must match the directory name (`^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$`).
- `description` is 5-300 characters.
- Maximum 100 knowledge folders per plugin.
- `KNOWLEDGE.md` entrypoint limit: 256 KB.
- No symbolic links inside knowledge directories.
- Knowledge is named `<plugin-name>:<name>`.

## Step 7 — Agents (optional, Agere extension only)

Place subagent definitions under `ai.agere.app/agents/`. Each `.toml` file
defines one subagent:

```
ai.agere.app/
  agents/
    researcher.toml
```

`researcher.toml`:

```toml
schemaVersion = 1
agentType = "subagent"
displayName = "Researcher"
description = "Searches the knowledge base and summarizes findings."
safety = "safe"
activeModel = "mistral-large-4-0"
instructions = "You are a research assistant."

enabledTools = ["read_file", "grep"]
disabledTools = ["bash"]

[tools.bash]
permission = "never"
allowlist = ["ls"]
denylist = ["rm"]
```

Rules:
- `schemaVersion` must be 1.
- `agentType` must be `"subagent"` (the only supported type).
- Filename must be lowercase kebab-case (`^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$`).
- `safety` is one of `"safe"`, `"neutral"`, `"destructive"`, `"yolo"`.
- Maximum 128 agents per plugin, 64 KB per file.
- Tool lists cannot contain duplicates or empty names.
- Agent names are `<plugin-name>:<filename-stem>`.

## Step 8 — Libraries (optional, Agere extension only)

Declare Node and Python library dependencies in `libraries.json`:

```json
{
  "schemaVersion": 1,
  "node": {
    "@productivity/finance": "./node/finance",
    "lodash": "./node/lodash"
  },
  "python": {
    "agere_finance": "./python/agere_finance",
    "utils": "./python/utils.py"
  }
}
```

Rules:
- Node aliases must match `^(?:@[a-z0-9][a-z0-9._-]*/)?[a-z0-9][a-z0-9._-]*$`
  (max 214 chars).
- Python aliases must match `^[A-Za-z_][A-Za-z0-9_]*$` (max 128 chars).
- Source paths are relative to the plugin root, using forward slashes only.
  No `..` or absolute paths.
- Python library sources can be a directory (package) or a single `.py` file.
- Node library sources must be directories.
- No symbolic links inside library directories.
- Library aliases that collide across plugins are all dropped.
- Maximum 128 entries per language.

## Step 9 — Connectors (optional, Agere extension only)

Declare required managed connectors in `connectors.json`:

```json
{
  "schemaVersion": 1,
  "connectors": [
    {
      "id": "github",
      "tools": ["create_issue", "list_issues"]
    },
    {
      "id": "linear",
      "tools": ["create_issue"]
    }
  ]
}
```

Rules:
- Connector IDs must be unique within the plugin.
- Tool names per connector must be unique, 1-256 characters.
- Maximum 128 connector requirements.
- A connector requirement is a declaration: it appears whether or not the
  account has the connector. Availability is reported as a diagnostic.

## Diagnostic codes

When a plugin fails to load or has issues, Agere emits typed diagnostics. The
most common ones:

| Code | Fatal | Meaning |
|---|---|---|
| `plugin.manifest.invalid` | yes | `plugin.json` missing, unreadable, or invalid |
| `plugin.schema.version_unsupported` | yes | unsupported schema version |
| `plugin.compatibility.format_unrecognized` | yes | no supported manifest found |
| `plugin.namespace.reserved` | yes | namespace is reserved |
| `plugin.namespace.collision` | yes | two plugins claim one namespace |
| `plugin.name.collision` | yes | two plugins share a name at the same scope |
| `plugin.path.outside_root` | yes | a declared path escapes the plugin root |
| `plugin.manifest.unknown_field` | no | `plugin.json` has a field Agent Plugins 1.0 does not define; it is ignored |
| `plugin.extension.unknown_field` | no | the `ai.agere.app` extension has a key its schema does not define; it is ignored |
| `plugin.command.invalid` | no | Check the command list, file path, name and action schema |
| `plugin.skill.invalid` | no | one `SKILL.md` failed to parse |
| `plugin.hooks.invalid` | no | one hook entry failed validation |
| `plugin.knowledge.invalid` | no | one knowledge folder failed validation |
| `plugin.agent.invalid` | no | one agent document failed validation |
| `plugin.libraries.invalid` | no | `libraries.json` failed to load |
| `plugin.library.invalid` | no | one library path is invalid |
| `plugin.library.alias_collision` | no | library alias shared across plugins |
| `plugin.connectors.invalid` | no | `connectors.json` failed to load |
| `plugin.mcp.connection_failed` | no | an MCP server did not answer |
| `plugin.mcp.authorization_required` | no | an MCP server needs authorization |
| `plugin.tool_override.unused` | no | a `toolOverrides` key matched no tool |

Fatal diagnostics drop the entire plugin. Non-fatal diagnostics drop only the
offending component; the rest of the plugin survives.

## Compatibility with other plugin formats

Agere also detects and adapts plugins authored for other agents:

| Format | Marker | Adapted as |
|---|---|---|
| Claude Code | `.claude-plugin/plugin.json` | skills, MCP servers, hooks |
| Codex | `.codex-plugin/plugin.json` | skills, MCP servers |
| Kimi Code | `kimi.plugin.json` or `.kimi-plugin/plugin.json` | skills, MCP servers, hooks |
| OpenCode | `.opencode/` directory | skills only (executable modules unsupported) |

Native Agent Plugins 1.0 (a valid `plugin.json` with the correct `$schema`)
always takes precedence. A folder with markers for several foreign formats
loads as the first one in the table order above (Claude Code, Codex, Kimi Code,
OpenCode); `/plugins` shows the format used in the plugin's detail.

When creating a new plugin, always use the native Agent Plugins 1.0 format.

## Workflow

1. Determine the plugin name, scope (project vs user global), and which
   components the user needs.
2. Create the directory at `.agere/plugins/<name>/` (project) or
   `~/.agere/plugins/<name>/` (user).
3. Write `plugin.json` with the required `$schema` and `name` fields.
4. Add the `ai.agere.app` extension to `plugin.json` if any Agere-specific
   components (hooks, knowledge, agents, libraries, connectors) are needed.
5. Add component directories and files per the instructions above.
6. Tell the user to run `/reload` to pick up the new plugin without
   restarting.
