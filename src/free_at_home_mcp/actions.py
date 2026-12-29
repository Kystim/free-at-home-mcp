"""Everything that can be changed through a named tool.

Each action checks its arguments against the project and returns a Plan. changes.execute() shows
the plan or carries it out. Saving takes the dicts that views.py returns: entries with a known id
are changed, entries without one are added, missing ones are removed.
"""

import json
import re
from dataclasses import dataclass, field

from . import views
from .model import SECRET, hex4
from .sysap import FahError

CREATED = "(new)"


@dataclass
class Plan:
    preview: list                             # what will change, one line each
    run: object                               # run(api); api.result collects new ids
    check: object = None                      # check(project, result): what is not as planned
    undo: object = lambda result: None        # {"tool", "args"} that reverts it
    notes: list = field(default_factory=list)


# --- helpers ---------------------------------------------------------------
def channel(p, address):
    c = p.channels.get(address or "")
    if c is None:
        raise FahError(f"no channel {address!r}, expected serial/chXXXX from list_devices")
    return c


def find(items, id, what):
    for x in items:
        if x["id"] == id:
            return x
    raise FahError(f"no {what} with id {id!r}; there are: "
                   + ", ".join(f"{x['id']} {x.get('name')}" for x in items))


def plain(x):
    """Without ids and reading aids, to compare what was wanted with what is there."""
    if isinstance(x, dict):
        return {k: plain(v) for k, v in x.items() if k != "id" and not k.startswith("info")}
    if isinstance(x, list):
        return sorted((plain(v) for v in x), key=lambda v: json.dumps(v, sort_keys=True))
    return x


def brief(x):
    return x.get("info") or json.dumps(plain(x), ensure_ascii=False)


def sync(old, new):
    """(to remove, to change, to add), matched by id."""
    known = {x["id"]: x for x in old}
    kept = {x["id"] for x in new if x.get("id") in known}
    return ([x for x in old if x["id"] not in kept],
            [x for x in new if x.get("id") in kept and plain(x) != plain(known[x["id"]])],
            [x for x in new if x.get("id") not in kept])


def only(entry, allowed, what):
    extra = [k for k in entry if k not in allowed and not k.startswith("info")]
    if extra:
        raise FahError(f"{what}: unknown keys {extra}, allowed: {', '.join(allowed)}")


def flag(value):
    return "true" if value else "false"


def place(p, floor, room):
    """Ids for a floor and room given by name or id."""
    floors = [f for f in views.rooms(p) if floor in (f["floor"], f["floor_id"])]
    for f in floors or [None]:
        rooms = [r for r in f["rooms"] if room in (r["name"], r["id"])] if f else []
        if rooms:
            return f["floor_id"], rooms[0]["id"]
    raise FahError(f"no room {room!r} on floor {floor!r}; there are: " + "; ".join(
        f"{f['floor']}: {', '.join(r['name'] for r in f['rooms'])}" for f in views.rooms(p)))


# Ranges of data point types as far as they are certain.
def check_value(name, kind, value):
    low, high = {"01": (0, 1), "02": (0, 3)}.get((kind or "")[:2], (None, None))
    if kind == "0501":
        low, high = 0, 100
    if low is None:
        return
    try:
        ok = low <= float(value) <= high
    except ValueError:
        ok = False
    if not ok:
        raise FahError(f"{name}: {value!r} is not between {low} and {high}")


def check_values(p, address, values, section="inputs"):
    """values: {pairing id: value}. Groups, scenes and day/night take commands at their outputs."""
    c = channel(p, address)
    points = c[section] + [d for d in c["outputs"] if section == "inputs" and d["pairing"] < "0100"]
    known = {d["pairing"]: d for d in points}
    if not values:
        raise FahError(f"{address}: no values given")
    for pairing, value in values.items():
        if hex4(pairing) not in known:
            raise FahError(f"{views.label(p, address)} has no {pairing}; possible: " + ", ".join(
                f"{k} {d['name']}" for k, d in known.items()))
        check_value(known[hex4(pairing)]["name"], known[hex4(pairing)]["type"], value)
    return {hex4(k): str(v) for k, v in values.items()}


def compare(what, wanted, got):
    return [] if plain(wanted) == plain(got) else [
        f"{what} differs. Wanted: {json.dumps(plain(wanted), ensure_ascii=False)} "
        f"Got: {json.dumps(plain(got), ensure_ascii=False)}"]


# --- parameters and switching ----------------------------------------------
def parameter(p, address):
    unit_id, _, pm = address.rpartition("/")
    unit = p.channels.get(unit_id) or p.device(unit_id)
    found = next((x for x in unit["parameters"] if x["id"] == pm), None) if unit else None
    if found is None:
        raise FahError(f"no parameter {address!r}, expected serial/chXXXX/pmXXXX")
    return unit, found


def check_parameter(param, value):
    if not param["writable"]:
        raise FahError(f"{param['name']} is read-only")
    if param.get("note"):  # the SysAP refuses it, too
        raise FahError(f"{param['name']}: {param['note']}")
    if "options" in param:
        if value not in param["options"]:
            raise FahError(f"{param['name']}: allowed options {param['options']}")
        return
    low, high, step = (param.get(k) for k in ("min", "max", "step"))
    if not all(isinstance(x, (int, float)) for x in (low, high)):
        return
    if not isinstance(value, (int, float)) or not low <= value <= high:
        raise FahError(f"{param['name']}: {value} is outside {low:g} to {high:g}")
    if step and abs((value - low) / step - round((value - low) / step)) > 1e-6:
        raise FahError(f"{param['name']}: {value:g} does not fit the step of {step:g}")


