"""Tkinter pre-launch parameter & job-control window for appSpector.

    python3 -m appspector.gui [--site SITE] [--program PROGRAM]
    python3 -m appspector --gui [--site SITE] [--program PROGRAM]

Lets a user pick a site (local or a cluster such as Delta), choose a program,
adjust program parameters from its declarative ``params.json`` (with presets
and an optional live 2D geometry preview), submit the job, wait for CCS to
come up, open the live viewer window, and stop the job cleanly on exit.
"""

import argparse
import ctypes
import ctypes.util
import os
import queue
import re
import shlex
import subprocess
import sys
import threading
try:
    import tkinter as tk
    from tkinter import ttk
except ImportError as e:
    if __name__ == "__main__":
        from appspector import no_tkinter
        sys.exit(no_tkinter(e))
    raise

from . import command_name
from . import jobs as J
from . import launch as L
from . import params as P
from . import sites as S
from .gui_windows import FetchSiteWindow, JobsWindow
from .previews import PREVIEWS

_WALLTIME_RE = re.compile(r"^(?:\d+-)?\d+(?::\d{1,2}){0,2}$")


def _activate_macos_app():
    """Bring a CLI-launched macOS Tk window to the foreground so Entry boxes
    accept keyboard input immediately (without clicking the Dock icon)."""
    if sys.platform != "darwin":
        return
    try:
        ctypes.cdll.LoadLibrary(ctypes.util.find_library("AppKit"))
        objc = ctypes.cdll.LoadLibrary(ctypes.util.find_library("objc"))
        objc.objc_getClass.restype = ctypes.c_void_p
        objc.sel_registerName.restype = ctypes.c_void_p
        msg0 = objc.objc_msgSend
        msg0.restype = ctypes.c_void_p
        msg0.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        app = msg0(objc.objc_getClass(b"NSApplication"),
                   objc.sel_registerName(b"sharedApplication"))
        if app:
            msg1 = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_bool)(
                ctypes.cast(objc.objc_msgSend, ctypes.c_void_p).value
            )
            msg1(app, objc.sel_registerName(b"activateIgnoringOtherApps:"), True)
    except Exception:
        pass


