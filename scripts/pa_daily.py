#!/usr/bin/env python3
"""The unattended daily run of project-architect (references/daily.md).

    python3 pa_daily.py --root <project> [--dry-run] [--force]
    python3 pa_daily.py --root <project> --hook-summary
    python3 pa_daily.py --root <project> --on-open

Pipeline: lock -> fingerprint and session check (stops with "No change since
last run" before any model is called) -> planner input built by this script
-> planner command (prompt on stdin, plan JSON on stdout) -> validation ->
pa_apply.py --mode unattended -> rescan -> report, state.json, pending.json.

The planner never sees a credential-like file, and every excerpt, rule text,
memory tail, finding and the session digest pass through pa_common.redact()
first. One exception: the touched-path lines of the digest (the project
paths a session's tools named; paths only, and a plan must be able to name
them). It runs in an empty temporary directory, not in the project, so its
own session is never mistaken for one of the project's.

pa_scan.py and pa_apply.py are used through their command lines only. What
pa_apply.py prints is read when it ends in a JSON object (run_id, applied,
refused, notes, reason) and survived when it does not; the final report,
state.json and pending.json are written here either way.

--dry-run plans, asks pa_apply.py what it would do, prints both and changes
nothing at all, the state directory included. --hook-summary prints at most
three lines for a session-start hook and never fails. --on-open, for the same
hook of any agent, prints those lines, then starts this script in the
background with --every and returns at once.

Exit codes: 0 done (changes applied, or no change), 1 the run failed (see
last-report.md), 2 bad arguments, 5 another run holds the lock.

Standard library only, Python 3.9+.
"""
import argparse
import copy
import datetime
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time

SCRIPTS = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPTS)
import pa_common as pc  # noqa: E402
import pa_sessions  # noqa: E402

SKILL = os.path.dirname(SCRIPTS)
PROMPT_PATH = os.path.join(SKILL, "assets", "planner-prompt.md")

EXIT_OK, EXIT_FAILED, EXIT_USAGE, EXIT_LOCKED = 0, 1, 2, 5

EXCERPT_LINES = 30
MEMORY_TAIL_LINES = 40
FACTS_TAIL_LINES = 300        # a changed fact replaces its line, so the planner must see it
MAX_LINE_CHARS = 300          # a quoted line is cut to this after redaction
PRE_REDACT_CHARS = 2000       # ... and to this before, to bound the work
READ_BYTES = 256 * 1024       # how much of a file is read for an excerpt
MAX_EXCERPT_FILES = 40
MAX_INBOX_CHILDREN = 20
MAX_RULE_CHARS = 60000        # per rule file
MAX_RULES_TOTAL_CHARS = 240000  # all rule files together; later ones are only named
MAX_LISTING_LINES = 1500
MAX_DIGEST_CHARS = 12000
FIRST_LOOKBACK = 24 * 3600    # sessions considered on the very first run
SCAN_TIMEOUT = 900
APPLY_TIMEOUT = 3600
UNDO_TIMEOUT = 900
LOG_NAME = "daily.log"        # the scheduler appends the run's output here
LOG_MAX_BYTES = 256 * 1024
LOG_KEEP_BYTES = 64 * 1024
HOOK_SEEN = "hook-seen"       # run id of the last report the hook showed
HOOK_PREFIX = "[project-architect] "
STALE_RUN_SECONDS = 48 * 3600
BACKGROUND_ENV = "PA_BACKGROUND"   # set for a run started by --on-open: its own agent
                                   # calls may fire session hooks, which must not start another
SESSION_ENV = ("CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_CHILD_SESSION",
               "CLAUDE_CODE_SESSION_ATTENDED", "CLAUDE_PROJECT_DIR", "CLAUDE_ENV_FILE")
STDIN_WAIT = 1.0              # seconds a hook waits for its input
MAX_GROUP_ITEMS = 8
INFO_FINDING_TYPES = ("nested-repo",)   # information, never an open item
# A refusal for one of these reasons may not hold tomorrow: plan again then.
TRANSIENT_REFUSAL_RE = re.compile(
    r"quiet|recent|modified within|being worked|may be working|max[_ ]moves|too many moves", re.I)


class RunFailed(Exception):
    """The run cannot go on. ``outcome`` ends the verdict line; None means
    "work it out from what has been applied"."""

    def __init__(self, reason, details=(), outcome=None):
        Exception.__init__(self, reason)
        self.reason = reason
        self.details = list(details)
        self.outcome = outcome


class PlanError(ValueError):
    """The planner's output is not a well-formed plan."""


class CommandMissing(Exception):
    pass


class CommandTimeout(Exception):
    pass


class Terminated(BaseException):
    """Raised by the signal handler so that the lock is released and a FAILED
    report is written when the job is told to stop."""


# ------------------------------------------------------------- small helpers

def one_line(value, limit=200):
    """``value`` as one redacted line of at most ``limit`` characters."""
    text = pc.redact(" ".join(str(value).split()))
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def local_time(epoch=None):
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(epoch))


def today():
    """The local date, as the once-a-day limit counts it."""
    return time.strftime("%Y-%m-%d")


def planned_within(state, days):
    """Whether a run called the planner in the last ``days`` days, today
    included. A failed run holds the next one back for today only."""
    last = (state or {}).get("last_planned_on")
    if (state or {}).get("last_status") == "failed":
        days = 1
    try:
        gone = datetime.date.today() - datetime.date.fromisoformat(last)
    except (TypeError, ValueError):
        return False
    return 0 <= gone.days < days


def _first(d, *names):
    for n in names:
        if isinstance(d, dict) and d.get(n) is not None:
            return d[n]
    return None


def split_cmd(option, env_name, script):
    """A helper command: the CLI option, else the environment variable, else
    the sibling script run with this interpreter."""
    raw = option or os.environ.get(env_name)
    if raw:
        return pc.split_command(raw)
    return [sys.executable or "python3", os.path.join(SCRIPTS, script)]


def _kill(proc, group):
    try:
        if group and pc.WINDOWS:
            subprocess.run([os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "taskkill.exe"), "/T", "/F", "/PID", str(proc.pid)], stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           creationflags=pc.NO_WINDOW)
        elif group:
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except OSError:
        pass
    try:
        proc.communicate(timeout=10)
    except Exception:
        pass


