#!/usr/bin/env python3
"""Read-only scanner for one project folder.

Compares the project's rule files (CLAUDE.md and every rule file it leads to)
with the disk and prints the result as JSON: rule files, top-level entries,
findings, symlinks, references into the project from outside, and a
fingerprint. See references/scan-and-markers.md, section "pa_scan.py".

Nothing in the project is created, changed or removed. Credential-like files
are listed by name; their content is never opened. The only file this script
writes is the one named with --json.

Usage:
  pa_scan.py --root <project> [--rule-file <rel> ...] [--json <out>]
             [--fingerprint-only] [--external-ref-glob <glob> ...] [--no-inbound]
  pa_scan.py --root <project> --related <path> [--depth N] [--json [<out>]]

``--related`` answers "what is connected to this" from the files alone; see
references/scan-and-markers.md, section "Relations of one item".

Other scripts import ``scan(root, ...)`` and ``related(root, path, depth)``.
"""
import argparse
import glob as glob_mod
import hashlib
import json
import os
import plistlib
import re
import shlex
import sys
import time
import unicodedata
from array import array
from bisect import bisect_left, bisect_right
from urllib.parse import unquote

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pa_common as pc  # noqa: E402
import pa_schedule  # noqa: E402
import pa_sessions  # noqa: E402
import pa_undo  # noqa: E402

# Order of the findings table in scan-and-markers.md; ids follow this order.
FINDING_TYPES = (
    "dead-pointer", "struck-path", "unresolved-mention", "needs-path", "discardable", "untagged", "unlinked", "status-history",
    "record-long", "no-check", "defined-twice",
    "unmapped", "misplaced",
    "missing-memory-file", "stale-status", "not-kept", "inbox-items", "always-on-long", "chain-long",
    "heavy-import", "dead-command", "dead-hook", "unrouted-skill", "parallel-versions", "too-deep", "single-child-chain",
    "unclear-name", "look-alike-names", "mixed-axis", "no-landing", "sync-conflict", "broken-symlink", "dead-link", "wrong-case",
    "no-entry-file", "claude-name", "agents-shadowed", "other-agent-rules", "unfinished-run",
    "nested-repo",
)
CLAUDE_NAME = "CLAUDE.md"
AGENTS_NAME = "AGENTS.md"
# Rule files only some agents read (other-agent-rules): files, and folders of them.
OTHER_AGENT_FILES = ("AGENTS.override.md", "GEMINI.md", "QWEN.md", ".hermes.md", "HERMES.md",
                     ".cursorrules", ".windsurfrules", ".clinerules",
                     ".github/copilot-instructions.md")
OTHER_AGENT_DIRS = (".cursor/rules", ".windsurf/rules", ".clinerules", ".grok/rules",
                    ".agents/rules", ".github/instructions")
POINTER_MAX_LINES = 10            # a file this short that names the entry file only points to it
# A command a rule names (dead-command), and options that make it run elsewhere.
# Only at the start of a command. pnpm, yarn and bun also run binaries and files that way: not judged.
_RUN_RE = re.compile(r"(?:^\s*(?:\$\s+)?|(?:&&|\|\||[;|(])\s*)(?:npm\s+run\s+(?P<script>[A-Za-z0-9][\w:.\-]*)"
                     r"|make\s+(?P<target>[A-Za-z0-9][\w.\-]*)(?!\s+[^\W\d]+(?:\s|$)))(?=$|[\s;&|)])")
_SHELL_FENCES = ("", "sh", "bash", "zsh", "shell", "console", "terminal", "fish")
_NOT_TARGETS = frozenset(("sure", "it", "a", "an", "the", "this", "that", "changes", "certain"))
_ELSEWHERE_RE = re.compile(r"(?:^|[\s;&|(])(?:cd|pushd)\s|\s(?:-C|-f|-w|--prefix|--filter|--workspaces?|"
                           r"--cwd|--dir|--directory|--file)(?:[\s=]|$)")
# Codex joins the rule files from the root down to the folder it works in and
# stops at 32 KiB (its project_doc_max_bytes).
CHAIN_MAX_BYTES = 32768
# A line that says what a word means (defined-twice): "**Direction** = one folder ...".
# Words only: symbols, code and formulas are not terms.
_DEFINE_RE = re.compile(r"^\s*(?:(?:[-*+>]|\d+[.)])\s+)*(?:\*\*)?[「“]?(?P<term>[^\W\d_]+?(?:[ \-][^\W\d_]+){0,3})[」”]?(?:\*\*)?"
                        r"\s*(?:=(?!=)|＝|是指|指的是|とは[、,]?|\bmeans\b|\bis defined as\b)\s*(?P<value>\S.+)$")
_CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]")
_THIRD_PARTY = frozenset(("vendor", "third_party", "third-party", "external", "node_modules"))
_NOT_TERMS = frozenset(("this", "that", "it", "what", "which", "these", "here", "这", "这里", "本文件", "也就", "これ", "それ", "するこ"))
OVERDUE_SECONDS = 48 * 3600
SKILL_DIRS = (".claude/skills", ".agents/skills")
MAKEFILES = ("GNUmakefile", "makefile", "Makefile")
# Files a program may open a rule file from, by name (claude-name).
_NAMING_EXTS = (".py", ".sh", ".bash", ".zsh", ".js", ".mjs", ".cjs", ".ts", ".rb", ".pl",
                ".json", ".toml", ".yml", ".yaml", ".m", ".ps1")
NAMING_MAX_BYTES = 1024 * 1024
ALWAYS_ON_MAX_LINES = 200
IMPORT_MAX_LINES = 60
# A limit of N lines is also a limit of N * 125 UTF-8 bytes: long lines cost as much
# as many lines. 125 = 25 KB / 200 lines, the pair Claude Code sets for MEMORY.md.
BYTES_PER_LINE = 125
INBOUND_DEPTH = 4
INBOUND_MAX_ENTRIES = 200000      # stop walking the parent directory after this many
EXTERNAL_FILE_MAX_BYTES = 2 * 1024 * 1024
LIST_LIMIT = 20                   # names shown inside one finding
# Blocks whose backticked strings are paths by declaration.
_PATH_MARKERS = ("pa:tree", "pa:archive", "pa:landing", "pa:memory", "pa:rules", "pa:protected",
                 "pa:units", "pa:shared")
# Tokens a marker declares to be paths from the project root (a pa:tree
# entry, an archive directory, a landing place): no looking elsewhere.
_EXACT_KINDS = ("marker", "tree")
# The block each marker applies to (scan-and-markers.md, "Markers in rule files").
_BLOCK_KINDS = {
    "pa:tree": ("list", "code"), "pa:landing": ("table",), "pa:memory": ("table",),
    "pa:archive": ("list",), "pa:protected": ("list",), "pa:discard": ("list",),
    "pa:authority": ("list",), "pa:rules": ("list",),
    "pa:units": ("table",), "pa:shared": ("list",), "pa:check": ("list",),
}
_KIND_WORDS = {"list": "list", "table": "table", "code": "code block"}
# The status file when no pa:memory row names one.
ROOT_STATUS_FILE = "STATUS.md"
# Memory files a length limit applies to (record-long).
RECORD_KINDS = ("decisions", "log", "annoyances")
# Depth (too-deep, single-child-chain). A self-contained set whose inner layout
# a tool or standard dictates counts as one item: a directory holding one of
# these files, a file with one of these extensions, a project folder with one
# of BUNDLE_MARK_DIR_SUFFIXES, a MATLAB package or class folder (`+pkg`,
# `@Class` holding MATLAB code) or a LaTeX document (`\documentclass`); or a
# directory with one of these names or suffixes, or a MATLAB package itself.
BUNDLE_FILES = frozenset(n.casefold() for n in (
    "package.json", "pyproject.toml", "setup.py", "setup.cfg", "Cargo.toml", "go.mod",
    "pom.xml", "build.gradle", "build.gradle.kts", "CMakeLists.txt", "Makefile",
    "GNUmakefile", "Gemfile", "composer.json", "SKILL.md", "Contents.m", ".project",
    ".cproject", "latexmkrc", ".latexmkrc", "project.godot", "hugo.toml", "mkdocs.yml",
    "dataset_description.json"))
BUNDLE_EXTS = (".sln", ".csproj", ".vcxproj", ".prj", ".kicad_pro", ".pro", ".uvprojx",
               ".uvproj", ".ioc", ".cls", ".sty", ".uproject")
CATCH_ALL_GLOBS = frozenset(["*", "**", "*.*", "**/*"])
DOC_EXTS_PLAIN = frozenset([".md", ".txt", ".rst", ".adoc", ".markdown"])
# kinds a project makes itself: an archived one still needs a landing row (standard.md, criterion 4)
MADE_EXTS = frozenset([".sh", ".bash", ".zsh", ".py", ".js", ".mjs", ".ts", ".rb", ".pl", ".ps1",
                       ".bat", ".cmd", ".m", ".log"])
DOC_NAMES = frozenset(["readme", "license", "licence", "changelog", "notice", "authors", "contributing"])
BUNDLE_DIR_NAMES = frozenset(["slprj", "codegen", "build", "dist", "target", "_build"])
BUNDLE_DIR_SUFFIXES = (".app", ".bundle", ".framework", ".xcodeproj", ".xcworkspace",
                       ".xcassets", ".plugin", "_rtw", ".photoslibrary", ".musiclibrary",
                       ".tvlibrary", ".fcpbundle", ".lrdata")
BUNDLE_MARK_DIR_SUFFIXES = (".xcodeproj", ".xcworkspace")
MATLAB_CODE_EXTS = (".m", ".p", ".mlx", ".mlapp")
LATEX_HEAD_BYTES = 65536
# A date written YYYY-MM-DD anywhere in a line: not part of a longer run of
# digits, a month 01-12 and a day 01-31.
_DATE_RE = re.compile(r"(?<!\d)\d{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])(?!\d)")


# ------------------------------------------------------------ small helpers

_split_lines = pc.split_lines


def _size(text):
    """(lines, UTF-8 bytes) of ``text``; no line at all is (0, 0)."""
    n = len(_split_lines(text))
    return n, len(text.encode("utf-8", "replace")) if n else 0


def _too_long(size, limit):
    return size[0] > limit or size[1] > limit * BYTES_PER_LINE


def _size_text(size, limit):
    return "%d lines, %.1f KB (limit %d lines or %.1f KB)" % (
        size[0], size[1] / 1000.0, limit, limit * BYTES_PER_LINE / 1000.0)


def _iso(mtime_ns):
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(mtime_ns / 1e9))


def _clean(tok):
    """A token as written -> comparable form: no leading "./", no trailing "/"."""
    t = pc.posix(tok.strip())
    while t.startswith("./"):
        t = t[2:]
    return t.rstrip("/")


def _parent(rel):
    return rel.rsplit("/", 1)[0] if "/" in rel else ""


def _under(rel, base):
    """True if ``rel`` is ``base`` or lies inside it ("" = the project root)."""
    return not base or rel == base or rel.startswith(base + "/")


def _rel_under(rel, base):
    """``rel`` relative to ``base``; None if it is ``base`` itself or outside."""
    if not base:
        return rel
    if rel.startswith(base + "/"):
        return rel[len(base) + 1:]
    return None


def _has_dot_part(rel):
    return any(p.startswith(".") for p in rel.split("/"))


def carries_unit(name, unit):
    """True if the file or folder ``name`` carries the unit id ``unit`` as a
    whole token: what stands next to it is one of ``_ - + .`` or a space, or
    the start or the end of ``name``. Case-insensitive. ``deck_sb.pptx`` and
    ``my-sb-notes`` carry ``sb``; ``resonance.pdf`` does not carry ``res``."""
    token = r"(?:^|[_\-+. ])%s(?:$|[_\-+. ])" % re.escape(pc.nfc(unit).casefold())
    return re.search(token, pc.nfc(name).casefold()) is not None


_PATH_CHAR_RE = re.compile(r"[\w\-./\\~$]")


def _names_path(text, path, is_dir=False):
    """True if ``text`` contains ``path`` as a path of its own. What stands
    before it must not continue a path, and what follows it must neither
    prolong the name nor the path (a folder may be named by what lies inside
    it). So ``archive/deliverables/a.pdf`` does not name ``deliverables/a.pdf``,
    and ``a.pdf.bak`` does not name ``a.pdf``."""
    start = 0
    while True:
        i = text.find(path, start)
        if i == -1:
            return False
        start = i + 1
        if i and _PATH_CHAR_RE.match(text[i - 1]):
            continue
        after = text[i + len(path):i + len(path) + 1]
        if after == "/" and is_dir:
            return True
        if not _PATH_CHAR_RE.match(after):
            return True


_NOT_LITERAL_RE = re.compile(r"[*?\[\]{}<>|$\"'`=;,()&!^#\\:]|\.\.\.|…|YYYY|XXX|NNN")
_GLOB_CHARS_RE = re.compile(r"[*?\[{]")


def _plain(tok):
    """True if ``tok`` can be read as one literal relative path: no glob
    characters, placeholders, URLs, "~" or absolute paths."""
    t = tok.strip()
    return bool(t) and t[0] not in "/~@" and not _NOT_LITERAL_RE.search(t)


def _literal_prefix(glob):
    """The directory part of a glob that holds no glob character
    (``build/**/*.o`` -> ``build``); the whole string when it has none."""
    m = _GLOB_CHARS_RE.search(glob)
    if not m:
        return _clean(glob)
    head = glob[:m.start()]
    return _clean(head[:head.rfind("/")]) if "/" in head else ""


_STRIKE_RE = re.compile(r"~~(.+?)~~")
# words that introduce an illustration, not a pointer
_EXAMPLE_RE = re.compile(
    r"(?i)\b(?:e\.g\.|eg\.|for example|for instance|such as|example:)"
    r"|例[:：]|例如|比如|譬如|示例|举例|例えば|[(（]如|(?:^|[\s,，。;；:：、])如\s*[`「“\"]")


def _alternation(tok):
    """True for one name written with its variable part enumerated
    (``run_1a/1b/2a/2b.m``, ``Ch7_26/27/28``), which is not a path: after the
    first segment come two or more equally short pieces of the same
    letter/digit shape as the end of the first segment."""
    segs = tok.split("/")
    if len(segs) < 3 or not all(segs):
        return False
    last = segs[-1]
    dot = last.rfind(".")
    alts = segs[1:-1] + [last[:dot] if dot > 0 else last]
    n = len(alts[0])
    first = segs[0]
    if not 1 <= n <= 3 or len(first) <= n or any(len(a) != n for a in alts):
        return False

    def shape(x):
        return "".join("d" if c.isdigit() else "l" if c.isalpha() else "x" for c in x)
    tail, before = first[-n:], first[-n - 1]
    if "x" in shape(tail) or any(shape(a) != shape(tail) for a in alts):
        return False
    # the enumerated part must be a piece of its own: `data/a/b` is a path
    return not before.isalnum() or before.isdigit() != tail[0].isdigit()


def _looks_like_file(name):
    """True if a bare name reads as a path (known extension, dot file, ...)."""
    if not name or "`" in name or "\n" in name:
        return False
    return bool(pc.path_tokens("`%s`" % name))


def _case_insensitive_fs(root):
    try:
        names = os.listdir(root)
    except OSError:
        return False
    have = set(names)
    for n in names:
        other = n.swapcase()
        if other != n and other not in have:
            return os.path.lexists(os.path.join(root, other))
    return False


_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})(.*)$")
_TREE_MARK_RE = re.compile(r"[├└┣┗╰]\s*[─━═]|(?:^|\s)(?:\|--|\+--|`--)\s")


def _fenced_blocks(lines):
    """(index of the opening fence, body lines) for each fenced code block."""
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


# --- parallel versions

_WORD = r"(?:^|(?<=[^A-Za-z0-9]))"
_VERSION_TAILS = [re.compile(p, re.I) for p in (
    _WORD + r"v\d+(?:[._]\d+)*$",
    _WORD + r"(?:ver|version|rev|revision)[\s_\-.]?\d+(?:[._]\d+)*$",
    r"(?:^|(?<=[^0-9]))(?:19|20)\d{2}[-_.]?(?:0[1-9]|1[0-2])[-_.]?(?:0[1-9]|[12]\d|3[01])"
    r"(?:[-_T\s]?\d{4,6})?$",
    r"(?:^|(?<=[^0-9]))(?:19|20)\d{2}[-_.](?:0[1-9]|1[0-2])$",
    r"[(（]\d+[)）]$",
    r"(?<=[\s_\-.])(?:copy|final|old|new|bak|backup|draft|latest)(?:[\s_\-.]?\d+)?$",
    r"(?:副本|备份|最终版|终版|终稿|定稿|初稿|草稿|修改版|修订版|旧版|新版)\d*$",
)]
_BACKUP_EXTS = (".bak", ".old", ".orig", ".backup")
_STEM_TRIM = " \t_-.([（【"

