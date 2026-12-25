"""Launch a Charm++ job on a Slurm cluster from the laptop and watch it.

    python -m appspector.launch run   --site delta --sbatch /remote/wave2d.sbatch [--port 1234]
                                      [--viewer | --check] [--key KEY] [--wait 900]
    python -m appspector.launch attach --site delta --job JOBID --out /remote/wave2d-JOBID.out
    python -m appspector.launch watch --site delta --out /remote/file.out
    python -m appspector.launch stop  --site delta [--job JOBID]

The site is an ssh alias with an open control master (the human has done
the Duo login once; see charm-notes machines/delta.md). Everything else
is non-interactive: sbatch over ssh, poll the job output for the
"ccs: Server IP = ..., Server port = N" line, register a port forward in
the ssh master (ssh -O forward, removed again with ssh -O cancel), then
start the viewer (default) or just run a CCS self-check (--check). On
exit the forward is cancelled and the job is cancelled unless --keep.

This is the Python version of ~/software/recharm/lv-delta.sh.
"""

import argparse
import contextlib
import os
import re
import subprocess
import sys
import time
from typing import NamedTuple, Optional

try:
    import fcntl
except ImportError:         # Windows: no lock
    fcntl = None

from ccsio import Server, CcsError, parse_server_line

FWD_FILE = os.path.expanduser("~/.appspector-forward")
MAX_CONSECUTIVE_FAILURES = 40      # 20 minutes of a dead controller before giving up


class LaunchError(Exception):
    pass


class _Here(str):
    """The type of HERE; no text read from a site file has it."""


HERE = _Here("this machine")        # in place of an ssh alias: appspector.here runs on the cluster itself


def ssh(site, cmd, check=True, timeout=120, stdin=None):
    """Run a shell command on the cluster and return its output."""
    if not site:
        raise LaunchError("no machine to run commands on: the site file has no 'ssh = HOST' line")
    argv = ["bash", "-c", cmd] if site is HERE else ["ssh", "-o", "BatchMode=yes", site, cmd]
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, input=stdin)
    except subprocess.TimeoutExpired:
        raise LaunchError("no answer within %d s to '%s' on %s" % (timeout, cmd, site))
    if check and r.returncode != 0:
        raise LaunchError("%s'%s' failed (%d): %s" % ("" if site is HERE else "ssh %s " % site, cmd, r.returncode,
                                                         r.stderr.strip()[-300:]))
    return r.stdout


def master_open(site):
    """True when an ssh control master to the alias is up (Duo sites)."""
    r = subprocess.run(["ssh", "-O", "check", site], capture_output=True, text=True)
    return r.returncode == 0


def reachable(site):
    """True when non-interactive ssh to the alias works: through an open
    control master (Delta, Duo) or directly with key authentication (Anvil)."""
    if site is HERE:
        return True
    if not site:
        return False
    if master_open(site):
        return True
    r = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", site, "true"],
                       capture_output=True, text=True)
    return r.returncode == 0


# FWD_FILE holds one line per registered forward: "LOCAL:NODE:REMOTE
# site=ALIAS job=ID", plus "pid=N" when a background ssh carries it instead
# of the control master. (Versions before 2026-12-24 kept a single forward,
# a line without site=; it matches any alias.)

class Forward(NamedTuple):
    spec: str                   # "local:node:remote"
    site: str = ""              # ssh alias
    job: str = ""               # the job it was made for
    pid: Optional[int] = None   # its ssh process; 0: could not be found; None: in the master


@contextlib.contextmanager
def _registry():
    """The registered forwards, a list of Forward to change; written back at
    the end. Held locked against other appSpector processes, also while ssh
    adds or removes a forward, so file and ssh agree."""
    with open(FWD_FILE + ".lock", "w") as lock:
        if fcntl is not None:
            fcntl.flock(lock, fcntl.LOCK_EX)
        entries = _read_forwards()
        before = list(entries)
        yield entries
        if entries != before:
            tmp = FWD_FILE + ".new"
            with open(tmp, "w") as f:
                for e in entries:
                    f.write(" ".join([e.spec] + ["%s=%s" % (k, v) for k, v in
                                                 (("site", e.site), ("job", e.job), ("pid", e.pid))
                                                 if v not in ("", None)]) + "\n")
            os.replace(tmp, FWD_FILE)


def _read_forwards():
    entries = []
    try:
        with open(FWD_FILE) as f:
            for line in f:
                spec, *rest = line.split() or [""]
                if spec.count(":") == 2:
                    opt = dict(w.split("=", 1) for w in rest if "=" in w)
                    entries.append(Forward(spec, opt.get("site", ""), opt.get("job", ""),
                                           int(opt["pid"]) if "pid" in opt else None))
    except OSError:
        pass
    return entries


def forwards(site, job=None):
    """The forwards registered through this ssh alias, ["local:node:remote"];
    with job, only those made for that job."""
    return [e.spec for e in _read_forwards() if e.site in ("", site) and job in (None, e.job)]


