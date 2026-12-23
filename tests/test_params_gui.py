"""Tests for declarative params.json manifests and the Tkinter GUI launcher."""

import os
import sys
import tempfile
import time
import tkinter as tk
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from appspector import gui as G
from appspector import jobs as J
from appspector import params as P
from appspector import sites as S


class ParamsManifestTest(unittest.TestCase):
    def test_find_cfd2d_manifest(self):
        m = P.find_manifest("cfd2d")
        self.assertIsNotNone(m)
        self.assertEqual(m["preview"], "cfd2d_box")
        self.assertIn("Delta 4K (4096x2048)", m["presets"])

    def test_build_args_and_validation(self):
        m = P.find_manifest("cfd2d")
        vals = P.default_values(m)
        self.assertEqual(P.validate_values(m, vals), [])
        args = P.build_args(m, vals, "-steps 50")
        self.assertIn("-nx 192", args)
        self.assertIn("-ny 96", args)
        self.assertIn("-inlet 0.08 0.36", args)
        self.assertIn("-outlet 0.08 0.34", args)
        self.assertIn("-obs 0.25 0.32 0.46", args)
        self.assertIn("-steps 50", args)
        self.assertNotIn("-show-tiles", args)

        vals["show_tiles"] = True
        self.assertIn("-show-tiles", P.build_args(m, vals))

        vals["nx"] = 193  # not divisible by tx=8
        errs = P.validate_values(m, vals)
        self.assertTrue(any("Nx" in e for e in errs), errs)

    def test_viewer_flags(self):
        m = P.find_manifest("cfd2d")
        flags = P.viewer_flags(m)
        self.assertIn("--click-hint", flags)
        self.assertIn("Vorticity:cfdMode:vorticity", flags)


class LauncherGuiTest(unittest.TestCase):
    def _make_root(self):
        try:
            root = tk.Tk()
        except tk.TclError as e:
            self.skipTest("Tk display unavailable: %s" % e)
        root.withdraw()
        return root

    def test_gui_loads_sites_presets_and_preview_click(self):
        with tempfile.TemporaryDirectory() as td:
            cluster_ini = os.path.join(td, "test-delta.ini")
            with open(cluster_ini, "w", encoding="utf-8") as f:
                f.write(
                    "[site]\n"
                    "scheduler = slurm\n"
                    "ssh = delta\n"
                    "work = /tmp/work\n"
                    "appspector = /tmp/appSpector\n"
                    "account = test-cpu\n"
                    "partition = cpu-interactive\n"
                    "cores_per_node = 128\n"
                    "spare_cores_per_proc = 2\n"
                    "default_nodes = 1\n"
                    "default_procs_per_node = 4\n"
                    "default_pes = 64\n"
                    "walltime = 00:30:00\n"
                    "mem = 32g\n"
                    "launcher = srun -n {procs} -c {cores_per_proc}\n"
                    "port = 1234\n"
                    "auth = yes\n\n"
                    "[programs]\n"
                    "cfd2d = {appspector}/apps/cfd2d | ./cfd2d {args} +pe {pes} ++server ++server-port {port}\n"
                )
            with mock.patch.object(S, "USER_DIR", td):
                root = self._make_root()
                app = None
                try:
                    app = G.AppSpectorGUI(root, initial_site="local", initial_program="cfd2d")
                    root.update_idletasks()
                    self.assertEqual(app.site.name, "local")
                    self.assertEqual(app.prog_var.get(), "cfd2d")
                    self.assertIsNotNone(app.preview_canvas)
                    spec_local = app._build_spec()
                    self.assertEqual(spec_local.pes, 4)
                    self.assertIn("-nx 192", spec_local.args)

                    # Walltime injection/malformed input is rejected
                    app.wall_var.set("00:30:00\n#SBATCH --exclusive")
                    with self.assertRaises(ValueError):
                        app._build_spec()
                    app.wall_var.set("00:30:00")

                    # Simulate clicking upper-left wall on preview canvas -> snaps inlet up
                    ev = type("E", (), {"x": 15, "y": 35})()
                    app._on_preview_click(ev)
                    self.assertGreater(float(app.param_vars["inlet_y0"].get()), 0.55)

                    # Switch to synthetic cluster site -> auto-picks Delta 2K preset & 64 PEs
                    app.site_var.set("test-delta")
                    app._on_site_change()
                    root.update_idletasks()
                    spec_delta = app._build_spec()
                    self.assertEqual(spec_delta.pes, 64)
                    self.assertEqual(spec_delta.procs_per_node, 4)
                    self.assertIn("-nx 2048", spec_delta.args)
                    self.assertIn("-ny 1024", spec_delta.args)
                    app.preset_var.set("Delta 4K (4096x2048)")
                    app._on_preset_change()
                    spec_4k = app._build_spec()
                    self.assertIn("-nx 4096", spec_4k.args)
                    self.assertIn("-ny 2048", spec_4k.args)
                finally:
                    if app is not None:
                        app._on_close()
                    else:
                        root.destroy()

    def test_launch_failure_cancels_started_job(self):
        root = self._make_root()
        app = None
        stopped = []
        fake_job = J.Job(id="99999", site="local", program="cfd2d", args="", pes=4,
                         port=1234, out="/tmp/o", submitted=time.time(), key="")

        def fake_start(site, spec, log=None):
            return fake_job

        def fake_wait(site, job, log=None):
            raise RuntimeError("timed out waiting for CCS")

        def fake_stop(site, job):
            stopped.append((site.name, job.id))

        try:
            app = G.AppSpectorGUI(root, initial_site="local", initial_program="cfd2d")
            with mock.patch.object(J, "start", side_effect=fake_start), \
                 mock.patch.object(J, "wait_until_up", side_effect=fake_wait), \
                 mock.patch.object(J, "stop", side_effect=fake_stop):
                app._on_launch()
                deadline = time.time() + 3.0
                while app.busy and time.time() < deadline:
                    time.sleep(0.02)
                    try:
                        root.after_cancel(app.drain_id)
                    except Exception:
                        pass
                    app._drain_ui()
                self.assertFalse(app.busy)
                self.assertIsNone(app.active_job)
                self.assertEqual(stopped, [("local", "99999")])
        finally:
            if app is not None:
                app._on_close()
            else:
                root.destroy()


if __name__ == "__main__":
    unittest.main()
