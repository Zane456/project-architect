#!/usr/bin/env python3
"""Unit tests for scripts/pa_schedule.py.

Run: python3 -m unittest discover -s <repo>/tests -p "test_schedule.py"

Every test writes the job file into a temporary --launch-agents-dir and
passes --no-load. launchctl and crontab are never run: inside this process
the module's launchctl() and subprocess are replaced by recorders that fail
the test when touched, and for subprocess runs PATH starts with stand-ins
that only leave a marker. HOME points at a temporary directory.
"""
import contextlib
import io
import json
import os
import plistlib
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import windows_help  # noqa: E402,F401
sys.dont_write_bytecode = True

import pa_common as pc  # noqa: E402
import pa_schedule as sched  # noqa: E402

_WORK = HERE.parent / "fixtures" / "work"
WORK_BASE = str(_WORK / "schedule-tests") if _WORK.is_dir() else None
DAILY = str(SCRIPTS / "pa_daily.py")

OTHER_HOOK = {"matcher": "Write|Edit", "hooks": [{"type": "command", "command": "echo gate"}]}
OTHER_START = {"hooks": [{"type": "command", "command": "echo hello from another tool"}]}


# Claude Code runs hooks with Git Bash on Windows: run the tests from there
SH = "/bin/sh" if os.name != "nt" else shutil.which("sh") or "sh"


def put(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(text)


def read(path):
    with open(path, "r", encoding="utf-8", newline="") as f:
        return f.read()


def snapshot(top):
    out = {}
    for dirpath, dirnames, filenames in os.walk(top):
        for name in dirnames + filenames:
            p = os.path.join(dirpath, name)
            rel = os.path.relpath(p, top)
            if os.path.islink(p):
                out[rel] = ("link", os.readlink(p))
            elif os.path.isdir(p):
                out[rel] = ("dir",)
            else:
                with open(p, "rb") as f:
                    out[rel] = ("file", f.read())
    return out


class _NoSubprocess(object):
    """Stands in for the subprocess module inside pa_schedule."""
    SubprocessError = subprocess.SubprocessError
    DEVNULL, PIPE = subprocess.DEVNULL, subprocess.PIPE

    def __init__(self, calls):
        self.calls = calls

    def run(self, *a, **k):
        self.calls.append(("subprocess.run", a))
        raise AssertionError("pa_schedule started a process in a test: %r" % (a,))

    Popen = call = check_call = check_output = run


class ScheduleCase(unittest.TestCase):
    root_name = "My 项目 (v2) & 'co'"       # spaces, CJK, shell metacharacters, a quote

    def setUp(self):
        if WORK_BASE:
            os.makedirs(WORK_BASE, exist_ok=True)
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="t-", dir=WORK_BASE))
        self.root = os.path.join(self.tmp, self.root_name)
        self.home = os.path.join(self.tmp, "home")
        self.agents = os.path.join(self.tmp, "agents")
        self.bin = os.path.join(self.tmp, "bin")
        for d in (self.root, self.home, self.agents, self.bin):
            os.makedirs(d)
        self.marker = os.path.join(self.tmp, "scheduler-was-called")
        for name in ("launchctl", "crontab"):
            p = os.path.join(self.bin, name)
            put(p, "#!/bin/sh\necho \"%s $*\" >> %s\nexit 0\n" % (name, shlex.quote(self.marker)))
            os.chmod(p, 0o755)
        self._env = {}
        for name, value in (("HOME", self.home), ("USERPROFILE", self.home), (pc.STATE_DIR_ENV, None),
                            ("CLAUDE_CONFIG_DIR", None),
                            ("PATH", self.bin + os.pathsep + os.environ.get("PATH", ""))):
            self._env[name] = os.environ.get(name)
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        self.calls = []
        self._launchctl, self._subprocess = sched.launchctl, sched.subprocess

        def no_launchctl(args):
            self.calls.append(("launchctl", list(args)))
            return 1, "launchctl must not run in tests"
        sched.launchctl = no_launchctl
        sched.subprocess = _NoSubprocess(self.calls)
        self.sd = os.path.join(self.root, *pc.DEFAULT_STATE_DIR.split("/"))
        self.settings = os.path.join(self.root, ".claude", "settings.json")
        self.label = sched.project_label(self.root)
        self.plist = os.path.join(self.agents, self.label + ".plist")

    def tearDown(self):
        sched.launchctl, sched.subprocess = self._launchctl, self._subprocess
        for name, value in self._env.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        try:
            self.assertEqual(self.calls, [], "launchctl or a subprocess was used")
            self.assertFalse(os.path.exists(self.marker), "launchctl or crontab was run")
            real_agents = os.path.join(self.home, "Library", "LaunchAgents")
            self.assertFalse(os.path.exists(real_agents), "wrote into the home LaunchAgents")
        finally:
            shutil.rmtree(self.tmp, ignore_errors=True)

    # -- helpers

    def run_cli(self, command, *extra, **kw):
        scheduler = kw.pop("scheduler", "launchd")
        argv = [command, "--root", kw.pop("root", self.root),
                "--launch-agents-dir", self.agents, "--no-load"]
        if scheduler:
            argv += ["--scheduler", scheduler]
        argv += list(extra)
        if command == "install" and "--when" not in argv:
            argv += ["--when", "nightly"]
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = sched.main(argv)
            except SystemExit as e:
                code = e.code
        self.stderr = err.getvalue()
        return code, out.getvalue()

    def install(self, *extra, **kw):
        code, out = self.run_cli("install", *extra, **kw)
        self.assertEqual(code, 0, out + self.stderr)
        return out

    def uninstall(self, *extra, **kw):
        code, out = self.run_cli("uninstall", *extra, **kw)
        self.assertEqual(code, 0, out + self.stderr)
        return out

    def job(self):
        with open(self.plist, "rb") as f:
            return plistlib.load(f)

    def settings_data(self):
        return json.loads(read(self.settings))

    def our_hooks(self):
        found = []
        for group in self.settings_data().get("hooks", {}).get("SessionStart", []):
            for h in group.get("hooks", []):
                if "pa_daily.py" in h.get("command", ""):
                    found.append(h)
        return found


