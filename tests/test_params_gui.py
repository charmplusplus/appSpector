"""Tests for declarative params.json manifests and the Tkinter GUI launcher."""

import os
import sys
import tempfile
import threading
import time
import tkinter as tk
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from appspector import gui as G
from appspector import jobs as J
from appspector import params as P
from appspector import sites as S


# Never the user's own records. Not restored: a window's background refresh can
# still be running, and recording, after the test that started it has ended.
J.JOBS_FILE = os.path.join(tempfile.mkdtemp(), "jobs.json")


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


class ManifestAndPreviewTest(unittest.TestCase):
    def test_every_manifest_is_consistent(self):
        """Presets name real parameters and pass the manifest's own checks."""
        from appspector.previews import PREVIEWS
        for prog in ("cfd2d", "pfield", "wave2d"):
            m = P.find_manifest(prog)
            self.assertIsNotNone(m, prog)
            names = {p["name"] for p in m.get("params", [])}
            for title, preset in m.get("presets", {}).items():
                self.assertLessEqual(set(preset), names, title)
                self.assertEqual(P.validate_values(m, dict(P.default_values(m), **preset)), [], title)
            self.assertIn(m.get("preview"), [None, *PREVIEWS])
            P.viewer_flags(m)

    def test_pfield_args(self):
        m = P.find_manifest("pfield")
        self.assertEqual(P.build_args(m, dict(P.default_values(m), k="16", mode="walk")),
                         "-k 16 -n 300 -mode walk -w 16 -death 0.02 -hot 3 -period 120 -lb 0")

    def test_cfd2d_preview_click(self):
        from appspector.previews import Cfd2dBox
        vals = {"inlet_y0": 0.1, "inlet_y1": 0.3, "outlet_y0": 0.1, "outlet_y1": 0.3}
        at = lambda x, y: type("E", (), {"x": x, "y": y})()
        self.assertEqual(Cfd2dBox().click(at(12, 80), vals), {"inlet_y0": 0.4, "inlet_y1": 0.6})
        self.assertEqual(Cfd2dBox().click(at(150, 80), vals), {})
        self.assertEqual(Cfd2dBox().click(at(290, 80), {}), {})


