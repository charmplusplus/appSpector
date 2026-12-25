"""Declarative per-application parameter manifests (params.json).

A Charm++ program may place a ``params.json`` file next to its executable
(or in ``apps/<program>/params.json`` inside the appSpector repository,
which an installed copy carries as ``appspector/manifests``) to
describe its command-line parameters, presets, optional pre-launch preview,
and live CCS toolbar actions for the Tkinter launcher and viewer.

Programs without a manifest work unchanged: the launcher simply offers a
free-text arguments entry.
"""

import json
import os
import shlex

PACKAGE_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(PACKAGE_DIR)


def find_manifest(program_name, program_dir="", extra_dirs=()):
    """Search for params.json for a program. Returns parsed dict or None."""
    candidates = []
    if program_dir:
        candidates.append(os.path.join(program_dir, "params.json"))
    if program_name:
        candidates.append(os.path.join(REPO_ROOT, "apps", program_name, "params.json"))
        candidates.append(os.path.join(os.path.dirname(REPO_ROOT), program_name, "params.json"))
        candidates.append(os.path.join(PACKAGE_DIR, "manifests", program_name, "params.json"))
    for d in extra_dirs:
        if d:
            candidates.append(os.path.join(d, "params.json"))
    for path in candidates:
        if os.path.isfile(path):
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            data["_path"] = path
            return data
    return None


def default_values(manifest):
    """Return {param_name: default_value} from a manifest."""
    if not manifest:
        return {}
    return {p["name"]: p.get("default") for p in manifest.get("params", [])}


def _fmt_value(ptype, val):
    if ptype == "int":
        return str(int(round(float(val))))
    if ptype == "float":
        return "%.4g" % float(val)
    return str(val)


def build_args(manifest, values, extra_args=""):
    """Turn manifest + parameter values into a CLI argument string."""
    parts = []
    if manifest:
        specs = {p["name"]: p for p in manifest.get("params", [])}
        grouped = set()
        for g in manifest.get("groups", []):
            grouped.update(g.get("fields", []))

        for p in manifest.get("params", []):
            name = p["name"]
            if name in grouped or "flag" not in p:
                continue
            val = values.get(name, p.get("default"))
            ptype = p.get("type", "str")
            if ptype == "bool":
                if val:
                    parts.append(p["flag"])
            elif val is not None and str(val) != "":
                parts.append(p["flag"])
                parts.append(_fmt_value(ptype, val))

        for g in manifest.get("groups", []):
            flag = g.get("flag")
            fields = g.get("fields", [])
            if not flag or not fields:
                continue
            parts.append(flag)
            for fname in fields:
                sp = specs.get(fname, {})
                val = values.get(fname, sp.get("default", 0))
                parts.append(_fmt_value(sp.get("type", "float"), val))

    if extra_args and extra_args.strip():
        parts.extend(shlex.split(extra_args.strip()))
    return " ".join(shlex.quote(x) for x in parts)


def validate_values(manifest, values):
    """Return a list of human-readable validation errors (empty if valid)."""
    errs = []
    if not manifest:
        return errs
    # Basic range checks
    for p in manifest.get("params", []):
        name = p["name"]
        ptype = p.get("type", "str")
        if ptype not in ("int", "float"):
            continue
        try:
            v = float(values.get(name, p.get("default")))
        except (TypeError, ValueError):
            errs.append("%s must be a number" % p.get("label", name))
            continue
        if "min" in p and v < p["min"] - 1e-9:
            errs.append("%s (%g) < min %g" % (p.get("label", name), v, p["min"]))
        if "max" in p and v > p["max"] + 1e-9:
            errs.append("%s (%g) > max %g" % (p.get("label", name), v, p["max"]))

    # Optional divisibility / ordering checks declared by the manifest
    for rule in manifest.get("checks", []):
        kind = rule.get("type")
        if kind == "divides":
            a = int(round(float(values.get(rule["a"], 0))))
            b = int(round(float(values.get(rule["b"], 1))))
            if b <= 0 or a % b != 0:
                errs.append(rule.get("message", "%s must divide by %s" % (rule["a"], rule["b"])))
        elif kind == "less":
            a = float(values.get(rule["a"], 0))
            b = float(values.get(rule["b"], 0))
            if not (a < b):
                errs.append(rule.get("message", "%s must be < %s" % (rule["a"], rule["b"])))
    return errs


def viewer_flags(manifest):
    """Return extra CLI flags for appspector.viewer from manifest metadata."""
    if not manifest:
        return []
    flags = []
    if manifest.get("viewer_size"):
        flags += ["--size", str(manifest["viewer_size"])]
    if manifest.get("click_hint"):
        flags += ["--click-hint", str(manifest["click_hint"])]
    for act in manifest.get("live_actions", []):
        label = act.get("label", "")
        handler = act.get("handler", "")
        data = act.get("data", "")
        if label and handler:
            flags += ["--action", "%s:%s:%s" % (label, handler, data)]
    return flags
