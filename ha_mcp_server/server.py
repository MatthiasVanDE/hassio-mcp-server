#!/usr/bin/env python3
"""MCP server exposing the Home Assistant APIs, running as a Supervisor add-on.

Two transports, because MCP clients differ in what they support:
  POST /mcp     streamable HTTP, stateless -- one request, one response
  GET  /sse     the older SSE transport, paired with POST /messages?session_id=...
  GET  /health  unauthenticated liveness probe, used by the Docker HEALTHCHECK

A second, separate server runs on INGRESS_PORT: the add-on's own page, reached
through Supervisor ingress ("OPEN WEB UI"). It serves no MCP, only the setup
information a new user would otherwise have to assemble from the documentation.

Access to Home Assistant does NOT go through a long-lived access token but through
the SUPERVISOR_TOKEN that the Supervisor injects into the container. That token is
rotated by the Supervisor and never appears in a configuration file.
"""
import asyncio, base64, contextvars, difflib, fnmatch, html, io, json, os, queue, secrets, shutil, sys, threading
import re, signal, urllib.error, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from zoneinfo import ZoneInfo

VERSION = "2.3.1"
SUPERVISOR = os.environ.get("SUPERVISOR_TOKEN", "")
CORE_REST = "http://supervisor/core/api"
CORE_WS = "ws://supervisor/core/websocket"
SUP_REST = "http://supervisor"
PORT = 8099
# Ingress is deliberately on its own port: PORT demands a bearer token that no browser
# has, and the ingress port must not demand one, because the Supervisor has already
# authenticated the user before it proxies anything here.
INGRESS_PORT = 8098
# The Supervisor's ingress proxy, the only peer the ingress port may answer: the user
# headers it sets (X-Remote-User-Id) are believed, so a request from any other
# container on the hassio network could otherwise claim to be an administrator.
INGRESS_PEERS = {"172.30.32.2"}
MAX_CHARS = 100_000
MAX_BODY = 16 * 1024 * 1024
# Binary data does not fit in an MCP response (which is text). Such payloads are
# written here, into the `share` folder, and the tool returns the path instead.
SHARE = "/share/ha-mcp"
# Home Assistant's configuration directory, mounted by `map: homeassistant_config`.
# Not /config: under the current Supervisor mount scheme that path is the add-on's
# own addon_config folder.
CONFIG_DIR = "/homeassistant"
# The previous version of everything a tool overwrites or deletes.
BACKUP_DIR = os.path.join(SHARE, "backups")
BACKUP_KEEP = 300


def opts():
    try:
        return json.load(open("/data/options.json"))
    except Exception:
        return {}


OPTIONS = opts()
# Outside options.json on purpose: a generated token must survive an update, and must
# not end up in a configuration snapshot that gets pasted into an issue.
TOKEN_FILE = "/data/token"
# Both are filled in by main(); see resolve_token().
TOKEN = ""
TOKEN_SOURCE = ""
# Optional second token that may only read; see readonly_refusal().
READONLY_TOKEN = (OPTIONS.get("readonly_token") or "").strip()
# Whether the tool call being handled came in on the read-only token. Set around each
# call in handle_rpc, for the few checks that sit deeper than the arguments (files).
READONLY_CALL = contextvars.ContextVar("readonly_call", default=False)
LEVELS = {"debug": 10, "info": 20, "warning": 30, "error": 40}
LEVEL = LEVELS.get(OPTIONS.get("log_level", "info"), 20)


def _supervisor_zone():
    """The time zone the Supervisor passes every add-on in $TZ, or UTC without one."""
    name = (os.environ.get("TZ") or "").strip()
    try:
        return (ZoneInfo(name), name) if name else (timezone.utc, "UTC")
    except Exception:
        return timezone.utc, "UTC"


# Replaced in main() by the time zone reported by Home Assistant. Until then the one
# the Supervisor passes in, so that even the first log line of a start is local time.
TZ, TZ_LABEL = _supervisor_zone()
# The address the add-on page tells clients to connect to; resolved once at start.
HOST = "homeassistant.local"


def log(msg, level="info"):
    if LEVELS.get(level, 20) >= LEVEL:
        print(f"[{datetime.now(TZ).strftime('%H:%M:%S')}] {level.upper():<7} {msg}", flush=True)


def clip(text, name="result"):
    """Truncate an over-long response, but keep the complete result as a file.

    Without that safety net a truncated JSON response is unparseable text and the
    remainder is gone for good. Now the full response sits in the share folder and
    the last line says where.
    """
    if len(text) <= MAX_CHARS:
        return text
    try:
        os.makedirs(SHARE, exist_ok=True)
        # Microseconds in the name: two long answers of the same tool in the same second
        # (parallel calls) would otherwise overwrite each other's "complete" file.
        path = os.path.join(SHARE, f"{name}-{datetime.now(TZ).strftime('%Y%m%d-%H%M%S-%f')}.json")
        with open(path, "w") as f:
            f.write(text)
        tail = (f"\n\n[... truncated after {MAX_CHARS} of {len(text)} characters. The COMPLETE "
                f"response was written to {path}, reachable through the `share` folder.]")
    except Exception as e:
        tail = f"\n\n[... truncated, {len(text)-MAX_CHARS} characters dropped; writing the file failed: {e}]"
    return text[:MAX_CHARS] + tail


ANSI = re.compile(r"\x1b\[[0-9;]*m")

# ------------------------------------------------------------ Home Assistant access
def _http(base, method, path, body=None, params=None, timeout=45, headers=None, raw=False):
    """One call against the core or the Supervisor. `raw` hands back the bytes as they
    came, for the few callers (a camera image) that want them rather than a file."""
    if not path.startswith("/"):
        path = "/" + path
    url = base + path
    if params:
        url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
    data = json.dumps(body).encode() if body is not None else None
    # An empty method is GET, the default everywhere else. Passed on as "", urllib
    # would choose POST as soon as there is a body -- and the read-only check, which
    # reads "" as GET, would have let that POST through.
    method = (method or "GET").strip().upper()
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": f"Bearer {SUPERVISOR}", "Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            ctype = (r.headers.get_content_type() or "").lower()
            if raw:
                return {"status": r.status, "content_type": ctype, "data": r.read()}
            # Anything that is neither JSON nor text (a tar, a JPEG) would come back
            # as mangled text. Write it to disk and return the path instead -- streamed,
            # because a backup can be larger than the memory the add-on has.
            if ctype and not (ctype.startswith("text/") or "json" in ctype):
                return _to_share(r, r.headers, path, ctype, r.status)
            return {"status": r.status, "body": _maybe_json(r.read().decode("utf-8", "replace"))}
    except urllib.error.HTTPError as e:
        return {"status": e.code, "error": e.reason, "body": _maybe_json(e.read().decode("utf-8", "replace"))}
    except TimeoutError as e:
        out = {"status": 0, "error": f"TimeoutError: {e}"}
        if method != "GET":
            out["note"] = (f"No answer within {timeout} s. The request may still be running: a backup, an "
                           "update or a restart goes on without us. Check ha_supervisor GET /jobs/info, or the "
                           "state of what was changed, before trying again.")
        return out
    except Exception as e:
        return {"status": 0, "error": f"{type(e).__name__}: {e}"}


def _to_share(stream, headers, path, ctype, status):
    os.makedirs(SHARE, exist_ok=True)
    name = ""
    disposition = headers.get("Content-Disposition", "")
    m = re.search(r'filename="?([^";]+)"?', disposition)
    if m:
        name = os.path.basename(m.group(1))
    if not name:
        name = os.path.basename(path.rstrip("/")) or "download"
    target = os.path.join(SHARE, name)
    with open(target, "wb") as f:
        shutil.copyfileobj(stream, f, 1024 * 1024)
        size = f.tell()
    log(f"binary response ({ctype}, {size} bytes) written to {target}")
    return {"status": status, "binary": True, "content_type": ctype,
            "bytes": size, "file": target,
            "note": "Binary data does not fit in an MCP response. The file was written to the "
                    "`share` folder, subdirectory ha-mcp."}


def _maybe_json(raw):
    try:
        return json.loads(raw)
    except Exception:
        return raw


def core(method, path, body=None, params=None):
    return _http(CORE_REST, method, path.replace("/api/", "/", 1) if path.startswith("/api/") else path,
                 body, params)


def sup(method, path, body=None):
    # A backup, an add-on update or a core update takes minutes on a Raspberry Pi, and
    # the Supervisor answers only when it is done. Cut off after 45 s, the job went on
    # while the tool reported a failure, and a second try collided with the first.
    get = (method or "GET").strip().upper() == "GET"
    return _http(SUP_REST, method, path, body, timeout=45 if get else 900)


async def _ws_run(cmd, timeout=45):
    import websockets
    async with websockets.connect(CORE_WS, max_size=60_000_000, open_timeout=20) as ws:
        await ws.recv()
        await ws.send(json.dumps({"type": "auth", "access_token": SUPERVISOR}))
        auth = json.loads(await ws.recv())
        if auth.get("type") != "auth_ok":
            return {"error": "authentication on the core websocket was refused", "detail": auth}
        msg = dict(cmd)
        msg["id"] = 1
        await ws.send(json.dumps(msg))
        while True:
            r = json.loads(await asyncio.wait_for(ws.recv(), timeout=timeout))
            if r.get("id") == 1 and r.get("type") == "result":
                return r.get("result") if r.get("success") else {"error": r.get("error")}


def ws_cmd(cmd_type, params=None, timeout=None):
    # The type goes last: a "type" among the parameters must not replace the command
    # that was checked (the read-only token allows config/area_registry/list, not a
    # call_service smuggled in as a parameter).
    cmd = {**(params or {}), "type": cmd_type}
    try:
        return asyncio.run(_ws_run(cmd, timeout or 45))
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}


def ago(hours):
    """Timestamp `hours` in the past, in the time zone Home Assistant runs in.

    History and logbook questions are asked in relative terms ("the last 24 hours").
    Computing that in UTC on a machine that is not on UTC shifts every answer.
    """
    return (datetime.now(TZ) - timedelta(hours=float(hours))).strftime("%Y-%m-%dT%H:%M:%S")


# ------------------------------------------------------------------------ tools
def t_rest(a):
    return core(a.get("method") or "GET", a["path"], json.loads(a["body_json"]) if a.get("body_json") else None)


def t_ws(a):
    params = json.loads(a["params_json"]) if a.get("params_json") else None
    if params is not None and not isinstance(params, dict):
        return {"error": "params_json must be a JSON object"}
    return ws_cmd(a["command"], params)


def t_states(a):
    if a.get("entity_id"):
        return core("GET", f"/states/{a['entity_id']}")
    res = core("GET", "/states")
    items = res.get("body")
    if not isinstance(items, list):
        return res
    domain, q = a.get("domain", ""), (a.get("search") or "").lower()
    out = [e for e in items if (not domain or e["entity_id"].startswith(domain + "."))
           and (not q or q in e["entity_id"].lower()
                or q in str(e.get("attributes", {}).get("friendly_name", "")).lower())]
    slim = [{"entity_id": e["entity_id"], "name": e.get("attributes", {}).get("friendly_name"),
             "state": e["state"]} for e in out]
    return {"count": len(slim), "entities": slim[:400], "truncated": len(slim) > 400}


# Calls after which Home Assistant only comes back if its YAML configuration is valid.
RESTARTS = {("homeassistant", "restart"), ("hassio", "host_reboot"), ("homeassistant", "stop")}


def restart_blocked():
    """Why a restart must not happen now, or None.

    A restart with a broken configuration.yaml leaves Home Assistant in safe mode
    or not running at all, and then this add-on can no longer reach it to repair
    the file. The UI checks the configuration before it restarts; so does this.
    """
    res = core("POST", "/config/core/check_config")
    body = res.get("body") if isinstance(res.get("body"), dict) else {}
    if res.get("status") == 200 and body.get("result") == "valid":
        return None
    return {"error": "restart refused: the configuration check did not pass. Fix the errors, or "
                     "pass skip_config_check=true if you are certain.",
            "check": body or res}


TARGET_KEYS = ("entity_id", "device_id", "area_id", "floor_id", "label_id")


def t_service(a):
    data = _json_arg(a, "data_json", {})
    if not isinstance(data, dict):
        return {"error": "data_json must be a JSON object"}
    domain, service = a["domain"].strip(), a["service"].strip()
    if "." in domain and not service:
        domain, service = domain.split(".", 1)
    # A target can name entities, devices, areas, floors and labels; Home Assistant
    # resolves the rest ("every light on the ground floor").
    for key in TARGET_KEYS:
        if a.get(key):
            data[key] = _csv(a[key])
    if (domain, service) in RESTARTS and not a.get("skip_config_check"):
        blocked = restart_blocked()
        if blocked:
            return blocked
    path = f"/services/{domain}/{service}"
    if a.get("return_response"):
        return core("POST", path + "?return_response", data)
    res = core("POST", path, data)
    # An action that only works with a response (calendar.get_events, weather.get_forecasts)
    # is refused without one; ask again rather than make the caller find that out.
    if res.get("status") == 400 and "response" in json.dumps(res.get("body"), ensure_ascii=False).lower():
        res = core("POST", path + "?return_response", data)
    return res


def t_template(a):
    variables = _json_arg(a, "variables_json", {})
    if a.get("condition_json"):
        cond = _json_arg(a, "condition_json")
        if isinstance(cond, list):
            cond = {"condition": "and", "conditions": cond}
        return ws_cmd("test_condition", {"condition": cond, **({"variables": variables} if variables else {})})
    if a.get("validate_json"):
        cfg = _json_arg(a, "validate_json")
        if isinstance(cfg, dict):
            # Home Assistant only takes the plural keys here; configurations still say trigger, condition, action.
            # A whole automation may be passed: only these three parts are validated.
            cfg = {({"trigger": "triggers", "condition": "conditions", "action": "actions"}.get(k, k)): v
                   for k, v in cfg.items()}
            cfg = {k: v for k, v in cfg.items() if k in ("triggers", "conditions", "actions")}
        if not isinstance(cfg, dict) or not set(cfg) & {"triggers", "conditions", "actions"}:
            return {"error": "validate_json is an object with triggers, conditions and/or actions"}
        return ws_cmd("validate_config", cfg)
    if not a.get("template"):
        return {"error": "one of template, condition_json or validate_json is required"}
    body = {"template": a["template"]}
    if variables:
        body["variables"] = variables
    return core("POST", "/template", body)


def _when(value, default_hours):
    """An absolute ISO timestamp, a relative '6h' / '3d' / '2w', or a number of hours ago."""
    if value in (None, ""):
        return datetime.now(TZ) - timedelta(hours=default_hours)
    text = str(value).strip()
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([hdw]?)", text)
    if m:
        factor = {"": 1, "h": 1, "d": 24, "w": 168}[m.group(2)]
        return datetime.now(TZ) - timedelta(hours=float(m.group(1)) * factor)
    dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=TZ)


# A whole value that is an ISO 8601 instant in UTC, as Home Assistant hands them out:
# last_changed, a logbook "when", a trace's start, a backup's date.
_UTC_INSTANT = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?(?:Z|[+-]00:?00)")
# Tools whose answer is someone's own text -- a file, a configuration, a dashboard, a
# rendered template -- and may be written back as it was read: never rewritten.
VERBATIM_TOOLS = {"ha_file", "ha_config_get", "ha_dashboard", "ha_template", "ha_download", "ha_camera"}


def localize(value):
    """Every UTC instant in an answer, shown in the local time zone with its offset.

    Home Assistant stores and returns times in UTC. Read by a person, or by a model
    reasoning about "what happened at three o'clock", that is an hour or two off
    from the clock on the wall, and the mistake is easy to make and hard to spot.
    The instant itself does not change: 2026-12-02T11:03:28+00:00 becomes
    2026-12-02T12:03:28+01:00, which any ISO parser reads as the same moment.
    """
    if isinstance(value, str):
        if TZ is timezone.utc or not _UTC_INSTANT.fullmatch(value):
            return value
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return value
        return dt.astimezone(TZ).isoformat()
    if isinstance(value, dict):
        return {k: localize(v) for k, v in value.items()}
    if isinstance(value, list):
        return [localize(v) for v in value]
    return value


def _local(ts):
    """Epoch seconds (or milliseconds) as local time, short enough to repeat a thousand times."""
    if ts is None:
        return None
    ts = float(ts)
    if ts > 1e11:
        ts /= 1000
    return datetime.fromtimestamp(ts, TZ).strftime("%Y-%m-%d %H:%M:%S")


def t_history(a):
    """State history as one compact [time, state] pair per change.

    The REST shape repeats the entity id and two ISO timestamps on every row, which
    is what used to push a day of a chatty sensor past the response limit. This is
    the same data at roughly a quarter of the size, in Home Assistant's time zone.
    """
    ids = [x.strip() for x in (a.get("entity_id") or "").split(",") if x.strip()]
    start = _when(a.get("start") or a.get("hours"), 24)
    end = _when(a["end"], 0) if a.get("end") else datetime.now(TZ)
    if not ids:
        # Home Assistant itself refuses a history without entity ids, over REST and over
        # the websocket alike; the REST call this used to make always came back 400.
        return {"error": "entity_id is required: history is kept per entity. ha_logbook lists everything "
                         "that happened in a period; ha_search finds the entity ids."}
    res = ws_cmd("history/history_during_period", {
        "start_time": start.isoformat(), "end_time": end.isoformat(), "entity_ids": ids,
        "minimal_response": True, "no_attributes": not a.get("attributes"),
        "significant_changes_only": not a.get("all_changes")})
    if not isinstance(res, dict) or res.get("error"):
        return res
    out = {"start": start.strftime("%Y-%m-%d %H:%M:%S"), "end": end.strftime("%Y-%m-%d %H:%M:%S"),
           "time_zone": str(TZ), "entities": {}}
    for eid in ids:
        rows = res.get(eid) or []
        changes = []
        for r in rows:
            row = [_local(r.get("lc") or r.get("lu")), r.get("s")]
            if a.get("attributes") and r.get("a"):
                row.append(r["a"])
            changes.append(row)
        out["entities"][eid] = {"changes": len(changes), "history": changes}
    return out


def t_statistics(a):
    """Long-term statistics: hourly or daily mean/min/max, or sum/change for meters.

    Kept by the recorder for years, where state history is purged after ten days by
    default -- this is how "what did the heat pump use last month" gets answered.
    """
    if a.get("find") is not None and not a.get("statistic_ids"):
        found = ws_cmd("recorder/list_statistic_ids")
        if not isinstance(found, list):
            return found
        words = str(a.get("find") or "").casefold().split()
        hits = [{k: v for k, v in x.items() if v is not None and v is not False and v != ""} for x in found
                if _words_match(words, f"{x.get('statistic_id')} {x.get('name') or ''} {x.get('source')}")]
        return {"matches": len(hits), "statistics": hits[:int(a.get("limit") or 50)]}
    if a.get("validate"):
        res = ws_cmd("recorder/validate_statistics")
        return {"issues": res, "count": sum(len(v) for v in res.values()) if isinstance(res, dict) else None}
    if not a.get("statistic_ids"):
        return {"error": "statistic_ids is required; find=<words> looks them up, validate=true lists problems"}
    ids = [x.strip() for x in a["statistic_ids"].split(",") if x.strip()]
    start = _when(a.get("start"), 24 * 30)
    end = _when(a["end"], 0) if a.get("end") else datetime.now(TZ)
    period = a.get("period") or "day"
    params = {"start_time": start.isoformat(), "end_time": end.isoformat(),
              "statistic_ids": ids, "period": period}
    if a.get("types"):
        params["types"] = [x.strip() for x in a["types"].split(",")]
    res = ws_cmd("recorder/statistics_during_period", params)
    if not isinstance(res, dict) or res.get("error"):
        return res
    out = {"period": period, "start": start.strftime("%Y-%m-%d %H:%M"), "end": end.strftime("%Y-%m-%d %H:%M"),
           "statistics": {}}
    for sid in ids:
        rows = res.get(sid) or []
        out["statistics"][sid] = [dict({k: (round(v, 4) if isinstance(v, float) else v)
                                        for k, v in r.items() if k not in ("start", "end", "last_reset")
                                        and v is not None}, start=_local(r.get("start")))
                                  for r in rows]
        if not rows:
            out.setdefault("missing", []).append(sid)
    if out.get("missing"):
        out["note"] = ("No statistics for some ids. Only entities with a state_class are kept long-term; "
                       "external statistics use an id with a colon, such as sensor:energy.")
    return out


def t_logbook(a):
    p = {"entity": a["entity_id"]} if a.get("entity_id") else {}
    start = _when(a.get("start") or a.get("hours"), 24)
    # Always an end: without one Home Assistant returns exactly one day from the start,
    # so "the last 48 hours" used to be the day before yesterday and nothing since.
    end = _when(a["end"], 0) if a.get("end") else datetime.now(TZ)
    p["end_time"] = end.isoformat()
    return core("GET", f"/logbook/{start.isoformat()}", params=p)


LOG_LEVEL = re.compile(r"(?:^|\s)(DEBUG|INFO|WARNING|ERROR|CRITICAL)(?:\s|:|\])")
LOG_RANK = {"DEBUG": 0, "INFO": 1, "WARNING": 2, "ERROR": 3, "CRITICAL": 4}


def supervisor_log(endpoint, lines, timeout=60):
    """The last `lines` entries of a journald log behind the Supervisor.

    Without a Range header the Supervisor answers with exactly 100 lines, whatever
    was asked for -- which is why this tool used to stop at 100. With it, the
    journal is cut on the Supervisor's side, so a thousand lines cost no more than a
    hundred.
    """
    res = _http(SUP_REST, "GET", endpoint, timeout=timeout,
                headers={"Accept": "text/plain", "Range": f"entries=:-{lines - 1}:{lines}"})
    if isinstance(res.get("body"), str):
        res["body"] = ANSI.sub("", res["body"])
    return res


def t_errorlog(a):
    """Logs, as a raw tail or as Home Assistant's own de-duplicated error list.

    The raw logs come through the Supervisor (/core/logs and friends) because the
    core /api/error_log endpoint was removed in Home Assistant 2026.9. 'errors' is
    system_log/list: every distinct warning and error since the last start, counted,
    with its traceback -- usually the better place to begin.
    """
    source = a.get("source") or "core"
    lines = min(int(a.get("lines") or 100), 5000)
    search = (a.get("search") or "").strip()
    level = (a.get("level") or "").upper()
    if source == "errors":
        items = ws_cmd("system_log/list")
        if not isinstance(items, list):
            return items
        rx = re.compile(re.escape(search), re.I) if search else None
        out = []
        for e in sorted(items, key=lambda e: e.get("timestamp") or 0, reverse=True):
            if level and LOG_RANK.get(e.get("level"), 0) < LOG_RANK.get(level, 0):
                continue
            text = " ".join(e.get("message") or []) + " " + (e.get("name") or "")
            if rx and not rx.search(text + " " + (e.get("exception") or "")):
                continue
            item = {"level": e.get("level"), "logger": e.get("name"), "count": e.get("count"),
                    "first": _local(e.get("first_occurred")), "last": _local(e.get("timestamp")),
                    "source": ":".join(str(x) for x in (e.get("source") or [])),
                    "message": e.get("message")}
            if e.get("exception"):
                item["exception"] = e["exception"][-3000:]
            out.append(item)
        return {"distinct": len(out), "entries": out[:lines]}
    endpoint = {"core": "/core/logs", "host": "/host/logs", "supervisor": "/supervisor/logs"}.get(source)
    if not endpoint:
        return {"error": f"unknown source: {source}"}
    # A filter looks further back, or it would only ever search the last page.
    window = max(lines, 3000) if (search or level) else lines
    res = supervisor_log(endpoint, window)
    body = res.get("body")
    if isinstance(body, str):
        all_lines = body.splitlines()
        picked = all_lines
        if level:
            floor = LOG_RANK.get(level, 0)
            picked = [ln for ln in picked if (m := LOG_LEVEL.search(ln)) and LOG_RANK[m.group(1)] >= floor]
        if search:
            rx = re.compile(re.escape(search), re.I)
            picked = [ln for ln in picked if rx.search(ln)]
        res["body"] = "\n".join(picked[-lines:])
        res["lines_read"] = len(all_lines)
        if search or level:
            res["matches"] = len(picked)
    return res


# Kinds with a REST configuration endpoint, /api/config/<kind>/config/<id>. Home
# Assistant has that for these three and nothing else, and has no endpoint that lists
# them: the list is built from their entities instead.
CONFIG_KINDS = ("automation", "script", "scene")
# Helpers created in the UI live in a storage collection with WebSocket commands of
# their own -- <domain>/list, /create, /update, /delete -- and have no REST endpoint at
# all. Asking /api/config/input_boolean/config/... has only ever produced a 404.
HELPER_KINDS = ("input_boolean", "input_number", "input_select", "input_text", "input_datetime",
                "input_button", "counter", "timer", "schedule", "zone", "person", "tag")
KIND_NAMES = list(CONFIG_KINDS + HELPER_KINDS)


def _kind_refusal(k):
    """Why this kind cannot be read or written here, or None."""
    if k in CONFIG_KINDS or k in HELPER_KINDS:
        return None
    if k == "template":
        return {"error": "template helpers made in the UI are integrations (config entries), not a config "
                         "object: find one with ha_integration action=list domain=template and change it "
                         "with ha_flow kind=options; create one with ha_flow kind=config handler=template. "
                         "Templates in YAML are files: use ha_file."}
    return {"error": f"unknown kind {k!r}; one of {', '.join(KIND_NAMES)}"}


