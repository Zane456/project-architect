#!/usr/bin/env python3
"""Unit tests for scripts/pa_undo.py.

Run: python3 -m unittest discover -s <repo>/tests -p "test_undo.py"

Runs are made with pa_apply.py (in process, with a stand-in for the scanner,
see test_apply.py) and then reversed. "Byte-exact" means: every file's
content, mode and modification time, every symlink's text and the set of
directories are what they were before the run.
"""
import contextlib
import io
import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
sys.dont_write_bytecode = True

import test_apply as ta  # noqa: E402
from test_apply import (STATE, SCRIPTS, append, archive_lines, discard, edit, finding,  # noqa: E402
                        mkdir, move, snapshot, write)

import pa_common as pc  # noqa: E402
import pa_undo as pu  # noqa: E402

_WORK = HERE.parent / "fixtures" / "work"


class UndoCase(ta.ApplyCase):

    project_name = "undo proj 撤销"

    def undo(self, run_id, *args):
        """Run pa_undo.main; returns (exit code, stdout, stderr)."""
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = pu.main(["--root", self.root, run_id] + list(args))
            except SystemExit as e:
                code = e.code
        return code, out.getvalue(), err.getvalue()

    def undone(self, run_id):
        return any(r.get("t") == "undone" for r in self.journal(run_id))

    def rich_project(self):
        self.entry()
        self.w("a.md", "# a\n[fig](img/fig.png) [n](notes/n.md)\n")
        self.w("img/fig.png", b"\x89PNG\r\n\x1a\n\0\0\0")
        self.w("notes/n.md", "n\n[a](../a.md)\n")
        self.w("INDEX.md", b"[a](a.md)\r\n`notes/n.md`\r\n")
        self.w("legacy.txt", "% 说明 'paper/main.txt'\r\nx = 1;\r\n".encode("gbk"))
        self.w("paper/main.txt", 'chapter "sections/one.tex"\n')
        self.w("paper/sections/one.tex", "one\n")
        self.w("STATUS.md", "stage: one\n")
        self.w("DECISIONS.md", "# Decisions\n")
        self.w("old exp 实验/data/raw.csv", "1,2\n")
        self.w("old exp 实验/readme.md", "[idx](../INDEX.md)\n")
        self.mkdir("old exp 实验/empty")
        self.w("build/cache/x.o", b"\0\1\2\3")
        self.w("build/readme.txt", "generated\n")
        self.w("paper/main.aux", "aux\n")
        self.w("script.sh", "#!/bin/sh\necho a.md\n")
        os.chmod(self.path("script.sh"), 0o755)
        os.utime(self.path("script.sh"), (ta.OLD, ta.OLD))
        self.link("links/a", "../a.md")
        self.link("links/abs", os.path.join(self.root, "notes", "n.md"))
        self.link("links/exp", "../old exp 实验")
        self.link("dangling", "nowhere")

    def rich_plan(self):
        return {"run_note": "everything at once",
                "actions": [
                    mkdir("archive/2026/deep"),
                    mkdir("brand new/empty too"),
                    move("a.md", "docs 文档/a.md"),
                    move("old exp 实验", "archive/2026/old exp 实验"),
                    move("notes/n.md", "docs 文档/notes/n.md"),
                    move("links/a", "docs 文档/a-link"),
                    move("paper/main.txt", "paper/src/main.txt"),
                    edit("STATUS.md", "stage: one", "stage: two\nnext: three"),
                    edit("legacy.txt", "x = 1;", "x = 2;"),
                    append("DECISIONS.md", "- 2026-01-02 moved things"),
                    append("docs 文档/a.md", "appended after the move"),
                    write("FACTS.md", "# Facts\n"),
                    write("brand new/sub/file 文件.md", "new\n"),
                    edit("FACTS.md", "# Facts", "# Facts\n- one"),
                    discard("build"),
                    discard("paper/main.aux"),
                    move("FACTS.md", "docs 文档/FACTS.md")],
                "questions": [{"id": "q-from-run", "ask": "anything?"}]}


