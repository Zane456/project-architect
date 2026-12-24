#!/usr/bin/env python3
"""Unit tests for "pa_daily.py --on-open" and "--every".

Run: python3 -m unittest discover -s <repo>/tests -p "test_on_open.py"
"""
import json
import os
import subprocess
import sys
import time
import unittest

import test_daily as td
from test_daily import pc, pd


class OnOpenCase(td.DailyCase):
    def setUp(self):
        super().setUp()
        self.project()
        self.config()
        td.put(self.sd, "schedule.json", '{"when": "open"}')

    def env(self, **more):
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("CLAUDE") and k != pd.BACKGROUND_ENV}
        env.update(PA_SCAN_CMD=" ".join(td.shlex.quote(x) for x in self.cmds["scan"]))
        env.update(more)
        return env

    def open_session(self, stdin="{}", cwd=None, **env):
        t = time.time()
        p = subprocess.run([sys.executable, str(td.SCRIPTS / "pa_daily.py"), "--on-open",
                            "--root", self.root], input=stdin.encode(), stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, env=self.env(**env), timeout=20,
                           cwd=cwd or self.root)
        self.took = time.time() - t
        self.assertEqual((p.returncode, p.stderr), (0, b""))
        return p.stdout.decode()

    def calls(self):
        p = os.path.join(self.ctl, "planner.calls")
        return len(self.ctl_lines("planner.calls")) if os.path.exists(p) else 0

    def settle(self, status="applied"):
        """Wait until the background run has ended."""
        end = time.time() + 15
        while time.time() < end:
            p = os.path.join(self.sd, "state.json")
            if os.path.exists(p) and pc.live_lock(self.root) is None:
                if json.loads(td.read(p)).get("last_status") == status:
                    return
            time.sleep(0.05)
        self.fail("the background run did not end: " + td.read(os.path.join(self.sd, "daily.log")))


