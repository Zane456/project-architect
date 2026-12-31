#!/usr/bin/env python3
"""Apply a plan to one project folder, under the guarantees of plan-format.md.

    python3 pa_apply.py --root <project> --plan <plan.json> --mode session|unattended [--dry-run]

The model writes the plan; this script decides what of it may happen. Every
step is journaled before it runs and can be reversed with pa_undo.py. A
refused action is skipped and reported, the rest of the plan continues.

Exit codes: 0 applied, 2 some actions refused, 3 run failed (rolled back, or
could not start), 4 plan malformed (nothing applied).

Output: the report as text, then one last line holding a JSON object
(``run_id``, ``status``, ``applied``, ``refused``, ``notes``, ``reason``).
A real run also writes ``reports/<run>.md`` and ``last-report.md`` in the
state directory. --dry-run prints the same and writes nothing at all.

Standard library only, Python 3.9+.
"""
import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import unicodedata
from urllib.parse import quote, unquote, unquote_to_bytes

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import pa_common as pc  # noqa: E402
import pa_refs  # noqa: E402
import pa_undo  # noqa: E402
from pa_undo import Disk, Shadow, join, parent_of, sha1_bytes, under  # noqa: E402

EXIT_OK, EXIT_REFUSED, EXIT_FAILED, EXIT_MALFORMED = 0, 2, 3, 4

SCAN_SCRIPT = os.path.join(HERE, "pa_scan.py")
UNDO_SCRIPT = os.path.join(HERE, "pa_undo.py")
SCAN_TIMEOUT = 900
RUN_ID_ENV = "PA_RUN_ID"
SCAN_CMD_ENV = "PA_SCAN_CMD"

OPS = ("mkdir", "move", "edit", "write", "append", "discard", "archive-lines")
REQUIRED = {"mkdir": ("path",), "move": ("from", "to"), "edit": ("file", "old", "new"),
            "write": ("file", "content"), "append": ("file", "text"), "discard": ("path",),
            "archive-lines": ("file", "from_line", "to_line", "to")}
INT_FIELDS = {"archive-lines": ("from_line", "to_line")}   # required fields that are integers
PATH_FIELDS = ("path", "from", "to", "file")
MOVE_CLASSES = ("move-files", "move-dirs", "archive-stale", "clear-inbox")
RECORD_KINDS = ("decisions", "log", "annoyances")   # memory files archive-lines takes lines from
RULE_EDIT_FINDINGS = ("dead-pointer", "unmapped")
INFO_FINDINGS = ("nested-repo",)
# An unattended run arranges nothing while an earlier run is cut off half-way.
MERGE_MAX_BYTES = 2 * 1024 * 1024
ARRANGING_OPS = ("move", "discard", "archive-lines", "mkdir")
DEPTH_FINDINGS = ("too-deep", "single-child-chain")   # flattened in a session only
NAME_FINDINGS = ("unclear-name", "look-alike-names", "mixed-axis")   # renamed in a session only
_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})(.*)$")
_TREE_MARK_RE = re.compile(r"[├└┣┗╰]\s*[─━═]|(?:^|\s)(?:\|--|\+--|`--)\s")
_TREE_CONN_RE = re.compile(r"^([\s│┃|]*?)[├└┣┗╰┝+`\\|][\-─━═]{1,4}[ \t]?")
_TREE_PREFIX_RE = re.compile(r"^[\s│┃|]*")
_TREE_CUT_RE = re.compile(r"\s+(?:←|<-|#|//|—|–|->|→|=>)|\t| {2,}|\s+-{1,2}\s+|\s*[:：]\s+")
_PA_MARKER_INLINE_RE = re.compile(r"<!--\s*pa:", re.I)
_FACT_TOKEN_RE = re.compile(r"\d+(?:[.,]\d+)*|[A-Za-z_]+|[^\W\d_]")
_SESSION_RE = re.compile(r"session:([A-Za-z0-9][A-Za-z0-9-]{1,63})$")
_PATH_MARKERS = frozenset(["pa:tree", "pa:archive", "pa:landing", "pa:memory",
                           "pa:rules", "pa:protected"])
VCS_DIRS = frozenset([".git", ".hg", ".svn"])
ENTRY_NAMES = frozenset(["claude.md", "agents.md"])

OWN_LINKS_MAX_BYTES = 1024 * 1024    # a moved file larger than this keeps its own links as they are
CACHE_BUDGET = 96 * 1024 * 1024      # file bytes kept in memory while references are rewritten
MAX_SHOWN = 6                        # items spelled out per report line
MAX_MENTIONS = 12


class Refuse(Exception):
    """This action is not allowed; nothing was changed for it."""


class Deferred(Exception):
    """Not applied because a per-run limit was reached; becomes an observation."""


class Malformed(Exception):
    def __init__(self, problems):
        Exception.__init__(self, "; ".join(problems))
        self.problems = list(problems)


class ScanError(Exception):
    pass


# --------------------------------------------------------------------- text

_EXTRA_BINARY_EXTS = frozenset([
    ".fits", ".fit", ".fts", ".eps", ".ps", ".vtk", ".ply",
    ".npy", ".npz", ".pkl", ".pickle", ".h5", ".hdf5", ".parquet",
])
_BINARY_EXTS = getattr(pc, "_BINARY_EXTS", frozenset()) | _EXTRA_BINARY_EXTS
_TEXT_EXTS = frozenset([
    ".md", ".txt", ".rst", ".tex", ".bib", ".m", ".py", ".sh",
    ".js", ".ts", ".json", ".yaml", ".yml", ".toml", ".ini",
    ".cfg", ".csv", ".html", ".xml", ".css",
])
_CTRL_BYTES = bytes(b for b in range(32) if b not in (9, 10, 11, 12, 13, 27))
_LINE_END_B_RE = re.compile(rb"\r\n|\r|\n")


def is_certainly_text(rel, raw):
    """True only when ``raw`` is certainly text: within MAX_TEXT_BYTES, not
    a binary format, no NUL byte anywhere, few control bytes, and either
    valid UTF-8 (with or without BOM) or a known text extension."""
    if len(raw) > pc.MAX_TEXT_BYTES:
        return False
    ext = os.path.splitext(rel)[1].lower()
    if ext in _BINARY_EXTS:
        return False
    if not raw:
        return True
    if b"\0" in raw:
        return False
    ctrl = len(raw) - len(raw.translate(None, _CTRL_BYTES))
    if ctrl > len(raw) * 0.02:
        return False
    body = raw[3:] if raw.startswith(b"\xef\xbb\xbf") else raw
    try:
        body.decode("utf-8")
        return True
    except UnicodeDecodeError:
        return ext in _TEXT_EXTS


def _file_contains_any(world, rel, needles_b, max_bytes=pc.MAX_TEXT_BYTES):
    if not needles_b:
        return False
    if isinstance(world, Shadow):
        rk = world._k(rel)
        if rk in world.files:
            data = world.files[rk]
            return any(n in data for n in needles_b)
        real = world._real(rel)
        if real is None:
            return False
        p = world.path(real)
    else:
        p = world.path(rel)
    overlap = max(len(n) for n in needles_b) - 1
    try:
        size = os.path.getsize(p)
        if size == 0:
            return False
        rem = min(size, max_bytes)
        tail = b""
        with open(p, "rb") as f:
            while rem > 0:
                chunk = f.read(min(65536, rem))
                if not chunk:
                    break
                rem -= len(chunk)
                buf = tail + chunk
                if any(n in buf for n in needles_b):
                    return True
                tail = buf[-overlap:] if overlap > 0 else b""
    except OSError:
        return False
    return False


def decode_text(raw):
    """bytes -> (text, encoding, newline), by the rules of
    pa_common.read_text: nothing is lost, so encode_text gives the same bytes
    back for everything that was not changed."""
    if raw.startswith(b"\xef\xbb\xbf"):
        try:
            text, enc = raw[3:].decode("utf-8"), "utf-8-sig"
        except UnicodeDecodeError:
            text, enc = raw.decode("latin-1"), "latin-1"
    else:
        try:
            text, enc = raw.decode("utf-8"), "utf-8"
        except UnicodeDecodeError:
            text, enc = raw.decode("latin-1"), "latin-1"
    crlf = text.count("\r\n")
    lf = text.count("\n") - crlf
    cr = text.count("\r") - crlf
    if sum(1 for n in (crlf, lf, cr) if n) > 1:
        return text, enc, ""
    if crlf:
        return text.replace("\r\n", "\n"), enc, "\r\n"
    if cr:
        return text.replace("\r", "\n"), enc, "\r"
    return text, enc, "\n"


def encode_text(text, enc, newline):
    if newline in ("\r\n", "\r", "\n"):
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        if newline != "\n":
            text = text.replace("\n", newline)
    return text.encode(enc)


def one_line(s, limit=200):
    s = " ".join(str(s).split())
    return s if len(s) <= limit else s[:limit - 1] + "…"


def relpath(target, base):
    """``target`` as seen from the directory ``base``; both are paths from
    the project root ("" is the root) and ``target`` may start with "..".
    Pure text: unlike os.path.relpath it never looks at the working
    directory."""
    tp = [p for p in target.split("/") if p not in ("", ".")]
    bp = [p for p in base.split("/") if p not in ("", ".")]
    i = 0
    while i < len(tp) and i < len(bp) and tp[i] == bp[i]:
        i += 1
    return "/".join([".."] * (len(bp) - i) + tp[i:]) or "."


def lexical(base, text):
    """``text`` (a relative path written inside the directory ``base``) as a
    path from the project root; it starts with ".." when it leaves the root."""
    parts = [p for p in base.split("/") if p]
    for seg in text.split("/"):
        if seg in ("", "."):
            continue
        if seg == ".." and parts and parts[-1] != "..":
            parts.pop()
        else:
            parts.append(seg)
    return "/".join(parts)


# --------------------------------------------------------------------- plan

def _is_str(v):
    return isinstance(v, str)


def _is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def validate_plan(data):
    """Problems that make a plan malformed (empty list when it is usable)."""
    if not isinstance(data, dict):
        return ["the plan must be a JSON object, found %s" % type(data).__name__]
    bad = []
    if "run_note" in data and not _is_str(data["run_note"]):
        bad.append("run_note must be a string")
    actions = data.get("actions")
    if not isinstance(actions, list):
        bad.append("actions must be a list" if "actions" in data else "actions is missing")
        actions = []
    for i, a in enumerate(actions):
        where = "actions[%d]" % i
        if not isinstance(a, dict):
            bad.append("%s must be an object" % where)
            continue
        op = a.get("op")
        if op not in OPS:
            bad.append("%s: unknown op %r" % (where, op))
            continue
        ints = INT_FIELDS.get(op, ())
        for key in REQUIRED[op]:
            if key not in a:
                bad.append("%s (%s): %s is missing" % (where, op, key))
            elif key in ints:
                if not _is_int(a[key]):
                    bad.append("%s (%s): %s must be an integer" % (where, op, key))
            elif not _is_str(a[key]):
                bad.append("%s (%s): %s must be a string" % (where, op, key))
        if len(ints) == 2 and all(_is_int(a.get(k)) for k in ints) and a[ints[0]] > a[ints[1]]:
            bad.append("%s (%s): reversed range, %s %d is greater than %s %d"
                       % (where, op, ints[0], a[ints[0]], ints[1], a[ints[1]]))
        for key in ("class", "why", "source"):
            if key in a and a[key] is not None and not _is_str(a[key]):
                bad.append("%s (%s): %s must be a string" % (where, op, key))
        fx = a.get("fixes")
        if fx is not None and not (_is_str(fx) or (isinstance(fx, list)
                                                    and all(_is_str(x) for x in fx))):
            bad.append("%s (%s): fixes must be a finding id or a list of ids" % (where, op))
    obs = data.get("observations", [])
    if not isinstance(obs, list):
        bad.append("observations must be a list")
        obs = []
    for i, o in enumerate(obs):
        if not isinstance(o, dict):
            bad.append("observations[%d] must be an object" % i)
            continue
        for key in ("about", "note", "finding"):
            if key in o and o[key] is not None and not _is_str(o[key]):
                bad.append("observations[%d]: %s must be a string" % (i, key))
    qs = data.get("questions", [])
    if not isinstance(qs, list):
        bad.append("questions must be a list")
        qs = []
    for i, q in enumerate(qs):
        where = "questions[%d]" % i
        if not isinstance(q, dict):
            bad.append("%s must be an object" % where)
            continue
        if not _is_str(q.get("id")) or not q["id"].strip():
            bad.append("%s: id is missing" % where)
        if not _is_str(q.get("ask")):
            bad.append("%s: ask is missing" % where)
        for key in ("options", "paths"):
            v = q.get(key)
            if v is not None and not (isinstance(v, list) and all(_is_str(x) for x in v)):
                bad.append("%s: %s must be a list of strings" % (where, key))
        if q.get("default") is not None and not _is_str(q["default"]):
            bad.append("%s: default must be a string" % where)
    return bad


def load_plan(path):
    """-> (plan, raw bytes). Raises Malformed; ``raw`` may be attached to it."""
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except OSError as e:
        raise Malformed(["cannot read the plan file: %s" % (e.strerror or e)])
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except (ValueError, UnicodeDecodeError) as e:
        err = Malformed(["not JSON: %s" % one_line(e, 160)])
        err.raw = raw
        raise err
    bad = validate_plan(data)
    if bad:
        err = Malformed(bad)
        err.raw = raw
        raise err
    plan = {"run_note": data.get("run_note") or "", "actions": data["actions"],
            "observations": data.get("observations") or [], "questions": []}
    seen = set()
    for q in data.get("questions") or []:
        if q["id"] not in seen:
            seen.add(q["id"])
            plan["questions"].append(q)
    return plan, raw


def line_starts(raw):
    """Byte offset where each line of ``raw`` starts; a 1-based line number
    indexes this list. A line ends with ``\\r\\n``, ``\\r`` or ``\\n``, and
    text after the last line ending is a line too. An empty file has none."""
    starts = [0] if raw else []
    for m in _LINE_END_B_RE.finditer(raw):
        if m.end() < len(raw):
            starts.append(m.end())
    return starts


def _line_range(a):
    return "%s:%s-%s" % (a.get("file"), a.get("from_line"), a.get("to_line"))


def describe(a):
    op = a.get("op")
    if op == "move":
        return "move %s → %s" % (a.get("from"), a.get("to"))
    if op == "archive-lines":
        return "archive-lines %s → %s" % (_line_range(a), a.get("to"))
    if op in ("mkdir", "discard"):
        return "%s %s" % (op, a.get("path"))
    return "%s %s" % (op, a.get("file"))


def brief(a):
    """The action without the text it carries (for output and reports)."""
    out = {"op": a.get("op")}
    for key in PATH_FIELDS + ("from_line", "to_line", "class", "fixes", "source"):
        if a.get(key) is not None:
            out[key] = a[key]
    if a.get("why"):
        out["why"] = one_line(pc.redact(a["why"]), 200)
    return out


# -------------------------------------------------------------------- rules

def _fold(rel):
    return pc.nfc(rel).casefold()


def _real_rel(root, rel):
    """Relpath of the real file behind ``rel``, or None."""
    full = os.path.join(root, rel)
    if not os.path.isfile(full):
        return None
    return pc.rel_of(os.path.realpath(root), os.path.realpath(full))


def scan_rule_files(root, scan):
    """Real relpaths of the rule files a scan result lists."""
    out = set()
    listed = scan.get("rule_files") if isinstance(scan, dict) else None
    for rf in listed if isinstance(listed, list) else []:
        names = [rf] if isinstance(rf, str) else (
            [rf.get("resolved"), rf.get("path")] if isinstance(rf, dict) else [])
        for name in names:
            rel = pc.norm_rel(name) if isinstance(name, str) else None
            real = _real_rel(root, rel) if rel else None
            if real:
                out.add(real)
    return out


def scoped_glob(scope, glob):
    """``glob`` written in a rule file that governs the folder ``scope``
    ("" = the whole project), as a glob from the project root."""
    pat = glob.strip()
    while pat.startswith("./"):
        pat = pat[2:]
    core = pat.strip("/")
    if not core:
        return None
    if not scope:
        return pat
    if pat.startswith("/") or "/" in core:
        return scope + "/" + core
    return scope + "/**/" + core


class Rules(object):
    """What the project's rule files allow and protect. Read once, before the
    first action: a plan cannot lift a protection it is about to run into.

    Rule files are the ones scan-and-markers.md names: the entry file, nested
    rule files outside dot-directories, archive and protected areas and
    ``rule_scan_exclude``, ``.claude/rules``, imports, ``pa:rules`` routes,
    plus whatever the scan lists. A nested rule file governs its own folder:
    its discard globs and its authority list apply there only, and its
    authority list can narrow the project's, never widen it."""

    def __init__(self, root, config, scan=None, extra=()):
        self.st_rel = pc.state_rel(root, config)
        self.protected, self.discard, self.archive, self.inbox = [], [], [], []
        self.authority = None           # project-wide classes, None = no marker
        self.scoped_authority = []      # (folder, classes) from nested rule files
        self.memory = {}
        self.rule_files = set()
        self.aliases = set()
        self.imported_rules = set()     # folded relpaths imported via @path (even if missing)
        self.routed_rules = set()       # folded relpaths listed under pa:rules (even if missing)
        self.repos = pc.nested_repos(root, config)
        listed = scan_rule_files(root, scan)
        details = pc.rule_file_details(root, extra=list(extra) + sorted(listed), config=config)
        by_path = dict((d["path"], d) for d in details)
        exclude = config.get("rule_scan_exclude") or []
        exclude = [exclude] if isinstance(exclude, str) else [
            g for g in exclude if isinstance(g, str)]

        def origin(d):
            seen = set()
            while d.get("source") in by_path and d["path"] not in seen:
                seen.add(d["path"])
                d = by_path[d["source"]]
            return d

        def left_out(rel):
            if any(p.startswith(".") for p in rel.split("/")[:-1]):
                return True
            if pc.glob_match_any(self.protected + exclude, rel, case_sensitive=False):
                return True
            return any(under(_fold(rel), _fold(a)) for a in self.archive)

        def accept(d, scope):
            self.rule_files.add(d["path"])
            self.aliases.update(d.get("aliases", ()))
            try:
                text = pc.read_text(os.path.join(root, d["path"]))[0]
            except OSError:
                return
            base = parent_of(d["path"])
            for tok, _, kind in pc.path_tokens(text):
                if kind == "import":
                    self._add_rule_ref(self.imported_rules, base, tok)
            for block in pc.parse_markers(text):
                self._block(root, base, scope, block)

        nested = [d for d in details if d["via"] == "nested"]
        for d in details:
            if origin(d)["via"] != "nested":
                accept(d, "")
        for d in sorted(nested, key=lambda d: d["path"].split("/")):
            if d["path"] in listed or not left_out(d["path"]):
                accept(d, parent_of(d["path"]))
        for d in details:
            top = origin(d)
            if d["via"] != "nested" and top["via"] == "nested" and (
                    top["path"] in self.rule_files and d["path"] not in self.rule_files):
                accept(d, parent_of(top["path"]))

    def _leads(self, block):
        if block["kind"] != "list":
            return []
        return [t.strip() for item in block["items"] for t in item["lead"] if t.strip()]

    def _block(self, root, base, scope, block):
        name = block["marker"]
        if name == "pa:protected":
            for g in self._leads(block):
                # read both ways: from the root and from the rule file's folder
                for pat in (scoped_glob("", g), scoped_glob(base, g)):
                    if pat and pat not in self.protected:
                        self.protected.append(pat)
        elif name == "pa:discard":
            for g in self._leads(block):
                pat = scoped_glob(scope, g)
                if pat and pat not in self.discard:
                    self.discard.append(pat)
        elif name == "pa:archive":
            for tok in self._leads(block):
                self.archive.extend(self._places(root, base, tok))
        elif name == "pa:authority":
            classes = set(self._leads(block))
            if not scope:
                self.authority = (self.authority or set()) | classes
            else:
                for folder, have in self.scoped_authority:
                    if folder == scope:
                        have.update(classes)
                        break
                else:
                    self.scoped_authority.append((scope, classes))
        elif name == "pa:rules":
            toks = []
            if block["kind"] == "list":
                toks = self._leads(block)
            elif block["kind"] == "table":
                for row in block["items"]:
                    for cell in row:
                        toks.extend(pc.backticked(cell))
            for tok in toks:
                self._add_rule_ref(self.routed_rules, base, tok)
        elif name == "pa:memory" and block["kind"] == "table":
            for row in block["items"]:
                if len(row) < 2:
                    continue
                kind = (pc.backticked(row[0]) or [row[0]])[0].strip(" *_").lower()
                if kind not in pc.MEMORY_KINDS and kind not in RECORD_KINDS:
                    continue
                for tok in pc.backticked(row[1]) or [row[1]]:
                    for rel in self._places(root, base, tok):
                        self.memory[_fold(rel)] = kind
                        if kind == "inbox":
                            self.inbox.append(rel)

    @staticmethod
    def _add_rule_ref(dest, base, tok):
        clean = tok.strip().rstrip("/")
        if not clean:
            return
        for b in ("", base):
            rel = pc.join_rel(b, clean)
            if rel:
                dest.add(_fold(rel))

    @staticmethod
    def _places(root, base, tok):
        """Where a path written in a rule file may point: from the root, and
        from the rule file's own folder. Those that exist, else both."""
        cands = []
        for b in ("", base):
            rel = pc.join_rel(b, tok.strip().rstrip("/"))
            if rel and rel not in cands:
                cands.append(rel)
        found = [c for c in cands if os.path.lexists(os.path.join(root, c))]
        return found or cands

    def memory_kind(self, rel):
        return self.memory.get(_fold(rel))

    def narrowed(self, cls, paths):
        """The nested folder whose authority list leaves ``cls`` out for one
        of ``paths``, or None."""
        for folder, classes in self.scoped_authority:
            if cls not in classes and any(under(p, folder) for p in paths):
                return folder
        return None


