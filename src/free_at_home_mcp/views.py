"""Readable views of the project: timers, logics, scenes, links and so on.

The dicts for timer programs, logics and scenes are also what actions.py takes to save them.
Keys starting with "info" are for reading only.
"""

import re
from collections import Counter, defaultdict

from .model import NAMES, SECRET, hex4

DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
SUN = {"1": "sunrise", "2": "sunset"}


def label(p, address):
    """Name, function and room of a channel; or None if it does not exist."""
    c = p.channels.get(address)
    if c is None:
        return None
    return " / ".join(t for t in (c["name"], c["function"], c["room"]) if t)


def values_text(p, values):
    return ", ".join(f"{p.pairing_names.get(k, k)} = {v}" for k, v in values.items())


def _points(el):
    return {hex4(d.get("pairingId")): d.get("value") or "" for d in el.findall("dataPoint")}


def rooms(p):
    return [{"floor": f.get("name"), "floor_id": f.get("uid"), "level": f.get("level"),
             "type": f.get("type"),
             "rooms": [{"id": r.get("uid"), "name": r.get("name"), "type": r.get("type"),
                        "x": r.get("offsetX"), "y": r.get("offsetY"), "width": r.get("width"),
                        "height": r.get("height")} for r in f.findall("room")]}
            for f in p.root.iterfind("floorplan/floor")]


# --- timers ----------------------------------------------------------------
def clock(minutes):
    return f"{int(minutes) // 60:02d}:{int(minutes) % 60:02d}"


def timer_time(mode, offset):
    if mode in SUN:
        return SUN[mode] + (f"{int(offset):+d}" if int(offset) else "")
    return clock(offset)


def _timer(p, t):
    channel, values = t.get("serialNumber"), _points(t)
    limit = {k: clock(t.get(k)) if t.get(k + "Enabled") in ("1", "true") else None
             for k in ("earliest", "latest")}
    return {"id": t.get("uid"), "channel": channel, "days": t.get("weekDays"),
            "time": timer_time(t.get("mode"), t.get("offset") or 0), **limit,
            "paused": t.get("paused") == "true", "values": values,
            "info": f"{label(p, channel)}: {values_text(p, values)}",
            "info_days": " ".join(DAYS[int(d)] for d in t.get("weekDays") or "")}


def timer_programs(p):
    return [{"id": t.get("uid"), "name": t.get("displayName"), "type": t.get("type"),
             "enabled": t.get("enabled") == "true", "timers": [_timer(p, x) for x in t.iter("timer")]}
            for t in p.root.iterfind("timerPrograms/timerProgram")]


# --- logics ----------------------------------------------------------------
def _groups(p):
    """function ids per group of the kind that logic templates name in functionGroup"""
    return {g.get("type"): {hex4(f.get("functionId")) for f in g.findall("function")}
            for g in p.root.iterfind("definitions/functionGroups/functionGroup")
            if g.get("context") == "logics"}


def templates(p, kind):
    """kind: preconditions or events"""
    out = {}
    for t in p.root.iterfind(f"definitions/{kind}/template"):
        params = []
        for x in t.findall("parameter"):
            q = {"type": x.get("type"), "name": p._name(x),
                 "mandatory": x.get("mandatory") or "false"}
            q |= {k: x.get(a) for k, a in (("group", "functionGroup"), ("pairing", "pairingId"),
                  ("compare", "condition"), ("min", "minValue"), ("max", "maxValue"),
                  ("step", "stepWidth")) if x.get(a)}
            phases = x.findall("phase")
            if phases:
                q["options"] = {f.get("key"): p._name(f) for f in phases}
            params.append(q)
        out[t.get("id")] = {"type": t.get("type"), "name": p._name(t), "parameters": params}
    return out


def _parts(p, logic, kind, item, known):
    out = []
    for el in logic.iterfind(f"{kind}/{item}"):
        t = known.get(el.get("refId"), {"name": el.get("refId"), "parameters": []})
        params = [x.text or "" for x in el.findall("parameter")]
        said = []
        for q, v in zip(t["parameters"], params):
            if v:
                v = label(p, v) or q.get("options", {}).get(v) or v
                said.append(f"{q['name']} {v}")
        out.append({"id": el.get("i"), "template": el.get("refId"), "parameters": params}
                   | ({"delay": int(el.get("delay") or 0), "delay_leave": int(el.get("delayLeave") or 0)}
                      if kind == "events" else {})
                   | {"info": f"{t['name']}: {'; '.join(said)}"})
    return out


def _recipient(r):
    return {"id": r.get("i"), "type": r.get("type"),
            "config": {k: v for k, v in r.attrib.items()
                       if k not in ("i", "zombie", "type") and not k.endswith("Enabled")}}


