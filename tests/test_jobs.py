import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

sys.path.insert(0, os.path.dirname(__file__))

from appspector import jobs as J
from appspector import sites as S
from ccsio import parse_key

SITE_INI = """[site]
scheduler = slurm
ssh = cluster
work = /work/alloc/me/appspector
appspector = /work/alloc/me/appSpector
account = alloc-cpu
partition = interactive
cores_per_node = 128
default_nodes = 1
default_procs_per_node = 2
default_pes = 4
walltime = 00:30:00
mem = 16g
launcher = stdbuf -o0 -e0 srun --mpi=pmix -n {procs} -c {cores_per_proc}
port = 1234

[programs]
pfield = {appspector}/apps/pfield | ./pfield {args} +pe {pes} ++server ++server-port {port} +balancer GreedyRefineLB
wave2d = {work}/charm/examples/charm++/wave2d | ./wave2d-demo +pe {pes} ++server ++server-port {port}
c4p_demo = {appspector}/apps/c4p_demo | {work}/charm4py/bin/c4p-python c4p_demo.py {args} +pe {pes} ++server ++server-port {port} | --inject c4pInject | procs=pes
"""


class SiteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.path = os.path.join(self.tmp, "cluster.ini")
        with open(self.path, "w") as f:
            f.write(SITE_INI)
        self.site = S.load_site(self.path)

    def test_load(self):
        s = self.site
        self.assertEqual((s.name, s.scheduler, s.ssh, s.cores_per_node, s.port), ("cluster", "slurm", "cluster", 128, 1234))
        self.assertEqual(s.env, "/work/alloc/me/appspector/env.sh")
        self.assertEqual(s.programs["pfield"].directory, "/work/alloc/me/appSpector/apps/pfield")
        self.assertEqual(s.programs["wave2d"].directory, "/work/alloc/me/appspector/charm/examples/charm++/wave2d")

    def test_local_builtin(self):
        s = S.load_site("local")
        self.assertEqual(s.scheduler, "local")
        self.assertTrue(s.programs["pfield"].directory.endswith("/apps/pfield"))
        self.assertTrue(s.work.endswith("/runs"))

    def test_resolve_defaults_and_overrides(self):
        d, c, v = J.JobSpec(program="pfield").resolve(self.site)
        self.assertEqual(c, "./pfield  +pe 4 ++server ++server-port 1234 +balancer GreedyRefineLB"
                            " ++server-auth /work/alloc/me/appspector/jobs/pfield-<stamp>.key")
        self.assertEqual((v["nodes"], v["procs"], v["cores_per_proc"]), (1, 2, 2))      # 4 PEs over 2 procs
        d, c, v = J.JobSpec(program="pfield", args="-k 16 -n 400", pes=32, nodes=2, procs_per_node=4, port=2000,
                            auth=False).resolve(self.site)
        self.assertEqual(c, "./pfield -k 16 -n 400 +pe 32 ++server ++server-port 2000 +balancer GreedyRefineLB")
        self.assertEqual(v["keyfile"], "")
        self.assertEqual((v["nodes"], v["procs"], v["cores_per_proc"]), (2, 8, 4))      # 32 PEs over 8 procs
        with self.assertRaises(KeyError):
            J.JobSpec(program="nope").resolve(self.site)
        with self.assertRaises(ValueError):            # 4 PEs over 12 processes
            J.JobSpec(program="pfield", pes=4, nodes=4, procs_per_node=3).resolve(self.site)
        d, c, v = J.JobSpec(directory="/x", command="./mine +pe {pes} ++server ++server-port {port}", pes=3).resolve(self.site, "S1")
        self.assertEqual((d, c), ("/x", "./mine +pe 3 ++server ++server-port 1234 ++server-auth /work/alloc/me/appspector/jobs/job-S1.key"))
        # a command that places {keyfile} itself is left alone
        d, c, v = J.JobSpec(directory="/x", command="./mine ++server-auth {keyfile} +pe {pes}", pes=3).resolve(self.site, "S1")
        self.assertEqual(c, "./mine ++server-auth /work/alloc/me/appspector/jobs/job-S1.key +pe 3")
        # the site can turn auth off
        with open(self.path, "w") as f:
            f.write(SITE_INI.replace("port = 1234\n", "port = 1234\nauth = no\n"))
        off = S.load_site(self.path)
        self.assertFalse(off.auth)
        d, c, v = J.JobSpec(program="pfield").resolve(off, "S1")
        self.assertNotIn("++server-auth", c)
        d, c, v = J.JobSpec(program="pfield", auth=True).resolve(off, "S1")
        self.assertIn("++server-auth /work/alloc/me/appspector/jobs/pfield-S1.key", c)

    def test_one_pe_per_process(self):
        p = self.site.programs["c4p_demo"]
        self.assertEqual((p.viewer_args, p.options), ("--inject c4pInject", "procs=pes"))
        self.assertTrue(p.one_pe_per_process())
        self.assertFalse(self.site.programs["pfield"].one_pe_per_process())
        d, c, v = J.JobSpec(program="c4p_demo", pes=8, auth=False).resolve(self.site)
        self.assertEqual((v["procs"], v["cores_per_proc"]), (8, 1))       # not the site's 2 per node
        self.assertEqual(c, "/work/alloc/me/appspector/charm4py/bin/c4p-python c4p_demo.py  +pe 8 ++server ++server-port 1234")
        d, c, v = J.JobSpec(program="c4p_demo", pes=8, nodes=2, auth=False).resolve(self.site)
        self.assertEqual((v["procs"], v["cores_per_proc"]), (8, 1))       # 4 per node
        d, c, v = J.JobSpec(program="c4p_demo", pes=8, nodes=2, procs_per_node=4, auth=False).resolve(self.site)
        self.assertEqual(v["procs"], 8)                                    # an explicit ppn that agrees
        with self.assertRaises(ValueError) as e:                           # 2 processes for 8 PEs: refused
            J.JobSpec(program="c4p_demo", pes=8, procs_per_node=2, auth=False).resolve(self.site)
        self.assertIn("ppn 2 on 1 node(s) makes 2 processes for 8 PEs", str(e.exception))
        self.assertIn("'ppn 0'", str(e.exception))
        with self.assertRaises(ValueError) as e:                           # 5 PEs over 2 nodes
            J.JobSpec(program="c4p_demo", pes=5, nodes=2, auth=False).resolve(self.site)
        self.assertIn("5 PEs do not split evenly over 2 nodes: set 'pes' to a multiple of 2 (4 or 6)",
                      str(e.exception))
        with self.assertRaises(ValueError) as e:                           # fewer PEs than nodes
            J.JobSpec(program="c4p_demo", pes=2, nodes=4, auth=False).resolve(self.site)
        self.assertIn("a multiple of 4 (4)", str(e.exception))
        script, _, _ = J.render_batch(self.site, J.JobSpec(program="c4p_demo", pes=4), stamp="S1")
        self.assertIn("#SBATCH --ntasks=4", script)
        self.assertIn("srun --mpi=pmix -n 4 -c 1 /work/alloc/me/appspector/charm4py/bin/c4p-python c4p_demo.py", script)

    def test_render_batch(self):
        script, out, v = J.render_batch(self.site, J.JobSpec(program="pfield", pes=16, nodes=2, procs_per_node=2),
                                        stamp="20261026-093000")
        self.assertIn("#SBATCH -A alloc-cpu", script)
        self.assertIn("#SBATCH -p interactive", script)
        self.assertIn("#SBATCH -N 2", script)
        self.assertIn("#SBATCH --ntasks=4", script)
        self.assertIn("#SBATCH --cpus-per-task=4", script)      # 16 PEs over 4 procs
        self.assertIn("#SBATCH -o /work/alloc/me/appspector/jobs/pfield-%j.out", script)
        self.assertIn("source /work/alloc/me/appspector/env.sh", script)
        self.assertIn("cd /work/alloc/me/appSpector/apps/pfield", script)
        self.assertIn("stdbuf -o0 -e0 srun --mpi=pmix -n 4 -c 4 ./pfield  +pe 16 ++server ++server-port 1234 +balancer GreedyRefineLB"
                      " ++server-auth /work/alloc/me/appspector/jobs/pfield-20261026-093000.key\n", script)
        self.assertEqual(out, "/work/alloc/me/appspector/jobs/pfield-%j.out")
        # a site without a memory request leaves the line out
        site2 = S.load_site(self.path)
        site2.mem = ""
        script2, _, _ = J.render_batch(site2, J.JobSpec(program="pfield"))
        self.assertNotIn("--mem", script2)
        self.assertIn("#SBATCH -t 00:30:00", script2)