# -------------------------------------------------------------------- index

def iter_project(world, st_rel):
    """(rel, kind, in_repo) for the files and symlinks pa_common.iter_entries
    lists, read through ``world``. Files inside a nested repository are
    included and flagged."""
    stack = [("", False)]
    while stack:
        d, in_repo = stack.pop()
        for name in world.listdir(d):
            rel = join(d, name)
            if pc.is_skipped(rel, st_rel):
                continue
            kind = world.kind(rel)
            if kind == "dir":
                if world.kind(rel + "/" + pc.VIRTUALENV_MARKER) == "file":
                    continue
                stack.append((rel, in_repo or world.kind(rel + "/.git") is not None))
            elif kind in ("file", "symlink"):
                yield rel, kind, in_repo


class Index(object):
    """The project's text files and symlinks, kept current while a plan
    runs, so that each move does not walk the tree again."""

    def __init__(self, world, st_rel):
        self.world = world
        self.text = {}      # rel -> bytes or None (not cached)
        self.non_text = set()
        self.links = {}     # rel -> (link text, inside a nested repository)
        self.cached = 0
        for rel, kind, in_repo in iter_project(world, st_rel):
            if kind == "symlink":
                try:
                    self.links[rel] = (world.readlink(rel), in_repo)
                except OSError:
                    pass
            elif not in_repo and not pc.is_credential(rel, st_rel):
                if world.is_text(rel):
                    self.text[rel] = None
                else:
                    self.non_text.add(rel)

    def raw(self, rel):
        data = self.text.get(rel)
        if data is None:
            data = self.world.read_bytes(rel)
            self._keep(rel, data)
        return data

    def _keep(self, rel, data):
        old = self.text.get(rel)
        if old is not None:
            self.cached -= len(old)
        if self.cached + len(data) <= CACHE_BUDGET:
            self.text[rel] = data
            self.cached += len(data)
        else:
            self.text[rel] = None

    def renamed(self, src, dst):
        def moved(k):
            return dst + k[len(src):] if under(k, src) else k
        self.text = dict((moved(k), v) for k, v in self.text.items())
        self.non_text = set(moved(k) for k in self.non_text)
        self.links = dict((moved(k), v) for k, v in self.links.items())

    def removed(self, rel):
        for k in [k for k in self.text if under(k, rel)]:
            if self.text[k] is not None:
                self.cached -= len(self.text[k])
            del self.text[k]
        self.non_text = set(k for k in self.non_text if not under(k, rel))
        for k in [k for k in self.links if under(k, rel)]:
            del self.links[k]

    def wrote(self, rel, data):
        if rel in self.text:
            self._keep(rel, data)

    def created(self, rel, data):
        if is_certainly_text(rel, data):
            self.non_text.discard(rel)
            self.text[rel] = None
            self._keep(rel, data)
        else:
            self.non_text.add(rel)

    def relinked(self, rel, target):
        if rel in self.links:
            self.links[rel] = (target, self.links[rel][1])


# ---------------------------------------------------------- reference spans

LINKISH = ("link", "latex", "import")
MARKDOWN_EXTS = frozenset([".md", ".markdown", ".mdown", ".mkd"])
# Prose documents: the only files whose references a move rewrites and a plan may
# edit. Every other text file (code, LaTeX, configs) resolves paths at run time
# against a working directory nobody can check here, so it is never changed.
DOC_EXTS = MARKDOWN_EXTS | frozenset([".txt", ".rst", ".org", ".adoc"])
# .txt files a build or installer reads (CMake, pip, Heroku/Streamlit/Binder), so config.
_BUILD_TXT_RE = re.compile(r"^(cmakelists|runtime|packages|apt)\.txt$|(requirements|constraints).*\.txt$",
                           re.I)


# Files whose lines run commands or are read by a program that does.
_COMMAND_EXTS = frozenset((".json", ".toml", ".yml", ".yaml", ".sh", ".bash", ".zsh", ".fish", ".py",
                           ".js", ".mjs", ".cjs", ".ts", ".rb", ".pl", ".ps1", ".bat", ".cmd", ".mk",
                           ".plist", ".service", ".cfg", ".ini"))
_COMMAND_NAMES = frozenset(("makefile", "gnumakefile", "justfile", "dockerfile", "procfile",
                            "rakefile", "brewfile"))


def runs_commands(rel):
    name = rel.rsplit("/", 1)[-1].lower()
    return (os.path.splitext(name)[1] in _COMMAND_EXTS or name in _COMMAND_NAMES
            or rel.startswith((".husky/", ".githooks/")))


def is_doc(rel):
    parts = rel.replace("\\", "/").split("/")
    if _BUILD_TXT_RE.search(parts[-1]) or (
            len(parts) > 1 and parts[-2].lower() == "requirements" and parts[-1].lower().endswith(".txt")):
        return False
    return os.path.splitext(rel)[1].lower() in DOC_EXTS
LATEX_EXTS = (".tex", ".bib", ".pdf", ".png", ".jpg", ".jpeg", ".eps", ".sty", ".cls", ".bst")
LATEX_FILES = (".tex", ".sty", ".cls", ".ltx", ".rnw", ".rtex")
BARE_NAMES = frozenset(["Makefile", "Dockerfile", "LICENSE", "README", "CHANGELOG", "Gemfile",
                        "Procfile", "Rakefile", "Justfile", "Vagrantfile", "Brewfile", "NOTICE"])

_SPAN_RE = re.compile(r"(?<!`)(`+)(?!`)(.+?)(?<!`)\1(?!`)")
_QUOTE_RE = re.compile(r"\"([^\"]{1,400})\"|'([^']{1,400})'")
_ATTR_RE = re.compile(r"\b(?:src|href)\s*=\s*(?:\"([^\"]*)\"|'([^']*)')", re.I)
_REFDEF_RE = re.compile(r"^\s{0,3}\[[^\]^][^\]]*\]:\s*(<[^>]*>|\S+)")
_LATEX_RE = re.compile(
    r"\\(?:input|include|includegraphics|includepdf|includesvg|bibliography|addbibresource"
    r"|subfile|subfileinclude|lstinputlisting|verbatiminput|InputIfFileExists)"
    r"\s*(?:\[[^\]]*\]\s*)*\{([^{}]*)\}")
_IMPORT_RE = re.compile(r"(?:^|(?<=\s))@([^\s@]+)")
_IMPORT_STOP_RE = re.compile(r"[,;，。；：、）)】》\"'`]")
_WORD_RE = re.compile(r"[^\s,;|<>　，。、；：！？（）【】《》「」『』“”‘’]+")
_LINE_NO_RE = re.compile(r":\d+(?:[-:]\d+)?$")
_EXT_END_RE = re.compile(r"[^./]\.[A-Za-z0-9_]{1,10}/?$")
_LINE_RE = re.compile(r"([^\r\n]*)(\r\n|\r|\n|$)")
_PCT_HEX_RE = re.compile(r"%[0-9A-Fa-f]{2}")
_PCT_HEX_B_RE = re.compile(rb"%[0-9A-Fa-f]{2}")
_OPEN = "([{\"'`*=:"
_CLOSE = ")]}\"'`*:.!?"
_LINK_SAFE = "/()'!*,;=:@&+$~"


def _extlike(name):
    return (len(name) > 1 and name.startswith(".")) or bool(_EXT_END_RE.search(name))


def _trim_word(line, a, b):
    while a < b and line[a] in _OPEN:
        a += 1
    while b > a and line[b - 1] in _CLOSE:
        b -= 1
    return a, b


def _add_span(out, line, s, e, kind, angle=False):
    while s < e and line[s] in " \t":
        s += 1
    while e > s and line[e - 1] in " \t":
        e -= 1
    if kind == "link":
        for ch in "#?":
            i = line.find(ch, s, e)
            if i != -1:
                e = i
    if e > s:
        out.append((s, e, kind, angle))


def _collect_words(out, line, s, e, kind):
    # a URL is never a project path, and neither is any piece of one
    ws = [(m.start() + s, m.end() + s) for m in _WORD_RE.finditer(line[s:e])
          if "://" not in m.group(0)]
    for a, b in ws:
        _add_span(out, line, a, b, kind)
        ta, tb = _trim_word(line, a, b)
        if (ta, tb) != (a, b):
            _add_span(out, line, ta, tb, kind)
        m = _LINE_NO_RE.search(line[ta:tb])
        if m:
            _add_span(out, line, ta, ta + m.start(), kind)
        i = line.rfind("=", ta, tb)
        if i != -1:
            ea, eb = _trim_word(line, i + 1, tb)
            _add_span(out, line, ea, eb, kind)
        for i in range(ta + 1, tb):
            # prose glued to a path, as in CJK text written without spaces
            if ord(line[i - 1]) > 0x2E7F and ord(line[i]) < 128 and (line[i].isalnum()
                                                                     or line[i] in "._"):
                _add_span(out, line, i, tb, kind)
                break
    for n in (4, 3, 2):
        # a path with spaces written without quotes
        for i in range(len(ws) - n + 1):
            a, b = ws[i][0], ws[i + n - 1][1]
            seg = line[a:b]
            if "/" not in seg and not _EXT_END_RE.search(seg):
                continue
            if any(line[ws[j][1]:ws[j + 1][0]].strip(" \t") for j in range(i, i + n - 1)):
                continue
            _add_span(out, line, a, b, kind)
            ta, tb = _trim_word(line, a, b)
            if (ta, tb) != (a, b):
                _add_span(out, line, ta, tb, kind)


def bare_spans(line):
    """Plain-prose word/path candidates in ``line``, for reporting unrewritten
    mentions (never rewritten)."""
    out = []
    _collect_words(out, line, 0, len(line), "bare")
    return out


def spans(line, is_md=True, is_latex=False):
    """Rewritable path-token pieces of one line: ``(start, end, kind, angle)``.

    In markdown (``is_md=True``): inline code spans ("code"), markdown/HTML
    link targets ("link") and ``@imports`` ("import"). Plain prose and quoted
    prose are not returned.
    In other text files (``is_md=False``): whole quoted strings ("quote"),
    plus LaTeX file-inclusion arguments ("latex") when ``is_latex=True``."""
    out = []
    if is_md:
        pieces, pos = [], 0
        for m in _SPAN_RE.finditer(line):
            _add_span(out, line, m.start(2), m.end(2), "code")
            _collect_words(out, line, m.start(2), m.end(2), "code_word")
            pieces.append(line[pos:m.start()])
            pieces.append(" " * (m.end() - m.start()))
            pos = m.end()
        pieces.append(line[pos:])
        masked = "".join(pieces)
        pos = 0
        while True:
            i = masked.find("](", pos)
            if i < 0:
                break
            j, depth = i + 2, 1
            while j < len(masked):
                c = masked[j]
                if c == "(":
                    depth += 1
                elif c == ")":
                    depth -= 1
                    if depth == 0:
                        break
                j += 1
            if j >= len(masked):
                pos = i + 2
                continue
            s, e = i + 2, j
            m = re.match(r"\s*<([^>]*)>", masked[s:e])
            if m:
                _add_span(out, line, s + m.start(1), s + m.end(1), "link", True)
            else:
                t = re.search(r"\s+(?:\"[^\"]*\"|'[^']*'|\([^)]*\))\s*$", masked[s:e])
                _add_span(out, line, s, s + t.start() if t else e, "link")
            pos = j + 1
        m = _REFDEF_RE.match(masked)
        if m:
            s, e = m.span(1)
            if masked[s] == "<":
                _add_span(out, line, s + 1, e - 1, "link", True)
            else:
                _add_span(out, line, s, e, "link")
        for m in _ATTR_RE.finditer(masked):
            g = 1 if m.group(1) is not None else 2
            _add_span(out, line, m.start(g), m.end(g), "link", True)
        for m in _IMPORT_RE.finditer(masked):
            s, e = m.span(1)
            stop = _IMPORT_STOP_RE.search(masked, s, e)
            if stop:
                e = stop.start()
            while e > s and masked[e - 1] in ".:!?":
                e -= 1
            _add_span(out, line, s, e, "import")
    else:
        for m in _QUOTE_RE.finditer(line):
            g = 1 if m.group(1) is not None else 2
            s, e = m.start(g), m.end(g)
            if e > s and line[s:e] == line[s:e].strip():
                out.append((s, e, "quote", False))
        if is_latex:
            for m in _LATEX_RE.finditer(line):
                s = m.start(1)
                for part in m.group(1).split(","):
                    _add_span(out, line, s, s + len(part), "latex")
                    s += len(part) + 1
    return out


# -------------------------------------------------------------------- mover