class ByteExactTests(UndoCase):

    def test_undo_restores_everything_byte_for_byte(self):
        self.rich_project()
        self.ok({"actions": []})        # the state directory exists from here on
        before = self.project_snap()
        fp = pc.fingerprint(self.root)
        res = self.ok(self.rich_plan())
        self.assertEqual(len(res.summary["applied"]), 17)
        self.assertEqual(self.rb("legacy.txt"),
                         "% 说明 'paper/src/main.txt'\r\nx = 2;\r\n".encode("gbk"))
        self.assertEqual(self.r("paper/src/main.txt"), 'chapter "../sections/one.tex"\n')
        changed = self.project_snap()
        self.assertNotEqual(changed, before)
        self.assertNotEqual(pc.fingerprint(self.root), fp)
        # a few spot checks that the run did what the undo must take back
        self.assertEqual(self.rb("INDEX.md"), b"[a](docs%20\xe6\x96\x87\xe6\xa1\xa3/a.md)\r\n"
                                              b"`docs \xe6\x96\x87\xe6\xa1\xa3/notes/n.md`\r\n")
        self.assertEqual(os.readlink(self.path("docs 文档/a-link")), "a.md")
        self.assertFalse(self.exists("build"))
        kinds = set(s["op"] for s in self.steps(res.run_id))
        self.assertEqual(kinds, set(["mkdir", "rename", "rewrite", "create", "retarget",
                                     "discard"]))

        code, out, err = self.undo(res.run_id)
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.project_snap(), before)
        self.assertEqual(pc.fingerprint(self.root), fp)
        self.assertTrue(self.undone(res.run_id))
        self.assertIn("Undone run %s" % res.run_id, out)

    def test_each_kind_of_action_alone(self):
        self.rich_project()
        before = self.project_snap()
        for act in self.rich_plan()["actions"][:10] + [
                write("new.md", "x\n"), discard("build"), discard("paper/main.aux"),
                move("links/abs", "links/moved"), move("img", "pictures 图")]:
            res = self.apply([act])
            self.assertEqual(res.code, 0, res.out)
            self.assertNotEqual(self.project_snap(), before, act)
            code, out, _ = self.undo(res.run_id)
            self.assertEqual(code, 0, out)
            self.assertEqual(self.project_snap(), before, act)

    def test_several_runs_in_one_command_newest_first(self):
        self.w("a.md", "a\n")
        before = self.project_snap()
        first = self.ok([move("a.md", "d/a.md")])
        time.sleep(1.1)                              # run ids are timestamps to the second
        second = self.ok([move("d/a.md", "e/a.md")])
        self.assertNotEqual(first.run_id, second.run_id)
        # given oldest first: still undone newest first, in one command
        code, out, _ = self.undo(first.run_id, second.run_id)
        self.assertEqual(code, 0, out)
        self.assertLess(out.index(second.run_id), out.index(first.run_id))
        self.assertEqual(self.project_snap(), before)
        self.assertTrue(self.undone(first.run_id) and self.undone(second.run_id))

    def test_dry_run_of_several_runs_sees_the_newer_undone_first(self):
        self.entry()
        self.w("a.md", "a\n")
        self.w("STATUS.md", "stage: one\n")
        first = self.ok([move("a.md", "d/a.md"), edit("STATUS.md", "stage: one", "stage: two")])
        time.sleep(1.1)
        second = self.ok([move("d/a.md", "e/a.md"), edit("STATUS.md", "stage: two", "stage: three")])
        before = self.project_snap()
        code, out, _ = self.undo(second.run_id, first.run_id, "--dry-run")
        self.assertEqual(code, 0, out)
        self.assertNotIn("conflict", out.lower())
        self.assertEqual(self.project_snap(), before)
        self.assertEqual(self.undo(second.run_id, first.run_id)[0], 0)

    def test_several_runs_stop_at_the_first_that_does_not_complete(self):
        self.w("a.md", "a\n")
        self.w("b.md", "b\n")
        first = self.ok([move("a.md", "d/a.md")])
        time.sleep(1.1)
        second = self.ok([move("b.md", "e/b.md")])
        self.assertEqual(self.undo(second.run_id)[0], 0)          # already undone
        code, out, _ = self.undo(first.run_id, second.run_id)
        self.assertEqual(code, 2, out)
        self.assertIn("not attempted (older runs): %s" % first.run_id, out)
        self.assertFalse(self.undone(first.run_id))

    def test_modification_times_of_edited_files_come_back(self):
        self.w("f.md", "one\n", mtime=1500000000.123456)
        self.w("g.md", "[f](f.md)\n", mtime=1400000000.5)
        times = dict((n, os.stat(self.path(n)).st_mtime_ns) for n in ("f.md", "g.md"))
        res = self.ok([edit("f.md", "one", "two"), append("f.md", "three"),
                       move("f.md", "d/f.md")])
        self.assertNotEqual(os.stat(self.path("g.md")).st_mtime_ns, times["g.md"])
        self.assertEqual(self.undo(res.run_id)[0], 0)
        self.assertEqual(os.stat(self.path("f.md")).st_mtime_ns, times["f.md"])
        self.assertEqual(os.stat(self.path("g.md")).st_mtime_ns, times["g.md"])
        self.assertEqual(self.r("f.md"), "one\n")

    def test_discarded_items_come_back_from_the_trash(self):
        self.rich_project()
        before = self.project_snap()
        res = self.ok([discard("build"), discard("paper/main.aux")])
        trash = os.path.join(self.sd, "trash", res.run_id)
        self.assertEqual(sorted(os.listdir(trash)), ["build", "paper"])
        code, out, _ = self.undo(res.run_id)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.project_snap(), before)
        self.assertFalse(os.path.exists(os.path.join(trash, "build")))

    def test_created_directories_go_only_if_empty(self):
        self.w("a.md", "a\n")
        res = self.ok([mkdir("made/empty"), mkdir("made/used"), move("a.md", "moved to/a.md"),
                       write("written/deep/w.md", "w\n")])
        self.w("made/used/mine.txt", "added after the run\n")
        self.w("moved to/also mine.txt", "added after the run\n")
        code, out, _ = self.undo(res.run_id)
        self.assertEqual(code, 0, out)
        self.assertTrue(self.undone(res.run_id))
        self.assertTrue(self.exists("a.md"))
        self.assertFalse(self.exists("made/empty"))
        self.assertFalse(self.exists("written"))
        self.assertEqual(self.r("made/used/mine.txt"), "added after the run\n")
        self.assertEqual(self.r("moved to/also mine.txt"), "added after the run\n")
        self.assertIn("Kept (3):", out)
        self.assertIn("made/used kept: no longer empty", out)
        self.assertIn("moved to kept: no longer empty", out)

    def test_a_file_the_run_wrote_is_not_deleted_by_the_undo(self):
        res = self.ok([write("new/n.md", "from the plan\n")])
        self.assertEqual(self.undo(res.run_id)[0], 0)
        self.assertFalse(self.exists("new"))
        kept = os.path.join(self.sd, "trash", res.run_id, "undone", "new", "n.md")
        with open(kept) as f:
            self.assertEqual(f.read(), "from the plan\n")

    def test_files_added_inside_a_moved_folder_travel_back_with_it(self):
        self.w("d/a.md", "a\n")
        res = self.ok([move("d", "archive/d")])
        self.w("archive/d/later.md", "later\n")
        self.assertEqual(self.undo(res.run_id)[0], 0)
        self.assertEqual(self.r("d/later.md"), "later\n")
        self.assertFalse(self.exists("archive"))

    def test_undo_of_a_relocated_state_directory(self):
        self.w(STATE + "/config.json", json.dumps({"state_dir": "meta/pa 状态"}))
        self.state_dirs.append("meta/pa 状态")
        self.mkdir("meta")
        self.w("a.md", "a\n")
        before = self.project_snap()
        res = self.ok([move("a.md", "n/a.md"), write("w.md", "w\n")])
        self.assertEqual(self.undo(res.run_id)[0], 0)
        self.assertEqual(self.project_snap(), before)