class AddProgramTests(unittest.TestCase):
    def test_add_program_and_path(self):
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "cluster.ini")
        with open(path, "w") as f:
            f.write(SITE_INI)
        site = S.load_site(path)
        S.add_program(site, "mine", "{work}/mine", "./mine {args} +pe {pes} ++server ++server-port {port}", "--inject myInject")
        again = S.load_site(path)
        self.assertEqual(again.programs["mine"].directory, "/work/alloc/me/appspector/mine")
        self.assertEqual(again.programs["mine"].viewer_args, "--inject myInject")
        S.add_program(site, "py", "/d", "c4p-python p.py +pe {pes}", "", "procs=pes")
        again = S.load_site(path)
        self.assertEqual((again.programs["py"].viewer_args, again.programs["py"].options), ("", "procs=pes"))
        d, c, v = J.JobSpec(program="mine", args="-x", pes=2, auth=False).resolve(again)
        self.assertEqual((d, c), ("/work/alloc/me/appspector/mine", "./mine -x +pe 2 ++server ++server-port 1234"))
        from appspector.shell import Shell
        sh = Shell(path)
        sh.say = lambda text: None
        sh.do_program("/home/me/prog/leanmd -s 10")
        d, c, v = sh.spec.resolve(sh.site, "S1")
        self.assertEqual((d, c), ("/home/me/prog", "./leanmd -s 10 +pe 4 ++server ++server-port 1234"
                                                   " ++server-auth /work/alloc/me/appspector/jobs/job-S1.key"))