# --- names (standard.md, "Names that lead the way"); compared after NFKC, casefold,
# a trailing copy or version number and separators are removed
CATCH_ALL_NAMES = frozenset((
    "misc", "miscellaneous", "other", "others", "stuff", "things", "various", "random",
    "general", "杂", "杂项", "杂物", "其他", "其它", "其余", "乱七八糟", "东西", "零碎", "その他", "雑多"))
PLACEHOLDER_NAMES = frozenset((
    "newfolder", "untitled", "untitledfolder", "untitleddocument",
    "新建文件夹", "新文件夹", "未命名", "未命名文件夹", "无标题", "新建文本文档", "新建microsoftword文档",
    "新建microsoftexcel工作表", "新建microsoftpowerpoint演示文稿", "新しいフォルダー", "名称未設定フォルダ",
    "名称未設定"))
STATE_NAMES = frozenset((
    "new", "old", "latest", "final", "current", "新", "旧", "新的", "旧的", "最新",
    "最终", "最终版", "当前", "新版", "旧版"))
UNCLEAR_WHY = {
    "catch-all": "is a catch-all: it says nothing about what belongs inside",
    "placeholder": "is a placeholder a program gave it, not a name",
    "state-word": "names a state that changes (new, old, final), not what it holds",
    "no-words": "has no word in it: a number alone says nothing about what it holds",
}
_OFFICE_DEFAULT = re.compile(r"(?:document|book|presentation|sheet|drawing)\s*\d+")  # files only
_COPY_TAIL = re.compile(r"(?:[\s_\-.]*(?:[(（]\s*\d+\s*[)）]|v?\d+))+$")
_SEPARATORS = re.compile(r"[\s_\-.·]+")
_Y, _M, _D = r"(?:19|20)\d{2}", r"(?:0[1-9]|1[0-2])", r"(?:0[1-9]|[12]\d|3[01])"
_DATE_NAME = re.compile("^(?:" + "|".join((
    _Y + r"(?:[-_.]?" + _M + r"|[-_.][1-9])?",                             # year, year-month
    _Y + r"[-_.]?" + _M + r"[-_.]?" + _D                                    # date, date and time
    + r"(?:[-_T\s]{0,2}\d{2}[-:._]?\d{2}(?:[-:._]?\d{2})?)?",
    _Y + r"\s*[-_.~–]\s*" + _Y,                                            # year range
    _Y + r"[-_\s]?[qQhH][1-4]",                                            # quarter, half
    _M + _D,                                                               # month and day
)) + r")(?:[-_ ]\d{1,2}|\s?[(（]\d{1,2}[)）])?$")                          # a copy number
_VERSION_NAME = re.compile(r"v?\d+(?:\.\d+)+")      # 3.9, 1.2.0: a tool's version folder
_HAS_DATE = re.compile(r"(?<![0-9])(?:19|20)\d{2}(?![0-9])|(?<![0-9])(?:19|20)\d{2}[-_.]?(?:0[1-9]|1[0-2])"
                       r"[-_.]?(?:0[1-9]|[12]\d|3[01])(?![0-9])")
TOOL_AREA_NAMES = frozenset(("cache", "caches", "__pycache__", "node_modules", "site-packages",
                             "dist-packages"))


def _fold(name):
    """NFKC (fullwidth digits and letters become ASCII), stripped."""
    return unicodedata.normalize("NFKC", name).strip()


def _date_name(name, parents=()):
    """True for a name that is only a date: a year, a month, a day, a date
    with a time, a year range or quarter. A bare 1-31 counts under a folder
    that is itself a date (``2024/05/01``); ``parents`` are the ancestor
    names, nearest first."""
    n = _fold(name)
    if _DATE_NAME.match(n):
        return True
    return bool(parents and re.fullmatch(r"0?[1-9]|[12]\d|3[01]", n)
                and _date_name(parents[0], tuple(parents[1:])))


def _name_core(name, is_dir):
    stem = name if is_dir else os.path.splitext(name)[0] or name
    low = _fold(stem).casefold()
    core = _COPY_TAIL.sub("", low)
    return _SEPARATORS.sub("", core) or _SEPARATORS.sub("", low)


def _unclear_name(name, is_dir, parents=()):
    """The reason a name says nothing about its content, or None. Folders are
    judged on all four reasons; files only on catch-alls and placeholders."""
    core = _name_core(name, is_dir)
    if core in PLACEHOLDER_NAMES:
        return "placeholder"
    if core in CATCH_ALL_NAMES:
        return "catch-all"
    if not is_dir:
        stem = _fold(os.path.splitext(name)[0] or name).casefold()
        stem = re.sub(r"[\s_\-.]*[(（]\s*\d+\s*[)）]$", "", stem)
        return "placeholder" if _OFFICE_DEFAULT.fullmatch(stem) else None
    if core in STATE_NAMES:
        return "state-word"
    if _date_name(name, parents):
        return None
    n = _fold(name)
    if not any(ch.isalpha() for ch in n) and not _VERSION_NAME.fullmatch(n):
        return "no-words"
    return None


def _look_alike_key(name):
    """Key under which sibling folder names count as the same name; "" for none."""
    key = _SEPARATORS.sub("", _fold(name).casefold())
    return key if re.search(r"[^\W\d_]", key) else ""


def _version_key(name, is_dir):
    """(base, extension, had_suffix) of a file or directory name with its
    version / date / copy suffixes removed; base is "" when nothing is left."""
    stem, ext = name, ""
    stripped = False
    low = name.lower()
    for b in _BACKUP_EXTS:
        if low.endswith(b) and len(name) > len(b):
            stem, stripped = name[:-len(b)], True
            break
    if stem.endswith("~") and len(stem) > 1:
        stem, stripped = stem[:-1], True
    if not is_dir:
        s, e = os.path.splitext(stem)
        if s and e and not e[1:].isdigit():
            stem, ext = s, e.lower()
    while True:
        cut = None
        for rx in _VERSION_TAILS:
            m = rx.search(stem)
            if m:
                cut = m.start()
                break
        if cut is None:
            break
        stem = stem[:cut].rstrip(_STEM_TRIM)
        stripped = True
    stem = stem.rstrip(_STEM_TRIM)
    if not re.search(r"[^\W\d_]", stem):
        return "", ext, stripped
    return stem, ext, stripped


# ---------------------------------------------------------------- the disk

class _Disk(object):
    """Everything on disk the scanner looks at, read once."""

    def __init__(self, root, config):
        self.root = root
        self.entries = list(pc.iter_entries(root, config, dirs=True, nested=True))
        self.repos = pc.nested_repos(root, config)
        self.insensitive = _case_insensitive_fs(root)
        self.kind = {}
        self._folded = {}             # folded path -> the disk's own spelling
        self._by_tail = {}
        self.children = {}
        self.children_folded = {}     # the same, keyed by the folded parent: any spelling
        for e in self.entries:
            self.kind[e.rel] = e.kind
            parts = [self.fold(p) for p in e.rel.split("/")]
            self._folded["/".join(parts)] = e.rel
            self._by_tail.setdefault(parts[-1], []).append(parts)
            self.children.setdefault(_parent(e.rel), []).append(e)
            self.children_folded.setdefault(self.fold(_parent(e.rel)), []).append(e)

    def fold(self, s):
        s = pc.nfc(s)
        return s.casefold() if self.insensitive else s

    def exists(self, rel):
        if os.path.lexists(os.path.join(self.root, rel)):
            return True
        if "/".join(self.fold(p) for p in rel.split("/")) in self._folded:
            return True
        return bool(rel) and os.path.lexists(os.path.join(self.root, pc.cloud_placeholder(rel.rstrip("/"))))

    def spelling(self, rel):
        """How the disk spells ``rel`` when only upper and lower case differ, else None."""
        have = self._folded.get("/".join(self.fold(p) for p in rel.rstrip("/").split("/")))
        return have if have and pc.nfc(have) != pc.nfc(rel.rstrip("/")) else None

    def has_suffix(self, parts):
        """True if some existing path ends with these components."""
        want = [self.fold(p) for p in parts]
        n = len(want)
        for have in self._by_tail.get(want[-1], ()):
            if len(have) >= n and have[-n:] == want:
                return True
        return False

    def has_loose_suffix(self, parts):
        """``has_suffix`` with the first component allowed to be the tail of
        a longer name, cut at a separator: ``resonance/data`` names
        ``big-topic-resonance/data``. For paths of two or more components."""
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
        """True if some existing name ends with ``fragment`` and is longer."""
        want = self.fold(fragment)
        return any(len(name) > len(want) and name.endswith(want) for name in self._by_tail)

    def in_repo(self, rel):
        return pc.in_nested_repo(rel, self.repos)


class _Rule(object):
    def __init__(self, detail, text):
        self.path = detail["path"]
        self.detail = detail
        self.text = text
        self.lines = _split_lines(text)
        self.dir = _parent(self.path)
        self.scope = detail.get("scope", "")   # directory its markers govern ("" = project)
        self.blocks = pc.parse_markers(text)
        self.tokens = []              # (token as written, line, kind)
        self.no_check = set()         # (line, cleaned token): not existence-checked
        self.struck = set()           # (line, cleaned token): struck out (~~...~~)
        self.declared = set()         # lines of marker blocks: tokens there are paths
        self.extra = []               # (token, line) from marker cells, checked like paths


# ------------------------------------------------------------------ scanner

def enclosing_projects(root):
    """Parent folders, nearest first, whose readable entry file may make ``root`` a part of a
    larger project. A folder with its own .git is a project of its own; the search ends at a
    parent repository and below the home folder."""
    cur = os.path.realpath(str(root))
    home = os.path.realpath(os.path.expanduser("~"))
    found = []
    while not os.path.lexists(os.path.join(cur, ".git")):
        cur, prev = os.path.dirname(cur), cur
        if cur == prev or cur == home:
            break
        for name in pc.ENTRY_CANDIDATES:
            try:
                with open(os.path.join(cur, name), "rb") as f:
                    f.read(1)
            except OSError:
                continue
            found.append(cur)
            break
    return found


