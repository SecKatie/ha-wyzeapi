# SPDX-FileCopyrightText: 2026 shatteredeagle
#
# SPDX-License-Identifier: Apache-2.0

"""Local (LAN) light control for the Wyze Bulb Cam (HL_BC), pure Python.

The Wyze cloud accepts light commands for this camera but the light does not move
(ha-wyzeapi issue #988); the Wyze app talks to the camera directly over TUTK. This module speaks that protocol itself: TUTK discovery/session framing
(IOTC and CC51), a hand-rolled DTLS 1.2 client (TLS_ECDHE_PSK_WITH_CHACHA20_POLY1305_SHA256),
AV login, the K-auth XXTEA challenge and the HL light ioctrl (10788 read, 10790 write).

Only stdlib + `cryptography` are needed. No Wyze cloud call is ever made. Camera identity
(uid, enr, mac, ip) comes from the camera object ha-wyzeapi already loaded.

Files (outside the integration folder so HACS updates keep them):
  <config>/wyze_local/<mac>.conf   created here, mode 0600; caches the camera's UDP port in `host`.

Environment knobs:
  WYZE_LOCAL_NO_ROUTE=1   skip the host-route fix (single-NIC hosts)
  WYZE_LOCAL_DIR          conf directory when no `hass` is passed
  WYZE_LOCAL_SWEEP_SEC    port-sweep budget in seconds (default 120)
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import logging
import os
import select
import socket
import struct
import time
from typing import Any

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, x25519
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

_LOGGER = logging.getLogger(__name__)
M32 = 0xFFFFFFFF


def log(*a):
    _LOGGER.debug(" ".join(str(x) for x in a))


vlog = log


class DiscoveryTimeout(TimeoutError):
    """The camera did not answer on the tried UDP port (stale port or unreachable)."""


# --------------------------------------------------------------------------
# TUTK "TransCode" obfuscation (pkg/tutk/crypto.go)
# --------------------------------------------------------------------------
CHARLIE = b"Charlie is the designer of P2P!!"
P16 = [11, 9, 8, 15, 13, 10, 12, 14, 2, 1, 5, 0, 6, 4, 7, 3]
P8 = [7, 4, 3, 2, 1, 6, 5, 0]
P4 = [2, 3, 0, 1]
P2 = [1, 0]


def _swap(src: bytes, n: int) -> bytes:
    perm = {16: P16, 8: P8, 4: P4, 2: P2}.get(n)
    if perm is None:
        return bytes(src[:n])
    return bytes(src[perm[i]] for i in range(n))


def _rotl(x, k):
    k %= 32
    return ((x << k) | (x >> (32 - k))) & M32 if k else x


def _rev_partial(src: bytes) -> bytes:
    out = bytearray()
    n = len(src)
    pos = 0
    while n >= 16:
        blk = src[pos : pos + 16]
        tmp = bytearray(16)
        for i in range(0, 16, 4):
            x = struct.unpack_from("<I", blk, i)[0]
            struct.pack_into("<I", tmp, i, _rotl(x, i + 3))
        d = _swap(bytes(tmp), 16)
        t = bytes(d[i] ^ CHARLIE[i] for i in range(16))
        o = bytearray(16)
        for i in range(0, 16, 4):
            x = struct.unpack_from("<I", t, i)[0]
            struct.pack_into("<I", o, i, _rotl(x, i + 1))
        out += o
        pos += 16
        n -= 16
    if n:
        t = _swap(src[pos : pos + n], n)
        out += bytes(t[i] ^ CHARLIE[i] for i in range(n))
    return bytes(out)


def _fwd_partial(src: bytes) -> bytes:
    out = bytearray()
    n = len(src)
    pos = 0
    while n >= 16:
        blk = src[pos : pos + 16]
        tmp = bytearray(16)
        for i in range(0, 16, 4):
            x = struct.unpack_from("<I", blk, i)[0]
            struct.pack_into("<I", tmp, i, _rotl(x, -i - 1))
        d = bytes(tmp[i] ^ CHARLIE[i] for i in range(16))
        t = _swap(d, 16)
        o = bytearray(16)
        for i in range(0, 16, 4):
            x = struct.unpack_from("<I", t, i)[0]
            struct.pack_into("<I", o, i, _rotl(x, -i - 3))
        out += o
        pos += 16
        n -= 16
    if n:
        t = bytes(src[pos + i] ^ CHARLIE[i] for i in range(n))
        out += _swap(t, n)
    return bytes(out)


def transcode(src: bytes) -> bytes:
    if len(src) < 16:
        return _fwd_partial(src)
    dst = bytearray(_fwd_partial(src[:16]))
    if len(src) > 16:
        if src[3] & 1:
            rem = len(src) - 16
            enc = min(rem, 48)
            dst += _fwd_partial(src[16 : 16 + enc])
            if rem > 48:
                dst += src[64:]
        else:
            dst += _fwd_partial(src[16:])
    return bytes(dst)


def rtranscode(src: bytes) -> bytes:
    if len(src) < 16:
        return _rev_partial(src)
    dst = bytearray(_rev_partial(src[:16]))
    if len(src) > 16:
        if dst[3] & 1:
            rem = len(src) - 16
            dec = min(rem, 48)
            dst += _rev_partial(src[16 : 16 + dec])
            if rem > 48:
                dst += src[64:]
        else:
            dst += _rev_partial(src[16:])
    return bytes(dst)


# --------------------------------------------------------------------------
# Auth helpers (pkg/tutk/dtls/auth.go, XXTEA)
# --------------------------------------------------------------------------
def calc_auth_key(enr: str, mac: str) -> bytes:
    h = hashlib.sha256((enr + mac.upper()).encode()).digest()

    b = base64.b64encode(h[:6]).decode()
    return b.replace("+", "Z").replace("/", "9").replace("=", "A").encode()


def derive_psk(enr: str) -> bytes:
    h = hashlib.sha256(enr.encode()).digest()
    n = 32
    for i in range(32):
        if h[i] == 0:
            n = i
            break
    return h[:n] + b"\x00" * (32 - n)


DELTA = 0x9E3779B9


def xxtea_dec(data: bytes, key: bytes) -> bytes:
    if len(data) < 8 or len(key) < 16:
        return b""
    k = struct.unpack("<4I", key[:16])
    n = max(len(data) // 4, 2)
    v = [0] * n
    for i in range(len(data) // 4):
        v[i] = struct.unpack_from("<I", data, i * 4)[0]
    rounds = 6 + 52 // n
    s = (rounds * DELTA) & M32
    y = v[0]

    def mx(s, y, z, p, e):
        a = ((z >> 5) ^ ((y << 2) & M32)) + ((y >> 3) ^ ((z << 4) & M32))
        b = (s ^ y) + (k[(p & 3) ^ e] ^ z)
        return (a ^ b) & M32

    while rounds > 0:
        e = (s >> 2) & 3
        for p in range(n - 1, 0, -1):
            z = v[p - 1]
            v[p] = (v[p] - mx(s, y, z, p, e)) & M32
            y = v[p]
        z = v[n - 1]
        v[0] = (v[0] - mx(s, y, z, 0, e)) & M32
        y = v[0]
        s = (s - DELTA) & M32
        rounds -= 1
    return b"".join(struct.pack("<I", x) for x in v)[: len(data)]


def challenge_response(challenge: bytes, enr: str, status: int) -> bytes:
    e = enr.encode()
    if status == 1:
        key = b"FFFFFFFFFFFFFFFF"
    elif status == 3:
        key = e[:16].ljust(16, b"\0")
    elif status == 6:
        if len(e) >= 16:
            challenge = xxtea_dec(challenge, e[:16])
        if len(e) >= 32:
            key = e[16:32]
        elif len(e) > 16:
            key = e[16:].ljust(16, b"\0")
        else:
            key = b"FFFFFFFFFFFFFFFF"
    else:
        key = b"FFFFFFFFFFFFFFFF"
    return xxtea_dec(challenge, key)


# --------------------------------------------------------------------------
# Minimal DTLS 1.2 client: TLS_ECDHE_PSK_WITH_CHACHA20_POLY1305_SHA256
# --------------------------------------------------------------------------
CT_CCS, CT_ALERT, CT_HS, CT_APP = 20, 21, 22, 23
HS_CH, HS_SH, HS_HVR, HS_SKE, HS_SHD, HS_CKE, HS_FIN = 1, 2, 3, 12, 14, 16, 20
VER = b"\xfe\xfd"


def prf(secret: bytes, label: bytes, seed: bytes, n: int) -> bytes:
    seed = label + seed
    a = seed
    out = b""
    while len(out) < n:
        a = hmac.new(secret, a, hashlib.sha256).digest()
        out += hmac.new(secret, a + seed, hashlib.sha256).digest()
    return out[:n]


class DTLSError(Exception):
    pass


class DTLSClient:
    """send(datagram) / recv(timeout)->datagram|None are the transport."""

    def __init__(self, send, recv, psk: bytes, identity: bytes, extra_suites=False):
        self.send, self.recv = send, recv
        self.psk, self.identity = psk, identity
        self.extra_suites = extra_suites
        self.epoch_tx = 0
        self.seq_tx = {0: 0, 1: 0}
        self.msg_seq = 0
        self.transcript = b""
        self.aead_tx: ChaCha20Poly1305 | None = None
        self.aead_rx: ChaCha20Poly1305 | None = None
        self.iv_tx = self.iv_rx = b"\0" * 12
        self.rx_seen = set()
        self.app_q = []
        self.done = False

    # -- record layer
    def _rec(self, ct: int, body: bytes, epoch: int) -> bytes:
        seq = self.seq_tx[epoch]
        self.seq_tx[epoch] += 1
        hdr_epoch_seq = struct.pack(">H", epoch) + seq.to_bytes(6, "big")
        if epoch == 1:
            nonce = bytes(
                a ^ b for a, b in zip(self.iv_tx, b"\0\0\0\0" + hdr_epoch_seq)
            )
            aad = hdr_epoch_seq + bytes([ct]) + VER + struct.pack(">H", len(body))
            assert self.aead_tx is not None
            body = self.aead_tx.encrypt(nonce, body, aad)
        return bytes([ct]) + VER + hdr_epoch_seq + struct.pack(">H", len(body)) + body

    def _hs(self, typ: int, body: bytes, record=True) -> bytes:
        msg = (
            bytes([typ])
            + len(body).to_bytes(3, "big")
            + struct.pack(">H", self.msg_seq)
            + b"\0\0\0"
            + len(body).to_bytes(3, "big")
            + body
        )
        self.msg_seq += 1
        self.transcript += msg
        return msg

    def _parse_records(self, dg: bytes):
        out = []
        i = 0
        while i + 13 <= len(dg):
            ct = dg[i]
            epoch = struct.unpack(">H", dg[i + 3 : i + 5])[0]
            seqb = dg[i + 5 : i + 11]
            ln = struct.unpack(">H", dg[i + 11 : i + 13])[0]
            body = dg[i + 13 : i + 13 + ln]
            if len(body) < ln:
                break
            i += 13 + ln
            if epoch == 1:
                if self.aead_rx is None:
                    continue
                nonce = bytes(
                    a ^ b
                    for a, b in zip(
                        self.iv_rx, b"\0\0\0\0" + dg[i - ln - 10 : i - ln - 8] + seqb
                    )
                )
                aad = (
                    dg[i - ln - 10 : i - ln - 8]
                    + seqb
                    + bytes([ct])
                    + VER
                    + struct.pack(">H", ln - 16)
                )
                try:
                    body = self.aead_rx.decrypt(nonce, body, aad)
                except Exception:
                    vlog("[dtls] decrypt fail seq", int.from_bytes(seqb, "big"))
                    continue
            out.append((ct, epoch, int.from_bytes(seqb, "big"), body))
        return out

    # -- handshake
    def _client_hello(self, cookie: bytes) -> bytes:
        self.client_random = os.urandom(32)
        suites = [0xCCAC]
        if self.extra_suites:  # mimic pion default offer
            suites = [
                0xCCAC,
                0xC02B,
                0xC02F,
                0xCCA9,
                0xCCA8,
                0xC00A,
                0xC014,
                0xC0A8,
                0xC0A9,
            ]
        ext = b""
        groups = [0x001D, 0x0017, 0x0018]
        g = b"".join(struct.pack(">H", x) for x in groups)
        ext += struct.pack(">HH", 10, 2 + len(g)) + struct.pack(">H", len(g)) + g
        ext += struct.pack(">HH", 11, 2) + b"\x01\x00"
        sigs = b"\x04\x03\x08\x04\x04\x01\x05\x03\x08\x05\x05\x01\x08\x06\x06\x01"
        ext += (
            struct.pack(">HH", 13, 2 + len(sigs)) + struct.pack(">H", len(sigs)) + sigs
        )
        ext += struct.pack(">HH", 0xFF01, 1) + b"\x00"
        body = VER + self.client_random + b"\x00" + bytes([len(cookie)]) + cookie
        body += struct.pack(">H", 2 * len(suites)) + b"".join(
            struct.pack(">H", s) for s in suites
        )
        body += b"\x01\x00" + struct.pack(">H", len(ext)) + ext
        return body

    def handshake(self, timeout=6.0):
        deadline = time.time() + timeout
        cookie = b""
        flight = self._rec(CT_HS, self._hs(HS_CH, self._client_hello(cookie)), 0)
        self.send(flight)
        sh = ske = shd = None
        frags: dict[tuple, Any] = {}
        last_send = time.time()
        while shd is None:
            if time.time() > deadline:
                raise DTLSError("handshake timeout waiting for server flight")
            dg = self.recv(0.1)
            if dg is None:
                if time.time() - last_send > 0.4:
                    self.send(flight)
                    last_send = time.time()
                continue
            for ct, ep, seq, body in self._parse_records(dg):
                if ct == CT_ALERT:
                    raise DTLSError("alert from server: %r" % body[:2])
                if ct != CT_HS:
                    continue
                # a record may hold several handshake fragments
                j = 0
                while j + 12 <= len(body):
                    typ = body[j]
                    ln = int.from_bytes(body[j + 1 : j + 4], "big")
                    mseq = struct.unpack(">H", body[j + 4 : j + 6])[0]
                    off = int.from_bytes(body[j + 6 : j + 9], "big")
                    fl = int.from_bytes(body[j + 9 : j + 12], "big")
                    frag = body[j + 12 : j + 12 + fl]
                    j += 12 + fl
                    st = frags.setdefault((mseq, typ), [ln, {}])
                    st[1][off] = frag
                    got = b"".join(st[1][o] for o in sorted(st[1]))
                    if len(got) < ln:
                        continue
                    if (mseq, typ, "done") in frags:
                        continue
                    frags[(mseq, typ, "done")] = True
                    full = (
                        bytes([typ])
                        + ln.to_bytes(3, "big")
                        + struct.pack(">H", mseq)
                        + b"\0\0\0"
                        + ln.to_bytes(3, "big")
                        + got
                    )
                    if typ == HS_HVR:
                        cookie = got[3 : 3 + got[2]]
                        vlog("[dtls] HelloVerifyRequest, cookie", len(cookie))
                        self.transcript = b""
                        flight = self._rec(
                            CT_HS, self._hs(HS_CH, self._client_hello(cookie)), 0
                        )
                        self.send(flight)
                        last_send = time.time()
                    elif typ == HS_SH:
                        self.transcript += full
                        sh = got
                    elif typ == HS_SKE:
                        self.transcript += full
                        ske = got
                    elif typ == HS_SHD:
                        self.transcript += full
                        shd = got
        if sh is None or ske is None:
            raise DTLSError("incomplete server handshake")
        # ServerHello
        self.server_random = sh[2:34]
        sidlen = sh[34]
        suite = struct.unpack(">H", sh[35 + sidlen : 37 + sidlen])[0]
        log("[dtls] server chose suite 0x%04x" % suite)
        if suite != 0xCCAC:
            raise DTLSError("unexpected suite 0x%04x" % suite)
        # ServerKeyExchange: hint, curve params
        hl = struct.unpack(">H", ske[:2])[0]
        hint = ske[2 : 2 + hl]
        p = 2 + hl
        if ske[p] != 3:
            raise DTLSError("not a named curve")
        curve = struct.unpack(">H", ske[p + 1 : p + 3])[0]
        pl = ske[p + 3]
        peer = ske[p + 4 : p + 4 + pl]
        vlog("[dtls] hint=%r curve=0x%04x" % (hint, curve))
        if curve == 0x001D:
            priv = x25519.X25519PrivateKey.generate()
            pub = priv.public_key().public_bytes(
                serialization.Encoding.Raw, serialization.PublicFormat.Raw
            )
            shared = priv.exchange(x25519.X25519PublicKey.from_public_bytes(peer))
        elif curve in (0x0017, 0x0018):
            c = ec.SECP256R1() if curve == 0x0017 else ec.SECP384R1()
            priv = ec.generate_private_key(c)
            pub = priv.public_key().public_bytes(
                serialization.Encoding.X962,
                serialization.PublicFormat.UncompressedPoint,
            )
            shared = priv.exchange(
                ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(c, peer)
            )
        else:
            raise DTLSError("unsupported curve 0x%04x" % curve)
        pre = (
            struct.pack(">H", len(shared))
            + shared
            + struct.pack(">H", len(self.psk))
            + self.psk
        )
        seed = self.client_random + self.server_random
        master = prf(pre, b"master secret", seed, 48)
        kb = prf(
            master,
            b"key expansion",
            self.server_random + self.client_random,
            2 * 32 + 2 * 12,
        )
        ck, sk, civ, siv = kb[:32], kb[32:64], kb[64:76], kb[76:88]
        self.aead_tx, self.iv_tx = ChaCha20Poly1305(ck), civ
        self.aead_rx, self.iv_rx = ChaCha20Poly1305(sk), siv
        cke = (
            struct.pack(">H", len(self.identity))
            + self.identity
            + bytes([len(pub)])
            + pub
        )
        r1 = self._rec(CT_HS, self._hs(HS_CKE, cke), 0)
        r2 = self._rec(CT_CCS, b"\x01", 0)
        verify = prf(
            master, b"client finished", hashlib.sha256(self.transcript).digest(), 12
        )
        fin = self._hs(HS_FIN, verify)
        r3 = self._rec(CT_HS, fin, 1)
        flight = r1 + r2 + r3
        self.send(flight)
        last_send = time.time()
        # server CCS + Finished
        while True:
            if time.time() > deadline + 4:
                raise DTLSError("handshake timeout waiting for server Finished")
            dg = self.recv(0.1)
            if dg is None:
                if time.time() - last_send > 0.4:
                    self.send(flight)
                    last_send = time.time()
                continue
            for ct, ep, seq, body in self._parse_records(dg):
                if ct == CT_ALERT:
                    raise DTLSError("alert after CKE: %r" % body[:2])
                if ct == CT_HS and ep == 1 and body[:1] == bytes([HS_FIN]):
                    exp = prf(
                        master,
                        b"server finished",
                        hashlib.sha256(self.transcript).digest(),
                        12,
                    )
                    if body[12:24] != exp:
                        raise DTLSError("server Finished mismatch")
                    self.done = True
                    log("[dtls] handshake complete (server Finished verified)")
                    return
                if ct == CT_APP and ep == 1:
                    self.app_q.append(body)

    # -- application data
    def write(self, data: bytes):
        self.send(self._rec(CT_APP, data, 1))

    def read(self, timeout):
        if self.app_q:
            return self.app_q.pop(0)
        dg = self.recv(timeout)
        if dg is None:
            return None
        for ct, ep, seq, body in self._parse_records(dg):
            if ct == CT_APP and ep == 1:
                self.app_q.append(body)
            elif ct == CT_ALERT:
                raise DTLSError("alert: %r" % body[:2])
        return self.app_q.pop(0) if self.app_q else None


# --------------------------------------------------------------------------
# TUTK session (discovery, framing) + AV login + K-auth + HL (conn_dtls.go, client.go)
# --------------------------------------------------------------------------
MAGIC_CC51 = b"\x51\xcc"
PORT_CC51 = 46656
PORT_LAN = 32761
PROTO = 0x000C
CAPS = 0x001F07FB


class Camera:
    def __init__(self, host, port, uid, enr, mac):
        self.ip, self.port = host, port
        self.uid, self.enr, self.mac = uid, enr, mac
        self.authkey = calc_auth_key(enr, mac)
        self.psk = derive_psk(enr)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("", 0))
        self.addr = (host, port)
        self.sid = struct.pack("<Q", time.time_ns() & 0xFFFFFFFFFFFFFFFF)
        self.is_cc51 = False
        self.ticket = 0
        self.seq = 0
        self.kaseq = 0
        self.av_seq = 0
        self.seq_cmd = 0
        self.ack_flags = 0
        self.rx_start = 0xFFFF
        self.rx_end = 0xFFFF
        self.rx_init = False
        self.dq = []  # dtls datagrams for channel 0
        self.dtls: Any = None  # DTLSClient once the handshake starts

    # ---- packet builders
    def msg_disco(self, stage):
        b = bytearray(88)
        b[0:4] = b"\x04\x02\x1a\x02"
        struct.pack_into("<H", b, 4, 72)
        struct.pack_into("<H", b, 8, 0x0601)
        struct.pack_into("<H", b, 10, 0x0021)
        body = 16
        b[body : body + len(self.uid[:20])] = self.uid.encode()[:20]
        b[body + 36 : body + 40] = b"\x01\x01\x02\x04"
        b[body + 40 : body + 48] = self.sid
        b[body + 48] = stage
        if stage == 1:
            b[body + 58 : body + 58 + len(self.authkey)] = self.authkey
        return bytes(b)

    def _hmac(self, data):
        return hmac.new(self.uid.encode() + self.authkey, data, hashlib.sha1).digest()

    def msg_disco_cc51(self, seq, ticket, resp=False):
        b = bytearray(52)
        b[0:2] = MAGIC_CC51
        struct.pack_into("<H", b, 4, 0x1002)
        struct.pack_into("<H", b, 6, 0x0028)
        if resp:
            struct.pack_into("<H", b, 8, 0xFFFF)
        struct.pack_into("<H", b, 12, seq)
        struct.pack_into("<H", b, 14, ticket)
        b[16:24] = self.sid
        b[24:28] = b"\x00\x08\x03\x04"
        b[28] = 0x1D
        b[32:52] = self._hmac(bytes(b[:32]))
        return bytes(b)

    def msg_session(self):
        b = bytearray(52)
        b[0:4] = b"\x04\x02\x1a\x02"
        struct.pack_into("<H", b, 4, 36)
        struct.pack_into("<H", b, 8, 0x0402)
        struct.pack_into("<H", b, 10, 0x0033)
        body = 16
        b[body : body + 20] = self.uid.encode()[:20].ljust(20, b"\0")
        b[body + 20 : body + 28] = self.sid
        struct.pack_into("<I", b, body + 32, int(time.time()) & M32)
        return bytes(b)

    def msg_tx_data(self, payload, ch):
        body = 12 + len(payload)
        b = bytearray(16 + body)
        b[0:4] = b"\x04\x02\x1a\x0b"
        struct.pack_into("<H", b, 4, body)
        struct.pack_into("<H", b, 6, self.seq)
        self.seq = (self.seq + 1) & 0xFFFF
        struct.pack_into("<H", b, 8, 0x0407)
        struct.pack_into("<H", b, 10, 0x0021)
        b[12:14] = self.sid[:2]
        b[14] = ch
        b[15] = 1
        struct.pack_into("<I", b, 16, 0x0C)
        b[20:28] = self.sid[:8]
        b[28:] = payload
        return bytes(b)

    def msg_tx_data_cc51(self, payload, ch):
        b = bytearray(28 + len(payload) + 20)
        b[0:2] = MAGIC_CC51
        struct.pack_into("<H", b, 4, 0x1502)
        struct.pack_into("<H", b, 6, 16 + len(payload) + 20)
        struct.pack_into("<H", b, 12, 0x0010 | (ch << 8))
        struct.pack_into("<H", b, 14, self.ticket)
        b[16:24] = self.sid
        struct.pack_into("<I", b, 24, 1)
        b[28 : 28 + len(payload)] = payload
        b[28 + len(payload) :] = self._hmac(bytes(b[:28]))
        return bytes(b)

    def msg_keepalive_cc51(self):
        self.kaseq += 2
        b = bytearray(48)
        b[0:2] = MAGIC_CC51
        struct.pack_into("<H", b, 4, 0x1202)
        struct.pack_into("<H", b, 6, 0x0024)
        struct.pack_into("<I", b, 16, self.kaseq)
        b[20:28] = self.sid
        b[28:48] = self._hmac(bytes(b[:28]))
        return bytes(b)

    def msg_keepalive(self, incoming):
        b = bytearray(24)
        b[0:4] = b"\x04\x02\x1a\x0a"
        struct.pack_into("<H", b, 4, 8)
        struct.pack_into("<H", b, 8, 0x0427)
        struct.pack_into("<H", b, 10, 0x0021)
        if len(incoming) >= 8:
            b[16:24] = incoming[:8]
        return bytes(b)

    # ---- raw socket
    def raw_write(self, data):
        self.sock.sendto(data if self.is_cc51 else transcode(data), self.addr)

    def raw_read(self, timeout):
        r, _, _ = select.select([self.sock], [], [], timeout)
        if not r:
            return None, None
        return self.sock.recvfrom(2048)

    # ---- discovery
    def discover(self, budget=5.0):
        pkt_iotc = transcode(self.msg_disco(1))
        pkt_cc51 = self.msg_disco_cc51(0, 0)
        addr_lan = (self.ip, PORT_LAN)
        addr_cc = (self.ip, PORT_CC51)
        deadline = time.time() + budget
        last_lan = 0
        while time.time() < deadline:
            self.sock.sendto(pkt_iotc, self.addr)
            if self.addr[1] != PORT_LAN and time.time() - last_lan > 1.5:
                self.sock.sendto(pkt_iotc, addr_lan)
                last_lan = time.time()
            self.sock.sendto(pkt_cc51, self.addr)
            if self.addr[1] != PORT_CC51:
                self.sock.sendto(pkt_cc51, addr_cc)
            data, addr = self.raw_read(0.1)
            if data is None or addr[0] != self.ip:
                continue
            if len(data) >= 52 and data[:2] == MAGIC_CC51:
                if struct.unpack_from("<H", data, 4)[0] == 0x1002:
                    self.addr, self.is_cc51 = addr, True
                    self.ticket = struct.unpack_from("<H", data, 14)[0]
                    if len(data) >= 24:
                        self.sid = data[16:24]
                    log("[tutk] CC51 discovery ok on port", addr[1])
                    return self._done_cc51()
                continue
            d = rtranscode(data)
            if len(d) >= 16 and struct.unpack_from("<H", d, 8)[0] == 0x0602:
                self.addr, self.is_cc51 = addr, False
                log("[tutk] IOTC discovery ok on port", addr[1])
                return self._done_iotc()
            time.sleep(0.04)
        raise DiscoveryTimeout("discovery timeout")

    def _write_and_wait(self, req, ok, total=5.0):
        end = time.time() + total
        nxt = 0
        while time.time() < end:
            if time.time() >= nxt:
                self.raw_write(req)
                nxt = time.time() + 1.0
            data, addr = self.raw_read(0.1)
            if data is None or addr[0] != self.ip or len(data) < 16:
                continue
            res = data if self.is_cc51 else rtranscode(data)
            if ok(res):
                self.addr = addr
                return res
        raise TimeoutError("session timeout")

    def _done_iotc(self):
        self.raw_write(self.msg_disco(2))
        time.sleep(0.1)
        self._write_and_wait(
            self.msg_session(),
            lambda r: len(r) >= 16 and struct.unpack_from("<H", r, 8)[0] == 0x0404,
        )

    def _done_cc51(self):
        def ok(r):
            if len(r) < 52 or r[:2] != MAGIC_CC51:
                return False
            return (
                struct.unpack_from("<H", r, 4)[0] == 0x1002
                and struct.unpack_from("<H", r, 8)[0] == 0xFFFF
                and struct.unpack_from("<H", r, 12)[0] == 3
            )

        self._write_and_wait(self.msg_disco_cc51(2, self.ticket), ok)

    # ---- pump: read one UDP packet, route DTLS data
    def pump(self, timeout):
        data, addr = self.raw_read(timeout)
        if data is None or addr[0] != self.ip:
            return
        self.addr = (self.ip, addr[1])
        if self.is_cc51 and len(data) >= 12 and data[:2] == MAGIC_CC51:
            cmd = struct.unpack_from("<H", data, 4)[0]
            if cmd == 0x1202 and len(data) >= 48:
                self.raw_write(self.msg_keepalive_cc51())
            elif cmd == 0x1502 and len(data) >= 48:
                ch = struct.unpack_from("<H", data, 12)[0] >> 8
                if ch == 0:
                    self.dq.append(data[28 : len(data) - 20])
            return
        d = rtranscode(data)
        if len(d) < 16:
            return
        cmd = struct.unpack_from("<H", d, 8)[0]
        if cmd == 0x0428 and len(d) > 24:
            self.raw_write(self.msg_keepalive(d[16:]))
        elif cmd == 0x0408 and len(d) > 28:
            if d[14] == 0:
                self.dq.append(d[28:])

    def _dtls_recv(self, timeout):
        end = time.time() + timeout
        while True:
            if self.dq:
                return self.dq.pop(0)
            left = end - time.time()
            if left <= 0:
                return None
            self.pump(min(left, 0.1))

    def _dtls_send(self, dg):
        self.raw_write(
            self.msg_tx_data_cc51(dg, 0) if self.is_cc51 else self.msg_tx_data(dg, 0)
        )

    def connect_dtls(self, extra_suites=False):
        self.dtls = DTLSClient(
            self._dtls_send, self._dtls_recv, self.psk, b"AUTHPWD_admin", extra_suites
        )
        self.dtls.handshake()

    # ---- AV layer
    def msg_av_login(self, magic, size, flags, rid):
        b = bytearray(size)
        struct.pack_into("<H", b, 0, magic)
        struct.pack_into("<H", b, 2, PROTO)
        struct.pack_into("<H", b, 16, size - 24)
        struct.pack_into("<H", b, 18, flags)
        b[20:24] = rid[:4]
        b[24:29] = b"admin"
        e = self.enr.encode()
        b[280 : 280 + len(e)] = e
        struct.pack_into("<I", b, 540, 4)
        struct.pack_into("<I", b, 552, CAPS)
        return bytes(b)

    def msg_ack(self):
        self.ack_flags = (self.ack_flags + 1) & 0xFFFF
        b = bytearray(24)
        struct.pack_into("<H", b, 0, 0x0009)
        struct.pack_into("<H", b, 2, PROTO)
        struct.pack_into("<I", b, 4, self.av_seq)
        self.av_seq = (self.av_seq + 1) & M32
        struct.pack_into("<H", b, 8, self.rx_start)
        struct.pack_into("<H", b, 10, self.rx_end)
        if self.rx_init:
            self.rx_start = self.rx_end
        struct.pack_into("<H", b, 12, self.ack_flags)
        struct.pack_into("<I", b, 16, (self.ack_flags << 16) & M32)
        struct.pack_into("<H", b, 20, int(time.time() * 1000) & 0xFFFF)
        return bytes(b)

    def msg_ioctrl(self, payload):
        b = bytearray(40 + len(payload))
        struct.pack_into("<H", b, 0, PROTO)
        struct.pack_into("<H", b, 2, PROTO)
        struct.pack_into("<I", b, 4, self.av_seq)
        self.av_seq = (self.av_seq + 1) & M32
        struct.pack_into("<H", b, 16, 0x7000)
        struct.pack_into("<H", b, 18, self.seq_cmd)
        struct.pack_into("<I", b, 20, 1)
        struct.pack_into("<I", b, 24, len(payload) + 4)
        struct.pack_into("<I", b, 28, self.seq_cmd)
        b[37] = 1
        b[40:] = payload
        self.seq_cmd = (self.seq_cmd + 1) & 0xFFFF
        return bytes(b)

    def _next_av(self, timeout):
        """next app-data frame that is a command-ish frame; handle acks/seq tracking."""
        d = self.dtls.read(timeout)
        if d is None or len(d) < 2:
            return None
        magic = struct.unpack_from("<H", d, 0)[0]
        if magic == 0x0009:
            return None
        if magic == PROTO and len(d) >= 8:
            seq = struct.unpack_from("<H", d, 4)[0]
            self.rx_init = True
            if seq > self.rx_end or self.rx_end == 0xFFFF:
                self.rx_end = seq
        if magic in (0x2100, 0x7000, 0x1000, PROTO):
            return d
        return None

    def av_login(self, timeout=5.0):
        rid = struct.pack("<Q", time.time_ns() & 0xFFFFFFFFFFFFFFFF)[:4]
        p1 = self.msg_av_login(0x0000, 570, 0x0001, rid)
        p2 = bytearray(self.msg_av_login(0x2000, 572, 0x0000, rid))
        p2[20] = (p2[20] + 1) & 0xFF
        self.dtls.write(p1)
        time.sleep(0.01)
        self.dtls.write(bytes(p2))
        end = time.time() + timeout
        while time.time() < end:
            d = self._next_av(0.2)
            if (
                d is not None
                and len(d) >= 32
                and struct.unpack_from("<H", d, 0)[0] == 0x2100
            ):
                self.dtls.write(self.msg_ack())
                log("[av] login ok")
                return
        raise TimeoutError("av login timeout")

    @staticmethod
    def find_hl(d, off):
        i = d.find(b"HL", off)
        return d[i:] if i >= 0 else None

    def ioctrl_wait(self, payload, want_cmd=None, timeout=5.0, contains=None):
        frame = self.msg_ioctrl(payload)
        end = time.time() + timeout
        nxt = 0
        while time.time() < end:
            if time.time() >= nxt:
                self.dtls.write(frame)
                nxt = time.time() + 1.0
            d = self._next_av(0.2)
            if d is None:
                continue
            self.dtls.write(self.msg_ack())
            hl = self.find_hl(d, 32)
            if hl is None or len(hl) < 16:
                continue
            cmd = struct.unpack_from("<H", hl, 4)[0]
            vlog("[hl] rx cmd", cmd, "len", len(hl))
            if contains is not None:
                if contains in hl:
                    return hl
                continue
            if want_cmd is None or cmd == want_cmd:
                return hl
        raise TimeoutError("ioctrl timeout (want %s)" % want_cmd)

    @staticmethod
    def hl(cmd, payload=b""):
        return (
            b"HL\x05\x00" + struct.pack("<HH", cmd, len(payload)) + b"\0" * 8 + payload
        )

    def kauth(self):
        j = b'{"cameraInfo":{"audioEncoderList":[137,138,140]}}'
        hl = self.ioctrl_wait(self.hl(10000, j), 10001)
        status = hl[16]
        challenge = hl[17:33]
        log("[auth] challenge status", status)
        resp = challenge_response(challenge, self.enr, status)
        b = bytearray(38)
        b[0:2] = b"HL"
        b[2] = 5
        struct.pack_into("<H", b, 4, 10002)
        b[6] = 22
        b[16:32] = resp[:16]
        b[32:36] = os.urandom(4)
        b[36] = 1
        b[37] = 1
        self.ioctrl_wait(bytes(b), 10003)
        log("[auth] K10003 received")

    def close(self):
        self.sock.close()


# --------------------------------------------------------------------------
# Session driver, conf cache, port sweep
# --------------------------------------------------------------------------
STATE_NAMES = {"1": "ON", "2": "OFF", "3": "AUTO"}


def field(body: bytes, key: str) -> str:
    pat = ('"%s":"' % key).encode()
    i = body.find(pat)
    if i < 0:
        return "?"
    j = body.find(b'"', i + len(pat))
    return body[i + len(pat) : j].decode(errors="replace")


def run_session(ip: str, port: int, uid: str, enr: str, mac: str, on: bool | None):
    """One fresh session (blocking). on=None only reads.

    Returns (switch state '1'/'2'/'3'/'?', UDP port the camera actually answered from)."""
    cam = Camera(ip, port or PORT_LAN, uid, enr, mac)
    try:
        cam.discover()
        cam.connect_dtls()
        cam.av_login()
        cam.kauth()
        if on is not None:
            sw = "1" if on else "2"
            p = (
                '{"floodlightInfo":{"protocolVersion":"1","switchActionType":"1","switch":"%s"}}'
                % sw
            ).encode()
            cam.ioctrl_wait(cam.hl(10790, p), None)
            time.sleep(0.3)
        r = cam.ioctrl_wait(cam.hl(10788, b""), contains=b'"switch"')
        return field(r, "switch"), cam.addr[1]
    finally:
        cam.close()


def _two_passes(lo, hi, burst, deadline):
    """Yield burst starts for up to two passes over the range (the camera answers probes only
    sometimes, and not at all right after another session), until the deadline."""
    for n in range(2):
        for p in range(lo, hi, burst):
            if time.monotonic() >= deadline:
                return
            yield p
        if n == 0:
            time.sleep(2.0)


def sweep_port(
    ip: str,
    uid: str,
    enr: str,
    mac: str,
    lo: int = 1024,
    hi: int = 65535,
    budget: float = 90.0,
) -> int | None:
    """Find the camera's current local-P2P UDP port (port of the first reply from `ip`).

    Same method as the Go DiscoverPort: fire both discovery blobs at every port in bursts of 256,
    read with a 200 ms window (which also paces the sweep), take the reply's source port.
    """
    cam = Camera(ip, 0, uid, enr, mac)
    try:
        pkt_iotc = transcode(cam.msg_disco(1))
        pkt_cc51 = cam.msg_disco_cc51(0, 0)
        sock = cam.sock
        lan = (ip, PORT_LAN)
        deadline = time.monotonic() + budget
        burst = 256
        try:
            sock.sendto(pkt_iotc, lan)
        except OSError:
            pass
        for p in _two_passes(lo, hi, burst, deadline):
            for q in range(p, min(p + burst, hi)):
                try:
                    sock.sendto(pkt_iotc, (ip, q))
                    sock.sendto(pkt_cc51, (ip, q))
                except OSError:
                    pass
            if p % (burst * 8) == 0:
                try:
                    sock.sendto(pkt_iotc, lan)
                except OSError:
                    pass
            end = time.monotonic() + 0.2
            while True:
                left = end - time.monotonic()
                if left <= 0:
                    break
                r, _, _ = select.select([sock], [], [], left)
                if not r:
                    break
                try:
                    _, addr = sock.recvfrom(2048)
                except OSError:
                    break
                if addr[0] == ip:
                    return addr[1]
        return None
    finally:
        cam.close()


def read_conf(path: str) -> dict:
    c = {}
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                c[k.strip().lower()] = v.strip()
    except FileNotFoundError:
        pass
    return c


def write_conf(
    path: str, uid, enr, mac, model, ip: str, port: int | None = None
) -> int:
    """Write the 0600 conf. Keeps the cached port when `port` is None and the cached ip matches.

    Returns the port now cached (0 if none)."""
    if port is None:
        host = read_conf(path).get("host", "")
        h_ip, _, h_port = host.partition(":")
        port = int(h_port) if h_ip == ip and h_port.isdigit() else 0
    host = f"{ip}:{port}" if port else ip
    body = f"uid={uid}\nenr={enr}\nmac={mac}\nmodel={model}\nhost={host}\n"
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(body)
    os.replace(tmp, path)
    return port


# --------------------------------------------------------------------------
# Route fix (was lght-wrapper.sh)
# --------------------------------------------------------------------------
def parse_default_route(text: str):
    """(gateway, dev) from `ip -4 route show default` output, or (None, None)."""
    for line in text.splitlines():
        t = line.split()
        if t[:1] == ["default"] and "via" in t and "dev" in t:
            try:
                return t[t.index("via") + 1], t[t.index("dev") + 1]
            except IndexError:
                continue
    return None, None


async def _ip_cmd(*args: str, timeout: float = 5.0) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        "ip", *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return -1, ""
    return proc.returncode or 0, out.decode(errors="replace")


async def ensure_route(ip: str) -> None:
    """`ip route replace <ip>/32 via <default gw> dev <default dev>`. Never raises.

    Needed on hosts with a second (IoT) NIC that cannot ARP the camera. Skipped when
    WYZE_LOCAL_NO_ROUTE=1, when `ip` is missing, or when the camera already routes via the default dev.
    """
    if os.environ.get("WYZE_LOCAL_NO_ROUTE") == "1":
        return
    try:
        rc, out = await _ip_cmd("-4", "route", "show", "default")
        gw, dev = parse_default_route(out) if rc == 0 else (None, None)
        if not gw or not dev:
            return
        rc, cur = await _ip_cmd("-4", "route", "get", ip)
        if rc == 0 and f"dev {dev}" in cur and "via" not in cur:
            return  # directly reachable on the primary NIC
        rc, out = await _ip_cmd("route", "replace", f"{ip}/32", "via", gw, "dev", dev)
        if rc != 0:
            _LOGGER.debug("Wyze local light: route replace failed: %s", out.strip())
    except (FileNotFoundError, PermissionError, OSError) as err:
        _LOGGER.debug("Wyze local light: route fix skipped (%s)", err)


# --------------------------------------------------------------------------
# Public async API
# --------------------------------------------------------------------------
_LOCKS: dict[str, asyncio.Lock] = {}
SESSION_TIMEOUT = 60.0
_SWEEP_SEC = 120.0
_SETTLE_SEC = 5.0


def _lock_for(mac: str) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    key = f"{id(loop)}:{mac}"
    lock = _LOCKS.get(key)
    if lock is None:
        lock = _LOCKS[key] = asyncio.Lock()
    return lock


def _conf_dir(hass) -> str:
    if hass is not None:
        return hass.config.path("wyze_local")
    return os.environ.get("WYZE_LOCAL_DIR") or os.path.join(os.getcwd(), "wyze_local")


async def _in_executor(hass, fn, *args):
    if hass is not None:
        return await hass.async_add_executor_job(fn, *args)
    return await asyncio.get_running_loop().run_in_executor(None, fn, *args)


async def async_set_light(hass, camera, on: bool) -> bool:
    """Switch the camera's light locally. True only if the camera confirms the new state.

    `hass` may be None (standalone use). Never raises; False means "fall back to the cloud".
    """
    name = getattr(camera, "nickname", "camera")
    try:
        dp = camera.device_params or {}
        uid, enr = dp.get("p2p_id"), camera.raw_dict.get("enr")
        ip, mac = dp.get("ip"), camera.mac
        model = getattr(camera, "product_model", "")
        if not (uid and enr and ip and mac):
            _LOGGER.debug("Wyze local light: %s lacks uid/enr/ip/mac", name)
            return False
        base = _conf_dir(hass)
        conf = os.path.join(base, f"{mac}.conf")
    except (AttributeError, KeyError, TypeError) as err:
        _LOGGER.warning(
            "Wyze local light: cannot read camera data for %s: %s", name, err
        )
        return False

    def prep():
        os.makedirs(base, mode=0o700, exist_ok=True)
        return write_conf(conf, uid, enr, mac, model, ip)

    want = "1" if on else "2"
    verb = "on" if on else "off"
    async with _lock_for(
        mac
    ):  # the camera drops overlapping sessions (also guards the conf write)
        try:
            port = await _in_executor(hass, prep)
        except OSError as err:
            _LOGGER.warning(
                "Wyze local light: cannot prepare config for %s: %s", name, err
            )
            return False
        await ensure_route(ip)
        result, stale, used = await _attempt(hass, ip, port, uid, enr, mac, on, name)
        if result != want and not stale:
            # fresh session once more (the camera sometimes drops a session mid-way)
            result, stale, used = await _attempt(
                hass, ip, port, uid, enr, mac, on, name
            )
        if result != want and stale:
            _LOGGER.info(
                "Wyze local light: %s not answering on cached port, sweeping for it",
                name,
            )
            try:
                new = await asyncio.wait_for(
                    _in_executor(
                        hass,
                        sweep_port,
                        ip,
                        uid,
                        enr,
                        mac,
                        1024,
                        65535,
                        _sweep_budget(),
                    ),
                    _sweep_budget() + 15,
                )
            except (asyncio.TimeoutError, OSError) as err:
                _LOGGER.warning(
                    "Wyze local light: port sweep for %s failed: %s", name, err
                )
                new = None
            if new:
                result, stale, used = await _attempt(
                    hass, ip, new, uid, enr, mac, on, name
                )
                if result != want:  # camera may still be settling after the flood
                    await asyncio.sleep(_SETTLE_SEC)
                    result, stale, used = await _attempt(
                        hass, ip, new, uid, enr, mac, on, name
                    )
            else:
                _LOGGER.warning(
                    "Wyze local light: port sweep found no camera port for %s", name
                )
        if used and used != port and result in ("1", "2", "3"):
            try:  # cache the port the camera really answered from
                await _in_executor(
                    hass, write_conf, conf, uid, enr, mac, model, ip, used
                )
            except OSError as err:
                _LOGGER.debug("Wyze local light: cannot cache port: %s", err)
    if result == want:
        return True
    _LOGGER.warning(
        "Wyze local light: %s did not confirm %s (got %r)", name, verb, result
    )
    return False


def _sweep_budget() -> float:
    try:
        return float(os.environ.get("WYZE_LOCAL_SWEEP_SEC", _SWEEP_SEC))
    except ValueError:
        return _SWEEP_SEC


async def _attempt(hass, ip, port, uid, enr, mac, on, name):
    """One fresh session. Returns (state or '?', port_looks_stale, port_used)."""
    try:
        state, used = await asyncio.wait_for(
            _in_executor(hass, run_session, ip, port, uid, enr, mac, on),
            SESSION_TIMEOUT,
        )
        return state, False, used
    except DiscoveryTimeout as err:
        _LOGGER.debug("Wyze local light: %s: %s", name, err)
        return "?", True, 0
    except asyncio.TimeoutError:
        _LOGGER.debug("Wyze local light: %s session timed out", name)
        return "?", False, 0
    except Exception as err:  # noqa: BLE001 - protocol/socket errors must never break the cloud fallback
        _LOGGER.debug(
            "Wyze local light: %s session failed: %s: %s", name, type(err).__name__, err
        )
        return "?", False, 0