def run_process(cmd, stdin_text=None, timeout=None, cwd=None, env=None, group=False):
    """Run ``cmd`` and return ``(exit code, stdout, stderr)`` as text.

    ``group=True`` starts the child in its own process group and kills the
    whole group when the timeout expires, so that nothing it spawned keeps
    running. Raises ``CommandMissing`` when it cannot be started and
    ``CommandTimeout`` when it runs longer than ``timeout`` seconds.
    """
    try:
        proc = subprocess.Popen(
            pc.find_program(cmd), cwd=cwd, env=env,
            stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=group,
            creationflags=pc.NO_WINDOW)
    except (OSError, ValueError) as e:
        raise CommandMissing(str(e))
    data = stdin_text.encode("utf-8") if stdin_text is not None else None
    try:
        out, err = proc.communicate(data, timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill(proc, group)
        raise CommandTimeout()
    except BaseException:
        _kill(proc, group)
        raise
    return proc.returncode, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")


_rm_tree = pc.rm_tree


# ----------------------------------------------------------- plan validation

_FENCE_RE = re.compile(r"\A(`{3,}|~{3,})[A-Za-z0-9_-]*[ \t]*\r?\n(.*)\r?\n\1[ \t]*\Z", re.S)
_OP_FIELDS = {
    "mkdir": ("path",),
    "move": ("from", "to"),
    "edit": ("file", "old", "new"),
    "write": ("file", "content"),
    "append": ("file", "text"),
    "discard": ("path",),
    "archive-lines": ("file", "from_line", "to_line", "to"),
}
_OP_INT_FIELDS = {"archive-lines": ("from_line", "to_line")}   # integer fields of _OP_FIELDS
_OPTIONAL_TEXT = ("class", "why", "source")


def _need(cond, message):
    if not cond:
        raise PlanError(message)


def _text_or_absent(v):
    return v is None or isinstance(v, str)


def validate_plan(data):
    """Check the shape of a plan (plan-format.md) and return it reduced to
    its four known keys. Raises ``PlanError`` naming the first fault.

    Only the form is judged here: the right keys with the right types. What
    an action may touch, whether its class is allowed, whether a path is
    usable: pa_apply.py refuses such an action by itself and carries on with
    the rest, which is better than failing the whole night for one of them.
    """
    _need(isinstance(data, dict), "a plan is a JSON object, got %s" % type(data).__name__)
    actions = data.get("actions")
    _need(isinstance(actions, list), '"actions" must be a list')
    for i, a in enumerate(actions, 1):
        where = "action %d" % i
        _need(isinstance(a, dict), "%s is not an object" % where)
        op = a.get("op")
        _need(isinstance(op, str) and op in _OP_FIELDS, "%s has an unknown op %r" % (where, op))
        ints = _OP_INT_FIELDS.get(op, ())
        for field in _OP_FIELDS[op]:
            value = a.get(field)
            if field in ints:
                _need(isinstance(value, int) and not isinstance(value, bool),
                      "%s (%s) needs an integer %r" % (where, op, field))
            else:
                _need(isinstance(value, str), '%s (%s) needs a string "%s"' % (where, op, field))
        if len(ints) == 2 and a[ints[0]] > a[ints[1]]:
            # malformed for pa_apply.py too, and so for the whole plan
            _need(False, "%s (%s) has a reversed range: %s %d is greater than %s %d"
                  % (where, op, ints[0], a[ints[0]], ints[1], a[ints[1]]))
        for field in _OPTIONAL_TEXT:
            _need(_text_or_absent(a.get(field)), '%s: "%s" must be a string' % (where, field))
        fixes = a.get("fixes")
        _need(_text_or_absent(fixes)
              or (isinstance(fixes, list) and all(isinstance(x, str) for x in fixes)),
              '%s: "fixes" must be a finding id or a list of ids' % where)
    observations = data.get("observations")
    observations = [] if observations is None else observations
    _need(isinstance(observations, list), '"observations" must be a list')
    for i, o in enumerate(observations, 1):
        _need(isinstance(o, dict), "observation %d is not an object" % i)
        for field in ("about", "note", "finding"):
            _need(_text_or_absent(o.get(field)),
                  'observation %d: "%s" must be a string' % (i, field))
    questions = data.get("questions")
    questions = [] if questions is None else questions
    _need(isinstance(questions, list), '"questions" must be a list')
    for i, q in enumerate(questions, 1):
        _need(isinstance(q, dict), "question %d is not an object" % i)
        qid = q.get("id")
        _need(isinstance(qid, str) and qid.strip(), 'question %d needs an "id"' % i)
        _need(isinstance(q.get("ask"), str), 'question %d needs "ask"' % i)
        for field in ("options", "paths"):
            v = q.get(field)
            _need(v is None or (isinstance(v, list) and all(isinstance(x, str) for x in v)),
                  'question %d: "%s" must be a list of strings' % (i, field))
        _need(_text_or_absent(q.get("default")), 'question %d: "default" must be a string' % i)
    # lines are archived by number: before anything is added to the same file
    actions = sorted(actions, key=lambda a: a["op"] != "archive-lines")
    note = data.get("run_note")
    _need(_text_or_absent(note), '"run_note" must be a string')
    return {"run_note": note or "", "actions": actions, "observations": observations,
            "questions": questions}


RETRY_NOTE = (
    "\n\n---\nAn earlier attempt at this plan did not parse as one JSON plan (%s). "
    "If the answer was cut off, only its end reached the script. Keep the reasoning short "
    "and print the whole JSON plan, from its first brace, in one answer.\n")


def parse_plan(text):
    """Turn the planner's raw output into a validated plan.

    One surrounding code fence is tolerated; anything else around the JSON
    (prose before or after, two objects, an empty reply) is a ``PlanError``.
    """
    s = text.strip().lstrip("﻿").strip()
    _need(s, "the planner returned nothing")
    m = _FENCE_RE.match(s)
    if m:
        s = m.group(2).strip()
    try:
        data = json.loads(s)
    except ValueError as e:
        raise PlanError("not JSON: %s" % one_line(e, 120))
    return validate_plan(data)


def _fixes_text(fixes):
    return ", ".join(fixes) if isinstance(fixes, list) else str(fixes)


def describe_action(a):
    """One short phrase for an action, or for whatever a tool reported."""
    if isinstance(a, str):
        return one_line(a)
    if not isinstance(a, dict):
        return one_line(json.dumps(a, ensure_ascii=False))
    op = a.get("op")
    if op == "move":
        return "%s → %s" % (a.get("from"), a.get("to"))
    if op == "archive-lines":      # the same words as pa_apply.py, so a refusal can be matched
        return "archive-lines %s:%s-%s → %s" % (a.get("file"), a.get("from_line"), a.get("to_line"),
                                                 a.get("to"))
    if op in ("mkdir", "discard"):
        return "%s %s" % (op, a.get("path"))
    if op in ("edit", "write", "append"):
        return "%s %s" % (op, a.get("file"))
    for key in ("action", "item"):
        if isinstance(a.get(key), (dict, str)):
            return describe_action(a[key])
    return one_line(json.dumps(a, ensure_ascii=False, sort_keys=True))


# ------------------------------------------------------- pa_apply's answer

def _json_object(text):
    s = text.strip()
    candidates = [s]
    lines = [ln for ln in s.splitlines() if ln.strip()]
    if lines:
        candidates.append(lines[-1])
    if "{" in s and "}" in s:
        candidates.append(s[s.index("{"):s.rindex("}") + 1])
    for c in candidates:
        try:
            d = json.loads(c)
        except ValueError:
            continue
        if isinstance(d, dict):
            return d
    return None


def _refusal_line(item):
    if isinstance(item, dict):
        why = _first(item, "reason", "rule", "refused", "refused_by", "error", "message")
        text = describe_action(item)
        return one_line("%s — %s" % (text, why) if isinstance(why, str) and why else text, 260)
    return one_line(item, 260)


def _note_line(item):
    if isinstance(item, dict):
        about, note = item.get("about"), _first(item, "note", "detail", "message", "reason")
        if isinstance(note, str):
            return one_line("%s: %s" % (about, note) if isinstance(about, str) and about else note,
                            260)
        return one_line(json.dumps(item, ensure_ascii=False, sort_keys=True), 260)
    return one_line(item, 260)


def read_apply_output(out):
    """What pa_apply.py said, as far as it can be understood.

    Its standard output is read as a JSON object when it is one (or ends in
    one); otherwise only the raw text is kept. Returns a dict: ``run_id``
    (or None), ``applied`` (list or None), ``applied_count`` (int or None),
    ``refused`` (list of lines), ``refused_raw`` (the same items as given),
    ``notes`` (list of lines), ``reason`` (str or None), ``text`` (the raw
    output).
    """
    res = {"run_id": None, "applied": None, "applied_count": None, "refused": [],
           "refused_raw": [], "notes": [], "reason": None, "text": out}
    d = _json_object(out)
    if d is None:
        return res
    rid = _first(d, "run_id", "run", "id")
    if isinstance(rid, str) and pc.RUN_ID_RE.match(rid):
        res["run_id"] = rid
    applied = _first(d, "applied", "done")
    if isinstance(applied, list):
        res["applied"] = applied
        res["applied_count"] = len(applied)
    elif isinstance(applied, int) and not isinstance(applied, bool):
        res["applied_count"] = applied
    for key in ("refused", "skipped"):
        if isinstance(d.get(key), list):
            res["refused"].extend(_refusal_line(x) for x in d[key])
            res["refused_raw"].extend(d[key])
    for key in ("observations", "notes", "warnings", "reported", "mentions", "conflicts"):
        if isinstance(d.get(key), list):
            res["notes"].extend(_note_line(x) for x in d[key])
    reason = _first(d, "reason", "error", "failure")
    if isinstance(reason, str) and reason.strip():
        res["reason"] = one_line(reason)
    return res


def actions_not_refused(actions, refused_raw):
    """The plan's actions minus the refused ones, or None when a refusal
    cannot be matched to an action."""
    left = list(actions)
    for r in refused_raw:
        if not isinstance(r, dict):
            return None
        want = describe_action(r)
        for i, a in enumerate(left):
            if describe_action(a) == want:
                del left[i]
                break
        else:
            return None
    return left


# ------------------------------------------------------- dead pointers

def _norm_ref(p):
    p = p if isinstance(p, str) else ""
    while p.startswith("./"):
        p = p[2:]
    return pc.nfc(p.rstrip("/"))


def new_dead_pointers(before, after, moves=()):
    """Dead-pointer findings of ``after`` that ``before`` did not have.

    ``moves`` = ``[(from, to)]`` of the run. A pointer that was already dead
    and only travelled with a moved rule file or folder is not new: it is
    compared under its old and its new address.
    """
    def moved(rel):
        for src, dst in moves:
            if rel == src or rel.startswith(src + "/"):
                rel = dst + rel[len(src):]
        return rel

    def dead(findings):
        return [f for f in findings if isinstance(f, dict) and f.get("type") == "dead-pointer"]
    known = set()
    for f in dead(before):
        rf, path = _norm_ref(f.get("rule_file")), _norm_ref(f.get("path"))
        for a in (rf, moved(rf)):
            for b in (path, moved(path)):
                known.add((a, b))
    return [f for f in dead(after)
            if (_norm_ref(f.get("rule_file")), _norm_ref(f.get("path"))) not in known]


# ------------------------------------------------------------ planner input

def _safe_text_rel(root, rel, st_rel, repos):
    """``rel`` cleaned, if it names a regular text file inside the root whose
    content may be quoted to the planner; else None. A link is judged by the
    file it leads to as well, so a link to a credential file is refused."""
    clean = pc.norm_rel(rel)
    if clean is None:
        return None
    full = os.path.join(root, clean)
    if not os.path.isfile(full) or not pc.inside_root(root, clean):
        return None
    real = pc.rel_of(os.path.realpath(root), os.path.realpath(full))
    if real is None:
        return None
    for cand in (clean, real):
        if (pc.is_skipped(cand, st_rel) or pc.is_credential(cand, st_rel)
                or pc.in_nested_repo(cand, repos)):
            return None
    return clean if pc.is_text_file(full) else None


def _decode(raw):
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    return raw.decode("utf-8", "replace")


def _head_lines(path, n):
    with open(path, "rb") as f:
        raw = f.read(READ_BYTES)
    return _decode(raw).splitlines()[:n]


def _tail_lines(path, n):
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        start = max(0, size - READ_BYTES)
        f.seek(start)
        raw = f.read()
    lines = _decode(raw).splitlines()
    if start > 0:
        lines = lines[1:]
    return lines[-n:]


def _quote(lines):
    """Redact, then cut each line. Redaction comes first so that a secret is
    never cut in half and let through."""
    text = pc.redact("\n".join(ln[:PRE_REDACT_CHARS] for ln in lines))
    return [ln if len(ln) <= MAX_LINE_CHARS else ln[:MAX_LINE_CHARS] + "…"
            for ln in text.split("\n")] if lines else []


def _rule_paths(root, config, scan):
    out = []
    for item in scan.get("rule_files") or []:
        rel = _first(item, "resolved", "path") if isinstance(item, dict) else item
        if isinstance(rel, str) and rel not in out:
            out.append(rel)
    if not out:
        out = list(pc.find_rule_files(root, config=config))
    return out


def _memory_files(root, rule_texts):
    """``[(kind, relpath)]`` from every ``pa:memory`` table in the rule files."""
    out, seen = [], set()
    for rule_rel, text in rule_texts:
        base = rule_rel.rsplit("/", 1)[0] if "/" in rule_rel else ""
        for block in pc.marker_blocks(text, "memory"):
            if block.get("kind") != "table":
                continue
            for row in block.get("items") or []:
                if len(row) < 2:
                    continue
                tokens = pc.backticked(row[1])
                if not tokens:
                    continue
                rel = None
                for cand in (pc.join_rel("", tokens[0]), pc.join_rel(base, tokens[0])):
                    if cand and os.path.lexists(os.path.join(root, cand)):
                        rel = cand
                        break
                if rel and rel not in seen:
                    seen.add(rel)
                    out.append((row[0].strip().strip("`*").lower(), rel))
    return out


def build_listing(root, config, now):
    """The file listing for the planner: one line per entry with size,
    modification time, path and flags. Deep levels are folded into their
    directory when the tree is larger than ``MAX_LISTING_LINES``."""
    quiet = config.get("quiet_minutes", 10) * 60
    st_rel = pc.state_rel(root, config)
    repos = set(pc.nested_repos(root, config))
    protected = pc.rule_areas(root, config)["protected"]
    entries = list(pc.iter_entries(root, config, dirs=True, nested=False))
    depth = 0
    if len(entries) > MAX_LISTING_LINES:
        deepest = max(e.rel.count("/") for e in entries)
        depth = deepest
        while depth > 0:
            if sum(1 for e in entries if e.rel.count("/") <= depth) <= MAX_LISTING_LINES:
                break
            depth -= 1
        folded = {}
        for e in entries:
            parts = e.rel.split("/")
            if len(parts) - 1 <= depth:
                continue
            agg = folded.setdefault("/".join(parts[:depth + 1]), [0, 0, 0])
            if e.kind != "dir":
                agg[0] += 1
                agg[1] += e.size
                agg[2] = max(agg[2], e.mtime_ns)
        entries = [e for e in entries if e.rel.count("/") <= depth]
    else:
        folded = {}
    # A dot-directory below the top level (`notes/.system/`) belongs to a tool;
    # its contents are never tidied, so it is folded into one line however wide.
    hidden = [e.rel for e in entries if e.kind == "dir" and "/" in e.rel
              and e.rel.rsplit("/", 1)[1].startswith(".")]
    hidden = [h for h in hidden if not any(h.startswith(o + "/") for o in hidden if o != h)]
    if hidden:
        def owner(rel):
            return next((h for h in hidden if rel.startswith(h + "/")), None)
        rest = []
        for e in entries:
            h = owner(e.rel)
            if h is None:
                rest.append(e)
                continue
            agg = folded.setdefault(h, [0, 0, 0])
            if e.kind != "dir":
                agg[0] += 1
                agg[1] += e.size
                agg[2] = max(agg[2], e.mtime_ns)
            elif e.rel in folded:          # already folded by depth: merge its totals
                sub = folded.pop(e.rel)
                agg[0] += sub[0]
                agg[1] += sub[1]
                agg[2] = max(agg[2], sub[2])
        entries = rest
    lines = []
    for e in entries:
        flags = []
        mtime = e.mtime_ns / 1e9
        if protected and pc.scoped_glob_match(protected, e.rel, case_sensitive=False):
            flags.append("[protected]")
        if e.kind == "dir":
            if e.rel in repos:
                flags.append("[nested-repo]")
            agg = folded.get(e.rel)
            if agg:
                flags.append("[%d files below, %d bytes, newest %s]"
                             % (agg[0], agg[1], local_time(agg[2] / 1e9)))
                if now - agg[2] / 1e9 < quiet:
                    flags.append("[recent]")
            lines.append("%10s  %-16s  %s/  %s" % ("dir", "", e.rel, " ".join(flags)))
            continue
        if e.kind == "symlink":
            flags.append("-> %s" % e.target)
        if now - mtime < quiet:
            flags.append("[recent]")
        if pc.is_credential(e.rel, st_rel):
            flags.append("[credential]")
        lines.append("%10d  %s  %s  %s" % (e.size, local_time(mtime), e.rel, " ".join(flags)))
    return [ln.rstrip() for ln in lines]


def _excerpt_targets(root, findings):
    """Relpaths the findings point at: "path", every entry of "members" (the
    siblings of a parallel-versions finding), and the children of an inbox."""
    out = []
    for f in findings:
        named = [f.get("path")]
        if isinstance(f.get("members"), list):
            named += f["members"]
        for raw in named:
            rel = pc.norm_rel(raw) if isinstance(raw, str) else None
            if rel is None:
                continue
            full = os.path.join(root, rel)
            if os.path.isdir(full) and not os.path.islink(full) and f.get("type") == "inbox-items":
                try:
                    names = sorted(os.listdir(full))
                except OSError:
                    names = []
                cands = [rel + "/" + n for n in names[:MAX_INBOX_CHILDREN]]
            else:
                cands = [rel]
            for c in cands:
                if c not in out:
                    out.append(c)
    return out


_FINDING_PATH_KEYS = frozenset(["path", "members", "rule_file", "from", "to", "target", "end",
                                "dated", "topics"])


def _finding_for_planner(root, f):
    """A finding with every string redacted, except a path that exists on
    disk: the plan has to be able to name it. A dead pointer is not on disk,
    so a secret-like token that a rule file wraps in backticks does not get
    through as its "path"."""
    def clean(key, value):
        if isinstance(value, str):
            if key in _FINDING_PATH_KEYS:
                rel = pc.norm_rel(value)
                if rel is not None and os.path.lexists(os.path.join(root, rel)):
                    return value
            return pc.redact(value)
        if isinstance(value, list):
            return [clean(key, v) for v in value]
        if isinstance(value, dict):
            return dict((k, clean(k, v)) for k, v in value.items())
        return value
    out = dict((k, clean(k, v)) for k, v in f.items())
    for key in ("members", "dated", "topics"):
        items = out.get(key)
        if f.get("type") in ("too-deep", "mixed-axis") and isinstance(items, list) and len(items) > 20:
            out[key] = items[:20]
            out[key + "_not_shown"] = len(items) - 20
    return out


def _redact_digest(text):
    """``pc.redact`` over the session digest, except the touched-path lines
    pa_sessions writes (they start with ``TOUCHED_PREFIX``): those hold paths
    only, never content, and a plan must be able to name a path. The other
    lines are redacted in one piece, so a secret that spans lines (a key
    block printed by a custom digest command) is still caught."""
    out, run = [], []

    def flush():
        if run:
            out.append(pc.redact("\n".join(run)))
            del run[:]
    for line in (text or "").split("\n"):
        if line.startswith(pa_sessions.TOUCHED_PREFIX):
            flush()
            out.append(line)
        else:
            run.append(line)
    flush()
    return "\n".join(out)


MAX_UNDONE_LINES = 40


def undone_by_user(root, config):
    """One line per action of every run the user undid (not an automatic undo),
    newest run first, from the stored plans: the planner must not plan them again."""
    sd = pc.state_dir(root, config)
    jdir, pdir = os.path.join(sd, "journal"), os.path.join(sd, "plans")
    if os.path.islink(jdir) or os.path.islink(pdir):
        return []
    try:
        names = sorted((n for n in os.listdir(jdir) if re.match(r"^\d{8}-\d{6}\.jsonl$", n)),
                       reverse=True)
    except OSError:
        return []
    out = []
    for name in names:
        rid = name[:-len(".jsonl")]
        try:
            undone = [r for r in pc.read_jsonl(os.path.join(jdir, name))
                      if isinstance(r, dict) and r.get("t") == "undone"]
        except (OSError, ValueError):
            continue
        if not undone or undone[-1].get("auto"):
            continue
        try:
            plan = pc.read_json(os.path.join(pdir, rid + ".json"))
        except (OSError, ValueError):
            continue
        acts = plan.get("actions") if isinstance(plan, dict) else None
        when = str(undone[-1].get("time", ""))[:10]
        for a in acts if isinstance(acts, list) else ():
            if not isinstance(a, dict) or a.get("op") == "mkdir":
                continue
            op = a.get("op")
            if op in ("move", "discard"):
                what = "%s %s%s" % (op, a.get("from") or a.get("path"),
                                    " -> %s" % a["to"] if a.get("to") else "")
            elif op == "edit":
                what = "edit %s: %s -> %s" % (a.get("file"), one_line(a.get("old", ""), 80),
                                              one_line(a.get("new", ""), 80))
            elif op == "append":
                what = "append to %s: %s" % (a.get("file"), one_line(a.get("text", ""), 80))
            else:
                what = "%s %s" % (op, a.get("file") or a.get("path"))
            out.append(one_line(pc.redact("%s (run %s, undone %s)" % (what, rid, when)), 260))
            if len(out) >= MAX_UNDONE_LINES:
                out.append("(older undone actions not shown)")
                return out
    return out


def build_planner_input(root, config, scan, digest_text, pending_open=(), prev_refused=(),
                        now=None, prompt_path=PROMPT_PATH):
    """The complete text handed to the planner on stdin.

    Order: the prompt, run context, rule files, findings, file listing,
    excerpts of files the findings point at, memory tails, session digest,
    pending questions, refusals of the previous run, actions the user undid.
    Built from disk by this function only; content of credential-like files never enters it and all
    quoted content is redacted.
    """
    root = str(root)
    now = time.time() if now is None else now
    try:
        with open(prompt_path, "r", encoding="utf-8") as f:
            prompt = f.read()
    except OSError as e:
        raise RunFailed("the planner prompt cannot be read (%s)" % one_line(e, 120))
    st_rel = pc.state_rel(root, config)
    repos = pc.nested_repos(root, config)
    findings = [f for f in scan.get("findings") or [] if isinstance(f, dict)]
    out = [prompt.rstrip(), ""]

    out += ["===== RUN CONTEXT =====",
            "today: %s" % time.strftime("%Y-%m-%d", time.localtime(now)),
            "recently modified = within the last %d minutes" % config.get("quiet_minutes", 10),
            "at most %d moves per run" % config.get("max_moves", 200), ""]

    out.append("===== RULE FILES =====")
    rule_texts = []
    rules_used = 0
    for rel in _rule_paths(root, config, scan):
        clean = _safe_text_rel(root, rel, st_rel, repos)
        if clean is None:
            continue
        try:
            text = pc.read_text(os.path.join(root, clean))[0]
        except OSError:
            continue
        rule_texts.append((clean, text))
        n_lines = text.count("\n") + 1
        if rules_used >= MAX_RULES_TOTAL_CHARS:
            out.append("----- %s (%d lines): not shown, the rule files above fill the input -----"
                       % (clean, n_lines))
            continue
        shown = pc.redact(text)
        if len(shown) > MAX_RULE_CHARS:
            cut = shown.rfind("\n", 0, MAX_RULE_CHARS)
            shown = shown[:cut if cut > 0 else MAX_RULE_CHARS] + "\n[... file cut here ...]"
        rules_used += len(shown)
        out += ["----- %s (%d lines) -----" % (clean, n_lines), shown.rstrip("\n"),
                "----- end of %s -----" % clean]
    if not rule_texts:
        out.append("(the project has no rule file)")
    out.append("")

    out.append("===== FINDINGS (%d) =====" % len(findings))
    for f in findings:
        out.append(json.dumps(_finding_for_planner(root, f), ensure_ascii=False, sort_keys=True))
    for key, title in (("inbound", "Referenced from outside the project (moving these is refused)"),
                       ("symlinks", "Symlinks")):
        items = [x for x in scan.get(key) or [] if isinstance(x, dict)]
        if items:
            out.append("%s:" % title)
            out += [json.dumps(x, ensure_ascii=False, sort_keys=True) for x in items[:80]]
    out.append("")

    out += ["===== FILE LISTING =====",
            "columns: size in bytes, modified (local time), path, flags. [recent] = recently "
            "modified, do not act on it. [credential] = listed by name only. [protected] = "
            "the rules protect it. [nested-repo] = never rearranged."]
    out += build_listing(root, config, now)
    out.append("")

    out.append("===== EXCERPTS (first %d lines of files the findings point at) =====" % EXCERPT_LINES)
    rule_set = set(r for r, _ in rule_texts)
    shown_n = 0
    for rel in _excerpt_targets(root, findings):
        if shown_n >= MAX_EXCERPT_FILES:
            out.append("(more files not shown)")
            break
        clean = _safe_text_rel(root, rel, st_rel, repos)
        if clean is None or clean in rule_set:
            continue
        try:
            lines = _quote(_head_lines(os.path.join(root, clean), EXCERPT_LINES))
        except OSError:
            continue
        shown_n += 1
        out += ["----- %s -----" % clean] + lines
    if not shown_n:
        out.append("(none)")
    out.append("")

    out.append("===== MEMORY FILES (last %d lines of each, %d of a facts file) ====="
               % (MEMORY_TAIL_LINES, FACTS_TAIL_LINES))
    memory = _memory_files(root, rule_texts)
    for kind, rel in memory:
        full = os.path.join(root, rel)
        if os.path.isdir(full) and not os.path.islink(full):
            try:
                names = sorted(os.listdir(full))
            except OSError:
                names = []
            names = [n for n in names if not pc.is_skipped(rel + "/" + n, st_rel)]
            out.append("----- %s (%s, a folder with %d entries) -----" % (rel, kind, len(names)))
            out += names[:40]
            continue
        clean = _safe_text_rel(root, rel, st_rel, repos)
        if clean is None:
            out.append("----- %s (%s): not shown -----" % (rel, kind))
            continue
        try:
            lines = _quote(_tail_lines(
                full, FACTS_TAIL_LINES if kind == "facts" else MEMORY_TAIL_LINES))
        except OSError:
            continue
        out += ["----- %s (%s) -----" % (clean, kind)] + lines
    if not memory:
        out.append("(the rules assign no memory file)")
    out.append("")

    out.append("===== SESSION DIGEST =====")
    digest_text = _redact_digest(digest_text).strip()
    out.append(digest_text or "(no session in this project since the last run)")
    out.append("")

    out.append("===== PENDING QUESTIONS (already asked; do not repeat) =====")
    asked = ["%s: %s" % (q.get("id"), one_line(q.get("ask", ""), 240)) for q in pending_open]
    out += asked or ["(none)"]
    out.append("")

    if prev_refused:
        out.append("===== REFUSED IN THE PREVIOUS RUN (do not plan these again unless the "
                   "reason no longer holds) =====")
        out += [one_line(x, 260) for x in list(prev_refused)[:30]]
        out.append("")

    undone = undone_by_user(root, config)
    if undone:
        out.append("===== UNDONE BY THE USER (do not plan these again) =====")
        out += undone
        out.append("")
    return "\n".join(out) + "\n"


# ------------------------------------------------------- state directory

def run_ids_in(sd):
    """Every run id that owns something under the state directory."""
    ids = set()
    for sub in pc.STATE_SUBDIRS:
        d = os.path.join(sd, sub)
        if os.path.islink(d):
            continue
        try:
            names = os.listdir(d)
        except OSError:
            continue
        for name in names:
            m = re.match(r"^(\d{8}-\d{6})(?:\.|$)", name)
            if m:
                ids.add(m.group(1))
    return ids


def _run_mtime_ns(sd, rid):
    """Modification time (ns) of ``rid``'s journal or plan file, falling back
    to any other state artifact for ``rid``, or -1 if none exists."""
    for sub, suffix in (("journal", ".jsonl"), ("plans", ".json")):
        d = os.path.join(sd, sub)
        if os.path.islink(d):
            continue
        p = os.path.join(d, rid + suffix)
        try:
            if not os.path.islink(p):
                return os.lstat(p).st_mtime_ns
        except OSError:
            pass
    best = -1
    for sub in pc.STATE_SUBDIRS:
        d = os.path.join(sd, sub)
        if os.path.islink(d) or not os.path.isdir(d):
            continue
        try:
            names = os.listdir(d)
        except OSError:
            continue
        for name in names:
            if name == rid or name.startswith(rid + "."):
                try:
                    best = max(best, os.lstat(os.path.join(d, name)).st_mtime_ns)
                except OSError:
                    pass
    return best


def prune_runs(sd, keep, protect=()):
    """Remove the plans, journal, backups, reports and trash of every run
    older than the newest ``keep`` (at least one). Protected runs are never
    removed and count toward ``keep``. Runs are ordered by journal/plan
    modification time, falling back to id. This is the only deletion the tool
    performs and it never leaves the state directory. Returns
    ``(pruned ids, problems)``."""
    keep_n = max(int(keep), 1)
    protected = set(p for p in protect if p)
    on_disk = run_ids_in(sd)
    keepers = set(protected)
    slots = max(keep_n - len(keepers), 0)
    others = [rid for rid in on_disk if rid not in keepers]
    others.sort(key=lambda rid: (_run_mtime_ns(sd, rid), rid), reverse=True)
    keepers.update(others[:slots])
    doomed = sorted(rid for rid in on_disk if rid not in keepers)
    problems = []
    for rid in doomed:
        for sub in pc.STATE_SUBDIRS:
            d = os.path.join(sd, sub)
            if os.path.islink(d) or not os.path.isdir(d):
                continue
            for name in os.listdir(d):
                if name == rid or name.startswith(rid + "."):
                    try:
                        _rm_tree(os.path.join(d, name))
                    except OSError as e:
                        problems.append("could not prune %s/%s: %s" % (sub, name, one_line(e, 120)))
    return doomed, problems


def trim_log(sd):
    """Keep the scheduler's log bounded: when it outgrows ``LOG_MAX_BYTES``
    only its tail stays. Rewritten in place so an open append handle of the
    scheduler keeps working."""
    path = os.path.join(sd, LOG_NAME)
    try:
        if os.path.islink(path) or os.path.getsize(path) <= LOG_MAX_BYTES:
            return
        with open(path, "r+b") as f:
            f.seek(-LOG_KEEP_BYTES, os.SEEK_END)
            tail = f.read()
            cut = tail.find(b"\n")
            tail = tail[cut + 1:] if cut >= 0 else tail
            f.seek(0)
            f.write(tail)
            f.truncate()
    except OSError:
        pass


def _read_object(path):
    """``(dict or None, problem or None)`` for a JSON file that should hold an
    object. A missing file is ``({}, None)``."""
    try:
        data = pc.read_json(path, {})
    except (ValueError, OSError) as e:
        return None, one_line(e, 160)
    if not isinstance(data, dict):
        return None, "%s does not hold a JSON object" % os.path.basename(path)
    return data, None


def _set_aside(path, run_id):
    """Move an unreadable state file out of the way instead of overwriting it."""
    target = "%s.unreadable-%s" % (path, run_id)
    try:
        os.replace(path, target)
        return os.path.basename(target)
    except OSError:
        return None


def _clean_state(data):
    """Drop fields of the wrong type so that a damaged state.json reads as
    "no previous run" instead of stopping every run from now on."""
    state = dict(data)
    if not isinstance(state.get("fingerprint"), str):
        state.pop("fingerprint", None)
    if pa_sessions.parse_time(state.get("session_cursor")) is None:
        state.pop("session_cursor", None)
    for key in ("last_run", "last_report_run"):
        if not (isinstance(state.get(key), str) and pc.RUN_ID_RE.match(state[key])):
            state.pop(key, None)
    for key in ("open", "refused"):
        if not (isinstance(state.get(key), list)
                and all(isinstance(x, str) for x in state[key])):
            state.pop(key, None)
    return state


def question_is_open(q):
    return not any(q.get(k) for k in ("answered", "answer", "resolved", "closed"))


def read_pending(path):
    """``(document or None, questions, problem)``. The questions live under
    "questions"; a file written with "items", or as a bare list, is read and
    later written back the same way."""
    try:
        data = pc.read_json(path, {"questions": []})
    except (ValueError, OSError) as e:
        return None, [], one_line(e, 160)
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict):
        key = "questions" if "questions" in data or "items" not in data else "items"
        items = data.setdefault(key, [])
        if not isinstance(items, list):
            return None, [], "pending.json: %r is not a list" % key
    else:
        return None, [], "pending.json does not hold an object"
    return data, [q for q in items if isinstance(q, dict) and isinstance(q.get("id"), str)], None