class Mover(object):
    """Plans what one move does to the rest of the project: the references
    to rewrite, the symlinks to retarget, the bare mentions to report.
    Everything is computed before the move, from the project as it is."""

    def __init__(self, eng, src, dst, kind):
        self.eng, self.world = eng, eng.world
        self.src, self.dst = src, dst
        self.is_dir = kind == "dir"
        self.src_parts = [pc.nfc(p) for p in src.split("/")]
        self.src_cf = [p.casefold() for p in self.src_parts]
        self.depth = len(self.src_parts)
        self.blind = eng.case_blind(src)
        self.any_case = pc.WINDOWS and self.blind
        self.base = src.rsplit("/", 1)[-1]
        self.top = set(_fold(n) for n in self.world.listdir(""))
        self._seen = {}
        names = set([self.base, pc.nfc(self.base), unicodedata.normalize("NFD", self.base)])
        self.names = sorted(names)
        needles = set()
        for n in names:
            needles.update([n, n.replace(" ", "%20"), quote(n, safe="")])
        self.needles = sorted(needles)
        ext = os.path.splitext(self.base)[1].lower()
        self._cmd_re = None
        self.stems = sorted(set(os.path.splitext(n)[0] for n in names)) \
            if ext in LATEX_EXTS and not self.is_dir else []

    # --- paths

    def tail(self, rel):
        """Components of ``rel`` below the source, or None if it is not the
        source or inside it."""
        parts = rel.split("/")
        if len(parts) < self.depth or (not self.is_dir and len(parts) != self.depth):
            return None
        head = [pc.nfc(p) for p in parts[:self.depth]]
        if head == self.src_parts:
            return parts[self.depth:]
        if self.blind and [h.casefold() for h in head] == self.src_cf and self.exists(rel):
            return parts[self.depth:]
        return None

    def map(self, rel):
        t = self.tail(rel)
        return rel if t is None else "/".join([self.dst] + t)

    def exists(self, rel):
        hit = self._seen.get(rel)
        if hit is None:
            hit = (_fold(rel.split("/", 1)[0]) in self.top
                   and self.world.kind(rel) is not None)
            self._seen[rel] = hit
        return hit

    def has(self, text, words):
        """One of ``words`` is in ``text`` (both str, or both bytes); in any
        letter case on Windows."""
        if self.any_case:
            text, words = text.lower(), [w.lower() for w in words]
        return any(w in text for w in words)

    # --- one token

    def resolve(self, raw, kind, angle, d_old, d_new):
        """None when ``raw`` names nothing in the project; else the text it
        must read after the move (``raw`` itself when nothing changes)."""
        if pc.WINDOWS and "\\" in raw:
            plain = re.sub(r"\\+", "/", raw)
            new = self.resolve(plain, kind, angle, d_old, d_new)
            if new is None or new == plain:
                return new and raw
            if "/" in raw:
                return new
            return new.replace("/", "\\\\" if "\\\\" in raw else "\\")
        tok, encoded = raw, False
        if kind == "link" and "%" in tok:
            try:
                tok = unquote(raw, errors="strict")
            except (UnicodeDecodeError, ValueError):
                return None
            encoded = tok != raw
        if (not tok or len(tok) > 400 or "\0" in tok or "\\" in tok or "://" in tok
                or tok[0] == "~"):
            return None
        if pc.is_absolute(tok):
            for pre in self.eng.root_prefixes:
                if pc.has_prefix(tok, pre):
                    rel = pc.norm_rel(tok[len(pre):])
                    if rel and self.tail(rel) is not None and self.exists(rel):
                        new = tok[:len(pre)] + self.map(rel) + ("/" if tok.endswith("/") else "")
                        return self.styled(new, raw, kind, angle, encoded)
                    if rel and self.exists(rel):
                        return raw
            return None
        core = tok.rstrip("/")
        comps = [c for c in core.split("/") if c not in ("", ".")]
        if not comps or all(c == ".." for c in comps):
            return None
        # ".." only leads a path; after a name it would cancel that name, and
        # any text in front of a real path would then pass for part of it
        named = False
        for c in comps:
            if c != "..":
                named = True
            elif named:
                return None
        linkish = kind in LINKISH
        bare_slashless = (len(comps) == 1 and not linkish and not tok.endswith("/")
                          and not _extlike(comps[0])
                          and not (kind in ("code", "code_word", "quote")
                                   and comps[0] in BARE_NAMES))
        if bare_slashless and kind not in ("code", "quote"):
            return None
        if bare_slashless and self.any_case and pc.nfc(comps[0]) != pc.nfc(self.base) and (
                _fold(comps[0]) == _fold(self.base)):
            return None                 # `API` is a word, not the folder api/
        bases = [d_old]
        if kind == "latex":
            d = d_old
            while d:
                d = parent_of(d)
                bases.append(d)
        if "" not in bases and not tok.startswith(("./", "../")):
            bases.append("")
        suffixes = [""]
        if kind == "latex" and os.path.splitext(comps[-1])[1].lower() not in LATEX_EXTS:
            suffixes += list(LATEX_EXTS)
        for suffix in suffixes:
            for base in bases:
                cand = pc.join_rel(base, core + suffix)
                # only what exists is a reference: text is cut into candidate
                # tokens generously, the disk decides which of them are paths
                if cand is None or not self.exists(cand):
                    continue
                if bare_slashless and self.tail(cand) != []:
                    return raw
                target = self.map(cand)
                if base == d_old and (d_old or linkish):
                    new = relpath(target, d_new)       # written relative to its own file
                elif not base:
                    new = target                       # written from the project root
                else:
                    new = relpath(target, self.map(base))
                if suffix:
                    if not new.endswith(suffix):
                        return raw
                    new = new[:-len(suffix)]
                if tok.startswith("./") and not new.startswith("../"):
                    new = "./" + new
                if tok.endswith("/"):
                    new += "/"
                return raw if new == tok else self.styled(new, raw, kind, angle, encoded)
        return None

    @staticmethod
    def styled(new, raw, kind, angle, encoded):
        if kind != "link":
            return new
        if encoded:
            if any(ord(c) > 127 for c in raw):
                return new.replace("%", "%25").replace(" ", "%20")
            return quote(new, safe=_LINK_SAFE)
        if not angle and " " in new and " " not in raw:
            return new.replace(" ", "%20")
        return new

    # --- one file

    def scan(self, rel, new_rel, text, whole):
        """Edits ``(start, end, replacement)`` for one file's text, and the
        line numbers where the moved name is only mentioned. ``whole``: look
        at every line (the file itself moves), else only at lines naming the
        moved item."""
        d_old, d_new = parent_of(rel), parent_of(new_rel)
        ext = os.path.splitext(rel)[1].lower()
        is_md = ext in MARKDOWN_EXTS
        is_latex = ext in LATEX_FILES
        needles = self.needles
        names = self.names
        if self.stems and is_latex:
            needles = needles + self.stems
            names = names + self.stems
        tree_lines = Engine._rule_line_context(text)[1] if is_md else {}
        edits, mentions = [], []
        base_nfc = pc.nfc(self.base)
        fence = None
        line_no = 0
        for lm in _LINE_RE.finditer(text):
            if lm.start() == len(text) and not lm.group(0):
                break
            line_no += 1
            line = lm.group(1)
            in_fence = False
            if is_md:
                fm = _FENCE_RE.match(line)
                if fence is None:
                    if fm and not (fm.group(1)[0] == "`" and "`" in fm.group(2)):
                        fence = fm.group(1)
                        in_fence = True
                else:
                    in_fence = True
                    if (fm and fm.group(1)[0] == fence[0] and len(fm.group(1)) >= len(fence)
                            and not fm.group(2).strip()):
                        fence = None
            if not line:
                continue
            named = self.has(line, needles)
            if not named and "%" in line and _PCT_HEX_RE.search(line):
                unq = unquote(line, errors="replace")
                named = self.has(unq, names)
            if not named and not (whole and ("/" in line or "." in line or "%" in line
                                             or pc.WINDOWS and "\\" in line)):
                continue
            taken, tried = bytearray(len(line)), set()      # taken: characters already matched
            if is_md and line_no in tree_lines:
                tpath = tree_lines[line_no]
                span = Engine._tree_leaf_span(line)
                if span and self.exists(tpath):
                    s, e = span
                    leaf = line[s:e]
                    leaf_core = leaf.strip("/")
                    if tpath == leaf_core:
                        tparent = ""
                    elif tpath.endswith("/" + leaf_core):
                        tparent = tpath[:-(len(leaf_core) + 1)]
                    else:
                        tparent = parent_of(tpath)
                    if self.tail(tpath) is not None:
                        target = self.map(tpath)
                        new_parent = self.map(tparent) if tparent else ""
                        new_leaf = relpath(target, new_parent)
                        if not new_leaf.startswith("..") and new_leaf != ".":
                            if leaf.endswith("/"):
                                new_leaf += "/"
                            taken[s:e] = b"\1" * (e - s)
                            if new_leaf != leaf:
                                edits.append((lm.start(1) + s, lm.start(1) + e, new_leaf))
                        elif line_no not in mentions:
                            mentions.append(line_no)
            elif in_fence:
                if named:
                    for s, e, kind, angle in sorted(spans(line, is_md, is_latex),
                                                    key=lambda c: (c[0] - c[1], c[0])):
                        if (s, e) in tried or taken.find(1, s, e) >= 0:
                            continue
                        tried.add((s, e))
                        raw = line[s:e]
                        new = self.resolve(raw, kind, angle, d_old, d_new)
                        if new is None:
                            continue
                        taken[s:e] = b"\1" * (e - s)
                        if new != raw and line_no not in mentions:
                            mentions.append(line_no)
            else:
                for s, e, kind, angle in sorted(spans(line, is_md, is_latex),
                                                key=lambda c: (c[0] - c[1], c[0])):
                    if (s, e) in tried or taken.find(1, s, e) >= 0:
                        continue
                    tried.add((s, e))
                    raw = line[s:e]
                    if kind == "quote" and self.is_dir and "/" not in raw and pa_refs.only_a_word(line, s, e):
                        continue
                    new = self.resolve(raw, kind, angle, d_old, d_new)
                    if new is None:
                        continue
                    taken[s:e] = b"\1" * (e - s)
                    if new != raw:
                        edits.append((lm.start(1) + s, lm.start(1) + e, new))
            if named and not (is_md and line_no in tree_lines):
                for s, e, _, _ in sorted(bare_spans(line), key=lambda c: (c[0] - c[1], c[0])):
                    if taken.find(1, s, e) >= 0:
                        continue
                    raw = line[s:e]
                    cand_new = self.resolve(raw, "bare", False, d_old, d_new)
                    if cand_new is not None:
                        taken[s:e] = b"\1" * (e - s)
                        if cand_new != raw and line_no not in mentions:
                            mentions.append(line_no)
                    elif pc.nfc(raw.rstrip("/")) == base_nfc and (
                            raw.endswith("/") if self.is_dir else _extlike(raw)):
                        if line_no not in mentions:
                            mentions.append(line_no)
        return edits, mentions

    def wikilinked(self, text):
        """Line of a ``[[name]]`` or ``![[a/name.png]]`` this move would break,
        or None. Such a link gives a name, or the end of a path, of a file
        anywhere: it breaks when the new path no longer ends that way. Code is
        not read."""
        if "[[" not in text:
            return None
        def ends(rel):
            whole = pc.nfc(rel).casefold()
            return (whole,) if self.is_dir else (whole, os.path.splitext(whole)[0])
        old, new, fence = ends(self.src), ends(self.dst), None
        for n, line in enumerate(re.split(r"\r\n|\r|\n", text), 1):
            m = re.match(r"\s*(`{3,}|~{3,})", line)
            if m:
                fence = None if fence == m.group(1)[0] else fence or m.group(1)[0]
                continue
            if fence or "[[" not in line:
                continue
            for m in re.finditer(r"\[\[([^\]|#]+)", _SPAN_RE.sub(lambda c: " " * len(c.group(0)), line)):
                t = pc.nfc(m.group(1).rstrip("\\").strip().strip("/")).casefold()
                if self.is_dir:
                    # the longest end of the folder's path that the link begins with
                    parts = old[0].split("/")
                    for k in range(len(parts)):
                        end = "/".join(parts[k:])
                        if t.startswith(end + "/"):
                            if not ("/" + new[0]).endswith("/" + end) and (
                                    k == 0 or self.has_file(t[len(end) + 1:])):
                                return n
                            break
                elif t and any(("/" + x).endswith("/" + t) for x in old) and not any(
                        ("/" + x).endswith("/" + t) for x in new):
                    return n
        return None

    def has_file(self, tail):
        """Is there a file ``tail``, with or without its extension, in the source folder?"""
        folder, _, name = tail.rpartition("/")
        d = self.src + ("/" + folder if folder else "")
        return self.world.kind(d) == "dir" and any(
            name in (pc.nfc(x).casefold(), os.path.splitext(pc.nfc(x).casefold())[0])
            for x in self.world.listdir(d))

    # --- commands: hooks, scripts, task files

    def commanded(self, text, rel):
        """Line number where a command in the file ``rel`` names the source by
        its path (as ``sh a/b.sh``, ``./a/b.sh``, ``"$ROOT"/a/b.sh``), or None.
        A file at the root counts after a variable, ``./`` or an interpreter only."""
        if self._cmd_re is None:
            names = "(?:" + "|".join(re.escape(s) for s in sorted(set(
                (self.src, pc.nfc(self.src), unicodedata.normalize("NFD", self.src))))) + ")"
            q = r"(?:\\?[\"'])?"
            var = (q + r"\$(?:\((?:[^()]|\([^()]*\))*\)|\{(?!HOME\b|XDG_|TMP|TEMP\b)[^{}]*\}|"
                       r"(?!HOME\b|XDG_|TMP|TEMP\b)[A-Za-z_]\w*)" + q + "/")
            lead = "(?P<lead>" + var + r"|\./|(?:\.\./)+)"
            stop = r"(?=$|[\s\"'`)\];,&|<>:\\])"
            if self.is_dir:
                # a path into the folder, or a change into it
                forms = [lead + "?" + names + r"/(?P<rest>[^\s\"'`);,&|<>:\\]+)",
                         lead.replace("lead", "lead2") + names + "/?" + stop,
                         r"(?:cd|pushd|make\s+-C)\s+" + q + names + "/?" + stop]
            else:
                forms = [lead + ("?" if "/" in self.src else "") + names + stop]
                if "/" not in self.src and "." in self.src[1:]:
                    forms.append(r"(?:(?:ba|z|da|k|fi)?sh|source|\.|python[\d.]*|node|ruby|perl|bun|"
                                 r"(?:uv|deno|bun)\s+run|npx\s+\w+)\s+(?:-{1,2}[\w-]+\s+)*" + q + names + stop)
            self._cmd_re = re.compile(r"(?:^|[\s\"'=(\[,:;&|`])(?:" + "|".join(forms) + ")",
                                      re.I if self.blind else 0)
        shell = (os.path.splitext(rel)[1].lower() in (".sh", ".bash", ".zsh", ".fish", ".json", ".mk")
                 or "." not in rel.rsplit("/", 1)[-1] or "hooks/" in rel)
        for i, line in enumerate(re.split(r"\r\n|\r|\n", text), 1):
            if re.match(r"\s*(?:#(?!!)|//|\*|;)", line) or (
                    pc.WINDOWS and re.match(r"\s*(?:@?rem\s|::)", line, re.I)):
                continue
            line = pc.command_line(line)
            for m in self._cmd_re.finditer(line):
                g = m.groupdict()
                lead, rest = g.get("lead") or g.get("lead2") or "", g.get("rest")
                if lead.startswith("."):
                    # from the file's own folder, or for "./" from the root it is started in
                    own = pc.join_rel(parent_of(rel), lead + self.src)
                    if own != self.src and (lead.startswith("..") or (own and self.world.kind(own) is not None)):
                        continue
                if rest and not lead and (not shell or self.any_case and not any(
                        n in m.group(0) for n in self.names)) and self.world.kind(
                        join(self.src, rest.rstrip("/.,"))) is None:
                    continue        # "see the docs/notes": words, not a path
                return i
        return None

    def refuse_command(self, rel, line):
        raise Refuse("%s:%d runs or names it by path, and code and config files are never "
                     "rewritten; leave it where it is, or change that file yourself and move it "
                     "then" % (rel, line))

    def hidden_commands(self):
        """The same check for files no index holds: git's own hooks, and the
        local settings that name hooks and servers. Matched here only: nothing
        from them but the line number goes into a message."""
        w = self.world
        rels = [".claude/settings.local.json", ".mcp.json"]
        if w.kind(".git/hooks") == "dir":
            rels += [".git/hooks/" + n for n in w.listdir(".git/hooks") if not n.endswith(".sample")]
        for rel in rels:
            if w.kind(rel) != "file":
                continue
            try:
                raw = w.read_bytes(rel)
                if len(raw) > OWN_LINKS_MAX_BYTES:
                    continue
                text = decode_text(raw)[0]
            except (OSError, ValueError, UnicodeError):
                continue
            line = self.commanded(text, rel)
            if not line:
                edits = self.scan(rel, rel, text, False)[0]
                line = text.count("\n", 0, min(e[0] for e in edits)) + 1 if edits else None
            if line:
                self.refuse_command(rel, line)

    def check_code(self, rel, raw, moving, named):
        """Refuse what ``pa_refs`` finds: names and imports without a quoted path."""
        if is_doc(rel) or len(raw) > OWN_LINKS_MAX_BYTES:
            return
        ext = os.path.splitext(rel)[1].lower()
        imports = ext in pa_refs.PY_EXTS + pa_refs.JS_EXTS and (moving or self.has(
            raw, [os.path.splitext(n)[0].encode("utf-8") for n in self.names])
            or self.base.startswith(("index.", "__init__.")))
        latex = ext in LATEX_FILES and self.has(raw, [s.encode("utf-8") for s in self.stems])
        if not (moving or named or imports or latex):
            return
        text = decode_text(raw)[0]
        if ext == ".ipynb":                      # code kept as JSON strings
            text = text.replace('\\"', "\0").replace('"', " ").replace("\0", "'").replace("\\n", " ")
            edits = self.scan(rel, self.map(rel), text, moving)[0]
            if edits:
                self.refuse_command(rel, text.count("\n", 0, min(e[0] for e in edits)) + 1)
        if not moving:
            line = pa_refs.named_bare(self, text, rel)
            if line:
                self.refuse_command(rel, line)
        # a script put away in the archive is not run from there
        away = moving and any(under(self.dst, a) for a in self.eng.rules.archive)
        if imports and not away:
            line = pa_refs.imports(self, text, rel)
            if line:
                raise Refuse("%s:%d imports a module by a place the move would change, and code is "
                             "never rewritten; leave it where it is, or change that file yourself "
                             "and move it then" % (rel, line))
        if moving and not away:
            line = pa_refs.self_located(self, text, rel)
            if line:
                raise Refuse("%s:%d finds other files from its own location, and code is never "
                             "rewritten; leave it where it is, or change that file yourself and "
                             "move it then" % (rel, line))

    # --- the whole project

    def plan(self):
        eng = self.eng
        index = eng.index()
        needles_b = [n.encode("utf-8") for n in self.needles + self.stems]
        names_b = [n.encode("utf-8") for n in self.names + self.stems]
        src_needles_b = set()
        for s in set([self.src, pc.nfc(self.src), unicodedata.normalize("NFD", self.src)]):
            src_needles_b.add(s.encode("utf-8"))
            src_needles_b.add(s.replace(" ", "%20").encode("utf-8"))
            src_needles_b.add(quote(s, safe="/").encode("utf-8"))
        src_needles_b = sorted(src_needles_b)
        rewrites, mentions, notes, skipped_non_text = [], [], [], []
        self.hidden_commands()
        for rel in sorted(index.text):
            moving = self.tail(rel) is not None
            raw = index.raw(rel)
            if not is_certainly_text(rel, raw):
                if any(n in raw for n in src_needles_b):
                    skipped_non_text.append(rel)
                continue
            if b"[[" in raw and os.path.splitext(rel)[1].lower() in MARKDOWN_EXTS:
                line = self.wikilinked(decode_text(raw)[0])
                if line:
                    raise Refuse("%s:%d links to it as [[%s]], which a plan does not rewrite; rename "
                                 "it in the app that keeps those links, or keep its name" % (
                                     rel, line, os.path.splitext(self.base)[0]))
            named = self.has(raw, needles_b)
            if not named and b"%" in raw and _PCT_HEX_B_RE.search(raw):
                unq_b = unquote_to_bytes(raw)
                named = self.has(unq_b, names_b)
            whole = moving and len(raw) <= OWN_LINKS_MAX_BYTES
            self.check_code(rel, raw, moving, named)
            if moving and not whole:
                notes.append("%s is large: its own relative links were not checked" % rel)
            if not named and not whole:
                continue
            text, enc, nl = decode_text(raw)
            new_rel = self.map(rel)
            if rel.rsplit("/", 1)[-1] == "package.json":     # search words, not paths
                text = re.sub(r'"keywords"\s*:\s*\[[^\]]*\]', lambda m: re.sub(r"[^\n]", " ", m.group(0)), text)
            if not moving and runs_commands(rel):
                line = self.commanded(text, rel)
                if line:
                    self.refuse_command(rel, line)
            edits, lines = self.scan(rel, new_rel, text, whole)
            if lines and not moving and len(mentions) < MAX_MENTIONS:
                mentions.append("%s:%d" % (rel, lines[0]))
            if not edits:
                continue
            if not is_doc(rel):
                line = text.count("\n", 0, min(s for s, _, _ in edits)) + 1
                what = ("names a relative path that the move would break" if moving
                        else "refers to it by path")
                raise Refuse("%s:%d %s, and code, LaTeX and config files are never "
                             "rewritten; leave it where it is, or change that file yourself "
                             "and move it then" % (rel, line, what))
            for s, e, new in sorted(edits, reverse=True):
                text = text[:s] + new + text[e:]
            try:
                data = encode_text(text, enc, nl)
            except UnicodeEncodeError:
                raise Refuse("a reference in %s would have to be rewritten, and the new path "
                             "cannot be written in that file's encoding" % rel)
            if data == raw:
                continue
            why = eng.blocked(rel) or (eng.blocked(new_rel) if new_rel != rel else None)
            if why:
                raise Refuse("a reference in %s would have to be rewritten, and that file is "
                             "off limits: %s" % (rel, why))
            rewrites.append((new_rel, raw, data))
        for rel in sorted(index.non_text):
            if _file_contains_any(self.world, rel, src_needles_b):
                skipped_non_text.append(rel)
        skipped_non_text.sort()
        if skipped_non_text:
            notes.append("%s appears in non-text file%s, not rewritten: %s" % (
                self.src, "" if len(skipped_non_text) == 1 else "s",
                _shown(skipped_non_text)))
        return rewrites, self.plan_links(index), mentions, notes

    def plan_links(self, index):
        out = []
        for link in sorted(index.links):
            text, in_repo = index.links[link]
            link_new = self.map(link)
            new = self.relink(link, link_new, text)
            if new is None or new == text:
                continue
            if pc.WINDOWS:
                raise Refuse("the link %s points at it, and links are not changed on Windows; "
                             "leave it where it is, or remake the link yourself" % link)
            if in_repo:
                raise Refuse("the symlink %s inside a nested repository points at it" % link)
            if link_new == link:
                why = self.eng.off_limits(link)
                if why:
                    raise Refuse("the symlink %s points at it and cannot be retargeted: %s"
                                 % (link, why))
            out.append((link_new, text, new))
        return out

    def relink(self, link, link_new, text):
        if not text:
            return None
        if pc.is_absolute(text):
            norm = ("/" if text.startswith("/") else "") + "/".join(
                p for p in text.split("/") if p not in ("", "."))
            for pre in self.eng.root_prefixes:
                if pc.has_prefix(norm + "/", pre):
                    rel = norm[len(pre):]
                    if rel and ".." not in rel.split("/") and self.tail(rel) is not None:
                        return pre + self.map(rel)
            return None
        d_old, d_new = parent_of(link), parent_of(link_new)
        target = lexical(d_old, text)
        if target.split("/")[0] != ".." and target:
            target_new = self.map(target)
        else:
            target_new = target
        if target_new == target and d_new == d_old:
            return None
        new = relpath(target_new, d_new)
        return None if new == relpath(target, d_old) and d_new == d_old else new


def own_writes(sd, since):
    """Files this tool wrote in runs journaled after ``since`` (epoch
    seconds): relpath as it is now -> SHA-1 the file had after the write."""
    out = {}
    jdir = os.path.join(sd, "journal")
    try:
        names = sorted(n for n in os.listdir(jdir) if n.endswith(".jsonl"))
    except OSError:
        return out
    for name in names[-8:]:
        path = os.path.join(jdir, name)
        try:
            if os.stat(path).st_mtime < since:
                continue
            journal = pa_undo.read_journal(path)
        except (OSError, ValueError):
            continue
        if journal["undone"] is not None:
            continue
        for s in journal["steps"]:
            if s["seq"] in journal["reversed"]:
                continue
            op = s.get("op")
            if op in ("rewrite", "create") and isinstance(s.get("file"), str):
                out[s["file"]] = s.get("sha_after")
            elif op == "rename" and isinstance(s.get("from"), str) and isinstance(
                    s.get("to"), str):
                out = dict((s["to"] + k[len(s["from"]):] if under(k, s["from"]) else k, v)
                           for k, v in out.items())
    return out


# ------------------------------------------------------------------- engine

def _words(text):
    return set(w.casefold() for w in _FACT_TOKEN_RE.findall(text))


