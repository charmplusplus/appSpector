import argparse
import os
import struct
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from fake_server import HANG, FakeCcsServer
from ccsio import perf

try:
    import tkinter as tk
    _root = tk.Tk()
    _root.destroy()
    HAVE_TK = True
except Exception:
    HAVE_TK = False

try:
    import PIL.Image  # noqa: F401
    V_HAVE_PIL = True
except ImportError:
    V_HAVE_PIL = False


def perf_reply(n_bins=1000):
    buf = struct.pack("<ii", n_bins, 2)
    for b in range(n_bins):
        buf += struct.pack("<h", 2) + struct.pack("<hB", 3, 150) + struct.pack("<hB", 10000, 25)
    return buf


class ColumnTests(unittest.TestCase):
    def test_column(self):
        from appspector.viewer import column_from_sumdetail
        by_ep, total = column_from_sumdetail(perf.decode_sumdetail(perf_reply(10)))
        self.assertEqual(by_ep, {3: 60.0, 10000: 10.0})
        self.assertEqual(total, 70.0)


class StatusLineTests(unittest.TestCase):
    """Notices (replies to a click or to Balance) hold the line against the
    frame counter for a while; alerts (polling errors) show at once."""

    class Var:
        def set(self, text):
            self.text = text

    def setUp(self):
        from appspector.viewer import StatusLine
        self.now = 100.0
        self.var = self.Var()
        self.line = StatusLine(self.var, hold=4.0, clock=lambda: self.now)

    def test_routine_without_notice(self):
        self.line.routine("frame 1")
        self.line.routine("frame 2")
        self.assertEqual(self.var.text, "frame 2")

    def test_notice_holds_then_expires(self):
        self.line.routine("frame 1")
        self.line.notice("inject at (0.13, 0.25): injected 2000 into 15 cells")
        self.now += 3.9
        self.line.routine("frame 20")
        self.assertEqual(self.var.text, "inject at (0.13, 0.25): injected 2000 into 15 cells")
        self.now += 0.2
        self.line.routine("frame 21")
        self.assertEqual(self.var.text, "frame 21")

    def test_new_notice_restarts_hold(self):
        self.line.notice("inject at (0.50, 0.50): sent, waiting for the reply ...")
        self.now += 3.0
        self.line.notice("inject at (0.50, 0.50): no reply (job has no pfieldInject handler)")
        self.now += 3.0
        self.line.routine("frame 30")
        self.assertIn("no reply", self.var.text)

    def test_alert_shows_at_once_and_ends_notice(self):
        self.line.notice("balance: done")
        self.line.alert("image: the job is gone (connection refused)")
        self.assertEqual(self.var.text, "image: the job is gone (connection refused)")
        self.line.routine("frame 5")           # not held: the next frame replaces it
        self.assertEqual(self.var.text, "frame 5")


class PacerTests(unittest.TestCase):
    def test_fast_requests_keep_the_interval(self):
        from appspector.viewer import Pacer
        p = Pacer(0.2)
        for _ in range(20):
            self.assertAlmostEqual(p.wait(0.02), 0.18)

    def test_slow_requests_back_off_to_the_latency(self):
        from appspector.viewer import Pacer
        p = Pacer(0.2)
        self.assertAlmostEqual(p.wait(2.0), 2.0)        # first sample seeds the average
        for _ in range(20):
            w = p.wait(2.0)
        self.assertAlmostEqual(w, 2.0)                  # idle as long as busy, not back to back

    def test_backoff_is_capped(self):
        from appspector.viewer import Pacer
        p = Pacer(0.2, max_wait=5.0)
        self.assertEqual(p.wait(30.0), 5.0)
        self.assertEqual(Pacer(10.0, max_wait=5.0).wait(0.0), 10.0)   # the interval is never cut

    def test_recovers_when_requests_speed_up(self):
        from appspector.viewer import Pacer
        p = Pacer(0.2)
        for _ in range(10):
            p.wait(2.0)
        waits = [p.wait(0.02) for _ in range(15)]
        self.assertGreater(waits[0], 1.0)               # smoothed: one fast request is not enough
        self.assertTrue(all(a >= b for a, b in zip(waits, waits[1:])))
        self.assertAlmostEqual(waits[-1], 0.18)

    def test_fixed_rate(self):
        from appspector.viewer import Pacer
        p = Pacer(0.2, adaptive=False)
        self.assertEqual(p.wait(2.0), 0.0)
        self.assertAlmostEqual(p.wait(0.05), 0.15)

    def test_poller_waits_after_a_slow_request(self):
        import queue
        from appspector.viewer import Poller

        def fn():
            time.sleep(0.03)
            return 1
        out = queue.Queue()
        p = Poller(fn, 0.001, out)
        p.start()
        for _ in range(5):
            out.get(timeout=5)
        p.stop.set()
        p.join(timeout=2)
        self.assertGreaterEqual(p.period, 0.05)         # 30 ms request, then ~30 ms quiet


