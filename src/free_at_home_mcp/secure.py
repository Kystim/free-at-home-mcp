"""The encrypted channel of the SysAP, needed for the RemoteAsyncInterface calls.

Everything travels as base64 blobs in the plain calls cryptExchangeLocalKeys2 and cryptMessage:
1. exchange public keys, each side proves with a MAC that it knows the password hash,
2. open a session, 3. log in again with SCRAM inside the channel, 4. send RPC calls.

Protocol learned from github.com/jheling/freeathome.
"""

import base64
import hashlib
import hmac
import json
import os
import struct
import zlib

from nacl.bindings import (crypto_box_afternm, crypto_box_beforenm, crypto_box_keypair,
                           crypto_box_open_afternm)
from nacl.encoding import RawEncoder
from nacl.exceptions import CryptoError
from nacl.hash import generichash

NEW_SESSION, NEW_SESSION_RESULT, RPC_CALL, RPC_RESULT = 1, 2, 5, 6
LOGIN, CHALLENGE, RESPONSE, SUCCESS, DELAYED = 12, 13, 14, 15, 20
TO_SERVER, TO_CLIENT, ERROR = 64, 65, 100
KEY_EXCHANGE_OK = (0, 25)


class SecureError(RuntimeError):
    """The encrypted channel failed."""


def poly1305(message, key):
    r = int.from_bytes(key[:16], "little") & 0x0ffffffc0ffffffc0ffffffc0fffffff
    total = 0
    for i in range(0, len(message), 16):
        total = (total + int.from_bytes(message[i:i + 16] + b"\1", "little")) * r % (2**130 - 5)
    return ((total + int.from_bytes(key[16:32], "little")) % 2**128).to_bytes(16, "little")


def text(value):
    raw = value.encode()
    return struct.pack("<I", len(raw)) + raw


class Reader:
    def __init__(self, data):
        self.data, self.pos = bytes(data), 0

    def take(self, count):
        if count > len(self.data) - self.pos:
            raise SecureError("truncated message")
        self.pos += count
        return self.data[self.pos - count:self.pos]

    def u8(self):
        return self.take(1)[0]

    def u16(self):
        return int.from_bytes(self.take(2), "little")

    def u32(self):
        return int.from_bytes(self.take(4), "little")

    def blob(self):
        return self.take(self.u32())

    def rest(self):
        return self.take(len(self.data) - self.pos)


class Channel:
    """exchange(jid, key) and send(blob) are the two plain calls, wait(id) returns the late answer
    of a slow call. All three return bytes."""

    def __init__(self, exchange, send, wait, scram, jid, password, salt, iterations):
        self.send_raw, self.wait = send, wait
        self.counter = 1
        self.has_keys = False
        shared = hashlib.pbkdf2_hmac("sha256", password.encode(), base64.b64decode(salt), iterations)
        public, secret = crypto_box_keypair()
        seed = os.urandom(16)
        mac_key = generichash(shared, key=seed, encoder=RawEncoder)
        reply = Reader(exchange(jid, public + seed + poly1305(public, mac_key)))
        if reply.u32() != 2:
            raise SecureError("unknown key exchange version")
        code = reply.u32()
        if code not in KEY_EXCHANGE_OK:
            raise SecureError(f"key exchange refused, code {code}")
        seed, tag = reply.take(16), reply.take(16)
        expected = poly1305(reply.data[reply.pos:], generichash(shared, key=seed, encoder=RawEncoder))
        if not hmac.compare_digest(tag, expected):
            raise SecureError("the SysAP could not prove that it knows the password")
        key_id = reply.blob().decode()
        reply.blob()
        self.shared = crypto_box_beforenm(reply.take(32), secret)

        hello = struct.pack("<BIB", NEW_SESSION, 1, 0) + text(key_id)
        reply = Reader(self.send_raw(hello))
        kind, code = reply.u8(), reply.u32()
        if kind != NEW_SESSION_RESULT or code:
            raise SecureError(f"no session, message {kind} code {code}")
        reply.u32()
        self.session, self.prefix = reply.blob(), reply.take(8)

        first = scram.first()
        challenge = self.request(bytes([LOGIN]) + text("SCRAM-SHA-256") + text(first), CHALLENGE)
        final = scram.final(challenge.blob().decode())
        scram.verify(self.request(bytes([RESPONSE]) + text(final), SUCCESS).blob().decode())

    def _open(self, reply, nonce):
        reply = Reader(reply)
        kind = reply.u8()
        if kind != TO_CLIENT:
            raise SecureError(f"unexpected reply {kind}: {reply.rest()[:80]!r}")
        flags = reply.u8()
        try:
            inner = Reader(crypto_box_open_afternm(reply.blob(), nonce, self.shared))
        except CryptoError:
            raise SecureError("cannot decrypt the reply") from None
        if flags & 2:  # keys for encrypted events, not used: the plain events work too
            inner.take(32)
            for _ in range(inner.u16()):
                inner.blob()
                inner.take(8)
            self.has_keys = True
        return inner

    def request(self, payload, *expected):
        """Send one encrypted message and return the Reader behind the message type."""
        nonce = self.prefix + struct.pack("<II", self.counter, 0) + os.urandom(8)
        self.counter += 1
        reply_nonce = os.urandom(24)
        box = crypto_box_afternm(reply_nonce + payload, nonce, self.shared)
        inner = self._open(self.send_raw(
            struct.pack("<BB", TO_SERVER, 0 if self.has_keys else 2)
            + struct.pack("<I", len(self.session)) + self.session
            + nonce + struct.pack("<I", 24 + 16 + len(payload)) + box), reply_nonce)
        self.kind = inner.u8()
        if self.kind not in expected:
            raise SecureError(f"expected message {expected}, got {self.kind}: {inner.rest()[:120]!r}")
        return inner

    def call(self, method, values):
        """values: list of {"type", "value"}. Returns the same kind of dict."""
        body = json.dumps({"method": method, "params": values})
        answer = self.request(bytes([RPC_CALL]) + text(body), RPC_RESULT, DELAYED)
        status = answer.u32()
        if not status and self.kind == DELAYED:
            nonce = answer.take(24)
            answer = self._open(self.wait(answer.blob().decode()), nonce)
            kind = answer.u8()
            if kind != RPC_RESULT:
                raise SecureError(f"expected message {RPC_RESULT}, got {kind}: {answer.rest()[:120]!r}")
            status = answer.u32()
        if status:
            raise SecureError(f"{method} failed, code {status}: {answer.rest()[:200]!r}")
        answer.take(4)  # uncompressed length
        return json.loads(zlib.decompress(answer.rest()))