# ------------------------------------------------------------------ label

class LabelTests(ScheduleCase):
    def test_prefix_slug_and_hash(self):
        label = sched.project_label("/work/My Project (v2)")
        self.assertRegex(label, r"^com\.project-architect\.my-project-v2-[0-9a-f]{8}$")
        self.assertEqual(label, sched.project_label("/work/My Project (v2)"))

    def test_same_name_in_two_places_gives_two_labels(self):
        a, b = sched.project_label("/a/notes"), sched.project_label("/b/notes")
        self.assertNotEqual(a, b)
        self.assertEqual(a.rsplit("-", 1)[0], b.rsplit("-", 1)[0])

    def test_names_without_ascii_letters_still_get_a_label(self):
        self.assertRegex(sched.project_label("/work/项目"),
                         r"^com\.project-architect\.project-[0-9a-f]{8}$")
        self.assertRegex(sched.project_label("/work/" + "x" * 200),
                         r"^com\.project-architect\.x{40}-[0-9a-f]{8}$")

    def test_label_is_safe_as_a_file_name_and_a_crontab_comment(self):
        self.assertRegex(self.label, r"^[A-Za-z0-9.-]+$")

    def test_symlinked_root_gets_the_label_of_the_real_folder(self):
        link = os.path.join(self.tmp, "link")
        os.symlink(self.root, link)
        self.install(root=link)
        self.assertTrue(os.path.isfile(self.plist))
        self.assertEqual(self.job()["ProgramArguments"][-1], self.root)


# ---------------------------------------------------------------- launchd

