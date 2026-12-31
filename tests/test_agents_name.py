#!/usr/bin/env python3
"""``claude-name``, ``agents-shadowed`` and the rename to AGENTS.md.

Run: python3 -m unittest discover -s <repo>/tests -p "test_agents_name.py"
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from test_apply import SCRIPTS
import pa_scan


class NameCase(unittest.TestCase):
    def setUp(self):
        # not under fixtures/: a folder above must hold no CLAUDE.md
        self.top = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.top, True)
        self.root = os.path.join(self.top, "outer", "proj 项目")
        os.makedirs(self.root)

    def w(self, rel, text="# rules\n"):
        full = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8") as f:
            f.write(text)

    def run_script(self, name, *args):
        return subprocess.run([sys.executable, str(SCRIPTS / name), "--root", self.root] + list(args),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)

    def found(self, kind):
        p = self.run_script("pa_scan.py")
        self.assertEqual(p.returncode, 0, p.stderr)
        return [f for f in json.loads(p.stdout)["findings"] if f["type"] == kind]


class NameTests(NameCase):
    def test_lists_rule_files_and_code(self):
        self.w("CLAUDE.md")
        self.w("units/a/CLAUDE.md")
        self.w("tools/check.py", "import os\np = d / 'CLAUDE.md'\n")
        self.w("tools/other.py", "x = 1\n")
        f, = self.found("claude-name")
        self.assertEqual(f["members"], ["CLAUDE.md", "units/a/CLAUDE.md"])
        self.assertEqual(f["named_by"], [{"file": "tools/check.py", "lines": [2]}])
        self.assertEqual(f["named_count"], 1)

    def test_links_are_reported_and_a_lone_agents_file_is_not(self):
        self.w("AGENTS.md")
        self.assertEqual(self.found("claude-name"), [])
        os.symlink("AGENTS.md", os.path.join(self.root, "CLAUDE.md"))
        f, = self.found("claude-name")
        self.assertEqual((f["members"], f["links"]), ([], ["CLAUDE.md"]))
        self.assertEqual(self.found("agents-shadowed"), [])

    def test_link_named_agents(self):
        self.w("CLAUDE.md")
        os.symlink("CLAUDE.md", os.path.join(self.root, "AGENTS.md"))
        f, = self.found("claude-name")
        self.assertEqual((f["members"], f["links"]), (["CLAUDE.md"], ["AGENTS.md"]))

    def test_shadowed_from_inside_and_above(self):
        self.w("AGENTS.md")
        self.assertEqual(self.found("agents-shadowed"), [])
        for rel in ("CLAUDE.local.md", ".claude/CLAUDE.md", "../CLAUDE.md"):
            self.w(rel)
            f, = self.found("agents-shadowed")
            self.assertEqual(f["by"], [os.path.normpath(os.path.join(self.root, rel))])
            os.unlink(os.path.join(self.root, rel))

    def test_an_import_or_the_users_own_file_does_not_shadow(self):
        self.w("AGENTS.md")
        self.w("CLAUDE.md", "@AGENTS.md\n")
        self.assertEqual(self.found("agents-shadowed"), [])
        os.unlink(os.path.join(self.root, "CLAUDE.md"))
        self.w("../.claude/CLAUDE.md")
        with mock.patch.dict(os.environ, HOME=os.path.dirname(self.root),
                             USERPROFILE=os.path.dirname(self.root)):
            if os.name != "nt":
                self.assertEqual(self.found("agents-shadowed"), [])
            else:                       # TEMP lies under the real home, which may have such a file
                self.assertEqual([b for f in self.found("agents-shadowed") for b in f["by"]
                                  if b.startswith(os.path.realpath(os.path.dirname(self.root)))], [])

    def test_rename_and_undo(self):
        self.w("CLAUDE.md", "# P\n\n- `units/a/CLAUDE.md` — unit\n\n@STATUS.md\n")
        self.w("units/a/CLAUDE.md", "See `../../CLAUDE.md`.\n")
        self.w("STATUS.md", "now\n")
        plan = os.path.join(self.top, "plan.json")
        with open(plan, "w", encoding="utf-8") as f:
            json.dump({"run_note": "", "actions": [
                {"op": "move", "from": "units/a/CLAUDE.md", "to": "units/a/AGENTS.md"},
                {"op": "move", "from": "CLAUDE.md", "to": "AGENTS.md"},
                {"op": "edit", "file": "AGENTS.md", "old": "@STATUS.md",
                 "new": "Read `STATUS.md` before starting work."}]}, f)
        args = ("--plan", plan, "--mode", "session")
        self.assertEqual(self.run_script("pa_apply.py", *args, "--dry-run").returncode, 0)
        p = self.run_script("pa_apply.py", *args)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        with open(os.path.join(self.root, "AGENTS.md"), encoding="utf-8") as f:
            self.assertEqual(f.read(), "# P\n\n- `units/a/AGENTS.md` — unit\n\n"
                                       "Read `STATUS.md` before starting work.\n")
        self.assertEqual(self.found("claude-name"), [])
        run = json.loads(p.stdout.splitlines()[-1])["run_id"]
        self.assertEqual(self.run_script("pa_undo.py", run).returncode, 0)
        self.assertTrue(os.path.isfile(os.path.join(self.root, "units/a/CLAUDE.md")))
        self.assertFalse(os.path.lexists(os.path.join(self.root, "AGENTS.md")))


if __name__ == "__main__":
    unittest.main()
