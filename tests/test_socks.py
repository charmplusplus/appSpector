"""Jobs reached through one ssh login (transport = socks): the SOCKS client in
ccsio, the site setting, attach and login, and that no ssh is ever started."""
import io
import os
import shlex
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

import ccsio
from appspector import jobs as J
from appspector import launch as L
from appspector import shell as SH
from appspector import sites as S
from ccsio.client import parse_proxy
from fake_server import FakeCcsServer
from fake_socks import FakeSocks

try:
    import tkinter as tk
    tk.Tk().destroy()
    HAVE_TK = True
except Exception:
    HAVE_TK = False

KEY = "01020304050607080910111213141516"
OTHER = "99" * 16


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class SocksClientTests(unittest.TestCase):
    def setUp(self):
        self.job = FakeCcsServer(node_sizes=(2, 1), key=ccsio.parse_key(KEY))
        self.job.register("echo", lambda pe, d: d)
        self.addCleanup(self.job.close)

    def proxy(self, **kw):
        p = FakeSocks({"node1": "127.0.0.1"}, **kw)
        self.addCleanup(p.close)
        return p

    def test_requests_go_through_it(self):
        p = self.proxy()
        s = ccsio.Server("node1", self.job.port, key=KEY, timeout=5, proxy=p.address)
        self.assertEqual(s.num_pes, 3)
        big = os.urandom(300000)
        self.assertEqual(s.request("echo", 0, big), big)
        self.assertEqual(set(p.asked), {("node1", self.job.port)})
        self.assertGreaterEqual(len(p.asked), 3)

    def test_unreachable_job(self):
        dead = free_port()
        for refuse, text in ((5, "connection refused"), (4, "host unreachable"), ("close", "connection closed")):
            for host in ("node1", "nosuchnode"):
                with self.assertRaises(ccsio.CcsError) as e:
                    ccsio.Server(host, dead, key=KEY, timeout=5, proxy=self.proxy(refuse=refuse).address)
                self.assertNotIsInstance(e.exception, ccsio.CcsProxyError)
                self.assertIn("cannot connect to %s:%d through the proxy" % (host, dead), str(e.exception))
                self.assertIn(text, str(e.exception))
        stalled = self.proxy()
        stalled.login = "stall"
        with self.assertRaises(ccsio.CcsTimeout):
            ccsio.Server("node1", self.job.port, key=KEY, timeout=0.3, proxy=stalled.address)
        for key in (KEY, None):                 # success reported before the connection was tried
            with self.assertRaises(ccsio.CcsNoReply):
                ccsio.Server("node1", dead, key=key, timeout=5, proxy=self.proxy(refuse="late").address)

    def test_no_usable_proxy(self):
        with self.assertRaises(ccsio.CcsProxyError) as e:
            ccsio.Server("node1", self.job.port, timeout=5, proxy=("127.0.0.1", free_port()))
        self.assertIn("is the ssh login open?", str(e.exception))
        with self.assertRaises(ccsio.CcsProxyError) as e:
            ccsio.Server("node1", self.job.port, timeout=5, proxy=self.proxy(answer=b"\x05\xff").address)
        self.assertIn("not a SOCKS5 proxy", str(e.exception))
        for reply in (b"\x05\x00\x00\x09" + bytes(6), b"\x04\x00\x00\x01" + bytes(6)):       # address type, version
            with mock.patch("fake_socks.OK", reply), self.assertRaises(ccsio.CcsProxyError):
                ccsio.Server("node1", self.job.port, timeout=5, proxy=self.proxy().address)
        with self.assertRaises(ccsio.CcsProxyError):         # a CCS server on that port: closes
            ccsio.Server("node1", 1, timeout=2, proxy=("127.0.0.1", self.job.port))

    def test_proxy_address(self):
        self.assertEqual(parse_proxy("127.0.0.1:80"), ("127.0.0.1", 80))
        self.assertEqual(parse_proxy("[::1]:1080"), ("::1", 1080))
        for bad in ("18080", "localhost:", "a:b"):
            with self.assertRaises(ValueError):
                parse_proxy(bad)

    def test_command_line(self):
        from ccsio.__main__ import main
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            r = main(["node1", str(self.job.port), "echo", "-d", "hello", "-k", KEY, "--proxy", self.proxy().address])
        self.assertEqual((r, out.getvalue()), (0, "hello\n"))


