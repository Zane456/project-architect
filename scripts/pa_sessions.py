#!/usr/bin/env python3
"""Digest of the agent's recent sessions in one project.

    python3 pa_sessions.py --root <project> --since <ISO time>
                           [--sessions-dir <dir>] [--max-chars N]

Read-only. Prints, per session, its id and date, then what the user typed
and what the assistant answered in plain text, then one line with the
project paths the session's tool calls named, "paths touched by session
<id>: a, b". They come from the file_path, path, notebook_path and paths
input fields of tool_use blocks: only paths inside the project root, each
relative to it, deduplicated in first-touch order, at most 50 per session
(then "+N more"). That line holds paths only (no file content, no tool
result) and is not redacted: a plan must be able to name a path.
Tool calls, tool results, thinking, side-chain (sub-agent), meta,
compaction-summary and API-error lines are dropped; every message is
redacted, trimmed, and the whole digest is capped, the touched-paths line
included. Prints nothing when no session of this project has a message or
a tool call newer than --since.

Where transcripts are looked for, first hit wins:
1. --sessions-dir;
2. "sessions_dir" in config.json;
3. <agent home>/projects/<encoded>, where <agent home> is $CLAUDE_CONFIG_DIR
   or ~/.claude and <encoded> is the absolute project path with every
   character that is not an ASCII letter or digit replaced by "-"; plus the
   directories next to it named <encoded>-..., which hold the sessions that
   were started in a sub-folder of the project.
With 3 the transcripts of Codex ($CODEX_HOME or ~/.codex), pi
($PI_CODING_AGENT_DIR or ~/.pi/agent) and Grok ($GROK_HOME or ~/.grok) that
were started in the project are read too, each with the agent's name in its
heading. Antigravity keeps its conversations in a form this script does not
read; how many there were is counted.
Different paths can encode to the same name, so a transcript is used only
when the "cwd" recorded in its lines is the project root or lies inside it.

If config.json sets "session_digest_cmd", that command replaces the reader:
it runs in the project root with PA_PROJECT_ROOT and PA_SINCE (UTC, ISO) in
its environment, and its standard output is redacted and capped the same way.

Standard library only, Python 3.9+.
"""
import argparse
import datetime
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import unicodedata
from urllib.parse import quote, unquote

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pa_common as pc  # noqa: E402

DEFAULT_MAX_CHARS = 12000
DIGEST_CMD_TIMEOUT = 120
# (user limit, assistant limit) per message, tried in order until the digest fits;
# 0 drops that side altogether.
TRIM_LEVELS = ((700, 400), (350, 200), (180, 100), (100, 0))
PRE_REDACT_MARGIN = 512   # extra chars kept past per-message limit so straddling secrets redact whole
SHORT_ID = 8
TOUCHED_PREFIX = "paths touched by session "   # opens the one line per session; never redacted
MAX_TOUCHED_PATHS = 50          # listed per session; the rest are only counted
MAX_PATH_CHARS = 4096                          # longer tool input is not a path
_PATH_FIELDS = ("file_path", "path", "notebook_path")


class DigestError(Exception):
    """The digest could not be produced (bad command, unreadable directory)."""


# ------------------------------------------------------------------- time

_TIME_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})"
    r"(?:[T ](\d{2}):(\d{2})(?::(\d{2})(?:[.,](\d+))?)?)?"
    r"\s*(Z|z|[+-]\d{2}:?\d{2})?$")