class InstallTests(ScheduleCase):
    def test_job_file(self):
        out = self.install("--hour", "4", "--minute", "30")
        job = self.job()
        self.assertEqual(job["Label"], self.label)
        self.assertEqual(job["ProgramArguments"], [sys.executable, DAILY, "--root", self.root])
        self.assertEqual(job["StartCalendarInterval"], {"Hour": 4, "Minute": 30})
        self.assertIs(job["RunAtLoad"], False)
        log = os.path.join(self.sd, "daily.log")
        self.assertEqual(job["StandardOutPath"], log)
        self.assertEqual(job["StandardErrorPath"], log)
        self.assertTrue(os.path.isdir(self.sd), "the log's directory must exist for launchd")
        self.assertIn("PATH", job["EnvironmentVariables"])
        self.assertNotIn(pc.STATE_DIR_ENV, job["EnvironmentVariables"])
        self.assertNotIn("--dry-run", job["ProgramArguments"])
        # both things are printed
        self.assertIn(self.plist, out)
        self.assertIn("--hook-summary", out)
        self.assertIn("04:30", out)
        self.assertIn("Not loaded (--no-load)", out)
        self.assertIn("uninstall --root", out)

    def test_defaults_to_three_o_clock(self):
        self.install()
        self.assertEqual(self.job()["StartCalendarInterval"], {"Hour": 3, "Minute": 0})

    def test_hook_is_added_to_a_new_settings_file(self):
        self.install()
        data = self.settings_data()
        self.assertEqual(list(data), ["hooks"])
        self.assertEqual(list(data["hooks"]), ["SessionStart"])
        hooks = self.our_hooks()
        self.assertEqual(len(hooks), 1)
        self.assertEqual(hooks[0]["type"], "command")
        self.assertEqual(hooks[0]["command"], "%s %s --hook-summary --root %s 2>/dev/null || true"
                         % (shlex.quote(sys.executable), shlex.quote(DAILY),
                            shlex.quote(self.root)))
        self.assertIsInstance(hooks[0]["timeout"], int)

    def test_installing_twice_adds_one_entry(self):
        self.install()
        first = (read(self.settings), read(self.plist))
        out = self.install()
        self.assertEqual((read(self.settings), read(self.plist)), first)
        self.assertEqual(len(self.our_hooks()), 1)
        self.assertIn("already present", out)
        self.install("--hour", "5")
        self.assertEqual(len(self.our_hooks()), 1)
        self.assertEqual(self.job()["StartCalendarInterval"]["Hour"], 5)
        self.assertEqual(os.listdir(self.agents), [self.label + ".plist"])

    def test_existing_keys_and_hooks_are_kept(self):
        original = {"permissions": {"allow": ["Bash(ls:*)"], "deny": []},
                    "env": {"NOTE": "保留"},
                    "hooks": {"PreToolUse": [OTHER_HOOK], "SessionStart": [OTHER_START]},
                    "model": "some-model"}
        put(self.settings, json.dumps(original, ensure_ascii=False, indent=2) + "\n")
        self.install()
        data = self.settings_data()
        self.assertEqual(list(data), list(original), "key order changed")
        self.assertEqual(data["permissions"], original["permissions"])
        self.assertEqual(data["env"], original["env"])
        self.assertEqual(data["model"], "some-model")
        self.assertEqual(data["hooks"]["PreToolUse"], [OTHER_HOOK])
        self.assertEqual(data["hooks"]["SessionStart"][0], OTHER_START)
        self.assertEqual(len(data["hooks"]["SessionStart"]), 2)
        self.assertEqual(len(self.our_hooks()), 1)
        self.assertIn("保留", read(self.settings))           # not turned into \u escapes

    def test_file_style_is_kept(self):
        for indent, newline in (("\t", "\n"), ("    ", ""), ("  ", "\n")):
            text = json.dumps({"a": {"b": 1}}, indent=indent) + newline
            put(self.settings, text)
            self.install()
            got = read(self.settings)
            self.assertIn('\n%s"a"' % indent, got)
            self.assertEqual(got.endswith("\n"), bool(newline))
            self.uninstall()
            self.assertEqual(read(self.settings), text)

    def test_empty_settings_file_is_treated_as_an_empty_object(self):
        put(self.settings, "")
        self.install()
        self.assertEqual(len(self.our_hooks()), 1)

    def test_old_entry_of_ours_is_updated_not_doubled(self):
        stale = "python3 '/old/place/pa_daily.py' --hook-summary --root '/old/root' || true"
        put(self.settings, json.dumps({"hooks": {"SessionStart": [
            OTHER_START, {"hooks": [{"type": "command", "command": stale},
                                    {"type": "command", "command": "echo same group"}]},
            {"hooks": [{"type": "command", "command": stale}]}]}}, indent=2))
        self.install()
        hooks = self.our_hooks()
        self.assertEqual(len(hooks), 1)
        self.assertIn(shlex.quote(self.root), hooks[0]["command"])
        groups = self.settings_data()["hooks"]["SessionStart"]
        self.assertEqual(groups[0], OTHER_START)
        self.assertEqual(groups[1]["hooks"][1]["command"], "echo same group")
        self.assertEqual(len(groups), 2)

    def test_unusable_settings_file_stops_the_install_before_anything_is_written(self):
        for bad in ("{broken", "[1, 2]", '{"hooks": []}', '{"hooks": {"SessionStart": {}}}'):
            put(self.settings, bad)
            code, out = self.run_cli("install")
            self.assertEqual(code, 4, bad)
            self.assertIn("left untouched", self.stderr)
            self.assertEqual(read(self.settings), bad)
            self.assertEqual(os.listdir(self.agents), [])
            self.assertFalse(os.path.exists(self.sd))

    def test_settings_link_leading_outside_is_refused(self):
        outside = os.path.join(self.tmp, "outside-settings.json")
        put(outside, "{}")
        os.makedirs(os.path.dirname(self.settings))
        os.symlink(outside, self.settings)
        code, _ = self.run_cli("install")
        self.assertEqual(code, 4)
        self.assertEqual(read(outside), "{}")
        self.assertEqual(os.listdir(self.agents), [])

    def test_settings_link_inside_the_project_is_written_through(self):
        shared = os.path.join(self.root, "config", "shared-settings.json")
        original = json.dumps({"model": "m"}, indent=2) + "\n"
        put(shared, original)
        os.chmod(shared, 0o600)
        os.makedirs(os.path.dirname(self.settings))
        os.symlink(os.path.join("..", "config", "shared-settings.json"), self.settings)
        self.install()
        self.assertTrue(os.path.islink(self.settings), "the link was replaced by a file")
        self.assertEqual(len(self.our_hooks()), 1)
        self.assertEqual(json.loads(read(shared))["model"], "m")
        self.assertEqual(os.stat(shared).st_mode & 0o777, 0o600)
        self.uninstall()
        self.assertTrue(os.path.islink(self.settings))
        self.assertEqual(read(shared), original)

    def test_home_directory_is_never_a_project(self):
        put(os.path.join(self.home, ".claude", "settings.json"), '{"keep": true}')
        for extra in ((), ("--no-hook",)):
            code, _ = self.run_cli("install", *extra, root=self.home)
            self.assertEqual(code, 4)
        self.assertEqual(read(os.path.join(self.home, ".claude", "settings.json")),
                         '{"keep": true}')
        self.assertEqual(os.listdir(self.agents), [])

    def test_state_directory_leading_outside_is_refused(self):
        outside = os.path.join(self.tmp, "outside-state")
        os.makedirs(outside)
        os.makedirs(os.path.join(self.root, ".claude"))
        os.symlink(outside, self.sd)
        code, _ = self.run_cli("install")
        self.assertEqual(code, 4)
        self.assertEqual(os.listdir(outside), [])
        self.assertEqual(os.listdir(self.agents), [])

    def test_only_three_places_are_written(self):
        put(os.path.join(self.root, "notes.md"), "notes\n")
        put(os.path.join(self.root, ".gitignore"), "build/\n")
        before = snapshot(self.tmp)
        self.install()
        after = snapshot(self.tmp)
        new = sorted(k for k in after if after[k] != before.get(k))
        rel_root = os.path.relpath(self.root, self.tmp)
        self.assertEqual(new, sorted([
            os.path.join("agents", self.label + ".plist"),
            os.path.join(rel_root, ".claude"),
            os.path.join(rel_root, ".claude", "project-architect"),
            os.path.join(rel_root, ".claude", "project-architect", "schedule.json"),
            os.path.join(rel_root, ".claude", "settings.json")]))
        self.assertEqual(read(os.path.join(self.root, ".gitignore")), "build/\n")

    def test_print_changes_nothing(self):
        put(self.settings, json.dumps({"hooks": {"SessionStart": [OTHER_START]}}))
        before = snapshot(self.tmp)
        code, out = self.run_cli("install", "--print", "--hour", "6")
        self.assertEqual(code, 0)
        self.assertEqual(snapshot(self.tmp), before)
        self.assertIn("Nothing is written", out)
        self.assertIn("<key>Label</key>", out)
        self.assertIn(self.label, out)
        self.assertIn("--hook-summary", out)
        self.assertIn("<integer>6</integer>", out)

    def test_bad_arguments(self):
        for extra in (("--hour", "24"), ("--hour", "-1"), ("--minute", "60"), ("--hour", "x")):
            code, _ = self.run_cli("install", *extra)
            self.assertEqual(code, 2, extra)
        code, _ = self.run_cli("install", root=os.path.join(self.tmp, "nope"))
        self.assertEqual(code, 2)
        code, _ = self.run_cli("reinstall")
        self.assertEqual(code, 2)
        self.assertEqual(os.listdir(self.agents), [])

    def test_malformed_config_is_reported(self):
        put(os.path.join(self.sd, "config.json"), "{broken")
        code, _ = self.run_cli("install")
        self.assertEqual(code, 4)
        self.assertEqual(os.listdir(self.agents), [])

    def test_no_hook_leaves_settings_alone(self):
        out = self.install("--no-hook")
        self.assertFalse(os.path.exists(self.settings))
        self.assertTrue(os.path.isfile(self.plist))
        self.assertIn("--no-hook", out)
        put(self.settings, '{"x": 1}')
        self.install("--no-hook")
        self.assertEqual(read(self.settings), '{"x": 1}')
        code, out = self.run_cli("status")
        self.assertEqual(code, 0, out)
        self.assertIn("without the hook", out)
        self.uninstall()
        self.assertEqual(read(self.settings), '{"x": 1}')
        self.assertFalse(os.path.exists(self.plist))


