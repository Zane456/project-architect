#!/usr/bin/env python3
"""Unit tests for scripts/pa_scan.py.

Run: python3 -m unittest discover -s <repo>/tests -p "test_scan.py"

Every test works in a temporary directory and points HOME at a directory
inside it, so no file of the real home directory is ever read.
"""
import builtins
import hashlib
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unicodedata
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
SCRIPTS = REPO / "scripts"
SCAN = str(SCRIPTS / "pa_scan.py")
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import windows_help  # noqa: E402,F401
sys.dont_write_bytecode = True

import pa_common as pc  # noqa: E402
import pa_scan as ps  # noqa: E402

_WORK = REPO / "fixtures" / "work"
WORK_BASE = str(_WORK / "scan-tests") if _WORK.is_dir() else None
REAL_HOME = os.path.expanduser("~")
DAY = 86400


def put(root, rel, data="", age_days=None):
    """Create a file (str -> UTF-8) with parent dirs; optionally back-date it."""
    p = os.path.join(str(root), *rel.split("/"))
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb") as f:
        f.write(data if isinstance(data, bytes) else data.encode("utf-8"))
    if age_days is not None:
        t = time.time() - age_days * DAY
        os.utime(p, (t, t))
    return p


def md(text):
    return textwrap.dedent(text).lstrip("\n")


def snapshot(root):
    """Everything under ``root``: type, size, mtime, content hash or link text."""
    out = {}
    for dirpath, dirnames, filenames in os.walk(root):
        for n in dirnames + filenames:
            p = os.path.join(dirpath, n)
            st = os.lstat(p)
            rel = os.path.relpath(p, root)
            if os.path.islink(p):
                out[rel] = ("link", os.readlink(p))
            elif os.path.isdir(p):
                out[rel] = ("dir", st.st_mtime_ns)
            else:
                with open(p, "rb") as f:
                    out[rel] = ("file", st.st_size, st.st_mtime_ns,
                                hashlib.sha1(f.read()).hexdigest())
    return out


class ScanCase(unittest.TestCase):
    def setUp(self):
        if WORK_BASE:
            os.makedirs(WORK_BASE, exist_ok=True)
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="t-", dir=WORK_BASE))
        os.mkdir(os.path.join(self.tmp, ".git"))  # ends the search for an enclosing project here
        # a project folder with a space and CJK in its name
        self.root = os.path.join(self.tmp, "my 项目 folder")
        os.makedirs(self.root)
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(self.home)
        self._env = dict((k, os.environ.get(k)) for k in ("HOME", "USERPROFILE", pc.STATE_DIR_ENV))
        os.environ["HOME"] = os.environ["USERPROFILE"] = self.home
        os.environ.pop(pc.STATE_DIR_ENV, None)

    def tearDown(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)
        if WORK_BASE:
            try:
                os.rmdir(WORK_BASE)
            except OSError:
                pass

    def put(self, rel, data="", age_days=None):
        return put(self.root, rel, data, age_days)

    def scan(self, **kw):
        kw.setdefault("external_ref_globs", [])
        r = ps.scan(self.root, **kw)
        # these projects are all named the old way; claude-name is tested in test_agents_name.py
        r["findings"] = [f for f in r["findings"] if f["type"] != "claude-name"]
        return r

    def found(self, result, ftype):
        return [f for f in result["findings"] if f["type"] == ftype]

    def paths(self, result, ftype):
        return sorted(f["path"] for f in self.found(result, ftype))

    def cli(self, *args):
        env = dict(os.environ, HOME=self.home, USERPROFILE=self.home)
        return subprocess.run([sys.executable, "-B", SCAN] + list(args), env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              universal_newlines=True)


# ---------------------------------------------------------- output and CLI

