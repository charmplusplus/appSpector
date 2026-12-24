import argparse
import json
import os
import struct
import sys
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

import ccsio
from fake_server import FakeCcsServer

from appspector.graphpane import GraphFeed, headline, panels, short

try:
    import tkinter as tk
    tk.Tk().destroy()
    HAVE_TK = True
except Exception:
    HAVE_TK = False


class FakeGraphJob:
    """The gtInfo / gtSignature / gtStatus part of graphTyles' gt_server."""

    def __init__(self, srv, busy=0):
        self.graphs = [self.graph(1, 100, 500)]
        self.busy = busy                # status polls answered "queued" before a command is done
        self.commands, self.asked = {}, []
        srv.register("gtInfo", lambda pe, d: json.dumps({"ready": True, "graphs": self.graphs}).encode())
        srv.register("gtSignature", self.signature)
        srv.register("gtStatus", self.status)

    @staticmethod
    def graph(i, v, e):
        return {"graph": i, "kind": "uniform", "vertices": v, "edges": e, "directed": True, "partitions": 2}

    def signature(self, pe, d):
        self.asked.append(int(d))
        if int(d) not in [g["graph"] for g in self.graphs]:
            return b'{"state": "error", "error": "no graph"}'
        c = len(self.commands) + 1
        self.commands[c] = [int(d), self.busy]
        return json.dumps({"command": c}).encode()

    def status(self, pe, d):
        cmd = self.commands[int(d)]
        if cmd[1] > 0:
            cmd[1] -= 1
            return b'{"state": "queued"}'
        g = next(g for g in self.graphs if g["graph"] == cmd[0])
        v = g["vertices"]
        return json.dumps({"state": "done", "graph": cmd[0], "vertices": v, "edges": g["edges"],
                           "degree_exact": [10, 0, v - 15], "degree_log2": [0, v - 15, 0, 0, 0, 0, 5],
                           "weight_log2": [0, 200, 300], "cut_edges": g["edges"] // 4,
                           "partition_vertices": [v // 2, v - v // 2],
                           "partition_edges": [g["edges"], 0]}).encode()


class FeedTests(unittest.TestCase):
    def setUp(self):
        self.srv = FakeCcsServer(node_sizes=(2,))
        self.server = ccsio.Server("127.0.0.1", self.srv.port, timeout=5)

    def tearDown(self):
        self.srv.close()

    def test_signature_once_per_graph_and_never_waits(self):
        job = FakeGraphJob(self.srv, busy=2)
        feed = GraphFeed(self.server)
        self.assertTrue(feed.probe())
        notes = []
        for _ in range(3):
            _, g, sig, note = feed.tick()
            self.assertIsNone(sig)
            notes.append(note)
        self.assertEqual(notes[0], "signature requested")
        self.assertIn("queued", notes[2])
        for _ in range(3):
            _, g, sig, note = feed.tick()
            self.assertEqual((sig["cut_edges"], note), (125, ""))
        self.assertEqual(job.asked, [1])

    def test_selection_and_changing_graph_list(self):
        job = FakeGraphJob(self.srv)
        feed = GraphFeed(self.server)
        feed.tick()
        job.graphs.append(job.graph(2, 40, 80))
        self.assertEqual(feed.tick()[1]["graph"], 2)            # nothing chosen: the newest
        feed.selected = 1
        self.assertEqual(feed.tick()[1]["graph"], 1)
        del job.graphs[0]                                       # the chosen graph was freed
        self.assertEqual(feed.tick()[1]["graph"], 2)
        job.graphs.clear()
        self.assertEqual(feed.tick()[1:], (None, None, "the job holds no graphs yet"))

    def test_error_is_reported_and_not_retried(self):
        job = FakeGraphJob(self.srv)
        self.srv.register("gtSignature", lambda pe, d: job.asked.append(1) or b'{"state": "error", "error": "too big"}')
        feed = GraphFeed(self.server)
        for _ in range(3):
            self.assertEqual(feed.tick()[2:], (None, "no signature: too big"))
        self.assertEqual(len(job.asked), 1)

    def test_other_programs_are_not_graph_jobs(self):
        for close in (False, True):             # classic sends 0 bytes, reconverse closes
            srv = FakeCcsServer(node_sizes=(2,), close_on_unknown=close)
            try:
                self.assertFalse(GraphFeed(ccsio.Server("127.0.0.1", srv.port, timeout=5)).probe())
            finally:
                srv.close()


class PanelTests(unittest.TestCase):
    def test_panels(self):
        g = FakeGraphJob.graph(1, 100, 500)
        sig = {"degree_exact": [10, 0, 85], "degree_log2": [0, 85, 0, 0, 0, 0, 5], "weight_log2": [0, 0],
               "partition_vertices": [50, 50], "partition_edges": [500, 0], "cut_edges": 125}
        ps = {title: data for title, _, data in panels(g, sig)}
        self.assertEqual(ps["vertices by out-degree"][-1][0::2], ("64+", 5))
        self.assertEqual(sum(d[2] for d in ps["vertices by out-degree"]), 100)
        self.assertEqual(ps["vertices by out-degree, log-log"][6][1], "out-degree 64 to 127: {} vertices")
        self.assertNotIn("edges by weight, log-log", ps)        # no weights, no panel
        self.assertIn("25.0% of edges", headline(g, sig))
        self.assertEqual((short(999), short(1234567)), ("999", "1.23M"))


@unittest.skipUnless(HAVE_TK, "no Tk display")
class PaneTests(unittest.TestCase):
    def open(self, srv):
        from appspector import viewer as V
        root = tk.Tk()
        root.withdraw()
        return V.Viewer(root, argparse.Namespace(
            host="127.0.0.1", port=srv.port, key=None, size=(60, 40), image_ms=50, perf_ms=50, fixed_rate=True,
            sts=None, no_image=True, no_perf=False, timeout=5.0, pane="objects", inject="x", inject_count=1,
            inject_sigma=0.03, balance="y"))

    def until(self, v, cond):
        end = time.time() + 8
        while time.time() < end and not cond():
            v.root.update()
            time.sleep(0.01)
        self.assertTrue(cond(), v.status.get())

    def test_pane(self):
        srv = FakeCcsServer(node_sizes=(2,), close_on_unknown=True)
        srv.register("LBObjLoads", lambda pe, d: struct.pack("<i", 0))
        job = FakeGraphJob(srv)
        v = self.open(srv)
        try:
            self.until(v, lambda: v.graph_button.winfo_manager() == "pack")
            self.assertEqual(job.asked, [])             # nothing computed until the pane is opened
            v.graph_button.invoke()
            v.graph_poller.interval = v.graph_poller.pacer.interval = 0.05
            self.until(v, lambda: v.graph_state[2] is not None)
            v.perf_canvas.configure(width=900, height=300)
            v.root.update()
            texts = [v.perf_canvas.itemcget(i, "text") for i in v.perf_canvas.find_all()
                     if v.perf_canvas.type(i) == "text"]
            self.assertIn("vertices by out-degree", texts)
            self.assertTrue(any("edge cut" in t for t in texts))
            n = v.intervals
            self.until(v, lambda: v.intervals > n + 2)  # the per-PE ticks leave the drawing alone
            self.assertTrue(v.perf_canvas.find_all())
            job.graphs.append(job.graph(2, 40, 80))
            self.until(v, lambda: v.graph_state[1]["graph"] == 2)
            v.graph_choice.current(0)
            v.on_graph_choice()
            self.until(v, lambda: v.graph_state[1]["graph"] == 1 and v.graph_choice.get().startswith("1:"))
            v.view_buttons["objects"].invoke()
            self.assertEqual(v.graph_choice.winfo_manager(), "")
        finally:
            v.close()
            srv.close()

    def test_no_button_for_other_programs(self):
        srv = FakeCcsServer(node_sizes=(2,), close_on_unknown=True)
        srv.register("LBObjLoads", lambda pe, d: struct.pack("<i", 0))
        v = self.open(srv)
        try:
            self.until(v, lambda: v.intervals >= 3)
            self.assertEqual(v.graph_button.winfo_manager(), "")
        finally:
            v.close()
            srv.close()


if __name__ == "__main__":
    unittest.main()