def _join_capped(items, limit=500):
    """``a, b, c`` up to ``limit`` characters, then how many were left out."""
    out, used = [], 0
    for i, item in enumerate(items):
        item = one_line(item, 160)
        if out and used + len(item) + 2 > limit:
            return ", ".join(out) + " … +%d more (pa_scan.py lists them all)" % (len(items) - i)
        out.append(item)
        used += len(item) + 2
    return ", ".join(out)


def _question_line(q, new=False):
    parts = ["[%s] %s" % (q.get("id"), q.get("ask", ""))]
    if q.get("options"):
        parts.append("options: " + " / ".join(str(o) for o in q["options"]))
    if q.get("default"):
        parts.append("default: %s" % q["default"])
    return one_line(("new · " if new else "") + " | ".join(parts), 300)


# ------------------------------------------------------------------ the run

class Run(object):
    def __init__(self, root, config, args, dry=False):
        self.root = root
        self.config = config
        self.args = args
        self.dry = dry
        self.sd = str(pc.state_dir(root, config))
        self.started = time.time()
        self.run_id = None
        self.apply_run = None       # set while changes of that run may be on disk
        self.report_id = None       # run id a failed apply reported under
        self.rolled_back = False
        self.applying = False
        self.deferred_signal = None
        self.state = {}
        self.state_loaded = False
        self.notes = []
        self.pruned = []
        self.pruned_by_apply = []   # runs that vanished while pa_apply ran
        self.tmp = None
        self.planner_cmd = pc.split_command(args.planner_cmd) if args.planner_cmd \
            else list(config["planner_cmd"])
        self.scan_cmd = split_cmd(args.scan_cmd, "PA_SCAN_CMD", "pa_scan.py")
        self.apply_cmd = split_cmd(args.apply_cmd, "PA_APPLY_CMD", "pa_apply.py")
        self.undo_cmd = split_cmd(args.undo_cmd, "PA_UNDO_CMD", "pa_undo.py")

    # -- plumbing

    def tmpdir(self):
        if self.tmp is None:
            self.tmp = tempfile.mkdtemp(prefix="pa-daily-")
        return self.tmp

    def cleanup(self):
        if self.tmp:
            try:
                _rm_tree(self.tmp)
            except OSError:
                pass
            self.tmp = None

    def on_signal(self, signum, frame):
        # Stopping pa_apply half-way would leave a step without its rollback:
        # wait for it, then stop.
        if self.applying:
            self.deferred_signal = signum
            return
        raise Terminated("stopped by signal %d" % signum)

    def state_path(self, name):
        return os.path.join(self.sd, name)

    def load_state(self):
        data, problem = _read_object(self.state_path("state.json"))
        if data is None:
            if not self.dry:
                moved = _set_aside(self.state_path("state.json"), self.run_id)
                self.notes.append("state.json was unreadable (%s); starting from scratch%s"
                                  % (problem, ", old file kept as %s" % moved if moved else ""))
            data = {}
        self.state_loaded = True
        return _clean_state(data)

    def save_state(self, **changes):
        self.state.update(changes)
        pc.atomic_write_json(self.state_path("state.json"), self.state)

    def load_pending(self):
        doc, questions, problem = read_pending(self.state_path("pending.json"))
        if doc is None:
            if not self.dry:
                moved = _set_aside(self.state_path("pending.json"), self.run_id)
                self.notes.append("pending.json was unreadable (%s)%s"
                                  % (problem, "; old file kept as %s" % moved if moved else ""))
            doc, questions = {"questions": []}, []
        return doc, questions

    def get_digest(self, since):
        try:
            text, info = pa_sessions.digest(self.root, since, self.config,
                                            max_chars=MAX_DIGEST_CHARS)
            for agent, n in info.get("unread") or ():
                self.notes.append("%d %s session(s) in this project cannot be read: what was "
                                  "decided there is not in the memory files" % (n, agent))
            return text, True
        except Exception as e:
            self.notes.append("session digest unavailable: %s" % one_line(e, 160))
            return "", False

    def unchanged(self, fingerprint, digest_text):
        return (not self.args.force and not self.state.get("retry")
                and self.state.get("fingerprint") == fingerprint and not digest_text.strip())

    # -- steps

    def scan(self):
        cmd = self.scan_cmd + ["--root", self.root]
        try:
            code, out, err = run_process(cmd, timeout=SCAN_TIMEOUT)
        except CommandMissing as e:
            raise RunFailed("the scan could not be started (%s)" % one_line(e, 120))
        except CommandTimeout:
            raise RunFailed("the scan timed out after %d s" % SCAN_TIMEOUT)
        if code != 0:
            raise RunFailed("the scan exited with status %d" % code,
                            [one_line(err.strip().splitlines()[-1])] if err.strip() else [])
        try:
            data = json.loads(out)
        except ValueError:
            raise RunFailed("the scan did not print JSON")
        if not isinstance(data, dict) or not isinstance(data.get("findings", []), list):
            raise RunFailed("the scan output has the wrong shape")
        data["findings"] = [f for f in data.get("findings") or [] if isinstance(f, dict)]
        return data

    def plan(self, prompt):
        """Ask the planner for a plan. An answer that is not a well-formed plan
        is asked for once more: a planner that runs out of output mid-answer
        and continues in a second message prints only that second part."""
        try:
            return parse_plan(self._ask_planner(prompt))
        except PlanError as e:
            first = e
            kept = None if self.dry else self.keep_rejected(self._last_out)
        self.notes.append("the planner's first answer was not a well-formed plan (%s)%s; "
                          "asked once more" % (one_line(first, 100),
                                               ", kept in %s" % kept if kept else ""))
        out = self._ask_planner(prompt + RETRY_NOTE % one_line(first, 160))
        try:
            return parse_plan(out)
        except PlanError as e:
            details = []
            if not self.dry:
                kept = self.keep_rejected(out, "retry")
                if kept:
                    details.append("The planner's second output is kept in %s" % kept)
            raise RunFailed("the planner did not return a well-formed plan, twice (%s)"
                            % one_line(e, 140), details, outcome="nothing applied")

    def _ask_planner(self, prompt):
        cmd = self.planner_cmd
        timeout = self.config["planner_timeout"]
        cwd = os.path.join(self.tmpdir(), "planner")
        os.makedirs(cwd, exist_ok=True)
        try:
            code, out, err = run_process(cmd, stdin_text=prompt, timeout=timeout, cwd=cwd,
                                         group=True)
        except CommandMissing:
            raise RunFailed("the planner command is not available (%s)" % one_line(cmd[0], 80),
                            outcome="nothing applied")
        except CommandTimeout:
            raise RunFailed("the planner timed out after %d s" % timeout, outcome="nothing applied")
        if code != 0:
            raise RunFailed("the planner exited with status %d" % code,
                            [one_line(err.strip().splitlines()[-1])] if err.strip() else [],
                            outcome="nothing applied")
        self._last_out = out
        return out

    def keep_rejected(self, out, tag=""):
        rel = os.path.join("plans", "%s.rejected%s.txt" % (self.run_id, "-" + tag if tag else ""))
        try:
            pc.write_text(self.state_path(rel), pc.redact(out[:20000]))
            return rel
        except (OSError, UnicodeError):
            return None

    def write_plan(self, plan):
        path = os.path.join(self.tmpdir(), "plan.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(plan, f, ensure_ascii=False, indent=2)
            f.write("\n")
        return path

    def apply(self, plan):
        """Run pa_apply.py on the plan. Returns ``(exit code, result)``."""
        path = self.write_plan(plan)
        before = run_ids_in(self.sd)
        cmd = self.apply_cmd + ["--root", self.root, "--plan", path, "--mode", "unattended"]
        env = dict(os.environ)
        env["PA_RUN_ID"] = self.run_id
        self.applying = True
        problem = None
        try:
            code, out, err = run_process(cmd, timeout=APPLY_TIMEOUT, env=env)
        except CommandMissing as e:
            problem = RunFailed("pa_apply could not be started (%s)" % one_line(e, 120),
                                outcome="nothing applied")
        except CommandTimeout:
            problem = RunFailed("pa_apply timed out after %d s" % APPLY_TIMEOUT)
        finally:
            self.applying = False
        now_there = run_ids_in(self.sd)
        new = sorted(now_there - before)
        self.pruned_by_apply = sorted(before - now_there)
        if problem is not None:
            self.apply_run = new[-1] if new and problem.outcome is None else None
            raise problem
        result = read_apply_output(out)
        rid = result["run_id"] or (new[-1] if new else None)
        if code == 3:
            self.report_id = rid
            # "rolled back" unless pa_apply itself says some changes stayed
            kept = bool(result["applied"]) and bool(rid)
            if kept:
                self.apply_run = rid
            raise RunFailed("pa_apply failed%s" % (" (%s)" % result["reason"] if result["reason"]
                                                   else ""),
                            self._tail(err) + (["Journal: journal/%s.jsonl" % rid] if rid else []),
                            outcome=None if kept else "rolled back")
        if code == 4:
            raise RunFailed("pa_apply rejected the plan as malformed%s"
                            % (" (%s)" % result["reason"] if result["reason"] else ""),
                            self._tail(err), outcome="nothing applied")
        self.apply_run = rid
        if code not in (0, 2):
            raise RunFailed("pa_apply exited with status %d" % code, self._tail(err))
        if self.deferred_signal is not None:
            raise Terminated("stopped by signal %d" % self.deferred_signal)
        return code, result

    @staticmethod
    def _tail(err):
        lines = [ln for ln in err.strip().splitlines() if ln.strip()]
        return [one_line(lines[-1])] if lines else []

    def undo(self, run_id):
        cmd = self.undo_cmd + ["--root", self.root, run_id]
        try:
            code, _, _ = run_process(cmd, timeout=UNDO_TIMEOUT)
        except (CommandMissing, CommandTimeout):
            return False
        return code == 0

    def undo_line(self, run_id):
        return "Undo: " + pc.PYTHON + " %s --root %s %s" % (
            shlex.quote(os.path.join(SCRIPTS, "pa_undo.py")), shlex.quote(self.root), run_id)

    def write_report(self, run_id, lines, last_line=None, keep_copy=True):
        """Write the report: the body redacted, ``last_line`` (the undo
        command, whose paths must stay intact) as written."""
        text = pc.redact("\n".join(lines))
        if last_line:
            text += "\n" + last_line
        text += "\n"
        if keep_copy:
            pc.write_text(self.state_path(os.path.join("reports", "%s.md" % run_id)), text)
        pc.write_text(self.state_path("last-report.md"), text)

    # -- outcomes

    def finish_unchanged(self):
        last = self.state.get("last_run")
        lines = ["No change since last run",
                 "Checked %s. Nothing changed in the folder or in its sessions%s."
                 % (local_time(self.started), " since run %s" % last if last else "")]
        carried = list(self.state.get("open") or [])
        carried_n = self.state.get("open_count")
        if not isinstance(carried_n, int) or carried_n < len(carried):
            carried_n = len(carried)
        if carried or self.notes:
            lines.append("Noticed, not handled (%d): carried over"
                         % (carried_n + len(self.notes)))
            lines += ["  - " + x for x in carried + self.notes]
        refused = list(self.state.get("refused") or [])
        if refused:
            lines.append("Refused (%d): carried over" % len(refused))
            lines += ["  - " + x for x in refused]
        _, questions = self.load_pending()
        open_q = [q for q in questions if question_is_open(q)]
        if open_q:
            lines.append("Needs your decision (%d):" % len(open_q))
            lines += ["  - " + _question_line(q) for q in open_q]
        report = self.state.get("last_report_run")
        if report and os.path.isfile(self.state_path(os.path.join("reports", report + ".md"))):
            lines.append("Report of that run: reports/%s.md" % report)
        self.write_report(None, lines, keep_copy=False)
        self.save_state(last_attempt_at=pa_sessions.iso_utc(self.started), last_status="no-change")
        print(lines[0])
        return EXIT_OK

    def fail(self, reason, details=(), outcome=None):
        """Leave a FAILED report. Never advances the fingerprint or the
        session cursor, so the next run tries again."""
        still = self.apply_run if self.apply_run and not self.rolled_back else None
        if outcome is None:
            outcome = ("changes of run %s are still applied" % still) if still else "nothing applied"
        verdict = "FAILED: %s, %s" % (one_line(reason, 240), outcome)
        print(verdict)
        if self.dry:
            for d in details:
                print("  " + d)
            return EXIT_FAILED
        try:
            os.makedirs(os.path.join(self.sd, "reports"), exist_ok=True)
            run_id = (still or self.report_id or self.run_id
                      or pc.new_run_id(self.root, self.config))
            lines = [verdict, "Run %s at %s" % (run_id, local_time(self.started))]
            lines += ["  " + d for d in details]
            lines += ["  " + n for n in self.notes]
            try:
                _, questions = read_pending(self.state_path("pending.json"))[:2]
                open_q = [q for q in questions if question_is_open(q)]
            except Exception:
                open_q = []
            if open_q:
                lines.append("Needs your decision (%d):" % len(open_q))
                lines += ["  - " + _question_line(q) for q in open_q]
            try:
                pruned, problems = prune_runs(self.sd, self.config.get("keep_runs", 30),
                                              protect=[run_id])
                self.pruned = sorted(set(pruned) | set(self.pruned_by_apply))
                if self.pruned:
                    lines.append("Pruned (%d): %s" % (len(self.pruned), ", ".join(self.pruned)))
                lines += ["  " + p for p in problems]
            except Exception:
                pass
            lines.append("The next run tries again.")
            self.write_report(run_id, lines, self.undo_line(still) if still else None)
            if not self.state_loaded:
                # failed before state.json was read: keep what it holds
                data, _ = _read_object(self.state_path("state.json"))
                if data is not None:
                    self.state, self.state_loaded = _clean_state(data), True
            if self.state_loaded:
                self.save_state(last_attempt_at=pa_sessions.iso_utc(self.started),
                                last_status="failed", last_report_run=run_id)
        except Exception as e:
            sys.stderr.write("could not write the FAILED report: %s\n" % one_line(e))
        return EXIT_FAILED

    # -- the pipeline

    def execute(self, config_error=None):
        pc.ensure_state(self.root, self.config)
        self.run_id = pc.new_run_id(self.root, self.config)
        trim_log(self.sd)
        self.state = self.load_state()
        if config_error:
            raise RunFailed("config.json cannot be used (%s)" % one_line(config_error, 160),
                            outcome="nothing applied")
        if self.args.every and planned_within(self.state, self.args.every):
            # the attempt is noted: a run that is not due yet is not an overdue one
            self.save_state(last_attempt_at=pa_sessions.iso_utc(self.started))
            print("Not due yet, last run %s" % self.state["last_planned_on"])
            return EXIT_OK
        fingerprint = pc.fingerprint(self.root, self.config)
        cursor = pa_sessions.parse_time(self.state.get("session_cursor"))
        digest_text, digest_ok = self.get_digest(
            cursor if cursor is not None else self.started - FIRST_LOOKBACK)
        if self.unchanged(fingerprint, digest_text):
            return self.finish_unchanged()

        scan = self.scan()
        pending_doc, questions = self.load_pending()
        prompt = build_planner_input(
            self.root, self.config, scan, digest_text,
            [q for q in questions if question_is_open(q)], self.state.get("refused") or (),
            now=self.started)
        # written before the call: a run killed half-way has used today's call too
        self.save_state(last_planned_on=today())
        plan = self.plan(prompt)
        if plan["actions"]:
            code, result = self.apply(plan)
        else:
            code, result = 0, read_apply_output("")

        refused = list(result["refused"])
        if result["applied"] is not None:
            done = list(result["applied"])
        elif code == 0:
            done = list(plan["actions"])
        else:
            done = actions_not_refused(plan["actions"], result["refused_raw"])
        if done is not None:
            done_n = len(done)
        elif result["applied_count"] is not None:
            done_n = result["applied_count"]
        else:
            done_n = max(len(plan["actions"]) - len(refused), 0)

        findings = scan["findings"]
        if done_n > 0:
            try:
                after = self.scan()
            except RunFailed as e:
                after = None
                self.notes.append("the rescan after applying failed (%s); open findings below "
                                  "are those from before the run" % e.reason)
            if after is not None:
                self.check_dead_pointers(scan, after, plan["actions"])
                findings = after["findings"]

        # -- step 8: pending, prune, report, state
        asked_before = set(q["id"] for q in questions)
        fresh_ids = set(q["id"] for q in plan["questions"] if q["id"] not in asked_before)
        # pa_apply may have recorded the plan's questions already: read again
        pending_doc, questions = self.load_pending()
        known = set(q["id"] for q in questions)
        missing = []
        for q in plan["questions"]:
            if q["id"] in known:
                continue
            known.add(q["id"])
            entry = dict(q)
            entry["asked"] = pc.now_iso()
            entry["run"] = self.apply_run or self.run_id
            missing.append(entry)
        if missing:
            items = pending_doc if isinstance(pending_doc, list) else \
                pending_doc["questions" if "questions" in pending_doc else "items"]
            items.extend(missing)
            pc.atomic_write_json(self.state_path("pending.json"), pending_doc)
            questions = questions + missing
        open_q = [q for q in questions if question_is_open(q)]

        report_id = self.apply_run or self.run_id
        pruned, problems = prune_runs(self.sd, self.config.get("keep_runs", 30),
                                      protect=[report_id])
        # pa_apply prunes too; every run that went is named, whoever removed it
        self.pruned = sorted(set(pruned) | set(self.pruned_by_apply))
        self.notes += problems

        noticed, noticed_n, info = self.noticed_lines(plan, result, scan["findings"], findings)
        open_n = noticed_n + len(open_q) + len(refused)
        lines = ["Applied %d change%s, %d open item%s"
                 % (done_n, "" if done_n == 1 else "s", open_n, "" if open_n == 1 else "s"),
                 "Run %s at %s%s" % (report_id, local_time(self.started),
                                     " — " + one_line(plan["run_note"]) if plan["run_note"] else "")]
        lines.append("Done (%d):" % done_n)
        lines += self.done_lines(done, report_id)
        lines.append("Noticed, not handled (%d):" % noticed_n)
        lines += ["  - " + x for x in noticed]
        lines.append("Needs your decision (%d):" % len(open_q))
        lines += ["  - " + _question_line(q, q["id"] in fresh_ids) for q in open_q]
        lines.append("Refused (%d):" % len(refused))
        lines += ["  - " + x for x in refused]
        if self.pruned:
            lines.append("Pruned (%d): %s" % (len(self.pruned), ", ".join(self.pruned)))
        lines += info
        has_journal = bool(self.apply_run) and done_n > 0
        self.write_report(report_id, lines,
                          self.undo_line(self.apply_run) if has_journal else "Undo: nothing to undo")

        changes = dict(
            fingerprint=pc.fingerprint(self.root, self.config) if done_n > 0 else fingerprint,
            last_run=report_id, last_run_at=pc.now_iso(),
            last_attempt_at=pa_sessions.iso_utc(self.started), last_status="applied",
            last_report_run=report_id, open=noticed[:200], open_count=noticed_n,
            refused=refused[:100],
            retry=any(TRANSIENT_REFUSAL_RE.search(x) for x in refused + result["notes"]))
        if digest_ok:
            # milliseconds: a message is in exactly one digest
            changes["session_cursor"] = pa_sessions.iso_utc(self.started, ms=True)
        self.save_state(**changes)
        print(lines[0])
        print("Report: %s" % self.state_path("last-report.md"))
        return EXIT_OK

    def check_dead_pointers(self, before, after, actions):
        """Step 7: a run that left new dead pointers is undone."""
        moves = [(_norm_ref(a.get("from")), _norm_ref(a.get("to"))) for a in actions
                 if a.get("op") == "move"]
        new = new_dead_pointers(before["findings"], after["findings"], moves)
        if not new:
            return
        what = "the run introduced %d dead pointer%s (%s)" % (
            len(new), "" if len(new) == 1 else "s",
            ", ".join("%s in %s" % (f.get("path"), f.get("rule_file")) for f in new[:5]))
        if self.apply_run and self.undo(self.apply_run):
            self.rolled_back = True
            raise RunFailed(what, outcome="rolled back")
        raise RunFailed(what + " and could not be undone automatically")

    def noticed_lines(self, plan, result, before, after):
        """Everything seen and not handled: the plan's observations, what
        pa_apply reported, the tool's own notes, and every finding still open
        that no observation already speaks for (one line per finding type).
        Returns ``(lines, number of items, info lines)``."""
        by_id = dict((f.get("id"), pc.finding_key(f)) for f in before)
        lines, covered = [], set()
        for o in plan["observations"]:
            about, fid = o.get("about"), o.get("finding")
            note = o.get("note") or "(no note)"
            text = "%s: %s" % (about, note) if about else note
            if fid:
                text += " (%s)" % fid
                if fid in by_id:
                    covered.add(by_id[fid])
            lines.append(one_line(text, 300))
        lines += result["notes"]
        lines += self.notes
        groups, order, info = {}, [], {}
        for f in after:
            kind, path = f.get("type") or "finding", f.get("path") or f.get("detail") or "?"
            if kind in INFO_FINDING_TYPES:
                info.setdefault(kind, []).append(str(path))
                continue
            if pc.finding_key(f) in covered:
                continue
            if kind not in groups:
                groups[kind] = []
                order.append(kind)
            groups[kind].append(pc.finding_where(f))
        count = len(lines)
        for kind in order:
            paths = groups[kind]
            count += len(paths)
            if len(paths) == 1:
                lines.append(one_line("%s: %s" % (kind, paths[0]), 300))
            else:
                lines.append("%s (%d): %s" % (kind, len(paths), _join_capped(paths)))
        info_lines = ["Info: %s (%d), left as they are: %s" % (k, len(v), _join_capped(v))
                      for k, v in info.items()]
        return lines, count, info_lines

    def done_lines(self, done, report_id):
        if done is None:
            return ["  see journal/%s.jsonl" % report_id]
        groups, order = {}, []
        for a in done:
            key = (a.get("class") or a.get("op")) if isinstance(a, dict) else None
            key = key if isinstance(key, str) and key else "other"
            if key not in groups:
                groups[key] = []
                order.append(key)
            groups[key].append(describe_action(a))
        out = []
        for key in order:
            items = groups[key]
            shown = "; ".join(items[:MAX_GROUP_ITEMS])
            if len(items) > MAX_GROUP_ITEMS:
                shown += "; +%d more" % (len(items) - MAX_GROUP_ITEMS)
            out.append("  %s (%d): %s" % (key, len(items), shown))
        return out

    def execute_dry(self, config_error=None):
        """Steps 2-5 and pa_apply.py --dry-run. Reads only; the plan goes to a
        temporary directory outside the project and is removed afterwards."""
        if config_error:
            raise RunFailed("config.json cannot be used (%s)" % one_line(config_error, 160),
                            outcome="nothing applied")
        print("Dry run for %s: nothing is changed." % self.root)
        if os.path.isdir(self.state_path(pc.LOCK_NAME)):
            print("Note: a run holds the lock right now.")
        self.state = self.load_state()
        fingerprint = pc.fingerprint(self.root, self.config)
        cursor = pa_sessions.parse_time(self.state.get("session_cursor"))
        digest_text, _ = self.get_digest(
            cursor if cursor is not None else self.started - FIRST_LOOKBACK)
        if self.unchanged(fingerprint, digest_text):
            print("No change since last run")
            print("A real run would stop here without calling the planner; "
                  "add --force to plan anyway.")
            return EXIT_OK
        scan = self.scan()
        doc, questions = self.load_pending()
        prompt = build_planner_input(
            self.root, self.config, scan, digest_text,
            [q for q in questions if question_is_open(q)], self.state.get("refused") or (),
            now=self.started)
        plan = self.plan(prompt)
        print("Plan: %s" % one_line(plan["run_note"] or "(no run note)"))
        print("Actions (%d):" % len(plan["actions"]))
        for i, a in enumerate(plan["actions"], 1):
            extra = "".join([" [%s]" % a["class"] if a.get("class") else "",
                             " — %s" % a["why"] if a.get("why") else "",
                             " (fixes %s)" % _fixes_text(a["fixes"]) if a.get("fixes") else ""])
            print("  %d. %s" % (i, one_line(describe_action(a) + extra, 300)))
        print("Observations (%d):" % len(plan["observations"]))
        for o in plan["observations"]:
            print("  - " + one_line("%s: %s" % (o.get("about") or "-",
                                                 o.get("note") or "(no note)"), 300))
        known = set(q["id"] for q in questions)
        fresh = [q for q in plan["questions"] if q["id"] not in known]
        print("Questions (%d):" % len(fresh))
        for q in fresh:
            print("  - " + _question_line(q))
        repeated = [q["id"] for q in plan["questions"] if q["id"] in known]
        if repeated:
            print("Already pending, not asked again: %s" % ", ".join(repeated))
        for n in self.notes:
            print("Note: " + n)
        cmd = self.apply_cmd + ["--root", self.root, "--plan", self.write_plan(plan),
                                "--mode", "unattended", "--dry-run"]
        try:
            code, out, err = run_process(cmd, timeout=APPLY_TIMEOUT)
        except CommandMissing as e:
            raise RunFailed("pa_apply could not be started (%s)" % one_line(e, 120),
                            outcome="nothing applied")
        except CommandTimeout:
            raise RunFailed("pa_apply --dry-run timed out", outcome="nothing applied")
        print("pa_apply --dry-run (exit code %d; what would be applied and refused):" % code)
        shown = pc.redact(out).rstrip("\n").splitlines()
        if len(shown) > 1 and shown[-1].lstrip().startswith("{") and _json_object(shown[-1]):
            shown.pop()                 # a machine-readable summary line
        for line in shown:
            print("  " + line)
        if code not in (0, 2):
            raise RunFailed("pa_apply --dry-run exited with status %d" % code, self._tail(err),
                            outcome="nothing applied")
        return EXIT_OK


# ------------------------------------------------------------ hook summary

def hook_lines(root, scheduled=True):
    """At most three lines for the session-start hook: the verdict of a report
    not shown yet, open questions, a run that is overdue (``scheduled`` only:
    a run that starts on opening is never overdue). Marks the report as
    shown."""
    try:
        config = pc.load_config(root)
    except Exception:
        config = copy.deepcopy(pc.DEFAULT_CONFIG)
    sd = str(pc.state_dir(root, config))
    if not os.path.isdir(sd):
        return []
    state, _ = _read_object(os.path.join(sd, "state.json"))
    state = _clean_state(state or {})
    lines = []
    rid = state.get("last_report_run")
    seen_path = os.path.join(sd, HOOK_SEEN)
    try:
        with open(seen_path, "r", encoding="utf-8") as f:
            seen = f.read(64).strip()
    except (OSError, UnicodeError):
        seen = ""
    if rid and rid != seen:
        verdict, shown = "", None
        for rel in (os.path.join("reports", rid + ".md"), "last-report.md"):
            try:
                with open(os.path.join(sd, rel), "r", encoding="utf-8", errors="replace") as f:
                    verdict = f.readline().strip()
            except OSError:
                continue
            if verdict:
                shown = rel
                break
        if verdict:
            lines.append("%s%s (run %s) — full report: %s"
                         % (HOOK_PREFIX, one_line(verdict, 160), rid, os.path.join(sd, shown)))
            try:
                with open(seen_path, "w", encoding="utf-8") as f:
                    f.write(rid + "\n")
            except OSError:
                pass
    _, questions, _ = read_pending(os.path.join(sd, "pending.json"))
    open_n = sum(1 for q in questions if question_is_open(q))
    if open_n:
        lines.append("%s%d question%s need%s your decision: %s"
                     % (HOOK_PREFIX, open_n, "" if open_n == 1 else "s",
                        "s" if open_n == 1 else "", os.path.join(sd, "pending.json")))
    last = pa_sessions.parse_time(state.get("last_attempt_at"))
    if scheduled and last is not None and time.time() - last > STALE_RUN_SECONDS:
        lines.append("%sno daily run since %s — check the schedule with pa_schedule.py status"
                     % (HOOK_PREFIX, local_time(last)))
    return lines[:3]


def hook_summary(root):
    """Print the hook lines. Never raises, never waits, always returns 0.
    Each is printed as one line: a line break inside the project's own path
    cannot turn it into two."""
    try:
        if isinstance(root, str) and os.path.isdir(root):
            for line in hook_lines(os.path.abspath(root)):
                print(" ".join(line.splitlines())[:400])
    except BaseException:
        pass
    return EXIT_OK


def hook_input():
    """The JSON object an agent's hook passes on stdin, or {}. Waits at most
    ``STDIN_WAIT`` seconds: some agents pass nothing and leave stdin open."""
    box = []

    def work():
        raw = b""
        try:
            while len(raw) < 1 << 20:
                part = os.read(0, 65536)
                raw += part
                try:
                    box.append(json.loads(raw.decode("utf-8", "replace")))
                    return
                except ValueError:
                    if not part:
                        return
        except (OSError, ValueError):
            pass
    t = threading.Thread(target=work, daemon=True)
    t.start()
    t.join(STDIN_WAIT)
    return box[0] if box and isinstance(box[0], dict) else {}


def not_an_opening(root, data, env):
    """Why this is not the user opening the project, or None. Such a session
    starts nothing and is shown nothing, so the report stays unread."""
    if env.get(BACKGROUND_ENV):
        return "started by a background run"
    if env.get("CLAUDE_CODE_ENTRYPOINT", "").startswith("sdk") \
            or env.get("CLAUDE_CODE_REMOTE") == "true":
        return "nobody is at the keyboard"
    if data.get("source") in ("compact", "fork"):
        return "the user is in the middle of something"
    cwd = data.get("cwd")
    if not isinstance(cwd, str) or not cwd:
        cwd = os.getcwd()
    here = os.path.realpath(cwd)
    while not os.path.samefile(here, root):     # not by name: the disk may ignore case
        up = os.path.dirname(here)
        if up == here:
            return "the session is in another folder"      # a copy of the project
        here = up
    return None


def why_not_start(root, config, every=1):
    """Why opening the project does not start a run now, or None."""
    if not pc.inside_root(root, pc.state_rel(root, config)):
        return "the state directory is outside the project"
    if pc.live_lock(root, config) is not None:
        return "a run is going on"
    state, _ = _read_object(os.path.join(str(pc.state_dir(root, config)), "state.json"))
    if planned_within(state, every):
        return "not due yet"
    return None


def start_background(root, config, every=1):
    """Start the daily run in a session of its own, so that closing the
    window does not stop it. Its output goes to the daily log."""
    sd = str(pc.state_dir(root, config))
    os.makedirs(sd, exist_ok=True)
    # the opened session's own marks must not reach the planner's session
    env = {k: v for k, v in os.environ.items()
           if k != "CLAUDECODE" and k not in SESSION_ENV}
    env[BACKGROUND_ENV] = "1"
    with open(os.path.join(sd, LOG_NAME), "ab") as log:
        subprocess.Popen([sys.executable or "python3", os.path.abspath(__file__),
                          "--root", root, "--every", str(every)],
                         stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                         cwd=root, env=env, start_new_session=True,
                         creationflags=pc.NO_WINDOW)


def show(lines, agent):
    """Print hook lines the way ``agent`` reads them; plain text by default."""
    text = "\n".join(" ".join(x.splitlines())[:400] for x in lines)
    if agent == "agy":           # accepts nothing but JSON
        text = json.dumps({"injectSteps": [{"systemMessage": {"systemMessage": text}}]}
                          if text else {}, ensure_ascii=False)
    elif agent == "codex" and text:      # takes text that starts with "[" for broken JSON
        text = json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart",
                                                  "additionalContext": text}}, ensure_ascii=False)
    elif agent == "grok" and text:
        text = json.dumps({"systemMessage": text}, ensure_ascii=False)
    if text:
        print(text)