def _list_configs(k):
    """Every automation, script or scene with the id its configuration is stored under.

    Automations and scenes carry that id as an attribute; a script's is its object id.
    One without an id comes from YAML outside automations.yaml or scenes.yaml, and the
    configuration API cannot reach it.
    """
    states = core("GET", "/states")
    if not isinstance(states.get("body"), list):
        return not_answering(states)
    # A script's configuration id is its registry unique_id; the object id is the same
    # only until the entity is renamed.
    script_ids = _unique_ids("script") if k == "script" else {}
    items = []
    for st in states["body"]:
        eid = st["entity_id"]
        if not eid.startswith(k + "."):
            continue
        attrs = st.get("attributes") or {}
        oid = script_ids.get(eid, eid.split(".", 1)[1]) if k == "script" else attrs.get("id")
        items.append({"id": oid, "entity_id": eid, "name": attrs.get("friendly_name"), "state": st.get("state")})
    out = {"kind": k, "count": len(items), "items": items}
    if any(i["id"] is None for i in items):
        out["note"] = ("Items without an id are defined in YAML elsewhere (a package, a !include) and cannot be "
                       "read or saved here; find them with ha_file action=search.")
    return out


def _unique_ids(platform):
    """entity_id -> registry unique_id for one platform; empty when the registry is unreachable."""
    ents = ws_cmd("config/entity_registry/list")
    if not isinstance(ents, list):
        return {}
    return {e["entity_id"]: e.get("unique_id") for e in ents
            if isinstance(e, dict) and e.get("platform") == platform and e.get("unique_id")}


def _config_id(k, oid):
    """The id a configuration is stored under, also when given as an entity id.

    For automations, scripts, scenes and storage helpers alike that id is the entity's
    unique_id in the registry. The object id of the entity id is the same only until
    someone renames the entity; going by it then reached the wrong item, or none, and
    a save created a duplicate instead of updating.
    """
    if not oid.startswith(k + "."):
        return oid
    entry = ws_cmd("config/entity_registry/get", {"entity_id": oid})
    if isinstance(entry, dict) and entry.get("platform") == k and entry.get("unique_id"):
        return entry["unique_id"]
    return oid.split(".", 1)[1]


def _helper_find(items, k, oid):
    """The helper with this id; the entity id (input_boolean.x) is understood as well."""
    want = _config_id(k, oid)
    return next((i for i in items if isinstance(i, dict) and i.get("id") == want), None)


def _helper_items(k):
    items = ws_cmd(f"{k}/list")
    # person/list answers with the UI-made people and the YAML ones apart; only the
    # first can be changed here.
    if k == "person" and isinstance(items, dict) and isinstance(items.get("storage"), list):
        items = items["storage"]
    return (items, None) if isinstance(items, list) else (None, items)


def t_cfg_get(a):
    k = (a.get("kind") or "").strip()
    oid = (a.get("object_id") or "").strip()
    refusal = _kind_refusal(k)
    if refusal:
        return refusal
    if k in HELPER_KINDS:
        items, err = _helper_items(k)
        if err is not None:
            return err
        if not oid:
            return {"kind": k, "count": len(items), "items": items}
        return _helper_find(items, k, oid) or {"error": f"no {k} helper with id {oid!r}",
                                               "ids": [i.get("id") for i in items]}
    if not oid:
        return _list_configs(k)
    return core("GET", f"/config/{k}/config/{_config_id(k, oid)}")


def _helper_save(k, oid, cfg):
    """Create a helper, or replace an existing one, through its storage collection.

    Home Assistant chooses the id of a new helper itself, from its name; an object_id
    that does not exist yet therefore means "create", and the answer says which id the
    helper got.
    """
    if not isinstance(cfg, dict):
        return {"error": "config_json must be a JSON object"}
    items, err = _helper_items(k)
    if err is not None:
        return {"error": f"not saved: the {k} helpers could not be read", "detail": err}
    # `id` names the item and `type` the command; neither is part of the configuration.
    fields = {key: v for key, v in cfg.items() if key not in ("id", "type")}
    cur = _helper_find(items, k, oid)
    if cur is None:
        if k == "tag" and oid and not fields.get("tag_id"):
            # A tag's id is what is written on it; Home Assistant does not choose one from the name.
            fields["tag_id"] = oid.split(".", 1)[1] if oid.startswith("tag.") else oid
        res = ws_cmd(f"{k}/create", fields)
        if not isinstance(res, dict) or res.get("error"):
            return res
        out = {"created": f"{k}.{res.get('id')}", "id": res.get("id"), "config": res}
        if oid and res.get("id") != oid:
            out["note"] = f"Home Assistant chose the id from the name: it is {res.get('id')!r}, not {oid!r}."
        return out
    saved = backup(f"{k}_{cur['id']}.json", json.dumps(cur, ensure_ascii=False, indent=2))
    res = ws_cmd(f"{k}/update", dict(fields, **{f"{k}_id": cur["id"]}))
    if not isinstance(res, dict) or res.get("error"):
        return dict(res, backup=saved) if isinstance(res, dict) else res
    return {"updated": f"{k}.{cur['id']}", "id": cur["id"], "config": res, "backup": saved}


def _helper_delete(k, oid):
    items, err = _helper_items(k)
    if err is not None:
        return {"error": f"not deleted: the {k} helpers could not be read", "detail": err}
    cur = _helper_find(items, k, oid)
    if cur is None:
        return {"error": f"no {k} helper with id {oid!r}", "ids": [i.get("id") for i in items]}
    saved = backup(f"{k}_{cur['id']}.json", json.dumps(cur, ensure_ascii=False, indent=2))
    res = ws_cmd(f"{k}/delete", {f"{k}_id": cur["id"]})
    if isinstance(res, dict) and res.get("error"):
        return dict(res, backup=saved)
    return {"deleted": f"{k}.{cur['id']}", "backup": saved}


def _cfg_backup(k, oid):
    """Back up the current version of an automation, script or scene.

    Returns (path or None, error or None). A 404 simply means there is nothing yet
    to back up; any other failure to read it blocks the write, because then the
    old version could not be restored.
    """
    cur = core("GET", f"/config/{k}/config/{oid}")
    if cur.get("status") == 200:
        return backup(f"{k}_{oid}.json", json.dumps(cur.get("body"), ensure_ascii=False, indent=2)), None
    if cur.get("status") in (400, 404):
        return None, None
    return None, {"error": "not saved: the current version could not be read to back it up",
                  "detail": cur}


def t_cfg_save(a):
    k = (a.get("kind") or "").strip()
    refusal = _kind_refusal(k)
    if refusal:
        return refusal
    cfg = json.loads(a["config_json"])
    if k in HELPER_KINDS:
        return _helper_save(k, a["object_id"].strip(), cfg)
    oid = _config_id(k, a["object_id"].strip())
    saved, err = _cfg_backup(k, oid)
    if err:
        return err
    res = core("POST", f"/config/{k}/config/{oid}", cfg)
    if saved:
        res["backup"] = saved
    if k in ("automation", "script") and isinstance(cfg, dict) and res.get("status") == 200:
        notes = review(cfg, k)
        if notes:
            res["review"] = notes
    return res


def t_cfg_del(a):
    k = (a.get("kind") or "").strip()
    refusal = _kind_refusal(k)
    if refusal:
        return refusal
    if k in HELPER_KINDS:
        return _helper_delete(k, a["object_id"].strip())
    oid = _config_id(k, a["object_id"].strip())
    saved, err = _cfg_backup(k, oid)
    if err:
        return err
    res = core("DELETE", f"/config/{k}/config/{oid}")
    if saved:
        res["backup"] = saved
    return res


# ------------------------------------------------------------ reviewing a config
def _walk_refs(node, path, found):
    """Every entity_id and service/action named anywhere in an automation or script."""
    if isinstance(node, dict):
        for key, value in node.items():
            here = f"{path}.{key}" if path else str(key)
            if key in ("service", "action") and isinstance(value, str):
                found.append(("service", here, value))
            elif key == "entity_id" and isinstance(value, (str, list)):
                for i, v in enumerate(value if isinstance(value, list) else [value]):
                    if isinstance(v, str):
                        for part in v.split(","):
                            found.append(("entity", f"{here}[{i}]" if isinstance(value, list) else here,
                                          part.strip()))
            else:
                _walk_refs(value, here, found)
    elif isinstance(node, list):
        for i, v in enumerate(node):
            _walk_refs(v, f"{path}[{i}]", found)


# Advice, never a refusal: each of these is legal Home Assistant, but a native
# construct is clearer, cheaper to evaluate, and shows up properly in a trace.
TEMPLATE_ADVICE = [
    (re.compile(r"now\(\)\s*-\s*[^}]*last_(changed|updated)|last_(changed|updated)[^}]*-\s*now\(\)"),
     "time since a state change is computed from last_changed in a template; a `for:` on the trigger or "
     "condition says the same natively (neither survives a restart; a helper that stores the time does)"),
    (re.compile(r"\|\s*(float|int)\b[^}]*[<>]|(float|int)\([^)]*\)\s*[<>]"),
     "a numeric comparison in a template; a numeric_state condition or trigger does this natively"),
    (re.compile(r"is_state\(\s*['\"]sun\.sun"), "sun.sun is tested in a template; use a sun condition"),
    (re.compile(r"now\(\)\.(hour|minute)"), "the time of day is tested in a template; use a time condition"),
    (re.compile(r"now\(\)\.(weekday|isoweekday)\(|strftime\(\s*['\"]%[aAw]"),
     "the weekday is tested in a template; a time condition takes weekday:"),
    (re.compile(r"\bstates\.[a-z_]+\.[a-z0-9_]+\.state\b"),
     "states.x.y.state raises when the entity is missing; states('x.y') does not"),
]


def _conditions(node):
    """Template strings used as conditions or template triggers, wherever they are nested."""
    out = []
    if isinstance(node, str):
        out.append(node)
    elif isinstance(node, list):
        for x in node:
            out += _conditions(x)
    elif isinstance(node, dict):
        if node.get("condition") == "template" or "value_template" in node:
            out.append(str(node.get("value_template", "")))
        for key in ("conditions", "condition"):
            if isinstance(node.get(key), (list, dict)):
                out += _conditions(node[key])
    return out


def _actions(node, out):
    if isinstance(node, list):
        for x in node:
            _actions(x, out)
    elif isinstance(node, dict):
        out.append(node)
        for key in ("sequence", "then", "else", "default", "parallel", "actions"):
            _actions(node.get(key), out)
        for key in ("choose", "if"):
            branch = node.get(key)
            if isinstance(branch, list):
                for b in branch:
                    if isinstance(b, dict):
                        out.append({"__conditions__": b.get("conditions")})
                        _actions(b.get("sequence"), out)
        if isinstance(node.get("repeat"), dict):
            _actions(node["repeat"].get("sequence"), out)


def review(cfg, kind):
    """What is probably wrong with an automation or script that was just saved.

    Home Assistant accepts a configuration that names an entity that does not exist,
    or a service that is not there, and only fails when it runs. This catches that
    at save time, and adds advice where a template does what a native condition
    would do better. Blueprints are skipped: their references are inputs.
    """
    if "use_blueprint" in cfg:
        return {}
    notes = {"missing": [], "advice": []}
    states = core("GET", "/states").get("body")
    services = core("GET", "/services").get("body")
    known = {e["entity_id"] for e in states} if isinstance(states, list) else None
    if known is not None:
        # Device triggers, conditions and actions name their entity by its registry id
        # (a 32-character hex string), not by its entity id.
        ents = ws_cmd("config/entity_registry/list")
        if isinstance(ents, list):
            known |= {e["id"] for e in ents if isinstance(e, dict) and e.get("id")}
            known |= {e["entity_id"] for e in ents if isinstance(e, dict) and e.get("entity_id")}
    svc = {f"{d['domain']}.{name}" for d in services for name in d.get("services", {})} \
        if isinstance(services, list) else None
    refs = []
    _walk_refs(cfg, "", refs)
    for what, path, value in refs:
        if "{{" in value or "{%" in value or value in ("all", "none", ""):
            continue
        if what == "entity" and known is not None and value not in known:
            notes["missing"].append(f"{path}: entity {value} does not exist")
        if what == "service" and svc is not None and "." in value and value not in svc:
            notes["missing"].append(f"{path}: service {value} does not exist")
    conds = _conditions(cfg.get("conditions") or cfg.get("condition"))
    acts = []
    _actions(cfg.get("actions") or cfg.get("action") or cfg.get("sequence"), acts)
    for act in acts:
        if act.get("condition") or act.get("__conditions__"):
            conds += _conditions(act.get("__conditions__") or act)
    for t in cfg.get("triggers") or cfg.get("trigger") or []:
        if isinstance(t, dict):
            if (t.get("trigger") or t.get("platform")) == "template":
                conds.append(str(t.get("value_template", "")))
            if (t.get("trigger") or t.get("platform")) == "device":
                notes["advice"].append("a device trigger breaks when the device is replaced; "
                                       "an entity state trigger does not")
    for text in conds:
        for rx, advice in TEMPLATE_ADVICE:
            if rx.search(text) and advice not in notes["advice"]:
                notes["advice"].append(advice)
    for act in acts:
        if "wait_template" in act and "wait_template" not in " ".join(notes["advice"]):
            notes["advice"].append("wait_template polls a template; wait_for_trigger reacts to the event itself")
        if "service_template" in act:
            notes["advice"].append("service_template is deprecated; use action: with a choose:")
    if kind == "automation" and cfg.get("mode", "single") == "single" and \
            any("delay" in x or "wait_for_trigger" in x or "wait_template" in x for x in acts) and \
            re.search(r"binary_sensor\.\w*(motion|beweging|pir)", json.dumps(cfg.get("triggers") or
                                                                          cfg.get("trigger") or ""), re.I):
        notes["advice"].append("a motion automation with a delay in mode single ignores new motion while it "
                               "waits; mode: restart extends the timer instead")
    return {k: v for k, v in notes.items() if v}


ASSISTANTS = {"assist": "conversation", "conversation": "conversation", "alexa": "cloud.alexa",
              "google": "cloud.google_assistant", "cloud.alexa": "cloud.alexa",
              "cloud.google_assistant": "cloud.google_assistant"}


def t_expose(a):
    assistants = [ASSISTANTS.get(x.lower(), x) for x in _csv(a.get("assistants") or "assist")]
    if not a.get("entity_ids"):
        res = ws_cmd("homeassistant/expose_entity/list")
        exposed = (res or {}).get("exposed_entities") if isinstance(res, dict) else None
        if exposed is None:
            return res
        out = {asst: sorted(e for e, v in exposed.items() if v.get(asst)) for asst in assistants}
        return {"counts": {k: len(v) for k, v in out.items()}, "exposed": out}
    return ws_cmd("homeassistant/expose_entity", {
        "entity_ids": _csv(a["entity_ids"]), "assistants": assistants,
        "should_expose": a.get("expose", True) is not False})


def t_addons(a):
    r = sup("GET", "/addons")
    lst = ((r.get("body") or {}).get("data") or {}).get("addons")
    if lst is None:
        return r
    return [{"slug": x["slug"], "name": x["name"], "state": x["state"], "version": x.get("version")} for x in lst]


def t_addon_action(a):
    action, slug = a["action"], a["slug"].strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]+", slug):
        return {"error": f"{slug!r} is not an add-on slug; ha_addons lists them"}
    if action in ("stop", "uninstall") and slug != "self":
        me = sup("GET", "/addons/self/info").get("body")
        if isinstance(me, dict) and (me.get("data") or {}).get("slug") == slug:
            slug = "self"
    if action == "info":
        return sup("GET", f"/addons/{slug}/info")
    if action == "logs":
        return supervisor_log(f"/addons/{slug}/logs", min(int(a.get("lines") or 200), 5000))
    if action in ("stats", "changelog", "documentation"):
        return sup("GET", f"/addons/{slug}/{action}")
    if slug == "self" and action in ("stop", "uninstall"):
        return {"error": f"this add-on is the connection you are using; {action} it from the Home Assistant UI"}
    if action == "install":
        return sup("POST", f"/store/addons/{slug}/install")
    if action == "set_options":
        # The Supervisor replaces the whole options block: anything left out is gone,
        # including passwords and tokens. Merge into what is there, after a backup.
        changes = _json_arg(a, "options_json")
        if not isinstance(changes, dict) or not changes:
            return {"error": "options_json must be a JSON object with the options to change"}
        info = sup("GET", f"/addons/{slug}/info")
        current = ((info.get("body") or {}).get("data") or {}).get("options") if isinstance(info, dict) else None
        if not isinstance(current, dict):
            return {"error": "not changed: the current options could not be read", "detail": info}
        saved = backup(f"addon_options_{slug}.json", json.dumps(current, ensure_ascii=False, indent=1))
        res = sup("POST", f"/addons/{slug}/options", {"options": {**current, **changes}})
        res["backup"] = saved
        res["note"] = "Options take effect when the add-on restarts (ha_addon_action action=restart)."
        return res
    return sup("POST", f"/addons/{slug}/{action}")


def t_download(a):
    """Fetch an endpoint and always land the result as a file in the share folder."""
    base = SUP_REST if a.get("target", "supervisor") == "supervisor" else CORE_REST
    r = _http(base, "GET", a["endpoint"], timeout=300)
    if isinstance(r, dict) and r.get("binary"):
        return r
    # Write a JSON or text response to a file as well, since that is what was asked.
    os.makedirs(SHARE, exist_ok=True)
    name = os.path.basename(a["endpoint"].rstrip("/")) or "download"
    target = os.path.join(SHARE, name + ".json")
    body = r.get("body")
    with open(target, "w") as f:
        f.write(body if isinstance(body, str) else json.dumps(body, ensure_ascii=False, indent=1))
    return {"status": r.get("status"), "file": target}


def t_upload(a):
    """Send a file from the share folder to an endpoint as multipart/form-data.

    This is what puts restoring a backup within reach: drop the .tar file into the
    share over Samba and point at it. A JSON body cannot carry that.
    """
    path = a["file"]
    if not os.path.isabs(path):
        path = os.path.join(SHARE, path)
    if not os.path.exists(path):
        return {"error": f"file not found: {path}"}
    field = a.get("field", "file")
    boundary = "----mcp" + secrets.token_hex(12)
    head = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{field}\"; "
            f"filename=\"{os.path.basename(path)}\"\r\n"
            f"Content-Type: application/octet-stream\r\n\r\n").encode()
    tail = f"\r\n--{boundary}--\r\n".encode()
    size = os.path.getsize(path)
    base = SUP_REST if a.get("target", "supervisor") == "supervisor" else CORE_REST
    endpoint = a["endpoint"]
    if not endpoint.startswith("/"):
        endpoint = "/" + endpoint
    try:
        with open(path, "rb") as f:
            # Streamed from disk: a backup can be larger than the memory the add-on has,
            # and reading it whole (and then copying it once more into the body) is how a
            # restore ran a Raspberry Pi out of memory.
            req = urllib.request.Request(base + endpoint, data=_Multipart(head, f, tail), method="POST",
                                         headers={"Authorization": f"Bearer {SUPERVISOR}",
                                                  "Content-Type": f"multipart/form-data; boundary={boundary}",
                                                  "Content-Length": str(len(head) + size + len(tail))})
            with urllib.request.urlopen(req, timeout=600) as r:
                return {"status": r.status, "bytes_sent": size,
                        "body": _maybe_json(r.read().decode("utf-8", "replace"))}
    except urllib.error.HTTPError as e:
        return {"status": e.code, "error": e.reason,
                "body": _maybe_json(e.read().decode("utf-8", "replace"))}
    except Exception as e:
        return {"status": 0, "error": f"{type(e).__name__}: {e}"}


class _Multipart:
    """A multipart body read in pieces: the part header, the open file, the closing line."""

    def __init__(self, head, f, tail):
        self.parts = [io.BytesIO(head), f, io.BytesIO(tail)]

    def read(self, n=-1):
        out = b""
        while self.parts and (n < 0 or len(out) < n):
            chunk = self.parts[0].read(-1 if n < 0 else n - len(out))
            if chunk:
                out += chunk
            else:
                self.parts.pop(0)
        return out


# What takes Home Assistant down and brings it back on the configuration as it is now.
# /homeassistant/... is the Supervisor's older name for /core/... and still routed.
SUP_RESTARTS = {"/core/restart", "/core/rebuild", "/core/stop", "/host/reboot", "/host/shutdown"}


def t_supervisor(a):
    method = (a.get("method") or "GET").strip().upper()
    endpoint = "/" + a["endpoint"].strip().lstrip("/")
    canonical = re.sub(r"^/homeassistant/", "/core/", endpoint.rstrip("/"))
    if method == "POST" and canonical in SUP_RESTARTS and not a.get("skip_config_check"):
        blocked = restart_blocked()
        if blocked:
            return blocked
    return sup(method, endpoint, json.loads(a["body_json"]) if a.get("body_json") else None)


# ------------------------------------------------------------------------ search
def _tokens(text):
    return [t for t in re.split(r"[\s._\-/:,()]+", (text or "").lower()) if t]


def _score(query, fields):
    """How well a query matches an entity, 0-100. Deliberately simple and explainable.

    Exact id beats exact name beats every word found beats words found as prefixes;
    a typo still scores when the word is close enough. That is what "find the pool
    heat pump" needs, without an index to build or keep up to date.
    """
    q = query.lower().strip()
    eid, name = fields[0].lower(), (fields[1] or "").lower()
    if q in (eid, eid.split(".", 1)[-1]):
        return 100
    if q == name:
        return 95
    hay = " ".join(f.lower() for f in fields if f)
    squashed = hay.replace("_", "").replace(" ", "")
    words = _tokens(q)
    if not words:
        return 0
    if q in hay or q.replace(" ", "") in squashed:
        return 90
    hay_tokens = set(_tokens(hay))
    got = 0.0
    for w in words:
        if w in hay_tokens:
            got += 1
        elif any(t.startswith(w) for t in hay_tokens) or w in squashed:
            got += 0.8
        else:
            best = max((difflib.SequenceMatcher(None, w, t).ratio() for t in hay_tokens), default=0)
            if best >= 0.8:
                got += 0.7
    return int(80 * got / len(words))


def t_search(a):
    """Find entities by name, id, area or device, and everything that uses one.

    Two questions that otherwise take five calls: "which entity is the pool heat
    pump" and "what breaks if I rename this sensor". The second is answered by Home
    Assistant's own search/related, which also finds automations and scripts written
    in YAML -- those have no config API, so a text search would miss them.
    """
    query = (a.get("query") or "").strip()
    domain = (a.get("domain") or "").strip()
    area_q = (a.get("area") or "").strip().lower()
    limit = int(a.get("limit") or 25)
    res = core("GET", "/states")
    states = res.get("body")
    if not isinstance(states, list):
        return not_answering(res)
    ents = ws_cmd("config/entity_registry/list")
    devs = ws_cmd("config/device_registry/list")
    areas = ws_cmd("config/area_registry/list")
    ents = {e["entity_id"]: e for e in ents} if isinstance(ents, list) else {}
    devs = {d["id"]: d for d in devs} if isinstance(devs, list) else {}
    # The registry list leaves aliases out; only the full entries carry them. Since
    # 2026.x a None among them stands for "the entity's own name".
    aliases = {}
    if query and ents:
        full = ws_cmd("config/entity_registry/get_entries", {"entity_ids": list(ents)})
        if isinstance(full, dict) and not full.get("error"):
            aliases = {eid: [x for x in (e.get("aliases") or []) if isinstance(x, str)]
                       for eid, e in full.items() if isinstance(e, dict)}
    area_name = {x["area_id"]: x["name"] for x in areas} if isinstance(areas, list) else {}
    hits = []
    for st in states:
        eid = st["entity_id"]
        if domain and not eid.startswith(domain + "."):
            continue
        reg = ents.get(eid, {})
        dev = devs.get(reg.get("device_id") or "", {})
        area_id = reg.get("area_id") or dev.get("area_id")
        area = area_name.get(area_id, "")
        if area_q and area_q not in area.lower() and area_q != (area_id or ""):
            continue
        name = st.get("attributes", {}).get("friendly_name") or ""
        fields = [eid, name, area, dev.get("name_by_user") or dev.get("name") or "",
                  " ".join(aliases.get(eid, [])), reg.get("original_name") or ""]
        score = _score(query, fields) if query else 100
        if score >= 50:
            hits.append((score, eid, {"entity_id": eid, "name": name, "state": st.get("state"),
                                      "area": area or None, "device": fields[3] or None, "score": score}))
    hits.sort(key=lambda h: (-h[0], h[1]))
    out = {"matches": len(hits), "entities": [{k: v for k, v in h[2].items() if v is not None}
                                              for h in hits[:limit]]}
    target = query if query in ents or any(st["entity_id"] == query for st in states) else None
    if target:
        rel = ws_cmd("search/related", {"item_type": "entity", "item_id": target})
        if isinstance(rel, dict) and not rel.get("error"):
            out["used_by"] = {k: v for k, v in rel.items()
                              if k in ("automation", "script", "scene", "group", "person", "automation_blueprint",
                                       "script_blueprint")}
            out["belongs_to"] = {k: v for k, v in rel.items()
                                 if k in ("area", "device", "integration", "config_entry", "floor", "label")}
            if not out["used_by"]:
                # Home Assistant indexes references in triggers, conditions and targets, not
                # inside templates: "nothing" from search/related is not "unused".
                out["used_by"] = ("nothing Home Assistant indexes: no automation, script, scene or group names it "
                                  "directly. A mention inside a template is not indexed; ha_file action=search "
                                  "finds those.")
            out["note"] = ("used_by covers automations, scripts and scenes, including YAML ones. Dashboards and "
                           "templates are not indexed; search the files with ha_file action=search for those.")
    elif query and a.get("in_config"):
        out["in_config"] = _search_configs(query)
    return out


