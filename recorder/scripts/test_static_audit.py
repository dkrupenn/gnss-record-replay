#!/usr/bin/env python3
"""
test_static_audit.py — whole-tree static checks for the bug CLASSES that have
actually cost bench time on this project.

Each test here exists because the corresponding mistake shipped once:

  argparse dest mismatch   `a.cold_start` when the dest was `cold`. pyflakes
                           cannot see attribute errors on a Namespace, so it
                           passed lint and crashed at runtime -- after the
                           35 s cold start, mid-measurement.
  grep -c || echo 0        `grep -c` prints "0" AND exits 1, so the fallback
                           appended a second line and `[ "$v" -gt 5 ]` died
                           with "integer expression expected".
  absolute home paths      hardcoded /Users/<name>/... made the tree
                           unmovable; the project has now been moved once.
  --help side effects       probing make_synthetic_gps.py with --help wrote a
                           48 MB capture into the current directory.
  unparseable shell        every .sh must survive `bash -n`.
  undefined names          pyflakes over every .py, ignoring only cosmetic
                           f-string and unused-import findings.
  Docs export damage      text pasted from Google Docs carries
                           vertical tabs and private-use glyphs that are
                           invisible in a diff. Two sat at the start of a
                           ``` fence, so the block stopped being code; others
                           collapsed a three-line wiring diagram onto one.
  unpasteable shell        every ```bash block in the docs must survive
                           `bash -n`.

Run:  python3 test_static_audit.py
"""

import ast
import importlib.util
import os
import re
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))

# In a checkout this file is <repo>/recorder/scripts/, and the audit covers the
# whole repository's docs. The same files are also kept in other layouts, so
# climb only through folder names that are recognised: climbing blindly would
# walk whatever else lives alongside the project -- on one machine 126
# unrelated markdown files.
DOC_ROOT = HERE
for _name in ("scripts", "recorder"):
    if os.path.basename(DOC_ROOT) != _name:
        break
    DOC_ROOT = os.path.dirname(DOC_ROOT)

PY = sorted(f for f in os.listdir(HERE) if f.endswith(".py"))
SH = sorted(f for f in os.listdir(HERE) if f.endswith(".sh"))

# Modules that import UHD and therefore only load under the MacPorts 3.10.
UHD_ONLY = {"b200_coherent.py", "port_check.py"}

# Scripts with no CLI of their own.
NO_CLI = {"corrections.py"}


def read(name):
    with open(os.path.join(HERE, name), encoding="utf-8") as f:
        return f.read()


class TestArgparseDests(unittest.TestCase):
    """Every `a.<attr>` must correspond to a real add_argument dest."""

    def _dests_and_uses(self, src):
        tree = ast.parse(src)
        dests, parsers = set(), set()
        for n in ast.walk(tree):
            if (isinstance(n, ast.Call)
                    and getattr(getattr(n, "func", None), "attr", "") == "add_argument"):
                d = None
                for kw in n.keywords:
                    if kw.arg == "dest" and isinstance(kw.value, ast.Constant):
                        d = kw.value.value
                if d is None:
                    for arg in n.args:
                        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                            if arg.value.startswith("--"):
                                d = arg.value[2:].replace("-", "_")
                            elif not arg.value.startswith("-"):
                                d = arg.value.replace("-", "_")
                        if d:
                            break
                if d:
                    dests.add(d)
            # subparsers store the chosen command under their own dest, and
            # set_defaults() injects attributes that no add_argument declares.
            if (isinstance(n, ast.Call)
                    and getattr(getattr(n, "func", None), "attr", "") == "add_subparsers"):
                for kw in n.keywords:
                    if kw.arg == "dest" and isinstance(kw.value, ast.Constant):
                        dests.add(kw.value.value)
            if (isinstance(n, ast.Call)
                    and getattr(getattr(n, "func", None), "attr", "") == "set_defaults"):
                for kw in n.keywords:
                    if kw.arg:
                        dests.add(kw.arg)
            # names assigned from parse_args() are the namespaces to check
            if isinstance(n, ast.Assign) and isinstance(n.value, ast.Call):
                if getattr(getattr(n.value, "func", None), "attr", "") == "parse_args":
                    for t in n.targets:
                        if isinstance(t, ast.Name):
                            parsers.add(t.id)
        uses = {}
        for n in ast.walk(tree):
            if (isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name)
                    and n.value.id in parsers):
                uses.setdefault(n.attr, n.lineno)
        return dests, parsers, uses

    def test_every_namespace_attribute_exists(self):
        problems = []
        for name in PY:
            dests, parsers, uses = self._dests_and_uses(read(name))
            if not parsers or not dests:
                continue
            for attr, line in sorted(uses.items()):
                if attr not in dests:
                    problems.append(f"{name}:{line} uses .{attr} "
                                    f"but no add_argument defines it")
        self.assertEqual(problems, [], "\n".join(problems))