def on_open(root, agent=None, every=None):
    """The session-start hook of the "when opened" choice. Never raises,
    always returns 0, does not wait for the run."""
    lines = []
    if os.environ.get("GROK_HOOK_EVENT"):       # Grok runs Claude Code's hooks as well
        agent = "grok"
    try:
        lines = _open(root, int(every) if str(every).isdigit() and int(every) else 1)
    except BaseException:
        pass
    try:
        show(lines, agent)
    except BaseException:
        pass
    return EXIT_OK


def _open(root, every):
    if not isinstance(root, str) or not os.path.isdir(root):
        return []
    root = os.path.abspath(root)
    if not_an_opening(root, hook_input(), os.environ) is not None:
        return []
    try:
        config = pc.load_config(root)
    except pc.ConfigError:
        config = copy.deepcopy(pc.DEFAULT_CONFIG)   # the run reports it
    record, _ = _read_object(os.path.join(str(pc.state_dir(root, config)), "schedule.json"))
    if (record or {}).get("when") != "open":    # uninstalled, but a user-wide hook line stayed
        return []
    if isinstance(record.get("every"), int) and record["every"] > 0:
        every = record["every"]         # a hook line added by hand may hold an older one
    lines = []
    if why_not_start(root, config, every) is None:
        try:
            start_background(root, config, every)
            lines.append(HOOK_PREFIX + "checking this folder in the background; files may move in "
                         "the next few minutes. If a path is gone, look for the file again before "
                         "recreating it.")
        except OSError as e:
            lines.append(HOOK_PREFIX + "the background run could not start (%s)" % one_line(e, 120))
    return lines + hook_lines(root, scheduled=False)