def _search_configs(query):
    """Automations and scripts whose configuration mentions the query, via the config API."""
    rx = re.compile(re.escape(query), re.I)
    found = []
    res = core("GET", "/states")
    states = res.get("body")
    if not isinstance(states, list):
        return not_answering(res)
    script_ids = _unique_ids("script")
    for st in states:
        eid = st["entity_id"]
        if eid.startswith("automation."):
            cid, kind = st.get("attributes", {}).get("id"), "automation"
        elif eid.startswith("script."):
            cid, kind = script_ids.get(eid, eid.split(".", 1)[1]), "script"
        else:
            continue
        if not cid:
            continue
        cfg = core("GET", f"/config/{kind}/config/{cid}")
        if cfg.get("status") == 200 and rx.search(json.dumps(cfg.get("body"), ensure_ascii=False)):
            found.append({"entity_id": eid, "name": st.get("attributes", {}).get("friendly_name"), "id": cid})
    return found


# ---------------------------------------------------------------------- overview
def not_answering(res):
    """The answer when Home Assistant returned something other than what was asked for.

    While Core starts or restarts, the Supervisor answers in its place with a line of
    text ("502: Bad Gateway"). Code that expected a list then failed on it with
    "string indices must be integers", which says nothing about the actual cause.
    """
    body = res.get("body")
    return {"error": f"Home Assistant did not answer as expected (HTTP {res.get('status') or 'no connection'}); "
                     "it may be starting or restarting. Try again in a minute.",
            "detail": res.get("error") or (body[:300] if isinstance(body, str) else None)}


def t_overview(a):
    """What needs attention, in one call: the questions you ask first when something is off."""
    res = core("GET", "/states")
    states = res.get("body")
    if not isinstance(states, list):
        return not_answering(res)
    cfg = core("GET", "/config").get("body")
    cfg = cfg if isinstance(cfg, dict) else {}
    by_domain = {}
    for st in states:
        by_domain[st["entity_id"].split(".", 1)[0]] = by_domain.get(st["entity_id"].split(".", 1)[0], 0) + 1
    reg = ws_cmd("config/entity_registry/list")
    disabled = {e["entity_id"] for e in reg if e.get("disabled_by")} if isinstance(reg, list) else set()
    unavailable = sorted(st["entity_id"] for st in states
                         if st["state"] == "unavailable" and st["entity_id"] not in disabled
                         and not st.get("attributes", {}).get("restored"))
    updates = [{"entity_id": st["entity_id"], "title": st["attributes"].get("title"),
                "installed": st["attributes"].get("installed_version"),
                "latest": st["attributes"].get("latest_version")}
               for st in states if st["entity_id"].startswith("update.") and st["state"] == "on"]
    repairs = ws_cmd("repairs/list_issues")
    repairs = [{"domain": i.get("domain"), "issue": i.get("translation_key") or i.get("issue_id"),
                "severity": i.get("severity"), "placeholders": i.get("translation_placeholders")}
               for i in (repairs.get("issues", []) if isinstance(repairs, dict) else [])
               if not i.get("ignored") and i.get("active", True)]
    entries = ws_cmd("config_entries/get")
    broken = [{"domain": e["domain"], "title": e["title"], "state": e["state"], "reason": e.get("reason")}
              for e in (entries if isinstance(entries, list) else [])
              if e.get("state") not in ("loaded", "not_loaded") and not e.get("disabled_by")]
    notes = ws_cmd("persistent_notification/get")
    errors = ws_cmd("system_log/list")
    addons = sup("GET", "/addons").get("body")
    addons = addons if isinstance(addons, dict) else {}
    stopped = [x["slug"] for x in (addons.get("data") or {}).get("addons", [])
               if x.get("state") in ("error",)]
    out = {
        "home_assistant": {k: cfg.get(k) for k in ("version", "location_name", "time_zone", "state",
                                                   "safe_mode", "recovery_mode") if cfg.get(k) is not None},
        "entities": {"total": len(states), "by_domain": dict(sorted(by_domain.items(), key=lambda x: -x[1]))},
        "unavailable": {"count": len(unavailable), "entities": unavailable[:60]},
        "updates": updates,
        "repairs": repairs,
        "integrations_failing": broken,
        "addons_in_error": stopped,
        "notifications": [{"title": n.get("title"), "message": (n.get("message") or "")[:300]}
                          for n in (notes if isinstance(notes, list) else [])],
        "log": {"errors": sum(1 for e in errors if e.get("level") in ("ERROR", "CRITICAL")),
                "warnings": sum(1 for e in errors if e.get("level") == "WARNING")}
        if isinstance(errors, list) else errors,
    }
    return out


# ------------------------------------------------------------------------ camera
def t_camera(a):
    """A camera snapshot as an image the model can actually look at."""
    eid = a["entity_id"].strip()
    if not eid.startswith("camera."):
        return {"error": "entity_id must be a camera.* entity"}
    params = {"width": int(a.get("width") or 1024)}
    res = _http(CORE_REST, "GET", f"/camera_proxy/{eid}", params=params, timeout=30, raw=True)
    if res.get("status") != 200 or not res.get("data"):
        return {"error": f"no image from {eid}", "status": res.get("status"), "detail": res.get("error")}
    ctype = res.get("content_type") or "image/jpeg"
    if not ctype.startswith("image/"):
        return {"error": f"{eid} returned {ctype}, not an image"}
    return {"__content__": [
        {"type": "image", "mimeType": ctype, "data": base64.b64encode(res["data"]).decode()},
        {"type": "text", "text": f"{eid}, {len(res['data'])} bytes, {_local(datetime.now().timestamp())}"}]}


# -------------------------------------------------------------------- dashboards
def _pointer(path):
    if path in ("", "/"):
        return []
    if not path.startswith("/"):
        raise ValueError(f"a path starts with /, as in /views/0/cards/2 (got {path!r})")
    return [p.replace("~1", "/").replace("~0", "~") for p in path[1:].split("/")]


def _step(node, key):
    if isinstance(node, list):
        return node[int(key)]
    return node[key]


def _apply(doc, op):
    """One JSON Patch operation (add, replace, remove, move) applied in place."""
    kind, parts = op.get("op"), _pointer(op.get("path", ""))
    if not parts:
        raise ValueError("the whole dashboard cannot be patched at once; use a path below it")
    parent = doc
    for key in parts[:-1]:
        parent = _step(parent, key)
    last = parts[-1]
    if kind == "move":
        value = _apply(doc, {"op": "remove", "path": op["from"]})
        return _apply(doc, {"op": "add", "path": op["path"], "value": value})
    if isinstance(parent, list):
        idx = len(parent) if last == "-" else int(last)
        if kind == "add":
            parent.insert(idx, op["value"])
        elif kind == "replace":
            parent[idx] = op["value"]
        elif kind == "remove":
            return parent.pop(idx)
        else:
            raise ValueError(f"unsupported op: {kind}")
    else:
        if kind in ("add", "replace"):
            if kind == "replace" and last not in parent:
                raise KeyError(last)
            parent[last] = op["value"]
        elif kind == "remove":
            return parent.pop(last)
        else:
            raise ValueError(f"unsupported op: {kind}")
    return None


def t_dashboard(a):
    """Read a dashboard, or part of one, and change it a piece at a time.

    Saving a dashboard means sending the whole configuration back, and a real one
    runs to hundreds of kilobytes -- far too much to pass through a tool argument
    reliably. A patch names only what changes; the add-on reads the current
    configuration, backs it up, applies the patch and saves the result.
    """
    action = a.get("action") or "get"
    if action == "list":
        return ws_cmd("lovelace/dashboards/list")
    if action == "resources":
        return ws_cmd("lovelace/resources/list")
    if action == "resource_add":
        if not a.get("url"):
            return {"error": "url is required, e.g. /local/my-card.js or /hacsfiles/x/x.js"}
        return ws_cmd("lovelace/resources/create", {"url": a["url"], "res_type": a.get("resource_type") or "module"})
    if action == "resource_delete":
        if not a.get("resource_id"):
            return {"error": "resource_id is required (action=resources lists them)"}
        return ws_cmd("lovelace/resources/delete", {"resource_id": a["resource_id"]})
    url_path = a.get("url_path") or None
    if url_path in ("lovelace", "default"):
        url_path = None
    if action == "create":
        if not (url_path and "-" in url_path and a.get("title")):
            return {"error": "create needs url_path (it must contain a hyphen, e.g. dashboard-energy) and title"}
        res = ws_cmd("lovelace/dashboards/create", {"url_path": url_path, "title": a["title"],
                                                   "icon": a.get("icon") or "mdi:view-dashboard",
                                                   "show_in_sidebar": a.get("show_in_sidebar", True) is not False,
                                                   "require_admin": bool(a.get("require_admin")), "mode": "storage"})
        if isinstance(res, dict) and res.get("error"):
            return res
        cfg = _json_arg(a, "config_json")
        if isinstance(cfg, dict):
            saved = ws_cmd("lovelace/config/save", {"url_path": url_path, "config": cfg})
            if isinstance(saved, dict) and saved.get("error"):
                return {"created": res, "config_error": saved}
        return {"created": res}
    if action == "delete":
        dashes = ws_cmd("lovelace/dashboards/list")
        dash = next((d for d in dashes if d.get("url_path") == url_path), None) if isinstance(dashes, list) else None
        if not dash:
            return {"error": f"no dashboard with url_path {url_path!r}; the default dashboard cannot be deleted"}
        cfg = ws_cmd("lovelace/config", {"url_path": url_path})
        saved = backup(f"dashboard_{url_path}.json",
                       json.dumps({"dashboard": dash, "config": cfg}, ensure_ascii=False, indent=1))
        res = ws_cmd("lovelace/dashboards/delete", {"dashboard_id": dash["id"]})
        if isinstance(res, dict) and res.get("error"):
            return dict(res, backup=saved)
        return {"deleted": url_path, "backup": saved}
    if action == "save":
        new = _json_arg(a, "config_json")
        if not isinstance(new, dict) or "views" not in new and "strategy" not in new:
            return {"error": "config_json must be a complete dashboard: an object with views (or a strategy)"}
        cur = ws_cmd("lovelace/config", {"url_path": url_path})
        saved = backup(f"dashboard_{url_path or 'lovelace'}.json", json.dumps(cur, ensure_ascii=False, indent=1))
        res = ws_cmd("lovelace/config/save", {"url_path": url_path, "config": new})
        if isinstance(res, dict) and res.get("error"):
            return dict(res, backup=saved)
        return {"saved": url_path or "lovelace", "backup": saved}
    cfg = ws_cmd("lovelace/config", {"url_path": url_path})
    if not isinstance(cfg, dict) or cfg.get("error"):
        return cfg
    if action == "get":
        node = cfg
        try:
            for key in _pointer(a.get("path") or ""):
                node = _step(node, key)
        except (KeyError, IndexError, ValueError) as e:
            return {"error": f"path not found: {e}"}
        if not a.get("path"):
            views = [{"index": i, "path": v.get("path"), "title": v.get("title"),
                      "type": v.get("type"), "sections": len(v.get("sections") or []),
                      "cards": len(v.get("cards") or [])} for i, v in enumerate(cfg.get("views") or [])]
            if a.get("summary", True):
                return {"url_path": url_path or "lovelace", "views": views,
                        "hint": "Pass path=/views/<index> for one view, or summary=false for everything."}
        return node
    if action != "patch":
        return {"error": f"unknown action: {action}"}
    ops = json.loads(a["patch_json"]) if isinstance(a.get("patch_json"), str) else a.get("patch_json")
    if isinstance(ops, dict):
        ops = [ops]
    if not isinstance(ops, list) or not ops:
        return {"error": "patch_json must be a JSON Patch list, e.g. "
                         '[{"op":"replace","path":"/views/0/title","value":"Home"}]'}
    saved = backup(f"dashboard_{url_path or 'lovelace'}.json", json.dumps(cfg, ensure_ascii=False, indent=1))
    new = json.loads(json.dumps(cfg))
    for i, op in enumerate(ops):
        try:
            _apply(new, op)
        except (KeyError, IndexError, ValueError, TypeError) as e:
            return {"error": f"operation {i} ({op.get('op')} {op.get('path')}) failed: {e!r}; nothing was saved"}
    res = ws_cmd("lovelace/config/save", {"url_path": url_path, "config": new})
    if isinstance(res, dict) and res.get("error"):
        return res
    return {"saved": url_path or "lovelace", "operations": len(ops), "backup": saved}


# ------------------------------------------------------------------------ backups
def backup(label, content):
    """Keep the previous version of whatever is about to be overwritten or deleted.

    Every write tool calls this BEFORE it changes anything, and refuses to go ahead
    when it fails: an edit that cannot be undone is worse than an edit that did not
    happen. The copies land in the share folder, next to everything else the add-on
    writes, and only the newest BACKUP_KEEP are kept.
    """
    os.makedirs(BACKUP_DIR, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", label).strip("_")[:120] or "item"
    path = os.path.join(BACKUP_DIR, f"{datetime.now(TZ).strftime('%Y%m%d-%H%M%S-%f')}_{safe}")
    with open(path, "wb" if isinstance(content, bytes) else "w") as f:
        f.write(content)
    try:
        old = sorted(os.listdir(BACKUP_DIR))[:-BACKUP_KEEP]
        for name in old:
            os.remove(os.path.join(BACKUP_DIR, name))
    except Exception as e:
        log(f"pruning old backups failed: {e}", "warning")
    return path


# ------------------------------------------------------------ files under /config
def file_mode():
    mode = OPTIONS.get("file_access") or "read_only"
    return mode if mode in ("off", "read_only", "read_write") else "read_only"


def _resolve(path):
    """Map a user-supplied path onto CONFIG_DIR, refusing anything that escapes it.

    People write the same file as `template.yaml`, `/config/template.yaml` or
    `/homeassistant/template.yaml`; all three mean the file in Home Assistant's
    configuration directory. The resolved path is checked AFTER symlinks are
    followed, so a link cannot lead out of the directory either.
    """
    rel = (path or "").strip().replace("\\", "/").lstrip("/")
    for prefix in ("config/", "homeassistant/"):
        if rel.startswith(prefix):
            rel = rel[len(prefix):]
    if rel in ("config", "homeassistant"):
        rel = ""
    root = os.path.realpath(CONFIG_DIR)
    full = os.path.realpath(os.path.join(root, rel))
    if full != root and not full.startswith(root + os.sep):
        raise ValueError(f"{path!r} lies outside the Home Assistant configuration directory")
    return full, "" if full == root else os.path.relpath(full, root)


def _is_secrets(rel):
    """A secrets.yaml anywhere: Home Assistant's own, ESPHome's, one inside a package."""
    return os.path.basename(rel) == "secrets.yaml"


def _refusal(rel, writing):
    """Why this file may not be touched, or None. Applies whatever file_access says."""
    parts = rel.split(os.sep) if rel else []
    top, name = (parts[0] if parts else ""), (parts[-1] if parts else "")
    # Login data: refresh tokens, password hashes, the Nabu Casa account. The model
    # has no use for them, and a tool response is not a place a credential belongs.
    if (top == ".storage" and (name.startswith("auth") or name == "onboarding")) or top == ".cloud":
        return "this file holds login credentials and is never read or written by this add-on"
    # The rest of .storage holds the credentials of every integration as well
    # (core.config_entries, application_credentials). A client with the read-only token
    # may look, not obtain the means to act elsewhere.
    if top == ".storage" and READONLY_CALL.get():
        return ("this client connected with the read-only token, and .storage holds the credentials of "
                "integrations; the registry and dashboard tools show what it contains")
    if writing and top == ".storage":
        return ("Home Assistant owns .storage and overwrites it from memory; a change made here "
                "is lost or corrupts the file. Use the registry, dashboard or config tools instead")
    if writing and _is_secrets(rel):
        return ("secrets.yaml is shown with its values masked, so a rewrite from that would destroy "
                "every secret. Edit it by hand")
    return None


def _mask_secrets(text):
    """secrets.yaml with the keys intact and every value replaced.

    Fails closed: if the file cannot be parsed, nothing is returned at all, because
    a line-by-line mask would leak a multi-line value.
    """
    import yaml
    try:
        data = yaml.load(text, Loader=_yaml_loader()) or {}
    except Exception:
        data = None
    if not isinstance(data, dict):
        return "# secrets.yaml could not be parsed, so its content is withheld rather than half-masked"
    return "".join(f"{k}: \"********\"\n" for k in data) + \
        "# values masked by the MCP add-on; the keys are what !secret refers to\n"


def _yaml_loader():
    """A SafeLoader that accepts Home Assistant's own tags (!include, !secret, !input ...).

    Only used to CHECK a file, never to interpret it, so every custom tag simply
    becomes None. Without this, a perfectly valid configuration.yaml fails to load.
    """
    import yaml

    class Loader(yaml.SafeLoader):
        pass
    Loader.add_multi_constructor("!", lambda loader, suffix, node: None)
    return Loader


def _yaml_error(text):
    try:
        import yaml
        yaml.load(text, Loader=_yaml_loader())
        return None
    except Exception as e:
        mark = getattr(e, "problem_mark", None)
        where = f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        return f"{getattr(e, 'problem', None) or e}{where}"


# What to do after a file changed, so the change actually takes effect.
RELOAD_HINTS = {
    "automations.yaml": "automation.reload", "scripts.yaml": "script.reload",
    "scenes.yaml": "scene.reload", "groups.yaml": "group.reload",
    "customize.yaml": "homeassistant.reload_core_config",
}
SKIP_DIRS = {".git", "__pycache__", "deps", ".cache", "tts", ".cloud", "node_modules"}
MAX_FILE = 5 * 1024 * 1024


def _after_write(rel):
    base = os.path.basename(rel)
    if base in RELOAD_HINTS:
        return f"Takes effect after {RELOAD_HINTS[base]} (call it with ha_service)."
    if rel.endswith((".yaml", ".yml")):
        return ("Run ha_check_config, then reload what the file configures (for instance "
                "template.reload) or restart Home Assistant.")
    return None


def _walk(full, recursive):
    if not recursive:
        for name in sorted(os.listdir(full)):
            yield os.path.join(full, name)
        return
    for dirpath, dirs, files in os.walk(full):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        for name in sorted(dirs) + sorted(files):
            yield os.path.join(dirpath, name)


def _read_text(full):
    if os.path.getsize(full) > MAX_FILE:
        return None, f"file is larger than {MAX_FILE // 1024 // 1024} MB"
    with open(full, "rb") as f:
        data = f.read()
    if b"\x00" in data[:8192]:
        return None, f"binary file ({len(data)} bytes)"
    return data.decode("utf-8", "replace"), None


def t_file(a):
    mode = file_mode()
    if mode == "off":
        return {"error": "file access is switched off in the add-on configuration (option file_access)"}
    if not os.path.isdir(CONFIG_DIR):
        return {"error": f"{CONFIG_DIR} is not mounted. Restart the add-on after updating it, so the "
                         "Supervisor mounts the Home Assistant configuration directory."}
    action = a.get("action") or "read"
    writing = action in ("write", "edit", "delete")
    if writing and mode != "read_write":
        return {"error": f"file access is '{mode}'. Set the add-on option file_access to read_write "
                         "to allow writing."}
    try:
        full, rel = _resolve(a.get("path", ""))
    except ValueError as e:
        return {"error": str(e)}
    reason = _refusal(rel, writing)
    if reason:
        return {"error": reason, "path": rel}

    if action in ("list", "search"):
        if not os.path.isdir(full):
            return {"error": f"not a directory: {rel or '/'}"}
        root = os.path.realpath(CONFIG_DIR)
        pattern = a.get("pattern") or ("*.yaml" if action == "search" else "*")
        recursive = bool(a.get("recursive", action == "search"))
        if action == "list":
            out = []
            for p in _walk(full, recursive):
                r = os.path.relpath(p, root)
                if not (fnmatch.fnmatch(os.path.basename(p), pattern) or fnmatch.fnmatch(r, pattern)):
                    continue
                st = os.stat(p)
                out.append({"path": r, "type": "dir" if os.path.isdir(p) else "file",
                            "bytes": None if os.path.isdir(p) else st.st_size,
                            "modified": datetime.fromtimestamp(st.st_mtime, TZ).strftime("%Y-%m-%d %H:%M")})
            return {"count": len(out), "entries": out[:1000], "truncated": len(out) > 1000}
        try:
            rx = re.compile(a["query"], re.IGNORECASE)
        except KeyError:
            return {"error": "search needs a query"}
        except re.error as e:
            return {"error": f"invalid regular expression: {e}"}
        hits, files = [], 0
        for p in _walk(full, recursive):
            r = os.path.relpath(p, root)
            # Judged by where a link points, as read does: a symlink named notes.txt that
            # leads to .storage/auth is .storage/auth.
            real = os.path.realpath(p)
            if real != root and not real.startswith(root + os.sep):
                continue
            rr = os.path.relpath(real, root)
            if os.path.isdir(p) or _refusal(r, False) or _refusal(rr, False):
                continue
            if not (fnmatch.fnmatch(os.path.basename(p), pattern) or fnmatch.fnmatch(r, pattern)):
                continue
            text, _ = _read_text(p)
            if text is None:
                continue
            if _is_secrets(r) or _is_secrets(rr):
                text = _mask_secrets(text)
            files += 1
            for n, line in enumerate(text.splitlines(), 1):
                if rx.search(line):
                    hits.append({"file": r, "line": n, "text": line.strip()[:300]})
            if len(hits) >= 300:
                break
        return {"files_searched": files, "hits": hits[:300], "truncated": len(hits) >= 300}

    if action == "read":
        if os.path.isdir(full):
            return t_file({"action": "list", "path": rel})
        if not os.path.exists(full):
            return {"error": f"no such file: {rel}"}
        text, why = _read_text(full)
        if text is None:
            return {"error": why, "path": rel}
        if _is_secrets(rel):
            text = _mask_secrets(text)
        lines = text.splitlines(keepends=True)
        first = max(int(a.get("start_line") or 1), 1)
        count = int(a.get("max_lines") or 0) or len(lines)
        part = lines[first - 1:first - 1 + count]
        out = {"path": rel, "total_lines": len(lines), "content": "".join(part)}
        if first > 1 or len(part) < len(lines):
            out["lines"] = f"{first}-{first + len(part) - 1}"
        return out

    if action == "delete":
        if not os.path.isfile(full):
            return {"error": f"no such file: {rel} (directories are not deleted)"}
        with open(full, "rb") as f:
            saved = backup("file_" + rel, f.read())
        os.remove(full)
        return {"deleted": rel, "backup": saved}

    if action not in ("write", "edit"):
        return {"error": f"unknown action: {action}"}
    if os.path.isdir(full):
        return {"error": f"{rel} is a directory"}
    old = None
    if os.path.exists(full):
        with open(full, "rb") as f:
            old = f.read()
    if action == "edit":
        if old is None:
            return {"error": f"no such file: {rel}"}
        find, repl = a.get("old_text"), a.get("new_text")
        if not find or repl is None:
            return {"error": "edit needs old_text and new_text"}
        text = old.decode("utf-8")
        hits = text.count(find)
        if hits != 1:
            return {"error": f"old_text occurs {hits} times in {rel}; it must match exactly once. "
                             "Include more surrounding lines to make it unique."}
        content = text.replace(find, repl)
    else:
        content = a.get("content")
        if content is None:
            return {"error": "write needs content"}
    if rel.endswith((".yaml", ".yml")):
        problem = _yaml_error(content)
        if problem:
            return {"error": f"not written: the result is not valid YAML ({problem})", "path": rel}
    data = content.encode("utf-8")
    if old == data:
        return {"path": rel, "unchanged": True}
    saved = backup("file_" + rel, old) if old is not None else None
    os.makedirs(os.path.dirname(full), exist_ok=True)
    # Write beside the target and rename over it, so Home Assistant never reads a
    # half-written file.
    tmp = f"{full}.mcp-{secrets.token_hex(4)}"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, full)
    out = {"path": rel, "bytes": len(data), "created": old is None, "backup": saved}
    hint = _after_write(rel)
    if hint:
        out["next"] = hint
    return out


def t_check_config(a):
    """Validate the YAML configuration the way the UI's "Check configuration" does."""
    res = core("POST", "/config/core/check_config")
    return res.get("body") if res.get("status") == 200 else res


# ------------------------------------------------------------------------ traces
def _trace_item_id(entity_id):
    """Traces are stored under the automation's unique id, not under its entity id."""
    reg = ws_cmd("config/entity_registry/get", {"entity_id": entity_id})
    if isinstance(reg, dict) and reg.get("unique_id"):
        return str(reg["unique_id"])
    return entity_id.split(".", 1)[1]


def _trace_bucket(path, domain):
    head = path.split("/", 1)[0]
    if head == "trigger":
        return "trigger"
    if head == "condition":
        return "condition"
    if head in ("action", "sequence") or (domain == "script" and head.isdigit()):
        return "action"
    return None


