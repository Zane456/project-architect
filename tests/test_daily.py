#!/usr/bin/env python3
"""Unit tests for scripts/pa_daily.py.

Run: python3 -m unittest discover -s <repo>/tests -p "test_daily.py"

pa_scan.py, pa_apply.py, pa_undo.py and the planner are replaced by small
stand-in scripts written into a temporary directory and selected with
--scan-cmd / --apply-cmd / --undo-cmd and config "planner_cmd", so these
tests do not depend on the real ones. HOME points at a temporary directory
for the whole run; the real home is never read.
"""
import contextlib
import io
import json
import os
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import windows_help  # noqa: E402,F401
sys.dont_write_bytecode = True

import pa_common as pc  # noqa: E402
import pa_daily as pd  # noqa: E402
import pa_sessions as ps  # noqa: E402

_WORK = HERE.parent / "fixtures" / "work"
WORK_BASE = str(_WORK / "daily-tests") if _WORK.is_dir() else None

FAKE_SCAN = r'''
import json, os, sys
CTL = %(ctl)r
with open(os.path.join(CTL, "scan.calls"), "a", encoding="utf-8") as f:
    f.write(json.dumps(sys.argv[1:]) + "\n")
with open(os.path.join(CTL, "scan.calls"), encoding="utf-8") as f:
    n = len(f.read().splitlines())
if os.path.exists(os.path.join(CTL, "scan.fail")):
    sys.stderr.write("scan exploded\n")
    sys.exit(1)
for name in ("scan.%%d.json" %% n, "scan.json"):
    p = os.path.join(CTL, name)
    if os.path.exists(p):
        with open(p, encoding="utf-8") as f:
            sys.stdout.write(f.read())
        break
'''

FAKE_PLANNER = r'''
import os, sys, time
CTL = %(ctl)r
def ctl(name):
    p = os.path.join(CTL, name)
    if not os.path.exists(p):
        return None
    with open(p, encoding="utf-8") as f:
        return f.read()
data = sys.stdin.read()
with open(os.path.join(CTL, "planner.input"), "w", encoding="utf-8") as f:
    f.write(data)
with open(os.path.join(CTL, "planner.calls"), "a", encoding="utf-8") as f:
    f.write(os.getcwd() + "\n")
if ctl("planner.sleep"):
    time.sleep(float(ctl("planner.sleep")))
nth = len((ctl("planner.calls") or "").splitlines())
out = ctl("planner.out.%%d" %% nth)
sys.stdout.write(out if out is not None else ctl("planner.out") or "")
sys.stderr.write(ctl("planner.err") or "")
sys.exit(int(ctl("planner.exit") or 0))
'''

# Stands in for pa_apply.py: journals, really performs moves / appends / mkdir /
# write, refuses what the control file says, and prints a JSON result.
FAKE_APPLY = r'''
import json, os, shutil, sys
CTL = %(ctl)r
argv = sys.argv[1:]
root = argv[argv.index("--root") + 1]
with open(argv[argv.index("--plan") + 1], encoding="utf-8") as f:
    plan = json.load(f)
dry = "--dry-run" in argv
cfg = {}
if os.path.exists(os.path.join(CTL, "apply.json")):
    with open(os.path.join(CTL, "apply.json"), encoding="utf-8") as f:
        cfg = json.load(f)
calls = os.path.join(CTL, "apply.calls")
with open(calls, "a", encoding="utf-8") as f:
    f.write(json.dumps({"argv": argv, "plan": plan, "env_run": os.environ.get("PA_RUN_ID"),
                        "plan_in_root": os.path.realpath(argv[argv.index("--plan") + 1])
                        .startswith(os.path.realpath(root) + os.sep)}) + "\n")
with open(calls, encoding="utf-8") as f:
    n = len(f.read().splitlines())
code = cfg.get("exit", 0)
refuse = cfg.get("refuse", {})
if dry:
    for a in plan["actions"]:
        key = a.get("from") or a.get("path") or a.get("file")
        print("%%s %%s" %% ("WOULD REFUSE (%%s)" %% refuse[key] if key in refuse else "WOULD APPLY", key))
    sys.exit(code)
run_id = cfg.get("run_id") or "20990101-%%06d" %% n
sd = os.path.join(root, ".claude", "project-architect")
applied, refused = [], []
if code in (0, 2):
    os.makedirs(os.path.join(sd, "journal"), exist_ok=True)
    os.makedirs(os.path.join(sd, "plans"), exist_ok=True)
    with open(os.path.join(sd, "plans", run_id + ".json"), "w", encoding="utf-8") as f:
        json.dump(plan, f)
    for a in plan["actions"]:
        key = a.get("from") or a.get("path") or a.get("file")
        if key in refuse:
            refused.append({"action": a, "reason": refuse[key]})
            continue
        with open(os.path.join(sd, "journal", run_id + ".jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps(a) + "\n")
        op = a["op"]
        if op == "move":
            dst = os.path.join(root, a["to"])
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.move(os.path.join(root, a["from"]), dst)
        elif op == "mkdir":
            os.makedirs(os.path.join(root, a["path"]), exist_ok=True)
        elif op == "append":
            with open(os.path.join(root, a["file"]), "a", encoding="utf-8") as f:
                f.write(a["text"] + "\n")
        elif op == "write":
            with open(os.path.join(root, a["file"]), "w", encoding="utf-8") as f:
                f.write(a["content"])
        applied.append(a)
for rid in cfg.get("prunes", []):
    # like the real pa_apply: old runs are removed before the report is written
    for sub in ("plans", "journal", "reports", "backups", "trash"):
        d = os.path.join(sd, sub)
        for name in (os.listdir(d) if os.path.isdir(d) else []):
            if name == rid or name.startswith(rid + "."):
                q = os.path.join(d, name)
                shutil.rmtree(q) if os.path.isdir(q) else os.unlink(q)
if cfg.get("records_questions") and code in (0, 2):
    # like the real pa_apply: the plan's new questions go to pending.json
    p = os.path.join(sd, "pending.json")
    doc = {"questions": []}
    if os.path.exists(p):
        with open(p, encoding="utf-8") as f:
            doc = json.load(f)
    have = set(q["id"] for q in doc["questions"])
    for q in plan.get("questions", []):
        if q["id"] not in have:
            doc["questions"].append(dict(q, run=run_id, by="apply"))
    with open(p, "w", encoding="utf-8") as f:
        json.dump(doc, f)
if "stdout" in cfg:
    sys.stdout.write(cfg["stdout"].replace("{run_id}", run_id))
else:
    out = {"run_id": run_id, "applied": applied, "refused": refused}
    out.update(cfg.get("extra", {}))
    print(json.dumps(out))
sys.stderr.write(cfg.get("stderr", ""))
sys.exit(code)
'''

FAKE_UNDO = r'''
import json, os, sys
CTL = %(ctl)r
with open(os.path.join(CTL, "undo.calls"), "a", encoding="utf-8") as f:
    f.write(json.dumps(sys.argv[1:]) + "\n")
p = os.path.join(CTL, "undo.exit")
sys.exit(int(open(p).read()) if os.path.exists(p) else 0)
'''

RULES = """# Project

<!-- pa:tree -->
## Map
- `docs/` — documents
- `inbox/` — unsorted
- `STATUS.md` — where things stand
- `DECISIONS.md` — what was decided

<!-- pa:landing -->
| What | Pattern | Where |
|---|---|---|
| documents | `*.txt` | `docs/` |

<!-- pa:memory -->
| Kind | File | Written when |
|---|---|---|
| status | `STATUS.md` | a stage ends |
| decisions | `DECISIONS.md` | the user settles something |
| inbox | `inbox/` | any time |
"""


def fake(prefix, body="aB3dE5gH7jK9", times=3):
    """A secret-shaped string built at run time, so no key-like literal sits
    in the source."""
    return prefix + body * times


def put(root, rel, data="", age=None):
    p = os.path.join(str(root), rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb") as f:
        f.write(data if isinstance(data, bytes) else data.encode("utf-8"))
    if age is not None:
        t = time.time() - age
        os.utime(p, (t, t))
    return p


def read(path):
    with open(str(path), "r", encoding="utf-8") as f:
        return f.read()


def snapshot(top):
    """Everything under ``top``: type, content or link text, and mtime."""
    out = {}
    for dirpath, dirnames, filenames in os.walk(top):
        for name in dirnames + filenames:
            p = os.path.join(dirpath, name)
            rel = os.path.relpath(p, top).replace(os.sep, "/")
            st = os.lstat(p)
            if os.path.islink(p):
                out[rel] = ("link", os.readlink(p))
            elif os.path.isdir(p):
                out[rel] = ("dir", st.st_mtime_ns)
            else:
                with open(p, "rb") as f:
                    out[rel] = ("file", f.read(), st.st_mtime_ns)
    return out


class DailyCase(unittest.TestCase):
    """A project, a control directory for the stand-ins, a fake home."""

    root_name = "my 项目 & co'x" if os.name == "nt" else "my 项目 & co|x"   # shell metacharacters

    def setUp(self):
        if WORK_BASE:
            os.makedirs(WORK_BASE, exist_ok=True)
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="t-", dir=WORK_BASE))
        self.root = os.path.join(self.tmp, self.root_name)
        self.ctl = os.path.join(self.tmp, "ctl")
        self.home = os.path.join(self.tmp, "home")
        self.sessions = os.path.join(self.tmp, "sessions")
        for d in (self.root, self.ctl, self.home, self.sessions):
            os.makedirs(d)
        self.sd = os.path.join(self.root, *pc.DEFAULT_STATE_DIR.split("/"))
        self._env = {}
        for name, value in (("HOME", self.home), ("USERPROFILE", self.home), (pc.STATE_DIR_ENV, None),
                            ("CLAUDE_CONFIG_DIR", None), ("PA_SCAN_CMD", None),
                            ("PA_APPLY_CMD", None), ("PA_UNDO_CMD", None)):
            self._env[name] = os.environ.get(name)
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        self.cmds = {}
        for name, body in (("scan", FAKE_SCAN), ("planner", FAKE_PLANNER),
                           ("apply", FAKE_APPLY), ("undo", FAKE_UNDO)):
            p = os.path.join(self.tmp, "fake_%s.py" % name)
            with open(p, "w", encoding="utf-8") as f:
                f.write(body % {"ctl": self.ctl})
            self.cmds[name] = [sys.executable, "-B", p]
        self.set_scan([])
        self.set_plan({"run_note": "nothing to do", "actions": [], "observations": [],
                       "questions": []})

    def tearDown(self):
        for name, value in self._env.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        shutil.rmtree(self.tmp, ignore_errors=True)

    # -- controls

    def project(self):
        put(self.root, "CLAUDE.md", RULES, age=3600)
        put(self.root, "STATUS.md", "# Status\nstage one\n", age=3600)
        put(self.root, "DECISIONS.md", "# Decisions\n", age=3600)
        put(self.root, "docs/guide.txt", "guide\n", age=3600)
        put(self.root, "stray.txt", "a stray document\nsecond line\n", age=3600)
        os.makedirs(os.path.join(self.root, "inbox"), exist_ok=True)

    def config(self, **extra):
        cfg = {"planner_cmd": self.cmds["planner"], "sessions_dir": self.sessions}
        cfg.update(extra)
        put(self.root, pc.DEFAULT_STATE_DIR + "/config.json", json.dumps(cfg))

    def ctl_write(self, name, text):
        with open(os.path.join(self.ctl, name), "w", encoding="utf-8") as f:
            f.write(text)

    def ctl_lines(self, name):
        p = os.path.join(self.ctl, name)
        if not os.path.exists(p):
            return []
        return read(p).splitlines()

    def set_scan(self, findings, n=None, **extra):
        data = {"root": self.root, "fingerprint": "ignored",
                "rule_files": [{"path": "CLAUDE.md", "lines": 20, "always_on": True,
                                "resolved": "CLAUDE.md"}],
                "entries": [], "findings": findings, "symlinks": [], "inbound": []}
        data.update(extra)
        self.ctl_write("scan.json" if n is None else "scan.%d.json" % n, json.dumps(data))

    def set_plan(self, plan):
        self.ctl_write("planner.out", plan if isinstance(plan, str) else json.dumps(plan))

    def set_apply(self, **cfg):
        self.ctl_write("apply.json", json.dumps(cfg))

    def planner_input(self):
        return read(os.path.join(self.ctl, "planner.input"))

    def apply_calls(self):
        return [json.loads(x) for x in self.ctl_lines("apply.calls")]

    def argv(self, *extra):
        q = lambda cmd: " ".join(shlex.quote(c) for c in cmd)   # noqa: E731
        return ["--root", self.root, "--scan-cmd", q(self.cmds["scan"]),
                "--apply-cmd", q(self.cmds["apply"]), "--undo-cmd", q(self.cmds["undo"])] \
            + list(extra)

    def daily(self, *extra):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = pd.main(self.argv(*extra))
        self.stderr = err.getvalue()
        return code, out.getvalue()

    def report(self):
        return read(os.path.join(self.sd, "last-report.md"))

    def state(self):
        return json.loads(read(os.path.join(self.sd, "state.json")))

    def assertUnlocked(self):
        self.assertFalse(os.path.lexists(os.path.join(self.sd, pc.LOCK_NAME)), "lock left behind")

    def session(self, text, ago=60, name="s.jsonl", kind="user"):
        line = {"type": kind, "uuid": "u-%s-%s" % (name, ago), "cwd": self.root,
                "sessionId": "abcd1234-0000-0000-0000-000000000000",
                "timestamp": ps.iso_utc(time.time() - ago, ms=True),
                "message": {"role": kind, "content": text}}
        with open(os.path.join(self.sessions, name), "a", encoding="utf-8") as f:
            f.write(json.dumps(line) + "\n")

    MOVE = {"op": "move", "from": "stray.txt", "to": "docs/stray.txt", "class": "move-files",
            "why": "landing rule", "fixes": "F1"}
    F_MISPLACED = {"id": "F1", "type": "misplaced", "path": "stray.txt", "rule_file": "CLAUDE.md",
                   "line": 13, "detail": "matches *.txt, belongs in docs/"}
    F_UNMAPPED = {"id": "F2", "type": "unmapped", "path": "scratch", "detail": "not in the map"}


# ---------------------------------------------------------------- pipeline