def number(value):
    try:
        return int(value) if float(value).is_integer() else float(value)
    except (TypeError, ValueError):
        return value


def set_parameters(p, values):
    old, preview, notes = {}, [], []
    for address, value in values.items():
        unit, param = parameter(p, address)
        value = values[address] = str(value) if "options" in param else number(value)
        check_parameter(param, value)
        if param["value"] == value:
            continue
        old[address] = param["value"]
        names = param.get("options", {})
        preview.append(f"{unit['name']} / {unit['room']}: {param['name']} "
                       f"{names.get(str(param['value']), param['value'])} -> "
                       f"{names.get(str(value), value)}")
        why = [t for t, on in (("only meant for installers", param["access"] == "Installer"),
                               ("hidden in the web app", not param["visible"]),
                               ("the SysAP states no limits", "options" not in param and "min" not in param))
               if on]
        if why:
            notes.append(f"{address}: {', '.join(why)}")

    def run(api):
        for address in old:
            v = values[address]
            api.order("setParameter", address, f"{v:g}" if isinstance(v, (int, float)) else str(v))

    def check(q, _):
        return [f"{a} reads {got} instead of {values[a]}" for a in old
                if (got := parameter(q, a)[1]["value"]) != values[a]]
    return Plan(preview, run, check, lambda _: None if None in old.values() else {
                    "tool": "set_parameters", "args": {"values": old}}, notes)


def switch(p, address, values):
    c = channel(p, address)
    values = check_values(p, address, values)
    points = {d["pairing"]: d for d in c["outputs"] + c["inputs"]}

    def run(api):
        for pairing, value in values.items():
            api.order("setDatapoint", f"{address}/{points[pairing]['id']}", value)
    return Plan([f"{views.label(p, address)}: {views.values_text(p, values)}"], run)


# --- timers ----------------------------------------------------------------
def _minutes(text, what):
    m = re.fullmatch(r"(\d\d?):(\d\d)", str(text))
    if not m or int(m[1]) > 23 or int(m[2]) > 59:
        raise FahError(f"{what}: {text!r} is not a time HH:MM")
    return int(m[1]) * 60 + int(m[2])


def _timer_properties(p, t):
    only(t, ("id", "channel", "days", "time", "earliest", "latest", "paused", "values"), "timer")
    sun = re.fullmatch(r"(sunrise|sunset)([+-]\d{1,3})?", str(t.get("time")))
    mode = {"sunrise": "1", "sunset": "2"}[sun[1]] if sun else "0"
    offset = int(sun[2] or 0) if sun else _minutes(t.get("time"), "time")
    days = "".join(sorted(set(str(t.get("days", "0123456")))))
    if not re.fullmatch("[0-6]+", days):
        raise FahError("days: digits 0 (Monday) to 6 (Sunday), e.g. 01234")
    limits = {}
    for key, default in (("earliest", 0), ("latest", 1439)):
        limits[key] = str(_minutes(t[key], key) if t.get(key) else default)
        limits[key + "Enabled"] = "1" if t.get(key) else "0"
    values = check_values(p, t.get("channel"), t.get("values"))
    points = {}
    for i, (k, v) in enumerate(values.items()):
        points |= {f"key{i}": k, f"value{i}": v}
    return {"weekDays": days, "offset": str(offset), "mode": mode, **limits, **points}


def save_timer_program(p, program, id=""):
    only(program, ("id", "name", "type", "enabled", "timers"), "program")
    old = find(views.timer_programs(p), id, "timer program") if id else None
    new = {"name": "", "type": "default", "enabled": False, "timers": []} | program
    if not new["name"]:
        raise FahError("the program needs a name")
    new["timers"] = [{"days": "0123456", "earliest": None, "latest": None, "paused": False} | t
                     for t in new["timers"]]
    ready = {i: _timer_properties(p, t) for i, t in enumerate(new["timers"])}
    for t in new["timers"]:
        t["values"] = {hex4(k): str(v) for k, v in t["values"].items()}
        t["days"] = "".join(sorted(set(t["days"])))
        if sun := re.fullmatch(r"(sun\w+)[+-]0+", t["time"]):
            t["time"] = sun[1]
    remove, change, add = sync(old["timers"] if old else [], new["timers"])
    index = {i: n for n, i in enumerate(map(_ident, new["timers"]))}

    def run(api):
        uid = id or api.order("createTimeObject", "timerprogram", "", "", {
            "displayName": new["name"], "type": new["type"], "enabled": "false"})
        api.result["id"] = uid
        if old and old["name"] != new["name"]:
            api.order("modifyTimeObject", "timerprogram", uid, {"displayName": new["name"]})
        for t in remove:
            api.order("deleteTimeObject", "timer", t["id"])
        for t in change:
            api.order("modifyTimeObject", "timer", t["id"],
                      ready[index[_ident(t)]] | {"serialNumber": t["channel"]})
        fresh = {t["id"]: t["paused"] for t in change}
        for t in add:
            fresh[api.order("createTimeObject", "timer", uid, t["channel"],
                            ready[index[_ident(t)]])] = t["paused"]
        was = {t["id"]: t["paused"] for t in old["timers"]} if old else {}
        for tid, paused in fresh.items():
            if was.get(tid, False) != paused:
                api.order("enableTimeObject", "timer", tid, {"paused": flag(paused)})
        if (old["enabled"] if old else False) != new["enabled"]:
            api.order("enableTimeObject", "timerprogram", uid, {"enabled": flag(new["enabled"])})
    text = lambda t: f"{t['time']} days {t['days']}{' (paused)' if t['paused'] else ''} " + (  # noqa: E731
        f"{views.label(p, t['channel'])}: {views.values_text(p, t['values'])}")
    return Plan([f"timer program {new['name']}{'' if id else ' ' + CREATED}, "
                 f"{'enabled' if new['enabled'] else 'disabled'}"]
                + ["remove " + text(t) for t in remove] + ["change to " + text(t) for t in change]
                + ["add " + text(t) for t in add], run,
                lambda q, r: compare("the program", new, find(views.timer_programs(q), r["id"], "program")),
                _undo_save("save_timer_program", "program", "timer_program", old, id))


