"""Tests for declarative params.json manifests and the Tkinter GUI launcher."""

import os
import sys
import tkinter as tk
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from appspector import gui as G
from appspector import params as P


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
    def test_gui_loads_sites_presets_and_preview_click(self):
        root = tk.Tk()
        root.withdraw()
        try:
            app = G.AppSpectorGUI(root, initial_site="local", initial_program="cfd2d")
            root.update_idletasks()
            self.assertEqual(app.site.name, "local")
            self.assertEqual(app.prog_var.get(), "cfd2d")
            self.assertIsNotNone(app.preview_canvas)
            spec_local = app._build_spec()
            self.assertEqual(spec_local.pes, 4)
            self.assertIn("-nx 192", spec_local.args)

            # Simulate clicking upper-left wall on preview canvas -> snaps inlet up
            ev = type("E", (), {"x": 15, "y": 35})()
            app._on_preview_click(ev)
            self.assertGreater(float(app.param_vars["inlet_y0"].get()), 0.55)

            # Switch to Delta site -> auto-picks Delta 2K preset & 64 PEs
            app.site_var.set("delta-cfd2d")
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
            app._on_close()


if __name__ == "__main__":
    unittest.main()