class AuthTests(unittest.TestCase):
    def test_key_format(self):
        from ccsio import protocol as P
        k1, k2 = J.new_key(), J.new_key()
        self.assertNotEqual(k1, k2)
        self.assertEqual(len(k1), 32)
        self.assertTrue(k1.isdigit())
        raw = P.parse_key(k1)                   # what the server makes of the string
        self.assertEqual(len(raw), 16)
        self.assertEqual(list(raw), [int(k1[i:i + 2]) for i in range(0, 32, 2)])
        self.assertEqual(J.key_file_text(k1), "0 %s\n" % k1)

    def test_slurm_start_writes_key_before_script(self):
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "cluster.ini")
        with open(path, "w") as f:
            f.write(SITE_INI)
        site = S.load_site(path)
        from appspector import launch as L
        sent = []
        saved = (L.reachable, L.ssh, L.submit, J.JOBS_FILE)
        L.reachable = lambda alias: True
        L.ssh = lambda alias, cmd, stdin=None, **kw: self.assertNotIn("++server-auth", cmd) or sent.append(stdin) or ""
        L.submit = lambda alias, script: "4242"
        J.JOBS_FILE = os.path.join(tmp, "jobs.json")
        try:
            job = J.start(site, J.JobSpec(program="pfield", pes=4), log=lambda s: None)
            self.assertEqual(job.id, "4242")
            self.assertEqual(len(job.key), 32)
            cmd = sent[0]
            keyfile = cmd.split("touch ")[1].split("\n")[0]
            self.assertTrue(keyfile.startswith("/work/alloc/me/appspector/jobs/pfield-") and keyfile.endswith(".key"))
            self.assertIn("set -e\nmkdir -p /work/alloc/me/appspector/jobs\ntouch %s\nchmod 600 %s\ncat > %s <<'APPSPECTOR_EOF'\n0 %s\nAPPSPECTOR_EOF\ncat > /work/alloc/me/appspector/jobs/pfield-"
                          % (keyfile, keyfile, keyfile, job.key), cmd)
            self.assertIn("++server-auth %s\n" % keyfile, cmd)        # the batch script names the same file
            self.assertEqual(J.find_job("4242").key, job.key)          # the record keeps the key
            self.assertEqual(oct(os.stat(J.JOBS_FILE).st_mode & 0o777), "0o600")
            self.assertIn(", auth) submitted", job.label())
            # --no-auth: no key file, no key
            sent.clear()
            job2 = J.start(site, J.JobSpec(program="pfield", pes=4, auth=False), log=lambda s: None)
            self.assertEqual(job2.key, "")
            self.assertNotIn("chmod 600", sent[0])
            self.assertNotIn("++server-auth", sent[0])
        finally:
            L.reachable, L.ssh, L.submit, J.JOBS_FILE = saved

    def test_remote_write_command_through_bash(self):
        """The command the launcher sends over ssh, run by a real bash: both
        files land with the right contents (the 2026-10-26 bug put the batch
        script inside the key file)."""
        import subprocess
        work = tempfile.mkdtemp()
        script = "#!/bin/bash\n#SBATCH -J x\n./prog ++server-auth %s/jobs/k.key\n" % work
        cmd = J.remote_write_command(work, work + "/jobs/s.sbatch", script, work + "/jobs/k.key", "12" * 16)
        r = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(work + "/jobs/k.key") as f:
            self.assertEqual(f.read(), "0 %s\n" % ("12" * 16))
        self.assertEqual(oct(os.stat(work + "/jobs/k.key").st_mode & 0o777), "0o600")
        with open(work + "/jobs/s.sbatch") as f:
            self.assertEqual(f.read(), script)
        # without a key: only the script
        cmd = J.remote_write_command(work, work + "/jobs/t.sbatch", script)
        self.assertEqual(subprocess.run(["bash", "-c", cmd]).returncode, 0)
        self.assertTrue(os.path.exists(work + "/jobs/t.sbatch"))
        # a failing step fails the whole command
        cmd = J.remote_write_command("/nonexistent-root/x", "/nonexistent-root/x/jobs/s", script)
        self.assertNotEqual(subprocess.run(["bash", "-c", cmd], capture_output=True).returncode, 0)

    def test_local_start_writes_key_file(self):
        tmp = tempfile.mkdtemp()
        prog = os.path.join(tmp, "prog")
        with open(prog, "w") as f:
            f.write("#!/bin/sh\nsleep 30\n")
        os.chmod(prog, 0o755)
        site = S.load_site("local")
        site.work = os.path.join(tmp, "runs")
        old = J.JOBS_FILE
        J.JOBS_FILE = os.path.join(tmp, "jobs.json")
        try:
            job = J.start(site, J.JobSpec(directory=tmp, command="./prog +pe {pes} ++server ++server-port {port}", pes=1),
                          log=lambda s: None)
            try:
                keyfiles = [f for f in os.listdir(site.work) if f.endswith(".key")]
                self.assertEqual(len(keyfiles), 1)
                kp = os.path.join(site.work, keyfiles[0])
                self.assertEqual(oct(os.stat(kp).st_mode & 0o777), "0o600")
                with open(kp) as f:
                    self.assertEqual(f.read(), "0 %s\n" % job.key)
                self.assertEqual(len(job.key), 32)
            finally:
                J.stop(site, job)
        finally:
            J.JOBS_FILE = old

    def test_reused_pid_is_neither_reported_nor_signalled(self):
        """The job died unnoticed and its pid went to another program."""
        import subprocess
        other = subprocess.Popen(["sleep", "30"], start_new_session=True)
        try:
            site = S.load_site("local")
            job = J.Job(id="local-%d" % other.pid, site="local", program="p", args="", pes=1, port=1, out="/o",
                        submitted=time.time() - 3600, pid=other.pid, state="running")
            with mock.patch.object(J, "record"), mock.patch.object(J, "disconnect"):
                self.assertEqual(J.status(site, job), "ended")
                J.stop(site, job)
                self.assertIsNone(other.poll())
                job.submitted = time.time()             # the job's own process
                self.assertTrue(J._job_alive(job))
        finally:
            other.kill()
            other.wait()

    def test_local_stop_kills_the_whole_job(self):
        """A local job's command can start processes of its own (charmrun.start
        does); stop must end them too, not just the shell that ran the command."""
        tmp = tempfile.mkdtemp()
        prog = os.path.join(tmp, "prog")
        with open(prog, "w") as f:
            f.write("#!/bin/sh\nsleep 300 &\necho $! > child.pid\nwait\n")
        os.chmod(prog, 0o755)
        site = S.load_site("local")
        site.work = os.path.join(tmp, "runs")
        old = J.JOBS_FILE
        J.JOBS_FILE = os.path.join(tmp, "jobs.json")
        try:
            job = J.start(site, J.JobSpec(directory=tmp, command="./prog {pes}", pes=1, auth=False),
                          log=lambda s: None)
            pidfile = os.path.join(tmp, "child.pid")
            deadline = time.time() + 10
            while time.time() < deadline and not (os.path.exists(pidfile) and open(pidfile).read().strip()):
                time.sleep(0.05)
            child = int(open(pidfile).read())
            self.assertTrue(J._pid_alive(child))
            J.stop(site, job)
            deadline = time.time() + 5
            while time.time() < deadline and J._pid_alive(child):
                time.sleep(0.05)
            self.assertFalse(J._pid_alive(child), "the job's child outlived stop")
            self.assertFalse(J._pid_alive(job.pid))
            self.assertEqual(job.state, "cancelled")
        finally:
            J.JOBS_FILE = old

    def test_jobs_lists_live_only_unless_all(self):
        from appspector.shell import Shell
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "cluster.ini")
        with open(path, "w") as f:
            f.write(SITE_INI)
        old = J.JOBS_FILE
        J.JOBS_FILE = os.path.join(tmp, "jobs.json")
        try:
            mk = lambda i, st: J.Job(id=i, site="cluster", program="pfield", args="", pes=4, port=1234, out="/o",
                                     submitted=float(i), state=st)
            J.save_jobs([mk("1", "completed"), mk("2", "cancelled"), mk("3", "completing"), mk("4", "up")])
            sh = Shell(path)
            out = []
            sh.say = out.append
            J_status = J.status
            J.status = lambda site, job: job.state           # no scheduler in a test
            try:
                sh.do_jobs("")
                self.assertEqual([l.split()[0] for l in out], ["3", "4"])
                del out[:]
                sh.do_jobs("all")
                self.assertEqual([l.split()[0] for l in out], ["1", "2", "3", "4"])
                del out[:]
                J.save_jobs([mk("1", "completed")])
                sh.do_jobs("")
                self.assertIn("no live jobs", out[0])
            finally:
                J.status = J_status
        finally:
            J.JOBS_FILE = old

    def test_view_passes_key(self):
        import subprocess
        from appspector.shell import Shell
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "cluster.ini")
        with open(path, "w") as f:
            f.write(SITE_INI)
        sh = Shell(path)
        sh.say = lambda text: None
        sh.current = J.Job(id="7", site="cluster", program="pfield", args="", pes=4, port=1234, out="/o",
                           submitted=1.0, state="up", node="cn1", key="12" * 16)
        calls = []
        saved = (J.connect, subprocess.Popen)
        J.connect = lambda site, job: ("127.0.0.1", 1234)
        subprocess.Popen = lambda cmdline, **kw: calls.append(cmdline) or type("P", (), {"wait": lambda self: 0})()
        try:
            sh.do_view("")
            self.assertEqual(calls[0][-2:], ["--job", "7"])         # the viewer finds the key in the record
            self.assertNotIn("12" * 16, " ".join(calls[0]))
            sh.do_view("-- --no-image -k 9999")
            self.assertEqual(calls[1][-3:], ["--no-image", "-k", "9999"])       # the user's key wins
            sh.current.key = ""
            sh.do_view("")
            self.assertNotIn("-k", calls[2])
        finally:
            J.connect, subprocess.Popen = saved