class _Scanner(object):
    def __init__(self, root, config, extra_rule_files):
        self.root = root
        self.config = config
        self.st_rel = pc.state_rel(root, config)
        self.disk = _Disk(root, config)
        self.fold = self.disk.fold
        self.warnings = []
        self.findings = []
        self._seen = set()
        self._file_index = None       # folded file name -> its paths (needs-path)
        outer = enclosing_projects(root)
        if outer:
            self.warnings.append("this root lies inside %s, with an entry file of its own: references "
                                 "from there into this folder would not be seen, and a move here could "
                                 "break them. If this folder is part of that workspace, use --root on "
                                 "it and still change only what the request names" % ", inside ".join(outer))
        self.rules = []
        self.entry = pc.resolve_entry_file(root)
        self._load_rules(extra_rule_files)
        self.rule_paths = set(r.path for r in self.rules)
        self.entry_names = set()
        if self.entry:
            self.entry_names.update([self.entry[0]] + list(self.entry[1]))
        self.mentioned = set()        # folded names of top-level entries the rules name
        self.named = set()            # existing paths the rules name exactly
        self.pointed = {}             # path the rules name -> (rule file, line) first naming it
        self.tree_file = None         # rule file holding the first project-level pa:tree
        self.tree_mapped = set()      # folded top-level names from project-level pa:tree
        self.has_tree_marker = False
        self.entry_tree_mapped = set()  # folded top-level names from unmarked entry tree drawing
        self.has_entry_tree = False
        self.memory = []              # rows of every pa:memory table
        self.memory_paths = set()
        self.memory_dirs = []
        self.missing_memory = set()
        self.units = {}               # folded unit id -> what pa:units says about it
        self.shared = []              # {"path", "token", "rule", "line"}: every pa:shared directory
        self._links = {}              # status file relpath -> what it says (see _status_links)
        areas = pc.rule_areas(root, config, self.details)
        self.archive = areas["archive"]       # directories
        self.protected = areas["protected"]   # (glob, scope)
        self.discard = areas["discard"]       # (glob, scope)
        self.landing = {}             # scope -> rows
        self._whole = {}              # dir -> counts as one bundle (see _depth_whole)
        self.inboxes = {}             # scope -> set of inbox directories
        self.inbox_dirs = set()

    # --- rule files

    def _load_rules(self, extra):
        details = pc.rule_file_details(self.root, extra=extra, config=self.config)
        found = set(d["path"] for d in details)
        for rel in extra or ():
            clean = pc.norm_rel(rel) if isinstance(rel, str) else None
            real = None
            if clean and os.path.isfile(os.path.join(self.root, clean)):
                full = os.path.realpath(os.path.join(self.root, clean))
                real = pc.rel_of(os.path.realpath(self.root), full)
            if real is None or real not in found:
                self.warnings.append("--rule-file %s: not a readable text file inside the "
                                     "project; ignored" % rel)
        if self.entry and self.entry[0] not in found:
            self.warnings.append("entry file %s cannot be read as text; its rules were not "
                                 "checked" % self.entry[0])
        self.details = details
        for d in details:
            try:
                text = pc.read_text(os.path.join(self.root, d["path"]))[0]
            except OSError as e:
                self.warnings.append("cannot read rule file %s: %s" % (d["path"], e))
                continue
            self.rules.append(_Rule(d, text))

    def _scoped(self, rule, tok):
        """Root-relative path named by a marker token: resolved against the
        directory the rule file governs, then against the project root.
        "" is the governed directory itself; None means unusable."""
        t = _clean(tok)
        if t in ("", "."):
            return rule.scope
        first = pc.join_rel(rule.scope, t)
        second = pc.join_rel("", t)
        for rel in (first, second):
            if rel and self.disk.exists(rel):
                return rel
        return first or second

    def _mention(self, rule, tok):
        """Record which top-level entry a name written in a rule file is about."""
        t = _clean(tok)
        if not t:
            return
        local = False
        for base in (rule.scope, rule.dir):
            rel = pc.join_rel(base, t) if base else None
            if rel:
                self.mentioned.add(self.fold(rel.split("/")[0]))
                local = local or self.disk.exists(rel)
        # a name that exists beside the rule file is about that unit, not
        # about a top-level entry that happens to share the name
        rel = None if local else pc.join_rel("", t)
        if rel:
            self.mentioned.add(self.fold(rel.split("/")[0]))
        parts = t.split("/")
        if len(parts) > 1 and self.fold(parts[0]) == self.fold(os.path.basename(self.root)):
            self.mentioned.add(self.fold(parts[1]))

    def _map_top(self, target, tok):
        """Record the root-relative top-level name of ``tok`` in ``target``."""
        t = _clean(tok)
        if not t:
            return
        parts = t.split("/")
        if len(parts) > 1 and self.fold(parts[0]) == self.fold(os.path.basename(self.root)):
            if not pc._PLACEHOLDER_RE.search(parts[1]):
                target.add(self.fold(parts[1]))
            return
        rel = pc.join_rel("", t)
        if rel:
            top = rel.split("/")[0]
            if not pc._PLACEHOLDER_RE.search(top):
                target.add(self.fold(top))

    def _block_leads(self, block):
        """(token, line) for the paths or globs a marker list governs: the
        backticked token that opens each item, nothing later in the line."""
        out = []
        if block["kind"] == "list":
            for item in block["items"]:
                for tok in item["lead"]:
                    out.append((tok, item["line"]))
        return out

    def _collect(self, rule):
        """Fill rule.tokens and the marker-derived tables."""
        have = {}

        def add(tok, line, kind):
            key = (line, _clean(tok))
            if not key[1]:
                return
            if key not in have:
                have[key] = len(rule.tokens)
                rule.tokens.append((tok, line, kind))
            elif kind == "marker":
                # the same token read as a plain backtick: the marker decides
                rule.tokens[have[key]] = (tok, line, kind)

        for tok, line, kind in pc.path_tokens(rule.text):
            add(tok, line, kind)

        marked_code = set()
        for block in rule.blocks:
            name = block["marker"]
            if block["kind"] == "code":
                marked_code.add(block["start_line"])
            where = "%s:%d" % (rule.path, block["marker_line"])
            if name not in pc.MARKERS:
                self.warnings.append("%s: unknown marker %s; ignored" % (where, name))
                continue
            wanted = " or ".join(_KIND_WORDS[k] for k in _BLOCK_KINDS[name])
            if block["kind"] == "empty":
                if name != "pa:authority":
                    self.warnings.append("%s: %s has no %s after it; it names nothing"
                                         % (where, name, wanted))
            elif block["kind"] not in _BLOCK_KINDS[name] and not (
                    name == "pa:rules" and block["kind"] == "table"):
                self.warnings.append("%s: %s must be followed by a %s, not a %s; ignored"
                                     % (where, name, wanted, _KIND_WORDS[block["kind"]]))
                continue
            if name in _PATH_MARKERS and block["kind"] != "empty":
                rule.declared.update(range(block["start_line"], block["end_line"] + 1))
            leads = self._block_leads(block)
            if name == "pa:tree":
                if rule.scope == "":
                    self.has_tree_marker = True
                    if self.tree_file is None:
                        self.tree_file = rule.path
                    if block["kind"] == "code":
                        for ent in pc.parse_tree(block["items"]):
                            self._map_top(self.tree_mapped, ent["path"])
                for tok, line in leads:
                    if _plain(tok):
                        add(tok, line, "marker")
                        if rule.scope == "":
                            self._map_top(self.tree_mapped, tok)
                    else:
                        prefix = _literal_prefix(tok)
                        self._mention(rule, prefix)
                        if rule.scope == "":
                            self._map_top(self.tree_mapped, prefix)
            elif name == "pa:archive":
                for tok, line in leads:
                    if _plain(tok):
                        add(tok, line, "marker")
            elif name == "pa:protected":
                for tok, line in leads:
                    self._mention(rule, _literal_prefix(tok))
            elif name == "pa:discard":
                for tok, line in leads:
                    self._mention(rule, _literal_prefix(tok))
                for line in range(block["start_line"], block["end_line"] + 1):
                    for tok in pc.backticked(rule.lines[line - 1]):
                        rule.no_check.add((line, _clean(tok)))
            elif name == "pa:rules" and block["kind"] == "list":
                for item in block["items"]:
                    if item["tokens"] and not item["lead"]:
                        self.warnings.append(
                            "%s:%d: this pa:rules item does not open with a backticked path; "
                            "it routes to nothing" % (rule.path, item["line"]))
            elif name == "pa:landing" and block["kind"] == "table":
                self._landing_rows(rule, block)
            elif name == "pa:memory" and block["kind"] == "table":
                self._memory_rows(rule, block)
            elif name == "pa:shared":
                for tok, line in leads:
                    if _plain(tok):
                        add(tok, line, "marker")
                        rel = self._scoped(rule, tok)
                        if rel:
                            self.shared.append({"path": rel, "token": tok, "rule": rule, "line": line})

        for row in pc.unit_rows(rule.text):
            self._unit_row(rule, row)

        for tok, line in rule.extra:
            add(tok, line, "marker")

        # tree drawings in code blocks that carry no marker: map in the entry
        # file when there is no pa:tree, never existence-checked
        for start, body in _fenced_blocks(rule.lines):
            if start + 1 in marked_code:
                continue
            # a drawing of folders, not a flow chart with a few branch marks:
            # most of its lines hang on a connector
            marked = sum(1 for b in body if _TREE_MARK_RE.search(b))
            if marked < 2 or marked * 2 < sum(1 for b in body if b.strip()):
                continue
            is_entry = rule.detail["via"] == "entry"
            if is_entry:
                self.has_entry_tree = True
            for ent in pc.parse_tree(body):
                if is_entry:
                    self._map_top(self.entry_tree_mapped, ent["path"])
                if not ent["placeholder"]:
                    self._mention(rule, ent["path"])

        # absolute paths that lie inside the project
        prefixes = []
        for p in (self.root, os.path.realpath(self.root)):
            if p.rstrip("/") and p.rstrip("/") + "/" not in prefixes:
                prefixes.append(p.rstrip("/") + "/")
        for i, text in enumerate(rule.lines):
            if "`" not in text:
                continue
            live = {_clean(x) for x in pc.backticked(_STRIKE_RE.sub("", text))}   # also named unstruck here
            for m in _STRIKE_RE.finditer(text):      # struck out: recorded as gone
                for span in pc.backticked(m.group(1)):
                    if _clean(span) in live:
                        continue
                    for word in [span] + span.split():
                        rule.no_check.add((i + 1, _clean(word)))
                        if "/" in word:
                            rule.struck.add((i + 1, _clean(word)))
            for span in pc.backticked(text):
                name = _clean(span)
                if name and "/" not in name and name not in (".", ".."):
                    self._mention(rule, name)
                for prefix in prefixes:
                    if span.startswith(prefix) and _plain(span[len(prefix):]):
                        add(span[len(prefix):], i + 1, "abs")
                        break

        for tok, line, kind in rule.tokens:
            self._mention(rule, tok)

    def _landing_rows(self, rule, block):
        rows = self.landing.setdefault(rule.scope, [])
        for cells, line in zip(block["items"], block["lines"]):
            if len(cells) < 3:
                continue
            patterns = pc.backticked(cells[1])
            where = pc.backticked(cells[2])
            for p in patterns:
                rule.no_check.add((line, _clean(p)))
            if not patterns or not where:
                continue
            if _clean(where[0]) not in ("", ".") and not _plain(where[0]):
                continue
            dest = self._scoped(rule, where[0])
            if dest is None:
                continue
            if dest != rule.scope:
                rule.extra.append((where[0], line))
            rows.append({"patterns": patterns, "dest": dest, "where": where[0],
                         "strict": "strict" in cells[0].lower(),
                         "rule_file": rule.path, "line": line})

    def _memory_rows(self, rule, block):
        for cells, line in zip(block["items"], block["lines"]):
            if len(cells) < 2:
                continue
            toks = pc.backticked(cells[1])
            if not toks or not _plain(toks[0]):
                continue
            rel = self._scoped(rule, toks[0])
            if not rel:
                continue
            kind = re.sub(r"[^a-z]", "", cells[0].lower())
            rule.no_check.add((line, _clean(toks[0])))
            self._mention(rule, toks[0])
            row = {"kind": kind, "path": rel, "rule": rule, "line": line,
                   "exists": self.disk.exists(rel)}
            self.memory.append(row)
            self.memory_paths.add(rel)
            if not row["exists"]:
                self.missing_memory.add(rel)
            elif os.path.isdir(os.path.join(self.root, rel)):
                self.memory_dirs.append(rel)
                if kind == "inbox":
                    self.inboxes.setdefault(rule.scope, set()).add(rel)
                    self.inbox_dirs.add(rel)

    def _unit_row(self, rule, row):
        """One row of a pa:units table. The folder and the status file are
        paths and are checked like any marker path (through ``rule.extra``);
        the unit id is not a path. The first row that declares an id wins."""
        line, unit = row["line"], row["unit"]
        rule.no_check.add((line, _clean(unit)))
        status = None
        for key in ("folder", "status"):
            tok = row[key]
            if _clean(tok) and _plain(tok):
                rule.extra.append((tok, line))
                if key == "status":
                    status = self._scoped(rule, tok)
        if not re.fullmatch(r"[^\W_]+", unit.replace("-", "")):
            self.warnings.append("%s:%d: pa:units: unit id must be letters, digits and '-'; "
                                 "this row is ignored" % (rule.path, line))
            return
        self.units.setdefault(pc.nfc(unit).casefold(),
                              {"id": unit, "status": status, "rule": rule, "line": line})

    # --- classification of disk paths

    def _in_archive(self, rel):
        return any(_under(rel, a) for a in self.archive)

    def _is_protected(self, rel):
        return pc.scoped_glob_match(self.protected, rel, False) is not None

    def _is_discardable(self, rel):
        return pc.scoped_glob_match(self.discard, rel) is not None

    def _is_memory(self, rel):
        return rel in self.memory_paths or any(_under(rel, d) for d in self.memory_dirs)

    def _is_rule(self, rel):
        return rel in self.rule_paths or rel in self.entry_names

    def _is_cred(self, rel):
        return pc.is_credential(rel, self.st_rel)

    # --- findings

    def _add(self, ftype, path, detail, rule_file=None, line=None, **extra):
        # ``unit`` tells apart the missing links of one item that names several units
        key = (ftype, path, rule_file, line, extra.get("unit"))
        if key in self._seen:
            return
        self._seen.add(key)
        f = {"type": ftype, "path": path}
        if rule_file is not None:
            f["rule_file"] = rule_file
        if line is not None:
            f["line"] = line
        f["detail"] = detail
        f.update(extra)
        self.findings.append(f)

    def _resolve(self, rule, tok, kind):
        """('ok' | 'dead' | 'skip', root-relative path or None) for one token.

        Order (scan-and-markers.md): relative to the project root and to the rule
        file's own folder (the folder a nested rule file governs counts as
        its own), then as the tail of any existing path."""
        t = _clean(tok)
        if not t or t == ".":
            return "skip", None
        if kind == "abs":
            rel = pc.norm_rel(t)
            if rel is None or pc.is_skipped(rel, self.st_rel):
                return "skip", None
            return ("ok" if self.disk.exists(rel) else "dead"), rel
        # a markdown link is relative to the file that holds it
        bases = (rule.dir, rule.scope, "") if kind == "link" else (rule.scope, "", rule.dir)
        if t == ".." or t.startswith("../"):
            # What ".." starts from is certain for a link and for a rule file
            # that governs its own folder; elsewhere it is read from the root,
            # and a path that leaves the project is not checked.
            anchor = rule.dir if (kind == "link" or rule.scope) else ""
            if pc.join_rel(anchor, t) is None:
                return "skip", None
        cands = []
        for base in bases:
            rel = pc.join_rel(base, t)
            if rel and rel not in cands:
                cands.append(rel)
        for rel in cands:
            if pc.is_skipped(rel, self.st_rel):
                return "skip", None
            if self.disk.exists(rel):
                return "ok", rel
        if not cands:
            return "skip", None           # every reading leaves the project
        if any(rel in self.missing_memory for rel in cands):
            return "skip", None           # reported as missing-memory-file
        # "../shared/x" written from the point of view of some unit: what
        # follows the dots is looked for as a tail like any other path
        tail = pc.join_rel("", re.sub(r"^(?:\.\./)+", "", t))
        parts = tail.split("/") if tail else []
        if not parts:
            return "dead", cands[0]
        if (len(parts) > 1 and self.fold(parts[0]) == self.fold(os.path.basename(self.root))
                and self.disk.exists("/".join(parts[1:]))):
            return "ok", "/".join(parts[1:])
        if kind in _EXACT_KINDS:
            return "dead", cands[0]
        if self.disk.has_suffix(parts):
            return "ok", None
        if len(parts) > 1 and self.disk.has_loose_suffix(parts):
            return "ok", None
        if len(parts) == 1 and not parts[0][0].isalnum() and self.disk.has_name_ending(parts[0]):
            return "skip", None           # a name fragment such as `_v2.mat`
        dot = parts[-1].rfind(".")
        if len(parts) > 1 and dot > 0 and self.disk.has_suffix([parts[0] + parts[-1][dot:]]):
            return "ok", None             # `fig_a/b.png` beside an existing fig_a.png: variants
        if re.search(r"\s", t):
            # "<owner> <path>" written in one span
            words = t.split()
            for alt in ("/".join(w.strip("/") for w in words), words[-1]):
                ap = [p for p in alt.split("/") if p not in ("", ".")]
                if ap and ".." not in ap and (self.disk.exists("/".join(ap))
                                              or self.disk.has_suffix(ap)):
                    return "ok", None
        return "dead", cands[0]

    def _excused(self, rule, tok, line, kind):
        """True for an unresolved token that the line itself marks as not a
        pointer into the project."""
        t = _clean(tok)
        if kind == "import":
            # "@scope/name" in prose is a package, not an import
            return not _looks_like_file(t.rsplit("/", 1)[-1])
        if kind not in ("backtick", "link") or line in rule.declared:
            return False
        parts = t.split("/")
        if (kind == "backtick" and len(parts) > 1 and not tok.rstrip().endswith("/")
                and "." not in parts[-1] and not t.startswith(".")
                and not self.disk.has_suffix(parts[:1])):
            return True                   # `optionA/optionB`: nothing on disk starts it
        if kind == "backtick" and _alternation(t):
            return True                   # `run_1a/1b/2a.m`: one name, its variants listed
        text = rule.lines[line - 1] if 0 < line <= len(rule.lines) else ""
        pos = text.find(tok)
        if pos == -1:
            pos = len(text)
        before = text[:pos]
        if _EXAMPLE_RE.search(before):
            return True
        for span in pc.backticked(before):
            if not span.startswith(("/", "~")):
                continue
            where = os.path.expanduser(span)
            inside = any(where == p or where.startswith(p.rstrip("/") + "/")
                         for p in (self.root, os.path.realpath(self.root)))
            if not inside:
                return True               # relative to a place outside the project
        return False

    def _names_discard_kind(self, tok):
        """A bare name (`slprj/`, `cache.db`) that a pa:discard glob matches by
        itself: the rules talk about that kind of cache, they do not point at
        one. A path (`build/out.txt`) stays a pointer."""
        t = _clean(tok)
        if not t or "/" in t or not getattr(self, "discard", None):
            return False
        return any(pc.glob_match(g, t, True, False) for g, _ in self.discard)

    def _files_named(self, name):
        """Every file of this name (any folder), from the disk listing."""
        if getattr(self, "_file_index", None) is None:
            self._file_index = {}
            for e in self.disk.entries:
                if e.kind == "file":
                    self._file_index.setdefault(self.fold(e.rel.rsplit("/", 1)[-1]), []).append(e.rel)
        return self._file_index.get(self.fold(name), [])

    def _needs_path(self, rule, tok, line):
        """A bare file name (`run.sh`) that is neither at the root nor beside
        the rule file, found only as one file elsewhere: the rule should write
        that path so it opens as written."""
        t = _clean(tok)
        entries = getattr(self.disk, "entries", None)   # pa_apply's shadow disk has none
        if not t or "/" in t or entries is None or not _looks_like_file(t):
            return
        hits = self._files_named(t)
        if len(hits) == 1:
            self._add("needs-path", hits[0],
                      "`%s` is named without its folder; the only such file is `%s`" % (t, hits[0]),
                      rule.path, line, token=tok)

    def _dead_pointers(self):
        for rule in self.rules:
            for tok, line, kind in rule.tokens:
                if (line, _clean(tok)) in rule.no_check:
                    if (line, _clean(tok)) in rule.struck:
                        status, rel = self._resolve(rule, tok, kind)
                        if (status == "dead" and not self._excused(rule, tok, line, kind)
                                and not self._names_discard_kind(tok)):
                            self._add("struck-path", rel,
                                      "`%s` is struck out and exists nowhere in the project" % tok,
                                      rule.path, line, token=tok)
                    continue
                status, rel = self._resolve(rule, tok, kind)
                if status == "ok" and rel:
                    self.named.add(rel)
                    self.__dict__.setdefault("pointed", {}).setdefault(rel, (rule.path, line))
                    have = getattr(self.disk, "spelling", lambda _: None)(rel)   # not in a dry run
                    if have:
                        self._add("wrong-case", rel, "`%s`: the disk spells it `%s`; it opens here and "
                                  "not on a system that tells upper from lower case" % (tok, have),
                                  rule.path, line, token=tok, found=have)
                if status == "ok" and rel is None and kind == "backtick" and line not in rule.declared:
                    self._needs_path(rule, tok, line)
                if status != "dead" or self._excused(rule, tok, line, kind):
                    continue
                if self._names_discard_kind(tok):
                    continue      # a kind of cache the rules let go (`slprj/`), not a pointer
                if kind == "backtick" and "/" not in tok and line not in rule.declared:
                    self._add("unresolved-mention", rel,
                              "`%s` is mentioned here and exists nowhere in the project" % tok,
                              rule.path, line, token=tok)
                else:
                    detail, extra = "`%s` is named here and exists nowhere in the project" % tok, {}
                    name = (_clean(tok) or "").rstrip("/").rsplit("/", 1)[-1]
                    if (name and getattr(self.disk, "entries", None) is not None
                            and _looks_like_file(name)):
                        hits = self._files_named(name)
                        home = _parent(rule.path)
                        near = [h for h in hits if not home or h.startswith(home + "/")]
                        if len(hits) == 1:
                            detail += "; the only file of that name is `%s`" % hits[0]
                            extra["found"] = hits[0]
                        elif len(near) == 1:
                            detail += "; the only file of that name under `%s/` is `%s`" % (home, near[0])
                            extra["found"] = near[0]
                    self._add("dead-pointer", rel, detail, rule.path, line, token=tok, **extra)

    def _rule_size(self):
        counts = {}

        def size_of(rel):
            if rel not in counts:
                full = os.path.join(self.root, rel)
                n = None
                if (os.path.isfile(full) and pc.inside_root(self.root, rel)
                        and not self._is_cred(rel) and pc.is_text_file(full)):
                    try:
                        n = _size(pc.read_text(full)[0])
                    except OSError:
                        n = None
                counts[rel] = n
            return counts[rel]

        for rule in self.rules:
            counts[rule.path] = _size(rule.text)
        for rule in self.rules:
            size = counts[rule.path]
            if rule.detail["always_on"] and _too_long(size, ALWAYS_ON_MAX_LINES):
                self._add("always-on-long", rule.path,
                          "loaded in every session: " + _size_text(size, ALWAYS_ON_MAX_LINES),
                          rule.path)
            for tok, line, kind in rule.tokens:
                if kind != "import":
                    continue
                t = _clean(tok)
                for base in (rule.dir, ""):
                    rel = pc.join_rel(base, t)
                    if rel and os.path.isfile(os.path.join(self.root, rel)):
                        size = size_of(rel)
                        if size is not None and _too_long(size, IMPORT_MAX_LINES):
                            self._add("heavy-import", rel,
                                      "@import pulls in " + _size_text(size, IMPORT_MAX_LINES),
                                      rule.path, line, token=tok)
                        break

    def _memory_findings(self):
        stale_days = self.config.get("stale_days", 3)
        for row in self.memory:
            rule, rel = row["rule"], row["path"]
            if not row["exists"]:
                self._add("missing-memory-file", rel,
                          "the memory table names this %s file and it is absent"
                          % (row["kind"] or "memory"), rule.path, row["line"])
                continue
            full = os.path.join(self.root, rel)
            if row["kind"] == "inbox":
                self._inbox(row, full)
            elif row["kind"] == "status" and os.path.isfile(full):
                try:
                    status_ns = os.stat(full).st_mtime_ns
                except OSError:
                    continue
                newest = None
                for e in self.disk.entries:
                    if (e.kind != "file" or not _under(e.rel, rule.scope)
                            or (newest is not None and e.mtime_ns <= newest.mtime_ns)):
                        continue
                    if not self._is_content(e.rel):
                        continue
                    newest = e
                if newest is None:
                    continue
                gap = (newest.mtime_ns - status_ns) / 1e9
                if gap > stale_days * 86400:
                    self._add("stale-status", rel,
                              "last written %s; `%s` changed %s, %.1f days later (limit %d)"
                              % (_iso(status_ns), newest.rel, _iso(newest.mtime_ns),
                                 gap / 86400.0, stale_days),
                              rule.path, row["line"], newest=newest.rel)

    def _not_kept(self):
        """``not-kept``: a dated record that a pa:memory row (any kind but
        status and inbox) or a rule pointer names, whose newest entry date lies
        more than ``kept_days`` before the newest content change in the naming
        rule file's scope. An entry is a
        line starting with a date (after list or heading marks, bold, a bracket or
        a short label such as ``Date:``); three are needed before the file
        counts as a record. One finding per file."""
        limit = self.config.get("kept_days", pc.DEFAULT_CONFIG["kept_days"])
        if not limit or getattr(self.disk, "entries", None) is None:
            return
        cands, own_check = {}, set()
        for row in self.memory:
            if row["kind"] in ("status", "inbox"):
                own_check.add(row["path"])     # stale-status and inbox-items judge these
            if row["exists"] and row["kind"] not in ("status", "inbox"):
                cands.setdefault(row["path"], (row["rule"].path, row["line"]))
        for rel, where in sorted(getattr(self, "pointed", {}).items()):
            cands.setdefault(rel, where)
        content = sorted(((e.mtime_ns, e.rel) for e in self.disk.entries
                          if e.kind == "file" and self._is_content(e.rel)), reverse=True)
        scopes = dict((r.path, r.scope) for r in self.rules)
        today = time.strftime("%Y-%m-%d")
        for rel, (rule_file, line) in sorted(cands.items()):
            if (rel in own_check or self._is_rule(rel) or self._in_archive(rel)
                    or not rel.lower().endswith((".md", ".txt", ".markdown"))):
                continue
            text = self._memory_text(rel)
            if text is None:
                continue
            dates = []
            for ln in _split_lines(text):
                m = pc.ENTRY_DATE_RE.match(ln.lstrip(pc.ENTRY_MARKS))
                if m:
                    dates.append(m.group(1))
            past = [d for d in dates if d <= today]     # a future date is a typo or a plan
            if len(dates) < 3 or not past:
                continue
            scope = scopes.get(rule_file, "")
            newest = next(((ns, r) for ns, r in content if r != rel and _under(r, scope)), None)
            if newest is None:
                continue
            last = time.mktime(time.strptime(max(past), "%Y-%m-%d")) + 86400   # end of that day
            gap = (newest[0] / 1e9 - last) / 86400.0
            if gap > limit:
                self._add("not-kept", rel,
                          "newest dated entry %s; `%s` changed %s, %d days later (limit %d): "
                          "whoever was meant to write it has stopped"
                          % (max(past), newest[1], _iso(newest[0])[:10], int(gap) + 1, limit),
                          rule_file, line, newest=newest[1], last_entry=max(past))

    def _is_content(self, rel):
        """A file whose change means work happened: not memory, not a rule
        file, not tool-owned, not regenerable, not archived."""
        return not (_has_dot_part(rel) or self._is_memory(rel) or self._is_rule(rel)
                    or self.disk.in_repo(rel) or self._in_archive(rel)
                    or self._is_discardable(rel) or self._is_cred(rel))

    def _inbox(self, row, full):
        rel = row["path"]
        if os.path.isdir(full):
            names = [e.rel.rsplit("/", 1)[-1] for e in self.disk.children.get(rel, ())]
            # what is open or still arriving is not waiting to be sorted
            have = set(n.lower() for n in names)
            names = [n for n in names if not pc.busy_name(n, have)]
            if names:
                shown = ", ".join(names[:LIST_LIMIT])
                if len(names) > LIST_LIMIT:
                    shown += ", +%d more" % (len(names) - LIST_LIMIT)
                self._add("inbox-items", rel, "%d entries: %s" % (len(names), shown),
                          row["rule"].path, row["line"], count=len(names))
        elif os.path.isfile(full) and not self._is_cred(rel) and pc.is_text_file(full):
            try:
                text = pc.read_text(full)[0]
            except OSError:
                return
            n = sum(1 for ln in _split_lines(text)
                    if ln.strip() and not ln.lstrip().startswith(("#", "<!--")))
            if n:
                self._add("inbox-items", rel, "%d lines waiting to be sorted" % n,
                          row["rule"].path, row["line"], count=n)

    def _memory_text(self, rel):
        """The text of the memory file ``rel``; None when there is nothing to
        count: no regular file inside the root, or a credential-like or a
        binary file, which is never opened."""
        full = os.path.join(self.root, rel)
        if not (pc.inside_root(self.root, rel) and not self._is_cred(rel)
                and os.path.isfile(full) and pc.is_text_file(full)):
            return None
        try:
            return pc.read_text(full)[0]
        except OSError:
            return None

    def _status_history(self):
        """``status-history``: a status file (kind ``status`` in pa:memory, the
        status column of pa:units, or the root STATUS.md) holds more than
        ``status_dated_lines`` lines that carry a date. One finding per file. A status row of a nested rule
        file names that unit's status file; the root STATUS.md stands in only
        when the project-level rule files name none."""
        limit = self.config.get("status_dated_lines", pc.DEFAULT_CONFIG["status_dated_lines"])
        rows = [row for row in self.memory if row["kind"] == "status"]
        targets = [(row["path"], row["rule"].path, row["line"], "") for row in rows]
        targets += [(u["status"], u["rule"].path, u["line"], "")
                    for _, u in sorted(self.units.items()) if u["status"]]
        if not any(row["rule"].scope == "" for row in rows):
            rel = pc._on_disk_name(self.root, ROOT_STATUS_FILE)
            if rel:
                targets.append((rel, None, None,
                                "no memory table names a status file, so this one is taken as it; "))
        done = set()
        for rel, rule_file, line, lead in targets:
            if rel in done:
                continue
            done.add(rel)
            text = self._memory_text(rel)
            if text is None:
                continue
            lines = _split_lines(text)
            n = sum(1 for ln in lines if _DATE_RE.search(ln))
            if n > limit:
                self._add("status-history", rel,
                          lead + "%d of its %d lines carry a date (limit %d): history has crept "
                          "into what should be the present state" % (n, len(lines), limit),
                          rule_file, line)

    def _record_long(self):
        """``record-long``: a decisions, log or annoyances file named in
        pa:memory is longer than ``record_max_lines``, in lines or in the
        bytes that many lines allow. One finding per file."""
        limit = self.config.get("record_max_lines", pc.DEFAULT_CONFIG["record_max_lines"])
        done = set()
        for row in self.memory:
            rel = row["path"]
            if row["kind"] not in RECORD_KINDS:
                continue
            if ("record-long", rel) in done:
                continue
            done.add(("record-long", rel))
            text = self._memory_text(rel)
            size = None if text is None else _size(text)
            if size is not None and _too_long(size, limit):
                span = pc.oldest_lines(text, limit)
                extra = {"oldest_lines": {"from_line": span[0], "to_line": span[1]}} if span else {}
                self._add("record-long", rel,
                          _size_text(size, limit) + ": its oldest entries belong in the archive",
                          row["rule"].path, row["line"], **extra)

    def _discardable(self):
        if not self.discard:
            return
        covered = []
        # skipped names (caches, OS junk) are seen here and only here, and
        # only when a discard glob lists them
        hidden = list(pc.iter_discard_listed(self.root, self.discard, self.config))
        for e in self.disk.entries + hidden:
            if any(e.rel.startswith(c) for c in covered):
                continue
            glob = pc.scoped_glob_match(self.discard, e.rel)
            if glob is None:
                continue
            if e.kind == "dir":
                covered.append(e.rel + "/")
            if (self.disk.in_repo(e.rel) or self._is_cred(e.rel) or self._is_protected(e.rel)
                    or self._is_rule(e.rel) or self._is_memory(e.rel)):
                continue
            self._add("discardable", e.rel, "matches the discard rule `%s`" % glob, kind=e.kind)

    def _in_prose(self, name, is_dir):
        """True if a rule file writes ``name`` outside backticks in a form
        that can only be a path: ``name/`` for a directory, the full name
        with its extension for a file."""
        if is_dir:
            rx = r"(?<![A-Za-z0-9_./-])%s/" % re.escape(name)
        elif "." in name.strip("."):
            rx = r"(?<![A-Za-z0-9_./-])%s(?![A-Za-z0-9_-])" % re.escape(name)
        else:
            return False
        rx = re.compile(rx)
        for rule in self.rules:
            # a unit that has an entry of this name speaks of its own
            if any(base and self.disk.exists(base + "/" + name)
                   for base in (rule.scope, rule.dir)):
                continue
            if rx.search(pc.nfc(rule.text)):
                return True
        return False

    def _unmapped(self, tops):
        if not self.rules:
            return
        own = set(self.fold(n) for n in self.entry_names)
        for name in tops:
            if name.startswith(".") or self.fold(name) in own:
                continue
            folded = self.fold(name)
            if self.has_tree_marker:
                if folded in self.tree_mapped:
                    continue
                detail = "top-level %s missing from the pa:tree map" % tops[name]["type"]
                rf = self.tree_file
            elif self.has_entry_tree:
                if folded in self.entry_tree_mapped:
                    continue
                detail = ("top-level %s missing from the entry file's directory tree"
                          % tops[name]["type"])
                rf = self.entry[0]
            else:
                if (folded in self.mentioned
                        or self._in_prose(pc.nfc(name), tops[name]["type"] == "dir")):
                    continue
                detail = "top-level %s that no rule file names" % tops[name]["type"]
                rf = self.rules[0].path
            self._add("unmapped", name, detail, rf)

    def _misplaced(self):
        reported = set()
        for scope in sorted(self.landing, key=lambda s: (-len(s.split("/")) if s else 1, s)):
            rows = self.landing[scope]
            if not rows:
                continue
            inboxes = self.inboxes.get(scope, set())
            any_strict = any(r["strict"] for r in rows)
            for e in self.disk.entries:
                if e.kind != "file" or e.rel in reported:
                    continue
                sub = _rel_under(e.rel, scope)
                if sub is None:
                    continue
                here = _parent(e.rel)
                loose = here == scope or here in inboxes
                if not loose and not any_strict:
                    continue
                row = None
                for r in rows:
                    if pc.glob_match_any(r["patterns"], sub, False) is not None:
                        row = r
                        break
                if row is None or not (loose or row["strict"]):
                    continue
                dest = row["dest"]
                if (here == dest) if dest == scope else _under(e.rel, dest):
                    continue
                if self._stays(e.rel):
                    continue
                reported.add(e.rel)
                self._add("misplaced", e.rel,
                          "matches the landing row for `%s`: belongs in `%s`"
                          % ("`, `".join(row["patterns"]), row["where"]),
                          row["rule_file"], row["line"], dest=dest or ".")

    def _no_landing(self):
        """``no-landing``: a file type on disk that no landing row names. Only
        where landing rows exist; a bare catch-all row (`*`) does not count,
        since it says where unknown things wait, not where this kind belongs.
        One finding per scope and extension; inboxes, bundles and every area
        ``_stays`` covers are left out, except scripts and logs in the archive
        (``MADE_EXTS``): the next one needs a home."""
        scopes = [s for s in self.landing if self.landing[s]]
        if not scopes:
            return
        def specific(rows):
            """Each row's patterns without its bare catch-alls."""
            return [[p for p in r["patterns"] if _clean(p) not in CATCH_ALL_GLOBS] for r in rows]
        waiting = set(self.inbox_dirs)      # where a catch-all row sends things also only holds them
        for s in scopes:
            for r in self.landing[s]:
                if r["dest"] != s and any(_clean(p) in CATCH_ALL_GLOBS for p in r["patterns"]):
                    waiting.add(r["dest"])
        seen = {}
        stack = [""]
        while stack:
            d = stack.pop()
            for e in self.disk.children.get(d, ()):
                name = e.rel.rsplit("/", 1)[-1]
                if name.startswith("."):
                    continue
                if e.kind == "dir":
                    if not (e.rel in waiting or self._depth_whole(e.rel)
                            or self._is_protected(e.rel)
                            or self._is_discardable(e.rel) or self.disk.in_repo(e.rel)
                            or self._is_cred(e.rel)):
                        stack.append(e.rel)
                    continue
                if e.kind != "file":
                    continue
                low = pc.nfc(name).casefold()
                ext = os.path.splitext(low)[1]
                if self._in_archive(e.rel):     # only scripts and logs count there
                    if ext not in MADE_EXTS or self._stays(e.rel, archive_ok=True):
                        continue
                elif self._stays(e.rel):
                    continue
                if len(ext) < 2 or (low.split(".")[0] in DOC_NAMES and ext in DOC_EXTS_PLAIN):
                    continue
                home = [s for s in scopes if _rel_under(e.rel, s) is not None]
                if not home:
                    continue
                if any(pc.glob_match_any(pats, _rel_under(e.rel, s), False) is not None
                       for s in home for pats in specific(self.landing[s]) if pats):
                    continue
                if self._in_archive(e.rel) and any(   # archived: does any row take this kind at all?
                        pc.glob_match_any(segs, name, False) is not None
                        for s in home for pats in specific(self.landing[s])
                        for segs in [[g for g in (_clean(p).rstrip("/").rsplit("/", 1)[-1] for p in pats)
                                      if g not in CATCH_ALL_GLOBS]] if segs):
                    continue
                scope = max(home, key=lambda s: len(s.split("/")) if s else 0)
                seen.setdefault((scope, ext), []).append(e.rel)
        for (scope, ext), members in sorted(seen.items()):
            row = self.landing[scope][0]
            self._add("no-landing", (scope + "/*" if scope else "*") + ext,
                      "%d `%s` file(s) on disk, and no landing row names this type"
                      % (len(members), ext), row["rule_file"], row["line"],
                      ext=ext, count=len(members), members=sorted(members)[:20])

    def _dead_links(self):
        """`dead-link`: in a markdown file that is not a rule file, link and
        image targets that open nothing from that file's folder. One finding
        per file. Left out: dot folders, archive, protected, discardable and
        credential-like areas, nested repositories and the inside of bundles."""
        stack = [""]
        while stack:
            d = stack.pop()
            for e in self.disk.children.get(d, ()):
                name = e.rel.rsplit("/", 1)[-1]
                if (name.startswith(".") or self._in_archive(e.rel) or self._is_protected(e.rel)
                        or self._is_discardable(e.rel) or self.disk.in_repo(e.rel)
                        or self._is_cred(e.rel)):
                    continue
                if e.kind == "dir":
                    if not self._depth_whole(e.rel):
                        stack.append(e.rel)
                    continue
                if (e.kind != "file" or self._is_rule(e.rel) or not e.size or e.size > 2 << 20
                        or os.path.splitext(name)[1].lower() not in (".md", ".markdown")):
                    continue
                try:
                    with open(os.path.join(self.root, e.rel), encoding="utf-8",
                              errors="replace") as fh:
                        text = fh.read()
                except OSError:
                    continue
                self._define(e.rel, text)
                dead = []
                for tok, line, kind in pc.path_tokens(text):
                    if kind != "link":
                        continue
                    rel = pc.join_rel(_parent(e.rel), _clean(tok) or tok)
                    if not rel or pc.is_skipped(rel, self.st_rel) or self.disk.exists(rel):
                        continue
                    m = {"line": line, "target": tok}
                    hits = self._files_named(rel.rsplit("/", 1)[-1])
                    if len(hits) == 1:
                        m["found"] = hits[0]
                    dead.append(m)
                if dead:
                    self._add("dead-link", e.rel,
                              "%d link(s) here open nothing from this file's folder" % len(dead),
                              count=len(dead), members=dead[:20])

    def _stays(self, rel, archive_ok=False):
        """True for a file the landing rules never ask to move; with
        ``archive_ok``, being in the archive alone does not count."""
        if self._is_memory(rel) and _parent(rel) not in self.inbox_dirs:
            return True
        return (_has_dot_part(rel) or self._is_rule(rel) or rel in self.named
                or (self._in_archive(rel) and not archive_ok) or self._is_protected(rel)
                or self._is_discardable(rel) or self.disk.in_repo(rel) or self._is_cred(rel))

    def _shared_items(self):
        """Items directly inside a pa:shared directory: ``untagged`` when the
        name carries no unit id, ``unlinked`` for every unit it names whose
        status file does not list it. Dotfiles, rule files and nested
        repositories are not items of the units. A status file that is absent
        is one dead pointer, not a finding for each of its items."""
        if not self.shared:
            return
        ids = sorted(self.units)
        known = ", ".join(self.units[u]["id"] for u in ids) or "none is declared under pa:units"
        unreadable = set()
        done = set()
        for shared in self.shared:
            for e in self.disk.children_folded.get(self.fold(shared["path"]), ()):
                if e.rel in done:
                    continue
                done.add(e.rel)
                name = e.rel.rsplit("/", 1)[-1]
                if name.startswith(".") or self._is_rule(e.rel) or self.disk.in_repo(e.rel):
                    continue
                carries = [u for u in ids if carries_unit(name, u)]
                if not carries:
                    self._add("untagged", e.rel,
                              "lies in the shared directory `%s` and its name carries no "
                              "unit id (%s)" % (shared["token"], known),
                              shared["rule"].path, shared["line"], kind=e.kind)
                for u in carries:
                    unit = self.units[u]
                    status = unit["status"]
                    if not status:
                        continue
                    links = self._status_links(status)
                    if links is None:
                        if (status not in unreadable
                                and os.path.lexists(os.path.join(self.root, status))):
                            unreadable.add(status)
                            self.warnings.append(
                                "cannot read the status file `%s` of unit %s; the links of "
                                "that unit were not checked" % (status, unit["id"]))
                        continue
                    if not self._mentions(links, status, e):
                        self._add("unlinked", e.rel,
                                  "carries unit id `%s`, but its status file `%s` does not "
                                  "mention it; add `%s` there" % (unit["id"], status, e.rel),
                                  shared["rule"].path, shared["line"], kind=e.kind,
                                  unit=unit["id"], status_file=status)

    def _status_links(self, rel):
        """What the status file at ``rel`` says, for the link check: its folded
        text, and the folded paths its path tokens lead to when read from the
        root and from the status file's own folder. None when there is no
        readable text file there."""
        if rel not in self._links:
            full = os.path.join(self.root, rel)
            info = None
            if (pc.inside_root(self.root, rel) and not self._is_cred(rel)
                    and os.path.isfile(full) and pc.is_text_file(full)):
                try:
                    text = pc.read_text(full)[0]
                except OSError:
                    text = None
                if text is not None:
                    base = _parent(rel)
                    targets = set()
                    for tok, _, _ in pc.path_tokens(text):
                        for b in ("", base):
                            r = pc.join_rel(b, tok)
                            if r:
                                targets.add(self.fold(r))
                    info = (self.fold(text), targets)
            self._links[rel] = info
        return self._links[rel]

    def _mentions(self, links, status, item):
        """True if the status file names the item: with a path token that leads
        to it (from the root or from the status file's folder), or with either
        of those two paths written anywhere in its text."""
        text, targets = links
        want = self.fold(item.rel)
        if want in targets:
            return True
        base = _parent(status)
        from_file = want if not base else self.fold(os.path.relpath(item.rel, base))
        is_dir = item.kind == "dir"
        return _names_path(text, want, is_dir) or _names_path(text, from_file, is_dir)

    def _no_check(self):
        """``no-check``: the entry file has no pa:check list, so nothing says
        how to tell that work in this project is correct. Information only:
        no other check reads it."""
        for rule in self.rules:
            if rule.detail["via"] != "entry":
                continue
            blocks = [b for b in rule.blocks if b["marker"] == "pa:check"]
            if not any(b["kind"] == "list" for b in blocks):
                self._add("no-check", rule.path,
                          "the entry file has no pa:check list: nothing says how to tell that "
                          "work in this project is correct",
                          rule.path, blocks[0]["marker_line"] if blocks else None)
            return

    def _claude_name(self):
        """``claude-name``: rule files still named CLAUDE.md (``members``) and
        links that give one rule file a second name (``links``). ``named_by``
        lists code and config that name CLAUDE.md and may open it by that name."""
        members, links = [], []
        for rule in self.rules:
            if rule.detail["via"] not in ("entry", "nested"):
                continue
            folder, base = _parent(rule.path), rule.path.rsplit("/", 1)[-1]
            if base.casefold() == CLAUDE_NAME.casefold():
                members.append(rule.path)
            for name in (AGENTS_NAME, CLAUDE_NAME):
                rel = folder + "/" + name if folder else name
                full = os.path.join(self.root, rel)
                if os.path.islink(full) and os.path.realpath(full) == os.path.realpath(
                        os.path.join(self.root, rule.path)):
                    links.append(rel)
        if not members and not links:
            return
        named_by = []
        for e in self.disk.entries:
            if e.kind != "file" or not e.rel.lower().endswith(_NAMING_EXTS) \
                    or self.disk.in_repo(e.rel) or pc.is_credential(e.rel, self.st_rel):
                continue
            full = os.path.join(self.root, e.rel)
            try:
                if os.path.getsize(full) > NAMING_MAX_BYTES:
                    continue
                with open(full, "rb") as f:
                    lines = f.read().split(b"\n")
            except OSError:
                continue
            hits = [i + 1 for i, ln in enumerate(lines) if CLAUDE_NAME.encode() in ln]
            if hits:
                named_by.append({"file": e.rel, "lines": hits[:LIST_LIMIT]})
        self._add("claude-name", (members + links)[0],
                  "%d rule file(s) named CLAUDE.md, %d link(s) between the two names; %d code or "
                  "config file(s) name CLAUDE.md%s" % (len(members), len(links), len(named_by), ": " + ", ".join(
                      "%s:%d" % (n["file"], n["lines"][0]) for n in named_by[:5]) if named_by else ""),
                  members=members[:LIST_LIMIT], count=len(members), links=links[:LIST_LIMIT],
                  named_by=named_by[:LIST_LIMIT], named_count=len(named_by))

    def _agents_shadowed(self):
        """``agents-shadowed``: the root has an AGENTS.md, but Claude Code
        skips it because a CLAUDE.md that does not lead to it sits in the root
        or in a folder above."""
        name = next((n for n in (AGENTS_NAME, ".claude/" + AGENTS_NAME)
                     if os.path.isfile(os.path.join(self.root, n))), None)
        if name is None:
            return
        agents, shown = os.path.join(self.root, name), name
        cur, by = os.path.realpath(self.root), []
        home = os.path.realpath(os.path.expanduser("~"))
        while True:
            for name in (CLAUDE_NAME, ".claude/" + CLAUDE_NAME, "CLAUDE.local.md"):
                full = os.path.join(cur, name)
                if cur == home and name.startswith(".claude/"):
                    continue            # the user's own file does not count
                try:
                    if os.path.samefile(full, agents):
                        return          # Claude Code reads the same text
                    text = pc.read_text(full)[0]
                except (OSError, ValueError):
                    continue
                if any(kind == "import" and os.path.realpath(
                        os.path.join(os.path.dirname(full), tok)) == os.path.realpath(agents)
                       for tok, _, kind in pc.path_tokens(text)):
                    return
                by.append(os.path.normpath(full))
            up = os.path.dirname(cur)
            if up == cur:
                break
            cur = up
        if by:
            self._add("agents-shadowed", shown,
                      "Claude Code does not load this file while %s exists" % ", ".join(by),
                      by=by)

    def _other_agent_rules(self):
        """``other-agent-rules``: rule files that only some other agent reads,
        with text of their own. A link to the entry file or a short file that
        names it is a pointer and not reported."""
        entry = self.entry[0] if self.entry else None
        entry_real = os.path.realpath(os.path.join(self.root, entry)) if entry else None
        known = set(r.path for r in self.rules)
        rels = list(OTHER_AGENT_FILES)
        for folder in OTHER_AGENT_DIRS:
            for at, dirs, names in os.walk(os.path.join(self.root, folder)):
                dirs.sort()
                rel = os.path.relpath(at, self.root).replace(os.sep, "/")
                rels += [rel + "/" + n for n in sorted(names)
                         if n.lower().endswith((".md", ".mdc", ".txt"))]
        members, seen = [], set()
        for rel in rels:
            full = os.path.join(self.root, rel)
            real = os.path.realpath(full)
            if (not os.path.isfile(full) or real == entry_real or real in seen or rel in known
                    or not pc.inside_root(self.root, rel) or self._is_protected(rel)
                    or self._is_cred(rel)):
                continue
            try:
                text = pc.read_text(full)[0]
            except (OSError, ValueError):
                continue
            body = [ln for ln in _split_lines(text) if ln.strip()]
            if rel != "AGENTS.override.md" and (not body or entry and len(body) <= POINTER_MAX_LINES
                            and any(n.rsplit("/", 1)[-1] in text
                                    for n in [entry] + list(self.entry[1]))):
                continue
            seen.add(real)
            members.append(rel)
        if members:
            self._add("other-agent-rules", members[0],
                      "%d rule file(s) that only some agents read; what they say may differ from "
                      "the entry file%s" % (len(members), "; Codex reads AGENTS.override.md instead of "
                                            "AGENTS.md, even an empty one"
                                            if "AGENTS.override.md" in members else ""),
                      members=members[:LIST_LIMIT], count=len(members))

    def _commands(self, folder):
        """(npm scripts, make targets) defined in ``folder``; None = no such
        file, or one whose names cannot be told from its text."""
        full = os.path.join(self.root, folder) if folder else self.root
        scripts = targets = None
        try:
            with open(os.path.join(full, "package.json"), "rb") as f:
                doc = json.loads(f.read(EXTERNAL_FILE_MAX_BYTES).decode("utf-8"))
            if isinstance(doc, dict):
                scripts = set(doc.get("scripts") or {})
        except (OSError, ValueError, TypeError):
            pass
        for name in MAKEFILES:
            try:
                text = pc.read_text(os.path.join(full, name))[0]
            except (OSError, ValueError):
                continue
            targets = set()
            for ln in _split_lines(text):
                if re.match(r"\s*-?s?include\s", ln):
                    return scripts, None
                m = re.match(r"([^\s#:=][^#:=]*?)\s*::?(?!=)", ln)
                if m:
                    if "%" in m.group(1) or "$" in m.group(1):
                        return scripts, None
                    targets.update(m.group(1).split())
            break
        return scripts, targets

    def _dead_commands(self):
        """``dead-command``: a rule names ``npm run X`` or
        ``make X`` in backticks or a code fence, and the package.json or
        Makefile beside it or at the root defines no X. Read, never run."""
        cache = {}
        for rule in self.rules:
            texts, fence, block, shell = [], False, [], False
            for i, ln in enumerate(rule.lines, 1):
                mark = re.match(r"\s*(?:`{3,}|~{3,})\s*([\w-]*)", ln)
                if mark:
                    if not fence:
                        shell = mark.group(1).lower() in _SHELL_FENCES
                    if fence and shell and not any(_ELSEWHERE_RE.search(t) for _, t in block):
                        texts += block
                    fence, block = not fence, []
                elif fence:
                    if not ln.lstrip().startswith("#"):
                        block.append((i, ln))
                elif not _ELSEWHERE_RE.search(ln):
                    texts += [(i, t) for t in pc.backticked(_STRIKE_RE.sub("", ln))]
            for line, text in texts:
                for m in _RUN_RE.finditer(text.split(" #", 1)[0]):
                    kind = 0 if m.group("script") else 1
                    name = m.group("script") or m.group("target")
                    defined = []
                    for folder in dict.fromkeys((rule.dir, "")):
                        if folder not in cache:
                            cache[folder] = self._commands(folder)
                        if cache[folder][kind] is not None:
                            defined.append((folder, cache[folder][kind]))
                    if (not defined or name.lower() in _NOT_TARGETS or any(name in d for _, d in defined)
                            or (kind == 0 and name == "env")
                            or (kind == 1 and any(os.path.lexists(os.path.join(self.root, f, name))
                                                  for f, _ in defined))):
                        continue
                    self._add("dead-command", rule.path,
                              "`%s`: %s defines no `%s`" % (
                                  m.group(0).strip(" \t;&|("),
                                  "package.json" if kind == 0 else "the Makefile", name),
                              rule.path, line, token=name)

    def _dead_hooks(self):
        """``dead-hook``: a hook command names a script of this project that is
        not there, so the hook does nothing and nobody is told."""
        def commands(node):
            if isinstance(node, dict):
                for k, v in node.items():
                    if k == "command" and isinstance(v, str):
                        yield v
                    else:
                        for x in commands(v):
                            yield x
            elif isinstance(node, list):
                for v in node:
                    for x in commands(v):
                        yield x
        for rel in pc.HOOK_FILES:
            try:
                with open(os.path.join(self.root, rel), "rb") as f:
                    doc = json.loads(f.read(EXTERNAL_FILE_MAX_BYTES).decode("utf-8"))
            except (OSError, ValueError):
                continue
            for cmd in commands(doc.get("hooks") if isinstance(doc, dict) else None):
                if _ELSEWHERE_RE.search(cmd) or "$(" in cmd or "`" in cmd:
                    continue
                try:
                    words = shlex.split(pc.command_line(cmd), comments=True)
                except ValueError:
                    continue
                for word in words:
                    m = re.match(r"(?:\$\{?(?:CLAUDE_PROJECT_DIR|CODEX_PROJECT_DIR)\}?/|\./)?"
                                 r"((?:[^\s$*?~/][^$*?]*/)?[^\s$*?~/=]+\.(?:sh|bash|zsh|py|js|mjs|cjs|ts|rb|pl))$",
                                 word)
                    if m and not pc.norm_rel(m.group(1)) is None and "/" in word \
                            and not self.disk.exists(m.group(1)):
                        self._add("dead-hook", m.group(1), "a hook in %s runs `%s`, which does not "
                                  "exist: the hook does nothing" % (rel, word), rule_file=None, by=rel)

    def _unrouted_skills(self):
        """``unrouted-skill``: the rules name some of the skills kept in this
        project and leave others out, so the list reads as complete and is not."""
        names = {}
        for folder in SKILL_DIRS:
            try:
                present = sorted(os.listdir(os.path.join(self.root, folder)))
            except OSError:
                continue
            for n in present:
                if os.path.isfile(os.path.join(self.root, folder, n, "SKILL.md")):
                    names.setdefault(n, folder + "/" + n)
        text = "\n".join(r.text for r in self.rules)
        left = [n for n in names if not re.search(r"(?<![\w-])%s(?![\w-])" % re.escape(n), text)]
        for n in sorted(set(left)):
            # `web-*` or "the web-… skills" names a family
            stem = n.split("-")[0]
            if stem != n and re.search(r"(?<![\w-])%s-(?:\*|…|\.\.\.)" % re.escape(stem), text):
                left.remove(n)
        if left and len(left) < len(names):
            self._add("unrouted-skill", names[left[0]],
                      "the rules name %d of the %d skills kept here and not: %s"
                      % (len(names) - len(left), len(names), ", ".join(left[:LIST_LIMIT])),
                      members=[names[n] for n in left[:LIST_LIMIT]], count=len(left))

    def _define(self, rel, text):
        """Note the words the file ``rel`` explains. Records are left out: what
        they say was true on its day; so are other people's files."""
        if self._is_memory(rel) or _THIRD_PARTY & set(rel.lower().split("/")[:-1]):
            return
        closing = None           # inside a fence, a comment or a formula: what ends it
        for n, line in enumerate(text.split("\n"), 1):
            bare = line.strip()
            if closing:
                closing = None if closing in bare else closing
                continue
            for a, b in (("```", "```"), ("~~~", "~~~"), ("$$", "$$"), ("<!--", "-->")):
                if bare.startswith(a):
                    closing = b if b not in bare[len(a):] else None
                    break
            else:
                if re.match(r"(?: {4}|\t)\s*(?![-*+>]|\d+[.)])\S", line):
                    continue
                m = _DEFINE_RE.match(line)
                if not m:
                    continue
                term = pc.nfc(m.group("term")).casefold()
                value = " ".join(m.group("value").replace("**", "").split()).rstrip(".。;； ")
                # an explanation is more than one word: not `LANG = en_US.UTF-8`
                if (len(term) > 1 and term.split(" ")[0] not in _NOT_TERMS and len(value) > 1
                        and (" " in value or _CJK_RE.search(value))):
                    self._defined.setdefault(term, []).append((rel, n, m.group("term"), value))

    def _defined_twice(self):
        """``defined-twice``: a rule file says what a word means, and another
        file in its folder or below says it in other words."""
        for r in self.rules:
            self._define(r.path, r.text)
        for term, at in sorted(self._defined.items()):
            at.sort(key=lambda a: (a[0].count("/"), a[0], a[1]))
            for first in (a for a in at if self._is_rule(a[0])):
                top = _parent(first[0])
                others = [a for a in at if a[0] != first[0] and a[3] != first[3]
                          and (not top or top == ".claude" or _under(a[0], top))]
                if others:
                    self._add("defined-twice", first[0], "“%s” is explained in %d files: %s" % (
                        first[2], 1 + len(set(a[0] for a in others)),
                        "; ".join("%s:%d “%s”" % (a[0], a[1], a[3][:80]) for a in [first] + others[:3])),
                        first[0], first[1], term=first[2],
                        members=sorted(set(a[0] for a in others))[:LIST_LIMIT])
                    break

    def _chain_long(self):
        """``chain-long``: the rule files from the root down to one folder are
        together more than Codex reads; the last ones, the nearest to the work, go first."""
        own = [r for r in self.rules if r.detail["via"] in ("entry", "nested")]
        size = dict((r.path, _size(r.text)[1]) for r in own)
        over = []
        for r in own:
            chain = [x for x in own if x.detail["via"] == "entry"
                     or r.dir == x.dir or r.dir.startswith(x.dir + "/")]
            total = sum(size[x.path] for x in chain)
            if total > CHAIN_MAX_BYTES and not any(r.dir.startswith(o[1].dir + "/") for o in over):
                over.append((total, r, chain))
        if over:
            total, r, chain = max(over, key=lambda o: (o[0], o[1].path))
            self._add("chain-long", r.path, "%.1f KB of rule files lead here (%s)%s; Codex stops "
                      "reading at 32 KB" % (total / 1024.0, ", ".join(x.path for x in chain),
                                            ", the longest of %d such chains" % len(over)
                                            if len(over) > 1 else ""),
                      r.path, members=[x.path for x in chain], count=len(over))

    def _sync_conflicts(self):
        """``sync-conflict``: a second version that a sync program made of one file."""
        out = []
        for e in self.disk.entries:
            if e.kind != "file" or self.disk.in_repo(e.rel) or self._in_archive(e.rel):
                continue
            folder, name = _parent(e.rel), e.rel.rsplit("/", 1)[-1]
            hit = pc.conflict_copy(name)
            m = re.match(r"(.+) \d{1,2}(\.[^.]+)$", name)
            if m and not hit:      # "STATUS 2.md": iCloud; only where two truths do harm
                first = (folder + "/" if folder else "") + m.group(1) + m.group(2)
                hit = self._is_rule(first) or self._is_memory(first)
            if hit:
                out.append(e.rel)
        if out:
            self._add("sync-conflict", out[0], "%d file(s) are a second version made by a sync "
                      "program; which one is right is not known" % len(out),
                      members=out[:LIST_LIMIT], count=len(out))

    def _unfinished_runs(self):
        """``unfinished-run``: a run of this tool that was cut off part-way."""
        for rid, steps, paths in pa_undo.unfinished_runs(self.root, self.config):
            self._add("unfinished-run", self.st_rel + "/journal/" + rid + ".jsonl",
                      "run %s was cut off after %d step(s); the rest of its plan was not done"
                      % (rid, steps), run=rid, members=paths[:LIST_LIMIT], count=len(paths))

    def _overdue_run(self):
        """A daily run is installed and has not even been tried for two days: say so."""
        plist = os.path.join(pa_schedule.default_agents_dir(),
                             pa_schedule.project_label(os.path.abspath(self.root)) + ".plist")
        try:
            last = os.stat(plist).st_mtime
        except OSError:
            return
        try:
            state = pc.read_json(os.path.join(str(pc.state_dir(self.root, self.config)), "state.json"), {})
            tried = pa_sessions.parse_time(state.get("last_attempt_at"))
        except (OSError, ValueError, AttributeError):
            tried = None
        last = max(last, tried or 0)
        if time.time() - last > OVERDUE_SECONDS:
            self.warnings.append("the daily run of this project is installed and has not started since "
                                 "%s; check it with pa_schedule.py status" % _iso(last * 1e9))

    def _parallel_versions(self):
        for parent in sorted(self.disk.children):
            groups = {}
            for e in self.disk.children[parent]:
                if e.kind == "symlink" or _has_dot_part(e.rel):
                    continue
                name = e.rel.rsplit("/", 1)[-1]
                base, ext, stripped = _version_key(name, e.kind == "dir")
                if not base:
                    continue
                key = (pc.nfc(base).casefold(), ext, e.kind)
                groups.setdefault(key, []).append((e.rel, stripped))
            for key in sorted(groups):
                members = groups[key]
                if len(members) < 2 or not any(s for _, s in members):
                    continue
                rels = sorted(r for r, _ in members)
                if any(self.disk.in_repo(r) or self._in_archive(r) or self._is_protected(r)
                       or self._is_discardable(r) or self._is_cred(r) for r in rels):
                    continue
                names = [r.rsplit("/", 1)[-1] for r in rels]
                shown = ", ".join(names[:LIST_LIMIT])
                if len(names) > LIST_LIMIT:
                    shown += ", +%d more" % (len(names) - LIST_LIMIT)
                self._add("parallel-versions", rels[0],
                          "%d siblings differ only by a version or date suffix: %s"
                          % (len(rels), shown), members=rels)

    # --- depth

    def _depth_ignored(self, rel):
        """True for a directory left out of the depth checks altogether: a
        dot-directory, or an area the rules or the config set apart (archive,
        protected, discardable, credential-like, ``depth_exempt``). Its own
        place is not judged either."""
        if rel.rsplit("/", 1)[-1].startswith("."):
            return True
        return (self._in_archive(rel) or self._is_protected(rel) or self._is_discardable(rel)
                or self._is_cred(rel)
                or pc.glob_match_any(self.config.get("depth_exempt") or [], rel, False)
                is not None)

    def _matlab_package(self, rel, private=False):
        """True for a `+pkg` or `@Class` folder holding MATLAB code, directly
        or in its own packages, classes or `private` folder."""
        name = rel.rsplit("/", 1)[-1]
        if not private and name[:1] not in "+@":
            return False
        for e in self.disk.children.get(rel, ()):
            kid = e.rel.rsplit("/", 1)[-1]
            if e.kind == "file" and pc.nfc(kid).casefold().endswith(MATLAB_CODE_EXTS):
                return True
            if e.kind == "dir" and self._matlab_package(e.rel, kid.casefold() == "private"):
                return True
        return False

    def _depth_whole(self, rel):
        """True for a bundle: a directory that counts as one item, its inside
        not judged for depth (see BUNDLE_FILES), or a nested repository."""
        if rel in self._whole:
            return self._whole[rel]
        low = pc.nfc(rel.rsplit("/", 1)[-1]).casefold()
        whole = (self.disk.in_repo(rel) or rel in self.disk.repos
                 or low in BUNDLE_DIR_NAMES or low.endswith(BUNDLE_DIR_SUFFIXES)
                 or self._matlab_package(rel))
        if not whole:
            for e in self.disk.children.get(rel, ()):
                kid = pc.nfc(e.rel.rsplit("/", 1)[-1]).casefold()
                if e.kind == "dir":
                    whole = kid.endswith(BUNDLE_MARK_DIR_SUFFIXES) or self._matlab_package(e.rel)
                elif e.kind == "file":
                    whole = (kid in BUNDLE_FILES or kid.endswith(BUNDLE_EXTS)
                             or (kid.endswith(".tex") and self._latex_root(e.rel)))
                if whole:
                    break
        self._whole[rel] = whole
        return whole

    def _latex_root(self, rel):
        if self._is_cred(rel):
            return False
        try:
            with open(os.path.join(self.root, rel), "rb") as fh:
                head = fh.read(LATEX_HEAD_BYTES)
        except OSError:
            return False
        return b"\\documentclass" in head

    def _shown(self, rel):
        """What the depth checks see inside ``rel``: no dot names, no
        ignored areas."""
        return [e for e in self.disk.children.get(rel, ())
                if not e.rel.rsplit("/", 1)[-1].startswith(".")
                and not (e.kind == "dir" and self._depth_ignored(e.rel))]

    def _only_dir(self, rel):
        """The single sub-directory of ``rel`` when that is all it holds and
        it is judged for depth itself; else None."""
        kids = self._shown(rel)
        if len(kids) != 1 or kids[0].kind != "dir" or self._depth_whole(kids[0].rel):
            return None
        return kids[0].rel

    def _depth(self):
        """``too-deep``: items more than ``max_depth`` folders below the root;
        one finding per top-level entry, listing all its folders at the limit
        that hold deeper items. An empty folder counts as an item.
        ``single-child-chain``: a folder that holds only one folder, which
        again holds only one folder. A bundle counts as one item."""
        limit = self.config.get("max_depth", 3)
        deep = {}                     # top-level entry -> [items, deepest, {folders at the limit}]
        chains = []

        def item(rel):
            parts = rel.split("/")
            if limit and len(parts) - 1 > limit:
                rec = deep.setdefault(parts[0], [0, rel, set()])
                rec[0] += 1
                if len(parts) > len(rec[1].split("/")):
                    rec[1] = rel
                rec[2].add("/".join(parts[:limit]))

        stack = [""]
        while stack:
            d = stack.pop()
            kids = self._shown(d)
            if d:
                if not kids:
                    item(d)
                first = self._only_dir(d)
                if (first and self._only_dir(first)
                        and not (_parent(d) and self._only_dir(_parent(d)) == d)):
                    end = first
                    while self._only_dir(end):
                        end = self._only_dir(end)
                    chains.append((d, end))
            for e in kids:
                if e.kind == "dir" and not self._depth_whole(e.rel):
                    stack.append(e.rel)
                else:
                    item(e.rel)
        for top in sorted(deep):
            count, deepest, folders = deep[top]
            folders = sorted(folders)
            levels = len(deepest.split("/")) - 1
            shown = ", ".join("`%s`" % f for f in folders[:LIST_LIMIT])
            if len(folders) > LIST_LIMIT:
                shown += ", +%d more" % (len(folders) - LIST_LIMIT)
            self._add("too-deep", top,
                      "%d item(s) sit more than %d folder levels below the root, down to %d; "
                      "folders at the limit that go deeper: %s; deepest `%s`"
                      % (count, limit, levels, shown, deepest),
                      members=folders, levels=levels, limit=limit)
        for d, end in sorted(chains):
            self._add("single-child-chain", d,
                      "holds nothing but `%s`: %d nested folders that each hold a single folder"
                      % (end, end.count("/") - d.count("/")), end=end)

    # --- names

    def _name_ignored(self, rel):
        """True for an item whose name and inside are not judged by the name
        checks: a dot name, an archive, protected, discardable or
        credential-like area, a ``name_exempt`` path, a declared inbox, or a
        folder a tool names (build output, packages)."""
        if rel in self.inbox_dirs or rel.rsplit("/", 1)[-1].startswith("."):
            return True
        if (self._in_archive(rel) or self._is_protected(rel) or self._is_discardable(rel)
                or self._is_cred(rel)):
            return True
        if pc.glob_match_any(self.config.get("name_exempt") or [], rel, False) is not None:
            return True
        low = pc.nfc(rel.rsplit("/", 1)[-1]).casefold()
        return low in BUNDLE_DIR_NAMES or low in TOOL_AREA_NAMES or low.endswith(BUNDLE_DIR_SUFFIXES)

    def _names(self):
        """``unclear-name``: a folder (or a file, for placeholders and
        catch-alls) whose name says nothing about what it holds.
        ``look-alike-names``: sibling folders whose names differ only in case,
        spaces or separators. ``mixed-axis``: a folder with at least two
        sub-folders named only by a date and two whose names hold no date. Bundles are judged by their own name
        only; their inside is the tool's."""
        stack = [""]
        while stack:
            d = stack.pop()
            kids = [e for e in self.disk.children.get(d, ())
                    if not e.rel.rsplit("/", 1)[-1].startswith(".")
                    and not (e.kind == "dir" and self._name_ignored(e.rel))]
            dirs = [e for e in kids if e.kind == "dir"]
            parents = tuple(reversed(d.split("/"))) if d else ()
            for e in kids:
                if e.kind == "symlink":
                    continue
                name = e.rel.rsplit("/", 1)[-1]
                why = _unclear_name(name, e.kind == "dir", parents)
                if why:
                    self._add("unclear-name", e.rel, "the name `%s` %s" % (name, UNCLEAR_WHY[why]),
                              reason=why)
            groups = {}
            for e in dirs:
                key = _look_alike_key(e.rel.rsplit("/", 1)[-1])
                if key:
                    groups.setdefault(key, []).append(e.rel)
            for key in sorted(groups):
                rels = sorted(groups[key])
                if len(rels) > 1:
                    self._add("look-alike-names", rels[0],
                              "%d sibling folders differ only in case, spaces or separators: %s"
                              % (len(rels), ", ".join("`%s`" % r.rsplit("/", 1)[-1] for r in rels)),
                              members=rels)
            # only a date against no date at all; a name with both is on neither side
            dated = sorted(e.rel for e in dirs if _date_name(e.rel.rsplit("/", 1)[-1], parents))
            topics = sorted(e.rel for e in dirs if e.rel not in dated
                            and not _HAS_DATE.search(_fold(e.rel.rsplit("/", 1)[-1]))
                            and not _unclear_name(e.rel.rsplit("/", 1)[-1], True, parents))
            if len(dated) >= 2 and len(topics) >= 2:
                show = lambda rs: ", ".join("`%s`" % r.rsplit("/", 1)[-1] for r in rs[:LIST_LIMIT]) + (
                    ", +%d more" % (len(rs) - LIST_LIMIT) if len(rs) > LIST_LIMIT else "")
                self._add("mixed-axis", d or ".",
                          "its folders split by date (%s) and by topic (%s) at the same level, so a file "
                          "can belong to two of them" % (show(dated), show(topics)),
                          dated=dated, topics=topics)
            for e in dirs:
                if not self._depth_whole(e.rel):
                    stack.append(e.rel)

    def _symlinks(self):
        out = []
        for e in self.disk.entries:
            if e.kind != "symlink":
                continue
            broken = not os.path.exists(os.path.join(self.root, e.rel))
            item = {"path": e.rel, "target": e.target,
                    "inside_root": pc.inside_root(self.root, e.rel), "broken": broken}
            if self.disk.in_repo(e.rel):
                item["nested_repo"] = True
            elif broken:
                self._add("broken-symlink", e.rel, "its target `%s` is missing" % e.target)
            out.append(item)
        return out

    def _entries(self):
        tops = {}
        for e in self.disk.entries:
            name = e.rel.split("/", 1)[0]
            top = tops.get(name)
            if top is None:
                top = tops[name] = {"path": name, "type": e.kind, "_newest": e.mtime_ns}
                if e.kind == "dir":
                    top["files"] = 0
                    top["_newest"] = None
                    top["_own"] = e.mtime_ns
                elif e.kind == "file":
                    top["size"] = e.size
                else:
                    top["target"] = e.target
                if self._is_cred(name):
                    top["credential"] = True
                if name in self.disk.repos:
                    top["nested_repo"] = True
                continue
            if e.kind != "dir":
                top["files"] += 1
                if top["_newest"] is None or e.mtime_ns > top["_newest"]:
                    top["_newest"] = e.mtime_ns
        for top in tops.values():
            newest = top.pop("_newest")
            own = top.pop("_own", None)
            top["newest"] = _iso(newest if newest is not None else own)
        return tops

    def run(self):
        for rule in self.rules:
            self._collect(rule)
        tops = self._entries()
        if not self.entry:
            self._add("no-entry-file", AGENTS_NAME,
                      "no usable AGENTS.md or CLAUDE.md at the root or in .claude/; "
                      "%d top-level entries have no rules"
                      % sum(1 for n in tops if not n.startswith(".")))
        else:
            self._no_check()
            self._claude_name()
            self._agents_shadowed()
        self._other_agent_rules()
        self._unfinished_runs()
        self._overdue_run()
        self._dead_pointers()
        self._dead_commands()
        self._dead_hooks()
        self._unrouted_skills()
        self._chain_long()
        self._sync_conflicts()
        self._discardable()
        self._unmapped(tops)
        self._misplaced()
        self._no_landing()
        self._defined = {}
        self._dead_links()
        self._defined_twice()
        self._shared_items()
        self._memory_findings()
        self._not_kept()
        self._status_history()
        self._record_long()
        self._rule_size()
        self._parallel_versions()
        self._depth()
        self._names()
        symlinks = self._symlinks()
        for rel in self.disk.repos:
            self._add("nested-repo", rel, "its own git repository; never rearranged")
        order = dict((t, i) for i, t in enumerate(FINDING_TYPES))
        self.findings.sort(key=lambda f: (order[f["type"]], f["path"], f.get("rule_file") or "",
                                          f.get("line") or 0))
        findings = []
        for i, f in enumerate(self.findings):
            item = {"id": "F%d" % (i + 1)}
            item.update(f)
            findings.append(item)
        rule_files = [{"path": r.path, "lines": len(r.lines), "bytes": _size(r.text)[1],
                       "always_on": bool(r.detail["always_on"]), "resolved": r.path,
                       "via": r.detail["via"], "aliases": list(r.detail["aliases"])}
                      for r in self.rules]
        return rule_files, list(tops.values()), findings, symlinks