def forward_find(site, node, remote_port):
    """The registered forward to this port of this node, "" if none."""
    target = "%s:%d" % (node, remote_port)
    return next((s for s in forwards(site) if s.partition(":")[2] == target), "")


def forward_add(site, local_port, node, remote_port, job=""):
    """Register a port forward beside those already there: inside the
    control master when there is one (removed again with -O cancel),
    otherwise as a background ssh process (killed on cancel)."""
    spec = "%d:%s:%d" % (local_port, node, remote_port)
    pid = None
    in_master = master_open(site)
    with _registry() as entries:
        if in_master:
            cmd = ["ssh", "-O", "forward", "-L", spec, site]
        else:
            cmd = ["ssh", "-f", "-N", "-o", "BatchMode=yes", "-o", "ExitOnForwardFailure=yes", "-L", spec, site]
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode != 0:
            raise LaunchError("port forward %s failed: %s" % (spec, r.stderr.strip()))
        if not in_master:
            pid = _find_forward_pid(spec)
        # whatever was registered on this local port is gone, or ssh could not have taken it
        entries[:] = [e for e in entries if e.spec.split(":")[0] != str(local_port)] + [Forward(spec, site, job, pid)]
    return spec


def _find_forward_pid(spec):
    r = subprocess.run(["pgrep", "-f", "ssh -f -N .*-L %s " % spec], capture_output=True, text=True)
    pids = [int(x) for x in r.stdout.split() if x.isdigit()]
    return pids[0] if pids else 0


def _is_forward(pid, spec):
    """Whether pid is still the ssh of this forward: it may have died and its
    number gone to another program."""
    r = subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True)
    return "ssh -f -N" in r.stdout and "-L %s " % spec in r.stdout


def forward_cancel(site, spec):
    """Remove one registered forward; the others stay."""
    with _registry() as entries:
        mine = [e for e in entries if e.spec == spec and e.site in ("", site)]
        entries[:] = [e for e in entries if e not in mine]
        for e in mine:
            if e.pid is None:
                subprocess.run(["ssh", "-O", "cancel", "-L", spec, site], capture_output=True, text=True)
            elif e.pid == 0:
                subprocess.run(["pkill", "-f", "ssh -f -N .*-L %s " % spec], capture_output=True)
            elif _is_forward(e.pid, spec):
                try:
                    os.kill(e.pid, 15)
                except OSError:
                    pass


def first_node(nodes):
    """The first name in Slurm's node list, where PE 0 runs:
    "cn[003-004,009]" -> "cn003"."""
    first = re.match(r"(?:[^\[,]|\[[^\]]*\])*", nodes).group()      # up to a comma outside brackets
    return re.sub(r"\[(\w+)[^\]]*\]", r"\1", first)


def submit(site, sbatch):
    try:
        out = ssh(site, "sbatch --parsable %s" % sbatch).strip()
    except LaunchError as e:
        if "no answer within" in str(e):
            raise LaunchError("%s; the job may have been submitted all the same: check with squeue" % e)
        raise
    job = out.split(";")[0]
    if not job.isdigit():
        raise LaunchError("sbatch returned %r" % out)
    return job


def wait_for_server(site, job, out_path, wait_secs, log=print, output=None):
    """Poll until the job output has the CCS line; returns (ip, port, node).
    output, if given, is called with what the job printed since the last poll."""
    seen = 0
    t0 = time.time()
    failures = 0
    while time.time() - t0 < wait_secs:
        try:
            text = ssh(site, "cat %s 2>/dev/null; echo '@@STATE'; squeue -j %s -h -o '%%T %%N'" % (out_path, job))
            failures = 0
        except LaunchError as e:
            # ssh or Slurm failed (master gone, login node down, controller
            # timing out): keep trying for a while instead of mistaking the
            # empty answer for a finished job
            failures += 1
            log("  %4ds  unreachable (%d): %s" % (time.time() - t0, failures, str(e).splitlines()[-1][-120:]))
            if failures >= MAX_CONSECUTIVE_FAILURES:
                raise LaunchError("cannot reach %s while waiting for job %s (ssh master open? Slurm up?): %s"
                                  % (site, job, e))
            time.sleep(30)
            continue
        body, _, state = text.partition("@@STATE")
        state = state.strip()
        if output and len(body) > seen:
            output(body[seen:])
            seen = len(body)
        try:
            ip, port = parse_server_line(body)
            node = first_node(state.split()[1]) if len(state.split()) > 1 else ip
            return ip, port, node
        except ValueError:
            pass
        if not state or state.split()[0] in ("COMPLETED", "FAILED", "CANCELLED", "TIMEOUT"):
            # show the lines that matter, not the PMIx shared-memory noise every rank prints
            lines = [ln for ln in body.splitlines() if ln.strip() and "PMIX ERROR" not in ln]
            raise LaunchError("job %s ended before the server came up (%s). Its output:\n  %s"
                              % (job, state.split()[0] if state else "no longer queued",
                                 "\n  ".join(lines[-12:]) or "(empty)"))
        log("  %4ds  %s" % (time.time() - t0, state))
        time.sleep(10)
    raise LaunchError("timed out after %d s waiting for the server line" % wait_secs)