def parse_time(value):
    """Epoch seconds for an ISO time, or None when it cannot be read.

    Accepted: "2026-01-02", "2026-01-02T03:04", "2026-01-02 03:04:05.678",
    each optionally followed by "Z" or an offset such as "+08:00". Without a
    zone the time is local. A bare number is taken as epoch seconds
    (milliseconds when it is too large to be seconds).
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) / 1000.0 if value > 1e11 else float(value)
    if not isinstance(value, str):
        return None
    m = _TIME_RE.match(value.strip())
    if not m:
        return None
    y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    h, mi, s = int(m.group(4) or 0), int(m.group(5) or 0), int(m.group(6) or 0)
    frac = float("0." + m.group(7)) if m.group(7) else 0.0
    zone = m.group(8)
    try:
        dt = datetime.datetime(y, mo, d, h, mi, s)
        if zone is None:
            return time.mktime(dt.timetuple()) + frac
        if zone in ("Z", "z"):
            minutes = 0
        else:
            digits = zone[1:].replace(":", "")
            minutes = int(digits[:2]) * 60 + int(digits[2:])
            if zone[0] == "-":
                minutes = -minutes
        tz = datetime.timezone(datetime.timedelta(minutes=minutes))
        return dt.replace(tzinfo=tz).timestamp() + frac
    except (ValueError, OverflowError, OSError):
        return None


def iso_utc(epoch, ms=False):
    """``YYYY-MM-DDTHH:MM:SSZ`` for epoch seconds; with ``ms`` the
    milliseconds are kept (``...:SS.mmmZ``)."""
    whole = int(epoch // 1)
    text = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(whole))
    if ms:
        text += ".%03d" % min(int((epoch - whole) * 1000), 999)
    return text + "Z"


# -------------------------------------------------------------- redaction

_CHAT_PREFIX_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:sk|gh[pousr]|xox[a-z])[-_](?=[A-Za-z0-9_-]*\d)[A-Za-z0-9_-]{6,}")
_CHAT_BEARER_RE = re.compile(r"\b(bearer)([ \t]+)(?=\S*[\d._~+/=-])([A-Za-z0-9._~+/=-]{8,})", re.I)
_CHAT_ASSIGN_RE = re.compile(
    r"(?<![A-Za-z0-9_])([A-Z0-9_]*(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|PWD)[A-Z0-9_]*)"
    r"([ \t]*=[ \t]*)(\"[^\"\n]*\"|'[^'\n]*'|[^\s\"'`,;]+)")
_NOT_A_SECRET_RE = re.compile(r"^[\"']?(?:\$|<|\[redacted\]|\.\.\.|…|true$|false$|null$|none$)", re.I)


def redact_chat(text):
    """``pa_common.redact`` plus a tighter net for chat text, where people
    paste short keys: ``sk-``/``ghp_`` style prefixes of any length that hold
    a digit, anything after ``Bearer``, and every ALL_CAPS ``..KEY=`` /
    ``..TOKEN=`` / ``..SECRET=`` / ``..PASSWORD=`` assignment."""
    if not isinstance(text, str) or not text:
        return text
    text = pc.redact(text)
    text = _CHAT_PREFIX_RE.sub(pc.REDACTED, text)
    text = _CHAT_BEARER_RE.sub(lambda m: m.group(1) + m.group(2) + pc.REDACTED, text)

    def assign(m):
        if _NOT_A_SECRET_RE.match(m.group(3)):
            return m.group(0)
        return m.group(1) + m.group(2) + pc.REDACTED
    return _CHAT_ASSIGN_RE.sub(assign, text)


# ------------------------------------------------------- where to look

def encode_project_path(path):
    """The directory name the agent derives from a project path."""
    return re.sub(r"[^A-Za-z0-9]", "-", path)


def agent_home():
    return os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude")


def default_sessions_dirs(root):
    """Candidate transcript directories for ``root``: the one derived from
    the path as given, the one for its real path when a symlink makes them
    differ, and every existing directory whose name continues one of those
    with "-": that is where sessions started in a sub-folder are kept. A
    sibling project with a longer name matches too; the "cwd" check on each
    transcript sorts those out."""
    base = os.path.join(agent_home(), "projects")
    names = []
    for p in (os.path.abspath(str(root)), os.path.realpath(str(root))):
        for form in (p, pc.nfc(p), unicodedata.normalize("NFD", p)):
            name = encode_project_path(form)
            if name not in names:
                names.append(name)
    out = [os.path.join(base, n) for n in names]
    try:
        present = sorted(os.listdir(base))
    except OSError:
        present = []
    for entry in present:
        if any(entry.startswith(n + "-") for n in names):
            d = os.path.join(base, entry)
            if d not in out and os.path.isdir(d):
                out.append(d)
    return out


def sessions_dirs(root, config=None, override=None):
    """The directories to read, by the precedence in the module docstring."""
    if override:
        return [os.path.abspath(os.path.expanduser(override))]
    configured = (config or {}).get("sessions_dir")
    if configured:
        p = os.path.expanduser(configured)
        if not os.path.isabs(p):
            p = os.path.join(str(root), p)
        return [os.path.abspath(p)]
    return default_sessions_dirs(root)


# --------------------------------------------------------- reading lines

_DROP_TAGS = (
    "system-reminder", "local-command-stdout", "local-command-stderr",
    "local-command-caveat", "command-message", "bash-stdout", "bash-stderr",
    "task-notification", "user-prompt-submit-hook",
    "ide_opened_file", "ide_selection", "ide_diagnostics",
)
_DROP_START_RE = re.compile(r"<(" + "|".join(_DROP_TAGS) + r")\b")
_CAVEAT_PREFIX = "Caveat: The messages below were generated by the user while running local commands"
_INTERRUPT_RE = re.compile(r"^\[Request interrupted by user[^\]]*\]$")
# Lines the agent writes for itself: never something the user typed or was told.
_SKIP_FLAGS = ("isSidechain", "isMeta", "isCompactSummary", "isVisibleInTranscriptOnly",
               "isApiErrorMessage")


def _strip_drop_blocks(text):
    """Remove wrapped agent blocks in linear time even on many unclosed tags."""
    if "</" not in text:
        return text
    out = []
    pos = 0
    search_from = 0
    no_close = set()
    while True:
        m = _DROP_START_RE.search(text, search_from)
        if m is None:
            out.append(text[pos:])
            break
        tag = m.group(1)
        if tag in no_close:
            search_from = m.end()
            continue
        gt = text.find(">", m.end())
        if gt < 0:
            out.append(text[pos:])
            break
        close_tok = "</" + tag + ">"
        end = text.find(close_tok, gt + 1)
        if end < 0:
            no_close.add(tag)
            search_from = m.end()
            continue
        out.append(text[pos:m.start()])
        out.append(" ")
        pos = end + len(close_tok)
        search_from = pos
    return "".join(out)


def _unwrap_tag(text, tag, prefix=""):
    """Replace ``<tag>body</tag>`` with ``prefix + body.strip() + ' '`` in linear time."""
    open_tok = "<" + tag + ">"
    if open_tok not in text:
        return text
    close_tok = "</" + tag + ">"
    out = []
    pos = 0
    while True:
        start = text.find(open_tok, pos)
        if start < 0:
            out.append(text[pos:])
            break
        body_start = start + len(open_tok)
        end = text.find(close_tok, body_start)
        if end < 0:
            out.append(text[pos:])
            break
        out.append(text[pos:start])
        out.append(prefix + text[body_start:end].strip() + " ")
        pos = end + len(close_tok)
    return "".join(out)


def _squash(text):
    return " ".join(text.split())


def _clean_user(text):
    """What the user typed, without the wrappers the agent adds around it."""
    if text.lstrip().startswith(_CAVEAT_PREFIX):
        return ""
    text = _strip_drop_blocks(text)
    text = _unwrap_tag(text, "command-name")
    text = _unwrap_tag(text, "command-args")
    text = _unwrap_tag(text, "bash-input", "! ")
    text = _squash(text)
    return "" if _INTERRUPT_RE.match(text) else text


def _text_of(content, role):
    """Plain text of a message: a string, or the "text" blocks of a list.
    tool_use, tool_result, thinking, images and unknown blocks are dropped."""
    if isinstance(content, str):
        pieces = [content]
    elif isinstance(content, list):
        pieces = [b["text"] for b in content
                  if isinstance(b, dict) and b.get("type") == "text"
                  and isinstance(b.get("text"), str)]
    else:
        return ""
    if role == "user":
        return _squash(" ".join(p for p in (_clean_user(x) for x in pieces) if p))
    return _squash(" ".join(pieces))


def _inside(cwd, root_real, cache):
    if cwd not in cache:
        real = pc.nfc(os.path.realpath(cwd))
        cache[cwd] = (real == root_real
                      or real.startswith(root_real.rstrip(os.sep) + os.sep))
    return cache[cwd]


def _touched_rel(raw, cwd, root_real, cache):
    """A path a tool call named, as it goes on the touched-paths line:
    relative to the project root, after symlinks are resolved and the name is
    in NFC. None when it is not a string, is empty or far too long for a
    path, or is the root itself or lies outside it. A relative path is taken
    as the tool takes it: relative to the session's ``cwd``."""
    if not isinstance(raw, str) or not raw or len(raw) > MAX_PATH_CHARS or "\0" in raw:
        return None
    full = os.path.expanduser(raw)
    if not os.path.isabs(full):
        if not cwd:
            return None
        full = os.path.join(cwd, full)
    if full not in cache:
        rel = None
        base = root_real.rstrip(os.sep)
        try:
            real = pc.nfc(os.path.realpath(full))
        except (OSError, ValueError):
            pass
        else:
            if real.startswith(base + os.sep):
                # one line of the digest: whitespace in a name cannot start another
                rel = _squash(real[len(base) + 1:].replace(os.sep, "/")) or None
        cache[full] = rel
    return cache[full]


