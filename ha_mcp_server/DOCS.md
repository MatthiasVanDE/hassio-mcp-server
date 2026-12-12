# MCP Server (Home Assistant API)

Exposes the full Home Assistant REST, WebSocket and Supervisor APIs as
[Model Context Protocol][mcp] tools over HTTP, so an AI assistant can read, diagnose
and change your Home Assistant installation.

> **This add-on grants administrative access.** Anyone holding the token can do
> anything you can do in the Home Assistant UI. Read [Security](#security) before you
> start it.

## Installation

1. Add the repository `https://github.com/MatthiasVanDE/hassio-mcp-server` under
   **Settings → Add-ons → Add-on Store → ⋮ → Repositories**.
2. Install **MCP Server (Home Assistant API)**. A prebuilt image is pulled; nothing is
   compiled on your machine.
3. Start it. Nothing has to be configured first — a token is generated on the first
   start if you have not set one.
4. Click **OPEN WEB UI** on the add-on. The page shows the endpoint, the token and a
   ready-made client configuration, each with a copy button. **Show in sidebar**, on
   that same add-on page, puts it in the sidebar for good.

## The add-on page

Served over Supervisor ingress, on a port of its own that is not published to your
network. It speaks no MCP: it exists so that connecting a client is copy and paste
rather than reading this document.

It shows whether Home Assistant is answering, the address a client should use, the
time zone in force, the token, a `claude mcp add` command, a JSON configuration for
any other client, and every tool with a one-line description.

Secrets on the page start blurred; *Show secrets* reveals them, and the copy buttons
work either way, so you can hand someone a screenshot without handing them your house.

**Who may see the token.** Ingress makes Home Assistant authenticate whoever opens the
page, but that is not the same as restricting it to administrators. The page therefore
asks Home Assistant itself whether your account is in the `system-admin` group, and
prints the token only then. If the answer is no — or if the question could not be
answered — the page says so and leaves the token out. It is always in the add-on log.

## Configuration

```yaml
token: "e3b0c44298fc1c149afbf4c8996fb924..."
log_level: info
file_access: read_only
readonly_token: ""
timezone: ""
```

### Option: `token` (optional since 2.1.0)

The bearer token an MCP client must send in its `Authorization` header.

**Left empty, the add-on generates one** of 32 random bytes on its first start, stores
it in `/data/token` — outside the options, so it survives restarts and updates and
never turns up in a configuration you paste into an issue — and shows it on its page
and in its log. The port is therefore never unauthenticated, which matters, because
reaching it means full administrative access to your home.

Set it to a value of your own if you would rather choose, or need the same token on
several installations:

```bash
openssl rand -hex 32
```

A configured token always wins over the generated one. Changing it takes effect on
restart, and every already-configured client must be updated to match.

### Option: `log_level`

One of `debug`, `info` (default), `warning`, `error`. At `debug` every incoming tool
call is logged with a 160-character preview of its arguments, which is the fastest way
to see what a client is actually asking for.

### Option: `file_access`

What `ha_file` may do in Home Assistant's configuration directory:

| Value | Allows |
|---|---|
| `off` | nothing; the tool answers that it is switched off |
| `read_only` (default) | `list`, `read` and `search` |
| `read_write` | also `write`, `edit` and `delete` |

The directory is mounted into the add-on either way; this option is what decides.
It defaults to read-only because a broken `configuration.yaml` is the one mistake
that can keep Home Assistant from starting — and then nothing, this add-on included,
can reach it to fix the file.

With `read_write`, every change is still bounded:

- the previous version of the file is copied to `share/ha-mcp/backups` **first**, and
  the change is refused if that copy cannot be made;
- a `.yaml` file is parsed before it is written (Home Assistant's own tags such as
  `!include` and `!secret` are understood), and invalid YAML is refused;
- the file is written beside the original and renamed over it, so Home Assistant
  never reads half a file;
- no `secrets.yaml` (in any directory: ESPHome keeps one too) and nothing in
  `.storage` is ever written, and login data (`.storage/auth*`,
  `.storage/onboarding`, `.cloud`) is never read at all. Every `secrets.yaml` is shown
  with its values masked.

### Option: `readonly_token` (optional)

A second bearer token, for clients that should be able to look but not change
anything. Leave it empty to disable. A client using it:

- sees only the tools it can use, and gets instructions that say it is read-only;
- may call every tool marked read-only (`ha_overview`, `ha_search`, `ha_states`,
  `ha_history`, `ha_statistics`, `ha_logbook`, `ha_error_log`, `ha_traces`,
  `ha_template`, `ha_actions`, `ha_config_get`, `ha_check_config`, `ha_camera`,
  `ha_addons`);
- may use the actions of the other tools that only read: `ha_registry` list/get,
  `ha_integration` list/get/available, `ha_flow` list, `ha_repairs` list,
  `ha_updates` list/release_notes, `ha_backup` list/details/config, `ha_system`
  health/config/database/labs, `ha_energy` get/solar_forecast, `ha_assist`
  debug/agents/pipelines (debug only shows how a sentence is understood), `ha_marketplace`
  list/info/releases/status, `ha_calendar` list/events, `ha_todo` lists/items,
  `ha_blueprint` list/get/substitute, `ha_dashboard` list/get/resources, `ha_expose`
  without `entity_ids`, `ha_file` list/read/search and `ha_addon_action`
  info/logs/stats/changelog/documentation;
- may use the escape hatches only for what cannot change anything: `ha_rest` and
  `ha_supervisor` with `GET`, `ha_ws` with list/get-style commands (never anything
  under `auth/`);
- may read the resources, and use the prompts and completion.

Anything else is refused before it reaches Home Assistant. An SSE session opened with
the read-only token stays read-only for its lifetime.

A credential is a way to change things elsewhere, so a read-only client does not get
one: the options of add-ons are redacted (they hold this add-on's tokens and other
add-ons' passwords), `/addons/<slug>/options/config` is refused, any value under a key
such as `password`, `token`, `secret` or `api_key` is redacted, this add-on's tokens are
removed from logs, and `.storage` (where integrations keep their credentials) cannot be
read. Downloading backups is not allowed, because a backup contains `secrets.yaml`.

Read-only is still not the same as harmless to share. It can read every entity, every
automation, the logs, and any YAML file — a password written into a YAML file instead
of `secrets.yaml` is readable. Give this token to a client you would trust to look
around the whole house, not to someone who should see only part of it.

### Option: `timezone` (optional)

An IANA time zone name such as `Europe/Brussels`. Leave it empty — the add-on then
asks Home Assistant which time zone it runs in, which is correct in nearly every case.
If Home Assistant is still starting when the add-on starts, the add-on uses the time
zone the Supervisor passes in for the moment, logs a warning, and keeps asking until
Home Assistant answers.

It matters because relative questions are turned into absolute timestamps here, and
every time in an answer is shown in this zone: Home Assistant returns times in UTC
(`last_changed`, a logbook entry, a trace, a backup), and the add-on converts each of
them to local time with its offset, `2026-12-02T12:03:28+01:00` rather than
`2026-12-02T11:03:28+00:00`. The moment is the same; only the clock it is read on
differs. Files, configurations, dashboards and rendered templates are returned exactly
as they are, because what is read there may be written back. Asking
for "the last 24 hours" of history on an installation that is not on UTC, with the
wrong time zone configured, silently shifts every answer by the offset.

## Network

| Port | Published | Purpose |
|---|---|---|
| `8099/tcp` | yes | `POST /mcp` streamable HTTP · `GET /sse` SSE transport · `GET /health` |
| `8098/tcp` | no | the add-on page, reachable only through Supervisor ingress |

`/health` is deliberately **not** authenticated: the container's Docker `HEALTHCHECK`
polls it and cannot send a bearer token. A container that stops answering is restarted.
The endpoint returns only `{"status": "ok", "version": …, "tools": 40}`.

Both `/mcp` and `/sse` require `Authorization: Bearer <token>` — the full token, or
the read-only one if you configured it.

## Reaching it from a machine that is not on your network

The endpoint is plain HTTP and the token travels in a header, so anything that exposes
port 8099 to the internet — a port forward, a DMZ rule, a naked reverse proxy — puts an
administrative credential for your house on the wire in the clear. Two ways to do this
properly:

- **A VPN into your own network**, which is the simplest and the one to prefer.
  WireGuard or Tailscale, both available as add-ons; the client then uses exactly the
  same `http://<host>:8099/mcp` address as it would at home.
- **A reverse proxy that terminates TLS**, if the client cannot hold a VPN. Give it its
  own hostname and certificate, proxy to `<host>:8099`, and pass the `Authorization`
  header through untouched. The bearer token stays the only thing standing between the
  internet and your installation, so treat a leaked token as a break-in and rotate it.

Home Assistant Cloud (Nabu Casa) does **not** cover this: it publishes Home Assistant
itself, not an add-on's own port.

## Connecting a client

### Claude Code

```bash
claude mcp add --transport http home-assistant \
  http://homeassistant.local:8099/mcp \
  --header "Authorization: Bearer YOUR_TOKEN"
```

### Claude Desktop, or any stdio-only client

Bridge with [`mcp-remote`][mcp-remote]:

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

### Protocol notes

- `/mcp` is **stateless**: one HTTP request carries one JSON-RPC message and the
  response comes straight back. Notifications get `202 No Content`. JSON-RPC batch
  arrays are accepted.
- `/sse` opens an event stream and announces its message endpoint in the first
  `endpoint` event, as `POST /messages?session_id=…`. A `: ping` comment is sent every
  15 seconds so intermediate routers do not drop the connection.
- Supported methods: `initialize`, `ping`, `tools/list`, `tools/call`, `prompts/list`,
  `prompts/get`, `resources/list`, `resources/templates/list`, `resources/read`,
  `completion/complete`, and the `notifications/initialized` and
  `notifications/cancelled` notifications.
- `initialize` returns short `instructions` — where to start, that changes are backed
  up, whether the connection is read-only — and a server title and icon.
- Every tool has a `title` for display and MCP annotations (`readOnlyHint`,
  `destructiveHint`, `idempotentHint`, `openWorldHint`), which clients use to decide
  what to ask your permission for.

### Prompts and resources

**Prompts** are ready-made tasks; Claude Code offers them as slash commands
(`/mcp__home-assistant__diagnose`):

| Prompt | Arguments | What it does |
|---|---|---|
| `diagnose` | — | Goes through overview, repairs, the error list, failing integrations and updates, and proposes fixes |
| `debug_automation` | `automation` | Explains from configuration, traces and logbook why an automation did or did not run |
| `create_automation` | `description` | Builds an automation from a description, validates it, and saves it once you agree |
| `cleanup` | — | Lists what is unused, broken or left behind, with the evidence; deletes nothing |
| `explain_entity` | `entity_id` | State, history, device, area, integration and what uses it |
| `assist_check` | `sentence` | Why Assist does not understand a sentence, and the smallest fix |

**Resources** are documents a client can attach (in Claude Code with `@`):
`ha://overview`, `ha://repairs`, `ha://updates`, `ha://errors`, `ha://integrations`, and
the templates `ha://entity/{entity_id}`, `ha://automation/{id}`, `ha://script/{id}`,
`ha://history/{entity_id}`, `ha://dashboard/{url_path}` and `ha://file/{path}`. Their
arguments complete as you type: entity ids, automation and script ids, dashboards and
files.

## Tool reference

Every tool returns a JSON document as text. Failures come back with `isError: true` and
a `status` / `error` field rather than throwing, so an assistant can read what went
wrong and adjust.

### Finding your way

#### `ha_overview`

No parameters. Everything that usually needs attention, in one answer: Home
Assistant's version and state (including safe or recovery mode), entity counts per
domain, unavailable entities (disabled ones left out), pending updates, open repairs
that are not ignored, integrations that failed to load, add-ons in an error state,
persistent notifications, and how many errors and warnings are in the log.

#### `ha_search`

| Parameter | Type | Notes |
|---|---|---|
| `query` | string | Words, or an exact `entity_id` |
| `domain` | string | Only this domain |
| `area` | string | Only this area, by name or id |
| `in_config` | boolean | Also search the text of every automation and script configuration |
| `limit` | number | Default 25 |

Matches words against the entity id, friendly name, area, device and aliases, and
tolerates a typo. Results carry a `score` (100 is an exact id).

With an **exact entity id** as `query`, the answer also has `used_by` — every
automation, script, scene, group and person that refers to it, YAML-defined ones
included — and `belongs_to`: its device, area and integration. That comes from Home
Assistant's own `search/related`, the same index behind the *Related* tab in the UI.
Dashboards and template sensors are not in that index; `ha_file` with
`action: search` finds those.

```json
{"query": "zwembad warmtepomp"}
{"query": "sensor.p1_meter_power"}
```

### Reading state

#### `ha_states`

Read entities.

| Parameter | Type | Notes |
|---|---|---|
| `entity_id` | string | A single id, returned with all attributes |
| `domain` | string | Filter a list by domain, e.g. `sensor` |
| `search` | string | Filter on text in the id or the friendly name |

With no parameters it lists every entity as `{entity_id, name, state}`, capped at 400
with `truncated: true` when there are more. With `entity_id` it returns the raw Home
Assistant state object, attributes included.

```json
{"entity_id": "climate.living_room"}
{"domain": "binary_sensor", "search": "door"}
```

#### `ha_history`

| Parameter | Type | Notes |
|---|---|---|
| `entity_id` | string | **Required.** Comma separated |
| `start` | string | ISO time, or relative: `6h`, `3d`, `2w`. Default 24 hours ago |
| `end` | string | Same formats. Default now |
| `hours` | number | Alternative to `start` |
| `attributes` | boolean | Include attributes — much larger |
| `all_changes` | boolean | Every change, not only significant ones |

Returns each entity as `{"changes": n, "history": [["2026-09-28 10:06:10", "heat"], …]}`,
in Home Assistant's time zone — about a quarter of the size of the REST format, which
repeats the entity id and two timestamps on every row. `entity_id` is required, as it
is in Home Assistant itself; for "everything that happened", use `ha_logbook`.

State history is purged after ten days by default. For anything older, use
`ha_statistics`.

#### `ha_statistics`

| Parameter | Type | Notes |
|---|---|---|
| `statistic_ids` | string | Entity ids (or external statistic ids), comma separated |
| `find` | string | Instead: statistic ids whose id, name or source has these words |
| `validate` | boolean | Instead: the recorder's statistics problems (unit changes, a missing state class) |
| `start` / `end` | string | As for history. Default: the last 30 days |
| `period` | string | `5minute`, `hour`, `day` (default), `week`, `month` |
| `types` | string | Subset of `mean,min,max,sum,state,change` |

The recorder's long-term statistics, kept for years: mean, min and max per period for
measurements, `sum` and `change` for meters. `change` per `day` is the daily
consumption of an energy sensor. Only entities with a `state_class` have statistics;
the answer says which ids had none.

#### `ha_logbook`

Who or what changed something, and when. Parameters: `entity_id` (optional), and
`start`/`end`/`hours` as for history. This is the tool that answers "why did the
light come on".

#### `ha_traces`

| Parameter | Type | Notes |
|---|---|---|
| `entity_id` | string | **Required.** `automation.*` or `script.*` |
| `run_id` | string | One run, from the list |
| `limit` | number | Runs to list, default 10 |
| `sections` | string | Only `trigger`, `condition`, `action`, `config`, `error` |

Without `run_id`: the stored runs, newest first, with what triggered each, how it
ended and its last step. With `run_id`: that run reduced to what explains it — the
trigger (entity, from and to state), each condition with its result, each action
step with its result and the variables it changed (shown once, not at every step).

When there are no traces the answer says why: the automation does not exist, is
switched off, has never run, or ran but its traces are gone (they are kept in memory
and lost on a restart).

#### `ha_template`

Render a Jinja2 template inside Home Assistant (`template`, with `variables_json` if
it needs them). The most efficient way to compute or summarise across many entities at
once, because the work happens in Home Assistant instead of in the model's context.

The same tool tests and checks automation logic before it is saved:

- `condition_json` — a condition, or a list of them (all must hold), evaluated against
  the current state: `{"result": true}`.
- `validate_json` — an object with `triggers`, `conditions` and/or `actions` (the
  singular spellings work too, and so does a whole automation), validated the way
  saving would, each with its errors.

```json
{"template": "{{ states.sensor | selectattr('state','gt','30') | map(attribute='entity_id') | list }}"}
{"condition_json": "{\"condition\": \"sun\", \"after\": \"sunset\"}"}
```

### Acting

#### `ha_service`

Call any action (service) in any domain. `homeassistant.restart`, `homeassistant.stop`
and `hassio.host_reboot` first run the configuration check and are refused while it
fails; pass `skip_config_check: true` if you are certain.

| Parameter | Type | Notes |
|---|---|---|
| `domain` | string | **Required.** e.g. `light` |
| `service` | string | **Required.** e.g. `turn_on` |
| `entity_id` · `device_id` · `area_id` · `floor_id` · `label_id` | string | Targets, comma separated |
| `data_json` | string | The action's fields, as JSON text |
| `return_response` | boolean | Ask for the response explicitly |
| `skip_config_check` | boolean | Restart even if the configuration check fails |

Home Assistant resolves the targets: `floor_id: eerste_verdiep` with `domain: light`
turns on every light on that floor. An action that only works with a response
(`calendar.get_events`, `weather.get_forecasts`) gets one without asking.

```json
{"domain": "light", "service": "turn_on", "area_id": "keuken",
 "data_json": "{\"brightness_pct\": 40}"}
```

#### `ha_actions`

| Parameter | Type | Notes |
|---|---|---|
| `query` | string | Words, matched in English and in Home Assistant's own language |
| `domain` | string | Only this domain |
| `limit` | number | Default 10 |
| `selectors` | boolean | Include each field's selector (the allowed values). Default true |

What an action does and which fields it takes, before calling it: name and description
(translated), each field with whether it is required, an example, its section and
selector, what the action can target, and whether it returns data. Without `query` and
`domain` it lists every domain with its actions. When no action has every word, the
ones with the most come back, with a note.

#### `ha_fire_event`

Fire an event on the event bus, for automations that trigger on it. Parameters:
`event_type`, `data_json`.

### Configuration

#### `ha_config_get` · `ha_config_save` · `ha_config_delete`

Read, write and remove automations, scripts, scenes, the helpers you create in the
UI, zones, people and NFC tags. `kind` is one of `automation`, `script`, `scene`,
`input_boolean`, `input_number`, `input_select`, `input_text`, `input_datetime`,
`input_button`, `counter`, `timer`, `schedule`, `zone`, `person`, `tag`.

- `ha_config_get` with `kind` only lists everything of that kind with its id; add
  `object_id` for one. An automation or scene listed without an id is defined in YAML
  outside `automations.yaml` / `scenes.yaml` (a package, an `!include`); edit that file
  with `ha_file` instead.
- `ha_config_save` takes `kind`, `object_id` and `config_json`. **It replaces the
  entire configuration** — read the object first unless you are creating a new one. A
  fresh `object_id` creates a new object. A new helper gets its id from its name, as
  in the UI; the answer says which id that is.
- `ha_config_delete` takes `kind` and `object_id`. For a helper the entity id
  (`input_boolean.vakantiemodus`) works as well.

Template, utility meter, threshold and the other helpers that have a setup dialog in
the UI are integrations rather than configuration objects: create one with `ha_flow`
(`handler: template`) and change it with `ha_flow` `kind: options`. Templates in YAML
are files: use `ha_file`.

Both first save the current version to `share/ha-mcp/backups` and put its path in the
answer as `backup`; if the current version cannot be read, nothing is changed.

For automations and scripts, `ha_config_save` then adds a `review`:

- `missing` — every `entity_id` and service/action named in the configuration that
  does not exist. Home Assistant accepts those at save time and fails only when it
  runs. Templates are not evaluated, and blueprints are skipped.
- `advice` — constructs that a native trigger or condition expresses better: a
  numeric comparison, the time of day or the weekday computed in a template,
  `now() - last_changed`, `states.x.y.state`, a device trigger, `wait_template`,
  `service_template`, a motion automation with a delay in `mode: single`. Advice
  only; the automation was saved.

#### `ha_blueprint`

| Parameter | Type | Notes |
|---|---|---|
| `action` | string | `list` (default), `get`, `import`, `substitute`, `delete` |
| `domain` | string | `automation` (default), `script`, `template` |
| `path` | string | The blueprint, as `list` gives it, e.g. `homeassistant/motion_light.yaml` |
| `url` | string | `import`: a GitHub file, a gist or a community forum topic |
| `overwrite` | boolean | `import`: replace an existing file |
| `input_json` | string | `substitute`: the inputs |

`list` gives each blueprint with its inputs; `get` its YAML and what uses it. `import`
validates the blueprint and saves it under the suggested name. `substitute` returns the
automation or script a blueprint makes from the given inputs — the way to take control
of one. `delete` backs the file up first. A `path` cannot lead out of
`blueprints/<domain>/`.

#### `ha_check_config`

No parameters. Runs the same check as *Settings → System → Restart → Check
configuration* and returns `{"result": "valid" | "invalid", "errors": …}`.

#### `ha_file`

| Parameter | Type | Notes |
|---|---|---|
| `action` | string | `list`, `read` (default), `search`, `write`, `edit`, `delete` |
| `path` | string | Relative to the configuration directory; `/config/…` is understood too |
| `content` | string | `write`: the complete new content |
| `old_text` / `new_text` | string | `edit`: replace one exact piece of text, which must occur exactly once |
| `query` | string | `search`: a case-insensitive regular expression |
| `pattern` | string | `list`/`search`: file name pattern; `search` defaults to `*.yaml` |
| `recursive` | boolean | `list`: include subdirectories |
| `start_line` / `max_lines` | number | `read`: a range of lines |

Writing needs `file_access: read_write`; see the option for what is backed up,
validated and never touched. `edit` is the one to prefer for a change in a large
file: it sends only the part that changes. After a write the answer says what makes
the change take effect (`automation.reload`, `template.reload`, or a check and a
restart).

```json
{"action": "search", "query": "sensor\\.zwembad_temperatuur"}
{"action": "edit", "path": "template.yaml", "old_text": "unit_of_measurement: W", "new_text": "unit_of_measurement: kW"}
```

#### `ha_dashboard`

| Parameter | Type | Notes |
|---|---|---|
| `action` | string | `list`, `get` (default), `patch`, `save`, `create`, `delete`, `resources`, `resource_add`, `resource_delete` |
| `url_path` | string | The dashboard; omit for the default one |
| `path` | string | `get`: a JSON pointer, e.g. `/views/2/sections/0` |
| `summary` | boolean | `get` without `path`: `false` returns everything |
| `patch_json` | string | `patch`: a JSON Patch list — `add`, `replace`, `remove`, `move` |
| `config_json` | string | `save`/`create`: a complete dashboard configuration |
| `title` · `icon` · `show_in_sidebar` · `require_admin` | | `create` |
| `url` · `resource_type` · `resource_id` | | `resource_add` / `resource_delete` |

`get` without `path` returns an outline: each view's index, path, title and number of
sections or cards. `patch` reads the current configuration, backs it up, applies every
operation, and saves only if all of them succeeded. A real dashboard is hundreds of
kilobytes; a patch sends only what changes. `save` replaces the whole configuration,
after a backup. `create` makes a new dashboard (its `url_path` needs a hyphen, as in
the UI), optionally with a configuration; `delete` backs up the dashboard and its
configuration first. `resources` lists the custom cards and CSS/JS files that are
loaded.

```json
{"action": "patch", "url_path": "dashboard-klimaat", "patch_json":
 "[{\"op\": \"replace\", \"path\": \"/views/0/title\", \"value\": \"Overzicht\"}]"}
```

#### `ha_camera`

`entity_id` (a `camera.*`) and `width` (default 1024). Returns the snapshot as an MCP
image, which a model that reads images can look at directly. Home Assistant scales it.

These write to `automations.yaml` and friends exactly as the UI editors do, and the
change is live immediately.

#### `ha_registry`

| Parameter | Type | Notes |
|---|---|---|
| `action` | string | `list` (default), `get`, `update`, `create`, `delete` |
| `what` | string | `entities` (default), `devices`, `areas`, `floors`, `labels`, `categories`, `integrations` (list only) |
| `id` | string | The entity id, device id, area id (or name), floor, label or category id |
| `scope` | string | `categories`: `automation`, `script` or `helpers` |
| `changes_json` | string | `update`/`create`: the fields to set |

The registries map an entity to its device, area and floor — information the state API
does not carry — and hold what the UI lets you change about it: an entity's name, icon,
area, aliases (what Assist recognises), labels, categories, whether it is hidden or
disabled, and `new_entity_id` to rename it; a device's `name_by_user`, area, labels and
`disabled_by`. Areas, floors, labels and categories can be created, changed and
deleted; an entity removed; a device removed when its integration no longer knows it.

Every `update` and `delete` first keeps the entry as it was in the backups. Renaming an
entity lists the automations and scripts that still name the old id: Home Assistant
does not change those, nor templates or dashboards.

```json
{"action": "update", "id": "light.keuken", "changes_json": "{\"aliases\": [\"kookeiland\"]}"}
{"action": "create", "what": "labels", "changes_json": "{\"name\": \"Vakantie\", \"color\": \"blue\"}"}
```

#### `ha_expose`

What the voice assistants can see. Without `entity_ids`: which entities are exposed,
per assistant. With `entity_ids` (comma separated): expose them (`expose: true`, the
default) or hide them. `assistants` is `assist` (default), `alexa` or `google`, the last
two through Home Assistant Cloud.

### Integrations

#### `ha_integration`

| Parameter | Type | Notes |
|---|---|---|
| `action` | string | `list` (default), `get`, `available`, `reload`, `enable`, `disable`, `settings`, `delete`, `diagnostics`, `log_level` |
| `entry_id` | string | The config entry, from `list` |
| `domain` · `query` | string | `list`/`available`: filter |
| `changes_json` | string | `settings`: `title`, `pref_disable_polling`, `pref_disable_new_entities` |
| `level` · `persistence` | string | `log_level`: `debug` (default) …; `once` (until restart, default), `permanent` |

`list` gives each config entry with its state, and names those that are not working.
`get` adds its devices and entities. `available` searches every integration and helper
that can be added, and says which are set up already. `diagnostics` writes the
integration's diagnostics to the share folder, as the UI's *Download diagnostics* does.
`log_level` turns on debug logging for one integration. `delete` keeps a record of the
entry in the backups, but cannot restore it; setting it up again makes a new one.

#### `ha_flow`

| Parameter | Type | Notes |
|---|---|---|
| `action` | string | `start` (default), `step`, `get`, `abort`, `list` |
| `kind` | string | `config` (default), `options`, `reconfigure`, `subentry`, `repair` |
| `handler` | string | `config`/`reconfigure`: the integration domain; `repair`: the issue's domain |
| `entry_id` | string | `options`/`reconfigure`/`subentry`: the config entry |
| `subentry_type` · `subentry_id` | string | `subentry` |
| `issue_id` | string | `repair` |
| `flow_id` | string | `step`/`get`/`abort` |
| `input_json` | string | `step`: the answers; for a menu `{"next_step_id": "…"}` |

Everything the UI does in a dialog: setting up an integration or a helper, changing
its options, reconfiguring it, adding a subentry, fixing a repair. `start` returns the
first step: its fields (`data_schema`) with what each means in Home Assistant's own
words (`labels`), or a menu. Answer each step with `step` until the answer is
`create_entry` (done) or `abort`. A step that happens in a browser (OAuth) says so.

```json
{"handler": "template"}
{"action": "step", "flow_id": "…", "input_json": "{\"next_step_id\": \"sensor\"}"}
{"action": "step", "flow_id": "…", "input_json": "{\"name\": \"Netto\", \"state\": \"{{ … }}\"}"}
{"kind": "options", "entry_id": "…"}
```

### Maintenance

#### `ha_repairs`

`action`: `list` (default; `include_ignored` for the ignored ones too), `ignore`,
`unignore`, `fix`. Each issue comes with its title and explanation as the UI shows
them. `fix` starts its repair flow; continue it with `ha_flow` `kind: repair`.

#### `ha_updates`

`action`: `list` (default; `all` includes what is up to date), `release_notes`,
`install` (`version` for a specific one, `backup: true` for a backup first), `skip`,
`clear_skipped`. Covers Home Assistant, the OS, add-ons, device firmware and
integrations from the Marketplace. An install waits until it is done, up to 30 minutes.

#### `ha_backup`

| Parameter | Type | Notes |
|---|---|---|
| `action` | string | `list` (default), `details`, `config`, `create`, `delete`, `restore` |
| `backup_id` | string | `details`/`delete`/`restore` |
| `name` · `locations` · `include_addons` · `include_folders` · `database` | | `create`: without any of them, the automatic backup settings are used |
| `location` · `password` · `confirm` | | `restore` |

Home Assistant's own backups, on every location it has (this device, Home Assistant
Cloud, a network share): their size per location, and the automatic-backup state. A
backup made with your choices goes to the same locations as the automatic ones and is
encrypted with the same key. `restore` replaces the configuration and restarts Home
Assistant, so it needs `confirm: true`; it takes this device's copy and the automatic
backups' key unless told otherwise.

#### `ha_system`

| Parameter | Type | Notes |
|---|---|---|
| `action` | string | `health` (default), `config`, `config_update`, `reload`, `restart`, `database`, `labs`, `labs_update` |
| `target` | string | `reload`: `all` (default), `core`, `themes`, or a domain |
| `changes_json` | string | `config_update`: location, units, time zone, currency, URLs, … |
| `refresh` | boolean | `database`: analyse the database now |
| `safe_mode` · `skip_config_check` | boolean | `restart` |
| `domain` · `feature` · `enabled` | | `labs_update` |

`health` is *Settings › System › Repairs › System information*, cloud and network
checks included. `database` gives the recorder's state and, after `refresh: true`
(which reads the whole database: a minute or two on a Raspberry Pi), what takes the
space: tables, and the entities and statistics that use the most. `restart` checks the
configuration first. `config_update` backs up the core configuration first.

#### `ha_energy`

`action`: `get` (default: the Energy dashboard's configuration, with the problems it
reports), `solar_forecast`, `save` (`prefs_json`: each of `energy_sources`,
`device_consumption`, `device_consumption_water`, `device_consumption_gas` given
replaces that list; backed up first).

### Assist, Marketplace, calendars and to-do lists

#### `ha_assist`

`action`: `debug` (default) shows how Assist understands `text` — the intent, the
entities and areas it matched — without doing anything; `process` carries it out;
`agents` and `pipelines` list what is configured. `language` defaults to Home
Assistant's.

#### `ha_marketplace`

The Marketplace (what HACS became in Home Assistant 2026.11). `action`: `list`
(default; `query`, `category`, `installed`, `updates`), `info`, `releases`, `install`
(`version`; `replace_built_in` to allow replacing a built-in integration), `uninstall`,
`add` and `remove` a custom repository, `status`. `repository` is the id from `list`, or
`owner/name`. An integration takes effect after a restart.

The Marketplace asks every user once to accept that what it installs is not reviewed
by Home Assistant. This add-on talks to Home Assistant as a user of its own, so the
first `install` or `add` answers that the warning is not accepted; repeat it with
`accept_warning: true` once you agree. Adding a custom repository also needs the
Marketplace connected to GitHub.

#### `ha_calendar`

`action`: `list`, `events` (default; all calendars or `entity_id`, from `start` for
`days`, default now and 7), `create`, `update`, `delete`. An event has `summary`,
`start`, `end` (a date for all day), `description`, `location` and `rrule`; `update`
replaces the whole event, so it needs `summary`, `start` and `end` too;
`recurrence_id` and `recurrence_range` address occurrences of a recurring one.

#### `ha_todo`

`action`: `lists` (default), `items` (default when `entity_id` is given; `status`
filters), `add`, `update` (`rename`, `status`), `remove`, `remove_completed`, `move`
(`after` the uid it goes after). `item` is the item's text or uid.

### Diagnostics

#### `ha_error_log`

| Parameter | Type | Notes |
|---|---|---|
| `source` | string | `errors`, `core` (default), `host`, `supervisor` |
| `lines` | number | Lines or entries to return, default 100, at most 5000 |
| `search` | string | Only lines containing this text, case-insensitive |
| `level` | string | Only this level and worse: `DEBUG` … `CRITICAL` |

`errors` is Home Assistant's own list of distinct warnings and errors since the last
start (`system_log/list`): each with how often it happened, when first and last, the
logger, the source line and the traceback. Start there.

`core`, `host` and `supervisor` are the raw logs, served through the Supervisor
because the core `/api/error_log` endpoint was removed in Home Assistant 2026.9. The
Supervisor is asked for exactly the last `lines` entries; with `search` or `level` it
reads the last 3000 and filters those. ANSI colour codes are stripped. `lines_read`
says how much was read, `matches` how much passed the filter.

### Add-ons, backups and the host

#### `ha_addons`

List every installed add-on as `{slug, name, state, version}`. No parameters.

#### `ha_addon_action`

Parameters: `slug`, and `action` — one of `info`, `logs`, `stats` (CPU and memory),
`changelog`, `documentation`, `start`, `stop`, `restart`, `update`, `rebuild`,
`install` (from the store), `uninstall`, `set_options`. For `logs`, `lines` sets how
many (default 200).

`set_options` takes `options_json` with only the options to change. The Supervisor
replaces the whole options block, so the add-on reads the current options, backs them
up, and sends them back with your changes merged in — a password you did not mention
stays. The add-on applies them when it restarts. This add-on cannot stop or uninstall
itself.

#### `ha_supervisor`

Any Supervisor API call: host, OS, network, backups, the add-on store. Parameters:
`endpoint`, `method` (default `GET`), `body_json`. A `POST` that restarts, stops or
reboots (`/core/restart`, `/core/rebuild`, `/core/stop`, `/host/reboot`,
`/host/shutdown`, and the older `/homeassistant/...` spellings) checks the
configuration first, like `ha_service`; `skip_config_check: true` overrides that.
A call that changes something waits up to 15 minutes for the Supervisor, since a
backup or an update takes that long on a Raspberry Pi.

```json
{"endpoint": "/backups"}
{"endpoint": "/backups/new/full", "method": "POST", "body_json": "{\"name\": \"before refactor\"}"}
```

#### `ha_download`

Fetch an endpoint and write the result as a **file** into the `share` folder,
subdirectory `ha-mcp`. Parameters: `endpoint`, `target` (`supervisor` by default, or
`core`). Use this for anything binary — a backup, a camera snapshot.

#### `ha_upload`

Send a file from `share/ha-mcp` to an endpoint as a multipart upload. Parameters:
`file` (a name inside `ha-mcp`, or an absolute path), `endpoint`, `field` (default
`file`), `target`. This is what makes restoring a backup reachable: drop the `.tar`
into the share over Samba, then point at it.

### Escape hatches

#### `ha_rest`

Any REST call. Parameters: `path` (with or without the `/api` prefix), `method`
(default `GET`), `body_json`.

#### `ha_ws`

Any WebSocket command. Parameters: `command`, `params_json`. The web interface uses
the WebSocket API for nearly everything, so this reaches what REST does not offer:
dashboards, users, backup details, integration config entries.

```json
{"command": "lovelace/config", "params_json": "{\"url_path\": null}"}
```

## Large and binary responses

An MCP response is text, and a model's context is finite. Two safeguards follow from
that:

- **Binary payloads** (a `.tar`, an image) are written to `/share/ha-mcp/…` and the
  tool returns `{"binary": true, "file": "…", "bytes": …}` instead of mangled text.
- **Text over 100 000 characters** is truncated, but the *complete* response is written
  to `/share/ha-mcp/<tool>-<timestamp>.json` first and the final line says where. A
  truncated JSON document is unparseable and the remainder would otherwise be gone.

Both land in Home Assistant's `share` folder, reachable over Samba or the File editor
add-on.

## Backups of every change

`ha_config_save`, `ha_config_delete`, `ha_file` (write, edit, delete), `ha_dashboard`
(patch, save, delete), `ha_registry` (update, delete), `ha_blueprint` (delete),
`ha_energy` (save), `ha_system` (config_update), `ha_integration` (delete, a record
only) and `ha_addon_action` (set_options) copy the current version to
`share/ha-mcp/backups` before they change anything, and refuse to change it when that
copy fails. Each answer names the
file in `backup`. The names start with a timestamp, so the folder sorts in the order
things happened; the newest 300 are kept.

To undo a change, give the backup back: `ha_config_save` with the saved JSON,
`ha_file` `write` with the saved file, or `ha_dashboard` — the saved dashboard is the
complete configuration, which `ha_ws` `lovelace/config/save` accepts as is.

These are not Home Assistant backups. For a full backup, use `ha_backup`
`action: create`.

## Security

The token is the entire security boundary.

- The generated token is 32 random bytes from `secrets.token_hex`. If you set one by
  hand, match that: `openssl rand -hex 32`.
- The add-on page is on an unpublished port and answers only the Supervisor's ingress
  proxy (172.30.32.2), it is never cached (`Cache-Control: no-store`), and it prints
  the token only for accounts in the `system-admin` group.
- **Do not expose port 8099 to the internet.** The transport is plain HTTP and the
  token would cross the network in the clear. Use a VPN, or a reverse proxy that
  terminates TLS.
- Treat the token as an administrative credential wherever you store it, and rotate it
  if a machine holding it is lost.
- Give a client that only needs to look the `readonly_token` instead.
- `file_access` stays `read_only` unless you need the model to edit YAML. Whatever it
  is set to, login data is never read and every `secrets.yaml` is only ever shown
  masked.

The add-on itself stores no Home Assistant credential. It authenticates to the core
using the `SUPERVISOR_TOKEN` the Supervisor places in its environment, which is rotated
by the Supervisor and disappears with the container.

## Troubleshooting

**The log warns that the generated token could not be stored.**
`/data` is not writable, which means a new token on every start and clients that stop
working after a restart. Set `token` on the Configuration tab to a fixed value, and
check the add-on's storage in the Supervisor.

**The add-on page says it cannot establish that you are an administrator.**
It asks Home Assistant for the user list over the WebSocket API; that call failed. The
page still works and the token is in the add-on log. If it persists, the core was
probably not up yet — restart the add-on.

**`No SUPERVISOR_TOKEN in the environment`.**
The add-on is not running under the Supervisor. It requires Home Assistant OS or
Supervised; it cannot work on Home Assistant Container or Core.

**The client connects but lists no tools.**
Check that you are pointing at `/mcp` (or `/sse`), not at the bare host and port. A
bare `/` returns `404 unknown path`.

**Every call returns 401.**
The header must be exactly `Authorization: Bearer <token>`, and the token must match
the configured one character for character. Leading or trailing whitespace in the
configuration field is stripped; whitespace in the client's header is not.

**`connection to Home Assistant: HTTP 0` at start-up.**
The core was not up yet. The add-on starts after Home Assistant and the health check
restarts it, but if this persists, check the core log with `ha_error_log` or the
Supervisor UI.

**History or logbook answers are shifted by a few hours.**
The time zone is wrong. Check the `time zone:` lines in the add-on log (before 2.2.1 a
start while Home Assistant itself was restarting left the add-on on UTC), and set the
`timezone` option explicitly if Home Assistant's own setting is not what you expect.

**A response mentions a file in `/share/ha-mcp` that you cannot find.**
That is Home Assistant's `share` folder — open the Samba share named `share`, or use
the File editor add-on, and look in the `ha-mcp` subdirectory.

**`ha_file` says the configuration directory is not mounted.**
The mount is new in 2.2.0 and is set up when the add-on container is created. Restart
the add-on once after updating.

**`ha_file` refuses to write.**
`file_access` is `read_only` (the default). Set it to `read_write` on the Configuration
tab and restart the add-on.

**A restart is refused with "the configuration check did not pass".**
That is the check doing its job: Home Assistant would not come back up. Read the
errors in the answer, fix them, and run `ha_check_config` until it says `valid`.

## Support

Open an issue at <https://github.com/MatthiasVanDE/hassio-mcp-server/issues>. Include
the add-on version, your Home Assistant version, the relevant add-on log lines at
`log_level: debug`, and which MCP client you are using.

[mcp]: https://modelcontextprotocol.io
[mcp-remote]: https://www.npmjs.com/package/mcp-remote