class PipelineTests(DailyCase):
    def setUp(self):
        DailyCase.setUp(self)
        self.project()
        self.config()

    def full_plan(self):
        return {"run_note": "sort the stray document",
                "actions": [self.MOVE],
                "observations": [{"about": "scratch", "note": "no rule says what this is",
                                  "finding": "F2"}],
                "questions": [{"id": "keep-scratch", "ask": "Keep scratch/ or archive it?",
                               "options": ["keep", "archive"], "default": "keep",
                               "paths": ["scratch"]}]}

    def test_full_run(self):
        os.makedirs(os.path.join(self.root, "scratch"))
        self.set_scan([self.F_MISPLACED, self.F_UNMAPPED])
        self.set_scan([self.F_UNMAPPED], n=2)            # the rescan
        self.set_plan(self.full_plan())
        code, out = self.daily()
        self.assertEqual(code, 0, out + self.stderr)
        self.assertTrue(os.path.isfile(os.path.join(self.root, "docs/stray.txt")))
        self.assertFalse(os.path.exists(os.path.join(self.root, "stray.txt")))

        call = self.apply_calls()[0]
        self.assertIn("unattended", call["argv"])
        self.assertNotIn("--dry-run", call["argv"])
        self.assertFalse(call["plan_in_root"], "the plan file must not be written into the project")
        self.assertEqual(call["plan"]["actions"], [self.MOVE])

        lines = self.report().splitlines()
        self.assertEqual(lines[0], "Applied 1 change, 2 open items")
        text = "\n".join(lines)
        self.assertIn("Done (1):", text)
        self.assertIn("move-files (1): stray.txt → docs/stray.txt", text)
        self.assertIn("Noticed, not handled (1):", text)
        self.assertIn("scratch: no rule says what this is (F2)", text)
        self.assertIn("Needs your decision (1):", text)
        self.assertIn("[keep-scratch] Keep scratch/ or archive it? | options: keep / archive "
                      "| default: keep", text)
        self.assertIn("Refused (0):", text)
        # the finding the observation speaks for is not listed a second time
        self.assertEqual("\n".join(lines[:-1]).count("scratch"), 3)
        self.assertEqual(lines[-1], "Undo: %s %s --root %s 20990101-000001"
                         % (pc.PYTHON, shlex.quote(str(SCRIPTS / "pa_undo.py")), shlex.quote(self.root)))
        self.assertLess(len(lines), 40)
        self.assertEqual(read(os.path.join(self.sd, "reports", "20990101-000001.md")),
                         self.report())

        st = self.state()
        self.assertEqual(st["fingerprint"], pc.fingerprint(self.root))
        self.assertEqual(st["last_run"], "20990101-000001")
        self.assertEqual(st["last_status"], "applied")
        self.assertIsNotNone(ps.parse_time(st["session_cursor"]))
        pending = json.loads(read(os.path.join(self.sd, "pending.json")))
        self.assertEqual([q["id"] for q in pending["questions"]], ["keep-scratch"])
        self.assertEqual(pending["questions"][0]["run"], "20990101-000001")
        self.assertUnlocked()
        self.assertIn("Applied 1 change, 2 open items", out)

    def test_planner_runs_outside_the_project_with_the_prompt_on_stdin(self):
        self.daily()
        cwd = self.ctl_lines("planner.calls")[0]
        self.assertFalse(os.path.realpath(cwd).startswith(os.path.realpath(self.root)))
        self.assertFalse(os.path.exists(cwd), "the planner's temporary directory is removed")
        text = self.planner_input()
        prompt = read(SCRIPTS.parent / "assets" / "planner-prompt.md")
        self.assertTrue(text.startswith(prompt.rstrip()))
        for section in ("RULE FILES", "FINDINGS", "FILE LISTING", "EXCERPTS", "MEMORY FILES",
                        "SESSION DIGEST", "PENDING QUESTIONS"):
            self.assertIn("===== " + section, text)
        order = [text.index("===== " + s) for s in ("RULE FILES", "FINDINGS", "FILE LISTING",
                                                     "EXCERPTS", "MEMORY FILES", "SESSION DIGEST")]
        self.assertEqual(order, sorted(order))

    def test_empty_plan_does_not_call_apply(self):
        code, _ = self.daily()
        self.assertEqual(code, 0)
        self.assertEqual(self.apply_calls(), [])
        lines = self.report().splitlines()
        self.assertEqual(lines[0], "Applied 0 changes, 0 open items")
        self.assertEqual(lines[-1], "Undo: nothing to undo")
        self.assertEqual(self.state()["fingerprint"], pc.fingerprint(self.root))

    def test_open_findings_reach_the_report_and_the_verdict(self):
        # the planner says nothing at all about two findings
        self.set_scan([self.F_UNMAPPED,
                       {"id": "F3", "type": "unmapped", "path": "other"},
                       {"id": "F4", "type": "dead-pointer", "path": "docs/gone.md",
                        "rule_file": "CLAUDE.md", "line": 4},
                       {"id": "F5", "type": "nested-repo", "path": "vendor/lib"}])
        self.daily()
        text = self.report()
        self.assertTrue(text.startswith("Applied 0 changes, 3 open items\n"))
        self.assertIn("Noticed, not handled (3):", text)
        self.assertIn("unmapped (2): scratch, other", text)
        self.assertIn("dead-pointer: docs/gone.md", text)
        self.assertIn("Info: nested-repo (1), left as they are: vendor/lib", text)
        self.assertNotIn("clean", text.lower())

    def test_fenced_plan_is_accepted(self):
        self.set_scan([self.F_MISPLACED])
        self.set_plan("```json\n%s\n```\n" % json.dumps({"actions": [self.MOVE]}))
        code, _ = self.daily()
        self.assertEqual(code, 0)
        self.assertTrue(os.path.isfile(os.path.join(self.root, "docs/stray.txt")))

    def test_refusals_are_reported_and_counted(self):
        put(self.root, "other.txt", "x", age=3600)
        second = {"op": "move", "from": "other.txt", "to": "docs/other.txt", "class": "move-files"}
        self.set_plan({"actions": [self.MOVE, second]})
        self.set_apply(exit=2, refuse={"other.txt": "protected by pa:protected"},
                       extra={"observations": ["bare mention of stray.txt in notes.md"]})
        code, _ = self.daily()
        self.assertEqual(code, 0)
        text = self.report()
        self.assertTrue(text.startswith("Applied 1 change, 2 open items\n"), text)
        self.assertIn("Refused (1):", text)
        self.assertIn("other.txt → docs/other.txt — protected by pa:protected", text)
        self.assertIn("bare mention of stray.txt in notes.md", text)
        self.assertFalse(self.state()["retry"])

    def test_plain_text_apply_output_is_survivable(self):
        self.set_plan({"actions": [self.MOVE]})
        self.set_apply(stdout="applied 1 action in run {run_id}\n")
        code, _ = self.daily()
        self.assertEqual(code, 0)
        lines = self.report().splitlines()
        self.assertEqual(lines[0], "Applied 1 change, 0 open items")
        # the run id is found from what appeared in the state directory
        self.assertTrue(lines[-1].endswith(" 20990101-000001"), lines[-1])

    def test_exit_2_without_details_still_counts(self):
        self.set_plan({"actions": [self.MOVE]})
        self.set_apply(exit=2, stdout="{}", refuse={"stray.txt": "x"})
        code, _ = self.daily()
        self.assertEqual(code, 0)
        self.assertIn("Done (1):", self.report())       # unknown: plan minus zero known refusals

    def test_previous_refusals_are_shown_to_the_planner(self):
        self.set_plan({"actions": [self.MOVE]})
        self.set_apply(exit=2, refuse={"stray.txt": "an inbound reference points at it"})
        self.daily()
        put(self.root, "new.txt", "changes the fingerprint", age=3600)
        self.daily()
        text = self.planner_input()
        self.assertIn("REFUSED IN THE PREVIOUS RUN", text)
        self.assertIn("stray.txt → docs/stray.txt — an inbound reference points at it", text)

    def test_root_with_shell_metacharacters_survives_a_subprocess_run(self):
        self.set_plan({"actions": [self.MOVE]})
        proc = subprocess.run([sys.executable, "-B", str(SCRIPTS / "pa_daily.py")] + self.argv(),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(proc.returncode, 0, proc.stderr.decode())
        self.assertTrue(os.path.isfile(os.path.join(self.root, "docs/stray.txt")))
        self.assertIn(shlex.quote(self.root), self.report().splitlines()[-1])

    def test_commands_can_come_from_the_environment(self):
        q = lambda cmd: " ".join(shlex.quote(c) for c in cmd)   # noqa: E731
        os.environ["PA_SCAN_CMD"] = q(self.cmds["scan"])
        os.environ["PA_APPLY_CMD"] = q(self.cmds["apply"])
        self.set_plan({"actions": [self.MOVE]})
        with contextlib.redirect_stdout(io.StringIO()):
            code = pd.main(["--root", self.root])
        self.assertEqual(code, 0)
        self.assertEqual(len(self.apply_calls()), 1)


# ------------------------------------------------------------ no change

class NoChangeTests(DailyCase):
    def setUp(self):
        DailyCase.setUp(self)
        self.project()
        self.config()

    def test_second_run_stops_before_the_planner(self):
        self.set_scan([self.F_MISPLACED, self.F_UNMAPPED])
        self.set_plan({"actions": [self.MOVE],
                       "observations": [{"about": "scratch", "note": "unknown purpose"}],
                       "questions": [{"id": "q-one", "ask": "Which one?"}]})
        self.assertEqual(self.daily()[0], 0)
        project_before = snapshot(self.root)
        keep = dict((k, v) for k, v in project_before.items()
                    if not k.startswith(pc.DEFAULT_STATE_DIR))
        state_before = self.state()
        calls = (len(self.ctl_lines("planner.calls")), len(self.ctl_lines("scan.calls")),
                 len(self.apply_calls()))

        code, out = self.daily()
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), "No change since last run")
        self.assertEqual((len(self.ctl_lines("planner.calls")), len(self.ctl_lines("scan.calls")),
                          len(self.apply_calls())), calls, "no model and no scan on a no-op run")
        after = snapshot(self.root)
        self.assertEqual(dict((k, v) for k, v in after.items()
                              if not k.startswith(pc.DEFAULT_STATE_DIR)), keep)
        # in the state directory only the report and the heartbeat moved
        changed = sorted(k for k in after if after[k] != project_before.get(k)
                         and after[k][0] == "file")
        self.assertEqual(changed, [pc.DEFAULT_STATE_DIR + "/last-report.md",
                                   pc.DEFAULT_STATE_DIR + "/state.json"])
        self.assertEqual(sorted(after), sorted(project_before))
        st = self.state()
        for key in ("fingerprint", "session_cursor", "last_run", "last_report_run", "open"):
            self.assertEqual(st[key], state_before[key], key)
        self.assertEqual(st["last_status"], "no-change")

        text = self.report()
        self.assertTrue(text.startswith("No change since last run\n"))
        # open items of the last run are carried, so the report never reads "all clear"
        self.assertIn("scratch: unknown purpose", text)
        self.assertIn("[q-one] Which one?", text)
        self.assertIn("reports/20990101-000001.md", text)
        self.assertUnlocked()

    def test_a_changed_folder_is_planned_again(self):
        self.daily()
        put(self.root, "new.txt", "new", age=3600)
        self.daily()
        self.assertEqual(len(self.ctl_lines("planner.calls")), 2)

    def test_a_new_session_alone_triggers_the_planner_once(self):
        self.daily()
        time.sleep(0.01)
        self.session("we decided to drop the old parser", ago=0)
        time.sleep(0.01)
        code, _ = self.daily()
        self.assertEqual(code, 0)
        self.assertEqual(len(self.ctl_lines("planner.calls")), 2)
        self.assertIn("we decided to drop the old parser", self.planner_input())
        self.assertIn("## session abcd1234", self.planner_input())
        code, out = self.daily()                  # cursor moved past that message
        self.assertEqual(out.strip(), "No change since last run")
        self.assertEqual(len(self.ctl_lines("planner.calls")), 2)

    def test_first_run_looks_back_one_day(self):
        self.session("said this morning", ago=3600)
        self.session("said last week", ago=8 * 86400, name="old.jsonl")
        self.daily()
        text = self.planner_input()
        self.assertIn("said this morning", text)
        self.assertNotIn("said last week", text)

    def test_force_plans_anyway(self):
        self.daily()
        self.daily("--force")
        self.assertEqual(len(self.ctl_lines("planner.calls")), 2)

    def test_transient_refusal_is_retried_the_next_day(self):
        self.set_plan({"actions": [self.MOVE]})
        self.set_apply(exit=2, refuse={"stray.txt": "modified within quiet_minutes"})
        self.daily()
        self.assertTrue(self.state()["retry"])
        self.set_apply()
        code, _ = self.daily()                    # same fingerprint, still planned
        self.assertEqual(len(self.ctl_lines("planner.calls")), 2)
        self.assertTrue(os.path.isfile(os.path.join(self.root, "docs/stray.txt")))
        self.assertFalse(self.state()["retry"])

    def test_digest_failure_is_noticed_not_fatal(self):
        self.config(session_digest_cmd=["no-such-command-pa-test"])
        code, _ = self.daily()
        self.assertEqual(code, 0)
        self.assertIn("session digest unavailable", self.report())
        self.assertNotIn("session_cursor", self.state())     # sessions are looked at again


# --------------------------------------------------------------- secrets

