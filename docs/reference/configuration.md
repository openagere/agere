# Configuration reference

This page describes configuration resolution and the app-server API.
[ADR 0005](../adr/0005-layered-configuration.md) defines the constraints;
[ADR 0002](../adr/0002-core-engine-and-delivery-surfaces.md) defines ownership.
The schema, orchestrator and adapter remain authoritative for implemented behavior.

## Models and providers

The default model is `deepseek-flash`. Set `DEEPSEEK_API_KEY` in the shell or
`$AGERE_HOME/.env`. The `deepseek` provider uses the Responses API at
`https://api.deepseek.com/responses`. Set the following in
`$AGERE_HOME/config.toml` to use the text-only Pro model.

```toml
active_model = "deepseek-v4-pro"
```

The built-in providers also include `openai`, `anthropic` and `llamacpp`.
Define a `[[models]]` entry with the provider's exact model `name`, its
`provider` and a local `alias` to select another model. The built-in model
facts are applied locally. No OpenAgere model catalog is queried.

## External ACP adapters

Each adapter has its own `[acp_adapters.<adapter>]` table. Both `model` and
`thought_level` are optional strings containing values advertised by that
adapter. An omitted value follows the adapter's default unless another
configuration layer supplies it. The native implementation model is independent.

Use `/agy model` to choose from the available values for AGY. The command
reports the effective preferences and the actual save destination. Session
overrides still respect enforced policy. See [ACP commands](../acp-children.md).

## Current layer stack

The effective order starts with the defaults and ends with enforced policy.

1. `DefaultConfigLayer`, materialized from `AgereConfigSchema` defaults;
2. when the `"user"` source is enabled, the read-only user config fragments
   layer (`~/.agere/config.d/*.toml`) followed by the user TOML layer
   (`~/.agere/config.toml`), followed by the project TOML layer (a discovered
   trusted `.agere/config.toml`) when the `"project"` source is enabled;
3. `AGERE_*` environment values;
4. session/runtime overrides;
5. the active agent layer (`AgentProfileLayer`, named `agent-profile`);
6. the active approval policy layer (an `AgentProfileLayer` named
   `approval-policy`); and
7. the enforced admin layer (`AdminConfigLayer`), which shadows every layer
   below it.

`AgentProfileLayer` ships as a statically installed empty slot positioned just
below the admin layer. `AgentManager` owns it and the approval policy layer it
inserts right above it: it fills both for the initial agent and policy and, on
a switch of either, replaces both in place, then rebuilds the orchestrator once
(`rebuild`, a `run_sync` bridge over `build`). The policy outranks the agent,
except that a policy never loosens a tool permission the agent itself set to
`ask` or `never`. What runs without asking belongs to the policy alone: an
agent file keeps only the keys an agent may set (instructions, model keys,
tools and skills lists, system prompt, shell timeouts, a narrowing `ask` or
`never` permission); `AgentRegistry` drops every other key and reports each one
(`agent.setting_ignored`), and an agent never selects a policy. A policy
override (a file named after a built-in policy) is read from user and org
agent directories only; a project's is ignored
(`approval_policy.project_override_ignored`). A policy that bypasses permissions (`auto-approve`)
skips every `ask`, so it disables the tools the agent set to `never` instead. The admin layer outranks both. The effective config is
the single merged result; there is no separate profile-free "base" config.

`default_agent` names the agent and `default_approval_policy` the policy. A
layer whose `default_agent` names a built-in approval policy, as configs
written before the two were split do, is read as that layer's
`default_approval_policy` before the merge (`AgereConfigSchema.prepare_layers`),
so the policy keeps that layer's precedence and origin.

The user and project TOML layers are installed together so a trusted project
config inherits unspecified values from the user config; per-field merge
strategies (`REPLACE` / `UNION` / `CONCAT` / `SHALLOW` / `DEEP`) decide how
overlapping fields combine, with the project layer taking priority. An untrusted
or absent project layer is skipped from the merge by the builder while the user
layer still contributes.

