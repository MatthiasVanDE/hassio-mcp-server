#!/usr/bin/env python3
"""Tests for the tools added in 2.3.0, and for prompts, resources and completion.

Home Assistant is replaced by a fake that records every websocket command and REST
call, so each check can look at what would have been sent as well as at the answer.

Run with: python tests/test_features.py
"""
import importlib.util
import json
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
SERVER = os.path.join(HERE, os.pardir, "ha_mcp_server", "server.py")

failures = []


def check(name, got, want):
    if got == want:
        print(f"  ok    {name}")
    else:
        print(f"  FAIL  {name}: got {got!r}, want {want!r}")
        failures.append(name)


class FakeHA:
    """Canned websocket and REST answers, and a record of what was asked."""

    def __init__(self, ws=None, rest=None):
        self.ws_answers = ws or {}
        self.rest_answers = rest or {}
        self.sent = []

    def ws(self, cmd, params=None, timeout=None):
        self.sent.append(("ws", cmd, params or {}))
        answer = self.ws_answers.get(cmd)
        return answer(params or {}) if callable(answer) else answer

    def core(self, method, path, body=None, params=None):
        self.sent.append(("rest", method, path, body))
        answer = self.rest_answers.get((method, path.split("?")[0]))
        if callable(answer):
            return answer(path, body)
        return answer if answer is not None else {"status": 200, "body": {}}

    def sup(self, method, path, body=None):
        self.sent.append(("sup", method, path, body))
        answer = self.rest_answers.get(("SUP", method, path))
        return answer if answer is not None else {"status": 200, "body": {"result": "ok", "data": {}}}

    def asked(self, kind, name):
        return [s for s in self.sent if s[0] == kind and (s[1] if kind == "ws" else s[2].split("?")[0]) == name]


def load(tmp, ha):
    spec = importlib.util.spec_from_file_location("srv", SERVER)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    m.TOKEN = "full-access-token"
    m.SHARE = os.path.join(tmp, "share")
    m.BACKUP_DIR = os.path.join(m.SHARE, "backups")
    m.CONFIG_DIR = os.path.join(tmp, "config")
    os.makedirs(m.CONFIG_DIR, exist_ok=True)
    m.ws_cmd = ha.ws
    m.core = ha.core
    m.sup = ha.sup
    ha.rest_answers.setdefault(("GET", "/config"), {"status": 200, "body": {"language": "nl"}})
    return m


def call(m, name, args, readonly=False):
    resp = m.handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                         "params": {"name": name, "arguments": args}}, readonly)
    result = resp["result"]
    text = result["content"][0].get("text", "")
    try:
        return json.loads(text), result
    except ValueError:
        return text, result


def rpc(m, method, params=None, readonly=False):
    return m.handle_rpc({"jsonrpc": "2.0", "id": 9, "method": method, "params": params or {}}, readonly)


SERVICES = {
    "light": {
        "turn_on": {"name": "Turn on", "description": "Turns on one or more lights.", "target": {"entity": [{}]},
                    "fields": {"brightness_pct": {"selector": {"number": {"min": 0, "max": 100}}, "example": 40},
                               "advanced_fields": {"collapsed": True, "fields": {
                                   "flash": {"selector": {"select": {"options": ["short", "long"]}}}}}}},
        "turn_off": {"name": "Turn off", "description": "Turns off lights.", "target": {}, "fields": {}},
    },
    "calendar": {
        "get_events": {"name": "Get events", "description": "Events in a period.", "response": {"optional": False},
                       "fields": {"duration": {"required": True, "selector": {"duration": {}}}}},
    },
    "huge": {
        "pick": {"name": "Pick", "description": "Big selector.",
                 "fields": {"choice": {"selector": {"select": {"options": [f"option {i}" for i in range(900)]}}}}},
    },
}
EN = {"component.light.services.turn_on.name": "Turn on",
      "component.light.services.turn_on.description": "Turns on one or more lights."}
NL = {"component.light.services.turn_on.name": "Inschakelen",
      "component.light.services.turn_on.description": "Zet een of meer lampen aan.",
      "component.light.services.turn_on.fields.brightness_pct.name": "Helderheid"}


def actions(tmp):
    print("ha_actions and ha_service")
    ha = FakeHA(ws={"get_services": SERVICES,
                    "frontend/get_translations": lambda p: {"resources": NL if p["language"] == "nl" else EN}})
    m = load(tmp, ha)
    out, _ = call(m, "ha_actions", {})
    check("without a query: the domains and their actions", out["domains"]["light"], ["turn_off", "turn_on"])
    out, _ = call(m, "ha_actions", {"query": "lampen aan"})
    check("found in Home Assistant's own language", [x["action"] for x in out["actions"]], ["light.turn_on"])
    found = out["actions"][0]
    check("the name is translated", found["name"], "Inschakelen")
    check("fields carry their translated name and selector",
          (found["fields"]["brightness_pct"]["name"], "number" in found["fields"]["brightness_pct"]["selector"]),
          ("Helderheid", True))
    check("a field in a collapsed section is brought up, with its section",
          found["fields"]["flash"]["section"], "advanced_fields")
    check("what it can target is shown", found["target"], {"entity": [{}]})
    out, _ = call(m, "ha_actions", {"query": "one or more lights"})
    check("and in English, in a Dutch installation", [x["action"] for x in out["actions"]], ["light.turn_on"])
    out, _ = call(m, "ha_actions", {"query": "lampen uit"})
    check("no action has every word: the ones with the most, with a note",
          ([x["action"] for x in out["actions"]], "1 of 2" in out["note"]), (["light.turn_on"], True))
    out, _ = call(m, "ha_actions", {"query": "light.turn_off"})
    check("an exact action name ranks first", out["actions"][0]["action"], "light.turn_off")
    check("an empty target is any target", out["actions"][0]["target"], {})
    out, _ = call(m, "ha_actions", {"domain": "calendar"})
    check("a response-only action says so", out["actions"][0]["response"], "required")
    check("and a required field is marked", out["actions"][0]["fields"]["duration"]["required"], True)
    out, _ = call(m, "ha_actions", {"domain": "huge"})
    check("a huge selector is left out, with a note",
          ("selector" in out["actions"][0]["fields"]["choice"], "note" in out["actions"][0]), (False, True))
    out, _ = call(m, "ha_actions", {"domain": "light", "limit": 1})
    check("a limit says there is more", "more" in out, True)

    ha.rest_answers[("POST", "/services/calendar/get_events")] = lambda path, body: (
        {"status": 200, "body": {"calendar.x": {"events": []}}} if "return_response" in path else
        {"status": 400, "body": "Service call requires responses but caller did not ask for responses"})
    out, _ = call(m, "ha_service", {"domain": "calendar", "service": "get_events", "entity_id": "calendar.x",
                                    "data_json": '{"duration": {"hours": 24}}'})
    check("an action that needs a response gets one without asking", out["body"], {"calendar.x": {"events": []}})
    sent = ha.asked("rest", "/services/calendar/get_events")
    check("first plain, then with return_response", len(sent), 2)
    call(m, "ha_service", {"domain": "light", "service": "turn_on", "floor_id": "eerste_verdiep",
                           "label_id": "spots, buiten", "data_json": {"brightness_pct": 40}})
    body = ha.asked("rest", "/services/light/turn_on")[-1][3]
    check("floors and labels are targets, as lists; data as an object is accepted",
          body, {"brightness_pct": 40, "floor_id": ["eerste_verdiep"], "label_id": ["spots", "buiten"]})


