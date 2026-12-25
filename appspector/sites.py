"""Site descriptions: where and how appSpector runs programs.

A site is an INI file. The built-in ``local`` site (appspector/sites/local.ini)
runs programs on this machine; cluster sites live in ~/.appspector/sites/
and are usually written by that cluster's setup script (delta/setup-delta.sh
writes one) and fetched with ``site fetch``.

    [site]
    scheduler = slurm | local
    ssh = delta                         ; ssh alias with an open control master (slurm)
    transport = ssh-forward             ; or socks: through one `ssh -D` login the user opens
    socks_port = 18080                  ; its port on this computer (socks)
    work = /work/hdd/ALLOC/USER/appspector   ; remote work dir: env.sh, jobs/, outputs
    appspector = /work/hdd/ALLOC/USER/appSpector  ; the repository checkout there
    env = {work}/env.sh                 ; sourced by every batch script
    account = ALLOC-delta-cpu
    partition = cpu-interactive
    qos = debug                         ; optional
    cores_per_node = 128
    default_nodes = 1
    default_procs_per_node = 2
    default_pes = 4
    walltime = 00:10:00
    mem = 16g
    launcher = stdbuf -o0 -e0 srun --mpi=pmix -n {procs} -c {cores_per_proc}
    port = 1234
    auth = yes                          ; a fresh ++server-auth key per job (default yes)

    [programs]
    name = directory | command line [| viewer options [| job options]]   ; {args} {pes} {port} are filled in

Job options: ``procs=pes`` starts one process per PE (the processes per
node default to the PEs per node instead of the site's
default_procs_per_node; an explicit ppn still wins). charm4py programs
need it: a charm4py process runs one PE (one Python interpreter), and
several PEs in one process crash at startup.

Values may use {work}, {appspector}, {home} and, in commands, {args},
{pes}, {port}, {procs}, {cores_per_proc}.
"""

import configparser
import os
from dataclasses import dataclass, field
from typing import Dict, List

BUILTIN_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sites")
USER_DIR = os.path.expanduser("~/.appspector/sites")
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
IN_CHECKOUT = os.path.isfile(os.path.join(REPO_ROOT, "apps", "pfield", "pfield.C"))


def default_root():
    """What {appspector} stands for unless the site file sets it: the git
    checkout this code runs from, or ~/.appspector for a copy installed with
    pip, which has no apps/ and must not write logs next to itself."""
    return REPO_ROOT if IN_CHECKOUT else os.path.expanduser("~/.appspector")


# ssh-forward: a port forward per job, made by appSpector through the login node
# socks: one login with `ssh -D`, opened by the user, carries the connections to every job
TRANSPORTS = ("ssh-forward", "socks")


@dataclass
class Program:
    name: str
    directory: str
    command: str          # with {args} {pes} {port} ... placeholders
    viewer_args: str = "" # extra appspector.viewer options, e.g. --inject myHandler --no-image
    options: str = ""     # job options, e.g. procs=pes (one process per PE, for charm4py)

    def one_pe_per_process(self):
        return "procs=pes" in self.options.split()


@dataclass
class Site:
    name: str
    scheduler: str = "local"
    ssh: str = ""
    transport: str = "ssh-forward"      # how this computer reaches a job's port: see TRANSPORTS
    socks_port: int = 18080
    work: str = ""
    appspector: str = field(default_factory=default_root)
    env: str = "{work}/env.sh"
    account: str = ""
    partition: str = ""
    qos: str = ""         # Slurm quality of service, "" for the default
    cores_per_node: int = 8
    spare_cores_per_proc: int = 0
    default_nodes: int = 1
    default_procs_per_node: int = 1
    default_pes: int = 4
    walltime: str = "00:10:00"
    mem: str = "16g"
    launcher: str = "srun -n {procs} -c {cores_per_proc}"
    port: int = 1234
    auth: bool = True     # start jobs with ++server-auth and a per-job key
    programs: Dict[str, Program] = field(default_factory=dict)
    path: str = ""

    @property
    def by_hand(self):
        """No ssh may be started for this site: every login asks for a
        passcode. The user opens one (`appspector login`), which carries the
        connections, and submits and cancels jobs in that window."""
        return self.scheduler != "local" and self.transport == "socks"

    @property
    def proxy(self):
        """The SOCKS proxy to a job's port, for ccsio.Server; "" without one."""
        return "127.0.0.1:%d" % self.socks_port if self.by_hand else ""

    def vars(self):
        return {"work": self.work, "appspector": self.appspector, "home": os.path.expanduser("~")}

    def expand(self, text, **extra):
        v = dict(self.vars())
        v.update(extra)
        # two passes so {work} inside env etc. resolves
        for _ in range(2):
            text = text.format_map(_Safe(v))
        return text