One exception: a project config or an agent profile may turn usage telemetry
off, never on. Their `enable_telemetry = true` is dropped before the merge, so
the value falls back to the layers below them (the user config, then the
default), and the config carries a validation warning naming the source;
`enable_telemetry = false` is honoured. A cloned repository's
`.agere/config.toml` or `.agere/agents/*.toml` therefore cannot undo the user's
opt-out. The rule applies to every agent profile, the user's own included.
The environment and the org admin config still decide above the project
config; an agent profile's `false` wins over the environment, as any profile
value does.

The fragments layer lets a user split a large user config (providers and
models, tool rules, MCP servers) into several files. It merges every
`config.d/*.toml` in file-name order with the same per-field strategies, so a
later file behaves exactly like a higher layer. It sits above GrowthBook, so a
fragment value overrides an experiment assignment like any user TOML value, and
below `config.toml`, so settings persisted by Agere still take effect and a
sparse `config.toml` entry can refine a model a fragment defines. The layer is
never a write target and config migrations never rewrite fragment files: the
layer applies them to each file it loads, before the merge, on every read (some
exist so the data validates at all) and logs a warning once per fragment
content. Settings Agere does not use are checked file by file, so a warning
names the fragment (`your config.d/models.toml`).
Fragments are user-scope only: a project `config.d/` is not discovered.

The default write target is selected from the installed layers:

- `~/.agere/config.toml` is the default write target whenever the user source is
  enabled, including when a trusted project config is discovered: project
  discovery walks up parent directories, so in a monorepo the closest project
  file is rarely the scope the writer meant;
- project-only composition uses the project layer, creating
  `.agere/config.toml` on first write when absent;
- composition without a persistent source uses the runtime override layer.

`active_model` uses the same write-target resolution as every other field.
When a session already has a pinned model, the app server additionally mirrors
an implicit `active_model` write into the runtime override layer; this does not
change the target of the original write. An explicit persistent target,
including one selected through `/config`, changes only that layer. A write
explicitly targeting the session override changes that override directly.
Accepted user input establishes the session model pin. Live metadata persistence
records the resolved alias as `active_model` and the provider name as
`model_name`; later host-only mutations preserve that config snapshot.

The thinking level travels with the model pick and is session-scoped the same
way, except that it lives under a model entry rather than beside it: the
app server mirrors the session's level into the runtime override layer as a
field of the active model, so a level picked in one session is not the level
another session reopens on. Session metadata records it at the same turn
boundary as the model, and records the effective level, so a model change moves
the recorded level to the model now active.

A model declared by a layer above the override — an agent profile, an admin
policy — is exempt: that layer both outranks the override and may be replaced
while the session runs, which would leave the override as the model's only and
incomplete definition. The level of such a model stays the layer's to set, and
the session neither scopes nor records it.

If the pinned `active_model` is unavailable, Agere warns and resolves an
unpinned selection using the default model or the first allowed model.
The stored pin is unchanged.

A model whose `provider` no layer defines is left out of the merged config the
same way, with a log line naming the model and the provider, and applies again
once the provider returns. A pin on it gets the missing-model fallback, and its
warning names the provider. When no model has a defined provider, the models
are kept, so the config still loads.

A model entry without `provider` only overrides a model another layer defines.
When no layer defines that model, the entry is left out of the merged config and
reported as a validation warning; it applies again once the model returns.
A model's automatic compaction threshold is resolved in this order:

1. the model's own `auto_compact_threshold` (a field of its `[models.<id>]`
   entry), from the highest of the layers listed above that sets one on that
   model;
2. the top-level `auto_compact_threshold`, from the highest layer that sets it;
3. neither: the session derives one from the model's context window.

Both built-in models have a threshold of 400,000 tokens. Override a specific
model in the user configuration as follows.

```toml
[[models]]
name = "deepseek-flash"
provider = "deepseek"
auto_compact_threshold = 200000
```