def _touched_paths(content, cwd, root_real, cache):
    """Project-relative paths named by the ``tool_use`` blocks of a message's
    ``content``, in first-touch order. Only the ``file_path``, ``path``,
    ``notebook_path`` and ``paths`` input fields are read: no other argument,
    no tool result, no file content. Not redacted: paths are not secrets,
    and a plan must be able to name them."""
    out, seen = [], set()
    if not isinstance(content, list):
        return out
    for b in content:
        if not isinstance(b, dict) or b.get("type") != "tool_use":
            continue
        inp = b.get("input")
        if not isinstance(inp, dict):
            continue
        given = [inp.get(k) for k in _PATH_FIELDS]
        if isinstance(inp.get("paths"), list):
            given += inp["paths"]
        for raw in given:
            rel = _touched_rel(raw, cwd, root_real, cache)
            if rel is not None and rel not in seen:
                seen.add(rel)
                out.append(rel)
    return out


def read_transcript(path, since, root_real, seen=None, cache=None):
    """Messages of one transcript newer than ``since``.

    Returns ``(messages, belongs)``. ``belongs`` is False when no line of the
    file carries a "cwd" at or inside the project root; such a transcript is
    another project's (or cannot be verified) and yields no message. A line
    without "cwd" inherits the answer of the last line that had one. Each
    message is a dict: session, ts (epoch), role, text (already redacted)
    and paths (the project paths its tool calls named; not redacted). A
    message that only calls tools is kept, with an empty text, when it names
    a path.
    """
    root_real = pc.nfc(root_real)
    seen = set() if seen is None else seen
    cache = {} if cache is None else cache
    path_cache = {}
    out = []
    belongs = False
    current = None
    current_cwd = None      # the last "cwd" read: a relative tool path is relative to it
    fallback_id = os.path.basename(path)
    if fallback_id.endswith(".jsonl"):
        fallback_id = fallback_id[:-6]
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            if '"user"' not in line and '"assistant"' not in line:
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if not isinstance(d, dict) or d.get("type") not in ("user", "assistant"):
                continue
            cwd = d.get("cwd")
            if isinstance(cwd, str) and cwd:
                current = _inside(cwd, root_real, cache)
                current_cwd = cwd
                belongs = belongs or current
            if not current:
                continue
            # a run a program started (`claude -p`): nobody typed its prompt
            if d.get("entrypoint") == "sdk-cli" or any(d.get(flag) is True for flag in _SKIP_FLAGS):
                continue
            msg = d.get("message")
            if not isinstance(msg, dict) or msg.get("role") != d["type"]:
                continue
            ts = parse_time(d.get("timestamp"))
            if ts is None or ts <= since:
                continue
            uid = d.get("uuid")
            if isinstance(uid, str) and uid:
                if uid in seen:
                    continue
                seen.add(uid)
            paths = _touched_paths(msg.get("content"), current_cwd, root_real, path_cache)
            text = _text_of(msg.get("content"), d["type"])
            if not text and not paths:
                continue
            sid = d.get("sessionId")
            if not isinstance(sid, str) or not sid:
                sid = fallback_id
            limit = TRIM_LEVELS[0][0] if d["type"] == "user" else TRIM_LEVELS[0][1]
            if len(text) > limit + PRE_REDACT_MARGIN:
                text = text[:limit + PRE_REDACT_MARGIN]
            out.append({"session": sid, "ts": ts, "role": d["type"], "text": redact_chat(text),
                        "paths": paths})
    return out, belongs