@unittest.skipUnless(HAVE_TK, "no Tk display")
class ViewerSmokeTest(unittest.TestCase):
    def test_polls_both_panes(self):
        from appspector import viewer as V
        srv = FakeCcsServer(node_sizes=(2,))
        srv.register("lvConfig", lambda pe, d: struct.pack("!iiii", 1, 1, 1, 0))

        def image(pe, d):
            v, code, w, h = struct.unpack("!iiii", d[:16])
            return bytes([200, 30, 30]) * (w * h)
        srv.register("lvImage", image)
        srv.register(perf.HANDLER, lambda pe, d: perf_reply())
        srv.register("LBObjLoads", lambda pe, d: struct.pack("<i", 0))
        try:
            args = argparse.Namespace(
                host="127.0.0.1", port=srv.port, key=None, size=(120, 80), image_ms=50,
                perf_ms=50, fixed_rate=False, sts=None, no_image=False, no_perf=False, timeout=5.0, pane="ep",
                inject="pfieldInject", inject_count=2000, inject_sigma=0.03, balance="pfieldBalance")
            root = tk.Tk()
            root.withdraw()
            v = V.Viewer(root, args)
            deadline = time.time() + 5
            while time.time() < deadline and (v.frames < 2 or len(v.columns) < 2):
                root.update()
                time.sleep(0.02)
            self.assertGreaterEqual(v.frames, 2, v.status.get())
            self.assertGreaterEqual(len(v.columns), 2)
            self.assertEqual(v.columns[-1][0], {3: 60.0, 10000: 10.0})
            self.assertIn("frame", v.status.get())
            # each utilization request drains one stored second; pacing would let them pile up
            self.assertTrue(v.image_poller.pacer.adaptive)
            self.assertFalse(v.perf_poller.pacer.adaptive)
            v.close()
        finally:
            srv.close()