class PlannerInputTests(DailyCase):
    def setUp(self):
        DailyCase.setUp(self)
        self.project()
        self.config()

    def finding(self, n, path, kind="misplaced"):
        return {"id": "F%d" % n, "type": kind, "path": path}

    def test_actions_the_user_undid_reach_the_planner(self):
        cfg = pc.load_config(self.root)
        sd = pc.state_dir(self.root, cfg)
        os.makedirs(os.path.join(sd, "journal"), exist_ok=True)
        os.makedirs(os.path.join(sd, "plans"), exist_ok=True)
        runs = {"20990101-000001": False, "20990102-000001": True, "20990103-000001": None}
        for rid, auto in runs.items():
            recs = [{"t": "start", "run": rid}]
            if auto is not None:
                recs.append({"t": "undone", "time": "2099-01-04T10:00:00", "auto": auto})
            with open(os.path.join(sd, "journal", rid + ".jsonl"), "w") as f:
                f.write("".join(json.dumps(r) + "\n" for r in recs))
            with open(os.path.join(sd, "plans", rid + ".json"), "w") as f:
                json.dump({"actions": [
                    {"op": "mkdir", "path": "docs"},
                    {"op": "move", "from": "a-%s.txt" % rid, "to": "docs/a.txt"},
                    {"op": "edit", "file": "CLAUDE.md", "old": "x", "new": "y"}]}, f)
        text = pd.build_planner_input(self.root, cfg, {"findings": []}, "")
        section = text.split("===== UNDONE BY THE USER")[1]
        self.assertIn("move a-20990101-000001.txt -> docs/a.txt (run 20990101-000001, undone 2099-01-04)",
                      section)
        self.assertIn("edit CLAUDE.md: x -> y", section)
        self.assertNotIn("mkdir", section)
        # an automatic undo and a run never undone are not the user's choice
        self.assertNotIn("20990102-000001", section)
        self.assertNotIn("20990103-000001", section)
        # a damaged plan is skipped, not fatal
        with open(os.path.join(sd, "plans", "20990101-000001.json"), "w") as f:
            f.write("{not json")
        self.assertNotIn("===== UNDONE BY THE USER", pd.build_planner_input(self.root, cfg, {"findings": []}, ""))

    def test_credential_files_never_enter_the_input(self):
        env_key, toml_key = fake("sk-"), fake("", "Qw3Er5Ty7Ui9", 3)
        mcp_key, pem_key = fake("", "Zx1Cv3Bn5Mm7", 3), fake("", "Pl0Ok9Ij8Uh7", 3)
        put(self.root, ".env", "OPENAI_API_KEY=%s\nPLAIN=envmarker\n" % env_key)
        put(self.root, ".env.local", "X=%s\n" % env_key)
        put(self.root, ".codex/config.toml", 'api_key = "%s"\nnote = "tomlmarker"\n' % toml_key)
        put(self.root, ".mcp.json", '{"env": {"K": "%s"}, "m": "mcpmarker"}' % mcp_key)
        put(self.root, "deploy/server.pem", "pemmarker %s\n" % pem_key)
        put(self.root, "notes/api-token.txt", "tokenmarker %s\n" % pem_key)
        os.symlink("../.env", os.path.join(self.root, "notes", "link.txt"))
        self.set_scan([self.finding(i, p) for i, p in enumerate(
            [".env", ".env.local", ".codex/config.toml", ".mcp.json", "deploy/server.pem",
             "notes/api-token.txt", "notes/link.txt", "stray.txt"], 1)],
            rule_files=[{"path": "CLAUDE.md"}, {"path": ".codex/config.toml"}, {"path": ".env"}])
        self.daily()
        text = self.planner_input()
        for secret in (env_key, toml_key, mcp_key, pem_key):
            self.assertNotIn(secret, text)
        for marker in ("envmarker", "tomlmarker", "mcpmarker", "pemmarker", "tokenmarker"):
            self.assertNotIn(marker, text, "content of a credential-like file was read")
        # listed by name only
        self.assertRegex(text, r"\.env\s+.*\[credential\]")
        self.assertRegex(text, r"\.codex/config\.toml\s+.*\[credential\]")
        self.assertIn("----- stray.txt -----\na stray document", text)
        self.assertNotIn("----- .env", text)
        self.assertNotIn("----- notes/link.txt", text)
        # nor do they reach anything written to the state directory
        for dirpath, _, names in os.walk(self.sd):
            for n in names:
                if n != "config.json":
                    blob = read(os.path.join(dirpath, n))
                    self.assertNotIn(env_key, blob)
                    self.assertNotIn(toml_key, blob)

    def test_keys_inside_ordinary_files_are_redacted(self):
        json_key, log_key, bearer = fake("sk-"), fake("", "Hy6Gt5Fr4De3", 3), fake("", "Nb2Vc4Xz6Lk8", 2)
        status_key, rule_key = fake("ghp_"), fake("", "Wq1As2Zx3Er4", 4)
        put(self.root, "data/export.json", json.dumps(
            {"name": "exportmarker", "api_key": json_key, "items": [1, 2]}, indent=1))
        put(self.root, "logs/run.log",
            "2026-01-02 start logmarker\nAuthorization: Bearer %s\ntoken=%s user=bob\n"
            % (bearer, log_key))
        put(self.root, "STATUS.md", "# Status\nstatusmarker\ndeploy key %s\n" % status_key,
            age=3600)
        put(self.root, "CLAUDE.md", RULES + "\nrulemarker: backup secret is %s\n" % rule_key,
            age=3600)
        self.session("please use %s for the upload" % json_key, ago=30)
        self.set_scan([self.finding(1, "data/export.json"), self.finding(2, "logs/run.log"),
                       {"id": "F3", "type": "misplaced", "path": "stray.txt",
                        "detail": "note says password=%s" % log_key}])
        self.daily()
        text = self.planner_input()
        for secret in (json_key, log_key, bearer, status_key, rule_key):
            self.assertNotIn(secret, text)
        for marker in ("exportmarker", "logmarker", "statusmarker", "rulemarker",
                       "for the upload"):
            self.assertIn(marker, text)
        self.assertGreaterEqual(text.count(pc.REDACTED), 6)

    def test_report_is_redacted_too(self):
        key = fake("sk-")
        self.set_plan({"run_note": "note with %s" % key, "actions": [],
                       "observations": [{"about": "x", "note": "saw api_key=%s in x" % key}],
                       "questions": [{"id": "q", "ask": "use %s?" % key}]})
        self.daily()
        self.assertNotIn(key, self.report())
        self.assertNotIn(key, read(os.path.join(self.sd, "state.json")))

    def test_excerpt_is_the_first_30_lines_and_memory_the_last_40(self):
        put(self.root, "long.txt", "".join("line-%03d\n" % i for i in range(1, 101)), age=3600)
        put(self.root, "DECISIONS.md", "".join("mem-%03d\n" % i for i in range(1, 101)), age=3600)
        self.set_scan([self.finding(1, "long.txt")])
        self.daily()
        text = self.planner_input()
        self.assertIn("line-001", text)
        self.assertIn("line-030", text)
        self.assertNotIn("line-031", text)
        self.assertIn("----- DECISIONS.md (decisions) -----\nmem-061", text)
        self.assertIn("mem-100", text)
        self.assertNotIn("mem-060", text)
        self.assertIn("----- STATUS.md (status) -----\n# Status\nstage one", text)
        self.assertIn("----- inbox (inbox, a folder with 0 entries) -----", text)

    def test_long_lines_binary_files_and_outside_paths(self):
        put(self.root, "wide.txt", "w" * 5000 + "\nnext\n", age=3600)
        put(self.root, "blob.bin", b"\x00\x01binarymarker\x00" * 50, age=3600)
        put(self.tmp, "outside.txt", "outsidemarker\n")
        os.symlink(os.path.join(self.tmp, "outside.txt"), os.path.join(self.root, "out-link.txt"))
        put(self.root, ".git/config", "gitmarker\n")
        put(self.root, pc.DEFAULT_STATE_DIR + "/plans/20200101-000000.json", '{"m": "statemarker"}')
        self.set_scan([self.finding(1, "wide.txt"), self.finding(2, "blob.bin"),
                       self.finding(3, "out-link.txt"), self.finding(4, "../outside.txt"),
                       self.finding(5, os.path.join(self.tmp, "outside.txt")),
                       self.finding(6, ".git/config"),
                       self.finding(7, pc.DEFAULT_STATE_DIR + "/plans/20200101-000000.json")])
        self.daily()
        text = self.planner_input()
        self.assertIn("w" * pd.MAX_LINE_CHARS + "…", text)
        self.assertNotIn("w" * (pd.MAX_LINE_CHARS + 1), text)
        for gone in ("binarymarker", "outsidemarker", "gitmarker", "statemarker"):
            self.assertNotIn(gone, text)

    def test_listing_has_sizes_dates_and_the_recent_flag(self):
        put(self.root, "fresh.txt", "12345")                      # just written
        self.daily()
        text = self.planner_input()
        listing = text[text.index("===== FILE LISTING"):text.index("===== EXCERPTS")]
        day = time.strftime("%Y-%m-%d", time.localtime(time.time() - 3600))
        self.assertRegex(listing, r"\n\s+29  %s \d\d:\d\d  stray\.txt\n" % day)
        self.assertRegex(listing, r"\n\s+5  \d{4}-\d\d-\d\d \d\d:\d\d  fresh\.txt  \[recent\]\n")
        self.assertRegex(listing, r"\n\s+dir\s+docs/\n")
        self.assertIn("docs/guide.txt", listing)
        self.assertNotIn("project-architect", listing)            # the state directory
        self.assertNotIn("[recent]", [ln for ln in listing.splitlines()
                                      if ln.endswith("stray.txt")][0])

    def test_inbox_items_are_excerpted(self):
        put(self.root, "inbox/idea.md", "an idea about caching\n", age=3600)
        put(self.root, "inbox/.env", "SECRET=%s\n" % fake("sk-"), age=3600)
        self.set_scan([{"id": "F1", "type": "inbox-items", "path": "inbox"}])
        self.daily()
        text = self.planner_input()
        self.assertIn("----- inbox/idea.md -----\nan idea about caching", text)
        self.assertNotIn("----- inbox/.env", text)
        self.assertIn("(inbox, a folder with 2 entries)", text)

    def test_large_tree_is_folded(self):
        for i in range(60):
            put(self.root, "data/run%02d/out.csv" % (i % 6), "x", age=3600)
            put(self.root, "data/run%02d/part-%02d.csv" % (i % 6, i), "x", age=3600)
        old = pd.MAX_LISTING_LINES
        pd.MAX_LISTING_LINES = 30
        try:
            lines = pd.build_listing(self.root, pc.load_config(self.root), time.time())
        finally:
            pd.MAX_LISTING_LINES = old
        self.assertLessEqual(len(lines), 30)
        folded = [ln for ln in lines if "files below" in ln]
        self.assertEqual(len(folded), 6)
        self.assertIn("[11 files below, 11 bytes", folded[0])
        self.assertFalse(any("part-" in ln for ln in lines))

    def test_a_tool_dot_directory_below_the_top_is_folded_into_one_line(self):
        for i in range(40):
            put(self.root, "notes/.system/backups/b%02d.md" % i, "xy", age=3600)
        put(self.root, "notes/.system/config.json", "{}", age=3600)
        put(self.root, "notes/today.md", "t", age=3600)
        put(self.root, ".hidden-top/keep.md", "k", age=3600)
        lines = pd.build_listing(self.root, pc.load_config(self.root), time.time())
        text = "\n".join(lines)
        self.assertNotIn("b07.md", text)
        self.assertNotIn(".system/config.json", text)
        sysline = [ln for ln in lines if "notes/.system/" in ln]
        self.assertEqual(len(sysline), 1, text)
        self.assertIn("[41 files below, 82 bytes", sysline[0])
        self.assertIn("notes/today.md", text)
        self.assertIn(".hidden-top/keep.md", text)     # top-level dot dirs stay listed

    def test_pending_questions_are_listed_for_the_planner(self):
        put(self.root, pc.DEFAULT_STATE_DIR + "/pending.json", json.dumps({"questions": [
            {"id": "open-one", "ask": "Which is current?"},
            {"id": "closed-one", "ask": "Old question", "answered": True}]}))
        self.daily()
        text = self.planner_input()
        tail = text[text.index("===== PENDING QUESTIONS"):]
        self.assertIn("open-one: Which is current?", tail)
        self.assertNotIn("closed-one", tail)

    def test_rule_files_come_from_disk_when_the_scan_names_none(self):
        put(self.root, "sub/CLAUDE.md", "# nested rules marker\n", age=3600)
        self.set_scan([], rule_files=[])
        self.daily()
        text = self.planner_input()
        self.assertIn("----- CLAUDE.md (", text)
        self.assertIn("nested rules marker", text)

    def test_the_tail_of_every_memory_kind_reaches_the_planner_annoyances_included(self):
        rules = """# Project

<!-- pa:memory -->
| Kind | File | Written when |
|---|---|---|
| status | `STATUS.md` | a stage ends |
| decisions | `DECISIONS.md` | settled |
| facts | `FACTS.md` | learned |
| people | `PEOPLE.md` | learned |
| log | `LOG.md` | done |
| **annoyances** | `ANNOYANCES.md` | the user corrects the agent |
"""
        unit = """# Unit

<!-- pa:memory -->
| Kind | File | Written when |
|---|---|---|
| annoyances | `CORRECTIONS.md` | corrected |
"""
        put(self.root, "CLAUDE.md", rules, age=3600)
        put(self.root, "sub/CLAUDE.md", unit, age=3600)
        key = fake("sk-")
        named = {"FACTS.md": "facts", "PEOPLE.md": "people", "LOG.md": "log",
                 "ANNOYANCES.md": "annoyances", "sub/CORRECTIONS.md": "annoyances"}
        want = {"STATUS.md (status)": ["# Status", "stage one"], "DECISIONS.md (decisions)": ["# Decisions"]}
        for rel, kind in named.items():
            name = rel.rsplit("/", 1)[-1][:-3]
            lines = ["%s line %03d" % (name, i) for i in range(1, 61)]     # longer than one tail
            if rel == "ANNOYANCES.md":
                lines[-1] += " the upload key is %s" % key                  # a secret in a memory tail
            put(self.root, rel, "".join(x + "\n" for x in lines), age=3600)
            # a facts file is shown much further back: a changed fact replaces its line
            want["%s (%s)" % (rel, kind)] = lines[-(pd.FACTS_TAIL_LINES if kind == "facts"
                                                    else pd.MEMORY_TAIL_LINES):]
        want["ANNOYANCES.md (annoyances)"][-1] = \
            want["ANNOYANCES.md (annoyances)"][-1].replace(key, pc.REDACTED)
        self.set_scan([], rule_files=[{"path": "CLAUDE.md"}, {"path": "sub/CLAUDE.md"}])
        code, out = self.daily()
        self.assertEqual(code, 0, out)
        text = self.planner_input()
        section = text[text.index("===== MEMORY FILES"):text.index("===== SESSION DIGEST")]
        blocks, current = {}, None               # "file (kind)" -> the lines shown under it
        for ln in section.splitlines():
            if ln.startswith("----- ") and ln.endswith(" -----"):
                current = ln[6:-6]
                blocks[current] = []
            elif current is not None and ln:
                blocks[current].append(ln)
        self.assertEqual(list(blocks), list(want))
        for head, lines in want.items():
            self.assertEqual(blocks[head], lines, head)
        self.assertNotIn(key, text)


