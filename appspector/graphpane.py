"""The viewer's Graph pane: what the graphs held by a running job look like.

Any program can have it by answering three CCS handlers on PE 0 (text
requests, JSON replies); graphTyles' gt_server is the first one that does.

  gtInfo       ""    {"graphs": [{"graph": ID, "kind": .., "vertices": N,
                      "edges": N, ...}, ...], ...}
  gtSignature  "ID"  {"command": C}, or {"state": "error", "error": ".."}
  gtStatus     "C"   {"state": "queued" | "running" | "error" | "done"}; done
                     adds degree_exact, degree_log2, weight_log2, cut_edges,
                     partition_vertices, partition_edges

GraphFeed does the requests, on a worker thread; draw() is the UI side.
"""

import json
import math

import ccsio

INFO, SIGNATURE, STATUS = "gtInfo", "gtSignature", "gtStatus"
MARK, INK, MUTED, GRID = "#2a78d6", "#222222", "#666666", "#dddddd"


class GraphFeed:
    """Follows the job's list of graphs and fetches the signature of the
    selected one, once per graph. tick() makes the requests that are due
    and never waits for a command: the server runs commands one at a time,
    so a signature may be queued behind a long kernel run."""

    def __init__(self, server, timeout=None):
        self.server, self.timeout = server, timeout
        self.selected = None        # graph id chosen in the window; None: the newest
        self.signatures = {}        # key(graph) -> reply
        self.errors = {}            # key(graph) -> text
        self.commands = {}          # key(graph) -> command id under way

    def ask(self, handler, body=""):
        reply = self.server.request(handler, 0, body.encode(), timeout=self.timeout)
        r = json.loads(reply.decode("utf-8", "replace").rstrip("\0"))
        if not isinstance(r, dict):
            raise ValueError("%s: not a JSON object" % handler)
        return r

    def probe(self):
        """True when the job has these handlers."""
        try:
            return "graphs" in self.ask(INFO)
        except (ValueError, ccsio.CcsError):
            return False

    @staticmethod
    def key(g):
        return (g["graph"], g.get("kind"), g.get("vertices"), g.get("edges"))

    def tick(self):
        """Returns (graphs, the graph shown or None, its signature or None,
        a line of text on where the signature is)."""
        graphs = self.ask(INFO).get("graphs", [])
        if not graphs:
            return graphs, None, None, "the job holds no graphs yet"
        g = next((g for g in graphs if g["graph"] == self.selected), graphs[-1])
        k = self.key(g)
        note = ""
        if k not in self.signatures and k not in self.errors:
            if k not in self.commands:
                r = self.ask(SIGNATURE, str(g["graph"]))
                if "command" in r:
                    self.commands[k] = r["command"]
                    note = "signature requested"
            else:
                r = self.ask(STATUS, str(self.commands[k]))
                if r.get("state") == "done":
                    self.signatures[k] = r
                else:
                    note = {"queued": "signature queued behind the job's other commands",
                            "running": "signature being computed"}.get(r.get("state"), "")
            if k in self.signatures or r.get("state") == "error":
                self.commands.pop(k, None)
            if r.get("state") == "error":
                self.errors[k] = r.get("error", "unknown error")
        if k in self.errors:
            note = "no signature: " + self.errors[k]
        return graphs, g, self.signatures.get(k), note


def label(g):
    return "%s: %s, %s vertices, %s edges" % (g["graph"], g.get("kind", "graph"),
                                              short(g.get("vertices", 0)), short(g.get("edges", 0)))


def short(n):
    """1234567 -> 1.23M"""
    for unit, size in (("G", 1e9), ("M", 1e6), ("k", 1e3)):
        if abs(n) >= size:
            return "%.3g%s" % (n / size, unit)
    return "%g" % n


def log2_bin(b):
    lo, hi = 2 ** b, 2 ** (b + 1) - 1
    return str(lo) if lo == hi else "%s to %s" % (short(lo), short(hi))


def panels(g, sig):
    """What to draw: (title, kind, [(tick label, hover label, count)])."""
    exact, log2 = sig.get("degree_exact", []), sig.get("degree_log2", [])
    bars = [(str(d), "out-degree %d: {} vertices" % d, n) for d, n in enumerate(exact)]
    above = g.get("vertices", 0) - sum(exact)
    if above > 0:
        bars.append(("64+", "out-degree 64 or more: {} vertices", above))
    out = [("vertices by out-degree", "bars", bars),
           ("vertices by out-degree, log-log", "log",
            [(short(2 ** b), "out-degree %s: {} vertices" % log2_bin(b), n) for b, n in enumerate(log2)])]
    for what in ("vertices", "edges"):
        out.append(("%s per partition" % what, "bars",
                    [(str(p), "partition %d: {} %s" % (p, what), n)
                     for p, n in enumerate(sig.get("partition_" + what, []))]))
    weights = sig.get("weight_log2", [])
    if any(weights):
        out.append(("edges by weight, log-log", "log",
                    [(short(2 ** b), "weight %s: {} edges" % log2_bin(b), n) for b, n in enumerate(weights)]))
    return [p for p in out if p[2]]