class OutputTests(ScanCase):
    def test_empty_folder_reports_only_the_missing_entry_file(self):
        r = self.scan()
        self.assertEqual([f["type"] for f in r["findings"]], ["no-entry-file"])
        self.assertEqual(r["findings"][0]["id"], "F1")
        self.assertEqual(r["findings"][0]["path"], "AGENTS.md")
        self.assertEqual(r["rule_files"], [])
        self.assertEqual(r["entries"], [])
        self.assertEqual(r["symlinks"], [])
        self.assertEqual(r["inbound"], [])

    def test_shape_of_the_result(self):
        self.put("CLAUDE.md", "# P\n\nSee `notes/` and `docs/old.md`.\n")
        self.put("notes/a.md", "a")
        self.put("notes/b.md", "b")
        r = self.scan()
        self.assertEqual(sorted(r), ["entries", "findings", "fingerprint", "inbound", "root",
                                     "rule_files", "symlinks", "warnings"])
        self.assertEqual(r["root"], self.root)
        self.assertRegex(r["fingerprint"], r"^[0-9a-f]{40}$")
        self.assertEqual(r["fingerprint"], pc.fingerprint(self.root))
        rf = r["rule_files"][0]
        self.assertEqual((rf["path"], rf["lines"], rf["always_on"], rf["resolved"]),
                         ("CLAUDE.md", 3, True, "CLAUDE.md"))
        ents = dict((e["path"], e) for e in r["entries"])
        self.assertEqual(ents["notes"]["type"], "dir")
        self.assertEqual(ents["notes"]["files"], 2)
        self.assertRegex(ents["notes"]["newest"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d$")
        self.assertEqual(ents["CLAUDE.md"]["type"], "file")
        f = self.found(r, "dead-pointer")[0]
        self.assertEqual((f["id"], f["path"], f["rule_file"], f["line"]),
                         ("F1", "docs/old.md", "CLAUDE.md", 3))
        self.assertTrue(f["detail"])
        self.assertEqual(f["token"], "docs/old.md")

    def test_ids_are_sequential_and_ordered_by_type_and_stable(self):
        self.put("CLAUDE.md", "# P\n\n`zz/gone.md` `aa/gone.md` and `kept/`\n" + "x\n" * 220)
        self.put("kept/plan v1.md")
        self.put("kept/plan v2.md")
        self.put("loose.txt")
        os.symlink("nowhere", os.path.join(self.root, "kept", "dangling"))
        a = self.scan()
        b = self.scan()
        self.assertEqual(json.dumps(a, sort_keys=True), json.dumps(b, sort_keys=True))
        self.assertEqual([f["id"] for f in a["findings"]],
                         ["F%d" % (i + 1) for i in range(len(a["findings"]))])
        order = [ps.FINDING_TYPES.index(f["type"]) for f in a["findings"]]
        self.assertEqual(order, sorted(order))
        self.assertEqual([f["path"] for f in a["findings"][:2]], ["aa/gone.md", "zz/gone.md"])
        self.assertEqual(set(f["type"] for f in a["findings"]),
                         set(["dead-pointer", "unmapped", "always-on-long", "parallel-versions",
                              "broken-symlink", "no-check"]))

    def test_cli_prints_json_and_help_is_generic(self):
        self.put("CLAUDE.md", "# P\n`gone/x.md`\n")
        p = self.cli("--root", self.root, "--external-ref-glob", "")
        self.assertEqual(p.returncode, 0, p.stderr)
        doc = json.loads(p.stdout)
        self.assertEqual([f["type"] for f in doc["findings"]],
                         ["dead-pointer", "no-check", "claude-name"])
        h = self.cli("--help")
        self.assertEqual(h.returncode, 0)
        for flag in ("--root", "--rule-file", "--json", "--fingerprint-only"):
            self.assertIn(flag, h.stdout)

    def test_cli_json_option_writes_the_file_and_prints_a_summary(self):
        self.put("CLAUDE.md", "# P\n`gone/x.md`\n")
        out = os.path.join(self.tmp, "out dir", "scan.json")
        p = self.cli("--root", self.root, "--json", out, "--external-ref-glob", "")
        self.assertEqual(p.returncode, 0, p.stderr)
        summary = json.loads(p.stdout)
        self.assertEqual(summary["by_type"], {"dead-pointer": 1, "no-check": 1, "claude-name": 1})
        self.assertEqual(summary["json"], out)
        with open(out, encoding="utf-8") as f:
            doc = json.load(f)
        self.assertEqual(doc["fingerprint"], summary["fingerprint"])
        self.assertEqual(len(doc["findings"]), 3)      # the dead pointer and no-check

    def test_fingerprint_only_prints_only_the_fingerprint(self):
        self.put("CLAUDE.md", "# P\n`gone/x.md`\n")
        p = self.cli("--root", self.root, "--fingerprint-only")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout, pc.fingerprint(self.root) + "\n")

    def test_bad_root_and_bad_config_exit_without_a_traceback(self):
        p = self.cli("--root", os.path.join(self.tmp, "missing"))
        self.assertEqual(p.returncode, 2)
        self.assertNotIn("Traceback", p.stderr)
        # a config that parses but has the wrong shape must not kill the run silently
        self.put(".claude/project-architect/config.json", '{"stale_days": "soon"}')
        for extra in ([], ["--fingerprint-only"]):
            p = self.cli("--root", self.root, *extra)
            self.assertEqual(p.returncode, 4, p.stderr)
            self.assertIn("stale_days", p.stderr)
            self.assertNotIn("Traceback", p.stderr)
            self.assertEqual(p.stdout, "")

    def test_scan_changes_nothing_not_even_the_state_directory(self):
        self.put("CLAUDE.md", md("""
            # P
            <!-- pa:memory -->
            | Kind | File | When |
            |---|---|---|
            | status | `STATUS.md` | x |
            | inbox | `inbox/` | x |
            """))
        self.put("inbox/a.txt", "a")
        self.put("work/b v1.txt", "b")
        self.put("work/b v2.txt", "b")
        os.symlink("work", os.path.join(self.root, "w"))
        before = snapshot(self.tmp)
        self.scan()
        self.assertEqual(self.cli("--root", self.root, "--external-ref-glob", "").returncode, 0)
        self.assertEqual(self.cli("--root", self.root, "--fingerprint-only").returncode, 0)
        self.assertEqual(snapshot(self.tmp), before)
        self.assertFalse(os.path.exists(os.path.join(self.root, ".claude")))

    def test_scan_function_options(self):
        self.put("CLAUDE.md", "# P\n")
        self.put("extra/rules.md", "`lost/file.md`\n")
        r = self.scan(rule_files=["extra/rules.md", "no/such.md"], inbound=False)
        self.assertEqual([x["path"] for x in r["rule_files"]], ["CLAUDE.md", "extra/rules.md"])
        self.assertEqual(self.paths(r, "dead-pointer"), ["lost/file.md"])
        self.assertEqual(self.found(r, "dead-pointer")[0]["rule_file"], "extra/rules.md")
        self.assertEqual(len(r["warnings"]), 1)
        self.assertIn("no/such.md", r["warnings"][0])
        with self.assertRaises(NotADirectoryError):
            ps.scan(os.path.join(self.tmp, "missing"))

    def test_output_is_utf8_whatever_the_terminal_encoding(self):
        self.put("CLAUDE.md", "# P\n`笔记/缺.md`\n")
        self.put("笔记/有.md")
        env = dict(os.environ, HOME=self.home, USERPROFILE=self.home, PYTHONIOENCODING="ascii", LC_ALL="C", LANG="C")
        p = subprocess.run([sys.executable, "-B", SCAN, "--root", self.root, "--no-inbound"],
                           env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(p.returncode, 0, p.stderr)
        doc = json.loads(p.stdout.decode("utf-8"))
        self.assertEqual([(f["type"], f["path"]) for f in doc["findings"]],
                         [("dead-pointer", "笔记/缺.md"), ("no-check", "CLAUDE.md"),
                          ("claude-name", "CLAUDE.md")])

    def test_json_file_that_cannot_be_written(self):
        self.put("CLAUDE.md", "# P\n")
        blocker = put(self.tmp, "blocker", "a file, not a directory")
        p = self.cli("--root", self.root, "--no-inbound", "--json",
                     os.path.join(blocker, "scan.json"))
        self.assertEqual(p.returncode, 2)
        self.assertNotIn("Traceback", p.stderr)

    def test_warnings_for_markers_the_scanner_cannot_use(self):
        self.put("CLAUDE.md", md("""
            # P

            <!-- pa:redlines -->
            - never delete

            <!-- pa:landing -->
            ## Where things go
            Everything goes somewhere.

            <!-- pa:memory -->
            - status in `STATUS.md`

            <!-- pa:authority -->
            """))
        w = self.scan()["warnings"]
        self.assertEqual(len(w), 3, w)
        self.assertIn("CLAUDE.md:3", w[0])
        self.assertIn("pa:redlines", w[0])
        self.assertIn("CLAUDE.md:6", w[1])
        self.assertIn("pa:memory", w[2])

    def test_root_inside_a_larger_project_is_a_warning(self):
        sub = os.path.join(self.root, "papers", "thesis")
        os.makedirs(sub)
        def lies_inside(root):
            return [w for w in ps.scan(root)["warnings"] if "this root lies inside" in w]
        self.assertEqual(lies_inside(sub), [])        # no parent has rules
        for d in (self.root, os.path.join(self.root, "papers")):
            with open(os.path.join(d, "CLAUDE.md"), "w") as f:
                f.write("# rules\n")
        self.assertEqual(ps.enclosing_projects(sub), [os.path.join(self.root, "papers"), self.root])
        self.assertEqual(len(lies_inside(sub)), 1)
        self.assertEqual(lies_inside(self.root), [])
        os.mkdir(os.path.join(sub, ".git"))           # a repository of its own is its own project
        self.assertEqual(lies_inside(sub), [])

    def test_unreadable_entry_file_is_a_warning_not_silence(self):
        self.put("CLAUDE.md", b"# P\n\x00\x00\x00binary\x00")
        self.put("a/b.txt")
        r = self.scan()
        self.assertEqual(r["rule_files"], [])
        self.assertEqual(r["findings"], [])
        self.assertEqual(len(r["warnings"]), 1)
        self.assertIn("CLAUDE.md", r["warnings"][0])

    def test_cli_rule_file_option(self):
        self.put("CLAUDE.md", "# P\n`extra/`\n")
        self.put("extra/rules.md", "`lost/file.md`\n")
        p = self.cli("--root", self.root, "--rule-file", "extra/rules.md", "--no-inbound")
        doc = json.loads(p.stdout)
        # lost/file.md from the extra rule file; CLAUDE.md is the no-check finding
        self.assertEqual([(f["type"], f["path"]) for f in doc["findings"]],
                         [("dead-pointer", "lost/file.md"), ("no-check", "CLAUDE.md"),
                          ("claude-name", "CLAUDE.md")])


# ------------------------------------------------- entry file and symlinks

class EntryTests(ScanCase):
    def test_rule_file_behind_a_symlink_is_reported_once_under_its_real_path(self):
        self.put("AGENTS.md", "# P\n`src/`\n")
        os.symlink("AGENTS.md", os.path.join(self.root, "CLAUDE.md"))
        self.put("src/a.py")
        r = self.scan()
        self.assertEqual(len(r["rule_files"]), 1)
        rf = r["rule_files"][0]
        self.assertEqual((rf["path"], rf["resolved"], rf["aliases"]),
                         ("AGENTS.md", "AGENTS.md", ["CLAUDE.md"]))
        # neither name is unmapped; the real file is the one reported
        self.assertEqual([(f["type"], f["path"]) for f in r["findings"]],
                         [("no-check", "AGENTS.md")])
        link = [s for s in r["symlinks"] if s["path"] == "CLAUDE.md"][0]
        self.assertEqual(link, {"path": "CLAUDE.md", "target": "AGENTS.md",
                                "inside_root": True, "broken": False})

    def test_link_in_the_other_direction(self):
        self.put("CLAUDE.md", "# P\n")
        os.symlink("CLAUDE.md", os.path.join(self.root, "AGENTS.md"))
        r = self.scan()
        self.assertEqual([(x["path"], x["aliases"]) for x in r["rule_files"]],
                         [("CLAUDE.md", ["AGENTS.md"])])
        self.assertEqual([f["type"] for f in r["findings"]], ["no-check"])          # neither name is unmapped; no-check: no pa:check list

    def test_agents_only_project_has_an_entry_file(self):
        self.put("AGENTS.md", "# P\n`gone/x.md`\n")
        r = self.scan()
        self.assertEqual(self.found(r, "no-entry-file"), [])
        self.assertEqual([x["path"] for x in r["rule_files"]], ["AGENTS.md"])
        self.assertEqual(self.paths(r, "dead-pointer"), ["gone/x.md"])

    def test_entry_names_that_lead_nowhere_do_not_count(self):
        os.symlink("AGENTS.md", os.path.join(self.root, "CLAUDE.md"))     # dangling
        os.makedirs(os.path.join(self.root, "AGENTS.md"))                 # a directory
        self.put("notes/a.md")
        r = self.scan()
        self.assertEqual(self.paths(r, "no-entry-file"), ["AGENTS.md"])
        self.assertEqual(self.paths(r, "broken-symlink"), [])             # it points at the directory
        os.rmdir(os.path.join(self.root, "AGENTS.md"))
        r = self.scan()
        self.assertEqual(self.paths(r, "no-entry-file"), ["AGENTS.md"])
        self.assertEqual(self.paths(r, "broken-symlink"), ["CLAUDE.md"])

    def test_dot_claude_entry_file_counts_as_the_entry(self):
        self.put(".claude/CLAUDE.md", "# P\n")
        r = self.scan()
        self.assertEqual(self.found(r, "no-entry-file"), [])
        self.assertEqual(r["rule_files"][0]["path"], ".claude/CLAUDE.md")

    def test_folder_with_files_and_no_rules_gets_one_finding_not_one_per_entry(self):
        self.put("a.txt")
        self.put("b/c.txt")
        r = self.scan()
        self.assertEqual([f["type"] for f in r["findings"]], ["no-entry-file"])
        self.assertIn("2 top-level", r["findings"][0]["detail"])

    def test_symlinks_are_listed_and_broken_ones_reported(self):
        self.put("CLAUDE.md", "# P\n`real.txt` `good` `bad` `out` `loop`\n")
        self.put("real.txt")
        outside = put(self.tmp, "elsewhere/o.txt")
        os.symlink("real.txt", os.path.join(self.root, "good"))
        os.symlink("missing.txt", os.path.join(self.root, "bad"))
        os.symlink(outside, os.path.join(self.root, "out"))
        os.symlink("loop", os.path.join(self.root, "loop"))
        r = self.scan()
        links = dict((s["path"], s) for s in r["symlinks"])
        self.assertEqual(sorted(links), ["bad", "good", "loop", "out"])
        self.assertEqual((links["good"]["inside_root"], links["good"]["broken"]), (True, False))
        self.assertEqual((links["bad"]["target"], links["bad"]["broken"]), ("missing.txt", True))
        self.assertEqual((links["out"]["inside_root"], links["out"]["broken"]), (False, False))
        self.assertEqual(self.paths(r, "broken-symlink"), ["bad", "loop"])
        self.assertIn("missing.txt", self.found(r, "broken-symlink")[0]["detail"])
        self.assertEqual(self.found(r, "dead-pointer"), [])   # a dangling link still exists


# ------------------------------------------------------------ dead pointers

class DeadPointerTests(ScanCase):
    def test_token_kinds_and_what_is_never_checked(self):
        self.put("CLAUDE.md", md("""
            # P
            - `docs/guide.md` is there
            - `docs/old.md` is gone
            - [a link](notes/missing.md) and [encoded](my%20file.md) and [web](https://x.org/a.md)
            - @STATUS.md
            - prose about @scope/pkg and mail to a@b.co
            - `https://example.com/a.md` `~/x/y.md` `/abs/else/z.md` `../outside/q.md`
            - `*.pdf` `docs/*.md` `<name>.md` `[id].md` `.pdf` `payload.parts` `and/or`
            - `.git/config` `node_modules/x/y.js` `.claude/project-architect/last-report.md`
            """))
        self.put("docs/guide.md")
        self.put("my file.md")
        r = self.scan()
        got = [(f["path"], f["line"]) for f in self.found(r, "dead-pointer")]
        self.assertEqual(got, [("STATUS.md", 5), ("docs/old.md", 3), ("notes/missing.md", 4)])

    def test_resolution_root_then_rule_file_directory_then_suffix(self):
        self.put("CLAUDE.md", md("""
            # P
            - `top/a.txt` resolves from the root
            - `MATLAB/plots` and `protocols.md` are named relative to a unit
            - `plots/fig.png` too, `twice.md` exists in two places
            - `plots/nope.png` and `MATLAB/none` exist nowhere
            """))
        self.put("top/a.txt")
        self.put("units/u1/MATLAB/plots/fig.png")
        self.put("units/u1/twice.md")
        self.put("units/u2/twice.md")
        self.put(".claude/references/protocols.md", "plain\n")
        self.put("units/u1/CLAUDE.md", md("""
            # u1
            - `MATLAB/plots/` and `data/x.csv` are mine
            - `../u2/twice.md` is my neighbour's, `../u3/none.md` is not there
            - `top/a.txt` is the root's
            - `data/y.csv` is missing
            """))
        self.put("units/u1/data/x.csv")
        r = self.scan()
        got = [(f["rule_file"], f["path"], f["line"]) for f in self.found(r, "dead-pointer")]
        self.assertEqual(got, [
            ("CLAUDE.md", "MATLAB/none", 5),
            ("CLAUDE.md", "plots/nope.png", 5),
            ("units/u1/CLAUDE.md", "units/u1/data/y.csv", 5),
            ("units/u1/CLAUDE.md", "units/u3/none.md", 3),
        ])
        self.assertEqual(self.found(r, "dead-pointer")[0]["token"], "MATLAB/none")

    def test_marked_tree_in_a_code_block_uses_its_own_nesting(self):
        self.put("CLAUDE.md", md("""
            # P

            <!-- pa:tree -->
            ```
            project/
            ├── CLAUDE.md          ← this file
            ├── src/
            │   ├── main.py        # entry
            │   └── gone.py
            ├── <topic>/
            │   └── notes.md
            ├── data/
            │   └── raw/
            └── docs/
            ```
            """))
        self.put("src/main.py")
        self.put("data/raw/x.csv")
        self.put("extra/y.txt")
        r = self.scan()
        got = [(f["path"], f["line"]) for f in self.found(r, "dead-pointer")]
        self.assertEqual(got, [("docs", 14), ("src/gone.py", 9)])
        self.assertEqual(self.paths(r, "unmapped"), ["extra"])

    def test_unmarked_tree_drawing_is_checked_too(self):
        self.put("CLAUDE.md", md("""
            # P

            ```
            project/
            ├── src/
            │   ├── main.py
            │   └── gone.py
            ├── tools             ← a group of things, not a folder
            ├── <topic>/
            │   └── gone-too.md
            └── lost/
            ```

            ```bash
            cat src/never.py | grep x
            ```
            """))
        self.put("src/main.py")
        r = self.scan()
        # Without a pa:tree marker, tree drawing entries are not existence-checked,
        # but the drawing still serves as the map for unmapped checks.
        self.assertEqual(self.found(r, "dead-pointer"), [])
        self.assertEqual(self.found(r, "unresolved-mention"), [])
        self.assertEqual(self.found(r, "unmapped"), [])
        self.put("extra/x.txt")
        self.assertEqual(self.paths(self.scan(), "unmapped"), ["extra"])

    def test_absolute_paths_inside_the_project_are_checked(self):
        self.put("CLAUDE.md", "# P\n`%s/docs/guide.md`\n`%s/docs/gone.md`\n`/other/place/x.md`\n"
                 % (self.root, self.root))
        self.put("docs/guide.md")
        r = self.scan()
        got = [(f["path"], f["line"]) for f in self.found(r, "dead-pointer")]
        self.assertEqual(got, [("docs/gone.md", 3)])

    def test_strings_that_are_not_pointers_are_left_alone(self):
        self.put("CLAUDE.md", md("""
            # P
            - ~~`old/place/`~~ moved out last year
            - the node returns `textPlain/textHtml` empty
            - the book lives in `/elsewhere/kb/`: read `figures/figA.png` there
            - name each file by its key, e.g. `smith2020.pdf` with `smith2020.md`
            - 文件名 = citekey(如 `wang2021.pdf`)
            - slow runs must load the `_SS2.mat` files
            - style rules: `writer references/style.md`
            - but `docs/missing.md` really is gone
            """))
        self.put("data/run_SS2.mat", b"\x00\x01")
        self.put("skills/writer/references/style.md")
        self.put("docs/here.md")
        r = self.scan()
        self.assertEqual([(f["path"], f["line"]) for f in self.found(r, "dead-pointer")],
                         [("docs/missing.md", 9)])

    def test_struck_out_paths_gone_from_disk_are_reported_as_history(self):
        self.put("CLAUDE.md", md("""
            # P
            - ~~`old/place/`~~ moved out last year
            - ~~`kept/`~~ retired but still here
            - ~~`gone.md`~~ a bare name may live elsewhere
            - now `tools/run.sh`; ~~`tools/run.sh` was in `bin/`~~
            - ~~`lib/`~~ now `lib`
            """))
        self.put("kept/a.txt")
        r = self.scan()
        self.assertEqual(sorted((f["path"], f["line"]) for f in self.found(r, "struck-path")),
                         [("bin", 5), ("old/place", 2)])
        self.assertEqual([(f["path"], f["line"]) for f in self.found(r, "dead-pointer")],
                         [("lib", 6), ("tools/run.sh", 5)])     # named unstruck too: live pointers

    def test_two_part_names_are_dead_when_the_first_part_is_on_disk(self):
        self.put("CLAUDE.md", "# P\n`MATLAB/plots` and `optionA/optionB`\n")
        self.put("MATLAB/a.m")
        r = self.scan()
        self.assertEqual(self.paths(r, "dead-pointer"), ["MATLAB/plots"])

    def test_name_spelled_differently_from_disk_normalisation(self):
        nfd = unicodedata.normalize("NFD", "café")
        self.put(nfd + "/menu.md")
        self.put("CLAUDE.md", "# P\n`%s/menu.md`\n" % unicodedata.normalize("NFC", "café"))
        r = self.scan()
        self.assertEqual([f["type"] for f in r["findings"]], ["no-check"])          # no-check: the entry file has no pa:check list

    def test_rule_files_under_dot_directories_are_read_through_pa_rules(self):
        self.put("CLAUDE.md", md("""
            # P
            `tools/`

            <!-- pa:rules -->
            - `.claude/references/protocols.md`
            """))
        self.put(".claude/references/protocols.md", "# Protocols\n- run `tools/gone.py`\n"
                                                    "- or `tools/here.py`\n- `../sibling/x.md`\n")
        self.put("tools/here.py")
        r = self.scan()
        self.assertEqual([x["path"] for x in r["rule_files"]],
                         ["CLAUDE.md", ".claude/references/protocols.md"])
        got = [(f["rule_file"], f["path"], f["line"]) for f in self.found(r, "dead-pointer")]
        self.assertEqual(got, [(".claude/references/protocols.md", "tools/gone.py", 2)])

    def test_bare_file_name_outside_markers_is_unresolved_mention(self):
        self.put("CLAUDE.md", md("""
            # P
            - 不要用 `save_old_figs.m`（已删）
            - 参考全局记忆 `principles-of-good-writing-handbook.md`
            - 存在的同名文件 `here.md` 不报警
            - 有目录部分 `docs/missing.md` 和 `missing_dir/` 和 `./rel_gone.md`
            - [link](gone_link.md)
            - @gone_import.md

            <!-- pa:tree -->
            - `missing_tree` — not on disk

            <!-- pa:landing -->
            | What | Pattern | Where |
            |---|---|---|
            | notes | `*.note` | `missing_land` |

            <!-- pa:memory -->
            | Kind | File | When |
            |---|---|---|
            | status | `STATUS.md` | x |

            <!-- pa:archive -->
            - `missing_arch`

            <!-- pa:rules -->
            - `missing_rule.md`
            """))
        self.put("sub/here.md", "ok\n")
        r = self.scan()
        self.assertEqual(
            [(f["path"], f["line"]) for f in self.found(r, "unresolved-mention")],
            [("principles-of-good-writing-handbook.md", 3), ("save_old_figs.m", 2)],
        )
        self.assertEqual(
            [(f["path"], f["line"]) for f in self.found(r, "dead-pointer")],
            [
                ("docs/missing.md", 5),
                ("gone_import.md", 7),
                ("gone_link.md", 6),
                ("missing_arch", 23),
                ("missing_dir", 5),
                ("missing_land", 15),
                ("missing_rule.md", 26),
                ("missing_tree", 10),
                ("rel_gone.md", 5),
            ],
        )
        self.assertEqual(self.paths(r, "missing-memory-file"), ["STATUS.md"])
        types = [f["type"] for f in r["findings"]]
        self.assertLess(types.index("dead-pointer"), types.index("unresolved-mention"))
        self.assertLess(types.index("unresolved-mention"), types.index("unmapped"))



class NeedsPathTests(ScanCase):
    def test_bare_name_found_once_elsewhere(self):
        self.put("CLAUDE.md", "# P\n\nRun `run.sh` daily; see `NOTES.md` and `twin.py`.\n")
        self.put("scripts/run.sh", "echo\n")
        self.put("NOTES.md", "n\n")
        self.put("a/twin.py", "")
        self.put("b/twin.py", "")
        r = self.scan()
        f = self.found(r, "needs-path")
        self.assertEqual([(x["path"], x["rule_file"], x["token"]) for x in f],
                         [("scripts/run.sh", "CLAUDE.md", "run.sh")])
        self.assertEqual(self.found(r, "dead-pointer"), [])

    def test_name_beside_a_nested_rule_file_is_fine(self):
        self.put("CLAUDE.md", "# P\n")
        self.put("tool/CLAUDE.md", "# T\n\nEdit `main.py`.\n")
        self.put("tool/main.py", "")
        self.assertEqual(self.found(self.scan(), "needs-path"), [])

    def test_dry_run_dead_pointer_check_still_works(self):
        import pa_apply
        self.put("CLAUDE.md", "# P\n\nRun `run.sh`; `gone/x.md`.\n")
        self.put("scripts/run.sh", "")
        dead = pa_apply._dry_dead_pointers(self.root, pa_apply.Disk(self.root), {}, [])
        self.assertEqual([f["token"] for f in dead], ["gone/x.md"])


class NotKeptTests(ScanCase):
    def log(self, days_ago, n=3, fmt="- %s did a thing"):
        day = lambda k: time.strftime("%Y-%m-%d", time.localtime(time.time() - k * DAY))
        return "# Log\n\n" + "".join(fmt % day(days_ago + i) + "\n" for i in range(n))

    def test_pointed_record_behind_the_work(self):
        self.put("CLAUDE.md", "# P\n\nDecisions go to `notes/log.md` (a hook writes it).\n")
        self.put("notes/log.md", self.log(90), age_days=90)
        self.put("src/main.py", "x\n", age_days=1)
        f = self.found(self.scan(), "not-kept")
        self.assertEqual([(x["path"], x["rule_file"], x["newest"]) for x in f],
                         [("notes/log.md", "CLAUDE.md", "src/main.py")])

    def test_labelled_entries_count(self):
        self.put("CLAUDE.md", "# P\n\nSee `log.md`.\n")
        self.put("log.md", self.log(60, fmt="- 日期: %s\n  text"), age_days=60)
        self.put("a.py", "", age_days=0)
        self.assertEqual(self.paths(self.scan(), "not-kept"), ["log.md"])

    def test_not_a_record_or_kept_up(self):
        self.put("CLAUDE.md", "# P\n\nSee `spec.md`, `few.md`, `log.md`.\n")
        self.put("spec.md", self.log(90, fmt="## 4. Prototype (%s decided)"), age_days=90)
        self.put("few.md", self.log(90, n=2), age_days=90)
        self.put("log.md", self.log(10), age_days=10)
        self.put("a.py", "", age_days=0)
        self.assertEqual(self.found(self.scan(), "not-kept"), [])

    def test_compares_within_the_naming_rule_scope(self):
        self.put("CLAUDE.md", "# P\n")
        self.put("old/CLAUDE.md", "# Old\n\nLog in `log.md`.\n")
        self.put("old/log.md", self.log(90), age_days=90)
        self.put("old/a.py", "", age_days=88)
        self.put("new/b.py", "", age_days=0)
        self.assertEqual(self.found(self.scan(), "not-kept"), [])

    def test_status_row_is_left_to_stale_status(self):
        self.put("CLAUDE.md", "# P\n\n<!-- pa:memory -->\n| kind | file | written when |\n"
                 "|---|---|---|\n| status | `STATUS.md` | each session |\n")
        self.put("STATUS.md", self.log(60), age_days=60)
        self.put("a.py", "", age_days=0)
        r = self.scan()
        self.assertEqual(self.found(r, "not-kept"), [])
        self.assertEqual(self.paths(r, "stale-status"), ["STATUS.md"])

    def test_a_future_date_neither_hides_nor_counts_as_newest(self):
        self.put("CLAUDE.md", "# P\n\nSee `log.md`.\n")
        self.put("log.md", self.log(60, n=2) + "- 2204-01-15 typo\n", age_days=60)
        self.put("a.py", "", age_days=0)
        f = self.found(self.scan(), "not-kept")
        self.assertEqual([x["path"] for x in f], ["log.md"])
        self.assertNotEqual(f[0]["last_entry"], "2204-01-15")

    def test_memory_row_and_switch_off(self):
        self.put("CLAUDE.md", "# P\n\n<!-- pa:memory -->\n| kind | file | written when |\n"
                 "|---|---|---|\n| decisions | `DECISIONS.md` | when decided |\n")
        self.put("DECISIONS.md", self.log(45), age_days=45)
        self.put("a.py", "", age_days=0)
        self.assertEqual(self.paths(self.scan(), "not-kept"), ["DECISIONS.md"])
        cfg = pc.load_config(self.root)
        cfg["kept_days"] = 0
        self.assertEqual(self.found(self.scan(config=cfg), "not-kept"), [])


class DeadPointerFoundTests(ScanCase):
    def test_suggests_the_one_file_of_that_name(self):
        self.put("CLAUDE.md", "# P\n\nConfig: `sim/old/cfg.m`; also `gone/x.md`.\n")
        self.put("sim/new/cfg.m", "")
        self.put("unit/CLAUDE.md", "# U\n\nUse `m/figs/run.m`.\n")
        self.put("unit/m/sim/run.m", "")
        self.put("other/m/sim/run.m", "")
        self.put("CLAUDE.md", "# P\n\nConfig: `sim/old/cfg.m`; also `gone/x.md`; `m/run.m`.\n")
        f = dict((x["token"], x.get("found")) for x in self.found(self.scan(), "dead-pointer"))
        self.assertEqual(f, {"sim/old/cfg.m": "sim/new/cfg.m", "gone/x.md": None,
                             "m/figs/run.m": "unit/m/sim/run.m", "m/run.m": None})


class DeadLinkTests(ScanCase):
    def test_links_that_open_nothing_from_their_folder(self):
        self.put("CLAUDE.md", "# P\n\nSee `docs/`.\n")
        self.put("docs/guide.md", "![a](img/a.png) ![b](pics/b.png) [ok](other.md) "
                                  "[web](https://x.org/y.md) [top](#intro) [out](../../far.md)\n")
        self.put("docs/other.md", "")
        self.put("docs/img/z.png", "")
        self.put("assets/b.png", "")
        f = self.found(self.scan(), "dead-link")
        self.assertEqual([(x["path"], x["count"]) for x in f], [("docs/guide.md", 2)])
        self.assertEqual([(m["target"], m.get("found")) for m in f[0]["members"]],
                         [("img/a.png", None), ("pics/b.png", "assets/b.png")])

    def test_rule_files_archive_and_bundles_are_left_out(self):
        self.put("CLAUDE.md", "# P\n\n<!-- pa:archive -->\n- `archive/`\n\n[x](gone.md)\n")
        self.put("archive/old.md", "[x](gone.md)\n")
        self.put("tool/package.json", "{}")
        self.put("tool/README.md", "[x](gone.md)\n")
        self.assertEqual(self.found(self.scan(), "dead-link"), [])


# ----------------------------------------------------------------- unmapped

class UnmappedTests(ScanCase):
    def test_top_level_entries_no_rule_file_mentions(self):
        self.put("CLAUDE.md", md("""
            # P
            - `src/main.py` is the entry point
            - the `docs` folder holds guides
            - [log](logs/2026.md)
            - plain prose mentions reports/ and build.sh without backticks
            """))
        for rel in ("src/main.py", "docs/a.md", "logs/2026.md", "reports/r.md", "build.sh",
                    "stray/x.txt", "loose.txt", ".hidden/x", ".gitignore"):
            self.put(rel)
        os.symlink("src", os.path.join(self.root, "alias"))
        r = self.scan()
        self.assertEqual(self.paths(r, "unmapped"), ["alias", "loose.txt", "stray"])
        f = self.found(r, "unmapped")[0]
        self.assertEqual(f["rule_file"], "CLAUDE.md")
        self.assertNotIn("line", f)

    def test_pa_tree_list_maps_entries_and_finds_missing_ones(self):
        self.put("CLAUDE.md", md("""
            # P

            <!-- pa:tree -->
            ## Map
            - `src/` — code
            - `notes` — a bare name that exists
            - `ghost` — a bare name that does not
            - `alpha/beta` — nothing on disk starts this path
            - `data/*.csv` — tables
            - `STATUS.md` — status
            """))
        for rel in ("src/a.py", "notes/n.md", "STATUS.md", "data/t.csv", "other/x"):
            self.put(rel)
        r = self.scan()
        self.assertEqual([(f["path"], f["line"]) for f in self.found(r, "dead-pointer")],
                         [("alpha/beta", 8), ("ghost", 7)])
        self.assertEqual(self.paths(r, "unmapped"), ["other"])

    def test_nested_rule_file_mentions_count(self):
        self.put("CLAUDE.md", "# P\n")
        self.put("unit/CLAUDE.md", "# unit\n`data/`\n")
        self.put("unit/data/x")
        self.put("lonely/x")
        r = self.scan()
        self.assertEqual(self.paths(r, "unmapped"), ["lonely"])

    def test_unmapped_uses_entry_tree_drawing_not_incidental_mentions(self):
        self.put("CLAUDE.md", md("""
            # Workspace

            ```
            workspace/
            ├── CLAUDE.md
            ├── 逻辑分组/          ← descriptive grouping label, not a folder
            │   └── 写作套件
            └── Projects/
            ```

            - 详情见 `记录/记录.md`
            - 工具配置见 `infra/tools.json`

            <!-- pa:rules -->
            - `Projects/rules.md`
            """))
        self.put("Projects/rules.md", "# Rules\n- see `extra/b.md`\n")
        self.put("Projects/a.md", "a\n")
        self.put("infra/tools.json", "{}\n")
        self.put("记录/记录.md", "log\n")
        self.put("extra/b.md", "b\n")
        r = self.scan()
        self.assertEqual(self.paths(r, "unmapped"), ["extra", "infra", "记录"])
        self.assertEqual(self.found(r, "dead-pointer"), [])
        self.assertEqual(self.found(r, "unresolved-mention"), [])

    def test_unmapped_uses_pa_tree_over_other_mentions_and_drawings(self):
        self.put("CLAUDE.md", md("""
            # P

            <!-- pa:tree -->
            - `src/` — code

            Also see `docs/a.md`.

            ```
            project/
            ├── src/
            └── notes/
            ```
            """))
        self.put("src/a.py", "x\n")
        self.put("docs/a.md", "a\n")
        self.put("notes/n.md", "n\n")
        r = self.scan()
        self.assertEqual(self.paths(r, "unmapped"), ["docs", "notes"])
        self.assertEqual(self.found(r, "dead-pointer"), [])

    def test_nested_pa_tree_or_tree_drawing_does_not_replace_project_map(self):
        self.put("CLAUDE.md", "# P\n- `unit/` and `shared/a.md`\n")
        self.put("unit/CLAUDE.md", md("""
            # unit
            <!-- pa:tree -->
            - `data/` — unit data
            """))
        self.put("unit/data/x.csv", "1\n")
        self.put("shared/a.md", "a\n")
        self.put("stray/y.txt", "y\n")
        r = self.scan()
        self.assertEqual(self.paths(r, "unmapped"), ["stray"])
        self.assertEqual(self.found(r, "unmapped")[0]["rule_file"], "CLAUDE.md")

    def test_skipped_names_never_appear(self):
        self.put("CLAUDE.md", "# P\n")
        self.put(".git/HEAD", "ref")
        self.put("node_modules/p/index.js")
        self.put(".DS_Store")
        self.put("venv/pyvenv.cfg")
        self.put("myenv/pyvenv.cfg")
        self.put(".claude/project-architect/reports/r v1.md")
        self.put(".claude/project-architect/reports/r v2.md")
        r = self.scan()
        self.assertEqual([f["type"] for f in r["findings"]], ["no-check"])
        self.assertEqual([e["path"] for e in r["entries"]], [".claude", "CLAUDE.md"])
        self.assertEqual(r["entries"][0]["files"], 0)


# -------------------------------------------------------------- rule sizes

class RuleSizeTests(ScanCase):
    def test_always_on_long(self):
        self.put("CLAUDE.md", "# P\n`unit/` `.claude/`\n" + "line\n" * 199)       # 201 lines
        self.put("unit/CLAUDE.md", "# nested, loaded on touch\n" + "line\n" * 300)
        self.put(".claude/rules/always.md", "rule\n" * 201)
        self.put(".claude/rules/scoped.md", "---\npaths:\n  - src/**\n---\n" + "rule\n" * 300)
        r = self.scan()
        self.assertEqual(self.paths(r, "always-on-long"), [".claude/rules/always.md", "CLAUDE.md"])
        self.assertIn("201", self.found(r, "always-on-long")[0]["detail"])
        flags = dict((x["path"], x["always_on"]) for x in r["rule_files"])
        self.assertEqual(flags, {"CLAUDE.md": True, "unit/CLAUDE.md": False,
                                 ".claude/rules/always.md": True,
                                 ".claude/rules/scoped.md": False})

    def test_exactly_200_lines_is_fine(self):
        self.put("CLAUDE.md", "line\n" * 200)
        self.assertEqual(self.found(self.scan(), "always-on-long"), [])

    def test_heavy_import(self):
        self.put("CLAUDE.md", "# P\n\n@STATUS.md\n@docs/short.md\n")
        self.put("STATUS.md", "s\n" * 61)
        self.put("docs/short.md", "s\n" * 60)
        r = self.scan()
        f = self.found(r, "heavy-import")
        self.assertEqual([(x["path"], x["rule_file"], x["line"]) for x in f],
                         [("STATUS.md", "CLAUDE.md", 3)])
        self.assertIn("61", f[0]["detail"])

    def test_few_long_lines_count_as_much_as_many_short_ones(self):
        self.put("CLAUDE.md", "# P\n@STATUS.md\n")
        for text, over in (("x" * 124 + "\n", False), ("x" * 125 + "\n", True),
                           ("\u5b57" * 41 + "x\n", False), ("\u5b57" * 42 + "\n", True)):
            self.put("STATUS.md", text * 60)        # 60 lines: at the line limit
            self.assertEqual(len(self.found(self.scan(), "heavy-import")), int(over), text[:3])
        self.put("CLAUDE.md", "x" * 24999 + "\n")
        self.assertEqual(self.found(self.scan(), "always-on-long"), [])
        self.put("CLAUDE.md", "x" * 25000 + "\n")
        r = self.scan()
        self.assertIn("1 lines, 25.0 KB", self.found(r, "always-on-long")[0]["detail"])
        self.assertEqual(r["rule_files"][0]["bytes"], 25001)


# -------------------------------------------------------- parallel versions

class ParallelVersionTests(ScanCase):
    def test_version_key(self):
        cases = {
            "plan v2.md": ("plan", ".md"), "plan_v10.md": ("plan", ".md"),
            "plan-v2.1.md": ("plan", ".md"), "方案v3.docx": ("方案", ".docx"),
            "report_2026-01-02.docx": ("report", ".docx"), "report20260102.docx": ("report", ".docx"),
            "notes 2026-03.md": ("notes", ".md"), "photo (1).png": ("photo", ".png"),
            "thesis_old.pdf": ("thesis", ".pdf"), "talk_final_v2.pptx": ("talk", ".pptx"),
            "talk_ver1_backup_20260727_174450.pptx": ("talk", ".pptx"),
            "图_副本.png": ("图", ".png"), "SKILL.md.bak": ("SKILL", ".md"),
        }
        for name, want in cases.items():
            base, ext, stripped = ps._version_key(name, False)
            self.assertEqual((base, ext, stripped), want + (True,), name)
        for name in ("chapter1.tex", "fig_2.png", "page19-19.jpg", "nav2.md", "review.md",
                     "preview.png", "final.md", "IMG_0042.jpg"):
            self.assertFalse(ps._version_key(name, False)[2], name)
        self.assertEqual(ps._version_key("v2", True)[0], "")
        self.assertEqual(ps._version_key("2026-01-02.md", False)[0], "")
        self.assertEqual(ps._version_key("model_v2", True), ("model", "", True))

    def test_groups_of_siblings(self):
        self.put("CLAUDE.md", "# P\n`work/` `.hidden/`\n")
        for rel in ("work/plan.md", "work/plan v2.md", "work/plan v3.md",
                    "work/report_2026-01-02.docx", "work/report_2026-02-03.docx",
                    "work/photo.png", "work/photo (1).png",
                    "work/chapter1.tex", "work/chapter2.tex", "work/fig_1.png", "work/fig_2.png",
                    "work/solo v2.md", "work/other/solo v3.md",
                    "work/model_v1/a", "work/model_v2/a", "work/v1/a", "work/v2/a",
                    "work/plan v2.txt",
                    ".hidden/a_v1.txt", ".hidden/a_v2.txt"):
            self.put(rel)
        r = self.scan()
        got = dict((f["path"], f["members"]) for f in self.found(r, "parallel-versions"))
        self.assertEqual(got, {
            "work/model_v1": ["work/model_v1", "work/model_v2"],
            "work/photo (1).png": ["work/photo (1).png", "work/photo.png"],
            "work/plan v2.md": ["work/plan v2.md", "work/plan v3.md", "work/plan.md"],
            "work/report_2026-01-02.docx": ["work/report_2026-01-02.docx",
                                            "work/report_2026-02-03.docx"],
        })
        self.assertIn("3 siblings", [f for f in self.found(r, "parallel-versions")
                                     if f["path"] == "work/plan v2.md"][0]["detail"])

    def test_archive_protected_and_nested_repo_groups_are_not_reported(self):
        self.put("CLAUDE.md", md("""
            # P
            `live/` `vendor/`

            <!-- pa:archive -->
            - `_归档_/`

            <!-- pa:protected -->
            - `sources/raw/` is never edited
            """))
        for d in ("_归档_", "sources/raw", "vendor/lib", "live"):
            self.put(d + "/draft v1.md")
            self.put(d + "/draft v2.md")
        self.put("vendor/lib/.git/HEAD", "ref")
        r = self.scan()
        self.assertEqual(self.paths(r, "parallel-versions"), ["live/draft v1.md"])
        self.assertEqual(self.paths(r, "nested-repo"), ["vendor/lib"])
        self.assertEqual(self.found(r, "unmapped"), [])


# ------------------------------------------------------------------ landing

LANDING = md("""
    # P

    See `README.md`.

    <!-- pa:tree -->
    ## Map
    - `deliverables/` — final
    - `notes/` — notes
    - `inbox/` — unsorted
    - `other/` — misc
    - `_归档_/` — old
    - `raw/` — as received
    - `mapped.txt` — sits at the root on purpose
    - `STATUS.md` — status

    <!-- pa:landing -->
    ## Where new things go
    | What | Pattern | Where |
    |---|---|---|
    | final documents | `*.pdf`, `*.docx` | `deliverables/` |
    | field notes (strict) | `*.note` | `notes/` |
    | write-ups | `*.md` | `notes/` |
    | anything unsorted | `*` | `inbox/` |

    <!-- pa:memory -->
    | Kind | File | When |
    |---|---|---|
    | status | `STATUS.md` | x |
    | inbox | `inbox/` | x |

    <!-- pa:archive -->
    - `_归档_/`

    <!-- pa:protected -->
    - `raw/` is never edited
    - `**/keep.pdf`
    """)


class LandingTests(ScanCase):
    def test_root_and_inbox_files_follow_the_first_matching_row(self):
        self.put("CLAUDE.md", LANDING)
        for rel in ("report.pdf", "Summary.PDF", "writeup.md", "stray.txt",
                    "deliverables/a.pdf", "deliverables/2026/b.docx",
                    "other/b.pdf", "other/c.note", "other/deep/d.note", "notes/e.note",
                    "inbox/x.txt", "inbox/y.pdf", "inbox/sub/z.pdf",
                    "_归档_/old.note", "_归档_/old.pdf", "raw/p.note", "KEEP.pdf", "keep.pdf",
                    "mapped.txt", "STATUS.md", "README.md", ".gitignore", ".env"):
            self.put(rel)
        os.symlink("report.pdf", os.path.join(self.root, "inbox", "link.pdf"))
        r = self.scan()
        got = dict((f["path"], f["dest"]) for f in self.found(r, "misplaced"))
        self.assertEqual(got, {
            "report.pdf": "deliverables", "Summary.PDF": "deliverables",
            "writeup.md": "notes",             # .md files are covered like any other
            "stray.txt": "inbox",
            "other/c.note": "notes", "other/deep/d.note": "notes",   # strict row, project-wide
            "inbox/y.pdf": "deliverables",
        })
        f = [x for x in self.found(r, "misplaced") if x["path"] == "report.pdf"][0]
        self.assertEqual((f["rule_file"], f["line"]), ("CLAUDE.md", 20))
        self.assertIn("deliverables/", f["detail"])
        box = self.found(r, "inbox-items")
        self.assertEqual([(b["path"], b["count"]) for b in box], [("inbox", 4)])

    def test_rows_are_tried_in_order(self):
        self.put("CLAUDE.md", md("""
            # P
            `notes/` `drafts/`

            <!-- pa:landing -->
            | What | Pattern | Where |
            |---|---|---|
            | notes | `*.md` | `notes/` |
            | drafts | `draft*` | `drafts/` |
            | root things | `Makefile` | `./` |
            """))
        self.put("draft1.md")
        self.put("draft2.txt")
        self.put("Makefile")
        self.put("notes/x.md")
        self.put("drafts/y.txt")
        r = self.scan()
        got = dict((f["path"], f["dest"]) for f in self.found(r, "misplaced"))
        self.assertEqual(got, {"draft1.md": "notes", "draft2.txt": "drafts"})

    def test_landing_place_that_does_not_exist_is_a_dead_pointer(self):
        self.put("CLAUDE.md", md("""
            # P
            <!-- pa:landing -->
            | What | Pattern | Where |
            |---|---|---|
            | tables | `*.csv` | `data` |
            | slides | `*.pptx` | `talks/` |
            | the rest | `README.md` | `.` |
            """))
        self.put("x.csv")
        r = self.scan()
        self.assertEqual([(f["path"], f["line"]) for f in self.found(r, "dead-pointer")],
                         [("data", 5), ("talks", 6)])
        self.assertEqual([(f["path"], f["dest"]) for f in self.found(r, "misplaced")],
                         [("x.csv", "data")])

    def test_no_landing_marker_means_no_misplaced_findings(self):
        self.put("CLAUDE.md", "# P\n| What | Pattern | Where |\n|---|---|---|\n"
                              "| docs | `*.pdf` | `deliverables/` |\n")
        self.put("a.pdf")
        self.put("deliverables/b.pdf")
        r = self.scan()
        self.assertEqual(self.found(r, "misplaced"), [])
        self.assertEqual(self.paths(r, "unmapped"), ["a.pdf"])

    def test_landing_table_of_a_nested_rule_file_governs_its_own_folder(self):
        self.put("CLAUDE.md", "# P\n`unit/`\n")
        self.put("unit/CLAUDE.md", md("""
            # unit
            <!-- pa:landing -->
            | What | Pattern | Where |
            |---|---|---|
            | tables | `*.csv` | `data/` |
            """))
        self.put("unit/x.csv")
        self.put("unit/data/ok.csv")
        self.put("y.csv")
        r = self.scan()
        got = [(f["path"], f["dest"], f["rule_file"]) for f in self.found(r, "misplaced")]
        self.assertEqual(got, [("unit/x.csv", "unit/data", "unit/CLAUDE.md")])


# ------------------------------------------------------------------- memory

MEMORY = md("""
    # P
    `work/` `inbox/`

    ## Now
    @STATUS.md

    <!-- pa:memory -->
    ## Memory
    | Kind | File | Written when |
    |---|---|---|
    | status | `STATUS.md` | a stage ends |
    | decisions | `DECISIONS.md` | the user settles something |
    | inbox | `inbox/` | anything without a home |
    """)


class MemoryTests(ScanCase):
    def test_missing_memory_file_is_one_finding_not_a_dead_pointer_too(self):
        self.put("CLAUDE.md", MEMORY)
        self.put("work/a.txt")
        r = self.scan()
        got = [(f["path"], f["line"]) for f in self.found(r, "missing-memory-file")]
        self.assertEqual(got, [("DECISIONS.md", 12), ("STATUS.md", 11), ("inbox", 13)])
        self.assertEqual(self.found(r, "dead-pointer"), [])     # @STATUS.md, `inbox/`

    def test_stale_status_compares_with_the_newest_content_file(self):
        self.put("CLAUDE.md", MEMORY)
        self.put("STATUS.md", "now\n", age_days=10)
        self.put("DECISIONS.md", "d\n")                 # memory: does not count
        self.put("work/a.txt", "a", age_days=8)
        self.put("work/b.txt", "b", age_days=1)
        self.put(".claude/settings.json", "{}")         # tool-owned: does not count
        self.put("inbox/.keep", "")
        r = self.scan()
        f = self.found(r, "stale-status")
        self.assertEqual([(x["path"], x["rule_file"], x["line"], x["newest"]) for x in f],
                         [("STATUS.md", "CLAUDE.md", 11, "work/b.txt")])
        self.assertEqual(self.found(r, "missing-memory-file"), [])

    def test_status_within_the_limit_is_not_stale(self):
        self.put("CLAUDE.md", MEMORY)
        self.put("STATUS.md", "now\n", age_days=10)
        self.put("DECISIONS.md", "d\n")
        self.put("inbox/.keep", "")
        self.put("work/a.txt", "a", age_days=8)          # two days newer: inside the limit
        self.assertEqual(self.found(self.scan(), "stale-status"), [])
        # only rule and memory files changed since
        self.put("work/a.txt", "a", age_days=11)
        self.assertEqual(self.found(self.scan(), "stale-status"), [])

    def test_stale_days_setting(self):
        self.put("CLAUDE.md", MEMORY)
        self.put("STATUS.md", "now\n", age_days=10)
        self.put("DECISIONS.md", "d\n")
        self.put("inbox/.keep", "")
        self.put("work/a.txt", "a", age_days=8)
        self.put(".claude/project-architect/config.json",
                 json.dumps({"stale_days": 1, "external_ref_globs": []}))
        r = ps.scan(self.root)
        self.assertEqual(self.paths(r, "stale-status"), ["STATUS.md"])

    def test_inbox_items(self):
        self.put("CLAUDE.md", MEMORY)
        self.put("STATUS.md", "s")
        self.put("DECISIONS.md", "d")
        os.makedirs(os.path.join(self.root, "inbox"))
        self.assertEqual(self.found(self.scan(), "inbox-items"), [])
        self.put("inbox/a.txt")
        self.put("inbox/folder/b.txt")
        f = self.found(self.scan(), "inbox-items")
        self.assertEqual([(x["path"], x["count"], x["line"]) for x in f], [("inbox", 2, 13)])
        self.assertIn("a.txt", f[0]["detail"])

    def test_inbox_kept_as_a_file(self):
        self.put("CLAUDE.md", md("""
            # P
            <!-- pa:memory -->
            | Kind | File | When |
            |---|---|---|
            | inbox | `INBOX.md` | any time |
            """))
        self.put("INBOX.md", "# Inbox\n\n")
        self.assertEqual(self.found(self.scan(), "inbox-items"), [])
        self.put("INBOX.md", "# Inbox\n\n- call back\n- sort scans\n")
        f = self.found(self.scan(), "inbox-items")
        self.assertEqual([(x["path"], x["count"]) for x in f], [("INBOX.md", 2)])

    def test_memory_table_of_a_nested_rule_file_is_read_in_its_folder(self):
        self.put("CLAUDE.md", "# P\n`unit/` `other/`\n")
        self.put("unit/CLAUDE.md", md("""
            # unit
            <!-- pa:memory -->
            | Kind | File | When |
            |---|---|---|
            | status | `STATUS.md` | x |
            | decisions | `DECISIONS.md` | x |
            """))
        self.put("unit/STATUS.md", "s", age_days=20)
        self.put("unit/work.m", "w", age_days=2)
        self.put("other/new.txt", "n")
        r = self.scan()
        self.assertEqual(self.paths(r, "missing-memory-file"), ["unit/DECISIONS.md"])
        f = self.found(r, "stale-status")
        self.assertEqual([(x["path"], x["newest"]) for x in f],
                         [("unit/STATUS.md", "unit/work.m")])


# ------------------------------------------- length of the memory files

HISTORY = ("%d of its %d lines carry a date (limit %d): history has crept into what should be "
           "the present state")
RECORD = re.compile(r"(\d+) lines, [\d.]+ KB \(limit (\d+) lines or [\d.]+ KB\): "
                    r"its oldest entries belong in the archive")


class MemoryLengthTests(ScanCase):
    """``status-history`` and ``record-long``: the two length checks on memory
    files, and the limits behind them (``status_dated_lines``,
    ``record_max_lines``)."""

    CONFIG = ".claude/project-architect/config.json"

    def table(self, *rows):
        """A rule file whose pa:memory table holds ``rows`` of (kind, file).
        Returns the 1-based line of each row."""
        self.put("CLAUDE.md", "# P\n`work/`\n\n<!-- pa:memory -->\n| Kind | File | When |\n"
                              "|---|---|---|\n"
                              + "".join("| %s | `%s` | x |\n" % row for row in rows))
        self.put("work/a.txt", "a")
        return [7 + i for i in range(len(rows))]

    @staticmethod
    def dated(n, head="# Status\n\n## Now\n"):
        """A status file: ``head`` and ``n`` lines that each carry a date."""
        return head + "".join("- 2026-01-%02d stage %d ended\n" % (i % 28 + 1, i + 1)
                              for i in range(n))

    def history(self, r):
        return [(f["path"], f.get("rule_file"), f.get("line"), f["detail"])
                for f in self.found(r, "status-history")]

    # --- status-history

    def test_status_file_over_the_limit_of_dated_lines(self):
        line, = self.table(("status", "STATUS.md"))
        self.put("STATUS.md", self.dated(8) + "- next: chapter 4\n- blocked: nothing\n")
        self.assertEqual(self.history(self.scan()), [])
        self.put("STATUS.md", self.dated(9) + "- next: chapter 4\n")
        before = snapshot(self.root)
        r = self.scan()
        self.assertEqual(self.history(r), [("STATUS.md", "CLAUDE.md", line, HISTORY % (9, 13, 8))])
        self.assertEqual(snapshot(self.root), before)          # counting reads, it never writes

    def test_what_counts_as_a_dated_line(self):
        self.table(("status", "STATUS.md"))
        undated = ["# Status", "", "## Now",
                   "- draft v2 is with the supervisor; 3 of 5 chapters revised",
                   "- figures dated 2026/01/02 and 01-02-2026 are not written YYYY-MM-DD",
                   "- call 1234-56-78 about ref 12026-01-02; no month 2026-13-45, no day 2026-01-32",
                   "- next: `tools/build.py`; keep the ratio 1.5-2.0"]
        dated = ["- 2026-01-02 chose X over Y",                 # at the start
                 "- stage one ended 2026-01-03",                # in the middle
                 "- review is planned for 2026-01-05",          # at the end
                 "| 2026-01-06 | review |",                      # in a table cell
                 "- 2026-01-07T10:00:00 sync notes",            # a timestamp holds a date
                 "- from 2026-01-08 to 2026-01-10: two dates, one line, counted once",
                 "- v2026-01-11 released",
                 "- 2026-01-12 定了方案A",
                 "- on 2026-02-28 the month ends"]
        for n in range(len(dated) + 1):
            self.put("STATUS.md", "".join(x + "\n" for x in undated + dated[:n]))
            got = self.history(self.scan())
            if n <= 8:
                self.assertEqual(got, [], dated[n - 1] if n else "")
            else:
                self.assertEqual([x[3] for x in got], [HISTORY % (n, len(undated) + n, 8)],
                                 dated[n - 1])

    def test_status_dated_lines_setting(self):
        self.table(("status", "STATUS.md"))
        self.put("STATUS.md", self.dated(3))
        self.put(self.CONFIG, json.dumps({"status_dated_lines": 3}))
        self.assertEqual(self.history(self.scan()), [])         # the limit itself is allowed
        self.put(self.CONFIG, json.dumps({"status_dated_lines": 2}))
        self.assertEqual([x[3] for x in self.history(self.scan())], [HISTORY % (3, 6, 2)])
        self.put(self.CONFIG, json.dumps({"status_dated_lines": 0}))
        self.assertEqual([x[3] for x in self.history(self.scan())], [HISTORY % (3, 6, 0)])
        self.put("STATUS.md", "# Status\n\n- now: chapter 4\n- next: chapter 5\n")
        self.assertEqual(self.history(self.scan()), [])

    def test_root_status_md_when_no_memory_row_names_a_status_file(self):
        self.put("CLAUDE.md", "# P\n`work/`\n")
        self.put("work/a.txt", "a")
        self.assertEqual(self.history(self.scan()), [])         # no status file at all
        self.put("STATUS.md", self.dated(9))
        self.assertEqual(self.history(self.scan()), [
            ("STATUS.md", None, None, "no memory table names a status file, so this one is taken "
                                      "as it; " + HISTORY % (9, 12, 8))])
        # a memory table that names no status file leaves it at that
        self.put("CLAUDE.md", "# P\n`work/`\n\n<!-- pa:memory -->\n| Kind | File | When |\n"
                              "|---|---|---|\n| decisions | `DECISIONS.md` | x |\n")
        self.put("DECISIONS.md", "- 2026-01-02 chose X\n" * 20)     # dated, but no status file
        self.assertEqual([x[0] for x in self.history(self.scan())], ["STATUS.md"])
        # once a row names the status file, that file alone is the status file
        self.put("CLAUDE.md", "# P\n`work/`\n\n<!-- pa:memory -->\n| Kind | File | When |\n"
                              "|---|---|---|\n| decisions | `DECISIONS.md` | x |\n"
                              "| status | `notes/STATE.md` | x |\n")
        self.put("notes/STATE.md", self.dated(2))
        self.put("STATUS.md", self.dated(30))
        self.assertEqual(self.history(self.scan()), [])
        self.put("notes/STATE.md", self.dated(9))
        self.assertEqual([x[:3] for x in self.history(self.scan())],
                         [("notes/STATE.md", "CLAUDE.md", 8)])

    def test_without_any_rule_file(self):
        self.put("STATUS.md", self.dated(9))
        r = self.scan()
        self.assertEqual([x[0] for x in self.history(r)], ["STATUS.md"])
        self.assertEqual(self.paths(r, "no-entry-file"), ["AGENTS.md"])

    def test_status_file_of_a_nested_rule_file(self):
        self.put("CLAUDE.md", "# P\n`unit/`\n")
        self.put("unit/CLAUDE.md", "<!-- pa:memory -->\n| Kind | File | When |\n|---|---|---|\n"
                                   "| status | `STATUS.md` | x |\n")
        self.put("unit/STATUS.md", self.dated(9))
        self.assertEqual([x[:3] for x in self.history(self.scan())],
                         [("unit/STATUS.md", "unit/CLAUDE.md", 4)])
        # the unit's row names the unit's status file, not the project's: the
        # root file still stands in while no project-level rule file names one
        self.put("STATUS.md", self.dated(9))
        self.assertEqual([x[:3] for x in self.history(self.scan())],
                         [("STATUS.md", None, None), ("unit/STATUS.md", "unit/CLAUDE.md", 4)])
        # a project-level row turns the root file off, whatever the unit says
        self.put("notes/STATE.md", self.dated(2))
        self.put("CLAUDE.md", "# P\n`unit/`\n\n<!-- pa:memory -->\n| Kind | File | When |\n"
                              "|---|---|---|\n| status | `notes/STATE.md` | x |\n")
        self.assertEqual([x[:3] for x in self.history(self.scan())],
                         [("unit/STATUS.md", "unit/CLAUDE.md", 4)])
        self.put("notes/STATE.md", self.dated(9))
        self.assertEqual([x[:3] for x in self.history(self.scan())],
                         [("notes/STATE.md", "CLAUDE.md", 7),
                          ("unit/STATUS.md", "unit/CLAUDE.md", 4)])

    def test_a_rules_file_under_dot_claude_speaks_for_the_project(self):
        self.put("CLAUDE.md", "# P\n`work/`\n")
        self.put(".claude/rules/memory.md", "<!-- pa:memory -->\n| Kind | File | When |\n"
                                            "|---|---|---|\n| status | `notes/STATE.md` | x |\n")
        self.put("notes/STATE.md", self.dated(9))
        self.put("STATUS.md", self.dated(30))
        self.assertEqual([x[:3] for x in self.history(self.scan())],
                         [("notes/STATE.md", ".claude/rules/memory.md", 4)])

    def test_status_files_that_are_not_counted(self):
        """Absent, a folder, a link to a file outside the project, binary:
        nothing is counted, and a file outside the project is never opened."""
        self.table(("status", "STATUS.md"), ("status", "notes/STATE.md"))
        self.assertEqual(self.history(self.scan()), [])                 # both absent
        outside = put(self.tmp, "outside/STATE.md", self.dated(20))
        os.makedirs(os.path.join(self.root, "notes"))
        os.symlink(outside, os.path.join(self.root, "notes/STATE.md"))
        os.makedirs(os.path.join(self.root, "STATUS.md"))               # a folder
        opened = []
        real_open = builtins.open

        def spy(file, *a, **k):
            opened.append(os.path.abspath(str(file)))
            return real_open(file, *a, **k)

        with mock.patch("builtins.open", spy):
            self.assertEqual(self.history(self.scan()), [])
        self.assertTrue(any(p.endswith("CLAUDE.md") for p in opened))    # the spy works
        self.assertFalse([p for p in opened if p == outside], outside)
        shutil.rmtree(os.path.join(self.root, "STATUS.md"))
        self.put("STATUS.md", b"- 2026-01-02 binary \x00\x00\x00\n" * 20)
        self.assertEqual(self.history(self.scan()), [])

    def test_credential_like_memory_files_are_never_opened(self):
        secret = "PLANTED-" + "Zx9" * 8
        creds = ["api.token", "my-secrets/STATE.md", "deploy.pem", "my-secrets/LOG.md",
                 "svc-key.json"]
        self.table(("status", "api.token"), ("status", "my-secrets/STATE.md"),
                   ("decisions", "deploy.pem"), ("log", "my-secrets/LOG.md"),
                   ("annoyances", "svc-key.json"))
        for rel in creds:
            self.put(rel, (self.dated(20) + "- 2026-01-02 %s\n" % secret * 400))
        opened = []
        real_open = builtins.open

        def spy(file, *a, **k):
            opened.append(str(file))
            return real_open(file, *a, **k)

        with mock.patch("builtins.open", spy):
            r = self.scan()
        self.assertTrue(any(p.endswith("CLAUDE.md") for p in opened))    # the spy works
        for rel in creds:
            self.assertFalse([p for p in opened if p.endswith(rel.replace("/", os.sep))], rel)
        self.assertEqual(self.found(r, "status-history") + self.found(r, "record-long"), [])
        self.assertNotIn(secret, json.dumps(r))

    def test_line_endings_and_a_bom_do_not_hide_the_dates(self):
        self.table(("status", "STATUS.md"))
        text = self.dated(9)
        half = text.index("- 2026-01-05")
        for data in (b"\xef\xbb\xbf" + text.encode("utf-8"),              # a BOM
                     text.replace("\n", "\r\n").encode("utf-8"),           # CRLF
                     text.replace("\n", "\r").encode("utf-8"),             # CR
                     (text[:half].replace("\n", "\r\n") + text[half:]).encode("latin-1")):
            self.put("STATUS.md", data)
            self.assertEqual([x[3] for x in self.history(self.scan())], [HISTORY % (9, 12, 8)],
                             data[:20])

    def test_one_finding_per_file(self):
        line, _ = self.table(("status", "STATUS.md"), ("status", "STATUS.md"))
        self.put(".claude/rules/more.md", "<!-- pa:memory -->\n| Kind | File | When |\n|---|---|---|\n"
                                          "| status | `STATUS.md` | x |\n")
        self.put("STATUS.md", self.dated(9))
        self.assertEqual([x[:3] for x in self.history(self.scan())],
                         [("STATUS.md", "CLAUDE.md", line)])

    def test_root_status_md_under_another_case(self):
        """On a case-insensitive disk ``status.md`` is ``STATUS.md``; it is
        reported as it is spelled on disk."""
        self.put("CLAUDE.md", "# P\n`work/`\n")
        self.put("work/a.txt", "a")
        self.put("status.md", self.dated(9))
        if not os.path.lexists(os.path.join(self.root, "STATUS.MD")):
            self.skipTest("case-sensitive file system")
        self.assertEqual([x[:3] for x in self.history(self.scan())], [("status.md", None, None)])

    # --- record-long

    def records(self):
        """decisions 300 lines, log 301, annoyances 302, facts 400, status 400
        undated. Returns the line of each row, in that order."""
        lines = self.table(("decisions", "DECISIONS.md"), ("log", "LOG.md"),
                           ("annoyances", "ANNOYANCES.md"), ("facts", "FACTS.md"),
                           ("status", "STATUS.md"))
        self.put("DECISIONS.md", "# Decisions\n" + "- 2026-01-02 chose X over Y\n" * 299)
        self.put("LOG.md", "# Log\n" + "- built the deck\n" * 300)
        self.put("ANNOYANCES.md", "# Annoyances\n"
                                  + "- 2026-01-03 the agent reformatted the file again\n" * 301)
        self.put("FACTS.md", "a value that stays true\n" * 400)       # edited in place: no limit
        self.put("STATUS.md", "no date in this line\n" * 400)         # judged by its dated lines
        return lines

    def long_records(self, r):
        return [(f["path"], f.get("rule_file"), f.get("line"),
                 tuple(int(x) for x in RECORD.fullmatch(f["detail"]).groups()))
                for f in self.found(r, "record-long")]

    def test_record_kinds_over_the_limit(self):
        lines = self.records()
        r = self.scan()
        self.assertEqual(self.long_records(r), [
            ("ANNOYANCES.md", "CLAUDE.md", lines[2], (302, 300)),
            ("LOG.md", "CLAUDE.md", lines[1], (301, 300))])
        self.assertEqual(self.found(r, "status-history"), [])
        self.put("LOG.md", "# Log\n" + "- built the deck\n" * 299)         # 300: at the limit
        self.assertEqual([x[0] for x in self.long_records(self.scan())], ["ANNOYANCES.md"])
        self.put("ANNOYANCES.md", "# Annoyances\n"
                                  + "- 2026-01-03 the agent reformatted the file again\n" * 299)
        self.assertEqual(self.found(self.scan(), "record-long"), [])

    def test_record_over_the_byte_limit(self):
        self.table(("log", "LOG.md"))
        self.put("LOG.md", ("x" * 749 + "\n") * 50)                      # 37,500 bytes
        self.assertEqual(self.found(self.scan(), "record-long"), [])
        self.put("LOG.md", ("x" * 749 + "\n") * 50 + "x\n")
        self.assertEqual([x[3] for x in self.long_records(self.scan())], [(51, 300)])

    def test_status_files_of_units_are_counted(self):
        self.put("CLAUDE.md", "# P\n`u/`\n\n<!-- pa:units -->\n| Unit | Folder | Status file |\n"
                              "|---|---|---|\n| `a` | `u/a/` | `u/a/progress.md` |\n"
                              "| `b` | `u/b/` | `u/b/progress.md` |\n")
        self.put("u/a/progress.md", self.dated(9))
        self.put("u/b/progress.md", self.dated(8))
        self.assertEqual([x[:3] for x in self.history(self.scan())],
                         [("u/a/progress.md", "CLAUDE.md", 7)])

    def test_record_max_lines_setting(self):
        line, = self.table(("log", "LOG.md"))
        self.put("LOG.md", "- built the deck\n" * 20)
        self.assertEqual(self.found(self.scan(), "record-long"), [])
        self.put(self.CONFIG, json.dumps({"record_max_lines": 20}))
        self.assertEqual(self.found(self.scan(), "record-long"), [])     # the limit itself
        self.put("LOG.md", "- built the deck\n" * 21)
        self.assertEqual(self.long_records(self.scan()),
                         [("LOG.md", "CLAUDE.md", line, (21, 20))])
        self.put(self.CONFIG, json.dumps({"record_max_lines": 0}))
        self.put("LOG.md", "# Log\n")
        self.assertEqual([x[3] for x in self.long_records(self.scan())], [(1, 0)])
        self.put("LOG.md", "")
        self.assertEqual(self.found(self.scan(), "record-long"), [])     # no line at all

    def test_how_lines_are_counted(self):
        self.table(("decisions", "DECISIONS.md"))
        at_limit = ["x\n" * 299 + "x",                # last line without a line break
                    "x\n" * 300,
                    "x\r\n" * 299 + "x",
                    "x\r" * 299 + "x",
                    "\n" * 299 + "x"]                 # blank lines are lines
        for text in at_limit:
            self.put("DECISIONS.md", text)
            self.assertEqual(self.found(self.scan(), "record-long"), [], repr(text[:6]))
        over = ["x\n" * 300 + "x", "x\n" * 299 + "\nx", "x\n" * 300 + "\n", "x\r\n" * 300 + "x"]
        for text in over:
            self.put("DECISIONS.md", text)
            self.assertEqual([x[3] for x in self.long_records(self.scan())], [(301, 300)],
                             repr(text[:6]))

    def test_only_files_a_memory_row_names_of_that_kind(self):
        self.put("CLAUDE.md", "# P\n`unit/`\n")
        self.put("unit/CLAUDE.md", "<!-- pa:memory -->\n| Kind | File | When |\n|---|---|---|\n"
                                   "| log | `LOG.md` | x |\n")
        self.put("unit/LOG.md", "- built the deck\n" * 301)
        self.put("LOG.md", "- built the deck\n" * 301)       # long, but no row names it
        self.put("unit/NOTES.md", "- built the deck\n" * 301)
        self.assertEqual([x[:3] for x in self.long_records(self.scan())],
                         [("unit/LOG.md", "unit/CLAUDE.md", 4)])

    def test_the_kind_cell_is_read_like_the_other_memory_findings_do(self):
        self.table(("Log", "LOG.md"), ("DECISIONS", "DECISIONS.md"),
                   ("*annoyances*", "ANNOYANCES.md"), ("log file", "LOGFILE.md"),
                   ("annoyance", "ANNOYANCE.md"), ("facts", "FACTS.md"))
        for name in ("LOG.md", "DECISIONS.md", "ANNOYANCES.md", "LOGFILE.md", "ANNOYANCE.md",
                     "FACTS.md"):
            self.put(name, "- entry\n" * 301)
        self.assertEqual([x[0] for x in self.long_records(self.scan())],
                         ["ANNOYANCES.md", "DECISIONS.md", "LOG.md"])

    def test_one_finding_per_record(self):
        line, _ = self.table(("decisions", "DECISIONS.md"), ("log", "DECISIONS.md"))
        self.put(".claude/rules/more.md", "<!-- pa:memory -->\n| Kind | File | When |\n|---|---|---|\n"
                                          "| decisions | `DECISIONS.md` | x |\n")
        self.put("DECISIONS.md", "- 2026-01-02 chose X\n" * 301)
        self.assertEqual([x[:3] for x in self.long_records(self.scan())],
                         [("DECISIONS.md", "CLAUDE.md", line)])

    def test_records_that_are_not_counted(self):
        self.table(("decisions", "DECISIONS.md"), ("log", "LOG.md"))
        r = self.scan()                                        # both absent
        self.assertEqual((self.found(r, "record-long"),
                          self.paths(r, "missing-memory-file")),
                         ([], ["DECISIONS.md", "LOG.md"]))
        os.makedirs(os.path.join(self.root, "DECISIONS.md"))                # a folder
        self.put("LOG.md", b"- \x00\x00 binary entry\n" * 400)              # binary
        self.assertEqual(self.found(self.scan(), "record-long"), [])

    def test_cli_summary_counts_them(self):
        self.table(("log", "LOG.md"))
        self.put("LOG.md", "- built the deck\n" * 301)
        out = os.path.join(self.tmp, "scan.json")
        p = self.cli("--root", self.root, "--no-inbound", "--json", out)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout)["by_type"],
                         {"record-long": 1, "no-check": 1, "claude-name": 1})
        with open(out, encoding="utf-8") as f:
            f = [x for x in json.load(f)["findings"] if x["type"] == "record-long"]
        self.assertEqual([(x["id"], x["path"], tuple(map(int, RECORD.fullmatch(x["detail"]).groups()))) for x in f],
                         [("F1", "LOG.md", (301, 300))])

    # --- the two limits and the fingerprint

    def test_changing_a_limit_ends_the_no_change_shortcut(self):
        """The daily run skips on an unchanged fingerprint. A status file with
        seven dated lines is clean at the default and a finding at five, so
        the two settings must not share one fingerprint."""
        self.table(("status", "STATUS.md"))
        self.put("STATUS.md", self.dated(7))
        self.put(self.CONFIG, "{}")
        before = pc.fingerprint(self.root)
        self.assertEqual(self.found(self.scan(), "status-history"), [])
        self.put(self.CONFIG, json.dumps({"status_dated_lines": 5}))
        after = pc.fingerprint(self.root)
        self.assertNotEqual(after, before)
        r = self.scan()
        self.assertEqual(r["fingerprint"], after)
        self.assertEqual([x[3] for x in self.history(r)], [HISTORY % (7, 10, 5)])

    def test_together_with_the_other_memory_findings(self):
        self.table(("status", "STATUS.md"))
        self.put("STATUS.md", self.dated(9), age_days=20)       # stale, and full of history
        self.put("work/old.txt", "x", age_days=10)
        self.assertEqual([(f["type"], f["path"]) for f in self.scan()["findings"]],
                         [("status-history", "STATUS.md"), ("no-check", "CLAUDE.md"),
                          ("stale-status", "STATUS.md")])

    def test_both_types_follow_the_table_of_scan_and_markers(self):
        self.assertEqual(ps.FINDING_TYPES[5:10],
                         ("untagged", "unlinked", "status-history", "record-long", "no-check"))