def _ident(x):
    return json.dumps(plain(x) | {"id": x.get("id")}, sort_keys=True)


def _undo_save(tool, key, kind, old, id):
    if old:
        return lambda _: {"tool": tool, "args": {key: old, "id": id}}
    return lambda r: {"tool": "delete", "args": {"kind": kind, "id": r["id"]}} if r.get("id") else None


# --- logics ----------------------------------------------------------------
def _check_template(p, known, groups, part, what):
    t = known.get(part.get("template"))
    if t is None:
        raise FahError(f"{what}: unknown template {part.get('template')!r}, see show logic_templates")
    given = [str(x) for x in part.get("parameters", [])]
    if len(given) > len(t["parameters"]):
        raise FahError(f"{t['name']} takes {len(t['parameters'])} parameters, got {len(given)}")
    given += [""] * (len(t["parameters"]) - len(given))
    for q, v in zip(t["parameters"], given):
        if not v:
            if q["mandatory"] == "true":
                raise FahError(f"{t['name']}: {q['name']} is missing")
            continue
        if q["type"] == "channel":
            allowed = groups.get(q.get("group"))
            if channel(p, v)["function_id"] not in (allowed or {channel(p, v)["function_id"]}):
                raise FahError(f"{t['name']}: {views.label(p, v)} is not of the kind {q['group']}")
        if "options" in q and v not in q["options"]:
            raise FahError(f"{t['name']}: {q['name']} must be one of {q['options']}")
        if q["type"] == "value" and "min" in q and not float(q["min"]) <= float(v) <= float(q["max"]):
            raise FahError(f"{t['name']}: {q['name']} {v} is outside {q['min']} to {q['max']}")
    if any(q["mandatory"] == "one" for q in t["parameters"]) and not any(
            v for q, v in zip(t["parameters"], given) if q["mandatory"] == "one"):
        raise FahError(f"{t['name']}: give at least one of "
                       + ", ".join(q["name"] for q in t["parameters"] if q["mandatory"] == "one"))
    return given


LOGIC = {"name": "", "enabled": False, "preconReevaluate": False, "preconAbort": True,
         "eventDisjunction": True, "conditions": [], "events": [], "actions": [], "notifications": []}


def save_logic(p, logic, id=""):
    only(logic, ("id", *LOGIC), "logic")
    old = find(views.logics(p), id, "logic") if id else None
    new = LOGIC | logic
    if not new["name"]:
        raise FahError("the logic needs a name")
    groups = views._groups(p)
    defaults = {"conditions": {}, "events": {"delay": 0, "delay_leave": 0},
                "actions": {"on": "enter", "delay": 0},
                "notifications": {"text": "", "severity": "normal", "on": "enter", "pause": 0,
                                  "recipients": []}}
    keys = {"conditions": ("template", "parameters"),
            "events": ("template", "parameters", "delay", "delay_leave"),
            "actions": ("channel", "values", "on", "delay"),
            "notifications": ("title", "text", "severity", "on", "pause", "recipients")}
    for kind in keys:
        new[kind] = [defaults[kind] | x for x in new[kind]]
        for x in new[kind]:
            only(x, ("id", *keys[kind]), kind)
    for kind, section in (("conditions", "preconditions"), ("events", "events")):
        known = views.templates(p, section)
        for x in new[kind]:
            x["parameters"] = _check_template(p, known, groups, x, kind)
    for x in new["actions"]:
        x["values"] = check_values(p, x["channel"], x["values"])
    for x in new["actions"] + new["notifications"]:
        if x["on"] not in ("enter", "leave"):
            raise FahError("on: enter or leave")
    calls = {"conditions": ("removePrecondition", lambda l, i, x: (
                 "setPrecondition", l, i, x["template"], x["parameters"])),
             "events": ("removeEvent", lambda l, i, x: (
                 "setEvent", l, i, x["template"], x["parameters"], x["delay"], x["delay_leave"])),
             "actions": ("removeAction", lambda l, i, x: (
                 "setAction", l, i, x["channel"], x["delay"], x["on"], x["values"])),
             "notifications": ("removeNotification", lambda l, i, x: (
                 "setNotificationWithTrigger", l, i, x["title"], x["severity"], x["text"], x["on"], x["pause"]))}
    diff = {k: sync(old[k] if old else [], new[k]) for k in calls}

    def head(enabled):
        return ("setLogic", id, new["name"], flag(enabled), *(
            flag(new[k]) for k in ("preconReevaluate", "preconAbort", "eventDisjunction")))

    def run(api):
        uid = api.order(*head(False)) if not id else id
        api.result["id"] = uid
        if id:
            api.order(*head(False))  # off while its parts change
        for kind, (remove_call, save) in calls.items():
            remove, change, add = diff[kind]
            for x in remove:
                api.order(remove_call, uid, x["id"])
            for x in change + add:
                i = api.order(*save(uid, x["id"] if x in change else "", x))
                if kind == "notifications":
                    was = find(old[kind], x["id"], "") if x in change else {"recipients": []}
                    gone, other, more = sync(was["recipients"], x["recipients"])
                    for r in gone:
                        api.order("removeRecipient", uid, i, r["id"])
                    for r in other + more:
                        api.order("setRecipient", uid, i, r["id"] if r in other else "", r["type"],
                                  list(r["config"]), list(r["config"].values()))
        if new["enabled"]:
            api.order("enableLogic", uid, "true")

    preview = [f"logic {new['name']}{'' if id else ' ' + CREATED}, "
               f"{'enabled' if new['enabled'] else 'disabled'}"]
    for kind, (remove, change, add) in diff.items():
        preview += [f"{verb} {kind}: {_describe(p, kind, x)}" for verb, xs in
                    (("remove", remove), ("change", change), ("add", add)) for x in xs]
    if old:
        preview += [f"{k}: {old[k]} -> {new[k]}" for k in LOGIC if not isinstance(new[k], list)
                    and old[k] != new[k]]
    return Plan(preview, run,
                lambda q, r: compare("the logic", new, find(views.logics(q), r["id"], "logic")),
                _undo_save("save_logic", "logic", "logic", old, id))