# ------------------------------------------------------- inbound references

def _rel_inside(root_real, real):
    """Relpath of ``real`` under ``root_real``, "." for the root itself, None outside."""
    if real == root_real:
        return "."
    prefix = root_real.rstrip(os.sep) + os.sep
    if real.startswith(prefix):
        return real[len(prefix):].replace(os.sep, "/")
    return None


def _same(a, b):
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def _links_under_parent(root_real, warnings):
    """Symlinks below the project's parent directory, the project itself
    excepted, whose target resolves inside the project."""
    parent = os.path.dirname(root_real)
    out = []
    if not parent or parent == root_real:
        return out
    budget = [INBOUND_MAX_ENTRIES]

    def walk(directory, level):
        try:
            with os.scandir(directory) as it:
                items = sorted(it, key=lambda e: e.name)
        except OSError:
            return
        for e in items:
            budget[0] -= 1
            if budget[0] < 0:
                return
            try:
                if e.is_symlink() or (pc.WINDOWS and pc.is_junction(e.stat(follow_symlinks=False))):
                    rel = _rel_inside(root_real, os.path.realpath(e.path))
                    if rel is not None:
                        out.append({"from": e.path, "to": rel})
                elif level < INBOUND_DEPTH and e.is_dir(follow_symlinks=False):
                    if e.name in pc.SKIP_DIR_NAMES or _same(e.path, root_real):
                        continue
                    walk(e.path, level + 1)
            except OSError:
                continue

    walk(parent, 1)
    if budget[0] < 0:
        warnings.append("inbound: stopped after %d entries under %s; links beyond that "
                        "were not checked" % (INBOUND_MAX_ENTRIES, parent))
    return out