class ForwardTests(unittest.TestCase):
    """connect() keeps a forward that works, so two clients can share it."""

    def setUp(self):
        from fake_server import FakeCcsServer
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "cluster.ini")
        with open(path, "w") as f:
            f.write(SITE_INI)
        self.site = S.load_site(path)
        self.saved = (J.JOBS_FILE, J.L.FWD_FILE, J.L.forward_add, J.L.forward_cancel, J._port_free)
        J.JOBS_FILE = os.path.join(tmp, "jobs.json")
        J.L.FWD_FILE = os.path.join(tmp, "forward")
        self.key = "12" * 16
        self.srv = FakeCcsServer(key=parse_key(self.key))     # stands for the forward's local end
        self.added, self.cancelled = [], []

        def add(site, local_port, node, remote_port, job=""):
            spec = "%d:%s:%d" % (local_port, node, remote_port)
            self.added.append(spec)
            self.register(spec, *J.L.forwards(site))
            return spec

        def cancel(site, spec):
            self.cancelled.append(spec)
            self.register(*[s for s in J.L.forwards(site) if s != spec])
        J.L.forward_add, J.L.forward_cancel = add, cancel

    def tearDown(self):
        J.JOBS_FILE, J.L.FWD_FILE, J.L.forward_add, J.L.forward_cancel, J._port_free = self.saved
        self.srv.close()

    def register(self, *specs):
        with open(J.L.FWD_FILE, "w") as f:
            f.writelines("%s site=%s pid=0\n" % (s, self.site.ssh) for s in specs)

    def job(self, id="7", node="cn1", key=None):
        return J.Job(id=id, site="cluster", program="pfield", args="", pes=4, port=1234, out="/o",
                     submitted=1.0, state="up", node=node, key=key or self.key)

    def test_working_forward_is_shared(self):
        spec = "%d:cn1:1234" % self.srv.port
        self.register(spec)
        job = self.job()
        self.assertEqual(J.connect(self.site, job), ("127.0.0.1", self.srv.port))
        self.assertEqual((self.added, self.cancelled, job.forward), ([], [], spec))

    def test_dead_forward_is_replaced_on_the_same_port(self):
        port = self.srv.port
        self.register("%d:cn1:1234" % port)
        J._port_free = lambda p: True
        # the server refuses this key: an earlier job's forward to the same node
        self.assertEqual(J.connect(self.site, self.job(key="34" * 16)), ("127.0.0.1", port))
        self.assertEqual((len(self.cancelled), self.added), (1, ["%d:cn1:1234" % port]))

    def test_two_jobs_at_once(self):
        first = "%d:cn1:1234" % self.srv.port
        self.register(first)
        J._port_free = lambda p: p != 1234
        b = self.job(id="8", node="cn2")
        self.assertEqual(J.connect(self.site, b), ("127.0.0.1", 1235))
        self.assertEqual((self.added, self.cancelled), (["1235:cn2:1234"], []))
        self.assertEqual(J.connect(self.site, self.job()), ("127.0.0.1", self.srv.port))    # the first still serves
        self.assertEqual(sorted(J.L.forwards(self.site.ssh)), sorted([first, "1235:cn2:1234"]))

    def test_a_stale_copy_does_not_revive_an_ended_job(self):
        a, stale = self.job(), self.job()
        a.state = "cancelled"
        J.record(a)
        with self.assertRaisesRegex(J.L.LaunchError, "job 7 has ended \\(cancelled\\)"):
            J.connect(self.site, stale)
        self.assertEqual((self.added, J.find_job("7").state), ([], "cancelled"))
        self.assertEqual(J.why_ended(self.site, self.job()), (True, "was cancelled"))   # without asking Slurm

    def test_disconnect_leaves_another_jobs_forward(self):
        a = self.job()
        a.forward = "1234:cn1:1234"
        self.register("1234:cn1:1234", "1235:cn2:1234")
        J.disconnect(self.site, a)
        self.assertEqual((self.cancelled, a.forward), (["1234:cn1:1234"], ""))
        self.assertEqual(J.L.forwards(self.site.ssh), ["1235:cn2:1234"])
        # b got the node and port of a, which had ended: the forward is b's now
        a.forward, b = "1235:cn2:1234", self.job(id="8", node="cn2")
        b.forward = a.forward
        J.record(b)
        J.disconnect(self.site, a)
        self.assertEqual((self.cancelled, a.forward), (["1234:cn1:1234"], ""))

    def test_forward_of_an_ended_job_is_removed(self):
        a = self.job()
        a.forward = "1234:cn1:1234"
        self.register(a.forward)
        with mock.patch.object(J.L, "ssh", return_value="TIMEOUT\n"):
            self.assertEqual(J.status(self.site, a), "timeout")
        self.assertEqual((self.cancelled, J.find_job("7").forward), (["1234:cn1:1234"], ""))