class StateDirTests(ScheduleCase):
    """The job and the hook carry PA_STATE_DIR when it was set at install."""

    def setUp(self):
        ScheduleCase.setUp(self)
        os.environ[pc.STATE_DIR_ENV] = "meta/tool state"
        self.sd = os.path.join(self.root, "meta", "tool state")

    def test_job_hook_and_record_follow_the_variable(self):
        self.install()
        job = self.job()
        self.assertEqual(job["EnvironmentVariables"][pc.STATE_DIR_ENV], "meta/tool state")
        self.assertEqual(job["StandardOutPath"], os.path.join(self.sd, "daily.log"))
        self.assertTrue(os.path.isfile(os.path.join(self.sd, "schedule.json")))
        self.assertFalse(os.path.exists(os.path.join(self.root, pc.DEFAULT_STATE_DIR)))
        cmd = self.our_hooks()[0]["command"]
        self.assertTrue(cmd.startswith("%s='meta/tool state' " % pc.STATE_DIR_ENV), cmd)

    def test_cron_line_carries_it_too(self):
        out = self.install(scheduler="cron")
        line = [ln for ln in out.splitlines() if ln.endswith("# " + self.label)][0]
        self.assertIn(" %s='meta/tool state' %s " % (pc.STATE_DIR_ENV,
                                                    shlex.quote(sys.executable)), line)

    def test_settings_created_by_install_go_away_with_their_directory(self):
        self.install()
        self.assertTrue(os.path.isfile(self.settings))
        self.uninstall()
        self.assertFalse(os.path.exists(os.path.join(self.root, ".claude")),
                         "install created .claude/, uninstall must take it away again")
        self.assertTrue(os.path.isdir(self.sd), "the state directory is kept")


# ------------------------------------------------------------ the hook runs

class HookCommandTests(ScheduleCase):
    """The command written into settings.json, run the way the agent runs it."""

    def run_hook(self, cwd=None):
        cmd = self.our_hooks()[0]["command"]
        env = dict(os.environ)
        return subprocess.run([SH, "-c", cmd], cwd=cwd or self.tmp, env=env,
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=60)

    def test_silent_when_there_is_nothing_to_say(self):
        self.install()
        proc = self.run_hook()
        self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (0, b"", b""))

    def test_unread_report_and_pending_questions_in_at_most_three_lines(self):
        self.install()
        put(os.path.join(self.sd, "state.json"), json.dumps(
            {"last_report_run": "20260102-030000", "last_attempt_at": "2020-01-01T00:00:00Z"}))
        put(os.path.join(self.sd, "reports", "20260102-030000.md"),
            "Applied 2 changes, 1 open item\nDone (2):\n  more lines\n")
        put(os.path.join(self.sd, "pending.json"), json.dumps(
            {"questions": [{"id": "q%d" % i, "ask": "?"} for i in range(5)]}))
        proc = self.run_hook()
        self.assertEqual(proc.returncode, 0)
        lines = proc.stdout.decode("utf-8").splitlines()
        self.assertEqual(len(lines), 3)
        self.assertIn("Applied 2 changes, 1 open item", lines[0])
        self.assertIn("5 questions", lines[1])
        self.assertIn("no daily run since", lines[2])
        again = self.run_hook().stdout.decode("utf-8").splitlines()
        self.assertEqual(len(again), 2, "the report is announced once")

    def test_survives_a_vanished_project_and_a_vanished_skill(self):
        self.install()
        cmd = self.our_hooks()[0]["command"]
        gone = cmd.replace(DAILY, os.path.join(self.tmp, "moved", "pa_daily.py"))
        self.assertNotEqual(gone, cmd)
        for command in (gone, cmd.replace(shlex.quote(self.root), shlex.quote(self.root + "-x"))):
            proc = subprocess.run([SH, "-c", command], cwd=self.tmp,
                                  stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, timeout=60)
            self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (0, b"", b""))


# -------------------------------------------------------------- uninstall