class ConflictTests(UndoCase):

    def setUp(self):
        UndoCase.setUp(self)
        self.w("a.md", "# a\n")
        self.w("INDEX.md", "[a](a.md)\n")
        self.w("STATUS.md", "stage: one\n")
        self.w("other.md", "o\n")

    def test_a_file_edited_after_the_run_is_left_alone(self):
        before = self.project_snap()
        res = self.ok([edit("STATUS.md", "stage: one", "stage: two"),
                       move("other.md", "notes/other.md")])
        self.w("STATUS.md", "stage: two, and mine\n", mtime=None)
        mine = self.rb("STATUS.md")
        code, out, _ = self.undo(res.run_id)
        self.assertEqual(code, 1, out)
        self.assertEqual(self.rb("STATUS.md"), mine)
        self.assertIn("STATUS.md was edited after the run in the same lines; left alone", out)
        self.assertIn("NOT complete", out)
        self.assertFalse(self.undone(res.run_id))
        # what could be reversed was reversed
        self.assertTrue(self.exists("other.md"))
        self.assertFalse(self.exists("notes"))
        # trying again changes nothing and is still not complete
        again = self.project_snap()
        code, out, _ = self.undo(res.run_id)
        self.assertEqual(code, 1)
        self.assertEqual(self.project_snap(), again)
        # once the later edit is taken out by hand, the undo completes
        self.w("STATUS.md", "stage: two\n", mtime=None)
        code, out, _ = self.undo(res.run_id)
        self.assertEqual(code, 0, out)
        self.assertTrue(self.undone(res.run_id))
        self.assertEqual(self.project_snap(), before)

    def test_later_edits_elsewhere_in_a_file_stay_and_the_rest_goes_back(self):
        self.w("STATUS.md", "one\nstage: one\nthree\n")
        res = self.ok([edit("STATUS.md", "stage: one", "stage: two"), move("a.md", "notes/a.md"),
                       move("other.md", "notes/other.md")])
        self.w("STATUS.md", "mine first\none\nstage: two\nthree\nmine last\n", mtime=None)
        self.w("INDEX.md", "[a](notes/a.md)\nand a line of mine\n", mtime=None)
        self.w("notes/other.md", "o\nworked on\n", mtime=None)
        code, out, _ = self.undo(res.run_id)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.r("STATUS.md"), "mine first\none\nstage: one\nthree\nmine last\n")
        self.assertEqual(self.r("INDEX.md"), "[a](a.md)\nand a line of mine\n")
        self.assertEqual(self.r("other.md"), "o\nworked on\n")
        self.assertTrue(self.exists("a.md"))
        self.assertFalse(self.exists("notes"))
        self.assertIn("STATUS.md was edited after the run; those edits stay in it", out)
        self.assertIn("notes/other.md was edited after the run; it went back with that change", out)

    def test_a_reference_edited_after_the_run_keeps_the_move_it_belongs_to(self):
        res = self.ok([move("a.md", "notes/a.md"), move("other.md", "notes/other.md")])
        self.w("INDEX.md", "[a](notes/a.md) and mine\n", mtime=None)
        code, out, _ = self.undo(res.run_id)
        self.assertEqual(code, 1, out)
        # the link still points at a file that exists: the move stayed with it
        self.assertEqual(self.r("INDEX.md"), "[a](notes/a.md) and mine\n")
        self.assertTrue(self.exists("notes/a.md"))
        self.assertFalse(self.exists("a.md"))
        # the unrelated action was reversed
        self.assertTrue(self.exists("other.md"))
        self.assertIn("INDEX.md was edited after the run", out)
        self.assertFalse(self.undone(res.run_id))

    def test_an_earlier_move_is_not_taken_back_from_under_a_later_edit_that_stays(self):
        res = self.ok([move("STATUS.md", "memory/STATUS.md"),
                       edit("memory/STATUS.md", "stage: one", "stage: two"),
                       move("other.md", "notes/other.md")])
        self.w("memory/STATUS.md", "stage: two and mine\n", mtime=None)
        code, out, _ = self.undo(res.run_id)
        self.assertEqual(code, 1, out)
        self.assertEqual(self.r("memory/STATUS.md"), "stage: two and mine\n")
        self.assertFalse(self.exists("STATUS.md"))
        self.assertTrue(self.exists("other.md"))
        self.assertIn("stays where the run put it", out)

    def test_the_original_place_taken_again_is_not_overwritten(self):
        res = self.ok([move("a.md", "notes/a.md")])
        self.w("a.md", "a new file with the old name\n")
        code, out, _ = self.undo(res.run_id)
        self.assertEqual(code, 1, out)
        self.assertEqual(self.r("a.md"), "a new file with the old name\n")
        self.assertEqual(self.r("notes/a.md"), "# a\n")
        self.assertIn("a.md exists again; not overwriting it", out)

    def test_a_written_file_changed_after_the_run_is_kept(self):
        res = self.ok([write("FACTS.md", "# Facts\n")])
        self.w("FACTS.md", "# Facts\n- mine\n")
        code, out, _ = self.undo(res.run_id)
        self.assertEqual(code, 0, out)
        self.assertIn("FACTS.md, which the run created, was edited since and stays", out)
        self.assertEqual(self.r("FACTS.md"), "# Facts\n- mine\n")

    def test_a_symlink_changed_after_the_run_is_kept(self):
        self.link("ln", "a.md")
        res = self.ok([move("a.md", "notes/a.md")])
        self.assertEqual(os.readlink(self.path("ln")), "notes/a.md")
        os.unlink(self.path("ln"))
        os.symlink("other.md", self.path("ln"))
        code, out, _ = self.undo(res.run_id)
        self.assertEqual(code, 1)
        self.assertEqual(os.readlink(self.path("ln")), "other.md")
        self.assertIn("symlink ln was changed after the run", out)

    def test_a_moved_file_that_is_gone(self):
        res = self.ok([move("a.md", "notes/a.md")])
        os.rename(self.path("notes/a.md"), self.path("notes/renamed.md"))
        code, out, _ = self.undo(res.run_id)
        self.assertEqual(code, 1)
        self.assertIn("a.md is no longer at notes/a.md", out)
        self.assertTrue(self.exists("notes/renamed.md"))

    def test_a_missing_backup_is_a_conflict_not_a_guess(self):
        res = self.ok([edit("STATUS.md", "stage: one", "stage: two")])
        step = [s for s in self.steps(res.run_id) if s["op"] == "rewrite"][0]
        os.unlink(os.path.join(self.sd, *step["backup"].split("/")))
        code, out, _ = self.undo(res.run_id)
        self.assertEqual(code, 1)
        self.assertEqual(self.r("STATUS.md"), "stage: two\n")
        self.assertIn("backup of STATUS.md is missing", out)

    def test_conflicts_as_json(self):
        res = self.ok([edit("STATUS.md", "stage: one", "stage: two")])
        self.w("STATUS.md", "changed\n")
        code, out, _ = self.undo(res.run_id, "--json")
        self.assertEqual(code, 1)
        data = json.loads(out)
        self.assertEqual(data["status"], "conflict")
        self.assertEqual(data["run"], res.run_id)
        self.assertEqual(len(data["conflicts"]), 1)

    def test_moved_file_edited_in_later_run_conflicts_on_undo(self):
        self.w("x.txt", "v0\n")
        r1 = self.ok([move("x.txt", "sub/x.txt")])
        r2 = self.ok([edit("sub/x.txt", "v0", "v2")])
        # dry-run and real undo of Run 1 must both report a conflict and leave sub/x.txt alone
        code, out, _ = self.undo(r1.run_id, "--dry-run", "--json")
        self.assertEqual(code, 1, out)
        self.assertEqual(json.loads(out)["status"], "conflict")
        code, out, _ = self.undo(r1.run_id, "--json")
        self.assertEqual(code, 1, out)
        data = json.loads(out)
        self.assertEqual(data["status"], "conflict")
        self.assertTrue(data["conflicts"])
        self.assertFalse(self.undone(r1.run_id))
        self.assertEqual(self.r("sub/x.txt"), "v2\n")
        self.assertFalse(self.exists("x.txt"))
        # Run 2 can still be undone cleanly, after which Run 1 undoes cleanly too
        code, out, _ = self.undo(r2.run_id)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.r("sub/x.txt"), "v0\n")
        code, out, _ = self.undo(r1.run_id)
        self.assertEqual(code, 0, out)
        self.assertTrue(self.undone(r1.run_id))
        self.assertEqual(self.r("x.txt"), "v0\n")
        self.assertFalse(self.exists("sub"))

    def test_a_moved_file_edited_by_the_user_goes_back_with_the_edit(self):
        self.w("x.txt", "v0\n")
        res = self.ok([move("x.txt", "sub/x.txt")])
        self.w("sub/x.txt", "edited by user\n", mtime=None)
        code, out, _ = self.undo(res.run_id)
        self.assertEqual(code, 0, out)
        self.assertTrue(self.undone(res.run_id))
        self.assertEqual(self.r("x.txt"), "edited by user\n")
        self.assertFalse(self.exists("sub"))

    def test_a_moved_folder_goes_back_as_it_is_now(self):
        self.w("d/one.txt", "one\n")
        self.w("d/sub/two.txt", "two\n")
        res = self.ok([move("d", "archive/d")])
        self.w("archive/d/sub/two.txt", "changed\n", mtime=None)
        code, out, _ = self.undo(res.run_id)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.r("d/sub/two.txt"), "changed\n")
        self.assertFalse(self.exists("archive"))

        # a file the user took out of it stays where the user put it
        self.w("e/one.txt", "one\n")
        res2 = self.ok([move("e", "archive/e")])
        os.rename(self.path("archive/e/one.txt"), self.path("elsewhere.txt"))
        code, out, _ = self.undo(res2.run_id)
        self.assertEqual(code, 0, out)
        self.assertIn("one.txt is no longer at", out)
        self.assertTrue(self.exists("elsewhere.txt"))
        self.assertTrue(self.exists("e"))


