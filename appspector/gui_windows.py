"""The launcher's two secondary windows: the recorded jobs (view, log or
stop any of them) and fetching a cluster's site file. All ssh work runs on
worker threads; results return through the launcher's ui_q."""

import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk

from . import jobs as J
from . import launch as L
from . import params as P
from . import sites as S


NO_SITE = "unknown: no site file"


class JobsWindow:
    COLUMNS = (("id", "Job", 110), ("site", "Site", 70), ("program", "Program", 100), ("pes", "PEs", 50),
               ("state", "State", 150), ("node", "Node", 90), ("started", "Submitted", 110))

    def __init__(self, app):
        self.app = app
        self.jobs = {}
        self.win = tk.Toplevel(app.root)
        self.win.title("appSpector jobs")
        self.tree = ttk.Treeview(self.win, columns=[c[0] for c in self.COLUMNS], show="headings", height=8,
                                 selectmode="browse")
        for name, title, width in self.COLUMNS:
            self.tree.heading(name, text=title)
            self.tree.column(name, width=width, anchor="w")
        self.tree.pack(fill=tk.BOTH, expand=True, padx=8, pady=(8, 4))
        self.tree.bind("<<TreeviewSelect>>", lambda _e: self.update_buttons())
        self.tree.bind("<Double-1>", lambda _e: self.view())
        row = ttk.Frame(self.win, padding=(8, 4))
        row.pack(fill=tk.X)
        self.view_btn = ttk.Button(row, text="Open Viewer", command=self.view)
        self.log_btn = ttk.Button(row, text="Show Log", command=self.show_log)
        self.stop_btn = ttk.Button(row, text="Stop Job ...", command=self.stop)
        self.refresh_btn = ttk.Button(row, text="Refresh", command=self.refresh)
        for b in (self.view_btn, self.log_btn, self.stop_btn, self.refresh_btn):
            b.pack(side=tk.LEFT, padx=(0, 6))
        self.note = tk.StringVar()
        ttk.Label(self.win, textvariable=self.note, padding=(8, 0, 8, 6)).pack(fill=tk.X)
        self.refresh()

    def alive(self):
        return bool(self.win.winfo_exists())

    def work(self, note, fn, done):
        """Run fn() on a thread, then done(result, error) here."""
        self.note.set(note)

        def run():
            r = err = None
            try:
                r = fn()
            except Exception as e:
                err = e
            self.app.ui_q.put(("call", lambda: self.alive() and done(r, err)))
        threading.Thread(target=run, daemon=True).start()

    def refresh(self):
        self.refresh_btn.configure(state="disabled")

        def ask():
            rows, up = [], {}
            for job in reversed(J.load_jobs()):
                if job.state in J.TERMINAL:
                    continue
                try:
                    site = S.load_site(job.site)
                except (KeyError, ValueError):
                    rows.append((job, NO_SITE))
                    continue
                if site.scheduler != "local" and site.ssh not in up:
                    up[site.ssh] = L.reachable(site.ssh)
                if up.get(site.ssh, True) or site.scheduler == "local":
                    if J.status(site, job) not in J.TERMINAL:
                        rows.append((job, job.state))
                else:
                    rows.append((job, "%s (no ssh)" % job.state))
            return rows

        def show(rows, err):
            self.refresh_btn.configure(state="normal")
            if err is not None:
                self.note.set("cannot list the jobs: %s" % err)
                return
            keep = self.tree.selection()
            self.tree.delete(*self.tree.get_children())
            self.jobs = {job.id: job for job, _ in rows}
            for job, state in rows:
                self.tree.insert("", tk.END, iid=job.id, values=(
                    job.id, job.site, job.program, job.pes, state, job.node,
                    time.strftime("%m-%d %H:%M", time.localtime(job.submitted))))
            if keep and keep[0] in self.jobs:
                self.tree.selection_set(keep[0])
            lost = sum(state == NO_SITE for _, state in rows)
            self.note.set("%d live job(s) started from this computer%s" % (
                len(rows) - lost, "; %d more whose site file is gone, so their state is unknown" % lost if lost else ""))
            self.update_buttons()
        self.work("asking the clusters ...", ask, show)

    def selected(self):
        s = self.tree.selection()
        return self.jobs.get(s[0]) if s else None

    def update_buttons(self):
        for b in (self.view_btn, self.log_btn, self.stop_btn):
            b.configure(state="normal" if self.selected() else "disabled")

    def view(self):
        job = self.selected()
        if job is None:
            return

        def connect():
            site = S.load_site(job.site)
            if job.state != "up":           # started, but nobody waited for its server
                J.wait_until_up(site, job, wait_secs=1, log=lambda text: None)
            before = L.forward_current()
            host, port = J.connect(site, job)
            prog = site.programs.get(job.program)
            return (host, port, P.find_manifest(job.program, prog.directory if prog else ""),
                    site.scheduler != "local" and before not in ("", job.forward))

        def done(r, err):
            if err is not None:
                self.note.set("cannot view %s yet: %s" % (job.id, str(err).splitlines()[0]))
                return
            host, port, manifest, replaced = r
            self.app.open_attached_viewer(host, port, job, manifest)
            self.note.set("viewer opened on %s%s" % (
                job.id, "; the connection to another job was closed for it" if replaced else ""))
        self.work("connecting to %s ..." % job.id, connect, done)

    def show_log(self):
        job = self.selected()
        if job is None:
            return

        def done(text, err):
            self.note.set("")
            self.app._log("--- last lines of %s ---\n%s" % (job.label(), text if err is None else err))
        self.work("reading the output of %s ..." % job.id, lambda: J.log_tail(S.load_site(job.site), job), done)

    def stop(self):
        """Asks first: the list also holds jobs started by other windows and scripts."""
        job = self.selected()
        if job is None or not messagebox.askyesno("Stop job", "Stop %s?" % job.label(), parent=self.win):
            return
        if self.app.active_job is not None and self.app.active_job.id == job.id:
            self.app._on_stop()
            self.win.after(1500, lambda: self.alive() and self.refresh())
            return

        def done(_r, err):
            if err is not None:
                self.note.set("cannot stop %s: %s" % (job.id, err))
            else:
                self.refresh()
        self.work("stopping %s ..." % job.id, lambda: J.stop(S.load_site(job.site), job), done)


