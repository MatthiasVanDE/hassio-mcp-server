# Changelog

All notable changes to this add-on are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project adheres to
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## 2.3.2 — 2027-01-02

A dependency update; the add-on itself is unchanged.

### Security

- **pyyaml 6.0.5** (was 6.0.4) limits how long a base-60 integer (`1:30:45`) may be,
  which closes CVE-2026-142207. The add-on uses pyyaml only to check a YAML file
  before writing it and to mask `secrets.yaml`, so the exposure was small.

### Fixed

- pyyaml 6.0.5 also repairs regressions in merge keys (`<<:`) that came with 6.0.4.

## 2.3.1 — 2026-12-16

Lighter on memory and CPU, which matters on a Raspberry Pi with 2 GB.

### Changed

- **`MALLOC_ARENA_MAX=2`** in the image. Every request is answered on a new thread,
  and glibc gave those threads their own malloc arenas, each holding on to what a
  large answer needed long after it was freed: the process had 216 MB of address
  space mapped for data, for about 115 MB in use. No memory leak was found; ten
  rounds of the same heavy calls left it at 115 MB.
- **The health check runs every two minutes instead of every thirty seconds.** Each
  check starts a full Python interpreter (about 23 MB, 0.3 s of CPU on a Raspberry Pi
  4), close to 2,900 times a day. A server that stops answering is still restarted,
  now within about six minutes instead of a minute and a half.

## 2.3.0 — 2026-12-12

From 26 tools to 40, plus prompts, resources and completion: nearly everything an
administrator does in the UI is now within reach of a tool, and every change made
through one can be undone.

### Added

- **`ha_actions`**: search every action (service) by words, in English and in Home
  Assistant's own language, with its fields — required, example, section, selector —
  what it can target and whether it returns data. The answer to "which fields does
  this take" before calling it.
- **`ha_integration`**: the config entries with their state, devices and entities;
  search what can be added (helpers included); reload, enable, disable, delete,
  title and polling settings, diagnostics to the share folder, debug logging per
  integration.
- **`ha_flow`**: the dialogs of the UI, step by step — set up an integration or a
  helper (template, utility meter, threshold, …), change its options, reconfigure it,
  add a subentry, fix a repair. Each step comes with what its fields mean, in Home
  Assistant's words.
- **`ha_repairs`** (with the explanation the UI shows; ignore, fix), **`ha_updates`**
  (release notes, install a version with a backup first, skip), **`ha_backup`** (Home
  Assistant's backups on every location: create, delete, restore with confirmation,
  encrypted with the automatic backups' key), **`ha_system`** (system health, core
  configuration, reload, restart, Labs, and what takes the space in the database).
