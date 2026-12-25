"""Pre-launch previews for the launcher window: small drawings of what the
parameters describe. A manifest names one with "preview": "<name>"; without
that key, or with a name not listed in PREVIEWS, the launcher shows none.

To add one: a class with a ``title``, a ``hint`` (may be ""), a ``size``, and
draw(canvas, values) and click(event, values), where values is {parameter
name: value as typed} and click returns {name: new value} for the parameters
to change (or {}). List it in PREVIEWS.
"""


def number(values, name, default):
    try:
        return float(values.get(name, default))
    except (TypeError, ValueError):
        return default


class Cfd2dBox:
    """cfd2d's tank: inlet, outlet, obstacle and the tile grid."""
    title = "Geometry Preview (click walls to move apertures)"
    hint = ("Green = left inlet, Orange = right outlet,\nGrey = bottom obstacle.\n"
            "Click left/right wall here (or live!) to snap.")
    size = (300, 160)
    pad = 10

    def draw(self, c, vals):
        W, H = self.size
        pad = self.pad
        x0, y0, x1, y1 = pad, pad, W - pad, H - pad
        bw, bh = x1 - x0, y1 - y0

        def frac(name, default, top=1.0):
            return max(0.0, min(top, number(vals, name, default)))

        # Tank interior & faint tile grid
        c.create_rectangle(x0, y0, x1, y1, fill="#10243d", outline="#707885", width=2)
        tx = max(1, min(64, int(round(number(vals, "tx", 8)))))
        ty = max(1, min(32, int(round(number(vals, "ty", 4)))))
        for i in range(1, tx):
            xx = x0 + bw * i / tx
            c.create_line(xx, y0, xx, y1, fill="#1b3554")
        for j in range(1, ty):
            yy = y0 + bh * j / ty
            c.create_line(x0, yy, x1, yy, fill="#1b3554")

        # Bottom-wall obstacle
        ox0, ox1 = x0 + bw * frac("obs_x0", 0.25), x0 + bw * frac("obs_x1", 0.32)
        oh = bh * frac("obs_h", 0.46, 0.95)
        if ox1 > ox0 and oh > 0:
            c.create_rectangle(ox0, y1 - oh, ox1, y1, fill="#404854", outline="#b4c0cf", width=1)

        # Left inlet (green) & right outlet (orange)
        c.create_rectangle(x0 - 3, y1 - bh * frac("inlet_y1", 0.36), x0 + 4, y1 - bh * frac("inlet_y0", 0.08),
                           fill="#3ceb6e", outline="")
        c.create_rectangle(x1 - 4, y1 - bh * frac("outlet_y1", 0.34), x1 + 3, y1 - bh * frac("outlet_y0", 0.08),
                           fill="#fa8c32", outline="")

    def click(self, event, vals):
        W, H = self.size
        fx = (event.x - self.pad) / float(W - 2 * self.pad)
        fy = max(0.02, min(0.98, 1.0 - (event.y - self.pad) / float(H - 2 * self.pad)))
        wall = "inlet" if fx < 0.25 else "outlet" if fx > 0.75 else None
        lo, hi = "%s_y0" % wall, "%s_y1" % wall
        if wall is None or lo not in vals or hi not in vals:
            return {}
        w = max(0.06, number(vals, hi, 0.36) - number(vals, lo, 0.08))
        y0 = max(0.02, min(0.98 - w, fy - w / 2.0))
        return {lo: round(y0, 2), hi: round(y0 + w, 2)}


PREVIEWS = {"cfd2d_box": Cfd2dBox}