def registry(tmp):
    print("ha_registry")
    entity = {"entity_id": "light.keuken", "unique_id": "abc", "platform": "dobiss", "name": None}
    ha = FakeHA(ws={
        "config/entity_registry/get": lambda p: entity if p["entity_id"] == "light.keuken" else
        {"error": {"code": "not_found"}},
        "config/entity_registry/update": lambda p: {"entity_entry": dict(entity, **p)},
        "config/area_registry/list": [{"area_id": "keuken", "name": "Keuken"}],
        "config/area_registry/update": lambda p: p,
        "config/label_registry/create": lambda p: dict(p, label_id="vakantie"),
        "config/device_registry/list": [{"id": "dev1", "config_entry_id": "e1"},
                                        {"id": "dev2", "config_entry_id": "e2"}],
        "config/device_registry/remove": lambda p: (
            {"error": {"code": "home_assistant_error", "message": "still in use"}}
            if p["device_id"] == "dev2" else None),
        "search/related": {"automation": ["automation.koken"], "area": ["keuken"]},
    })
    m = load(tmp, ha)
    out, _ = call(m, "ha_registry", {"action": "create", "what": "labels", "changes_json": "{}"})
    check("create needs a name", "name" in out["error"], True)
    out, _ = call(m, "ha_registry", {"action": "create", "what": "labels",
                                     "changes_json": '{"name": "Vakantie", "color": "red"}'})
    check("a label is created", out["label_id"], "vakantie")
    out, _ = call(m, "ha_registry", {"action": "create", "what": "entities", "changes_json": '{"name": "x"}'})
    check("entities are not created by hand", "integration" in out["error"], True)
    out, _ = call(m, "ha_registry", {"action": "list", "what": "categories"})
    check("categories need a scope", "scope" in out["error"], True)

    out, _ = call(m, "ha_registry", {"action": "update", "id": "light.keuken",
                                     "changes_json": '{"new_entity_id": "light.keuken_spots"}'})
    check("a rename is backed up first", os.path.isfile(out["backup"]), True)
    check("and says what still names the old id", out["still_refer_to_old_id"], {"automation": ["automation.koken"]})
    check("with a note on templates and dashboards", "ha_search" in out["note"], True)
    out, _ = call(m, "ha_registry", {"action": "update", "what": "areas", "id": "Keuken",
                                     "changes_json": '{"icon": "mdi:pot"}'})
    check("an area is found by its name too", ha.asked("ws", "config/area_registry/update")[-1][2],
          {"icon": "mdi:pot", "area_id": "keuken"})
    out, _ = call(m, "ha_registry", {"action": "update", "id": "light.nergens", "changes_json": '{"name": "x"}'})
    check("an unknown entity is not updated", bool(out.get("error")) and not ha.asked("ws", "x"), True)
    out, _ = call(m, "ha_registry", {"action": "delete", "what": "devices", "id": "dev1"})
    check("a device is removed with the command that replaced remove_config_entry",
          (out["removed"], ha.asked("ws", "config/device_registry/remove")[-1][2]), ("dev1", {"device_id": "dev1"}))
    out, _ = call(m, "ha_registry", {"action": "delete", "what": "devices", "id": "dev2"})
    check("an integration that holds on to its device is reported", ("still in use" in str(out), "note" in out),
          (True, True))