class DepthFindingForPlannerTests(unittest.TestCase):
    def test_a_long_member_list_is_cut_for_the_planner(self):
        members = ["big/u%02d" % i for i in range(25)]
        f = {"id": "F1", "type": "too-deep", "path": "big", "detail": "d", "members": members}
        out = pd._finding_for_planner(tempfile.gettempdir(), f)
        self.assertEqual(out["members"], members[:20])
        self.assertEqual(out["members_not_shown"], 5)
        self.assertEqual(len(f["members"]), 25)          # the finding itself is unchanged

    def test_long_date_and_topic_lists_are_cut_for_the_planner(self):
        dated = ["%d" % y for y in range(1990, 2015)]
        f = {"id": "F2", "type": "mixed-axis", "path": ".", "detail": "d", "dated": dated,
             "topics": ["a", "b"]}
        out = pd._finding_for_planner(tempfile.gettempdir(), f)
        self.assertEqual(out["dated"], dated[:20])
        self.assertEqual(out["dated_not_shown"], 5)
        self.assertEqual(out["topics"], ["a", "b"])
        self.assertNotIn("topics_not_shown", out)


class TouchedPathsTests(DailyCase):
    """The touched-path lines of the session digest reach the planner as written."""

    DENSE = "data/raw/20260102T093000Z_chA1_runB3_Co0p67uFq2x5Zw8.csv"   # a name redaction replaces

    def setUp(self):
        DailyCase.setUp(self)
        self.project()
        self.config()

    def tool(self, name, inp):
        self.session([{"type": "tool_use", "id": name, "name": name, "input": inp}], ago=0,
                     name="t-%s.jsonl" % name, kind="assistant")
        time.sleep(0.01)                      # the next line gets a later timestamp

    def digest_section(self, text):
        return text[text.index("===== SESSION DIGEST ====="):text.index("===== PENDING QUESTIONS")]

    def test_touched_paths_reach_the_planner_intact(self):
        put(self.root, self.DENSE, "x", age=3600)
        self.assertEqual(self.daily()[0], 0)              # no session yet
        key = fake("sk-")
        time.sleep(0.01)
        self.tool("Read", {"file_path": os.path.join(self.root, "docs", "guide.txt")})
        self.tool("Write", {"file_path": os.path.join(self.root, self.DENSE),
                            "content": "written-content-marker " + key})
        self.tool("Bash", {"command": "cat ~/.ssh/id_rsa"})
        self.session("use %s for the upload" % key, ago=0)
        code, _ = self.daily()
        self.assertEqual(code, 0)
        self.assertEqual(len(self.ctl_lines("planner.calls")), 2)     # tool calls alone are activity
        digest = self.digest_section(self.planner_input())
        self.assertIn("\n" + ps.TOUCHED_PREFIX + "abcd1234: docs/guide.txt, " + self.DENSE + "\n",
                      digest)
        self.assertIn("user: use " + pc.REDACTED + " for the upload", digest)
        for gone in (key, "written-content-marker", "id_rsa"):
            self.assertNotIn(gone, digest)

    def test_only_the_touched_lines_skip_the_second_redaction(self):
        self.assertNotEqual(pc.redact(self.DENSE), self.DENSE)        # why they are excepted
        key = fake("sk-")
        digest = "\n".join([
            "Sessions in this project since 2026-12-09 03:00: 1 session(s), 3 message(s). "
            "Times is local.",
            "## session abcd1234 · 2026-12-09",
            "[09:00] user: the key is %s" % key,
            "[09:01] assistant: -----BEGIN RSA PRIVATE KEY-----",
            "private-key-body-marker",
            "-----END RSA PRIVATE KEY-----",
            # the same words inside a message line
            "[09:02] user: I typed " + ps.TOUCHED_PREFIX + "x: %s" % key,
            ps.TOUCHED_PREFIX + "abcd1234: " + self.DENSE,
        ])
        text = pd.build_planner_input(self.root, pc.load_config(self.root), {"findings": []}, digest)
        digest = self.digest_section(text)
        self.assertIn("\n" + ps.TOUCHED_PREFIX + "abcd1234: " + self.DENSE + "\n", digest)
        self.assertIn("user: the key is " + pc.REDACTED, digest)
        for gone in (key, "private-key-body-marker"):
            self.assertNotIn(gone, digest)

    def test_touched_paths_reach_the_planner_in_a_dry_run_too(self):
        put(self.root, self.DENSE, "x", age=3600)
        key = fake("sk-")
        self.tool("Edit", {"file_path": os.path.join(self.root, "docs", "guide.txt"),
                           "old": "old-new-marker", "new": "x"})
        self.tool("Write", {"file_path": os.path.join(self.root, self.DENSE),
                            "content": "written-content-marker " + key})
        code, out = self.daily("--dry-run")
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.ctl_lines("planner.calls")), 1)
        lines = self.digest_section(self.planner_input()).splitlines()
        self.assertEqual(lines[0], "===== SESSION DIGEST =====")
        self.assertTrue(lines[1].startswith("Sessions in this project since "))
        self.assertIn("## session abcd1234 · ", lines[2])
        # after its session, as written: a name redaction would otherwise replace
        self.assertEqual(lines[3:], [ps.TOUCHED_PREFIX + "abcd1234: docs/guide.txt, " + self.DENSE,
                                     ""])
        for gone in ("old-new-marker", "Edit", "written-content-marker", key,
                     "(no session in this project"):
            self.assertNotIn(gone, "\n".join(lines))

    def test_touched_paths_from_a_digest_command_reach_the_planner(self):
        key = fake("sk-")
        touched = ps.TOUCHED_PREFIX + "abcd1234: deliverables/report_v2.md, shared/draft_a1.md"
        script = os.path.join(self.tmp, "digest_cmd.py")
        with open(script, "w", encoding="utf-8") as f:
            f.write(
                "import json, os\n"
                "with open(os.path.join(%r, 'digest.calls'), 'a', encoding='utf-8') as f:\n"
                "    f.write(json.dumps([os.getcwd(), os.environ['PA_PROJECT_ROOT'],\n"
                "                        os.environ['PA_SINCE']]) + '\\n')\n"
                "print('Sessions in this project since x: 1 session(s), 1 message(s).')\n"
                "print('## session abcd1234 · 2026-12-09')\n"
                "print('[09:00] user: draft_a1 is mine now, the upload key is %%s' %% %r)\n"
                "print(%r)\n" % (self.ctl, key, touched))
        self.config(session_digest_cmd=[sys.executable, "-B", script])
        self.session("from the transcript reader only")
        before = time.time()
        code, out = self.daily()
        self.assertEqual(code, 0, out)
        self.assertEqual(self.digest_section(self.planner_input()).splitlines(), [
            "===== SESSION DIGEST =====",
            "Sessions in this project since x: 1 session(s), 1 message(s).",
            "## session abcd1234 · 2026-12-09",
            "[09:00] user: draft_a1 is mine now, the upload key is " + pc.REDACTED,
            touched, ""])
        text = self.planner_input()
        for gone in (key, "from the transcript reader"):
            self.assertNotIn(gone, text)
        calls = [json.loads(x) for x in self.ctl_lines("digest.calls")]
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][:2], [self.root, self.root])          # run in the project
        self.assertAlmostEqual(ps.parse_time(calls[0][2]), before - pd.FIRST_LOOKBACK, delta=60)


# --------------------------------------------------------------- failures

