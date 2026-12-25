"""Helper for cluster/charm4py.sh (run with the venv's python on the login node).

    python cluster/c4p_setup.py programs SITE_INI C4P_DIR CHARM4PY_SRC
        add the c4p_demo and c4p_liveviz entries to the site file's [programs]

It edits text, not a configparser round trip, which would drop the file's
comments, and prints what it did.
"""

import re
import sys

MARK = "# added by cluster/charm4py.sh (it replaces this entry when run again; remove this line to keep your edits)"


def program_entries(c4p, src):
    py = c4p + "/bin/c4p-python"
    return [
        ("c4p_demo", "c4p_demo = {appspector}/apps/c4p_demo | %s c4p_demo.py {args} +pe {pes} "
                     "++server ++server-port {port} | --inject c4pInject | procs=pes" % py),
        ("c4p_liveviz", "c4p_liveviz = %s/examples/liveviz | %s liveviz.py {args} +pe {pes} "
                        "++server ++server-port {port} | | procs=pes" % (src, py)),
    ]


def add_programs(text, entries):
    """``text`` with ``entries`` [(name, line)] in its [programs] section.
    An entry this script wrote before (the MARK comment line above it) is
    replaced; one without the mark is the user's and stays as it is. New
    entries go at the end of the section, which is created at the end of
    the file only when the file has none. Returns (text, messages)."""
    lines = text.splitlines()
    msgs = []
    header = next((i for i, l in enumerate(lines) if l.strip().lower() == "[programs]"), None)
    if header is None:
        while lines and not lines[-1].strip():
            lines.pop()
        lines += ["", "[programs]"]
        header = len(lines) - 1
    for name, entry in entries:
        end = next((i for i in range(header + 1, len(lines)) if lines[i].strip().startswith("[")), len(lines))
        pat = re.compile(r"\s*%s\s*[=:]" % re.escape(name))
        at = next((i for i in range(header + 1, end) if pat.match(lines[i])), None)
        if at is None:
            while end > header + 1 and not lines[end - 1].strip():
                end -= 1                        # before the blank lines that end the section
            lines[end:end] = [MARK, entry]
            msgs.append("added %s" % name)
            continue
        # a value can go on over indented continuation lines
        last = at
        while last + 1 < end and lines[last + 1][:1] in (" ", "\t") and lines[last + 1].strip():
            last += 1
        if at > 0 and lines[at - 1].strip() == MARK:
            if lines[at:last + 1] == [entry]:
                msgs.append("%s is up to date" % name)
            else:
                lines[at:last + 1] = [entry]
                msgs.append("updated %s" % name)
        elif lines[at:last + 1] == [entry]:
            # written by an earlier version of this script (no mark yet), unchanged since
            lines[at:at] = [MARK]
            msgs.append("%s is up to date (now marked as this script's)" % name)
        else:
            msgs.append("kept your own %s entry (no '%s' line above it); the one this script would write:\n  %s"
                        % (name, MARK[:30] + "...", entry))
    return "\n".join(lines) + "\n", msgs


def main(argv):
    if argv[:1] == ["programs"] and len(argv) == 4:
        path, c4p, src = argv[1:]
        with open(path) as f:
            text, msgs = add_programs(f.read(), program_entries(c4p, src))
        with open(path, "w") as f:
            f.write(text)
        for m in msgs:
            print("%s: %s" % (path, m))
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
