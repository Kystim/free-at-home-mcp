"""Offline tests against a fake SysAP. Run: python -m unittest discover tests"""

import base64
import hashlib
import hmac
import http
import json
import os
import re
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from xml.sax.saxutils import escape

from websockets.datastructures import Headers
from websockets.http11 import Response
from websockets.sync.server import serve

os.environ["FAH_ENV_FILE"] = "/nonexistent/freeathome.env"  # never the real login, log or names
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from free_at_home_mcp import actions, changes, events, fetch_names, views  # noqa: E402
from free_at_home_mcp import server as mcp_server  # noqa: E402
from free_at_home_mcp.model import Project  # noqa: E402
from free_at_home_mcp.sysap import (  # noqa: E402
    Config, FahAuthError, FahError, Scram, Session)

PASSWORD = "geheim & <ß>"
SALT = b"0123456789abcdef0123456789abcdef"
XML = """<?xml version="1.0" encoding="UTF-8"?>
<project mrhaVersion="3.5.3">
 <strings><string nameId="011E">Eco-Absenkung</string><string nameId="0001">Raumtemperaturregler</string>
  <string nameId="0468">Celsius</string></strings>
 <floorplan><floor uid="01" name="EG"><room uid="02" name="Küche"/></floor></floorplan>
 <definitions><functionGroups><functionGroup context="logics" type="rtr"><function functionId="0023"/>
  </functionGroup></functionGroups><preconditions/><events><template id="0004" type="device" nameId="0001">
   <parameter i="0000" type="channel" functionGroup="rtr" nameId="0001" mandatory="true"/>
   <parameter i="0001" type="value" nameId="0001" minValue="-30" maxValue="60" mandatory="one"/>
   </template></events></definitions>
 <timerPrograms><timerProgram uid="tpr1" type="default" displayName="Morgens" enabled="true"><timers>
   <timer uid="tmr1" serialNumber="ABB700000001/ch0000" weekDays="01234" paused="false" mode="1" offset="30"
    earliest="360" earliestEnabled="1" latest="1439" latestEnabled="0"><dataPoint pairingId="003A" value="1"/></timer>
  </timers></timerProgram></timerPrograms>
 <logics><logic i="a" name="Warm" enabled="true" preconReevaluate="false" preconAbort="true" eventDisjunction="true">
   <preconditions/><events><event i="0" refId="0004" delay="0" delayLeave="0"><parameter i="0">ABB700000001/ch0000</parameter>
   <parameter i="1">21</parameter></event></events><actions><action i="0" channel="ABB7000000FF/ch0000" delay="0" on="enter">
   <dataPoint pairingId="0001" value="1"/></action></actions><notifications/></logic></logics>
 <devices>
  <device serialNumber="ABB700000001" nameId="0001" name="Room controller" name="twice" deviceId="1004">
   <attribute name="displayName">Thermostat</attribute>
   <attribute name="floor">01</attribute><attribute name="room">02</attribute>
   <channels><channel i="ch0000" nameId="0001">
    <attribute name="functionId">23</attribute><functions><function functionId="0023" nameId="0001"
      sensorMatchCode="1" actuatorMatchCode="0" accessLevel="Enduser"/><function functionId="0024" nameId="0001"
      sensorMatchCode="2" actuatorMatchCode="0" accessLevel="Installer"/></functions>
    <inputs><dataPoint i="idp0011" pairingId="003A" name="Eco mode"><value>0</value></dataPoint></inputs>
    <outputs/>
    <parameters>
     <parameter nameId="011E" parameterId="0019" accessLevel="Enduser" visible="true" writable="true"
       name="Eco temperature reduction" i="pm0000">
      <valueFloat factor="1" stepWidth="0.5" maxValue="5" minValue="1" defaultValue="3"/>
      <value>3</value></parameter>
    </parameters></channel></channels>
   <parameters><parameter nameId="0467" parameterId="0064" name="Unit" i="pm0000" writable="true">
     <valueEnum><option key="1" nameId="0468" isDefault="true" name="C"/></valueEnum>
     <value>1</value></parameter></parameters>
  </device>
 </devices>
 <backups><backup i="1" date="@DATE@" name="auto" role="sysap"/></backups>
 <config><attribute name="wifiPassword">hunter2</attribute><entry apiToken="hunter3" id="7"/>
  <var name="hueBridgeUserNames.ab">hunter4</var><var name="generic.ntp">old</var><var name="rf.key">hunter5</var></config>
</project>""".replace("@DATE@", datetime.now().strftime("%Y%m%d%H%M"))