class UninstallTests(ScheduleCase):
    def test_round_trip_restores_an_existing_settings_file(self):
        original = json.dumps({"permissions": {"allow": ["Read"]},
                               "hooks": {"PreToolUse": [OTHER_HOOK],
                                         "SessionStart": [OTHER_START]}}, indent=2) + "\n"
        put(self.settings, original)
        put(os.path.join(self.root, "notes.md"), "notes\n")
        self.install()
        out = self.uninstall()
        self.assertEqual(read(self.settings), original)
        self.assertFalse(os.path.exists(self.plist))
        self.assertEqual(os.listdir(self.agents), [])
        self.assertIn("Scheduled job removed", out)
        self.assertIn("SessionStart hook removed", out)
        self.assertIn("state directory is kept", out)
        self.assertTrue(os.path.isdir(self.sd))
        self.assertFalse(os.path.exists(os.path.join(self.sd, "schedule.json")))

    def test_containers_install_created_are_removed_others_stay(self):
        cases = (
            ({"model": "m"}, {"model": "m"}),
            ({"hooks": {}}, {"hooks": {}}),
            ({"hooks": {"SessionStart": []}}, {"hooks": {"SessionStart": []}}),
            ({"hooks": {"PreToolUse": [OTHER_HOOK]}}, {"hooks": {"PreToolUse": [OTHER_HOOK]}}),
        )
        for original, expected in cases:
            put(self.settings, json.dumps(original, indent=2) + "\n")
            self.install()
            self.assertEqual(len(self.our_hooks()), 1)
            self.uninstall()
            self.assertEqual(self.settings_data(), expected, original)

    def test_settings_file_created_by_install_is_removed(self):
        self.install()
        self.uninstall()
        self.assertFalse(os.path.exists(self.settings))
        # .claude/ stays here: it holds the state directory
        self.assertTrue(os.path.isdir(self.sd))

    def test_keys_added_after_install_survive(self):
        self.install()
        data = self.settings_data()
        data["permissions"] = {"allow": ["Read"]}
        data["hooks"]["SessionStart"].insert(0, OTHER_START)
        put(self.settings, json.dumps(data, indent=2) + "\n")
        self.uninstall()
        self.assertEqual(self.settings_data(), {"permissions": {"allow": ["Read"]},
                                                "hooks": {"SessionStart": [OTHER_START]}})

    def test_only_our_hook_leaves_a_shared_group(self):
        self.install()
        data = self.settings_data()
        data["hooks"]["SessionStart"][0]["hooks"].append(
            {"type": "command", "command": "echo neighbour"})
        put(self.settings, json.dumps(data, indent=2) + "\n")
        self.uninstall()
        self.assertEqual(self.settings_data()["hooks"]["SessionStart"],
                         [{"hooks": [{"type": "command", "command": "echo neighbour"}]}])

    def test_state_directory_and_its_content_are_kept(self):
        self.install()
        put(os.path.join(self.sd, "state.json"), '{"fingerprint": "abc"}')
        put(os.path.join(self.sd, "reports", "20260102-030000.md"), "Applied 1 change\n")
        put(os.path.join(self.sd, "daily.log"), "log\n")
        self.uninstall()
        self.assertEqual(read(os.path.join(self.sd, "state.json")), '{"fingerprint": "abc"}')
        self.assertTrue(os.path.isfile(os.path.join(self.sd, "reports", "20260102-030000.md")))
        self.assertTrue(os.path.isfile(os.path.join(self.sd, "daily.log")))

    def test_another_projects_job_is_not_touched(self):
        other = os.path.join(self.tmp, "other project")
        os.makedirs(other)
        self.install()
        self.install(root=other)
        self.assertEqual(len(os.listdir(self.agents)), 2)
        self.uninstall()
        left = os.listdir(self.agents)
        self.assertEqual(left, [sched.project_label(other) + ".plist"])
        self.assertTrue(os.path.isfile(os.path.join(other, ".claude", "settings.json")))

    def test_a_file_that_is_not_ours_at_the_job_path_is_left_alone(self):
        with open(self.plist, "wb") as f:
            plistlib.dump({"Label": "com.someone.else", "ProgramArguments": ["/bin/true"]}, f)
        code, out = self.run_cli("uninstall")
        self.assertEqual(code, 1)
        self.assertIn("another label", out)
        self.assertTrue(os.path.isfile(self.plist))
        put(self.plist, "not a property list")
        code, out = self.run_cli("uninstall")
        self.assertEqual(code, 1)
        self.assertEqual(read(self.plist), "not a property list")

    def test_uninstall_without_install_and_twice(self):
        before = snapshot(self.tmp)
        out = self.uninstall()
        self.assertEqual(snapshot(self.tmp), before)
        self.assertIn("No scheduled job file", out)
        self.assertIn("No SessionStart hook", out)
        self.install()
        self.uninstall()
        after_first = snapshot(self.tmp)
        self.uninstall()
        self.assertEqual(snapshot(self.tmp), after_first)

    def test_works_without_the_install_record(self):
        put(self.settings, json.dumps({"hooks": {"PreToolUse": [OTHER_HOOK]}}, indent=2) + "\n")
        self.install()
        os.unlink(os.path.join(self.sd, "schedule.json"))
        self.uninstall()
        self.assertFalse(os.path.exists(self.plist))
        self.assertEqual(self.settings_data(), {"hooks": {"PreToolUse": [OTHER_HOOK]}})

    def test_print_changes_nothing(self):
        self.install()
        before = snapshot(self.tmp)
        code, out = self.run_cli("uninstall", "--print")
        self.assertEqual(code, 0)
        self.assertEqual(snapshot(self.tmp), before)
        self.assertIn("Would remove", out)

    def test_print_uses_conditional_wording_not_past_tense(self):
        self.install()
        code, out = self.run_cli("uninstall", "--print")
        self.assertEqual(code, 0)
        self.assertIn("Nothing is removed (--print).", out)
        self.assertIn("Would remove scheduled job:", out)
        self.assertIn("Would remove SessionStart hook from", out)
        self.assertIn("would be removed", out)
        self.assertNotIn("Scheduled job removed", out)
        self.assertNotIn("SessionStart hook removed", out)
        self.assertNotIn("and is removed", out)

    def test_broken_settings_are_left_alone_and_reported(self):
        self.install()
        put(self.settings, "{broken")
        code, out = self.run_cli("uninstall")
        self.assertEqual(code, 4)
        self.assertEqual(read(self.settings), "{broken")
        self.assertIn("Hook not removed", out)
        self.assertFalse(os.path.exists(self.plist), "the job is still removed")

    def test_uninstall_after_no_hook_skips_invalid_settings_and_removes_record(self):
        broken = "{\n  // user comment\n  \"other\": 1,\n}\n"
        put(self.settings, broken)
        self.install("--no-hook")
        code, out = self.run_cli("uninstall")
        self.assertEqual(code, 0, out + self.stderr)
        self.assertEqual(read(self.settings), broken)
        self.assertFalse(os.path.exists(self.plist))
        self.assertFalse(os.path.exists(os.path.join(self.sd, "schedule.json")))
        self.assertIn("left alone", out)


