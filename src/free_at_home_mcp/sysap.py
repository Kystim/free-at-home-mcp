"""Client for the internal interface of the free@home System Access Point (SysAP).

XMPP over WebSocket (<host>/xmpp-websocket/) with XML-RPC calls, the interface the SysAP's own
web app uses. Undocumented: a firmware update may break it.

call() knows every method in calls.tsv and checks the argument types. Whether a call is allowed
(read, write, danger) is decided in changes.py and server.py.

Protocol details learned from github.com/alexzaak/freeathome-mcp and
github.com/jheling/freeathome.
"""

import base64
import hashlib
import hmac
import json
import os
import re
import urllib.request
import uuid
import zlib
from pathlib import Path
from urllib.parse import urlsplit
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape

# The SysAP sends the project in many small frames; the library's default limit is 4096.
# Read when websockets is first imported. max_size below still bounds the total.
os.environ.setdefault("WEBSOCKETS_MAX_FRAGMENTS", "1000000")

DOMAIN = "busch-jaeger.de"
CALLS_FILE = Path(__file__).with_name("calls.tsv")
# Log, saved files and names are kept next to the login file.
ENV_FILE = Path(os.environ.get("FAH_ENV_FILE")
                or Path.home() / ".config" / "free-at-home-mcp" / "freeathome.env").expanduser()
NS_FRAMING = "urn:ietf:params:xml:ns:xmpp-framing"
NS_SASL = "urn:ietf:params:xml:ns:xmpp-sasl"
HASHES = {"SCRAM-SHA-256": "sha256", "SCRAM-SHA-1": "sha1"}


class FahError(RuntimeError):
    """Any failure talking to the SysAP."""


class FahAuthError(FahError):
    """Login rejected or not possible."""


class Config:
    def __init__(self, host, user, password, timeout=20.0, firmware=None):
        self.host = host.rstrip("/")
        self.user = user
        self.password = password
        self.timeout = timeout
        self.firmware = firmware  # a newer version that was checked by hand

    @classmethod
    def load(cls, path=ENV_FILE, installer=False):
        """installer: the account with full access, for what the normal user may not do."""
        path = Path(path)
        if not path.exists():
            raise FahError(f"credentials file missing: {path}")
        if os.name == "posix" and path.stat().st_mode & 0o077:
            raise FahError(f"{path} is readable by others, run: chmod 600 {path}")
        values = {}
        for line in path.read_text().splitlines():
            if line.strip() and not line.lstrip().startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                values[key.strip()] = value.strip()
        user, password = ("FAH_INSTALLER_USER", "FAH_INSTALLER_PASSWORD") if installer else (
            "FAH_USER", "FAH_PASSWORD")
        for key in ("FAH_HOST", user, password):
            if not values.get(key):
                raise FahAuthError(f"{key} is empty in {path}")
        if not values["FAH_HOST"].startswith("http://"):
            raise FahError("FAH_HOST must start with http://, the SysAP offers no wss")
        return cls(values["FAH_HOST"], values[user], values[password],
                   firmware=values.get("FAH_FIRMWARE"))


class Scram:
    """SCRAM client (RFC 5802). Also verifies the server, which must know the password too."""

    def __init__(self, mechanism, username, password, nonce=None):
        self.hash = HASHES[mechanism]
        self.password = password
        self.nonce = nonce or base64.b64encode(os.urandom(24)).decode()
        self.first_bare = f"n={username},r={self.nonce}"
        self.server_signature = None

    def first(self):
        return "n,," + self.first_bare

    def _hmac(self, key, text):
        return hmac.new(key, text, self.hash).digest()

    def final(self, server_first):
        attrs = dict(kv.split("=", 1) for kv in server_first.split(","))
        if not attrs["r"].startswith(self.nonce) or attrs["r"] == self.nonce:
            raise FahAuthError("server nonce does not extend the client nonce")
        iterations = int(attrs["i"])
        if not 4096 <= iterations <= 600000:
            raise FahAuthError(f"implausible iteration count {iterations}")
        salted = hashlib.pbkdf2_hmac(self.hash, self.password.encode(),
                                     base64.b64decode(attrs["s"]), iterations)
        client_key = self._hmac(salted, b"Client Key")
        stored_key = hashlib.new(self.hash, client_key).digest()
        bare = f"c=biws,r={attrs['r']}"
        auth_message = f"{self.first_bare},{server_first},{bare}".encode()
        self.server_signature = self._hmac(self._hmac(salted, b"Server Key"), auth_message)
        signature = self._hmac(stored_key, auth_message)
        proof = bytes(a ^ b for a, b in zip(client_key, signature))
        return f"{bare},p={base64.b64encode(proof).decode()}"

    def verify(self, server_final):
        attrs = dict(kv.split("=", 1) for kv in server_final.split(",") if "=" in kv)
        got = base64.b64decode(attrs.get("v", ""))
        if not self.server_signature or not hmac.compare_digest(got, self.server_signature):
            raise FahAuthError("the server could not prove that it knows the password")


