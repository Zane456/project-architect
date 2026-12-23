#!/usr/bin/env python3
"""Cut-off runs, .claude/AGENTS.md, other agents' rule files, dead commands,
oldest entries of a record, memory edits of the daily run, the fingerprint.

Run: python3 -m unittest discover -s <repo>/tests -p "test_borrowed.py"
"""
import json
import os
import shutil
import tempfile
import time
import unittest
from unittest import mock

from test_agents_name import NameCase
from test_apply import ApplyCase, append, edit
import pa_common as pc
import pa_undo


def record(entries, head="# Decisions\n\nNewest last.\n\n", body="  reason\n"):
    return head + "".join("- 2026-%02d-%02d item %d\n%s" % (i // 28 + 1, i % 28 + 1, i, body)
                          for i in entries)


class OldestLinesTests(unittest.TestCase):
    def moved(self, text, limit):
        span = pc.oldest_lines(text, limit)
        self.assertIsNotNone(span)
        self.assertFalse(pc.cuts_an_entry(text, *span))
        lines = text.split("\n")
        return "\n".join(lines[span[0] - 1:span[1]]) + "\n", "\n".join(
            lines[:span[0] - 1] + lines[span[1]:])

    def test_oldest_first_keeps_header_and_whole_entries(self):
        gone, left = self.moved(record(range(60)), 100)
        self.assertTrue(gone.startswith("- 2026-01-01 item 0\n") and gone.endswith("  reason\n"))
        self.assertTrue(left.startswith("# Decisions\n\nNewest last.\n\n- 2026-"))
        self.assertIn("item 59\n", left)
        self.assertEqual(left.count("item"), 25)

    def test_newest_first(self):
        gone, left = self.moved(record(range(59, -1, -1)), 100)
        self.assertIn("item 0\n", gone)
        self.assertIn("item 59\n", left)
        self.assertTrue(left.startswith("# Decisions\n"))

    def test_dated_headings_are_the_entries(self):
        text = "# Log\n\n" + "".join(
            "## 2026-01-%02d\n\n- 2026-01-%02d a\n- b\n\n" % (d, d) for d in range(1, 21))
        gone, left = self.moved(text, 40)
        self.assertTrue(gone.startswith("## 2026-01-01\n"))
        self.assertEqual(gone.count("## "), gone.count("- b"))
        self.assertTrue(left.startswith("# Log\n\n"))

    def test_a_month_heading_goes_with_the_entries_below_it(self):
        text = "# Log\n" + "".join("## Month %d\n" % m + "".join(
            "- 2026-%02d-%02d x\n" % (m, d) for d in range(1, 11)) for m in range(1, 4))
        gone, left = self.moved(text, 21)
        self.assertFalse(gone.rstrip().split("\n")[-1].startswith("##"))

    def test_no_answer_when_it_cannot_be_told(self):
        self.assertIsNone(pc.oldest_lines(record(range(60)), 300))
        self.assertIsNone(pc.oldest_lines("# L\n" + "- x\n" * 400, 300))
        self.assertIsNone(pc.oldest_lines("# L\n" + "- 2026-01-01 x\n" * 400, 300))

    def test_dates_in_fences_and_sub_items_do_not_start_entries(self):
        text = record(range(60), body="  - 2020-01-01 seen\n```\n2020-01-01 log line\n```\n")
        cuts, dates, _, _ = pc.record_entries(text)
        self.assertEqual(len(cuts), 60)
        self.assertNotIn("2020-01-01", dates)

    def test_a_dated_header_line_does_not_turn_the_order(self):
        text = record(range(60), head="# Decisions\nUpdated: 2026-12-20\n\n")
        gone, left = self.moved(text, 100)
        self.assertTrue(gone.startswith("- 2026-01-01 item 0\n"))
        self.assertIn("item 59\n", left)

    def test_none_when_dates_run_both_ways(self):
        parts = record(range(30), head="# D\n## API\n") + record(range(30), head="## UI\n")
        self.assertIsNone(pc.oldest_lines(parts, 40))

    def test_none_when_an_undated_section_would_go(self):
        text = record(range(59, -1, -1)) + "\n## Standing rules\n\nAlways ask.\n"
        self.assertIsNone(pc.oldest_lines(text, 100))
        # the same section behind the newest entry stays where it is
        gone, left = self.moved(record(range(60)) + "\n## Standing rules\n\nAlways ask.\n", 100)
        self.assertIn("Always ask.", left)

    def test_a_sub_heading_belongs_to_its_dated_heading(self):
        text = "# L\n## 2026-01-01 A\n### Why\nbecause\n## 2026-01-02 B\n### Why\nso\n"
        self.assertTrue(pc.cuts_an_entry(text, 2, 2))
        self.assertFalse(pc.cuts_an_entry(text, 2, 4))

    def test_cut_inside_an_entry(self):
        text = record(range(3))
        self.assertTrue(pc.cuts_an_entry(text, 5, 5))
        self.assertTrue(pc.cuts_an_entry(text, 6, 8))
        self.assertFalse(pc.cuts_an_entry(text, 5, 6))
        self.assertFalse(pc.cuts_an_entry(text, 1, 10))


class ScanTests(NameCase):
    def test_dot_claude_agents_is_an_entry_file(self):
        self.w(".claude/AGENTS.md", "# P\n\nSee `gone/x.md`.\n")
        self.w("sub/AGENTS.md", "See `gone/y.md`.\n")
        self.assertEqual(self.found("no-entry-file"), [])
        self.assertEqual(sorted(f["rule_file"] for f in self.found("dead-pointer")),
                         [".claude/AGENTS.md", "sub/AGENTS.md"])
        self.w("CLAUDE.local.md")
        f, = self.found("agents-shadowed")
        self.assertEqual(f["path"], ".claude/AGENTS.md")

    def test_other_agents_rule_files(self):
        self.w("AGENTS.md")
        self.w("GEMINI.md", "Use tabs.\n")
        self.w(".cursor/rules/a.mdc", "Use spaces.\n")
        self.w(".cursorrules", "Read AGENTS.md first.\n")
        self.w("QWEN.md", "\n")
        os.symlink("AGENTS.md", os.path.join(self.root, "HERMES.md"))
        f, = self.found("other-agent-rules")
        self.assertEqual(f["members"], ["GEMINI.md", ".cursor/rules/a.mdc"])

    def test_a_pointer_may_use_the_other_name_of_the_entry(self):
        self.w("CLAUDE.md")
        os.symlink("CLAUDE.md", os.path.join(self.root, "AGENTS.md"))
        self.w("GEMINI.md", "See AGENTS.md\n")
        self.assertEqual(self.found("other-agent-rules"), [])

    def test_dead_commands(self):
        self.w("package.json", json.dumps({"scripts": {"build": "x", "test:unit": "y"}}))
        self.w("Makefile", "X := 1\nall lint: a.c\n\tcc\nclean:\n\trm x\n")
        self.w("AGENTS.md", "\n".join([
            "- `npm run build`, `npm run test:unit -- -v`, `npm run gone`",
            "- `make lint`, `make clean`, `make deploy`",
            "- `make sure` it is `make the release`, `yarn run tsc`", "- ~~`npm run struck`~~",
            "- `cd web && npm run elsewhere`, `npm run far --prefix web`",
            "```sh", "# make the notes", "$ npm run fenced", "```", "```text", "make changes", "```", "```sh", "cd web", "npm run inside", "```", ""]))
        self.assertEqual([(f["line"], f["token"]) for f in self.found("dead-command")],
                         [(1, "gone"), (2, "deploy"), (8, "fenced")])

    def test_commands_that_cannot_be_judged_are_left_out(self):
        self.w("AGENTS.md", "`npm run x` `make y`\n")
        self.assertEqual(self.found("dead-command"), [])
        self.w("Makefile", "include common.mk\nall:\n")
        self.w("package.json", "not json")
        self.assertEqual(self.found("dead-command"), [])
        self.w("Makefile", "%.o: %.c\n\tcc\n")
        self.assertEqual(self.found("dead-command"), [])

    def test_record_long_names_the_oldest_lines(self):
        self.w("AGENTS.md", "<!-- pa:memory -->\n| kind | file | written when |\n|---|---|---|\n"
                            "| decisions | `D.md` | now |\n")
        self.w("D.md", record(range(200)))
        f, = self.found("record-long")
        self.assertEqual(f["oldest_lines"]["from_line"], 5)


class CutOffRunTests(NameCase):
    def setUp(self):
        super().setUp()
        self.w("AGENTS.md")
        self.w("a.md", "a\n")
        self.w("b.md", "b\n")
        plan = os.path.join(self.top, "plan.json")
        with open(plan, "w", encoding="utf-8") as f:
            json.dump({"run_note": "", "actions": [
                {"op": "move", "from": "a.md", "to": "x/a.md"},
                {"op": "move", "from": "b.md", "to": "x/b.md"}]}, f)
        p = self.run_script("pa_apply.py", "--plan", plan, "--mode", "session")
        self.assertEqual(p.returncode, 0, p.stdout)
        self.assertEqual(self.found("unfinished-run"), [])
        self.rid = json.loads(p.stdout.splitlines()[-1])["run_id"]
        self.journal = os.path.join(self.root, ".claude/project-architect/journal", self.rid + ".jsonl")
        with open(self.journal, encoding="utf-8") as f:
            lines = [ln for ln in f if json.loads(ln)["t"] != "end"]
        with open(self.journal, "w", encoding="utf-8") as f:
            f.writelines(lines)

    def test_scan_and_report_say_so_until_it_is_undone(self):
        f, = self.found("unfinished-run")
        self.assertEqual(f["run"], self.rid)
        self.assertIn("was cut off before it finished", self.run_script("pa_report.py", self.rid).stdout)
        self.assertEqual(self.run_script("pa_undo.py", self.rid).returncode, 0)
        self.assertEqual(self.found("unfinished-run"), [])
        self.assertTrue(os.path.isfile(os.path.join(self.root, "a.md")))

    def test_keep_settles_it_and_leaves_undo_possible(self):
        self.assertEqual(self.run_script("pa_undo.py", self.rid, "--keep").returncode, 0)
        self.assertEqual(self.found("unfinished-run"), [])
        out = self.run_script("pa_report.py", self.rid).stdout
        self.assertIn("rename a.md → x/a.md", out)
        self.assertIn("kept as it was", out)
        self.assertEqual(self.run_script("pa_undo.py", self.rid, "--keep").returncode, 2)
        self.assertEqual(self.run_script("pa_undo.py", self.rid).returncode, 0)

    def test_a_half_written_last_line(self):
        with open(self.journal, "ab") as f:
            f.write(b'{"t":"step","seq":9,"op":"ren')
        self.assertEqual(self.run_script("pa_undo.py", self.rid, "--keep").returncode, 0)
        self.assertEqual(self.found("unfinished-run"), [])
        self.assertEqual(self.run_script("pa_undo.py", self.rid).returncode, 0)
        self.assertTrue(os.path.isfile(os.path.join(self.root, "a.md")))

    def test_the_daily_run_arranges_nothing_until_it_is_settled(self):
        self.w("c.md", "c\n")
        os.utime(os.path.join(self.root, "c.md"), (1500000000,) * 2)
        plan = os.path.join(self.top, "night.json")
        with open(plan, "w", encoding="utf-8") as f:
            json.dump({"run_note": "", "actions": [
                {"op": "move", "from": "c.md", "to": "y/c.md", "class": "move-files", "why": "x"}]}, f)
        args = ("pa_apply.py", "--plan", plan, "--mode", "unattended")
        p = self.run_script(*args)
        self.assertEqual(p.returncode, 2, p.stdout)
        self.assertIn("was cut off half-way", p.stdout)
        self.assertEqual(self.run_script("pa_undo.py", self.rid, "--keep").returncode, 0)
        self.assertEqual(self.run_script(*args).returncode, 0)

    def test_a_run_in_progress_is_not_reported(self):
        self.assertTrue(pc.acquire_lock(self.root))
        self.addCleanup(pc.release_lock, self.root)
        os.utime(self.journal, (time.time() + 5,) * 2)
        self.assertEqual(pa_undo.unfinished_runs(self.root), [])
        os.utime(self.journal, (time.time() - 500,) * 2)
        self.assertEqual(len(pa_undo.unfinished_runs(self.root)), 1)


class MemoryEditTests(ApplyCase):
    MEM = {"class": "update-memory", "source": "session:ab12"}

    def setUp(self):
        super().setUp()
        self.entry()
        self.w("FACTS.md", "# Facts\n- limit: 10\n- colour: red\n")
        self.w("DECISIONS.md", "# Decisions\n- 2026-01-01 chose X\n")

    def un(self, *acts):
        return self.apply(list(acts), mode="unattended")

    def test_a_fact_gets_its_new_value_in_place(self):
        res = self.un(edit("FACTS.md", "- limit: 10", "- limit: 12 (2026-01-05, was 10)", **self.MEM))
        self.assertEqual(res.code, 0, res.out)
        self.assertEqual(self.r("FACTS.md"), "# Facts\n- limit: 12 (2026-01-05, was 10)\n- colour: red\n")

    def test_a_decision_only_gains_a_note(self):
        res = self.un(edit("DECISIONS.md", "- 2026-01-01 chose X",
                           "- 2026-01-01 chose X (superseded 2026-02-01)", **self.MEM))
        self.assertEqual(res.code, 0, res.out)
        self.w("DECISIONS.md", "# Decisions\n- 2026-01-01 chose X\n")
        self.refused([edit("DECISIONS.md", "- 2026-01-01 chose X", "- 2026-01-01 chose Y", **self.MEM)],
                     "never rewritten", mode="unattended")

    def test_the_last_old_value_may_go_and_nothing_else(self):
        line = "- 配送费：7 欧（2026-01-05，原 5 欧）"
        self.w("FACTS.md", "# Facts\n" + line + "\n")
        self.refused([edit("FACTS.md", line, "- 配送费：8 欧", **self.MEM)], "drops `7`", mode="unattended")
        res = self.un(edit("FACTS.md", line, "- 配送费：8 欧（2026-02-01，原 7 欧）", **self.MEM))
        self.assertEqual(res.code, 0, res.out)

    def test_refused(self):
        for act, needle in (
                (edit("FACTS.md", "# Facts", "x", **self.MEM), "not a heading"),
                (edit("FACTS.md", "- limit: 10\n- colour: red", "- x", **self.MEM), "one whole line"),
                (edit("FACTS.md", "limit: 10", "limit: 12", **self.MEM), "one whole line"),
                (edit("FACTS.md", "- limit: 10", " ", **self.MEM), "one whole line"),
                (edit("FACTS.md", "- limit: 10", "- limit: 12", **{"class": "update-memory"}), "`source`")):
            self.refused([act], needle, mode="unattended")

    def test_the_session_is_written_once(self):
        res = self.un(append("DECISIONS.md", "- 2026-01-02 Y", **self.MEM),
                      append("DECISIONS.md", "- 2026-01-03 Z (ab12)", **self.MEM))
        self.assertEqual(res.code, 0, res.out)
        self.assertTrue(self.r("DECISIONS.md").endswith(
            "- 2026-01-02 Y (session:ab12)\n- 2026-01-03 Z (ab12)\n"))


class FingerprintTests(unittest.TestCase):
    def test_an_upgrade_or_kept_days_ends_no_change(self):
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, True)
        one = pc.fingerprint(root)
        self.assertEqual(one, pc.fingerprint(root))
        self.assertNotEqual(one, pc.fingerprint(root, dict(pc.DEFAULT_CONFIG, kept_days=5)))
        with mock.patch.object(pc, "tool_version", lambda: "other"):
            self.assertNotEqual(one, pc.fingerprint(root))


if __name__ == "__main__":
    unittest.main()