def _describe(p, kind, x):
    if kind in ("conditions", "events"):
        section = "preconditions" if kind == "conditions" else "events"
        t = views.templates(p, section)[x["template"]]
        said = [f"{q['name']} {views.label(p, v) or q.get('options', {}).get(v) or v}"
                for q, v in zip(t["parameters"], x["parameters"]) if v]
        return f"{t['name']}: {'; '.join(said)}"
    if kind == "actions":
        return (f"{x['on']}, delay {x['delay']}: {views.label(p, x['channel'])}: "
                f"{views.values_text(p, x['values'])}")
    return f"{x['title']} to {len(x['recipients'])} recipients"


# --- links, groups, scenes -------------------------------------------------
def _placed(p, address):
    c = channel(p, address)
    if not c["room"]:
        raise FahError(f"{views.label(p, address)} is not placed in a room, use set_device first")
    return c


def _links_of(p):
    """{(sensor, actuator): scene slot or None}; only buttons linked to a scene have a slot."""
    return {(x.get("sensor"), x.get("actuator")): int(x.get("sceneSlot"))
            if x.get("sceneSlot") and not x.get("sensor").startswith("FFFF") else None
            for x in p.root.iterfind("pairings/pairing") if x.get("visible") != "false"}


def link(p, sensor, actuator, scene_slot=None):
    source, target = _placed(p, sensor), _placed(p, actuator)
    if (sensor, actuator) in views.links(p):
        raise FahError("this link exists already")
    to_scene = target["function_id"].startswith("48") and not sensor.startswith("FFFF")
    if to_scene != (scene_slot is not None):
        raise FahError("scene_slot is needed to link a button to a scene, and only then: 0 top, 1 bottom")
    call = ("newPairingWithScene", sensor, actuator, scene_slot) if to_scene else (
        "newPairing", sensor, actuator)
    notes = [f"slot {scene_slot} is probably used by another scene"] if to_scene and scene_slot in [
        n for (s, _), n in _links_of(p).items() if s == sensor] else []
    return Plan([f"link {views.label(p, sensor)}{f' (slot {scene_slot})' if to_scene else ''} -> "
                 f"{views.label(p, actuator)}"],
                lambda api: api.order(*call),
                lambda q, _: [] if (sensor, actuator) in views.links(q) else ["the link is not there"],
                lambda _: {"tool": "unlink", "args": {"sensor": sensor, "actuator": actuator}}, notes)


def unlink(p, sensor, actuator):
    known = _links_of(p)
    if (sensor, actuator) not in known:
        raise FahError("there is no such link, see show links")
    slot = known[sensor, actuator]
    call = ("removePairing", sensor, actuator) if slot is None else (
        "removePairingWithScene", sensor, actuator, slot)
    return Plan([f"remove link {views.label(p, sensor) or sensor} -> {views.label(p, actuator) or actuator}"],
                lambda api: api.order(*call),
                lambda q, _: ["the link is still there"] if (sensor, actuator) in views.links(q) else [],
                lambda _: {"tool": "link", "args": {"sensor": sensor, "actuator": actuator,
                                                    "scene_slot": slot}})


GROUPS = {"4000": "switch", "4001": "shutter", "4002": "dimmer"}