def _strings(node, out):
    if isinstance(node, str):
        out.append(node)
    elif isinstance(node, dict):
        for k, v in node.items():
            _strings(k, out)
            _strings(v, out)
    elif isinstance(node, (list, tuple)):
        for v in node:
            _strings(v, out)


_PATH_END_RE = re.compile(r"[\"'<>\r\n\t\0]")


def _project_paths(text, roots):
    """Relpaths ("." = the project itself) that ``text`` refers to through an
    absolute path below one of ``roots``."""
    found = []
    hay = text
    if pc.WINDOWS:
        text = re.sub(r"\\+", "/", text)
        roots = [pc.posix(r) for r in roots]
        for r in roots:                 # /d/folder, as Git Bash writes D:\folder
            if r[1:2] == ":":
                text = re.sub(r"(?<![\w:/])" + re.escape("/" + r[0] + r[2:]),
                              lambda m, r=r: r, text, flags=re.I)
        hay = text.lower() if len(text.lower()) == len(text) else text
    for base in roots:
        start = 0
        while True:
            i = hay.find(base.lower() if pc.WINDOWS else base, start)
            if i == -1:
                break
            j = i + len(base)
            start = j
            if j < len(text) and text[j] != "/" and (text[j].isalnum() or text[j] in "_-."):
                continue                       # a sibling folder with a longer name
            tail = ""
            if text[j:j + 1] == "/":
                m = _PATH_END_RE.search(text, j)
                tail = text[j + 1:m.start() if m else len(text)]
            rel = "."
            # the path may be followed by other words: keep the longest part that exists
            cuts = [len(tail)] + [m.start() for m in re.finditer(r"\s", tail)][::-1]
            for cut in cuts:
                cand = tail[:cut].rstrip(" ,;:)]}").strip("/")
                if not cand:
                    continue
                full = pc.posix(os.path.normpath(os.path.join(base, cand)))
                if full.startswith(base.rstrip("/") + "/") and os.path.lexists(full):
                    rel = full[len(base.rstrip("/")) + 1:].replace(os.sep, "/")
                    break
            found.append(rel)
    return found