# ------------------------------------------------------------------ discard

class DiscardTests(ScanCase):
    def test_discardable_items(self):
        self.put("CLAUDE.md", md("""
            # P
            `paper/` `keep/`

            <!-- pa:discard -->
            ## May be removed
            - `build/` — compiler output
            - `*.aux`
            - `cache-never-made/`

            <!-- pa:protected -->
            - `keep/`
            """))
        self.put("build/a.o")
        self.put("build/sub/b.o")
        self.put("paper/main.aux")
        self.put("paper/main.tex")
        self.put("paper/build/x.o")
        self.put("keep/old.aux")
        r = self.scan()
        got = [(f["path"], f["kind"]) for f in self.found(r, "discardable")]
        self.assertEqual(got, [("build", "dir"), ("paper/build", "dir"),
                               ("paper/main.aux", "file")])
        self.assertIn("build/", self.found(r, "discardable")[0]["detail"])
        self.assertEqual(self.found(r, "dead-pointer"), [])     # an absent cache is no pointer
        self.assertEqual(self.found(r, "unmapped"), [])         # `build/` is named by the rule

    def test_no_discard_marker_no_findings(self):
        self.put("CLAUDE.md", "# P\n`build/`\n")
        self.put("build/a.o")
        self.assertEqual(self.found(self.scan(), "discardable"), [])