def _virtual(p, new, old, id, default, kind):
    """Shared by scenes and groups: create or rename, then return (function id, place)."""
    only(new, ("id", "name", "function_id", "floor", "room", "members"), kind)
    if not new.get("name"):
        raise FahError(f"the {kind} needs a name")
    function = hex4(new.get("function_id") or default)
    if old and (function, new.get("floor"), new.get("room")) != (
            old["function_id"], old["floor"], old["room"]):
        raise FahError("function_id, floor and room of an existing one: use set_device for the place")
    where = place(p, new.get("floor"), new.get("room"))

    def create(api):
        address = id
        if not id:
            address = api.order("newVirtualAppliance", function, {
                "displayName": new["name"], "floor": where[0], "room": where[1],
                "offsetX": "0.5", "offsetY": "0.5"})
        elif old["name"] != new["name"]:
            api.order("setApplianceValues", id.split("/")[0], {"displayName": new["name"]})
        api.result["id"] = address
        return address
    new["function_id"] = function
    return create


def save_scene(p, scene, id=""):
    old = find(views.scenes(p), id, "scene") if id else None
    new = {"members": {}} | scene
    create = _virtual(p, new, old, id, "4800", "scene")
    before = {k: m["values"] for k, m in old["members"].items()} if old else {}
    after = {}
    for a, m in new["members"].items():
        _placed(p, a)
        only(m, ("values",), a)
        after[a] = (m["values"] if before.get(a) == m["values"]
                    else check_values(p, a, m["values"], "outputs"))
    changed = {a: v for a, v in after.items() if before.get(a) != v}
    gone = [a for a in before if a not in after]

    def run(api):
        address = create(api)
        for a in gone:
            api.order("removePairing", address, a)
        fresh = [a for a in changed if a not in before]
        for a in fresh:
            api.order("newPairing", address, a)
        q = api.reload() if fresh else p
        for a, values in changed.items():
            slot = views.slot_of(q, address, a)
            if slot is None:
                raise FahError(f"{views.label(p, a)} got no scene slot")
            api.order("setScene", a, int(slot["slot"][2:], 16), values)

    def check(q, r):
        got = find(views.scenes(q), r["id"], "scene")
        want = {"name": new["name"], "members": after}
        return compare("the scene", want, {"name": got["name"], "members": {
            a: m["values"] for a, m in got["members"].items()}})
    said = lambda a: f"{views.label(p, a) or a}"  # noqa: E731
    return Plan([f"scene {new['name']}{'' if id else ' ' + CREATED}"] + [f"remove {said(a)}" for a in gone]
                + [f"{'set' if a in before else 'add'} {said(a)}: {views.values_text(p, v)}"
                   for a, v in changed.items()], run, check,
                _undo_save("save_scene", "scene", "scene", _bare(old), id))


def _bare(virtual):
    """A scene or group as it has to be given to save it."""
    if not virtual:
        return None
    members = virtual["members"]
    return {k: v for k, v in virtual.items() if not k.startswith("info")} | {"members": {
        a: {"values": m["values"]} for a, m in members.items()}
        if virtual["function_id"].startswith("48") else list(members)}


def save_group(p, group, id=""):
    old = find(views.groups(p), id, "group") if id else None
    new = {"members": []} | group
    create = _virtual(p, new, old, id, "4000", "group")
    if not id and new["function_id"] not in GROUPS:
        raise FahError(f"function_id: one of {GROUPS}")
    before, after = list(old["members"]) if old else [], list(new["members"])
    for a in after:
        _placed(p, a)

    def run(api):
        address = create(api)
        for a in before:
            if a not in after:
                api.order("removePairing", address, a)
        for a in after:
            if a not in before:
                api.order("newPairing", address, a)
    return Plan([f"group {new['name']}{'' if id else ' ' + CREATED}"]
                + [f"remove {views.label(p, a) or a}" for a in before if a not in after]
                + [f"add {views.label(p, a)}" for a in after if a not in before], run,
                lambda q, r: [] if set(find(views.groups(q), r["id"], "group")["members"]) == set(after)
                else ["the members are not as wanted"],
                _undo_save("save_group", "group", "group", _bare(old), id))


# --- house -----------------------------------------------------------------
def save_floor(p, name, level=0, type="floor", id=""):
    floors = views.rooms(p)
    old = next((f for f in floors if f["floor_id"] == id), None)
    if id and not old:
        raise FahError(f"no floor with id {id!r}")
    if type not in ("floor", "attic"):
        raise FahError("type: floor or attic")
    return Plan([f"floor {old['floor'] + ' -> ' if old else ''}{name}, level {level}, {type}"],
                lambda api: api.result.update(id=api.order("setFloor", id, name, level, type)),
                lambda q, r: [] if any(f["floor_id"] == r["id"] and f["floor"] == name
                                       for f in views.rooms(q)) else ["the floor is not as wanted"],
                lambda r: {"tool": "save_floor", "args": {"name": old["floor"], "level": int(old["level"]),
                                                          "type": old["type"], "id": id}} if old
                else {"tool": "delete", "args": {"kind": "floor", "id": r["id"]}} if r.get("id") else None)