def logics(p):
    before, events = templates(p, "preconditions"), templates(p, "events")
    out = []
    for el in p.root.iterfind("logics/logic"):
        flags = {k: el.get(k) == "true" for k in ("enabled", "preconReevaluate", "preconAbort",
                                                  "eventDisjunction")}
        out.append({"id": el.get("i"), "name": el.get("name"), **flags,
                    "conditions": _parts(p, el, "preconditions", "precondition", before),
                    "events": _parts(p, el, "events", "event", events),
                    "actions": [{"id": a.get("i"), "channel": a.get("channel"), "on": a.get("on"),
                                 "delay": int(a.get("delay") or 0), "values": _points(a),
                                 "info": f"{label(p, a.get('channel'))}: {values_text(p, _points(a))}"}
                                for a in el.iterfind("actions/action")],
                    "notifications": [
                        {"id": n.get("i"), "title": n.get("displayName"), "text": n.findtext("text") or "",
                         "severity": n.get("severity") or "normal", "on": n.get("on"),
                         "pause": int(n.get("pause") or 0),
                         "recipients": [_recipient(r) for r in n.findall("recipient")]}
                        for n in el.iterfind("notifications/notification")]})
    return out


# --- links, groups, scenes -------------------------------------------------
def links(p):
    """All links, sensor -> actuator. Scenes and groups are sensors, too."""
    return [(x.get("sensor"), x.get("actuator")) for x in p.root.iterfind("pairings/pairing")
            if x.get("visible") != "false"]


def _virtual(p, prefix):
    targets = defaultdict(list)
    for sensor, actuator in links(p):
        targets[sensor].append(actuator)
    for d in p.devices:
        if (d["device_id"] or "").startswith(prefix) and d["channels"]:
            c = d["channels"][0]
            yield c, {"id": c["address"], "name": c["name"], "function_id": c["function_id"],
                      "info": c["function"], "floor": c["floor"], "room": c["room"]}, targets[c["address"]]


def slot_of(p, scene, actuator):
    """The active scene slot of the actuator that belongs to the scene."""
    source, target = p.channels.get(scene), p.channels.get(actuator)
    numbers = {s["number"] for s in source["scene_slots"]} if source else set()
    return next((s for s in target["scene_slots"] if s["number"] in numbers), None) if target else None


def scenes(p):
    out = []
    for c, head, targets in _virtual(p, "48"):
        members = {}
        for t in targets:
            slot = slot_of(p, c["address"], t)
            values = slot["values"] if slot else {}
            members[t] = {"values": values, "info": f"{label(p, t)}: {values_text(p, values)}"}
        out.append(head | {"members": members})
    return out


def groups(p):
    return [head | {"members": {t: label(p, t) for t in targets}}
            for prefix in ("40", "41") for _, head, targets in _virtual(p, prefix)]


# --- the rest --------------------------------------------------------------
def favorites(p):
    names = {u["id"]: u["name"] for u in users(p)}
    return [{"user": names.get(u.get("jid"), u.get("jid")), "jid": u.get("jid"),
             "favorites": [{"position": f.get("i"), "channel": f.get("channel"),
                            "info": label(p, f.get("channel"))} for f in u.findall("favorite")]}
            for u in p.root.iterfind("favorites/user")]


def users(p):
    return [{"id": u.get("jid"), "name": u.get("name"), "role": u.get("role"),
             "enabled": u.get("enabled") == "true",
             "permissions": (u.get("grantedPermissions") or "").split(",")}
            for u in p.root.iterfind("accounts/user")]


def addons(p):
    return [{"id": s.get("uid"), "name": s.get("name"), "version": s.get("version"),
             "type": s.get("type"), "state": s.get("activeState"), "enabled": s.get("enabled")}
            for s in p.root.iterfind("scripts/script")]


def settings(p):
    return {v.get("name"): "***" if SECRET.search(v.get("name")) and v.text else v.text or ""
            for v in p.root.iterfind("config/var")}


def attributes(p, tag):
    """Sections that are plain lists: bookmarks, messages, vdev, serialPorts, ..."""
    return [dict(e.attrib) | ({"text": e.text.strip()} if e.text and e.text.strip() else {})
            for e in p.root.iterfind(tag + "/*")]


def _error_names(p):
    return {int(e.findtext("value"), 16): p._name(e) for e in p.root.iterfind("definitions/errors/error")
            if e.findtext("value")}