# -------------------------------------------------------------- credentials

class CredentialTests(ScanCase):
    SECRET = "PLANTED-" + "Zx9" * 8

    def test_credential_like_files_are_listed_by_name_and_never_opened(self):
        creds = [".env", ".env.local", "deploy.pem", "keys/server.key", ".codex/config.toml",
                 ".mcp.json", "api.token", "my-secrets/notes.md", "svc-key.json"]
        for rel in creds:
            self.put(rel, "value = %s\n" % self.SECRET)
        self.put("CLAUDE.md", md("""
            # P
            @.env
            @deploy.pem
            [key](keys/server.key) `svc-key.json` `api.token` `my-secrets/`

            <!-- pa:rules -->
            - `my-secrets/notes.md`

            <!-- pa:memory -->
            | Kind | File | When |
            |---|---|---|
            | inbox | `api.token` | x |
            | status | `.env.local` | x |
            """))
        self.put("work/a.txt", "a")
        ext = put(self.tmp, "ext/.env", "ROOT=%s/work\n" % self.root)
        opened = []
        real_open = builtins.open

        def spy(file, *a, **k):
            opened.append(str(file))
            return real_open(file, *a, **k)

        with mock.patch("builtins.open", spy):
            r = ps.scan(self.root, external_ref_globs=[os.path.join(self.tmp, "ext", "*"),
                                                       os.path.join(self.tmp, "ext", ".*")])
            pc.fingerprint(self.root)
        self.assertTrue(any(p.endswith("CLAUDE.md") for p in opened))   # the spy works
        for rel in creds:
            self.assertFalse([p for p in opened if p.endswith(rel)], rel)
        self.assertNotIn(ext, opened)
        self.assertNotIn(self.SECRET, json.dumps(r))
        ents = dict((e["path"], e) for e in r["entries"])
        for name in (".env", ".env.local", "deploy.pem", ".mcp.json", "api.token",
                     "my-secrets", "svc-key.json"):
            self.assertTrue(ents[name].get("credential"), name)
        self.assertNotIn("credential", ents["work"])
        self.assertEqual([x["path"] for x in r["rule_files"]], ["CLAUDE.md"])
        self.assertEqual(r["inbound"], [])

    def test_default_reference_files_are_looked_up_under_home_only(self):
        self.put("CLAUDE.md", "# P\n`tools/`\n")
        self.put("tools/hook.py")
        put(self.home, ".claude/settings.json",
            json.dumps({"hooks": [{"command": "python3 '%s/tools/hook.py' --quiet" % self.root}]}))
        opened = []
        real_open = builtins.open

        def spy(file, *a, **k):
            opened.append(os.path.abspath(str(file)))
            return real_open(file, *a, **k)

        with mock.patch("builtins.open", spy):
            r = ps.scan(self.root)                     # default external_ref_globs
        self.assertEqual(r["inbound"], [{"from": os.path.join(self.home, ".claude",
                                                              "settings.json"),
                                         "to": "tools/hook.py"}])
        forbidden = [os.path.join(REAL_HOME, "Library", "LaunchAgents"),
                     os.path.join(REAL_HOME, ".config", "systemd"),
                     os.path.join(REAL_HOME, ".claude", "settings.json")]
        for p in opened:
            for bad in forbidden:
                self.assertFalse(p == bad or p.startswith(bad + os.sep), p)


# ------------------------------------------------------------------ inbound

