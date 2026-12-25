import hashlib
import os
import struct
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

import ccsio
from ccsio import protocol as P, liveviz, objload, perf
from fake_server import FakeCcsServer, lv_image_handler

try:
    import PIL.Image  # noqa: F401
    HAVE_PIL = True
except ImportError:
    HAVE_PIL = False


# A line-for-line port of SHA1_hash/SHA1_transform from ccs-auth.C, used
# only to prove that hashlib gives the same digest as the C code.
def _c_sha1_hash(data52):
    def rotl(x, n):
        return ((x << n) | (x >> (32 - n))) & 0xFFFFFFFF
    W = [0] * 80
    for i in range(13):
        W[i] = struct.unpack("!I", data52[4 * i:4 * i + 4])[0]
    W[13] = 0x80000000
    W[14] = 0
    W[15] = 512 - 64 - 32
    for i in range(16, 80):
        W[i] = rotl(W[i - 3] ^ W[i - 8] ^ W[i - 14] ^ W[i - 16], 1)
    a, b, c, d, e = (0x67452301, 0xEFCDAB89, 0x98BADCFE, 0x10325476, 0xC3D2E1F0)
    for i in range(80):
        if i < 20:
            f, k = (b & c) | (~b & d), 0x5A827999
        elif i < 40:
            f, k = b ^ c ^ d, 0x6ED9EBA1
        elif i < 60:
            f, k = (b & c) | (b & d) | (c & d), 0x8F1BBCDC
        else:
            f, k = b ^ c ^ d, 0xCA62C1D6
        t = (rotl(a, 5) + (f & 0xFFFFFFFF) + e + k + W[i]) & 0xFFFFFFFF
        a, b, c, d, e = t, a, rotl(b, 30), c, d
    h = [(x + y) & 0xFFFFFFFF for x, y in
         zip((a, b, c, d, e), (0x67452301, 0xEFCDAB89, 0x98BADCFE, 0x10325476, 0xC3D2E1F0))]
    return struct.pack("!5I", *h)


class ProtocolTests(unittest.TestCase):
    def test_header_roundtrip(self):
        h = P.pack_header("lvImage", -1, 16)
        self.assertEqual(len(h), 40)
        self.assertEqual(P.unpack_header(h), ("lvImage", -1, 16))
        self.assertEqual(h[8:15], b"lvImage")
        self.assertEqual(h[15:], b"\0" * 25)

    def test_header_limits(self):
        P.pack_header("x" * 32, 0, 0)
        with self.assertRaises(ValueError):
            P.pack_header("x" * 33, 0, 0)
        with self.assertRaises(ValueError):
            P.pack_header("", 0, 0)

    def test_sha1_matches_c_code(self):
        for i in range(5):
            mess = bytes((i * 37 + j * 11) & 0xFF for j in range(52))
            self.assertEqual(hashlib.sha1(mess).digest(), _c_sha1_hash(mess))

    def test_auth_hash_layout(self):
        key = bytes(range(16))
        hdr = P.pack_header("ping", 3, 7)
        mess = bytearray(52)
        mess[0:16] = key
        mess[16:20] = struct.pack("!I", 0xDEADBEEF)
        mess[20:36] = hdr[:16]
        self.assertEqual(P.auth_hash(key, 0xDEADBEEF, hdr),
                         hashlib.sha1(bytes(mess)).digest())
        self.assertEqual(P.auth_hash(key, 5), _c_sha1_hash(key + struct.pack("!I", 5) + bytes(32)))

    def test_parse_key_like_the_server(self):
        self.assertEqual(P.parse_key("01020304"), bytes([1, 2, 3, 4]) + bytes(12))
        self.assertEqual(P.parse_key("99" * 16), bytes([99] * 16))
        self.assertEqual(P.parse_key("1f22")[:2], bytes([1, 22]))   # sscanf %d stops at f
        self.assertEqual(P.parse_key("123")[:2], bytes([12, 30]))   # odd length padded with 0
        self.assertEqual(P.parse_key("12ab34")[:3], bytes([12, 0, 0]))  # ab ends the key
        with self.assertRaises(ValueError):
            P.parse_key("ab")

    def test_parse_server_line(self):
        self.assertEqual(P.parse_server_line("x\nccs: Server IP = 10.1.2.3, Server port = 1234 $\ny"),
                         ("10.1.2.3", 1234))
        self.assertEqual(P.parse_server_line("ccs: Server IP = 2130706433, Server port = 40000 $"),
                         ("127.0.0.1", 40000))
        with self.assertRaises(ValueError):
            P.parse_server_line("nothing here")