@unittest.skipUnless(HAVE_TK, "no Tk display")
class ObjectsPaneTest(unittest.TestCase):
    def test_objects_pane(self):
        from appspector import viewer as V
        from ccsio import objload
        srv = FakeCcsServer(node_sizes=(2,))
        state = {"t": 0.0}

        def loads(pe, d):
            state["t"] += 0.5
            t = state["t"]
            out = struct.pack("<i", 2)
            for p in (0, 1):
                out += struct.pack("<idddi", p, t, t, 0.1 * t, 3)
                for k in range(3):
                    out += struct.pack("<QidB", 100 + 10 * p + k, 9, (0.2 + 0.05 * k) * t, 1)
            return out
        srv.register(objload.HANDLER, loads)
        try:
            args = argparse.Namespace(
                host="127.0.0.1", port=srv.port, key=None, size=(120, 80), image_ms=50,
                perf_ms=50, fixed_rate=False, sts=None, no_image=True, no_perf=False, timeout=5.0, pane="objects",
                inject="pfieldInject", inject_count=2000, inject_sigma=0.03, balance="pfieldBalance")
            root = tk.Tk()
            root.withdraw()
            v = V.Viewer(root, args)
            deadline = time.time() + 5
            while time.time() < deadline and v.intervals < 3:
                root.update()
                time.sleep(0.02)
            self.assertGreaterEqual(v.intervals, 3)
            iv = v.interval
            self.assertEqual(sorted(iv.pes), [0, 1])
            self.assertAlmostEqual(iv.pes[1].seconds, 0.5)
            self.assertAlmostEqual(iv.pes[1].utilization(), (0.2 + 0.25 + 0.3), places=6)
            self.assertEqual(len(V.color_for_object((9, 100))), 7)
            # a job without the ep stream: that view is disabled, the flip stays on objects
            self.assertEqual(str(v.view_buttons["ep"].cget("state")), "disabled")
            self.assertEqual(v.view.get(), "objects")
            v.view.set("objects"); v.redraw_bottom()
            self.assertGreater(len(v.perf_canvas.find_all()), 5)
            v.view.set("grid"); v.redraw_bottom()
            items = len(v.perf_canvas.find_all())
            self.assertGreaterEqual(items, 2 + 1)          # two PE squares (+ labels) + caption
            v.per_process.set(True); v.redraw_bottom()
            self.assertLess(len(v.perf_canvas.find_all()), items)   # one process square instead of two
            self.assertEqual(V.utilization_color(0.0), "#2800ff")
            self.assertEqual(V.utilization_color(1.0), "#ff0028")
            self.assertNotEqual(V.color_for_object((9, 100)), V.color_for_object((9, 101)))
            v.close()
        finally:
            srv.close()


@unittest.skipUnless(HAVE_TK, "no Tk display")
class InteractionTest(unittest.TestCase):
    def test_click_and_balance(self):
        from appspector import viewer as V
        from ccsio import objload
        seen = []
        # like reconverse: unknown handlers (here the sts and ep stream) close the connection
        srv = FakeCcsServer(node_sizes=(1,), close_on_unknown=True)
        srv.register("lvConfig", lambda pe, d: struct.pack("!iiii", 1, 1, 1, 0))
        srv.register("lvImage", lambda pe, d: bytes(3 * struct.unpack("!iiii", d[:16])[2] * struct.unpack("!iiii", d[:16])[3]))
        srv.register(objload.HANDLER, lambda pe, d: struct.pack("<i", 0))
        srv.register("pfieldInject", lambda pe, d: (seen.append(("inject", struct.unpack("!dddi", d))), b"injected 7")[1])
        srv.register("pfieldBalance", lambda pe, d: (seen.append(("balance", d)), b"balancing")[1])
        try:
            args = argparse.Namespace(
                host="127.0.0.1", port=srv.port, key=None, size=(200, 100), image_ms=50,
                perf_ms=50, fixed_rate=False, sts=None, no_image=False, no_perf=False, timeout=5.0, pane="objects",
                inject="pfieldInject", inject_count=7, inject_sigma=0.05, balance="pfieldBalance")
            root = tk.Tk()
            root.withdraw()
            v = V.Viewer(root, args)
            v.status_line.hold = 60.0      # longer than the test, however slow the box
            deadline = time.time() + 5
            while time.time() < deadline and v.server is None:
                root.update()
                time.sleep(0.02)
            # let the missing ep stream switch its pane off first: that is a notice too
            deadline = time.time() + 5
            while time.time() < deadline and str(v.view_buttons["ep"].cget("state")) != "disabled":
                root.update()
                time.sleep(0.02)
            class Ev: x, y = 50, 25
            v.on_image_click(Ev())
            self.assertEqual(v.status.get(), "inject at (0.25, 0.25): sent, waiting for the reply ...")
            deadline = time.time() + 5
            while time.time() < deadline and "injected" not in v.status.get():
                root.update()
                time.sleep(0.02)
            # the reply stays on the status line while frames keep arriving
            frames = v.frames
            deadline = time.time() + 5
            while time.time() < deadline and v.frames < frames + 3:
                root.update()
                time.sleep(0.02)
            self.assertGreaterEqual(v.frames, frames + 3)
            self.assertEqual(v.status.get(), "inject at (0.25, 0.25): injected 7")
            v.request_balance()
            deadline = time.time() + 5
            while time.time() < deadline and len(seen) < 2:
                root.update()
                time.sleep(0.02)
            kinds = {k for k, _ in seen}
            self.assertEqual(kinds, {"inject", "balance"})
            self.assertFalse(v.has_ep_stream)       # probed, found missing, bars kept working
            self.assertTrue(v.has_objects)
            inj = [d for k, d in seen if k == "inject"][0]
            self.assertAlmostEqual(inj[0], 0.25); self.assertAlmostEqual(inj[1], 0.25)
            self.assertAlmostEqual(inj[2], 0.05); self.assertEqual(inj[3], 7)
            v.close()
        finally:
            srv.close()