class TestShellPitfalls(unittest.TestCase):
    def test_no_grep_c_with_echo_fallback(self):
        # grep -c already prints 0 on no match; `|| echo 0` yields "0\n0".
        bad = []
        for name in SH:
            for i, line in enumerate(read(name).splitlines(), 1):
                if re.search(r"grep\s+-c\w*.*\|\|\s*echo", line):
                    bad.append(f"{name}:{i}: {line.strip()}")
        self.assertEqual(bad, [], "\n".join(bad))

    def test_shell_scripts_parse(self):
        for name in SH:
            r = subprocess.run(["bash", "-n", os.path.join(HERE, name)],
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, f"{name}: {r.stderr}")

    def test_shell_scripts_are_self_locating(self):
        # A hardcoded project directory is what made the last move painful.
        for name in SH:
            src = read(name)
            if re.search(r'^\s*D=', src, re.M):
                self.assertIn("BASH_SOURCE", src,
                              f"{name}: D= must derive from BASH_SOURCE")

    def test_pkill_patterns_cannot_match_the_calling_shell(self):
        # `pkill -f some_script.sh` from inside a shell whose own command line
        # contains that string kills the caller. Observed exactly once.
        for name in SH:
            for i, line in enumerate(read(name).splitlines(), 1):
                m = re.search(r'pkill\s+(-\w+\s+)*-f\s+"?([^"\s]+)"?', line)
                if m and m.group(2).endswith(".sh"):
                    self.fail(f"{name}:{i} pkills a .sh pattern: {line.strip()}")


class TestNoAbsoluteHomePaths(unittest.TestCase):
    """No machine-specific home path may decide what the code DOES.

    Line scanning was not enough. The previous version skipped any line
    starting with a quote, meant to let docstrings through -- but a bare
    string literal in a list starts with a quote too, which is precisely how
    four hardcoded /Users/<name>/.pyenv/.../python3 interpreter candidates
    lived here undetected. Walk the AST instead: string literals that are not
    docstrings are code, and comments never reach the AST at all, so the
    doc-text exemption comes for free and cannot be abused.
    """

    PAT = re.compile(r"/Users/[A-Za-z0-9._-]+/")

    def _docstrings(self, tree):
        out = set()
        for n in ast.walk(tree):
            if isinstance(n, (ast.Module, ast.ClassDef,
                              ast.FunctionDef, ast.AsyncFunctionDef)):
                body = getattr(n, "body", None)
                if (body and isinstance(body[0], ast.Expr)
                        and isinstance(body[0].value, ast.Constant)
                        and isinstance(body[0].value.value, str)):
                    out.add(id(body[0].value))
        return out

    def test_no_hardcoded_user_home_in_python(self):
        problems = []
        for name in PY:
            tree = ast.parse(read(name))
            docs = self._docstrings(tree)
            for n in ast.walk(tree):
                if (isinstance(n, ast.Constant)
                        and isinstance(n.value, str)
                        and id(n) not in docs
                        and self.PAT.search(n.value)):
                    problems.append(f"{name}:{n.lineno}: {n.value[:70]}")
        self.assertEqual(problems, [], "\n".join(problems)
                         + "\n-> use sys.executable, or an env override "
                           "like UHD_PYTHON, not one machine's path")

    def test_no_hardcoded_user_home_in_shell(self):
        problems = []
        for name in SH:
            for i, line in enumerate(read(name).splitlines(), 1):
                stripped = line.strip()
                if not self.PAT.search(line) or stripped.startswith("#"):
                    continue
                if "echo " in line:
                    continue
                problems.append(f"{name}:{i}: {stripped[:80]}")
        self.assertEqual(problems, [], "\n".join(problems))


class TestHelpIsSafe(unittest.TestCase):
    """--help must print usage and write nothing."""

    def test_help_prints_usage_and_creates_no_files(self):
        problems = []
        for name in PY:
            if name.startswith("test_") or name in NO_CLI:
                continue
            interp = ("/opt/local/bin/python3.10" if name in UHD_ONLY
                      else sys.executable)
            if name in UHD_ONLY and not os.path.exists(interp):
                continue
            with tempfile.TemporaryDirectory() as d:
                r = subprocess.run([interp, os.path.join(HERE, name), "--help"],
                                   capture_output=True, text=True, cwd=d,
                                   timeout=120)
                out = (r.stdout or "") + (r.stderr or "")
                if "usage:" not in out:
                    problems.append(f"{name}: --help printed no usage: "
                                    f"{out.strip()[:70]}")
                left = os.listdir(d)
                if left:
                    problems.append(f"{name}: --help created {left}")
        self.assertEqual(problems, [], "\n".join(problems))


@unittest.skipUnless(importlib.util.find_spec("pyflakes"), "pyflakes not installed")
class TestPyflakes(unittest.TestCase):
    def test_no_undefined_names_or_unused_locals(self):
        r = subprocess.run([sys.executable, "-m", "pyflakes"] + PY,
                           capture_output=True, text=True, cwd=HERE)
        noise = ("f-string is missing placeholders", "imported but unused")
        real = [ln for ln in (r.stdout + r.stderr).splitlines()
                if ln.strip() and not any(n in ln for n in noise)]
        self.assertEqual(real, [], "\n".join(real))