def load_calls(path=CALLS_FILE):
    calls = {}
    for line in Path(path).read_text().splitlines():
        if line and not line.startswith("#"):
            name, params, returns, level, note = (line.split("\t") + [""])[:5]
            pairs = [] if params == "-" else [p.split(":") for p in params.split(",")]
            calls[name] = {"names": [n for n, _ in pairs], "params": [t for _, t in pairs],
                           "returns": None if returns == "-" else returns, "level": level,
                           "note": note}
    return calls


CALLS = load_calls()
_LOG_TIME = re.compile(r"\b(\d\d):(\d\d):(\d\d)\b")
_PYTHON_TYPES = {"str": str, "int": int, "bool": bool, "boolean": bool, "float": (int, float), "bytes": str,
                 "list": list, "map": dict}


def check_args(method, args):
    """Raise unless args fit the method. bytes are passed as base64 text."""
    if method not in CALLS:
        raise FahError(f"unknown call {method}, see list_calls")
    names, types = CALLS[method]["names"], CALLS[method]["params"]
    if len(args) != len(types):
        raise FahError(f"{method} takes {len(types)} arguments {names}, got {len(args)}")
    for i, arg, kind in zip(names, args, types):
        if not isinstance(arg, _PYTHON_TYPES[kind]) or (isinstance(arg, bool) and "bool" not in kind):
            raise FahError(f"{method}: argument {i} must be {kind}, got {type(arg).__name__}")
        items = arg if kind == "list" else [*arg, *arg.values()] if kind == "map" else []
        if not all(isinstance(x, str) for x in items):
            raise FahError(f"{method}: argument {i} may contain only text")


def rpc_value(value, kind):
    if kind == "boolean":  # only echoTest
        return f"<value><boolean>{int(value)}</boolean></value>"
    if kind in ("int", "bool"):  # the SysAP ignores these calls when they carry <boolean>
        return f"<value><int>{int(value)}</int></value>"
    if kind == "float":
        return f"<value><double>{float(value)!r}</double></value>"
    if kind == "bytes":
        return f"<value><base64>{escape(value)}</base64></value>"
    if kind == "list":
        return f"<value><array><data>{''.join(rpc_value(v, 'str') for v in value)}</data></array></value>"
    if kind == "map":
        members = "".join(f"<member><name>{escape(k)}</name>{rpc_value(v, 'str')}</member>"
                          for k, v in value.items())
        return f"<value><struct>{members}</struct></value>"
    return f"<value><string>{escape(value)}</string></value>"


_JSON_TYPES = {"str": "string", "int": "int", "bool": "boolean", "float": "double",
               "bytes": "base64", "list": "array", "map": "struct"}


def json_value(value, kind):
    """Argument for the encrypted channel, which uses JSON instead of XML."""
    if kind == "list":
        value = [json_value(v, "str") for v in value]
    if kind == "map":
        value = {k: json_value(v, "str") for k, v in value.items()}
    return {"type": _JSON_TYPES[kind], "value": value}


def parse_json(node):
    kind, value = node["type"], node.get("value")
    if kind == "base64":
        return base64.b64decode(value)
    if kind == "array":
        return [parse_json(v) for v in value or []]
    if kind == "struct":
        return {k: parse_json(v) for k, v in (value or {}).items()}
    return value


def parse_value(el):
    """XML-RPC <value> to Python."""
    kids = list(el)
    if not kids:
        return el.text or ""
    tag = kids[0].tag.rsplit("}", 1)[-1]
    text = kids[0].text or ""
    if tag in ("int", "i4"):
        return int(text)
    if tag == "boolean":
        return text == "1"
    if tag == "base64":
        return base64.b64decode(text)
    if tag == "string":
        return text
    if tag == "double":
        return float(text)
    if tag == "nil":
        return None
    if tag == "array":
        return [parse_value(v) for v in kids[0].iterfind("{*}data/{*}value")]
    if tag == "struct":
        return {m.findtext("{*}name"): parse_value(m.find("{*}value"))
                for m in kids[0].iterfind("{*}member")}
    raise FahError(f"unexpected RPC value type {tag}")


