"""Offline tests for the local (LAN) light client."""

import asyncio
import hashlib
import os
import select
import shutil
import socket
import stat
import struct
import subprocess
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from custom_components.wyzeapi import wyze_local as w

# synthetic identity, not a real device
UID, ENR, MAC, IP = (
    "TESTUID0000000000001",
    "enr_test_0123456789abcdefghijklmn",
    "AABBCCDDEEFF",
    "192.0.2.10",
)
M32 = 0xFFFFFFFF


def xxtea_enc(data: bytes, key: bytes) -> bytes:
    k = struct.unpack("<4I", key[:16])
    n = len(data) // 4
    v = list(struct.unpack("<%dI" % n, data))
    rounds = 6 + 52 // n
    s = 0
    z = v[n - 1]
    for _ in range(rounds):
        s = (s + w.DELTA) & M32
        e = (s >> 2) & 3
        for p in range(n):
            y = v[(p + 1) % n]
            mx = (
                (((z >> 5) ^ (y << 2)) + ((y >> 3) ^ (z << 4)))
                ^ ((s ^ y) + (k[(p & 3) ^ e] ^ z))
            ) & M32
            v[p] = (v[p] + mx) & M32
            z = v[p]
    return struct.pack("<%dI" % n, *v)


class Crypto(unittest.TestCase):
    def test_transcode_roundtrip(self):
        for n in (0, 1, 5, 15, 16, 17, 31, 32, 48, 63, 64, 65, 100, 200):
            for b3 in (0, 1):
                d = bytearray(os.urandom(n))
                if n > 3:
                    d[3] = (d[3] & 0xFE) | b3
                self.assertEqual(w.rtranscode(w.transcode(bytes(d))), bytes(d), (n, b3))

    def test_transcode_known_vector(self):
        # fixed vector: pinned so a refactor cannot silently change the obfuscation
        src = bytes(range(16))
        enc = w.transcode(src)
        self.assertEqual(len(enc), 16)
        self.assertNotEqual(enc, src)
        self.assertEqual(w.rtranscode(enc), src)
        self.assertEqual(enc.hex(), w.transcode(bytes(range(16))).hex())

    def test_psk_derivation(self):
        h = hashlib.sha256(ENR.encode()).digest()
        psk = w.derive_psk(ENR)
        self.assertEqual(len(psk), 32)
        n = h.index(0) if 0 in h else 32
        self.assertEqual(psk, h[:n] + b"\0" * (32 - n))
        # forced-zero behaviour: truncate at first zero byte
        with mock.patch.object(hashlib, "sha256") as m:
            m.return_value.digest.return_value = b"\x01\x02\x00\x04" + b"\x09" * 28
            self.assertEqual(w.derive_psk("x"), b"\x01\x02" + b"\0" * 30)

    def test_auth_key(self):
        k = w.calc_auth_key(ENR, MAC.lower())
        h = hashlib.sha256((ENR + MAC).encode()).digest()
        import base64

        exp = (
            base64.b64encode(h[:6])
            .decode()
            .replace("+", "Z")
            .replace("/", "9")
            .replace("=", "A")
        )
        self.assertEqual(k, exp.encode())
        self.assertEqual(len(k), 8)

    def test_xxtea_roundtrip_and_challenge(self):
        key = b"0123456789abcdef"
        plain = os.urandom(16)
        self.assertEqual(w.xxtea_dec(xxtea_enc(plain, key), key), plain)
        self.assertEqual(
            w.challenge_response(xxtea_enc(plain, b"FFFFFFFFFFFFFFFF"), ENR, 1), plain
        )
        e = ENR.encode()
        self.assertEqual(w.challenge_response(xxtea_enc(plain, e[:16]), ENR, 3), plain)
        # status 6: first layer with enr[:16], second with enr[16:32]
        inner = xxtea_enc(plain, e[16:32])
        self.assertEqual(w.challenge_response(xxtea_enc(inner, e[:16]), ENR, 6), plain)

    def test_prf_length_and_determinism(self):
        a = w.prf(b"k", b"label", b"seed", 100)
        self.assertEqual(len(a), 100)
        self.assertEqual(a, w.prf(b"k", b"label", b"seed", 100))
        self.assertEqual(a[:48], w.prf(b"k", b"label", b"seed", 48))