class RefusalTests(UndoCase):

    def setUp(self):
        UndoCase.setUp(self)
        self.w("a.md", "a\n")

    def test_undoing_twice_is_refused(self):
        res = self.ok([move("a.md", "n/a.md")])
        self.assertEqual(self.undo(res.run_id)[0], 0)
        after = self.snap()
        code, out, _ = self.undo(res.run_id)
        self.assertEqual(code, 2)
        self.assertIn("already undone", out)
        self.assertEqual(self.snap(), after)
        self.assertTrue(self.exists("a.md"))

    def test_unknown_and_malformed_run_ids(self):
        self.ok([move("a.md", "n/a.md")])
        before = self.snap()
        for rid, needle in (("20200101-000000", "no journal for run"),
                            ("yesterday", "not a run id"),
                            ("../../etc/passwd", "not a run id"),
                            ("20200101-000000/../x", "not a run id")):
            code, out, _ = self.undo(rid)
            self.assertEqual(code, 2, rid)
            self.assertIn(needle, out)
        self.assertEqual(self.snap(), before)

    def test_no_state_directory_at_all(self):
        code, out, _ = self.undo("20200101-000000")
        self.assertEqual(code, 2)
        self.assertFalse(self.exists(".claude"))

    def test_a_run_that_was_rolled_back_cannot_be_undone(self):
        self.after = self.scan([finding("F1", "dead-pointer", "a.md", "CLAUDE.md", 1)])
        res = self.apply([move("a.md", "n/a.md")])
        self.assertEqual(res.code, 3)
        code, out, _ = self.undo(res.run_id)
        self.assertEqual(code, 2)
        self.assertIn("already undone", out)

    def test_the_lock_of_another_run_is_respected(self):
        res = self.ok([move("a.md", "n/a.md")])
        os.makedirs(os.path.join(self.sd, "lock"))
        pc.atomic_write_json(os.path.join(self.sd, "lock", "owner.json"),
                             {"pid": 1, "host": "elsewhere", "started": time.time()})
        code, out, err = self.undo(res.run_id)
        self.assertEqual(code, 2)
        self.assertIn("lock", err)
        self.assertTrue(self.exists("n/a.md"))

    def test_a_forged_journal_cannot_reach_outside_the_project(self):
        res = self.ok([move("a.md", "n/a.md")])
        outside = os.path.join(self.tmp, "outside.md")
        with open(outside, "w") as f:
            f.write("theirs\n")
        jpath = os.path.join(self.sd, "journal", res.run_id + ".jsonl")
        for step in ({"t": "step", "seq": 90, "action": 9, "op": "rename",
                      "from": "../stolen.md", "to": "../outside.md"},
                     {"t": "step", "seq": 91, "action": 9, "op": "rename",
                      "from": "/tmp/x", "to": outside},
                     {"t": "step", "seq": 92, "action": 10, "op": "create",
                      "file": "../outside.md", "sha_after": ta.sha1(b"theirs\n")},
                     {"t": "step", "seq": 93, "action": 11, "op": "mkdir", "path": ".."},
                     {"t": "step", "seq": 94, "action": 12, "op": "explode", "path": "a"}):
            pc.append_jsonl(jpath, step)
        code, out, _ = self.undo(res.run_id)
        self.assertEqual(code, 1, out)
        with open(outside) as f:
            self.assertEqual(f.read(), "theirs\n")
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "stolen.md")))
        self.assertIn("not usable", out)
        self.assertTrue(self.exists("a.md"))      # the genuine step was reversed

    def test_a_damaged_journal_is_refused(self):
        res = self.ok([move("a.md", "n/a.md")])
        jpath = os.path.join(self.sd, "journal", res.run_id + ".jsonl")
        with open(jpath, "rb") as f:
            lines = f.read().split(b"\n")
        lines.insert(1, b"{ damaged")
        with open(jpath, "wb") as f:
            f.write(b"\n".join(lines))
        code, out, _ = self.undo(res.run_id)
        self.assertEqual(code, 2)
        self.assertIn("damaged", out)
        self.assertTrue(self.exists("n/a.md"))