class Session:
    """One authenticated session. Use as a context manager."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.ws = None
        self.rpc_jid = None
        self.account = {}
        self.channel = None
        self.info = {}

    def _settings(self):
        try:
            with urllib.request.urlopen(self.cfg.host + "/settings.json", timeout=self.cfg.timeout) as r:
                return json.loads(r.read())
        except (OSError, ValueError) as e:
            raise FahError(f"cannot read settings.json from {self.cfg.host}: {e}") from None

    def _open_socket(self):
        from websockets.exceptions import WebSocketException
        from websockets.sync.client import connect
        # Firmware 3.5.3 answers 502 on wss://, only ws:// works. SCRAM never sends the password,
        # but the configuration crosses the LAN unencrypted.
        url = f"ws://{urlsplit(self.cfg.host).netloc}/xmpp-websocket/"
        try:
            return connect(url, subprotocols=["xmpp"], max_size=64 * 1024 * 1024,
                           open_timeout=self.cfg.timeout, proxy=None)
        except (OSError, WebSocketException) as e:
            raise FahError(f"cannot open {url}: {e}") from None

    def _wait(self, pattern, timeout=None):
        from websockets.exceptions import WebSocketException
        while True:
            try:
                msg = self.ws.recv(timeout=timeout or self.cfg.timeout)
            except TimeoutError:
                raise FahError("the SysAP did not answer in time") from None
            except WebSocketException as e:
                raise FahError(f"the SysAP closed the connection: {e}") from None
            if isinstance(msg, bytes):
                msg = msg.decode()
            if "<failure" in msg:
                raise FahAuthError("login rejected: wrong user or password")
            if re.search(pattern, msg):
                return msg

    @staticmethod
    def _sasl_text(msg, tag):
        m = re.search(rf"<{tag}\b[^>]*>([^<]+)</{tag}>", msg)
        return base64.b64decode(m.group(1)).decode() if m else ""

    def __enter__(self):
        settings = self._settings()
        user = next((u for u in settings.get("users", [])
                     if u.get("name", "").casefold() == self.cfg.user.casefold()), None)
        if user is None:
            raise FahAuthError(f"user {self.cfg.user!r} does not exist on the SysAP")
        self.account = user
        flags = settings.get("flags", {})
        self.info = {"name": flags.get("name"), "firmware": flags.get("version"),
                     "serial": flags.get("serialNumber"), "user": user["name"],
                     "role": user.get("role"), "permissions": user.get("permissions", [])}
        self.rpc_jid = settings.get("rpcJid", f"mrha@{DOMAIN}/rpc")
        self.ws = self._open_socket()
        try:
            self._login(user["jid"].split("@")[0])
        except BaseException:
            self.close()
            raise
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        if self.ws:
            self.ws.close()
            self.ws = None

    def _login(self, username):
        stream = f'<open xmlns="{NS_FRAMING}" to="{DOMAIN}" version="1.0"/>'
        self.ws.send(stream)
        features = self._wait(r"<mechanism")
        offered = re.findall(r"<mechanism[^>]*>([^<]+)</mechanism>", features)
        mechanism = next((m for m in HASHES if m in offered), None)
        if not mechanism:
            raise FahAuthError(f"no supported login method, the SysAP offers {offered}")
        scram = Scram(mechanism, username, self.cfg.password)
        first = base64.b64encode(scram.first().encode()).decode()
        self.ws.send(f'<auth xmlns="{NS_SASL}" mechanism="{mechanism}">{first}</auth>')
        server_first = self._sasl_text(self._wait(r"<challenge"), "challenge")
        final = base64.b64encode(scram.final(server_first).encode()).decode()
        self.ws.send(f'<response xmlns="{NS_SASL}">{final}</response>')
        scram.verify(self._sasl_text(self._wait(r"<success"), "success"))

        self.ws.send(stream)
        self._wait(r"urn:ietf:params:xml:ns:xmpp-bind")
        self.ws.send("<iq xmlns='jabber:client' type='set' id='bind_1'>"
                     "<bind xmlns='urn:ietf:params:xml:ns:xmpp-bind'>"
                     f"<resource>mcp-{uuid.uuid4().hex[:6]}</resource></bind></iq>")
        self._wait(r"\bid=['\"]bind_1['\"]")
        self.ws.send(f"<iq xmlns='jabber:client' to='{DOMAIN}' type='set' id='sess_1'>"
                     "<session xmlns='urn:ietf:params:xml:ns:xmpp-session'/></iq>")
        self._wait(r"\bid=['\"]sess_1['\"]")

    def _open_channel(self):
        from .secure import Channel
        auth = self.account["authmethods"]["SCRAM-SHA-256"]
        encode = lambda data: rpc_value(base64.b64encode(data).decode(), "bytes")  # noqa: E731
        return Channel(
            exchange=lambda jid, key: self._rpc("RemoteInterface.cryptExchangeLocalKeys2", [
                rpc_value(jid, "str"), encode(key), rpc_value("SCRAM-SHA-256", "str"),
                rpc_value(0, "int")]),
            send=lambda data: self._rpc("RemoteInterface.cryptMessage", [encode(data)]),
            wait=lambda iq: self._answer(iq, "encrypted call", 180),
            scram=Scram("SCRAM-SHA-256", self.account["jid"], self.cfg.password),
            jid=self.account["jid"], password=self.cfg.password, salt=auth["salt"],
            iterations=int(auth["iterations"]))

    def call(self, method, *params, timeout=90):
        check_args(method, params)
        types = CALLS[method]["params"]
        if method.startswith("RemoteAsyncInterface."):  # answered only on the encrypted channel
            from .secure import SecureError
            try:
                self.channel = self.channel or self._open_channel()
                return parse_json(self.channel.call(
                    method, [json_value(p, t) for p, t in zip(params, types)]))
            except SecureError as e:
                raise FahError(f"{method}: {e}") from None
        return self._rpc("RemoteInterface." + method,
                         [rpc_value(p, t) for p, t in zip(params, types)], timeout)

    def order(self, method, *params):
        """call() for changes: raise with the reason from the SysAP's log if it refuses."""
        result = self.call(method, *params)
        refused = result is False or result == "" or (
            isinstance(result, int) and result < 0) or (
            result is None and CALLS[method]["returns"] is not None)
        if refused:
            reasons = self.log_lines(r"\b(EE|WW)\b", seconds=4)
            raise FahError(f"the SysAP refused {method} (answer {result!r}): "
                           + ("; ".join(reasons[:3]) or "no reason in its log"))
        return result

    def log_lines(self, pattern="", seconds=None, limit=200):
        """Lines of the SysAP log, newest first; seconds counts back from the newest line."""
        out, newest = [], None
        for line in (self.call("getLogfile") or "").splitlines():
            stamp = _LOG_TIME.search(line)
            if stamp and seconds is not None:
                now = sum(int(x) * f for x, f in zip(stamp.groups(), (3600, 60, 1)))
                newest = now if newest is None else newest
                if (newest - now) % 86400 > seconds:
                    break
            if re.search(pattern, line, re.I):
                out.append(re.sub(r"\s+", " ", line))
                if len(out) >= limit:
                    break
        return out

    def _rpc(self, method, values, timeout=90):
        iq = "rpc_" + uuid.uuid4().hex[:8]
        body = "".join(f"<param>{v}</param>" for v in values)
        self.ws.send(f"<iq xmlns='jabber:client' type='set' to='{self.rpc_jid}' id='{iq}'>"
                     f"<query xmlns='jabber:iq:rpc'><methodCall><methodName>{method}</methodName>"
                     f"<params>{body}</params></methodCall></query></iq>")
        return self._answer(iq, method, timeout)

    def _answer(self, iq, method, timeout):
        root = ET.fromstring(self._wait(rf"\bid=['\"]{iq}['\"]", timeout))
        if root.get("type") == "error" or root.find(".//{*}fault") is not None:
            raise FahError(f"{method} failed: {ET.tostring(root, encoding='unicode')[:300]}")
        value = root.find(".//{*}param/{*}value")
        return None if value is None else parse_value(value)

    def get_all(self):
        """The complete project as XML text."""
        data = self.call("getAll", "en", 2, 0, 0)
        if not data:
            raise FahError("getAll returned nothing")
        if isinstance(data, bytes):
            if not data.lstrip().startswith(b"<"):
                try:
                    data = zlib.decompress(data)
                except zlib.error:
                    raise FahError("getAll returned an unknown binary format") from None
            data = data.decode()
        return data