class InboundTests(ScanCase):
    def setUp(self):
        ScanCase.setUp(self)
        self.put("CLAUDE.md", "# P\n`skills/` `tools/`\n")
        self.put("skills/x/SKILL.md")
        self.put("tools/run.py")

    def link(self, rel, target):
        p = os.path.join(self.tmp, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        os.symlink(target, p)
        return p

    def test_symlinks_under_the_parent_directory(self):
        a = self.link("other/abs", os.path.join(self.root, "skills", "x"))
        b = self.link("other/deep/rel", "../../my 项目 folder/tools/run.py")
        c = self.link("a/b/c/four", os.path.join(self.root, "skills"))
        self.link("a/b/c/d/five", os.path.join(self.root, "skills"))      # depth 5
        d = self.link("whole", self.root)
        self.link("other/elsewhere", os.path.join(self.tmp, "home"))
        put(self.tmp, "my 项目 folder2/skills/x")
        self.link("other/similar-name", os.path.join(self.tmp, "my 项目 folder2", "skills"))
        os.symlink("skills", os.path.join(self.root, "inside-link"))
        self.link("node_modules/pkg", os.path.join(self.root, "skills"))  # skipped directory
        r = self.scan()
        self.assertEqual(r["inbound"], sorted([
            {"from": a, "to": "skills/x"}, {"from": b, "to": "tools/run.py"},
            {"from": c, "to": "skills"}, {"from": d, "to": "."},
        ], key=lambda x: x["from"]))

    def test_inbound_false_skips_the_search(self):
        self.link("other/abs", os.path.join(self.root, "skills", "x"))
        self.assertEqual(self.scan(inbound=False)["inbound"], [])

    def test_paths_found_in_external_files(self):
        root = self.root
        plist = put(self.tmp, "ext/job.plist", plistlib.dumps(
            {"Label": "x", "ProgramArguments": ["python3", root + "/tools/run.py",
                                                "--root", root]}))
        binary = put(self.tmp, "ext/job2.plist", plistlib.dumps(
            {"WorkingDirectory": root + "/skills/x"}, fmt=plistlib.FMT_BINARY))
        cron = put(self.tmp, "ext/cron.txt",
                   "0 3 * * * python3 %s/tools/run.py --root %s >> /var/log/x.log\n" % (root, root)
                   + "5 3 * * * ls %s2/skills\n" % root)
        settings = put(self.tmp, "ext/settings.json", json.dumps(
            {"hooks": [{"command": "python3 '%s/tools/gone.py' --flag" % root}]},
            ensure_ascii=True))
        put(self.tmp, "ext/unrelated.txt", "nothing here\n")
        link = os.path.join(self.tmp, "ext", "skill-link")
        os.symlink(os.path.join(root, "skills", "x"), link)
        r = self.scan(external_ref_globs=[os.path.join(self.tmp, "ext", "*"), ""])
        self.assertEqual(r["inbound"], [
            {"from": cron, "to": "."}, {"from": cron, "to": "tools/run.py"},
            {"from": plist, "to": "."}, {"from": plist, "to": "tools/run.py"},
            {"from": binary, "to": "skills/x"},
            {"from": settings, "to": "."},
            {"from": link, "to": "skills/x"},
        ])

    def test_external_ref_globs_come_from_config_and_can_be_overridden(self):
        ref = put(self.tmp, "ext/a.service", "ExecStart=%s/tools/run.py\n" % self.root)
        self.put(".claude/project-architect/config.json",
                 json.dumps({"external_ref_globs": [os.path.join(self.tmp, "ext", "*.service")]}))
        self.assertEqual(ps.scan(self.root)["inbound"], [{"from": ref, "to": "tools/run.py"}])
        self.assertEqual(ps.scan(self.root, external_ref_globs=[])["inbound"], [])
        p = self.cli("--root", self.root, "--external-ref-glob", "")
        self.assertEqual(json.loads(p.stdout)["inbound"], [])
        p = self.cli("--root", self.root, "--no-inbound")
        self.assertEqual(json.loads(p.stdout)["inbound"], [])
        p = self.cli("--root", self.root)
        self.assertEqual(json.loads(p.stdout)["inbound"], [{"from": ref, "to": "tools/run.py"}])

    def test_tilde_in_a_glob_is_expanded(self):
        ref = put(self.home, "jobs/x.timer", "Unit=%s\n" % self.root)
        r = self.scan(external_ref_globs=["~/jobs/*.timer"])
        self.assertEqual(r["inbound"], [{"from": ref, "to": "."}])


# ------------------------------------------- resolution of relative pointers

class ResolutionTests(ScanCase):
    def test_tree_list_entries_are_read_from_the_root_not_found_elsewhere(self):
        self.put("CLAUDE.md", md("""
            # P
            Prose may say `docs/` loosely.

            <!-- pa:tree -->
            - `docs/` — guides
            - `unit/` — one unit

            <!-- pa:archive -->
            - `old/`
            """))
        self.put("unit/docs/a.md")
        self.put("unit/old/b.md")
        r = self.scan()
        got = [(f["path"], f["line"]) for f in self.found(r, "dead-pointer")]
        self.assertEqual(got, [("docs", 5), ("old", 9)])

    def test_dot_dot_paths(self):
        self.put("CLAUDE.md", md("""
            # P
            `group/` `shared/` `refs/`
            - `../sibling-project/x.md` leaves the project: not checked
            - [up](../elsewhere/y.md) too

            <!-- pa:rules -->
            - `refs/howto.md`
            """))
        self.put("refs/howto.md", md("""
            # How to
            - figures go to `../Thesis/Figs/` (said from a unit's point of view)
            - `../nothing/like/this/` cannot be checked from here
            - [a link is relative to this file](../shared/a.md)
            - [and this one is dead](../shared/gone.md)
            """))
        self.put("group/unit/CLAUDE.md", md("""
            # unit
            - `../Thesis/Figs/` and `../group.md` are my neighbours
            - `../Thesis/gone.tex` is not there
            - `../../shared/a.md` is the root's
            - `../../../far/away.md` leaves the project
            """))
        self.put("group/Thesis/Figs/f.png")
        self.put("group/group.md")
        self.put("shared/a.md")
        r = self.scan()
        got = [(f["rule_file"], f["path"], f["line"]) for f in self.found(r, "dead-pointer")]
        self.assertEqual(got, [("group/unit/CLAUDE.md", "group/Thesis/gone.tex", 3),
                               ("refs/howto.md", "shared/gone.md", 5)])

    def test_shortened_folder_names_and_listed_variants(self):
        self.put("CLAUDE.md", md("""
            # P
            `topics/`
            - moved from `self-balance/MATLAB/` to `resonance/MATLAB/`
            - `resonance/Python/` was never made
            - one name, four variants: `LCRbal_case1a/1b/2a/2b.m`, `Ch7_26/27/28`
            - `fig_loss_inductor/capacitor.png` are two figures
            - `guide.md` is gone although `user-guide.md` exists
            - `data/a/b.csv` is a path, and it is missing
            """))
        self.put("topics/big-topic-resonance/MATLAB/x.m")
        self.put("topics/big-topic-self-balance/MATLAB/y.m")
        self.put("topics/figs/fig_loss_inductor.png")
        self.put("topics/user-guide.md")
        self.put("topics/data/readme.txt")
        r = self.scan()
        got = [(f["path"], f["line"]) for f in self.found(r, "dead-pointer")]
        self.assertEqual(got, [("data/a/b.csv", 8), ("resonance/Python", 4)])
        mentions = [(f["path"], f["line"]) for f in self.found(r, "unresolved-mention")]
        self.assertEqual(mentions, [("guide.md", 7)])

    def test_a_slash_between_two_code_spans_excuses_nothing(self):
        # regression: "`a` / `b`" was read as a span holding an absolute path
        self.put("CLAUDE.md", "# P\n`work/`\n- files `work/a.m` / `work/b.m` and `work/gone.m`\n")
        self.put("work/a.m")
        self.put("work/b.m")
        self.assertEqual(self.paths(self.scan(), "dead-pointer"), ["work/gone.m"])

    def test_flow_chart_with_a_few_branch_marks_is_not_a_tree(self):
        self.put("CLAUDE.md", md("""
            # P

            ```
            1. Schedule (daily)

            2. Code (dump)
               exec('dump > backup.sql')

            3. Code (compress)
               // Compress backup.sql to backup.sql.gz

            4. IF (failed?)
               ├─ Pager (alert)
               └─ Email (failed)
            ```
            """))
        r = self.scan()
        self.assertEqual([f["type"] for f in r["findings"]], ["no-check"])          # no dead pointer from the drawing

    def test_attributes_and_identifiers_are_not_pointers(self):
        self.put("CLAUDE.md", md("""
            # P
            - data sits under `.json` (or `.binary`); use `.length`, never `process.env`
            - log with `console.log`; category `cs.AI`; DOI prefix `10.1109/`
            - the pair `.m`+`.slx`, written `.m+.slx`
            - but `.gitignore` and `app.log` are files
            """))
        r = self.scan()
        self.assertEqual(self.paths(r, "unresolved-mention"), [".gitignore", "app.log"])
        self.assertEqual(self.found(r, "dead-pointer"), [])

    def test_routing_table_cells_are_checked(self):
        # the earlier tool link-checked [text](target) only
        self.put("CLAUDE.md", md("""
            # P
            | When | Read |
            |---|---|
            | calling the API | `references/api.md` |
            | deploying | `references/deploy.md` §2 |
            | billing | `docs/missing.md` |
            """))
        self.put("references/api.md")
        self.put("references/deploy.md")
        r = self.scan()
        self.assertEqual([(f["path"], f["line"]) for f in self.found(r, "dead-pointer")],
                         [("docs/missing.md", 6)])

    def test_multi_level_workspace_named_from_the_unit(self):
        """Rule files of a layered project name things relative to the unit
        they describe; only what exists nowhere may be reported."""
        self.put("CLAUDE.md", md("""
            # Workspace

            ```
            workspace/
            ├── CLAUDE.md                      ← this file
            ├── .claude/
            │   ├── references/
            │   │   └── protocols.md           ← conventions
            │   └── templates/
            │       └── unit-skeleton/         ← copy to start a unit
            └── Projects/
                ├── _index.md                  ← index of every unit
                └── <group>/
                    ├── <group>.md
                    ├── Thesis/                ← shared book
                    └── <group>-<unit>/
                        ├── CLAUDE.md
                        └── STATUS.md
            ```

            | Need | Where |
            |---|---|
            | conventions | `.claude/references/protocols.md` |
            | every unit | `Projects/_index.md` |
            | a unit's state | `Projects/<group>/<group>-<unit>/STATUS.md` |
            | background, kept outside | `/elsewhere/kb/` — grep `text/pNNN.txt`, see `figures/figN_M.png` |

            <!-- pa:rules -->
            - `.claude/references/protocols.md`
            - `Projects/_index.md`
            """))
        self.put(".claude/references/protocols.md", md("""
            # Protocols
            - a unit folder is named `<group>-<unit>`, e.g. `Projects/Power/Power-rectifier`
            - scripts live in `MATLAB/`, plots in `MATLAB/plots/`, drafts in `Draft/`
            - figure scripts export to `../Thesis/Figs/`
            - cite by key (如 `smith2020`), 即 `smith2020.pdf` + `smith2020.md`
            - start from `unit-skeleton/MATLAB/_template.m`
            - data → `Python/_artifacts/` or `Python/data/`
            - caches (`.slxc` / `slprj/` / `__pycache__/`) may go
            - the steady-state runs are the `_SS.mat` files
            - check with `python3 .claude/scripts/check.py`
            """))
        self.put("Projects/_index.md", md("""
            # Index
            | Unit | Path |
            |---|---|
            | resonance | `Grid/Grid-resonance/` |
            | balance | `Grid/Grid-balance/` |
            | retired | ~~`Grid/Grid-old/`~~ |
            """))
        self.put("Projects/Grid/Grid.md", "> background\n")
        self.put("Projects/Grid/Thesis/Figs/f1.pdf")
        self.put("Projects/Grid/Grid-resonance/CLAUDE.md", md("""
            # resonance
            > background: `../Grid.md`
            - config: `MATLAB/sim/cfg.m`; figures: `MATLAB/plots/`; book: `../Thesis/`
            - moved here from `balance/MATLAB/`
            - plot with `sim/plot_like_source.m`, not `make_figs.m` (deleted)
            - data: `run1_SS.mat`, `run2_SS.mat`
            - status: `STATUS.md`
            """))
        self.put("Projects/Grid/Grid-resonance/STATUS.md", "now\n")
        self.put("Projects/Grid/Grid-resonance/MATLAB/sim/cfg.m")
        self.put("Projects/Grid/Grid-resonance/MATLAB/sim/plot_like_source.m")
        self.put("Projects/Grid/Grid-resonance/MATLAB/plots/p.m")
        self.put("Projects/Grid/Grid-resonance/MATLAB/slprj/cache.bin", b"\x00")
        self.put("Projects/Grid/Grid-resonance/MATLAB/run1_SS.mat", b"\x00")
        self.put("Projects/Grid/Grid-resonance/MATLAB/run2_SS.mat", b"\x00")
        self.put("Projects/Grid/Grid-resonance/Draft/d.md")
        self.put("Projects/Grid/Grid-balance/CLAUDE.md", "# balance\n- `MATLAB/` and `Python/data/`\n")
        self.put("Projects/Grid/Grid-balance/MATLAB/b.m")
        self.put("Projects/Grid/Grid-balance/Python/data/d.csv")
        self.put(".claude/templates/unit-skeleton/CLAUDE.md",
                 "# <unit>\n- `MATLAB/never_made.m` and `Draft/plan.md` belong to the copy\n")
        self.put(".claude/templates/unit-skeleton/MATLAB/_template.m")
        self.put(".claude/scripts/check.py")
        r = self.scan()
        self.assertEqual([x["path"] for x in r["rule_files"]],
                         ["CLAUDE.md", "Projects/Grid/Grid-balance/CLAUDE.md",
                          "Projects/Grid/Grid-resonance/CLAUDE.md",
                          ".claude/references/protocols.md", "Projects/_index.md"])
        got = [(f["rule_file"], f["token"], f["line"]) for f in self.found(r, "dead-pointer")]
        self.assertEqual(got, [
            # planted: path with directory part, and nowhere in the project
            (".claude/references/protocols.md", "Python/_artifacts/", 7),
        ])
        mentions = [(f["rule_file"], f["token"], f["line"])
                    for f in self.found(r, "unresolved-mention")]
        self.assertEqual(mentions, [
            # bare filename in a warning, outside any marker block
            ("Projects/Grid/Grid-resonance/CLAUDE.md", "make_figs.m", 5),
        ])
        self.assertEqual(self.found(r, "unmapped"), [])


# ------------------------------------------------------- nested rule files

class NestedRuleFileTests(ScanCase):
    def build(self):
        self.put("CLAUDE.md", md("""
            # P
            `units/` `vendor/` `samples/`

            <!-- pa:archive -->
            - `_归档_/`

            <!-- pa:protected -->
            - `received/` — as delivered, never edited
            """))
        self.put("units/a/CLAUDE.md", "# a\n`data/`\n`gone-a.md`\n")
        self.put("units/a/data/x.csv")
        self.put(".claude/templates/skeleton/CLAUDE.md", "# <unit>\n`MATLAB/gone-template.m`\n")
        self.put("_归档_/2024-copy/CLAUDE.md", "# another project\n`src/gone-archive.py`\n")
        self.put("received/pack/CLAUDE.md", "# theirs\n`gone-received.md`\n")
        self.put("vendor/lib/.git/HEAD", "ref")
        self.put("vendor/lib/CLAUDE.md", "# upstream\n`gone-upstream.md`\n")
        self.put("samples/demo/CLAUDE.md", "# demo\n`gone-sample.md`\n")

    def test_templates_archives_protected_areas_and_repositories_hold_no_rule_files(self):
        self.build()
        r = self.scan()
        self.assertEqual([x["path"] for x in r["rule_files"]],
                         ["CLAUDE.md", "samples/demo/CLAUDE.md", "units/a/CLAUDE.md"])
        self.assertEqual(self.paths(r, "unresolved-mention"),
                         ["samples/demo/gone-sample.md", "units/a/gone-a.md"])
        self.assertEqual(self.found(r, "dead-pointer"), [])

    def test_rule_scan_exclude_setting(self):
        self.build()
        self.put(".claude/project-architect/config.json",
                 json.dumps({"rule_scan_exclude": ["samples/**"], "external_ref_globs": []}))
        r = ps.scan(self.root)
        self.assertEqual([x["path"] for x in r["rule_files"]], ["CLAUDE.md", "units/a/CLAUDE.md"])
        self.assertEqual(self.paths(r, "unresolved-mention"), ["units/a/gone-a.md"])
        self.assertEqual(self.found(r, "dead-pointer"), [])

    def test_listing_one_under_pa_rules_includes_it(self):
        self.build()
        with open(os.path.join(self.root, "CLAUDE.md"), "a", encoding="utf-8") as f:
            f.write("\n<!-- pa:rules -->\n- `.claude/templates/skeleton/CLAUDE.md`\n"
                    "- the archive copy is described in `_归档_/2024-copy/CLAUDE.md`\n")
        r = self.scan()
        self.assertIn(".claude/templates/skeleton/CLAUDE.md", [x["path"] for x in r["rule_files"]])
        self.assertNotIn("_归档_/2024-copy/CLAUDE.md", [x["path"] for x in r["rule_files"]])
        self.assertIn(".claude/templates/skeleton/MATLAB/gone-template.m",
                      self.paths(r, "dead-pointer"))
        self.assertEqual(len(r["warnings"]), 1)          # the item that opens with words
        self.assertIn("pa:rules", r["warnings"][0])
        self.assertIn("CLAUDE.md:12", r["warnings"][0])

    def test_a_unit_naming_its_own_folder_does_not_map_the_roots_namesake(self):
        self.put("CLAUDE.md", "# P\n`unit/`\n")
        self.put("unit/CLAUDE.md", "# unit\n`data/` and the `figures` folder and `shared/x.md`\n")
        self.put("unit/data/a.csv")
        self.put("unit/figures/f.png")
        self.put("data/b.csv")               # the root's own data/: nobody names it
        self.put("figures/g.png")
        self.put("shared/x.md")              # named by the unit, exists at the root only
        r = self.scan()
        self.assertEqual(self.paths(r, "unmapped"), ["data", "figures"])


# ------------------------------------------------------------ marker blocks

class MarkerBlockTests(ScanCase):
    def test_only_the_token_that_opens_an_item_counts(self):
        self.put("CLAUDE.md", md("""
            # P
            `archive/` `sources/` `work/`

            <!-- pa:protected -->
            ## Red lines
            - `sources/raw/` — never edited or moved
            - never delete; superseded items move to `archive/`

            <!-- pa:discard -->
            - anything under `work/` that is regenerable
            """))
        for d in ("archive", "sources/raw", "work"):
            self.put(d + "/draft v1.md")
            self.put(d + "/draft v2.md")
        r = self.scan()
        # archive/ is not protected by the second item, work/ is not discardable
        self.assertEqual(self.paths(r, "parallel-versions"),
                         ["archive/draft v1.md", "work/draft v1.md"])
        self.assertEqual(self.found(r, "discardable"), [])

    def test_block_of_the_wrong_kind_is_ignored_with_a_warning(self):
        self.put("CLAUDE.md", md("""
            # P
            `keep/` `build/`

            <!-- pa:protected -->
            | Path | Why |
            |---|---|
            | `keep/` | never touched |

            <!-- pa:discard -->
            ```
            build/
            ```

            <!-- pa:archive -->
            """))
        self.put("keep/a v1.md")
        self.put("keep/a v2.md")
        self.put("build/x.o")
        r = self.scan()
        self.assertEqual(self.paths(r, "parallel-versions"), ["keep/a v1.md"])
        self.assertEqual(self.found(r, "discardable"), [])
        self.assertEqual(len(r["warnings"]), 3, r["warnings"])
        self.assertIn("pa:protected must be followed by a list, not a table", r["warnings"][0])
        self.assertIn("pa:discard must be followed by a list, not a code block", r["warnings"][1])
        self.assertIn("pa:archive has no list after it", r["warnings"][2])

    def test_folder_without_any_marker_still_gets_the_generic_checks(self):
        self.put("CLAUDE.md", "# P\n@big.md\n`work/` `gone/x.md`\n" + "line\n" * 200)
        self.put("big.md", "b\n" * 61)
        self.put("work/a v1.md")
        self.put("work/a v2.md")
        self.put("stray.txt")
        self.put("sub/.git/HEAD", "ref")
        os.symlink("nowhere", os.path.join(self.root, "work", "dangling"))
        r = self.scan()
        self.assertEqual(sorted(set(f["type"] for f in r["findings"])),
                         ["always-on-long", "broken-symlink", "dead-pointer", "heavy-import",
                          "nested-repo", "no-check", "parallel-versions", "unmapped"])
        self.assertEqual(r["warnings"], [])
        shutil.rmtree(self.root)
        os.makedirs(self.root)
        self.assertEqual([f["type"] for f in self.scan()["findings"]], ["no-entry-file"])


# --------------------------------------------- units, shared areas, pa:check

UNITS = md("""
    # P
    `projects/` `deliverables/` `tools/`

    <!-- pa:units -->
    ## Units
    | Unit | Folder | Status file |
    |---|---|---|
    | `sb` | `projects/sb/` | `projects/sb/STATUS.md` |
    | `res` | `projects/res/` | `projects/res/STATUS.md` |

    <!-- pa:shared -->
    ## Shared areas
    - `deliverables/`

    <!-- pa:check -->
    ## Check your work
    - `python3 tools/check.py --all` — must pass after any change
    """)
SB_ROW, RES_ROW, SHARED_ROW = 8, 9, 13


class UnitMarkerTests(ScanCase):
    def build(self, text=UNITS):
        self.put("CLAUDE.md", text)
        for unit in ("sb", "res"):
            self.put("projects/%s/STATUS.md" % unit, "# Status\n")
            self.put("projects/%s/work/a.txt" % unit, "a")
        self.put("projects/sb/STATUS.md", "- `deliverables/deck_sb.pptx`\n")
        self.put("deliverables/deck_sb.pptx", "x")
        self.put("tools/check.py", "x")

    def test_units_and_shared_markers_are_known_and_clean(self):
        self.build()
        r = self.scan()
        self.assertEqual(r["warnings"], [])
        self.assertEqual(r["findings"], [])

    def test_missing_folder_status_file_or_shared_directory_is_a_dead_pointer(self):
        self.build()
        shutil.rmtree(os.path.join(self.root, "projects", "res"))
        os.remove(os.path.join(self.root, "projects", "sb", "STATUS.md"))
        r = self.scan()
        # what is left, projects/sb/work/a.txt, is two folders that each hold one folder
        self.assertEqual([(f["type"], f["path"]) for f in r["findings"]
                          if f["type"] != "dead-pointer"],
                         [("single-child-chain", "projects")])
        self.assertEqual([(f["type"], f["path"], f["rule_file"], f["line"], f["token"])
                          for f in r["findings"] if f["type"] == "dead-pointer"],
                         [("dead-pointer", "projects/res", "CLAUDE.md", RES_ROW, "projects/res/"),
                          ("dead-pointer", "projects/res/STATUS.md", "CLAUDE.md", RES_ROW,
                           "projects/res/STATUS.md"),
                          ("dead-pointer", "projects/sb/STATUS.md", "CLAUDE.md", SB_ROW,
                           "projects/sb/STATUS.md")])

    def test_shared_directory_that_does_not_exist_is_a_dead_pointer(self):
        self.build(UNITS.replace("- `deliverables/`", "- `deliverables/`\n- `sources/raw/`"))
        r = self.scan()
        self.assertEqual([(f["path"], f["line"], f["token"]) for f in self.found(r, "dead-pointer")],
                         [("sources/raw", SHARED_ROW + 1, "sources/raw/")])
        self.assertEqual(r["warnings"], [])

    def test_unit_ids_are_never_read_as_paths(self):
        # README and Makefile read as file names anywhere else in a rule file
        self.build(UNITS.replace("| `sb` |", "| `README` |").replace("| `res` |", "| `Makefile` |"))
        os.rename(os.path.join(self.root, "deliverables", "deck_sb.pptx"),
                  os.path.join(self.root, "deliverables", "deck_README.pptx"))
        self.put("projects/sb/STATUS.md", "- `deliverables/deck_README.pptx`\n")
        r = self.scan()
        self.assertEqual((r["findings"], r["warnings"]), ([], []))

    def test_paths_of_a_pa_check_command_are_checked_like_any_other(self):
        self.build()
        os.remove(os.path.join(self.root, "tools", "check.py"))
        r = self.scan()
        self.assertEqual([(f["path"], f["line"], f["token"]) for f in r["findings"]],
                         [("tools/check.py", SHARED_ROW + 4, "tools/check.py")])

    def test_unit_id_that_is_not_letters_digits_or_dash_is_a_warning(self):
        self.build(UNITS.replace("| `sb` |", "| self balance |"))
        os.remove(os.path.join(self.root, "projects", "sb", "STATUS.md"))
        r = self.scan()
        self.assertEqual(r["warnings"], ["CLAUDE.md:%d: pa:units: unit id must be letters, digits "
                                         "and '-'; this row is ignored" % SB_ROW])
        # the row's paths are still checked
        self.assertEqual([(f["type"], f["path"], f["line"]) for f in self.found(r, "dead-pointer")],
                         [("dead-pointer", "projects/sb/STATUS.md", SB_ROW)])

    def test_wrong_block_kind_is_ignored_with_a_warning(self):
        self.put("CLAUDE.md", md("""
            # P
            `projects/`
            <!-- pa:units -->
            - `sb` works in `projects/sb/`
            <!-- pa:shared -->
            | Area | Note |
            |---|---|
            | `projects/` | x |
            <!-- pa:check -->
            ```
            make test
            ```
            """))
        os.makedirs(os.path.join(self.root, "projects"))
        r = self.scan()
        self.assertEqual(r["warnings"], [
            "CLAUDE.md:3: pa:units must be followed by a table, not a list; ignored",
            "CLAUDE.md:5: pa:shared must be followed by a list, not a table; ignored",
            "CLAUDE.md:9: pa:check must be followed by a list, not a code block; ignored"])

    def test_units_and_shared_of_a_nested_rule_file_are_read_in_its_folder(self):
        self.put("CLAUDE.md", "# P\n`projects/`\n<!-- pa:check -->\n- `make test`\n")
        text = md("""
            # sb
            <!-- pa:units -->
            | Unit | Folder | Status file |
            |---|---|---|
            | `sb` | `.` | `STATUS.md` |
            | `res` | `../res/` | `../res/STATUS.md` |

            <!-- pa:shared -->
            - `figures/`
            """)
        self.put("projects/sb/CLAUDE.md", text)
        self.put("projects/sb/STATUS.md", "- `figures/fig_sb.png`\n")
        self.put("projects/res/STATUS.md", "s")
        self.put("projects/sb/figures/fig_sb.png", "x")
        r = self.scan()
        self.assertEqual((r["findings"], r["warnings"]), ([], []))
        os.remove(os.path.join(self.root, "projects", "sb", "STATUS.md"))
        r = self.scan()
        # the missing file is one dead pointer, not a dead pointer plus an
        # unlinked finding for every shared item of that unit
        self.assertEqual([(f["type"], f["path"], f["rule_file"], f["line"], f["token"])
                          for f in r["findings"]],
                         [("dead-pointer", "projects/sb/STATUS.md", "projects/sb/CLAUDE.md", 5,
                           "STATUS.md")])
        shutil.rmtree(os.path.join(self.root, "projects", "sb", "figures"))
        self.assertEqual(self.paths(self.scan(), "dead-pointer"),
                         ["projects/sb/STATUS.md", "projects/sb/figures"])


# --------------------------------------------------------------- pa:check

NO_CHECK_DETAIL = ("the entry file has no pa:check list: nothing says how to tell that work "
                   "in this project is correct")


class NoCheckTests(ScanCase):
    def no_check(self, r):
        return [(f["path"], f["rule_file"], f.get("line"), f["detail"])
                for f in self.found(r, "no-check")]

    def test_entry_file_without_pa_check(self):
        self.put("CLAUDE.md", "# P\n`notes/`\n")
        self.put("notes/a.md")
        r = self.scan()
        self.assertEqual(self.no_check(r), [("CLAUDE.md", "CLAUDE.md", None, NO_CHECK_DETAIL)])
        self.assertEqual([f["type"] for f in r["findings"]], ["no-check"])
        self.assertEqual(r["warnings"], [])

    def test_entry_file_with_a_pa_check_list(self):
        for block in ("<!-- pa:check -->\n## Check your work\n"
                      "- `python3 tools/check.py --all` — must pass after any change\n",
                      "<!-- pa:check -->\n- every figure can be rebuilt from a script\n",
                      "<!-- pa:check -->\n"
                      "- `<command that validates the project>` — must pass after any change\n"):
            self.put("CLAUDE.md", "# P\n`notes/`\n\n" + block)
            self.put("notes/a.md")
            r = self.scan()
            self.assertEqual((self.found(r, "no-check"), r["warnings"]), ([], []), block)

    def test_marker_without_a_list_counts_as_absent(self):
        self.put("CLAUDE.md", "# P\n`notes/`\n\n<!-- pa:check -->\nThese may help.\n")
        self.put("notes/a.md")
        r = self.scan()
        self.assertEqual(self.no_check(r), [("CLAUDE.md", "CLAUDE.md", 4, NO_CHECK_DETAIL)])
        self.assertEqual(r["warnings"], ["CLAUDE.md:4: pa:check has no list after it; it names nothing"])
        self.put("CLAUDE.md", "# P\n`notes/`\n<!-- pa:check -->\n")
        self.assertEqual(self.no_check(self.scan()), [("CLAUDE.md", "CLAUDE.md", 3, NO_CHECK_DETAIL)])

    def test_only_the_entry_file_counts(self):
        self.put("CLAUDE.md", "# P\n`notes/` `unit/`\n")
        self.put("notes/a.md")
        self.put("unit/CLAUDE.md", "<!-- pa:check -->\n- `make test`\n")
        self.put(".claude/rules/checks.md", "<!-- pa:check -->\n- `make test`\n")
        self.assertEqual(self.no_check(self.scan()),
                         [("CLAUDE.md", "CLAUDE.md", None, NO_CHECK_DETAIL)])
        self.put("CLAUDE.md", "# P\n`notes/` `unit/`\n\n<!-- pa:check -->\n- `make test`\n")
        self.assertEqual(self.found(self.scan(), "no-check"), [])

    def test_entry_file_under_another_name(self):
        self.put("AGENTS.md", "# P\n`notes/`\n")
        self.put("notes/a.md")
        self.assertEqual(self.no_check(self.scan()),
                         [("AGENTS.md", "AGENTS.md", None, NO_CHECK_DETAIL)])
        os.remove(os.path.join(self.root, "AGENTS.md"))
        self.put(".claude/CLAUDE.md", "# P\n`notes/`\n")
        self.assertEqual(self.no_check(self.scan()),
                         [(".claude/CLAUDE.md", ".claude/CLAUDE.md", None, NO_CHECK_DETAIL)])

    def test_no_entry_file_or_none_that_can_be_read(self):
        self.put("notes/a.md")
        self.assertEqual([f["type"] for f in self.scan()["findings"]], ["no-entry-file"])
        self.put("CLAUDE.md", b"# P\n\x00\x00binary\x00")
        self.assertEqual(self.scan()["findings"], [])
        self.put("CLAUDE.md", "# P\n`notes/`\n<!-- pa:check -->\n- `make test`\n")
        self.assertEqual(self.scan()["findings"], [])

    def test_nothing_else_depends_on_it(self):
        # information only: with or without it every other finding is the same
        self.put("CLAUDE.md", "# P\n`gone/x.md`\n")
        without = self.scan()
        self.put("CLAUDE.md", "# P\n`gone/x.md`\n<!-- pa:check -->\n- `make test`\n")
        with_check = self.scan()
        self.assertEqual([f["type"] for f in without["findings"]], ["dead-pointer", "no-check"])
        self.assertEqual([f["type"] for f in with_check["findings"]], ["dead-pointer"])
        self.assertEqual(without["findings"][0], dict(with_check["findings"][0], id="F1"))
        self.assertEqual(without["rule_files"][0]["lines"], 2)
        self.assertEqual(with_check["rule_files"][0]["lines"], 4)


# ------------------------------------------------- items of the shared areas

class SharedAreaTests(ScanCase):
    def build(self, rule=UNITS):
        self.put("CLAUDE.md", rule)
        for unit in ("sb", "res"):
            self.put("projects/%s/STATUS.md" % unit, "# Status\n")
        self.put("tools/check.py", "x")

    def put_items(self, *names, area="deliverables"):
        for n in names:
            rel = "%s/%s" % (area, n)
            if n.endswith("/"):
                os.makedirs(os.path.join(self.root, rel), exist_ok=True)
            else:
                self.put(rel, "x")

    def test_item_whose_name_carries_no_unit_id_is_untagged(self):
        self.build()
        self.put_items("deck_sb.pptx", "notes.pdf", "resonance.pdf", "wsb.pptx",
                       "SB_notes.md", "RES_2026.pdf", "sb")
        r = self.scan()
        self.assertEqual(self.paths(r, "untagged"),
                         ["deliverables/notes.pdf", "deliverables/resonance.pdf",
                          "deliverables/wsb.pptx"])
        f = self.found(r, "untagged")[1]
        self.assertEqual((f["path"], f["rule_file"], f["line"]), ("deliverables/resonance.pdf",
                                                                 "CLAUDE.md", SHARED_ROW))
        self.assertIn("`deliverables/`", f["detail"])
        self.assertIn("sb", f["detail"])
        self.assertIn("res", f["detail"])

    def test_unit_id_matches_as_a_whole_token(self):
        text = UNITS.replace("| `res` | `projects/res/` | `projects/res/STATUS.md` |",
                             "| `res` | `projects/res/` | `projects/res/STATUS.md` |\n"
                             "| `tp-a` | `projects/tpa/` | `projects/tpa/STATUS.md` |")
        self.build(text)
        self.put("projects/tpa/STATUS.md", "s")
        # separators: _ - + . space, and the start or the end of the name
        self.put_items("deck_sb.pptx", "sb deck.pptx", "deck sb.pptx", "deck sb", "sb+res.pptx",
                       "2026-01-15_group-meeting_sb+res.pptx", "my-sb-notes.docx", "report.sb.pdf",
                       "draft-v2_sb.pdf", "x_tp-a.pdf", "2026_tp-a+b.pdf", "tp-a")
        self.assertEqual(self.paths(self.scan(), "untagged"), [])
        # a unit id inside a longer word is not a token of its own: letters,
        # digits and CJK characters on either side are no separator
        self.put_items("resonance.pdf", "wsb.pptx", "sb2.pdf", "x_tpa.pdf", "x_tp-a2.pdf",
                       "usb_drive.md", "tp-axy.pdf", "超级sb.pdf", "数字2res.md")
        self.assertEqual(self.paths(self.scan(), "untagged"), [
            "deliverables/resonance.pdf", "deliverables/sb2.pdf", "deliverables/tp-axy.pdf",
            "deliverables/usb_drive.md", "deliverables/wsb.pptx", "deliverables/x_tp-a2.pdf",
            "deliverables/x_tpa.pdf", "deliverables/数字2res.md", "deliverables/超级sb.pdf"])

    def test_dotfiles_rule_files_and_nested_repositories_are_left_alone(self):
        self.build()
        self.put_items(".gitkeep", "CLAUDE.md", "notes.pdf")
        self.put_items("x.txt", area="deliverables/.cache")
        self.put_items("HEAD", area="deliverables/vendor/.git")
        self.put_items("README.md", area="deliverables/vendor")
        r = self.scan()
        self.assertEqual(self.paths(r, "untagged"), ["deliverables/notes.pdf"])

    def test_only_items_directly_inside_are_items(self):
        self.build()
        self.put_items("deck_sb.pptx", "notes.pdf", "old_sb/notes.pdf")
        self.assertEqual(self.paths(self.scan(), "untagged"), ["deliverables/notes.pdf"])

    def test_directories_are_items_too(self):
        self.build()
        self.put_items("talks_res/", "talks/", "deck_sb.pptx")
        self.assertEqual([(f["path"], f.get("kind")) for f in self.found(self.scan(), "untagged")],
                         [("deliverables/talks", "dir")])

    def test_shared_area_without_any_unit_declared(self):
        self.build(md("""
            # P
            `deliverables/`

            <!-- pa:shared -->
            - `deliverables/`

            <!-- pa:check -->
            - `python3 tools/check.py`
            """))
        self.put_items("deck.pptx", "notes.pdf")
        r = self.scan()
        self.assertEqual(self.paths(r, "untagged"), ["deliverables/deck.pptx", "deliverables/notes.pdf"])
        self.assertIn("pa:units", self.found(r, "untagged")[0]["detail"])

    def test_shared_area_of_a_nested_rule_file(self):
        self.build("# P\n`projects/`\n<!-- pa:check -->\n- `make test`\n")
        self.put("projects/sb/CLAUDE.md", md("""
            # sb
            <!-- pa:units -->
            | Unit | Folder | Status file |
            |---|---|---|
            | `sb` | `.` | `STATUS.md` |

            <!-- pa:shared -->
            - `figures/`
            - `figures/`
            """))
        self.put("projects/sb/figures/fig_sb.png", "x")
        self.put("projects/sb/figures/loose.png", "x")
        self.put("projects/res/figures/other.png", "x")
        r = self.scan()
        # listed twice: one finding; and only the area that rule file governs
        self.assertEqual([(f["path"], f["rule_file"], f["line"]) for f in self.found(r, "untagged")],
                         [("projects/sb/figures/loose.png", "projects/sb/CLAUDE.md", 8)])

    def test_name_spelled_in_another_normalisation(self):
        self.build(UNITS.replace("| `sb` |", "| `café` |"))
        self.put_items("deck_café.pdf", "notes.pdf")
        self.assertEqual(self.paths(self.scan(), "untagged"), ["deliverables/notes.pdf"])

    def test_shared_area_named_with_another_case_than_the_disk(self):
        self.build(UNITS.replace("- `deliverables/`", "- `Deliverables/`"))
        self.put_items("notes.pdf")
        if not ps._case_insensitive_fs(self.root):
            # a case-sensitive disk: `Deliverables/` names nothing that exists
            self.skipTest("case-sensitive file system")
        self.assertEqual(self.paths(self.scan(), "untagged"), ["deliverables/notes.pdf"])

    def test_no_shared_marker_and_no_items_mean_no_findings(self):
        self.build(UNITS.replace("<!-- pa:shared -->\n## Shared areas\n- `deliverables/`\n", ""))
        self.put_items("notes.pdf")
        self.assertEqual(self.found(self.scan(), "untagged"), [])
        os.remove(os.path.join(self.root, "deliverables", "notes.pdf"))
        self.build()
        self.assertEqual(self.found(self.scan(), "untagged"), [])

    # --- unlinked

    def links(self, r):
        return [(f["path"], f["unit"], f["status_file"]) for f in self.found(r, "unlinked")]

    def test_tagged_item_missing_from_its_status_file_is_unlinked(self):
        self.build()
        self.put("projects/sb/STATUS.md", "- `deliverables/deck_sb.pptx`\n")
        self.put_items("deck_sb.pptx", "fig_sb.pdf", "talk_sb+res/", "x_res.pdf", "notes.pdf")
        r = self.scan()
        # one finding per missing link: an item with two ids needs both files
        self.assertEqual(self.links(r), [
            ("deliverables/fig_sb.pdf", "sb", "projects/sb/STATUS.md"),
            ("deliverables/talk_sb+res", "res", "projects/res/STATUS.md"),
            ("deliverables/talk_sb+res", "sb", "projects/sb/STATUS.md"),
            ("deliverables/x_res.pdf", "res", "projects/res/STATUS.md")])
        f = self.found(r, "unlinked")[0]
        self.assertEqual((f["rule_file"], f["line"], f["kind"]), ("CLAUDE.md", SHARED_ROW, "file"))
        self.assertIn("`projects/sb/STATUS.md`", f["detail"])
        self.assertIn("`deliverables/fig_sb.pdf`", f["detail"])
        self.assertEqual([x["type"] for x in r["findings"]],
                         ["untagged"] + ["unlinked"] * 4)

    def test_status_file_names_an_item_from_the_root_or_from_its_own_folder(self):
        self.build()
        self.put("projects/sb/STATUS.md", "\n".join([
            "- `deliverables/a_sb.pdf`",
            "- [deck](../../deliverables/b_sb.pdf)",
            "- `./deliverables/c_sb.pdf`",
            "- `deliverables/draft v2_sb.pdf`",
            "- uses deliverables/e_sb.pdf in chapter 3.",
            "- `deliverables/f_sb.pdf#page=3`",
            "- `../../deliverables/g_sb.pdf`",
            "- [talk](deliverables/talk%20sb/) talks/ folder",
            "",
        ]))
        self.put_items("a_sb.pdf", "b_sb.pdf", "c_sb.pdf", "draft v2_sb.pdf", "e_sb.pdf",
                       "f_sb.pdf", "g_sb.pdf", "talk sb/")
        self.assertEqual(self.links(self.scan()), [])

    def test_a_mention_inside_a_longer_path_is_no_link(self):
        self.build()
        self.put("projects/sb/STATUS.md", "\n".join([
            "- `archive/deliverables/old_sb.pdf` was replaced",
            "- backup at deliverables/x_sb.pdf.bak",
            "- `projects/sb/deliverables/y_sb.pdf`",
            "- see also `docs/x_sb.pdf`",
            "",
        ]))
        self.put_items("old_sb.pdf", "x_sb.pdf", "y_sb.pdf")
        self.assertEqual(self.links(self.scan()), [
            ("deliverables/old_sb.pdf", "sb", "projects/sb/STATUS.md"),
            ("deliverables/x_sb.pdf", "sb", "projects/sb/STATUS.md"),
            ("deliverables/y_sb.pdf", "sb", "projects/sb/STATUS.md")])

    def test_status_file_may_list_items_whose_names_lack_its_id(self):
        self.build()
        self.put("projects/sb/STATUS.md", "- `deliverables/deck_sb.pptx`\n")
        self.put("projects/res/STATUS.md", "- `deliverables/notes.pdf`\n- `deliverables/deck_sb.pptx`\n")
        self.put_items("deck_sb.pptx", "notes.pdf")
        r = self.scan()
        self.assertEqual(self.found(r, "unlinked"), [])
        self.assertEqual(self.paths(r, "untagged"), ["deliverables/notes.pdf"])

    def test_status_file_that_is_gone_is_one_dead_pointer(self):
        self.build()
        self.put_items("fig_sb.pdf")
        os.remove(os.path.join(self.root, "projects", "sb", "STATUS.md"))
        r = self.scan()
        self.assertEqual([(f["type"], f["path"]) for f in r["findings"]],
                         [("dead-pointer", "projects/sb/STATUS.md")])

    def test_status_file_that_cannot_be_read_is_a_warning(self):
        self.build()
        self.put("projects/sb/STATUS.md", b"\x00\x00binary\x00")
        self.put_items("deck_sb.pptx", "fig_sb.pdf")
        r = self.scan()
        self.assertEqual(self.found(r, "unlinked"), [])
        self.assertEqual(r["warnings"], ["cannot read the status file `projects/sb/STATUS.md` of "
                                         "unit sb; the links of that unit were not checked"])
        os.remove(os.path.join(self.root, "projects", "sb", "STATUS.md"))
        self.put("projects/sb/STATUS.md", "text again")
        self.assertEqual(len(self.links(self.scan())), 2)

    def test_unit_whose_row_names_no_status_file_is_not_checked(self):
        self.build(UNITS.replace("| `res` | `projects/res/` | `projects/res/STATUS.md` |",
                                 "| `res` | `projects/res/` | |"))
        self.put("projects/sb/STATUS.md", "- `deliverables/deck_sb.pptx`\n")
        self.put_items("deck_sb.pptx", "x_res.pdf")
        self.assertEqual(self.links(self.scan()), [])

    def test_name_written_in_the_status_file_in_another_normalisation(self):
        self.build()
        self.put("projects/sb/STATUS.md", "- `deliverables/résumé_sb.pdf`\n")
        self.put_items("résumé_sb.pdf")
        self.assertEqual(self.links(self.scan()), [])

    def test_name_written_in_the_status_file_in_another_case(self):
        self.build()
        self.put("projects/sb/STATUS.md", "- `Deliverables/DECK_sb.pptx`\n")
        self.put_items("deck_sb.pptx")
        self.assertEqual(self.links(self.scan()),
                         [] if ps._case_insensitive_fs(self.root) else
                         [("deliverables/deck_sb.pptx", "sb", "projects/sb/STATUS.md")])

    def test_status_file_read_from_a_rule_file_in_a_unit_folder(self):
        self.build("# P\n`projects/`\n<!-- pa:check -->\n- `make test`\n")
        self.put("projects/sb/CLAUDE.md", md("""
            # sb
            <!-- pa:units -->
            | Unit | Folder | Status file |
            |---|---|---|
            | `sb` | `.` | `STATUS.md` |

            <!-- pa:shared -->
            - `figures/`
            """))
        self.put("projects/sb/STATUS.md", "- [fig](figures/fig_sb.png)\n- `figures/plot_sb.png`\n")
        self.put("projects/sb/figures/fig_sb.png", "x")
        self.put("projects/sb/figures/plot_sb.png", "x")
        self.put("projects/sb/figures/other_sb.png", "x")
        r = self.scan()
        self.assertEqual([(f["path"], f["unit"], f["status_file"], f["rule_file"], f["line"])
                          for f in self.found(r, "unlinked")],
                         [("projects/sb/figures/other_sb.png", "sb", "projects/sb/STATUS.md",
                           "projects/sb/CLAUDE.md", 8)])


class SharedNameTests(unittest.TestCase):
    """The two pure tests behind untagged and unlinked."""

    def test_carries_unit(self):
        for yes in ("sb", "sb deck.pptx", "deck sb", "deck_sb.pptx", "my-sb-notes", "a+b_sb",
                    "report.sb.pdf", "2026_sb+res.pptx", "SB_notes.md"):
            self.assertTrue(ps.carries_unit(yes, "sb"), yes)
        for no in ("resonance.pdf", "wsb.pptx", "sb2.pdf", "\u8d85\u7ea7sb.pdf", ""):
            self.assertFalse(ps.carries_unit(no, "sb"), no)
        # an id with a dash is one token; case and normalisation do not count
        self.assertTrue(ps.carries_unit("2026_tp-a.pdf", "TP-A"))
        self.assertFalse(ps.carries_unit("2026_tpa.pdf", "tp-a"))
        self.assertTrue(ps.carries_unit("re\u0301sume\u0301_sb.pdf", "sb"))
        self.assertTrue(ps.carries_unit("deck_cafe\u0301.pdf", "caf\u00e9"))
        self.assertFalse(ps.carries_unit("", "sb"))

    def test_names_path(self):
        text = "\n".join([
            "- `deliverables/a.pdf`",
            "- [b](../../deliverables/b.pdf)",
            "- uses deliverables/c draft.pdf in chapter 3.",
            "- `deliverables/d.pdf#page=3`",
            "- `archive/deliverables/old.pdf`",
            "- backup at deliverables/x.pdf.bak",
            "- `projects/sb/deliverables/y.pdf`",
            "- see also `docs/x.pdf`",
            "- `deliverables/deck/` and deliverables/deck/fig 1.png",
            "",
        ])
        for path in ("deliverables/a.pdf", "../../deliverables/b.pdf", "deliverables/c draft.pdf",
                     "deliverables/d.pdf", "docs/x.pdf"):
            self.assertTrue(ps._names_path(text, path), path)
        for path in ("deliverables/b.pdf", "deliverables/old.pdf", "deliverables/x.pdf",
                     "deliverables/y.pdf", "docs/x.pd", "deliverables/"):
            self.assertFalse(ps._names_path(text, path), path)
        # a file is not named by a longer name that starts with it; a folder is
        self.assertFalse(ps._names_path(text, "deliverables/deck"))
        self.assertTrue(ps._names_path(text, "deliverables/deck", True))
        self.assertTrue(ps._names_path("- `deliverables/deck/`", "deliverables/deck", True))
        self.assertTrue(ps._names_path("`a.pdf`", "a.pdf"))
        self.assertFalse(ps._names_path("`pa.pdf`", "a.pdf"))
        self.assertTrue(ps._names_path("(a.pdf)", "a.pdf"))
        self.assertTrue(ps._names_path("[a.pdf]", "a.pdf"))
        self.assertTrue(ps._names_path("a.pdf, b.pdf", "a.pdf"))


# ------------------------------------------- skipped names and pa:discard

class DiscardSkippedTests(ScanCase):
    def build(self, *globs):
        self.put("CLAUDE.md", "# P\n`src/`\n\n<!-- pa:discard -->\n"
                 + "".join("- `%s`\n" % g for g in globs))
        self.put("src/main.py")
        self.put("src/__pycache__/main.cpython-311.pyc", b"\x00")
        self.put("src/pkg/__pycache__/x.pyc", b"\x00")
        self.put("node_modules/dep/index.js")
        self.put(".DS_Store", b"\x00")
        self.put("src/.DS_Store", b"\x00")
        self.put(".git/config", "x")
        self.put(".claude/project-architect/trash/20260102-030405/__pycache__/t.pyc", b"\x00")

    def test_a_listed_cache_is_found_although_its_name_is_skipped(self):
        self.build("__pycache__/", ".DS_Store")
        r = self.scan()
        got = [(f["path"], f["kind"]) for f in self.found(r, "discardable")]
        self.assertEqual(got, [(".DS_Store", "file"), ("src/.DS_Store", "file"),
                               ("src/__pycache__", "dir"), ("src/pkg/__pycache__", "dir")])
        # still skipped everywhere else
        self.assertEqual([e["path"] for e in r["entries"]], [".claude", "CLAUDE.md", "src"])
        self.assertEqual([f["type"] for f in r["findings"]], ["discardable"] * 4 + ["no-check"])

    def test_unlisted_skipped_names_stay_invisible(self):
        self.build("build/", "*.pyc")
        r = self.scan()
        self.assertEqual([f["type"] for f in r["findings"]], ["no-check"])

    def test_repository_data_and_the_state_directory_cannot_be_listed(self):
        self.build(".git/", ".git", ".claude/project-architect/", "**", "node_modules")
        r = self.scan()
        got = self.paths(r, "discardable")
        self.assertIn("node_modules", got)
        for path in got:
            self.assertFalse(path == ".git" or path.startswith((".git/", ".claude/project-architect")),
                             path)

    def test_cache_inside_a_discardable_or_protected_or_foreign_place(self):
        self.put("CLAUDE.md", md("""
            # P
            `build/` `keep/` `vendor/`

            <!-- pa:discard -->
            - `build/`
            - `__pycache__/`

            <!-- pa:protected -->
            - `keep/`
            """))
        self.put("build/__pycache__/a.pyc", b"\x00")
        self.put("keep/__pycache__/b.pyc", b"\x00")
        self.put("vendor/lib/.git/HEAD", "ref")
        self.put("vendor/lib/__pycache__/c.pyc", b"\x00")
        r = self.scan()
        self.assertEqual(self.paths(r, "discardable"), ["build"])

    def test_fingerprint_only_changes_with_a_listed_cache(self):
        self.build("__pycache__/")
        before = self.cli("--root", self.root, "--fingerprint-only").stdout
        self.put("node_modules/dep/more.js")
        self.assertEqual(self.cli("--root", self.root, "--fingerprint-only").stdout, before)
        self.put("tools/__pycache__/t.pyc", b"\x00")
        os.rmdir                                         # (nothing is removed by the scanner)
        after = self.cli("--root", self.root, "--fingerprint-only").stdout
        self.assertNotEqual(after, before)
        self.assertRegex(after, r"^[0-9a-f]{40}\n$")


# ------------------------------------------- state directory and generality

class StateAndSourceTests(ScanCase):
    def test_state_directory_moved_by_config_is_not_scanned(self):
        self.put("CLAUDE.md", "# P\n`meta/`\n")
        self.put(".claude/project-architect/config.json", json.dumps({"state_dir": "meta/pa"}))
        self.put("meta/pa/reports/r v1.md")
        self.put("meta/pa/reports/r v2.md")
        self.put("meta/pa/CLAUDE.md", "`gone/in-state.md`\n")
        os.symlink("nowhere", os.path.join(self.root, "meta", "pa", "dangling"))
        r = self.scan()
        self.assertEqual([f["type"] for f in r["findings"]], ["no-check"])
        self.assertEqual([x["path"] for x in r["rule_files"]], ["CLAUDE.md"])
        self.assertEqual(r["symlinks"], [])

    def test_state_directory_named_by_the_environment(self):
        self.put("CLAUDE.md", "# P\n`_pa/`\n")
        self.put("_pa/trash/x v1.md")
        self.put("_pa/trash/x v2.md")
        os.environ[pc.STATE_DIR_ENV] = "_pa"
        self.assertEqual([f["type"] for f in self.scan()["findings"]], ["no-check"])
        os.environ.pop(pc.STATE_DIR_ENV)
        self.assertEqual(self.paths(self.scan(), "parallel-versions"), ["_pa/trash/x v1.md"])

    def test_status_is_compared_with_content_only(self):
        self.put("CLAUDE.md", md("""
            # P
            `work/` `old/` `build/` `vendor/`

            <!-- pa:memory -->
            | Kind | File | When |
            |---|---|---|
            | status | `STATUS.md` | x |
            | log | `LOG.md` | x |

            <!-- pa:archive -->
            - `old/`

            <!-- pa:discard -->
            - `build/`
            """), age_days=1)
        self.put("STATUS.md", "now\n", age_days=30)
        self.put("work/a.txt", "a", age_days=29)
        # newer, but none of it is work on the project's content
        self.put("LOG.md", "l")
        self.put("old/x.txt")
        self.put("build/x.o")
        self.put("vendor/lib/.git/HEAD", "ref")
        self.put("vendor/lib/x.c")
        self.put(".claude/settings.json", "{}")
        self.put(".env", "K=v")
        self.assertEqual(self.found(self.scan(), "stale-status"), [])
        self.put("work/b.txt", "b")
        self.assertEqual(self.paths(self.scan(), "stale-status"), ["STATUS.md"])

    def test_source_is_generic_and_portable(self):
        with open(SCAN, encoding="utf-8") as f:
            src = f.read()
        self.assertNotIn(REAL_HOME, src)
        self.assertNotIn(os.path.basename(REAL_HOME), src)
        for needle in ("/Users/", "/home/", "LaunchAgents", "settings.json"):
            self.assertNotIn(needle, src, needle)          # defaults live in the config table
        import ast
        ast.parse(src, feature_version=(3, 9))

    def test_protected_glob_with_double_star_covers_a_root_level_file(self):
        # fnmatch("STATUS.md", "**/STATUS.md") is False; the glob must not be
        self.put("CLAUDE.md", md("""
            # P
            `notes/`

            <!-- pa:landing -->
            | What | Pattern | Where |
            |---|---|---|
            | write-ups | `*.md` | `notes/` |

            <!-- pa:protected -->
            - `**/PINNED.md`
            """))
        self.put("PINNED.md")
        self.put("pinned.md")       # the same name on a case-insensitive disk
        self.put("loose.md")
        self.assertEqual(self.paths(self.scan(), "misplaced"), ["loose.md"])


# ------------------------------------------------------------------ related

class RelatedTests(ScanCase):
    """--related: what is connected to one file or folder."""

    def related(self, path, depth=1):
        return ps.related(self.root, path, depth)

    def build(self):
        self.put("CLAUDE.md", md("""
            # P

            <!-- pa:units -->
            | unit | folder | status file |
            |---|---|---|
            | alpha | `units/alpha` | `units/alpha/STATUS.md` |
            """))
        self.put("units/alpha/STATUS.md", "## Uses\n- `deliverables/decks/deck_alpha.md`\n")
        self.put("docs/guide.md",
                 "See [the deck](../deliverables/decks/deck_alpha.md) and `docs/fig/a.png`.\n")
        self.put("tools/build.sh", 'cp "docs/fig/a.png" "out/a.png"\n')
        self.put("deliverables/decks/deck_alpha.md", "# Deck\n![](../../figures/logo.png)\n")
        self.put("figures/logo.png", "logo")
        self.put("docs/fig/a.png", b"\x89PNG-fake")
        self.put("out/a.png", b"\x89PNG-fake")

    def test_incoming_outgoing_units_status_files_and_same_content(self):
        self.build()
        r = self.related("deliverables/decks/deck_alpha.md")
        self.assertEqual(sorted(r), ["depth", "incoming", "item", "kind", "outgoing", "reached",
                                     "root", "same_content", "status_files", "unconfirmed", "units",
                                     "warnings"])
        self.assertEqual((r["item"], r["kind"], r["depth"]), ("deliverables/decks/deck_alpha.md",
                                                             "file", 1))
        self.assertEqual([(x["from"], x["line"], x["kind"], x["token"]) for x in r["incoming"]],
                         [("docs/guide.md", 1, "link", "../deliverables/decks/deck_alpha.md"),
                          ("units/alpha/STATUS.md", 2, "code", "deliverables/decks/deck_alpha.md")])
        self.assertEqual([(x["to"], x["line"], x["kind"], x["token"]) for x in r["outgoing"]],
                         [("figures/logo.png", 2, "link", "../../figures/logo.png")])
        self.assertEqual(r["units"], ["alpha"])
        self.assertEqual(r["status_files"], ["units/alpha/STATUS.md"])
        self.assertEqual(r["same_content"], [])
        # a quoted path in a script counts, and identical bytes are found
        r = self.related("docs/fig/a.png")
        self.assertEqual([(x["from"], x["line"], x["kind"]) for x in r["incoming"]],
                         [("docs/guide.md", 1, "code"), ("tools/build.sh", 1, "quote")])
        self.assertEqual(r["same_content"], [{"path": "out/a.png"}])
        self.assertEqual(r["units"], [])
        self.assertEqual(r["status_files"], [])
        # an absolute path and a "./" prefix name the same item
        self.assertEqual(self.related(os.path.join(self.root, "docs", "fig", "a.png"))["item"],
                         "docs/fig/a.png")
        self.assertEqual(self.related("./docs/fig/a.png/")["item"], "docs/fig/a.png")

    def test_text_by_default_and_json_with_the_option(self):
        self.build()
        p = self.cli("--root", self.root, "--related", "docs/fig/a.png")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout, "\n".join([
            "docs/fig/a.png — file",
            "Incoming (2)",
            "  docs/guide.md:1  code  docs/fig/a.png",
            "  tools/build.sh:1  quote  docs/fig/a.png",
            "Outgoing (0)",
            "Units (0): none",
            "Status files (0)",
            "Same content (1)",
            "  out/a.png",
            "Unconfirmed (0)",
            ""]) )
        p = self.cli("--root", self.root, "--related", "docs/fig/a.png", "--json")
        self.assertEqual(p.returncode, 0, p.stderr)
        doc = json.loads(p.stdout)
        self.assertEqual(doc["item"], "docs/fig/a.png")
        self.assertEqual(doc["same_content"], [{"path": "out/a.png"}])
        out = os.path.join(self.tmp, "r.json")
        p = self.cli("--root", self.root, "--related", "docs/fig/a.png", "--depth", "2",
                     "--json", out)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout)["json"], out)
        with open(out, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["depth"], 2)
        # a scan still needs a file name after --json
        p = self.cli("--root", self.root, "--json")
        self.assertEqual(p.returncode, 2)

    def test_depth_follows_edges_breadth_first_and_never_bare_mentions(self):
        self.put("a.md", "# A\nNext: [b](b.md). Figure: `fig/x.png`\n")
        self.put("b.md", "# B\nBack to [a](a.md). See [c](c.md).\n")
        self.put("c.md", "# C\nUp: [b](b.md)\n")
        self.put("d.md", "# D\nSee a.md for the details; fig/x.png is old.\n")
        self.put("fig/x.png", b"\x89PNG-fake")
        one = self.related("a.md")
        self.assertEqual(sorted(x["path"] for x in one["reached"]), ["b.md", "fig/x.png"])
        self.assertEqual(one["unconfirmed"], [{"from": "d.md", "line": 2, "text": "a.md"}])
        self.assertEqual(one["outgoing"], [
            {"to": "b.md", "line": 2, "kind": "link", "token": "b.md"},
            {"to": "fig/x.png", "line": 2, "kind": "code", "token": "fig/x.png"}])
        three = self.related("a.md", 3)
        reached = dict((x["path"], x) for x in three["reached"])
        self.assertEqual(sorted(reached), ["b.md", "c.md", "fig/x.png"])   # each once
        self.assertEqual((reached["c.md"]["depth"], reached["c.md"]["direction"],
                          reached["c.md"]["from"], reached["c.md"]["file"], reached["c.md"]["line"],
                          reached["c.md"]["kind"], reached["c.md"]["token"]),
                         (2, "incoming", "b.md", "c.md", 2, "link", "b.md"))
        self.assertEqual(reached["b.md"]["depth"], 1)
        self.assertEqual(three["unconfirmed"], one["unconfirmed"])       # d.md is not followed
        self.assertEqual(ps.RELATED_MAX_DEPTH, 3)
        for bad in (0, 4, "2"):
            with self.assertRaises(ValueError):
                self.related("a.md", bad)
        p = self.cli("--root", self.root, "--related", "a.md", "--depth", "4")
        self.assertEqual(p.returncode, 2)
        self.assertNotIn("Traceback", p.stderr)

    def test_folder_counts_references_to_anything_inside_it(self):
        self.put("CLAUDE.md", "# P\n\n- `docs/` — notes\n")
        self.put("docs/a.md", "# A\n![](../figures/f.png)\n")
        self.put("docs/sub/b.md", "# B\n[up](../a.md)\n")
        self.put("guide.md", "[b](docs/sub/b.md)\n")
        self.put("tools/run.sh", 'cat "docs/a.md"\n')
        self.put("figures/f.png", b"\x89PNG-fake")
        self.put("copy/a.md", "# A\n![](../figures/f.png)\n")
        r = self.related("docs")
        self.assertEqual((r["kind"], r["units"]), ("dir", []))
        self.assertEqual([(x["from"], x["line"], x["names"]) for x in r["incoming"]],
                         [("CLAUDE.md", 3, "docs"), ("guide.md", 1, "docs/sub/b.md"),
                          ("tools/run.sh", 1, "docs/a.md")])
        self.assertEqual(r["outgoing"], [{"from": "docs/a.md", "to": "figures/f.png", "line": 2,
                                          "kind": "link", "token": "../figures/f.png"}])
        self.assertEqual(r["same_content"], [{"path": "copy/a.md", "of": "docs/a.md"}])
        # what names something in the folder is one step away
        self.assertEqual(sorted(x["path"] for x in self.related("docs", 2)["reached"]),
                         ["CLAUDE.md", "copy/a.md", "figures/f.png", "guide.md", "tools/run.sh"])
        self.assertEqual(self.related("docs/"), r)
        self.assertEqual(self.related(os.path.join(self.root, "docs")), r)

    def test_no_credential_read_no_link_followed_out_nothing_written(self):
        self.put("CLAUDE.md", "# P\n\n`docs/a.md` `docs/out.md`\n")
        self.put("docs/a.md", "# A\n")
        self.put(".env", "LAST=docs/a.md\n")
        put(self.tmp, "outside/other.md", "`docs/a.md`\n")
        put(self.tmp, "outside-dir/inside.md", "`docs/a.md`\n")
        os.symlink(os.path.join(self.tmp, "outside", "other.md"),
                   os.path.join(self.root, "docs", "out.md"))
        os.symlink(os.path.join(self.tmp, "outside-dir"), os.path.join(self.root, "docs", "ext"))
        os.symlink(os.path.join(self.tmp, "outside", "missing.md"),
                   os.path.join(self.root, "docs", "away.md"))
        opened = []
        real_open = builtins.open

        def spy(file, *a, **k):
            opened.append(str(file))
            return real_open(file, *a, **k)

        with mock.patch("builtins.open", spy):
            r = self.related("docs/a.md")
        self.assertTrue(any(p.endswith("CLAUDE.md") for p in opened))    # the spy works
        for name in (".env", "other.md", "inside.md", "missing.md"):
            self.assertFalse([p for p in opened if p.endswith(name)], name)
        self.assertEqual([x["from"] for x in r["incoming"]], ["CLAUDE.md"])
        r = self.related("CLAUDE.md")
        self.assertEqual([x["to"] for x in r["outgoing"]], ["docs/a.md"])  # not docs/out.md
        for bad in ("docs/out.md", "docs/away.md", "docs/ext/inside.md",
                    os.path.join(self.tmp, "outside", "other.md"), "docs/missing.md", "."):
            with self.assertRaises(ValueError):
                self.related(bad)
        # through the command line too, with the JSON file written outside the project
        before = snapshot(self.root)
        out = os.path.join(self.tmp, "r.json")
        p = self.cli("--root", self.root, "--related", "docs", "--depth", "2", "--json", out)
        self.assertEqual((p.returncode, os.path.isfile(out)), (0, True))
        p = self.cli("--root", self.root, "--related", "../outside/other.md")
        self.assertEqual(p.returncode, 2)
        self.assertEqual(snapshot(self.root), before)
        self.assertFalse(os.path.exists(os.path.join(self.root, ".claude", "project-architect")))

    def test_a_reference_spelled_in_another_case_names_the_same_item(self):
        self.put("docs/guide.md", "# G\n")
        self.put("notes.md", "See [g](DOCS/GUIDE.MD).\n")
        if not os.path.lexists(os.path.join(self.root, "DOCS")):
            self.skipTest("the disk tells upper case from lower case")
        r = self.related("docs/guide.md", 2)
        self.assertEqual([(x["from"], x["token"]) for x in r["incoming"]], [("notes.md", "DOCS/GUIDE.MD")])
        self.assertEqual([x["path"] for x in r["reached"]], ["notes.md"])   # no second "DOCS/GUIDE.MD"

    def test_generated_studio_project(self):
        gen = REPO / "evolution" / "scenarios" / "fixtures" / "12-linked-studio" / "gen_studio.py"
        if not gen.is_file():
            self.skipTest("the generated studio project is not in this copy")
        out = os.path.join(self.tmp, "gen")
        p = subprocess.run([sys.executable, "-B", str(gen), out], stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, universal_newlines=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        studio = os.path.join(out, "studio")
        self.root = studio
        r = self.related("figures/arch.png")
        naming = [x["from"] for x in r["incoming"]]
        for doc in ("units/alpha/work/design.md", "units/beta/work/design.md"):
            self.assertIn(doc, naming)            # both design documents name it
        r = self.related("figures/arch.png", 2)
        drawio = [x for x in r["reached"] if x["path"] == "diagrams/arch.drawio"]
        self.assertEqual([(x["depth"], x["direction"], x["from"], x["file"], x["line"])
                          for x in drawio], [(2, "outgoing", "units/gamma/tools/export.sh",
                                              "units/gamma/tools/export.sh", 3)])
        r = self.related("sources/paper-x.md")
        self.assertEqual([x["from"] for x in r["incoming"]], ["units/alpha/work/design.md"])
        self.assertEqual(r["unconfirmed"], [{"from": "units/beta/work/design.md", "line": 5,
                                             "text": "paper-x.md"}])
        r = self.related("deliverables/decks/2026-09_kickoff_alpha.md")
        self.assertEqual(r["same_content"], [{"path": "units/beta/work/kickoff_copy.md"}])
        self.assertEqual(r["incoming"], [{"from": "units/alpha/STATUS.md", "line": 7,
                                          "kind": "code",
                                          "token": "deliverables/decks/2026-09_kickoff_alpha.md"}])


# ------------------------------------------------- real folders, if present

def _fixture_folders():
    """Copies of real project folders kept beside the repository for testing;
    absent in a distributed copy of the skill."""
    out = []
    pristine = REPO / "fixtures" / "pristine"
    if pristine.is_dir():
        out.extend(sorted(p for p in pristine.iterdir() if p.is_dir()))
    scen = REPO / "evolution" / "scenarios" / "fixtures"
    if scen.is_dir():
        for group in sorted(scen.iterdir()):
            if group.is_dir():
                out.extend(sorted(p for p in group.iterdir()
                                  if p.is_dir() and (p / "CLAUDE.md").exists()))
    return out


class RealFolderTests(ScanCase):
    def test_every_dead_pointer_names_something_that_exists_nowhere(self):
        folders = _fixture_folders()
        if not folders:
            self.skipTest("no fixture folders beside the repository")
        for i, src in enumerate(folders):
            copy = os.path.join(self.tmp, "copy %d" % i, src.name)
            shutil.copytree(str(src), copy, symlinks=True)
            before = snapshot(copy)
            extra = [os.path.relpath(os.path.join(d, n), copy)
                     for d, _, names in os.walk(os.path.join(copy, ".claude", "references"))
                     for n in names if n.endswith(".md")]
            r = ps.scan(copy, rule_files=extra, external_ref_globs=[])
            self.assertEqual(snapshot(copy), before, src.name)
            have = set()
            for dirpath, dirnames, filenames in os.walk(copy):
                for n in dirnames + filenames:
                    rel = os.path.relpath(os.path.join(dirpath, n), copy)
                    have.add("/" + unicodedata.normalize("NFC", rel).casefold())
            for f in r["findings"]:
                if f["type"] != "dead-pointer":
                    continue
                tok = unicodedata.normalize("NFC", f["token"]).casefold().strip("/")
                while tok.startswith("../") or tok.startswith("./"):
                    tok = tok.split("/", 1)[1]
                hits = [h for h in have if h.endswith("/" + tok)]
                self.assertEqual(hits, [], "%s: %s line %s names `%s`, which exists"
                                 % (src.name, f["rule_file"], f["line"], f["token"]))
            ids = [f["id"] for f in r["findings"]]
            self.assertEqual(ids, ["F%d" % (i + 1) for i in range(len(ids))])


if __name__ == "__main__":
    unittest.main()


# -------------------------------------------------------------------- depth

class DepthTests(ScanCase):
    def setUp(self):
        super().setUp()
        self.put("CLAUDE.md", "# P\n")

    def depth(self, **kw):
        r = self.scan(**kw)
        return dict((f["path"], f) for f in self.found(r, "too-deep"))

    def config(self, **settings):
        self.put(".claude/project-architect/config.json", json.dumps(settings))

    def test_items_below_the_limit_are_one_finding_per_top_level_entry(self):
        self.put("a/top.txt")
        self.put("a/b/c/fine.txt")                  # three folders down: at the limit
        self.put("a/b/c/d/x.txt")
        self.put("a/b/e/f/g/y.txt")
        self.put("k/l/m/n/z.txt")
        self.put("k/top.txt")
        got = self.depth()
        self.assertEqual(sorted(got), ["a", "k"])
        self.assertEqual(got["a"]["members"], ["a/b/c", "a/b/e"])
        self.assertEqual(got["a"]["levels"], 5)
        self.assertIn("a/b/e/f/g/y.txt", got["a"]["detail"])
        self.assertIn("2 item(s)", got["a"]["detail"])

    def test_a_tree_within_the_limit_has_no_finding(self):
        self.put("a/top.txt")
        self.put("a/b/c/x.txt")
        self.put("a/b/other.txt")
        self.assertEqual(self.depth(), {})
        self.assertEqual(self.paths(self.scan(), "single-child-chain"), [])

    def test_a_bundle_counts_as_one_item_however_deep_inside(self):
        deep = "/src/a/b/c/d/x.txt"
        bundles = {
            "w/code": "package.json", "w/skill": "SKILL.md", "w/py": "pyproject.toml",
            "w/toolbox": "Contents.m", "w/sim": "model.prj", "w/board": "board.kicad_pro",
            "w/ccs": ".project", "w/mk": "Makefile",
        }
        for d, marker in bundles.items():
            self.put("%s/%s" % (d, marker), "x")
            self.put(d + deep)
        self.put("w/mat/+pkg/@Cls/private/x.m")      # MATLAB package and class folders
        self.put("w/mat/run.m")
        self.put("w/paper/main.tex", "% c\n\\documentclass{article}\n")
        self.put("w/paper" + deep)
        self.put("w/out/build/a/b/c/x.o")            # a tool's output folder
        self.put("w/Thing.app/Contents/MacOS/x/y")
        self.put("w/lib/.git/HEAD", "ref: x\n")      # a nested repository
        self.put("w/lib" + deep)
        self.assertEqual(self.depth(), {})

    def test_a_bundle_placed_too_deep_is_itself_too_deep(self):
        self.put("a/top.txt")
        self.put("a/b/c/d/pkg/package.json", "{}")
        self.put("a/b/c/d/pkg/src/x.js")
        got = self.depth()
        self.assertEqual(list(got), ["a"])
        self.assertEqual(got["a"]["levels"], 4)
        self.assertIn("a/b/c/d/pkg", got["a"]["detail"])

    def test_a_tex_file_without_documentclass_makes_no_bundle(self):
        self.put("a/top.txt")
        self.put("a/b/notes.tex", "\\section{x}\n")
        self.put("a/b/c/d/x.txt")
        self.assertEqual(list(self.depth()), ["a"])

    def test_archive_discard_protected_dot_and_exempt_areas_are_not_judged(self):
        self.put("CLAUDE.md", md("""
            # P
            <!-- pa:archive -->
            - `old/`

            <!-- pa:discard -->
            - `cache/`

            <!-- pa:protected -->
            - `raw/` — as received
            """))
        for top in ("old", "cache", "raw", ".tool", "vendor"):
            self.put(top + "/top.txt")
            self.put(top + "/a/b/c/d/x.txt")
        self.config(depth_exempt=["vendor"])
        self.assertEqual(self.depth(), {})

    def test_the_limit_comes_from_the_config_and_zero_turns_it_off(self):
        self.put("a/top.txt")
        self.put("a/b/x.txt")
        self.put("a/b/c/y.txt")
        self.assertEqual(self.depth(), {})
        self.config(max_depth=1)
        got = self.depth()
        self.assertEqual(got["a"]["members"], ["a"])
        self.config(max_depth=0)
        self.put("a/b/c/d/e/f/z.txt")
        self.assertEqual(self.depth(), {})

    def test_changing_the_limit_changes_the_fingerprint(self):
        self.put("a/x.txt")
        self.config()
        before = pc.fingerprint(self.root)
        self.config(max_depth=3)                     # the default: no change
        self.assertEqual(pc.fingerprint(self.root), before)
        self.config(max_depth=2)
        self.assertNotEqual(pc.fingerprint(self.root), before)
        self.config(depth_exempt=["a"])
        self.assertNotEqual(pc.fingerprint(self.root), before)

    def test_bad_depth_settings_are_refused(self):
        for bad in ({"max_depth": -1}, {"max_depth": "3"}, {"depth_exempt": "vendor"}):
            self.config(**bad)
            with self.assertRaises(pc.ConfigError):
                pc.load_config(self.root)

    def test_a_folder_holding_one_folder_that_holds_one_folder_is_a_chain(self):
        self.put("a/b/c/x.txt")                      # a -> b -> c
        self.put("top/file.txt")
        self.put("top/one/two/three/y.txt")          # one -> two -> three
        self.put("p/q/z.txt")                        # one wrapper only: a normal slot
        self.put("p/q/w.txt")
        r = self.scan()
        got = dict((f["path"], f) for f in self.found(r, "single-child-chain"))
        self.assertEqual(sorted(got), ["a", "top/one"])
        self.assertEqual(got["a"]["end"], "a/b/c")
        self.assertEqual(got["top/one"]["end"], "top/one/two/three")
        self.assertIn("`top/one/two/three`: 2 nested folders", got["top/one"]["detail"])

    def test_a_chain_ending_in_a_bundle_or_hidden_by_dot_names_is_not_reported(self):
        self.put("v/w/pkg/package.json", "{}")       # wrappers of a bundle
        self.put("s/t/u/x.txt")
        self.put("s/.keep")                          # a dot name does not count
        r = self.scan()
        self.assertEqual(self.paths(r, "single-child-chain"), ["s"])

    def test_depth_findings_follow_parallel_versions_in_the_order(self):
        i = ps.FINDING_TYPES.index
        self.assertEqual(i("too-deep"), i("parallel-versions") + 1)
        self.assertEqual(i("single-child-chain"), i("too-deep") + 1)

    # --- after review

    def test_more_bundle_kinds(self):
        self.put("w/ios/App.xcodeproj/project.pbxproj", "x")   # a project folder marks its parent
        self.put("w/ios/Sources/a/b/c/x.swift")
        self.put("w/lib.photoslibrary/originals/7/B/x.heic")
        self.put("w/bids/dataset_description.json", "{}")
        self.put("w/bids/sub-07/ses-02/func/x.nii.gz")
        self.put("+top/+inner/+deep/f.m")                       # packages that hold only packages
        self.put("w/paper/main.tex", "%" * 9000 + "\n\\documentclass{book}\n")
        self.put("w/paper/ch/a/b/x.tex")
        self.assertEqual(self.depth(), {})

    def test_an_at_folder_without_matlab_code_is_an_ordinary_folder(self):
        self.put("todo/@home/2026/q1/x.md")                    # a to-do context, not a class
        self.put("todo/top.md")
        self.assertEqual(list(self.depth()), ["todo"])

    def test_an_exempt_area_placed_deep_is_not_counted(self):
        self.put("a/top.txt")
        self.put("a/b/c/d/legacy/x.txt")
        self.put("a/b/c/d/legacy/y.txt")
        self.config(depth_exempt=["a/b/c/d/legacy"])
        self.assertEqual(self.depth(), {})

    def test_an_empty_folder_below_the_limit_counts(self):
        self.put("a/top.txt")
        os.makedirs(os.path.join(self.root, "a/b/c/d/e"))
        os.makedirs(os.path.join(self.root, "a/b/c/d/f"))
        got = self.depth()
        self.assertEqual(got["a"]["levels"], 4)

    def test_members_are_all_listed_and_the_limit_is_given(self):
        for i in range(25):
            self.put("big/u%02d/x/y/z.txt" % i)
        f = self.depth()["big"]
        self.assertEqual(len(f["members"]), 25)
        self.assertEqual(f["limit"], 3)
        self.assertIn("+5 more", f["detail"])


class NameTests(ScanCase):
    """standard.md criterion 11: names alone lead the way."""

    def setUp(self):
        super().setUp()
        self.put("CLAUDE.md", "# P\n")

    def names(self, **kw):
        r = self.scan(**kw)
        return dict((f["path"], f.get("reason")) for f in self.found(r, "unclear-name"))

    def config(self, **settings):
        self.put(".claude/project-architect/config.json", json.dumps(settings))

    def test_each_reason_for_folders(self):
        for d in ("misc", "其他", "New Folder (2)", "新建文件夹", "old", "最新", "final2", "45", "1"):
            self.put(d + "/x.txt")
        self.put("deck/a.txt")
        self.assertEqual(self.names(), {
            "misc": "catch-all", "其他": "catch-all", "New Folder (2)": "placeholder",
            "新建文件夹": "placeholder", "old": "state-word", "最新": "state-word",
            "final2": "state-word", "45": "no-words", "1": "no-words"})

    def test_files_are_judged_on_catch_alls_and_placeholders_only(self):
        for f in ("w/Untitled-1.ipynb", "w/Document1.docx", "w/other.pdf", "w/final.pdf",
                  "w/1.png", "w/book.pdf", "w/notes.md"):
            self.put(f)
        self.assertEqual(self.names(), {"w/Untitled-1.ipynb": "placeholder",
                                        "w/Document1.docx": "placeholder",
                                        "w/other.pdf": "catch-all"})

    def test_dates_versions_and_short_words_are_names(self):
        for d in ("2024", "2024-05", "2024-05-03_0930", "2026-09-02__13-09-32", "20260508_112848",
                  "2024Q1", "2023-2024", "0214", "3.9", "x", "AI", "v2", "ABC", "仿真"):
            self.put("w/%s/f.txt" % d)
        self.put("w/2024/03/f.txt")                  # a month under a year
        self.put("w/notes/03/f.txt")                 # a bare number under a word
        self.assertEqual(self.names(), {"w/notes/03": "no-words"})

    def test_areas_set_apart_are_not_judged(self):
        self.put("CLAUDE.md", md("""
            # P
            <!-- pa:memory -->
            | Kind | File | When |
            |---|---|---|
            | inbox | `inbox/` | x |

            <!-- pa:archive -->
            - `archive/`

            <!-- pa:discard -->
            - `tmp/`
            """))
        for d in ("inbox/misc", "archive/old", "tmp/x", ".hidden/misc", "build/misc",
                  "node_modules/misc", "home/Library/Caches/pip/http/4", "keep/misc",
                  "code/misc"):
            self.put(d + "/f.txt")
        self.put("code/package.json", "{}")          # a bundle: its inside is the tool's
        self.put("misc/package.json", "{}")          # but its own name is judged
        self.config(name_exempt=["keep/**"])
        self.assertEqual(self.names(), {"misc": "catch-all"})

    def test_review_cases(self):
        self.put("photos/2024/05/01/a.jpg")          # year/month/day: all dates
        self.put("photos/２０２５/b.jpg")             # fullwidth year
        self.put("w/final_v2/x.txt")                 # a state word with a version tail
        self.put("w/Ｍｉｓｃ/x.txt")
        self.put("w/etc/nginx.conf")                 # a config folder, not a catch-all
        self.put("w/temp/x.txt")                     # names what it holds
        self.put("w/Presentation1 (2).pptx")
        self.put("w/notes/05/01/x.txt")              # numbers under a word stay numbers
        self.assertEqual(self.names(), {
            "w/final_v2": "state-word", "w/Ｍｉｓｃ": "catch-all",
            "w/Presentation1 (2).pptx": "placeholder", "w/notes/05": "no-words",
            "w/notes/05/01": "no-words"})

    def test_a_decomposed_name_is_matched(self):
        import unicodedata
        self.put(unicodedata.normalize("NFD", "新しいフォルダー") + "/f.txt")
        self.assertEqual(list(self.names().values()), ["placeholder"])

    def test_look_alike_names(self):
        for d in ("My Notes", "my_notes", "my-notes2", "data", "data2"):
            self.put(d + "/f.txt")
        r = self.scan()
        got = self.found(r, "look-alike-names")
        self.assertEqual([f["members"] for f in got], [["My Notes", "my_notes"]])

    def test_a_level_split_by_date_and_by_topic(self):
        for d in ("2024", "2025", "PPT", "仿真", "2025 汇报", "misc"):
            self.put(d + "/f.txt")
        self.put("only/2024/f.txt")
        self.put("only/2025/f.txt")
        self.put("only/PPT/f.txt")                   # one topic: not mixed
        self.put("runs/2024-05-01_0930/f.txt")
        self.put("runs/2024-05-02_1010/f.txt")
        self.put("runs/R-20240503-1/f.txt")          # a run id holds a date: on neither side
        self.put("runs/R-20240504-2/f.txt")
        r = self.scan()
        got = dict((f["path"], f) for f in self.found(r, "mixed-axis"))
        self.assertEqual(sorted(got), ["."])
        self.assertEqual(got["."]["dated"], ["2024", "2025"])
        self.assertEqual(got["."]["topics"], ["PPT", "only", "runs", "仿真"])

    def test_name_exempt_is_part_of_the_fingerprint_and_checked(self):
        self.put("a/x.txt")
        self.config()
        before = pc.fingerprint(self.root)
        self.config(name_exempt=[])
        self.assertEqual(pc.fingerprint(self.root), before)
        self.config(name_exempt=["a"])
        self.assertNotEqual(pc.fingerprint(self.root), before)
        self.config(name_exempt="a")
        with self.assertRaises(pc.ConfigError):
            pc.load_config(self.root)

    def test_name_findings_follow_the_depth_findings_in_the_order(self):
        i = ps.FINDING_TYPES.index
        self.assertEqual(i("unclear-name"), i("single-child-chain") + 1)
        self.assertEqual(i("look-alike-names"), i("unclear-name") + 1)
        self.assertEqual(i("mixed-axis"), i("look-alike-names") + 1)


class NoLandingTests(ScanCase):
    """standard.md criterion 4: every kind of file has a landing place."""

    TABLE = """
        # P
        `data/` `inbox/` `old/` `tool/` `notes/`

        <!-- pa:landing -->
        | What | Pattern | Where |
        |---|---|---|
        | tables | `*.csv` | `data/` |
        | anything else | `*` | `inbox/` |

        <!-- pa:archive -->
        - `old/`
        """

    def found_types(self, r):
        return dict((f["path"], (f["count"], f["members"])) for f in self.found(r, "no-landing"))

    def test_a_type_no_row_names_is_reported_once_with_its_files(self):
        self.put("CLAUDE.md", md(self.TABLE))
        self.put("data/a.csv")
        self.put("data/run.log")
        self.put("notes/b.log")
        self.put("notes/c.py")
        r = self.scan()
        self.assertEqual(self.found_types(r), {
            "*.log": (2, ["data/run.log", "notes/b.log"]), "*.py": (1, ["notes/c.py"])})

    def test_catch_all_row_does_not_count_but_set_apart_areas_are_skipped(self):
        self.put("CLAUDE.md", md(self.TABLE))
        self.put("inbox/x.log")                      # waits in the inbox
        self.put("old/y.csv")                        # archive: not a script or log
        self.put("tool/package.json")                # a bundle: its inside is the tool's
        self.put("tool/z.log")
        self.put("notes/README.md")                  # readme-style
        self.put("notes/Makefile")                   # no extension
        self.put("notes/.hidden.log")
        r = self.scan()
        self.assertEqual(self.found_types(r), {})

    def test_scripts_and_logs_kept_in_the_archive_still_need_a_row(self):
        self.put("CLAUDE.md", md(self.TABLE))
        self.put("old/job/run.sh")
        self.put("old/job/run.log")
        self.put("old/job/out.zip")                  # archived, but not a kind the project makes
        r = self.scan()
        self.assertEqual(self.found_types(r), {
            "*.log": (1, ["old/job/run.log"]), "*.sh": (1, ["old/job/run.sh"])})

    def test_archived_scripts_a_row_takes_by_name_or_rules_set_apart_are_skipped(self):
        self.put("CLAUDE.md", md("""
            # P
            `data/` `old/` `tools/`
            - runner: `old/job/named.sh`

            <!-- pa:landing -->
            | What | Pattern | Where |
            |---|---|---|
            | plotters | `plots/*.m` | `plots/` |
            | tools | `tools/*` | `tools/` |

            <!-- pa:discard -->
            - `**/cache.log`

            <!-- pa:archive -->
            - `old/`
            """))
        self.put("old/job/cache.log")                # discardable
        self.put("old/job/named.sh")                 # the rules name it exactly
        self.put("old/plot_a.m")                     # a row takes `*.m` (by its last segment)
        self.put("old/deploy.py")                    # `tools/*` is a catch-all segment: no row takes it
        r = self.scan()
        self.assertEqual(self.found_types(r), {"*.py": (1, ["old/deploy.py"])})

    def test_a_waiting_folder_inside_the_archive_stays_skipped(self):
        self.put("CLAUDE.md", md("""
            # P
            `old/`

            <!-- pa:landing -->
            | What | Pattern | Where |
            |---|---|---|
            | anything | `*` | `old/hold/` |

            <!-- pa:archive -->
            - `old/`
            """))
        self.put("old/hold/run.sh")
        self.assertEqual(self.found_types(self.scan()), {})

    def test_review_cases(self):
        self.put("CLAUDE.md", md(self.TABLE.replace("| anything else | `*` |", "| anything else | `*`, `*.bak` |")))
        self.put("inbox/foo.xyz")                    # a mixed row with `*` still marks a waiting area
        self.put("notes/report.")                    # a trailing dot is no type
        self.put("notes/readme.data.json")           # a data file, not a readme
        self.put("notes/README.zh-CN.md")
        self.assertEqual(sorted(self.found_types(self.scan())), ["*.json"])

    def test_no_landing_table_no_findings(self):
        self.put("CLAUDE.md", "# P\n`notes/`\n")
        self.put("notes/c.py")
        self.assertEqual(self.found_types(self.scan()), {})

    def test_nested_table_rows_and_scope(self):
        self.put("CLAUDE.md", md(self.TABLE))
        self.put("sub/CLAUDE.md", md("""
            # Sub
            <!-- pa:landing -->
            | What | Pattern | Where |
            |---|---|---|
            | scripts | `*.py` | `scripts/` |
            """))
        self.put("sub/scripts/a.py")
        self.put("sub/b.txt")
        self.put("notes/c.py")
        r = self.scan()
        self.assertEqual(sorted(self.found_types(r)), ["*.py", "sub/*.txt"])

    def test_order_follows_mixed_axis(self):
        i = ps.FINDING_TYPES.index
        self.assertEqual(i("no-landing"), i("mixed-axis") + 1)