def _external_refs(root, globs, warnings):
    """Inbound entries from the files matched by ``external_ref_globs``: a
    matched symlink that points into the project, or a file whose text holds
    an absolute path below the project."""
    root_real = os.path.realpath(root)
    roots = [root]
    if root_real != root:
        roots.append(root_real)
    out = []
    for pattern in globs:
        if not isinstance(pattern, str) or not pattern.strip():
            continue
        try:
            matches = sorted(glob_mod.glob(os.path.expanduser(pattern), recursive=True))
        except (OSError, re.error, ValueError):
            warnings.append("external_ref_globs: cannot expand %r" % pattern)
            continue
        for path in matches:
            path = os.path.abspath(path)
            if os.path.islink(path):
                rel = _rel_inside(root_real, os.path.realpath(path))
                if rel is not None:
                    out.append({"from": path, "to": rel})
                continue
            if _rel_inside(root_real, os.path.realpath(path)) is not None:
                continue                       # a file of the project itself
            if not os.path.isfile(path) or pc.is_credential(
                    pc.posix(os.path.splitdrive(path)[1]).lstrip("/"), ""):
                continue
            try:
                if os.path.getsize(path) > EXTERNAL_FILE_MAX_BYTES:
                    continue
                with open(path, "rb") as f:
                    data = f.read()
            except OSError:
                continue
            texts = []
            parsed = None
            try:
                if data.startswith(b"bplist") or path.lower().endswith(".plist"):
                    parsed = plistlib.loads(data)
                elif path.lower().endswith(".json"):
                    parsed = json.loads(data.decode("utf-8-sig"))
            except Exception:                  # not what the extension promised
                parsed = None
            if parsed is not None:
                _strings(parsed, texts)
            else:
                texts.append(data.decode("utf-8", "replace"))
            for text in texts:
                for rel in _project_paths(text, roots):
                    out.append({"from": path, "to": rel})
    return out


