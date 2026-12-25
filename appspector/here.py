"""Start a job from the cluster itself and print the line that attaches the
laptop to it, for clusters where the laptop cannot run ssh commands
(transport = socks). cluster/setup.sh writes the command appspector-run for it:

    appspector-run pfield -k 16                  # submit, wait, print the attach line
    appspector-run --pes 16 --qos debug pfield   # options before the program
    appspector-run --show JOB                    # wait for a job started before, print its line again
    appspector-run --list                        # the programs

Everything after the program's name goes to the program. The job runs on
when this command is interrupted; `scancel JOB` ends it.
"""

import argparse
import re
import shlex
import sys
import warnings

from . import jobs as J
from . import launch as L
from . import sites as S


def attach_line(name, job):
    return " ".join(["attach", name, job.id, job.node, str(job.port)] + ([job.key] if job.key else []) + [job.program])


def changes():
    """A log for wait_until_up that prints the job's state when it changes, not at every look."""
    last = [None]

    def log(text):
        state = re.sub(r"^\s*\d+s\s+", "", text)
        if state != last[0]:
            print("  " + state, flush=True)
        last[0] = state
    return log


def main(argv=None):
    ap = argparse.ArgumentParser(prog="appspector-run", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--pes", type=int, default=0)
    ap.add_argument("--nodes", type=int, default=0)
    ap.add_argument("--ppn", type=int, default=0, help="processes per node")
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--walltime", default="", metavar="HH:MM:SS")
    ap.add_argument("--qos", help="Slurm quality of service, e.g. debug")
    ap.add_argument("--no-auth", action="store_true", help="start the job without a key: anyone on the cluster can then reach it")
    ap.add_argument("--wait", type=int, default=21600, metavar="SECONDS", help="how long to wait for the job (6 hours)")
    ap.add_argument("--show", metavar="JOB")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("program", nargs=argparse.REMAINDER, metavar="PROGRAM [ARGS]")
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) < 2:
        ap.error("use the command appspector-run that cluster/setup.sh wrote")
    site_file, name = argv[:2]                                  # filled in by that command
    a = ap.parse_args(argv[2:])
    job = None
    try:
        site = S.load_site(site_file)
        site.name = name
        site.ssh, site.transport = L.HERE, "ssh-forward"            # commands run right here (launch.ssh)
        if a.qos is not None:
            site.qos = a.qos
        if a.list:
            for p in site.programs.values():
                print("%-10s %s" % (p.name, p.command))
            return 0
        if a.show:
            job = J.find_job(a.show)
            if job is None:
                raise L.LaunchError("no job %s was started here" % a.show)
        elif a.program:
            spec = J.JobSpec(program=a.program[0], args=" ".join(shlex.quote(x) for x in a.program[1:]), pes=a.pes, nodes=a.nodes,
                             procs_per_node=a.ppn, port=a.port, walltime=a.walltime, auth=False if a.no_auth else None)
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")                 # an uneven split: the program's business
                job = J.start(site, spec)
        else:
            ap.error("name a program (--list shows them)")
        if job.state != "up" or J.status(site, job) in J.TERMINAL:
            if job.state in J.TERMINAL:
                raise L.LaunchError("job %s has ended (%s)" % (job.id, job.state))
            J.wait_until_up(site, job, wait_secs=a.wait, log=changes())
    except KeyboardInterrupt:
        if job is not None:
            print("\njob %s goes on. Its attach line: appspector-run --show %s\nto end it: scancel %s" % (job.id, job.id, job.id))
        return 130
    except (L.LaunchError, KeyError, ValueError) as e:
        print("appspector-run: %s" % (e.args[0] if e.args else e), file=sys.stderr)
        return 1
    print("\njob %s is up. On the laptop, in the appSpector shell (python3 -m appspector), paste this line, then type view:\n\n  %s\n"
          % (job.id, attach_line(name, job)))
    if job.key:
        print("The long number is the job's key: do not share the line.")
    print("To end the job: scancel %s" % job.id)
    return 0


if __name__ == "__main__":
    sys.exit(main())