def save_room(p, name, floor, id="", x=None, y=None, width=None, height=None):
    f = next((f for f in views.rooms(p) if floor in (f["floor"], f["floor_id"])), None)
    if f is None:
        raise FahError(f"no floor {floor!r}")
    old = next((r for r in f["rooms"] if r["id"] == id), None)
    if id and not old:
        raise FahError(f"no room with id {id!r} on {floor}")
    if any(r["name"] == name and r["id"] != id for r in f["rooms"]):
        raise FahError(f"{floor} already has a room {name}")
    base = old or {"x": "0", "y": "0", "width": "4", "height": "4", "type": "rectangle"}
    size = {"offsetX": x if x is not None else base["x"], "offsetY": y if y is not None else base["y"],
            "width": width or base["width"], "height": height or base["height"]}
    size = {k: str(v) for k, v in size.items() if v is not None}
    args = lambda n, c, i: ("setRoom", n, i, f["floor_id"], base["type"], list(c), list(c.values()))  # noqa: E731
    return Plan([f"room {old['name'] + ' -> ' if old else ''}{name} on {f['floor']}: {size}"],
                lambda api: api.result.update(id=api.order(*args(name, size, id))),
                lambda q, r: [] if any(m["id"] == r["id"] and m["name"] == name for g in views.rooms(q)
                                       if g["floor_id"] == f["floor_id"] for m in g["rooms"])
                else ["the room is not as wanted"],
                lambda r: {"tool": "save_room", "args": {k: old[k] for k in ("name", "id", "x", "y", "width",
                           "height")} | {"floor": f["floor_id"]}} if old else {
                    "tool": "delete", "args": {"kind": "room", "id": f"{f['floor_id']}/{r['id']}"}}
                if r.get("id") else None)


def set_device(p, address, name=None, floor=None, room=None, x=None, y=None, icon=None, function=None):
    c = p.channels.get(address)
    unit = c or p.device(address)
    if unit is None:
        raise FahError(f"no device or channel {address!r}")
    old, new = unit["attributes"], {}
    if name is not None:
        new["displayName"] = name
    if floor or room:
        if c and c["placed_with_device"]:
            raise FahError(f"this channel is placed together with its device: use {address.split('/')[0]}")
        new["floor"], new["room"] = place(p, floor or unit["floor"], room or unit["room"])
        new |= {"offsetX": old.get("offsetX", "0.5"), "offsetY": old.get("offsetY", "0.5")}
    for key, value in (("offsetX", x), ("offsetY", y)):
        if value is not None:
            if not 0 <= float(value) <= 1:
                raise FahError("x and y are positions inside the room from 0 to 1")
            new[key] = str(value)
    if icon is not None:
        if hex4(icon) not in {hex4(i.get("iconId")) for i in p.root.iterfind("definitions/icons/icon")}:
            raise FahError("unknown icon, see show icons")
        new["selectedIcon"] = f"{int(icon, 16):x}"
    if c is None and (icon or function):
        raise FahError(f"icon and function belong to a channel: {', '.join(x['address'] for x in unit['channels'])}")
    notes = []
    if function is not None:
        choice = (c or {}).get("functions", {}).get(hex4(function))
        if choice is None:  # an unknown function makes the device defective for good
            raise FahError(f"possible functions: {(c or {}).get('functions')}")
        if not p.installer and "installer" in choice + c["functions"].get(c["function_id"], ""):
            raise FahError(f"{choice}: needs installer=true, otherwise it cannot be undone")
        new["functionId"] = f"{int(function, 16):X}"
        notes.append("changing the function resets the parameters and links of the channel")
    new = {k: v for k, v in new.items() if old.get(k) != v}
    if not new:
        raise FahError("nothing to change")
    undo = {"address": address}
    for key, arg in (("displayName", "name"), ("floor", "floor"), ("room", "room"), ("offsetX", "x"),
                     ("offsetY", "y"), ("selectedIcon", "icon"), ("functionId", "function")):
        if key in new:
            undo[arg] = old.get(key)

    def check(q, _):
        now = (q.channels.get(address) or q.device(address))["attributes"]
        return [f"{k} is {now.get(k)!r} instead of {v!r}" for k, v in new.items()
                if (now.get(k) or "").casefold() != v.casefold()]
    return Plan([f"{unit['name']}: {k} {old.get(k)!r} -> {v!r}" for k, v in new.items()],
                lambda api: api.order("setApplianceValues", address, new), check,
                lambda _: {"tool": "set_device", "args": undo} if None not in undo.values() else None, notes)


def replace_device(p, old, new, copy_only=False):
    a, b = p.device(old), p.device(new)
    if not a or not b or a["device_id"] != b["device_id"]:
        raise FahError("both devices must exist and be of the same type")
    method = "copyDevice" if copy_only else "replaceDevice"
    return Plan([f"{'copy the settings of' if copy_only else 'replace'} {a['name']} ({old}) "
                 f"{'to' if copy_only else 'by'} {b['name']} ({new})"],
                lambda api: api.order(method, old, new),
                notes=["cannot be undone except by restoring a backup", "never tested"])


def save_virtual_device(p, type, native_id, name, ttl=-1):
    return Plan([f"virtual device {name} ({type}, {native_id}), "
                 + ("permanent" if ttl < 0 else f"goes away after {ttl} s without renewal")],
                lambda api: api.result.update(id=api.order("registerVDevice", type, native_id, {
                    "ttl": str(ttl), "displayname": name})),
                undo=lambda r: {"tool": "delete", "args": {"kind": "virtual_device", "id": r["id"]}}
                if r.get("id") else None, notes=["ready after about 20 seconds"])


# --- lists -----------------------------------------------------------------
def set_favorite(p, position, channel_address):
    channel(p, channel_address)
    return Plan([f"favorite {position} of the login user: {views.label(p, channel_address)}"],
                lambda api: api.order("setFavorite", str(position), channel_address),
                undo=lambda _: {"tool": "delete", "args": {"kind": "favorite", "id": str(position)}})