class JournalStateTests(UndoCase):

    def setUp(self):
        UndoCase.setUp(self)
        self.w("a.md", "a\n")
        self.w("b.md", "b\n")
        self.w("INDEX.md", "[a](a.md) [b](b.md)\n")

    def test_dry_run_changes_nothing_and_tells_the_truth(self):
        res = self.ok([move("a.md", "n/a.md"), edit("b.md", "b", "B")])
        before = self.snap()
        code, out, _ = self.undo(res.run_id, "--dry-run")
        self.assertEqual(code, 0, out)
        self.assertIn("Dry run", out)
        self.assertIn("4 steps", out)
        self.assertEqual(self.snap(), before)
        self.w("b.md", "changed\n")
        before = self.snap()
        code, out, _ = self.undo(res.run_id, "--dry-run")
        self.assertEqual(code, 1)
        self.assertIn("b.md was edited after the run", out)
        self.assertEqual(self.snap(), before)
        self.assertFalse(self.undone(res.run_id))

    def test_a_run_that_was_killed_mid_way_can_still_be_undone(self):
        before = self.project_snap()
        res = self.ok([move("a.md", "n/a.md"), move("b.md", "n/b.md")])
        jpath = os.path.join(self.sd, "journal", res.run_id + ".jsonl")
        # as if the process died: no "end" record, and one step journaled
        # that never ran
        recs = [r for r in pc.read_jsonl(jpath) if r["t"] != "end"]
        with open(jpath, "w", encoding="utf-8") as f:
            for r in recs:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
            f.write(json.dumps({"t": "step", "seq": 99, "action": 5, "op": "rename",
                                "from": "INDEX.md", "to": "n/INDEX.md", "kind": "file"}) + "\n")
            f.write('{"t": "step", "seq": 100, "action": 6, "op": "ren')    # cut short
        code, out, _ = self.undo(res.run_id)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.project_snap(), before)

    def test_questions_the_run_added_leave_with_it(self):
        os.makedirs(self.sd)
        pc.atomic_write_json(os.path.join(self.sd, "pending.json"),
                             {"questions": [{"id": "older", "ask": "older?", "run": "x"}]})
        res = self.ok({"actions": [move("a.md", "n/a.md")],
                       "questions": [{"id": "from-run", "ask": "new?"},
                                     {"id": "older", "ask": "asked again"}]})
        doc = pc.read_json(os.path.join(self.sd, "pending.json"))
        self.assertEqual([q["id"] for q in doc["questions"]], ["older", "from-run"])
        self.assertEqual(self.undo(res.run_id)[0], 0)
        doc = pc.read_json(os.path.join(self.sd, "pending.json"))
        self.assertEqual([q["id"] for q in doc["questions"]], ["older"])

    def test_the_report_says_the_run_was_undone(self):
        res = self.ok([move("a.md", "n/a.md")])
        self.assertEqual(self.undo(res.run_id)[0], 0)
        last = self.last_report()
        self.assertIn("Undone ", last)
        self.assertIn("run %s were reversed" % res.run_id, last)
        with open(os.path.join(self.sd, "reports", res.run_id + ".md"), encoding="utf-8") as f:
            self.assertEqual(f.read(), last)

    def test_an_older_run_can_be_undone_when_nothing_depends_on_it(self):
        one = self.ok([move("a.md", "n/a.md")])
        two = self.ok([move("b.md", "m/b.md")])
        # INDEX.md was rewritten by both runs: the older one finds it changed
        code, out, _ = self.undo(one.run_id)
        self.assertEqual(code, 1)
        self.assertIn("INDEX.md was edited after the run", out)
        self.assertTrue(self.exists("n/a.md"))
        # newest first works
        self.assertEqual(self.undo(two.run_id)[0], 0)
        self.assertEqual(self.undo(one.run_id)[0], 0)
        self.assertEqual(self.r("INDEX.md"), "[a](a.md) [b](b.md)\n")
        self.assertEqual(sorted(n for n in os.listdir(self.root) if n != ".claude"),
                         ["INDEX.md", "a.md", "b.md"])

    def test_undo_run_api(self):
        res = self.ok([move("a.md", "n/a.md")])
        got = pu.undo_run(self.root, res.run_id, dry_run=True)
        self.assertEqual((got["status"], got["exit"], got["reversed"]), ("undone", 0, 3))
        self.assertTrue(self.exists("n/a.md"))
        got = pu.undo_run(self.root, res.run_id)
        self.assertEqual((got["status"], got["exit"], got["conflicts"]), ("undone", 0, []))
        got = pu.undo_run(self.root, res.run_id)
        self.assertEqual((got["status"], got["exit"]), ("refused", 2))