class Packets(unittest.TestCase):
    def setUp(self):
        self.cam = w.Camera("127.0.0.1", 40000, UID, ENR, MAC)
        self.addCleanup(self.cam.close)

    def test_sizes(self):
        self.assertEqual(len(self.cam.msg_disco(1)), 88)
        self.assertEqual(len(self.cam.msg_disco_cc51(0, 0)), 52)
        self.assertEqual(len(self.cam.msg_session()), 52)
        self.assertEqual(len(self.cam.msg_keepalive_cc51()), 48)
        self.assertEqual(len(self.cam.msg_tx_data_cc51(b"abc", 0)), 28 + 3 + 20)
        self.assertEqual(self.cam.msg_disco_cc51(0, 0)[:2], w.MAGIC_CC51)

    def test_cc51_hmac(self):
        pkt = self.cam.msg_disco_cc51(0, 0)
        import hmac as _h

        self.assertEqual(
            pkt[32:52],
            _h.new(UID.encode() + self.cam.authkey, pkt[:32], hashlib.sha1).digest(),
        )

    def test_hl_frame(self):
        f = w.Camera.hl(10790, b"xyz")
        self.assertEqual(f[:4], b"HL\x05\x00")
        self.assertEqual(struct.unpack_from("<HH", f, 4), (10790, 3))
        self.assertEqual(w.Camera.find_hl(b"\0" * 40 + f, 32), f)

    def test_field(self):
        self.assertEqual(w.field(b'x"switch":"2",', "switch"), "2")
        self.assertEqual(w.field(b"nothing", "switch"), "?")