class ClientTests(unittest.TestCase):
    def setUp(self):
        self.srv = FakeCcsServer(node_sizes=(2, 3))
        self.srv.register("ping", lambda pe, d: b"hello %s from pe %d\n" % (d, pe))
        self.srv.register("silent", lambda pe, d: None)

    def tearDown(self):
        self.srv.close()

    def connect(self, **kw):
        return ccsio.Server("127.0.0.1", self.srv.port, timeout=5, **kw)

    def test_getinfo(self):
        s = self.connect()
        self.assertEqual((s.num_nodes, s.num_pes), (2, 5))
        self.assertEqual((s.node_first(1), s.node_size(1)), (2, 3))
        self.assertEqual(self.srv.requests[0], ("ccs_getinfo", 0, b""))

    def test_request_pe(self):
        s = self.connect()
        self.assertEqual(s.request("ping", 4, b"bob"), b"hello bob from pe 4\n")

    def test_broadcast_and_multicast(self):
        s = self.connect()
        r = s.request("ping", ccsio.BROADCAST, b"x")
        self.assertEqual(r.count(b"hello"), 5)
        r = s.request("ping", [1, 3], b"y")
        self.assertEqual(r, b"hello y from pe 1\nhello y from pe 3\n")
        self.assertEqual(self.srv.requests[-1], ("ping", [1, 3], b"y"))
        self.assertEqual(s.request("ping", [2], b"z"), b"hello z from pe 2\n")
        self.assertEqual(self.srv.requests[-1][1], 2)   # one PE: plain pe field
        with self.assertRaises(ValueError):
            s.send("ping", [])

    def test_one_way_and_pending(self):
        s = self.connect()
        p = s.send("silent", 0, b"")
        p.close()
        p = s.send("ping", 1, b"q")
        self.assertEqual(p.recv(5), b"hello q from pe 1\n")
        with self.assertRaises(ccsio.CcsError):
            p.recv()

    def test_unknown_handler_empty_reply(self):
        self.assertEqual(self.connect().request("nope", 0), b"")

    def test_connect_refused(self):
        self.srv.close()
        with self.assertRaises(ccsio.CcsError):
            self.connect()