@unittest.skipUnless(HAVE_TK, "no Tk display")
class JpegImageTest(unittest.TestCase):
    """--jpeg: JPEG frames when the job can send them, else raw ones after
    JPEG_TRIES JPEG attempts in a row came back empty, with the reason on
    the status line."""

    def run_viewer(self, jpeg, quality=60, pillow=True, flaky=0, frames=6, probe=0.3, delay=0.0):
        from unittest import mock
        from fake_server import lv_image_handler
        from appspector import viewer as V
        seen = []
        srv = FakeCcsServer(node_sizes=(1,), close_on_unknown=(jpeg == "close"))
        srv.register("lvConfig", lambda pe, d: struct.pack("!iiii", 1, 1, 0, 0))
        srv.register("lvImage", lv_image_handler(jpeg=jpeg, seen=seen, flaky=flaky, delay=delay))
        try:
            args = argparse.Namespace(
                host="127.0.0.1", port=srv.port, key=None, size=(120, 80), image_ms=30,
                perf_ms=50, sts=None, no_image=False, no_perf=True, timeout=5.0, pane="objects",
                inject="pfieldInject", inject_count=2000, inject_sigma=0.03, balance="pfieldBalance",
                jpeg=quality, fixed_rate=True)
            root = tk.Tk()
            root.withdraw()
            with mock.patch.object(V, "pillow_available", return_value=pillow), \
                    mock.patch.object(V, "JPEG_PROBE_SECONDS", probe):
                v = V.Viewer(root, args)
                deadline = time.time() + 5
                while time.time() < deadline and v.frames < frames:
                    root.update()
                    time.sleep(0.02)
            self.assertGreaterEqual(v.frames, frames, v.status.get())
            result = seen, v.status.get(), v.image_note
            v.close()
            return result
        finally:
            srv.close()

    @unittest.skipUnless(V_HAVE_PIL, "no Pillow")
    def test_jpeg_frames(self):
        seen, status, note = self.run_viewer(True, frames=3)
        self.assertTrue(all(r[:3] == (2, 1, 60) for r in seen), seen)
        self.assertIn("JPEG q60", status)

    def test_fallback_when_job_hangs(self):
        # a job that holds JPEG requests with no reply
        from appspector.viewer import JPEG_TRIES
        t0 = time.time()
        seen, status, note = self.run_viewer("hang")
        self.assertEqual([r[1] for r in seen[:2 * JPEG_TRIES]], [1, 0] * JPEG_TRIES)
        self.assertTrue(all(r[:2] == (1, 0) for r in seen[2 * JPEG_TRIES:]), seen)
        self.assertEqual(note, "  raw (JPEG timed out)")
        self.assertIn("got no reply within", status)
        self.assertLess(time.time() - t0, 4.5)     # the short probe timeout, not --timeout (5 s)

    @unittest.skipUnless(V_HAVE_PIL, "no Pillow")
    def test_slow_link_keeps_jpeg(self):
        # every reply takes longer than the probe timeout: the first JPEG try
        # times out, the raw frame after it sets the pace, and the next JPEG
        # try gets JPEG_PROBE_RAW times that and succeeds
        seen, status, note = self.run_viewer(True, frames=3, probe=0.3, delay=0.4)
        self.assertEqual([r[1] for r in seen[:3]], [1, 0, 1])
        self.assertIn("JPEG q60", note)
        self.assertNotIn("JPEG off", status)

    def test_fallback_when_job_closes(self):
        from appspector.viewer import JPEG_TRIES
        seen, status, note = self.run_viewer("close")
        # each JPEG try that gets nothing is followed by a raw request for that frame
        self.assertEqual([r[1] for r in seen[:2 * JPEG_TRIES]], [1, 0] * JPEG_TRIES)
        self.assertTrue(all(r[:2] == (1, 0) for r in seen[2 * JPEG_TRIES:]), seen)
        self.assertEqual(note, "  raw (job has no JPEG)")
        self.assertIn("JPEG off", status)          # a notice: held over the frame lines

    def test_fallback_on_empty_reply(self):
        from appspector.viewer import JPEG_TRIES
        seen, status, note = self.run_viewer("empty")
        self.assertEqual(sum(1 for r in seen if r[1] == 1), JPEG_TRIES)
        self.assertEqual(note, "  raw (job has no JPEG)")

    @unittest.skipUnless(V_HAVE_PIL, "no Pillow")
    def test_transient_miss_keeps_jpeg(self):
        # one closed connection before the first JPEG frame is a hiccup, not
        # a job without libjpeg: that frame comes raw, JPEG carries on
        seen, status, note = self.run_viewer(True, flaky=1)
        self.assertEqual([r[1] for r in seen[:3]], [1, 0, 1])
        self.assertTrue(all(r[1] == 1 for r in seen[2:]), seen)
        self.assertIn("JPEG q60", note)
        self.assertNotIn("JPEG off", status)

    def test_no_pillow(self):
        seen, status, note = self.run_viewer(True, pillow=False, frames=3)
        self.assertTrue(all(r[:2] == (1, 0) for r in seen), seen)  # never asks for JPEG
        self.assertIn("raw (no Pillow for JPEG)", status)

    def test_quality_option(self):
        from appspector import viewer as V
        import argparse
        self.assertEqual(V.jpeg_quality("40"), 40)
        with self.assertRaises(argparse.ArgumentTypeError):
            V.jpeg_quality("0")