class FetchAndOutputTest(unittest.TestCase):
    def test_fetch_site(self):
        from appspector import launch as L
        with tempfile.TemporaryDirectory() as td, mock.patch.object(S, "USER_DIR", td):
            with mock.patch.object(L, "ssh", return_value="[site]\nssh = c\n") as ssh:
                path = J.fetch_site("my-cluster", "c:/work/$USER/site.ini")
                ssh.assert_called_once_with("c", "cat /work/$USER/site.ini")
                self.assertEqual(S.load_site("my-cluster").ssh, "c")
                self.assertTrue(path.startswith(td))
                for name, src in (("local", "c:/x.ini"), ("a/b", "c:/x.ini"), ("x", "c"), ("x", ":/x.ini"),
                                  ("x", "-oProxyCommand=y:/x.ini"), ("x", "c:/x.ini; rm y")):
                    with self.assertRaises(ValueError):
                        J.fetch_site(name, src)
                self.assertEqual(ssh.call_count, 1)
            with mock.patch.object(L, "ssh", return_value="Welcome to the cluster"):
                with self.assertRaises(ValueError):
                    J.fetch_site("other", "c:/x.ini")
            self.assertEqual(os.listdir(td), ["my-cluster.ini"])

    def test_output_is_passed_on_once(self):
        from appspector import launch as L
        polls = ["@@STATE\nPENDING", "loading\n@@STATE\nRUNNING cn1",
                 "loading\nready\nccs: Server IP = 10.0.0.1, Server port = 1234 $\n@@STATE\nRUNNING cn1"]
        got = []
        with mock.patch.object(L, "ssh", side_effect=polls), mock.patch.object(L.time, "sleep"):
            self.assertEqual(L.wait_for_server("c", "1", "/o", 60, log=lambda t: None, output=got.append),
                             ("10.0.0.1", 1234, "cn1"))
        self.assertEqual("".join(got).splitlines(),
                         ["loading", "ready", "ccs: Server IP = 10.0.0.1, Server port = 1234 $"])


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

        def fake_wait(site, job, log=None, output=None):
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

    def _drain_until(self, root, app, predicate, timeout=3.0):
        deadline = time.time() + timeout
        while not predicate() and time.time() < deadline:
            time.sleep(0.02)
            try:
                root.after_cancel(app.drain_id)
            except Exception:
                pass
            app._drain_ui()

    def test_close_during_relaunch_cancels_new_job(self):
        """Race (A): closing while relaunching stops prev_job AND cancels the new job
        before destroying the window instead of closing early on stale active_job."""
        root = self._make_root()
        app = None
        stopped = []
        j1 = J.Job(id="10001", site="local", program="cfd2d", args="", pes=4,
                   port=1234, out="/tmp/o1", submitted=time.time(), key="")
        j2 = J.Job(id="10002", site="local", program="cfd2d", args="", pes=4,
                   port=1234, out="/tmp/o2", submitted=time.time(), key="")
        in_start_2 = threading.Event()
        release_start_2 = threading.Event()
        calls = [0]

        def fake_start(site, spec, log=None):
            calls[0] += 1
            if calls[0] == 1:
                return j1
            in_start_2.set()
            release_start_2.wait(timeout=3.0)
            return j2

        def fake_stop(site, job):
            stopped.append(job.id)

        destroyed = [False]
        orig_destroy = root.destroy

        def track_destroy():
            destroyed[0] = True
            orig_destroy()

        try:
            app = G.AppSpectorGUI(root, initial_site="local", initial_program="cfd2d")
            with mock.patch.object(J, "start", side_effect=fake_start), \
                 mock.patch.object(J, "wait_until_up", return_value=None), \
                 mock.patch.object(J, "connect", return_value=("127.0.0.1", 1234)), \
                 mock.patch.object(J, "stop", side_effect=fake_stop), \
                 mock.patch.object(app, "_launch_viewer_process"), \
                 mock.patch.object(root, "destroy", side_effect=track_destroy):
                # Launch #1 completes normally
                app._on_launch()
                self._drain_until(root, app, lambda: not app.busy)
                self.assertEqual(app.active_job.id, "10001")

                # Start Launch #2, wait until it has stopped J1 and entered J.start for J2
                app._on_launch()
                self.assertIsNone(app.active_job)
                self.assertTrue(in_start_2.wait(timeout=3.0))

                # Close while J.start for J2 is still in flight
                app._on_close()
                self.assertFalse(destroyed[0])
                release_start_2.set()

                self._drain_until(root, app, lambda: destroyed[0])
                self.assertTrue(destroyed[0])
                self.assertEqual(stopped, ["10001", "10002"])
        finally:
            release_start_2.set()
            if not destroyed[0]:
                try:
                    orig_destroy()
                except tk.TclError:
                    pass

    def test_stale_launch_messages_ignored_after_stop_and_relaunch(self):
        """Race (B): stopping during wait_until_up and immediately relaunching must
        not let the older launch's late failure/completion clobber the new launch."""
        root = self._make_root()
        app = None
        stopped = []
        j1 = J.Job(id="20001", site="local", program="cfd2d", args="", pes=4,
                   port=1234, out="/tmp/o1", submitted=time.time(), key="")
        j2 = J.Job(id="20002", site="local", program="cfd2d", args="", pes=4,
                   port=1234, out="/tmp/o2", submitted=time.time(), key="")
        in_wait_1 = threading.Event()
        release_wait_1 = threading.Event()
        wait_1_exited = threading.Event()
        calls = [0]

        def fake_start(site, spec, log=None):
            calls[0] += 1
            return j1 if calls[0] == 1 else j2

        def fake_wait(site, job, log=None, output=None):
            if job.id == "20001":
                in_wait_1.set()
                release_wait_1.wait(timeout=3.0)
                wait_1_exited.set()
                raise RuntimeError("old job died")
            return None

        def fake_stop(site, job):
            stopped.append(job.id)

        try:
            app = G.AppSpectorGUI(root, initial_site="local", initial_program="cfd2d")
            with mock.patch.object(J, "start", side_effect=fake_start), \
                 mock.patch.object(J, "wait_until_up", side_effect=fake_wait), \
                 mock.patch.object(J, "connect", return_value=("127.0.0.1", 1234)), \
                 mock.patch.object(J, "stop", side_effect=fake_stop), \
                 mock.patch.object(app, "_launch_viewer_process"):
                # Launch #1 starts J1 and blocks in wait_until_up
                app._on_launch()
                self.assertTrue(in_wait_1.wait(timeout=3.0))
                self._drain_until(root, app, lambda: app.active_job is not None)
                self.assertEqual(app.active_job.id, "20001")

                # Stop J1 while Launch #1 worker is still blocked in wait_until_up
                app._on_stop()
                self._drain_until(root, app, lambda: not app.busy and app.active_job is None)
                self.assertEqual(stopped, ["20001"])

                # Launch #2 starts and finishes J2 while Launch #1 worker is still blocked
                app._on_launch()
                self._drain_until(root, app, lambda: not app.busy and app.active_job is not None)
                self.assertEqual(app.active_job.id, "20002")

                # Now release Launch #1 worker so it posts its stale fail_launch
                release_wait_1.set()
                self.assertTrue(wait_1_exited.wait(timeout=3.0))
                time.sleep(0.05)
                try:
                    root.after_cancel(app.drain_id)
                except Exception:
                    pass
                app._drain_ui()

                # Launch #2's active job and state must be untouched
                self.assertFalse(app.busy)
                self.assertIsNotNone(app.active_job)
                self.assertEqual(app.active_job.id, "20002")
                self.assertEqual(stopped, ["20001"])
                app.stop_on_close_var.set(False)
        finally:
            release_wait_1.set()
            if app is not None:
                app._on_close()
            else:
                root.destroy()


    def test_failed_stop_can_be_repeated(self):
        import threading
        app = mock.Mock(_stop_lock=threading.Lock(), _stopped_ids=set())
        job = mock.Mock(id="5")
        with mock.patch.object(J, "stop", side_effect=[J.L.LaunchError("no route"), None]) as stop:
            with self.assertRaises(J.L.LaunchError):
                G.AppSpectorGUI._stop_job_once(app, mock.Mock(), job)
            self.assertTrue(G.AppSpectorGUI._stop_job_once(app, mock.Mock(), job))
            self.assertFalse(G.AppSpectorGUI._stop_job_once(app, mock.Mock(), job))
        self.assertEqual(stop.call_count, 2)

    def test_jobs_window(self):
        """Lists live jobs only, attaches without touching this window's own
        job, and stops a job only after asking."""
        from appspector import gui_windows as W
        root = self._make_root()

        def job(i, state, site="local"):
            return J.Job(id=i, site=site, program="pfield", args="", pes=4, port=1234, out="/o",
                         submitted=time.time(), state=state, key="12" * 16)
        jobs = [job("1", "up"), job("2", "completed"), job("3", "up"), job("4", "up", "no-such-site")]
        app = G.AppSpectorGUI(root, initial_site="local", initial_program="pfield")
        opened, stopped = [], []
        try:
            with mock.patch.object(J, "load_jobs", return_value=jobs), \
                 mock.patch.object(J, "status", side_effect=lambda site, j: "ended" if j.id == "3" else j.state), \
                 mock.patch.object(J, "connect", return_value=("127.0.0.1", 1240)), \
                 mock.patch.object(J, "stop", side_effect=lambda site, j: stopped.append(j.id)), \
                 mock.patch.object(G.subprocess, "Popen", side_effect=lambda cmd: opened.append(cmd)), \
                 mock.patch.object(W.messagebox, "askyesno", side_effect=[False, True]) as ask:
                w = W.JobsWindow(app)
                self._drain_until(root, app, lambda: w.jobs)
                self.assertEqual(w.tree.get_children(), ("4", "1"))
                self.assertEqual(w.tree.set("4", "state"), W.NO_SITE)
                self.assertTrue(w.note.get().startswith("1 live job(s)"), w.note.get())
                self.assertEqual(str(w.view_btn.cget("state")), "disabled")
                w.tree.selection_set("1")
                w.view()
                self._drain_until(root, app, lambda: opened)
                self.assertEqual(opened[0][3:7], ["127.0.0.1", "1240", "--job", "1"])
                self.assertNotIn("12" * 16, " ".join(opened[0]))       # `ps` would show the key
                self.assertIn("--click-hint", opened[0])
                self.assertIsNone(app.active_job)
                self.assertIsNone(app.viewer_proc)
                w.stop()
                w.stop()
                self._drain_until(root, app, lambda: stopped)
                self.assertEqual((stopped, ask.call_count), (["1"], 2))
        finally:
            app._on_close()

    def test_one_process_per_pe_program(self):
        """procs=pes programs: Procs/node is 'auto' and follows the PEs."""
        site = S.load_site("local")
        site.default_procs_per_node = 2
        site.programs["c4p"] = S.Program("c4p", "/x", "python c4p.py {args}", "", "procs=pes")
        root = self._make_root()
        with mock.patch.object(S, "load_site", return_value=site):
            app = G.AppSpectorGUI(root, initial_site="local", initial_program="c4p")
        try:
            self.assertEqual((app.ppn_var.get(), str(app.ppn_entry.cget("state"))), ("auto", "disabled"))
            app.pes_var.set("4")
            spec = app._build_spec()
            self.assertEqual(spec.procs_per_node, 0)
            self.assertEqual(spec.resolve(site, "s")[2]["procs"], 4)
            app.prog_var.set("pfield")
            app._on_program_change()
            self.assertEqual((app.ppn_var.get(), str(app.ppn_entry.cget("state"))), ("2", "normal"))
        finally:
            app._on_close()

    def test_fetch_window_selects_the_new_site(self):
        from appspector import gui_windows as W
        with tempfile.TemporaryDirectory() as td, mock.patch.object(S, "USER_DIR", td):
            root = self._make_root()
            app = G.AppSpectorGUI(root, initial_site="local", initial_program="pfield")
            try:
                w = W.FetchSiteWindow(app)
                for k, v in (("name", "tc"), ("ssh", "c"), ("path", "/x/site.ini")):
                    w.vars[k].set(v)
                with mock.patch.object(J.L, "ssh", side_effect=J.L.LaunchError("no route")):
                    w.fetch()
                    self._drain_until(root, app, lambda: "no route" in w.note.get())
                self.assertEqual(app.site.name, "local")
                text = "[site]\nscheduler = slurm\nssh = c\nwork = /w\n[programs]\npfield = /p | ./pfield {args}\n"
                with mock.patch.object(J.L, "ssh", return_value=text):
                    w.fetch()
                    self._drain_until(root, app, lambda: app.site.name == "tc")
                self.assertIn("tc", app.site_box.cget("values"))
                self.assertEqual(app.prog_var.get(), "pfield")
                self.assertFalse(w.win.winfo_exists())
            finally:
                app._on_close()

if __name__ == "__main__":
    unittest.main()