class AuthTests(unittest.TestCase):
    KEY = "0102030405060708091011121314151617"

    def setUp(self):
        self.srv = FakeCcsServer(node_sizes=(1, 1), key=P.parse_key(self.KEY))
        self.srv.register("ping", lambda pe, d: b"pe%d:%s" % (pe, d))

    def tearDown(self):
        self.srv.close()

    def test_authenticated_session(self):
        s = ccsio.Server("127.0.0.1", self.srv.port, key=self.KEY, timeout=5)
        self.assertEqual(s.client_id, 0)
        self.assertEqual(s.num_pes, 2)
        for i in range(3):                      # salt advances per request
            self.assertEqual(s.request("ping", 1, b"%d" % i), b"pe1:%d" % i)
        s2 = ccsio.Server("127.0.0.1", self.srv.port, key=self.KEY, timeout=5)
        self.assertEqual(s2.client_id, 1)
        self.assertEqual(s2.request("ping", ccsio.BROADCAST, b"b"), b"pe0:bpe1:b")
        self.assertEqual(s.request("ping", 0, b"again"), b"pe0:again")

    def test_threads_get_their_own_identity(self):
        """Two threads sharing one Server, with the server handling connections
        in random order: no rejection, because each thread has its own client
        number and counter (the 2026-10-27 Delta viewer freeze)."""
        import threading
        self.srv.handle_delay = 0.01
        s = ccsio.Server("127.0.0.1", self.srv.port, key=self.KEY, timeout=5)
        errors, seen = [], []

        def worker(tag):
            for i in range(25):
                try:
                    self.assertEqual(s.request("ping", 0, b"%s%d" % (tag, i)), b"pe0:%s%d" % (tag, i))
                except Exception as e:
                    errors.append(e)
            seen.append(s.client_id)
        ts = [threading.Thread(target=worker, args=(b"a",)), threading.Thread(target=worker, args=(b"b",))]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(errors, [])
        self.assertEqual(sorted(seen + [s.client_id]), [0, 1, 2])     # main thread and the two workers

    def test_recovery_after_rejection(self):
        """A counter out of step (a request the server never saw) is rejected
        once; request() takes a new identity and the request goes through."""
        s = ccsio.Server("127.0.0.1", self.srv.port, key=self.KEY, timeout=5)
        self.assertEqual(s.client_id, 0)
        s._ident.client_salt = (s._ident.client_salt + 1) & 0xFFFFFFFF   # as if one request was lost
        self.assertEqual(s.request("ping", 1, b"x"), b"pe1:x")
        self.assertEqual(s.client_id, 1)                                 # a fresh identity
        self.assertEqual(s.request("ping", 1, b"y"), b"pe1:y")           # and it stays in step

    def test_errors_tell_a_gone_job_from_another_one(self):
        s = ccsio.Server("127.0.0.1", self.srv.port, key=self.KEY, timeout=5)
        self.srv.key, self.srv._clients = P.parse_key("99" * 16), []      # another job took the port
        with self.assertRaises(ccsio.CcsAuthError):
            s.request("echo", 0, b"x")
        self.srv.key = None                 # accepts, then closes: a forward to a node with no job
        with self.assertRaises(ccsio.CcsNoReply):
            s.request("echo", 0, b"x")

    def test_command_line_option_order(self):
        import contextlib
        import io
        from ccsio.__main__ import main
        self.srv.register("say", lambda pe, d: b"got " + d)
        host, port = "127.0.0.1", str(self.srv.port)
        for argv in ([host, port, "say", "-k", self.KEY, "-d", "a b"],
                     [host, port, "-k", self.KEY, "say", "-d", "a b"],
                     ["-k", self.KEY, "-d", "a b", host, port, "say"]):
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(main(argv), 0)
            self.assertEqual(out.getvalue(), "got a b\n")

    def test_wrong_key_rejected(self):
        with self.assertRaises(ccsio.CcsError):
            ccsio.Server("127.0.0.1", self.srv.port, key="99" * 16, timeout=5)

    def test_unauthenticated_denied(self):
        with self.assertRaises(ccsio.CcsError):
            ccsio.Server("127.0.0.1", self.srv.port, timeout=5)

    def test_auth_against_plain_server(self):
        plain = FakeCcsServer(node_sizes=(1,))
        try:
            with self.assertRaisesRegex(ccsio.CcsError, "^server does not use authentication$"):
                ccsio.Server("127.0.0.1", plain.port, key=self.KEY, timeout=5)
        finally:
            plain.close()

    def test_first_connection_to_a_dead_forward(self):
        """Accepts and closes, as ssh does when the job behind it is gone."""
        import socket
        import threading
        with socket.socket() as sk:
            sk.bind(("127.0.0.1", 0))
            sk.listen(4)

            def serve():
                try:
                    while True:
                        sk.accept()[0].close()
                except OSError:
                    pass
            threading.Thread(target=serve, daemon=True).start()
            with self.assertRaisesRegex(ccsio.CcsNoReply, "job or its port forward is gone"):
                ccsio.Server("127.0.0.1", sk.getsockname()[1], key=self.KEY, timeout=5)