class FetchSiteWindow:
    """Copy the site.ini that cluster/setup.sh wrote on a cluster."""

    def __init__(self, app):
        self.app = app
        self.win = tk.Toplevel(app.root)
        self.win.title("Add a site")
        f = ttk.Frame(self.win, padding=10)
        f.pack(fill=tk.BOTH, expand=True)
        self.vars = {}
        for i, (key, label, example) in enumerate((
                ("name", "Name in the Site list:", "e.g. delta"),
                ("ssh", "ssh name of the cluster:", "what you type after ssh, e.g. delta"),
                ("path", "Path of site.ini there:", "printed at the end of cluster/setup.sh"))):
            ttk.Label(f, text=label).grid(row=i, column=0, sticky="w", pady=2)
            self.vars[key] = tk.StringVar()
            app._make_entry(f, textvariable=self.vars[key], width=52).grid(row=i, column=1, padx=6, pady=2)
            ttk.Label(f, text=example, foreground="#666666").grid(row=i, column=2, sticky="w")
        self.button = ttk.Button(f, text="Fetch", command=self.fetch)
        self.button.grid(row=3, column=0, sticky="w", pady=(8, 0))
        self.note = tk.StringVar(value="On a Duo cluster, open a terminal and log in with ssh first.")
        ttk.Label(f, textvariable=self.note, wraplength=560).grid(row=3, column=1, columnspan=2, sticky="w", pady=(8, 0))

    def fetch(self):
        name, ssh, path = (self.vars[k].get().strip() for k in ("name", "ssh", "path"))
        if name != "local" and name in S.site_files() and not messagebox.askyesno(
                "Add a site", "Replace the site file '%s' on this computer?" % name, parent=self.win):
            return
        self.button.configure(state="disabled")
        self.note.set("reading %s from %s ..." % (path, ssh))

        def run():
            try:
                J.fetch_site(name, "%s:%s" % (ssh, path))
                err = None
            except Exception as e:
                err = e
            self.app.ui_q.put(("call", lambda: self.done(name, err)))
        threading.Thread(target=run, daemon=True).start()

    def done(self, name, err):
        if err is None:
            self.app.select_site(name)
            self.app._log("Added site %s." % name)
        if not self.win.winfo_exists():
            return
        if err is None:
            self.win.destroy()
        else:
            self.button.configure(state="normal")
            self.note.set(str(err))