def integrations_and_flows(tmp):
    print("ha_integration and ha_flow")
    entries = [{"entry_id": "e1", "domain": "esphome", "title": "Ecodan", "state": "loaded", "source": "zeroconf",
                "disabled_by": None, "supports_options": True},
               {"entry_id": "e2", "domain": "tuya", "title": "Tuya", "state": "setup_retry", "reason": "timeout"}]
    tr = {"component.template.config.step.sensor.title": "Template-sensor",
          "component.template.config.step.sensor.data.state": "Toestandssjabloon",
          "component.template.config.step.user.menu_options.sensor": "Sensor",
          "component.esphome.options.step.init.data.allow_service_calls": "Acties toestaan",
          "component.mqtt.config_subentries.device.step.user.title": "Apparaat toevoegen",
          "component.mqtt.config.step.user.title": "Niet deze"}
    ha = FakeHA(ws={
        "config_entries/get": entries,
        "config_entries/get_single": lambda p: {"config_entry": {
            "e1": entries[0], "e9": {"entry_id": "e9", "domain": "mqtt"}}.get(p["entry_id"], {})},
        "config_entries/update": lambda p: p,
        "logger/integration_log_level": lambda p: None,
        "frontend/get_translations": lambda p: {"resources": tr},
        "config/device_registry/list": [{"id": "d1", "name": "Atom", "config_entries": ["e1"]},
                                        {"id": "d2", "name": "Kind", "config_entry_id": "e1"}],
        "config/entity_registry/list": [{"entity_id": "sensor.cop", "config_entry_id": "e1"},
                                        {"entity_id": "sensor.x", "config_entry_id": "e1", "disabled_by": "user"}],
    }, rest={
        ("POST", "/config/config_entries/flow"): lambda path, body: {"status": 200, "body": {
            "flow_id": "f1", "type": "menu", "step_id": "user", "handler": body["handler"],
            "menu_options": ["sensor", "binary_sensor"]}},
        ("POST", "/config/config_entries/flow/f1"): lambda path, body: {"status": 200, "body": {
            "flow_id": "f1", "type": "form", "step_id": "sensor", "handler": "template",
            "data_schema": [{"name": "state", "required": True}]}},
        ("POST", "/config/config_entries/options/flow"): lambda path, body: {"status": 200, "body": {
            "flow_id": "o1", "type": "form", "step_id": "init", "handler": "e1", "data_schema": []}},
        ("POST", "/config/config_entries/subentries/flow"): lambda path, body: {"status": 200, "body": {
            "flow_id": "s1", "type": "form", "step_id": "user", "handler": ["e9", "device"], "data_schema": []}},
    })
    m = load(tmp, ha)
    out, _ = call(m, "ha_integration", {})
    check("entries with their state, and which do not work", (out["count"], out["not_working"]), (2, ["e2"]))
    check("empty and false fields are left out", "disabled_by" in out["entries"][0], False)
    out, _ = call(m, "ha_integration", {"action": "get", "entry_id": "e1"})
    check("one entry with its devices and entities",
          ([d["id"] for d in out["devices"]], out["entities"]["count"], out["entities"]["disabled"]),
          (["d1", "d2"], 2, 1))
    out, _ = call(m, "ha_integration", {"action": "settings", "entry_id": "e1",
                                        "changes_json": '{"title": "Warmtepomp", "host": "1.2.3.4"}'})
    check("settings only passes what the entry itself holds", out, {"entry_id": "e1", "title": "Warmtepomp"})
    call(m, "ha_integration", {"action": "log_level", "entry_id": "e1"})
    check("the log level is set on the entry's integration",
          ha.asked("ws", "logger/integration_log_level")[-1][2],
          {"integration": "esphome", "level": "DEBUG", "persistence": "once"})
    ha.ws_answers["integration/descriptions"] = {
        "core": {"integration": {"rss_feed_template": {"name": "RSS feed template"}},
                 "helper": {"template": {"name": "Template", "config_flow": True}}},
        "custom": {"integration": {"dobiss_nxt": {"name": "Dobiss NXT"}}}}
    ha.rest_answers[("GET", "/config/config_entries/flow_handlers")] = {"status": 200, "body": ["template"]}
    out, _ = call(m, "ha_integration", {"action": "available", "query": "template"})
    check("helpers can be found among what can be added, the exact domain first",
          [(x["domain"], x.get("helper")) for x in out["integrations"]],
          [("template", True), ("rss_feed_template", None)])
    out, _ = call(m, "ha_integration", {"action": "reload"})
    check("an entry action needs entry_id", "entry_id" in out["error"], True)

    out, _ = call(m, "ha_flow", {"handler": "template"})
    check("a flow starts with the UI's own body",
          ha.asked("rest", "/config/config_entries/flow")[-1][3], {"handler": "template",
                                                                   "show_advanced_options": True})
    check("a menu says how to choose", "next_step_id" in out["next"], True)
    check("and what its options are called", out["labels"]["menu_options.sensor"], "Sensor")
    out, _ = call(m, "ha_flow", {"action": "step", "flow_id": "f1", "input_json": '{"next_step_id": "sensor"}'})
    check("a form step comes with the meaning of its fields",
          (out["labels"]["title"], out["labels"]["data.state"]), ("Template-sensor", "Toestandssjabloon"))
    out, _ = call(m, "ha_flow", {"action": "step", "flow_id": "f1", "input_json": "[1]"})
    check("input must be an object", "object" in out["error"], True)
    out, _ = call(m, "ha_flow", {"kind": "options", "entry_id": "e1"})
    check("an options flow is labelled by the entry's integration",
          out["labels"].get("data.allow_service_calls"), "Acties toestaan")
    out, _ = call(m, "ha_flow", {"kind": "subentry", "entry_id": "e9", "subentry_type": "device"})
    check("a subentry flow too, under its own type", out["labels"], {"title": "Apparaat toevoegen"})
    out, _ = call(m, "ha_flow", {"kind": "reconfigure", "handler": "esphome"})
    check("reconfigure needs the entry", "entry_id" in out["error"], True)