class ForwardRegistryTests(unittest.TestCase):
    """launch.forward_*: several forwards, through the master or a process."""

    def setUp(self):
        self.calls, self.master = [], True
        self.ps = "ssh -f -N -o BatchMode=yes -L 1235:cn1:1234 anvil\n"
        L = J.L

        def run(cmd, **kw):
            if cmd[0] != "ps":
                self.calls.append(" ".join(cmd))
            return mock.Mock(returncode=0 if cmd[:3] != ["ssh", "-O", "check"] or self.master else 255,
                             stdout={"pgrep": "4242\n", "ps": self.ps}.get(cmd[0], ""), stderr="")
        for p in (mock.patch.object(L, "FWD_FILE", os.path.join(tempfile.mkdtemp(), "fwd")),
                  mock.patch.object(L.subprocess, "run", side_effect=run),
                  mock.patch.object(L.os, "kill", side_effect=lambda pid, sig: self.calls.append("kill %d" % pid))):
            p.start()
            self.addCleanup(p.stop)

    def test_several(self):
        L = J.L
        a = L.forward_add("delta", 1234, "cn1", 1234)
        self.master = False
        b = L.forward_add("anvil", 1235, "cn1", 1234)           # the same node name on another cluster
        self.assertEqual((L.forwards("delta"), L.forwards("anvil")), ([a], [b]))
        self.assertEqual((L.forward_find("anvil", "cn1", 1234), L.forward_find("delta", "cn2", 1234)), (b, ""))
        self.calls.clear()
        L.forward_cancel("delta", b)                            # not delta's
        self.assertEqual(self.calls, [])
        L.forward_cancel("delta", a)
        self.assertEqual(self.calls, ["ssh -O cancel -L 1234:cn1:1234 delta"])
        L.forward_cancel("anvil", b)
        self.assertEqual(self.calls[1:], ["kill 4242"])
        self.assertEqual(L.forwards("delta") + L.forwards("anvil"), [])

    def test_a_reused_pid_is_not_killed(self):
        L, self.master = J.L, False
        spec = L.forward_add("anvil", 1235, "cn1", 1234)
        self.ps = "sleep 300\n"
        L.forward_cancel("anvil", spec)
        self.assertNotIn("kill 4242", self.calls)
        self.assertEqual(L.forwards("anvil"), [])

    def launch(self, *argv):
        """launch.main() with the cluster's side faked; returns its output."""
        import contextlib
        import io
        out = io.StringIO()
        with mock.patch.object(J.L, "ssh", return_value=""), \
             mock.patch.object(J.L, "wait_for_server", return_value=("10.0.0.1", 1234, "n1")), \
             mock.patch.object(J.L, "Server"), \
             mock.patch.object(J, "JOBS_FILE", os.path.join(os.path.dirname(J.L.FWD_FILE), "jobs.json")), \
             contextlib.redirect_stdout(out):
            self.assertEqual(J.L.main(list(argv)), 0)
        return out.getvalue()

    def test_launch_stop_leaves_other_jobs_on_the_node(self):
        L = J.L
        L.forward_add("delta", 1234, "n1", 1234, "111")
        b = L.forward_add("delta", 1300, "n1", 1300, "222")
        self.launch("stop", "--site", "delta", "--job", "111")      # whether or not it is still queued
        self.assertEqual(L.forwards("delta"), [b])
        self.launch("stop", "--site", "delta")
        self.assertEqual(L.forwards("delta"), [])

    def test_launch_attach_shares_a_forward(self):
        L = J.L
        attach = ("attach", "--site", "delta", "--job", "111", "--out", "/o", "--check", "--keep")
        a = L.forward_add("delta", 1240, "n1", 1234, "111")         # a viewer's
        self.assertIn("already registered", self.launch(*attach))
        self.assertEqual(L.forwards("delta"), [a])                  # not taken away on exit
        L.forward_cancel("delta", a)
        self.launch(*attach)
        self.assertEqual(L.forwards("delta"), [])                   # its own is
        with mock.patch.object(L, "_in_use", return_value=True):    # unless a viewer uses it by now
            self.launch(*attach)
        self.assertEqual(L.forwards("delta", "111"), ["1234:n1:1234"])

    def test_reused_port_and_old_file(self):
        L = J.L
        with open(L.FWD_FILE, "w") as f:
            f.write("1234:cn1:1234")                            # as written before there could be several
        self.assertEqual(L.forward_find("delta", "cn1", 1234), "1234:cn1:1234")
        L.forward_add("delta", 1234, "cn9", 1300)               # ssh took the port: the old one is dead
        self.assertEqual(L.forwards("delta"), ["1234:cn9:1300"])