def find_inbound(root, config=None, external_ref_globs=None, warnings=None):
    """References into the project from outside it, as a sorted list of
    ``{"from": absolute path, "to": relpath inside the project}`` ("." is the
    project folder itself).

    Two sources: symlinks under the project's parent directory, down to
    ``INBOUND_DEPTH`` levels and not entering the project; and the files
    matched by ``external_ref_globs`` (default: the ``external_ref_globs``
    setting; "~" is expanded).
    """
    root = os.path.abspath(str(root))
    if warnings is None:
        warnings = []
    if external_ref_globs is None:
        if config is None:
            config = pc.load_config(root)
        external_ref_globs = config.get("external_ref_globs") or []
    items = _links_under_parent(os.path.realpath(root), warnings)
    items.extend(_external_refs(root, external_ref_globs, warnings))
    seen = set()
    out = []
    for it in sorted(items, key=lambda d: (d["from"], d["to"])):
        key = (it["from"], it["to"])
        if key not in seen:
            seen.add(key)
            out.append(it)
    return out


# ------------------------------------------------------------------ related

RELATED_MAX_DEPTH = 3


def _item_rel(root, path):
    """The item ``--related`` names: its relpath inside ``root``, spelled as on
    disk. Raises ValueError when it lies outside the project (a link may not
    lead out of it), is missing, or is the project folder itself."""
    raw = str(path)
    full = (raw if os.path.isabs(raw) else os.path.join(root, raw)).rstrip(
        "/\\" if pc.WINDOWS else "/") or os.sep
    if not pc.inside_root(root, full):
        raise ValueError("is not inside the project, or is a link leading out of it: %s" % raw)
    if not os.path.lexists(full):
        raise ValueError("does not exist: %s" % raw)
    if os.path.islink(full):
        rel = pc.rel_of(root, full)
    else:
        rel = pc.rel_of(root, os.path.normpath(full))
    if not rel:
        raise ValueError("is the project folder itself: %s" % raw)
    return pc._on_disk_name(root, rel) or pc.norm_rel(rel)