def collect(root, since, dirs):
    """Read every transcript in ``dirs`` touched after ``since``.

    Returns ``(sessions, info)``: ``sessions`` is a list of
    ``(session_id, [messages])`` ordered by first message; ``info`` counts
    ``files`` read, ``foreign`` transcripts skipped because their cwd is not
    this project, and ``messages`` kept (those that carry text).
    """
    root_real = pc.nfc(os.path.realpath(str(root)))
    files = []
    for d in dirs:
        try:
            names = sorted(os.listdir(d))
        except OSError:
            continue
        for name in names:
            if not name.endswith(".jsonl"):
                continue
            p = os.path.join(d, name)
            try:
                st = os.stat(p)
            except OSError:
                continue
            if not os.path.isfile(p) or st.st_mtime + 1 < since:
                continue
            files.append((st.st_mtime, p))
    by_session = {}
    info = {"files": 0, "foreign": 0, "messages": 0}
    seen, cache = set(), {}
    for _, p in sorted(files):
        try:
            messages, belongs = read_transcript(p, since, root_real, seen, cache)
        except OSError:
            continue
        info["files"] += 1
        if not belongs:
            info["foreign"] += 1
            continue
        for m in messages:
            by_session.setdefault(m["session"], []).append(m)
    sessions = []
    for sid, messages in by_session.items():
        messages.sort(key=lambda m: m["ts"])
        sessions.append((sid, messages))
        info["messages"] += sum(1 for m in messages if m["text"])
    sessions.sort(key=lambda item: (item[1][0]["ts"], item[0]))
    return sessions, info