def _hook_root(argv, option="--root"):
    """The value of --root, read without argparse: a hook must not exit with
    a usage error whatever its command line looks like."""
    root = None
    for i, a in enumerate(argv):
        if a == option and i + 1 < len(argv):
            root = argv[i + 1]
        elif a.startswith(option + "="):
            root = a[len(option) + 1:]
    return root


# ------------------------------------------------------------ command line

def build_parser():
    ap = argparse.ArgumentParser(
        prog="pa_daily.py",
        description="The unattended daily run: scan, plan with the planner command, apply "
                    "through pa_apply.py --mode unattended, report. Exit codes: 0 done or no "
                    "change, 1 failed run (see last-report.md), 2 bad arguments, 5 another "
                    "run holds the lock.")
    ap.add_argument("--root", required=True, help="project folder")
    ap.add_argument("--dry-run", action="store_true",
                    help="plan, show the plan and what pa_apply.py would apply and refuse; "
                         "change nothing, the state directory included")
    ap.add_argument("--force", action="store_true",
                    help="plan even when neither the folder nor its sessions changed")
    ap.add_argument("--hook-summary", action="store_true",
                    help="print at most three lines when a report is unread, questions are "
                         "pending or the run is overdue; nothing otherwise (for a "
                         "SessionStart hook)")
    ap.add_argument("--on-open", action="store_true",
                    help="for a session-start hook: print those lines, start the run in the "
                         "background unless it is not due yet (--every, default 1), return at once")
    ap.add_argument("--agent", help="with --on-open: the agent whose hook this is, for the "
                                    "output format it reads")
    ap.add_argument("--every", type=int, metavar="DAYS",
                    help="stop when a run called the planner in the last DAYS days (1: today)")
    ap.add_argument("--planner-cmd", help="planner command for this run instead of config "
                                          "planner_cmd (one shell-style string)")
    ap.add_argument("--scan-cmd", help="command used instead of pa_scan.py "
                                       "(also $PA_SCAN_CMD); --root is appended")
    ap.add_argument("--apply-cmd", help="command used instead of pa_apply.py "
                                        "(also $PA_APPLY_CMD); --root --plan --mode are appended")
    ap.add_argument("--undo-cmd", help="command used instead of pa_undo.py "
                                       "(also $PA_UNDO_CMD); --root and the run id are appended")
    return ap


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--hook-summary" in argv:
        return hook_summary(_hook_root(argv))
    if "--on-open" in argv:
        return on_open(_hook_root(argv), _hook_root(argv, "--agent"), _hook_root(argv, "--every"))
    args = build_parser().parse_args(argv)
    if not os.path.isdir(args.root):
        sys.stderr.write("not a directory: %s\n" % args.root)
        return EXIT_USAGE
    if args.every is not None and args.every < 1:
        sys.stderr.write("--every must be 1 or more\n")
        return EXIT_USAGE
    root = os.path.abspath(args.root)
    config_error = None
    try:
        config = pc.load_config(root)
    except pc.ConfigError as e:
        # still leave a visible FAILED report, in the default place
        config_error = str(e)
        config = copy.deepcopy(pc.DEFAULT_CONFIG)
        env = os.environ.get(pc.STATE_DIR_ENV)
        if env and pc.norm_rel(env):
            config["state_dir"] = pc.norm_rel(env)

    # pruning removes things under the state directory: it has to be the project's own
    if not pc.inside_root(root, pc.state_rel(root, config)):
        sys.stderr.write("FAILED: the state directory resolves outside the project: %s\n"
                         % pc.state_dir(root, config))
        return EXIT_FAILED

    try:
        run = Run(root, config, args, dry=bool(args.dry_run))
    except ValueError as e:               # a command option that cannot be split
        sys.stderr.write("bad command option: %s\n" % e)
        return EXIT_USAGE

    if args.dry_run:
        try:
            return run.execute_dry(config_error)
        except RunFailed as e:
            return run.fail(e.reason, e.details, e.outcome)
        except Exception as e:
            return run.fail("internal error (%s: %s)" % (type(e).__name__, one_line(e, 160)),
                            outcome="nothing changed")
        finally:
            run.cleanup()

    try:
        locked = pc.acquire_lock(root, config)
    except OSError as e:
        sys.stderr.write("FAILED: the state directory cannot be written (%s)\n" % e)
        return EXIT_FAILED
    if not locked:
        sys.stderr.write("another run holds the lock in %s\n" % pc.state_dir(root, config))
        return EXIT_LOCKED
    previous = {}
    for sig in [getattr(signal, n) for n in ("SIGTERM", "SIGHUP") if hasattr(signal, n)]:
        try:
            previous[sig] = signal.signal(sig, run.on_signal)
        except (ValueError, OSError):
            pass
    try:
        try:
            return run.execute(config_error)
        except RunFailed as e:
            return run.fail(e.reason, e.details, e.outcome)
        except (Terminated, KeyboardInterrupt) as e:
            return run.fail(str(e) or "interrupted")
        except BaseException as e:
            # a crash anywhere still leaves a report and frees the lock
            return run.fail("internal error (%s: %s)" % (type(e).__name__, one_line(e, 160)))
    finally:
        for sig, handler in previous.items():
            try:
                signal.signal(sig, handler)
            except (ValueError, OSError):
                pass
        run.cleanup()
        pc.release_lock(root, config)


if __name__ == "__main__":
    sys.exit(main())
