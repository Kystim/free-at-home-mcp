"""Live changes: the SysAP pushes every changed value to clients that announce this feature."""

import re
import time
from datetime import datetime
from xml.etree import ElementTree as ET
from xml.sax.saxutils import quoteattr

from . import views
from .model import NAMES, hex4, parse
from .sysap import FahError

UPDATE = "http://abb.com/protocol/update"
CAPS = "http://jabber.org/protocol/caps"
DISCO = "http://jabber.org/protocol/disco#info"


def subscribe(session):
    session.ws.send(f"<presence xmlns='jabber:client' to='{session.rpc_jid}' type='subscribe'/>")
    session.ws.send(f"<presence xmlns='jabber:client'><c xmlns='{CAPS}' ver='1.0' "
                    "node='http://gonicus.de/caps'/></presence>")


def answer_disco(session, message):
    """The server asks what we support before it sends anything."""
    root = ET.fromstring(message)
    session.ws.send(f"<iq xmlns='jabber:client' type='result' id={quoteattr(root.get('id'))} "
                    f"to={quoteattr(root.get('from'))}><query xmlns='{DISCO}'>"
                    "<identity category='client' type='pc' name='mcp'/>"
                    f"<feature var='{UPDATE}'/><feature var='{UPDATE}+notify'/></query></iq>")


def changed_values(project, xml):
    """[(address, data point name, value)] of one update."""
    out = []
    for device in parse(xml).iterfind("devices/device"):
        serial = device.get("serialNumber")
        for ch in device.iterfind("channels/channel"):
            address = f"{serial}/{ch.get('i')}"
            for dp in ch.iter("dataPoint"):
                if dp.find("value") is not None:
                    pairing = hex4(dp.get("pairingId") or "0")
                    out.append((address, pairing, project.pairing_names.get(pairing)
                                or NAMES.get(hex4(dp.get("nameId")), pairing), dp.findtext("value")))
    return out


def watch(session, project, seconds, query="", limit=300):
    from websockets.exceptions import WebSocketException
    words, out, end = query.casefold().split(), [], time.monotonic() + seconds
    subscribe(session)
    while (left := end - time.monotonic()) > 0 and len(out) < limit:
        try:
            message = session.ws.recv(timeout=left)
        except TimeoutError:
            break
        except WebSocketException as e:
            raise FahError(f"the SysAP closed the connection: {e}") from None
        message = message.decode() if isinstance(message, bytes) else message
        if DISCO in message and re.search(r"type=['\"]get", message):
            answer_disco(session, message)
        elif UPDATE in message:
            for data in ET.fromstring(message).iter(f"{{{UPDATE}}}data"):
                for address, pairing, name, value in changed_values(project, data.text or "<x/>"):
                    entry = {"time": datetime.now().strftime("%H:%M:%S"), "channel": address,
                             "info": views.label(project, address), "pairing": pairing,
                             "name": name, "value": value}
                    text = " ".join(str(v) for v in entry.values()).casefold()
                    if all(w in text for w in words):
                        out.append(entry)
    return out