# ---------------------------------------------------- agents other than Claude Code
#
# Each reader yields (session id, cwd, [(epoch, role, text, [paths])]) for the
# transcripts of one agent touched after ``since``. The formats are the agents'
# own and not documented; what does not look as expected is passed over.

def _home(var, *default):
    return os.environ.get(var) or os.path.join(os.path.expanduser("~"), *default)


def _fresh(top, name_ok, since):
    for folder, dirs, names in os.walk(top):
        dirs.sort()
        for n in sorted(names):
            p = os.path.join(folder, n)
            try:
                if name_ok(n) and os.stat(p).st_mtime + 1 >= since:
                    yield p
            except OSError:
                continue


_unreadable = []         # transcripts no line could be read from, in this process


def _json_lines(path):
    try:
        f = open(path, "r", encoding="utf-8", errors="replace")
    except OSError:
        _unreadable.append(path)
        return
    with f:
        for line in f:
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if isinstance(d, dict):
                yield d


def _dict(v):
    return v if isinstance(v, dict) else {}


def _pieces(content):
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        content = [content]
    return " ".join(b["text"] for b in content or () if isinstance(b, dict)
                    and b.get("type") in ("text", "Text", "input_text", "output_text")
                    and isinstance(b.get("text"), str)) if isinstance(content, list) else ""


def read_codex(since, wanted):
    """``$CODEX_HOME/sessions/**/rollout-*.jsonl``."""
    top = os.path.join(_home("CODEX_HOME", ".codex"), "sessions")
    for p in _fresh(top, lambda n: n.endswith(".jsonl"), since):
        sid = cwd = None
        out, old = [], []
        for d in _json_lines(p):
            pl = _dict(d.get("payload"))
            if d.get("type") == "session_meta":
                source = pl.get("source")
                # helpers, and runs a program started: nobody typed those prompts
                if pl.get("thread_source") == "subagent" or isinstance(source, dict) or source == "exec":
                    break
                sid, cwd = pl.get("id") or pl.get("session_id"), pl.get("cwd")
                if not isinstance(cwd, str) or not wanted(cwd):
                    break
            elif d.get("type") == "event_msg" and cwd:
                ts, kind, item = parse_time(d.get("timestamp")), pl.get("type"), _dict(pl.get("item"))
                if kind == "item_completed":
                    what = item.get("type")
                    if what in ("UserMessage", "AgentMessage"):
                        out.append((ts, "user" if what == "UserMessage" else "assistant",
                                    _pieces(item.get("content")), []))
                    elif what == "FileChange":
                        ch = item.get("changes")
                        out.append((ts, "assistant", "", list(ch) if isinstance(ch, dict) else []))
                elif kind in ("user_message", "agent_message") and isinstance(pl.get("message"), str):
                    old.append((ts, "user" if kind == "user_message" else "assistant", pl["message"], []))
        if cwd and (out or old):
            # older versions write only the plain events, some write both
            yield sid, cwd, out if any(m[2] for m in out) else out + old