def _trace_detail(entity_id, domain, trace, sections):
    """A trace boiled down to what explains a run: why it started, which conditions
    held, what each step did and returned. The raw trace repeats every variable at
    every step and is many times larger."""
    steps = {"trigger": [], "condition": [], "action": []}
    for path, entries in (trace.get("trace") or {}).items():
        bucket = _trace_bucket(path, domain)
        if bucket and isinstance(entries, list):
            steps[bucket] += [dict(e, path=path) for e in entries]
    for lst in steps.values():
        lst.sort(key=lambda e: (e.get("timestamp", ""), e.get("path", "")))
    out = {"entity_id": entity_id, "run_id": trace.get("run_id"),
           "timestamp": trace.get("timestamp"), "state": trace.get("state"),
           "script_execution": trace.get("script_execution")}
    if steps["trigger"]:
        first = steps["trigger"][0]
        vars_ = (first.get("changed_variables") or {}).get("trigger") or \
                (first.get("variables") or {}).get("trigger") or {}
        trig = {k: vars_.get(k) for k in ("platform", "description", "entity_id") if vars_.get(k)}
        for k in ("from_state", "to_state"):
            if isinstance(vars_.get(k), dict):
                trig[k] = vars_[k].get("state")
        if first.get("error"):
            trig["error"] = first["error"]
        out["trigger"] = trig
    elif trace.get("trigger"):
        out["trigger"] = {"description": trace["trigger"]}
    out["conditions"] = [{k: v for k, v in {"path": c["path"], "result": (c.get("result") or {}).get("result"),
                                            "error": c.get("error")}.items() if v is not None}
                         for c in steps["condition"]]
    actions, last = [], None
    for s in steps["action"]:
        item = {"path": s["path"], "timestamp": s.get("timestamp")}
        for k in ("result", "error", "child_id"):
            if s.get(k):
                item[k] = s[k]
        variables = s.get("changed_variables") or {}
        # `context` changes on every step and says nothing about the run.
        useful = {k: v for k, v in variables.items() if v is not None and k not in ("trigger", "context")}
        fingerprint = json.dumps(useful, sort_keys=True, default=str)
        if useful and fingerprint != last:
            item["variables"] = useful
            last = fingerprint
        actions.append(item)
    out["actions"] = actions
    cfg = trace.get("config") or {}
    out["config"] = {"alias": cfg.get("alias"), "mode": cfg.get("mode", "single")}
    if trace.get("error"):
        out["error"] = trace["error"]
    if sections:
        keep = {s.strip() for s in sections.split(",")} | {"entity_id", "run_id", "timestamp", "state",
                                                           "script_execution"}
        keep |= {"conditions"} if "condition" in keep else set()
        keep |= {"actions"} if "action" in keep else set()
        out = {k: v for k, v in out.items() if k in keep}
    return {k: v for k, v in out.items() if v not in (None, [], {})}


def t_traces(a):
    entity_id = a["entity_id"].strip()
    domain = entity_id.split(".", 1)[0]
    if domain not in ("automation", "script"):
        return {"error": "entity_id must be an automation.* or script.* entity"}
    item_id = _trace_item_id(entity_id)
    if a.get("run_id"):
        trace = ws_cmd("trace/get", {"domain": domain, "item_id": item_id, "run_id": a["run_id"]})
        if not isinstance(trace, dict) or trace.get("error"):
            return trace
        return _trace_detail(entity_id, domain, trace, a.get("sections"))
    runs = ws_cmd("trace/list", {"domain": domain, "item_id": item_id})
    if isinstance(runs, dict):
        return runs
    runs = list(reversed(runs or []))
    limit = int(a.get("limit") or 10)
    out = {"entity_id": entity_id, "stored": len(runs), "runs": [
        {k: v for k, v in {"run_id": r.get("run_id"), "start": (r.get("timestamp") or {}).get("start"),
                           "state": r.get("state"), "trigger": r.get("trigger"),
                           "execution": r.get("script_execution"), "error": r.get("error"),
                           "last_step": r.get("last_step")}.items() if v}
        for r in runs[:limit]]}
    if not runs:
        # "No traces" has four different causes; say which one applies.
        st = core("GET", f"/states/{entity_id}")
        body = st.get("body") if st.get("status") == 200 else None
        if not isinstance(body, dict):
            out["why"] = f"{entity_id} does not exist"
        elif body.get("state") == "off":
            out["why"] = "it is switched off, so it never runs"
        elif not body.get("attributes", {}).get("last_triggered"):
            out["why"] = "it has never run since it was created"
        else:
            out["why"] = ("it has run, but no traces are stored: they are kept in memory and lost on a "
                          "restart, and stored_traces may be 0 in its configuration")
    else:
        out["hint"] = "Pass a run_id to see why that run did what it did."
    return out


# ------------------------------------------------------- subscriptions and caches
async def _ws_stream_run(cmd, done, timeout):
    import websockets
    async with websockets.connect(CORE_WS, max_size=60_000_000, open_timeout=20) as ws:
        await ws.recv()
        await ws.send(json.dumps({"type": "auth", "access_token": SUPERVISOR}))
        auth = json.loads(await ws.recv())
        if auth.get("type") != "auth_ok":
            return {"error": "authentication on the core websocket was refused", "detail": auth}
        await ws.send(json.dumps(dict(cmd, id=1)))
        out = {"result": None, "events": []}
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            left = deadline - loop.time()
            if left <= 0:
                out["timed_out"] = True
                return out
            try:
                r = json.loads(await asyncio.wait_for(ws.recv(), timeout=left))
            except asyncio.TimeoutError:
                out["timed_out"] = True
                return out
            if r.get("id") != 1:
                continue
            if r.get("type") == "result":
                if not r.get("success"):
                    return {"error": r.get("error")}
                out["result"] = r.get("result")
            elif r.get("type") == "event":
                out["events"].append(r.get("event"))
                if done(r.get("event")):
                    return out


def ws_stream(cmd_type, params=None, done=lambda event: False, timeout=20):
    """A websocket subscription: its result, then events until `done(event)` or the timeout.

    Some answers only come as a stream -- system health sends what it has at once and
    the slow parts (a cloud check, a database size) as they finish.
    """
    try:
        return asyncio.run(_ws_stream_run({**(params or {}), "type": cmd_type}, done, timeout))
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}


_CACHE = {}
_CACHE_LOCK = threading.Lock()


def cached(key, ttl, fn):
    """fn(), remembered for ttl seconds. Errors are not remembered."""
    now = datetime.now(timezone.utc).timestamp()
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if hit and now - hit[0] < ttl:
            return hit[1]
    value = fn()
    if not (isinstance(value, dict) and value.get("error")):
        with _CACHE_LOCK:
            _CACHE[key] = (now, value)
    return value


def ha_language():
    """The language Home Assistant is set to, for names and descriptions in its own words."""
    def fetch():
        res = core("GET", "/config")
        body = res.get("body") if isinstance(res.get("body"), dict) else {}
        return {"language": body.get("language") or "en"}
    return cached("language", 600, fetch).get("language") or "en"


def translations(category, integration=None, config_flow=None, english=False):
    """Home Assistant's translated strings for a category, falling back to English.

    english=True gives only the English strings: a search should find "turn on"
    in a Dutch installation as well as "inschakelen".
    """
    lang = "en" if english else ha_language()

    def fetch(language):
        params = {"language": language, "category": category}
        if integration:
            params["integration"] = integration if isinstance(integration, list) else [integration]
        if config_flow is not None:
            params["config_flow"] = config_flow
        res = ws_cmd("frontend/get_translations", params)
        return res.get("resources", {}) if isinstance(res, dict) and not res.get("error") else {}
    key = f"tr:{category}:{integration}:{config_flow}"
    english = cached(key + ":en", 600, lambda: fetch("en"))
    if lang == "en":
        return english
    return {**english, **cached(f"{key}:{lang}", 600, lambda: fetch(lang))}


def _seg(value):
    """A value as one segment of a URL path: it cannot add a segment or a query."""
    return urllib.parse.quote(str(value).strip(), safe="")


DOMAIN_RE = re.compile(r"^[a-z0-9_]+$")


def _csv(value):
    if isinstance(value, list):
        return [str(x).strip() for x in value if str(x).strip()]
    return [x.strip() for x in str(value or "").split(",") if x.strip()]


def _json_arg(a, key, default=None):
    """A *_json argument as a value; a client that already sent an object is fine too."""
    raw = a.get(key)
    if raw in (None, ""):
        return default
    return json.loads(raw) if isinstance(raw, str) else raw


def _words_match(words, text):
    text = text.casefold()
    return all(w in text for w in words)


# ------------------------------------------------------------------ ha_actions
def _flat_fields(fields, section=None):
    """A service's fields, with those inside a collapsible section brought up one level."""
    for name, f in (fields or {}).items():
        if isinstance(f, dict) and "fields" in f and "selector" not in f:
            yield from _flat_fields(f["fields"], name)
        else:
            yield name, (f or {}), section


def _service_catalog():
    return cached("services", 120, lambda: ws_cmd("get_services"))


def _describe_service(domain, svc, desc, tr, selectors=True):
    key = f"component.{domain}.services.{svc}"
    fields = {}
    for fname, f, section in _flat_fields(desc.get("fields")):
        info = {
            "name": tr.get(f"{key}.fields.{fname}.name") or f.get("name"),
            "description": tr.get(f"{key}.fields.{fname}.description") or f.get("description"),
            "required": True if f.get("required") else None,
            "example": f.get("example"),
            "default": f.get("default"),
            "section": section,
            "selector": f.get("selector") if selectors else None,
            "filter": f.get("filter"),
        }
        fields[fname] = {k: v for k, v in info.items() if v not in (None, "", {})}
    out = {"action": f"{domain}.{svc}",
           "name": tr.get(f"{key}.name") or desc.get("name") or svc,
           "description": tr.get(f"{key}.description") or desc.get("description") or "",
           "fields": fields}
    if "target" in desc:
        # An empty target accepts any entity, device, area, floor or label.
        out["target"] = desc.get("target") or {}
    if desc.get("response"):
        out["response"] = "optional" if desc["response"].get("optional") else "required"
    return out


def t_actions(a):
    """What Home Assistant can do: actions (services) with their fields, found by words."""
    catalog = _service_catalog()
    if not isinstance(catalog, dict) or catalog.get("error"):
        return not_answering({"status": 0, "error": catalog})
    query = (a.get("query") or "").strip().casefold()
    domain = (a.get("domain") or "").strip().lower()
    limit = int(a.get("limit") or 10)
    if not query and not domain:
        return {"domains": {d: sorted(s) for d, s in sorted(catalog.items())},
                "hint": "Pass query (words) or domain for the fields of each action."}
    tr = translations("services")
    tr_en = translations("services", english=True) if ha_language() != "en" else {}
    # What the integration is called: "licht aan" should find light.turn_on ("Lamp aanzetten").
    titles = {**translations("title", english=True), **translations("title")}
    words = query.replace("_", " ").replace(".", " ").split()
    scored = []
    for d, services in catalog.items():
        if domain and d != domain:
            continue
        for svc, desc in services.items():
            found = _describe_service(d, svc, desc, tr, selectors=False)
            key = f"component.{d}.services.{svc}"
            head = (f"{found['action']} {found['name']} {tr_en.get(key + '.name', '')} "
                    f"{titles.get(f'component.{d}.title', '')}").replace("_", " ").replace(".", " ").casefold()
            text = f"{head} {found['description']} {tr_en.get(key + '.description', '')} " \
                   f"{' '.join(found['fields'])}".casefold()
            hits = sum(1 for w in words if w in text or w in head)
            if words and not hits:
                continue
            rank = 0 if query in (found["action"], found["name"].casefold()) else \
                1 if _words_match(words, head) else 2
            # Among partial matches, words in the name count for more than words in the description.
            in_head = sum(1 for w in words if w in head)
            scored.append((hits, rank, -in_head, found["action"], d, svc))
    best = max((x[0] for x in scored), default=0)
    partial = bool(words) and best < len(words)
    matches = [(r, act, d, svc) for h, r, ih, act, d, svc in sorted(
        x for x in scored if x[0] == best or not words)]
    out = [_describe_service(d, svc, catalog[d][svc], tr, selectors=bool(a.get("selectors", True)))
           for _, _, d, svc in matches[:limit]]
    for item in out:
        # Some selectors list hundreds of options; they would crowd out everything else.
        if len(json.dumps(item, ensure_ascii=False)) > 6000:
            for f in item["fields"].values():
                f.pop("selector", None)
            item["note"] = "Selectors left out to save space; pass a more specific query to see them."
    result = {"matches": len(matches), "actions": out}
    if partial and matches:
        result["note"] = (f"No action matches every word; these match {best} of {len(words)}. Words are matched "
                          "in English and in Home Assistant's language.")
    if len(matches) > limit:
        result["more"] = f"{len(matches)} actions match; narrow the query or raise limit."
    return result


# ------------------------------------------------------------- ha_fire_event
def t_fire_event(a):
    return core("POST", f"/events/{_seg(a['event_type'])}", _json_arg(a, "data_json", {}))


# ------------------------------------------------------------------ ha_registry
REGISTRY_KEYS = {"entities": "entity_id", "devices": "device_id", "areas": "area_id", "floors": "floor_id",
                 "labels": "label_id", "categories": "category_id"}
REGISTRY_CMD = {"entities": "config/entity_registry", "devices": "config/device_registry",
                "areas": "config/area_registry", "floors": "config/floor_registry",
                "labels": "config/label_registry", "categories": "config/category_registry"}


def _registry_list(what, scope=None):
    if what == "integrations":
        return ws_cmd("config_entries/get")
    if what == "categories":
        if not scope:
            return {"error": "categories need a scope: automation, script, helpers or another integration domain"}
        return ws_cmd("config/category_registry/list", {"scope": scope})
    return ws_cmd(f"{REGISTRY_CMD[what]}/list")


def _registry_item(what, item_id, scope=None):
    """One registry entry as it is now, or an error dict."""
    if what == "entities":
        res = ws_cmd("config/entity_registry/get", {"entity_id": item_id})
        return res if isinstance(res, dict) else {"error": res}
    items = _registry_list(what, scope)
    if not isinstance(items, list):
        return items if isinstance(items, dict) else {"error": items}
    # The device registry lists its entries under "id"; every command about one says device_id.
    key = "id" if what == "devices" else REGISTRY_KEYS[what]
    hit = next((i for i in items if isinstance(i, dict) and i.get(key) == item_id), None)
    if hit is None and what in ("areas", "floors", "labels"):
        # A name is what people say; the id is what the registry wants.
        hit = next((i for i in items if isinstance(i, dict)
                    and str(i.get("name", "")).casefold() == item_id.casefold()), None)
    return hit or {"error": f"no {what[:-1]} {item_id!r}"}


def t_registry(a):
    what = a.get("what") or "entities"
    action = a.get("action") or "list"
    scope = a.get("scope")
    if what not in REGISTRY_CMD and what != "integrations":
        return {"error": f"unknown registry {what!r}"}
    if action == "list":
        return _registry_list(what, scope)
    if what == "integrations":
        return {"error": "integrations are managed with ha_integration and set up with ha_flow"}
    item_id = (a.get("id") or "").strip()
    changes = _json_arg(a, "changes_json", {})
    if not isinstance(changes, dict):
        return {"error": "changes_json must be a JSON object"}
    key = REGISTRY_KEYS[what]
    cmd = REGISTRY_CMD[what]
    scope_arg = {"scope": scope} if what == "categories" else {}
    if what == "categories" and not scope:
        return {"error": "categories need a scope: automation, script, helpers or another integration domain"}
    if action == "create":
        if what in ("entities", "devices"):
            return {"error": f"{what} are created by their integration, not by hand"}
        if not changes.get("name"):
            return {"error": "changes_json needs at least a name"}
        return ws_cmd(f"{cmd}/create", {**changes, **scope_arg})
    if not item_id:
        return {"error": "id is required"}
    if action == "get":
        return _registry_item(what, item_id, scope)
    current = _registry_item(what, item_id, scope)
    if current.get("error"):
        return current
    item_id = current.get("id" if what == "devices" else key) or item_id
    saved = backup(f"registry_{what}_{item_id}.json", json.dumps(current, ensure_ascii=False, indent=1))
    if action == "update":
        if not changes:
            return {"error": "changes_json names nothing to change"}
        out = {}
        if what == "entities" and changes.get("new_entity_id") and changes["new_entity_id"] != item_id:
            # Renaming breaks every automation, script and dashboard that names the old id.
            rel = ws_cmd("search/related", {"item_type": "entity", "item_id": item_id})
            if isinstance(rel, dict) and not rel.get("error"):
                refs = {k: v for k, v in rel.items() if k in ("automation", "script", "scene", "group")}
                if refs:
                    out["still_refer_to_old_id"] = refs
            out["note"] = ("Automations, scripts, templates and dashboards that name the old entity id are not "
                           "updated by Home Assistant; find them with ha_search query=<old id> in_config=true "
                           "and ha_file action=search.")
        res = ws_cmd(f"{cmd}/update", {**changes, key: item_id, **scope_arg})
        if isinstance(res, dict) and res.get("error"):
            return dict(res, backup=saved)
        return dict(out, updated=res, backup=saved)
    if action == "delete":
        if what == "devices":
            res = ws_cmd("config/device_registry/remove", {"device_id": item_id})
            if isinstance(res, dict) and res.get("error"):
                return dict(res, backup=saved, note="An integration only lets a device go when it no longer "
                                                    "knows it; a device that is still connected comes back.")
            return {"removed": item_id, "backup": saved}
        cmd_name = "remove" if what == "entities" else "delete"
        res = ws_cmd(f"{cmd}/{cmd_name}", {key: item_id, **scope_arg})
        if isinstance(res, dict) and res.get("error"):
            return dict(res, backup=saved)
        return {"deleted": item_id, "backup": saved}
    return {"error": f"unknown action {action!r}"}


# --------------------------------------------------------------- ha_integration
def _entry_summary(e):
    keep = ("entry_id", "domain", "title", "state", "reason", "source", "disabled_by", "supports_options",
            "supports_reconfigure", "supports_remove_device", "supported_subentry_types",
            "pref_disable_polling", "pref_disable_new_entities", "error_reason_translation_key")
    return {k: e[k] for k in keep if k in e and e[k] not in (None, [], {}, False)}


def t_integration(a):
    action = a.get("action") or "list"
    entry_id = (a.get("entry_id") or "").strip()
    if action == "list":
        entries = ws_cmd("config_entries/get", {"domain": a["domain"]} if a.get("domain") else {})
        if not isinstance(entries, list):
            return entries
        words = (a.get("query") or "").casefold().split()
        out = [_entry_summary(e) for e in entries
               if not words or _words_match(words, f"{e.get('domain')} {e.get('title')}")]
        failing = [e["entry_id"] for e in out if e.get("state") not in ("loaded", "not_loaded")]
        return {"count": len(out), "entries": out, **({"not_working": failing} if failing else {})}
    if action == "available":
        words = (a.get("query") or "").casefold().split()
        desc = cached("integration_descriptions", 3600, lambda: ws_cmd("integration/descriptions"))
        if not isinstance(desc, dict) or desc.get("error"):
            return desc
        handlers = cached("flow_handlers", 3600,
                          lambda: core("GET", "/config/config_entries/flow_handlers").get("body"))
        handlers = set(handlers) if isinstance(handlers, list) else set()
        configured = ws_cmd("config_entries/get")
        configured = {e.get("domain") for e in configured} if isinstance(configured, list) else set()
        found = []
        for group in ("core", "custom"):
            # Helpers (template, utility_meter, threshold, ...) are listed apart from integrations.
            listed = [(domain, info, kind) for kind in ("integration", "helper")
                      for domain, info in ((desc.get(group) or {}).get(kind) or {}).items()]
            for domain, info, kind in listed:
                name = info.get("name") or domain
                if words and not _words_match(words, f"{domain} {name}".casefold()):
                    continue
                found.append({k: v for k, v in {
                    "domain": domain, "name": name, "custom": group == "custom" or None,
                    "helper": kind == "helper" or None,
                    "integration_type": info.get("integration_type"), "iot_class": info.get("iot_class"),
                    "set_up_here": domain in handlers or info.get("config_flow") or None,
                    "already_configured": domain in configured or None,
                    "supported_by": info.get("supported_by")}.items() if v is not None})
        found.sort(key=lambda x: (x["domain"] != (a.get("query") or "").casefold(), x["name"]))
        limit = int(a.get("limit") or 25)
        return {"matches": len(found), "integrations": found[:limit],
                "hint": "Set one up with ha_flow action=start kind=config handler=<domain>."}
    if not entry_id:
        return {"error": "entry_id is required (ha_integration action=list gives them)"}
    if action == "get":
        entry = ws_cmd("config_entries/get_single", {"entry_id": entry_id})
        if not isinstance(entry, dict) or entry.get("error"):
            return entry
        e = entry.get("config_entry", entry)
        devs = ws_cmd("config/device_registry/list")
        ents = ws_cmd("config/entity_registry/list")
        out = {"entry": e}
        if isinstance(devs, list):
            out["devices"] = [{"id": d["id"], "name": d.get("name_by_user") or d.get("name"),
                               "area_id": d.get("area_id"), "disabled_by": d.get("disabled_by")}
                              for d in devs if d.get("config_entry_id") == entry_id
                              or entry_id in (d.get("config_entries") or [])]
        if isinstance(ents, list):
            mine = [x for x in ents if x.get("config_entry_id") == entry_id]
            out["entities"] = {"count": len(mine), "disabled": sum(1 for x in mine if x.get("disabled_by")),
                               "entity_ids": [x["entity_id"] for x in mine][:200]}
        return out
    if action == "reload":
        return core("POST", f"/config/config_entries/entry/{_seg(entry_id)}/reload")
    if action in ("enable", "disable"):
        return ws_cmd("config_entries/disable",
                      {"entry_id": entry_id, "disabled_by": None if action == "enable" else "user"})
    if action == "settings":
        changes = _json_arg(a, "changes_json", {})
        allowed = {k: v for k, v in (changes or {}).items()
                   if k in ("title", "pref_disable_new_entities", "pref_disable_polling")}
        if not allowed:
            return {"error": "changes_json takes title, pref_disable_new_entities and/or pref_disable_polling; "
                             "the integration's own options are changed with ha_flow kind=options"}
        return ws_cmd("config_entries/update", {"entry_id": entry_id, **allowed})
    if action == "delete":
        entry = ws_cmd("config_entries/get_single", {"entry_id": entry_id})
        saved = backup(f"config_entry_{entry_id}.json", json.dumps(entry, ensure_ascii=False, indent=1))
        res = core("DELETE", f"/config/config_entries/entry/{_seg(entry_id)}")
        res["backup"] = saved
        res["note"] = ("The backup records what the entry was; it cannot restore it. Setting the integration up "
                       "again (ha_flow) creates a new entry.")
        return res
    if action == "diagnostics":
        r = _http(CORE_REST, "GET", f"/diagnostics/config_entry/{_seg(entry_id)}", timeout=120)
        body = r.get("body")
        if r.get("status") != 200:
            return r
        os.makedirs(SHARE, exist_ok=True)
        target = os.path.join(SHARE, f"diagnostics-{re.sub(r'[^A-Za-z0-9_-]+', '_', entry_id)}.json")
        with open(target, "w") as f:
            f.write(json.dumps(body, ensure_ascii=False, indent=1) if not isinstance(body, str) else body)
        return {"file": target, "diagnostics": body}
    if action == "log_level":
        entry = ws_cmd("config_entries/get_single", {"entry_id": entry_id})
        domain = (entry.get("config_entry") or entry).get("domain") if isinstance(entry, dict) else None
        if not domain:
            return {"error": f"no config entry {entry_id!r}", "detail": entry}
        level = (a.get("level") or "debug").upper()
        return ws_cmd("logger/integration_log_level", {"integration": domain, "level": level,
                                                       "persistence": a.get("persistence") or "once"})
    return {"error": f"unknown action {action!r}"}


# ------------------------------------------------------------------------ ha_flow
FLOW_PATHS = {"config": "/config/config_entries/flow", "reconfigure": "/config/config_entries/flow",
              "options": "/config/config_entries/options/flow",
              "subentry": "/config/config_entries/subentries/flow", "repair": "/repairs/issues/fix"}


def _flow_labels(kind, result):
    """The words the UI shows for a step: its title, description and what each field means."""
    handler = result.get("handler")
    subentry_type = None
    if isinstance(handler, list):
        handler, subentry_type = handler[0], (handler[1] if len(handler) > 1 else None)
    step = result.get("step_id")
    if not handler or not step:
        return {}
    if kind == "repair":
        tr = translations("issues", handler)
        base = f"component.{handler}.issues"
        hits = {k[len(base) + 1:]: v for k, v in tr.items() if k.startswith(base) and f".fix_flow.step.{step}." in k}
        return hits
    category = {"options": "options", "subentry": "config_subentries"}.get(kind, "config")
    if kind in ("options", "subentry"):
        # These flows are keyed by the config entry; the words belong to its integration.
        entry = ws_cmd("config_entries/get_single", {"entry_id": handler})
        handler = (entry.get("config_entry") or entry).get("domain") if isinstance(entry, dict) else None
        if not handler:
            return {}
    tr = translations(category, handler, True if category == "config" else None)
    prefix = f"component.{handler}.{category}." + (f"{subentry_type}." if kind == "subentry" and subentry_type
                                                  else "")
    out = {}
    for k, v in tr.items():
        if k.startswith(prefix) and f".step.{step}." in k:
            out[k.split(f".step.{step}.", 1)[1]] = v
        elif k.startswith(prefix) and result.get("errors") and ".error." in k and \
                k.rsplit(".", 1)[1] in (result.get("errors") or {}).values():
            out.setdefault("errors", {})[k.rsplit(".", 1)[1]] = v
    return out


def _flow_answer(kind, res):
    body = res.get("body") if isinstance(res, dict) else None
    if not isinstance(body, dict):
        return res
    out = {k: body[k] for k in ("flow_id", "type", "step_id", "handler", "errors", "data_schema",
                               "menu_options", "description_placeholders", "reason", "title",
                               "result", "progress_action", "url", "last_step") if body.get(k) not in (None, {}, [])}
    if body.get("type") in ("form", "menu"):
        labels = _flow_labels(kind, body)
        if labels:
            out["labels"] = labels
        out["next"] = (f"Answer with ha_flow action=step kind={kind} flow_id={body.get('flow_id')} "
                       "input_json={...}" + (" naming one of menu_options as next_step_id"
                                              if body.get("type") == "menu" else "") +
                       "; or action=abort.")
    if body.get("type") == "external":
        out["next"] = "This step happens in a browser (OAuth); finish it in the Home Assistant UI."
    if res.get("status") not in (200, None):
        out["status"] = res.get("status")
        if not out.get("errors") and body.get("message"):
            out["error"] = body.get("message")
    return out