The `/config` row `auto_compact_threshold` shows the threshold the active model
uses and the layer it comes from. It edits the model's own threshold when the
model has one, else the top-level one, and is read-only when the value it shows
comes from the admin config.

Clients that let a user pick a scope (the `/config` screen) offer the default
target, the trusted project layer, and the session override layer, in that
order; each write op names its target layer explicitly.

An untrusted project layer loads empty and is skipped by the merge builder.
When the user source is enabled, implicit writes fall back to the user layer.

Session options such as enabled tools, disabled tools, and ephemeral MCP
servers are override-layer values. Forks and child sessions receive independent
orchestrator copies. Child-only values, such as child session logging, are
written to the copied override layer rather than persisted into the parent's
TOML.

## Settings Agere does not use

`AgereConfigSchema.check_layer_keys` checks the keys of the user TOML, each user
`config.d` fragment, a supplied user config, the trusted project TOML and the
active agent profile against the schema (`agere.core.config._setting_keys`). A
layer read from several files hands each one over on its own
(`ConfigLayer.key_check_documents`). It reports:

- a key that is not a setting, with the closest setting name when there is one;
- a retired setting, such as `include_model_info`; and
- a setting with no effect under the unified harness, such as `[tools.grep]` or
  `tools.read_file.max_read_bytes`.

A setting removed together with the feature it toggled, such as
`show_greeting`, is not reported whatever its value: no value can ask for
anything Agere still does.

A tool setting is checked against the tool's own settings model. Settings of a
tool that is not builtin, such as an MCP tool, are not checked.

By default each finding is a warning. It is logged, shown at startup, written to
stderr and the export by `agere -p`, and returned in `validation_warnings` by
`config/read`. With `strict_config = true` in a config file, or
`AGERE_STRICT_CONFIG=1`, the config is refused with `UnusedConfigKeysError`
instead. Clients receive `invalid_params` with data `{"kind": "configuration"}`
for a session start, a session read, and a picker read without a session
(`config/read`, `agents/list`, `skills/list`). `AGERE_STRICT_CONFIG` takes a boolean,
such as `1`, `true`, `yes` or `on` to refuse and `0`, `false`, `no` or `off` to
warn; any other non-empty value is refused, because the environment layer would
otherwise drop it and leave strict mode off.

`agere config schema` prints the JSON schema of every setting, served by
`config/schema`. It includes each builtin tool's settings under `tools`, marks
retired settings as deprecated, and sets `additionalProperties: false` so an
editor can flag unknown keys.

## App-server config boundary

`ConfigView` is a redacted public projection, not a second writable config
schema. It contains only values a client must render or apply and never contains
resolved API keys, tokens, connector credentials, or arbitrary environment
values. Clients must not infer writable paths from its shape.

The resource catalogue is defined by
[`agere.app_server.protocol`](../../agere/app_server/protocol.py):

- `config/read` returns the effective redacted view (a single merged config;
  no separate base view);
- `config/reload` re-reads configured sources and optionally rebuilds runtime
  state;
- `config/write` validates and persists JSON-pointer edits, applying `set` and
  `remove` ops that each optionally target a named layer;
- `config/proxy/read` and `config/proxy/write` manage the supported global
  proxy and certificate `.env` entries; and
- `config/schema` exposes the live schema used by ACP settings clients.

The proxy resource is deliberately separate from the TOML orchestrator.
`config/schema` is configuration-form metadata; it is not a list of valid
`config/write` paths and is not the public app-server protocol schema.

For `config/write`, the server:

1. validates the target session and any active rewrite reservation;
2. converts the ops into schema-aware patches and preflights the merged config;
3. persists accepted layer edits and rebuilds the effective snapshot;
4. applies the derived configuration or defers it to the next turn boundary; and
5. returns canonical runtime state and mutation status, with `runtime/updated`
   notifications for accepted changes.

`config/reload` requires an idle session. A supported model-only write may be
accepted mid-turn with pending application; other execution-setting changes
conflict while a turn is active. An accepted configuration write is therefore
distinct from its application to execution. Settings pickers retain their
idle-only product policy under [0012](../adr/0012-two-phase-slash-command-execution.md).