class FakeSysAP:
    """Answers settings.json and the XMPP dialogue, with its own server side of SCRAM."""

    def __init__(self, mechanisms=("SCRAM-SHA-1", "SCRAM-SHA-256"), honest=True, binary=False):
        self.mechanisms, self.honest, self.binary = mechanisms, honest, binary
        self.logins, self.calls, self.xml, self.deaf, self.refuses = 0, [], XML, False, False
        self.srv = serve(self.dialogue, "127.0.0.1", 0, subprotocols=["xmpp"],
                         process_request=self.http)
        self.host = f"http://127.0.0.1:{self.srv.socket.getsockname()[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def http(self, _conn, request):
        if request.path != "/settings.json":
            return None
        body = json.dumps({"flags": {"version": "3.5.3", "name": "Fake"}, "users": [
            {"name": "Robot", "jid": "uid-1@busch-jaeger.de", "role": "config"}]}).encode()
        return Response(http.HTTPStatus.OK, "OK", Headers({"Content-Length": str(len(body))}), body)

    def dialogue(self, ws):
        ws.recv()
        offered = "".join(f"<mechanism>{m}</mechanism>" for m in self.mechanisms)
        ws.send(f"<stream:features xmlns:stream='s'><mechanisms>{offered}</mechanisms></stream:features>")
        auth = ws.recv()
        self.logins += 1
        algo = "sha256" if "SHA-256" in auth else "sha1"
        bare = base64.b64decode(re.search(r">([^<]+)<", auth)[1]).decode()[3:]
        nonce = bare.split("r=")[1] + "SERVER"
        first = f"r={nonce},s={base64.b64encode(SALT).decode()},i=4096"
        ws.send(f"<challenge xmlns='x'>{base64.b64encode(first.encode()).decode()}</challenge>")
        final = base64.b64decode(re.search(r">([^<]+)<", ws.recv())[1]).decode()
        without, proof = final.split(",p=")
        salted = hashlib.pbkdf2_hmac(algo, PASSWORD.encode(), SALT, 4096)
        message = f"{bare},{first},{without}".encode()
        client_key = hmac.digest(salted, b"Client Key", algo)
        signature = hmac.digest(hashlib.new(algo, client_key).digest(), message, algo)
        if base64.b64decode(proof) != bytes(a ^ b for a, b in zip(client_key, signature)):
            ws.send("<failure xmlns='x'><not-authorized/></failure>")
            return
        key = b"Server Key" if self.honest else b"Wrong Key"
        proof = hmac.digest(hmac.digest(salted, key, algo), message, algo)
        text = base64.b64encode(b"v=" + base64.b64encode(proof)).decode()
        ws.send(f"<success xmlns='x'>{text}</success>")
        ws.recv()
        ws.send("<features><bind xmlns='urn:ietf:params:xml:ns:xmpp-bind'/></features>")
        for name in ("bind_1", "sess_1"):
            ws.recv()
            ws.send(f"<iq type='result' id='{name}'/>")
        for msg in ws:
            self.calls.append(re.search(r"<methodName>([^<]+)", msg)[1])
            iq = re.search(r"id='(rpc_\w+)'", msg)[1]
            ws.send("<message><event>unrelated</event></message>")
            value = (f"<base64>{base64.b64encode(self.xml.encode()).decode()}</base64>"
                     if self.binary else f"<string>{escape(self.xml)}</string>")
            if self.calls[-1].endswith("setParameter"):
                name, new = re.findall(r"<string>([^<]*)</string>", msg)
                assert name == "ABB700000001/ch0000/pm0000"
                if self.refuses:
                    new = "3"
                if not self.deaf:
                    self.xml = self.xml.replace("<value>3</value>", f"<value>{new}</value>")
                value = f"<boolean>{int(not self.refuses)}</boolean>"
            if self.calls[-1].endswith("getLogfile"):
                value = ("<string>Tue Dec 29 21:00:09 2026 db: | EE x.cpp 1 not today\n"
                         "Tue Dec 29 20:00:09 2026 db: | EE x.cpp 1 long ago</string>")
            if self.calls[-1].endswith("SysAPConfiguration"):
                pair = re.search(r"<name>([^<]*)</name><value><string>([^<]*)<", msg)
                if pair:
                    self.xml = re.sub(rf'(name="{pair[1]}">)[^<]*', rf"\g<1>{pair[2]}", self.xml)
                value = ("<struct><member><name>generic.ntp</name><value>x</value></member><member>"
                         "<name>wlanap.password</name><value><string>hunter6</string></value></member>"
                         "</struct>")
            ws.send(f"<iq type='result' id='{iq}'><query xmlns='jabber:iq:rpc'><methodResponse><params>"
                    f"<param><value>{value}</value></param></params></methodResponse></query></iq>")


class SysapTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.dir.cleanup)

    def fake(self, **kw):
        fake = FakeSysAP(**kw)
        self.addCleanup(fake.srv.shutdown)
        return fake

    def test_reads_project_with_both_login_methods_and_formats(self):
        for kw in ({}, {"mechanisms": ("SCRAM-SHA-1",)}, {"binary": True}):
            with self.subTest(kw), Session(Config(self.fake(**kw).host, "robot", PASSWORD)) as s:
                self.assertEqual(s.get_all(), XML)
                self.assertEqual(s.info["role"], "config")

    def test_wrong_password_and_unknown_user(self):
        host = self.fake().host
        for user, password in (("Robot", "wrong"), ("Nobody", PASSWORD)):
            with self.subTest(user), self.assertRaises(FahAuthError):
                with Session(Config(host, user, password)):
                    pass

    def test_impostor_server_is_refused(self):
        with self.assertRaises(FahAuthError):
            with Session(Config(self.fake(honest=False).host, "Robot", PASSWORD)):
                pass

    def test_unknown_calls_and_wrong_arguments_never_reach_the_sysap(self):
        fake = self.fake()
        with Session(Config(fake.host, "Robot", PASSWORD)) as s:
            for method, args in (("nonsense", ()), ("crypt", ()), ("reboot", ()), ("reboot", ("1",)),
                                 ("reboot", (True,)), ("setSysAPConfiguration", ({"a": 1},)),
                                 ("removeDevices", ("ABB",)), ("removeDevices", ([1],))):
                with self.subTest(method, args=args), self.assertRaises(FahError):
                    s.call(method, *args)
        self.assertEqual(fake.calls, [])

    def change(self, fake, value=2, parameter="pm0000", channel="ch0000", apply=True, firmware=None):
        self.log = Path(self.dir.name, f"log-{self.id()}.jsonl")
        with Session(Config(fake.host, "Robot", PASSWORD, firmware=firmware)) as s:
            return changes.execute(s, Project(s.get_all()), "set_parameters", {
                "values": {f"ABB700000001/{channel}/{parameter}": value}}, apply, self.log, wait=0.01)

    def test_preview_changes_nothing(self):
        fake = self.fake()
        out = self.change(fake, apply=False)
        self.assertFalse(out["applied"])
        self.assertIn("3 -> 2", out["changes"][0])
        self.assertNotIn("RemoteInterface.setParameter", fake.calls)

    def test_change_reads_back_logs_and_can_be_undone_once(self):
        fake = self.fake()
        out = self.change(fake, 1.5)
        self.assertTrue(out["verified"] and out["can_be_undone"])
        self.assertIn("<value>1.5</value>", fake.xml)
        with Session(Config(fake.host, "Robot", PASSWORD)) as s:
            back = changes.undo(s, Project(s.get_all()), out["change_id"], False, self.log)
            self.assertIn("1.5 -> 3", back["changes"][0])
            changes._log(self.log, id=out["change_id"], undone_by="x")
            with self.assertRaisesRegex(FahError, "already undone"):
                changes.undo(s, Project(s.get_all()), out["change_id"], True, self.log)

    def test_change_that_does_not_arrive_or_is_refused_is_reported(self):
        fake = self.fake()
        fake.deaf = True
        self.assertIn("reads 3 instead of 2", self.change(fake)["not_as_planned"][0])
        fake.refuses = True
        with self.assertRaisesRegex(FahError, "not today") as caught:
            self.change(fake)
        self.assertNotIn("long ago", str(caught.exception))
        self.assertIn("failed", changes.history(self.log)[0]["state"])

    def test_bad_changes_are_refused_before_writing(self):
        fake = self.fake()
        for kw in ({"value": 5.5}, {"value": 0.5}, {"value": 1.7}, {"value": "warm"},
                   {"parameter": "pm0009"}, {"channel": "ch0009"}, {"value": float("nan")}):
            with self.subTest(kw), self.assertRaises(FahError):
                self.change(fake, **kw)
        old = (datetime.now() - timedelta(hours=30)).strftime("%Y%m%d%H%M")
        for a, b in ((r'date="\d+"', f'date="{old}"'), ('writable="true"', 'writable="false"'),
                     ('visible="true"', 'visible="true" matchCode="2"')):
            fake.xml = re.sub(a, b, XML)
            with self.subTest(b), self.assertRaises(FahError):
                self.change(fake)
        self.assertNotIn("RemoteInterface.setParameter", fake.calls)

    def test_unknown_firmware_blocks_changes_until_confirmed(self):
        fake = self.fake()
        self.addCleanup(setattr, changes, "TESTED_FIRMWARE", changes.TESTED_FIRMWARE)
        changes.TESTED_FIRMWARE = "3.4.0"
        with self.assertRaisesRegex(FahError, "firmware 3.5.3"):
            self.change(fake)
        self.assertNotIn("RemoteInterface.setParameter", fake.calls)
        self.assertTrue(self.change(fake, firmware="3.5.3")["verified"])

    def test_calls_through_the_server(self):
        fake = self.fake()
        env, log = Path(self.dir.name, "ok.env"), Path(self.dir.name, "calls.jsonl")
        env.write_text(f"FAH_HOST={fake.host}\nFAH_USER=Robot\nFAH_PASSWORD={PASSWORD}\n")
        env.chmod(0o600)
        load, Config.load = Config.load, classmethod(lambda cls, **kw: load(env, **kw))
        self.addCleanup(setattr, Config, "load", load)
        defaults, changes.run_change.__defaults__ = changes.run_change.__defaults__, (log,)
        self.addCleanup(setattr, changes.run_change, "__defaults__", defaults)
        new = {"generic.ntp": "new"}
        for tool in (mcp_server.call_read, mcp_server.call_write):
            with self.assertRaisesRegex(FahError, "danger"):
                tool("setSysAPConfiguration", [new])
        with self.assertRaisesRegex(FahError, "set_settings"):
            mcp_server.call_danger("setSysAPConfiguration", [new])
        self.addCleanup(setattr, changes, "NAMED_TOOL", changes.NAMED_TOOL)
        changes.NAMED_TOOL = {}
        out = mcp_server.call_danger("setSysAPConfiguration", [new])
        self.assertEqual(out["settings_changed"], {"generic.ntp": ["old", "new"]})
        self.assertEqual(out["sections_changed"], ["config"])
        self.assertEqual(out["result"], {"generic.ntp": "x", "wlanap.password": "***"})
        mcp_server.call_danger("setRfKey", ["topsecret"])
        self.assertNotIn("topsecret", log.read_text())
        self.assertIn("generic.ntp", str(mcp_server.call_read("getSysAPConfiguration", ["generic"])))

    def test_server_stops_after_a_rejected_login(self):
        fake = self.fake()
        env = Path(self.dir.name, "fah.env")
        env.write_text(f"FAH_HOST={fake.host}\nFAH_USER=Robot\nFAH_PASSWORD=wrong\n")
        env.chmod(0o600)
        load, Config.load = Config.load, classmethod(lambda cls, **kw: load(env, **kw))
        self.addCleanup(setattr, Config, "load", load)
        store = mcp_server.Store()
        for _ in range(3):
            with self.assertRaises(FahAuthError):
                store.get()
        self.assertEqual(fake.logins, 1)
        env.write_text(env.read_text().replace("wrong", PASSWORD))
        self.assertEqual(len(store.get().devices), 1)
        store.get()
        self.assertEqual(fake.logins, 2)

    def test_credentials_file_must_be_private(self):
        env = Path(self.dir.name, "open.env")
        env.write_text("FAH_HOST=http://x\nFAH_USER=a\nFAH_PASSWORD=b\n")
        env.chmod(0o644)
        with self.assertRaises(FahError):
            Config.load(env)

    def test_rfc_vectors(self):
        # RFC 5802 section 5 and RFC 7677 section 3
        for mech, nonce, first, proof, final in (
            ("SCRAM-SHA-1", "fyko+d2lbbFgONRv9qkxdawL",
             "r=fyko+d2lbbFgONRv9qkxdawL3rfcNHYJY1ZVvWVs7j,s=QSXCR+Q6sek8bf92,i=4096",
             "v0X8v3Bz2T0CJGbJQyF0X+HI4Ts=", "v=rmF9pqV8S7suAoZWja4dJRkFsKQ="),
            ("SCRAM-SHA-256", "rOprNGfwEbeRWgbNEkqO",
             "r=rOprNGfwEbeRWgbNEkqO%hvYDpWUa2RaTCAfuxFIlj)hNlF$k0,s=W22ZaJ0SNY7soEsUEjb6gQ==,i=4096",
             "dHzbZapWIk4jUhN+Ute9ytag9zjfMHgsqmmiz7AndVQ=",
             "v=6rriTRBi23WpRR/wtup+mMhUZUn/dB5nLTJRsjl95G4=")):
            scram = Scram(mech, "user", "pencil", nonce)
            self.assertTrue(scram.final(first).endswith(",p=" + proof))
            scram.verify(final)


