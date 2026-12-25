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

venv() { "$PY" -m venv "$1" && "$1/bin/python" -m pip -q install --upgrade pip; }
venv "$T/w" & W=$!
venv "$T/e" & E=$!
wait $W; wait $E                        # one at a time: a bare wait hides failures
"$T/w/bin/python" -m pip -q wheel --no-deps -w "$T/dist" "$T/src"
"$T/w/bin/python" -m zipfile -l "$T"/dist/*.whl | awk 'NR>1 {print $1}' | sort > "$T/list"
cat "$T/list"
# exactly the modules, built-in site files and manifests of the checkout, plus the metadata
(cd "$REPO" && git ls-files -co --exclude-standard 'ccsio/*.py' 'appspector/*.py' 'appspector/sites/*.ini' 'apps/*/params.json') |
  sed 's,^apps/,appspector/manifests/,' | sort > "$T/want"
grep -v '^appspector-[0-9.]*\.dist-info/' "$T/list" > "$T/have" || true
if ! diff "$T/want" "$T/have"; then
  echo "FAILED: '<' files are missing from the wheel (see pyproject.toml), '>' files do not belong in it"; exit 1
fi
grep -q '\.dist-info/licenses/LICENSE$' "$T/list" || { echo "FAILED: no LICENSE in the wheel"; exit 1; }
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
  "$B/appspector" run --help | grep -q '^usage: appspector '
  "$B/ccsio" --help | grep -q '^usage: ccsio '
  if "$B/python" -c 'import tkinter' 2>/dev/null; then
    "$B/appspector-gui" --help | grep -q '^usage: appspector-gui '
  else
    for c in "appspector-gui" "appspector --gui" "python -m appspector.viewer h 1"; do
      if "$B/"$c 2> "$T/err"; then echo "FAILED: $c ran without tkinter"; exit 1; fi
      grep -q 'need tkinter' "$T/err" && ! grep -q Traceback "$T/err" || { cat "$T/err"; exit 1; }
    done
    echo "(no tkinter: the windows say so)"
  fi
  "$B/python" -m pip check
done
echo "package check passed with $("$PY" --version)"