class _Safe(dict):
    def __missing__(self, key):
        return "{" + key + "}"


def site_files():
    """{name: path} of every site file, user files winning over built-ins."""
    found = {}
    for d in (BUILTIN_DIR, USER_DIR):
        if os.path.isdir(d):
            for f in sorted(os.listdir(d)):
                if f.endswith(".ini"):
                    found[f[:-4]] = os.path.join(d, f)
    return found


def load_site(name_or_path):
    path = name_or_path if name_or_path.endswith(".ini") and os.path.exists(name_or_path) else site_files().get(name_or_path)
    if path is None:
        raise KeyError("no site '%s' (known: %s)" % (name_or_path, ", ".join(sorted(site_files())) or "none"))
    cp = configparser.ConfigParser(interpolation=None)
    cp.read(path)
    s = Site(name=os.path.basename(path)[:-4], path=path)
    sec = cp["site"] if cp.has_section("site") else {}
    for key in ("scheduler", "ssh", "work", "appspector", "env", "account", "partition", "qos", "walltime", "mem", "launcher",
                "transport"):
        if key in sec:
            setattr(s, key, sec[key])
    for key in ("cores_per_node", "spare_cores_per_proc", "default_nodes", "default_procs_per_node", "default_pes", "port",
                "socks_port"):
        if key in sec:
            setattr(s, key, int(sec[key]))
    if "auth" in sec:
        s.auth = sec["auth"].strip().lower() in ("1", "yes", "true", "on")
    if s.transport not in TRANSPORTS:
        raise ValueError("%s: transport = %s is not known (%s)" % (path, s.transport, " or ".join(TRANSPORTS)))
    if s.by_hand and not s.ssh:
        raise ValueError("%s: transport = socks needs ssh = HOST, the machine to log in to" % path)
    if not s.work:
        s.work = "{appspector}/runs" if s.scheduler == "local" else ""
    s.appspector = s.expand(s.appspector)
    s.work = s.expand(s.work)
    s.env = s.expand(s.env)
    if cp.has_section("programs"):
        for name, spec in cp["programs"].items():
            if "|" not in spec:
                raise ValueError("%s: program %s needs 'directory | command'" % (path, name))
            parts = [x.strip() for x in spec.split("|")]
            s.programs[name] = Program(name, s.expand(parts[0]), parts[1], parts[2] if len(parts) > 2 else "",
                                       parts[3] if len(parts) > 3 else "")
    return s


def save_site_text(name, text):
    """Write a site file into the user directory; returns its path."""
    os.makedirs(USER_DIR, exist_ok=True)
    path = os.path.join(USER_DIR, name + ".ini")
    with open(path, "w") as f:
        f.write(text)
    return path


def add_program(site, name, directory, command, viewer_args="", options=""):
    """Append a program to the site's file, copying a built-in site file into
    the user directory first so built-ins stay pristine. Returns the path."""
    path = site.path
    if path.startswith(BUILTIN_DIR):
        with open(path) as f:
            path = save_site_text(site.name, f.read())
    cp = configparser.ConfigParser(interpolation=None)
    cp.read(path)
    if not cp.has_section("programs"):
        cp.add_section("programs")
    cp["programs"][name] = "%s | %s" % (directory, command) + (" | " + viewer_args if viewer_args or options else "") \
        + (" | " + options if options else "")
    with open(path, "w") as f:
        cp.write(f)
    site.programs[name] = Program(name, site.expand(directory), command, viewer_args, options)
    site.path = path
    return path


DEFAULT_COMMAND = "./{exe} {args} +pe {pes} ++server ++server-port {port}"
