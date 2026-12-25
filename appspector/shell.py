"""The appSpector command shell: fire a job, see that it is up, open the
viewer. Interaction with the running program (clicks, Balance, the load
views) lives in the viewer window, except steering a charm4py program
(`steer`), which works from here too.

    python3 -m appspector                 # interactive
    python3 -m appspector run --site delta --program pfield --pes 16 --args "-k 16"
    python3 -m appspector view 23143979   # one-shot forms of the same commands
    python3 -m appspector steer 23143979 set_rate 0.5
    python3 -m appspector login frontier  # the ssh command to run, for a site with transport = socks
    python3 -m appspector attach frontier 1234567 frontier01257 1234   # asks for the key

Shell commands:
    sites | site NAME | site fetch NAME [SSH:PATH]     choose or import a site
    programs | program NAME [ARGS...]                   what to run (free text after the name is its arguments)
    program /path/to/exe [ARGS...] | program add NAME DIR | CMD   your own programs
    pes N | nodes N | ppn N | walltime HH:MM:SS | port N
    show                                                the spec as it stands
    run [--no-auth]                                     submit; the shell says when the job is up
    jobs [all] | status [ID] | log [ID] | attach ID | stop [ID]   jobs: live ones; jobs all: ended ones too
    view [ID]                                           open the viewer window on the job
    login [SITE]                                        the ssh command that opens a site with transport = socks
    attach SITE JOB NODE PORT [KEY] [PROGRAM]                     a job that was started by hand on the cluster
    steer [list] | steer NAME [ARGS] [K=V] | steer eval SOURCE   call what a charm4py job exposes (charm4py.steer)
    quit
"""

import argparse
import cmd
import os
import re
import shlex
import subprocess
import sys
import threading

from . import command_name
from . import jobs as J
from . import launch as L
from . import sites as S


LONG_DIGITS = re.compile(r"\d{20,}")        # a job's key, whole or cut short


def hide_key(text):
    return LONG_DIGITS.sub("(key)", text)