class ModelTest(unittest.TestCase):
    def setUp(self):
        self.project = Project(XML)

    def test_eco_parameter(self):
        (eco,) = self.project.find_parameters("eco", "küche")
        self.assertEqual((eco["serial"], eco["channel"], eco["id"], eco["name"], eco["room"]),
                         ("ABB700000001", "ch0000", "pm0000", "Eco-Absenkung", "Küche"))
        self.assertEqual((eco["value"], eco["min"], eco["max"], eco["step"]), (3, 1, 5, 0.5))
        self.assertTrue(eco["writable"])

    def test_devices(self):
        self.assertEqual(self.project.list_devices("thermostat eg")[0]["room"], "Küche")
        self.assertEqual(self.project.list_devices("bad"), [])
        device = self.project.device("abb700000001")
        self.assertEqual(device["channels"][0]["inputs"][0]["pairing"], "003A")
        self.assertEqual(device["parameters"][0]["value_name"], "Celsius")

    def test_unchanged_objects_need_no_change_and_new_ones_are_checked(self):
        (program,), (logic,) = views.timer_programs(self.project), views.logics(self.project)
        self.assertEqual((program["timers"][0]["time"], program["timers"][0]["earliest"]), ("sunrise+30", "06:00"))
        self.assertEqual(len(actions.save_timer_program(self.project, program, "tpr1").preview), 1)
        with self.assertRaisesRegex(FahError, "ABB7000000FF"):  # the action points to a missing device
            actions.save_logic(self.project, logic, "a")
        logic["actions"] = []
        self.assertEqual(len(actions.save_logic(self.project, logic, "a").preview), 2)
        channel = "ABB700000001/ch0000"
        for bad in ({"channel": channel, "time": "25:00", "values": {"003A": 1}},
                    {"channel": channel, "time": "06:00", "values": {"0001": 1}},
                    {"channel": channel, "time": "06:00", "days": "7", "values": {"003A": 1}},
                    {"channel": channel, "time": "06:00", "vaules": {"003A": 1}}):
            with self.subTest(bad), self.assertRaises(FahError):
                actions.save_timer_program(self.project, {"name": "x", "timers": [bad]})
        for params in ([], [channel], [channel, "99"], ["ABB7000000FF/ch0000", "1"]):
            with self.subTest(params), self.assertRaises(FahError):
                actions.save_logic(self.project, {"name": "x", "events": [
                    {"template": "0004", "parameters": params}]})

    def test_logic_is_off_while_its_parts_change(self):
        (logic,) = views.logics(self.project)
        logic["events"][0]["parameters"][1], logic["actions"] = "22", []
        sent = []

        class Api:
            result = {}

            def order(self, *call):
                sent.append(call)
                return "0"
        actions.save_logic(self.project, logic, "a").run(Api())
        self.assertEqual([c[0] for c in sent], ["setLogic", "setEvent", "removeAction", "enableLogic"])
        self.assertEqual(sent[0][3], "false")

    def test_function_and_deletion_guards(self):
        device = "ABB700000001"
        for function in ("0024", "0099"):  # only for installers; unknown
            with self.subTest(function), self.assertRaises(FahError):
                actions.set_device(self.project, device + "/ch0000", function=function)
        for kind, id in (("room", "01/02"), ("floor", "01"), ("logic", "zz"), ("nonsense", "1")):
            with self.subTest(kind), self.assertRaises(FahError):
                actions.delete(self.project, kind, id)

    def test_problems_and_comparison(self):
        self.assertIn("points to a missing device", [x["kind"] for x in views.problems(self.project)])
        other = Project(XML.replace("Morgens", "Abends").replace("hunter4", "hunter9"))
        self.assertEqual(views.compare(self.project, self.project), [])
        self.assertIn("Abends", str(views.compare(self.project, other)))
        self.assertNotIn("hunter", str(views.compare(self.project, other)))

    def test_event_values(self):
        update = ("<project><devices><device serialNumber='ABB700000001'><channels><channel i='ch0000'><outputs>"
                  "<dataPoint i='odp0010' pairingId='003A'><value>1</value></dataPoint></outputs></channel>"
                  "</channels></device></devices></project>")
        self.assertEqual(events.changed_values(self.project, update),
                         [("ABB700000001/ch0000", "003A", "Eco mode", "1")])

    def test_names_are_read_from_the_web_app(self):
        def table(*names):
            body = b"".join(i.to_bytes(2, "little") + len(t.encode()).to_bytes(2, "little") + t.encode()
                            for i, t in names)
            return fetch_names.MARK + len(names).to_bytes(4, "little") + body
        data = b"junk" + fetch_names.MARK + b"\xff" * 40 + table((0, "x"), (1, "Switch actuator")) + b"--" + table(
            (0, "ungültig"), (1, "Schaltaktor"), (300, "Küche")) + b"rest"
        self.assertEqual(fetch_names.find_names(data, "de"), {0: "ungültig", 1: "Schaltaktor", 300: "Küche"})
        with self.assertRaises(FahError):
            fetch_names.find_names(data, "fr")

    def test_raw_masks_secrets(self):
        raw = self.project.raw("config")
        self.assertNotIn("hunter", raw)
        self.assertIn('id="7"', raw)
        self.assertIn("Eco temperature", self.project.raw("devices/device"))
        with self.assertRaises(ValueError):
            self.project.raw("devices[")


if __name__ == "__main__":
    unittest.main()