def repairs_updates(tmp):
    print("ha_repairs and ha_updates")
    issues = [{"domain": "tuya", "issue_id": "deprecated_x", "translation_key": "deprecated",
               "translation_placeholders": {"name": "Wifi-stekker"}, "severity": "warning", "is_fixable": True,
               "ignored": False},
              {"domain": "hassio", "issue_id": "old", "severity": "error", "ignored": True}]
    tr = {"component.tuya.issues.deprecated.title": "{name} is verouderd",
          "component.tuya.issues.deprecated.fix_flow.step.confirm.description": "Vervang {name}."}
    states = [{"entity_id": "update.home_assistant_core_update", "state": "on",
               "attributes": {"title": "Home Assistant Core", "installed_version": "2026.12.2",
                              "latest_version": "2026.12.3", "supported_features": 1 | 8 | 16}},
              {"entity_id": "update.esphome", "state": "off", "attributes": {"installed_version": "1"}},
              {"entity_id": "light.x", "state": "on", "attributes": {}}]
    ha = FakeHA(ws={"repairs/list_issues": {"issues": issues},
                    "frontend/get_translations": lambda p: {"resources": tr},
                    "repairs/ignore_issue": lambda p: None},
                rest={("GET", "/states"): {"status": 200, "body": states},
                      ("POST", "/repairs/issues/fix"): {"status": 200, "body": {
                          "flow_id": "r1", "type": "form", "step_id": "confirm", "handler": "tuya"}}})
    m = load(tmp, ha)
    out, _ = call(m, "ha_repairs", {})
    check("ignored issues are left out", out["count"], 1)
    check("the title is translated with its placeholders", out["issues"][0]["title"], "Wifi-stekker is verouderd")
    check("and so is the explanation", out["issues"][0]["description"], "Vervang Wifi-stekker.")
    out, _ = call(m, "ha_repairs", {"action": "ignore", "domain": "tuya", "issue_id": "deprecated_x"})
    check("an ignore without data still answers", out, {"done": True})
    out, _ = call(m, "ha_repairs", {"action": "fix", "domain": "tuya", "issue_id": "deprecated_x"})
    check("fix starts the repair flow", (out["flow_id"], "kind=repair" in out["next"]), ("r1", True))

    out, _ = call(m, "ha_updates", {})
    check("only pending updates", [u["entity_id"] for u in out["updates"]], ["update.home_assistant_core_update"])
    check("with what each can do", out["updates"][0]["can"], ["install", "backup", "release_notes"])
    out, _ = call(m, "ha_updates", {"all": True})
    check("all includes the ones that are current", out["count"], 2)
    out, _ = call(m, "ha_updates", {"action": "skip", "entity_id": "light.x"})
    check("only update entities", "update." in out["error"], True)


def backups_blueprints_energy(tmp):
    print("ha_backup, ha_blueprint, ha_energy")
    details = {"backup": {"backup_id": "b1", "agents": {"hassio.local": {"protected": True, "size": 1},
                                                        "cloud.cloud": {"protected": True, "size": 1}}}}
    ha = FakeHA(ws={
        "backup/info": {"backups": [{"backup_id": "b0", "date": "2026-12-10T03:00:00+00:00", "agents": {}},
                                    {"backup_id": "b1", "date": "2026-12-11T03:00:00+00:00", "name": "Auto",
                                     "agents": {"hassio.local": {"size": 912_000_000, "protected": True}},
                                     "with_automatic_settings": True}],
                        "state": "idle"},
        "backup/details": details,
        "backup/config/info": {"config": {"create_backup": {"agent_ids": ["hassio.local", "cloud.cloud"],
                                                            "password": "sleutel-1234"}}},
        "backup/restore": lambda p: None,
        "backup/generate": lambda p: {"backup_job_id": "j1"},
        "backup/generate_with_automatic_settings": lambda p: {"backup_job_id": "j0"},
        "blueprint/import": {"suggested_filename": "user/motion", "raw_data": "blueprint: {}", "exists": True,
                             "blueprint": {"metadata": {"domain": "automation", "name": "Motion"}}},
        "blueprint/save": lambda p: None,
        "energy/get_prefs": {"energy_sources": [{"type": "grid"}], "device_consumption": []},
        "energy/save_prefs": lambda p: p,
        "energy/validate": {"energy_sources": [], "device_consumption": []},
    })
    m = load(tmp, ha)
    out, _ = call(m, "ha_backup", {})
    check("newest first, with size per location", (out["backups"][0]["backup_id"],
          out["backups"][0]["locations"]["hassio.local"]["size_mb"]), ("b1", 912.0))
    out, _ = call(m, "ha_backup", {"action": "restore", "backup_id": "b1"})
    check("restore needs confirm", "confirm=true" in out["error"], True)
    check("and nothing was sent", ha.asked("ws", "backup/restore"), [])
    call(m, "ha_backup", {"action": "restore", "backup_id": "b1", "confirm": True})
    sent = ha.asked("ws", "backup/restore")[-1][2]
    check("restore takes this device's copy, with the automatic backups' key",
          (sent["agent_id"], sent["password"], sent["restore_homeassistant"]), ("hassio.local", "sleutel-1234", True))
    out, _ = call(m, "ha_backup", {"action": "create"})
    check("a plain create uses the automatic settings", (out["backup_job_id"], "note" in out), ("j0", True))
    call(m, "ha_backup", {"action": "create", "name": "Voor de update", "include_addons": "all"})
    sent = ha.asked("ws", "backup/generate")[-1][2]
    check("a chosen create goes where the automatic ones go, encrypted the same way",
          (sent["agent_ids"], sent["password"], sent["include_all_addons"]),
          (["hassio.local", "cloud.cloud"], "sleutel-1234", True))

    out, _ = call(m, "ha_blueprint", {"action": "import", "url": "https://example.org/x.yaml"})
    check("an import does not overwrite unless asked", ("overwrite" in out["error"], ha.asked("ws", "blueprint/save")),
          (True, []))
    out, _ = call(m, "ha_blueprint", {"action": "import", "url": "https://example.org/x.yaml", "overwrite": True})
    check("with overwrite it is saved under the suggested name", out["saved"], "blueprints/automation/user/motion.yaml")
    out, _ = call(m, "ha_blueprint", {"action": "get", "path": "../../secrets.yaml"})
    check("a blueprint path cannot lead to secrets.yaml", "outside blueprints" in str(out), True)
    out, _ = call(m, "ha_blueprint", {"action": "get", "path": "../../.storage/core.config_entries"},
                  readonly=True)
    check("nor to .storage", ("outside blueprints" in str(out), "content" in out), (True, False))
    out, _ = call(m, "ha_blueprint", {"action": "delete", "path": "../../automations.yaml"})
    check("nor be deleted out there", ("outside blueprints" in str(out), ha.asked("ws", "blueprint/delete")),
          (True, []))
    out, _ = call(m, "ha_blueprint", {"action": "import", "url": "https://example.org/x.yaml", "overwrite": True,
                                      "path": "../x"})
    check("nor imported out there", "outside blueprints" in str(out), True)
    os.makedirs(os.path.join(m.CONFIG_DIR, "blueprints", "automation", "user"))
    open(os.path.join(m.CONFIG_DIR, "blueprints", "automation", "user", "motion.yaml"), "w").write("blueprint: {}\n")
    ha.ws_answers["search/related"] = {"automation": ["automation.gang"]}
    m.OPTIONS = {"file_access": "read_only"}
    out, _ = call(m, "ha_blueprint", {"action": "get", "path": "user/motion"})
    check("a blueprint is read with what uses it", (out["content"], out["used_by"]),
          ("blueprint: {}\n", {"automation": ["automation.gang"]}))
    check("by its file name, as Home Assistant knows it", ha.asked("ws", "search/related")[-1][2]["item_id"],
          "user/motion.yaml")

    out, _ = call(m, "ha_energy", {"action": "save", "prefs_json": '{"device_consumption": [{"stat_consumption": '
                                                                    '"sensor.x"}]}'})
    check("energy preferences are backed up before a save", os.path.isfile(out["backup"]), True)
    check("and the problems after it are shown", "problems" in out, True)
    ha.ws_answers["energy/get_prefs"] = {"error": "down"}
    out, _ = call(m, "ha_energy", {"action": "save", "prefs_json": '{"device_consumption": []}'})
    check("no save when there is nothing to back up", ("not saved" in out["error"],
          len(ha.asked("ws", "energy/save_prefs"))), (True, 1))