def headline(g, sig):
    edges = g.get("edges", 0)
    text = "graph %s" % label(g)
    if "cut_edges" in sig:
        text += "; edge cut %s (%.1f%% of edges cross partitions)" % (
            short(sig["cut_edges"]), 100.0 * sig["cut_edges"] / edges if edges else 0.0)
    return text


def draw(c, W, H, g, sig, note):
    """Draw on canvas c, W by H. Pointing at a mark shows its value in the
    bottom line."""
    c.delete("all")
    if W < 40 or H < 40:
        return
    if g is None or sig is None:
        c.create_text(W / 2, H / 2, text=("graph " + label(g) + "\n" if g else "") + note,
                      fill=MUTED, justify="center", font=("", 11))
        return
    foot = c.create_text(6, H - 2, anchor="sw", text=headline(g, sig), fill=INK, font=("", 9))
    c.foot = (foot, headline(g, sig))
    ps = panels(g, sig)
    cols = max(1, min(len(ps), W // 210))
    rows = -(-len(ps) // cols)
    if (H - 16) / rows < 70:            # too low for all rows: one row, first panels first
        cols, rows = max(1, min(len(ps), W // 150)), 1
        ps = ps[:cols]
    pw, ph = W / cols, (H - 16) / rows
    for i, p in enumerate(ps):
        r, col = divmod(i, cols)
        _panel(c, col * pw, r * ph, pw, ph, *p)


def _hover(c, item, text):
    foot, normal = c.foot
    c.tag_bind(item, "<Enter>", lambda e: c.itemconfigure(foot, text=text))
    c.tag_bind(item, "<Leave>", lambda e: c.itemconfigure(foot, text=normal))


def _panel(c, x, y, w, h, title, kind, data):
    left, right, top, bottom = x + 42, x + w - 10, y + 20, y + h - 16
    c.create_text(x + 8, y + 3, anchor="nw", text=title, fill=INK, font=("", 9, "bold"))
    room = max(1, int(right - left))
    if len(data) > room:                # more bars than pixels: the largest of each group
        step = -(-len(data) // room)
        data = [max(data[i:i + step], key=lambda d: d[2]) for i in range(0, len(data), step)]
    peak = max(n for _, _, n in data)
    if kind == "log":
        decades = max(1, math.ceil(math.log10(max(peak, 2))))
        ticks = [(10 ** d, d / decades) for d in range(0, decades + 1, max(1, -(-decades // 3)))]

        def height(n):
            return math.log10(n) / decades
    else:
        ticks = [(peak, 1.0), (peak / 2, 0.5), (0, 0.0)] if peak else [(0, 0.0)]

        def height(n):
            return n / peak if peak else 0.0
    for value, frac in ticks:
        ty = bottom - frac * (bottom - top)
        c.tag_lower(c.create_line(left, ty, right, ty, fill=GRID))
        c.create_text(left - 4, ty, anchor="e", text=short(value), fill=MUTED, font=("", 8))
    slot = (right - left) / len(data)
    every = max(1, math.ceil(30 / slot))
    previous = None
    for i, (tick, hover, n) in enumerate(data):
        cx = left + (i + 0.5) * slot
        if i % every == 0:
            c.create_text(cx, bottom + 2, anchor="n", text=tick, fill=MUTED, font=("", 8))
        text = hover.format("{:,}".format(n))
        if kind == "log":
            if n <= 0:                  # no point on a log axis; the line breaks here
                previous = None
                continue
            cy = bottom - height(n) * (bottom - top)
            if previous:
                c.tag_lower(c.create_line(*previous, cx, cy, fill=MARK, width=2), "point")
            previous = (cx, cy)
            _hover(c, c.create_oval(cx - 4, cy - 4, cx + 4, cy + 4, fill=MARK, outline="white", tags="point"), text)
        else:
            gap = 1 if slot >= 4 else 0
            x0, x1 = cx - slot / 2 + gap, cx + slot / 2 - gap
            if n > 0:
                c.create_rectangle(x0, min(bottom - 1, bottom - height(n) * (bottom - top)), x1, bottom,
                                   fill=MARK, outline="")
            # the whole column reacts, not only the bar
            _hover(c, c.create_rectangle(x0, top, x1, bottom, fill="", outline=""), text)