class TestCompiles(unittest.TestCase):
    def test_every_python_file_compiles(self):
        for name in PY:
            src = read(name)
            try:
                compile(src, name, "exec")
            except SyntaxError as e:
                self.fail(f"{name}: {e}")


class TestDocsArePastable(unittest.TestCase):
    """Text pasted from Google Docs smuggles in characters that are invisible
    in a diff and break the thing the docs are for."""

    # U+0B vertical tab is how Docs encodes a line break inside a paragraph:
    # it collapses three wiring lines onto one. U+E907 is a private-use glyph
    # from a Docs font; two of them landed at the start of a ``` fence, which
    # stops the block rendering as code at all.
    BAD = {0x0B: "vertical tab", 0x200B: "zero-width space",
           0xFEFF: "byte-order mark", 0x2060: "word joiner"}

    def _docs(self):
        root = DOC_ROOT
        for d, _, files in os.walk(root):
            if ".git" in d.split(os.sep):
                continue
            for f in sorted(files):
                if f.endswith(".md"):
                    yield os.path.join(d, f)

    def test_no_invisible_characters(self):
        problems = []
        for path in self._docs():
            with open(path, encoding="utf-8") as fh:
                for lineno, line in enumerate(fh, 1):
                    for ch in line:
                        o = ord(ch)
                        what = self.BAD.get(o)
                        if what is None and 0xE000 <= o <= 0xF8FF:
                            what = "private-use character"
                        if what:
                            rel = os.path.relpath(path, DOC_ROOT)
                            problems.append(f"{rel}:{lineno}: U+{o:04X} {what}")
        self.assertEqual([], problems[:20],
                         "invisible characters from a Docs export")

    def test_code_fences_balanced(self):
        for path in self._docs():
            with open(path, encoding="utf-8") as fh:
                n = sum(1 for line in fh if line.startswith("```"))
            rel = os.path.relpath(path, DOC_ROOT)
            self.assertEqual(0, n % 2,
                             f"{rel}: {n} fence lines — one block never closes,"
                             " so everything after it renders wrong")

    def test_shell_blocks_parse(self):
        """Every ```bash block must survive `bash -n`. A command nobody can
        paste is worse than no command, because it looks usable."""
        problems = []
        for path in self._docs():
            with open(path, encoding="utf-8") as fh:
                lines = fh.read().split("\n")
            fences = [i for i, l in enumerate(lines) if l.startswith("```")]
            rel = os.path.relpath(path, DOC_ROOT)
            for a, b in zip(fences[0::2], fences[1::2]):
                if not lines[a].startswith("```bash"):
                    continue
                body = "\n".join(lines[a + 1:b])
                with tempfile.NamedTemporaryFile("w", suffix=".sh",
                                                 delete=False) as fh:
                    fh.write(body + "\n")
                    tmp = fh.name
                try:
                    r = subprocess.run(["bash", "-n", tmp],
                                       capture_output=True, text=True)
                    if r.returncode != 0:
                        err = r.stderr.strip().splitlines()[:1]
                        problems.append(f"{rel}:{a + 1}: {err}")
                finally:
                    os.unlink(tmp)
        self.assertEqual([], problems, "unpasteable shell in the docs")

    def test_relative_links_resolve(self):
        """A moved file or renamed heading leaves links that only fail once
        somebody clicks them."""
        def anchors(path):
            with open(path, encoding="utf-8") as fh:
                heads = re.findall(r"^#+ +(.+?) *$", fh.read(), re.M)
            return {re.sub(r"[^\w\- ]", "", h.lower()).replace(" ", "-")
                    for h in heads}
        problems = []
        for path in self._docs():
            with open(path, encoding="utf-8") as fh:
                links = re.findall(r"\]\(([^)\s]+)\)", fh.read())
            rel = os.path.relpath(path, DOC_ROOT)
            for link in links:
                if re.match(r"[a-z]+:", link):
                    continue
                target, _, frag = link.partition("#")
                full = os.path.normpath(os.path.join(os.path.dirname(path),
                                                     target)) if target else path
                if not os.path.exists(full):
                    problems.append(f"{rel}: {link} (no such file)")
                elif frag and full.endswith(".md") and frag not in anchors(full):
                    problems.append(f"{rel}: {link} (no such heading)")
        self.assertEqual([], problems, "broken links in the docs")

    def test_no_empty_code_blocks(self):
        problems = []
        for path in self._docs():
            with open(path, encoding="utf-8") as fh:
                lines = fh.read().split("\n")
            fences = [i for i, l in enumerate(lines) if l.startswith("```")]
            rel = os.path.relpath(path, DOC_ROOT)
            for a, b in zip(fences[0::2], fences[1::2]):
                if not [l for l in lines[a + 1:b] if l.strip()]:
                    problems.append(f"{rel}:{a + 1}")
        self.assertEqual([], problems, "empty code blocks render as grey boxes")


if __name__ == "__main__":
    unittest.main(verbosity=2)