def save_bookmark(p, name, url, category="", id=""):
    used = {b.get("i") for b in views.attributes(p, "bookmarks")}
    i = int(id) if id else next(n for n in range(100) if str(n) not in used)
    old = next((b for b in views.attributes(p, "bookmarks") if b.get("i") == str(i)), None)
    return Plan([f"bookmark {i}: {name} {url}"],
                lambda api: (api.order("setBookmark", i, name, url, category), api.result.update(id=str(i))),
                undo=lambda _: {"tool": "save_bookmark", "args": {
                    "name": old.get("name"), "url": old.get("url"), "category": old.get("category") or "",
                    "id": str(i)}} if old else {"tool": "delete", "args": {"kind": "bookmark", "id": str(i)}})


def save_location(p, name, latitude, longitude, radius=200, id=""):
    place_ = (name, float(latitude), float(longitude), float(radius))
    return Plan([f"location {name}: {latitude}, {longitude}, radius {radius} m"],
                lambda api: api.order("modifyGeoLocation", id, *place_) if id
                else api.result.update(id=api.order("createGeoLocation", *place_)),
                undo=lambda r: {"tool": "delete", "args": {"kind": "location", "id": r["id"]}}
                if r.get("id") else None)


# --- system ----------------------------------------------------------------
def set_settings(p, values):
    old = {v.get("name"): v.text or "" for v in p.root.iterfind("config/var")}
    unknown = [k for k in values if k not in old]
    values = {k: str(v) for k, v in values.items() if old.get(k) != str(v)}
    hidden = lambda k, v: "***" if SECRET.search(k) else repr(v)  # noqa: E731
    secret = any(SECRET.search(k) for k in values)

    def check(q, _):
        now = {v.get("name"): v.text or "" for v in q.root.iterfind("config/var")}
        return [f"{k} is {hidden(k, now.get(k))}" for k, v in values.items() if now.get(k) != v]
    notes = [f"not set so far, so possibly misspelled: {unknown}"] if unknown else []
    if any(k.startswith(("network", "rf.", "router", "ipinterface")) for k in values):
        notes.append("can cut the connection to the SysAP or to all wireless devices")
    return Plan([f"{k}: {hidden(k, old.get(k))} -> {hidden(k, v)}" for k, v in values.items()],
                lambda api: api.order("setSysAPConfiguration", values), check,
                lambda _: None if secret or unknown else {
                    "tool": "set_settings", "args": {"values": {k: old[k] for k in values}}}, notes)


ROLES = ("install", "config", "switch", "readonly")


def save_user(p, name="", role="", enabled=None, id="", reset_password=False):
    old = find(views.users(p), id, "user") if id else None
    if role and role not in ROLES or not (id or role and name):
        raise FahError(f"a new user needs name and role, one of {ROLES}")

    def run(api):
        uid = id or api.order("createUser", name, role)
        api.result["id"] = uid
        if old and (name or role or reset_password):
            api.order("updateUser", uid, name or old["name"], "", "", role or old["role"], reset_password)
        if enabled is not None and enabled != (old["enabled"] if old else True):
            api.order("enableUser", uid, enabled)
    return Plan([f"user {old['name'] + ' -> ' if old else ''}{name or old['name']}, role "
                 f"{role or old['role']}" + ("" if enabled is None else f", enabled {enabled}")
                 + (", password back to the default" if reset_password else "")], run,
                lambda q, r: [] if any(u["id"] == r["id"] and u["name"] == (name or old["name"])
                                       for u in views.users(q)) else ["the user is not as wanted"],
                lambda r: {"tool": "save_user", "args": {k: old[k] for k in ("name", "role", "enabled", "id")}}
                if old else {"tool": "delete", "args": {"kind": "user", "id": r["id"]}} if r.get("id") else None,
                [] if old else ["the user chooses the password at the first login"])


def create_backup(p, name, comment=""):
    return Plan([f"backup {name}"], lambda api: api.result.update(id=api.order("createBackup", name, comment)),
                lambda q, _: [] if any(b["name"] == name for b in q.backups()) else ["no such backup in the list"])


def addon(p, id, action):
    calls = {"start": "startScriptcontainer", "stop": "stopScriptcontainer", "remove": "deleteScriptContainer"}
    a = find(views.addons(p), id, "add-on")
    if action not in calls:
        raise FahError(f"action: one of {list(calls)}")
    back = {"start": "stop", "stop": "start"}.get(action)
    return Plan([f"{action} add-on {a['name']}"], lambda api: api.order(calls[action], id),
                undo=lambda _: {"tool": "addon", "args": {"id": id, "action": back}} if back else None,
                notes=["never tested"])


