"""Turns the free@home project XML into plain dicts."""

import hashlib
import re
from xml.etree import ElementTree as ET

from .sysap import ENV_FILE

_TAG = re.compile(r"<[A-Za-z][^<>]*>")
_ATTR = re.compile(r"""\s+([\w:.-]+)\s*=\s*("[^"]*"|'[^']*')""")
SECRET = re.compile(r"passw|psk|secret|token|credential|salt|private|pin\b|key$|rf\.initVector|hueBridge", re.I)
NAMES_FILE = ENV_FILE.with_name("freeathome-names.tsv")


def load_names(path=NAMES_FILE):
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    return dict(line.split("\t", 1) for line in lines if line and not line.startswith("#"))


# The project holds English names and the ids of translated ones; fetch_names.py gets those.
NAMES = load_names()


def hex4(text):
    """Ids appear with and without leading zeros: 23, 0023."""
    return f"{int(text, 16):04X}" if text else ""


def _dedupe_tag(match):
    tag, seen = match.group(0), set()

    def keep_first(attr):
        if attr.group(1) in seen:
            return ""
        seen.add(attr.group(1))
        return attr.group(0)
    return _ATTR.sub(keep_first, tag)


def parse(xml):
    """Some SysAPs send duplicate attributes, which is invalid XML: keep the first of each."""
    try:
        return ET.fromstring(xml)
    except ET.ParseError:
        return ET.fromstring(_TAG.sub(_dedupe_tag, xml))


def _number(text):
    try:
        value = float(text)
    except (TypeError, ValueError):
        return text
    return int(value) if value.is_integer() else value


def _attributes(el):
    return {a.get("name"): a.text or "" for a in el.findall("attribute")}