def _serves(spec, key):
    try:
        Server("127.0.0.1", int(spec.split(":")[0]), key=key, timeout=10)
        return True
    except (CcsError, OSError):
        return False


def _in_use(spec):
    """Whether the shell or the launcher window recorded this forward for a live job of theirs."""
    from . import jobs
    return any(j.forward == spec and j.state not in jobs.TERMINAL for j in jobs.load_jobs())


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m appspector.launch", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("action", choices=["run", "attach", "watch", "stop"])
    ap.add_argument("--site", default="delta", help="ssh alias with an open control master")
    ap.add_argument("--sbatch", help="remote path of the batch script (run)")
    ap.add_argument("--out", help="remote path of the job output; default: the sbatch's -o with %%j filled in")
    ap.add_argument("--job", help="job id (attach, stop)")
    ap.add_argument("--port", type=int, default=1234, help="the job's ++server-port; same port locally")
    ap.add_argument("--local-port", type=int, help="local port if different")
    ap.add_argument("--key", help="++server-auth key string")
    ap.add_argument("--wait", type=int, default=900, help="seconds to wait for the server line")
    ap.add_argument("--check", action="store_true", help="no viewer: connect, print the PE layout, exit")
    ap.add_argument("--keep", action="store_true", help="leave the job running on exit")
    ap.add_argument("--viewer-args", default="", help="extra arguments for appspector.viewer")
    a = ap.parse_args(argv)
    local_port = a.local_port or a.port

    if not reachable(a.site):
        print("cannot ssh to '%s' non-interactively: open a control master with `ssh %s` (Duo sites) "
              "or set up key authentication, then retry" % (a.site, a.site), file=sys.stderr)
        return 2

    if a.action == "watch":
        if not a.out:
            a.out = ssh(a.site, "ls -t %s/*.out | head -1" % os.path.dirname(a.sbatch or "~")).strip()
        os.execvp("ssh", ["ssh", a.site, "tail -n +1 -f %s" % a.out])

    if a.action == "stop":
        for spec in forwards(a.site, a.job):        # without --job, all of this site's
            forward_cancel(a.site, spec)
        if a.job:
            ssh(a.site, "scancel %s" % a.job, check=False)
        print(ssh(a.site, "squeue -u $USER -h", check=False) or "no jobs queued")
        return 0

    job = a.job
    out_path = a.out
    if a.action == "run":
        if not a.sbatch:
            ap.error("run needs --sbatch")
        if not out_path:
            script = ssh(a.site, "cat %s" % a.sbatch)
            m = re.search(r"#SBATCH\s+(?:-o|--output)[=\s]+(\S+)", script)
            if not m:
                ap.error("cannot find #SBATCH -o in the script; pass --out")
            out_path = m.group(1)
        job = submit(a.site, a.sbatch)
        out_path = out_path.replace("%j", job)
        print("submitted job %s; output %s" % (job, out_path))
    elif not (job and out_path):
        ap.error("attach needs --job and --out")

    made = ""               # the forward this run registered, if any
    try:
        ip, port, node = wait_for_server(a.site, job, out_path, a.wait)
        print("server up on %s (%s), port %d" % (node, ip, port))
        spec = forward_find(a.site, node, port)
        if spec and a.local_port in (None, int(spec.split(":")[0])) and _serves(spec, a.key):
            local_port = int(spec.split(":")[0])
            print("using the forward %s already registered" % spec)
        else:
            if spec and a.local_port in (None, int(spec.split(":")[0])):
                forward_cancel(a.site, spec)        # dead
            made = forward_add(a.site, local_port, node, port, job)
            print("forward %s registered" % made)
        if a.check:
            s = Server("127.0.0.1", local_port, key=a.key, timeout=30)
            print("CCS self-check: %d node(s), %d PE(s): %s" % (s.num_nodes, s.num_pes, s.node_sizes))
            return 0
        from appspector import viewer
        args = ["127.0.0.1", str(local_port)] + (["-k", a.key] if a.key else []) + a.viewer_args.split()
        viewer.main(args)
        return 0
    except (LaunchError, CcsError) as e:
        print("appspector: %s" % e, file=sys.stderr)
        return 1
    finally:
        if made and not (a.keep and _in_use(made)):
            forward_cancel(a.site, made)
        if job and not a.keep:
            ssh(a.site, "scancel %s" % job, check=False)
            print("job %s cancelled" % job)
        elif job:
            print("job %s left running; stop it with: python -m appspector.launch stop --site %s --job %s"
                  % (job, a.site, job))


if __name__ == "__main__":
    sys.exit(main())