def read_pi(since, wanted):
    """``$PI_CODING_AGENT_DIR/sessions/<folder>/*.jsonl``."""
    top = os.path.join(_home("PI_CODING_AGENT_DIR", ".pi", "agent"), "sessions")
    for p in _fresh(top, lambda n: n.endswith(".jsonl"), since):
        sid = cwd = None
        out = []
        for d in _json_lines(p):
            if d.get("type") == "session":
                sid, cwd = d.get("id"), d.get("cwd")
                if not isinstance(cwd, str) or not wanted(cwd):
                    cwd = None
                    break
            elif d.get("type") == "message" and cwd:
                m = _dict(d.get("message"))
                if m.get("role") not in ("user", "assistant"):
                    continue
                paths = [a[k] for b in m.get("content") or () if isinstance(b, dict)
                         and b.get("type") == "toolCall" for a in [_dict(b.get("arguments"))]
                         for k in _PATH_FIELDS if isinstance(a.get(k), str)] \
                    if isinstance(m.get("content"), list) else []
                out.append((parse_time(d.get("timestamp")), m["role"], _pieces(m.get("content")), paths))
        if cwd and out:
            yield sid, cwd, out


def read_grok(since, wanted):
    """``$GROK_HOME/sessions/<folder>/<id>/updates.jsonl``; the folder of the
    session is in ``summary.json`` beside it."""
    top = os.path.join(_home("GROK_HOME", ".grok"), "sessions")
    for p in _fresh(top, lambda n: n == "updates.jsonl", since):
        try:
            with open(os.path.join(os.path.dirname(p), "summary.json"), "rb") as f:
                doc = _dict(json.loads(f.read().decode("utf-8")))
            info = {} if doc.get("session_kind") == "headless" else _dict(doc.get("info"))
        except (OSError, ValueError):
            continue
        cwd = info.get("cwd")
        if not isinstance(cwd, str) or not wanted(cwd):
            continue
        out = []
        for d in _json_lines(p):
            u = _dict(_dict(d.get("params")).get("update"))
            kind, ts = u.get("sessionUpdate"), parse_time(d.get("timestamp"))
            if kind in ("user_message_chunk", "agent_message_chunk"):
                role, text = ("user" if kind[0] == "u" else "assistant"), _pieces(u.get("content"))
                if out and out[-1][1] == role and not out[-1][3]:       # one message, in pieces
                    out[-1] = (out[-1][0], role, out[-1][2] + text, [])
                else:
                    out.append((ts, role, text, []))
            elif kind == "tool_call":
                raw = _dict(u.get("rawInput"))
                paths = [raw[k] for k in _PATH_FIELDS if isinstance(raw.get(k), str)]
                if paths:
                    out.append((ts, "assistant", "", paths))
        if out:
            yield info.get("id"), cwd, out


OTHER_AGENTS = (("Codex", read_codex), ("pi", read_pi), ("Grok", read_grok))


def unread_agents(root_real, since):
    """Agents that worked in this project after ``since`` and whose
    transcripts no reader here can open: ``[(agent, sessions)]``."""
    out = []
    db = os.path.join(os.path.expanduser("~"), ".gemini", "antigravity-cli", "conversation_summaries.db")
    if os.path.isfile(db):
        try:
            con = sqlite3.connect("file:%s?mode=ro" % quote(db), uri=True, timeout=2)
            try:
                rows = con.execute("SELECT workspace_uris, last_modified_time FROM conversation_summaries "
                                   "ORDER BY last_modified_time DESC LIMIT 500").fetchall()
            finally:
                con.close()
            n = 0
            for uris, at in rows:
                ts = parse_time(at)
                if ts is None:
                    ts = parse_time(re.sub(r"(\.\d{1,6})\d*", r"\1", str(at)))
                text = pc.nfc(unquote(str(uris)))
                if ts is not None and ts > since and re.search(
                        re.escape(pc.posix(root_real)) + r"(?=[/\"'\],\s]|$)", text,
                        re.I if pc.WINDOWS else 0):
                    n += 1
            if n:
                out.append(("Antigravity", n))
        except (sqlite3.Error, OSError, ValueError):
            pass
    return out