def problems(p):
    """What looks broken or forgotten. Nothing here changes anything."""
    out = []

    def add(kind, what, detail=""):
        out.append({"kind": kind, "what": what, "detail": detail})

    def used(where, address):
        if address and "/" in address and address not in p.channels:
            add("points to a missing device", where, address)
    for sensor, actuator in links(p):
        used(f"link {label(p, sensor) or sensor} -> {label(p, actuator) or actuator}",
             actuator if sensor in p.channels else sensor)
    for t in timer_programs(p):
        for x in t["timers"]:
            used(f"timer program {t['name']}, {x['time']}", x["channel"])
        if t["timers"] and all(x["paused"] for x in t["timers"]) and t["enabled"]:
            add("does nothing", f"timer program {t['name']}", "enabled, but every timer is paused")
        for key, n in Counter((x["channel"], x["days"], x["time"]) for x in t["timers"]
                              if not x["paused"]).items():
            if n > 1:
                add("double timer", f"timer program {t['name']}",
                    f"{label(p, key[0]) or key[0]} {n} times at {key[2]}")
    for l in logics(p):
        for x in l["conditions"] + l["events"]:
            for v in x["parameters"]:
                if re.fullmatch(r"[0-9A-F]{12}/ch[0-9A-Fa-f]{4}", v):
                    used(f"logic {l['name']}", v)
        for x in l["actions"]:
            used(f"logic {l['name']}", x["channel"])
        if l["enabled"] and not (l["events"] and (l["actions"] or l["notifications"])):
            add("does nothing", f"logic {l['name']}", "enabled, but without event or action")
    for u in favorites(p):
        for f in u["favorites"]:
            used(f"favorite of {u['user']}", f["channel"])
    for s in scenes(p) + groups(p):
        if not s["members"]:
            add("empty", f"{s['info']} {s['name']}")
    linked = {a for pair in links(p) for a in pair}
    linked |= {v for l in logics(p) for x in l["conditions"] + l["events"] for v in x["parameters"]}
    errors = _error_names(p)
    for d in p.devices:
        name = f"{d['name']} ({d['type']}, {d['serial']})"
        if d["state"] != "ready":
            add("device not ready", name, d["state"])
        if int(d["attributes"].get("unresponsiveCounter") or 0) > 3:
            add("device answers badly", name, f"{d['attributes']['unresponsiveCounter']} times no answer")
        code = d["attributes"].get("deviceErrors") or "0"
        if re.fullmatch("[0-9a-fA-F]+", code) and int(code, 16):
            add("device reports an error", name, ", ".join(
                n for bit, n in errors.items() if n and bit & int(code, 16)) or code)
        if int(d["attributes"].get("deviceReboots") or 0) > 1000:
            add("device restarts often", name, d["attributes"]["deviceReboots"] + " restarts counted")
        for c in d["channels"]:
            if c["room"] and c["function"] and not c["outputs"] == [] and c["address"] not in linked \
                    and not c["inputs"] and "sensor" in (c["function"] or "").casefold():
                add("sensor without a link", label(p, c["address"]), c["address"])
    return out


# --- comparing two states --------------------------------------------------
_SECTIONS_LIVE = {"timeSeries", "strings", "sunRiseTimes", "sunSetTimes", "definitions", "descriptions",
                  "sysap", "privileges"}
_ATTRS_LIVE = {"consistencyTag", "copyId", "zombie", "progress", "commissioningState", "full",
               "virtualDeviceLastRegistered", "telegramCounter"}
_COUNTERS = re.compile(r"busVoltage|operationTime|\w*Errors|deviceReboots|deviceErrorLog|unresponsiveCounter|"
                       r"(rx|tx|rssi|signal|battery|lastSeen|lastReset)\w*|connectivity|resetCause|systemState")


def _lines(p):
    out = Counter()

    def walk(el, path):
        a = el.attrib
        if el.tag == "attribute" and _COUNTERS.fullmatch(a.get("name", "")) or el.tag == "address":
            return
        key = next((a[k] for k in ("uid", "serialNumber", "i", "jid", "name", "id") if a.get(k)), "")
        path = f"{path}/{el.tag}" + (f"[{key}]" if key else "")
        secret = SECRET.search(el.tag) or SECRET.search(a.get("name", "")) and el.tag != "parameter"
        text = (el.text or "").strip()
        shown = " ".join(f"{k}={'***' if SECRET.search(k) else v}" for k, v in sorted(a.items())
                         if k not in _ATTRS_LIVE and v != key)
        out[f"{path} {shown}" + (f" = {'***' if secret else text}" if text else "")] += 1
        for kid in el:
            if not (el.tag == "dataPoint" and kid.tag == "value"):  # measured values
                walk(kid, path)
    for el in p.root:
        if el.tag not in _SECTIONS_LIVE:
            walk(el, "")
    return out


def compare(old, new):
    """Lines that are gone (-) and new (+). A device is named by its serial."""
    a, b = _lines(old), _lines(new)
    names = {d["serial"]: d["name"] for q in (old, new) for d in q.devices}

    def only_in(x, y, sign):
        lines, whole, there = [], [], {line.split(" ", 1)[0] for line in y}
        for line in sorted(x - y):
            path = line.split(" ", 1)[0]
            if any(path.startswith(w + "/") for w in whole):
                continue  # part of something that is listed already
            if path not in there:
                whole.append(path)
            serial = re.match(r"/devices/device\[(\w+)\]", line)
            lines.append(f"{sign} {line}" + (f"  ({names.get(serial[1])})" if serial else ""))
        return lines
    return only_in(a, b, "-") + only_in(b, a, "+")