class Shell(cmd.Cmd):
    prompt = "appspector> "
    intro = """appSpector: run a Charm++ program on a site and watch it. The sequence is
  1. site NAME             where to run ('sites' lists them; 'site fetch NAME SSH:PATH' imports one)
  2. program NAME [ARGS]   what to run ('programs' lists the site's; a /path works; 'program add' remembers yours)
  3. pes N  [nodes N, ppn N, walltime HH:MM:SS]   how big ('show' displays the result)
  4. run                   submit; a line appears here when the job is up
  5. view                  open the viewer window on it (clicks and buttons live there)
'help' explains any command; 'jobs' and 'attach ID' return to earlier jobs; 'quit' keeps jobs running."""

    def __init__(self, site="local"):
        super().__init__()
        self.site = S.load_site(site)
        self.spec = J.JobSpec()
        self.current = None          # Job
        self.viewers = []
        self._waiters = []
        self._steer_servers = {}     # job id -> (ccsio.Server, the forward it uses), kept between steer commands
        self.steer_failed = False    # the last steer command failed (the one-shot form's exit status)

    def precmd(self, line):
        """Keep a pasted `attach ... KEY` out of the history (arrow keys),
        also one with a word missing or mistyped."""
        words = line.split()
        if (words[:1] == ["attach"] and len(words) > 2) or LONG_DIGITS.search(line):
            try:
                import readline
                n = readline.get_current_history_length()
                if n and readline.get_history_item(n) == line:
                    readline.remove_history_item(n - 1)
            except (ImportError, ValueError):
                pass
        return line

    def default(self, line):
        self.say("unknown command: %s ('help' lists them)" % hide_key(line))

    # -- helpers --------------------------------------------------------------
    def say(self, text):
        print(text)

    def _job(self, arg):
        job = J.find_job(arg.strip()) if arg.strip() else self.current
        if job is None:
            self.say("no job (give an id, see 'jobs')")
        return job

    def _site_of(self, job):
        return self.site if job.site == self.site.name else S.load_site(job.site)

    def _unchecked(self, job):
        """Behind the state of a job whose scheduler cannot be asked from here."""
        try:
            by_hand = job.state not in J.TERMINAL and self._site_of(job).by_hand
        except (KeyError, ValueError):
            return ""
        return "  (not checked; squeue in the login window tells)" if by_hand else ""

    # -- site and spec ----------------------------------------------------------
    def do_sites(self, arg):
        """sites: list known sites."""
        for name, path in S.site_files().items():
            mark = "*" if name == self.site.name else " "
            self.say("%s %-10s %s" % (mark, name, path))

    def do_site(self, arg):
        """site NAME | site fetch NAME SSH:REMOTE_PATH: select a site, or copy a site file written by a cluster's setup script."""
        words = arg.split()
        if not words:
            self.say("site %s (%s), scheduler %s, work %s" % (self.site.name, self.site.path, self.site.scheduler, self.site.work))
            return
        if words[0] == "fetch":
            if len(words) < 3:
                self.say("usage: site fetch NAME SSH_ALIAS:/path/to/site.ini")
                return
            name, src = words[1], words[2]
            try:
                dest = J.fetch_site(name, src)
            except (L.LaunchError, ValueError) as e:
                self.say(str(e))
                return
            self.say("saved %s" % dest)
            words = [name]
        try:
            self.site = S.load_site(words[0])
            self.spec = J.JobSpec()
            self.say("site %s (%s): programs %s\n  next: program NAME [ARGS], then pes N, then run"
                     % (self.site.name, self.site.scheduler, ", ".join(sorted(self.site.programs)) or "none"))
        except (KeyError, ValueError) as e:
            self.say(str(e))

    def do_programs(self, arg):
        """programs: the site's programs and their command lines."""
        for p in self.site.programs.values():
            self.say("%-14s %s\n%15s %s" % (p.name, p.directory, "", p.command))

    def do_program(self, arg):
        """program NAME [ARGS...]      what to run (a name from 'programs'); the rest is its arguments
program /path/to/exe [ARGS...] an executable by path, run as ./exe ARGS +pe {pes} ++server ++server-port {port}
program add NAME DIR | CMD [| VIEWER OPTIONS [| JOB OPTIONS]]   remember a program in your site file ({args} {pes} {port}
    placeholders; job option procs=pes runs one process per PE, as charm4py needs)"""
        words = arg.split(None, 1)
        if not words:
            self.say("program %s %s" % (self.spec.program or self.spec.command, self.spec.args))
            return
        if words[0] == "add":
            rest = words[1] if len(words) > 1 else ""
            name, _, spec = rest.partition(" ")
            if "|" not in spec or not name:
                self.say("usage: program add NAME /path/to/dir | ./prog {args} +pe {pes} ++server ++server-port {port}")
                return
            parts = [x.strip() for x in spec.split("|")]
            path = S.add_program(self.site, name, parts[0], parts[1], parts[2] if len(parts) > 2 else "",
                                  parts[3] if len(parts) > 3 else "")
            self.say("added %s to %s" % (name, path))
            return
        if "/" in words[0]:
            exe = words[0]
            self.spec.program = ""
            self.spec.directory = os.path.dirname(exe) or "."
            self.spec.command = S.DEFAULT_COMMAND.replace("{exe}", os.path.basename(exe))
            self.spec.args = words[1] if len(words) > 1 else ""
            self.summary("pes N, then run")
            return
        if words[0] not in self.site.programs:
            self.say("unknown program %s (known: %s). Use a path, or 'program add NAME DIR | CMD', or 'command DIR | CMD'."
                     % (words[0], ", ".join(sorted(self.site.programs))))
            return
        self.spec.program = words[0]
        self.spec.args = words[1] if len(words) > 1 else ""
        self.spec.directory = self.spec.command = ""
        self.summary("pes N (and nodes N, ppn N on a cluster), then run")

    def do_command(self, arg):
        """command DIRECTORY | COMMAND LINE: run an arbitrary program ({pes} {port} are filled in)."""
        if "|" not in arg:
            self.say("usage: command /path/to/dir | ./prog {args} +pe {pes} ++server ++server-port {port}")
            return
        d, c = arg.split("|", 1)
        self.spec.program = ""
        self.spec.directory, self.spec.command = d.strip(), c.strip()
        self.summary("pes N, then run")

    def _set_int(self, attr, arg, what):
        try:
            setattr(self.spec, attr, int(arg))
        except ValueError:
            self.say("%s needs an integer" % what)
            return
        self.summary("run (or 'show' for the full command)")

    def do_pes(self, arg):
        """pes N: total PEs."""
        self._set_int("pes", arg, "pes")

    def do_nodes(self, arg):
        """nodes N: nodes (slurm sites)."""
        self._set_int("nodes", arg, "nodes")

    def do_ppn(self, arg):
        """ppn N: processes per node (slurm sites)."""
        self._set_int("procs_per_node", arg, "ppn")

    def do_port(self, arg):
        """port N: the job's CCS port."""
        self._set_int("port", arg, "port")

    def do_walltime(self, arg):
        """walltime HH:MM:SS."""
        self.spec.walltime = arg.strip()
        self.summary("run")

    def summary(self, hint=""):
        try:
            directory, command, v = self.spec.resolve(self.site)
        except (KeyError, ValueError) as e:
            self.say("spec incomplete: %s" % e)
            return
        what = self.spec.program or command.split()[0]
        self.say("spec: %s%s on %s: %s PEs over %d process(es) (%d node(s) x %d), %d PE(s) per process, port %d%s" % (
            what, " " + self.spec.args if self.spec.args else "", self.site.name, v["pes"], v["procs"], v["nodes"],
            v["procs"] // v["nodes"], v["cores_per_proc"] if self.site.scheduler != "local" else max(1, v["pes"] // v["procs"]),
            v["port"], ("   next: " + hint) if hint else ""))

    def do_show(self, arg):
        """show: the job spec with the site's defaults filled in, and the command it will run."""
        try:
            directory, command, v = self.spec.resolve(self.site)
        except (KeyError, ValueError) as e:
            self.say("spec incomplete: %s" % e)
            return
        self.say("site %s: %s PEs, %d node(s) x %d proc(s), port %d, walltime %s, auth %s\n  cd %s\n  %s"
                 % (self.site.name, v["pes"], v["nodes"], v["procs"] // v["nodes"], v["port"], v["walltime"],
                    "on (a fresh key per job, <stamp> is the job's time stamp)" if v["keyfile"] else "off",
                    directory, command))

    def do_script(self, arg):
        """script: print the batch script the current spec would submit (slurm sites)."""
        if self.site.scheduler == "local":
            self.say("local site: no batch script, the command runs directly")
            return
        try:
            self.say(J.render_batch(self.site, self.spec)[0])
        except KeyError as e:
            self.say(str(e))

    # -- jobs ---------------------------------------------------------------
    def do_run(self, arg):
        """run [--no-auth]: submit or start the job; a background wait reports when its CCS server is up.
Jobs start with ++server-auth and a fresh key by default ('auth = no' in the site file turns it off);
--no-auth starts this one without."""
        if arg.strip() == "--no-auth":
            self.spec.auth = False
        elif arg.strip():
            self.say("usage: run [--no-auth]")
            return
        try:
            job = J.start(self.site, self.spec, log=self.say)
        except (L.LaunchError, KeyError, ValueError, OSError) as e:
            self.say("run failed: %s" % e)
            return
        self.current = job
        if self.site.scheduler == "local":
            self.say("waiting for its CCS server; a line appears here when it is up, then 'view' opens the viewer.")
        else:
            self.say("queued on %s. A line appears here when the job starts and its CCS server answers\n"
                     "(queue waits range from seconds to hours); 'status' shows the queue state meanwhile,\n"
                     "'log' the job output, and 'view' opens the viewer once it is up. 'quit' keeps the job running;\n"
                     "come back with 'attach %s'." % (self.site.name, job.id))
        self._wait_in_background(job)

    def _wait_in_background(self, job):
        site = self._site_of(job)

        def waiter():
            try:
                J.wait_until_up(site, job, log=lambda s: None)
                self.say("\n*** job %s is up on %s, port %d. Type 'view' to open the viewer. ***\n%s" % (job.id, job.node, job.port, self.prompt))
            except L.LaunchError as e:
                self.say("\n[job %s: %s]\n%s" % (job.id, e, self.prompt))
        t = threading.Thread(target=waiter, daemon=True)
        t.start()
        self._waiters.append(t)

    def do_jobs(self, arg):
        """jobs [all]: live jobs (queued, running, up, or stuck completing), re-checked with the scheduler;
        'jobs all' also lists the last 15 that ended."""
        everything = arg.strip() == "all"
        shown = 0
        for j in J.load_jobs()[-15:]:
            if j.state not in J.TERMINAL:
                try:
                    J.status(self._site_of(j), j)
                except (L.LaunchError, KeyError):
                    pass
            if j.state in J.TERMINAL and not everything:
                continue
            mark = "*" if self.current and j.id == self.current.id else " "
            self.say("%s %s%s" % (mark, j.label(), self._unchecked(j)))
            shown += 1
        if not shown:
            self.say("no live jobs ('jobs all' lists the last 15, ended ones too)")

    def do_status(self, arg):
        """status [ID]: refresh and show a job's state."""
        job = self._job(arg)
        if job:
            try:
                J.status(self._site_of(job), job)
            except L.LaunchError as e:
                self.say(str(e))
            self.say(job.label() + (" on " + job.node if job.node else "") + self._unchecked(job))

    def do_log(self, arg):
        """log [ID]: last lines of the job's output."""
        job = self._job(arg)
        if job:
            self.say(J.log_tail(self._site_of(job), job))

    def do_attach(self, arg):
        """attach ID: make a recorded job current (and wait for it if it is not up yet).
attach SITE JOB NODE PORT [KEY] [PROGRAM]: a job started by hand on the cluster: its Slurm id, the node and port of its
CCS server, and its ++server-auth key (left out for a job without one). The key is not kept in the history."""
        words = arg.split()
        if len(words) > 1:
            self.attach_by_hand(words)
            return
        job = J.find_job(arg.strip())
        if job is None:
            self.say("no recorded job %s; 'jobs' lists them" % arg.strip())
            return
        self.current = job
        if job.site != self.site.name:
            self.site = S.load_site(job.site)
        if job.state != "up":
            self._wait_in_background(job)
        else:
            self.say("attached to " + job.label())

    def attach_by_hand(self, words):
        """True when the job was recorded and answers."""
        if not 4 <= len(words) <= 6:
            self.say("usage: attach ID, or attach SITE JOB NODE PORT [KEY] [PROGRAM]")
            return False
        try:
            site = S.load_site(words[0])
            rest = words[4:]        # KEY PROGRAM, or one of them: a key is a number
            key = rest.pop(0) if rest and (len(rest) == 2 or rest[0].isdigit()) else ""
            job, note = J.attach(site, *words[1:4], key=key, program=rest[0] if rest else "")
        except (KeyError, ValueError, L.LaunchError) as e:
            self.say("not attached: %s" % hide_key(str(e.args[0] if e.args else e)))
            return False
        self.site, self.current = site, job
        self._steer_servers.pop(job.id, None)
        if note:
            self.say("recorded job %s, but it does not answer yet: %s\n('view' tries again)" % (job.id, note))
        else:
            self.say("attached to %s; 'view' opens the viewer" % job.label())
        return not note

    def do_login(self, arg):
        """login [SITE]: for a site with transport = socks, the ssh command that opens the login. Run it in a terminal
window, type the passcode, and keep the window open: it carries the viewer's connections to all your jobs there."""
        try:
            site = S.load_site(arg.strip()) if arg.strip() else self.site
        except (KeyError, ValueError) as e:
            self.say(str(e.args[0]))
            return
        if site.scheduler == "local":
            self.say("site %s is this computer; no login needed" % site.name)
        elif not site.by_hand:
            self.say("site %s needs no special login: appSpector uses ssh itself. If 'ssh %s' asks for a password "
                     "or Duo, run it once in a terminal window and keep that open." % (site.name, site.ssh))
        elif J.login_open(site):
            self.say("a login seems to be open already (something listens on %s). To open another, close that one first:\n  %s"
                     % (site.proxy, J.login_command(site)))
        else:
            self.say("run this in a terminal window and keep the window open:\n  %s" % J.login_command(site))

    def do_view(self, arg):
        """view [ID] [-- VIEWER OPTIONS]: open the viewer window on the job (registers the port forward first).
Options after '--' go to appspector.viewer, e.g. 'view -- --inject myHandler --no-image'; a program's
entry in the site file can carry them as a third field so they apply every time."""
        arg, _, extra = arg.partition("--")
        job = self._job(arg)
        if job is None:
            return
        site = self._site_of(job)
        if job.state != "up":
            self.say("job %s is %s, not up yet" % (job.id, job.state))
            return
        try:
            host, port = J.connect(site, job)
        except L.LaunchError as e:
            self.say(str(e))
            return
        extra_words = shlex.split(extra)
        # no key here, where `ps` shows it to everyone on this computer: the viewer reads it from the job's record
        cmdline = [sys.executable, "-m", "appspector.viewer", host, str(port), "--job", job.id] + shlex.split(job.viewer_args) + extra_words
        self.say("viewer on %s:%d%s (close its window to come back; the job keeps running)"
                 % (host, port, ", authenticated" if job.key else ""))
        self.viewers.append(subprocess.Popen(cmdline))

    def do_steer(self, arg):
        """steer [list]                 what the current job exposes (a charm4py program using charm4py.steer)
steer NAME [ARGS...] [K=V...]  call one; each value is JSON if it parses (0.5, true, [1,2], "text"), else a string
steer eval SOURCE              run Python on the job's PE 0 (only if the program allows it and the job runs with auth)
The call runs in the job; the shell waits for its reply (up to the timeout, 60 s). Uses the job's key and
its port forward (the viewer's, if one is open). Functions the program names list or eval cannot be called:
those names are the built-in requests."""
        self.steer_failed = True
        job = self.current
        if job is None:
            self.say("steer: no current job ('run', or 'attach ID')")
            return
        if job.state != "up":
            self.say("steer: job %s is %s, not up" % (job.id, job.state))
            return
        import ccsio
        from ccsio import steer
        try:
            steer.parse_command(arg)
        except ValueError as e:
            self.say("steer: %s" % e)
            return
        site = self._site_of(job)
        server, forward = self._steer_servers.get(job.id, (None, ""))
        if server is not None and forward and forward not in L.forwards(site.ssh):
            # the forward it went through is gone: reconnect
            self._steer_servers.pop(job.id, None)
            server = None
        try:
            if server is None:
                host, port = J.connect(site, job)
                server = ccsio.Server(host, port, key=job.key or None, proxy=site.proxy or None)
                self._steer_servers[job.id] = (server, job.forward if site.scheduler != "local" else "")
            self.say(steer.run_command(server, arg))
            self.steer_failed = False
        except steer.SteerError as e:
            self.say("steer: %s" % e.error)
            if e.traceback:
                self.say(e.traceback.rstrip())
        except (ccsio.CcsError, L.LaunchError, OSError) as e:
            self._steer_servers.pop(job.id, None)      # reconnect next time
            self.say("steer: %s" % e)

    def do_stop(self, arg):
        """stop [ID]: cancel the job and its forward. (Site with transport = socks: cancel it in the login window
with scancel; stop then closes the job's record here.)"""
        job = self._job(arg)
        if job:
            site = self._site_of(job)
            try:
                J.stop(site, job)
            except L.LaunchError as e:
                self.say(str(e))
                return
            self._steer_servers.pop(job.id, None)
            self.say(("its server no longer answers, record closed: " if site.by_hand else "stopped ") + job.label())

    def do_quit(self, arg):
        """quit: leave the shell; running jobs keep running (stop them with 'stop')."""
        return True

    do_exit = do_EOF = do_quit

    def emptyline(self):
        pass