def t_flow(a):
    """Set up an integration, change its options, reconfigure it, add a subentry, or fix a repair."""
    action = a.get("action") or "start"
    kind = a.get("kind") or "config"
    if kind not in FLOW_PATHS:
        return {"error": f"kind is one of {', '.join(FLOW_PATHS)}"}
    if action == "list":
        return ws_cmd("config_entries/flow/progress")
    base = FLOW_PATHS[kind]
    flow_id = (a.get("flow_id") or "").strip()
    if action == "start":
        handler = (a.get("handler") or "").strip()
        entry_id = (a.get("entry_id") or "").strip()
        if kind == "config":
            if not handler:
                return {"error": "handler (the integration's domain) is required; ha_integration "
                                 "action=available finds it"}
            body = {"handler": handler, "show_advanced_options": True}
        elif kind == "reconfigure":
            if not (handler and entry_id):
                return {"error": "reconfigure needs handler (domain) and entry_id"}
            body = {"handler": handler, "entry_id": entry_id, "show_advanced_options": True}
        elif kind == "options":
            if not entry_id:
                return {"error": "options needs entry_id"}
            body = {"handler": entry_id, "show_advanced_options": True}
        elif kind == "subentry":
            if not (entry_id and a.get("subentry_type")):
                return {"error": "subentry needs entry_id and subentry_type"}
            body = {"handler": [entry_id, a["subentry_type"]]}
            if a.get("subentry_id"):
                body["subentry_id"] = a["subentry_id"]
        else:
            if not (handler and a.get("issue_id")):
                return {"error": "repair needs handler (the issue's domain) and issue_id"}
            body = {"handler": handler, "issue_id": a["issue_id"]}
        return _flow_answer(kind, core("POST", base, body))
    if not flow_id:
        return {"error": "flow_id is required"}
    flow_id = _seg(flow_id)
    if action == "get":
        return _flow_answer(kind, core("GET", f"{base}/{flow_id}"))
    if action == "step":
        user_input = _json_arg(a, "input_json", {})
        if not isinstance(user_input, dict):
            return {"error": "input_json must be a JSON object"}
        return _flow_answer(kind, core("POST", f"{base}/{flow_id}", user_input))
    if action == "abort":
        return core("DELETE", f"{base}/{flow_id}")
    return {"error": f"unknown action {action!r}"}


# --------------------------------------------------------------------- ha_repairs
def _issue_text(issue, tr):
    key = f"component.{issue.get('domain')}.issues.{issue.get('translation_key') or issue.get('issue_id')}"
    placeholders = issue.get("translation_placeholders") or {}

    def fill(text):
        if not text:
            return None
        for k, v in placeholders.items():
            text = text.replace("{" + k + "}", str(v))
        return text
    description = (tr.get(f"{key}.description") or tr.get(f"{key}.fix_flow.step.init.description")
                   or tr.get(f"{key}.fix_flow.step.confirm.description"))
    return fill(tr.get(f"{key}.title")), fill(description)


def t_repairs(a):
    action = a.get("action") or "list"
    if action == "list":
        res = ws_cmd("repairs/list_issues")
        issues = res.get("issues") if isinstance(res, dict) else None
        if issues is None:
            return res
        domains = sorted({i.get("domain") for i in issues if i.get("domain")})
        tr = translations("issues", domains) if domains else {}
        out = []
        for i in issues:
            if i.get("ignored") and not a.get("include_ignored"):
                continue
            title, text = _issue_text(i, tr)
            out.append({k: v for k, v in {
                "domain": i.get("domain"), "issue_id": i.get("issue_id"), "severity": i.get("severity"),
                "title": title, "description": (text or "")[:1500] or None, "fixable": i.get("is_fixable"),
                "ignored": i.get("ignored") or None, "created": i.get("created"),
                "breaks_in_ha_version": i.get("breaks_in_ha_version"),
                "learn_more_url": i.get("learn_more_url")}.items() if v not in (None, "")})
        return {"count": len(out), "issues": out}
    domain, issue_id = (a.get("domain") or "").strip(), (a.get("issue_id") or "").strip()
    if not (domain and issue_id):
        return {"error": "domain and issue_id are required (ha_repairs action=list gives them)"}
    if action in ("ignore", "unignore"):
        return ws_cmd("repairs/ignore_issue", {"domain": domain, "issue_id": issue_id,
                                              "ignore": action == "ignore"})
    if action == "fix":
        return t_flow({"action": "start", "kind": "repair", "handler": domain, "issue_id": issue_id})
    return {"error": f"unknown action {action!r}"}


# --------------------------------------------------------------------- ha_updates
UPDATE_FEATURES = {1: "install", 2: "specific_version", 4: "progress", 8: "backup", 16: "release_notes"}


def t_updates(a):
    action = a.get("action") or "list"
    if action == "list":
        res = core("GET", "/states")
        states = res.get("body")
        if not isinstance(states, list):
            return not_answering(res)
        out = []
        for st in states:
            if not st["entity_id"].startswith("update."):
                continue
            at = st.get("attributes") or {}
            if st.get("state") != "on" and not a.get("all"):
                continue
            feats = int(at.get("supported_features") or 0)
            out.append({k: v for k, v in {
                "entity_id": st["entity_id"], "title": at.get("title") or at.get("friendly_name"),
                "installed": at.get("installed_version"), "latest": at.get("latest_version"),
                "update_available": st.get("state") == "on", "skipped": at.get("skipped_version"),
                "in_progress": at.get("in_progress") or None, "auto_update": at.get("auto_update") or None,
                "release_summary": (at.get("release_summary") or "")[:300] or None,
                "release_url": at.get("release_url"),
                "can": [n for bit, n in UPDATE_FEATURES.items() if feats & bit]}.items() if v not in (None, [])})
        return {"count": len(out), "updates": out}
    entity_id = (a.get("entity_id") or "").strip()
    if not entity_id.startswith("update."):
        return {"error": "entity_id must be an update.* entity (ha_updates action=list gives them)"}
    if action == "release_notes":
        return ws_cmd("update/release_notes", {"entity_id": entity_id})
    if action == "install":
        data = {"entity_id": entity_id}
        if a.get("version"):
            data["version"] = a["version"]
        if a.get("backup"):
            data["backup"] = True
        # An install runs until it is done: minutes for Home Assistant itself.
        res = _http(CORE_REST, "POST", "/services/update/install", data, timeout=1800)
        if res.get("status") == 0 and "Timeout" in str(res.get("error")):
            res["note"] = "Still installing, most likely; ha_updates action=list shows in_progress."
        return res
    if action in ("skip", "clear_skipped"):
        return core("POST", f"/services/update/{action}", {"entity_id": entity_id})
    return {"error": f"unknown action {action!r}"}


# ---------------------------------------------------------------------- ha_backup
def t_backup(a):
    """Home Assistant's own backups: every location (this device, Home Assistant Cloud, a NAS)."""
    action = a.get("action") or "list"
    if action == "list":
        info = ws_cmd("backup/info")
        if not isinstance(info, dict) or info.get("error"):
            return info
        backups = []
        for b in sorted(info.get("backups") or [], key=lambda x: x.get("date") or "", reverse=True):
            backups.append({k: v for k, v in {
                "backup_id": b.get("backup_id"), "name": b.get("name"), "date": b.get("date"),
                "automatic": b.get("with_automatic_settings"),
                "locations": {ag: {"size_mb": round((d.get("size") or 0) / 1e6, 1),
                                   "protected": d.get("protected")}
                              for ag, d in (b.get("agents") or {}).items()},
                "homeassistant": b.get("homeassistant_included"), "database": b.get("database_included"),
                "addons": [x.get("slug") for x in b.get("addons") or []] or None,
                "folders": b.get("folders") or None,
                "failed_locations": b.get("failed_agent_ids") or None}.items() if v is not None})
        return {"state": info.get("state"), "last_attempted_automatic": info.get("last_attempted_automatic_backup"),
                "last_completed_automatic": info.get("last_completed_automatic_backup"),
                "next_automatic": info.get("next_automatic_backup"),
                "agent_errors": info.get("agent_errors") or None, "count": len(backups), "backups": backups}
    if action == "config":
        return {"config": ws_cmd("backup/config/info"), "locations": ws_cmd("backup/agents/info")}
    if action == "create":
        if not (a.get("name") or a.get("locations") or a.get("include_addons") or a.get("include_folders")
                or a.get("database") is False):
            res = ws_cmd("backup/generate_with_automatic_settings")
        else:
            cfg = ws_cmd("backup/config/info")
            create = ((cfg or {}).get("config") or {}).get("create_backup") or {} if isinstance(cfg, dict) else {}
            agents = _csv(a.get("locations")) or create.get("agent_ids") or ["hassio.local"]
            params = {"agent_ids": agents, "name": a.get("name") or None,
                      "include_database": a.get("database", True) is not False,
                      "include_homeassistant": True, "password": create.get("password")}
            if a.get("include_addons"):
                if a["include_addons"] == "all":
                    params["include_all_addons"] = True
                else:
                    params["include_addons"] = _csv(a["include_addons"])
            if a.get("include_folders"):
                params["include_folders"] = _csv(a["include_folders"])
            res = ws_cmd("backup/generate", params)
        if isinstance(res, dict) and not res.get("error"):
            res["note"] = "The backup runs in the background; ha_backup action=list shows it when it is done."
        return res
    backup_id = (a.get("backup_id") or "").strip()
    if not backup_id:
        return {"error": "backup_id is required (ha_backup action=list gives them)"}
    if action == "details":
        return ws_cmd("backup/details", {"backup_id": backup_id})
    if action == "delete":
        return ws_cmd("backup/delete", {"backup_id": backup_id})
    if action == "restore":
        if a.get("confirm") is not True:
            return {"error": "restoring replaces the current configuration (and with it everything changed since "
                             "the backup) and restarts Home Assistant. Pass confirm=true once the user has said so."}
        details = ws_cmd("backup/details", {"backup_id": backup_id})
        agents = list((((details or {}).get("backup") or {}).get("agents") or {}).keys()) \
            if isinstance(details, dict) else []
        agent = a.get("location") or ("hassio.local" if "hassio.local" in agents else (agents[0] if agents else None))
        if not agent:
            return {"error": "backup not found on any location", "detail": details}
        params = {"backup_id": backup_id, "agent_id": agent,
                  "restore_database": a.get("database", True) is not False,
                  "restore_homeassistant": True}
        if a.get("include_addons"):
            params["restore_addons"] = _csv(a["include_addons"])
        if a.get("include_folders"):
            params["restore_folders"] = _csv(a["include_folders"])
        password = a.get("password")
        if not password and ((details.get("backup") or {}).get("agents") or {}).get(agent, {}).get("protected"):
            # Automatic backups are encrypted with the key in the backup settings; the UI fills it in too.
            cfg = ws_cmd("backup/config/info")
            password = (((cfg or {}).get("config") or {}).get("create_backup") or {}).get("password") \
                if isinstance(cfg, dict) else None
        if password:
            params["password"] = password
        return ws_cmd("backup/restore", params)
    return {"error": f"unknown action {action!r}"}


# ------------------------------------------------------------------- ha_blueprint
BLUEPRINT_DOMAINS = ("automation", "script", "template")


def _blueprint_file(domain, path):
    """The blueprint's file, refusing a path that leads out of blueprints/<domain>/.

    Without this, path=../../secrets.yaml read secrets.yaml unmasked -- with the
    read-only token too, since get only reads.
    """
    path = path if path.endswith(".yaml") else path + ".yaml"
    full, rel = _resolve(f"blueprints/{domain}/{path}")
    if not rel.startswith(os.path.join("blueprints", domain) + os.sep):
        raise ValueError(f"{path!r} lies outside blueprints/{domain}/")
    return full, rel


def t_blueprint(a):
    action = a.get("action") or "list"
    domain = a.get("domain") or "automation"
    if domain not in BLUEPRINT_DOMAINS:
        return {"error": f"domain is one of {', '.join(BLUEPRINT_DOMAINS)}"}
    path = (a.get("path") or "").strip()
    if action == "list":
        out = {}
        for d in ([domain] if a.get("domain") else BLUEPRINT_DOMAINS):
            res = ws_cmd("blueprint/list", {"domain": d})
            if not isinstance(res, dict) or res.get("error"):
                continue
            out[d] = [{k: v for k, v in {
                "path": p, "name": ((b.get("metadata") or {}).get("name")),
                "source_url": (b.get("metadata") or {}).get("source_url"),
                "inputs": sorted(((b.get("metadata") or {}).get("input") or {}).keys()) or None,
                "error": b.get("error")}.items() if v is not None} for p, b in sorted(res.items())]
        return out
    if action == "import":
        url = (a.get("url") or "").strip()
        if not url:
            return {"error": "url is required: a GitHub file, a gist, or a community forum topic"}
        imp = ws_cmd("blueprint/import", {"url": url})
        if not isinstance(imp, dict) or imp.get("error"):
            return imp
        bp_domain = ((imp.get("blueprint") or {}).get("metadata") or {}).get("domain") or domain
        if imp.get("validation_errors"):
            return {"error": "the blueprint does not validate", "validation_errors": imp["validation_errors"]}
        if imp.get("exists") and not a.get("overwrite"):
            return {"error": f"{imp.get('suggested_filename')}.yaml exists already; pass overwrite=true to "
                             "replace it", "suggested_filename": imp.get("suggested_filename")}
        target = path or imp.get("suggested_filename")
        try:
            _blueprint_file(bp_domain, target)
        except ValueError as e:
            return {"error": str(e)}
        res = ws_cmd("blueprint/save", {"domain": bp_domain, "path": target, "yaml": imp.get("raw_data"),
                                       "source_url": url, "allow_override": bool(a.get("overwrite"))})
        if isinstance(res, dict) and res.get("error"):
            return res
        return {"saved": f"blueprints/{bp_domain}/{target if target.endswith('.yaml') else target + '.yaml'}",
                "name": ((imp.get("blueprint") or {}).get("metadata") or {}).get("name"),
                "inputs": sorted((((imp.get("blueprint") or {}).get("metadata") or {}).get("input") or {}).keys())}
    if not path:
        return {"error": "path is required (ha_blueprint action=list gives them)"}
    # Home Assistant knows a blueprint by its file name, extension included.
    path = path if path.endswith(".yaml") else path + ".yaml"
    try:
        _blueprint_file(domain, path)
    except ValueError as e:
        return {"error": str(e)}
    if action == "get":
        out = {"domain": domain, "path": path}
        try:
            full, rel = _blueprint_file(domain, path)
            if file_mode() == "off":
                out["content"] = None
                out["note"] = "file_access is off, so the file itself cannot be shown"
            elif os.path.isfile(full):
                out["content"] = _read_text(full)[0]
        except ValueError as e:
            return {"error": str(e)}
        rel = ws_cmd("search/related", {"item_type": f"{domain}_blueprint", "item_id": path})
        if isinstance(rel, dict) and not rel.get("error"):
            out["used_by"] = {k: v for k, v in rel.items() if k in ("automation", "script", "template")} or "nothing"
        return out
    if action == "substitute":
        inputs = _json_arg(a, "input_json", {})
        return ws_cmd("blueprint/substitute", {"domain": domain, "path": path, "input": inputs})
    if action == "delete":
        saved = None
        try:
            full, _ = _blueprint_file(domain, path)
            if os.path.isfile(full):
                saved = backup(f"blueprint_{domain}_{path}", open(full, "rb").read())
        except ValueError as e:
            return {"error": str(e)}
        res = ws_cmd("blueprint/delete", {"domain": domain, "path": path})
        if isinstance(res, dict) and res.get("error"):
            return dict(res, backup=saved)
        return {"deleted": f"blueprints/{domain}/{path}", "backup": saved}
    return {"error": f"unknown action {action!r}"}


# ---------------------------------------------------------------------- ha_energy
def t_energy(a):
    action = a.get("action") or "get"
    if action == "get":
        return {"preferences": ws_cmd("energy/get_prefs"), "problems": ws_cmd("energy/validate")}
    if action == "solar_forecast":
        return ws_cmd("energy/solar_forecast")
    if action == "save":
        prefs = _json_arg(a, "prefs_json")
        if not isinstance(prefs, dict) or not prefs:
            return {"error": "prefs_json must be a JSON object with energy_sources, device_consumption, "
                             "device_consumption_water and/or device_consumption_gas; each key given replaces "
                             "that whole list"}
        current = ws_cmd("energy/get_prefs")
        if not isinstance(current, dict) or current.get("error"):
            return {"error": "not saved: the current preferences could not be read to back them up",
                    "detail": current}
        saved = backup("energy_prefs.json", json.dumps(current, ensure_ascii=False, indent=1))
        res = ws_cmd("energy/save_prefs", prefs)
        if isinstance(res, dict) and res.get("error"):
            return dict(res, backup=saved)
        return {"saved": sorted(prefs), "backup": saved, "problems": ws_cmd("energy/validate")}
    return {"error": f"unknown action {action!r}"}


# ---------------------------------------------------------------------- ha_system
def t_system(a):
    action = a.get("action") or "health"
    if action == "health":
        res = ws_stream("system_health/info", done=lambda e: isinstance(e, dict) and e.get("type") == "finish",
                        timeout=25)
        if res.get("error"):
            return res
        data = {}
        for event in res["events"]:
            if event.get("type") == "initial":
                data = event.get("data") or {}
            elif event.get("type") == "update":
                dom = data.setdefault(event.get("domain"), {"info": {}})
                dom.setdefault("info", {})[event.get("key")] = event.get("data", event.get("error"))
        out = {d: v.get("info", v) for d, v in data.items()}
        if res.get("timed_out"):
            out["note"] = "Some checks did not answer within 25 seconds and are shown as pending."
        return out
    if action == "config":
        return core("GET", "/config")
    if action == "config_update":
        changes = _json_arg(a, "changes_json", {})
        if not isinstance(changes, dict) or not changes:
            return {"error": "changes_json names the settings to change (location_name, latitude, longitude, "
                             "elevation, unit_system, time_zone, currency, country, language, radius, "
                             "external_url, internal_url)"}
        current = core("GET", "/config").get("body")
        saved = backup("core_config.json", json.dumps(current, ensure_ascii=False, indent=1))
        res = ws_cmd("config/core/update", changes)
        return dict(res, backup=saved) if isinstance(res, dict) else {"result": res, "backup": saved}
    if action == "reload":
        target = (a.get("target") or "all").strip()
        if target == "all":
            return core("POST", "/services/homeassistant/reload_all", {})
        if target == "core":
            return core("POST", "/services/homeassistant/reload_core_config", {})
        if target == "themes":
            return core("POST", "/services/frontend/reload_themes", {})
        if not DOMAIN_RE.match(target):
            return {"error": "target is all, core, themes or an integration domain such as automation"}
        return core("POST", f"/services/{target}/reload", {})
    if action == "restart":
        if not a.get("skip_config_check"):
            blocked = restart_blocked()
            if blocked:
                return blocked
        return core("POST", "/services/homeassistant/restart", {"safe_mode": bool(a.get("safe_mode"))})
    if action == "database":
        return _database(bool(a.get("refresh")))
    if action == "labs":
        return ws_cmd("labs/list")
    if action == "labs_update":
        if not (a.get("domain") and a.get("feature")):
            return {"error": "labs_update needs domain and feature (ha_system action=labs lists them)"}
        return ws_cmd("labs/update", {"domain": a["domain"], "preview_feature": a["feature"],
                                      "enabled": bool(a.get("enabled", True)), "create_backup": True})
    return {"error": f"unknown action {action!r}"}


def _database(refresh):
    """The recorder's state, and what takes the space in its database."""
    mb = lambda b: round(b / 1e6, 1) if isinstance(b, (int, float)) else None  # noqa: E731
    out = {"recorder": ws_cmd("recorder/info")}
    # Reading the whole database takes a minute or more on a Raspberry Pi.
    usage = ws_cmd("recorder/database_usage", {"refresh": True}, timeout=180) if refresh else \
        ws_cmd("recorder/database_usage", {"refresh": False})
    if isinstance(usage, dict) and usage.get("error"):
        out["usage_error"] = usage
        if "Timeout" in str(usage.get("error")):
            out["note"] = "The analysis takes longer on a large database and goes on; ask again in a minute."
        return out
    if not usage:
        out["note"] = "No analysis of the database yet; pass refresh=true (it reads the whole database)."
        return out

    def size(x, *keys):
        return sum(x.get(k) or 0 for k in keys)
    out["usage"] = {
        "generated_at": usage.get("generated_at"), "total_mb": mb(usage.get("total_bytes")),
        "free_mb": mb(usage.get("free_bytes")), "wal_mb": mb(usage.get("wal_bytes")),
        "tables_mb": {t["table"]: mb(t["bytes"]) for t in sorted(usage.get("tables") or [],
                                                                  key=lambda t: -(t.get("bytes") or 0))},
        "entities_by_size": [{"entity_id": e.get("entity_id"), "states": e.get("states"),
                              "mb": mb(size(e, "states_bytes", "attributes_bytes"))}
                             for e in sorted(usage.get("entities") or [],
                                             key=lambda e: (-size(e, "states_bytes", "attributes_bytes"),
                                                            -(e.get("states") or 0)))[:25]],
        "statistics_by_size": [{"statistic_id": x.get("statistic_id"), "rows": x.get("statistics"),
                                "short_term_rows": x.get("statistics_short_term"),
                                "mb": mb(size(x, "statistics_bytes", "statistics_short_term_bytes"))}
                               for x in sorted(usage.get("statistics") or [],
                                               key=lambda x: -size(x, "statistics_bytes",
                                                                   "statistics_short_term_bytes"))[:15]]}
    out["hint"] = ("An entity that takes much space and is not needed in the history can be left out with "
                   "recorder: exclude: in configuration.yaml.")
    return out


# ---------------------------------------------------------------------- ha_assist
def t_assist(a):
    action = a.get("action") or "debug"
    text = (a.get("text") or "").strip()
    lang = a.get("language") or ha_language()
    if action == "agents":
        return ws_cmd("conversation/agent/list", {"language": lang})
    if action == "pipelines":
        return ws_cmd("assist_pipeline/pipeline/list")
    if not text:
        return {"error": "text is required: what someone would say to Assist"}
    if action == "debug":
        res = ws_cmd("conversation/agent/homeassistant/debug", {"sentences": [text], "language": lang})
        if isinstance(res, dict) and isinstance(res.get("results"), list) and res["results"] and \
                res["results"][0] is None:
            res["note"] = ("Assist does not understand this sentence. Expose the entity (ha_expose), give it an "
                           "alias (ha_registry action=update), or phrase it the way Assist's sentences do.")
        return res
    if action == "process":
        params = {"text": text, "language": lang}
        if a.get("agent_id"):
            params["agent_id"] = a["agent_id"]
        if a.get("conversation_id"):
            params["conversation_id"] = a["conversation_id"]
        return ws_cmd("conversation/process", params)
    return {"error": f"unknown action {action!r}"}


# ----------------------------------------------------------------- ha_marketplace
def t_marketplace(a):
    """Home Assistant's Marketplace: what HACS became in 2026.11."""
    action = a.get("action") or "list"
    if action == "status":
        return {"info": ws_cmd("marketplace/info"), "critical": ws_cmd("marketplace/critical/list")}
    if action == "list":
        params = {"categories": _csv(a["category"])} if a.get("category") else {}
        repos = ws_cmd("marketplace/repositories/list", params)
        if not isinstance(repos, list):
            return repos if isinstance(repos, dict) else {"error": repos}
        words = (a.get("query") or "").casefold().split()
        out = []
        for r in repos:
            if a.get("installed") and not r.get("installed"):
                continue
            if a.get("updates") and not r.get("pending_upgrade"):
                continue
            if words and not _words_match(words, f"{r.get('full_name')} {r.get('name')} {r.get('description')} "
                                                 f"{' '.join(r.get('topics') or [])}"):
                continue
            out.append({k: v for k, v in {
                "id": r.get("id"), "name": r.get("name"), "full_name": r.get("full_name"),
                "category": r.get("category"), "installed": r.get("installed") or None,
                "installed_version": r.get("installed_version"), "available_version": r.get("available_version"),
                "update": r.get("pending_upgrade") or None, "stars": r.get("stars"),
                "custom": r.get("custom") or None,
                "description": (r.get("description") or "")[:160] or None}.items() if v is not None})
        out.sort(key=lambda r: (not r.get("installed"), -(r.get("stars") or 0)))
        limit = int(a.get("limit") or 25)
        return {"matches": len(out), "repositories": out[:limit]}
    if action == "add":
        if not (a.get("repository") and a.get("category")):
            return {"error": "add needs repository (owner/name or URL) and category"}
        return _market_warned(a, "marketplace/repositories/add",
                              {"repository": a["repository"], "category": a["category"]})
    repo = str(a.get("repository") or "").strip()
    if not repo:
        return {"error": "repository (its id from action=list) is required"}
    if "/" in repo:
        # owner/name or a URL: the commands want the repository's id.
        repos = ws_cmd("marketplace/repositories/list")
        name = repo.rstrip("/").removesuffix(".git").split("github.com/")[-1].casefold()
        hit = next((r for r in repos if str(r.get("full_name", "")).casefold() == name), None) \
            if isinstance(repos, list) else None
        if hit is None:
            return {"error": f"no repository {repo!r} in the Marketplace; add a custom one with action=add"}
        repo = str(hit.get("id"))
    if action == "info":
        return ws_cmd("marketplace/repository/info", {"repository_id": repo})
    if action == "releases":
        return ws_cmd("marketplace/repository/releases", {"repository_id": repo})
    if action == "install":
        params = {"repository": repo}
        if a.get("version"):
            params["version"] = a["version"]
        if a.get("replace_built_in"):
            params["confirm_replace_built_in"] = True
        res = _market_warned(a, "marketplace/repository/install", params)
        if isinstance(res, dict) and not res.get("error"):
            res = dict(res, note="An integration takes effect after a restart of Home Assistant; a card or theme "
                                 "after reloading the browser.")
        return res if res is not None else {"installed": repo, "note": "An integration takes effect after a "
                                                                       "restart of Home Assistant."}
    if action == "uninstall":
        return ws_cmd("marketplace/repository/uninstall", {"repository": repo})
    if action == "remove":
        return ws_cmd("marketplace/repositories/remove", {"repository": repo})
    return {"error": f"unknown action {action!r}"}


