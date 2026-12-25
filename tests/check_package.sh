#!/bin/bash
# Build the package, install it into fresh virtual environments and use it
# from outside the checkout: a wheel, and an editable install. Needs the
# network once, for pip's build tools. Usage: bash tests/check_package.sh [PYTHON]
set -eu
PY=${1:-python3}
REPO=$(cd "$(dirname "$0")/.." && pwd)
T=$(mktemp -d)
trap 'rm -rf "$T"' EXIT
export HOME=$T/home PIP_DISABLE_PIP_VERSION_CHECK=1
unset PYTHONPATH
mkdir "$HOME" "$T/src"
# a copy of the files git knows, so the build leaves nothing in the checkout
(cd "$REPO" && git ls-files -co --exclude-standard -z | tar cf - --null -T -) | tar xf - -C "$T/src"

"$PY" -m venv "$T/w" & "$PY" -m venv "$T/e" & wait
"$T/w/bin/python" -m pip -q install --upgrade pip & "$T/e/bin/python" -m pip -q install --upgrade pip & wait
"$T/w/bin/python" -m pip -q wheel --no-deps -w "$T/dist" "$T/src"
"$T/w/bin/python" -m zipfile -l "$T"/dist/*.whl | awk 'NR>1 {print $1}' | sort > "$T/list"
cat "$T/list"
if grep -vE '^(ccsio/[a-z_]+\.py|appspector/[a-z_]+\.py|appspector/sites/local\.ini|appspector/manifests/[a-z0-9_]+/params\.json|appspector-[0-9.]+\.dist-info/.*)$' "$T/list"; then
  echo "FAILED: the wheel holds the files above, which do not belong in it"; exit 1
fi
"$T/w/bin/python" -m pip -q install "$T"/dist/*.whl
"$T/e/bin/python" -m pip -q install -e "$T/src"

cat > "$T/use.py" <<'PYEOF'
import os, sys
import appspector, ccsio
from appspector import params, sites
kind, src = sys.argv[1:]
print(kind, appspector.__file__)
inside = os.path.realpath(appspector.__file__).startswith(os.path.realpath(src))
assert inside == (kind == "editable"), appspector.__file__
for p in ("cfd2d", "pfield", "wave2d"):
    assert params.find_manifest(p), "no manifest for " + p
work = sites.load_site("local").work
want = src + "/runs" if kind == "editable" else os.path.expanduser("~/.appspector/runs")
assert os.path.realpath(work) == os.path.realpath(want), work
PYEOF
cd "$T"
for k in w:wheel e:editable; do
  B=$T/${k%%:*}/bin
  "$B/python" "$T/use.py" "${k##*:}" "$T/src"
  "$B/appspector" sites | grep -q local
  "$B/appspector" run --help > /dev/null
  "$B/ccsio" --help > /dev/null
  if "$B/python" -c 'import tkinter' 2>/dev/null; then "$B/appspector-gui" --help > /dev/null; else echo "(no tkinter: appspector-gui not tried)"; fi
  "$B/python" -m pip check
done
echo "package check passed with $("$PY" --version)"