def system_assist_market(tmp):
    print("ha_system, ha_assist, ha_marketplace")
    ha = FakeHA(ws={
        "conversation/agent/homeassistant/debug": lambda p: {"results": [None]},
        "marketplace/repositories/list": [
            {"id": "1", "name": "Dobiss NXT", "full_name": "MatthiasVanDE/ha-dobiss-nxt", "category": "integration",
             "installed": True, "pending_upgrade": True, "stars": 3},
            {"id": "2", "name": "Mushroom", "full_name": "piitaya/lovelace-mushroom", "category": "plugin",
             "stars": 4000, "description": "Cards"},
            {"id": "3", "name": "Other", "full_name": "x/other", "category": "integration", "stars": 10}],
    })
    m = load(tmp, ha)
    m.ws_stream = lambda cmd, params=None, done=None, timeout=20: {"result": None, "timed_out": False, "events": [
        {"type": "initial", "data": {"homeassistant": {"info": {"version": "2026.12.2"}},
                                     "cloud": {"info": {"logged_in": True, "can_reach_cloud": {"type": "pending"}}}}},
        {"type": "update", "domain": "cloud", "key": "can_reach_cloud", "success": True, "data": "ok"},
        {"type": "finish"}]}
    out, _ = call(m, "ha_system", {})
    check("health gathers the slow checks as they finish", out["cloud"], {"logged_in": True, "can_reach_cloud": "ok"})
    m.restart_blocked = lambda: {"error": "configuration invalid"}
    out, _ = call(m, "ha_system", {"action": "restart"})
    restarts = ha.asked("rest", "/services/homeassistant/restart")
    check("a restart checks the configuration first", (out["error"], restarts), ("configuration invalid", []))
    out, _ = call(m, "ha_system", {"action": "database"})
    check("no analysis yet: says how to get one", "refresh=true" in out["note"], True)
    ha.ws_answers["recorder/database_usage"] = lambda p: {
        "total_bytes": 812_000_000, "free_bytes": 2_000_000, "wal_bytes": 4_000_000,
        "tables": [{"table": "states", "bytes": 500_000_000}, {"table": "statistics", "bytes": 200_000_000}],
        "entities": [{"entity_id": "sensor.klein", "states": 10, "states_bytes": 1000, "attributes_bytes": 0},
                     {"entity_id": "sensor.p1_power", "states": 900000, "states_bytes": 90_000_000,
                      "attributes_bytes": 10_000_000}],
        "statistics": []} if p.get("refresh") else None
    out, _ = call(m, "ha_system", {"action": "database", "refresh": True})
    check("the analysis: the biggest entity first, in MB",
          (out["usage"]["total_mb"], out["usage"]["entities_by_size"][0]), (812.0, {
              "entity_id": "sensor.p1_power", "states": 900000, "mb": 100.0}))
    call(m, "ha_system", {"action": "reload", "target": "automation"})
    check("reload one domain", bool(ha.asked("rest", "/services/automation/reload")), True)

    out, _ = call(m, "ha_assist", {"text": "doe de keuken aan"})
    check("a sentence Assist does not understand gets advice", "ha_expose" in out["note"], True)
    check("in Home Assistant's language", ha.asked("ws", "conversation/agent/homeassistant/debug")[-1][2]["language"],
          "nl")

    out, _ = call(m, "ha_marketplace", {})
    check("installed first, then by stars", [r["id"] for r in out["repositories"]], ["1", "2", "3"])
    out, _ = call(m, "ha_marketplace", {"updates": True})
    check("only those with an update", [r["id"] for r in out["repositories"]], ["1"])
    out, _ = call(m, "ha_marketplace", {"query": "cards"})
    check("search reads the description too", [r["id"] for r in out["repositories"]], ["2"])