class Engine(object):
    def __init__(self, root, world, rules, config, mode, scan, run_id, sd):
        self.root, self.world, self.rules, self.config = root, world, rules, config
        self.mode, self.run_id, self.sd = mode, run_id, sd
        self.unattended = mode == "unattended"
        self.st_rel = rules.st_rel
        self.jpath = pa_undo.journal_file(sd, run_id)
        self.findings = dict((f.get("id"), f) for f in scan.get("findings", [])
                             if isinstance(f, dict) and isinstance(f.get("id"), str))
        self.root_prefixes = pc.root_prefixes(root)
        self.inbound = [(str(i.get("from")), self.inbound_rel(i.get("to")))
                        for i in scan.get("inbound", []) if isinstance(i, dict)]
        self.now = time.time()
        self.quiet_min = int(config.get("quiet_minutes", 10))
        self.max_moves = int(config.get("max_moves", 200))
        self.seq = 0
        self.cur = None
        self._actions = []
        self.cur_steps = []
        self.results = []
        self.moves = []          # (src, dst) applied, in order
        self.touched = []        # paths this run wrote or moved
        self.origins = {}        # rule file -> original line number of each current line
        self.failure = None
        self.interrupted = None
        self._index = None
        self._halted = False     # not looked up yet
        self.own = None          # rel -> sha1 after this tool's own recent writes

    # --- bookkeeping

    def halted(self):
        """The id of a cut-off run that waits to be settled, or None."""
        if self._halted is False:
            left = [r[0] for r in pa_undo.unfinished_runs(self.root, self.config, holding=True)
                    if r[0] != self.run_id]
            self._halted = left[0] if left else None
        return self._halted

    def index(self):
        if self._index is None:
            self._index = Index(self.world, self.st_rel)
        return self._index

    def step(self, entry, fn):
        """Journal first, then act."""
        self.seq += 1
        rec = dict(entry, t="step", seq=self.seq, action=self.cur)
        if not self.world.dry:
            pc.append_jsonl(self.jpath, rec)
        self.cur_steps.append(rec)
        fn()

    def backup(self, rel, raw, tag=""):
        b = join("backups", self.run_id, "%05d%s" % (self.seq + 1, tag), rel)
        if not self.world.dry:
            path = os.path.join(self.sd, *b.split("/"))
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as f:
                f.write(raw)
                f.flush()
                os.fsync(f.fileno())
        return b

    def original(self, rel):
        """Where ``rel`` was before this run moved it."""
        for src, dst in reversed(self.moves):
            if under(rel, dst):
                rel = src + rel[len(dst):]
        return rel

    def moved_now(self, rel):
        for src, dst in self.moves:
            if under(rel, src):
                rel = dst + rel[len(src):]
        return rel

    def case_blind(self, rel):
        name = rel.rsplit("/", 1)[-1]
        if name.swapcase() == name:
            return False
        other = join(parent_of(rel), name.swapcase())
        return self.world.kind(other) is not None and self.world.same_entry(rel, other)

    # --- guards

    def spell(self, rel):
        """``rel`` with every existing component spelled as on disk."""
        out, parts = [], rel.split("/")
        for i, part in enumerate(parts):
            if self.world.kind(join("/".join(out), part)) is None:
                out.extend(parts[i:])
                break
            names = self.world.listdir("/".join(out))
            if part not in names:
                want = _fold(part)
                for n in names:
                    if _fold(n) == want:
                        part = n
                        break
                else:
                    if pc.WINDOWS:      # "a.md." and "LONGNA~1.MD" open a file, and no red line names them
                        raise Refuse("`%s` is another way Windows spells a file or folder here; "
                                     "use the name the folder lists" % part)
            out.append(part)
        return "/".join(out)

    def clean(self, raw, what, new_name=False):
        """A path from the plan as a relpath that stays inside the project.
        ``new_name``: the last component is a name being given (the
        destination of a move), so it keeps the plan's spelling."""
        rel = pc.norm_rel(raw)
        if rel is None:
            raise Refuse("%s %r is not a path inside the project (absolute paths, \"~\" "
                         "and \"..\" are refused)" % (what, raw))
        if new_name:
            rel = join(self.spell(parent_of(rel)) if parent_of(rel) else "",
                       rel.rsplit("/", 1)[-1])
        else:
            rel = self.spell(rel)
        parts = rel.split("/")
        for i in range(1, len(parts)):
            anc = "/".join(parts[:i])
            k = self.world.kind(anc)
            if k is None:
                break
            if k == "symlink":
                raise Refuse("%s %s goes through the symlink %s; name the real location"
                             % (what, rel, anc))
            if k != "dir":
                raise Refuse("%s %s: %s is not a folder" % (what, rel, anc))
        if not self.world.confined(rel):
            raise Refuse("%s %s resolves outside the project" % (what, rel))
        return rel

    def real_file(self, rel, what):
        """Follow ``rel`` when it is a symlink to a file inside the project
        (CLAUDE.md -> AGENTS.md): the real file is the one edited."""
        for _ in range(8):
            if self.world.kind(rel) != "symlink":
                return rel
            text = self.world.readlink(rel)
            nxt = None
            if pc.is_absolute(text):
                for pre in self.root_prefixes:
                    if pc.has_prefix(text, pre):
                        nxt = pc.norm_rel(text[len(pre):])
            else:
                nxt = pc.join_rel(parent_of(rel), text)
            if nxt is None:
                raise Refuse("%s %s is a symlink that leaves the project" % (what, rel))
            rel = self.clean(nxt, what)
        raise Refuse("%s %s: too many levels of symlinks" % (what, rel))

    def off_limits(self, rel, op=None):
        """Why a plan may not touch ``rel``, or None."""
        r = self.rules
        cf = _fold(rel).split("/")
        st = _fold(self.st_rel).split("/")
        if cf[:len(st)] == st:
            return "the state directory is never touched by a plan"
        if any(p in VCS_DIRS for p in cf):
            return "repository data (.git) is never touched"
        if op != "discard" and pc.is_skipped(rel, self.st_rel):
            return "tool-owned or skipped path"
        for repo in r.repos:
            if under(rel, repo):
                return "inside the nested repository %s" % repo
        if pc.is_credential(rel, self.st_rel):
            return "credential-like name; never touched"
        g = pc.glob_match_any(r.protected, rel, case_sensitive=False)
        if g:
            return "protected by `%s`" % g
        return None

    def quiet(self, rel):
        """Why the file ``rel`` is left alone by an unattended run (it was
        modified within quiet_minutes), or None. What this run wrote, and
        what an earlier run of this tool wrote and nobody changed since, is
        not somebody at work."""
        if not self.unattended or not self.quiet_min:
            return None
        if any(under(rel, p) for p in self.touched):
            return None
        age = self.now - self.world.times(rel)[1] / 1e9
        if age >= self.quiet_min * 60:
            return None
        if self.own is None:
            self.own = own_writes(self.sd, self.now - self.quiet_min * 60)
        sha = self.own.get(rel)
        if sha and self.world.kind(rel) == "file" and self.world.sha1(rel) == sha:
            return None
        return "modified %d min ago, inside quiet_minutes=%d: someone may be working" % (
            max(int(age // 60), 0), self.quiet_min)

    def busy_tree(self, rel, kind):
        """Why ``rel``, or the first such file inside it, is in use or not all
        here, or None. An unattended run also leaves what is only in the cloud."""
        def one(p, names):
            why = pc.busy_name(p.rsplit("/", 1)[-1], names)
            if why is None and self.unattended and pc.cloud_only(self.world.path(p)):
                why = "is only in the cloud"
            return "%s %s; leave it for a later run" % (p, why) if why else None
        if kind == "file":
            return one(rel, set(n.lower() for n in self.world.listdir(parent_of(rel))))
        if kind != "dir":
            return None
        why = pc.busy_name(rel.rsplit("/", 1)[-1], ())
        if why:
            return "%s %s; leave it for a later run" % (rel, why)
        stack = [rel]
        while stack:
            d = stack.pop()
            names = self.world.listdir(d)
            have = set(n.lower() for n in names)
            for name in names:
                sub = d + "/" + name
                if pc.is_skipped(sub, self.st_rel):
                    continue
                k = self.world.kind(sub)
                why = one(sub, have) if k in ("file", "dir") else None
                if why:
                    return why
                if k == "dir":
                    stack.append(sub)
        return None

    def not_in_cloud(self, rel):
        if self.world.kind(pc.cloud_placeholder(rel)) is not None:
            raise Refuse("%s exists, only in the cloud; nothing is written over it" % rel)

    def new_names(self, dst, src=""):
        """Refuse a name this action gives that other systems cannot hold."""
        kept = set(src.split("/"))
        for i, name in enumerate(dst.split("/")):
            if name in kept or self.world.kind("/".join(dst.split("/")[:i + 1])) is not None:
                continue
            why = pc.bad_new_name(name)
            if why:
                raise Refuse("the new name `%s` %s" % (name, why))

    def quiet_tree(self, rel, kind, everything=False):
        """``quiet`` for a file, or for the first file found inside a folder.
        ``everything``: look inside tool directories too (a cache in use)."""
        if not self.unattended or not self.quiet_min or kind not in ("file", "dir"):
            return None
        if kind == "file":
            return self.quiet(rel)
        stack = [rel]
        while stack:
            d = stack.pop()
            for name in self.world.listdir(d):
                sub = d + "/" + name
                if name in pc.SKIP_FILE_NAMES or name.startswith(pc.SKIP_FILE_PREFIXES) or (
                        not everything and pc.is_skipped(sub, self.st_rel)):
                    continue
                k = self.world.kind(sub)
                if k == "dir":
                    stack.append(sub)
                elif k == "file":
                    why = self.quiet(sub)
                    if why:
                        return "%s inside it was %s" % (sub, why)
        return None

    def blocked(self, rel):
        """Why this run may not write into the file ``rel``, or None."""
        return self.off_limits(rel) or self.quiet(rel)

    def check(self, rel, what, op=None):
        why = self.off_limits(rel, op)
        if why:
            raise Refuse("%s %s: %s" % (what, rel, why))

    def tree(self, rel, what, op=None):
        """Walk a folder that is about to travel and refuse what may not."""
        st = _fold(self.st_rel)
        if under(st, _fold(rel)):
            raise Refuse("%s %s holds the state directory" % (what, rel))
        stack = [rel]
        while stack:
            d = stack.pop()
            for name in self.world.listdir(d):
                sub = d + "/" + name
                if name.casefold() in VCS_DIRS:
                    raise Refuse("%s %s holds a repository (%s); nested repositories are "
                                 "never rearranged" % (what, rel, sub))
                kind = self.world.kind(sub)
                if pc.is_skipped(sub, self.st_rel) or (
                        kind == "dir"
                        and self.world.kind(sub + "/" + pc.VIRTUALENV_MARKER) == "file"):
                    continue
                if pc.is_credential(sub, self.st_rel):
                    raise Refuse("%s %s holds the credential-like %s" % (what, rel, sub))
                g = pc.glob_match_any(self.rules.protected, sub, case_sensitive=False)
                if g:
                    raise Refuse("%s %s holds %s, protected by `%s`" % (what, rel, sub, g))
                if kind == "dir":
                    stack.append(sub)

    def flattening(self, act, src, kind):
        """Why this move restructures what only a session may restructure, or
        None: it names a depth or name finding in ``fixes``; or its source is,
        holds or lies inside a folder a ``too-deep`` finding lists in
        ``members``, the folder of a ``single-child-chain``, an item an
        ``unclear-name`` or ``look-alike-names`` finding names, or a folder a
        ``mixed-axis`` finding lists; or it is or holds the folder whose level
        a ``mixed-axis`` finding names. Moving a folder that holds a named
        item would carry it out of reach of the finding's paths."""
        ids = act.get("fixes")
        ids = [ids] if isinstance(ids, str) else list(ids or [])
        for i in ids:
            f = self.findings.get(i)
            if f and f.get("type") in DEPTH_FINDINGS + NAME_FINDINGS:
                return "it fixes %s, a %s finding" % (i, f["type"])
        for f in self.findings.values():
            if f.get("type") == "too-deep":
                hit = [m for m in f.get("members") or [] if isinstance(m, str) and m
                       and (under(src, m) or under(m, src))]
            elif f.get("type") == "single-child-chain" and isinstance(f.get("path"), str):
                hit = [f["path"]] if (under(src, f["path"]) or under(f["path"], src)) else []
            elif f.get("type") in ("unclear-name", "look-alike-names"):
                hit = [m for m in (f.get("members") or [f.get("path")])
                       if isinstance(m, str) and m and (under(src, m) or under(m, src))]
            elif f.get("type") == "mixed-axis":
                level = f.get("path") if f.get("path") not in (None, "", ".") else None
                hit = [m for m in list(f.get("dated") or []) + list(f.get("topics") or [])
                       if isinstance(m, str) and m and (under(src, m) or under(m, src))]
                if not hit and isinstance(level, str) and under(level, src):
                    hit = [level]
            else:
                continue
            if hit:
                return "%s is part of `%s`, which the %s finding %s names" % (
                    src, hit[0], f["type"], f.get("id"))
        return None

    def need_class(self, act, allowed, paths, required=True):
        cls = act.get("class")
        if not cls:
            if required:
                raise Refuse("class is required in unattended mode")
            return None
        if cls not in pc.ACTION_CLASSES:
            raise Refuse("unknown class `%s`" % cls)
        if self.rules.authority is not None and cls not in self.rules.authority:
            raise Refuse("class `%s` is not in the project's pa:authority list" % cls)
        folder = self.rules.narrowed(cls, paths)
        if folder:
            raise Refuse("class `%s` is not in the pa:authority list of %s/" % (cls, folder))
        if allowed and cls not in allowed:
            raise Refuse("class `%s` does not cover %s" % (cls, act["op"]))
        return cls

    def inbound_rel(self, to):
        """Relpath of the target of a reference from outside, or None."""
        if not isinstance(to, str) or not to:
            return None
        to = pc.posix(to)
        if pc.is_absolute(to):
            for pre in self.root_prefixes:
                if pc.has_prefix(to, pre):
                    return pc.norm_rel(to[len(pre):])
            return None
        return pc.norm_rel(to)


    def is_rule(self, rel):
        return self.original(rel) in self.rules.rule_files or rel in self.rules.aliases

    def rule_like(self, rel):
        orig = self.original(rel)
        name = rel.rsplit("/", 1)[-1]
        if (self.is_rule(rel) or _fold(name) in ENTRY_NAMES
                or under(_fold(rel), _fold(pc.RULES_DIR))):
            return True
        for p in (rel, orig):
            fp = _fold(p)
            if fp in self.rules.imported_rules:
                return True
            if any(under(fp, r) for r in self.rules.routed_rules):
                return True
        return False

    def inbound_to(self, rel):
        same = _fold if pc.WINDOWS else (lambda x: x)
        return sorted(set(frm for frm, to in self.inbound if to and under(same(to), same(rel))))

    def make_dirs(self, rel):
        made, cur = [], ""
        for part in rel.split("/") if rel else []:
            cur = join(cur, part)
            if self.world.kind(cur) is None:
                self.step({"op": "mkdir", "path": cur}, lambda p=cur: self.world.mkdir(p))
                made.append(cur)
        return made

    # --- steps shared by several actions

    def rewrite(self, rel, raw, data, why, backup=None):
        """Replace the content of the existing file ``rel``. ``backup``: a
        pre-change copy already taken with ``backup``."""
        if self.world.read_bytes(rel) != raw:
            raise RuntimeError("%s changed on disk while the plan was running" % rel)
        at, mt = self.world.times(rel)
        # the new text is kept too: an undo can then leave alone what the user adds to it
        after = self.backup(rel, data, "-after") if len(data) <= MERGE_MAX_BYTES else None
        self.step({"op": "rewrite", "file": rel, "backup": backup or self.backup(rel, raw), "after": after,
                   "sha_before": sha1_bytes(raw), "sha_after": sha1_bytes(data),
                   "atime_ns": at, "mtime_ns": mt, "why": why},
                  lambda: self.world.write_bytes(rel, data))
        self.touched.append(rel)
        if self._index is not None:
            self._index.wrote(rel, data)

    def create(self, rel, data, why=None):
        """Create the file ``rel``, which must not exist yet."""
        self.step({"op": "create", "file": rel, "sha_after": sha1_bytes(data), "why": why},
                  lambda: self.world.create_bytes(rel, data))
        self.touched.append(rel)
        if self._index is not None:
            self._index.created(rel, data)

    def read_text_file(self, rel, what):
        kind = self.world.kind(rel)
        if kind is None:
            raise Refuse("%s %s does not exist" % (what, rel))
        if kind != "file":
            raise Refuse("%s %s is not a regular file" % (what, rel))
        if not self.world.is_text(rel):
            raise Refuse("%s %s is not a text file" % (what, rel))
        raw = self.world.read_bytes(rel)
        if not is_certainly_text(rel, raw):
            raise Refuse("%s %s is not a text file" % (what, rel))
        return (raw,) + decode_text(raw)

    # --- actions

    def do_mkdir(self, act):
        rel = self.clean(act["path"], "path")
        self.check(rel, "path")
        self.new_names(rel)
        if self.unattended:
            self.need_class(act, None, [rel])
        kind = self.world.kind(rel)
        if kind == "dir":
            return None
        if kind is not None:
            raise Refuse("%s exists and is not a folder" % rel)
        return {"created_dirs": self.make_dirs(rel)}

    def refuse_replacement(self, rel, verb):
        """A later write of a code, LaTeX or config file into the place this
        step empties would rewrite that file by another route: refuse the
        step, so the write meets the original and is refused too."""
        if self.cur is None:
            return
        low = rel.lower()
        for later in getattr(self, "_actions", [])[self.cur + 1:]:
            if not isinstance(later, dict) or later.get("op") != "write":
                continue
            f = later.get("file")
            if not isinstance(f, str):
                continue
            try:
                f = self.clean(f, "file")
            except Refuse:
                continue
            if not is_doc(f) and under(f.lower(), low) and (
                    f.lower() == low or self.world.kind(rel + f[len(rel):]) == "file"):
                raise Refuse("the plan %s %s and later writes %s in its place; code, LaTeX and "
                             "config files are never rewritten, so neither step runs" % (verb, rel, f))

    def do_write(self, act):
        rel = self.clean(act["file"], "file")
        kind = self.world.kind(rel)
        if kind == "symlink":
            raise Refuse("%s exists (a symlink%s); nothing is overwritten" % (
                rel, "" if self.target_exists(rel) else " whose target is missing"))
        if kind is not None:
            raise Refuse("%s exists; write only creates, use edit or append" % rel)
        self.not_in_cloud(rel)
        self.new_names(rel)
        self.check(rel, "file")
        if not is_doc(rel):
            low = rel.lower()
            gone = None
            for s, d in self.moves:
                if low == s.lower() or (under(low, s.lower())
                                        and self.world.kind(join(d, rel[len(s) + 1:])) is not None):
                    gone = "moved"
            if self.world.kind(join(self.st_rel, "trash", self.run_id, rel)) is not None:
                gone = "discarded"
            if gone:
                raise Refuse("this run %s %s; writing a new one there rewrites a code, LaTeX or "
                             "config file, which a plan never does" % (gone, rel))
        if self.unattended:
            self.need_class(act, ("fix-rule-facts", "update-memory"), [rel])
            if self.rules.memory_kind(rel) is None:
                raise Refuse("an unattended run writes only a missing memory file named in "
                             "pa:memory; %s is not one" % rel)
            if self.rule_like(rel):
                raise Refuse("an unattended run does not write rule files")
            if _PA_MARKER_INLINE_RE.search(act["content"]):
                raise Refuse("an unattended run does not write text containing a pa: marker")
        data = act["content"].encode("utf-8")
        made = self.make_dirs(parent_of(rel))
        self.step({"op": "create", "file": rel, "sha_after": sha1_bytes(data)},
                  lambda: self.world.create_bytes(rel, data))
        self.touched.append(rel)
        if self._index is not None:
            self._index.created(rel, data)
        return {"created_dirs": made}

    def target_exists(self, link):
        try:
            return os.path.exists(self.world.path(link))
        except OSError:
            return False

    def do_edit(self, act):
        rel = self.real_file(self.clean(act["file"], "file"), "file")
        self.check(rel, "file")
        raw, text, enc, nl = self.read_text_file(rel, "file")
        if not is_doc(rel):
            raise Refuse("%s is not a prose document (code, LaTeX or config); a plan edits "
                         "only rule, memory and other prose files" % rel)
        old, new = act["old"], act["new"]
        if nl:
            old = old.replace("\r\n", "\n").replace("\r", "\n")
            new = new.replace("\r\n", "\n").replace("\r", "\n")
        if not old:
            raise Refuse("old is empty")
        n = text.count(old)
        if n != 1:
            raise Refuse("old text occurs %d times in %s; it must occur exactly once" % (n, rel))
        if old == new:
            raise Refuse("old and new are the same text")
        start = text.index(old)
        new_text = text[:start] + new + text[start + len(old):]
        try:
            data = encode_text(new_text, enc, nl)
        except UnicodeEncodeError:
            raise Refuse("the new text cannot be written in the encoding of %s" % rel)
        first = text.count("\n", 0, start)
        last = text.count("\n", 0, start + max(len(old) - 1, 0))
        if self.unattended:
            cls = self.need_class(act, ("fix-rule-facts", "update-memory"), [rel])
            if cls == "update-memory":
                if self.rules.memory_kind(rel) != "status":
                    self.memory_edit(rel, act, text, old, new)
                if _PA_MARKER_INLINE_RE.search(new):
                    raise Refuse("an unattended run does not write text containing a pa: marker")
            else:
                if not self.is_rule(rel):
                    raise Refuse("fix-rule-facts edits rule files; %s is not one" % rel)
                self.rule_edit(rel, act, text, new_text, first, last, old, new)
            why = self.quiet(rel)
            if why:
                raise Refuse("%s: %s" % (rel, why))
        self.rewrite(rel, raw, data, "edit")
        self.shift_lines(rel, text, new_text, first, last)
        return {}

    def memory_edit(self, rel, act, text, old, new):
        """An unattended edit of a memory file other than the status file: one
        fact's line gets its new value, or a decision's line a note at its end."""
        kind = self.rules.memory_kind(rel)
        if kind not in ("facts", "decisions"):
            raise Refuse("update-memory edits only the status file and single lines of the facts "
                         "and decisions files named in pa:memory; other memory files are "
                         "appended to")
        if self.rule_like(rel):
            raise Refuse("%s is a rule file; update-memory does not edit it" % rel)
        if not _SESSION_RE.match(act.get("source") or ""):
            raise Refuse("an unattended edit of a %s file needs `source` naming its session" % kind)
        if "\n" in old + new or not new.strip() or old not in text.split("\n"):
            raise Refuse("an unattended edit of a %s file replaces one whole line by one line" % kind)
        if re.match(r"\s*(?:#|$|\|?[\s:|-]+$)", old) or "<!--" in old or "<!--" in new:
            raise Refuse("an unattended edit of a %s file replaces an entry, not a heading, a "
                         "separator, a blank line or a marker" % kind)
        if kind == "facts":
            # the last bracket may go: it holds the value before the one that goes now
            lost = _words(re.sub(r"\s*[(（][^()（）]*[)）]\s*$", "", old)) - _words(new)
            if lost:
                raise Refuse("the new line drops `%s`; keep the old value in brackets, as in "
                             "(<date>, was <old value>)" % "`, `".join(sorted(lost)[:4]))
        if kind == "decisions" and not new.startswith(old):
            raise Refuse("a decision is never rewritten: `new` must keep the line and only add "
                         "to its end")

    def lines_of(self, rel, text):
        if rel not in self.origins:
            self.origins[rel] = list(range(1, text.count("\n") + 2))
        return self.origins[rel]

    def shift_lines(self, rel, text, new_text, first, last):
        origins = self.lines_of(rel, text)
        was = last - first + 1
        now = was + new_text.count("\n") - text.count("\n")
        keep = origins[first:last + 1]
        mid = keep[:now] + [None] * max(now - was, 0)
        self.origins[rel] = origins[:first] + mid + origins[last + 1:]

    def rule_edit(self, rel, act, text, new_text, first, last, old, new):
        """An unattended edit of a rule file repairs a fact the scan found."""
        ids = act.get("fixes")
        ids = [ids] if isinstance(ids, str) else list(ids or [])
        if not ids:
            raise Refuse("an unattended edit of a rule file needs `fixes` naming a current "
                         "finding")
        found = [self.findings[i] for i in ids if i in self.findings]
        if not found:
            raise Refuse("fixes names no current finding (%s)" % ", ".join(ids))
        usable = [f for f in found if f.get("type") in RULE_EDIT_FINDINGS]
        if not usable:
            raise Refuse("finding %s is a %s; unattended rule edits repair only %s" % (
                found[0].get("id"), found[0].get("type"), ", ".join(RULE_EDIT_FINDINGS)))
        # original line number of every line the edit replaces (None = a line
        # this run added)
        touched = self.lines_of(rel, text)[first:last + 1]
        here = set(_norm_ref(p) for p in (
            [self.original(rel)]
            + (list(self.rules.aliases) if rel in self.rules.rule_files else [])))
        pointed = {}
        for f in usable:
            if f.get("type") != "dead-pointer":
                continue
            line, rf = f.get("line"), f.get("rule_file")
            if isinstance(line, int) and not isinstance(line, bool) and isinstance(rf, str):
                if _norm_ref(rf) in here:
                    pointed.setdefault(line, []).append(f)
        # a dead-pointer repair is token-scoped: same lines, every character
        # outside the dead path token stays byte-identical, and the new path
        # must exist on disk or be created by this plan
        if touched and all(n in pointed for n in touched):
            before_lines = text.split("\n")
            after_lines = new_text.split("\n")
            if (len(before_lines) == len(after_lines)
                    and before_lines[:first] == after_lines[:first]
                    and before_lines[last + 1:] == after_lines[last + 1:]):
                err = self._check_dead_pointer_lines(
                    rel, text, before_lines, after_lines, first, last, touched, pointed)
                if err is None:
                    return
                kind, tok, fid = err
                if kind == "missing":
                    raise Refuse("replacement path `%s` for finding %s does not exist on disk "
                                 "or in this plan" % (tok, fid))
                raise Refuse("the edit changes more than the dead path token finding %s points "
                             "at; an unattended run repairs only that path token" % fid)
            fid = pointed[touched[0]][0].get("id")
            raise Refuse("the edit changes more than the line finding %s points at; an "
                         "unattended run repairs the fact on that line and nothing else" % fid)
        for f in usable:
            if f.get("type") == "unmapped":
                rf = f.get("rule_file")
                if isinstance(rf, str) and _norm_ref(rf) not in here:
                    continue
                if self.adds_tree_line(f, text, new_text, first, last):
                    return
        fid = usable[0].get("id")
        if any(n in pointed for n in touched):
            raise Refuse("the edit changes more than the line finding %s points at; an "
                         "unattended run repairs the fact on that line and nothing else" % fid)
        raise Refuse("the edit does not touch the line finding %s points at" % fid)

    def _planned_creations(self):
        """(set of folded relpaths, list of (src, dst) moves) that later
        actions of the same plan would create."""
        paths, moves = set(), []

        def add_ancestors(rel):
            parts = rel.split("/")
            for i in range(1, len(parts) + 1):
                paths.add(_fold("/".join(parts[:i])))

        for act in self._actions[self.cur + 1:]:
            op = act.get("op")
            if self.unattended:
                cls = act.get("class")
                if not cls or cls not in pc.ACTION_CLASSES:
                    continue
                if self.rules.authority is not None and cls not in self.rules.authority:
                    continue
            if op == "mkdir":
                p = pc.norm_rel(act.get("path"))
                if p and not self.off_limits(p):
                    if not (self.unattended and self.rules.narrowed(act.get("class"), [p])):
                        add_ancestors(p)
            elif op == "write":
                p = pc.norm_rel(act.get("file"))
                if p and not self.off_limits(p):
                    if self.unattended:
                        if act.get("class") not in ("fix-rule-facts", "update-memory"):
                            continue
                        if self.rules.narrowed(act.get("class"), [p]):
                            continue
                        if self.rules.memory_kind(p) is None or self.rule_like(p):
                            continue
                    add_ancestors(p)
            elif op == "move":
                src, dst = pc.norm_rel(act.get("from")), pc.norm_rel(act.get("to"))
                if src and dst and not self.off_limits(src) and not self.off_limits(dst):
                    if self.unattended:
                        if act.get("class") not in MOVE_CLASSES:
                            continue
                        if self.rules.narrowed(act.get("class"), [src, dst]):
                            continue
                    if self.world.kind(src) is None and _fold(src) not in paths:
                        continue
                    add_ancestors(dst)
                    moves.append((src, dst))
        return paths, moves

    def _path_exists_or_planned(self, cand, planned_paths, planned_moves):
        if not cand:
            return False
        if self.world.kind(cand) is not None and self.world.confined(cand):
            return True
        if _fold(cand) in planned_paths:
            return True
        for src, dst in planned_moves:
            if under(cand, dst):
                orig = src + cand[len(dst):]
                if self.world.kind(orig) is not None and self.world.confined(orig):
                    return True
        return False

    def _has_suffix(self, cand):
        want = [_fold(p) for p in cand.split("/")]
        n = len(want)
        stack = [""]
        while stack:
            d = stack.pop()
            for name in self.world.listdir(d):
                rel = join(d, name)
                if pc.is_skipped(rel, self.st_rel):
                    continue
                parts = [_fold(p) for p in rel.split("/")]
                if len(parts) >= n and parts[-n:] == want:
                    return True
                kind = self.world.kind(rel)
                if kind == "dir" and self.world.kind(rel + "/" + pc.VIRTUALENV_MARKER) != "file":
                    stack.append(rel)
        return False

    @classmethod
    def _rule_line_context(cls, text):
        """(declared_lines, tree_lines) for 1-based lines in ``text``."""
        declared, tree_lines = set(), {}
        marked_code = set()
        for block in pc.parse_markers(text):
            if block["kind"] == "code":
                marked_code.add(block["start_line"])
            if block["marker"] in _PATH_MARKERS and block["kind"] != "empty":
                declared.update(range(block["start_line"], block["end_line"] + 1))
            if block["marker"] == "pa:tree" and block["kind"] == "code":
                for ent in pc.parse_tree(block["items"]):
                    if not ent["placeholder"]:
                        tree_lines[block["lines"][ent["index"]]] = _norm_ref(ent["path"])
        lines = re.split(r"\r\n|\r|\n", text)
        if lines and lines[-1] == "":
            lines.pop()
        for start, body in cls._fenced_blocks(lines):
            if start + 1 in marked_code:
                continue
            marked = sum(1 for b in body if _TREE_MARK_RE.search(b))
            if marked < 2 or marked * 2 < sum(1 for b in body if b.strip()):
                continue
            for ent in pc.parse_tree(body):
                if not ent["placeholder"]:
                    tree_lines[start + 2 + ent["index"]] = _norm_ref(ent["path"])
        return declared, tree_lines

    @staticmethod
    def _tree_leaf_span(line):
        m = _TREE_CONN_RE.match(line)
        s = m.end() if m else _TREE_PREFIX_RE.match(line).end()
        while s < len(line) and line[s] in " \t":
            s += 1
        if s >= len(line):
            return None
        cut = _TREE_CUT_RE.search(line, s)
        e = cut.start() if cut else len(line)
        while e > s and line[e - 1] in " \t\r":
            e -= 1
        pm = re.match(r"^(.*?(?:/|\.[A-Za-z0-9]{1,8}))\s*[(（].*[)）]$", line[s:e])
        if pm:
            e = s + pm.end(1)
        while s < e and line[s] in "`*\"'":
            s += 1
        while e > s and line[e - 1] in "`*\"'":
            e -= 1
        return (s, e) if e > s else None

    def _token_matches_finding(self, raw_tok, finding, rule_dir):
        if not raw_tok:
            return False
        f_tok = finding.get("token")
        f_path = _norm_ref(finding.get("path") or "")
        raw_norm = _norm_ref(raw_tok)
        if isinstance(f_tok, str) and f_tok:
            if _norm_ref(f_tok) == raw_norm or pc.nfc(f_tok) == pc.nfc(raw_tok):
                return True
        if not f_path:
            return False
        if raw_norm == f_path:
            return True
        stripped = raw_tok.strip().rstrip("/")
        for base in (rule_dir, ""):
            cand = pc.join_rel(base, stripped)
            if cand and _norm_ref(cand) == f_path:
                return True
        raw_tok = pc.posix(raw_tok)
        if pc.is_absolute(raw_tok):
            for pre in self.root_prefixes:
                if pc.has_prefix(raw_tok, pre):
                    r = pc.norm_rel(raw_tok[len(pre):])
                    if r and _norm_ref(r) == f_path:
                        return True
        return False

    def _dead_token_spans(self, line, finding, rule_dir, tree_path=None):
        """Candidate (start, end, kind) spans in ``line`` for the dead token."""
        out, seen = [], set()

        def add(s, e, kind):
            if e > s and (s, e, kind) not in seen:
                seen.add((s, e, kind))
                out.append((s, e, kind))

        if tree_path is not None and tree_path == _norm_ref(finding.get("path") or ""):
            span = self._tree_leaf_span(line)
            if span:
                add(span[0], span[1], "tree")

        pieces, pos = [], 0
        for m in _SPAN_RE.finditer(line):
            a, b = m.start(2), m.end(2)
            while a < b and line[a] in " \t":
                a += 1
            while b > a and line[b - 1] in " \t":
                b -= 1
            whole = line[a:b]
            lm = _LINE_NO_RE.search(whole)
            if self._token_matches_finding(whole, finding, rule_dir):
                add(a, b, "backtick")
            if lm and self._token_matches_finding(whole[:lm.start()], finding, rule_dir):
                add(a, a + lm.start(), "backtick")
                add(a, b, "backtick")
            if re.search(r"\s", whole):
                for wm in re.finditer(r"\S+", whole):
                    wa, wb = a + wm.start(), a + wm.end()
                    w = line[wa:wb]
                    wlm = _LINE_NO_RE.search(w)
                    if self._token_matches_finding(w, finding, rule_dir):
                        add(wa, wb, "backtick")
                    if wlm and self._token_matches_finding(w[:wlm.start()], finding, rule_dir):
                        add(wa, wa + wlm.start(), "backtick")
                        add(wa, wb, "backtick")
            pieces.append(line[pos:m.start()])
            pieces.append(" " * (m.end() - m.start()))
            pos = m.end()
        pieces.append(line[pos:])
        masked = "".join(pieces)

        def check_link(s, e, angle, wrap=None):
            while s < e and line[s] in " \t":
                s += 1
            while e > s and line[e - 1] in " \t":
                e -= 1
            ec = e
            for ch in "#?":
                idx = line.find(ch, s, ec)
                if idx != -1:
                    ec = idx
            if ec <= s:
                return
            try:
                tok = unquote(line[s:ec], errors="strict")
            except (UnicodeDecodeError, ValueError):
                return
            if self._token_matches_finding(tok, finding, rule_dir):
                add(s, ec, "link_angle" if angle else "link")
                if wrap and ec == e:
                    add(wrap[0], wrap[1], "link_wrapped")

        p = 0
        while True:
            i = masked.find("](", p)
            if i < 0:
                break
            j, depth = i + 2, 1
            while j < len(masked):
                if masked[j] == "(":
                    depth += 1
                elif masked[j] == ")":
                    depth -= 1
                    if depth == 0:
                        break
                j += 1
            if j >= len(masked):
                p = i + 2
                continue
            s, e = i + 2, j
            am = re.match(r"\s*(<([^>]*)>)", masked[s:e])
            if am:
                check_link(s + am.start(2), s + am.end(2), True,
                           (s + am.start(1), s + am.end(1)))
            else:
                t = re.search(r"\s+(?:\"[^\"]*\"|'[^']*'|\([^)]*\))\s*$", masked[s:e])
                check_link(s, s + t.start() if t else e, False)
            p = j + 1
        rm = _REFDEF_RE.match(masked)
        if rm:
            s, e = rm.span(1)
            if masked[s] == "<" and masked[e - 1] == ">":
                check_link(s + 1, e - 1, True, (s, e))
            else:
                check_link(s, e, False)
        for hm in _ATTR_RE.finditer(masked):
            g = 1 if hm.group(1) is not None else 2
            check_link(hm.start(g), hm.end(g), True)
        for im in _IMPORT_RE.finditer(masked):
            s, e = im.span(1)
            stop = _IMPORT_STOP_RE.search(masked, s, e)
            if stop:
                e = stop.start()
            while e > s and masked[e - 1] in ".:!?":
                e -= 1
            if self._token_matches_finding(line[s:e], finding, rule_dir):
                add(s, e, "import")
        return out

    def _valid_replacement_token(self, new_tok, kind, finding, rule_dir, allow_suffix,
                                 planned_paths, planned_moves):
        if not new_tok or any(c in new_tok for c in ("\r", "\n", "\0", "`", "|")):
            return False
        if _PA_MARKER_INLINE_RE.search(new_tok):
            return False
        tok = new_tok
        if kind == "tree":
            if (tok != tok.strip() or tok.startswith(("/", "~"))
                    or re.search(r"[\t<>\"'\[\]{}*]| {2,}|(?:^|\s)(?:#|←|<-|—|–|//|->|→|=>)",
                                 tok)):
                return False
            parent = parent_of(_norm_ref(finding.get("path") or ""))
            cand = pc.join_rel(parent, tok.rstrip("/"))
            return bool(cand) and self._path_exists_or_planned(
                cand, planned_paths, planned_moves)
        if kind in ("link", "link_angle", "link_wrapped"):
            angle = kind == "link_angle"
            if kind in ("link", "link_wrapped") and tok.startswith("<") and tok.endswith(">") \
                    and len(tok) > 2:
                tok = tok[1:-1]
                angle = True
            if any(c in tok for c in (")", "]", "<", ">", "\"", "'", "\t", "#", "?")):
                return False
            if not angle and " " in tok:
                return False
            try:
                tok = unquote(tok, errors="strict")
            except (UnicodeDecodeError, ValueError):
                return False
            if not tok or tok.startswith(("/", "~")) or "\\" in tok or "://" in tok:
                return False
            if any(c in tok for c in ("*", "?", "[", "]", "{", "}", "<", ">")):
                return False
        elif kind == "import":
            if (re.search(r"[\s,;，。；：、）)】》\"'()\[\]{}<>*?]", tok)
                    or tok.startswith(("/", "~", "@"))):
                return False
        else:
            if tok != tok.strip():
                return False
            tok = _LINE_NO_RE.sub("", tok)
            if not tok or tok.startswith("~") or "\\" in tok or "://" in tok:
                return False
            if any(c in tok for c in ("*", "?", "[", "]", "{", "}", "<", ">", "$", ";", "&")):
                return False
            if pc.is_absolute(tok):
                for pre in self.root_prefixes:
                    if pc.has_prefix(tok, pre):
                        cand = pc.norm_rel(tok[len(pre):])
                        return bool(cand) and self._path_exists_or_planned(
                            cand, planned_paths, planned_moves)
                return False
        core = tok.rstrip("/")
        if not core or core in (".", ".."):
            return False
        bases = (rule_dir, "") if kind in ("link", "link_angle", "link_wrapped") else ("", rule_dir)
        for base in bases:
            cand = pc.join_rel(base, core)
            if cand and self._path_exists_or_planned(cand, planned_paths, planned_moves):
                return True
        if allow_suffix and not core.startswith(("../", "./")):
            cand = pc.norm_rel(core)
            if cand and self._has_suffix(cand):
                return True
        return False

    def _line_replaces_dead_tokens(self, line_before, line_after, line_findings, rule_dir,
                                   allow_suffix, planned_paths, planned_moves, tree_path):
        """Return None if ``line_after`` differs from ``line_before`` only in
        dead path token(s) named by ``line_findings`` replaced by existing or
        planned path token(s); else (kind, bad_tok, fid)."""
        if line_before == line_after:
            return None
        missing = None
        all_slots = []
        for f in line_findings:
            f_spans = self._dead_token_spans(line_before, f, rule_dir, tree_path)
            if f_spans:
                all_slots.append((f, f_spans))
            for s, e, kind in f_spans:
                pre, suf = line_before[:s], line_before[e:]
                if (line_after.startswith(pre) and line_after.endswith(suf)
                        and len(line_after) >= len(pre) + len(suf)):
                    new_tok = line_after[len(pre):len(line_after) - len(suf)]
                    if self._valid_replacement_token(new_tok, kind, f, rule_dir, allow_suffix,
                                                     planned_paths, planned_moves):
                        return None
                    if new_tok and not any(c in new_tok for c in ("\r", "\n", "`", "|")) \
                            and not _PA_MARKER_INLINE_RE.search(new_tok):
                        missing = (new_tok, f.get("id"))
        if len(all_slots) > 1:
            # multiple dead-pointer findings on the same line: verify the fixed
            # text around their non-overlapping spans stays byte-identical
            chosen = []
            for f, f_spans in all_slots:
                for s, e, kind in f_spans:
                    if not any(s < ce and cs < e for cs, ce, _, _ in chosen):
                        chosen.append((s, e, kind, f))
                        break
            chosen.sort(key=lambda x: x[0])
            if len(chosen) > 1:
                segs = []
                cur = 0
                for s, e, _, _ in chosen:
                    segs.append(line_before[cur:s])
                    cur = e
                segs.append(line_before[cur:])
                if line_after.startswith(segs[0]) and line_after.endswith(segs[-1]):
                    pos = len(segs[0])
                    end_lim = len(line_after) - len(segs[-1])
                    toks, ok = [], pos <= end_lim
                    for k in range(len(chosen)):
                        if not ok:
                            break
                        if k + 1 < len(chosen):
                            mid = segs[k + 1]
                            nxt = line_after.find(mid, pos, end_lim)
                            if nxt == -1:
                                ok = False
                                break
                            toks.append(line_after[pos:nxt])
                            pos = nxt + len(mid)
                        else:
                            toks.append(line_after[pos:end_lim])
                    if ok and len(toks) == len(chosen):
                        all_good = True
                        for new_tok, (s, e, kind, f) in zip(toks, chosen):
                            if new_tok == line_before[s:e]:
                                continue
                            if not self._valid_replacement_token(
                                    new_tok, kind, f, rule_dir, allow_suffix,
                                    planned_paths, planned_moves):
                                all_good = False
                                if new_tok and not any(c in new_tok for c in ("\r", "\n", "`", "|")):
                                    missing = (new_tok, f.get("id"))
                                break
                        if all_good:
                            return None
        if missing is not None:
            return ("missing", missing[0], missing[1])
        return ("extra", None, line_findings[0].get("id"))

    def _check_dead_pointer_lines(self, rel, text, before_lines, after_lines, first, last,
                                  touched, pointed):
        rule_dir = parent_of(rel)
        declared, tree_lines = self._rule_line_context(text)
        planned_paths, planned_moves = self._planned_creations()
        for offset, orig_no in enumerate(touched):
            idx = first + offset
            cur_no = idx + 1
            err = self._line_replaces_dead_tokens(
                before_lines[idx], after_lines[idx], pointed[orig_no], rule_dir,
                cur_no not in declared and cur_no not in tree_lines,
                planned_paths, planned_moves, tree_lines.get(cur_no))
            if err is not None:
                return err
        return None

    @staticmethod
    def _fenced_blocks(lines):
        out = []
        fence, start, body = None, 0, []
        for i, line in enumerate(lines):
            m = _FENCE_RE.match(line)
            if fence is None:
                if m and not (m.group(1)[0] == "`" and "`" in m.group(2)):
                    fence, start, body = m.group(1), i, []
            elif (m and m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence)
                  and not m.group(2).strip()):
                out.append((start, body))
                fence = None
            else:
                body.append(line)
        if fence is not None:
            out.append((start, body))
        return out

    @classmethod
    def _map_info(cls, text):
        entries, by_line = set(), {}
        tree_blocks = pc.marker_blocks(text, "pa:tree")
        if tree_blocks:
            for block in tree_blocks:
                if block["kind"] == "list":
                    for item in block["items"]:
                        leads = [_norm_ref(t.strip()) for t in item["lead"] if _norm_ref(t.strip())]
                        entries.update(leads)
                        by_line[item["line"]] = leads
                elif block["kind"] == "code":
                    for ent in pc.parse_tree(block["items"]):
                        if ent["placeholder"]:
                            continue
                        p = _norm_ref(ent["path"])
                        if p:
                            entries.add(p)
                            by_line.setdefault(block["lines"][ent["index"]], []).append(p)
            return entries, by_line
        lines = re.split(r"\r\n|\r|\n", text)
        if lines and lines[-1] == "":
            lines.pop()
        marked_code = set(b["start_line"] for b in pc.parse_markers(text) if b["kind"] == "code")
        for start, body in cls._fenced_blocks(lines):
            if start + 1 in marked_code:
                continue
            marked = sum(1 for b in body if _TREE_MARK_RE.search(b))
            if marked < 2 or marked * 2 < sum(1 for b in body if b.strip()):
                continue
            for ent in pc.parse_tree(body):
                if ent["placeholder"]:
                    continue
                p = _norm_ref(ent["path"])
                if p:
                    entries.add(p)
                    by_line.setdefault(start + 2 + ent["index"], []).append(p)
        return entries, by_line

    @classmethod
    def tree_entries(cls, text):
        return cls._map_info(text)[0]

    @staticmethod
    def _single_inserted_line(text, new_text, first, last):
        before = text.split("\n")
        after = new_text.split("\n")
        if len(after) != len(before) + 1:
            return None
        n = len(before)
        hi = 0
        while hi < n and before[hi] == after[hi]:
            hi += 1
        lo = n
        while lo > 0 and before[lo - 1] == after[lo]:
            lo -= 1
        if lo > hi:
            return None
        for idx in range(lo, hi + 1):
            if first <= idx <= last + 1:
                return idx + 1, after[idx]
        return lo + 1, after[lo]

    def adds_tree_line(self, finding, text, new_text, first, last):
        """True if the edit only inserts one line inside the map block,
        leaving every existing line byte-identical, and puts the unmapped
        entry on the map."""
        path = _norm_ref(finding.get("path") or "")
        if not path:
            return False
        ins = self._single_inserted_line(text, new_text, first, last)
        if ins is None:
            return False
        ins_line, line_text = ins
        if "\r" in line_text.rstrip("\r") or _PA_MARKER_INLINE_RE.search(line_text):
            return False
        before, _ = self._map_info(text)
        after, by_line = self._map_info(new_text)
        if path in before or after != before | set([path]):
            return False
        return by_line.get(ins_line) == [path]

    def do_append(self, act):
        rel = self.real_file(self.clean(act["file"], "file"), "file")
        self.check(rel, "file")
        if self.world.kind(rel) is None:
            raise Refuse("%s does not exist; append adds to an existing file, use write" % rel)
        raw, text, enc, nl = self.read_text_file(rel, "file")
        if not is_doc(rel):
            raise Refuse("%s is not a prose document (code, LaTeX or config); a plan appends "
                         "only to rule, memory and other prose files" % rel)
        add = act["text"].replace("\r\n", "\n").replace("\r", "\n")
        if not add.strip():
            raise Refuse("nothing to append")
        if self.unattended:
            self.need_class(act, ("update-memory",), [rel])
            if self.rules.memory_kind(rel) is None:
                raise Refuse("an unattended run appends only to memory files named in "
                             "pa:memory; %s is not one" % rel)
            if self.rule_like(rel):
                raise Refuse("an unattended run does not append to rule files")
            if _PA_MARKER_INLINE_RE.search(act["text"]):
                raise Refuse("an unattended run does not append text containing a pa: marker")
            why = self.quiet(rel)
            if why:
                raise Refuse("%s: %s" % (rel, why))
            m = _SESSION_RE.match(act.get("source") or "")
            if m and self.rules.memory_kind(rel) in ("facts", "decisions") and m.group(1) not in add:
                body = add.rstrip()
                add = "%s (session:%s)%s" % (body, m.group(1), add[len(body):])
        if not add.endswith("\n"):
            add += "\n"
        if not nl:
            br = pc.dominant_newline(text)
            add = add.replace("\n", br)
            sep = "" if not text or text.endswith(("\n", "\r")) else br
        else:
            sep = "" if not text or text.endswith("\n") else "\n"
        new_text = text + sep + add
        try:
            data = encode_text(new_text, enc, nl)
        except UnicodeEncodeError:
            raise Refuse("the text cannot be written in the encoding of %s" % rel)
        self.rewrite(rel, raw, data, "append")
        if rel in self.origins:
            self.origins[rel] += [None] * (new_text.count("\n") - text.count("\n"))
        return {}

    def _move_snapshot(self, rel, kind):
        """Stat metadata recorded before moving ``rel`` so pa_undo can detect
        files edited or displaced after the run."""
        w = self.world
        if kind == "file":
            return {"size": w.size(rel), "mtime_ns": w.times(rel)[1]}
        if kind == "symlink":
            return {"link_target": w.readlink(rel)}
        if kind == "dir":
            files, links = {}, {}
            prefix = rel + "/"
            stack = [rel]
            while stack:
                d = stack.pop()
                for name in w.listdir(d):
                    sub = d + "/" + name
                    k = w.kind(sub)
                    sub_rel = sub[len(prefix):]
                    if k == "dir":
                        stack.append(sub)
                    elif k == "file":
                        files[sub_rel] = [w.size(sub), w.times(sub)[1]]
                    elif k == "symlink":
                        links[sub_rel] = w.readlink(sub)
            out = {"files": files}
            if links:
                out["links"] = links
            return out
        return {}

    def do_move(self, act):
        if self.unattended and len(self.moves) >= self.max_moves:
            raise Deferred("max_moves (%d) reached" % self.max_moves)
        w = self.world
        src = self.clean(act["from"], "source")
        dst = self.clean(act["to"], "destination", new_name=True)
        kind = w.kind(src)
        if kind is None:
            raise Refuse("source %s does not exist" % src)
        self.refuse_replacement(src, "moves")
        if kind == "other":
            raise Refuse("source %s is not a file, folder or symlink" % src)
        if src == dst:
            raise Refuse("source and destination are the same")
        if under(dst, src):
            raise Refuse("destination %s is inside the source" % dst)
        dk = w.kind(dst)
        if dk is not None and not w.same_entry(src, dst):
            if dk == "symlink" and not self.target_exists(dst):
                raise Refuse("destination %s exists (a symlink whose target is missing); "
                             "nothing is overwritten" % dst)
            raise Refuse("destination %s exists; nothing is overwritten" % dst)
        self.check(src, "source")
        self.check(dst, "destination")
        if kind == "dir":
            self.tree(src, "source")
        self.new_names(dst, src)
        self.not_in_cloud(dst)
        why = self.busy_tree(src, kind)
        if why:
            raise Refuse(why)
        if self.unattended:
            cls = self.need_class(act, MOVE_CLASSES, [src, dst])
            if cls == "move-files" and kind == "dir":
                raise Refuse("%s is a folder; class `move-files` moves files only" % src)
            if cls == "move-dirs" and kind != "dir":
                raise Refuse("%s is not a folder; class `move-dirs` moves folders only" % src)
            if cls == "archive-stale" and self.rules.archive and not any(
                    under(dst, a) for a in self.rules.archive):
                raise Refuse("class `archive-stale` moves into the archive area (%s); %s is "
                             "not inside it" % (", ".join(self.rules.archive), dst))
            if cls == "clear-inbox" and self.rules.inbox and not any(
                    under(src, i) for i in self.rules.inbox):
                raise Refuse("class `clear-inbox` moves items out of the inbox (%s); %s is "
                             "not inside it" % (", ".join(self.rules.inbox), src))
            if self.is_rule(src):
                raise Refuse("%s is a rule file; an unattended run does not move rule files"
                             % src)
            flat = cls in ("move-files", "move-dirs") and self.flattening(act, src, kind)
            if flat:
                raise Refuse("%s; an unattended run reports a deep tree or an unclear name "
                             "and leaves flattening and renaming to a session" % flat)
            why = self.quiet_tree(src, kind)
            if why:
                raise Refuse("%s: %s" % (src, why))
        refs = self.inbound_to(src)
        if refs:
            raise Refuse("%s is referenced from outside the project (%s); moving it would "
                         "break that reference" % (src, ", ".join(refs[:3]) + (
                             " +%d more" % (len(refs) - 3) if len(refs) > 3 else "")))
        rewrites, relinks, mentions, notes = Mover(self, src, dst, kind).plan()
        if rewrites and any(under(dst, a) for a in self.rules.archive) and not any(
                under(src, a) for a in self.rules.archive):
            told = [r[0] for r in rewrites if not under(r[0], src)]
            if told:
                notes.append("%s now names %s in the archive: read those sentences, a rule that sends "
                             "new things there is no longer true" % (", ".join(told[:5]), dst))

        snap = self._move_snapshot(src, kind)
        made = self.make_dirs(parent_of(dst))
        entry = {"op": "rename", "from": src, "to": dst, "kind": kind}
        entry.update(snap)
        self.step(entry, lambda: w.rename(src, dst))
        self.moves.append((src, dst))
        self.touched.append(dst)
        self.origins = dict((dst + k[len(src):] if under(k, src) else k, v)
                            for k, v in self.origins.items())
        if self._index is not None:
            self._index.renamed(src, dst)
        for rel, raw, data in rewrites:
            was = w.times(rel)
            self.rewrite(rel, raw, data, "refs")
            if not w.dry and self.rules.memory_kind(rel) == "status":
                # a new path in it is no news about the work: stale-status goes by this time
                os.utime(w.path(rel), ns=was)
        for link, old, new in relinks:
            at, mt = w.times(link)
            self.step({"op": "retarget", "link": link, "old": old, "new": new,
                       "atime_ns": at, "mtime_ns": mt},
                      lambda link=link, new=new: w.set_link(link, new))
            if self._index is not None:
                self._index.relinked(link, new)
        return {"kind": kind, "created_dirs": made, "rewrites": [r[0] for r in rewrites],
                "retargets": [r[0] for r in relinks], "mentions": mentions, "notes": notes}

    def do_discard(self, act):
        w = self.world
        rel = self.clean(act["path"], "path")
        kind = w.kind(rel)
        if kind is None:
            raise Refuse("%s does not exist" % rel)
        if kind == "other":
            raise Refuse("%s is not a file, folder or symlink" % rel)
        self.check(rel, "path", "discard")
        self.refuse_replacement(rel, "discards")
        if not pc.glob_match_any(self.rules.discard, rel):
            raise Refuse("%s matches no pa:discard glob; only items the project's rules list "
                         "as regenerable can be discarded" % rel)
        if self.rule_like(rel) or self.rules.memory_kind(rel) is not None:
            raise Refuse("%s is a rule or memory file; never discarded" % rel)
        if kind == "dir":
            self.tree(rel, "path", "discard")
        if self.unattended:
            self.need_class(act, ("discard",), [rel])
            why = self.quiet_tree(rel, kind, everything=True)
            if why:
                raise Refuse("%s: %s" % (rel, why))
        refs = self.inbound_to(rel)
        if refs:
            raise Refuse("%s is referenced from outside the project (%s)"
                         % (rel, ", ".join(refs[:3])))
        dest = join(self.st_rel, "trash", self.run_id, rel)
        if w.kind(dest) is not None:
            raise Refuse("%s was already discarded in this run" % rel)
        snap = self._move_snapshot(rel, kind)
        if not w.dry:
            os.makedirs(os.path.dirname(w.path(dest)), exist_ok=True)
        else:
            w.makedirs(parent_of(dest))
        entry = {"op": "discard", "from": rel, "to": dest, "kind": kind}
        entry.update(snap)
        self.step(entry, lambda: w.rename(rel, dest))
        if self._index is not None:
            self._index.removed(rel)
        return {"kind": kind, "trash": dest}

    def do_archive_lines(self, act):
        """Move lines ``from_line``..``to_line`` of a record file to the end
        of a file in an archive area. Nothing is deleted: the record file
        stays, and the lines keep their bytes."""
        w = self.world
        src = self.real_file(self.clean(act["file"], "file"), "file")
        self.check(src, "file")
        dst = self.clean(act["to"], "to")
        self.check(dst, "to")
        if dst == src:
            raise Refuse("file and to are the same")
        if self.unattended:
            self.need_class(act, ("archive-stale",), [src, dst])
        raw = self.read_text_file(src, "file")[0]
        if self.rules.memory_kind(src) not in RECORD_KINDS:
            raise Refuse("archive-lines moves lines only from a memory file of kind decisions, "
                         "log or annoyances named in pa:memory; %s is not one" % src)
        first, last = act["from_line"], act["to_line"]
        starts = line_starts(raw)
        if first < 1:
            raise Refuse("from_line must be at least 1, not %d" % first)
        if last > len(starts):
            raise Refuse("to_line %d is beyond the end of %s (%d lines)" % (last, src, len(starts)))
        areas = self.rules.archive
        if not any(under(_fold(dst), _fold(a)) for a in areas):
            raise Refuse("to %s is not inside an archive area (pa:archive lists %s)"
                         % (dst, ", ".join(areas) or "nothing"))
        dk = w.kind(dst)
        if dk == "symlink":
            raise Refuse("to %s exists (a symlink); nothing is overwritten" % dst)
        if dk not in (None, "file"):
            raise Refuse("to %s exists and is not a file; nothing is overwritten" % dst)
        if dk is None:
            self.new_names(dst)
            self.not_in_cloud(dst)
        old_dst = self.read_text_file(dst, "to")[0] if dk else None
        if self.unattended:
            for rel in (src, dst) if dk else (src,):
                if self.rule_like(rel):
                    raise Refuse("%s is a rule file; an unattended run neither takes lines from "
                                 "nor adds lines to rule files" % rel)
                why = self.quiet(rel)
                if why:
                    raise Refuse("%s: %s" % (rel, why))
        text = decode_text(raw)[0]
        if self.unattended:
            limit = self.config.get("record_max_lines", pc.DEFAULT_CONFIG["record_max_lines"])
            want = pc.oldest_lines(text, limit)
            if want is None:
                raise Refuse("%s is not over its length limit, or the order of its entries cannot "
                             "be told" % src)
            if (first, last) != want:
                raise Refuse("the oldest entries of %s are lines %d-%d, not %d-%d"
                             % ((src,) + want + (first, last)))
        elif pc.cuts_an_entry(text, first, last):
            raise Refuse("lines %d-%d of %s begin or end inside a dated entry" % (first, last, src))
        start = starts[first - 1]
        end = starts[last] if last < len(starts) else len(raw)
        lines = raw[start:end]
        if old_dst is None:
            new_dst = lines
        elif not old_dst or old_dst.endswith((b"\n", b"\r")):
            new_dst = old_dst + lines
        else:
            # no line break at the end of the archive file: the lines start on a line of their own
            text, _, br = decode_text(old_dst)
            new_dst = old_dst + (br or pc.dominant_newline(text)).encode("ascii") + lines
        # both pre-change copies are on disk before the first step runs
        b_src = self.backup(src, raw)
        b_dst = self.backup(dst, old_dst) if old_dst is not None else None
        made = self.make_dirs(parent_of(dst))
        if old_dst is None:
            self.create(dst, new_dst, "archive-lines")
        else:
            self.rewrite(dst, old_dst, new_dst, "archive-lines", b_dst)
        self.rewrite(src, raw, raw[:start] + raw[end:], "archive-lines", b_src)
        return {"created_dirs": made}

    # --- the run

    def run(self, actions):
        self._actions = list(actions)
        handlers = {"mkdir": self.do_mkdir, "move": self.do_move, "edit": self.do_edit,
                    "write": self.do_write, "append": self.do_append,
                    "discard": self.do_discard, "archive-lines": self.do_archive_lines}
        for i, act in enumerate(actions):
            self.cur, self.cur_steps = i, []
            res = {"index": i, "action": act, "status": "done", "reason": None, "detail": {}}
            self.results.append(res)
            try:
                if self.unattended and act["op"] in ARRANGING_OPS and self.halted():
                    raise Refuse("run %s was cut off half-way; until it is undone or settled "
                                 "nothing is moved or archived" % self.halted())
                detail = handlers[act["op"]](act)
                if detail is None:
                    res["status"] = "noop"
                else:
                    res["detail"] = detail
                continue
            except Refuse as e:
                if not self.cur_steps:
                    res.update(status="refused", reason=str(e))
                    continue
                err = e
            except Deferred as e:
                res.update(status="deferred", reason=str(e))
                continue
            except BaseException as e:      # noqa: B902 - the step must be put back first
                err = e
            self.fail(res, err)
            for j in range(i + 1, len(actions)):
                self.results.append({"index": j, "action": actions[j], "status": "skipped",
                                     "reason": "not attempted after the failure", "detail": {}})
            if not isinstance(err, Exception):
                self.interrupted = err
            break
        return self.results

    def fail(self, res, err):
        def mark(step):
            if not self.world.dry:
                pc.append_jsonl(self.jpath, {"t": "undo-step", "seq": step["seq"]})
        text = "%s: %s" % (type(err).__name__, one_line(err, 200))
        problems = pa_undo.rollback(self.world, self.st_rel, self.run_id, self.cur_steps, mark)
        if not self.world.dry:
            pc.append_jsonl(self.jpath, {"t": "rolled-back", "action": res["index"],
                                         "error": text, "problems": problems})
        res.update(status="failed", reason=text)
        self.failure = {"index": res["index"], "what": describe(res["action"]), "error": text,
                        "problems": problems}


# --------------------------------------------------------------------- scan

def scan_command(option=None):
    """The scanner to run: the --scan-cmd option, else $PA_SCAN_CMD, else the
    pa_scan.py next to this file."""
    raw = option or os.environ.get(SCAN_CMD_ENV)
    if raw:
        return pc.split_command(raw)
    return [sys.executable or "python3", SCAN_SCRIPT]


def run_scan(root, cmd=None):
    """Run the scanner on ``root`` (``<cmd> --root <root>``, JSON on standard
    output) and return its result. Raises ScanError."""
    cmd = list(cmd or scan_command())
    if cmd[-1] == SCAN_SCRIPT and not os.path.isfile(SCAN_SCRIPT):
        raise ScanError("pa_scan.py is missing next to pa_apply.py")
    try:
        proc = subprocess.run(pc.find_program(cmd) + ["--root", root], stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              timeout=SCAN_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise ScanError("the scan timed out after %d s" % SCAN_TIMEOUT)
    except OSError as e:
        raise ScanError("the scan could not be started: %s" % one_line(e, 160))
    try:
        data = json.loads(proc.stdout.decode("utf-8", "replace"))
    except ValueError:
        data = None
    if isinstance(data, dict) and isinstance(data.get("findings"), list):
        return data
    err = proc.stderr.decode("utf-8", "replace").strip().splitlines()
    raise ScanError("the scan gave no usable result (exit %d%s)" % (
        proc.returncode, ": " + one_line(err[-1], 160) if err else ""))


def check_scan(scan, root):
    if not isinstance(scan, dict) or not isinstance(scan.get("findings", []), list) \
            or not isinstance(scan.get("inbound", []), list):
        raise ScanError("the scan result is not in the expected form")
    there = scan.get("root")
    if isinstance(there, str) and there and os.path.realpath(there) != os.path.realpath(root):
        raise ScanError("the scan result is for another folder (%s)" % there)
    return scan


def _norm_ref(p):
    p = pc.posix(p or "")
    while p.startswith("./"):
        p = p[2:]
    return pc.nfc(p.rstrip("/"))


def new_dead_pointers(before, after, moves):
    """Dead pointers in ``after`` that ``before`` did not have. A pointer
    that only travelled with a moved rule file or folder is not new."""
    def moved(rel):
        for src, dst in moves:
            if under(rel, src):
                rel = dst + rel[len(src):]
        return rel

    def dead(scan):
        return [f for f in scan.get("findings", [])
                if isinstance(f, dict) and f.get("type") == "dead-pointer"]
    known = set()
    for f in dead(before):
        rf, p = _norm_ref(f.get("rule_file")), _norm_ref(f.get("path"))
        for a in (rf, moved(rf)):
            for b in (p, moved(p)):
                known.add((a, b))
    return [f for f in dead(after)
            if (_norm_ref(f.get("rule_file")), _norm_ref(f.get("path"))) not in known]


def _walk_world(world, st_rel, dirs=True, nested=True):
    """Yield ``(rel, kind)`` for entries in ``world``, matching pc.iter_entries."""
    stack = [""]
    while stack:
        d = stack.pop()
        for name in world.listdir(d):
            rel = join(d, name)
            if pc.is_skipped(rel, st_rel):
                continue
            kind = world.kind(rel)
            if kind == "dir":
                if world.kind(rel + "/" + pc.VIRTUALENV_MARKER) == "file":
                    continue
                if dirs:
                    yield rel, "dir"
                if not nested and world.kind(rel + "/.git") is not None:
                    continue
                stack.append(rel)
            elif kind in ("file", "symlink"):
                yield rel, kind


def _world_spell(world, rel):
    """``rel`` spelled as in ``world``, or None if any component is missing."""
    out = []
    for part in rel.split("/"):
        parent = "/".join(out)
        if world.kind(join(parent, part)) is None:
            return None
        names = world.listdir(parent)
        if part not in names:
            want = _fold(part)
            for n in names:
                if _fold(n) == want:
                    part = n
                    break
        out.append(part)
    return "/".join(out)


def _world_real_file(world, root_prefixes, rel):
    """Relpath of the regular file behind ``rel`` in ``world`` (following
    in-root symlinks), or None."""
    rel = pc.norm_rel(rel) if isinstance(rel, str) else None
    if not rel:
        return None
    cur = _world_spell(world, rel)
    if cur is None or not world.confined(cur):
        return None
    for _ in range(8):
        k = world.kind(cur)
        if k == "file":
            return cur
        if k != "symlink":
            return None
        try:
            text = world.readlink(cur)
        except OSError:
            return None
        nxt = None
        if pc.is_absolute(text):
            for pre in root_prefixes:
                if pc.has_prefix(text, pre):
                    nxt = pc.norm_rel(text[len(pre):])
                    break
        else:
            nxt = pc.join_rel(parent_of(cur), text)
        if not nxt:
            return None
        cur = _world_spell(world, nxt)
        if cur is None or not world.confined(cur):
            return None
    return None


def _world_area_dir(world, scope, tok):
    t = tok.strip()
    while t.startswith("./"):
        t = t[2:]
    t = t.rstrip("/")
    if t in ("", "."):
        return scope or None
    if t[0] in "/~" or re.search(r"[*?\[\]{}<>|]", t):
        return None
    cands = []
    for base in (scope, ""):
        rel = pc.join_rel(base, t)
        if rel and rel not in cands:
            cands.append(rel)
    for rel in cands:
        spelled = _world_spell(world, rel)
        if spelled is not None:
            return spelled
    return cands[0] if cands else None


def _world_add_areas(world, scope, text, areas):
    for block in pc.parse_markers(text):
        name = block["marker"]
        if block["kind"] != "list" or name not in ("pa:archive", "pa:protected", "pa:discard"):
            continue
        for item in block["items"]:
            for tok in item["lead"]:
                tok = tok.strip()
                if not tok:
                    continue
                if name == "pa:archive":
                    rel = _world_area_dir(world, scope, tok)
                    if rel and rel not in areas["archive"]:
                        areas["archive"].append(rel)
                    continue
                pairs = [(tok, scope)]
                if scope and name == "pa:protected":
                    pairs.append((tok, ""))
                for pair in pairs:
                    if pair not in areas[name[3:]]:
                        areas[name[3:]].append(pair)


def _world_rule_files(world, root_prefixes, config, extra):
    """Discover rule files and their text in ``world``, mirroring
    pc.rule_file_details."""
    st_rel = pc.state_rel(world.root, config)
    flat_entries = list(_walk_world(world, st_rel, dirs=False, nested=False))
    texts = {}

    def text_of(rel):
        if rel not in texts:
            try:
                texts[rel] = decode_text(world.read_bytes(rel))[0]
            except OSError:
                texts[rel] = None
        return texts[rel]

    def resolve_entry():
        found = []
        for cand in pc.ENTRY_CANDIDATES:
            spelled = _world_spell(world, cand)
            if spelled is None:
                continue
            real = _world_real_file(world, root_prefixes, spelled)
            if real is not None:
                found.append((spelled, real))
        if not found:
            return None
        real = found[0][1]
        aliases = []
        for spelled, target in found:
            if spelled == real:
                continue
            same = target == real
            if not same and not world.dry:
                try:
                    same = os.path.samefile(world.path(spelled), world.path(real))
                except OSError:
                    same = False
            if same and spelled not in aliases:
                aliases.append(spelled)
        return real, aliases

    def collect(areas, include_extra):
        out, seen, scopes = [], set(), {}
        names = set(["CLAUDE.md"])

        def usable(rel):
            real = _world_real_file(world, root_prefixes, rel) if rel else None
            if (real is None or real in seen or pc.is_skipped(real, st_rel)
                    or pc.is_credential(real, st_rel) or not world.is_text(real)):
                return None
            return real

        def scope_of(rel, via, source):
            if via == "import":
                return scopes.get(source, "")
            if via in ("entry", "rules") or "/" not in rel:
                return ""
            folder, base = rel.rsplit("/", 1)
            return folder if base.casefold() in set(n.casefold() for n in names) else ""

        def add(rel, via, source=None, depth=0, always_on=False, aliases=None):
            real = usable(rel)
            if real is None:
                return None
            seen.add(real)
            d = {"path": real, "via": via, "source": source, "depth": depth,
                 "always_on": bool(always_on), "aliases": list(aliases or []),
                 "scope": scope_of(rel, via, source)}
            scopes[real] = d["scope"]
            out.append(d)
            return d

        entry = resolve_entry()
        if entry:
            add(entry[0], "entry", always_on=True, aliases=entry[1])
            names.update(n.rsplit("/", 1)[-1] for n in [entry[0]] + entry[1]
                         if "/" not in n or n.startswith(".claude/"))
        names_cf = set(n.casefold() for n in names)
        rules_prefix = pc.RULES_DIR + "/"
        nested, rules = [], []
        for rel, _ in flat_entries:
            base = rel.rsplit("/", 1)[-1]
            if rel.startswith(rules_prefix) and base.lower().endswith(".md"):
                rules.append(rel)
            elif areas is not None and "/" in rel and base.casefold() in names_cf:
                nested.append(rel)

        exclude = [g for g in config.get("rule_scan_exclude") or () if isinstance(g, str)]
        accepted = []
        for rel in sorted(nested, key=lambda r: (r.count("/"), r.split("/"))):
            folder = rel.rsplit("/", 1)[0]
            if (any(p.startswith(".") for p in folder.split("/"))
                    or pc.glob_match_any(exclude, rel, case_sensitive=False)
                    or any(folder == a or folder.startswith(a + "/") for a in areas["archive"])
                    or pc.scoped_glob_match(areas["protected"], folder, case_sensitive=False)):
                continue
            real = usable(rel)
            if real is None:
                continue
            accepted.append(rel)
            txt = text_of(real)
            if txt is not None:
                _world_add_areas(world, folder, txt, areas)
        for rel in sorted(accepted, key=lambda r: r.split("/")):
            add(rel, "nested")
        for rel in sorted(rules, key=lambda r: r.split("/")):
            d = add(rel, "rules", always_on=True)
            if d:
                txt = text_of(d["path"])
                if txt is not None:
                    d["always_on"] = not pc._frontmatter_has_paths(txt)

        def resolve(tok, base_rel, root_first):
            base_dir = parent_of(base_rel)
            cands = [pc.join_rel("", tok), pc.join_rel(base_dir, tok)]
            if not root_first:
                cands.reverse()
            for c in cands:
                if c and world.kind(c) is not None and world.confined(c):
                    return _world_spell(world, c) or c
            return None

        def expand_imports(d):
            if d["depth"] >= pc.MAX_IMPORT_DEPTH:
                return
            txt = text_of(d["path"])
            if txt is None:
                return
            for tok, _, kind in pc.path_tokens(txt):
                if kind == "import":
                    add(resolve(tok, d["path"], False), "import", d["path"],
                        d["depth"] + 1, d["always_on"])

        def expand_routed(d):
            txt = text_of(d["path"])
            if txt is None:
                return
            for block in pc.parse_markers(txt):
                if block["marker"] != "pa:rules":
                    continue
                toks = []
                if block["kind"] == "list":
                    for item in block["items"]:
                        toks.extend(item["lead"])
                elif block["kind"] == "table":
                    for row in block["items"]:
                        for cell in row:
                            toks.extend(pc.backticked(cell))
                for tok in toks:
                    rel = resolve(tok, d["path"], True)
                    if rel is None:
                        continue
                    if world.kind(rel) == "dir":
                        prefix = rel + "/"
                        below = [r for r, _ in flat_entries
                                 if r.startswith(prefix) and r.lower().endswith(".md")]
                        for sub in sorted(below, key=lambda r: r.split("/")):
                            add(sub, "routed", d["path"])
                    else:
                        add(rel, "routed", d["path"])

        ptr = {"imp": 0, "rt": 0}

        def settle():
            while ptr["imp"] < len(out) or ptr["rt"] < len(out):
                while ptr["imp"] < len(out):
                    expand_imports(out[ptr["imp"]])
                    ptr["imp"] += 1
                if ptr["rt"] < len(out):
                    expand_routed(out[ptr["rt"]])
                    ptr["rt"] += 1

        settle()
        if include_extra:
            for rel in extra or ():
                clean = pc.norm_rel(rel) if isinstance(rel, str) else None
                if clean:
                    add(clean, "extra")
            settle()
        return out

    areas = pc._new_areas()
    for d in collect(None, False):
        txt = text_of(d["path"])
        if txt is not None:
            _world_add_areas(world, d["scope"], txt, areas)
    details = collect(areas, True)
    pairs = []
    for d in details:
        txt = text_of(d["path"])
        if txt is not None:
            pairs.append((d, txt))
    return pairs


class _ShadowDisk(object):
    """pa_scan._Disk adapter backed by a Disk or Shadow world."""

    def __init__(self, world, st_rel):
        self.world = world
        self.root = world.root
        self.insensitive = getattr(world, "_ci", pa_undo._is_case_insensitive(world.root))
        self._folded = set()
        self._by_tail = {}
        for rel, _ in _walk_world(world, st_rel, dirs=True, nested=True):
            parts = [self.fold(p) for p in rel.split("/")]
            self._folded.add("/".join(parts))
            self._by_tail.setdefault(parts[-1], []).append(parts)

    def fold(self, s):
        s = pc.nfc(s)
        return s.casefold() if self.insensitive else s

    def exists(self, rel):
        if self.world.kind(rel) is not None:
            return True
        return "/".join(self.fold(p) for p in rel.split("/")) in self._folded

    def has_suffix(self, parts):
        want = [self.fold(p) for p in parts]
        n = len(want)
        for have in self._by_tail.get(want[-1], ()):
            if len(have) >= n and have[-n:] == want:
                return True
        return False

    def has_loose_suffix(self, parts):
        want = [self.fold(p) for p in parts]
        n = len(want)
        head = want[0]
        for have in self._by_tail.get(want[-1], ()):
            if len(have) >= n and have[len(have) - n + 1:] == want[1:]:
                name = have[len(have) - n]
                if (len(name) > len(head) and name.endswith(head)
                        and name[-len(head) - 1] in "-_. "):
                    return True
        return False

    def has_name_ending(self, fragment):
        want = self.fold(fragment)
        return any(len(name) > len(want) and name.endswith(want) for name in self._by_tail)


def _dry_dead_pointers(root, world, config, extra_rule_files):
    """Run pa_scan's dead-pointer check against ``world`` (Disk or Shadow)."""
    import pa_scan
    st_rel = pc.state_rel(root, config)
    root_prefixes = pc.root_prefixes(root)
    disk = _ShadowDisk(world, st_rel)
    rule_pairs = _world_rule_files(world, root_prefixes, config, extra_rule_files)
    scanner = object.__new__(pa_scan._Scanner)
    scanner.root = root
    scanner.st_rel = st_rel
    scanner.disk = disk
    scanner.fold = disk.fold
    scanner.warnings = []
    scanner.findings = []
    scanner._seen = set()
    scanner.rules = [pa_scan._Rule(d, text) for d, text in rule_pairs]
    scanner.mentioned = set()
    scanner.named = set()
    scanner.tree_file = None
    scanner.tree_mapped = set()
    scanner.has_tree_marker = False
    scanner.entry_tree_mapped = set()
    scanner.has_entry_tree = False
    scanner.memory = []
    scanner.memory_paths = set()
    scanner.memory_dirs = []
    scanner.missing_memory = set()
    scanner.landing = {}
    scanner.inboxes = {}
    scanner.inbox_dirs = set()
    areas = pc._new_areas()
    for d, text in rule_pairs:
        pc._add_areas(root, d.get("scope", ""), text, areas)
    scanner.discard = areas["discard"]   # mentions of a discardable kind are not pointers
    scanner.archive = areas["archive"]
    scanner.protected = areas["protected"]
    scanner.config = config
    scanner.units = {}                   # pa:units / pa:shared blocks are collected too
    scanner.shared = []
    scanner._links = {}
    for rule in scanner.rules:
        scanner._collect(rule)
    scanner._dead_pointers()
    return [f for f in scanner.findings if f.get("type") == "dead-pointer"]


# ------------------------------------------------------------------ pending

def question_open(q):
    return not any(q.get(k) for k in ("answered", "answer", "resolved", "closed"))


def read_pending(sd):
    """(document, questions, problem). A missing file is an empty document."""
    path = os.path.join(sd, "pending.json")
    try:
        doc = pc.read_json(path, {"questions": []})
    except (ValueError, OSError) as e:
        return None, [], one_line(e, 160)
    items = pa_undo.pending_items(doc)
    if items is None:
        return None, [], "pending.json is not in the expected form"
    return doc, [q for q in items if isinstance(q, dict) and isinstance(q.get("id"), str)], None


def merge_pending(sd, run_id, questions):
    """Add the plan's questions that are not listed yet. Returns (ids added,
    problem)."""
    doc, known, problem = read_pending(sd)
    if doc is None:
        return [], problem
    have = set(q["id"] for q in known)
    fresh = []
    for q in questions:
        if q["id"] in have:
            continue
        have.add(q["id"])
        entry = dict(q)
        entry["asked"] = pc.now_iso()
        entry["run"] = run_id
        fresh.append(entry)
    if fresh:
        pa_undo.pending_items(doc).extend(fresh)
        pc.atomic_write_json(os.path.join(sd, "pending.json"), doc)
    return [q["id"] for q in fresh], None


# -------------------------------------------------------------------- prune

def run_ids(sd):
    ids = set()
    for sub in pc.STATE_SUBDIRS:
        d = os.path.join(sd, sub)
        if os.path.islink(d) or not os.path.isdir(d):
            continue
        for name in os.listdir(d):
            m = re.match(r"^(\d{8}-\d{6})(?:\.|$)", name)
            if m:
                ids.add(m.group(1))
    return ids


def prune(sd, keep, protect):
    """Remove what older runs left in the state directory, keeping the newest
    ``keep`` (at least one). The only deletion this tool performs; it never
    leaves the state directory. Returns (pruned ids, problems)."""
    ids = sorted(run_ids(sd), reverse=True)
    keepers = set(ids[:max(int(keep), 1)]) | set(protect)
    doomed = sorted(i for i in ids if i not in keepers)
    problems = []
    for rid in doomed:
        for sub in pc.STATE_SUBDIRS:
            d = os.path.join(sd, sub)
            if os.path.islink(d) or not os.path.isdir(d):
                continue
            for name in os.listdir(d):
                if name != rid and not name.startswith(rid + "."):
                    continue
                path = os.path.join(d, name)
                try:
                    if pc.WINDOWS:
                        pc.rm_tree(path)
                    elif os.path.isdir(path) and not os.path.islink(path):
                        shutil.rmtree(path)
                    else:
                        os.unlink(path)
                except OSError as e:
                    problems.append("could not prune %s/%s: %s" % (sub, name, one_line(e, 120)))
    return doomed, problems


# ------------------------------------------------------------------- report

def _shown(items, limit=MAX_SHOWN):
    items = list(items)
    text = "; ".join(items[:limit])
    if len(items) > limit:
        text += "; +%d more" % (len(items) - limit)
    return text


def done_lines(results, run_id, dry):
    done = [r for r in results if r["status"] == "done"]
    groups = [
        ("moved %d file%s", [r for r in done if r["action"]["op"] == "move"
                             and r["detail"].get("kind") != "dir"]),
        ("moved %d folder%s", [r for r in done if r["action"]["op"] == "move"
                               and r["detail"].get("kind") == "dir"]),
        ("discarded %d item%s into the trash", [r for r in done
                                                if r["action"]["op"] == "discard"]),
        ("edited %d time%s", [r for r in done if r["action"]["op"] == "edit"]),
        ("created %d file%s", [r for r in done if r["action"]["op"] == "write"]),
        ("appended %d time%s", [r for r in done if r["action"]["op"] == "append"]),
        ("archived %d line range%s", [r for r in done
                                      if r["action"]["op"] == "archive-lines"]),
        ("created %d folder%s", [r for r in done if r["action"]["op"] == "mkdir"]),
    ]
    lines = []
    for label, rs in groups:
        if not rs:
            continue
        items = []
        for r in rs:
            a = r["action"]
            if a["op"] == "move":
                items.append("%s → %s" % (a["from"], a["to"]))
            elif a["op"] == "archive-lines":
                items.append("%s → %s" % (_line_range(a), a["to"]))
            else:
                items.append(a.get("file") or a.get("path"))
        lines.append("- %s: %s" % (label % (len(rs), "" if len(rs) == 1 else "s"),
                                   _shown(items)))
    files = sorted(set(f for r in done for f in r["detail"].get("rewrites", ())))
    if files:
        lines.append("- rewrote references in %d file%s: %s" % (
            len(files), "" if len(files) == 1 else "s", _shown(files)))
    links = sorted(set(f for r in done for f in r["detail"].get("retargets", ())))
    if links:
        lines.append("- retargeted %d symlink%s: %s" % (
            len(links), "" if len(links) == 1 else "s", _shown(links)))
    if any(len(rs) > MAX_SHOWN for _, rs in groups) and not dry:
        lines.append("- every step: journal/%s.jsonl in the state directory" % run_id)
    return lines


def noticed_lines(ctx):
    """Lines for "Noticed, not handled" and how many items they stand for."""
    lines, count = [], 0
    by_id = dict((f.get("id"), f) for f in ctx["scan_before"].get("findings", [])
                 if isinstance(f, dict))
    covered = set()
    for o in ctx["plan"]["observations"]:
        about, note, fid = o.get("about"), o.get("note") or "", o.get("finding")
        text = "%s: %s" % (about, note) if about else note
        if fid:
            text += " (%s)" % fid
            if fid in by_id:
                covered.add(pc.finding_key(by_id[fid]))
        lines.append("- " + one_line(pc.redact(text), 300))
        count += 1
    late = [r for r in ctx["results"] if r["status"] == "deferred"]
    if late:
        lines.append("- not done, %s: %s" % (late[0]["reason"],
                                             _shown(describe(r["action"]) for r in late)))
        count += len(late)
    skipped = [r for r in ctx["results"] if r["status"] == "skipped"]
    if skipped:
        lines.append("- not attempted after the failure (%d): %s" % (
            len(skipped), _shown(describe(r["action"]) for r in skipped)))
        count += len(skipped)
    for r in ctx["results"]:
        if r["status"] != "done":
            continue
        d = r["detail"]
        if d.get("mentions"):
            lines.append("- %s is still mentioned by name only, not rewritten: %s" % (
                r["action"]["from"], _shown(d["mentions"])))
            count += 1
        for n in d.get("notes", ()):
            lines.append("- " + n)
            count += 1
    for n in ctx["notes"]:
        lines.append("- " + one_line(n, 300))
        count += 1
    groups, order = {}, []
    for f in ctx["open_findings"]:
        kind = f.get("type") or "finding"
        if kind in INFO_FINDINGS or pc.finding_key(f) in covered:
            continue
        where = pc.finding_where(f)
        if kind not in groups:
            groups[kind] = []
            order.append(kind)
        groups[kind].append(where)
    for kind in order:
        items = groups[kind]
        lines.append("- %s%s (%d): %s" % (ctx["findings_label"], kind, len(items),
                                          _shown(items)))
        count += len(items)
    return lines, count


def question_line(q, fresh):
    parts = ["[%s] %s" % (q.get("id"), q.get("ask", ""))]
    if q.get("options"):
        parts.append("options: " + " / ".join(str(o) for o in q["options"]))
    if q.get("default"):
        parts.append("default: %s" % q["default"])
    return "- " + one_line(pc.redact(("new · " if fresh else "") + " | ".join(parts)), 320)


def build_report(ctx):
    """The report as a list of lines; ``ctx`` is filled by ``execute``."""
    dry = ctx["dry"]
    results = ctx["results"]
    done = [r for r in results if r["status"] == "done"]
    refused = [r for r in results if r["status"] == "refused"]
    noticed, noticed_n = noticed_lines(ctx)
    questions = ctx["questions"]
    open_n = noticed_n + len(questions) + len(refused)
    n = 0 if ctx["rolled_back"] else len(done)
    if ctx["failure"]:
        verdict = "FAILED: %s" % ctx["failure"]
    elif dry:
        verdict = "Dry run, nothing changed: would apply %d change%s, %d open item%s" % (
            n, "" if n == 1 else "s", open_n, "" if open_n == 1 else "s")
    else:
        verdict = "Applied %d change%s, %d open item%s" % (
            n, "" if n == 1 else "s", open_n, "" if open_n == 1 else "s")
    lines = [verdict]
    note = one_line(pc.redact(ctx["plan"]["run_note"]), 160) if ctx["plan"]["run_note"] else ""
    lines.append("Run %s (%s%s)%s" % (ctx["run_id"], ctx["mode"], ", dry run" if dry else "",
                                      " — " + note if note else ""))
    if ctx["rolled_back"]:
        # listed all the same: the reader sees what had been applied
        lines.append("Done (0): nothing stays applied%s" % (
            "; applied before the failure and reversed (%d):" % len(done) if done else ""))
        lines += done_lines(results, ctx["run_id"], True)
    else:
        lines.append("%s (%d):" % ("Would do" if dry else "Done", len(done)))
        lines += done_lines(results, ctx["run_id"], dry)
    lines.append("Noticed, not handled (%d):" % noticed_n)
    lines += noticed
    lines.append("Needs your decision (%d):" % len(questions))
    lines += [question_line(q, q["id"] in ctx["fresh"]) for q in questions]
    lines.append("%s (%d):" % ("Would refuse" if dry else "Refused", len(refused)))
    for r in refused:
        lines.append("- %s: %s" % (describe(r["action"]), one_line(r["reason"], 300)))
    if ctx["pruned"]:
        lines.append("Pruned (%d): %s" % (len(ctx["pruned"]), ", ".join(ctx["pruned"])))
    lines.append(ctx["undo_line"])
    return lines


def undo_command(root, run_id):
    return pc.PYTHON + " %s --root %s %s" % (shlex.quote(UNDO_SCRIPT), shlex.quote(root), run_id)


def write_report(sd, run_id, lines):
    text = "\n".join(lines) + "\n"
    for path in (os.path.join(sd, "reports", run_id + ".md"), os.path.join(sd, "last-report.md")):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        pc.write_text(path, text)


# ---------------------------------------------------------------------- run

class _Parser(argparse.ArgumentParser):
    def error(self, message):
        # 2 means "some actions refused" here; a usage error is a failed start
        self.print_usage(sys.stderr)
        sys.stderr.write("%s: error: %s\n" % (self.prog, message))
        sys.exit(EXIT_FAILED)


def parse_args(argv):
    ap = _Parser(
        prog="pa_apply.py",
        description="Apply a plan (see references/plan-format.md) to one project folder. "
                    "Every step is journaled first and can be reversed with pa_undo.py; "
                    "nothing is deleted or overwritten. Exit codes: 0 applied, 2 some actions "
                    "refused, 3 run failed, 4 plan malformed.")
    ap.add_argument("--root", required=True, help="project folder")
    ap.add_argument("--plan", required=True, help="plan JSON file")
    ap.add_argument("--mode", required=True, choices=("session", "unattended"),
                    help="unattended adds the limits of the daily run (authority list, "
                         "quiet_minutes, max_moves, fact-only rule edits)")
    ap.add_argument("--dry-run", action="store_true",
                    help="print what would be applied and refused; change nothing, the state "
                         "directory included")
    ap.add_argument("--scan-json", metavar="FILE",
                    help="result of pa_scan.py taken just before this run (findings the plan "
                         "refers to, references from outside); without it the scanner is run")
    ap.add_argument("--scan-cmd", metavar="CMD",
                    help="scanner command used instead of pa_scan.py (default: $%s); it is "
                         "run as CMD --root <project> and prints the scan JSON" % SCAN_CMD_ENV)
    ap.add_argument("--rule-file", action="append", default=[], metavar="REL",
                    help="an extra rule file to honour, as for pa_scan.py (repeatable)")
    ap.add_argument("--run-id", metavar="ID",
                    help="run id to use (YYYYMMDD-HHMMSS); default: $%s, else a new one"
                         % RUN_ID_ENV)
    return ap.parse_args(argv)


def pick_run_id(root, config, sd, wanted):
    for cand in (wanted, os.environ.get(RUN_ID_ENV)):
        if cand and pc.RUN_ID_RE.match(cand) and not os.path.lexists(
                pa_undo.journal_file(sd, cand)):
            return cand
    return pc.new_run_id(root, config)


def emit(lines, summary):
    sys.stdout.write("\n".join(lines) + "\n")
    sys.stdout.write(json.dumps(summary, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def summary_of(ctx, status, code, reason=None):
    def with_reason(r):
        d = brief(r["action"])
        d["reason"] = r["reason"]
        return d
    results = ctx["results"]
    notes = left_notes(results) + ctx["notes"]
    did = [brief(r["action"]) for r in results if r["status"] == "done"]
    return {"run_id": ctx["run_id"], "mode": ctx["mode"], "dry_run": ctx["dry"],
            "status": status, "exit": code,
            "applied": [] if ctx["rolled_back"] else did,
            "reversed": did if ctx["rolled_back"] else [],
            "refused": [with_reason(r) for r in results if r["status"] == "refused"],
            "notes": notes, "reason": reason, "pruned": ctx["pruned"],
            "report": None if ctx["dry"] else os.path.join(ctx["sd"], "last-report.md")}


def left_notes(results):
    """What the steps of a run left for the user to know."""
    notes = []
    for r in results:
        if r["status"] == "deferred":
            notes.append("not done, %s: %s" % (r["reason"], describe(r["action"])))
        elif r["status"] == "skipped":
            notes.append("not attempted after the failure: %s" % describe(r["action"]))
        elif r["status"] == "done":
            if r["detail"].get("mentions"):
                notes.append("%s is still mentioned by name only: %s" % (
                    r["action"]["from"], _shown(r["detail"]["mentions"])))
            for n in r["detail"].get("notes", ()):
                notes.append(n)
    return notes


def new_ctx(root, sd, run_id, mode, dry, plan=None):
    return {"root": root, "sd": sd, "run_id": run_id, "mode": mode, "dry": dry,
            "plan": plan or {"run_note": "", "actions": [], "observations": [],
                             "questions": []},
            "results": [], "notes": [], "open_findings": [], "findings_label": "",
            "scan_before": {}, "questions": [], "fresh": set(), "pruned": [],
            "failure": None, "rolled_back": False, "undo_line": "Undo: nothing to undo"}


def malformed(root, config, sd, mode, dry, err, wanted_id):
    """A plan that cannot be used: nothing is applied, the report says so."""
    held = None
    if not dry:
        held = pa_undo.lock_or_parent(root, config)
        if held is None:
            sys.stderr.write("plan malformed (%s); another run holds the lock, no report "
                             "written\n" % one_line(err, 300))
            return EXIT_MALFORMED
    try:
        run_id = pick_run_id(root, config, sd, wanted_id)
        ctx = new_ctx(root, sd, run_id, mode, dry)
        reason = "plan malformed (%s); nothing applied" % one_line(
            pc.redact("; ".join(err.problems[:3])), 240)
        ctx["failure"] = reason
        lines = build_report(ctx)
        extra = ["Plan problems (%d):" % len(err.problems)]
        extra += ["- " + one_line(pc.redact(p), 240) for p in err.problems[:12]]
        if len(err.problems) > 12:
            extra.append("- +%d more" % (len(err.problems) - 12))
        lines[2:2] = extra
        if not dry:
            pc.ensure_state(root, config)
            raw = getattr(err, "raw", None)
            if raw is not None:
                with open(os.path.join(sd, "plans", run_id + ".malformed.txt"), "wb") as f:
                    f.write(raw[:1024 * 1024])
            write_report(sd, run_id, lines)
        emit(lines, summary_of(ctx, "malformed", EXIT_MALFORMED, reason))
        return EXIT_MALFORMED
    finally:
        if held == "taken":
            pc.release_lock(root, config)


def execute(root, config, sd, args, plan, raw_plan):
    dry = bool(args.dry_run)
    run_id = pick_run_id(root, config, sd, args.run_id)
    ctx = new_ctx(root, sd, run_id, args.mode, dry, plan)
    jpath = pa_undo.journal_file(sd, run_id)
    if not dry:
        pc.ensure_state(root, config)
        with open(os.path.join(sd, "plans", run_id + ".json"), "wb") as f:
            f.write(raw_plan)

    def finish(status, code, reason=None):
        if not dry:
            pruned, problems = prune(sd, config.get("keep_runs", 30), [run_id])
            ctx["pruned"] = pruned
            ctx["notes"] += problems
        lines = build_report(ctx)
        if not dry:
            write_report(sd, run_id, lines)
        emit(lines, summary_of(ctx, status, code, reason))
        return code

    # the scan before: findings the plan refers to, references from outside
    scan_cmd = scan_command(args.scan_cmd)
    try:
        if args.scan_json:
            try:
                before = pc.read_json(args.scan_json, None)
            except ValueError as e:
                raise ScanError(one_line(e, 160))
            if before is None:
                raise ScanError("no scan result at %s" % args.scan_json)
        else:
            before = run_scan(root, scan_cmd)
        before = check_scan(before, root)
        rules = Rules(root, config, before, args.rule_file)
    except (ScanError, OSError, ValueError) as e:
        ctx["failure"] = "could not read the project before applying (%s); nothing applied" \
            % one_line(e, 200)
        return finish("failed", EXIT_FAILED, ctx["failure"])
    ctx["scan_before"] = before
    ctx["open_findings"] = before.get("findings", [])
    ctx["findings_label"] = "open before the run: " if dry else ""

    world = Shadow(root) if dry else Disk(root)
    eng = Engine(root, world, rules, config, args.mode, before, run_id, sd)
    if not dry:
        pc.append_jsonl(jpath, {"t": "start", "run": run_id, "mode": args.mode,
                                "time": pc.now_iso(), "version": pa_undo.JOURNAL_VERSION,
                                "actions": len(plan["actions"])})
    ctx["results"] = eng.run(plan["actions"])
    done = [r for r in ctx["results"] if r["status"] == "done"]
    refused = [r for r in ctx["results"] if r["status"] == "refused"]
    reason = None

    # A run that fails is reversed as a whole. Two ways to fail: a step
    # raised (that action is already put back from its backups), or the scan
    # after the run shows a dead pointer the run introduced.
    problem = None
    if eng.failure:
        f = eng.failure
        problem = "action %d (%s) raised %s" % (f["index"] + 1, f["what"], f["error"])
        if f["problems"]:
            ctx["notes"].append("the failed action could not be put back completely: %s"
                                % "; ".join(f["problems"][:3]))
    elif dry and done:
        sim_before = _dry_dead_pointers(root, Disk(root), config, args.rule_file)
        sim_after = _dry_dead_pointers(root, world, config, args.rule_file)
        known_before = {"findings": list(before.get("findings", [])) + sim_before}
        fresh_dead = new_dead_pointers(known_before, {"findings": sim_after}, eng.moves)
        if fresh_dead:
            listed = _shown(("%s in %s" % (f.get("path"), f.get("rule_file")) for f in fresh_dead),
                            3)
            if len(fresh_dead) == 1:
                problem = "this plan would be rolled back: new dead pointer (%s)" % listed
            else:
                problem = "this plan would be rolled back: new dead pointers (%d: %s)" % (
                    len(fresh_dead), listed)
    elif not dry and done:
        try:
            after = check_scan(run_scan(root, scan_cmd), root)
            ctx["open_findings"] = after.get("findings", [])
            fresh_dead = new_dead_pointers(before, after, eng.moves)
            if fresh_dead:
                problem = "the run left %d new dead pointer%s (%s)" % (
                    len(fresh_dead), "" if len(fresh_dead) == 1 else "s",
                    _shown(("%s in %s" % (f.get("path"), f.get("rule_file")) for f in fresh_dead),
                           3))
        except ScanError as e:
            problem = "the project could not be rescanned after the run (%s)" % one_line(e, 160)
    if problem and dry:
        reason = "%s; dry run, nothing was changed" % problem
    elif problem:
        undo = pa_undo.undo_run(root, run_id, config=config, auto=True)
        if undo["status"] == "undone":
            ctx["rolled_back"] = True
            ctx["open_findings"] = before.get("findings", [])
            reason = "%s, rolled back" % problem
        else:
            reason = "%s, and the automatic undo was NOT complete (%s)" % (
                problem, "; ".join(undo["conflicts"][:3]) or undo.get("message") or "?")
            ctx["undo_line"] = "Undo: " + undo_command(root, run_id)

    status = "failed" if reason else ("refused" if refused else "applied")
    code = EXIT_FAILED if reason else (EXIT_REFUSED if refused else EXIT_OK)
    ctx["failure"] = reason

    # questions
    doc, known, problem = read_pending(sd)
    if problem:
        ctx["notes"].append("pending.json could not be read (%s); questions were not recorded"
                            % problem)
    have = set(q["id"] for q in known)
    ctx["fresh"] = set(q["id"] for q in plan["questions"] if q["id"] not in have)
    if not dry and not ctx["rolled_back"] and plan["questions"] and not problem:
        added, _ = merge_pending(sd, run_id, plan["questions"])
        if added:
            pc.append_jsonl(jpath, {"t": "pending", "added": added})
    ctx["questions"] = [q for q in known if question_open(q)] + [
        q for q in plan["questions"] if q["id"] in ctx["fresh"]]

    if not dry:
        pc.append_jsonl(jpath, {"t": "end", "time": pc.now_iso(), "status": status,
                                "applied": 0 if ctx["rolled_back"] else len(done),
                                "refused": len(refused),
                                # read by pa_report.py
                                "done": [] if ctx["rolled_back"] else
                                done_lines(ctx["results"], run_id, False),
                                "left": left_notes(ctx["results"]) + ctx["notes"],
                                "refusals": ["%s: %s" % (describe(r["action"]), r["reason"])
                                             for r in refused]})
        if not ctx["rolled_back"]:
            pc.note_moves(sd, run_id, eng.moves)
        if eng.seq and not ctx["rolled_back"] and ctx["undo_line"].endswith("nothing to undo"):
            ctx["undo_line"] = "Undo: " + undo_command(root, run_id)
    elif done:
        ctx["undo_line"] = "Undo: a real run prints the command here"
    code = finish(status, code, reason)
    if eng.interrupted is not None:
        raise eng.interrupted
    return code


def main(argv=None):
    args = parse_args(argv)
    if not os.path.isdir(args.root):
        sys.stderr.write("not a directory: %s\n" % args.root)
        return EXIT_FAILED
    root = os.path.abspath(args.root)
    try:
        config = pc.load_config(root)
    except pc.ConfigError as e:
        sys.stderr.write("%s\n" % e)
        return EXIT_FAILED
    sd = str(pc.state_dir(root, config))
    if not pc.inside_root(root, pc.state_rel(root, config)):
        sys.stderr.write("the state directory resolves outside the project: %s\n" % sd)
        return EXIT_FAILED
    if args.run_id and not pc.RUN_ID_RE.match(args.run_id):
        sys.stderr.write("--run-id must look like YYYYMMDD-HHMMSS\n")
        return EXIT_FAILED
    try:
        plan, raw_plan = load_plan(args.plan)
    except Malformed as e:
        return malformed(root, config, sd, args.mode, args.dry_run, e, args.run_id)
    held = None
    if not args.dry_run:
        held = pa_undo.lock_or_parent(root, config)
        if held is None:
            sys.stderr.write("another run holds the lock; nothing applied\n")
            return EXIT_FAILED
    try:
        return execute(root, config, sd, args, plan, raw_plan)
    finally:
        if held == "taken":
            pc.release_lock(root, config)


if __name__ == "__main__":
    sys.exit(main())