class SocksSite(unittest.TestCase):
    """A site file, a login (FakeSocks) and a job; starting any program fails the test."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.login = FakeSocks({"node1": "127.0.0.1"})
        self.addCleanup(self.login.close)
        self.job = FakeCcsServer(node_sizes=(2, 2), key=ccsio.parse_key(KEY))
        self.addCleanup(self.job.close)
        self.write_site(self.login.port)
        for target, value in ((J.__name__ + ".JOBS_FILE", os.path.join(self.tmp, "jobs.json")),
                              (S.__name__ + ".USER_DIR", self.tmp),
                              (L.__name__ + ".FWD_FILE", os.path.join(self.tmp, "fwd"))):
            p = mock.patch(target, value)
            p.start()
            self.addCleanup(p.stop)
        self.started = []

        def no_program(cmd, *a, **kw):
            self.started.append(cmd)
            raise AssertionError("started %r" % (cmd,))
        for name in ("run", "Popen"):
            p = mock.patch.object(subprocess, name, no_program)
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(lambda: self.assertEqual(self.started, []))
        self.site = S.load_site("far")
        self.sh = SH.Shell()
        self.said = []
        self.sh.say = self.said.append

    def write_site(self, port, name="far"):
        with open(os.path.join(self.tmp, name + ".ini"), "w") as f:
            f.write("[site]\nscheduler = slurm\nssh = me@far.example.org\nwork = /w\ntransport = socks\nsocks_port = %d\n"
                    "[programs]\npfield = /w | ./pfield\n" % port)

    def attach(self, key=KEY, port=None):
        self.said.clear()
        self.sh.onecmd("attach far 77 node1 %s %s" % (port or self.job.port, key))
        return "\n".join(self.said)


class SiteSettingTests(SocksSite):
    def test_values(self):
        self.assertTrue(self.site.by_hand)
        self.assertEqual(self.site.proxy, self.login.address)
        local = S.load_site("local")
        self.assertEqual((local.transport, local.by_hand, local.proxy), ("ssh-forward", False, ""))
        for text, error in (("transport = relay\nssh = x", "relay is not known"), ("transport = socks", "needs ssh")):
            with open(os.path.join(self.tmp, "bad.ini"), "w") as f:
                f.write("[site]\nscheduler = slurm\n%s\n" % text)
            with self.assertRaisesRegex(ValueError, error):
                S.load_site("bad")

    def test_login(self):
        self.sh.onecmd("login far")
        self.assertIn("seems to be open already", self.said[-1])
        self.login.close()
        self.sh.onecmd("login far")
        cmd = self.said[-1].splitlines()[-1].strip()
        self.assertEqual(shlex.split(cmd)[:3], ["ssh", "-D", self.login.address])
        self.assertTrue(cmd.endswith(" me@far.example.org"))
        self.assertIn("ControlPath=none", cmd)
        self.sh.onecmd("login local")
        self.assertIn("no login needed", self.said[-1])
        self.sh.onecmd("login nosuch")
        self.assertIn("no site", self.said[-1])
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(SH.main(["login", "far"]), 0)
        self.assertIn(cmd, out.getvalue())


class AttachTests(SocksSite):
    def test_attach_and_connect(self):
        self.assertIn("attached to 77 job on far (4 PEs", self.attach())
        self.assertEqual(self.sh.site.name, "far")
        job = J.find_job("77")
        self.assertEqual((job.node, job.port, job.key, job.pes, job.state), ("node1", self.job.port, KEY, 4, "up"))
        self.assertEqual(os.stat(J.JOBS_FILE).st_mode & 0o777, 0o600)
        self.assertEqual(J.connect(self.site, job), ("node1", self.job.port))
        self.assertEqual(J.server(self.site, job, timeout=5).num_pes, 4)
        self.assertFalse(os.path.exists(L.FWD_FILE))
        self.assertNotIn(KEY, "\n".join(self.said))

    def test_bad_lines_are_not_recorded(self):
        for line, text in (("far 77 node1 1234 0102", "32 digits"), ("far 77 node1 99999", "port"),
                           ("far 77 -oX 1234", "node name"), ("far 7;7 node1 1234", "job id"),
                           ("nosuch 77 node1 1234", "no site"), ("local 77 node1 1234", "attach ID"),
                           ("far 77", "usage"), ("far 77 node1 1234 1 2", "no program"), ("far 77 node1 1234 1 2 3", "usage")):
            self.said.clear()
            self.sh.onecmd("attach " + line)
            self.assertIn(text, self.said[-1])
        self.assertEqual(J.load_jobs(), [])

    def test_wrong_key(self):
        self.assertIn("refuses this key", self.attach(OTHER))
        self.assertEqual(J.load_jobs(), [])
        self.attach()
        self.assertIn("refuses this key", self.attach(OTHER))       # the good record stays
        self.assertEqual(J.find_job("77").key, KEY)

    def test_login_closed(self):
        self.login.close()
        said = self.attach()
        self.assertIn("recorded job 77", said)
        self.assertIn("ssh -D " + self.login.address, said)
        self.assertEqual(J.find_job("77").key, KEY)
        self.said.clear()
        self.sh.onecmd("view")
        self.assertIn("the login to far is not open", self.said[-1])

    def test_attach_again_after_it_ended(self):
        self.attach()
        job = J.find_job("77")
        job.state = "ended"
        J.record(job)
        self.assertIn("attached", self.attach())
        self.assertEqual([(j.id, j.state) for j in J.load_jobs()], [("77", "up")])

    def test_key_stays_out_of_the_history(self):
        history = ["site far", "attach far 77 node1 1234 " + KEY]
        fake = mock.Mock(get_current_history_length=lambda: len(history), get_history_item=lambda n: history[n - 1],
                         remove_history_item=lambda i: history.pop(i))
        with mock.patch.dict(sys.modules, readline=fake):
            self.assertEqual(self.sh.precmd(history[-1]), "attach far 77 node1 1234 " + KEY)
            self.assertEqual(history, ["site far"])
            for line in ("attach far 79 node1 " + KEY, "attach 80 node1 1234 " + KEY, "atach far 77 node1 1234 " + KEY,
                         "attach far 77 node1 1234 " + KEY[:25], "  attach far 77 node1 1234 x"):
                history.append(line)
                self.sh.precmd(line)
                self.assertEqual(history, ["site far"], line)
            for line in ("attach 77", "steer set 0.30000000000000004"):
                history.append(line)
                self.sh.precmd(line)
                self.assertEqual(history[-1], line)

    def test_mistyped_lines_do_not_show_the_key(self):
        for line in ("attach far 79 node1 " + KEY, "attach 80 node1 1234 " + KEY, "attach far 77 node1 1234 5 " + KEY,
                     "attach far 77 node1 1234 " + KEY[:-1], "atach far 77 node1 1234 " + KEY):
            self.said.clear()
            self.sh.onecmd(line)
            self.assertTrue(self.said, line)
            self.assertNotIn(KEY[:20], "".join(self.said))
        self.assertEqual(J.load_jobs(), [])

    def test_one_shot(self):
        words = ["attach", "far", "77", "node1", str(self.job.port)]
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(SH.main(words + [KEY]), 2)
            self.assertEqual(SH.main(words[:3]), 2)
        self.assertIn("leave the key off", err.getvalue())
        self.assertNotIn(KEY, err.getvalue())
        self.assertEqual(J.load_jobs(), [])
        with mock.patch("sys.stdin", io.StringIO(KEY + "\n")), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(SH.main(words), 0)
        self.assertIn("attached to 77", out.getvalue())
        self.assertEqual(J.find_job("77").key, KEY)
        tty = mock.Mock(isatty=lambda: True)
        with mock.patch("sys.stdin", tty), mock.patch("getpass.getpass", return_value=OTHER), redirect_stdout(io.StringIO()):
            self.assertEqual(SH.main(words), 1)

    def test_attach_on_a_site_with_forwards(self):
        with open(os.path.join(self.tmp, "near.ini"), "w") as f:
            f.write("[site]\nscheduler = slurm\nssh = near\nwork = /w\n")
        with mock.patch.object(J, "connect", return_value=("127.0.0.1", self.job.port)) as connect:
            self.sh.onecmd("attach near 5 node1 %d %s" % (self.job.port, KEY))
        self.assertIn("attached to 5", self.said[-1])
        connect.assert_called_once()
        site, job = S.load_site("near"), J.find_job("5")
        self.assertIn("cannot be read", J.log_tail(site, job))      # no output path: must not run `tail` on nothing
        with self.assertRaisesRegex(L.LaunchError, "attached by hand"):
            J.wait_until_up(site, job, wait_secs=1)


class NoSshTests(SocksSite):
    """What cannot be done from here says so, without trying ssh (setUp)."""

    def test_run_is_refused(self):
        self.sh.onecmd("site far")
        self.sh.onecmd("program pfield")
        self.sh.onecmd("run")
        self.assertIn("submitted in the login window", self.said[-1])
        self.assertEqual(J.load_jobs(), [])

    def test_status_jobs_log(self):
        self.attach()
        for line, text in (("status", "up on node1  (not checked"), ("jobs", "(not checked"), ("log", "login window")):
            self.said.clear()
            self.sh.onecmd(line)
            self.assertIn(text, "\n".join(self.said))
        self.assertEqual(J.find_job("77").state, "up")
        J.disconnect(self.site, J.find_job("77"))

    def test_stop(self):
        self.attach()
        self.sh.onecmd("stop")
        self.assertIn("cancelled in the login window: scancel 77", self.said[-1])
        self.assertEqual(J.find_job("77").state, "up")
        port = self.job.port
        self.job.close()                    # its server is gone: the record can be closed
        time.sleep(0.05)
        with mock.patch.object(J, "login_open", return_value=False):
            self.sh.onecmd("stop")
        self.assertIn("scancel 77", self.said[-1])      # not with the login closed: nobody knows
        self.sh.onecmd("stop")
        self.assertIn("ended", self.said[-1])
        self.assertEqual((J.find_job("77").state, J.find_job("77").port), ("ended", port))

    def test_a_failing_login_does_not_end_the_job(self):
        self.attach()
        server = J.server
        with mock.patch.object(J, "server", side_effect=lambda s, j, **kw: server(s, j, timeout=0.5)):
            for how in ("stall", "reset", "drop"):
                self.login.login = how
                self.said.clear()
                self.sh.onecmd("stop")
                self.assertIn("scancel 77", self.said[-1], how)
                self.assertEqual(J.find_job("77").state, "up", how)
        self.login.login = "ok"
        self.assertTrue(J.login_works(self.site))
        self.assertEqual(J.server(self.site, J.find_job("77")).num_pes, 4)

    def test_ended_job_has_no_output_here(self):
        self.attach()
        job = J.find_job("77")
        job.state = "ended"
        J.record(job)
        self.assertEqual(J.why_ended(self.site, job), (True, "ended"))

    def test_fetch_is_refused(self):
        for name, src in (("far", "elsewhere:/w/site.ini"), ("new", self.site.ssh + ":/w/site.ini")):
            with self.assertRaisesRegex(ValueError, "by hand"):
                J.fetch_site(name, src)

    def test_why_ended(self):
        self.attach()
        job = J.find_job("77")
        ended, text = J.why_ended(self.site, job)
        self.assertFalse(ended)
        self.assertIn("squeue -j 77", text)
        self.login.close()
        self.assertIn("the login to far is closed", J.why_ended(self.site, job)[1])

    def test_steer_keeps_its_connection(self):
        self.attach()
        with mock.patch("ccsio.steer.run_command", side_effect=lambda s, a: "%d PEs" % s.num_pes), mock.patch.object(J, "connect", wraps=J.connect) as connect:
            self.sh.onecmd("steer list")
            self.sh.onecmd("steer list")
        self.assertEqual(self.said[-2:], ["4 PEs", "4 PEs"])
        self.assertEqual(connect.call_count, 1)

    @unittest.skipUnless(HAVE_TK, "no Tk display")
    def test_jobs_window(self):
        from appspector import gui_windows as W
        self.attach()
        root = tk.Tk()
        self.addCleanup(root.destroy)
        root.withdraw()
        import queue
        app = mock.Mock(root=root, ui_q=queue.Queue())
        with mock.patch.object(L, "reachable") as reachable:
            w = W.JobsWindow(app)
            t0 = time.time()
            while not w.tree.get_children() and time.time() - t0 < 5:
                try:
                    kind, fn = app.ui_q.get(timeout=0.05)
                    fn()
                except queue.Empty:
                    pass
                root.update()
        self.assertEqual(w.tree.item("77")["values"][4], "up (not checked)")
        reachable.assert_not_called()


@unittest.skipUnless(HAVE_TK, "no Tk display")
class ViewerTests(SocksSite):
    def test_login_closed_and_reopened(self):
        from appspector import viewer as V
        self.attach()
        root = tk.Tk()
        self.addCleanup(root.destroy)
        root.withdraw()
        viewers = []
        with mock.patch.object(V.tk, "Tk", return_value=root), mock.patch.object(root, "mainloop"), \
                mock.patch.object(V, "Viewer", side_effect=lambda r, a, C=V.Viewer: viewers.append(C(r, a))):
            V.main(["node1", str(self.job.port), "--job", "77", "--no-image", "--no-perf", "--timeout", "3"])
        v = viewers[0]
        self.assertEqual((v.args.proxy, v.args.key), (self.login.address, KEY))        # both from the record

        def until(cond):
            t0 = time.time()
            while not cond() and time.time() - t0 < 8:
                root.update()
                time.sleep(0.01)
            self.assertTrue(cond(), v.status.get())
        until(lambda: "connected: 4 PE(s)" in v.status.get())
        self.login.close()
        with self.assertRaises(ccsio.CcsProxyError) as e:
            v.server.request("ccs_getinfo")
        self.assertNotIn("job is gone", v.describe("image", e.exception))
        with mock.patch.object(V, "GONE_SECONDS", 0):
            for _ in range(V.GONE_TRIES):
                v.poll_failed("image", e.exception)
        self.assertIn("the ssh login is closed", v.status.get())
        until(lambda: "the login to far is closed" in v.status.get())
        self.assertNotIn("port forward", v.status.get())
        v.reconnect()
        until(lambda: "ssh -D" in v.status.get() or "the login to far is closed" in v.status.get())
        until(lambda: v.asking is None)
        self.login = FakeSocks({"node1": "127.0.0.1"})      # opened again, on another port
        self.addCleanup(self.login.close)
        self.write_site(self.login.port)
        v.reconnect()
        until(lambda: "connected: 4 PE(s)" in v.status.get())
        self.assertEqual(v.args.proxy, self.login.address)


if __name__ == "__main__":
    unittest.main()