def _market_warned(a, cmd, params):
    """A Marketplace command that needs its warning accepted, which happens once per user.

    This add-on talks to Home Assistant as a user of its own, which has not accepted
    it. Accepting is the user's decision, so it happens only with accept_warning.
    """
    if a.get("accept_warning"):
        accepted = ws_cmd("marketplace/warning/accept")
        if isinstance(accepted, dict) and accepted.get("error"):
            return accepted
    res = ws_cmd(cmd, params)
    if isinstance(res, dict) and "warning_not_accepted" in json.dumps(res.get("error")):
        return {"error": "The Marketplace asks once whether you accept that what it installs is not reviewed by "
                         "Home Assistant and can harm the installation. This add-on uses a user of its own, which "
                         "has not accepted it yet. Ask the user; if they agree, repeat with accept_warning=true."}
    if isinstance(res, dict) and "github_not_connected" in json.dumps(res.get("error")):
        return {"error": "Adding a custom repository needs the Marketplace connected to GitHub (Settings > "
                         "Marketplace)."}
    return res


# ------------------------------------------------------------------- ha_calendar
def _event_body(a):
    ev = {k: a[k] for k in ("summary", "description", "location", "rrule") if a.get(k)}
    if a.get("start"):
        ev["dtstart"] = a["start"]
    if a.get("end"):
        ev["dtend"] = a["end"]
    return ev


def t_calendar(a):
    action = a.get("action") or "events"
    entity_id = (a.get("entity_id") or "").strip()
    if action == "list":
        res = core("GET", "/calendars")
        if res.get("status") == 404:
            return {"calendars": [], "note": "No calendar integration is set up."}
        return res
    if action == "events":
        start = _when(a.get("start"), 0)
        end = _when(a["end"], 0) if a.get("end") else start + timedelta(days=int(a.get("days") or 7))
        cals = [entity_id] if entity_id else [c.get("entity_id") for c in (core("GET", "/calendars").get("body") or [])
                                              if isinstance(c, dict)]
        out = {}
        for cal in cals:
            res = core("GET", f"/calendars/{_seg(cal)}", params={"start": start.isoformat(), "end": end.isoformat()})
            out[cal] = res.get("body") if res.get("status") == 200 else res
        return {"start": start.isoformat(), "end": end.isoformat(), "calendars": out}
    if not entity_id.startswith("calendar."):
        return {"error": "entity_id must be a calendar.* entity"}
    if action == "create":
        ev = _event_body(a)
        if not (ev.get("summary") and ev.get("dtstart") and ev.get("dtend")):
            return {"error": "create needs summary, start and end (a date for all day, a time otherwise)"}
        return ws_cmd("calendar/event/create", {"entity_id": entity_id, "event": ev})
    if not a.get("uid"):
        return {"error": "uid is required (from action=events)"}
    extra = {k: a[k] for k in ("recurrence_id", "recurrence_range") if a.get(k)}
    if action == "update":
        ev = _event_body(a)
        if not (ev.get("summary") and ev.get("dtstart") and ev.get("dtend")):
            return {"error": "update replaces the event: give summary, start and end (and description, location, "
                             "rrule if it has them), as action=events shows it"}
        return ws_cmd("calendar/event/update", {"entity_id": entity_id, "uid": a["uid"], "event": ev, **extra})
    if action == "delete":
        return ws_cmd("calendar/event/delete", {"entity_id": entity_id, "uid": a["uid"], **extra})
    return {"error": f"unknown action {action!r}"}


# ----------------------------------------------------------------------- ha_todo
def t_todo(a):
    entity_id = (a.get("entity_id") or "").strip()
    action = a.get("action") or ("items" if entity_id else "lists")
    if action == "lists":
        res = core("GET", "/states")
        states = res.get("body")
        if not isinstance(states, list):
            return not_answering(res)
        return [{"entity_id": s["entity_id"], "name": (s.get("attributes") or {}).get("friendly_name"),
                 "open_items": s.get("state")} for s in states if s["entity_id"].startswith("todo.")]
    if not entity_id.startswith("todo."):
        return {"error": "entity_id must be a todo.* entity (action=lists gives them)"}
    if action == "items":
        res = ws_cmd("todo/item/list", {"entity_id": entity_id})
        items = res.get("items") if isinstance(res, dict) else None
        if items is None:
            return res
        if a.get("status"):
            items = [i for i in items if i.get("status") == a["status"]]
        return {"entity_id": entity_id, "count": len(items), "items": items}
    if action == "remove_completed":
        return core("POST", "/services/todo/remove_completed_items", {"entity_id": entity_id})
    item = (a.get("item") or "").strip()
    if not item:
        return {"error": "item is required: the text of the item, or its uid"}
    if action == "add":
        data = {"entity_id": entity_id, "item": item}
    elif action == "update":
        data = {"entity_id": entity_id, "item": item}
        if a.get("rename"):
            data["rename"] = a["rename"]
        if a.get("status"):
            data["status"] = a["status"]
    elif action == "remove":
        return core("POST", "/services/todo/remove_item", {"entity_id": entity_id, "item": [item]})
    elif action == "move":
        return ws_cmd("todo/item/move", {"entity_id": entity_id, "uid": item,
                                         **({"previous_uid": a["after"]} if a.get("after") else {})})
    else:
        return {"error": f"unknown action {action!r}"}
    for k in ("description", "due_date", "due_datetime"):
        if a.get(k):
            data[k] = a[k]
    return core("POST", f"/services/todo/{'add_item' if action == 'add' else 'update_item'}", data)


S = lambda d, ex=None: {"type": "string", "description": d + (f" Example: {ex}" if ex else "")}
B = lambda d: {"type": "boolean", "description": d}
N = lambda d: {"type": "number", "description": d}
E = lambda d, values: {"type": "string", "enum": values, "description": d}


def T(desc, props, req, ro=False, destructive=False, ro_actions=None, action_default=None, open_world=False,
      idempotent=None):
    """A tool definition. `ro` and `destructive` become MCP annotations, which clients
    use to decide what to ask permission for -- and which the read-only token uses
    to decide what it may call at all. A tool that only reads for some of its actions
    names those in `ro_actions`; the read-only token may use exactly those. Keys that
    start with an underscore are for this server and never sent to a client."""
    spec = {"description": desc,
            "inputSchema": {"type": "object", "properties": props, "required": req},
            "annotations": {"readOnlyHint": ro, "destructiveHint": destructive and not ro,
                            "idempotentHint": ro if idempotent is None else idempotent,
                            "openWorldHint": open_world}}
    if ro_actions:
        spec["_ro_actions"] = set(ro_actions)
        spec["_action_default"] = action_default
    return spec


def public(spec):
    return {k: v for k, v in spec.items() if not k.startswith("_")}


TIME = S("Start: an ISO time, or relative such as 6h, 3d, 2w. Defaults to 24h ago.", "2026-09-27T06:00")