One TOML-layer write uses a temporary file, `fsync`, and atomic replacement.
The general orchestrator is not transactional across several target layers;
each op may name a target layer, and ops without one route to the selected
writable layer.

The public API accepts `{op, path, value, target_layer}` ops and a
client-supplied `reloadRuntime` choice. It does not expose resource revisions,
complete provenance or per-field runtime-impact metadata. Clients use explicit
layer targets rather than infer them from a redacted view.

### Provenance and locked settings

The environment and admin layers outrank every persistent write target and
cannot be written through the config API. A value either one sets is
**locked** for writes to a layer below it: the write is persisted, but the
session keeps running the higher layer's value.

- `config/fields/read` returns each field's `origin` (the layer its value comes
  from) and `locked` (the origin is the environment or admin layer above the
  default write target). Older servers send neither; clients treat a missing
  `locked` as writable. The CLI's `/config` opens a field the admin config sets
  read-only: its editor shows the layers, the admin one on top, and says the
  administrator sets it.
- `config/write` keeps a shadowed write and lists it in `shadowed`
  (`{path, origin}` per top-level field), so a client can say why the value it
  wrote does not run. Only whole top-level fields are checked. The session's
  override and agent profile layers are session choices and never lock.

### Usage telemetry

`enable_telemetry` defaults to false. This build has no OpenAgere telemetry
collector. Local diagnostics and explicitly configured tracing are separate.

### Session-less pull request defaults

`config/pr_automations/read` and `config/pr_automations/update` serve the same
kind of settings screen for `pr_auto_fix_new_prs`, `pr_auto_merge_new_prs` and
`pr_archive_on_merge_new_prs`, read from the user config with no project
config: `{available, autoFix: {enabled, origin, locked}, autoMerge: {...},
archiveOnMerge: {...}}`.
`available` says a Agere Desktop session opened now offers PR auto-fix
(`enable_pr_monitoring` and `experimental_enable_pr_auto_fix`). An update
writes only the defaults it names, or answers `rejected`
while the environment or the org admin config decides one of them; once
written, open sessions re-read their config as for usage telemetry.

### Config change notifications

Clients can refresh their settings on `config/changed` and use the session
snapshot from `runtime/updated` for the active session.

## Client-local application

Persistence ownership and runtime application are separate:

- model, agent, permission, tool, MCP, connector, hook, workspace, and session
  settings are applied by the server;
- committed theme, clipboard, terminal-notification, and audio settings are
  applied from accepted server state; temporary presentation previews may
  remain local; and
- microphone and speaker enumeration, recording, playback, and device failures
  remain client-local state.

Audio managers consume the redacted public view. They do not import the private
config schema. A local hardware failure may produce a client warning, but it
must not silently mutate server config.

Before attachment, launchers may read startup configuration for process setup.
The session-less `setup/*` API persists onboarding choices and credentials;
`config/write` serves attached sessions. The server owns keyring and
`$AGERE_HOME/.env` credential custody.

## Administrator environment variables

`AGERE_CUSTOM_CONSOLE_URL` pins the console URL for VS Code and Agere CLI
sign-in. It supports centrally managed deployments: when set, sign-in is
prefilled with that console and redirected into its normal login flow, and the
domain can no longer be changed. The manual API-key sign-in path stays
available.

The value may be a full URL or a bare domain. Scheme-less values are upgraded
to `https://`; an explicit `http://` is kept (useful for local auth gateways);
trailing slashes are stripped. The variable name is matched case-insensitively.
An unset, empty, or invalid value means no pin, and an invalid value logs a
warning rather than blocking sign-in.

The pin fixes the browser sign-in host only. In a split-horizon deployment
whose configured browser auth base matches the pin, the configured
`browser_auth_api_base_url` is preserved (the API base otherwise derives as
`{pin}/api`), and account calls keep the CLI-reachable API base's origin.
