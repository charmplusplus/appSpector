"""What the installable package promises: ccsio stands alone, the commands
exist, and an installed copy does not depend on a git checkout.
tests/check_package.sh builds and installs the real package."""
import ast
import glob
import importlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

from appspector import jobs as J
from appspector import launch as L
from appspector import params as P
from appspector import sites as S


def imports(path):
    """[(module, at top level)] of a source file; relative imports left out."""
    with open(path) as f:
        tree = ast.parse(f.read())
    top = set(map(id, tree.body))
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            for a in n.names:
                yield a.name.split(".")[0], id(n) in top
        elif isinstance(n, ast.ImportFrom) and not n.level:
            yield n.module.split(".")[0], id(n) in top


class CcsioAloneTest(unittest.TestCase):
    def test_no_appspector_or_tkinter_import(self):
        files = glob.glob(os.path.join(ROOT, "ccsio", "*.py"))
        self.assertGreater(len(files), 5)
        for path in files:
            for name, top in imports(path):
                self.assertNotIn(name, ("appspector", "tkinter"), path)
                if name == "PIL":
                    self.assertFalse(top, "%s: Pillow is optional, import it where it is used" % path)

    def test_runs_with_the_standard_library_only(self):
        """A copy of ccsio by itself, with no site-packages (-S)."""
        with tempfile.TemporaryDirectory() as td:
            shutil.copytree(os.path.join(ROOT, "ccsio"), os.path.join(td, "ccsio"),
                            ignore=shutil.ignore_patterns("__pycache__"))
            code = ("import sys, ccsio, ccsio.__main__\n"
                    "for n in ccsio.__all__: getattr(ccsio, n)\n"
                    "print(ccsio.__file__, [m for m in ('appspector', 'tkinter', 'PIL') if m in sys.modules])")
            r = subprocess.run([sys.executable, "-S", "-c", code], cwd=td, env={"PATH": os.environ["PATH"]},
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn(os.path.basename(td), r.stdout)
            self.assertTrue(r.stdout.strip().endswith("[]"), r.stdout)


class EntryPointTest(unittest.TestCase):
    def test_commands_exist(self):
        with open(os.path.join(ROOT, "pyproject.toml")) as f:
            section = re.search(r"\[project\.scripts\]\n(.*?)\n\n", f.read(), re.S).group(1)
        cmds = dict(re.findall(r'^(\S+) = "(\S+)"$', section, re.M))
        self.assertEqual(sorted(cmds), ["appspector", "appspector-gui", "ccsio"])
        for name, target in cmds.items():
            mod, func = target.split(":")
            self.assertTrue(callable(getattr(importlib.import_module(mod), func)), target)

    def test_no_tkinter_is_one_line(self):
        from appspector import __main__ as M
        with mock.patch.dict(sys.modules, {"tkinter": None}):       # makes the import fail
            for start in (M.gui, lambda argv: M.main(["--gui"])):
                with self.assertRaisesRegex(SystemExit, "need tkinter"):
                    start([])

    def test_main_picks_shell_or_gui(self):
        from appspector import __main__ as M
        gui = mock.Mock()
        with mock.patch.dict(sys.modules, {"appspector.gui": gui, "tkinter": mock.Mock()}), \
             mock.patch("appspector.shell.main", return_value=0) as shell:
            M.main(["--gui", "--site", "x"])
            gui.main.assert_called_once_with(["--site", "x"])
            shell.assert_not_called()
            self.assertEqual(M.main(["sites"]), 0)
            shell.assert_called_once_with(["sites"])


class InstalledCopyTest(unittest.TestCase):
    """The same code with no checkout around it."""

    def test_checkout_is_recognized(self):
        self.assertTrue(S.IN_CHECKOUT)
        self.assertEqual(S.load_site(os.path.join(S.BUILTIN_DIR, "local.ini")).work, os.path.join(ROOT, "runs"))

    def test_local_site_without_a_checkout(self):
        with tempfile.TemporaryDirectory() as home, mock.patch.object(S, "IN_CHECKOUT", False), \
             mock.patch.object(S, "USER_DIR", os.path.join(home, ".appspector", "sites")), \
             mock.patch.dict(os.environ, {"HOME": home}):
            site = S.load_site(os.path.join(S.BUILTIN_DIR, "local.ini"))
            self.assertEqual(site.work, os.path.join(home, ".appspector", "runs"))
            with self.assertRaises(L.LaunchError) as cm:
                J.start(site, J.JobSpec(program="pfield"))
            # do what the message says
            src, dst = re.search(r"copy (\S+) to (\S+), then add the line", str(cm.exception)).groups()
            os.makedirs(os.path.dirname(dst))
            shutil.copy(src, dst)
            site = S.load_site("local")
            self.assertEqual(site.path, dst)
            with self.assertRaisesRegex(L.LaunchError, "demo programs: add the line"):   # copied, line not added yet
                J.start(site, J.JobSpec(program="pfield"))
            with open(dst) as f:
                text = f.read()
            with open(dst, "w") as f:
                f.write(text.replace("[site]\n", "[site]\nappspector = %s/co\n" % home))
            site = S.load_site("local")
            self.assertEqual(site.programs["pfield"].directory, home + "/co/apps/pfield")
            with self.assertRaisesRegex(L.LaunchError, r"\(built\?\)"):       # a checkout, not built
                J.start(site, J.JobSpec(program="pfield"))

    def test_manifest_in_the_package(self):
        with tempfile.TemporaryDirectory() as td:
            pkg = os.path.join(td, "lib", "appspector")
            os.makedirs(os.path.join(pkg, "manifests", "cfd2d"))
            shutil.copy(os.path.join(ROOT, "apps", "cfd2d", "params.json"), os.path.join(pkg, "manifests", "cfd2d"))
            with mock.patch.object(P, "PACKAGE_DIR", pkg), mock.patch.object(P, "REPO_ROOT", os.path.dirname(pkg)):
                self.assertEqual(P.find_manifest("cfd2d")["_path"],
                                 os.path.join(pkg, "manifests", "cfd2d", "params.json"))
                self.assertIsNone(P.find_manifest("no-such-program"))


if __name__ == "__main__":
    unittest.main()