class OnOpenTests(OnOpenCase):
    def test_returns_before_the_run_ends_and_the_next_opening_shows_the_report(self):
        self.ctl_write("planner.sleep", "3")
        out = self.open_session()
        self.assertIn("in the background", out)
        self.assertLess(self.took, 2.5)
        self.settle()
        self.assertEqual(self.calls(), 1)
        out = self.open_session()
        self.assertIn("full report", out)
        self.assertNotIn("in the background", out)

    def test_one_planner_call_a_day_even_when_files_changed(self):
        self.open_session()
        self.settle()
        td.put(self.root, "later.txt", "x")
        self.assertNotIn("in the background", self.open_session())
        self.assertEqual(self.calls(), 1)

    def test_an_unchanged_check_does_not_use_up_the_day(self):
        self.open_session()
        self.settle()
        p = os.path.join(self.sd, "state.json")
        state = json.loads(td.read(p))
        state["last_planned_on"] = "2000-01-01"
        td.put(self.sd, "state.json", json.dumps(state))
        self.open_session()
        self.settle("no-change")
        self.assertEqual(self.calls(), 1)
        td.put(self.root, "later.txt", "x")
        self.open_session()
        self.settle()
        self.assertEqual(self.calls(), 2)

    def test_every_three_days(self):
        import datetime
        self.assertEqual(self.daily("--every", "3")[0], 0)
        for days, calls in ((0, 1), (2, 1), (3, 2)):
            state = self.state()
            state["last_planned_on"] = str(datetime.date.today() - datetime.timedelta(days=days))
            state["last_attempt_at"] = "2020-01-01T00:00:00Z"
            td.put(self.sd, "state.json", json.dumps(state))
            td.put(self.root, "new-%d.txt" % days, "x")
            self.assertIs(pd.why_not_start(self.root, pc.load_config(self.root), 3) is None,
                          calls == 2)
            code, out = self.daily("--every", "3")
            self.assertEqual((code, self.calls()), (0, calls), out)
            self.assertEqual(pd.hook_lines(self.root)[1:], [], "a run not due is not overdue")
        self.daily()                        # by hand: no limit
        td.put(self.root, "by-hand.txt", "x")
        self.daily()
        self.assertEqual(self.calls(), 3)

    def test_a_failed_run_is_tried_again_the_next_day(self):
        import datetime
        day = lambda n: str(datetime.date.today() - datetime.timedelta(days=n))   # noqa: E731
        for status, n, want in (("failed", 0, True), ("failed", 1, False), ("applied", 1, True)):
            self.assertIs(pd.planned_within({"last_planned_on": day(n), "last_status": status}, 3),
                          want, (status, n))

    def test_the_installed_interval_wins_over_an_old_hook_line(self):
        import datetime
        td.put(self.sd, "schedule.json", '{"when": "open", "every": 7}')
        td.put(self.sd, "state.json", json.dumps({"last_planned_on": str(
            datetime.date.today() - datetime.timedelta(days=2)), "last_status": "applied"}))
        self.assertNotIn("in the background", self.open_session())
        self.assertEqual(self.daily("--every", "-1")[0], 2)

    def test_a_failed_planner_is_not_called_again_the_same_day(self):
        self.ctl_write("planner.exit", "1")
        self.open_session()
        self.settle("failed")
        self.assertIn("FAILED", self.open_session())
        self.assertEqual(self.calls(), 1)

    def test_when_nothing_is_started(self):
        for stdin, env in (("{}", {pd.BACKGROUND_ENV: "1"}),
                           ("{}", {"CLAUDE_CODE_ENTRYPOINT": "sdk-cli"}),
                           ("{}", {"CLAUDE_CODE_REMOTE": "true"}),
                           ('{"source": "compact"}', {}),
                           (json.dumps({"cwd": self.home}), {})):
            self.assertEqual(self.open_session(stdin, **env), "", (stdin, env))
        self.assertEqual(self.calls(), 0)

    def test_a_subfolder_and_unreadable_input_still_start(self):
        os.makedirs(os.path.join(self.root, "sub"), exist_ok=True)
        self.assertIsNone(pd.not_an_opening(self.root, {"cwd": os.path.join(self.root, "sub")}, {}))
        self.assertIn("in the background", self.open_session("not json"))
        self.settle()

    def test_stdin_left_open_does_not_hold_the_session(self):
        r, w = os.pipe()
        try:
            t = time.time()
            p = subprocess.run([sys.executable, str(td.SCRIPTS / "pa_daily.py"), "--on-open",
                                "--root", self.root], stdin=r, stdout=subprocess.PIPE,
                               cwd=self.root,
                               env=self.env(), timeout=20)
            self.assertLess(time.time() - t, 4)
            self.assertIn(b"in the background", p.stdout)
        finally:
            os.close(r)
            os.close(w)
        self.settle()

    def test_two_openings_at_once_plan_once(self):
        self.ctl_write("planner.sleep", "1")
        cmd = [sys.executable, str(td.SCRIPTS / "pa_daily.py"), "--on-open", "--root", self.root]
        ps = [subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               cwd=self.root, env=self.env()) for _ in range(4)]
        for p in ps:
            p.communicate(timeout=20)
        self.settle()
        time.sleep(0.5)
        self.assertEqual(self.calls(), 1)

    def test_each_agent_gets_the_format_it_reads(self):
        import contextlib
        import io
        for agent, lines, want in ((None, ["a", "b"], "a\nb\n"), ("agy", [], "{}\n"),
                                   ("grok", [], ""), ("claude", [], "")):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                pd.show(lines, agent)
            self.assertEqual(out.getvalue(), want)
        for agent in ("agy", "grok", "codex"):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                pd.show(["a", "b"], agent)
            self.assertIn("a\nb", json.dumps(json.loads(out.getvalue())).replace("\\n", "\n"))

    def test_a_vanished_project_is_silent(self):
        self.root = os.path.join(self.root, "gone")
        self.assertEqual(self.open_session(cwd=self.home), "")

    def test_a_session_nobody_opened_leaves_the_report_unread(self):
        self.open_session()
        self.settle()
        self.assertEqual(self.open_session(CLAUDE_CODE_ENTRYPOINT="sdk-cli"), "")
        self.assertEqual(self.open_session(cwd=self.home), "")      # a copy, no cwd in the input
        self.assertIn("full report", self.open_session())

    def test_a_hook_left_after_uninstall_or_a_switch_starts_nothing(self):
        for text in ('{"when": "nightly"}', None):
            os.unlink(os.path.join(self.sd, "schedule.json"))
            if text:
                td.put(self.sd, "schedule.json", text)
            self.assertEqual(self.open_session(), "")
        self.assertEqual(self.calls(), 0)

    def test_input_in_two_parts_is_read_whole(self):
        p = subprocess.Popen([sys.executable, str(td.SCRIPTS / "pa_daily.py"), "--on-open",
                              "--root", self.root], stdin=subprocess.PIPE, cwd=self.root,
                             stdout=subprocess.PIPE, env=self.env())
        p.stdin.write(b'{"source": ')
        p.stdin.flush()
        time.sleep(0.3)
        out, _ = p.communicate(b'"compact"}', timeout=20)
        self.assertEqual(out, b"")

    def test_grok_running_the_claude_hook_gets_its_own_format(self):
        out = self.open_session(GROK_HOOK_EVENT="session_start")
        self.assertIn("in the background", json.loads(out)["systemMessage"])
        self.settle()

    def test_no_overdue_line(self):
        os.makedirs(self.sd, exist_ok=True)
        td.put(self.sd, "state.json",
               json.dumps({"last_attempt_at": "2020-01-01T00:00:00Z"}))
        self.assertEqual(pd.hook_lines(self.root, scheduled=False), [])
        self.assertEqual(len(pd.hook_lines(self.root)), 1)


if __name__ == "__main__":
    unittest.main()