@unittest.skipUnless(HAVE_TK, "no Tk display")
class Charm4pyPanesTest(unittest.TestCase):
    """A charm4py job that called charm4py.appspector.serve(): no Charm++
    load handlers (reconverse closes the connection on them), its own three."""

    def test_uses_the_charm4py_handlers(self):
        from appspector import viewer as V
        from ccsio import objload
        import test_ccsio as T
        srv = FakeCcsServer(node_sizes=(2,), close_on_unknown=True)
        state = {"t": 0.0}

        def loads(pe, d):
            state["t"] += 1.0
            t = state["t"]
            out = struct.pack("<i", 2)
            for p in (0, 1):
                out += struct.pack("<idddi", p, 100.0 + t, t, (0.5 - 0.3 * p) * t, 1)
                out += struct.pack("<QidB", p, 3, (0.5 + 0.3 * p) * t, 1)
            return out
        srv.register(perf.C4P_STS_HANDLER, lambda pe, d: T.PerfTests.C4P_STS)
        srv.register(perf.C4P_HANDLER, lambda pe, d: T.PerfTests.C4P_SUMDETAIL)
        srv.register(objload.C4P_HANDLER, loads)
        try:
            args = argparse.Namespace(
                host="127.0.0.1", port=srv.port, key=None, size=(120, 80), image_ms=50,
                perf_ms=50, fixed_rate=False, sts=None, no_image=True, no_perf=False, timeout=5.0, pane="ep",
                inject="pfieldInject", inject_count=2000, inject_sigma=0.03, balance="pfieldBalance")
            root = tk.Tk()
            root.withdraw()
            v = V.Viewer(root, args)
            deadline = time.time() + 5
            while time.time() < deadline and (v.intervals < 3 or len(v.columns) < 2):
                root.update()
                time.sleep(0.02)
            self.assertEqual(v.ep_handler, perf.C4P_HANDLER)
            self.assertEqual(v.objload_handler, objload.C4P_HANDLER)
            self.assertIn("charm4py loads", v.status.get())
            self.assertEqual(perf.ep_name(v.names, 12), "Cell.work")
            self.assertTrue(v.has_ep_stream and v.has_objects)
            self.assertEqual(v.columns[-1][0], {12: 37.6, 13: 24.8})
            iv = v.interval
            self.assertAlmostEqual(iv.pes[0].utilization(), 0.5)
            self.assertAlmostEqual(iv.pes[1].utilization(), 0.8)
            for view in ("ep", "objects", "grid"):
                v.view.set(view); v.redraw_bottom()
                self.assertGreater(len(v.perf_canvas.find_all()), 3, view)
            # the Charm++ handlers: only the names probe, once; nothing else
            asked = [r[0] for r in srv.requests]
            self.assertEqual(asked.count(perf.STS_HANDLER), 1)
            for h in (perf.HANDLER, objload.TRACE_HANDLER, objload.LB_HANDLER):
                self.assertNotIn(h, asked)
            v.close()
        finally:
            srv.close()

    def test_sts_file_still_detects_charm4py(self):
        """--sts gives the names; the job is still recognised as a charm4py
        one, so the over-time pane asks the charm4py handler."""
        from appspector import viewer as V
        from ccsio import objload
        import tempfile
        import test_ccsio as T
        sts = os.path.join(tempfile.mkdtemp(), "demo.util.sts")
        with open(sts, "w") as f:
            f.write(T.PerfTests.C4P_STS.decode().replace("Cell.work", "FromFile.work"))
        srv = FakeCcsServer(node_sizes=(2,), close_on_unknown=True)
        srv.register(perf.C4P_STS_HANDLER, lambda pe, d: T.PerfTests.C4P_STS)
        srv.register(perf.C4P_HANDLER, lambda pe, d: T.PerfTests.C4P_SUMDETAIL)
        try:
            args = argparse.Namespace(
                host="127.0.0.1", port=srv.port, key=None, size=(120, 80), image_ms=50,
                perf_ms=50, fixed_rate=False, sts=sts, no_image=True, no_perf=False, timeout=5.0, pane="ep",
                inject="pfieldInject", inject_count=2000, inject_sigma=0.03, balance="pfieldBalance")
            root = tk.Tk()
            root.withdraw()
            v = V.Viewer(root, args)
            deadline = time.time() + 5
            while time.time() < deadline and v.intervals < 2:
                root.update()
                time.sleep(0.02)
            self.assertEqual(v.ep_handler, perf.C4P_HANDLER)
            self.assertEqual(v.objload_handler, objload.C4P_HANDLER)
            self.assertEqual(perf.ep_name(v.names, 12), "FromFile.work")
            self.assertIn(perf.C4P_HANDLER, [r[0] for r in srv.requests])
            v.close()
        finally:
            srv.close()