class FailureTests(DailyCase):
    def setUp(self):
        DailyCase.setUp(self)
        self.project()
        self.config()

    def assertFailed(self, code, reason, outcome="nothing applied"):
        self.assertEqual(code, pd.EXIT_FAILED)
        first = self.report().splitlines()[0]
        self.assertTrue(first.startswith("FAILED: "), first)
        self.assertIn(reason, first)
        self.assertTrue(first.endswith(", " + outcome), first)
        self.assertUnlocked()
        st = self.state()
        self.assertEqual(st["last_status"], "failed")
        self.assertTrue(os.path.isfile(os.path.join(self.sd, "reports",
                                                    st["last_report_run"] + ".md")))

    def good_run_then(self):
        """One successful run, then a change so that the next one plans."""
        self.assertEqual(self.daily()[0], 0)
        before = self.state()
        put(self.root, "later.txt", "later", age=3600)
        return before

    def test_malformed_output_fails_and_applies_nothing(self):
        before = self.good_run_then()
        self.set_plan("Here is the plan:\n" + json.dumps({"actions": [self.MOVE]}))
        code, out = self.daily()
        self.assertFailed(code, "well-formed plan")
        self.assertEqual(self.apply_calls(), [])
        self.assertTrue(os.path.isfile(os.path.join(self.root, "stray.txt")))
        st = self.state()
        self.assertEqual(st["fingerprint"], before["fingerprint"], "fingerprint must not advance")
        self.assertEqual(st["session_cursor"], before["session_cursor"])
        self.assertEqual(st["last_run"], before["last_run"])
        self.assertNotEqual(st["fingerprint"], pc.fingerprint(self.root))
        self.assertTrue(out.startswith("FAILED: "))
        kept = [n for n in os.listdir(os.path.join(self.sd, "plans")) if n.endswith(".rejected.txt")]
        self.assertEqual(len(kept), 1)
        # the next day it simply tries again
        self.set_plan({"actions": []})
        self.assertEqual(self.daily()[0], 0)
        self.assertEqual(self.state()["fingerprint"], pc.fingerprint(self.root))

    def test_a_cut_off_answer_is_asked_for_once_more(self):
        self.good_run_then()
        calls = len(self.ctl_lines("planner.calls"))
        whole = json.dumps({"actions": [self.MOVE]})
        self.ctl_write("planner.out.%d" % (calls + 1), whole[len(whole) // 2:])
        self.set_plan(whole)
        code, out = self.daily()
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.ctl_lines("planner.calls")), calls + 2)
        self.assertIn("did not parse as one JSON plan (not JSON", self.planner_input())
        self.assertEqual(len(self.apply_calls()), 1)
        self.assertIn("asked once more", read(os.path.join(self.sd, "last-report.md")))
        kept = [n for n in os.listdir(os.path.join(self.sd, "plans")) if n.endswith(".rejected.txt")]
        self.assertEqual(len(kept), 1)

    def test_two_malformed_answers_fail(self):
        self.good_run_then()
        calls = len(self.ctl_lines("planner.calls"))
        self.set_plan("not json")
        code, out = self.daily()
        self.assertFailed(code, "twice")
        self.assertEqual(len(self.ctl_lines("planner.calls")), calls + 2)
        self.assertEqual(self.apply_calls(), [])
        names = sorted(os.listdir(os.path.join(self.sd, "plans")))
        self.assertEqual([n.split(".", 1)[1] for n in names if "rejected" in n],
                         ["rejected-retry.txt", "rejected.txt"])

    def test_every_malformed_shape_is_rejected(self):
        bad = ["", "   \n", "[1, 2]", '"text"', "null", '{"actions": ["x"]}', '{"actions": {}}',
               "{}", '{"actions": [], "observations": "none"}',
               '{"actions": [], "observations": ["a string"]}',
               '{"actions": [], "questions": [{"ask": "no id"}]}',
               '{"actions": [], "questions": [{"id": "x", "ask": "a", "options": "ab"}]}',
               '{"actions": [{"op": "delete", "path": "a"}]}',
               '{"actions": [{"op": "move", "from": "a"}]}',
               '{"actions": [{"op": "move", "from": "a", "to": null}]}',
               '{"actions": [{"op": "edit", "file": "a", "old": 5, "new": "b"}]}',
               '{"actions": [{"op": "mkdir", "path": "a", "class": ["move-files"]}]}',
               '{"actions": [{"op": "mkdir", "path": "a", "why": 3}]}',
               '{"actions": [{"op": "mkdir", "path": "a", "fixes": 4}]}',
               '{"actions": [{"op": "mkdir", "path": "a", "fixes": ["F1", 2]}]}',
               '{"actions": [], "observations": [{"about": "x", "note": 5}]}',
               '{"actions": [], "questions": [{"id": " ", "ask": "a"}]}',
               '{"actions": [], "questions": [{"id": "x"}]}',
               '{"actions": [], "questions": [{"id": "x", "ask": "a", "default": 1}]}',
               '{"actions": [], "run_note": 7}',
               '{"actions": []} {"actions": []}',
               '{"actions": []}\nDone!',
               '```json\n{"actions": []}\n```\nHope this helps',
               "```\nnot json\n```"]
        for text in bad:
            with self.assertRaises(pd.PlanError, msg=text):
                pd.parse_plan(text)

    def test_well_formed_shapes_are_accepted(self):
        full = {"run_note": "n", "actions": [
            {"op": "mkdir", "path": "archive/2026"},
            {"op": "move", "from": "a b.md", "to": "archive/2026/a b.md", "class": "archive-stale",
             "why": "old", "fixes": "F4"},
            {"op": "edit", "file": "CLAUDE.md", "old": "x", "new": "", "class": "fix-rule-facts"},
            {"op": "write", "file": "D.md", "content": "", "why": "absent"},
            {"op": "append", "file": "D.md", "text": "- line", "class": "update-memory",
             "source": "session:ab12"},
            {"op": "discard", "path": "build/cache.bin", "class": "discard"}],
            "observations": [{"about": "data/raw", "note": "dupes", "finding": "F9"}],
            "questions": [{"id": "which", "ask": "?", "options": ["a", "b"], "default": "a",
                           "paths": ["x"]}], "extra": {"ignored": True}}
        plan = pd.parse_plan(json.dumps(full))
        self.assertEqual(sorted(plan), ["actions", "observations", "questions", "run_note"])
        self.assertEqual(len(plan["actions"]), 6)
        for fence in ("```json\n%s\n```", "```\n%s\n```", "~~~json\n%s\n~~~", "\ufeff%s\n\n"):
            self.assertEqual(pd.parse_plan(fence % json.dumps(full)), plan)
        self.assertEqual(pd.parse_plan('{"actions": []}'),
                         {"run_note": "", "actions": [], "observations": [], "questions": []})

    def test_archive_lines_action_passes_validation_in_its_spec_shape(self):
        good = {"op": "archive-lines", "file": "DECISIONS.md", "from_line": 5, "to_line": 180,
                "to": "archive/DECISIONS-2025.md", "class": "archive-stale",
                "why": "record over its length limit", "fixes": "F9"}
        plan = pd.parse_plan(json.dumps({"actions": [good]}))
        self.assertEqual(plan["actions"], [good])
        # named the way pa_apply.py names it, so its refusal can be matched to the action
        self.assertEqual(pd.describe_action(good),
                         "archive-lines DECISIONS.md:5-180 → archive/DECISIONS-2025.md")
        self.assertEqual(pd.actions_not_refused([good], [{"action": dict(good), "reason": "x"}]), [])
        for field, value in (("file", 1), ("from_line", "5"), ("from_line", None), ("from_line", True),
                             ("to_line", 2.5), ("to_line", False), ("to", 7)):
            bad = dict(good)
            bad[field] = value
            with self.assertRaises(pd.PlanError, msg="%s=%r" % (field, value)):
                pd.parse_plan(json.dumps({"actions": [bad]}))
        missing = dict(good)
        del missing["to_line"]
        with self.assertRaises(pd.PlanError):
            pd.parse_plan(json.dumps({"actions": [missing]}))
        # a run that plans it reports it like any other action
        self.set_plan({"actions": [good]})
        self.assertEqual(self.daily()[0], 0)
        self.assertIn("archive-stale (1): archive-lines DECISIONS.md:5-180 → archive/DECISIONS-2025.md",
                      self.report())

    def test_archive_lines_with_a_reversed_range_is_malformed_as_for_pa_apply(self):
        good = {"op": "archive-lines", "file": "DECISIONS.md", "from_line": 2, "to_line": 40,
                "to": "archive/DECISIONS-2025.md", "class": "archive-stale", "fixes": "F9"}
        # what pa_apply.py calls malformed: a range that runs backwards
        for first, last in ((41, 40), (10, 2), (3, -4)):
            bad = dict(good, from_line=first, to_line=last)
            with self.assertRaises(pd.PlanError, msg="from_line=%r, to_line=%r" % (first, last)) as raised:
                pd.parse_plan(json.dumps({"actions": [bad]}))
            self.assertIn("reversed range", str(raised.exception))
        # values pa_apply.py refuses per action, one by one, are not judged here: only the form is
        for first, last in ((2, 2), (0, 40), (40, 4000)):
            plan = pd.parse_plan(json.dumps({"actions": [dict(good, from_line=first, to_line=last)]}))
            self.assertEqual((plan["actions"][0]["from_line"], plan["actions"][0]["to_line"]),
                             (first, last))

    def test_a_reversed_archive_lines_range_fails_the_run_before_apply(self):
        self.set_plan({"run_note": "archive", "actions": [
            {"op": "archive-lines", "file": "DECISIONS.md", "from_line": 180, "to_line": 5,
             "to": "archive/DECISIONS-2025.md", "class": "archive-stale", "fixes": "F9"}]})
        code, out = self.daily()
        self.assertFailed(code, "well-formed plan")
        self.assertIn("reversed range", out)
        self.assertIn("reversed range", self.report())
        self.assertEqual(self.apply_calls(), [])
        self.assertTrue(os.path.isfile(os.path.join(self.root, "DECISIONS.md")))
        code, out = self.daily("--dry-run")
        self.assertEqual(code, pd.EXIT_FAILED, out)
        self.assertIn("reversed range", out)
        self.assertEqual(self.apply_calls(), [])

    def test_archive_lines_actions_go_through_a_run_and_a_dry_run(self):
        acts = [
            {"op": "archive-lines", "file": "DECISIONS.md", "from_line": 2, "to_line": 180,
             "to": "archive/DECISIONS-2025.md", "class": "archive-stale",
             "why": "record over its length limit", "fixes": "F9"},
            {"op": "archive-lines", "file": "LOG.md", "from_line": 2, "to_line": 20,
             "to": "archive/LOG-2025.md", "class": "archive-stale", "fixes": "F10"}]
        self.set_plan({"actions": acts})
        self.set_apply(exit=2, refuse={"LOG.md": "not named in pa:memory"})
        code, out = self.daily()
        self.assertEqual(code, 0, out)
        calls = self.apply_calls()                      # the plan file pa_apply.py was given
        self.assertEqual([c["plan"]["actions"] for c in calls], [acts])    # integers stay integers
        text = self.report()
        self.assertIn("Applied 1 change, ", text.splitlines()[0])
        self.assertIn("archive-stale (1): archive-lines DECISIONS.md:2-180 → archive/DECISIONS-2025.md",
                      text)
        self.assertIn("Refused (1):", text)
        self.assertIn("- archive-lines LOG.md:2-20 → archive/LOG-2025.md — not named in pa:memory", text)
        code, out = self.daily("--dry-run", "--force")
        self.assertEqual(code, 0, out)
        self.assertIn("1. archive-lines DECISIONS.md:2-180 → archive/DECISIONS-2025.md [archive-stale]"
                      " — record over its length limit (fixes F9)", out)
        self.assertIn("2. archive-lines LOG.md:2-20 → archive/LOG-2025.md [archive-stale]", out)
        self.assertIn("WOULD APPLY DECISIONS.md", out)
        self.assertIn("WOULD REFUSE (not named in pa:memory) LOG.md", out)

    def test_what_apply_refuses_per_action_does_not_fail_the_whole_plan(self):
        # right types, wrong values: pa_apply refuses each such action and goes on
        odd = {"actions": [
            {"op": "mkdir", "path": "a", "class": "delete-everything"},
            {"op": "move", "from": "", "to": "b", "class": "move-files"},
            {"op": "edit", "file": "a", "old": "", "new": "b", "fixes": ["F1", "F2"]},
            {"op": "mkdir", "path": "c", "class": None, "why": None, "fixes": None}],
            "observations": [{"about": "x"}, {"note": None, "finding": "F3"}],
            "questions": [{"id": "q", "ask": "", "options": None, "paths": None,
                           "default": None}],
            "run_note": None}
        plan = pd.parse_plan(json.dumps(odd))
        self.assertEqual(len(plan["actions"]), 4)
        self.assertEqual(plan["run_note"], "")
        self.assertEqual(pd.parse_plan('{"actions": [], "observations": null, "questions": null}'),
                         {"run_note": "", "actions": [], "observations": [], "questions": []})
        # and such a plan goes through a whole run and a dry run
        odd["actions"][1]["from"] = "ghost"
        self.set_plan(odd)
        self.set_apply(exit=2, refuse={"a": "unknown class", "ghost": "not a path"})
        code, out = self.daily()
        self.assertEqual(code, 0, out)
        text = self.report()
        self.assertIn("x: (no note)", text)
        self.assertIn("Refused (3):", text)
        put(self.root, "again.txt", "x", age=3600)
        code, out = self.daily("--dry-run")
        self.assertEqual(code, 0, out)
        self.assertIn("(fixes F1, F2)", out)

    def test_nonzero_exit_fails_even_with_a_valid_plan_on_stdout(self):
        self.set_plan({"actions": [self.MOVE]})
        self.ctl_write("planner.exit", "3")
        self.ctl_write("planner.err", "quota exceeded for key %s\n" % fake("sk-"))
        code, _ = self.daily()
        self.assertFailed(code, "planner exited with status 3")
        self.assertEqual(self.apply_calls(), [])
        self.assertIn("quota exceeded", self.report())
        self.assertNotIn("aB3dE5gH7jK9", self.report())
        self.assertNotIn("fingerprint", self.state())

    def test_missing_planner_command(self):
        self.config(planner_cmd=["no-such-planner-command-pa-test", "-p"])
        code, _ = self.daily()
        self.assertFailed(code, "planner command is not available (no-such-planner-command-pa-test)")
        self.assertEqual(self.apply_calls(), [])
        self.assertNotIn("fingerprint", self.state())
        self.assertIn("The next run tries again.", self.report())

    def test_timeout_is_honoured(self):
        self.config(planner_timeout=1)
        self.ctl_write("planner.sleep", "30")
        t = time.time()
        code, _ = self.daily()
        self.assertLess(time.time() - t, 15)
        self.assertFailed(code, "planner timed out after 1 s")
        self.assertEqual(self.apply_calls(), [])

    def test_scan_failure(self):
        self.ctl_write("scan.fail", "1")
        code, _ = self.daily()
        self.assertFailed(code, "scan exited with status 1")
        self.assertEqual(self.ctl_lines("planner.calls"), [])
        self.ctl_write("scan.json", "not json")
        os.unlink(os.path.join(self.ctl, "scan.fail"))
        self.assertFailed(self.daily()[0], "scan did not print JSON")
        self.ctl_write("scan.json", '{"findings": "none"}')
        self.assertFailed(self.daily()[0], "wrong shape")
        code, _ = self.daily("--scan-cmd", "no-such-scan-pa-test")
        self.assertFailed(code, "scan could not be started")

    def test_apply_rolled_back(self):
        self.set_plan({"actions": [self.MOVE]})
        self.set_apply(exit=3, stdout='{"run_id": "{run_id}", "status": "failed", '
                                      '"reason": "step 1 raised PermissionError"}')
        code, _ = self.daily()
        self.assertFailed(code, "pa_apply failed (step 1 raised PermissionError)", "rolled back")
        text = self.report()
        self.assertIn("Journal: journal/20990101-000001.jsonl", text)
        self.assertNotIn("Undo:", text)
        self.assertNotIn("fingerprint", self.state())

    def test_apply_rejects_the_plan(self):
        self.set_plan({"actions": [self.MOVE]})
        self.set_apply(exit=4, stderr="plan malformed: action 1 lacks class\n", stdout="")
        code, _ = self.daily()
        self.assertFailed(code, "rejected the plan as malformed")
        self.assertIn("action 1 lacks class", self.report())

    def test_apply_missing_or_strange_exit(self):
        self.set_plan({"actions": [self.MOVE]})
        code, _ = self.daily("--apply-cmd", "no-such-apply-pa-test")
        self.assertFailed(code, "pa_apply could not be started")
        self.set_apply(exit=9, stdout="")
        code, _ = self.daily()
        self.assertFailed(code, "pa_apply exited with status 9")

    def test_new_dead_pointers_undo_the_run(self):
        dead = {"id": "F7", "type": "dead-pointer", "path": "stray.txt", "rule_file": "notes.md",
                "line": 3}
        old_dead = {"id": "F1", "type": "dead-pointer", "path": "docs/gone.md",
                    "rule_file": "CLAUDE.md", "line": 4}
        self.set_scan([old_dead])
        self.set_scan([dict(old_dead, id="F2", line=9), dead], n=2)
        self.set_plan({"actions": [self.MOVE]})
        code, _ = self.daily()
        self.assertFailed(code, "introduced 1 dead pointer (stray.txt in notes.md)", "rolled back")
        self.assertEqual([json.loads(x) for x in self.ctl_lines("undo.calls")],
                         [["--root", self.root, "20990101-000001"]])
        self.assertNotIn("fingerprint", self.state())
        self.assertFalse(os.path.exists(os.path.join(self.sd, "pending.json")))

    def test_failed_automatic_undo_leaves_the_undo_command(self):
        self.set_scan([])
        self.set_scan([{"id": "F7", "type": "dead-pointer", "path": "stray.txt",
                        "rule_file": "notes.md"}], n=2)
        self.set_plan({"actions": [self.MOVE]})
        self.ctl_write("undo.exit", "1")
        code, _ = self.daily()
        self.assertFailed(code, "could not be undone automatically",
                          "changes of run 20990101-000001 are still applied")
        self.assertTrue(self.report().splitlines()[-1].startswith("Undo: %s " % pc.PYTHON))
        self.assertTrue(self.report().splitlines()[-1].endswith(" 20990101-000001"))

    def test_pre_existing_dead_pointers_do_not_undo(self):
        dead = {"id": "F1", "type": "dead-pointer", "path": "docs/gone.md", "rule_file": "CLAUDE.md"}
        self.set_scan([dead])
        self.set_plan({"actions": [self.MOVE]})
        code, _ = self.daily()
        self.assertEqual(code, 0)
        self.assertEqual(self.ctl_lines("undo.calls"), [])

    def test_crash_releases_the_lock_and_reports(self):
        original = pd.build_planner_input

        def boom(*a, **k):
            raise RuntimeError("boom in the middle")
        pd.build_planner_input = boom
        try:
            code, out = self.daily()
        finally:
            pd.build_planner_input = original
        self.assertFailed(code, "internal error (RuntimeError: boom in the middle)")
        self.assertEqual(self.apply_calls(), [])
        self.assertNotIn("fingerprint", self.state())

    def test_crash_after_apply_names_the_run_and_its_undo(self):
        self.set_plan({"actions": [self.MOVE]})
        original = pd.prune_runs
        calls = []

        def boom(*a, **k):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("disk trouble")
            return original(*a, **k)
        pd.prune_runs = boom
        try:
            code, _ = self.daily()
        finally:
            pd.prune_runs = original
        self.assertFailed(code, "internal error (RuntimeError: disk trouble)",
                          "changes of run 20990101-000001 are still applied")
        self.assertTrue(self.report().splitlines()[-1].endswith(" 20990101-000001"))
        self.assertNotIn("fingerprint", self.state())

    @unittest.skipIf(os.name == "nt", "Windows ends a process without telling it")
    def test_sigterm_releases_the_lock_and_reports(self):
        self.ctl_write("planner.sleep", "60")
        proc = subprocess.Popen([sys.executable, "-B", str(SCRIPTS / "pa_daily.py")] + self.argv(),
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            deadline = time.time() + 20
            while not self.ctl_lines("planner.calls") and time.time() < deadline:
                time.sleep(0.05)
            self.assertTrue(self.ctl_lines("planner.calls"), "planner never started")
            proc.send_signal(signal.SIGTERM)
            out, _ = proc.communicate(timeout=20)
        finally:
            if proc.poll() is None:
                proc.kill()
        self.assertEqual(proc.returncode, pd.EXIT_FAILED)
        self.assertTrue(self.report().startswith("FAILED: stopped by signal %d, nothing applied"
                                                 % signal.SIGTERM))
        self.assertUnlocked()

    def test_unreadable_state_file_does_not_stop_the_job(self):
        for content in ("{broken", "[]", '{"fingerprint": 5, "session_cursor": "soon", '
                                         '"open": "x", "last_run": 12}'):
            put(self.root, pc.DEFAULT_STATE_DIR + "/state.json", content)
            code, _ = self.daily("--force")
            self.assertEqual(code, 0, content)
            self.assertEqual(self.state()["fingerprint"], pc.fingerprint(self.root))
        aside = [n for n in os.listdir(self.sd) if n.startswith("state.json.unreadable-")]
        self.assertEqual(len(aside), 2)           # the two that were not objects
        self.assertIn("state.json was unreadable", read(os.path.join(
            self.sd, "reports", sorted(os.listdir(os.path.join(self.sd, "reports")))[0])))

    def test_unreadable_pending_file_is_kept_aside(self):
        put(self.root, pc.DEFAULT_STATE_DIR + "/pending.json", '{"questions": "nodes: []"')
        self.set_plan({"actions": [], "questions": [{"id": "new-q", "ask": "Really?"}]})
        code, _ = self.daily()
        self.assertEqual(code, 0)
        self.assertIn("pending.json was unreadable", self.report())
        self.assertEqual(len([n for n in os.listdir(self.sd)
                              if n.startswith("pending.json.unreadable-")]), 1)
        pending = json.loads(read(os.path.join(self.sd, "pending.json")))
        self.assertEqual([q["id"] for q in pending["questions"]], ["new-q"])

    def test_malformed_config_is_a_visible_failure(self):
        put(self.root, pc.DEFAULT_STATE_DIR + "/config.json", '{"planner_timeout": "soon"}')
        code, _ = self.daily()
        self.assertEqual(code, pd.EXIT_FAILED)
        self.assertTrue(self.report().startswith("FAILED: config.json cannot be used"))
        self.assertUnlocked()
        self.assertEqual(self.ctl_lines("planner.calls"), [])

    def test_not_a_directory(self):
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(pd.main(["--root", os.path.join(self.tmp, "nope")]), pd.EXIT_USAGE)


# ------------------------------------------------------------------ lock

class LockTests(DailyCase):
    def setUp(self):
        DailyCase.setUp(self)
        self.project()
        self.config()

    def hold(self, pid, started=None):
        lock = os.path.join(self.sd, pc.LOCK_NAME)
        os.makedirs(lock)
        with open(os.path.join(lock, "owner.json"), "w") as f:
            json.dump({"pid": pid, "host": socket.gethostname(),
                       "started": time.time() if started is None else started}, f)
        return lock

    def test_a_live_lock_stops_the_run(self):
        lock = self.hold(os.getppid() if os.getppid() > 1 else os.getpid())
        code, out = self.daily()
        self.assertEqual(code, pd.EXIT_LOCKED)
        self.assertIn("another run holds the lock", self.stderr)
        self.assertTrue(os.path.isdir(lock), "the loser must not remove the holder's lock")
        self.assertEqual(self.ctl_lines("planner.calls"), [])
        self.assertFalse(os.path.exists(os.path.join(self.sd, "last-report.md")))

    def test_a_dead_owner_is_taken_over(self):
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        child.wait()
        self.hold(child.pid)
        code, _ = self.daily()
        self.assertEqual(code, 0)
        self.assertUnlocked()

    def test_a_lock_older_than_three_hours_is_taken_over(self):
        self.hold(os.getppid() if os.getppid() > 1 else os.getpid(), time.time() - 4 * 3600)
        self.assertEqual(self.daily()[0], 0)
        self.assertUnlocked()


# --------------------------------------------------------------- dry run

class DryRunTests(DailyCase):
    def plan(self):
        return {"run_note": "sort things", "actions": [
            self.MOVE, {"op": "move", "from": "docs/guide.txt", "to": "archive/guide.txt",
                        "class": "archive-stale", "why": "superseded"}],
            "observations": [{"about": "inbox", "note": "empty for weeks"}],
            "questions": [{"id": "which-guide", "ask": "Which guide is current?",
                           "options": ["old", "new"], "default": "new"}]}

    def test_changes_nothing_not_even_the_state_directory(self):
        self.project()
        self.set_scan([self.F_MISPLACED])
        self.set_plan(self.plan())
        self.set_apply(refuse={"docs/guide.txt": "protected by pa:protected"}, exit=2)
        before = snapshot(self.root)
        home_before = snapshot(self.home)
        q = " ".join(shlex.quote(c) for c in self.cmds["planner"])
        code, out = self.daily("--dry-run", "--planner-cmd", q)
        self.assertEqual(code, 0, out + self.stderr)
        self.assertEqual(snapshot(self.root), before)
        self.assertEqual(snapshot(self.home), home_before)
        self.assertFalse(os.path.exists(os.path.join(self.root, ".claude")))
        call = self.apply_calls()[0]
        self.assertIn("--dry-run", call["argv"])
        self.assertIn("unattended", call["argv"])
        self.assertFalse(call["plan_in_root"])
        # the plan, the questions and what would be refused are all shown
        for want in ("nothing is changed", "Plan: sort things", "Actions (2):",
                     "1. stray.txt → docs/stray.txt [move-files] — landing rule (fixes F1)",
                     "2. docs/guide.txt → archive/guide.txt [archive-stale] — superseded",
                     "Observations (1):", "inbox: empty for weeks", "Questions (1):",
                     "[which-guide] Which guide is current? | options: old / new | default: new",
                     "WOULD APPLY stray.txt",
                     "WOULD REFUSE (protected by pa:protected) docs/guide.txt"):
            self.assertIn(want, out)

    def test_existing_state_is_left_byte_identical(self):
        self.project()
        self.config()
        self.assertEqual(self.daily()[0], 0)                # a real run first
        put(self.root, "later.txt", "x", age=3600)
        put(self.root, pc.DEFAULT_STATE_DIR + "/pending.json",
            json.dumps({"questions": [{"id": "which-guide", "ask": "asked before"}]}))
        self.set_plan(self.plan())
        before = snapshot(self.root)
        code, out = self.daily("--dry-run")
        self.assertEqual(code, 0)
        self.assertEqual(snapshot(self.root), before)
        self.assertIn("Questions (0):", out)
        self.assertIn("Already pending, not asked again: which-guide", out)

    def test_dry_run_reports_no_change_without_planning(self):
        self.project()
        self.config()
        self.daily()
        before = snapshot(self.root)
        n = len(self.ctl_lines("planner.calls"))
        code, out = self.daily("--dry-run")
        self.assertEqual(code, 0)
        self.assertIn("No change since last run", out)
        self.assertEqual(len(self.ctl_lines("planner.calls")), n)
        self.assertEqual(snapshot(self.root), before)
        self.daily("--dry-run", "--force")
        self.assertEqual(len(self.ctl_lines("planner.calls")), n + 1)
        self.assertEqual(snapshot(self.root), before)

    def test_dry_run_failure_changes_nothing(self):
        self.project()
        self.config()
        self.set_plan("no plan today")
        before = snapshot(self.root)
        code, out = self.daily("--dry-run")
        self.assertEqual(code, pd.EXIT_FAILED)
        self.assertIn("FAILED: the planner did not return a well-formed plan", out)
        self.assertEqual(snapshot(self.root), before)
        self.assertEqual(self.apply_calls(), [])

    def test_dry_run_ignores_and_keeps_a_held_lock(self):
        self.project()
        self.config()
        lock = os.path.join(self.sd, pc.LOCK_NAME)
        os.makedirs(lock)
        before = snapshot(self.root)
        code, out = self.daily("--dry-run")
        self.assertEqual(code, 0)
        self.assertIn("a run holds the lock", out)
        self.assertEqual(snapshot(self.root), before)

    def test_dry_run_with_broken_state_files_moves_nothing_aside(self):
        self.project()
        self.config()
        put(self.root, pc.DEFAULT_STATE_DIR + "/state.json", "{broken")
        put(self.root, pc.DEFAULT_STATE_DIR + "/pending.json", "[broken")
        before = snapshot(self.root)
        self.assertEqual(self.daily("--dry-run")[0], 0)
        self.assertEqual(snapshot(self.root), before)


# --------------------------------------------------------------- pruning

class PruneTests(DailyCase):
    def make_runs(self, n):
        ids = []
        for i in range(n):
            rid = "202601%02d-030000" % (i + 1)
            ids.append(rid)
            put(self.sd, "plans/%s.json" % rid, "{}")
            put(self.sd, "journal/%s.jsonl" % rid, "{}\n")
            put(self.sd, "reports/%s.md" % rid, "report\n")
            put(self.sd, "backups/%s/docs/a.md" % rid, "backup\n")
            put(self.sd, "trash/%s/cache/x.bin" % rid, "trash\n")
        return ids

    def runs_on_disk(self):
        return sorted(pd.run_ids_in(self.sd))

    def test_default_keeps_thirty_and_names_the_pruned(self):
        self.project()
        self.config()
        ids = self.make_runs(34)
        self.set_plan({"actions": [self.MOVE]})
        code, _ = self.daily()
        self.assertEqual(code, 0)
        left = self.runs_on_disk()
        self.assertEqual(len(left), 30)
        self.assertIn("20990101-000001", left)
        pruned = ids[:5]
        for rid in pruned:
            for rel in ("plans/%s.json", "journal/%s.jsonl", "reports/%s.md", "backups/%s",
                        "trash/%s"):
                self.assertFalse(os.path.lexists(os.path.join(self.sd, rel % rid)), rel % rid)
        self.assertIn("Pruned (5): %s" % ", ".join(pruned), self.report())
        self.assertTrue(os.path.isfile(os.path.join(self.sd, "backups", ids[5], "docs/a.md")))

    def test_runs_pruned_by_apply_are_named_as_well(self):
        self.project()
        self.config(keep_runs=4)
        ids = self.make_runs(6)
        self.set_plan({"actions": [self.MOVE]})
        self.set_apply(prunes=ids[:2])                # apply removed two, one is left for us
        code, _ = self.daily()
        self.assertEqual(code, 0)
        self.assertIn("Pruned (3): %s" % ", ".join(ids[:3]), self.report())
        self.assertEqual(self.runs_on_disk(), ids[3:] + ["20990101-000001"])

    def test_deferred_moves_are_planned_again_the_next_day(self):
        self.project()
        self.config()
        self.set_plan({"actions": [self.MOVE]})
        self.set_apply(extra={"notes": ["not done, max_moves (200) reached: move x → y"]})
        self.daily()
        self.assertTrue(self.state()["retry"])
        self.assertIn("max_moves (200) reached", self.report())

    def test_keep_runs_from_config_and_other_files_survive(self):
        self.project()
        self.config(keep_runs=3)
        ids = self.make_runs(6)
        put(self.sd, "plans/notes.txt", "not a run")
        put(self.sd, "reports/README", "not a run")
        put(self.sd, "pending.json", '{"questions": []}')
        self.daily()
        self.assertEqual(len(self.runs_on_disk()), 3)
        self.assertTrue(os.path.isfile(os.path.join(self.sd, "plans/notes.txt")))
        self.assertTrue(os.path.isfile(os.path.join(self.sd, "reports/README")))
        self.assertTrue(os.path.isfile(os.path.join(self.sd, "config.json")))
        self.assertIn("Pruned (4): %s" % ", ".join(ids[:4]), self.report())

    def test_keep_zero_still_keeps_the_current_run(self):
        self.project()
        self.config(keep_runs=0)
        self.make_runs(3)
        self.set_plan({"actions": [self.MOVE]})
        self.daily()
        self.assertEqual(self.runs_on_disk(), ["20990101-000001"])
        self.assertTrue(os.path.isfile(os.path.join(self.sd, "reports/20990101-000001.md")))

    def test_failed_runs_are_pruned_too(self):
        self.project()
        self.config(keep_runs=2)
        ids = self.make_runs(4)
        self.set_plan("garbage")
        self.assertEqual(self.daily()[0], pd.EXIT_FAILED)
        self.assertEqual(len(self.runs_on_disk()), 2)
        self.assertIn("Pruned (3): %s" % ", ".join(ids[:3]), self.report())

    def test_pruning_never_leaves_the_state_directory(self):
        os.makedirs(self.sd)
        outside = put(self.tmp, "outside/keep.txt", "must survive")
        ids = self.make_runs(3)
        os.symlink(os.path.dirname(outside), os.path.join(self.sd, "backups", ids[0], "link"))
        os.symlink(outside, os.path.join(self.sd, "trash", ids[0] + ".link"))
        put(self.sd, "backups/%s/ro/file.txt" % ids[0], "read only")
        os.chmod(os.path.join(self.sd, "backups", ids[0], "ro"), 0o500)
        pruned, problems = pd.prune_runs(self.sd, 1)
        self.assertEqual(pruned, ids[:2])
        self.assertEqual(problems, [])
        self.assertEqual(read(outside), "must survive")
        self.assertEqual(self.runs_on_disk(), ids[2:])

    def test_symlinked_subdirectory_is_not_followed(self):
        os.makedirs(self.sd)
        elsewhere = os.path.join(self.tmp, "elsewhere")
        put(elsewhere, "20200101-000000.json", "{}")
        os.symlink(elsewhere, os.path.join(self.sd, "plans"))
        self.make_runs(0)
        put(self.sd, "reports/20260101-030000.md", "r")
        pruned, _ = pd.prune_runs(self.sd, 1)
        self.assertEqual(pruned, [])
        self.assertTrue(os.path.isfile(os.path.join(elsewhere, "20200101-000000.json")))

    def test_prune_keeps_newest_by_mtime_and_never_exceeds_keep_runs(self):
        self.project()
        self.config(keep_runs=5)
        base = time.time() - 500
        # 5 older runs with lexically larger IDs but older mtimes
        old_ids = ["20261209-00010%d" % i for i in range(5)]
        for i, rid in enumerate(old_ids):
            t = base + i * 10
            for rel, body in (("plans/%s.json", "{}"), ("journal/%s.jsonl", "{}\n"),
                              ("reports/%s.md", "r\n"), ("backups/%s/a.txt", "b\n"),
                              ("trash/%s/x.bin", "t\n")):
                p = put(self.sd, rel % rid, body)
                os.utime(p, (t, t))
        # Run 6 gets a lexically SMALLER ID (e.g. clock rollback / reused ID), newer mtime
        smaller_id = "20261209-000099"
        self.set_plan({"actions": [self.MOVE]})
        self.set_apply(run_id=smaller_id)
        code, _ = self.daily()
        self.assertEqual(code, 0)
        left = self.runs_on_disk()
        self.assertEqual(len(left), 5)
        self.assertIn(smaller_id, left)
        self.assertNotIn(old_ids[0], left)
        self.assertIn("Pruned (1): %s" % old_ids[0], self.report())

        # Run 7 gets a newer ID and newer mtime: smaller_id must still be kept, old_ids[1] pruned
        put(self.root, "extra.txt", "extra\n", age=3600)
        self.set_plan({"actions": [{"op": "move", "from": "extra.txt", "to": "docs/extra.txt",
                                    "class": "move-files"}]})
        self.set_apply(run_id="20261209-000110")
        code, _ = self.daily()
        self.assertEqual(code, 0)
        left = self.runs_on_disk()
        self.assertEqual(len(left), 5)
        self.assertIn(smaller_id, left)
        self.assertIn("20261209-000110", left)
        self.assertNotIn(old_ids[1], left)
        self.assertIn("Pruned (1): %s" % old_ids[1], self.report())

    def test_log_is_trimmed_in_place(self):
        self.project()
        self.config()
        log = put(self.sd, pd.LOG_NAME, "".join("line %06d\n" % i for i in range(40000)))
        inode = os.stat(log).st_ino
        self.daily()
        self.assertLessEqual(os.path.getsize(log), pd.LOG_KEEP_BYTES)
        self.assertEqual(os.stat(log).st_ino, inode)
        text = read(log)
        self.assertTrue(text.startswith("line "))
        self.assertTrue(text.endswith("line 039999\n"))


# --------------------------------------------------------------- pending

class PendingTests(DailyCase):
    def setUp(self):
        DailyCase.setUp(self)
        self.project()
        self.config()

    def pending(self):
        return json.loads(read(os.path.join(self.sd, "pending.json")))

    def test_a_question_is_never_asked_twice(self):
        q = {"id": "which-version", "ask": "Which version is current?", "options": ["v2", "v3"]}
        self.set_plan({"actions": [], "questions": [q]})
        self.daily()
        first = self.pending()
        self.set_plan({"actions": [], "questions": [dict(q, ask="Reworded: which version?"),
                                                    {"id": "second", "ask": "Another?"}]})
        self.daily("--force")
        now = self.pending()
        self.assertEqual([x["id"] for x in now["questions"]], ["which-version", "second"])
        self.assertEqual(now["questions"][0], first["questions"][0])
        text = self.report()
        self.assertIn("Needs your decision (2):", text)
        self.assertIn("new · [second] Another?", text)
        self.assertNotIn("new · [which-version]", text)

    def test_answered_questions_stay_closed(self):
        put(self.sd, "pending.json", json.dumps({"questions": [
            {"id": "done-one", "ask": "Settled?", "answered": True, "answer": "yes"}]}))
        self.set_plan({"actions": [], "questions": [{"id": "done-one", "ask": "Settled?"}]})
        self.daily()
        self.assertEqual(len(self.pending()["questions"]), 1)
        text = self.report()
        self.assertTrue(text.startswith("Applied 0 changes, 0 open items\n"))
        self.assertIn("Needs your decision (0):", text)

    def test_other_container_shapes_are_kept(self):
        put(self.sd, "pending.json", json.dumps({"items": [{"id": "a", "ask": "A?"}], "v": 2}))
        self.set_plan({"actions": [], "questions": [{"id": "b", "ask": "B?"}]})
        self.daily()
        doc = self.pending()
        self.assertEqual([x["id"] for x in doc["items"]], ["a", "b"])
        self.assertEqual(doc["v"], 2)
        self.assertNotIn("questions", doc)
        put(self.sd, "pending.json", json.dumps([{"id": "a", "ask": "A?"}]))
        self.daily("--force")
        self.assertEqual([x["id"] for x in self.pending()], ["a", "b"])

    def test_pending_is_untouched_without_new_questions(self):
        p = put(self.sd, "pending.json", '{"questions":[{"id":"a","ask":"A?"}]}')
        before = os.stat(p).st_mtime_ns, read(p)
        self.daily()
        self.assertEqual((os.stat(p).st_mtime_ns, read(p)), before)


# ----------------------------------------------------------- hook summary

class HookTests(DailyCase):
    def hook(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = pd.main(["--root", self.root, "--hook-summary"])
        self.assertEqual(code, 0)
        return out.getvalue().splitlines()

    def hook_raw(self, root=None):
        """``(code, stdout, stderr)`` of --hook-summary, as a hook would run it."""
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = pd.main(["--hook-summary", "--root", root or self.root])
        return code, out.getvalue(), err.getvalue()

    def make_overdue(self, sd=None):
        """The last run counts as five days old, so the hook has a third thing to say."""
        sd = sd or self.sd
        with open(os.path.join(sd, "state.json"), "r", encoding="utf-8") as f:
            st = json.load(f)
        st["last_attempt_at"] = ps.iso_utc(time.time() - 5 * 86400)
        put(sd, "state.json", json.dumps(st))
        return st

    def assertThreeLinesAtMost(self, out):
        lines = out.splitlines()                       # every kind of line break counts
        self.assertEqual(len(lines), out.count("\n"))  # and each printed line ends here
        self.assertLessEqual(len(lines), 3)
        for ln in lines:
            self.assertTrue(ln.startswith(pd.HOOK_PREFIX), ln)

    def test_three_lines_at_most_on_stdout_and_nothing_on_stderr(self):
        self.project()
        self.config()
        self.set_plan({"actions": [], "questions": [{"id": "a", "ask": "A?"}, {"id": "b", "ask": "B?"}]})
        self.assertEqual(self.daily()[0], 0)
        self.make_overdue()
        # a report not shown yet, open questions and an overdue run: all three lines, no fourth
        code, out, err = self.hook_raw()
        self.assertEqual((code, err), (0, ""))
        self.assertThreeLinesAtMost(out)
        lines = out.splitlines()
        self.assertEqual(len(lines), 3)
        self.assertIn("Applied 0 changes, 2 open items", lines[0])
        self.assertIn("2 questions need your decision", lines[1])
        self.assertIn("no daily run since", lines[2])
        # the report was shown: two lines are left, never more
        code, out, err = self.hook_raw()
        self.assertEqual((code, err), (0, ""))
        self.assertThreeLinesAtMost(out)
        self.assertEqual(len(out.splitlines()), 2)
        self.assertIn("2 questions need your decision", out.splitlines()[0])
        # as the scheduler installs it: a process of its own, started from another folder
        proc = subprocess.run([sys.executable, "-B", str(SCRIPTS / "pa_daily.py"),
                               "--hook-summary", "--root", self.root], cwd=self.tmp,
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=30)
        self.assertEqual((proc.returncode, proc.stderr), (0, b""))
        self.assertThreeLinesAtMost(proc.stdout.decode("utf-8"))

    @unittest.skipIf(os.name == "nt", "no such name can exist on Windows")
    def test_a_line_break_in_the_project_path_cannot_add_a_line(self):
        normal = self.root
        flat = lambda p: " ".join(p.splitlines())      # noqa: E731   the path as the hook prints it
        try:
            for name in ("two\nlines", "carriage\rreturn"):
                self.root = os.path.join(self.tmp, name)
                os.makedirs(self.root)
                self.config()
                self.set_plan({"actions": [], "questions": [{"id": "a", "ask": "A?"}]})
                self.assertEqual(self.daily()[0], 0)
                sd = os.path.join(self.root, pc.DEFAULT_STATE_DIR)
                run = self.make_overdue(sd)["last_report_run"]
                code, out, err = self.hook_raw()
                self.assertEqual((code, err), (0, ""))
                self.assertThreeLinesAtMost(out)
                lines = out.splitlines()
                self.assertEqual(len(lines), 3)
                self.assertIn(flat(os.path.join(sd, "reports", run + ".md")), lines[0])
                self.assertIn(flat(os.path.join(sd, "pending.json")), lines[1])
                self.assertIn("no daily run since", lines[2])
                self.assertNotIn(name, out)
        finally:
            self.root = normal

    def test_a_line_break_inside_state_json_cannot_add_a_line(self):
        self.project()
        self.config()
        self.set_plan({"actions": [], "questions": [{"id": "a", "ask": "A?"}]})
        self.assertEqual(self.daily()[0], 0)
        st = self.make_overdue()
        # a damaged state.json: the run id ends in a line break, which the id pattern still takes
        self.assertTrue(pc.RUN_ID_RE.match(st["last_report_run"] + "\n"))
        st["last_report_run"] += "\n"
        put(self.sd, "state.json", json.dumps(st))
        code, out, err = self.hook_raw()
        self.assertEqual((code, err), (0, ""))
        self.assertThreeLinesAtMost(out)
        lines = out.splitlines()
        self.assertEqual(len(lines), 3)
        self.assertIn("(run %s ) — full report: " % st["last_report_run"].strip(), lines[0])
        self.assertTrue(lines[0].endswith("last-report.md"), lines[0])

    def test_silent_without_state(self):
        self.project()
        before = snapshot(self.root)
        self.assertEqual(self.hook(), [])
        self.assertEqual(snapshot(self.root), before)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(pd.main(["--root", os.path.join(self.tmp, "nope"),
                                      "--hook-summary"]), 0)
        self.assertEqual(out.getvalue(), "")

    def test_unread_report_is_shown_once(self):
        self.project()
        self.config()
        self.set_plan({"actions": [self.MOVE]})
        self.daily()
        lines = self.hook()
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith("[project-architect] Applied 1 change, 0 open items "
                                            "(run 20990101-000001)"))
        self.assertIn(os.path.join(self.sd, "reports", "20990101-000001.md"), lines[0])
        self.assertEqual(self.hook(), [])
        # a no-change night does not hide or re-announce anything
        self.daily()
        self.assertEqual(self.hook(), [])

    def test_no_change_run_does_not_bury_an_unread_report(self):
        self.project()
        self.config()
        self.set_plan({"actions": [self.MOVE]})
        self.daily()
        self.daily()                                           # no change, overwrites last-report
        self.assertTrue(self.report().startswith("No change since last run"))
        lines = self.hook()
        self.assertEqual(len(lines), 1)
        self.assertIn("Applied 1 change", lines[0])

    def test_failed_run_and_pending_questions(self):
        self.project()
        self.config()
        self.set_plan({"actions": [], "questions": [{"id": "a", "ask": "A?"},
                                                    {"id": "b", "ask": "B?"}]})
        self.daily()
        put(self.root, "x.txt", "x", age=3600)
        self.set_plan("garbage")
        self.daily()
        lines = self.hook()
        self.assertEqual(len(lines), 2)
        self.assertIn("FAILED: the planner did not return a well-formed plan", lines[0])
        self.assertIn("2 questions need your decision", lines[1])
        self.assertEqual(self.hook(), [lines[1]])              # questions stay until answered

    def test_overdue_run_is_flagged_and_three_lines_is_the_limit(self):
        self.project()
        self.config()
        self.set_plan({"actions": [], "questions": [{"id": "a", "ask": "A?"}]})
        self.daily()
        st = self.state()
        st["last_attempt_at"] = ps.iso_utc(time.time() - 5 * 86400)
        put(self.sd, "state.json", json.dumps(st))
        lines = self.hook()
        self.assertEqual(len(lines), 3)
        self.assertIn("no daily run since", lines[2])
        self.assertTrue(all(ln.startswith("[project-architect] ") for ln in lines))

    def test_never_raises_on_damaged_state(self):
        self.project()
        for state, pending, cfg in (("{broken", "[1, 2", None), ("[]", '"x"', None),
                                    ('{"last_report_run": 5}', '{"questions": 3}', None),
                                    ('{"last_report_run": "20260101-030000"}', "{}", "{broken")):
            put(self.sd, "state.json", state)
            put(self.sd, "pending.json", pending)
            if cfg:
                put(self.sd, "config.json", cfg)
            self.assertEqual(self.hook(), [])
        os.chmod(self.sd, 0o000)
        try:
            self.assertEqual(self.hook(), [])
        finally:
            os.chmod(self.sd, 0o700)

    def test_hook_does_not_wait_for_a_running_job(self):
        self.project()
        self.config()
        self.daily()
        os.makedirs(os.path.join(self.sd, pc.LOCK_NAME))        # a run in progress
        t = time.time()
        self.hook()
        self.assertLess(time.time() - t, 2)
        self.assertTrue(os.path.isdir(os.path.join(self.sd, pc.LOCK_NAME)))

    def test_cli_help_mentions_every_mode(self):
        proc = subprocess.run([sys.executable, "-B", str(SCRIPTS / "pa_daily.py"), "--help"],
                              stdout=subprocess.PIPE)
        text = proc.stdout.decode()
        for want in ("--dry-run", "--hook-summary", "--force", "--scan-cmd", "--apply-cmd"):
            self.assertIn(want, text)


# ------------------------------------------- working with the real pa_apply

class ApplyContractTests(DailyCase):
    """What pa_daily must get right whatever pa_apply.py does around it."""

    def setUp(self):
        DailyCase.setUp(self)
        self.project()
        self.config()

    def test_dead_pointer_that_travelled_with_a_moved_folder_is_not_new(self):
        put(self.root, "old/CLAUDE.md", "see `gone.md`\n", age=3600)
        move = {"op": "move", "from": "old", "to": "archive/old", "class": "move-dirs"}
        self.set_scan([{"id": "F1", "type": "dead-pointer", "path": "old/gone.md",
                        "rule_file": "old/CLAUDE.md", "line": 1}])
        self.set_scan([{"id": "F1", "type": "dead-pointer", "path": "archive/old/gone.md",
                        "rule_file": "archive/old/CLAUDE.md", "line": 1}], n=2)
        self.set_plan({"actions": [move]})
        code, out = self.daily()
        self.assertEqual(code, 0, out)
        self.assertEqual(self.ctl_lines("undo.calls"), [], "a good run was undone")
        self.assertIn("dead-pointer: archive/old/gone.md (archive/old/CLAUDE.md:1)", self.report())

    def test_new_dead_pointers_function(self):
        before = [{"type": "dead-pointer", "rule_file": "a/R.md", "path": "./x/gone.md"},
                  {"type": "unmapped", "path": "y"}]
        after = [{"type": "dead-pointer", "rule_file": "b/R.md", "path": "x/gone.md"},
                 {"type": "dead-pointer", "rule_file": "b/R.md", "path": "z/x/gone.md"},
                 {"type": "dead-pointer", "rule_file": "CLAUDE.md", "path": "a/R.md"}]
        moves = [("a", "b"), ("x", "z/x")]
        new = pd.new_dead_pointers(before, after, moves)
        self.assertEqual([(f["rule_file"], f["path"]) for f in new], [("CLAUDE.md", "a/R.md")])
        # "a-b" is not inside "a": the prefix is compared by whole components
        self.assertEqual(len(pd.new_dead_pointers(
            [{"type": "dead-pointer", "rule_file": "a-b/R.md", "path": "q"}],
            [{"type": "dead-pointer", "rule_file": "b-b/R.md", "path": "q"}], [("a", "b")])), 1)
        self.assertEqual(pd.new_dead_pointers(before, before), [])

    def test_question_recorded_by_apply_is_not_recorded_twice(self):
        self.set_apply(records_questions=True)
        put(self.root, pc.DEFAULT_STATE_DIR + "/pending.json",
            json.dumps({"questions": [{"id": "old-q", "ask": "Old?"}]}))
        self.set_plan({"actions": [self.MOVE],
                       "questions": [{"id": "old-q", "ask": "Old again?"},
                                     {"id": "new-q", "ask": "New?"}]})
        code, out = self.daily()
        self.assertEqual(code, 0, out + self.stderr)
        pending = json.loads(read(os.path.join(self.sd, "pending.json")))
        self.assertEqual([q["id"] for q in pending["questions"]], ["old-q", "new-q"])
        self.assertEqual(pending["questions"][1]["by"], "apply", "apply's entry was replaced")
        text = self.report()
        self.assertIn("Needs your decision (2):", text)
        self.assertIn("new · [new-q] New?", text)
        self.assertNotIn("new · [old-q]", text)

    def test_failed_apply_that_kept_changes_names_the_undo(self):
        self.set_plan({"actions": [self.MOVE]})
        self.set_apply(exit=3, stdout='{"run_id": "{run_id}", "status": "failed", '
                                      '"applied": [{"op": "move", "from": "a", "to": "b"}], '
                                      '"reason": "action 2 raised OSError; 1 earlier change '
                                      'stays applied"}')
        code, _ = self.daily()
        self.assertEqual(code, pd.EXIT_FAILED)
        lines = self.report().splitlines()
        self.assertTrue(lines[0].startswith("FAILED: pa_apply failed (action 2 raised OSError"))
        self.assertTrue(lines[0].endswith("changes of run 20990101-000001 are still applied"),
                        lines[0])
        self.assertNotIn("rolled back", lines[0])
        self.assertTrue(lines[-1].startswith("Undo: %s " % pc.PYTHON))
        self.assertTrue(lines[-1].endswith(" 20990101-000001"))
        self.assertNotIn("fingerprint", self.state())
        self.assertUnlocked()

    def test_every_path_a_finding_names_is_excerpted(self):
        put(self.root, "plan v1.md", "first version marker\n", age=3600)
        put(self.root, "plan v2.md", "second version marker\n", age=3600)
        put(self.root, ".env.old", "K=%s\nenvoldmarker\n" % fake("sk-"), age=3600)
        self.set_scan([{"id": "F1", "type": "parallel-versions", "path": "plan v1.md",
                        "members": ["plan v1.md", "plan v2.md", ".env.old", 7, "../x"]}])
        self.daily()
        text = self.planner_input()
        self.assertIn("----- plan v1.md -----\nfirst version marker", text)
        self.assertIn("----- plan v2.md -----\nsecond version marker", text)
        self.assertEqual(text.count("----- plan v1.md -----"), 1)
        self.assertNotIn("envoldmarker", text)

    def test_rule_text_has_a_total_budget(self):
        for i in range(4):
            put(self.root, "part%d/CLAUDE.md" % i, "rule-%d-marker\n" % i + "x" * 400 + "\n",
                age=3600)
        self.set_scan([], rule_files=[{"path": "CLAUDE.md"}] + [
            {"path": "part%d/CLAUDE.md" % i} for i in range(4)])
        old = pd.MAX_RULES_TOTAL_CHARS
        pd.MAX_RULES_TOTAL_CHARS = len(RULES) + 500
        try:
            self.daily()
        finally:
            pd.MAX_RULES_TOTAL_CHARS = old
        text = self.planner_input()
        self.assertIn("rule-0-marker", text)
        self.assertNotIn("rule-2-marker", text)
        self.assertIn("----- part3/CLAUDE.md (3 lines): not shown", text)

    def test_state_directory_outside_the_project_is_refused(self):
        outside = os.path.join(self.tmp, "elsewhere")
        os.makedirs(os.path.join(outside, "reports"))
        put(outside, "reports/20200101-000000.md", "someone else's file\n")
        shutil.rmtree(self.sd)
        os.symlink(outside, self.sd)
        before = snapshot(outside)
        for extra in ((), ("--dry-run",)):
            code, _ = self.daily(*extra)
            self.assertEqual(code, pd.EXIT_FAILED)
            self.assertIn("state directory resolves outside the project", self.stderr)
        self.assertEqual(snapshot(outside), before)
        self.assertEqual(self.ctl_lines("planner.calls"), [])

    def test_protected_paths_are_flagged_in_the_listing(self):
        put(self.root, "CLAUDE.md", RULES + """
<!-- pa:protected -->
## Red lines
- `docs/` — never moved
- never delete; old things go to `inbox/`
""", age=3600)
        self.daily()
        text = self.planner_input()
        listing = text[text.index("===== FILE LISTING"):text.index("===== EXCERPTS")]
        self.assertRegex(listing, r"docs/guide\.txt\s+\[protected\]")
        self.assertRegex(listing, r"\n\s+dir\s+docs/\s+\[protected\]")
        # a backticked path later in an item protects nothing
        self.assertNotRegex(listing, r"inbox/\s+\[protected\]")
        self.assertNotRegex(listing, r"stray\.txt\s+\[protected\]")

    def test_dry_run_crash_is_reported_and_changes_nothing(self):
        original = pd.build_planner_input

        def boom(*a, **k):
            raise RuntimeError("boom while reading")
        before = snapshot(self.root)
        pd.build_planner_input = boom
        try:
            code, out = self.daily("--dry-run")
        finally:
            pd.build_planner_input = original
        self.assertEqual(code, pd.EXIT_FAILED)
        self.assertIn("FAILED: internal error (RuntimeError: boom while reading), nothing changed",
                      out)
        self.assertEqual(snapshot(self.root), before)

    def test_secret_like_token_in_a_finding_is_redacted_but_real_paths_are_kept(self):
        token = "keys/" + fake("sk-")                 # a key that a scanner took for a path
        odd_name = "data/" + fake("", "Tr4Yu6Io8Pa1", 3) + ".bin"
        put(self.root, odd_name, "x", age=3600)
        self.set_scan([{"id": "F1", "type": "dead-pointer", "path": token, "token": token,
                        "rule_file": "CLAUDE.md", "line": 3,
                        "detail": "`%s` is named here and exists nowhere" % token},
                       {"id": "F2", "type": "misplaced", "path": odd_name,
                        "members": [odd_name, token]}])
        self.daily()
        text = self.planner_input()
        findings = text[text.index("===== FINDINGS"):text.index("===== FILE LISTING")]
        self.assertNotIn(token, text)
        self.assertIn('"path": "%s"' % odd_name, findings)
        self.assertIn('"rule_file": "CLAUDE.md"', findings)
        self.assertNotIn(token, self.report())

    def test_unsplittable_command_option_is_a_usage_error_before_the_lock(self):
        before = snapshot(self.root)
        for option in ("--scan-cmd", "--apply-cmd", "--planner-cmd"):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = pd.main(["--root", self.root, option, "python3 'unclosed"])
            self.assertEqual(code, pd.EXIT_USAGE, option)
            self.assertIn("bad command option", err.getvalue())
        self.assertEqual(snapshot(self.root), before)
        self.assertUnlocked()

    def test_failure_before_the_state_is_read_keeps_the_state(self):
        self.assertEqual(self.daily()[0], 0)
        good = self.state()
        original = pd.trim_log

        def boom(*a, **k):
            raise OSError("log trouble")
        pd.trim_log = boom
        try:
            code, _ = self.daily()
        finally:
            pd.trim_log = original
        self.assertEqual(code, pd.EXIT_FAILED)
        self.assertTrue(self.report().startswith("FAILED: internal error (OSError: log trouble)"))
        st = self.state()
        for key in ("fingerprint", "session_cursor", "last_run", "open"):
            self.assertEqual(st[key], good[key], key)
        self.assertEqual(st["last_status"], "failed")
        self.assertUnlocked()
        # with an unreadable state.json the file is left for the next run to set aside
        put(self.root, pc.DEFAULT_STATE_DIR + "/state.json", "{broken")
        pd.trim_log = boom
        try:
            self.daily()
        finally:
            pd.trim_log = original
        self.assertEqual(read(os.path.join(self.sd, "state.json")), "{broken")

    def test_default_planner_has_no_tools_and_no_mcp_servers(self):
        cmd = pc.DEFAULT_CONFIG["planner_cmd"]
        self.assertEqual(cmd[cmd.index("--tools") + 1], "")
        self.assertIn("--strict-mcp-config", cmd)
        self.assertNotIn("--mcp-config", cmd)

    def test_symlinks_are_listed_and_a_linked_entry_file_is_shown_once(self):
        os.symlink("CLAUDE.md", os.path.join(self.root, "AGENTS.md"))
        os.symlink("docs", os.path.join(self.root, "docs-link"))
        self.set_scan([], rule_files=[{"path": "AGENTS.md", "resolved": "CLAUDE.md"},
                                      {"path": "CLAUDE.md", "resolved": "CLAUDE.md"}])
        self.daily()
        text = self.planner_input()
        listing = text[text.index("===== FILE LISTING"):text.index("===== EXCERPTS")]
        self.assertRegex(listing, r"AGENTS\.md\s+-> CLAUDE\.md")
        self.assertRegex(listing, r"docs-link\s+-> docs")
        self.assertNotIn("docs-link/guide.txt", listing)       # a link is not followed
        self.assertEqual(text.count("----- CLAUDE.md ("), 1)
        self.assertNotIn("----- AGENTS.md (", text)

    def test_report_and_state_hold_no_file_text(self):
        put(self.root, "stray.txt", "filetextmarker one\nfiletextmarker two\n", age=3600)
        put(self.root, "STATUS.md", "# Status\nmemorytextmarker\n", age=3600)
        self.session("sessiontextmarker: we chose plan B", ago=30)
        self.set_scan([self.F_MISPLACED])
        self.set_plan({"actions": [self.MOVE]})
        self.assertEqual(self.daily()[0], 0)
        self.assertIn("filetextmarker", self.planner_input())
        self.assertIn("sessiontextmarker", self.planner_input())
        for dirpath, _, names in os.walk(self.sd):
            for n in names:
                blob = read(os.path.join(dirpath, n))
                for marker in ("filetextmarker", "memorytextmarker", "sessiontextmarker"):
                    self.assertNotIn(marker, blob, os.path.join(dirpath, n))

    def test_dry_run_does_not_echo_the_machine_summary(self):
        self.set_plan({"actions": [self.MOVE]})
        path = os.path.join(self.tmp, "fake_apply_summary.py")
        with open(path, "w", encoding="utf-8") as f:
            f.write("print('Would do (1):')\nprint('- moved 1 file')\n"
                    "print('{\"run_id\": \"20990101-000009\", \"dry_run\": true}')\n")
        self.cmds["apply"] = [sys.executable, "-B", path]
        code, out = self.daily("--dry-run")
        self.assertEqual(code, 0)
        self.assertIn("  - moved 1 file", out)
        self.assertNotIn("20990101-000009", out)


class HookArgumentTests(DailyCase):
    def run_hook(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = pd.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_a_broken_command_line_is_silent_and_succeeds(self):
        for argv in (["--hook-summary"], ["--hook-summary", "--root"],
                     ["--hook-summary", "--root", os.path.join(self.tmp, "nope")],
                     ["--hook-summary", "--no-such-option", "--root", self.root],
                     ["--root=%s" % self.root, "--hook-summary"]):
            self.assertEqual(self.run_hook(argv), (0, "", ""), argv)

    def test_as_a_subprocess_from_another_directory(self):
        self.project()
        self.config()
        self.set_plan({"actions": [self.MOVE]})
        self.daily()
        proc = subprocess.run([sys.executable, "-B", str(SCRIPTS / "pa_daily.py"),
                               "--hook-summary", "--root", self.root], cwd=self.tmp,
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=30)
        self.assertEqual(proc.returncode, 0)
        lines = proc.stdout.decode("utf-8").splitlines()
        self.assertEqual(len(lines), 1)
        self.assertIn("Applied 1 change", lines[0])
        self.assertEqual(proc.stderr, b"")

    def test_state_directory_named_by_the_environment(self):
        self.project()
        os.environ[pc.STATE_DIR_ENV] = "meta/pa-state"
        try:
            put(self.root, "meta/pa-state/config.json", json.dumps(
                {"planner_cmd": self.cmds["planner"], "sessions_dir": self.sessions}))
            self.set_plan({"actions": [], "questions": [{"id": "q1", "ask": "One?"}]})
            code, _ = self.daily()
            self.assertEqual(code, 0)
            self.assertFalse(os.path.exists(self.sd), "the default state directory was created")
            self.assertTrue(os.path.isfile(os.path.join(self.root, "meta/pa-state/state.json")))
            code, out, _ = self.run_hook(["--hook-summary", "--root", self.root])
            self.assertIn("Applied 0 changes, 1 open item", out)
            self.assertIn("1 question needs your decision", out)
        finally:
            os.environ.pop(pc.STATE_DIR_ENV, None)
        self.assertEqual(self.run_hook(["--hook-summary", "--root", self.root]), (0, "", ""))


if __name__ == "__main__":
    unittest.main()