class UndoCommandLineTests(UndoCase):

    def test_as_a_process_with_spaces_and_cjk_in_every_path(self):
        self.rich_project()
        before = self.project_snap()
        res = self.ok(self.rich_plan())
        cmd = [sys.executable, str(SCRIPTS / "pa_undo.py"), "--root", self.root, res.run_id]
        proc = subprocess.run(cmd + ["--dry-run"], stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, cwd=self.tmp)
        self.assertEqual(proc.returncode, 0, proc.stderr.decode())
        self.assertNotEqual(self.project_snap(), before)
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=self.tmp)
        self.assertEqual(proc.returncode, 0, proc.stderr.decode())
        self.assertEqual(self.project_snap(), before)
        self.assertFalse(os.path.exists(os.path.join(self.sd, "lock")))
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=self.tmp)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("already undone", proc.stdout.decode())

    def test_help_and_bad_arguments(self):
        script = str(SCRIPTS / "pa_undo.py")
        proc = subprocess.run([sys.executable, script, "--help"], stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE)
        self.assertEqual(proc.returncode, 0)
        text = " ".join(proc.stdout.decode().split())
        for needle in ("--dry-run", "0 undone", "1 conflicts", "2 refused"):
            self.assertIn(needle, text)
        proc = subprocess.run([sys.executable, script, "--root",
                               os.path.join(self.tmp, "nowhere"), "20200101-000000"],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(proc.returncode, 2)


# ---------------------------------------------------------- archive-lines

class ArchiveLinesUndoTests(ta.ArchiveLinesCase, UndoCase):
    """Reversing archive-lines: the record gets its lines back, an archive
    file the run made goes, one that existed gets its old bytes back."""

    def test_the_record_gets_its_lines_back_and_what_the_run_made_is_removed(self):
        self.w("LOG.md", self.LOG, mtime=1500000000.123456)
        self.ok({"actions": []})        # the state directory exists from here on
        before = self.project_snap()
        fp = pc.fingerprint(self.root)
        res = self.ok([archive_lines("LOG.md", 2, 3, "archive/2026/LOG.md")])
        self.assertEqual(self.r("LOG.md"), "# Log\n")
        self.assertNotEqual(self.project_snap(), before)
        self.assertNotEqual(os.stat(self.path("LOG.md")).st_mtime_ns, before["LOG.md"][-1])
        code, out, err = self.undo(res.run_id)
        self.assertEqual(code, 0, out + err)
        # bytes, mode and modification time of the record, and the set of folders
        self.assertEqual(self.project_snap(), before)
        self.assertEqual(pc.fingerprint(self.root), fp)
        self.assertFalse(self.exists("archive"))
        self.assertTrue(self.undone(res.run_id))
        self.assertIn("Undone run %s: 4 steps reversed" % res.run_id, out)
        # the file the run made is in the run's trash: nothing is deleted
        kept = os.path.join(self.sd, "trash", res.run_id, "undone", "archive", "2026", "LOG.md")
        with open(kept, "rb") as f:
            self.assertEqual(f.read(), b"- 2026-01-01 did a\n- 2026-01-02 did b\n")

    def test_an_archive_file_that_existed_gets_its_old_bytes_mode_and_time_back(self):
        self.w("LOG.md", self.LOG, mtime=1500000000.123456)
        self.w("archive/LOG-old.md", "# Old\r\n- 2025-12-31 last year\r\n", mtime=None)
        os.chmod(self.path("archive/LOG-old.md"), 0o640)
        os.utime(self.path("archive/LOG-old.md"), ns=(1400000000500000000, 1400000000500000000))
        before = self.project_snap()
        res = self.ok([archive_lines("LOG.md", 2, 3, "archive/LOG-old.md")])
        self.assertNotEqual(self.project_snap(), before)
        self.assertEqual(self.r("archive/LOG-old.md"),
                         "# Old\r\n- 2025-12-31 last year\r\n- 2026-01-01 did a\n- 2026-01-02 did b\n")
        self.assertEqual(self.undo(res.run_id)[0], 0)
        self.assertEqual(self.project_snap(), before)
        self.assertTrue(self.undone(res.run_id))
        # nothing was put into the trash: no file was created or lost
        self.assertFalse(os.path.exists(os.path.join(self.sd, "trash", res.run_id, "undone")))

    def test_an_archive_file_changed_after_the_run_is_a_conflict(self):
        res = self.ok([archive_lines("LOG.md", 2, 3, "archive/2026/LOG.md")])
        self.w("archive/2026/LOG.md", "- 2026-01-01 did a\n- 2026-01-02 did b\nmine\n", mtime=None)
        code, out, _ = self.undo(res.run_id, "--dry-run")
        self.assertEqual(code, 1, out)
        before = self.project_snap()
        code, out, _ = self.undo(res.run_id)
        self.assertEqual(code, 1, out)
        self.assertIn("archive/2026/LOG.md was edited after the run; left alone", out)
        self.assertIn("NOT complete", out)
        self.assertFalse(self.undone(res.run_id))
        # the action is left alone as a whole: the lines are not put back either,
        # so they exist exactly once
        self.assertEqual(self.project_snap(), before)
        self.assertEqual(self.r("LOG.md"), "# Log\n")
        self.assertFalse(os.path.exists(os.path.join(self.sd, "trash", res.run_id, "undone")))
        # once the later edit is taken out by hand, the undo completes
        self.w("archive/2026/LOG.md", "- 2026-01-01 did a\n- 2026-01-02 did b\n", mtime=None)
        self.assertEqual(self.undo(res.run_id)[0], 0)
        self.assertEqual(self.r("LOG.md"), self.LOG)
        self.assertFalse(self.exists("archive"))

    def test_lines_added_to_a_record_after_the_run_stay(self):
        res = self.ok([archive_lines("LOG.md", 2, 3, "archive/LOG.md")])
        self.w("LOG.md", "# Log\n- mine\n", mtime=None)
        code, out, _ = self.undo(res.run_id)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.r("LOG.md"), "# Log\n- 2026-01-01 did a\n- 2026-01-02 did b\n- mine\n")
        self.assertFalse(self.exists("archive"))

    def test_an_archive_file_deleted_after_the_run(self):
        res = self.ok([archive_lines("LOG.md", 2, 3, "archive/LOG.md")])
        os.unlink(self.path("archive/LOG.md"))
        self.assertEqual(self.undo(res.run_id)[0], 0)
        self.assertEqual(self.r("LOG.md"), self.LOG)
        self.assertFalse(self.exists("archive"))

    def test_folders_the_run_made_stay_when_something_was_put_in_them(self):
        res = self.ok([archive_lines("LOG.md", 2, 3, "archive/2026/LOG.md")])
        self.w("archive/2026/mine.txt", "added after the run\n")
        code, out, _ = self.undo(res.run_id)
        self.assertEqual(code, 0, out)
        self.assertTrue(self.undone(res.run_id))
        self.assertEqual(self.r("LOG.md"), self.LOG)
        self.assertFalse(self.exists("archive/2026/LOG.md"))
        self.assertEqual(self.r("archive/2026/mine.txt"), "added after the run\n")
        self.assertIn("Kept (2):", out)
        self.assertIn("archive/2026 kept: no longer empty", out)
        self.assertIn("archive kept: no longer empty", out)

    def test_two_archive_lines_on_one_record_and_one_archive_file(self):
        self.w("DECISIONS.md", "# D\n- one\n- two\n- three\n")
        before = self.project_snap()
        res = self.ok([archive_lines("LOG.md", 2, 3, "archive/2026/both.md"),
                       archive_lines("LOG.md", 1, 1, "archive/2026/only.md"),
                       archive_lines("DECISIONS.md", 2, 3, "archive/2026/both.md")])
        self.assertEqual(self.r("archive/2026/both.md"),
                         "- 2026-01-01 did a\n- 2026-01-02 did b\n- one\n- two\n")
        self.assertEqual(self.r("archive/2026/only.md"), "# Log\n")
        self.assertEqual(self.r("LOG.md"), "")
        self.assertEqual(self.undo(res.run_id)[0], 0)
        self.assertEqual(self.project_snap(), before)

    def test_together_with_the_other_actions_of_the_run(self):
        self.w("a.md", "a\n")
        before = self.project_snap()
        res = self.ok([move("a.md", "notes/a.md"),
                       archive_lines("LOG.md", 2, 3, "archive/2026/LOG.md"),
                       append("LOG.md", "- 2026-01-03 did c"),
                       edit("archive/2026/LOG.md", "did a", "did A")])
        self.assertEqual(len(res.summary["applied"]), 4)
        self.assertEqual(self.r("archive/2026/LOG.md"), "- 2026-01-01 did A\n- 2026-01-02 did b\n")
        self.assertEqual(self.undo(res.run_id)[0], 0)
        self.assertEqual(self.project_snap(), before)

    def test_a_run_killed_before_the_record_was_touched_can_still_be_undone(self):
        before = self.project_snap()
        res = self.ok([archive_lines("LOG.md", 2, 3, "archive/new/LOG.md")])
        # as if the process died after the last journal entry and before that step ran:
        # the archive file is there, the record was never touched
        step = [s for s in self.steps(res.run_id) if s["op"] == "rewrite"][0]
        with open(os.path.join(self.sd, *step["backup"].split("/")), "rb") as f:
            self.w("LOG.md", f.read(), mtime=None)
        os.utime(self.path("LOG.md"), ns=(step["mtime_ns"], step["mtime_ns"]))
        self.assertTrue(self.exists("archive/new/LOG.md"))
        self.assertEqual(self.project_snap()["LOG.md"], before["LOG.md"])
        self.assertEqual(self.undo(res.run_id)[0], 0)
        self.assertEqual(self.project_snap(), before)
        self.assertFalse(self.exists("archive/new"))

    def test_dry_run_of_the_undo_changes_nothing(self):
        res = self.ok([archive_lines("LOG.md", 2, 3, "archive/new/LOG.md")])
        changed = self.project_snap()
        code, out, _ = self.undo(res.run_id, "--dry-run")
        self.assertEqual(code, 0, out)
        self.assertIn("Dry run: would undo run %s: 4 steps reversed" % res.run_id, out)
        self.assertEqual(self.project_snap(), changed)
        self.assertFalse(self.undone(res.run_id))
        self.assertEqual(self.undo(res.run_id)[0], 0)
        self.assertFalse(self.exists("archive/new"))
        self.assertEqual(self.r("LOG.md"), self.LOG)

    def test_as_a_process(self):
        res = self.ok([archive_lines("LOG.md", 2, 3, "archive/2026/LOG.md")])
        cmd = [sys.executable, str(SCRIPTS / "pa_undo.py"), "--root", self.root, res.run_id]
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=self.tmp)
        self.assertEqual(proc.returncode, 0, proc.stdout.decode() + proc.stderr.decode())
        self.assertEqual(self.r("LOG.md"), self.LOG)
        self.assertFalse(self.exists("archive"))


if __name__ == "__main__":
    unittest.main()