def collect_others(root, since):
    """``(sessions, counts, failed)`` of the other agents: the first in the form
    ``collect`` returns, the last ``[(agent, transcripts not read)]``."""
    root_real = pc.nfc(os.path.realpath(str(root)))
    cache, path_cache = {}, {}
    sessions, counts, failed = [], {}, []
    for agent, reader in OTHER_AGENTS:
        del _unreadable[:]
        try:
            for sid, cwd, messages in reader(since, lambda c: _inside(c, root_real, cache)):
                sid = "%s" % (sid or "unknown")
                kept = []
                for ts, role, text, paths in messages:
                    if ts is None or ts <= since:
                        continue
                    text = _clean_user(text) if role == "user" else _squash(text)
                    text = text[:TRIM_LEVELS[0][0 if role == "user" else 1] + PRE_REDACT_MARGIN]
                    rels = [r for r in (_touched_rel(x, cwd, root_real, path_cache) for x in paths) if r]
                    if text or rels:
                        kept.append({"session": sid, "ts": ts, "role": role, "text": redact_chat(text),
                                     "paths": list(dict.fromkeys(rels)), "agent": agent})
                if kept:
                    kept.sort(key=lambda m: m["ts"])
                    sessions.append((sid, kept))
                    counts[agent] = counts.get(agent, 0) + 1
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            _unreadable.append(None)         # a format this reader does not know
        if _unreadable:
            failed.append((agent, len(_unreadable)))
    return sessions, counts, failed


# -------------------------------------------------------------- rendering

def _trim(text, limit):
    if len(text) <= limit:
        return text
    return text[:max(limit - 1, 0)].rstrip() + "…"


def _short(sid, agent=None):
    return sid[-SHORT_ID:] if agent and len(sid) > SHORT_ID else sid[:SHORT_ID]


def _touched_line(sid, messages):
    """The one line of a session with the paths its tool calls named (the
    module docstring says which), or None when it named none."""
    paths, seen = [], set()
    for m in messages:
        for p in m.get("paths") or ():
            if p not in seen:
                seen.add(p)
                paths.append(p)
    if not paths:
        return None
    text = ", ".join(paths[:MAX_TOUCHED_PATHS])
    if len(paths) > MAX_TOUCHED_PATHS:
        text += " … +%d more" % (len(paths) - MAX_TOUCHED_PATHS)
    return TOUCHED_PREFIX + "%s: %s" % (_short(sid, messages[0].get("agent")), text)


def _render(sessions, since, user_limit, assistant_limit):
    total = sum(1 for _, messages in sessions for m in messages if m["text"])
    lines = ["Sessions in this project since %s: %d session(s), %d message(s). "
             "Times are local." % (time.strftime("%Y-%m-%d %H:%M", time.localtime(since)),
                                   len(sessions), total)]
    for sid, messages in sessions:
        first = time.localtime(messages[0]["ts"])
        agent = messages[0].get("agent")
        # these agents number sessions by time: only the end of the id tells them apart
        lines.append("## session %s · %s%s" % (_short(sid, agent), time.strftime("%Y-%m-%d", first),
                                               " · " + agent if agent else ""))
        for m in messages:
            limit = user_limit if m["role"] == "user" else assistant_limit
            if limit <= 0 or not m["text"]:
                continue
            lines.append("[%s] %s: %s" % (time.strftime("%H:%M", time.localtime(m["ts"])),
                                          m["role"], _trim(m["text"], limit)))
        # last line of the session: when the digest is capped, the newest lines stay
        touched = _touched_line(sid, messages)
        if touched:
            lines.append(touched)
    return "\n".join(lines) + "\n"


def cap_text(text, max_chars):
    """Cut ``text`` to ``max_chars`` keeping its first line and its newest
    (last) lines, with a note where older material was dropped."""
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    lines = text.rstrip("\n").split("\n")
    head = lines[0]
    note = "[older messages omitted: digest capped at %d characters]" % max_chars
    budget = max_chars - len(head) - len(note) - 3
    kept = []
    for line in reversed(lines[1:]):
        if len(line) + 1 > budget:
            break
        kept.append(line)
        budget -= len(line) + 1
    out = "\n".join([head, note] + kept[::-1]) + "\n"
    return out if len(out) <= max_chars else out[:max_chars]


def render(sessions, since, max_chars=DEFAULT_MAX_CHARS):
    """The digest text ("" when there is no message). Messages are trimmed
    harder, then assistant replies dropped, then old lines cut, until the
    text fits ``max_chars``."""
    if not sessions:
        return ""
    text = ""
    for user_limit, assistant_limit in TRIM_LEVELS:
        text = _render(sessions, since, user_limit, assistant_limit)
        if max_chars <= 0 or len(text) <= max_chars:
            return text
    return cap_text(text, max_chars)