class LiveVizTests(unittest.TestCase):
    def setUp(self):
        self.srv = FakeCcsServer(node_sizes=(1,))
        self.srv.register("lvConfig", lambda pe, d: struct.pack("!iiii", 1, 1, 0, 0))
        self.seen = []

        def image(pe, d):
            self.seen.append(d)
            v, code, w, h = struct.unpack("!iiii", d[:16])
            return bytes((x * 3 + c) & 0xFF for x in range(w * h) for c in range(3))
        self.srv.register("lvImage", image)

    def tearDown(self):
        self.srv.close()

    def test_config_and_image(self):
        s = ccsio.Server("127.0.0.1", self.srv.port, timeout=5)
        cfg = liveviz.get_config(s)
        self.assertEqual((cfg.version, cfg.is_color, cfg.is_push, cfg.is_3d), (1, True, False, False))
        img = liveviz.get_image(s, 4, 3, config=cfg)
        self.assertEqual((img.width, img.height, img.channels, len(img.pixels)), (4, 3, 3, 36))
        self.assertEqual(self.seen[-1], struct.pack("!iiii", 1, 1, 4, 3))
        img2 = liveviz.get_image(s, 4, 3)          # channels inferred
        self.assertEqual(img2.channels, 3)
        liveviz.get_image(s, 2, 2, version=2, compression=0, quality=0)
        self.assertEqual(len(self.seen[-1]), 24)
        try:
            pil = img.to_pil()
        except ImportError:
            return
        self.assertEqual((pil.mode, pil.size), ("RGB", (4, 3)))

    def test_config_3d_and_view(self):
        data = struct.pack("!iiii6d", 1, 0, 1, 1, 0, 0, 0, 1, 2, 3)
        cfg = liveviz.Config.unpack(data)
        self.assertTrue(cfg.is_3d and cfg.is_push and not cfg.is_color)
        self.assertEqual(cfg.box_max, (1.0, 2.0, 3.0))
        v = liveviz.View3d((1, 0, 0), (0, 1, 0), (0, 0, 1), (0, 0, 0), -1.0, 1.0)
        req = liveviz.pack_request(8, 8, view3d=v)
        self.assertEqual(len(req), 16 + 14 * 8)