@unittest.skipUnless(HAVE_TK, "no Tk display")
class JobGoneTests(unittest.TestCase):
    """The viewer stops polling when its job is gone or another job has
    taken over the port, and Reconnect starts it again."""
    KEY, OTHER = "12" * 16, "34" * 16

    def setUp(self):
        from appspector import viewer as V
        from ccsio import protocol as P
        self.V, self.P = V, P
        self.saved = V.GONE_SECONDS
        V.GONE_SECONDS = 0.5
        self.srv = FakeCcsServer(node_sizes=(2,), key=P.parse_key(self.KEY))
        self.srv.register("lvConfig", lambda pe, d: struct.pack("!iiii", 1, 1, 1, 0))
        self.srv.register("lvImage", lambda pe, d: bytes(3 * struct.unpack("!i", d[8:12])[0]
                                                         * struct.unpack("!i", d[12:16])[0]))
        self.srv.register("LBObjLoads", lambda pe, d: struct.pack("<i", 0))
        self.root = tk.Tk()
        self.root.withdraw()

    def tearDown(self):
        self.v.close()
        self.srv.close()
        self.V.GONE_SECONDS = self.saved

    def start(self, **kw):
        a = dict(host="127.0.0.1", port=self.srv.port, key=self.KEY, size=(60, 40), image_ms=30, perf_ms=30,
                 fixed_rate=True, sts=None, no_image=False, no_perf=False, timeout=5.0, pane="objects",
                 inject="pfieldInject", inject_count=1, inject_sigma=0.03, balance="pfieldBalance")
        a.update(kw)
        self.v = self.V.Viewer(self.root, argparse.Namespace(**a))

    def until(self, cond, secs=10.0):
        end = time.time() + secs
        while time.time() < end and not cond():
            self.root.update()
            time.sleep(0.01)
        self.assertTrue(cond(), self.v.status.get())

    def spin(self, secs):
        end = time.time() + secs
        while time.time() < end:
            self.root.update()
            time.sleep(0.01)

    def replace_job(self, key):
        self.srv.key = self.P.parse_key(key)
        self.srv._clients = []

    def quiet(self):
        """No poller is left talking to the port."""
        for p in (self.v.image_poller, self.v.perf_poller):
            if p is not None:
                p.join(timeout=5)
                self.assertFalse(p.is_alive())

    def test_another_job_on_the_port(self):
        self.start()
        self.until(lambda: self.v.frames >= 2 and self.v.intervals >= 1)
        self.replace_job(self.OTHER)
        self.until(lambda: self.v.stopped)
        self.assertIn("another job answers on port %d" % self.srv.port, self.v.status.get())
        self.quiet()

    def test_job_gone_without_image_pane(self):
        self.start(no_image=True)
        self.until(lambda: self.v.intervals >= 2)
        self.srv.close()
        self.until(lambda: self.v.stopped)
        self.assertIn("the job is gone", self.v.status.get())
        self.assertTrue(self.v.has_objects)         # the handler is not reported as missing
        self.quiet()

    def test_reconnect(self):
        self.start()
        self.until(lambda: self.v.frames >= 1 and self.v.intervals >= 1)
        self.replace_job(self.OTHER)
        self.until(lambda: self.v.stopped)
        self.assertEqual(self.v.reconnect_button.winfo_manager(), "pack")
        self.replace_job(self.KEY)
        frames, intervals = self.v.frames, self.v.intervals
        self.v.reconnect()
        self.until(lambda: self.v.frames > frames and self.v.intervals > intervals)
        self.assertFalse(self.v.stopped)
        self.assertEqual(self.v.reconnect_button.winfo_manager(), "")

    def test_short_outage_and_slow_job_do_not_stop_it(self):
        self.V.GONE_SECONDS = 30.0
        self.start()
        self.until(lambda: self.v.frames >= 1 and self.v.intervals >= 1)
        image = self.srv.handlers["lvImage"]
        self.srv.register("lvImage", lambda pe, d: None)        # dropped connections
        self.spin(0.5)
        self.assertFalse(self.v.stopped)
        self.V.GONE_SECONDS = 0.2
        self.v.args.timeout = 0.1
        for h in ("lvImage", "LBObjLoads"):
            self.srv.register(h, lambda pe, d: HANG)            # a job too busy to answer
        self.until(lambda: "timed out" in self.v.status.get())
        self.spin(1.0)
        self.assertFalse(self.v.stopped)
        self.v.args.timeout = 5.0
        self.srv.register("lvImage", image)
        self.srv.register("LBObjLoads", lambda pe, d: struct.pack("<i", 0))
        n = self.v.frames
        self.until(lambda: self.v.frames > n)

    def test_failed_first_connection_offers_reconnect(self):
        self.srv.key = None
        self.start()
        self.until(lambda: self.v.status.get().startswith("error:"))
        self.assertIn("server does not use authentication", self.v.status.get())
        self.assertEqual(self.v.reconnect_button.winfo_manager(), "pack")

    def recorded_job(self, answer):
        """start() with a job record, and answer for jobs.why_ended."""
        from appspector import jobs, sites
        self.job = jobs.Job(id="7", site="cl", program="pfield", args="", pes=2, port=1234, out="/o",
                            submitted=1.0, state="up", key=self.KEY)
        self.site = sites.Site("cl", scheduler="slurm", ssh="cl")
        for p in (mock.patch.object(jobs, "why_ended", side_effect=lambda site, job: answer[0]),
                  mock.patch.object(sites, "load_site", return_value=self.site)):
            p.start()
            self.addCleanup(p.stop)
        self.start(job=self.job)
        self.until(lambda: self.v.frames >= 1 and self.v.intervals >= 1)

    def test_says_why_the_job_ended(self):
        self.V.GONE_SECONDS = 30.0                  # the scheduler's answer ends the wait
        self.recorded_job([(True, "reached its time limit")])
        self.assertIn("pfield 7 on cl", self.root.title())
        self.srv.close()
        self.until(lambda: self.v.stopped)
        self.assertEqual(self.v.status.get(), "stopped: pfield 7 on cl reached its time limit")
        self.quiet()

    def test_reconnect_restores_the_forward(self):
        from appspector import jobs
        answer = [(False, "is still running")]
        self.recorded_job(answer)
        old, frames = self.srv, self.v.frames
        old.close()                                 # the forward, not the job
        self.until(lambda: "is still running" in self.v.status.get())
        self.assertTrue(self.v.stopped)
        self.srv = FakeCcsServer(node_sizes=(2,), key=self.P.parse_key(self.KEY))
        self.srv.handlers = old.handlers
        with mock.patch.object(jobs, "connect", return_value=("127.0.0.1", self.srv.port)) as connect, \
             mock.patch.object(jobs, "find_job", return_value=None):
            self.v.reconnect()
            self.until(lambda: self.v.frames > frames + 1)
            connect.assert_called_once_with(self.site, self.job)
        self.assertFalse(self.v.stopped)

    def test_failed_reconnect_asks_again(self):
        """The first question is still out when Reconnect fails: its late
        answer is about the old connection, so a new one is asked."""
        import threading
        from appspector import jobs
        self.recorded_job([(False, "unused")])
        late, asked = threading.Event(), []

        def why(site, job):
            asked.append(1)
            if len(asked) == 1:
                late.wait(10)
                return False, "is still running"
            return True, "was cancelled"
        with mock.patch.object(jobs, "why_ended", side_effect=why), \
             mock.patch.object(jobs, "find_job", return_value=None), \
             mock.patch.object(jobs, "connect", side_effect=jobs.L.LaunchError("no forward")):
            self.srv.close()
            self.until(lambda: self.v.stopped and asked)
            self.v.reconnect()
            self.until(lambda: "was cancelled" in self.v.status.get())
            late.set()
            self.spin(0.3)
            self.assertIn("was cancelled", self.v.status.get())
        self.assertEqual(len(asked), 2)

    def test_snapshot_and_recording(self):
        tmp = tempfile.mkdtemp()
        self.start(capture_dir=tmp, no_perf=True)
        self.until(lambda: self.v.frames >= 1)
        self.v.snapshot_button.invoke()
        self.until(lambda: "snapshot: " in self.v.status.get())
        with open(self.v.status.get().split("snapshot: ")[1], "rb") as f:
            self.assertEqual(f.read(8), b"\x89PNG\r\n\x1a\n")
        with mock.patch.object(self.V.capture, "make_movie", side_effect=self.V.capture.MovieError("no tools")):
            self.v.record_button.invoke()
            n = self.v.frames
            self.until(lambda: self.v.frames >= n + 3)
            self.assertEqual(str(self.v.record_button.cget("text")), "Stop recording")
            self.v.record_button.invoke()
            self.until(lambda: "no movie: no tools" in self.v.status.get())
        rec, = [d for d in os.listdir(tmp) if os.path.isdir(os.path.join(tmp, d))]
        self.assertGreaterEqual(len(os.listdir(os.path.join(tmp, rec))), 4)     # 3 frames and their list


if __name__ == "__main__":
    unittest.main()