# ----------------------------------------------------------------- status

class StatusTests(ScheduleCase):
    def test_not_installed_partly_and_fully(self):
        before = snapshot(self.tmp)
        code, out = self.run_cli("status")
        self.assertEqual(code, 1)
        self.assertIn("Installed: no", out)
        self.assertIn(self.label, out)
        self.assertEqual(snapshot(self.tmp), before, "status must not write")

        self.install("--hour", "4", "--minute", "5")
        code, out = self.run_cli("status")
        self.assertEqual(code, 0, out)
        self.assertIn("Installed: yes", out)
        self.assertIn("at 04:05", out)
        self.assertIn("Hook:    installed", out)
        self.assertIn("Last run: none yet", out)

        os.unlink(self.plist)
        code, out = self.run_cli("status")
        self.assertEqual(code, 1)
        self.assertIn("Installed: partly", out)

    def test_last_run_is_shown(self):
        self.install()
        put(os.path.join(self.sd, "state.json"), json.dumps(
            {"last_attempt_at": "2026-01-02T03:00:00Z", "last_status": "applied",
             "last_report_run": "20260102-030000"}))
        code, out = self.run_cli("status")
        self.assertEqual(code, 0)
        self.assertIn("2026-01-02T03:00:00Z (applied), report run 20260102-030000", out)
        self.assertIn(os.path.join(self.sd, "last-report.md"), out)

    def test_damaged_files_do_not_break_status(self):
        self.install()
        put(os.path.join(self.sd, "state.json"), "{broken")
        put(self.settings, "{broken")
        code, out = self.run_cli("status")
        self.assertEqual(code, 1)
        self.assertIn("Hook:    unknown", out)


# ------------------------------------------------------------------- cron

class CronTests(ScheduleCase):
    def test_line_is_printed_and_nothing_is_scheduled(self):
        out = self.install("--hour", "2", "--minute", "15", scheduler="cron")
        self.assertEqual(os.listdir(self.agents), [])
        lines = [ln for ln in out.splitlines() if ln.endswith("# " + self.label)]
        self.assertEqual(len(lines), 1)
        line = lines[0]
        self.assertTrue(line.startswith("15 2 * * * "), line)
        self.assertIn("crontab -e", out)
        self.assertIn("not edited for you", out)
        # the command part is what a shell would run
        command = line[len("15 2 * * * "):line.rindex(" # ")]
        words = shlex.split(command.replace("\\%", "%"))
        self.assertEqual(words[:4], [sys.executable, DAILY, "--root", self.root])
        self.assertEqual(words[4:], [">>", os.path.join(self.sd, "daily.log"), "2>&1"])
        self.assertEqual(len(self.our_hooks()), 1)

    def test_percent_signs_are_escaped_for_cron(self):
        line = sched.cron_line("/data/50% done", "label", 1, 2, "/data/50% done/log")
        self.assertNotRegex(line, r"(?<!\\)%")
        self.assertIn("50\\% done", line)

    def test_status_and_uninstall_point_at_the_crontab(self):
        self.install(scheduler="cron")
        code, out = self.run_cli("status", scheduler="cron")
        self.assertEqual(code, 0, out)
        self.assertIn("# " + self.label, out)
        out = self.uninstall(scheduler="cron")
        self.assertIn("# " + self.label, out)
        self.assertIn("not edited for you", out)
        self.assertFalse(os.path.exists(self.settings))

    def test_scheduler_follows_the_platform(self):
        real = sys.platform
        try:
            for platform, want in (("darwin", True), ("linux", False), ("freebsd13", False)):
                sys.platform = platform
                args = sched.build_parser().parse_args(
                    ["install", "--root", self.root, "--launch-agents-dir", self.agents,
                     "--no-load"])
                self.assertEqual(sched.Context(args).launchd, want, platform)
        finally:
            sys.platform = real


