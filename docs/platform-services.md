# OpenAgere services

[openagere.com](https://openagere.com) is the project website. It is not a
provider endpoint. Startup, plugin discovery and configuration reads do not
contact the website. Model calls, user-configured MCP servers, tools and
software update checks can still use the network.

## Current behavior

`initialize` returns `branding.website` and `capabilities.optionalServices`.
The app server owns the decision for each service. A client should show an
action only when its service is `ready`. The server checks the same state
before handling the corresponding registered RPC. An unknown RPC still returns
method-not-found. An unavailable operation returns `not_implemented`, and a
disabled one returns `forbidden`, with `service` and `state` in the error data.

| State | Meaning |
| --- | --- |
| `unavailable` | No implementation in this build |
| `disabled` | Feature switched off |
| `unconfigured` | A required endpoint or credential is missing |
| `ready` | Available to this client |
| `degraded` | Temporarily unable to serve requests |

The current build disables `cloud_projects`. The other services are unavailable.
These include `marketplace`, `registry_skills`, `account`, `model_catalog`,
`settings_sync`, `plugin_sync`, `remote_sessions`, `connectors`, `web_search`,
`voice`, `feedback` and `telemetry`. No project-level switch can turn them on.
Local project metadata, plugins, skills, hooks, agents and MCP are independent.

The settings screen hides voice and telemetry preferences until their services
are ready. Configuration files retain the user's preferences. A stored
preference cannot activate a service.

The CLI and ACP setup wizard can save a provider key without an account
service. The wizard only looks up tenant domains when the account service is
ready and the selected provider supports browser sign-in. A console URL in the
setup response alone never triggers an authenticated lookup.

## Switching providers

Agere replays reasoning text, opaque reasoning items and provider-specific
tool signatures only when the provider name, API format, base URL, project
and region match the original request. Models on the same route can share
this state. The route identifier stores a digest so it does not copy the URL
into session metadata. Changing an API key alone keeps the same route.

If the route changes or an imported message lacks this identifier, Agere
keeps the visible conversation and standard tool calls in the request and
omits the private fields. This check does not erase local session history.

## Local identifiers

Native plugins use `extensions["com.openagere.app"]` and the
`com.openagere.app/` directory. The OS keyring service is `com.openagere.app`.
Agere does not read, migrate or delete keys under other service names.
Set the provider key again if needed. Existing sessions and checkpoints that
depend on earlier action or image identifiers have no migration path.

## Adding a marketplace later

1. Publish the marketplace contract under a domain controlled by OpenAgere.
   Configure an explicit endpoint in user or administrator settings once it
   exists. Keep credentials separate from model and MCP credentials.
2. Implement catalog queries behind the app server. Keep the plugin source
   (`builtin`, `directory`, future `git` or `registry`) separate from its scope
   (`builtin`, `global`, `project`). Listing a package must not execute it.
3. Require explicit installation approval. Validate the manifest, archive
   paths and integrity before activation. Reuse local plugin discovery and
   permission checks. Keep installed local versions usable offline.
4. Register the RPCs and their service mapping in
   `agere/app_server/_optional_services.py`. Advertise readiness only after
   implementation, configuration and authorization are in place. Add tests
   for disabled calls, network failure, cancellation and offline startup.

Other integrations should follow the same availability checks. Put shared
remote caches in process services and keep session-specific data in the session.
No new managed setting or backend allowlist entry is required for this build.