def calendar_todo_template(tmp):
    print("ha_calendar, ha_todo, ha_template, ha_statistics")
    ha = FakeHA(ws={"calendar/event/create": lambda p: None, "todo/item/list": {"items": [
        {"uid": "1", "summary": "melk, eieren", "status": "needs_action"},
        {"uid": "2", "summary": "brood", "status": "completed"}]},
        "validate_config": lambda p: {k: {"valid": True} for k in p},
        "recorder/list_statistic_ids": [{"statistic_id": "sensor.p1_energy", "name": "P1", "source": "recorder",
                                         "mean_type": 0, "has_sum": True, "unit_class": None}]},
        rest={("GET", "/states"): {"status": 200, "body": [
            {"entity_id": "todo.boodschappen", "state": "1", "attributes": {"friendly_name": "Boodschappen"}}]}})
    m = load(tmp, ha)
    ha.rest_answers[("GET", "/calendars")] = {"status": 404, "body": "404: Not Found"}
    out, _ = call(m, "ha_calendar", {"action": "list"})
    check("no calendar integration: no calendars, not a 404", out["calendars"], [])
    out, _ = call(m, "ha_calendar", {"action": "create", "entity_id": "calendar.gezin", "summary": "Zwembad"})
    check("an event needs a start and an end", "start" in out["error"], True)
    call(m, "ha_calendar", {"action": "create", "entity_id": "calendar.gezin", "summary": "Zwembad",
                            "start": "2026-12-13T10:00:00+01:00", "end": "2026-12-13T11:00:00+01:00"})
    check("start and end become dtstart and dtend", ha.asked("ws", "calendar/event/create")[-1][2]["event"],
          {"summary": "Zwembad", "dtstart": "2026-12-13T10:00:00+01:00", "dtend": "2026-12-13T11:00:00+01:00"})

    out, _ = call(m, "ha_todo", {})
    check("without arguments: the lists", out, [{"entity_id": "todo.boodschappen", "name": "Boodschappen",
                                                 "open_items": "1"}])
    out, _ = call(m, "ha_todo", {"entity_id": "todo.boodschappen", "status": "needs_action"})
    check("with a list: its items, filtered", [i["uid"] for i in out["items"]], ["1"])
    call(m, "ha_todo", {"action": "remove", "entity_id": "todo.boodschappen", "item": "melk, eieren"})
    check("an item with a comma is one item", ha.asked("rest", "/services/todo/remove_item")[-1][3]["item"],
          ["melk, eieren"])

    out, _ = call(m, "ha_template", {"validate_json": '{"trigger": [{"platform": "sun"}], "action": []}'})
    check("validation takes the singular keys of older configurations", sorted(out), ["actions", "triggers"])
    out, _ = call(m, "ha_template", {})
    check("one of the three is needed", "required" in out["error"], True)

    out, _ = call(m, "ha_statistics", {"find": "p1"})
    check("find keeps a zero", out["statistics"][0].get("mean_type"), 0)


def addons_dashboards(tmp):
    print("ha_addon_action and ha_dashboard")
    ha = FakeHA(rest={("SUP", "GET", "/addons/core_mosquitto/info"): {"status": 200, "body": {"data": {
        "slug": "core_mosquitto", "options": {"logins": [{"username": "ha", "password": "geheim"}],
                                              "customize": {"active": False}}}}}},
                ws={"lovelace/dashboards/list": [{"id": "d1", "url_path": "dashboard-klimaat"}],
                    "lovelace/config": {"views": [{"title": "Klimaat"}]},
                    "lovelace/dashboards/delete": lambda p: None})
    m = load(tmp, ha)
    out, _ = call(m, "ha_addon_action", {"slug": "core_mosquitto", "action": "set_options",
                                         "options_json": '{"customize": {"active": true}}'})
    sent = ha.asked("sup", "/addons/core_mosquitto/options")[-1][3]["options"]
    check("set_options keeps the options it was not given", sent["logins"][0]["password"], "geheim")
    check("and changes the one it was", sent["customize"], {"active": True})
    check("after a backup", os.path.isfile(out["backup"]), True)
    out, _ = call(m, "ha_addon_action", {"slug": "self", "action": "stop"})
    check("this add-on does not stop itself", "connection you are using" in out["error"], True)

    out, _ = call(m, "ha_dashboard", {"action": "create", "url_path": "energie", "title": "Energie"})
    check("a dashboard url needs a hyphen", "hyphen" in out["error"], True)
    out, _ = call(m, "ha_dashboard", {"action": "delete", "url_path": "dashboard-klimaat"})
    check("a deleted dashboard is backed up with its views",
          json.load(open(out["backup"]))["config"]["views"][0]["title"], "Klimaat")
    out, _ = call(m, "ha_dashboard", {"action": "delete"})
    check("the default dashboard cannot be deleted", "default" in out["error"], True)


