# Home Assistant Add-on: MCP Server

[![Latest release][release-badge]][releases]
[![License: MIT][license-badge]][license]
[![Supports aarch64][aarch64-badge]](#requirements)
[![Supports amd64][amd64-badge]](#requirements)
[![CI][ci-badge]][ci]

**Give an AI assistant the same reach over Home Assistant that you have.**

This add-on turns the complete Home Assistant **REST API**, **WebSocket API** and
**Supervisor API** into [Model Context Protocol][mcp] tools, served over HTTP from
the machine Home Assistant already runs on. An MCP client — Claude, or any other —
can then read state, history and long-term statistics, find and call any action,
create and edit automations and see why they did what they did, search entities and
what uses them, set up integrations and change their options through the same dialogs
the UI uses, work through repairs and updates, edit registries, dashboards, blueprints
and YAML files with a backup of every change, read the logs, and manage add-ons and
Home Assistant's own backups.

[![Open your Home Assistant instance and show the add add-on repository dialog with a specific repository URL pre-filled.][repo-badge]][repo-link]

---

## Why not the built-in `mcp_server` integration?

Home Assistant ships an MCP server integration. It is a good fit for voice-style
requests and a deliberately narrow one. This add-on solves a different problem.

| | Built-in `mcp_server` | This add-on |
|---|---|---|
| Entities visible | only those exposed to Assist | every entity, always |
| Actions (services) | the Assist intent set | every action in every domain, searchable with its fields |
| Create or edit automations, scripts, scenes, helpers | no | yes, validated and reviewed |
| Why an automation did what it did (traces) | no | yes, step by step |
| Registries (entities, devices, areas, floors, labels, categories) | read only, partly | read and change |
| Set up integrations, change their options, fix repairs | no | yes, through the UI's own flows |
| Updates, Home Assistant backups, system health | no | yes |
| Dashboards, blueprints, energy settings, YAML files | no | yes, each change backed up |
| Read core / host / Supervisor logs | no | yes |
| Manage add-ons and the host | no | yes |
| Prompts and resources | prompts | prompts, resources and completion |
| Arbitrary REST / WebSocket calls | no | yes |
| Runs when your laptop is closed | n/a | yes — it lives on the HA machine |

The short version: the built-in integration is designed to let an assistant *operate*
your home. This add-on is designed to let an assistant *work on* it — diagnose it,
refactor it, and build it out. That is a much larger grant of authority, which is why
[security](#security) is not an afterthought below.

## Highlights

- **Installs in seconds.** Prebuilt `aarch64` and `amd64` images, published to GHCR by
  CI for every released version. Nothing compiles on your Raspberry Pi, and every
  installation of a given version is provably the same code.
- **It sets itself up.** Start it and open **OPEN WEB UI**: the endpoint, the token
  behind a *Show secrets* toggle with a copy button, a ready-made command for Claude
  Code, a ready-made JSON configuration for everything else, and the live tool list.
  No token to invent, no documentation to read first.
- **40 tools** covering state, search, history, statistics, logbook, actions and their
  fields, templates and condition tests, automation traces, config, blueprints, YAML
  files, dashboards, registries, integrations and their setup flows, repairs, updates,
  Home Assistant backups, system health and the database, energy settings, Assist,
  the Marketplace, calendars, to-do lists, logs, cameras, add-ons and raw API access.
- **Prompts and resources.** Ready-made tasks (`diagnose`, `debug_automation`,
  `create_automation`, `cleanup`, …) appear as slash commands; the overview, repairs,
  an entity, an automation or a file can be attached as a resource, with completion
  of their names.
- **Every change can be undone.** Overwriting or deleting an automation, a script, a
  dashboard, a registry entry, a blueprint, the energy settings, an add-on's options
  or a file first keeps the previous version in `share/ha-mcp/backups`, and refuses to
  go ahead when it cannot. YAML is checked before it is written, and a
  restart is refused while the configuration check fails.
- **A read-only token**, optionally, for clients that should look but not touch.
- **No long-lived access token.** The add-on authenticates to Home Assistant with the
  `SUPERVISOR_TOKEN` the Supervisor injects into the container. That token is managed
  and rotated by the Supervisor and never appears in a configuration file.
- **Two MCP transports**: stateless streamable HTTP on `/mcp`, and the older SSE
  transport on `/sse`, because clients differ in what they support.
- **Binary data is handled honestly.** An MCP response is text, so a backup or a camera
  snapshot cannot travel inside one. Those land in the `share` folder and the tool
  returns the path. Over-long text responses are written there too rather than being
  silently cut into unparseable JSON.
- **Self-healing.** A Docker `HEALTHCHECK` polls `/health`; a container that stops
  answering is restarted.
- **One file, two dependencies.** `server.py` plus `websockets` and `pyyaml`. Nothing
  to audit but the thing itself.

## Requirements

- A **Home Assistant OS** or **Home Assistant Supervised** installation. The add-on
  needs the Supervisor; it will not run on Home Assistant Container or Core.
- Architecture `aarch64` (Raspberry Pi 4/5 and most ARM hardware) or `amd64`. Those
  are the two Home Assistant still supports; `armv7` and `i386` were dropped in Home
  Assistant 2025.12.
- An MCP client that can reach the Home Assistant machine over HTTP.

## Installation

1. Add this repository to your Home Assistant instance — click the badge above, or go
   to **Settings → Add-ons → Add-on Store → ⋮ → Repositories** and add:

   ```text
   https://github.com/MatthiasVanDE/hassio-mcp-server
   ```

2. Find **MCP Server (Home Assistant API)** in the store and click **Install**. A
   prebuilt image is pulled; it takes seconds, and nothing is compiled on your machine.
3. **Start** it. There is nothing to configure first: with no `token` set, the add-on
   generates one, keeps it across restarts and updates, and prints it in the **Log**
   tab. A healthy start looks like this:

   ```text
   [09:12:04] INFO    No token was configured, so one was generated for you:
   [09:12:04] INFO        3f7c…
   [09:12:04] INFO    connection to Home Assistant: HTTP 200 {'message': 'API running.'}
   [09:12:04] INFO    time zone: Europe/Brussels (from Home Assistant)
   [09:12:04] INFO    clients should connect to http://192.168.0.16:8099/mcp
   [09:12:04] INFO    file access to the configuration directory: read_only
   [09:12:04] INFO    40 tools available on port 8099 (/mcp, /sse, /health)
   [09:12:04] INFO    add-on page on ingress port 8098
   ```

4. Click **OPEN WEB UI**. The page shows the endpoint and the token with copy buttons,
   and a configuration you can paste straight into your client. Prefer to choose the
   token yourself? Set `token` in the **Configuration** tab and restart; it wins over
   the generated one.

Full option reference, tool-by-tool documentation and troubleshooting live in
**[`ha_mcp_server/DOCS.md`](ha_mcp_server/DOCS.md)**, which is also shown on the
add-on's Documentation tab once installed.

## Connecting a client

**The add-on's own page has all of this filled in for you**, with your address and
your token: click **OPEN WEB UI** on the add-on. (Flip **Show in sidebar** on the same
page and it gets a permanent sidebar entry.) What follows is the same thing, spelled
out.

The endpoint is `http://<home-assistant-host>:8099/mcp`, with your token in an
`Authorization: Bearer` header.

### Claude Code

```bash
claude mcp add --transport http home-assistant \
  http://homeassistant.local:8099/mcp \
  --header "Authorization: Bearer YOUR_TOKEN"
```

### Claude Desktop, and any client that only speaks stdio

Bridge with [`mcp-remote`][mcp-remote]. In `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "home-assistant": {
      "command": "npx",
      "args": [
        "-y", "mcp-remote",
        "http://homeassistant.local:8099/mcp",
        "--header", "Authorization: Bearer YOUR_TOKEN"
      ]
    }
  }
}
```

### Anything else

Point the client at `/mcp` for streamable HTTP, or `/sse` for the SSE transport
(its message endpoint is announced in the first `endpoint` event). Both require the
same bearer token.

### Verifying by hand

```bash
curl -s http://homeassistant.local:8099/health
# {"status": "ok", "version": "2.3.0", "tools": 40}

curl -s http://homeassistant.local:8099/mcp \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' | jq '.result.tools | length'
# 40
```

## The tools

| Tool | What it does |
|---|---|
| `ha_overview` | What needs attention: unavailable entities, updates, repairs, failing integrations, errors |
| `ha_search` | Find entities by name, area, device or alias, typo-tolerant — and what uses one |
| `ha_states` | Read one entity in full, or a filtered list by domain or search text |
| `ha_service` | Call any action, targeting entities, devices, areas, floors or labels; a restart checks the configuration first |
| `ha_actions` | Search the actions, with their fields, targets and whether they return data |
| `ha_fire_event` | Fire an event on the event bus |
| `ha_template` | Render a Jinja2 template; test a condition now; validate triggers, conditions and actions |
| `ha_history` | State changes over a period, as compact `[time, state]` pairs |
| `ha_statistics` | Long-term statistics: hourly, daily or monthly mean/min/max and meter totals |
| `ha_logbook` | Who or what changed something, and when |
| `ha_error_log` | The de-duplicated error list, or the core, host or Supervisor log with search and level filters |
| `ha_traces` | Why an automation or script did what it did, run by run and step by step |
| `ha_config_get` | Read an automation, script, scene, helper, zone, person or tag |
| `ha_config_save` | Create or overwrite one — backed up first, and checked for missing entities and services |
| `ha_config_delete` | Delete one, backed up first |
| `ha_blueprint` | List, read, import, substitute or delete blueprints |
| `ha_check_config` | Check the YAML configuration, as the UI does before a restart |
| `ha_file` | List, read and search the configuration directory; write and edit YAML if you allow it |
| `ha_dashboard` | Read a dashboard or part of one and change it with a patch; create, delete, custom resources |
| `ha_camera` | A camera snapshot, returned as an image the model can look at |
| `ha_registry` | Read and change entities (name, aliases, area, labels, rename), devices, areas, floors, labels, categories |
| `ha_integration` | Integrations: state, devices and entities, reload, enable, disable, delete, diagnostics, debug logging |
| `ha_flow` | Set up an integration or helper, change its options, reconfigure it, fix a repair — step by step |
| `ha_repairs` | The repair issues with their explanation; ignore or fix |
| `ha_updates` | Pending updates, release notes, install, skip |
| `ha_backup` | Home Assistant's backups on every location: list, create, delete, restore |
| `ha_system` | System health, core configuration, reload, restart, database size and what takes the space, Labs |
| `ha_energy` | The Energy dashboard's configuration and its problems |
| `ha_assist` | How Assist understands a sentence, or carry it out |
| `ha_marketplace` | The Marketplace: search, install, update, custom repositories |
| `ha_calendar` | Calendar events: read, create, update, delete |
| `ha_todo` | To-do lists and their items |
| `ha_expose` | What the voice assistants can see; expose or hide entities |
| `ha_addons` | List installed add-ons and their state |
| `ha_addon_action` | Info, logs, stats, start, stop, update, install an add-on; change its options without losing the rest |
| `ha_download` | Fetch any endpoint and write the result to the `share` folder |
| `ha_upload` | Send a file from `share` to an endpoint as a multipart upload |
| `ha_supervisor` | Any Supervisor API call: host, OS, backups, network, store |
| `ha_rest` | Any Home Assistant REST call — the escape hatch |
| `ha_ws` | Any WebSocket command — reaches what REST does not expose |

Parameters and worked examples for each are in [`DOCS.md`](ha_mcp_server/DOCS.md#tool-reference).

## Security

**Read this part.** This add-on holds Supervisor-level credentials. Anyone who can
reach its port with the right token can do anything you can do in the Home Assistant
UI, including running services, editing automations, reading your logs and downloading
your backups.

- **The token is the entire boundary.** Left to itself the add-on generates 32 random
  bytes and keeps them in `/data`; if you set one by hand, use a value of that calibre
  (`openssl rand -hex 32`, not the name of your dog). The port is never open without
  one.
- **Do not forward port 8099 to the internet.** The transport is plain HTTP; the token
  would cross the network in the clear. Reach it over a VPN (WireGuard, Tailscale) or
  put it behind a reverse proxy that terminates TLS.
- **The add-on's page shows the token only to administrators.** Ingress authenticates
  whoever opens it, but does not by itself keep non-administrators out, so the page
  checks `system-admin` group membership itself before printing the token — and says
  so when it will not. Its port is not published to your network; only the Supervisor
  can reach it.
- **File access is read-only unless you say otherwise.** `ha_file` can write YAML only
  with the `file_access` option set to `read_write`. Even then it never writes
  `secrets.yaml` or `.storage`, never reads login data, shows `secrets.yaml` masked,
  and keeps the previous version of anything it changes.
- **A read-only token** (`readonly_token`) gives a client the reading tools and the
  read-only half of the escape hatches (`GET` only, WebSocket list/get commands), and
  refuses every other call before it reaches Home Assistant.
- **`/health` is intentionally unauthenticated**, because the container's health check
  cannot send a token. It reveals only `ok`, the version and the number of tools.
- **Treat it as an admin credential** in whatever client you configure it in, and rotate
  the token if a machine holding it is lost.

Found a vulnerability? See [SECURITY.md](SECURITY.md) — please do not open a public issue.

## How it works

```text
   MCP client                  Add-on container                Home Assistant
  ┌───────────┐   HTTP+Bearer  ┌──────────────────┐  Supervisor ┌──────────────┐
  │ Claude,   │ ─────────────► │ server.py        │  token      │ Core REST    │
  │ or any    │   /mcp  /sse   │ JSON-RPC ◄─► HA  │ ──────────► │ Core WS      │
  │ MCP host  │ ◄───────────── │ 40 tools         │             │ Supervisor   │
  └───────────┘                └────────┬─────────┘             └──────────────┘
                                        │ large or binary responses,
                                        │ backups of every change
                                        ▼
                                  /share/ha-mcp
```

`server.py` is a single-file MCP server with no framework: `ThreadingHTTPServer` for
transport, `urllib` for REST, `websockets` for the WebSocket API, `pyyaml` to check
YAML before it is written. It never stores a
Home Assistant credential — the `SUPERVISOR_TOKEN` arrives in the environment and dies
with the container.

## Contributing

Issues and pull requests are welcome. Please read [CONTRIBUTING.md](CONTRIBUTING.md)
first; it is short and mostly about how to test a change against a real Supervisor.

## Changelog

See [CHANGELOG.md](ha_mcp_server/CHANGELOG.md).

## License

[MIT](LICENSE) © Matthias Van der Elst.

This project is not affiliated with or endorsed by the Home Assistant project or
Nabu Casa, Inc.

[mcp]: https://modelcontextprotocol.io
[releases]: https://github.com/MatthiasVanDE/hassio-mcp-server/releases
[release-badge]: https://img.shields.io/github/v/release/MatthiasVanDE/hassio-mcp-server?label=add-on&color=41bdf5
[mcp-remote]: https://www.npmjs.com/package/mcp-remote
[license]: LICENSE
[license-badge]: https://img.shields.io/badge/license-MIT-blue.svg
[aarch64-badge]: https://img.shields.io/badge/aarch64-yes-green.svg
[amd64-badge]: https://img.shields.io/badge/amd64-yes-green.svg
[ci]: https://github.com/MatthiasVanDE/hassio-mcp-server/actions/workflows/ci.yaml
[ci-badge]: https://github.com/MatthiasVanDE/hassio-mcp-server/actions/workflows/ci.yaml/badge.svg
[repo-badge]: https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg
[repo-link]: https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2FMatthiasVanDE%2Fhassio-mcp-server