def one_shot(argv):
    """Non-interactive forms: run, view, status, stop, jobs, sites."""
    ap = argparse.ArgumentParser(prog=command_name("appspector", "appspector"), description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("action", choices=["run", "view", "status", "stop", "jobs", "sites", "script"])
    ap.add_argument("job", nargs="?", help="job id for view/status/stop; 'all' for jobs")
    ap.add_argument("--site", default="local")
    ap.add_argument("--program")
    ap.add_argument("--args", default="")
    ap.add_argument("--pes", type=int, default=0)
    ap.add_argument("--nodes", type=int, default=0)
    ap.add_argument("--ppn", type=int, default=0)
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--walltime", default="")
    ap.add_argument("--wait", type=int, default=21600, help="seconds to wait for the server (run)")
    ap.add_argument("--no-view", action="store_true", help="run: do not open the viewer once the job is up")
    ap.add_argument("--no-auth", action="store_true", help="run: start the job without ++server-auth")
    a = ap.parse_args(argv)
    sh = Shell(a.site)
    if a.action == "sites":
        sh.do_sites("")
        return 0
    if a.action == "jobs":
        sh.do_jobs(a.job or "")
        return 0
    if a.action in ("view", "status", "stop"):
        if not a.job:
            ap.error("%s needs a job id" % a.action)
        getattr(sh, "do_" + a.action)(a.job)
        for p in sh.viewers:
            p.wait()
        return 0
    if not a.program:
        ap.error("run/script need --program")
    sh.spec = J.JobSpec(program=a.program, args=a.args, pes=a.pes, nodes=a.nodes, procs_per_node=a.ppn,
                        port=a.port, walltime=a.walltime, auth=False if a.no_auth else None)
    if a.action == "script":
        sh.do_script("")
        return 0
    try:
        job = J.start(sh.site, sh.spec)
        J.wait_until_up(sh.site, job, wait_secs=a.wait)
        print("job %s is up on %s port %d" % (job.id, job.node, job.port))
        if not a.no_view:
            sh.current = job
            sh.do_view("")
            for p in sh.viewers:
                p.wait()
    except (L.LaunchError, KeyError, ValueError) as e:
        print("appspector: %s" % e, file=sys.stderr)
        return 1
    return 0


def steer_one_shot(words):
    """python3 -m appspector steer ID [COMMAND...]: one steer command on a recorded job."""
    if not words:
        print("usage: %s steer JOB_ID [list | NAME ARGS... | eval SOURCE]" % command_name("appspector", "appspector"), file=sys.stderr)
        return 2
    job = J.find_job(words[0])
    if job is None:
        print("appspector: no recorded job %s" % words[0], file=sys.stderr)
        return 1
    sh = Shell(job.site)
    sh.current = job
    out = []
    sh.say = out.append
    sh.do_steer(" ".join(shlex.quote(w) for w in words[1:]) if words[1:2] != ["eval"]
                else "eval " + " ".join(words[2:]))
    print("\n".join(out))
    return 1 if sh.steer_failed else 0


def attach_one_shot(words):
    """appspector attach SITE JOB NODE PORT [PROGRAM]: the key is asked for, because
    the terminal's shell would keep a command line in its history file."""
    usage = "usage: %s attach SITE JOB NODE PORT [PROGRAM]   (it then asks for the key)" % command_name("appspector", "appspector")
    if any(w.isdigit() or LONG_DIGITS.search(w) for w in words[4:]):
        print("appspector: leave the key off the command line, where the terminal's history keeps it; "
              "it is asked for next time you run this without it", file=sys.stderr)
        return 2
    if not 4 <= len(words) <= 5:
        print(usage, file=sys.stderr)
        return 2
    if sys.stdin.isatty():
        import getpass
        key = getpass.getpass("key of the job (not shown; just Enter if it has none): ").strip()
    else:
        key = sys.stdin.readline().strip()
    return 0 if Shell().attach_by_hand(words[:4] + ([key] if key else []) + words[4:]) else 1


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["steer"]:
        return steer_one_shot(argv[1:])
    if argv[:1] == ["attach"]:
        return attach_one_shot(argv[1:])
    if argv[:1] == ["login"]:
        if len(argv) != 2:
            print("usage: %s login SITE" % command_name("appspector", "appspector"), file=sys.stderr)
            return 2
        Shell().do_login(argv[1])
        return 0
    if argv:
        return one_shot(argv)
    Shell().cmdloop()
    return 0