def review_findings(tmp):
    print("what the review of 2.3.0 found")
    ha = FakeHA(ws={
        "tag/list": [], "tag/create": lambda p: dict(p, id=p.get("tag_id")),
        "backup/config/info": {"config": {"create_backup": {"agent_ids": ["hassio.local"]}}},
        "backup/generate": lambda p: {"backup_job_id": "j"},
        "marketplace/repositories/list": [{"id": "77", "full_name": "MatthiasVanDE/ha-dobiss-nxt"}],
        "marketplace/repository/install": lambda p: {"error": {"code": "warning_not_accepted",
                                                               "message": "warning_not_accepted"}},
        "marketplace/warning/accept": lambda p: None,
        "calendar/event/update": lambda p: None,
        "test_condition": lambda p: {"result": True},
        "validate_config": lambda p: {k: {"valid": True} for k in p},
    })
    m = load(tmp, ha)
    m.LEVEL = 0
    logged = []
    m.log = lambda msg, level="info": logged.append(msg)
    call(m, "ha_flow", {"action": "step", "flow_id": "f", "input_json": '{"username": "u", "password": "hunter2"}'})
    call(m, "ha_backup", {"action": "restore", "backup_id": "b", "password": "hunter3"})
    check("no password or flow answer reaches the debug log", any("hunter" in x for x in logged), False)

    out, _ = call(m, "ha_config_save", {"kind": "tag", "object_id": "04A1B2C3", "config_json": '{"name": "Voordeur"}'})
    check("a new tag gets the id written on it", ha.asked("ws", "tag/create")[-1][2],
          {"name": "Voordeur", "tag_id": "04A1B2C3"})
    call(m, "ha_backup", {"action": "create", "include_folders": "share"})
    check("folders alone make a chosen backup", ha.asked("ws", "backup/generate")[-1][2]["include_folders"],
          ["share"])

    out, _ = call(m, "ha_marketplace", {"action": "install", "repository": "MatthiasVanDE/ha-dobiss-nxt"})
    check("owner/name is looked up", ha.asked("ws", "marketplace/repository/install")[-1][2]["repository"], "77")
    check("an unaccepted warning says to ask the user", ("accept_warning=true" in out["error"],
          ha.asked("ws", "marketplace/warning/accept")), (True, []))
    call(m, "ha_marketplace", {"action": "install", "repository": "77", "accept_warning": True})
    check("and accepts it only when told", len(ha.asked("ws", "marketplace/warning/accept")), 1)

    out, _ = call(m, "ha_calendar", {"action": "update", "entity_id": "calendar.x", "uid": "1", "summary": "Nieuw"})
    check("an update says it replaces the whole event", ("replaces" in out["error"],
          ha.asked("ws", "calendar/event/update")), (True, []))

    out, _ = call(m, "ha_system", {"action": "reload", "target": "homeassistant/restart?"})
    check("a reload target cannot become another action", ("target" in out["error"], [s for s in ha.sent if
          s[0] == "rest" and "restart" in s[2]]), (True, []))
    out, _ = call(m, "ha_addon_action", {"slug": "self/options/config?", "action": "info"}, readonly=True)
    check("a slug cannot reach another endpoint", ("not an add-on slug" in out["error"], ha.asked("sup", "x")),
          (True, []))
    ha.rest_answers[("SUP", "GET", "/addons/self/info")] = {"status": 200, "body": {"data": {"slug": "f728_mcp"}}}
    call(m, "ha_addon_action", {"slug": "f728_mcp", "action": "stop"})
    check("this add-on by its real slug does not stop itself either",
          [s for s in ha.sent if s[0] == "sup" and s[1] == "POST"], [])
    call(m, "ha_flow", {"action": "abort", "flow_id": "../../states"})
    check("a flow id stays one path segment", ha.sent[-1][2], "/config/config_entries/flow/..%2F..%2Fstates")

    call(m, "ha_template", {"condition_json": '[{"condition": "sun", "after": "sunset"}]'})
    check("a list of conditions is tested as an and", ha.asked("ws", "test_condition")[-1][2]["condition"]["condition"],
          "and")
    out, _ = call(m, "ha_template", {"validate_json": '{"alias": "x", "mode": "single", "trigger": [], "actions": []}'})
    check("a whole automation can be validated", sorted(out), ["actions", "triggers"])

    os.makedirs(os.path.join(m.CONFIG_DIR, "Packages"))
    open(os.path.join(m.CONFIG_DIR, "Packages", "Zwembad.yaml"), "w").write("x: 1\n")
    m.OPTIONS = {"file_access": "read_only"}
    got = rpc(m, "completion/complete", {"ref": {"type": "ref/resource", "uri": "ha://file/{path}"},
                                         "argument": {"name": "path", "value": "Packages/zw"}})
    check("a directory with capitals completes", got["result"]["completion"]["values"], ["Packages/Zwembad.yaml"])
    tools = {t["name"]: t for t in rpc(m, "tools/list")["result"]["tools"]}
    check("restart, install, process and save are marked destructive",
          [n for n in ("ha_system", "ha_updates", "ha_assist", "ha_energy")
           if not tools[n]["annotations"]["destructiveHint"]], [])


def readonly(tmp):
    print("read-only token and the new tools")
    ha = FakeHA()
    m = load(tmp, ha)
    allowed = [("ha_flow", {"action": "list"}),
               ("ha_registry", {}), ("ha_registry", {"action": "get", "id": "light.x"}),
               ("ha_integration", {"action": "available"}), ("ha_backup", {}), ("ha_todo", {}),
               ("ha_todo", {"entity_id": "todo.x"}), ("ha_expose", {}), ("ha_system", {"action": "labs"}),
               ("ha_assist", {"text": "x"}), ("ha_marketplace", {"action": "info", "repository": "1"}),
               ("ha_calendar", {}), ("ha_energy", {}), ("ha_updates", {"action": "release_notes",
                                                                       "entity_id": "update.x"})]
    refused = [("ha_flow", {"handler": "template"}), ("ha_flow", {"action": "get", "flow_id": "f"}),
               ("ha_registry", {"action": "update", "id": "x"}),
               ("ha_integration", {"action": "delete", "entry_id": "e"}), ("ha_backup", {"action": "create"}),
               ("ha_todo", {"action": "add", "entity_id": "todo.x", "item": "x"}),
               ("ha_expose", {"entity_ids": "light.x"}), ("ha_system", {"action": "restart"}),
               ("ha_assist", {"action": "process", "text": "x"}), ("ha_marketplace", {"action": "install",
                                                                                     "repository": "1"}),
               ("ha_calendar", {"action": "delete", "entity_id": "calendar.x", "uid": "1"}),
               ("ha_energy", {"action": "save"}), ("ha_updates", {"action": "install", "entity_id": "update.x"}),
               ("ha_fire_event", {"event_type": "x"}), ("ha_repairs", {"action": "ignore"}),
               ("ha_blueprint", {"action": "import"}), ("ha_addon_action", {"slug": "x", "action": "install"})]
    check("read actions are allowed",
          [n for n, a in allowed if m.readonly_refusal(n, a)], [])
    check("everything else is refused", [n for n, a in refused if not m.readonly_refusal(n, a)], [])
    names = [t["name"] for t in rpc(m, "tools/list", readonly=True)["result"]["tools"]]
    check("the read-only tool list holds the tools with read actions",
          all(n in names for n in ("ha_actions", "ha_registry", "ha_flow", "ha_backup", "ha_todo")), True)
    check("and not the ones without", any(n in names for n in ("ha_fire_event", "ha_download", "ha_upload")), False)
    ha.ws_answers["backup/config/info"] = {"config": {"create_backup": {"password": "sleutel"}}}
    out, _ = call(m, "ha_backup", {"action": "config"}, readonly=True)
    check("the backup key is not shown to a read-only client",
          out["config"]["config"]["create_backup"]["password"], m.REDACTED)