class _Relations(object):
    """The project as a graph of references, read once.

    A reference is what pa_apply would rewrite after a move: the ``spans`` it
    cuts from one line (inline code, links, imports and tree leaves in
    markdown; quoted strings and LaTeX arguments in other text files), kept
    when it names something that exists. Nothing else is an edge here either.
    ``edges``: (file, line, token) -> the path it names. ``fenced``: the same
    inside a fenced code block, which names a path but is never rewritten, so
    it is only reported.

    Never read: credential-like files, what a scan skips, files inside a
    nested repository. Symlinks are neither read nor entered.
    """

    def __init__(self, root, config, rule_files):
        import pa_apply as pa       # only --related needs the executor's token rules
        self.pa = pa
        self.root = root
        self.sc = _Scanner(root, config, list(rule_files or ()))
        for rule in self.sc.rules:
            self.sc._collect(rule)  # the pa:units and pa:memory tables
        self.prefixes = pc.root_prefixes(root)
        self.edges = []
        self.fenced = []
        self.twins = {}
        self._spelled = {}           # candidate path -> its spelling on disk (None: no such path)
        self.blob = ""              # every text file, one after the other
        self.line_starts, self.line_file, self.line_no = array("q"), array("i"), array("i")
        self.files = []
        self._build()

    def _readable(self, rel):
        return not self.sc._is_cred(rel) and not self.sc.disk.in_repo(rel)

    def _build(self):
        sc = self.sc
        sizes = {}
        for e in sc.disk.entries:
            if e.kind == "file" and e.size and self._readable(e.rel):
                sizes.setdefault(e.size, []).append(e.rel)
        for e in sc.disk.entries:
            if e.kind != "file" or not self._readable(e.rel):
                continue
            try:
                with open(os.path.join(self.root, e.rel), "rb") as f:
                    raw = f.read()
            except OSError:
                continue
            if len(raw) == e.size and len(sizes.get(e.size, ())) > 1:
                self.twins.setdefault(hashlib.sha1(raw).hexdigest(), []).append(e.rel)
            if not self.pa.is_certainly_text(e.rel, raw):
                continue
            text = pc.nfc(self.pa.decode_text(raw)[0])
            self._file_edges(e.rel, text)
            base, index, n = len(self.blob), len(self.files), 0
            self.files.append(e.rel)
            self.blob += text
            for lm in self.pa._LINE_RE.finditer(text):
                if lm.start() == len(text) and not lm.group(0):
                    break
                n += 1
                self.line_starts.append(base + lm.start())
                self.line_file.append(index)
                self.line_no.append(n)
        self.by_tgt = sorted(self.edges, key=lambda e: (e["tgt"], e["src"], e["line"]))
        self.by_src = sorted(self.edges, key=lambda e: (e["src"], e["tgt"], e["line"]))
        self.tgt_keys = [e["tgt"] for e in self.by_tgt]
        self.src_keys = [e["src"] for e in self.by_src]

    def _file_edges(self, rel, text):
        pa = self.pa
        ext = os.path.splitext(rel)[1].lower()
        is_md = ext in pa.MARKDOWN_EXTS
        is_latex = ext in pa.LATEX_FILES
        tree_lines = pa.Engine._rule_line_context(text)[1] if is_md else {}
        in_fence = set()
        for start, body in _fenced_blocks(_split_lines(text)):
            in_fence.update(range(start + 2, start + 2 + len(body)))
        n = 0
        for lm in pa._LINE_RE.finditer(text):
            if lm.start() == len(text) and not lm.group(0):
                break
            n += 1
            line = lm.group(1)
            if not line:
                continue
            if is_md and n in tree_lines:
                span = pa.Engine._tree_leaf_span(line)
                tpath = tree_lines[n].rstrip("/")
                if span and self._existing(tpath):
                    hit = {"src": rel, "line": n, "tok": line[span[0]:span[1]], "kind": "tree",
                           "tgt": self._existing(tpath)}
                    self.edges.append(hit)
                continue
            hits, _taken = self._refs(rel, line, is_md, is_latex)
            for s, e, raw, kind, tgt in hits:
                hit = {"src": rel, "line": n, "tok": raw, "kind": kind, "tgt": tgt}
                (self.fenced if n in in_fence else self.edges).append(hit)

    def _refs(self, rel, line, is_md, is_latex):
        """Resolved reference spans of one line: ``(hits, taken)``. Longest
        span first; a span overlapping an earlier hit is not looked at."""
        hits, taken, tried = [], [], set()
        for s, e, kind, _angle in sorted(self.pa.spans(line, is_md, is_latex),
                                         key=lambda c: (c[0] - c[1], c[0])):
            if (s, e) in tried or any(s < b and a < e for a, b in taken):
                continue
            tried.add((s, e))
            raw = line[s:e]
            tgt = self._target(_parent(rel), raw, kind)
            if tgt is None:
                continue
            taken.append((s, e))
            hits.append((s, e, raw, kind, tgt))
        return hits, taken

    def _existing(self, cand):
        """``cand`` spelled as on disk (a case-insensitive disk answers to any
        spelling), or None: missing, skipped, or reached through a link that
        leaves the project."""
        if not cand or pc.is_skipped(cand, self.sc.st_rel):
            return None
        if cand in self._spelled:
            return self._spelled[cand]
        hit = None
        if self.sc.disk.exists(cand) and pc.inside_root(self.root, cand):
            hit = pc._on_disk_name(self.root, cand) or cand
        self._spelled[cand] = hit
        return hit

    def _target(self, d, raw, kind):
        """The path a token names, or None. Read as dead-pointer reads a
        token: a link, an import, a LaTeX argument or a name in plain prose is
        relative to the file that holds it and then to the project root, any
        other token the other way round; last as the tail of exactly one
        existing path."""
        tok = raw
        if kind == "link" and "%" in tok:
            try:
                tok = unquote(raw, errors="strict")
            except (UnicodeDecodeError, ValueError):
                return None
        if pc.WINDOWS:
            tok = re.sub(r"\\+", "/", tok)
        if (not tok or len(tok) > 400 or "\0" in tok or "\\" in tok or "://" in tok
                or tok[0] == "~"):
            return None
        if pc.is_absolute(tok):
            for pre in self.prefixes:
                if pc.has_prefix(tok, pre):
                    return self._existing(pc.norm_rel(tok[len(pre):]))
            return None
        core = tok.rstrip("/")
        comps = [c for c in core.split("/") if c not in ("", ".")]
        if not comps or all(c == ".." for c in comps):
            return None
        named = False
        for c in comps:
            if c != "..":
                named = True
            elif named:
                return None           # ".." only leads a path
        linkish = kind in self.pa.LINKISH or kind == "bare"
        for base in ((d, "") if linkish else ("", d)):
            hit = self._existing(pc.join_rel(base, core))
            if hit:
                return hit
        tail = pc.join_rel("", re.sub(r"^(?:\.\./)+", "", core))
        if not tail:
            return None
        parts = [self.sc.fold(p) for p in tail.split("/")]
        if len(parts) == 1 and not self.pa._extlike(parts[0]):
            return None
        hits = [have for have in self.sc.disk._by_tail.get(parts[-1], ())
                if len(have) >= len(parts) and have[len(have) - len(parts):] == parts]
        if len(hits) != 1:
            return None
        return self._existing("/".join(hits[0]))

    def _dir(self, path):
        return self.sc.disk.kind.get(path) == "dir"

    def _range(self, keys, node):
        """Edges whose key is ``node`` or, for a folder, anything inside it."""
        if self._dir(node):
            return bisect_left(keys, node), bisect_left(keys, node + "0")
        return bisect_left(keys, node), bisect_right(keys, node)

    def _to(self, node):
        a, b = self._range(self.tgt_keys, node)
        return self.by_tgt[a:b]

    def _from(self, node):
        a, b = self._range(self.src_keys, node)
        return self.by_src[a:b]

    def _unconfirmed(self, item):
        """Bare file names in plain prose (or a quoted sentence) that name
        the item, or for a folder one of the things directly inside it. Never
        an edge: they are what a move would only report."""
        names = [(item.rsplit("/", 1)[-1], self._dir(item))]
        if self._dir(item):
            names += [(e.rel.rsplit("/", 1)[-1], e.kind == "dir")
                      for e in self.sc.disk.children.get(item, ())]
        needles = set()              # a file name with an extension, a folder name with its slash
        for n, is_dir in names:
            if self.pa._extlike(n):
                needles.add(pc.nfc(n))
            if is_dir:
                needles.add(pc.nfc(n) + "/")
        out, done = [], set()
        for needle in sorted(needles):
            start = 0
            while True:
                i = self.blob.find(needle, start)
                if i == -1:
                    break
                start = i + len(needle)
                li = bisect_right(self.line_starts, i) - 1
                key = (self.line_file[li], self.line_no[li])
                if key in done or _under(self.files[key[0]], item):
                    continue           # the item does not name itself
                done.add(key)
                out.extend(self._bare(self.files[key[0]], key[1], li, item, needle))
        out.sort(key=lambda m: (m["from"], m["line"], m["text"]))
        return out

    def _bare(self, rel, n, li, item, needle):
        pa = self.pa
        end = self.line_starts[li + 1] if li + 1 < len(self.line_starts) else len(self.blob)
        line = self.blob[self.line_starts[li]:end].rstrip("\r\n")
        if needle not in line:
            return []                # the needle crossed a line end
        ext = os.path.splitext(rel)[1].lower()
        is_md, is_latex = ext in pa.MARKDOWN_EXTS, ext in pa.LATEX_FILES
        _hits, taken = self._refs(rel, line, is_md, is_latex)
        out = []
        for s, e, _, _ in sorted(pa.bare_spans(line), key=lambda c: (c[0] - c[1], c[0])):
            if any(s < b and a < e for a, b in taken):
                continue
            raw = line[s:e]
            tgt = self._target(_parent(rel), raw, "bare")
            named = tgt is not None and (tgt == item or _under(tgt, item))
            if not named and not self._dir(item) and tgt is None:
                # the bare name of the item itself, where nothing resolves it
                named = (pc.nfc(raw.rstrip("/")) == pc.nfc(item.rsplit("/", 1)[-1])
                         and pa._extlike(raw))
            if named:
                taken.append((s, e))
                out.append({"from": rel, "line": n, "text": raw})
        return out

    def _listed_by(self, item):
        """Status files that name the item, or for a folder anything in it."""
        sc = self.sc
        files = []
        for row in sc.memory:
            if row["kind"] == "status" and row["path"] not in files:
                files.append(row["path"])
        for u in sorted(sc.units):
            status = sc.units[u]["status"]
            if status and status not in files:
                files.append(status)
        if not files:                # no memory table names one: the root STATUS.md stands in
            root_status = pc._on_disk_name(self.root, ROOT_STATUS_FILE)
            if root_status:
                files.append(root_status)
        out = []
        want = sc.fold(item)
        for rel in files:
            links = sc._status_links(rel)
            if links is None:
                continue
            text, targets = links
            folder = self._dir(item)
            # a status file that merely lies in the folder does not list it
            listed = want in targets or _names_path(text, want, folder)
            listed = listed or any(e["src"] == rel for e in self._to(item))
            if listed:
                out.append(rel)
        return out

    def report(self, item, depth):
        sc = self.sc
        folder = self._dir(item)
        incoming, outgoing = [], []
        for e in self._to(item):
            if _under(e["src"], item):
                continue
            rec = {"from": e["src"], "line": e["line"], "token": e["tok"], "kind": e["kind"]}
            if folder:
                rec["names"] = e["tgt"]
            incoming.append(rec)
        for e in self._from(item):
            if _under(e["tgt"], item):
                continue
            rec = {"to": e["tgt"], "line": e["line"], "token": e["tok"], "kind": e["kind"]}
            if folder:
                rec["from"] = e["src"]
            outgoing.append(rec)
        incoming.sort(key=lambda r: (r["from"], r["line"], r["token"]))
        outgoing.sort(key=lambda r: (r.get("from", ""), r["line"], r["to"]))
        name = item.rsplit("/", 1)[-1]
        units = [sc.units[u]["id"] for u in sorted(sc.units) if carries_unit(name, sc.units[u]["id"])]
        same, done = [], set()
        members = ([item] if not folder else
                   sorted(e.rel for e in sc.disk.entries if e.kind == "file" and _under(e.rel, item)))
        for member in members:
            for group in self.twins.values():
                if member not in group:
                    continue
                for other in group:
                    if _under(other, item) or (member, other) in done:
                        continue
                    done.add((member, other))
                    same.append({"path": other, "of": member} if folder else {"path": other})
        unconfirmed = self._unconfirmed(item)
        for e in self.fenced:         # named in a code block: reported by a move, never rewritten
            if e["tgt"] == item or _under(e["tgt"], item):
                unconfirmed.append({"from": e["src"], "line": e["line"], "text": e["tok"]})
        unconfirmed.sort(key=lambda m: (m["from"], m["line"], m["text"]))
        seen = set([item])
        queue = [(item, 0)]
        reached = []
        for node, at in queue:         # breadth first: the loop appends to what it walks
            if at >= depth:
                continue
            steps = [("incoming", e["src"], e) for e in sorted(
                self._to(node), key=lambda e: (e["src"], e["line"]))]
            steps += [("outgoing", e["tgt"], e) for e in sorted(
                self._from(node), key=lambda e: (e["src"], e["line"]))]
            for direction, other, e in steps:
                # what lies inside a folder is not reached past it: a reference
                # to it is a reference to the folder
                if other in seen or _under(other, node) or _under(other, item):
                    continue
                seen.add(other)
                reached.append({"path": other, "depth": at + 1, "direction": direction,
                                "from": node, "file": e["src"], "line": e["line"],
                                "token": e["tok"], "kind": e["kind"]})
                queue.append((other, at + 1))
        return {"root": self.root, "item": item, "kind": "dir" if folder else "file",
                "depth": depth, "incoming": incoming, "outgoing": outgoing, "units": units,
                "status_files": self._listed_by(item), "same_content": same,
                "unconfirmed": unconfirmed, "reached": reached,
                "warnings": list(sc.warnings)}


def related(root, path, depth=1, rule_files=(), config=None):
    """What is connected to ``path`` inside the project at ``root``, as the
    dict scan-and-markers.md describes under "--related": "incoming",
    "outgoing", "units", "status_files", "same_content", "unconfirmed",
    "reached" (every item within ``depth`` steps, each once, with the edge it
    was reached by) and "warnings".

    Read-only. Raises ValueError for a path outside the project, a missing
    one, or a depth outside 1..RELATED_MAX_DEPTH; pa_common.ConfigError for a
    bad config.json; NotADirectoryError when ``root`` is not a directory.
    """
    root = os.path.abspath(str(root))
    if not os.path.isdir(root):
        raise NotADirectoryError("not a directory: %s" % root)
    if not isinstance(depth, int) or isinstance(depth, bool) or not 1 <= depth <= RELATED_MAX_DEPTH:
        raise ValueError("--depth must be 1 to %d" % RELATED_MAX_DEPTH)
    if config is None:
        config = pc.load_config(root)
    gone = None
    try:
        item = _item_rel(root, path)
    except ValueError as e:
        # a path of before: this tool may have moved it
        rel = pc.norm_rel(str(path)) if not os.path.isabs(str(path)) else pc.rel_of(
            root, os.path.normpath(str(path)))
        now = pc.moved_to(pc.state_dir(root, config), rel) if rel else None
        if not now:
            raise
        gone = "%s was moved to %s" % (rel, now)
        if not os.path.lexists(os.path.join(root, now)):
            raise ValueError("%s, and is no longer there" % gone)
        item = _item_rel(root, now)
        if "exist" not in str(e):
            raise
    res = _Relations(root, config, rule_files).report(item, depth)
    if gone:
        res["moved"] = gone
    return res


def _related_text(res):
    """The --related report as plain text."""
    out = [res["moved"]] if res.get("moved") else []
    out.append("%s — %s" % (res["item"], "folder" if res["kind"] == "dir" else "file"))
    inc = res["incoming"]
    out.append("Incoming (%d)" % len(inc))
    for r in inc:
        out.append("  %s:%d  %s  %s%s" % (r["from"], r["line"], r["kind"], r["token"],
                                          "  (names %s)" % r["names"] if "names" in r else ""))
    outs = res["outgoing"]
    out.append("Outgoing (%d)" % len(outs))
    for r in outs:
        out.append("  %s:%d  %s  %s -> %s" % (r.get("from", res["item"]), r["line"], r["kind"],
                                              r["token"], r["to"]))
    out.append("Units (%d): %s" % (len(res["units"]), ", ".join(res["units"]) or "none"))
    out.append("Status files (%d)" % len(res["status_files"]))
    out.extend("  " + p for p in res["status_files"])
    same = res["same_content"]
    out.append("Same content (%d)" % len(same))
    for r in same:
        out.append("  %s%s" % (r["path"], "  (same bytes as %s)" % r["of"] if "of" in r else ""))
    unc = res["unconfirmed"]
    out.append("Unconfirmed (%d)" % len(unc))
    out.extend("  %s:%d  %s" % (r["from"], r["line"], r["text"]) for r in unc)
    further = [r for r in res["reached"] if r["depth"] > 1]
    if res["depth"] > 1:
        out.append("Further, depth 2 to %d (%d)" % (res["depth"], len(further)))
        out.extend("  %d  %s  %s from %s: %s:%d  %s  %s"
                   % (r["depth"], r["path"], r["direction"], r["from"], r["file"], r["line"],
                      r["kind"], r["token"]) for r in further)
    return "\n".join(out) + "\n"


def _write_out(text):
    """Print text as UTF-8 whatever the locale of the terminal is."""
    data = text.encode("utf-8")
    raw = getattr(sys.stdout, "buffer", None)
    if raw is None:
        sys.stdout.write(text)
    else:
        sys.stdout.flush()
        raw.write(data)
        raw.flush()


# --------------------------------------------------------------------- scan

def scan(root, rule_files=(), config=None, external_ref_globs=None, inbound=True):
    """Scan the project at ``root`` and return the dict described in
    scan-and-markers.md ("root", "fingerprint", "rule_files", "entries",
    "findings", "symlinks", "inbound") plus "warnings".

    rule_files          extra rule files (relpaths), as with --rule-file
    config              result of ``pa_common.load_config``; loaded when None
    external_ref_globs  overrides the setting of the same name
    inbound=False       skip the search outside the project ("inbound": [])

    Read-only. Raises ``pa_common.ConfigError`` for a bad config.json and
    ``NotADirectoryError`` when ``root`` is not a directory.
    """
    root = os.path.abspath(str(root))
    if not os.path.isdir(root):
        raise NotADirectoryError("not a directory: %s" % root)
    if config is None:
        config = pc.load_config(root)
    scanner = _Scanner(root, config, list(rule_files or ()))
    rules, entries, findings, symlinks = scanner.run()
    refs = []
    if inbound:
        refs = find_inbound(root, config, external_ref_globs, scanner.warnings)
    return {
        "root": root,
        "fingerprint": pc.fingerprint(root, config),
        "rule_files": rules,
        "entries": entries,
        "findings": findings,
        "symlinks": symlinks,
        "inbound": refs,
        "warnings": scanner.warnings,
    }


def _json_bytes(obj):
    try:
        return (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    except UnicodeEncodeError:            # a file name that is not valid UTF-8
        return (json.dumps(obj, ensure_ascii=True, indent=2) + "\n").encode("ascii")


def _emit(obj):
    """Print JSON as UTF-8 whatever the locale of the terminal is."""
    data = _json_bytes(obj)
    raw = getattr(sys.stdout, "buffer", None)
    if raw is None:
        sys.stdout.write(data.decode("utf-8"))
    else:
        sys.stdout.flush()
        raw.write(data)
        raw.flush()


def _write_file(path, data):
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = "%s.pa-tmp-%d" % (path, os.getpid())
    try:
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="pa_scan.py",
        description="Read-only scan of one project folder: rule files against the disk. "
                    "Prints JSON (rule files, top-level entries, findings, symlinks, "
                    "inbound references, fingerprint). Changes nothing in the project.")
    ap.add_argument("--root", required=True, help="project folder")
    ap.add_argument("--rule-file", action="append", default=[], metavar="REL",
                    help="also treat this file (path relative to the project) as a rule "
                         "file; may be repeated")
    ap.add_argument("--json", nargs="?", default=None, const=True, metavar="OUT",
                    help="write the full result to this file and print only a summary; with "
                         "--related and no file name, print the result as JSON instead of text")
    ap.add_argument("--related", metavar="PATH",
                    help="instead of a scan: what is connected to this file or folder inside the "
                         "project (incoming and outgoing references, units, same content), as text")
    ap.add_argument("--depth", type=int, default=1, metavar="N",
                    help="with --related: follow references this many steps, at most %d"
                         % RELATED_MAX_DEPTH)
    ap.add_argument("--fingerprint-only", action="store_true",
                    help="print the fingerprint and nothing else")
    ap.add_argument("--external-ref-glob", action="append", default=None, metavar="GLOB",
                    help="search these files outside the project for references into it, "
                         "instead of the external_ref_globs setting; may be repeated")
    ap.add_argument("--no-inbound", action="store_true",
                    help="do not look outside the project for references into it")
    args = ap.parse_args(argv)
    if not os.path.isdir(args.root):
        sys.stderr.write("not a directory: %s\n" % args.root)
        return 2
    if args.json is True and args.related is None:
        ap.error("argument --json: expected one argument")
    try:
        if args.related is not None:
            if args.fingerprint_only:
                sys.stderr.write("--fingerprint-only cannot be combined with --related\n")
                return 2
            result = related(args.root, args.related, args.depth, args.rule_file)
        elif args.fingerprint_only:
            print(pc.fingerprint(os.path.abspath(args.root)))
            return 0
        else:
            result = scan(args.root, args.rule_file, external_ref_globs=args.external_ref_glob,
                          inbound=not args.no_inbound)
    except pc.ConfigError as e:
        sys.stderr.write("%s\n" % e)
        return 4
    except ValueError as e:
        if args.related is None:      # a scan never raises one; keep its traceback
            raise
        sys.stderr.write("--related: %s\n" % e)
        return 2
    if args.related is not None:
        if args.json is True:
            _emit(result)
            return 0
        out = None if args.json is None else os.path.abspath(args.json)
        if out is None:
            _write_out(_related_text(result))
            return 0
        try:
            _write_file(out, _json_bytes(result))
        except OSError as e:
            sys.stderr.write("cannot write %s: %s\n" % (out, e))
            return 2
        _emit({"root": result["root"], "item": result["item"], "depth": result["depth"],
               "json": out, "incoming": len(result["incoming"]),
               "outgoing": len(result["outgoing"]), "unconfirmed": len(result["unconfirmed"]),
               "reached": len(result["reached"]), "warnings": result["warnings"]})
        return 0
    if args.json:
        out = os.path.abspath(args.json)
        try:
            _write_file(out, _json_bytes(result))
        except OSError as e:
            sys.stderr.write("cannot write %s: %s\n" % (out, e))
            return 2
        counts = {}
        for f in result["findings"]:
            counts[f["type"]] = counts.get(f["type"], 0) + 1
        _emit({"root": result["root"], "fingerprint": result["fingerprint"], "json": out,
               "rule_files": len(result["rule_files"]), "findings": len(result["findings"]),
               "by_type": counts, "inbound": len(result["inbound"]),
               "warnings": result["warnings"]})
    else:
        _emit(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