class AppSpectorGUI:
    def __init__(self, root, initial_site="local", initial_program=""):
        self.root = root
        self.root.title("appSpector Launcher")
        self.root.minsize(980, 625)

        self.site_map = S.site_files()
        site_names = sorted(self.site_map.keys())
        if not site_names:
            raise RuntimeError("no appSpector site files found")
        if initial_site not in self.site_map:
            initial_site = "local" if "local" in self.site_map else site_names[0]

        self.site = S.load_site(initial_site)
        self.manifest = None
        self.param_vars = {}        # name -> tk.Variable
        self.param_labels = {}      # name -> value readout ttk.Label
        self.preview = self.preview_canvas = None
        self.active_job = None
        self.active_site = None
        self.viewer_proc = None
        self.busy = False
        self._closing = False
        self._close_worker_started = False
        self._launch_gen = 0
        self._launch_cancel = threading.Event()
        self._stop_lock = threading.Lock()
        self._stopped_ids = set()
        self.ui_q = queue.Queue()

        # -- Top row: Site, Program, Preset -----------------------------------
        top = ttk.Frame(root, padding=(10, 8, 10, 4))
        top.pack(fill=tk.X)

        ttk.Label(top, text="Site:").pack(side=tk.LEFT)
        self.site_var = tk.StringVar(value=self.site.name)
        self.site_box = ttk.Combobox(top, textvariable=self.site_var, values=site_names,
                                     state="readonly", width=14)
        self.site_box.pack(side=tk.LEFT, padx=(4, 2))
        ttk.Button(top, text="Add ...", width=6, command=lambda: FetchSiteWindow(self)).pack(side=tk.LEFT, padx=(0, 12))
        self.site_box.bind("<<ComboboxSelected>>", lambda _e: self._on_site_change())

        ttk.Label(top, text="Program:").pack(side=tk.LEFT)
        self.prog_var = tk.StringVar(value=initial_program)
        self.prog_box = ttk.Combobox(top, textvariable=self.prog_var, state="readonly", width=14)
        self.prog_box.pack(side=tk.LEFT, padx=(4, 12))
        self.prog_box.bind("<<ComboboxSelected>>", lambda _e: self._on_program_change())

        ttk.Label(top, text="Preset:").pack(side=tk.LEFT)
        self.preset_var = tk.StringVar(value="")
        self.preset_box = ttk.Combobox(top, textvariable=self.preset_var, state="readonly", width=24)
        self.preset_box.pack(side=tk.LEFT, padx=(4, 0))
        self.preset_box.bind("<<ComboboxSelected>>", lambda _e: self._on_preset_change())

        # -- Resources row ----------------------------------------------------
        res = ttk.LabelFrame(root, text="Job Resources", padding=(8, 4))
        res.pack(fill=tk.X, padx=10, pady=4)

        self.nodes_var = tk.StringVar(value="1")
        self.ppn_var = tk.StringVar(value="1")
        self.pes_var = tk.StringVar(value="4")
        self.wall_var = tk.StringVar(value="00:30:00")
        self.port_var = tk.StringVar(value="1234")
        self.jpeg_var = tk.BooleanVar(value=True)
        self.auth_var = tk.BooleanVar(value=True)
        self.stop_on_close_var = tk.BooleanVar(value=True)

        for lbl, var, w in (("Nodes:", self.nodes_var, 4),
                            ("Procs/node:", self.ppn_var, 4),
                            ("Total PEs:", self.pes_var, 5),
                            ("Walltime:", self.wall_var, 9),
                            ("Port:", self.port_var, 6)):
            ttk.Label(res, text=lbl).pack(side=tk.LEFT, padx=(4, 2))
            ent = self._make_entry(res, textvariable=var, width=w)
            ent.pack(side=tk.LEFT, padx=(0, 8))
            if var is self.ppn_var:
                self.ppn_entry = ent

        ttk.Checkbutton(res, text="JPEG", variable=self.jpeg_var).pack(side=tk.LEFT, padx=4)
        ttk.Checkbutton(res, text="Auth", variable=self.auth_var).pack(side=tk.LEFT, padx=4)
        ttk.Checkbutton(res, text="Stop job on close", variable=self.stop_on_close_var).pack(side=tk.RIGHT, padx=4)

        # -- Middle: Parameters (left) + optional Preview (right) -------------
        mid = ttk.Frame(root, padding=(10, 4))
        mid.pack(fill=tk.BOTH, expand=True)

        self.params_frame = ttk.LabelFrame(mid, text="Parameters", padding=8)
        self.params_frame.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        self.preview_frame = ttk.LabelFrame(mid, text="Preview", padding=8)
        self.preview_frame.pack(side=tk.RIGHT, fill=tk.BOTH, padx=(10, 0))

        # -- CLI preview + Extra args -----------------------------------------
        cmd_box = ttk.Frame(root, padding=(10, 2))
        cmd_box.pack(fill=tk.X)
        ttk.Label(cmd_box, text="Extra args:").pack(side=tk.LEFT)
        self.extra_args_var = tk.StringVar(value="")
        self.extra_args_var.trace_add("write", lambda *_: self._refresh_args_preview())
        self._make_entry(cmd_box, textvariable=self.extra_args_var, width=28).pack(side=tk.LEFT, padx=(4, 10))
        ttk.Label(cmd_box, text="Effective args:").pack(side=tk.LEFT)
        self.args_preview_var = tk.StringVar(value="")
        ttk.Entry(cmd_box, textvariable=self.args_preview_var, state="readonly").pack(
            side=tk.LEFT, fill=tk.X, expand=True, padx=(4, 0))

        self.validation_var = tk.StringVar(value="")
        ttk.Label(root, textvariable=self.validation_var, foreground="#b00020",
                  padding=(10, 0)).pack(fill=tk.X)

        # -- Action buttons ---------------------------------------------------
        btns = ttk.Frame(root, padding=(10, 6))
        btns.pack(fill=tk.X)
        self.launch_btn = ttk.Button(btns, text="Launch & View", command=self._on_launch)
        self.launch_btn.pack(side=tk.LEFT, padx=(0, 8))
        self.view_btn = ttk.Button(btns, text="Open Viewer", command=self._open_viewer_for_active, state="disabled")
        self.view_btn.pack(side=tk.LEFT, padx=(0, 8))
        self.stop_btn = ttk.Button(btns, text="Stop Job", command=self._on_stop, state="disabled")
        self.stop_btn.pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(btns, text="Jobs ...", command=lambda: JobsWindow(self)).pack(side=tk.LEFT, padx=(0, 8))
        self.status_var = tk.StringVar(value="Ready.")
        ttk.Label(btns, textvariable=self.status_var).pack(side=tk.LEFT, padx=10)
        ttk.Button(btns, text="Quit", command=self._on_close).pack(side=tk.RIGHT)

        # -- Log output -------------------------------------------------------
        log_frame = ttk.LabelFrame(root, text="Log", padding=4)
        log_frame.pack(fill=tk.X, padx=10, pady=(0, 8))
        self.log_text = tk.Text(log_frame, height=6, wrap="word", state="disabled", font=("Courier", 10))
        self.log_text.pack(fill=tk.X)

        self._on_site_change(preferred_program=initial_program)
        self.drain_id = root.after(100, self._drain_ui)
        root.protocol("WM_DELETE_WINDOW", self._on_close)

    # -- macOS Entry focus helper ---------------------------------------------
    def _make_entry(self, parent, **kwargs):
        ent = ttk.Entry(parent, **kwargs)
        ent.bind("<Button-1>", lambda _e, w=ent: self._focus_entry(w), add="+")
        return ent

    def _focus_entry(self, widget):
        _activate_macos_app()
        try:
            widget.focus_force()
        except tk.TclError:
            pass

    # -- Logging & thread-safe UI pump ----------------------------------------
    def _log(self, text):
        self.ui_q.put(("log", text))

    def _log_output(self, text):
        """What the job has printed since the last look, while waiting for it."""
        lines = [ln for ln in text.splitlines() if ln.strip() and "PMIX ERROR" not in ln]
        if len(lines) > 40:
            lines[:-40] = ["(%d earlier lines)" % (len(lines) - 40)]
        if lines:
            self._log("\n".join("  | " + ln for ln in lines))

    def _set_status(self, text, gen=None):
        self.ui_q.put(("status", (gen, text)))

    def _drain_ui(self):
        try:
            while True:
                kind, payload = self.ui_q.get_nowait()
                if kind == "log":
                    self.log_text.configure(state="normal")
                    self.log_text.insert(tk.END, payload.rstrip() + "\n")
                    self.log_text.see(tk.END)
                    self.log_text.configure(state="disabled")
                elif kind == "status":
                    gen, text = payload
                    if gen is None or gen == self._launch_gen:
                        self.status_var.set(text)
                elif kind == "job_started":
                    gen, site, job = payload
                    if gen != self._launch_gen:
                        continue
                    self.active_site = site
                    self.active_job = job
                    if self._closing:
                        if self.stop_on_close_var.get():
                            self._start_close_stop_worker(site, job)
                    else:
                        self.stop_btn.configure(state="normal")
                elif kind == "done_launch":
                    gen, site, job, host, port = payload
                    if gen != self._launch_gen:
                        continue
                    self.busy = False
                    self.active_site = site
                    self.active_job = job
                    if self._closing:
                        if self.stop_on_close_var.get():
                            self._start_close_stop_worker(site, job)
                            continue
                        self._finish_destroy()
                        return
                    self.launch_btn.configure(state="normal")
                    self.view_btn.configure(state="normal")
                    self.stop_btn.configure(state="normal")
                    self._launch_viewer_process(host, port, job)
                elif kind == "fail_launch":
                    gen, _reason = payload
                    if gen != self._launch_gen:
                        continue
                    self.busy = False
                    self.active_job = None
                    self.active_site = None
                    if self._closing:
                        self._finish_destroy()
                        return
                    self.launch_btn.configure(state="normal")
                    self.view_btn.configure(state="disabled")
                    self.stop_btn.configure(state="disabled")
                elif kind == "open_viewer":
                    gen, job, host, port = payload
                    if gen != self._launch_gen:
                        continue
                    if not self._closing:
                        if self.active_job is not None:
                            self.view_btn.configure(state="normal")
                        self._launch_viewer_process(host, port, job)
                elif kind == "fail_viewer":
                    gen, _reason = payload
                    if gen != self._launch_gen:
                        continue
                    if not self._closing and self.active_job is not None:
                        self.view_btn.configure(state="normal")
                elif kind == "done_stop":
                    gen = payload
                    if gen != self._launch_gen:
                        continue
                    self.active_job = None
                    self.active_site = None
                    self.busy = False
                    if self._closing:
                        self._finish_destroy()
                        return
                    self.launch_btn.configure(state="normal")
                    self.view_btn.configure(state="disabled")
                    self.stop_btn.configure(state="disabled")
                elif kind == "call":        # from the secondary windows
                    if not self._closing:
                        payload()
                elif kind == "finish_close":
                    self._finish_destroy()
                    return
        except queue.Empty:
            pass
        self.drain_id = self.root.after(100, self._drain_ui)

    # -- Site / program / preset changes --------------------------------------
    def select_site(self, name):
        """Show a site whose file has just been added or replaced."""
        self.site_map = S.site_files()
        self.site_box.configure(values=sorted(self.site_map))
        self.site_var.set(name)
        self._on_site_change()

    def _on_site_change(self, preferred_program=""):
        name = self.site_var.get()
        self.site = S.load_site(name)
        self.nodes_var.set(str(self.site.default_nodes))
        self.ppn_var.set(str(self.site.default_procs_per_node))
        self.pes_var.set(str(self.site.default_pes))
        self.wall_var.set(self.site.walltime)
        self.port_var.set(str(self.site.port))
        self.auth_var.set(bool(self.site.auth))
        self.jpeg_var.set(self.site.scheduler != "local")

        progs = sorted(self.site.programs.keys())
        self.prog_box.configure(values=progs)
        cur = preferred_program or self.prog_var.get()
        if cur in progs:
            self.prog_var.set(cur)
        elif "cfd2d" in progs:
            self.prog_var.set("cfd2d")
        elif progs:
            self.prog_var.set(progs[0])
        else:
            self.prog_var.set("")
        self._on_program_change()

    def _on_program_change(self):
        prog_name = self.prog_var.get()
        prog = self.site.programs.get(prog_name)
        pdir = prog.directory if prog else ""
        # charm4py programs (procs=pes) run one process per PE: the count follows the PEs
        follow = prog is not None and prog.one_pe_per_process()
        if follow != (self.ppn_var.get() == "auto"):
            self.ppn_var.set("auto" if follow else str(self.site.default_procs_per_node))
        self.ppn_entry.configure(state="disabled" if follow else "normal")
        self.manifest = P.find_manifest(prog_name, pdir)
        self._rebuild_params_ui()
        presets = list(self.manifest.get("presets", {}).keys()) if self.manifest else []
        self.preset_box.configure(values=presets)
        # Auto-pick a matching preset when switching between local and cluster sites
        picked = ""
        if presets:
            want = "delta" if self.site.scheduler != "local" else "local"
            for pr in presets:
                if want in pr.lower():
                    picked = pr
                    break
            picked = picked or presets[0]
        self.preset_var.set(picked)
        if picked:
            self._on_preset_change()
        else:
            self._refresh_args_preview()

    def _on_preset_change(self):
        if not self.manifest:
            return
        pname = self.preset_var.get()
        preset = self.manifest.get("presets", {}).get(pname)
        if not preset:
            return
        for k, v in preset.items():
            if k in self.param_vars:
                self.param_vars[k].set(v)
        self._refresh_args_preview()
        self._redraw_preview()

    def _rebuild_params_ui(self):
        for w in self.params_frame.winfo_children():
            w.destroy()
        for w in self.preview_frame.winfo_children():
            w.destroy()
        self.param_vars.clear()
        self.param_labels.clear()
        self.preview_canvas = None

        if not self.manifest or not self.manifest.get("params"):
            self.params_frame.configure(text="Parameters - %s" % (self.manifest or {}).get("title", self.prog_var.get()))
            ttk.Label(self.params_frame, text="This program takes no parameters." if self.manifest else
                      "No params.json for this program.\nUse 'Extra args' below.").pack(anchor="w", padx=4, pady=4)
            self.preview_frame.pack_forget()
            return

        title = self.manifest.get("title", self.prog_var.get())
        self.params_frame.configure(text="Parameters - %s" % title)

        # Two compact columns of parameter controls
        params = self.manifest["params"]
        split = (len(params) + 1) // 2
        cols = [ttk.Frame(self.params_frame), ttk.Frame(self.params_frame)]
        cols[0].pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(0, 8))
        cols[1].pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        for idx, p in enumerate(params):
            parent = cols[0] if idx < split else cols[1]
            row = ttk.Frame(parent)
            row.pack(fill=tk.X, pady=2)
            name = p["name"]
            ptype = p.get("type", "str")
            default = p.get("default")
            ttk.Label(row, text=p.get("label", name) + ":", width=14, anchor="w").pack(side=tk.LEFT)

            if ptype == "bool":
                var = tk.BooleanVar(value=bool(default))
                ttk.Checkbutton(row, variable=var).pack(side=tk.LEFT)
            elif ptype == "choice":
                var = tk.StringVar(value=str(default))
                ttk.Combobox(row, textvariable=var, values=p.get("choices", []),
                             state="readonly", width=11).pack(side=tk.LEFT)
            elif ptype == "float" and "min" in p and "max" in p and (p["max"] - p["min"]) <= 2.0:
                var = tk.DoubleVar(value=float(default))
                val_lbl = ttk.Label(row, text="%.2f" % float(default), width=5)
                val_lbl.pack(side=tk.RIGHT)
                self.param_labels[name] = val_lbl
                sc = ttk.Scale(row, from_=p["min"], to=p["max"], variable=var, orient=tk.HORIZONTAL, length=110)
                sc.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=2)
            else:
                var = tk.StringVar(value=str(default))
                self._make_entry(row, textvariable=var, width=10).pack(side=tk.LEFT)

            self.param_vars[name] = var
            var.trace_add("write", lambda *_a, n=name: self._on_param_edited(n))

        kind = PREVIEWS.get(self.manifest.get("preview"))
        if kind is None:
            self.preview_frame.pack_forget()
            return
        self.preview = kind()
        self.preview_frame.configure(text=self.preview.title)
        self.preview_frame.pack(side=tk.RIGHT, fill=tk.BOTH, padx=(10, 0))
        self.preview_canvas = tk.Canvas(self.preview_frame, width=self.preview.size[0], height=self.preview.size[1],
                                        bg="#0e1828", highlightthickness=1, highlightbackground="#4a586e")
        self.preview_canvas.pack(pady=(4, 4))
        self.preview_canvas.bind("<Button-1>", self._on_preview_click)
        if self.preview.hint:
            ttk.Label(self.preview_frame, text=self.preview.hint, justify="center", font=("", 9)).pack()
        self._redraw_preview()

    def _current_values(self):
        vals = {}
        for p in (self.manifest.get("params", []) if self.manifest else []):
            name = p["name"]
            var = self.param_vars.get(name)
            if var is None:
                continue
            try:
                vals[name] = var.get()
            except tk.TclError:
                vals[name] = p.get("default")
        return vals

    def _on_param_edited(self, name):
        if name in self.param_labels:
            try:
                self.param_labels[name].configure(text="%.2f" % float(self.param_vars[name].get()))
            except (tk.TclError, ValueError):
                pass
        self._refresh_args_preview()
        self._redraw_preview()

    def _refresh_args_preview(self):
        vals = self._current_values()
        errs = P.validate_values(self.manifest, vals)
        self.validation_var.set("  |  ".join(errs[:3]))
        try:
            args_str = P.build_args(self.manifest, vals, self.extra_args_var.get())
        except Exception:
            args_str = self.extra_args_var.get()
        self.args_preview_var.set(args_str)

    # -- Pre-launch preview (previews.py) -------------------------------------
    def _redraw_preview(self):
        if self.preview_canvas is not None:
            self.preview_canvas.delete("all")
            self.preview.draw(self.preview_canvas, self._current_values())

    def _on_preview_click(self, event):
        for name, value in self.preview.click(event, self._current_values()).items():
            self.param_vars[name].set(value)

    # -- Job submission, viewer spawn & cleanup -------------------------------
    def _build_spec(self):
        vals = self._current_values()
        errs = P.validate_values(self.manifest, vals)
        if errs:
            raise ValueError("; ".join(errs))
        pes = int(self.pes_var.get())
        nodes = int(self.nodes_var.get())
        ppn = self.ppn_var.get()
        ppn = 0 if ppn == "auto" else int(ppn)          # 0: JobSpec makes it PEs/nodes
        port = int(self.port_var.get())
        walltime = self.wall_var.get().strip()
        if pes < 1 or nodes < 1 or (ppn < 1 and self.ppn_var.get() != "auto"):
            raise ValueError("nodes, procs/node, and PEs must be >= 1")
        if not (1 <= port <= 65535):
            raise ValueError("port must be in 1..65535")
        if walltime and not _WALLTIME_RE.match(walltime):
            raise ValueError("invalid walltime %r (expected HH:MM:SS or D-HH:MM:SS)" % walltime)
        return J.JobSpec(
            program=self.prog_var.get(),
            args=P.build_args(self.manifest, vals, self.extra_args_var.get()),
            pes=pes,
            nodes=nodes,
            procs_per_node=ppn,
            walltime=walltime,
            port=port,
            auth=bool(self.auth_var.get()),
        )

    def _stop_job_once(self, site, job):
        """Idempotent J.stop wrapper safe to call from cancel/stop/close workers.
        Holds _stop_lock across J.stop (always called on worker threads) so a
        concurrent closer waits for an in-flight stop of the same job to finish."""
        if job is None or site is None:
            return False
        with self._stop_lock:
            if job.id in self._stopped_ids:
                return False
            J.stop(site, job)               # raises when it could not: then it may be tried again
            self._stopped_ids.add(job.id)
            return True

    def _on_launch(self):
        if self.busy or self._closing:
            return
        try:
            spec = self._build_spec()
        except Exception as e:
            self._set_status("Invalid settings: %s" % e)
            self._log("ERROR: %s" % e)
            return

        # Stop any previous active job from this window before starting a new one.
        # Clear active_job/active_site immediately so _on_close cannot mistake
        # prev_job for the in-flight launch's job.
        prev_job, prev_site = self.active_job, self.active_site
        self.active_job = None
        self.active_site = None
        site = self.site
        self._launch_gen += 1
        gen = self._launch_gen
        cancel_ev = threading.Event()
        self._launch_cancel = cancel_ev
        self.busy = True
        self.launch_btn.configure(state="disabled")
        self.view_btn.configure(state="disabled")
        self.stop_btn.configure(state="disabled")
        self._set_status("Launching %s on %s ..." % (spec.program, site.name), gen=gen)
        self._log("=== Launching %s on %s (%d PEs) ===" % (spec.program, site.name, spec.pes))
        self._log("args: %s" % spec.args)

        def worker():
            job = None
            try:
                if prev_job is not None and prev_site is not None:
                    self._log("Stopping previous job %s ..." % prev_job.id)
                    self._kill_viewer()
                    self._stop_job_once(prev_site, prev_job)
                if cancel_ev.is_set():
                    self.ui_q.put(("fail_launch", (gen, "cancelled")))
                    return
                job = J.start(site, spec, log=self._log)
                if cancel_ev.is_set():
                    self._log("Cancelling job %s ..." % job.id)
                    self._stop_job_once(site, job)
                    self.ui_q.put(("fail_launch", (gen, "cancelled")))
                    return
                self.ui_q.put(("job_started", (gen, site, job)))
                self._set_status("Waiting for CCS on %s (%s) ..." % (site.name, job.id), gen=gen)
                J.wait_until_up(site, job, log=self._log, output=self._log_output)
                if cancel_ev.is_set():
                    self._log("Cancelling job %s ..." % job.id)
                    self._stop_job_once(site, job)
                    self.ui_q.put(("fail_launch", (gen, "cancelled")))
                    return
                self._log("CCS ready on %s:%d (node %s)" % (job.ip, job.port, job.node))
                host, local_port = J.connect(site, job)
                if cancel_ev.is_set():
                    self._stop_job_once(site, job)
                    self.ui_q.put(("fail_launch", (gen, "cancelled")))
                    return
                self._log("Connected endpoint: %s:%d" % (host, local_port))
                self._set_status("Running %s (%s) on %s:%d" % (job.program, job.id, host, local_port), gen=gen)
                self.ui_q.put(("done_launch", (gen, site, job, host, local_port)))
            except Exception as e:
                if job is not None:
                    try:
                        if self._stop_job_once(site, job):
                            self._log("Cancelled job %s on %s after launch failure." % (job.id, site.name))
                    except Exception as se:
                        self._log("WARNING: failed to cancel job %s: %s" % (job.id, se))
                if not cancel_ev.is_set():
                    self._log("ERROR: %s" % e)
                    self._set_status("Launch failed: %s" % e, gen=gen)
                self.ui_q.put(("fail_launch", (gen, str(e))))

        threading.Thread(target=worker, daemon=True).start()

    def _viewer_command(self, host, port, job, manifest, jpeg):
        # no key here, where `ps` shows it to everyone on this computer: the viewer reads it from the job's record
        cmd = [sys.executable, "-m", "appspector.viewer", host, str(port), "--job", job.id]
        if jpeg:
            cmd += ["--jpeg"]
        if job.viewer_args:
            cmd += shlex.split(job.viewer_args)
        return cmd + P.viewer_flags(manifest)

    def _launch_viewer_process(self, host, port, job):
        self._kill_viewer()
        self._log("Opening viewer on %s:%d ..." % (host, port))
        self.viewer_proc = subprocess.Popen(self._viewer_command(host, port, job, self.manifest, self.jpeg_var.get()))

    def open_attached_viewer(self, host, port, job, manifest):
        """A viewer on a job from the Jobs window. It belongs to that job,
        not to this window's launch: closing the launcher leaves both alone."""
        self._log("Opening viewer on %s (%s:%d) ..." % (job.id, host, port))
        subprocess.Popen(self._viewer_command(host, port, job, manifest, job.site != "local"))

    def _open_viewer_for_active(self):
        if not self.active_job or not self.active_site or self._closing:
            return
        job, site = self.active_job, self.active_site
        gen = self._launch_gen
        self.view_btn.configure(state="disabled")
        self._set_status("Connecting viewer to %s (%s) ..." % (site.name, job.id), gen=gen)

        def worker():
            try:
                host, port = J.connect(site, job)
                self._set_status("Running %s (%s) on %s:%d" % (job.program, job.id, host, port), gen=gen)
                self.ui_q.put(("open_viewer", (gen, job, host, port)))
            except Exception as e:
                self._log("ERROR opening viewer: %s" % e)
                self._set_status("Viewer connect failed: %s" % e, gen=gen)
                self.ui_q.put(("fail_viewer", (gen, str(e))))

        threading.Thread(target=worker, daemon=True).start()

    def _kill_viewer(self):
        if self.viewer_proc is not None and self.viewer_proc.poll() is None:
            self.viewer_proc.terminate()
            try:
                self.viewer_proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.viewer_proc.kill()
        self.viewer_proc = None

    def _on_stop(self):
        self._launch_cancel.set()
        if not self.active_job or not self.active_site:
            if self.busy:
                self._set_status("Cancelling launch ...")
            return
        job, site = self.active_job, self.active_site
        gen = self._launch_gen
        self.stop_btn.configure(state="disabled")
        self.view_btn.configure(state="disabled")
        self._set_status("Stopping %s ..." % job.id, gen=gen)

        def worker():
            self._kill_viewer()
            try:
                if self._stop_job_once(site, job):
                    self._log("Stopped job %s on %s." % (job.id, site.name))
                self._set_status("Stopped %s." % job.id, gen=gen)
            except Exception as e:
                self._log("ERROR stopping %s: %s" % (job.id, e))
                self._set_status("Stop error: %s" % e, gen=gen)
            self.ui_q.put(("done_stop", gen))

        threading.Thread(target=worker, daemon=True).start()

    def _start_close_stop_worker(self, site, job):
        if self._close_worker_started:
            return
        self._close_worker_started = True
        self._set_status("Stopping %s before closing ..." % job.id)

        def worker():
            try:
                self._stop_job_once(site, job)
            except Exception:
                pass
            self.ui_q.put(("finish_close", None))

        threading.Thread(target=worker, daemon=True).start()

    def _finish_destroy(self):
        try:
            self.root.after_cancel(self.drain_id)
        except Exception:
            pass
        try:
            self.root.destroy()
        except tk.TclError:
            pass

    def _on_close(self):
        if self._closing:
            return
        self._closing = True
        self._launch_cancel.set()
        self._kill_viewer()
        if self.stop_on_close_var.get():
            if self.active_job and self.active_site:
                self.launch_btn.configure(state="disabled")
                self.view_btn.configure(state="disabled")
                self.stop_btn.configure(state="disabled")
                self._start_close_stop_worker(self.active_site, self.active_job)
                return
            if self.busy:
                # Launch worker is stopping prev_job or inside J.start(); wait for
                # it to cancel and post fail_launch (or job_started) before closing.
                self.launch_btn.configure(state="disabled")
                self.view_btn.configure(state="disabled")
                self.stop_btn.configure(state="disabled")
                self._set_status("Cancelling pending launch before closing ...")
                return
        self._finish_destroy()


def main(argv=None):
    ap = argparse.ArgumentParser(prog=command_name("appspector-gui", "appspector.gui"), description=__doc__)
    ap.add_argument("--site", default="local", help="initial site name (e.g. local, delta-cfd2d)")
    ap.add_argument("--program", default="", help="initial program name (e.g. cfd2d)")
    args = ap.parse_args(argv)
    root = tk.Tk()
    AppSpectorGUI(root, initial_site=args.site, initial_program=args.program)
    root.after(50, lambda: (_activate_macos_app(), root.lift(), root.focus_force()))
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
