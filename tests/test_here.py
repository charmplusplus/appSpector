"""appspector-run (appspector.here): start a job on the cluster itself and
print the attach line. sbatch, squeue and scancel are scripts in a directory
on PATH; the job is a FakeCcsServer. Also cluster/frontier.env."""
import io
import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(__file__))

import ccsio
from appspector import here
from appspector import jobs as J
from appspector import launch as L
from appspector import shell as SH
from appspector import sites as S
from fake_server import FakeCcsServer
from fake_socks import FakeSocks

SITE = """[site]
scheduler = slurm
transport = socks
ssh = me@far.example.org
work = {tmp}/work
account = abc123
partition = batch
cores_per_node = 56
default_procs_per_node = 2
mem =
launcher = srun -n {{procs}} -c {{cores_per_proc}}

[programs]
pfield = {{work}}/pf | ./pfield {{args}} +pe {{pes}} ++server ++server-port {{port}} | --inject here --no-image
"""


class HereTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.site = os.path.join(self.tmp, "site.ini")
        with open(self.site, "w") as f:
            f.write(SITE.format(tmp=self.tmp))
        os.mkdir(os.path.join(self.tmp, "bin"))
        self.tool("sbatch", 'cp "$2" %s/submitted; out=$(sed -n "s/^#SBATCH -o //p" "$2" | sed s/%%j/4711/)\n'
                            'cat %s/output > "$out"; echo "4711;frontier"' % (self.tmp, self.tmp))
        self.tool("squeue", "cat %s/state" % self.tmp)
        self.tool("sacct", "echo FAILED")
        self.write("state", "RUNNING frontier[00337-00338,00400]\n")
        self.write("output", "Charm++> hello\nccs: Server IP = 10.0.0.1, Server port = 1234 $\n")
        for p in (mock.patch.dict(os.environ, PATH=os.path.join(self.tmp, "bin") + ":" + os.environ["PATH"]),
                  mock.patch.object(J, "JOBS_FILE", os.path.join(self.tmp, "jobs.json")),
                  mock.patch.object(S, "USER_DIR", self.tmp), mock.patch.object(L.time, "sleep")):
            p.start()
            self.addCleanup(p.stop)

    def write(self, name, text):
        with open(os.path.join(self.tmp, name), "w") as f:
            f.write(text)

    def tool(self, name, body):
        self.write("bin/" + name, "#!/bin/bash\n%s\n" % body)
        os.chmod(os.path.join(self.tmp, "bin", name), 0o755)

    def run_here(self, *words):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            r = here.main([self.site, "far"] + list(words))
        return r, out.getvalue() + err.getvalue()

    def test_start_and_attach(self):
        commands = []
        run = subprocess.run
        with mock.patch.object(subprocess, "run", side_effect=lambda argv, **kw: commands.append(argv) or run(argv, **kw)):
            r, out = self.run_here("--pes", "4", "--qos", "debug", "pfield", "-k", "16", "--pes", "a b")
        self.assertEqual(r, 0, out)
        line = re.search(r"^  (attach far 4711 frontier00337 1234 (\d{32}) pfield)$", out, re.M)
        self.assertTrue(line, out)
        key = line.group(2)
        self.assertNotIn(key, repr(commands))                   # `ps` on a login node is for everyone
        self.assertNotIn("ssh", [c[0] for c in commands])
        with open(os.path.join(self.tmp, "submitted")) as f:
            script = f.read()
        self.assertIn("#SBATCH -p batch\n#SBATCH -q debug\n#SBATCH -N 1\n", script)
        self.assertIn("./pfield -k 16 --pes 'a b' +pe 4 ++server ++server-port 1234 ++server-auth ", script)
        self.assertNotIn(key, script)
        keyfile = re.search(r"\+\+server-auth (\S+)", script).group(1)
        with open(keyfile) as f:
            self.assertEqual(f.read(), "0 %s\n" % key)
        self.assertEqual(stat.S_IMODE(os.stat(keyfile).st_mode), 0o600)

        r, again = self.run_here("--show", "4711")              # its line once more
        self.assertEqual(r, 0, again)
        self.assertIn(line.group(1), again)

        # the laptop takes the line as it is
        job = FakeCcsServer(node_sizes=(2, 2), key=ccsio.parse_key(key))
        self.addCleanup(job.close)
        login = FakeSocks({"frontier00337": "127.0.0.1"})
        self.addCleanup(login.close)
        self.write("far.ini", SITE.format(tmp=self.tmp).replace("[programs]", "socks_port = %d\n[programs]" % login.port))
        self.write("laptop.json", "[]")
        with mock.patch.object(J, "JOBS_FILE", os.path.join(self.tmp, "laptop.json")):
            sh = SH.Shell()
            said = []
            sh.say = said.append
            sh.onecmd(line.group(1).replace(" 1234 ", " %d " % job.port))
            self.assertIn("attached to 4711 pfield", said[-1])
            self.assertEqual(J.find_job("4711").viewer_args, "--inject here --no-image")
            sh.onecmd("attach far 4711 frontier00337 %d nosuch" % job.port)
            self.assertIn("no program 'nosuch'", said[-1])

    def test_no_auth(self):
        r, out = self.run_here("--no-auth", "pfield")
        self.assertEqual(r, 0, out)
        self.assertRegex(out, r"(?m)^  attach far 4711 frontier00337 1234 pfield$")

    def test_job_fails(self):
        self.write("state", "")
        self.write("output", "srun: error: no such file\n")
        r, out = self.run_here("pfield")
        self.assertEqual(r, 1)
        self.assertIn("ended before the server came up", out)
        self.assertIn("no such file", out)
        r, out = self.run_here("--show", "4711")
        self.assertEqual((r, "has ended (failed)" in out), (1, True), out)

    def test_interrupted(self):
        with mock.patch.object(J, "wait_until_up", side_effect=KeyboardInterrupt):
            r, out = self.run_here("pfield")
        self.assertEqual(r, 130)
        self.assertIn("appspector-run --show 4711", out)

    def test_wrong_use(self):
        self.assertIn("no program 'x'", self.run_here("x")[1])
        self.assertIn("no job 99", self.run_here("--show", "99")[1])
        self.assertIn("pfield", self.run_here("--list")[1])
        for words in ((), ("--pes", "4")):
            with self.assertRaises(SystemExit):
                self.run_here(*words)

    def test_slurm_does_not_answer(self):
        run = subprocess.run

        def slow(argv, **kw):
            if "sbatch" in argv[-1]:
                raise subprocess.TimeoutExpired(argv, 120)
            return run(argv, **kw)
        with mock.patch.object(subprocess, "run", side_effect=slow):
            r, out = self.run_here("pfield")
        self.assertEqual(r, 1)
        self.assertIn("may have been submitted", out)

    def test_state_is_printed_when_it_changes(self):
        out = io.StringIO()
        with redirect_stdout(out):
            log = here.changes()
            for text in ("     0s  PENDING", "    10s  PENDING", "    20s  RUNNING cn1", "    30s  RUNNING cn1"):
                log(text)
        self.assertEqual(out.getvalue(), "  PENDING\n  RUNNING cn1\n")

    def test_no_ssh_line_runs_nothing_here(self):
        """Only appspector-run may run cluster commands on this machine."""
        for line in ("", "ssh =\n", "shh = far\n", "ssh = this machine\n"):
            self.write("typo.ini", SITE.format(tmp=self.tmp).replace("transport = socks\nssh = me@far.example.org\n", line))
            site = S.load_site("typo")
            job = J.Job(id="1", site="typo", program="p", args="", pes=1, port=1, out=self.site, submitted=1.0)
            ran = []
            with mock.patch.object(subprocess, "run", side_effect=lambda argv, **kw: ran.append(argv[0]) or mock.Mock(returncode=255, stderr="")):
                for do in (lambda: J.start(site, J.JobSpec(program="pfield")), lambda: J.stop(site, job),
                           lambda: L.ssh(site.ssh, "true"), lambda: L.submit(site.ssh, "x")):
                    with self.assertRaises(L.LaunchError):
                        do()
            self.assertEqual(job.state, "submitted")        # not "cancelled"
            self.assertLessEqual(set(ran), {"ssh"}, line)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "work", "jobs")))

    def test_program_named_with_a_digit(self):
        self.write("far.ini", SITE.format(tmp=self.tmp) + "2dwave = /w | ./2dwave | --no-perf\n")
        self.write("laptop.json", "[]")
        sh = SH.Shell()
        said = []
        sh.say = said.append
        with mock.patch.object(J, "server", side_effect=ccsio.CcsError("off")):
            sh.onecmd("attach far 7 n1 1234 2dwave")
            self.assertEqual((J.find_job("7").program, J.find_job("7").key), ("2dwave", ""), said)
            with mock.patch("sys.stdin", io.StringIO("\n")), redirect_stdout(io.StringIO()):
                self.assertEqual(SH.main(["attach", "far", "8", "n1", "1234", "2dwave"]), 1)      # recorded, no answer
        self.assertEqual(J.find_job("8").program, "2dwave")

    def test_first_node(self):
        for nodes, first in (("cn1", "cn1"), ("cn[003-004,009]", "cn003"), ("a1,b2", "a1"), ("cn[7]", "cn7"),
                             ("nid[0001-0002]-ib", "nid0001-ib"), ("c[1-2]n[01-04],d5", "c1n01"), ("cn[3,5],a1", "cn3")):
            self.assertEqual(L.first_node(nodes), first)


class EnvFileTests(unittest.TestCase):
    def bash(self, text):
        r = subprocess.run(["bash", "-c", "set -eu\n" + text], capture_output=True, text=True, cwd=ROOT,
                           env=dict(os.environ, USER="me", ALLOC="abc123"))
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def test_frontier(self):
        out = self.bash('source cluster/frontier.env; OLCF_HWLOC_ROOT=/hw; charm_build_args; site_env > /dev/null\n'
                        'echo "$SITE_SSH $TRANSPORT $WORK_DEFAULT ${#CHARM_BUILD_ARGS[@]} ${CHARM_BUILD_ARGS[0]}"')
        self.assertEqual(out, "me@frontier.olcf.ornl.gov socks /ccs/proj/abc123/me/appspector 1 "
                              "--with-cmake-args=-DHWLOC_ROOT_DIR=/hw -DRECONVERSE_ENABLE_CPU_AFFINITY=ON\n")

    def test_scripts_parse(self):
        for f in ["cluster/setup.sh"] + ["cluster/%s.env" % s for s in ("delta", "anvil", "frontier")]:
            self.bash("bash -n " + f)


if __name__ == "__main__":
    unittest.main()