class OpenTests(ScheduleCase):
    ALL = ("--when", "open", "--agents", "claude,codex,grok,pi,agy")

    def file(self, rel):
        return os.path.join(self.root, *rel.split("/"))

    def test_the_choice_is_required(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = sched.main(["install", "--root", self.root, "--launch-agents-dir", self.agents])
        self.assertEqual(code, 2)
        self.assertIn("Ask the user", err.getvalue())
        self.assertEqual(os.listdir(self.root), [])

    def test_options_that_do_not_belong(self):
        for extra in (("--when", "open", "--hour", "3"), ("--when", "open", "--no-hook"),
                      ("--when", "nightly", "--agents", "pi"),
                      ("--when", "open", "--agents", "emacs"), ("--when", "open", "--agents", ",")):
            self.assertEqual(self.run_cli("install", *extra)[0], 2, extra)
        self.assertEqual(os.listdir(self.root), [])

    def test_interval_reaches_the_job_and_the_hooks(self):
        self.install("--when", "nightly", "--every", "3")
        self.assertEqual(self.job()["ProgramArguments"][-2:], ["--every", "3"])
        self.assertIn("every 3 days", self.run_cli("status")[1])
        self.install("--when", "nightly", "--hour", "4")
        self.assertEqual(self.job()["ProgramArguments"][-2:], ["--every", "3"])
        self.install(*self.ALL)
        for rel in [".claude/settings.json"] + list(sched.pa_hooks.FILES.values()):
            self.assertRegex(read(self.file(rel)), r'--every"?,? "?3', rel)
        self.assertIn("every 3 days", self.run_cli("status")[1])
        self.assertEqual(self.run_cli("install", "--when", "open", "--every", "0")[0], 2)

    def test_every_agent_gets_the_same_command_and_no_job(self):
        self.install(*self.ALL)
        self.assertEqual(os.listdir(self.agents), [])
        for rel in [".claude/settings.json"] + list(sched.pa_hooks.FILES.values()):
            text = read(self.file(rel))
            self.assertIn("--on-open", text, rel)
            self.assertIn("My 项目", text, rel)
        for rel in (".codex/hooks.json", ".grok/hooks/project-architect.json"):
            h = json.loads(read(self.file(rel)))["hooks"]["SessionStart"][0]["hooks"][0]
            words = shlex.split(h["command"])
            self.assertEqual(words[1:5], [DAILY, "--root", self.root, "--on-open"])
        h = json.loads(read(self.file(".agents/hooks.json")))["project-architect"]
        self.assertTrue(h["SessionStart"][0]["command"].endswith("|| echo '{}'"))
        self.assertEqual(self.run_cli("status")[0], 0)

    def test_round_trip_leaves_the_folder_as_it_was(self):
        put(self.settings, json.dumps({"hooks": {"SessionStart": [OTHER_START]}}, indent=2) + "\n")
        put(self.file(".codex/hooks.json"),
            json.dumps({"hooks": {"SessionStart": [OTHER_START]}}, indent=2) + "\n")
        put(self.file(".agents/hooks.json"), json.dumps({"mine": {"Stop": []}}, indent=2) + "\n")
        before = snapshot(self.root)
        self.install(*self.ALL)
        self.install(*self.ALL)
        self.assertEqual(len(self.our_hooks()), 1)
        self.uninstall()
        after = {k: v for k, v in snapshot(self.root).items()
                 if not k.replace(os.sep, "/").startswith(".claude/project-architect")}
        self.assertEqual(after, before)

    def test_files_and_folders_install_made_are_gone(self):
        self.install(*self.ALL)
        self.uninstall()
        self.assertEqual(os.listdir(self.root), [".claude"])
        self.assertFalse(os.path.exists(self.settings))

    def test_each_choice_replaces_the_other(self):
        self.install()
        self.assertTrue(os.path.exists(self.plist))
        self.install(*self.ALL)
        self.assertFalse(os.path.exists(self.plist))
        self.assertEqual(len(self.our_hooks()), 1)
        self.assertIn("--on-open", self.our_hooks()[0]["command"])
        self.install()
        self.assertTrue(os.path.exists(self.plist))
        self.assertIn("--hook-summary", self.our_hooks()[0]["command"])
        for rel in sched.pa_hooks.FILES.values():
            self.assertFalse(os.path.exists(self.file(rel)), rel)
        self.install(*self.ALL)
        self.install("--no-hook")
        self.assertFalse(os.path.exists(self.settings))

    def test_a_smaller_choice_removes_the_rest(self):
        self.install(*self.ALL)
        self.install("--when", "open", "--agents", "pi")
        self.assertFalse(os.path.exists(self.settings))
        self.assertFalse(os.path.exists(self.file(".codex")))
        self.assertTrue(os.path.exists(self.file(".pi/extensions/project-architect.ts")))

    def test_an_unusable_or_foreign_file_stops_before_anything_is_written(self):
        for rel, text in ((".codex/hooks.json", "{broken"),
                          (".pi/extensions/project-architect.ts", "// someone else's"),
                          (".agents/hooks.json", '{"project-architect": {"Stop": []}}')):
            put(self.file(rel), text)
            before = snapshot(self.root)
            self.assertEqual(self.run_cli("install", *self.ALL)[0], 4, rel)
            self.assertEqual(snapshot(self.root), before)
            os.unlink(self.file(rel))

    def test_a_broken_file_of_a_deselected_agent_stops_the_switch(self):
        self.install(*self.ALL)
        for path in (self.settings, self.file(".codex/hooks.json")):
            good = read(path)
            put(path, good[:-3])
            before = snapshot(self.root)
            self.assertEqual(self.run_cli("install", "--when", "open", "--agents", "pi")[0], 4)
            self.assertEqual(snapshot(self.root), before)
            put(path, good)

    def test_uninstall_finds_a_hook_the_record_does_not_know(self):
        self.install("--when", "open", "--agents", "claude")
        p = os.path.join(self.sd, "schedule.json")
        put(p, json.dumps(dict(json.loads(read(p)), hook=False)))
        self.uninstall()
        self.assertFalse(os.path.exists(self.settings) and self.our_hooks())

    def test_a_file_the_user_made_after_a_switch_stays(self):
        self.install()
        self.install("--when", "open", "--agents", "codex")
        self.assertFalse(os.path.exists(self.settings))
        put(self.settings, "{}\n")
        self.install("--when", "open", "--agents", "claude")
        self.uninstall()
        self.assertEqual(json.loads(read(self.settings)), {})

    def test_empty_containers_one_line_and_crlf_survive(self):
        for text in ('{"hooks": {"SessionStart": []}, "a": [1, 2]}', '{"hooks": {}}\n',
                     '{\r\n  "a": 1,\r\n  "hooks": {}\r\n}\r\n', '{\r\n  "a": 1\r\n}'):
            put(self.settings, text)
            put(self.file(".codex/hooks.json"), text)
            self.install("--when", "open", "--agents", "claude,codex")
            self.uninstall()
            self.assertEqual(read(self.settings), text)
            self.assertEqual(read(self.file(".codex/hooks.json")), text)

    def test_print_names_what_a_switch_removes(self):
        self.install(*self.ALL)
        for extra in (("--when", "nightly"), ("--when", "open", "--agents", "pi")):
            out = self.install(*(extra + ("--print",)))
            self.assertIn("Would remove codex hook", out)
        self.assertIn("Would remove SessionStart hook", out)

    def test_status_without_the_record(self):
        self.install("--when", "open", "--agents", "claude,codex")
        os.unlink(os.path.join(self.sd, "schedule.json"))
        code, out = self.run_cli("status")
        self.assertIn("claude, codex", out)
        self.assertIn("run install again", out)
        self.assertEqual(code, 1)

    def test_the_crontab_line_is_named_again_at_uninstall(self):
        self.install(scheduler="cron")
        self.install(*self.ALL, scheduler="cron")
        self.assertIn("crontab -e", self.uninstall(scheduler="cron"))

    def test_a_link_out_of_the_project_is_refused(self):
        os.symlink(self.home, self.file(".codex"))
        self.assertEqual(self.run_cli("install", *self.ALL)[0], 4)
        self.assertEqual(os.listdir(self.home), [])

    def test_print_changes_nothing(self):
        self.install(*(self.ALL + ("--print",)))
        self.assertEqual(os.listdir(self.root), [])
        self.install(*self.ALL)
        before = snapshot(self.root)
        self.uninstall("--print")
        self.assertEqual(snapshot(self.root), before)


# ------------------------------------------------------ never load in tests

class LoadDecisionTests(ScheduleCase):
    """When launchctl would be used. Only the decision is read; nothing runs."""

    def ctx(self, *extra):
        args = sched.build_parser().parse_args(
            ["install", "--root", self.root, "--scheduler", "launchd"] + list(extra))
        return sched.Context(args)

    def test_no_load_and_custom_directory_both_switch_loading_off(self):
        self.assertTrue(self.ctx().may_load)
        self.assertFalse(self.ctx("--no-load").may_load)
        self.assertFalse(self.ctx("--launch-agents-dir", self.agents).may_load)
        self.assertFalse(self.ctx("--launch-agents-dir", self.agents, "--no-load").may_load)
        args = sched.build_parser().parse_args(
            ["install", "--root", self.root, "--scheduler", "cron"])
        self.assertFalse(sched.Context(args).may_load)

    def test_default_directory_is_under_the_home(self):
        self.assertEqual(self.ctx().agents_dir,
                         os.path.join(self.home, "Library", "LaunchAgents"))

    def test_custom_directory_without_no_load_still_loads_nothing(self):
        argv = ["install", "--when", "nightly", "--root", self.root, "--launch-agents-dir", self.agents,
                "--scheduler", "launchd"]
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(sched.main(argv), 0)
        self.assertIn("Not loaded (custom directory)", out.getvalue())
        argv[0] = "uninstall"
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(sched.main(argv), 0)
        self.assertEqual(self.calls, [])


# ------------------------------------------------------- as a subprocess

class CliTests(ScheduleCase):
    def cli(self, *argv):
        return subprocess.run([sys.executable, "-B", str(SCRIPTS / "pa_schedule.py")] + list(argv),
                              cwd=self.tmp, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=120)

    @unittest.skipIf(os.name == "nt", "no nightly job on Windows")
    def test_install_status_uninstall(self):
        base = ["--root", self.root, "--launch-agents-dir", self.agents, "--no-load"]
        proc = self.cli("install", "--when", "nightly", "--hour", "1", "--minute", "2", *base)
        self.assertEqual(proc.returncode, 0, proc.stderr.decode())
        if sys.platform == "darwin":
            self.assertTrue(os.path.isfile(self.plist))
            self.assertEqual(self.job()["StartCalendarInterval"], {"Hour": 1, "Minute": 2})
        else:
            self.assertIn("2 1 * * * ", proc.stdout.decode())
            self.assertEqual(os.listdir(self.agents), [])
        self.assertEqual(len(self.our_hooks()), 1)
        self.assertEqual(self.cli("status", *base).returncode, 0)
        proc = self.cli("uninstall", *base)
        self.assertEqual(proc.returncode, 0, proc.stderr.decode())
        self.assertEqual(os.listdir(self.agents), [])
        self.assertFalse(os.path.exists(self.settings))
        self.assertEqual(self.cli("status", *base).returncode, 1)

    def test_help_names_every_option(self):
        text = self.cli("--help").stdout.decode()
        for want in ("install", "status", "uninstall", "--root", "--hour", "--minute",
                     "--launch-agents-dir", "--no-load", "--print"):
            self.assertIn(want, text)

    def test_source_never_touches_the_crontab_or_user_wide_settings(self):
        src = read(str(SCRIPTS / "pa_schedule.py"))
        self.assertNotIn('"crontab"', src.replace('"crontab -e"', ""))
        self.assertNotIn("crontab -l", src)
        self.assertEqual(src.count('["launchctl"]'), 1, "launchctl is called from one place")


if __name__ == "__main__":
    unittest.main()