# ---------------------------------------------------------------- digest

def _run_digest_cmd(cmd, root, since):
    env = dict(os.environ)
    env["PA_PROJECT_ROOT"] = os.path.abspath(str(root))
    env["PA_SINCE"] = iso_utc(since)
    try:
        proc = subprocess.run(pc.find_program(cmd), cwd=str(root), env=env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              timeout=DIGEST_CMD_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise DigestError("session_digest_cmd timed out after %d s" % DIGEST_CMD_TIMEOUT)
    except (OSError, ValueError) as e:
        raise DigestError("session_digest_cmd could not run: %s" % e)
    if proc.returncode != 0:
        raise DigestError("session_digest_cmd exited with status %d" % proc.returncode)
    return proc.stdout.decode("utf-8", "replace")


def digest(root, since, config=None, sessions_dir=None, max_chars=DEFAULT_MAX_CHARS):
    """The digest of this project's sessions newer than ``since`` (epoch
    seconds). Returns ``(text, info)``; ``text`` is "" when nothing is new.
    ``info`` has ``source`` ("command" or "transcripts") and, for transcripts,
    the counters of ``collect``. Raises ``DigestError`` when a configured
    ``session_digest_cmd`` fails."""
    if config is None:
        config = pc.load_config(root)
    cmd = config.get("session_digest_cmd")
    if cmd:
        text = redact_chat(_run_digest_cmd(cmd, root, since))
        if not text.strip():
            return "", {"source": "command"}
        return cap_text(text.rstrip("\n") + "\n", max_chars), {"source": "command"}
    sessions, info = collect(root, since, sessions_dirs(root, config, sessions_dir))
    info["source"] = "transcripts"
    info["agents"] = {"Claude Code": len(sessions)}
    info["unread"] = []
    if not sessions_dir and not config.get("sessions_dir"):
        others, counts, failed = collect_others(root, since)
        info["agents"].update(counts)
        info["messages"] += sum(1 for _, ms in others for m in ms if m["text"])
        info["unread"] = failed + unread_agents(pc.nfc(os.path.realpath(str(root))), since)
        sessions = sorted(sessions + others, key=lambda item: (item[1][0]["ts"], item[0]))
    return render(sessions, since, max_chars), info


# ---------------------------------------------------------- command line

def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="pa_sessions.py",
        description="Print a compact, redacted digest of the agent's sessions in one "
                    "project: what the user typed, what the assistant answered, and the project "
                    "paths each session's tool calls named. "
                    "Read-only; prints nothing when no session has a newer message or tool call.")
    ap.add_argument("--root", required=True, help="project folder")
    ap.add_argument("--since", required=True,
                    help="only messages newer than this ISO time, e.g. 2026-01-02T03:00 "
                         "(local unless it ends in Z or an offset)")
    ap.add_argument("--sessions-dir",
                    help="directory holding this project's transcripts (*.jsonl); default: "
                         "config sessions_dir, else derived from the project path")
    ap.add_argument("--max-chars", type=int, default=DEFAULT_MAX_CHARS,
                    help="cap on the digest length (default %d)" % DEFAULT_MAX_CHARS)
    args = ap.parse_args(argv)
    if not os.path.isdir(args.root):
        sys.stderr.write("not a directory: %s\n" % args.root)
        return 2
    since = parse_time(args.since)
    if since is None:
        sys.stderr.write("--since is not an ISO time: %s\n" % args.since)
        return 2
    if args.max_chars < 200:
        sys.stderr.write("--max-chars must be at least 200\n")
        return 2
    try:
        config = pc.load_config(args.root)
    except pc.ConfigError as e:
        sys.stderr.write("%s\n" % e)
        return 4
    try:
        text, info = digest(args.root, since, config, args.sessions_dir, args.max_chars)
    except DigestError as e:
        sys.stderr.write("%s\n" % e)
        return 1
    sys.stdout.write(text)
    if not text:
        sys.stderr.write("no session activity since %s\n" % args.since)
    elif info.get("foreign"):
        sys.stderr.write("skipped %d transcript(s) of other projects\n" % info["foreign"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