class WhyEndedTests(unittest.TestCase):
    def ask(self, state, out=""):
        site = S.Site(name="cl", scheduler="slurm", ssh="cl")
        job = J.Job(id="7", site="cl", program="p", args="", pes=1, port=1, out="/o", submitted=1.0, state="up")

        def ssh(alias, cmd, **kw):
            return out if cmd.startswith("tail") else state
        with mock.patch.object(J.L, "ssh", side_effect=ssh), mock.patch.object(J, "record") as record, \
             mock.patch.object(J, "find_job", return_value=None):
            r = J.why_ended(site, job)
            record.assert_not_called()
        return r

    def test_cluster(self):
        self.assertEqual(self.ask("TIMEOUT"), (True, "reached its time limit"))
        self.assertEqual(self.ask("OUT_OF_MEMORY"), (True, "ran out of memory"))
        self.assertEqual(self.ask("CANCELLED by 12"), (True, "was cancelled"))
        self.assertEqual(self.ask("RUNNING cn1"), (False, "is still running"))
        self.assertEqual(self.ask(""), (False, "cannot be checked (no answer from cl)"))
        self.assertEqual(self.ask("FAILED", "x\nReason: bad index\n\n"),
                         (True, "failed; its last output: Reason: bad index"))
        self.assertEqual(self.ask("FAILED", "slurmstepd: error: Detected 1 oom_kill event\nsrun: x"),
                         (True, "ran out of memory"))

    def test_uncollected_local_process_has_ended(self):
        """The viewer cannot collect the launcher's child, which stays in the
        process table until the launcher does."""
        p = subprocess.Popen(["true"])
        try:
            end = time.time() + 5
            while J._started_at(p.pid) != 0 and time.time() < end:
                time.sleep(0.02)
            job = J.Job(id="l", site="local", program="p", args="", pes=1, port=1, out="/nonexistent",
                        submitted=time.time(), state="up", pid=p.pid)
            with mock.patch.object(J, "find_job", return_value=None):
                self.assertEqual(J.why_ended(S.Site(name="local"), job)[0], True)
        finally:
            p.wait()


class RecordTests(unittest.TestCase):
    def test_records(self):
        tmp = tempfile.mkdtemp()
        old = J.JOBS_FILE
        J.JOBS_FILE = os.path.join(tmp, "jobs.json")
        try:
            j = J.Job(id="123", site="cluster", program="pfield", args="", pes=4, port=1234, out="/o", submitted=1.0)
            J.record(j)
            j.state = "up"
            j.node = "cn1"
            J.record(j)
            self.assertEqual(len(J.load_jobs()), 1)
            self.assertEqual(J.find_job("123").node, "cn1")
            self.assertIsNone(J.find_job("999"))
            self.assertIn("pfield on cluster (4 PEs, port 1234) up", J.find_job("123").label())
        finally:
            J.JOBS_FILE = old


if __name__ == "__main__":
    unittest.main()