TOOLS = {
 "ha_overview": (T("Start here when something seems wrong: Home Assistant version and state, entity counts, "
   "unavailable entities, pending updates, open repairs, failing integrations, add-ons in error, "
   "notifications, and how many errors are in the log.", {}, [], ro=True), t_overview),
 "ha_search": (T("Find entities by words in their id, name, area, device or aliases, typo-tolerant. With an exact "
   "entity_id as query it also says which automations, scripts, scenes and groups use it (YAML ones "
   "included), and which device, area and integration it belongs to.",
   {"query": S("Words or an exact entity_id.", "zwembad warmtepomp"),
    "domain": S("Only this domain.", "sensor"), "area": S("Only this area (name or id)."),
    "in_config": B("Also search the text of every automation and script configuration (slower)."),
    "limit": N("Maximum entities returned. Defaults to 25.")}, [], ro=True), t_search),
 "ha_states": (T("Read entities: a single one with all of its attributes, or a filtered list.",
   {"entity_id": S("A single entity_id for full detail."), "domain": S("Filter by domain.", "sensor"),
    "search": S("Filter on text in the id or the friendly name.")}, [], ro=True), t_states),
 "ha_history": (T("State changes of one or more entities over a period, as compact [time, state] pairs in "
   "Home Assistant's time zone. Only significant changes unless all_changes is set.",
   {"entity_id": S("Entity or entities, comma separated."), "start": TIME,
    "end": S("End, same formats. Defaults to now."), "hours": N("Alternative to start: hours back."),
    "attributes": B("Include attributes (much larger)."),
    "all_changes": B("Every change, not only significant ones.")}, ["entity_id"], ro=True), t_history),
 "ha_statistics": (T("Long-term statistics, kept for years: hourly/daily/monthly mean, min and max for "
   "measurements, sum and change for meters (energy, gas, water). Use this, not history, for anything older "
   "than about ten days or for totals per day.",
   {"statistic_ids": S("Entity ids (or external statistic ids), comma separated.", "sensor.p1_meter_energy"),
    "find": S("Instead: find statistic ids whose id, name or source contains these words (empty lists all).",
              "energy"),
    "validate": B("Instead: list the recorder's statistics problems (unit changes, missing state class)."),
    "limit": N("find: how many. Defaults to 50."),
    "start": S("Start: ISO time, or relative such as 30d. Defaults to 30 days ago."),
    "end": S("End. Defaults to now."),
    "period": E("Bucket size. Defaults to day.", ["5minute", "hour", "day", "week", "month"]),
    "types": S("Comma separated subset of mean,min,max,sum,state,change.")},
   [], ro=True), t_statistics),
 "ha_logbook": (T("Logbook: who or what changed something, and when.",
   {"entity_id": S("Restrict to a single entity."), "start": TIME, "end": S("End. Defaults to now."),
    "hours": N("Alternative to start: hours back.")}, [], ro=True), t_logbook),
 "ha_error_log": (T("Logs. source=errors gives Home Assistant's own de-duplicated list of warnings and errors "
   "since the last start, each with a count and traceback: the best place to begin. core, host and supervisor "
   "give the raw log tail; search and level filter it over the last few thousand lines.",
   {"source": E("Which log. Defaults to core.", ["errors", "core", "host", "supervisor"]),
    "lines": N("How many lines or entries to return. Defaults to 100, at most 5000."),
    "search": S("Only lines containing this text (case-insensitive).", "dobiss"),
    "level": E("Only this level and worse.", ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"])},
   [], ro=True), t_errorlog),
 "ha_traces": (T("Why an automation or script did (or did not do) what it did. Without run_id: its recent runs "
   "with trigger, result and errors. With run_id: that run step by step -- trigger, each condition's result, "
   "each action with its result and the variables it changed.",
   {"entity_id": S("automation.* or script.* entity.", "automation.boost_zwembad"),
    "run_id": S("One run, from the list."), "limit": N("Runs to list. Defaults to 10."),
    "sections": S("Only these parts of a run: trigger, condition, action, config, error.")},
   ["entity_id"], ro=True), t_traces),
 "ha_template": (T("Render a Jinja2 template inside Home Assistant -- powerful for computing or summarising "
   "across many entities at once. Also tests an automation condition against the current state "
   "(condition_json), and validates triggers, conditions and actions before they are saved (validate_json).",
   {"template": S("The template."), "variables_json": S("Variables for the template or condition, JSON."),
    "condition_json": S("A condition (or list) to test now; answers true or false.",
                        '{"condition": "state", "entity_id": "sun.sun", "state": "below_horizon"}'),
    "validate_json": S("An object with triggers, conditions and/or actions to validate.")}, [], ro=True),
   t_template),
 "ha_service": (T("Call a Home Assistant action (service). Every action in every domain is available; "
   "ha_actions says which fields one takes. Target entities, devices, areas, floors or labels -- 'every light "
   "on the first floor' is floor_id plus domain light. An action that returns data (calendar.get_events, "
   "weather.get_forecasts) gets its response without asking. homeassistant.restart first checks the "
   "configuration and refuses if it is invalid.",
   {"domain": S("Domain.", "light"), "service": S("Action (service) name.", "turn_on"),
    "entity_id": S("Target entities, comma separated."), "device_id": S("Target devices, comma separated."),
    "area_id": S("Target areas, comma separated.", "keuken"), "floor_id": S("Target floors, comma separated."),
    "label_id": S("Target labels, comma separated."),
    "data_json": S("The action's fields as JSON text.", '{"brightness_pct": 40}'),
    "return_response": B("Ask for the response explicitly."),
    "skip_config_check": B("Restart even if the configuration check fails.")},
   ["domain", "service"]), t_service),
 "ha_actions": (T("Search what Home Assistant can do: every action (service) with its name, description, "
   "fields (required, example, selector), what it can target and whether it returns data. Use it before "
   "ha_service when unsure which fields an action takes.",
   {"query": S("Words, case-insensitive.", "light turn on"), "domain": S("Only this domain.", "climate"),
    "limit": N("How many actions. Defaults to 10."),
    "selectors": B("Include each field's selector (the allowed values). Defaults to true.")}, [], ro=True),
   t_actions),
 "ha_fire_event": (T("Fire an event on Home Assistant's event bus, for automations that trigger on it.",
   {"event_type": S("Event type.", "my_custom_event"), "data_json": S("Event data as JSON text.")},
   ["event_type"]), t_fire_event),
 "ha_config_get": (T("Read the configuration of an automation, script, scene, UI helper (input_*, counter, "
   "timer, schedule), zone, person or NFC tag. Without object_id: every one of that kind with its id.",
   {"kind": E("Kind of object.", KIND_NAMES),
    "object_id": S("Object id (for a helper the entity id works too). Omit to list them all.")},
   ["kind"], ro=True), t_cfg_get),
 "ha_config_save": (T("Create an automation, script, scene, UI helper, zone, person or tag, or overwrite an "
   "existing one. "
   "CAUTION: this replaces the ENTIRE configuration; read it with ha_config_get first. The previous version "
   "is backed up first, and for automations and scripts the answer lists entities or services that do not "
   "exist and constructs a native trigger or condition would express better. A new helper gets its id from "
   "its name; the answer says which.",
   {"kind": E("Kind of object.", KIND_NAMES), "object_id": S("Object id. A new unique id creates a new object."),
    "config_json": S("The complete configuration as JSON text.", '{"name": "Vakantiemodus", "icon": "mdi:airplane"}')},
   ["kind", "object_id", "config_json"], idempotent=True), t_cfg_save),
 "ha_config_delete": (T("Delete an automation, script, scene, UI helper, zone, person or tag. It is backed up "
   "first.", {"kind": E("Kind of object.", KIND_NAMES), "object_id": S("Object id.")}, ["kind", "object_id"],
   destructive=True, idempotent=True), t_cfg_del),
 "ha_blueprint": (T("Blueprints: list them with their inputs, get one (its YAML and what uses it), import one "
   "from a URL (GitHub, gist, community forum), substitute (the automation or script a blueprint makes from "
   "given inputs -- to take control of it), delete (after a backup).",
   {"action": E("What to do. Defaults to list.", ["list", "get", "import", "substitute", "delete"]),
    "domain": E("Blueprint domain. Defaults to automation.", ["automation", "script", "template"]),
    "path": S("The blueprint's path, as list gives it.", "homeassistant/motion_light.yaml"),
    "url": S("import: where the blueprint lives."), "overwrite": B("import: replace an existing file."),
    "input_json": S("substitute: the inputs, as JSON.")}, [], destructive=True,
   ro_actions={"list", "get", "substitute"}, action_default="list", open_world=True), t_blueprint),
 "ha_check_config": (T("Check the YAML configuration the way Settings > System > Restart does. Run it after "
   "editing a YAML file and before restarting.", {}, [], ro=True), t_check_config),
 "ha_file": (T("Files in the Home Assistant configuration directory (configuration.yaml, template.yaml, "
   "packages, blueprints, www). list and read, search (grep across files), and -- if the add-on option "
   "file_access is read_write -- write, edit (replace one exact piece of text) and delete. Every write or "
   "delete keeps the previous version in /share/ha-mcp/backups, and YAML is checked before it is written. "
   "secrets.yaml is shown masked; .storage is read-only.",
   {"action": E("What to do. Defaults to read.", ["list", "read", "search", "write", "edit", "delete"]),
    "path": S("Relative to the configuration directory.", "template.yaml"),
    "content": S("write: the complete new file content."),
    "old_text": S("edit: the exact text to replace; must occur exactly once."),
    "new_text": S("edit: what replaces it."),
    "query": S("search: a regular expression, case-insensitive.", "sensor\\.zwembad"),
    "pattern": S("list/search: file name pattern. search defaults to *.yaml.", "*.yaml"),
    "recursive": B("list: include subdirectories. search always does."),
    "start_line": N("read: first line (1-based)."), "max_lines": N("read: how many lines.")},
   ["action"], destructive=True), t_file),
 "ha_dashboard": (T("Dashboards. list them; get one (by default an outline of its views, or one part with "
   "path=/views/2); patch changes only what you name, with JSON Patch operations, after backing the "
   "dashboard up -- use patch rather than save, which replaces the whole dashboard. create and delete "
   "dashboards; resources lists the custom cards and CSS/JS loaded, resource_add and resource_delete "
   "change them.",
   {"action": E("What to do. Defaults to get.", ["list", "get", "patch", "save", "create", "delete", "resources",
                                                  "resource_add", "resource_delete"]),
    "url_path": S("The dashboard's url_path; omit for the default dashboard.", "dashboard-klimaat"),
    "path": S("get: a JSON pointer into the configuration.", "/views/0/sections/1"),
    "summary": B("get without path: false returns the complete configuration."),
    "patch_json": S("patch: a JSON Patch list (add, replace, remove, move).",
                    '[{"op":"replace","path":"/views/0/title","value":"Home"}]'),
    "config_json": S("save/create: the complete dashboard configuration."),
    "title": S("create: the title in the sidebar."), "icon": S("create: an mdi: icon."),
    "show_in_sidebar": B("create: defaults to true."), "require_admin": B("create: only administrators."),
    "url": S("resource_add: the resource's URL.", "/local/my-card.js"),
    "resource_type": E("resource_add: defaults to module.", ["module", "js", "css"]),
    "resource_id": S("resource_delete: its id, from resources.")},
   [], destructive=True, ro_actions={"list", "get", "resources"}, action_default="get"), t_dashboard),
 "ha_camera": (T("A snapshot of a camera, returned as an image you can look at.",
   {"entity_id": S("camera.* entity."), "width": N("Scale to this width in pixels. Defaults to 1024.")},
   ["entity_id"], ro=True), t_camera),
 "ha_registry": (T("The registries: entities, devices, areas, floors, labels, categories (and integrations, "
   "list only). list or get; update an entity (name, icon, area, aliases, labels, categories, hidden, disabled, "
   "device_class, new_entity_id to rename it), a device (name_by_user, area_id, labels, disabled_by), an area, "
   "floor, label or category; create areas, floors, labels and categories; delete them, remove an entity or "
   "an orphaned device. Every update or delete keeps the previous entry in the backups. Renaming an entity "
   "says what still refers to the old id.",
   {"action": E("What to do. Defaults to list.", ["list", "get", "update", "create", "delete"]),
    "what": E("Which registry. Defaults to entities.",
              ["entities", "devices", "areas", "floors", "labels", "categories", "integrations"]),
    "id": S("The entity_id, device_id, area_id (or name), floor_id, label_id or category_id."),
    "scope": S("categories: automation, script or helpers."),
    "changes_json": S("update/create: the fields to set.", '{"name": "Zwembadpomp", "aliases": ["pomp"]}')},
   [], destructive=True, ro_actions={"list", "get"}, action_default="list"), t_registry),
 "ha_integration": (T("Integrations (config entries): list them with their state, get one with its devices and "
   "entities, search the integrations that can be added (available), reload, enable, disable, delete, change "
   "title or polling (settings), download diagnostics, set its log level. Setting one up or changing its "
   "options goes through ha_flow.",
   {"action": E("What to do. Defaults to list.", ["list", "get", "available", "reload", "enable", "disable",
                                                   "settings", "delete", "diagnostics", "log_level"]),
    "entry_id": S("The config entry, from list."), "domain": S("list: only this integration.", "esphome"),
    "query": S("list/available: words in the name or domain."), "limit": N("available: how many. Defaults to 25."),
    "changes_json": S("settings: title, pref_disable_polling, pref_disable_new_entities."),
    "level": E("log_level: defaults to debug.", ["debug", "info", "warning", "error", "critical", "notset"]),
    "persistence": E("log_level: once (until restart, default), permanent or none.", ["once", "permanent", "none"])},
   [], destructive=True, ro_actions={"list", "get", "available"}, action_default="list"), t_integration),
 "ha_flow": (T("Step through a Home Assistant flow, the way the UI does: set up an integration (kind=config), "
   "change its options (options), reconfigure it (reconfigure), add or change a subentry (subentry), or fix a "
   "repair (repair). start returns the first step: its fields with what they mean, or a menu; answer each with "
   "step and input_json until it says create_entry or abort. Template, utility meter, threshold and other UI "
   "helpers are integrations too: handler=template and so on.",
   {"action": E("What to do. Defaults to start.", ["start", "step", "get", "abort", "list"]),
    "kind": E("Which flow. Defaults to config.", ["config", "options", "reconfigure", "subentry", "repair"]),
    "handler": S("config/reconfigure: the integration domain; repair: the issue's domain.", "template"),
    "entry_id": S("options/reconfigure/subentry: the config entry."),
    "subentry_type": S("subentry: the type, from ha_integration get."), "subentry_id": S("subentry: to change one."),
    "issue_id": S("repair: the issue, from ha_repairs."), "flow_id": S("step/get/abort: from start."),
    "input_json": S("step: the answers, as JSON; for a menu {\"next_step_id\": \"...\"}.")},
   [], destructive=True, ro_actions={"list"}, action_default="start"), t_flow),
 "ha_repairs": (T("Repairs: Home Assistant's list of issues to act on, with their explanation. ignore or "
   "unignore one; fix starts its repair flow (continue with ha_flow kind=repair).",
   {"action": E("What to do. Defaults to list.", ["list", "ignore", "unignore", "fix"]),
    "domain": S("The issue's domain."), "issue_id": S("The issue."),
    "include_ignored": B("list: also the ignored ones.")},
   [], ro_actions={"list"}, action_default="list"), t_repairs),
 "ha_updates": (T("Updates: what is pending (Home Assistant, add-ons, firmware, integrations from the "
   "Marketplace), release notes, install (optionally a specific version, with a backup first), skip, or "
   "clear a skip.",
   {"action": E("What to do. Defaults to list.", ["list", "release_notes", "install", "skip", "clear_skipped"]),
    "entity_id": S("The update.* entity."), "all": B("list: also those that are up to date."),
    "version": S("install: a specific version."), "backup": B("install: make a backup first.")},
   [], destructive=True, ro_actions={"list", "release_notes"}, action_default="list"), t_updates),
 "ha_backup": (T("Home Assistant's backups on every location (this device, Home Assistant Cloud, a network "
   "share): list with sizes and the automatic-backup state, details, config, create (with the automatic "
   "settings, or choosing name, locations, add-ons and folders), delete, restore (needs confirm=true).",
   {"action": E("What to do. Defaults to list.", ["list", "details", "config", "create", "delete", "restore"]),
    "backup_id": S("details/delete/restore: from list."), "name": S("create: a name."),
    "locations": S("create: agent ids, comma separated (from config). Defaults to the automatic ones."),
    "include_addons": S("create/restore: add-on slugs, comma separated, or 'all'."),
    "include_folders": S("create/restore: share, media, ssl, addons/local; comma separated."),
    "database": B("create/restore: include the history database. Defaults to true."),
    "location": S("restore: which copy. Defaults to this device."), "password": S("restore: if protected."),
    "confirm": B("restore: true once the user has agreed.")},
   [], destructive=True, ro_actions={"list", "details", "config"}, action_default="list"), t_backup),
 "ha_system": (T("The system: health (what Settings > System > Repairs > System information shows, network "
   "and cloud included), core config and changing it, reload (all YAML, core, themes or one domain), restart "
   "(configuration checked first), database size and what takes the space, and Labs preview features.",
   {"action": E("What to do. Defaults to health.", ["health", "config", "config_update", "reload", "restart",
                                                     "database", "labs", "labs_update"]),
    "target": S("reload: all (default), core, themes, or a domain such as automation, template, input_number."),
    "changes_json": S("config_update: settings to change.", '{"location_name": "Thuis"}'),
    "safe_mode": B("restart: start in safe mode."), "skip_config_check": B("restart: even if the check fails."),
    "refresh": B("database: analyse the database now (which entities take the space); takes a while."),
    "domain": S("labs_update: the integration."), "feature": S("labs_update: the preview feature."),
    "enabled": B("labs_update: on or off. Defaults to true.")},
   [], destructive=True, ro_actions={"health", "config", "database", "labs"}, action_default="health"), t_system),
 "ha_energy": (T("The Energy dashboard's configuration: get (with the problems it reports), save (each key "
   "given replaces that list; backed up first), solar_forecast.",
   {"action": E("What to do. Defaults to get.", ["get", "save", "solar_forecast"]),
    "prefs_json": S("save: energy_sources, device_consumption, device_consumption_water and/or "
                    "device_consumption_gas.")},
   [], destructive=True, ro_actions={"get", "solar_forecast"}, action_default="get"), t_energy),
 "ha_assist": (T("Assist, the voice assistant: debug shows how Assist would understand a sentence (which "
   "intent, which entities) without doing anything; process carries it out as if spoken; agents and "
   "pipelines list what is configured.",
   {"action": E("What to do. Defaults to debug.", ["debug", "process", "agents", "pipelines"]),
    "text": S("debug/process: the sentence.", "zet het licht in de keuken aan"),
    "language": S("Defaults to Home Assistant's language."), "agent_id": S("process: another agent."),
    "conversation_id": S("process: continue a conversation.")},
   [], destructive=True, ro_actions={"debug", "agents", "pipelines"}, action_default="debug"), t_assist),
 "ha_marketplace": (T("Home Assistant's Marketplace (what HACS became in 2026.11): list or search repositories "
   "(installed, with updates), info, releases, install (or another version), uninstall, add or remove a "
   "custom repository, status. An integration takes effect after a restart.",
   {"action": E("What to do. Defaults to list.", ["list", "info", "releases", "install", "uninstall", "add",
                                                   "remove", "status"]),
    "query": S("list: words.", "dobiss"), "category": S("list/add: integration, plugin, theme, template, ..."),
    "installed": B("list: only installed."), "updates": B("list: only those with an update."),
    "limit": N("list: how many. Defaults to 25."),
    "repository": S("Its id from list, or owner/name.", "MatthiasVanDE/ha-dobiss-nxt"),
    "version": S("install: a version."),
    "replace_built_in": B("install: allow replacing a built-in integration of the same domain."),
    "accept_warning": B("install/add: accept the Marketplace's warning about unreviewed code, once the user has "
                        "agreed.")},
   [], destructive=True, ro_actions={"list", "info", "releases", "status"}, action_default="list",
   open_world=True), t_marketplace),
 "ha_calendar": (T("Calendars: list them, events in a period (all calendars or one), create, update or delete "
   "an event.",
   {"action": E("What to do. Defaults to events.", ["list", "events", "create", "update", "delete"]),
    "entity_id": S("The calendar.* entity."), "start": S("events: from (ISO, default now); create/update: start "
                                                         "(a date for all day)."),
    "end": S("events: until; create/update: end."), "days": N("events: days from start. Defaults to 7."),
    "summary": S("The event's title."), "description": S("Details."), "location": S("Where."),
    "rrule": S("Recurrence.", "FREQ=WEEKLY;BYDAY=MO"), "uid": S("update/delete: the event's uid."),
    "recurrence_id": S("update/delete: one occurrence."),
    "recurrence_range": S("update/delete: THISANDFUTURE for this and later ones.")},
   [], destructive=True, ro_actions={"list", "events"}, action_default="events"), t_calendar),
 "ha_todo": (T("To-do lists (shopping list and others): the lists, their items, add, update (rename, "
   "complete), remove, remove_completed, move.",
   {"action": E("What to do. Defaults to lists, or items when entity_id is given.",
                ["lists", "items", "add", "update", "remove", "remove_completed", "move"]),
    "entity_id": S("The todo.* entity."), "item": S("The item's text or uid."),
    "status": E("items: filter; update: set.", ["needs_action", "completed"]),
    "rename": S("update: new text."), "description": S("Details."), "due_date": S("A date."),
    "due_datetime": S("A date and time."), "after": S("move: the uid it goes after (empty = first).")},
   [], destructive=True, ro_actions={"lists", "items"}, action_default="lists"), t_todo),
 "ha_expose": (T("What the voice assistants can see. Without entity_ids: which entities are exposed. With "
   "them: expose or hide them -- to Assist (default), Alexa or Google Assistant through Home Assistant Cloud.",
   {"entity_ids": S("Comma separated."), "expose": B("true = expose (default), false = hide."),
    "assistants": S("Comma separated: assist, alexa, google. Defaults to assist.")},
   [], idempotent=True), t_expose),
 "ha_addons": (T("List every installed add-on with its state.", {}, [], ro=True), t_addons),
 "ha_addon_action": (T("Manage an add-on: info, logs, stats (CPU and memory), changelog, documentation; start, "
   "stop, restart, update, rebuild, install (from the store), uninstall; set_options changes only the options "
   "named and keeps the rest (the Supervisor would otherwise drop them), after a backup.",
   {"slug": S("Add-on slug ('self' is this one).", "a0d7b954_nodered"),
    "action": E("What to do.", ["info", "logs", "stats", "changelog", "documentation", "start", "stop",
                                "restart", "update", "rebuild", "install", "uninstall", "set_options"]),
    "lines": N("logs: how many lines. Defaults to 200."),
    "options_json": S("set_options: the options to change.", '{"log_level": "debug"}')},
   ["slug", "action"], destructive=True, ro_actions={"info", "logs", "stats", "changelog", "documentation"}),
   t_addon_action),
 "ha_download": (T("Fetch an endpoint and write the result as a FILE into the share folder, subdirectory "
   "ha-mcp. Use this for binary data: downloading a backup, a camera snapshot, a log file.",
   {"endpoint": S("Path.", "/backups/abc12345/download"),
    "target": S("'supervisor' (default) or 'core' for the Home Assistant API.")}, ["endpoint"]),
   t_download),
 "ha_upload": (T("Send a file from the share folder to an endpoint as a multipart upload. Required for "
   "anything that takes a file rather than JSON, such as restoring a backup.",
   {"file": S("File name inside the share subdirectory ha-mcp, or an absolute path.", "backup.tar"),
    "endpoint": S("Path.", "/backups/new/upload"),
    "field": S("Name of the form field. Defaults to 'file'."),
    "target": S("'supervisor' (default) or 'core'.")}, ["file", "endpoint"]), t_upload),
 "ha_supervisor": (T("Arbitrary call against the Supervisor API: host, OS, backups, network, add-on store. "
   "Restarting the core or rebooting the host checks the configuration first.",
   {"endpoint": S("Path.", "/backups"), "method": S("GET or POST. Defaults to GET."),
    "body_json": S("Request body as JSON text."),
    "skip_config_check": B("Restart or reboot even if the configuration check fails.")}, ["endpoint"]),
   t_supervisor),
 "ha_rest": (T("Arbitrary call against the Home Assistant REST API. Every endpoint is reachable this way.",
   {"path": S("Path, with or without the /api prefix.", "/states"),
    "method": S("GET, POST or DELETE. Defaults to GET."),
    "body_json": S("Request body as JSON text.")}, ["path"]), t_rest),
 "ha_ws": (T("Arbitrary command against the WebSocket API. The web interface uses it for nearly everything, "
   "so this reaches what REST does not offer: registries, integrations, dashboards, users, backups.",
   {"command": S("Command type.", "config/area_registry/list"),
    "params_json": S("Parameters as JSON text.")}, ["command"]), t_ws),
}

# What a client shows instead of the tool's name.
TITLES = {
    "ha_overview": "System overview", "ha_search": "Search entities", "ha_states": "Entity states",
    "ha_history": "State history", "ha_statistics": "Long-term statistics", "ha_logbook": "Logbook",
    "ha_error_log": "Logs", "ha_traces": "Automation traces", "ha_template": "Render template or test condition",
    "ha_service": "Call action", "ha_actions": "Search actions", "ha_fire_event": "Fire event",
    "ha_config_get": "Read configuration", "ha_config_save": "Save configuration",
    "ha_config_delete": "Delete configuration", "ha_blueprint": "Blueprints", "ha_check_config": "Check configuration",
    "ha_file": "Configuration files", "ha_dashboard": "Dashboards", "ha_camera": "Camera snapshot",
    "ha_registry": "Registries", "ha_integration": "Integrations", "ha_flow": "Setup and options flows",
    "ha_repairs": "Repairs", "ha_updates": "Updates", "ha_backup": "Backups", "ha_system": "System",
    "ha_energy": "Energy configuration", "ha_assist": "Assist", "ha_marketplace": "Marketplace",
    "ha_calendar": "Calendars", "ha_todo": "To-do lists", "ha_expose": "Voice assistant exposure",
    "ha_addons": "Add-ons", "ha_addon_action": "Manage add-on", "ha_download": "Download to file",
    "ha_upload": "Upload a file", "ha_supervisor": "Supervisor API", "ha_rest": "REST API", "ha_ws": "WebSocket API",
}
for _name, (_spec, _) in TOOLS.items():
    _spec["title"] = TITLES.get(_name, _name)
    _spec["annotations"]["title"] = _spec["title"]

SERVER_INFO = {
    "name": "home-assistant-api", "title": "Home Assistant", "version": VERSION,
    "websiteUrl": "https://github.com/MatthiasVanDE/hassio-mcp-server",
    "icons": [{"src": "https://raw.githubusercontent.com/MatthiasVanDE/hassio-mcp-server/main/ha_mcp_server/icon.png",
               "mimeType": "image/png", "sizes": ["256x256"]}],
}


# ------------------------------------------------------------------------ prompts
# Ready-made starting points. A client such as Claude Code offers them as slash
# commands; each one is a plan the model follows with the tools above.
PROMPTS = {
    "diagnose": {
        "title": "Find what is wrong",
        "description": "Go through everything Home Assistant reports as a problem and say what to do about it.",
        "arguments": [],
        "text": ("Find out what is wrong with this Home Assistant installation. Start with ha_overview, then "
                 "ha_repairs, ha_error_log source=errors, ha_integration (entries that are not loaded) and "
                 "ha_updates. Group what you find by how much it matters, explain each problem in plain words "
                 "with its likely cause, and propose a fix. Change nothing until I agree."),
    },
    "debug_automation": {
        "title": "Why did this automation (not) run",
        "description": "Explain from its configuration and traces what an automation did, or why it did not.",
        "arguments": [{"name": "automation", "description": "Its entity id or name.", "required": True}],
        "text": ("Explain why the automation {automation} did or did not do what it should. Find it with ha_search "
                 "if it is a name, read it with ha_config_get, look at its recent runs and the most relevant one "
                 "step by step with ha_traces, and check the logbook and the states of the entities it depends on. "
                 "Tell me what happened, why, and what to change. Change nothing until I agree."),
    },
    "create_automation": {
        "title": "Build an automation",
        "description": "Turn a description into a working, validated automation.",
        "arguments": [{"name": "description", "description": "What it should do.", "required": True}],
        "text": ("Build an automation that does this: {description}. Find the entities with ha_search and the "
                 "actions and their fields with ha_actions. Prefer native triggers and conditions over templates. "
                 "Validate it with ha_template validate_json, show me the configuration, and save it with "
                 "ha_config_save only after I agree; then read the review in the answer."),
    },
    "cleanup": {
        "title": "Tidy up",
        "description": "Find what is unused, broken or left behind: unavailable entities, orphaned devices, "
                       "unused helpers, failing integrations, statistics problems.",
        "arguments": [],
        "text": ("Look for things to tidy up in this Home Assistant: entities that have been unavailable for long "
                 "(ha_overview, ha_history), devices without entities or integration, helpers that no automation, "
                 "script or dashboard uses (ha_search with an exact id, ha_file action=search), integrations that "
                 "fail (ha_integration), statistics problems (ha_statistics validate=true) and ignored repairs. "
                 "List them with the evidence. Do not delete anything; I decide per item."),
    },
    "explain_entity": {
        "title": "Everything about one entity",
        "description": "Its state, history, what it belongs to and what uses it.",
        "arguments": [{"name": "entity_id", "description": "The entity.", "required": True}],
        "text": ("Tell me everything relevant about {entity_id}: its state and attributes (ha_states), its device, "
                 "area and integration and what uses it (ha_search with the exact id), how it behaved over the last "
                 "day (ha_history) and, if it has long-term statistics, the last month (ha_statistics). Point out "
                 "anything that looks wrong."),
    },
    "assist_check": {
        "title": "Why doesn't Assist understand this",
        "description": "Test a sentence against Assist and fix exposure or aliases.",
        "arguments": [{"name": "sentence", "description": "What was said.", "required": True}],
        "text": ("Assist did not handle the sentence \"{sentence}\" as expected. Use ha_assist action=debug to see "
                 "how it is understood, ha_expose to see whether the entities are exposed, and ha_registry for their "
                 "names and aliases. Explain what goes wrong and propose the smallest fix (expose, an alias, other "
                 "wording). Change nothing until I agree."),
    },
}


def get_prompt(name, arguments):
    p = PROMPTS.get(name)
    if p is None:
        return None
    arguments = arguments if isinstance(arguments, dict) else {}
    args = {a["name"]: arguments.get(a["name"], "") for a in p["arguments"]}
    missing = [a["name"] for a in p["arguments"] if a.get("required") and not str(args.get(a["name"])).strip()]
    if missing:
        raise ValueError(f"missing argument(s): {', '.join(missing)}")
    text = p["text"]
    for k, v in args.items():
        text = text.replace("{" + k + "}", str(v))
    return {"description": p["description"], "messages": [{"role": "user", "content": {"type": "text", "text": text}}]}


# ---------------------------------------------------------------------- resources
# The same answers as some tools, as documents a client can attach (Claude Code: @).
RESOURCES = {
    "ha://overview": ("Overview", "The state of the installation, as ha_overview gives it.",
                      lambda: t_overview({})),
    "ha://repairs": ("Repairs", "Open repair issues with their explanation.", lambda: t_repairs({})),
    "ha://updates": ("Updates", "Pending updates.", lambda: t_updates({})),
    "ha://errors": ("Errors and warnings", "Home Assistant's de-duplicated list since the last start.",
                    lambda: t_errorlog({"source": "errors"})),
    "ha://integrations": ("Integrations", "Every config entry and its state.", lambda: t_integration({})),
}
RESOURCE_TEMPLATES = {
    "ha://entity/{entity_id}": ("Entity", "One entity: state, attributes and registry entry.",
                                lambda v: {"state": _body(t_states({"entity_id": v["entity_id"]})),
                                           "registry": ws_cmd("config/entity_registry/get",
                                                              {"entity_id": v["entity_id"]})}),
    "ha://automation/{id}": ("Automation", "An automation's configuration.",
                             lambda v: t_cfg_get({"kind": "automation", "object_id": v["id"]})),
    "ha://script/{id}": ("Script", "A script's configuration.",
                         lambda v: t_cfg_get({"kind": "script", "object_id": v["id"]})),
    "ha://history/{entity_id}": ("History", "The last 24 hours of an entity.",
                                 lambda v: t_history({"entity_id": v["entity_id"]})),
    "ha://dashboard/{url_path}": ("Dashboard", "A dashboard's outline.",
                                  lambda v: t_dashboard({"action": "get", "url_path": v["url_path"]})),
    "ha://file/{path}": ("File", "A file in the configuration directory.",
                         lambda v: t_file({"action": "read", "path": v["path"]})),
}


def _body(res):
    return res.get("body") if isinstance(res, dict) and res.get("status") == 200 else res


def _match_template(template, uri):
    rx = "^" + re.sub(r"\\\{(\w+)\\\}", lambda m: f"(?P<{m.group(1)}>.+)", re.escape(template)) + "$"
    m = re.match(rx, uri)
    return {k: urllib.parse.unquote(v) for k, v in m.groupdict().items()} if m else None


def read_resource(uri):
    if uri in RESOURCES:
        return RESOURCES[uri][2]()
    for template, (_, _, fn) in RESOURCE_TEMPLATES.items():
        values = _match_template(template, uri)
        if values:
            return fn(values)
    return None


# --------------------------------------------------------------------- completion
def complete(ref, argument):
    """Suggestions for a prompt argument or a resource template variable, by prefix."""
    name, raw = argument.get("name"), str(argument.get("value") or "")
    value = raw.casefold()
    states = None
    if name in ("automation", "entity_id", "id"):
        res = core("GET", "/states")
        states = res.get("body") if isinstance(res.get("body"), list) else []
    if name == "automation" or (name == "id" and "automation" in str(ref.get("uri"))):
        pool = [s["entity_id"] for s in states if s["entity_id"].startswith("automation.")] if name == "automation" \
            else [str((s.get("attributes") or {}).get("id")) for s in states
                  if s["entity_id"].startswith("automation.") and (s.get("attributes") or {}).get("id")]
    elif name == "id" and "script" in str(ref.get("uri")):
        pool = [s["entity_id"].split(".", 1)[1] for s in states if s["entity_id"].startswith("script.")]
    elif name == "entity_id":
        pool = [s["entity_id"] for s in states]
    elif name == "url_path":
        dashes = ws_cmd("lovelace/dashboards/list")
        pool = ["lovelace"] + [d.get("url_path") for d in dashes if isinstance(d, dict)] if isinstance(dashes, list) \
            else ["lovelace"]
    elif name == "path" and file_mode() != "off":
        try:
            full, rel = _resolve(os.path.dirname(raw) if "/" in raw else "")
            pool = [os.path.join(rel, n) if rel else n for n in sorted(os.listdir(full))
                    if not _refusal(os.path.join(rel, n) if rel else n, False)]
        except (ValueError, OSError):
            pool = []
    else:
        pool = []
    hits = [p for p in pool if p and p.casefold().startswith(value)] or \
        [p for p in pool if p and value in p.casefold()]
    return {"values": hits[:100], "total": len(hits), "hasMore": len(hits) > 100}

# ------------------------------------------------------------------ read-only access
# A second token, for a client that should be able to look but not touch: a
# dashboard assistant, a family member's chat, an experiment. Tools marked read-only
# are simply allowed. The escape hatches are allowed only for calls that cannot
# change anything; everything else is refused before it reaches Home Assistant.
RO_WS = re.compile(r"(^|/)(list|get|info|config|related|list_issues|current_user|log_info|"
                   r"statistics_during_period|list_statistic_ids|history_during_period|"
                   r"get_events|get_prefs|get_states|get_config|get_services|subscriptions)$")
RO_WS_DENY = re.compile(r"(^|/)(auth/|config/auth/)")


def readonly_refusal(name, args):
    """Why a read-only client may not make this call, or None."""
    spec = TOOLS[name][0]
    if spec["annotations"]["readOnlyHint"]:
        return None
    method = (args.get("method") or "GET").strip().upper()
    if name == "ha_file" and (args.get("action") or "read") in ("list", "read", "search"):
        return None
    if spec.get("_ro_actions") and (args.get("action") or spec.get("_action_default")) in spec["_ro_actions"]:
        return None
    if name == "ha_todo" and not args.get("action"):
        return None
    if name == "ha_expose" and not args.get("entity_ids"):
        return None
    if name == "ha_supervisor" and method == "GET" and \
            re.search(r"(^|/)addons/[^/]+/options", args.get("endpoint") or ""):
        return "an add-on's options hold its credentials, and this client connected with the read-only token."
    if name in ("ha_rest", "ha_supervisor") and method == "GET":
        return None
    if name == "ha_ws" and RO_WS.search(args.get("command") or "") and not RO_WS_DENY.search(args.get("command")):
        return None
    return (f"{name} with these arguments can change Home Assistant, and this client connected with the "
            "read-only token. Nothing was changed.")


# Keys whose value is a credential, wherever they turn up in an answer: an add-on's
# password option, a discovery's MQTT login, a camera's access_token attribute.
CREDENTIAL_KEY = re.compile(r"(pass(word|wd)?|secret|token|api_?key|psk|private_key|credentials?)$", re.I)
REDACTED = "[redacted for the read-only token]"


def redact(value):
    """An answer as a read-only client may see it: without the means to act elsewhere.

    The add-on's own info carries its options, and with them both tokens; another
    add-on's info carries its passwords. Read-only is look-but-not-touch, and a
    credential is a way to touch.
    """
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if isinstance(k, str) and CREDENTIAL_KEY.search(k) and isinstance(v, str) and v:
                out[k] = REDACTED
            elif k == "options" and isinstance(v, dict) and ("slug" in value or "boot" in value):
                # An add-on's configuration, whatever its keys are called.
                out[k] = {ok: REDACTED for ok in v}
            else:
                out[k] = redact(v)
        return out
    if isinstance(value, list):
        return [redact(v) for v in value]
    return value


def redact_text(text):
    """The tokens of this add-on, wherever they appear verbatim (its own log, a file)."""
    for secret in (TOKEN, READONLY_TOKEN):
        if secret and len(secret) >= 8:
            text = text.replace(secret, REDACTED)
    return text


# Arguments that may carry a password or a file's contents: a flow's answers, an
# add-on's options, a backup's key. The log is readable with the read-only token
# (ha_addon_action logs), so these are logged by size only.
LOG_OPAQUE = re.compile(r"(_json|^content|^old_text|^new_text)$")


def _loggable(args):
    return {k: (f"<{len(str(v))} chars>" if isinstance(k, str) and (LOG_OPAQUE.search(k) or CREDENTIAL_KEY.search(k))
                else v) for k, v in args.items()}


def readonly_tool_visible(name):
    """What a read-only client sees in tools/list: everything it can use at least partly."""
    return TOOLS[name][0]["annotations"]["readOnlyHint"] or bool(TOOLS[name][0].get("_ro_actions")) or name in (
        "ha_rest", "ha_ws", "ha_supervisor", "ha_file", "ha_expose")


INSTRUCTIONS = """This server is a Home Assistant installation, with full administrative access.
- To orient yourself, or when something is wrong, start with ha_overview; for "which entity is ...", ha_search.
- Before changing an automation or script, read it with ha_config_get; to see why it misbehaved, ha_traces.
- ha_error_log source=errors is the de-duplicated error list; the raw log comes with search and level filters.
- Every overwrite or delete made through ha_config_save, ha_config_delete, ha_file, ha_dashboard, ha_registry,
  ha_blueprint, ha_energy and add-on options keeps the previous version in /share/ha-mcp/backups (the path is in
  the answer), so a change can be undone.
- After editing YAML, run ha_check_config before reloading or restarting.
- Unsure which fields an action takes: ha_actions. Setting up an integration, changing its options, and UI
  helpers such as template sensors or utility meters: ha_flow.
- All times, in questions and in answers, are in the Home Assistant time zone. Timestamps
  that Home Assistant returns in UTC are converted, keeping their offset (+01:00)."""


# ---------------------------------------------------------------------- JSON-RPC
# The MCP revisions this server can answer in, newest first. For a server that only
# offers tools over a stateless transport they differ in nothing it has to do. A client
# asking for one of them gets it; any other request -- a revision newer than this list,
# or none at all -- gets the newest, and the client decides whether it can work with
# that. Echoing back whatever was asked, as this server used to, claims support for
# revisions it has never seen.
PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")


def negotiate(params):
    asked = (params or {}).get("protocolVersion") if isinstance(params, dict) else None
    return asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]


def handle_rpc(req, readonly=False):
    """Return a response dict, or None for a notification."""
    method, rid = req.get("method"), req.get("id")
    if method == "initialize":
        return {"jsonrpc": "2.0", "id": rid, "result": {
            "protocolVersion": negotiate(req.get("params")),
            "capabilities": {"tools": {"listChanged": False}, "prompts": {"listChanged": False},
                             "resources": {"listChanged": False, "subscribe": False}, "completions": {}},
            "serverInfo": SERVER_INFO,
            "instructions": INSTRUCTIONS + ("\n- This connection is READ-ONLY: calls that would change "
                                            "anything are refused." if readonly else "")}}
    if method in ("notifications/initialized", "notifications/cancelled"):
        return None
    if method == "ping":
        return {"jsonrpc": "2.0", "id": rid, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": rid, "result": {
            "tools": [{"name": n, **public(spec)} for n, (spec, _) in TOOLS.items()
                      if not readonly or readonly_tool_visible(n)]}}
    if method in ("prompts/list", "prompts/get", "resources/list", "resources/templates/list", "resources/read",
                  "completion/complete"):
        return _handle_extras(method, rid, req.get("params") if isinstance(req.get("params"), dict) else {},
                              readonly)
    if method == "tools/call":
        p = req.get("params") if isinstance(req.get("params"), dict) else {}
        name = p.get("name")
        args = p.get("arguments") or {}
        if not isinstance(name, str) or name not in TOOLS:
            # -32602, invalid params: the method exists, the tool named in it does not.
            return {"jsonrpc": "2.0", "id": rid,
                    "error": {"code": -32602, "message": f"unknown tool: {name}"}}
        # Arguments that do not fit the schema are the caller's to correct, so they come
        # back as a tool error the model can read and act on. Without this check a missing
        # argument surfaced as "KeyError: 'command'".
        if not isinstance(args, dict):
            problem = "arguments must be a JSON object"
        else:
            missing = [k for k in TOOLS[name][0]["inputSchema"].get("required", []) if args.get(k) in (None, "")]
            problem = f"missing required argument{'s' if len(missing) > 1 else ''}: {', '.join(missing)}" \
                if missing else None
        if problem:
            return {"jsonrpc": "2.0", "id": rid,
                    "result": {"content": [{"type": "text", "text": f"{name}: {problem}"}], "isError": True}}
        log(f"tool {name}{' (read-only)' if readonly else ''} "
            f"{json.dumps(_loggable(args), ensure_ascii=False)[:160]}", "debug")
        refusal = readonly_refusal(name, args) if readonly else None
        if refusal:
            return {"jsonrpc": "2.0", "id": rid,
                    "result": {"content": [{"type": "text", "text": refusal}], "isError": True}}
        mark = READONLY_CALL.set(bool(readonly))
        try:
            out = TOOLS[name][1](args)
            # A tool that returns something other than text (a camera image) says so.
            if isinstance(out, dict) and "__content__" in out:
                return {"jsonrpc": "2.0", "id": rid, "result": {"content": out["__content__"], "isError": False}}
            if out is None:
                # Some websocket commands answer success without data (an ignore, a move).
                out = {"done": True}
            if readonly:
                out = redact(out)
            if name not in VERBATIM_TOOLS:
                out = localize(out)
            txt = out if isinstance(out, str) else json.dumps(out, ensure_ascii=False, default=str)
            err = isinstance(out, dict) and bool(out.get("error"))
        except Exception as e:
            log(f"tool {name} failed: {type(e).__name__}: {e}", "error")
            txt, err = f"{type(e).__name__}: {e}", True
        finally:
            READONLY_CALL.reset(mark)
        if readonly:
            txt = redact_text(txt)
        return {"jsonrpc": "2.0", "id": rid,
                "result": {"content": [{"type": "text", "text": clip(txt, name)}], "isError": err}}
    if rid is None:
        return None
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"unsupported: {method}"}}