class LiveVizJpegTests(unittest.TestCase):
    def serve(self, jpeg, pixel=(200, 30, 30), color=True):
        self.seen = []
        srv = FakeCcsServer(node_sizes=(1,), close_on_unknown=(jpeg == "close"))
        srv.register("lvConfig", lambda pe, d: struct.pack("!iiii", 1, int(color), 0, 0))
        srv.register("lvImage", lv_image_handler(pixel, jpeg=jpeg, seen=self.seen))
        self.addCleanup(srv.close)
        s = ccsio.Server("127.0.0.1", srv.port, timeout=5)
        return s, liveviz.get_config(s)

    def test_v2_request(self):
        # liveVizRequest::pupNetwork: version, code, wid, ht, then for
        # version >= 2 compressionType and compressionQuality, all int32
        self.assertEqual(liveviz.pack_request(640, 480, compression=liveviz.COMPRESS_JPEG, quality=80),
                         struct.pack("!iiiiii", 2, 1, 640, 480, 1, 80))
        self.assertEqual(liveviz.pack_request(640, 480), struct.pack("!iiii", 1, 1, 640, 480))

    @unittest.skipUnless(HAVE_PIL, "no Pillow")
    def test_jpeg_decode(self):
        s, cfg = self.serve(True)
        img = liveviz.get_image(s, 64, 48, config=cfg, compression=liveviz.COMPRESS_JPEG, quality=90)
        self.assertEqual(self.seen[-1], (2, 1, 90, 64, 48))
        self.assertEqual((img.width, img.height, img.channels, len(img.pixels)), (64, 48, 3, 64 * 48 * 3))
        self.assertLess(img.wire_bytes, 64 * 48 * 3 // 4)        # a flat image compresses well
        for got, want in zip(img.pixels[:3], (200, 30, 30)):
            self.assertLess(abs(got - want), 8)                    # JPEG is lossy

    @unittest.skipUnless(HAVE_PIL, "no Pillow")
    def test_jpeg_grey(self):
        s, cfg = self.serve(True, pixel=128, color=False)
        img = liveviz.get_image(s, 20, 10, config=cfg, compression=liveviz.COMPRESS_JPEG, quality=75)
        self.assertEqual((img.channels, len(img.pixels)), (1, 200))
        self.assertLess(abs(img.pixels[0] - 128), 4)

    def test_jpeg_hang(self):
        # a job that holds the request with no reply: a timeout, not a stall
        s, cfg = self.serve("hang")
        t0 = time.time()
        with self.assertRaises(ccsio.CcsTimeout):
            liveviz.get_image(s, 8, 8, config=cfg, timeout=0.3, compression=liveviz.COMPRESS_JPEG,
                              quality=75)
        self.assertLess(time.time() - t0, 3)
        self.assertEqual(len(liveviz.get_image(s, 8, 8, config=cfg).pixels), 192)   # raw still works

    def test_no_libjpeg(self):
        # classic Charm++ without libjpeg: an empty reply
        s, cfg = self.serve("empty")
        with self.assertRaises(ValueError):
            liveviz.get_image(s, 8, 8, config=cfg, compression=liveviz.COMPRESS_JPEG, quality=75)
        self.assertEqual(len(liveviz.get_image(s, 8, 8, config=cfg).pixels), 192)   # raw still works

    def test_no_libjpeg_closes(self):
        # reconverse without libjpeg: a 0-byte reply closes the socket
        s, cfg = self.serve("close")
        with self.assertRaises(ccsio.CcsNoReply):           # a CcsError, closed before any reply byte
            liveviz.get_image(s, 8, 8, config=cfg, compression=liveviz.COMPRESS_JPEG, quality=75)


class PerfTests(unittest.TestCase):
    def test_decode(self):
        buf = struct.pack("<ii", 2, 4)
        buf += struct.pack("<h", 2) + struct.pack("<hB", 3, 150) + struct.pack("<hB", 10000, 20)
        buf += struct.pack("<h", 0)
        sd = perf.decode_sumdetail(buf)
        self.assertEqual((sd.num_bins, sd.num_procs), (2, 4))
        self.assertEqual(sd.bins[0], [(3, 60.0), (10000, 8.0)])
        self.assertEqual(sd.bins[1], [])
        self.assertEqual(sd.totals(), [68.0, 0.0])
        self.assertEqual(sd.by_ep(), {3: 30.0, 10000: 4.0})
        self.assertIsNone(perf.decode_sumdetail(struct.pack("<i", 0)))
        with self.assertRaises(ValueError):
            perf.decode_sumdetail(buf + b"\0")

    def test_sts(self):
        with tempfile.NamedTemporaryFile("w", suffix=".sts", delete=False) as f:
            f.write("VERSION 9.0\nENTRY CHARE 0 Hello(CkArgMsg* impl_msg) 1 0\n"
                    "ENTRY CHARE 7 \"SayHi(int a, int b)\" 3 1\n"
                    "ENTRY CHARE 9 \"operator<<(int)\" 3 -1\nEND\n")
        try:
            names = perf.read_sts_entries(f.name)
        finally:
            os.unlink(f.name)
        self.assertEqual(names, {0: "Hello(CkArgMsg* impl_msg)", 7: "SayHi(int a, int b)",
                                 9: "operator<<(int)"})
        self.assertEqual(perf.ep_name(names, 7), "SayHi")
        self.assertEqual(perf.ep_name(names, 10000), "other")
        self.assertEqual(perf.ep_name(names, 42), "ep42")

    def test_fetch_sts(self):
        srv = FakeCcsServer(node_sizes=(1,))
        srv.register(perf.STS_HANDLER, lambda pe, d: b'VERSION 9\nENTRY CHARE 5 "go(int)" 1 0\nEND\n')
        try:
            s = ccsio.Server("127.0.0.1", srv.port, timeout=5)
            self.assertEqual(perf.fetch_sts(s), {5: "go(int)"})
            srv.register(perf.STS_HANDLER, lambda pe, d: b"")
            self.assertEqual(perf.fetch_sts(s), {})
        finally:
            srv.close()

    # Bytes written by charm4py.loadfmt: pin the
    # format the two repositories share.
    C4P_STS = (b'ENTRY CHARE 12 "Cell.work" 0 0\nENTRY CHARE 13 "Cell.__init__" 0 0\n'
               b'ENTRY CHARE 10001 "charm.scheduled callables" 0 0\nENTRY CHARE 10002 "resumed coroutine" 0 0\n')
    # one bin, 2 PEs: Cell.work 37.5 %, Cell.__init__ 25 %
    C4P_SUMDETAIL = bytes.fromhex("010000000200000002000c005e0d003e")

    def test_charm4py_handlers(self):
        srv = FakeCcsServer(node_sizes=(1,), close_on_unknown=True)
        srv.register(perf.C4P_STS_HANDLER, lambda pe, d: self.C4P_STS)
        srv.register(perf.C4P_HANDLER, lambda pe, d: self.C4P_SUMDETAIL)
        try:
            s = ccsio.Server("127.0.0.1", srv.port, timeout=5)
            names = perf.fetch_sts(s, handler=perf.C4P_STS_HANDLER)
            self.assertEqual(perf.ep_name(names, 12), "Cell.work")
            self.assertEqual(perf.ep_name(names, 10002), "resumed coroutine")
            sd = perf.fetch(s, handler=perf.C4P_HANDLER)
            self.assertEqual((sd.num_bins, sd.num_procs), (1, 2))
            self.assertEqual(sd.by_ep(), {12: 37.6, 13: 24.8})
            with self.assertRaises(ccsio.CcsError):      # the C++ handler: not there
                perf.fetch(s)
        finally:
            srv.close()


class ObjLoadTests(unittest.TestCase):
    @staticmethod
    def snapshot_bytes(pes):
        # pes: list of (pe, now, total, idle, [(om, oid, wall, mig)])
        out = struct.pack("<i", len(pes))
        for pe, now, total, idle, objs in pes:
            out += struct.pack("<idddi", pe, now, total, idle, len(objs))
            for om, oid, wall, mig in objs:
                out += struct.pack("<QidB", oid, om, wall, mig)
        return out

    def test_fetch_any_prefers_trace_then_database(self):
        one = self.snapshot_bytes([(0, 1.0, 0.5, 0.5, [(3, 100, 0.5, 1)])])
        two = self.snapshot_bytes([(0, 1.0, 0.5, 0.5, [(3, 200, 0.5, 1), (3, 201, 0.1, 1)])])
        srv = FakeCcsServer()
        try:
            s = ccsio.Server("127.0.0.1", srv.port)
            with self.assertRaises((ValueError, ccsio.CcsError)):
                objload.fetch_any(s)                       # neither handler
            srv.register(objload.LB_HANDLER, lambda pe, d: one)
            snap, h = objload.fetch_any(s)
            self.assertEqual((h, snap.num_objs), (objload.LB_HANDLER, 1))
            srv.register(objload.TRACE_HANDLER, lambda pe, d: two)
            snap, h = objload.fetch_any(s)
            self.assertEqual((h, snap.num_objs), (objload.TRACE_HANDLER, 2))
            snap, h = objload.fetch_any(s, h)              # settled: no probing
            self.assertEqual(h, objload.TRACE_HANDLER)
            self.assertEqual(srv.requests[-1][0], objload.TRACE_HANDLER)
        finally:
            srv.close()

    # A reply written by charm4py.loadfmt.encode_objloads
    # (charm4py 2): PE 0 with array 3 element (5,), group 7 and the mainchare;
    # PE 1 with array 3 element (2, 3).
    C4P_OBJLOADS = bytes.fromhex(
        "02000000000000000000000000005940000000000000244000000000000010400300000005000000"
        "0000000003000000000000000000044001000000000000000007000000000000000000f03f003412"
        "000000000000ffffffff000000000000e03f00010000000000000000205940000000000000244000"
        "0000000000f03f01000000030000000200000003000000000000000000224001")

    def test_charm4py_reply(self):
        snap = objload.decode(self.C4P_OBJLOADS)
        self.assertEqual(sorted(snap.pes), [0, 1])
        p0 = snap.pes[0]
        self.assertEqual((p0.now, p0.total, p0.idle), (100.0, 10.0, 4.0))
        self.assertEqual(p0.objs, {(3, 5): 2.5, (7, 0): 1.0, (-1, 0x1234): 0.5})
        self.assertEqual(p0.migratable, {(3, 5): True, (7, 0): False, (-1, 0x1234): False})
        self.assertEqual(snap.pes[1].objs, {(3, (2 << 32) | 3): 9.0})

    def test_fetch_any_finds_charm4py_last(self):
        srv = FakeCcsServer(close_on_unknown=True)
        srv.register(objload.C4P_HANDLER, lambda pe, d: self.C4P_OBJLOADS)
        try:
            s = ccsio.Server("127.0.0.1", srv.port)
            snap, h = objload.fetch_any(s)
            self.assertEqual((h, snap.num_objs), (objload.C4P_HANDLER, 4))
            self.assertEqual([r[0] for r in srv.requests if r[0] != "ccs_getinfo"],
                             [objload.TRACE_HANDLER, objload.LB_HANDLER, objload.C4P_HANDLER])
        finally:
            srv.close()

    def test_decode_and_diff(self):
        a = objload.decode(self.snapshot_bytes([
            (1, 10.0, 9.0, 1.0, [(7, 100, 2.0, 1)]),
            (0, 10.0, 9.0, 3.0, [(7, 101, 1.0, 1), (7, 102, 0.5, 0)])]))
        self.assertEqual((a.num_pes, a.num_objs), (2, 3))
        self.assertEqual(a.pes[0].objs[(7, 101)], 1.0)
        self.assertFalse(a.pes[0].migratable[(7, 102)])
        b = objload.decode(self.snapshot_bytes([
            (0, 11.0, 10.0, 3.2, [(7, 101, 1.6, 1), (7, 102, 0.5, 0), (7, 100, 0.3, 1)]),  # 100 migrated in
            (1, 11.0, 10.0, 1.9, [(7, 103, 0.1, 1)])]))                                  # 103 is new
        d = objload.diff(a, b)
        self.assertAlmostEqual(d.pes[0].seconds, 1.0)
        self.assertAlmostEqual(d.pes[0].idle, 0.2)
        self.assertEqual({k: round(v, 9) for k, v in d.pes[0].objs.items()},
                         {(7, 101): 0.6, (7, 100): 0.3})   # 102 unchanged: omitted
        self.assertEqual({k: round(v, 9) for k, v in d.pes[1].objs.items()}, {(7, 103): 0.1})
        self.assertAlmostEqual(d.pes[0].utilization(), 0.9)
        self.assertEqual(d.all_objs(), {(7, 101), (7, 100), (7, 103)})
        first = objload.diff(None, a)
        self.assertEqual(first.pes[1].seconds, 0.0)
        self.assertEqual(first.pes[1].objs, {(7, 100): 2.0})
        with self.assertRaises(ValueError):
            objload.decode(self.snapshot_bytes([]) + b"x")

    def test_diff_migration_ghost_entries(self):
        # CkPerfObjLoads keeps a migrated chare's frozen lifetime total on its
        # old PE for OBJ_EXPIRE (60 s) while its new PE accumulates from 0.
        # Test both old_pe < new_pe (obj 200: PE 0 -> PE 1) and
        # new_pe < old_pe (obj 201: PE 1 -> PE 0).
        s1 = objload.decode(self.snapshot_bytes([
            (0, 100.0, 99.0, 0.0, [(7, 200, 378.56, 1), (7, 201, 0.06, 1)]),
            (1, 100.0, 99.0, 0.0, [(7, 200, 0.06, 1),   (7, 201, 350.00, 1)]),
        ]))
        s2 = objload.decode(self.snapshot_bytes([
            (0, 101.0, 100.0, 0.0, [(7, 200, 378.56, 1), (7, 201, 0.12, 1)]),
            (1, 101.0, 100.0, 0.0, [(7, 200, 0.12, 1),   (7, 201, 350.00, 1)]),
        ]))
        d = objload.diff(s1, s2)
        self.assertEqual({k: round(v, 9) for k, v in d.pes[0].objs.items()},
                         {(7, 201): 0.06})
        self.assertEqual({k: round(v, 9) for k, v in d.pes[1].objs.items()},
                         {(7, 200): 0.06})
        self.assertAlmostEqual(d.pes[0].utilization(), 0.06)
        self.assertAlmostEqual(d.pes[1].utilization(), 0.06)
        self.assertEqual(sum(len(p.objs) for p in d.pes.values()), 2)


if __name__ == "__main__":
    unittest.main()