# --- deleting --------------------------------------------------------------
def delete(p, kind, id):
    notes, tool = [], None
    if kind == "timer_program":
        x = find(views.timer_programs(p), id, kind)
        text, calls = x["name"], [("deleteTimeObject", "timerprogram", id)]
        tool = {"tool": "save_timer_program", "args": {"program": x}}
        text += f" with {len(x['timers'])} timers"
    elif kind == "logic":
        x = find(views.logics(p), id, kind)
        text, calls = x["name"], [("removeLogic", id)]
        tool = {"tool": "save_logic", "args": {"logic": x}}
    elif kind in ("scene", "group"):
        x = find((views.scenes if kind == "scene" else views.groups)(p), id, kind)
        text, calls = f"{x['name']} with {len(x['members'])} members", [("removeVirtualAppliance", id)]
        tool = {"tool": f"save_{kind}", "args": {kind: _bare(x)}}
        users = [views.label(p, s) or s for s, a in views.links(p) if a == id]
        users += [f"timer program {t['name']}" for t in views.timer_programs(p)
                  if any(m["channel"] == id for m in t["timers"])]
        users += [f"logic {t['name']}" for t in views.logics(p) if id in json.dumps(t)]
        if users:
            notes.append(f"still used by: {', '.join(users)}; undo does not bring that back")
    elif kind == "floor":
        f = next((f for f in views.rooms(p) if f["floor_id"] == id), None)
        if f is None or any(r["type"] != "outside" for r in f["rooms"]):
            raise FahError("no such floor, or it still has rooms")
        inside = [u["name"] for d in p.devices for u in (d, *d["channels"])
                  if u["attributes"].get("floor") == id]
        if inside:
            raise FahError(f"{f['floor']} is not empty: {', '.join(inside[:10])}")
        text, calls = f["floor"], [("removeFloor", id)]
        tool = {"tool": "save_floor", "args": {"name": f["floor"], "level": int(f["level"]), "type": f["type"]}}
    elif kind == "room":
        floor, _, room = id.partition("/")
        f = next((f for f in views.rooms(p) if f["floor_id"] == floor), {"rooms": []})
        r = next((r for r in f["rooms"] if r["id"] == room), None)
        if r is None:
            raise FahError("id: floor id/room id, see show rooms")
        inside = [u["name"] for d in p.devices for u in (d, *d["channels"])
                  if (u["attributes"].get("floor"), u["attributes"].get("room")) == (floor, room)]
        if inside:
            raise FahError(f"{r['name']} is not empty: {', '.join(inside[:10])}")
        text, calls = r["name"], [("removeRoom", room)]
        tool = {"tool": "save_room", "args": {k: r[k] for k in ("name", "x", "y", "width", "height")}
                | {"floor": floor}}
    elif kind == "user":
        text, calls = find(views.users(p), id, kind)["name"], []
        notes.append("undo is not possible")
    elif kind == "device":
        d = p.device(id)
        if d is None:
            raise FahError(f"no device {id!r}")
        text, calls = f"{d['name']} ({d['type']})", [("removeDevices", [id])]
        notes.append("removes the device from the project with all its links and settings, no undo; "
                     "never tested with a real device")
    elif kind == "virtual_device":
        v = next((v for v in views.attributes(p, "vdev") if v.get("serialNumber") == id), None)
        if v is None:
            raise FahError("no such virtual device, see show virtual_devices")
        text = v.get("nativeId")
        calls = [("registerVDevice", v["virtualDeviceType"], v["nativeId"], {"ttl": "0"})]
    elif kind == "smoke_detector":
        known = [s["nativeId"] for s in views.attributes(p, "smokealarm")]
        d = p.device(id)
        if d is None or not any(id.endswith(n) for n in known):
            raise FahError(f"no smoke detector {id!r}, expected the serial of the device")
        text, calls = d["name"], [("removeSmokeDetector", id)]
        notes.append("the detector no longer raises alarms in free@home until it is paired again; no undo, "
                     "never tested")
    elif kind == "backup":
        b = next((b for b in p.backups() if b["id"] == id), None)
        if b is None:
            raise FahError("no such backup, see show backups")
        text, calls = f"{b['name']} from {b['date']}", [("deleteBackup", int(id, 16))]
        if not p.installer:
            raise FahError("the SysAP deletes backups only with installer=true")
        notes.append("undo is not possible")
    elif kind in ("bookmark", "location", "message", "favorite"):
        method = {"bookmark": "removeBookmark", "location": "removeGeoLocation",
                  "message": "removeMessage", "favorite": "removeFavorite"}[kind]
        text, calls = id, [(method, int(id) if kind == "bookmark" else id)]
        notes.append("undo is not possible")
    else:
        raise FahError("kind: timer_program, logic, scene, group, floor, room, user, device, "
                       "virtual_device, smoke_detector, backup, bookmark, location, message or favorite")

    def run(api):
        for method, *args in calls:
            api.order(method, *args)
        if kind == "virtual_device" and p.device(id):
            api.call("removeDevices", [id])
        if kind == "user":
            api.call("deleteUser", id)  # answers -1 although it works

    def check(q, _):
        left = {"timer_program": views.timer_programs, "logic": views.logics, "scene": views.scenes,
                "group": views.groups, "user": views.users, "backup": lambda q: q.backups(),
                "floor": lambda q: [{"id": f["floor_id"]} for f in views.rooms(q)],
                "room": lambda q: [{"id": f"{f['floor_id']}/{r['id']}"} for f in views.rooms(q)
                                   for r in f["rooms"]]}.get(kind)
        still = any(x["id"] == id for x in left(q)) if left else (
            kind in ("device", "virtual_device", "smoke_detector") and q.device(id) is not None)
        return [f"the {kind} is still there"] if still else []
    return Plan([f"delete {kind} {text}"], run, check, lambda _: tool, notes)


ACTIONS = {f.__name__: f for f in (
    set_parameters, switch, save_timer_program, save_logic, link, unlink, save_scene, save_group,
    save_floor, save_room, set_device, replace_device, save_virtual_device, set_favorite, save_bookmark,
    save_location, set_settings, save_user, create_backup, addon, delete)}