- **`ha_blueprint`** (list, read with what uses it, import from a URL, substitute,
  delete), **`ha_energy`** (the Energy dashboard's configuration and its problems),
  **`ha_assist`** (how Assist understands a sentence, without acting on it),
  **`ha_marketplace`** (what HACS became in 2026.11), **`ha_calendar`**, **`ha_todo`**
  and **`ha_fire_event`**.
- **`ha_registry` can change what it lists**: an entity's name, aliases, area, labels,
  categories, hidden or disabled state, and its entity id (the answer lists what still
  refers to the old one); a device's name, area and labels; areas, floors, labels and
  categories created, changed and deleted; orphaned devices removed. Every change is
  backed up first.
- `ha_service` targets devices, areas, floors and labels, and an action that only works
  with a response gets one without asking.
- `ha_template` tests a condition against the current state and validates triggers,
  conditions and actions before they are saved.
- `ha_statistics` finds statistic ids by words and lists the recorder's statistics
  problems.
- `ha_config_*` handles zones, people and NFC tags.
- `ha_dashboard` creates, saves and deletes dashboards and manages custom resources;
  `ha_addon_action` gives stats, changelog and documentation, installs from the store,
  and changes options without losing the ones not named; `ha_expose` lists what is
  exposed and reaches Alexa and Google Assistant too.
- **Prompts**: `diagnose`, `debug_automation`, `create_automation`, `cleanup`,
  `explain_entity` and `assist_check`, offered by clients as slash commands.
- **Resources**: the overview, repairs, updates, errors and integrations, and templates
  for an entity, an automation, a script, a history, a dashboard and a file, with
  completion of their arguments.
- Every tool has a title and the `idempotentHint` and `openWorldHint` annotations; the
  server announces a title, a website and an icon.
- The read-only token may use the reading actions of every new tool.

### Fixed

- **Helpers could not be read, saved or deleted.** `ha_config_get`, `ha_config_save` and
  `ha_config_delete` sent `input_boolean`, `input_number`, `input_select` and
  `input_text` to `/api/config/<kind>/config/<id>`, an endpoint Home Assistant has only
  for automations, scripts and scenes, so every call ended in a 404. Helpers now go
  through their own WebSocket commands (`<domain>/list`, `create`, `update`, `delete`),
  with a backup before every change, and `input_datetime`, `input_button`, `counter`,
  `timer` and `schedule` work too. `template` is no longer offered: a template helper
  made in the UI is an integration, and the answer now says where to change it.
- **`ha_config_get` without `object_id` did not list anything.** Home Assistant has no
  endpoint that lists automations, scripts or scenes; the list now comes from their
  entities, each with the id its configuration is stored under.
- **`GET /mcp` answered 404.** A streamable HTTP client may try to open a stream there;
  the transport says to answer 405 when there is none, and a 404 was reported as an
  error. `DELETE /mcp` answers 405 as well.
- **The protocol version was echoed back unchecked.** `initialize` now answers with the
  version the client asked for if it is one this server knows (2024-11-05 up to
  2025-11-25), and otherwise with the newest.
- An unknown tool is reported as invalid params (-32602) instead of an unknown method.
- **`ha_logbook` returned the wrong window.** Without an end Home Assistant returns one
  day from the start, so `hours=48` gave the day before yesterday and nothing since.
  An end (default now) is always sent.
- **A renamed entity sent `ha_config_*` to the wrong item.** A script's configuration
  id, and a helper's, is its registry `unique_id`; the object id matches only until the
  entity is renamed. Looking up by entity id, or listing scripts, now goes through the
  registry, so a save updates instead of creating a duplicate.
- **The review after saving flagged device automations.** Device triggers, conditions
  and actions name their entity by its registry id; those now count as existing.
- **The restart guard had gaps.** `/homeassistant/restart`, `/homeassistant/stop`,
  `/core/stop` and `/host/shutdown` through `ha_supervisor` are now checked like
  `/core/restart`.
- **Long Supervisor jobs were reported as failures.** A backup or an update takes
  minutes on a Raspberry Pi; Supervisor calls that change something now wait up to 15
  minutes, and a timeout says the job may still be running and where to look.
- **Backups went through memory whole.** Downloads are streamed to the share folder and
  uploads streamed from it, instead of being held in memory (twice, for an upload).
- `ha_search` found nothing by alias: the registry list it read carries none. Aliases
  now come from the full registry entries.
- `ha_history` requires `entity_id`, as Home Assistant does; without it the answer was
  always a 400.
- Arguments that do not fit the schema (a missing required one, a list instead of an
  object) come back as a tool error naming the problem, instead of `KeyError`.
- While Home Assistant restarts, `ha_overview`, `ha_search` and `ha_config_get` say it
  is not answering, instead of failing with a `TypeError`.
- Two long answers of the same tool in the same second no longer overwrite each
  other's file in the share folder.

### Security

- **Credentials could end up in the add-on's log.** At `log_level: debug` the arguments
  of every call were logged: a password in `config_json`, in a file written with
  `ha_file`, or in an add-on's options. That log is readable with the read-only token.
  Arguments that can carry one are now logged by their size only.
- **The read-only token could change things.** `ha_ws` let a `type` in `params_json`
  replace the command that had been checked, so `config/area_registry/list` with
  `{"type": "call_service", ...}` called a service. `ha_rest` with an empty `method`
  passed the check as `GET` and went out as `POST`. Both are closed.
- **The read-only token could read credentials.** An add-on's info carries its
  options: this add-on's own tokens, another add-on's passwords. For a read-only client
  the options are now redacted, `/addons/<slug>/options/config` is refused, values under
  keys such as `password`, `token` and `api_key` are redacted in every answer, and the
  add-on's tokens are removed from logs. `.storage`, which holds the credentials of
  every integration, is no longer readable with the read-only token.
- **Only the top-level `secrets.yaml` was masked.** `esphome/secrets.yaml` (Wi-Fi
  password, API and OTA keys) and one inside a package came back in plain text through
  `ha_file` read and search, to either token. Every `secrets.yaml` is masked now, and
  search judges a symlink by the file it points to.
- **The add-on page believed any caller.** The ingress port trusts the user headers it
  receives, and answered every container on the hassio network. It now answers only
  the Supervisor's ingress proxy (172.30.32.2), as the add-on documentation requires.

### Changed

- Python 3.15 (was 3.12), websockets 17.4, pyyaml 6.0.4, tzdata 2026.6. The Python
  packages are pinned in `requirements.txt`, where Dependabot keeps them current.
- The Docker health check uses the exec form, as hadolint 2.15 and later require.
- CI: hadolint-action 3.5.0, setup-buildx-action 4, login-action 4; the tests run on
  the same Python and package versions as the image.

## 2.2.2 — 2026-12-02

### Changed

- **Every time in an answer is local time.** Home Assistant returns times in UTC:
  `last_changed` in `ha_states`, a logbook entry, the start of a trace, a backup's date,
  anything from `ha_rest`, `ha_ws` or `ha_supervisor`. Each of them is now shown in the
  configured time zone with its offset (`2026-12-02T12:03:28+01:00`), so an answer
  reads like the clock on the wall, in winter and in summer time. The instant is
  unchanged, so anything that parses ISO 8601 reads the same moment. Files,
  configurations, dashboards and rendered templates are never rewritten.

### Fixed

- **The first lines of the log were in UTC.** Until Home Assistant had been asked, the
  log used UTC; it now starts in the time zone the Supervisor passes in.

## 2.2.1 — 2026-12-02

### Fixed

- **Timestamps an hour or two off after a restart at the wrong moment.** The add-on
  starts with `startup: services`, often while Home Assistant Core is still booting and
  answers 502. The time zone lookup then fell back to UTC without a warning and stayed
  there until the next restart of the add-on, so every history, logbook and statistics
  answer was shifted by the UTC offset. It now uses the time zone the Supervisor passes
  in `$TZ` for the moment, logs a warning, and keeps asking Home Assistant (5 s, backing
  off to once a minute) until it answers. An invalid `timezone` option is now reported in
  the log instead of silently becoming UTC.

## 2.2.0 — 2026-09-28

Eight new tools and a safety net under every change. The ideas come from comparing
this add-on with the much larger [ha-mcp](https://github.com/homeassistant-ai/ha-mcp)
server; what is useful was rebuilt here on the REST, WebSocket and Supervisor APIs,
with no code running inside Home Assistant itself.

### Added

- **`ha_overview`** — what needs attention, in one call: unavailable entities, pending
  updates, open repairs, integrations that failed to load, add-ons in error,
  notifications, and the number of errors in the log.
- **`ha_search`** — find entities by words in their id, name, area, device or aliases,
  tolerant of a typo. Given an exact entity id it also lists every automation, script,
  scene and group that uses it (YAML ones included), through Home Assistant's own
  `search/related`.
- **`ha_traces`** — why an automation or script did what it did: its recent runs, and
  one run step by step with the trigger, each condition's result, each action's result
  and the variables it changed. When there are no traces it says why.
- **`ha_statistics`** — long-term statistics (hourly, daily, monthly mean/min/max and
  meter totals), which the recorder keeps for years where history is purged after ten
  days.
- **`ha_file`** — list, read and search Home Assistant's configuration directory, and
  with the new `file_access: read_write` option also write, edit and delete. YAML is
  validated before it is written, `secrets.yaml` is shown masked and never written,
  `.storage` is never written, and login data is never read. `edit` replaces one exact
  piece of text, so a change to a large file does not mean sending all of it.
- **`ha_dashboard`** — an outline of a dashboard, one part of it by JSON pointer, and
  changes as JSON Patch operations instead of a complete rewrite.
- **`ha_check_config`** — the configuration check the UI runs before a restart.
- **`ha_camera`** — a camera snapshot as an MCP image the model can look at.
- **Backups of every change.** `ha_config_save`, `ha_config_delete`, `ha_file` and
  `ha_dashboard` keep the previous version in `share/ha-mcp/backups` before changing
  anything, name it in their answer, and refuse to go ahead when the copy fails.
- **A review when an automation or script is saved.** Entities and services that do
  not exist are listed (Home Assistant accepts them and only fails at run time), with
  advice where a template does what a native trigger or condition would do better.
- **A read-only token** (`readonly_token`): a client using it sees and may call only
  what cannot change anything; everything else is refused before it reaches Home
  Assistant.
- **Tool annotations** (`readOnlyHint`, `destructiveHint`) on every tool, and server
  `instructions` in the `initialize` answer.
- Tests for all of the above against canned Home Assistant answers
  (`tests/test_tools.py`), run in CI.

### Changed

- **A restart checks the configuration first.** `homeassistant.restart`,
  `homeassistant.stop` and `hassio.host_reboot` through `ha_service`, and a restart or
  reboot through `ha_supervisor`, are refused while the check fails. A broken
  configuration would otherwise leave Home Assistant down, out of reach of the very
  tool that could fix it. `skip_config_check` overrides.
- `ha_history` returns compact `[time, state]` pairs in Home Assistant's time zone, and
  takes an absolute or relative `start` and `end`. Only significant changes by default.
- `ha_logbook` takes `start` and `end` as well.
- `ha_error_log` gained `source: errors` — Home Assistant's de-duplicated error list
  with counts and tracebacks — and `search` and `level` filters for the raw logs.
- The manifest maps `homeassistant_config` (at `/homeassistant`). Restart the add-on
  once after updating so the Supervisor mounts it.
- `pyyaml` is a new, pinned dependency, used only to check YAML and to mask secrets.

### Fixed

- **`ha_error_log` and add-on logs never returned more than 100 lines**, whatever
  `lines` said: the Supervisor answers with 100 unless it is asked for a range. It is
  now asked for exactly the lines requested, and `ha_addon_action` `logs` takes `lines`
  too.

## 2.1.1 — 2026-09-19

### Fixed

- The `token` option is no longer declared as required. It stopped being required in
  2.1.0, when an empty value started meaning "generate one", but the schema still said
  otherwise and the configuration panel marked a field with a red asterisk that is
  perfectly fine to leave alone.

### Added

- Documentation on reaching the add-on from outside your own network, and why a port
  forward is the wrong answer.

## 2.1.0 — 2026-09-19

Everything in this release is about the distance between finding the add-on and
having it working. Nothing about what the tools do changed.

### Added

- **The add-on has its own page.** "OPEN WEB UI" on the add-on, or the sidebar entry,
  opens a page that shows whether Home Assistant is answering, the endpoint address,
  the token behind a *Show secrets* toggle with a copy button, a ready-made
  `claude mcp add` command, a ready-made JSON configuration for any other client, and
  the full tool list. It is served over Supervisor ingress on port 8098, which speaks
  no MCP and asks for no bearer token — the Supervisor has already authenticated the
  visitor before it proxies anything there.
- **The token is shown only to administrators.** Ingress authenticates the visitor but
  does not by itself keep non-administrators out, and this token is unrestricted
  control over the house. The page therefore checks membership of the `system-admin`
  group against `config/auth/list` before printing it, and says plainly why it is
  hidden when it will not.
- **A generated token.** Leaving `token` empty no longer refuses to start. The add-on
  generates one, keeps it in `/data` so that it survives restarts and updates, and
  prints it in the log and on its page. A first start is now a working add-on instead
  of a red error, and the port is still never unauthenticated.
- **Prebuilt images**, published to `ghcr.io/matthiasvande/{arch}-addon-ha-mcp-server`
  for `aarch64` and `amd64` by a release workflow that runs on a version tag.
- `stage: stable` and `backup: hot` in the manifest, and a sidebar panel.
- Tests for the generated token, for the page, and for who is allowed to see the
  token on it.

### Changed

- **Installing no longer builds anything.** `config.yaml` now carries an `image:`, so
  the Supervisor pulls the image CI published for that exact version instead of
  compiling the Dockerfile on the user's own machine — seconds rather than minutes on
  a Raspberry Pi, and provably the same code for everyone. Building it by hand still
  works and is how you check what is inside.
- The release workflow refuses to publish unless the git tag, the version in
  `config.yaml`, the version in `server.py` and the changelog all agree, and CI checks
  the same thing on every pull request. With a prebuilt image a wrong version is not
  an inconvenience for the maintainer, it is a broken install for everyone.
- The `BUILD_VERSION` argument in the Dockerfile defaults to `dev`; CI passes the real
  version. A hand-built image now says what it is.
- The workflow files are linted along with the rest of the YAML.

## 2.0.0 — 2026-09-18

First public release. The add-on had been running privately since early 2026; this
version is the one prepared for other people to install, which is what makes it a
major bump rather than a first `1.0.0`.

### Added

- `amd64` support alongside `aarch64`. Those are the two architectures Home Assistant
  still supports; `armv7` and `i386` were dropped in Home Assistant 2025.12.
- `timezone` option. When left empty the add-on now asks Home Assistant which time
  zone it runs in, instead of assuming `Europe/Brussels`. This affects how relative
  history and logbook questions are turned into timestamps.
- JSON-RPC batch requests are accepted on `/mcp` and `/messages`.
- English documentation: `README.md`, `DOCS.md` and option translations.
- A Docker `HEALTHCHECK` polling `/health`. It replaces the add-on `watchdog` option,
  which the Home Assistant add-on linter now reports as obsolete.

### Changed

- `websockets` and `tzdata` are pinned to exact versions. The image is rebuilt on each
  user's machine at whatever date they install it, so an unpinned dependency means no
  two installations necessarily run the same code.
- **Breaking:** every tool description, response field and parameter name is now in
  English. Tool *names* are unchanged, so existing client configurations keep working,
  but code or prompts that depended on the Dutch response keys must be updated:
  `naam` → `name`, `toestand` → `state`, `aantal` → `count`, `entiteiten` → `entities`,
  `afgekapt` → `truncated`, `binair` → `binary`, `bestand` → `file`,
  `toelichting` → `note`, `staat` → `state`, `versie` → `version`,
  `totaal_regels` → `total_lines`, `bytes_verstuurd` → `bytes_sent`.
- **Breaking:** two tool parameters were renamed: `ha_error_log`'s `bron` is now
  `source`, and `ha_upload`'s `bestand` and `veld` are now `file` and `field`.
- `ha_addon_action` with `action: logs` now strips ANSI colour codes, as
  `ha_error_log` already did.

### Fixed

- A request body that parsed as JSON but was not an object (a bare string, or a
  JSON-RPC batch array) raised an `AttributeError` inside the handler thread and
  dropped the connection without a response. Such requests now get a proper `-32600`
  error, and batches are executed.
- An unauthenticated `POST` returned `401` without draining the request body, which
  desynchronised the next request on a keep-alive connection.
- A token containing a non-ASCII character made `secrets.compare_digest` raise instead
  of returning `401`.
- Requests with an oversized body are now rejected with `413` rather than being read
  into memory in full.
- A client hanging up mid-request printed a full traceback into the add-on log. A
  disconnect is ordinary and is now a single debug line.

## 1.3.0 — internal

- Supervisor-served logs (`/core/logs`, `/host/logs`, `/supervisor/logs`) after the
  core `/api/error_log` endpoint was removed in Home Assistant 2026.9.
- `ha_download` and `ha_upload` for binary payloads through the `share` folder.
- Graceful `SIGTERM` handling, so the Supervisor no longer has to kill the container.
