#!/usr/bin/env python3
"""Unit tests for scripts/pa_report.py.

Run: python3 -m unittest discover -s <repo>/tests -p "test_report.py"
"""
import contextlib
import io
import json
import os
import unittest
from unittest import mock

from test_apply import ApplyCase, move, pa, pc, pu
import pa_report as pr


def finding(kind, path, **kw):
    return dict({"id": "F1", "type": kind, "path": path}, **kw)


class ReportCase(ApplyCase):
    def apply(self, rid, **plan):
        self.w("../plan.json", json.dumps(dict({"run_note": "", "actions": []}, **plan)))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = pa.main(["--root", self.root, "--plan", self.path("../plan.json"),
                            "--mode", "session", "--run-id", rid])
        return code, out.getvalue()

    def setUp(self):
        super().setUp()
        self.entry()
        self.found = []
        p = mock.patch.object(pa, "run_scan", lambda root, cmd=None: {
            "root": self.root, "findings": self.found, "inbound": []})
        p.start()
        self.addCleanup(p.stop)

    def report(self, *ids):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = pr.main(["--root", self.root] + list(ids))
        return code, out.getvalue(), err.getvalue()

    A, B = "20990101-000001", "20990101-000002"

    def test_gathers_every_run_not_only_the_last(self):
        self.w("a.md", "a")
        self.apply(self.A, actions=[move("a.md", "notes/a.md"), move("gone.md", "notes/g.md")],
                   observations=[{"about": "tpl", "note": "conflicts with the red line"}],
                   questions=[{"id": "q1", "ask": "which one?"}])
        self.apply(self.B, observations=[{"about": "log.md", "note": "stopped in June"},
                                         {"about": "tpl", "note": "conflicts with the red line"}])
        before = self.snap()
        code, out, _ = self.report(self.B, self.A, self.A)
        self.assertEqual(code, 0)
        self.assertEqual(out.count("tpl: conflicts with the red line"), 1)
        for text in ("log.md: stopped in June", "moved 1 file: a.md → notes/a.md", "refused: ", "gone.md", "[q1] which one?"):
            self.assertIn(text, out)
        listed, layout = out.split("\n\nNow write the final message.")
        self.assertTrue(listed.endswith(" %s %s" % (self.B, self.A)), out)
        self.assertLess(layout.index("**Needs you**"), layout.index("**What changed**"))
        self.assertEqual(self.snap(), before)        # read-only

    def test_findings_are_named_and_counted(self):
        self.found = [finding("status-history", "S.md", detail="59 of its 214 lines carry a date"),
                      finding("nested-repo", "sub")] + [
                      finding("needs-path", "f%d.md" % i) for i in range(23)]
        code, out, _ = self.report()
        self.assertEqual(code, 0)
        self.assertIn("S.md — 59 of its 214 lines carry a date", out)
        self.assertIn("needs-path (23): f0.md; ", out)
        self.assertIn("+3 more", out)
        self.assertNotIn("nested-repo", out)
        self.assertIn("2 items for the final message", out)

    def test_undone_run_is_left_out(self):
        self.w("a.md", "a")
        self.apply(self.A, actions=[move("a.md", "notes/a.md")],
                   observations=[{"about": "x", "note": "seen"}])
        self.assertEqual(pu.undo_run(self.root, self.A)["exit"], 0)
        code, out, _ = self.report(self.A)
        self.assertEqual(code, 0)
        self.assertNotIn("x: seen", out)
        self.assertIn("Already undone, left out: " + self.A, out)
        self.assertNotIn("a.md", out)
        self.assertNotIn("Undo:", out)

    def test_secrets_are_redacted(self):
        secret = "sk-ant-" + "a1B2" * 12
        self.apply(self.A, observations=[{"about": "n.md", "note": "holds " + secret}])
        self.assertNotIn(secret, self.report(self.A)[1])

    def test_unknown_run_and_failed_scan_exit_2(self):
        for bad in ("20990101-000009", "../x"):
            code, out, err = self.report(bad)
            self.assertEqual((code, out), (2, ""))
            self.assertIn("no run", err)
        with mock.patch.object(pa, "run_scan", side_effect=pa.ScanError("boom")):
            code, out, err = self.report()
        self.assertEqual((code, out), (2, ""))
        self.assertIn("boom", err)

    def test_run_journaled_before_this_field_existed(self):
        self.apply(self.A, observations=[{"about": "x", "note": "seen"}])
        path = pu.journal_file(self.sd, self.A)
        recs = [r for r in pc.read_jsonl(path)]
        for r in recs:
            r.pop("left", None), r.pop("refusals", None)
        os.unlink(path)
        for r in recs:
            pc.append_jsonl(path, r)
        self.assertIn("x: seen", self.report(self.A)[1])


del ApplyCase

if __name__ == "__main__":
    unittest.main()