def protocol(tmp):
    print("protocol: titles, prompts, resources, completion")
    states = [{"entity_id": "automation.boost_zwembad", "state": "on", "attributes": {"id": "1700000000001"}},
              {"entity_id": "sensor.zwembad_temperatuur", "state": "24.5", "attributes": {}},
              {"entity_id": "script.rolluiken_dicht", "state": "off", "attributes": {}}]
    ha = FakeHA(ws={"lovelace/dashboards/list": [{"url_path": "dashboard-klimaat"}],
                    "config/entity_registry/get": {"entity_id": "sensor.zwembad_temperatuur", "platform": "neopool"}},
                rest={("GET", "/states"): {"status": 200, "body": states},
                      ("GET", "/states/sensor.zwembad_temperatuur"): {"status": 200, "body": states[1]}})
    m = load(tmp, ha)
    init = rpc(m, "initialize", {"protocolVersion": "2025-11-25"})["result"]
    check("prompts, resources and completion are announced",
          sorted(init["capabilities"]), ["completions", "prompts", "resources", "tools"])
    check("the server has a title and an icon", (init["serverInfo"]["title"], bool(init["serverInfo"]["icons"])),
          ("Home Assistant", True))
    tools = rpc(m, "tools/list")["result"]["tools"]
    check("every tool has a title", [t["name"] for t in tools if not t.get("title")], [])
    check("no internal keys reach a client", [t["name"] for t in tools if any(k.startswith("_") for k in t)], [])
    check("every tool says whether it is idempotent and reaches outside",
          all({"idempotentHint", "openWorldHint"} <= set(t["annotations"]) for t in tools), True)
    check("the marketplace reaches outside", next(t for t in tools if t["name"] == "ha_marketplace")
          ["annotations"]["openWorldHint"], True)
    check("there are 40 tools", len(tools), 40)

    prompts = rpc(m, "prompts/list")["result"]["prompts"]
    check("prompts are listed", "diagnose" in [p["name"] for p in prompts], True)
    got = rpc(m, "prompts/get", {"name": "debug_automation", "arguments": {"automation": "automation.boost_zwembad"}})
    check("a prompt carries its argument", "automation.boost_zwembad" in
          got["result"]["messages"][0]["content"]["text"], True)
    check("a missing argument is an invalid-params error",
          rpc(m, "prompts/get", {"name": "debug_automation"})["error"]["code"], -32602)
    check("arguments that are not an object are ignored, not a crash",
          rpc(m, "prompts/get", {"name": "diagnose", "arguments": ["x"]})["result"]["messages"][0]["role"], "user")
    check("an unknown prompt too", rpc(m, "prompts/get", {"name": "nope"})["error"]["code"], -32602)

    check("resources are listed", "ha://overview" in [r["uri"] for r in
                                                      rpc(m, "resources/list")["result"]["resources"]], True)
    check("and templates", "ha://entity/{entity_id}" in [r["uriTemplate"] for r in
                                                         rpc(m, "resources/templates/list")["result"]
                                                         ["resourceTemplates"]], True)
    read = rpc(m, "resources/read", {"uri": "ha://entity/sensor.zwembad_temperatuur"})["result"]["contents"][0]
    check("an entity resource has its state and registry entry",
          (json.loads(read["text"])["state"]["state"], json.loads(read["text"])["registry"]["platform"]),
          ("24.5", "neopool"))
    check("an unknown resource is -32002", rpc(m, "resources/read", {"uri": "ha://nope"})["error"]["code"], -32002)

    def complete(ref, name, value):
        return rpc(m, "completion/complete", {"ref": ref, "argument": {"name": name, "value": value}}
                   )["result"]["completion"]["values"]
    check("entity ids complete by prefix", complete({"type": "ref/resource", "uri": "ha://entity/{entity_id}"},
                                                    "entity_id", "sensor.zw"), ["sensor.zwembad_temperatuur"])
    check("automation ids by their configuration id",
          complete({"type": "ref/resource", "uri": "ha://automation/{id}"}, "id", "17"), ["1700000000001"])
    check("scripts by their object id", complete({"type": "ref/resource", "uri": "ha://script/{id}"}, "id", "rol"),
          ["rolluiken_dicht"])
    check("a prompt argument too", complete({"type": "ref/prompt", "name": "debug_automation"}, "automation",
                                            "boost"), ["automation.boost_zwembad"])
    check("dashboards", complete({"type": "ref/resource", "uri": "ha://dashboard/{url_path}"}, "url_path", "dash"),
          ["dashboard-klimaat"])
    open(os.path.join(m.CONFIG_DIR, "template.yaml"), "w").write("x: 1\n")
    m.OPTIONS = {"file_access": "read_only"}
    check("files in the configuration", complete({"type": "ref/resource", "uri": "ha://file/{path}"}, "path", "temp"),
          ["template.yaml"])
    m.OPTIONS = {"file_access": "off"}
    check("but not when file access is off",
          complete({"type": "ref/resource", "uri": "ha://file/{path}"}, "path", "temp"), [])


def main():
    with tempfile.TemporaryDirectory() as tmp:
        for test in (actions, registry, integrations_and_flows, repairs_updates, backups_blueprints_energy,
                     system_assist_market, calendar_todo_template, addons_dashboards, review_findings, readonly,
                     protocol):
            sub = os.path.join(tmp, test.__name__)
            os.makedirs(sub)
            test(sub)
    print()
    if failures:
        print(f"{len(failures)} failed: {', '.join(failures)}")
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