def _handle_extras(method, rid, p, readonly):
    """Prompts, resources and completion: everything besides tools."""
    def ok(result):
        return {"jsonrpc": "2.0", "id": rid, "result": result}

    def fail(code, message):
        return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}}
    if method == "prompts/list":
        return ok({"prompts": [{"name": n, "title": v["title"], "description": v["description"],
                                "arguments": v["arguments"]} for n, v in PROMPTS.items()]})
    if method == "prompts/get":
        try:
            prompt = get_prompt(p.get("name"), p.get("arguments"))
        except ValueError as e:
            return fail(-32602, str(e))
        return ok(prompt) if prompt else fail(-32602, f"unknown prompt: {p.get('name')}")
    if method == "resources/list":
        return ok({"resources": [{"uri": u, "name": u.split("//", 1)[1], "title": t, "description": d,
                                  "mimeType": "application/json"} for u, (t, d, _) in RESOURCES.items()]})
    if method == "resources/templates/list":
        return ok({"resourceTemplates": [{"uriTemplate": u, "name": u.split("//", 1)[1].split("/")[0], "title": t,
                                          "description": d, "mimeType": "application/json"}
                                         for u, (t, d, _) in RESOURCE_TEMPLATES.items()]})
    if method == "resources/read":
        uri = p.get("uri") or ""
        mark = READONLY_CALL.set(bool(readonly))
        try:
            out = read_resource(uri)
        except Exception as e:
            log(f"resource {uri} failed: {type(e).__name__}: {e}", "error")
            return fail(-32603, f"{type(e).__name__}: {e}")
        finally:
            READONLY_CALL.reset(mark)
        if out is None:
            # -32002 is the code the specification sets aside for "resource not found".
            return fail(-32002, f"resource not found: {uri}")
        if readonly:
            out = redact(out)
        text = json.dumps(localize(out), ensure_ascii=False, default=str)
        if readonly:
            text = redact_text(text)
        return ok({"contents": [{"uri": uri, "mimeType": "application/json", "text": clip(text, "resource")}]})
    if method == "completion/complete":
        ref = p.get("ref") if isinstance(p.get("ref"), dict) else {}
        arg = p.get("argument") if isinstance(p.get("argument"), dict) else {}
        mark = READONLY_CALL.set(bool(readonly))
        try:
            return ok({"completion": complete(ref, arg)})
        finally:
            READONLY_CALL.reset(mark)
    return fail(-32601, f"unsupported: {method}")


def dispatch(req, readonly=False):
    """Route one request, or a JSON-RPC batch, to handle_rpc.

    A client is free to send an array of calls, and anything that is neither an
    array nor an object is simply malformed. Both used to reach handle_rpc as-is
    and take the connection down with an AttributeError instead of producing the
    error response the caller is entitled to.
    """
    if isinstance(req, list):
        out = [r for r in (dispatch(x, readonly) for x in req) if r is not None]
        return out or None
    if not isinstance(req, dict):
        return {"jsonrpc": "2.0", "id": None,
                "error": {"code": -32600, "message": "invalid request: expected a JSON object"}}
    return handle_rpc(req, readonly)


# -------------------------------------------------------------------------- HTTP
SESSIONS = {}
SESSIONS_LOCK = threading.Lock()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        log(f"{self.address_string()} {fmt % args}", "debug")

    def _auth_ok(self):
        """'full', 'readonly' or None, for the token this request carries."""
        got = self.headers.get("Authorization", "")
        if not got.startswith("Bearer "):
            return None
        # compare_digest on str requires both sides to be ASCII; comparing bytes
        # keeps a token with an accent in it from raising instead of returning 401.
        sent = got[7:].strip().encode()
        if secrets.compare_digest(sent, TOKEN.encode()):
            return "full"
        if READONLY_TOKEN and secrets.compare_digest(sent, READONLY_TOKEN.encode()):
            return "readonly"
        return None

    def _send(self, code, body=b"", ctype="application/json", headers=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _deny(self):
        self._send(401, json.dumps({"error": "missing or invalid bearer token"}).encode())

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/health":
            return self._send(200, json.dumps({"status": "ok", "version": VERSION, "tools": len(TOOLS)}).encode())
        access = self._auth_ok()
        if not access:
            return self._deny()
        if path == "/sse":
            return self._sse(access == "readonly")
        if path == "/mcp":
            return self._post_only()
        self._send(404, b'{"error":"unknown path"}')

    def do_DELETE(self):
        if not self._auth_ok():
            return self._deny()
        if urllib.parse.urlparse(self.path).path == "/mcp":
            return self._post_only()
        self._send(404, b'{"error":"unknown path"}')

    def _post_only(self):
        """GET /mcp opens a stream for messages from the server, DELETE /mcp ends a session.

        This server is stateless and never sends anything of its own accord, so it has
        neither. The streamable HTTP transport says to answer that with 405; clients
        read it as "no stream here" and carry on, where a 404 is reported as an error.
        """
        self._send(405, b'{"error":"this endpoint only takes POST"}', headers={"Allow": "POST"})

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        try:
            length = int(self.headers.get("Content-Length", 0) or 0)
        except ValueError:
            return self._send(400, b'{"error":"invalid Content-Length"}')
        if length > MAX_BODY:
            return self._send(413, b'{"error":"request body too large"}')
        # Read the body before answering, even on a rejected request: leaving it in
        # the socket desynchronises the next request on a keep-alive connection.
        raw = self.rfile.read(length) if length else b""
        access = self._auth_ok()
        if not access:
            return self._deny()
        readonly = access == "readonly"
        try:
            req = json.loads(raw or b"{}")
        except Exception:
            return self._send(400, b'{"error":"invalid JSON"}')

        if parsed.path == "/mcp":
            # Stateless: the answer goes straight back in the same request.
            resp = dispatch(req, readonly)
            if resp is None:
                return self._send(202, b"")
            return self._send(200, json.dumps(resp).encode())

        if parsed.path.startswith("/messages"):
            sid = urllib.parse.parse_qs(parsed.query).get("session_id", [""])[0]
            with SESSIONS_LOCK:
                session = SESSIONS.get(sid)
            if session is None:
                return self._send(404, b'{"error":"unknown session"}')
            q, session_readonly = session
            # A session opened with the read-only token stays read-only, whatever
            # token the individual message carries.
            resp = dispatch(req, readonly or session_readonly)
            if resp is not None:
                q.put(resp)
            return self._send(202, b"")

        self._send(404, b'{"error":"unknown path"}')

    def _sse(self, readonly=False):
        sid = secrets.token_hex(16)
        q = queue.Queue()
        with SESSIONS_LOCK:
            SESSIONS[sid] = (q, readonly)
        log(f"SSE session opened: {sid}", "debug")
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        try:
            self.wfile.write(f"event: endpoint\ndata: /messages?session_id={sid}\n\n".encode())
            self.wfile.flush()
            while True:
                try:
                    msg = q.get(timeout=15)
                    self.wfile.write(f"event: message\ndata: {json.dumps(msg)}\n\n".encode())
                except queue.Empty:
                    # Keepalive as a comment line, or a router closes the connection.
                    self.wfile.write(b": ping\n\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            log(f"SSE session closed: {sid}", "debug")
        finally:
            with SESSIONS_LOCK:
                SESSIONS.pop(sid, None)


# --------------------------------------------------------------- the add-on page
# Served over Supervisor ingress, on its own port, so Home Assistant shows an
# "OPEN WEB UI" button and takes care of logging the user in. This is what turns the
# add-on from something you configure by reading documentation into something you
# open, copy and paste. It never serves the MCP protocol itself: that stays on PORT,
# behind the bearer token, because an MCP client cannot hold a Home Assistant
# session.


def guess_host():
    """The address an MCP client outside this container should connect to.

    Home Assistant's own internal_url is the best answer when it is set; failing
    that, the address of the primary network interface as the Supervisor reports it.
    Neither is guaranteed to be reachable from wherever the client runs, so the page
    presents it as a starting point rather than as the truth.
    """
    cfg = core("GET", "/config").get("body")
    if isinstance(cfg, dict):
        for key in ("internal_url", "external_url"):
            host = urllib.parse.urlparse((cfg.get(key) or "").strip() or "//").hostname
            if host:
                return host
    data = (sup("GET", "/network/info").get("body") or {}).get("data", {})
    for iface in sorted(data.get("interfaces", []), key=lambda i: not i.get("primary")):
        for cidr in (iface.get("ipv4") or {}).get("address", []):
            if cidr:
                return cidr.split("/")[0]
    return "homeassistant.local"


def is_admin(user_id):
    """Whether the Home Assistant user behind an ingress request is an administrator.

    Ingress authenticates the user but does not by itself keep non-administrators
    out, and this page shows the token -- which is unrestricted control over the
    house. `config/auth/list` carries no is_admin field; membership of the
    `system-admin` group is what the frontend checks, so that is what is checked
    here. Returns None when the answer could not be established, which the page
    treats as "not proven" and explains, rather than silently denying.
    """
    if not user_id:
        return False
    users = ws_cmd("config/auth/list")
    if not isinstance(users, list):
        log(f"could not establish whether the ingress user is an administrator: {users}", "warning")
        return None
    for user in users:
        if user.get("id") == user_id:
            return "system-admin" in (user.get("group_ids") or [])
    return False


PAGE_CSS = """
:root {
  color-scheme: light dark;
  --bg: #f4f6f8; --card: #ffffff; --ink: #1c2126; --muted: #5d6b79;
  --line: #e2e7ec; --accent: #03a9f4; --ok: #1f9254; --warn: #b86e00;
  --code-bg: #f7f9fb;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #111418; --card: #1a1f25; --ink: #e8edf2; --muted: #9aa8b6;
    --line: #2a313a; --accent: #4fc3f7; --ok: #4ecb8a; --warn: #e0a34a;
    --code-bg: #12161b;
  }
}
* { box-sizing: border-box; }
body {
  margin: 0; padding: 24px 16px 64px; background: var(--bg); color: var(--ink);
  font: 15px/1.55 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
}
.wrap { max-width: 880px; margin: 0 auto; }
header { display: flex; align-items: baseline; gap: 12px; flex-wrap: wrap; margin-bottom: 4px; }
h1 { font-size: 22px; margin: 0; letter-spacing: -0.01em; }
h2 { font-size: 15px; margin: 28px 0 10px; text-transform: uppercase;
     letter-spacing: 0.06em; color: var(--muted); }
p { margin: 0 0 12px; }
.sub { color: var(--muted); margin-bottom: 20px; }
.pill { font-size: 12px; font-weight: 600; padding: 3px 10px; border-radius: 999px;
        background: color-mix(in srgb, var(--ok) 18%, transparent); color: var(--ok); }
.card { background: var(--card); border: 1px solid var(--line); border-radius: 12px;
        padding: 16px 18px; }
.grid { display: grid; gap: 12px; grid-template-columns: repeat(auto-fit, minmax(190px, 1fr)); }
.grid .card strong { display: block; font-size: 18px; font-weight: 600; }
.grid .card span { color: var(--muted); font-size: 12px; text-transform: uppercase;
                   letter-spacing: 0.05em; }
.row { display: flex; align-items: center; gap: 10px; margin-bottom: 10px; flex-wrap: wrap; }
.row label { min-width: 84px; color: var(--muted); font-size: 13px; }
code, pre { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 13px; }
pre { background: var(--code-bg); border: 1px solid var(--line); border-radius: 8px;
      padding: 12px 14px; overflow-x: auto; margin: 0 0 6px; }
.val { background: var(--code-bg); border: 1px solid var(--line); border-radius: 8px;
       padding: 6px 10px; flex: 1 1 260px; overflow-x: auto; white-space: nowrap; }
button { font: inherit; font-size: 13px; padding: 6px 12px; border-radius: 8px;
         border: 1px solid var(--line); background: var(--card); color: var(--ink);
         cursor: pointer; }
button:hover { border-color: var(--accent); color: var(--accent); }
.secret { transition: filter .15s; }
body.hide-secrets .secret { filter: blur(5px); }
table { width: 100%; border-collapse: collapse; }
td { padding: 7px 10px; border-top: 1px solid var(--line); vertical-align: top; }
tr:first-child td { border-top: 0; }
td.name { white-space: nowrap; font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
          font-size: 13px; color: var(--accent); }
td.what { color: var(--muted); font-size: 13px; }
.note { color: var(--muted); font-size: 13px; }
.warn { color: var(--warn); }
footer { margin-top: 32px; color: var(--muted); font-size: 13px; }
a { color: var(--accent); }
"""

PAGE_JS = """
function copy(id, btn) {
  var text = document.getElementById(id).dataset.value;
  var done = function () { var t = btn.textContent; btn.textContent = 'Copied'; 
    setTimeout(function () { btn.textContent = t; }, 1200); };
  // The clipboard API needs a secure context, which plain http on a local address is
  // not, so the old textarea trick has to stay as a fallback.
  if (navigator.clipboard && window.isSecureContext) {
    navigator.clipboard.writeText(text).then(done, function () { fallback(text, done); });
  } else { fallback(text, done); }
}
function fallback(text, done) {
  var ta = document.createElement('textarea');
  ta.value = text; ta.style.position = 'fixed'; ta.style.opacity = '0';
  document.body.appendChild(ta); ta.select();
  try { document.execCommand('copy'); done(); } catch (e) { window.prompt('Copy:', text); }
  document.body.removeChild(ta);
}
function toggleSecrets(btn) {
  var hidden = document.body.classList.toggle('hide-secrets');
  btn.textContent = hidden ? 'Show secrets' : 'Hide secrets';
}
"""


def _field(label, element_id, value, shown=None, secret=False):
    """One labelled value with a copy button; `shown` may differ from what is copied."""
    css = " secret" if secret else ""
    return (f'<div class="row"><label>{html.escape(label)}</label>'
            f'<div class="val{css}" id="{element_id}" data-value="{html.escape(value, quote=True)}">'
            f'{html.escape(shown if shown is not None else value)}</div>'
            f'<button onclick="copy(\'{element_id}\', this)">Copy</button></div>')


def _block(label, element_id, text, secret=True):
    css = " secret" if secret else ""
    return (f'<h2>{html.escape(label)}</h2>'
            f'<pre class="{css.strip()}" id="{element_id}" '
            f'data-value="{html.escape(text, quote=True)}">{html.escape(text)}</pre>'
            f'<button onclick="copy(\'{element_id}\', this)">Copy</button>')


def render_page(user_name, admin):
    """The whole page, server-rendered: no build step, no assets, no requests out."""
    ping = core("GET", "/")
    connected = ping.get("status") == 200
    url = f"http://{HOST}:{PORT}/mcp"
    token = TOKEN if admin is True else ""
    shown = token or "•" * 32

    cards = [
        ("Home Assistant", "connected" if connected else "unreachable",
         "API answers" if connected else f"HTTP {ping.get('status')} {ping.get('error', '')}"),
        ("Tools", str(len(TOOLS)), "exposed over MCP"),
        ("Time zone", TZ_LABEL.split(" (")[0], "used for relative questions"),
        ("File access", file_mode().replace("_", " "), "to the configuration directory"),
        ("Version", VERSION, "add-on"),
    ]
    card_html = "".join(f'<div class="card"><span>{html.escape(c)}</span>'
                        f'<strong>{html.escape(v)}</strong>'
                        f'<span class="note">{html.escape(n)}</span></div>'
                        for c, v, n in cards)

    if admin is True:
        secret_note = ('The token is full administrative access to your home. Treat it like a '
                       'password: it grants everything you can do in Home Assistant, and more.')
    elif admin is False:
        secret_note = ('<span class="warn">The token is hidden because your Home Assistant account '
                       'is not an administrator.</span> Ask an administrator for it, or read it from '
                       'the add-on log.')
    else:
        secret_note = ('<span class="warn">The token is hidden because it could not be established '
                       'that you are an administrator.</span> It is also printed in the add-on log '
                       'on every start.')

    cli = (f'claude mcp add --transport http home-assistant {url} \\\n'
           f'  --header "Authorization: Bearer {token or "YOUR-TOKEN"}"')
    cfg = json.dumps({"mcpServers": {"home-assistant": {
        "type": "http", "url": url,
        "headers": {"Authorization": f"Bearer {token or 'YOUR-TOKEN'}"}}}}, indent=2)

    rows = "".join(f'<tr><td class="name">{html.escape(name)}</td>'
                   f'<td class="what">{html.escape(spec[0]["description"].split(". ")[0])}</td></tr>'
                   for name, spec in TOOLS.items())

    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>MCP Server</title><style>{PAGE_CSS}</style></head>
<body class="hide-secrets"><div class="wrap">
<header><h1>MCP Server</h1>
<span class="pill">{'running' if connected else 'no connection to Home Assistant'}</span></header>
<p class="sub">{html.escape(f'Hello {user_name}. ' if user_name else '')}Point an MCP client at the
endpoint below and it can read, diagnose and edit this Home Assistant installation.</p>

<div class="grid">{card_html}</div>

<h2>Connect a client</h2>
<div class="card">
{_field('Endpoint', 'f-url', url)}
{_field('Token', 'f-token', token or 'unavailable', shown, secret=True)}
<p class="note">{secret_note}</p>
<button onclick="toggleSecrets(this)">Show secrets</button>
</div>

{_block('Claude Code', 'b-cli', cli)}
{_block('Any client that takes a JSON configuration', 'b-cfg', cfg)}
<p class="note">A client that speaks only stdio needs a bridge:
<code>npx -y mcp-remote http://{html.escape(HOST)}:{PORT}/sse --header "Authorization: Bearer ..."</code></p>

<h2>{len(TOOLS)} tools</h2>
<div class="card"><table>{rows}</table></div>

<footer>Add-on {VERSION} &middot;
<a href="https://github.com/MatthiasVanDE/hassio-mcp-server" target="_blank" rel="noreferrer">
documentation and source</a> &middot; the endpoint above is not reachable from the internet unless
you deliberately make it so.</footer>
</div><script>{PAGE_JS}</script></body></html>"""


class IngressHandler(BaseHTTPRequestHandler):
    """Everything here is reachable only through the Supervisor: the port is not
    published to the host, Supervisor only proxies a logged-in session, and a request
    that does not come from the Supervisor's proxy is refused."""

    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        log(f"ingress {self.address_string()} {fmt % args}", "debug")

    def do_GET(self):
        # Ingress rewrites the path, so any path is the page -- except the odds and ends
        # a browser asks for on its own. Rendering the page for a favicon would mean an
        # API call and a user lookup for nothing.
        if self.client_address[0] not in INGRESS_PEERS:
            log(f"ingress request from {self.client_address[0]} refused: only the Supervisor's ingress "
                f"proxy ({', '.join(sorted(INGRESS_PEERS))}) may open the add-on page", "warning")
            return self.send_error(403)
        path = urllib.parse.urlparse(self.path).path
        if os.path.splitext(path)[1] in (".ico", ".png", ".svg", ".css", ".js", ".map"):
            return self.send_error(404)
        body = render_page(
            self.headers.get("X-Remote-User-Display-Name") or self.headers.get("X-Remote-User-Name") or "",
            is_admin(self.headers.get("X-Remote-User-Id", "")),
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        # The page carries a secret; no proxy or browser should keep a copy.
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)



class Server(ThreadingHTTPServer):
    """ThreadingHTTPServer that does not shout about a client hanging up.

    A disconnecting client is ordinary: an SSE stream closed, a bridge restarted, a
    watchdog probe timing out. The default handler prints a full traceback for each
    one, which in an add-on log reads like a crash and invites bug reports about
    something that is working exactly as intended.
    """

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, TimeoutError)):
            return log(f"client {client_address[0]} disconnected: {type(exc).__name__}", "debug")
        super().handle_error(request, client_address)


def resolve_timezone():
    """Take the time zone from the add-on options, else from Home Assistant itself.

    Relative questions ("the last 24 hours") are turned into absolute timestamps
    here, and every history, logbook and statistics answer is printed in this zone.
    Computing those in UTC on an installation that is not on UTC silently shifts
    every one of them by an hour or two, so it is worth one API call.

    Returns (zone, label, final). `final` is False when Home Assistant could not be
    asked yet -- the add-on starts with `startup: services`, often while Core is
    still booting and answers 502 -- and the answer is only a stand-in: the time
    zone the Supervisor passes in $TZ, or UTC. The caller then keeps asking.
    """
    name = (OPTIONS.get("timezone") or "").strip()
    if name:
        try:
            return ZoneInfo(name), f"{name} (from the add-on configuration)", True
        except Exception:
            log(f"the timezone option {name!r} is not a valid IANA name; ignoring it", "warning")
    cfg = core("GET", "/config").get("body")
    if isinstance(cfg, dict) and cfg.get("time_zone"):
        try:
            return ZoneInfo(cfg["time_zone"]), f"{cfg['time_zone']} (from Home Assistant)", True
        except Exception:
            pass
    env = (os.environ.get("TZ") or "").strip()
    if env:
        try:
            return ZoneInfo(env), f"{env} (from the Supervisor; Home Assistant not reachable yet)", False
        except Exception:
            pass
    return timezone.utc, "UTC (Home Assistant not reachable yet)", False


def _keep_resolving_timezone():
    """Ask Home Assistant again until it answers, instead of staying on a guess for good.

    Before this, a start during a Core restart left the add-on on UTC until its next
    restart -- days, in practice -- and every timestamp it printed was an hour off.
    """
    global TZ, TZ_LABEL
    delay = 5
    while True:
        threading.Event().wait(delay)
        tz, label, final = resolve_timezone()
        if final:
            TZ, TZ_LABEL = tz, label
            log(f"time zone: {TZ_LABEL}")
            return
        delay = min(delay * 2, 60)


def resolve_token():
    """The bearer token clients must send: the configured one, or one generated once.

    An empty `token` option used to be fatal, which made the very first start of the
    add-on a crash, and the first impression a red error. Generating one instead
    means the add-on comes up working, and the token is on its own page with a copy
    button and in the log. The generated token is kept in /data so that it survives
    a restart and an update -- a token that changed on every start would silently
    break every client that had been configured with it.
    """
    configured = (OPTIONS.get("token") or "").strip()
    if configured:
        return configured, "configuration"
    try:
        with open(TOKEN_FILE) as f:
            saved = f.read().strip()
        if saved:
            return saved, "generated"
    except FileNotFoundError:
        pass
    except Exception as e:
        log(f"could not read {TOKEN_FILE}: {e}", "warning")
    token = secrets.token_hex(32)
    try:
        with open(TOKEN_FILE, "w") as f:
            f.write(token)
        os.chmod(TOKEN_FILE, 0o600)
    except Exception as e:
        log(f"could not store the generated token in {TOKEN_FILE}: {e} -- a different token "
            f"will be generated on the next start, which breaks configured clients. Set the "
            f"`token` option to a fixed value instead.", "warning")
    return token, "generated"


def main():
    global TZ, TZ_LABEL, HOST, TOKEN, TOKEN_SOURCE
    if not SUPERVISOR:
        log("No SUPERVISOR_TOKEN in the environment -- is this really running as an add-on?", "error")
        sys.exit(1)
    TOKEN, TOKEN_SOURCE = resolve_token()
    if TOKEN_SOURCE == "generated":
        log("-" * 78)
        log("No token was configured, so one was generated for you:")
        log(f"    {TOKEN}")
        log("Clients send it as the header:  Authorization: Bearer <token>")
        log("The add-on's own page (OPEN WEB UI) shows it with a copy button and a")
        log("ready-made client configuration. Set the `token` option to use your own.")
        log("-" * 78)
    ping = core("GET", "/")
    log(f"connection to Home Assistant: HTTP {ping.get('status')} {ping.get('body')}")
    TZ, TZ_LABEL, tz_final = resolve_timezone()
    log(f"time zone: {TZ_LABEL}", "info" if tz_final else "warning")
    if not tz_final:
        threading.Thread(target=_keep_resolving_timezone, daemon=True).start()
    HOST = guess_host()
    log(f"clients should connect to http://{HOST}:{PORT}/mcp")
    if READONLY_TOKEN:
        if READONLY_TOKEN == TOKEN:
            log("readonly_token is the same as token, so it grants full access -- choose a different one",
                "warning")
        else:
            log("a read-only token is configured: clients using it can look but not change anything")
    mounted = os.path.isdir(CONFIG_DIR)
    log(f"file access to the configuration directory: {file_mode()}"
        + ("" if mounted else f" (but {CONFIG_DIR} is not mounted)"))
    log(f"{len(TOOLS)} tools available on port {PORT} (/mcp, /sse, /health)")
    srv = Server(("0.0.0.0", PORT), Handler)
    # Ingress is not essential to what the add-on does, so it must never be the reason
    # the add-on fails to start: a Supervisor that does not offer ingress, or a port
    # already taken, costs the page and nothing else.
    ingress = None
    try:
        ingress = Server(("0.0.0.0", INGRESS_PORT), IngressHandler)
        threading.Thread(target=ingress.serve_forever, daemon=True).start()
        log(f"add-on page on ingress port {INGRESS_PORT}")
    except Exception as e:
        log(f"the add-on page could not be started: {type(e).__name__}: {e}", "warning")

    def stop(signum, _frame):
        # Without this the Supervisor waits ten seconds and then kills the container,
        # and open SSE sessions never get a clean shutdown.
        log(f"signal {signum} received, shutting down")
        if ingress:
            threading.Thread(target=ingress.shutdown, daemon=True).start()
        threading.Thread(target=srv.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    srv.serve_forever()
    srv.server_close()
    log("stopped")


if __name__ == "__main__":
    main()