class Project:
    def __init__(self, xml):
        self.root = parse(xml)
        self.strings = {s.get("nameId"): s.text for s in self.root.iterfind("strings/string")}
        self.floors, self.rooms = {}, {}
        for floor in self.root.iterfind("floorplan/floor"):
            if floor.get("type") == "housefunctions":  # carries an internal English name
                for el in (floor, *floor.findall("room")):
                    el.set("name", "House functions")
            for room in floor.findall("room"):
                if room.get("type") == "outside":  # every floor has one, also with an internal name
                    room.set("name", "Outside")
            self.floors[floor.get("uid")] = floor.get("name")
            for room in floor.findall("room"):
                self.rooms[floor.get("uid"), room.get("uid")] = room.get("name")
        self.pairing_names = {}
        self.installer = False  # whether the login is an installer
        self.devices = [self._device(d) for d in self.root.iterfind("devices/device")]
        self.channels = {f"{d['serial']}/{c['id']}": c for d in self.devices for c in d["channels"]}

    def _name(self, el):
        name_id = el.get("nameId")
        return (self.strings.get(name_id) or NAMES.get(hex4(name_id)) or el.get("name")
                or name_id)

    def _place(self, attrs, fallback=(None, None)):
        floor, room = attrs.get("floor"), attrs.get("room")
        if not floor:
            return fallback
        return self.floors.get(floor, floor), self.rooms.get((floor, room), room or None)

    def _parameter(self, el, active=None):
        out = {"id": el.get("i"), "parameter_id": el.get("parameterId"), "name": self._name(el),
               "value": _number(el.findtext("value")),
               "writable": el.get("writable") == "true", "visible": el.get("visible") == "true",
               "access": el.get("accessLevel")}
        if active is not None and el.get("matchCode") and not int(el.get("matchCode"), 16) & active:
            out["note"] = "not used by the current function of the channel"
        for kind in ("valueFloat", "valueUnsigned", "valueSigned", "valueInt"):
            spec = el.find(kind)
            if spec is not None:
                out.update(min=_number(spec.get("minValue")), max=_number(spec.get("maxValue")),
                           step=_number(spec.get("stepWidth")),
                           default=_number(spec.get("defaultValue")))
                # How factor applies to value is unverified, so it is reported, not applied.
                if spec.get("factor") not in (None, "1"):
                    out["factor"] = _number(spec.get("factor"))
        options = el.findall("valueEnum/option")
        if options:
            out["options"] = {o.get("key"): self._name(o) for o in options}
            out["value"] = el.findtext("value")  # the option key, e.g. 01
            out["value_name"] = out["options"].get(el.findtext("value"))
            out["default"] = next((o.get("key") for o in options
                                   if o.get("isDefault") == "true"), None)
        return out

    def _datapoints(self, el, section, active=None):
        """Data points the current function of the channel uses."""
        out = []
        for dp in el.iterfind(f"{section}/dataPoint"):
            pairing, name = hex4(dp.get("pairingId") or "0"), self._name(dp)
            if name:
                self.pairing_names.setdefault(pairing, name)
            code = int(dp.get("matchCode") or "FFFFFFFF", 16)
            if active is None or code & active:
                out.append({"id": dp.get("i"), "name": name, "value": dp.findtext("value"),
                            "pairing": pairing, "type": dp.get("dpt")})
        return out

    def _parameters(self, el, active=None):
        return [self._parameter(p, active) for p in el.iterfind("parameters/parameter")]

    def _channel(self, ch, device_name, serial, place):
        attrs = _attributes(ch)
        floor, room = self._place(attrs, place)
        functions = {hex4(f.get("functionId")): {
            "name": self._name(f), "access": f.get("accessLevel"),
            "code": int(f.get("sensorMatchCode") or "0", 16) | int(f.get("actuatorMatchCode") or "0", 16)}
            for f in ch.iterfind("functions/function")}
        function = hex4(attrs.get("functionId"))
        active = functions.get(function, {}).get("code")
        own = attrs.get("displayName")
        return {"id": ch.get("i"), "address": f"{serial}/{ch.get('i')}",
                "name": own or device_name or self._name(ch), "own_name": own,
                "floor": floor, "room": room, "function_id": function,
                "function": functions.get(function, {}).get("name"),
                "functions": {k: f["name"] + (" (only installer)" if f["access"] == "Installer"
                                              else "") for k, f in functions.items()},
                "icon": attrs.get("selectedIcon"), "attributes": attrs,
                "placed_with_device": "true" in (ch.get("sameLocation"), ch.get("combined")),
                "inputs": self._datapoints(ch, "inputs", active),
                "outputs": self._datapoints(ch, "outputs", active),
                "parameters": self._parameters(ch, active),
                "scene_slots": [{"slot": s.get("i"), "number": int(s.get("sceneNumber") or "0", 16),
                                 "values": {hex4(v.get("pairingId")): v.findtext("value")
                                            for v in s.findall("storedDataPoint")
                                            if v.findtext("value") is not None}}
                                for s in ch.iterfind("scenes/scene") if s.get("active") == "true"]}

    def _device(self, el):
        attrs = _attributes(el)
        floor, room = self._place(attrs)
        name = attrs.get("displayName") or self._name(el)
        serial = el.get("serialNumber")
        channels = [self._channel(c, attrs.get("displayName"), serial, (floor, room))
                    for c in el.iterfind("channels/channel")]
        return {"serial": el.get("serialNumber"), "type": self._name(el),
                "name": name, "floor": floor, "room": room,
                "device_id": el.get("deviceId"), "software": el.get("softwareVersion"),
                "state": el.get("commissioningState"), "attributes": attrs, "parameters": self._parameters(el),
                "channels": channels}

    # --- queries -----------------------------------------------------------
    @staticmethod
    def _matches(needle, *texts):
        words = (needle or "").casefold().split()
        haystack = " ".join(t for t in texts if t).casefold()
        return all(w in haystack for w in words)

    def list_devices(self, query=""):
        out = []
        for d in self.devices:
            parts = [t for c in d["channels"]
                     for t in (c["name"], c["room"], c["floor"], c["function"])]
            if self._matches(query, d["serial"], d["type"], d["name"], d["room"], d["floor"], *parts):
                out.append({k: d[k] for k in ("serial", "name", "type", "floor", "room", "state")}
                           | {"channels": [f"{c['id']}: {c['name']} ({c['function']}"
                                           + (f", {c['room']})" if c["room"] != d["room"] else ")")
                                           for c in d["channels"] if c["function"]]})
        return out

    def device(self, serial):
        return next((d for d in self.devices if (d["serial"] or "").casefold() == serial.casefold()),
                    None)

    def find_parameters(self, name="", place=""):
        out = []
        for d in self.devices:
            units = [(None, d, d["parameters"])] + [(c["id"], c, c["parameters"]) for c in d["channels"]]
            for channel, unit, params in units:
                if not self._matches(place, d["serial"], d["type"], d["name"], unit["name"],
                                     unit["room"], unit["floor"]):
                    continue
                out += [{"serial": d["serial"], "channel": channel, "device": unit["name"],
                         "type": d["type"], "room": unit["room"]} | p
                        for p in params if self._matches(name, p["name"])]
        return out

    def backups(self):
        """Backups stored on the SysAP, newest first. date is local time, YYYYMMDDhhmm."""
        found = [{"id": b.get("i"), "name": b.get("name"), "date": b.get("date") or "", "by": b.get("role")}
                 for b in self.root.iterfind("backups/backup")]
        return sorted(found, key=lambda b: b["date"], reverse=True)

    def sections(self):
        """Top-level XML sections with their entry counts (timers, scenes, ... differ by firmware)."""
        out = {}
        for el in self.root:
            entry = out.setdefault(el.tag, {"count": 0, "children": {}})
            entry["count"] += 1
            for kid in el:
                entry["children"][kid.tag] = entry["children"].get(kid.tag, 0) + 1
        return out

    def fingerprints(self):
        """One hash per top-level section, to see what a change touched."""
        out = {}
        for el in self.root:
            text = out.get(el.tag, "") + ET.tostring(el, encoding="unicode")
            out[el.tag] = hashlib.sha256(text.encode()).hexdigest()
        return out

    def raw(self, path):
        """XML of all elements at an ElementTree path, with secrets masked."""
        try:
            found = self.root.findall(path)
        except (SyntaxError, KeyError, TypeError) as e:
            raise ValueError(f"invalid path {path!r}: {e}") from None
        return "\n".join(ET.tostring(_masked(el), encoding="unicode").strip() for el in found)


def _masked(el):
    copy = ET.fromstring(ET.tostring(el, encoding="unicode"))
    for node in copy.iter():
        for key in node.attrib:
            if SECRET.search(key) and not (node.tag in ("option", "phase", "group") and key == "key"):
                node.set(key, "***")
        if SECRET.search(node.tag) or SECRET.search(node.get("name", "")):
            if node.tag != "parameter" and not len(node) and node.text:
                node.text = "***"
    return copy