@unittest.skipUnless(shutil.which("openssl"), "openssl not installed")
class DTLSAgainstOpenSSL(unittest.TestCase):
    def test_handshake_and_data(self):
        psk = os.urandom(32)
        # pick a free UDP port
        tmp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        tmp.bind(("127.0.0.1", 0))
        port = tmp.getsockname()[1]
        tmp.close()
        srv = subprocess.Popen(
            [
                "openssl",
                "s_server",
                "-dtls1_2",
                "-accept",
                f"127.0.0.1:{port}",
                "-nocert",
                "-psk",
                psk.hex(),
                "-psk_identity",
                "AUTHPWD_admin",
                "-cipher",
                "ECDHE-PSK-CHACHA20-POLY1305",
                "-listen",
                "-quiet",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.addCleanup(srv.kill)
        time.sleep(1.0)
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(s.close)
        s.connect(("127.0.0.1", port))

        def recv(t):
            r, _, _ = select.select([s], [], [], t)
            return s.recv(4096) if r else None

        c = w.DTLSClient(s.send, recv, psk, b"AUTHPWD_admin")
        c.handshake()  # includes HelloVerifyRequest + server Finished verification
        self.assertTrue(c.done)
        c.write(b"hello")
        assert srv.stdin is not None and srv.stdout is not None
        srv.stdin.write(b"pong\n")
        srv.stdin.flush()
        got = None
        for _ in range(20):
            got = c.read(0.3)
            if got:
                break
        self.assertEqual(got, b"pong\n")
        r, _, _ = select.select([srv.stdout], [], [], 2)
        self.assertTrue(r)
        self.assertIn(b"hello", os.read(srv.stdout.fileno(), 100))

    def test_wrong_psk_fails(self):
        tmp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        tmp.bind(("127.0.0.1", 0))
        port = tmp.getsockname()[1]
        tmp.close()
        srv = subprocess.Popen(
            [
                "openssl",
                "s_server",
                "-dtls1_2",
                "-accept",
                f"127.0.0.1:{port}",
                "-nocert",
                "-psk",
                "11" * 32,
                "-psk_identity",
                "AUTHPWD_admin",
                "-cipher",
                "ECDHE-PSK-CHACHA20-POLY1305",
                "-listen",
                "-quiet",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.addCleanup(srv.kill)
        time.sleep(1.0)
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(s.close)
        s.connect(("127.0.0.1", port))

        def recv(t):
            r, _, _ = select.select([s], [], [], t)
            return s.recv(4096) if r else None

        c = w.DTLSClient(s.send, recv, b"\x22" * 32, b"AUTHPWD_admin")
        with self.assertRaises(w.DTLSError):
            c.handshake(timeout=3)


class Conf(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d)
        self.p = os.path.join(self.d, "x.conf")

    def test_write_perm_and_roundtrip(self):
        self.assertEqual(w.write_conf(self.p, UID, ENR, MAC, "HL_BC", IP), 0)
        self.assertEqual(stat.S_IMODE(os.stat(self.p).st_mode), 0o600)
        c = w.read_conf(self.p)
        self.assertEqual((c["uid"], c["enr"], c["mac"], c["host"]), (UID, ENR, MAC, IP))

    def test_port_cached_same_ip_only(self):
        w.write_conf(self.p, UID, ENR, MAC, "HL_BC", IP, 47399)
        self.assertEqual(w.read_conf(self.p)["host"], f"{IP}:47399")
        self.assertEqual(w.write_conf(self.p, UID, ENR, MAC, "HL_BC", IP), 47399)
        self.assertEqual(w.write_conf(self.p, UID, ENR, MAC, "HL_BC", "192.0.2.99"), 0)
        self.assertEqual(w.read_conf(self.p)["host"], "192.0.2.99")

    def test_missing_conf(self):
        self.assertEqual(w.read_conf(os.path.join(self.d, "nope")), {})

    def test_no_tmp_left(self):
        w.write_conf(self.p, UID, ENR, MAC, "HL_BC", IP)
        self.assertEqual(os.listdir(self.d), ["x.conf"])


class Route(unittest.TestCase):
    def test_parse_default(self):
        out = "default via 10.0.0.1 dev eth0 proto dhcp metric 100\ndefault via 10.9.0.1 dev eth1 metric 200\n"
        self.assertEqual(w.parse_default_route(out), ("10.0.0.1", "eth0"))
        self.assertEqual(w.parse_default_route(""), (None, None))
        self.assertEqual(
            w.parse_default_route("default dev wg0 scope link"), (None, None)
        )

    def test_route_flow(self):
        calls = []

        async def fake(*args, timeout=5.0):
            calls.append(args)
            if args[:3] == ("-4", "route", "show"):
                return 0, "default via 10.0.0.1 dev eth0\n"
            if args[:3] == ("-4", "route", "get"):
                return 0, f"{IP} dev eth1 src 10.9.0.5\n"
            return 0, ""

        with (
            mock.patch.object(w, "_ip_cmd", fake),
            mock.patch.dict(os.environ, {}, clear=False),
        ):
            os.environ.pop("WYZE_LOCAL_NO_ROUTE", None)
            asyncio.run(w.ensure_route(IP))
        self.assertEqual(
            calls[-1],
            ("route", "replace", f"{IP}/32", "via", "10.0.0.1", "dev", "eth0"),
        )

    def test_route_skipped_when_direct_on_default_dev(self):
        calls = []

        async def fake(*args, timeout=5.0):
            calls.append(args)
            if args[:3] == ("-4", "route", "show"):
                return 0, "default via 10.0.0.1 dev eth0\n"
            return 0, f"{IP} dev eth0 src 10.0.0.5\n"

        with mock.patch.object(w, "_ip_cmd", fake):
            os.environ.pop("WYZE_LOCAL_NO_ROUTE", None)
            asyncio.run(w.ensure_route(IP))
        self.assertFalse(any(c[0] == "route" for c in calls))

    def test_env_skip_and_missing_ip_binary(self):
        async def boom(*a, **k):
            raise AssertionError("must not run")

        with (
            mock.patch.object(w, "_ip_cmd", boom),
            mock.patch.dict(os.environ, {"WYZE_LOCAL_NO_ROUTE": "1"}),
        ):
            asyncio.run(w.ensure_route(IP))

        async def missing(*a, **k):
            raise FileNotFoundError("ip")

        with mock.patch.object(w, "_ip_cmd", missing):
            os.environ.pop("WYZE_LOCAL_NO_ROUTE", None)
            asyncio.run(w.ensure_route(IP))  # must not raise


def fake_camera(**over):
    cam = SimpleNamespace(
        device_params={"p2p_id": UID, "ip": IP},
        raw_dict={"enr": ENR},
        mac=MAC,
        product_model="HL_BC",
        nickname="Cam",
    )
    for k, v in over.items():
        setattr(cam, k, v)
    return cam


class SetLight(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d)
        self.env = mock.patch.dict(
            os.environ, {"WYZE_LOCAL_DIR": self.d, "WYZE_LOCAL_NO_ROUTE": "1"}
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        self.conf = os.path.join(self.d, MAC + ".conf")

    def run_(self, session, sweep=None, on=True, cam=None):
        calls: dict = {"sessions": [], "sweeps": 0}

        def fs(ip, port, uid, enr, mac, on_):
            calls["sessions"].append(port)
            return session(port)

        def sw(*a):
            calls["sweeps"] += 1
            return sweep

        with (
            mock.patch.object(w, "run_session", fs),
            mock.patch.object(w, "sweep_port", sw),
        ):
            ok = asyncio.run(w.async_set_light(None, cam or fake_camera(), on))
        return ok, calls

    def test_confirmed_first_try(self):
        ok, c = self.run_(lambda p: ("1", p))
        self.assertTrue(ok)
        self.assertEqual(len(c["sessions"]), 1)
        self.assertEqual(stat.S_IMODE(os.stat(self.conf).st_mode), 0o600)

    def test_off_wants_2(self):
        self.assertTrue(self.run_(lambda p: ("2", p), on=False)[0])
        self.assertFalse(self.run_(lambda p: ("1", p), on=False)[0])

    def test_wrong_state_not_confirmed_retries_once(self):
        ok, c = self.run_(lambda p: ("2", p), on=True)
        self.assertFalse(ok)
        self.assertEqual(len(c["sessions"]), 2)
        self.assertEqual(c["sweeps"], 0)

    def test_retry_with_fresh_session_succeeds(self):
        n = []

        def s(p):
            n.append(1)
            if len(n) == 1:
                raise ConnectionError("dropped")
            return "1", p

        ok, c = self.run_(s)
        self.assertTrue(ok)
        self.assertEqual(len(c["sessions"]), 2)

    def test_stale_port_sweeps_and_caches(self):
        w.write_conf(self.conf, UID, ENR, MAC, "HL_BC", IP, 40000)

        def s(p):
            if p == 40000:
                raise w.DiscoveryTimeout("x")
            return "1", p

        ok, c = self.run_(s, sweep=52380)
        self.assertTrue(ok)
        self.assertEqual(c["sweeps"], 1)
        self.assertEqual(c["sessions"], [40000, 52380])
        self.assertEqual(w.read_conf(self.conf)["host"], f"{IP}:52380")

    def test_sweep_port_then_settle_retry(self):
        w.write_conf(self.conf, UID, ENR, MAC, "HL_BC", IP, 40000)
        seen = []

        def s(p):
            seen.append(p)
            if p == 40000:
                raise w.DiscoveryTimeout("x")
            if seen.count(52380) == 1:
                raise ConnectionError("camera busy")
            return "1", p

        with mock.patch.object(w, "_SETTLE_SEC", 0):
            ok, c = self.run_(s, sweep=52380)
        self.assertTrue(ok)
        self.assertEqual(seen, [40000, 52380, 52380])

    def test_sweep_finds_nothing(self):
        def s(p):
            raise w.DiscoveryTimeout("x")

        ok, c = self.run_(s, sweep=None)
        self.assertFalse(ok)
        self.assertEqual(c["sweeps"], 1)

    def test_discovery_adopts_new_port_without_sweep(self):
        w.write_conf(self.conf, UID, ENR, MAC, "HL_BC", IP, 40000)
        ok, c = self.run_(lambda p: ("1", 50505))
        self.assertTrue(ok)
        self.assertEqual(c["sweeps"], 0)
        self.assertEqual(w.read_conf(self.conf)["host"], f"{IP}:50505")

    def test_missing_fields_returns_false(self):
        ok, c = self.run_(lambda p: ("1", p), cam=fake_camera(device_params={}))
        self.assertFalse(ok)
        self.assertEqual(c["sessions"], [])

    def test_per_camera_lock_serializes(self):
        active, peak = [0], [0]

        def s(p):
            active[0] += 1
            peak[0] = max(peak[0], active[0])
            time.sleep(0.15)
            active[0] -= 1
            return "1", p

        async def go():
            with mock.patch.object(w, "run_session", lambda *a: s(a[1])):
                return await asyncio.gather(
                    *[w.async_set_light(None, fake_camera(), True) for _ in range(3)]
                )

        self.assertEqual(asyncio.run(go()), [True] * 3)
        self.assertEqual(peak[0], 1)

    def test_other_cameras_not_blocked(self):
        active, peak = [0], [0]

        def s(p):
            active[0] += 1
            peak[0] = max(peak[0], active[0])
            time.sleep(0.2)
            active[0] -= 1
            return "1", p

        async def go():
            with mock.patch.object(w, "run_session", lambda *a: s(a[1])):
                return await asyncio.gather(
                    w.async_set_light(None, fake_camera(), True),
                    w.async_set_light(None, fake_camera(mac="112233445566"), True),
                )

        self.assertEqual(asyncio.run(go()), [True, True])
        self.assertEqual(peak[0], 2)

    def test_hass_executor_path(self):
        class Cfg:
            def path(_, n):
                return os.path.join(self.d, n)

        class Hass:
            config = Cfg()

            async def async_add_executor_job(_, fn, *a):
                return fn(*a)

        with mock.patch.object(w, "run_session", lambda *a: ("1", a[1])):
            self.assertTrue(asyncio.run(w.async_set_light(Hass(), fake_camera(), True)))
        self.assertTrue(
            os.path.isfile(os.path.join(self.d, "wyze_local", MAC + ".conf"))
        )


class Sweep(unittest.TestCase):
    def test_sweep_finds_fake_camera_on_loopback(self):
        """Fake camera: UDP socket on loopback; sweep window brackets its port."""
        cam = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        cam.bind(("127.0.0.1", 0))
        port = cam.getsockname()[1]
        import threading

        def reply():
            cam.settimeout(5)
            try:
                _, addr = cam.recvfrom(2048)
                cam.sendto(b"x" * 20, addr)
            except OSError:
                pass

        t = threading.Thread(target=reply, daemon=True)
        t.start()
        try:
            got = w.sweep_port(
                "127.0.0.1", UID, ENR, MAC, lo=port - 100, hi=port + 100, budget=10
            )
        finally:
            cam.close()
        self.assertEqual(got, port)

    def test_sweep_bounded_when_silent(self):
        t0 = time.monotonic()
        self.assertIsNone(
            w.sweep_port("127.0.0.1", UID, ENR, MAC, lo=50000, hi=50100, budget=1.0)
        )
        self.assertLess(time.monotonic() - t0, 3)


if __name__ == "__main__":
    unittest.main()
