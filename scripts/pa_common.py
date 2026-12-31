#!/usr/bin/env python3
"""Shared helpers for the project-architect scripts.

Standard library only, Python 3.9+, macOS and Linux. Nothing here calls a
model. The only things this module ever removes are its own temporary files
and the run lock.

Conventions used by every function:

- ``root`` is the project folder (str or Path).
- A *relpath* is a POSIX path relative to ``root`` ("notes/a b.md"), never
  starting with "/" or "./". Names are returned exactly as stored on disk.
- ``config`` is the dict returned by ``load_config``. Wherever it is optional,
  ``None`` means "call ``load_config(root)``".
- Line numbers are 1-based.

Sections: constants, paths, config and state, names (skip / credential),
redaction, text I/O, JSON / hashing / run ids / lock, globs, walking,
markdown (markers, tokens), rule files, command line.
"""
import argparse
import copy
import hashlib
import json
import os
import re
import shlex
import shutil
import socket
import stat as stat_mod
import sys
import time
import unicodedata
from collections import namedtuple
from pathlib import Path
from urllib.parse import unquote
try:
    import fcntl
except ImportError:
    fcntl = None
    import msvcrt

# ------------------------------------------------------------------ windows

WINDOWS = os.name == "nt"
PYTHON = "python" if WINDOWS else "python3"      # in the commands shown to the user
NO_WINDOW = 0x08000000 if WINDOWS else 0         # CREATE_NO_WINDOW: no console pops up

if WINDOWS:                             # else file names come out in the console's code page
    for _stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            _stream.reconfigure(encoding="utf-8")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(newline="\n")


def posix(text):
    """``text`` with "/" for every backslash on Windows; unchanged elsewhere."""
    return text.replace("\\", "/") if WINDOWS else text


def is_absolute(text):
    return text.startswith("/") or (WINDOWS and re.match(r"[A-Za-z]:/", text) is not None)


def root_prefixes(root):
    """What an absolute path into the project begins with, each ending in "/".
    On Windows also the ``/d/folder/`` form of Git Bash."""
    out = set(posix(p).rstrip("/") + "/" for p in (str(root), os.path.realpath(str(root))))
    if WINDOWS:
        out.update(["/" + p[0].lower() + p[2:] for p in out if p[1:2] == ":"])
    return sorted(out)


def has_prefix(text, pre):
    """``text`` begins with ``pre``; Windows ignores case."""
    return text.startswith(pre) or (WINDOWS and text[:len(pre)].casefold() == pre.casefold())


def is_junction(st):
    """A directory junction: Windows' link that needs no privilege. Treated as a symlink."""
    return getattr(st, "st_reparse_tag", 0) == 0xA0000003


def read_link(path):
    text = os.readlink(path)
    if WINDOWS:
        text = posix(text[4:] if text.startswith("\\\\?\\") else text)
    return text


_WIN_ENV_RE = re.compile(r"(?:%(?=\w+%)|!(?=\w+![\\/\"'])|\$\{env:(?=\w+\})|\$env:(?=\w))"
                         r"(?!(?:TEMP|TMP|HOME|USERPROFILE|APPDATA|LOCALAPPDATA|PROGRAMFILES|PROGRAMDATA|PROGRAMW6432|"
                         r"COMMONPROGRAMFILES|ALLUSERSPROFILE|PUBLIC|HOMEPATH|SYSTEMROOT|SYSTEMDRIVE|WINDIR)\b)"
                         r"([A-Za-z_]\w*)[%!}]?", re.I)
_WIN_HERE_RE = re.compile(r"(?:%~dp0|\$PSScriptRoot\b|\$\{PSScriptRoot\})[\\/]*(\.\.(?=[\\/]))?", re.I)


def command_line(line):
    """A line of a script or a hook, with Windows spellings turned into the ones
    the checks know: ``%~dp0x`` -> ``./x``; ``%ROOT%``, ``!ROOT!`` and ``$env:ROOT`` ->
    ``$ROOT``; ``a\\b`` -> ``a/b``. A backslash before a quote stays: it escapes it.
    Unchanged elsewhere."""
    if not WINDOWS:
        return line
    line = _WIN_HERE_RE.sub(lambda m: m.group(1) or "./", line)
    # %DIR%tools\x: a folder kept in a variable often ends in a backslash already
    line = _WIN_ENV_RE.sub(lambda m: "$" + m.group(1) + (
        "/" if m.string[m.end():m.end() + 1].isalnum() else ""), line)
    return re.sub(r"\\+(?![\"'])", "/", line)


def split_command(raw):
    """``shlex.split``, except that a backslash is an ordinary character on Windows."""
    if not WINDOWS:
        return shlex.split(raw)
    lex = shlex.shlex(raw, posix=True, punctuation_chars=False)
    lex.whitespace_split, lex.commenters, lex.escape = True, "", ""
    return list(lex)


def find_program(cmd):
    """``cmd`` with the full path of its program. Windows would look in the current
    folder first, so a ``claude.cmd`` lying in the project would run; here only PATH
    counts. Raises FileNotFoundError. Unchanged elsewhere."""
    if not WINDOWS or os.path.dirname(cmd[0]):
        return list(cmd)
    exts = [e for e in os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(";") if e]
    if os.path.splitext(cmd[0])[1].lower() in [e.lower() for e in exts]:
        exts = [""]
    for folder in os.environ.get("PATH", "").split(os.pathsep):
        folder = folder.strip('"')
        for ext in exts if os.path.isabs(folder) else ():
            full = os.path.join(folder, cmd[0] + ext)
            if os.path.isfile(full):
                return [full] + list(cmd[1:])
    raise FileNotFoundError(2, "not found in PATH", cmd[0])


def replace_file(tmp, target):
    """``os.replace``; on Windows also over a read-only file, as it works elsewhere,
    and with some patience for a program that is just reading the target."""
    mode = None
    if WINDOWS and os.path.isfile(target) and not os.stat(target).st_mode & stat_mod.S_IWRITE:
        mode = os.stat(target).st_mode
        os.chmod(target, 0o600)
    try:
        for tries_left in range(10 if WINDOWS else 0, -1, -1):
            try:
                return os.replace(tmp, target)
            except PermissionError:
                if not tries_left:
                    raise
                time.sleep(0.05)
    except BaseException:
        if mode is not None:
            os.chmod(target, mode)
        raise


def drop_temp(tmp):
    """Remove a temporary file of ours, if it is there."""
    try:
        if WINDOWS:
            os.chmod(tmp, 0o600)
        os.unlink(tmp)
    except OSError:
        pass


def rm_tree(path):
    """Remove a file, a link or a whole directory. Links are never followed."""
    if WINDOWS and is_junction(os.lstat(path)):
        os.rmdir(path)                  # the junction, not what it leads to
        return
    if os.path.islink(path) or not os.path.isdir(path):
        try:
            os.unlink(path)
        except PermissionError:
            if not WINDOWS:
                raise
            os.chmod(path, 0o600)       # Windows does not delete a read-only file
            os.unlink(path)
        return
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    for name in os.listdir(path):
        rm_tree(os.path.join(path, name))
    os.rmdir(path)


# ---------------------------------------------------------------- constants

DEFAULT_STATE_DIR = ".claude/project-architect"
CONFIG_NAME = "config.json"
STATE_DIR_ENV = "PA_STATE_DIR"

# Created by ensure_state. "lock" is created by acquire_lock only.
STATE_SUBDIRS = ("plans", "journal", "backups", "reports", "trash")
LOCK_NAME = "lock"
LOCK_STALE_SECONDS = 3 * 3600

DEFAULT_CONFIG = {
    "planner_cmd": ["claude", "-p", "--tools", "", "--strict-mcp-config",
                    "--settings", '{"disableAllHooks":true}'],
    "planner_timeout": 900,
    "session_digest_cmd": None,
    "sessions_dir": None,
    "stale_days": 3,
    "kept_days": 30,
    "quiet_minutes": 10,
    "max_moves": 200,
    # dated lines a status file may hold (status-history); length limit of a
    # decisions, log or annoyances file (record-long)
    "status_dated_lines": 8,
    "record_max_lines": 300,
    # folder levels below the root a file may sit at (too-deep; 0 = off), and
    # globs whose inside is never judged for depth (each still counts as one item)
    "max_depth": 3,
    "depth_exempt": [],
    # globs whose name and inside the name checks never judge (unclear-name and the rest)
    "name_exempt": [],
    "keep_runs": 30,
    # Scheduler and agent settings files; "~" is expanded by the consumer.
    "external_ref_globs": [
        "~/Library/LaunchAgents/*.plist",
        "~/.config/systemd/user/*.service",
        "~/.config/systemd/user/*.timer",
        "~/.claude/settings.json",
    ],
    # Globs (project-relative) where nested rule files are not looked for.
    "rule_scan_exclude": [],
    "state_dir": DEFAULT_STATE_DIR,
}

# A path with any of these as a component is skipped everywhere.
SKIP_DIR_NAMES = frozenset([
    ".git", ".hg", ".svn",
    "node_modules", "__pycache__",
    ".venv", "venv", ".virtualenv", "virtualenv",
    # OS junk
    ".Trash", ".Trashes", ".Spotlight-V100", ".fseventsd", ".TemporaryItems",
    ".DocumentRevisions-V100", "__MACOSX", "$RECYCLE.BIN",
    "System Volume Information",
])
SKIP_FILE_NAMES = frozenset([
    ".DS_Store", ".localized", "Icon\r", "Thumbs.db", "ehthumbs.db", "desktop.ini",
])
SKIP_FILE_PREFIXES = ("._",)          # AppleDouble companions
# Repository data: skipped, and no pa:discard glob can make it visible.
VCS_DIR_NAMES = frozenset([".git", ".hg", ".svn"])
TMP_SUFFIX_RE = re.compile(r"\.pa-tmp-\d+$")   # left behind if a write is killed
VIRTUALENV_MARKER = "pyvenv.cfg"      # a directory holding this is a virtualenv

# Credential-like names (scan-and-markers.md). Matched case-insensitively against
# every path component. Two more rules live in is_credential: token,
# secret(s), credential(s) as whole words, and config.toml / config.json
# under a dot-directory.
CREDENTIAL_GLOBS = (
    ".env*", "*.key", "*.pem", "*.p12", "*.pfx", "*.keystore",
    "id_rsa*", "id_ed25519*", ".netrc", ".npmrc", ".pypirc", ".mcp.json",
    "*service-account*", "*sa-key*", "*-key.json", "*_key.json",
    "settings.local.json",
)
CREDENTIAL_DOTDIR_CONFIGS = ("config.toml", "config.json")

ENTRY_CANDIDATES = ("CLAUDE.md", ".claude/CLAUDE.md", "AGENTS.md", ".claude/AGENTS.md")
RULES_DIR = ".claude/rules"
MAX_IMPORT_DEPTH = 4

MARKERS = ("pa:tree", "pa:landing", "pa:memory", "pa:archive", "pa:protected",
           "pa:discard", "pa:authority", "pa:rules", "pa:units", "pa:shared", "pa:check")
ACTION_CLASSES = ("move-files", "move-dirs", "fix-rule-facts", "update-memory",
                  "archive-stale", "clear-inbox", "discard")
MEMORY_KINDS = ("status", "decisions", "facts", "people", "inbox", "log")

MAX_TEXT_BYTES = 3 * 1024 * 1024
# Settings that decide what a scan reports (status-history, record-long) and
# are therefore part of the fingerprint, although they live in config.json.
FINGERPRINT_CONFIG_KEYS = ("status_dated_lines", "record_max_lines", "max_depth", "depth_exempt",
                           "name_exempt", "kept_days")
REDACTED = "[redacted]"
RUN_ID_RE = re.compile(r"^\d{8}-\d{6}$")


class ConfigError(ValueError):
    """config.json is unreadable, malformed, or holds a value of the wrong type."""


# -------------------------------------------------------------------- paths

def nfc(s):
    """Return ``s`` in Unicode NFC form. Use it before comparing a name typed
    in a rule file with a name read from disk (macOS may store NFD)."""
    return unicodedata.normalize("NFC", s)


def norm_rel(path):
    """Clean a relative path taken from a plan or a rule file.

    Returns the POSIX relpath with "." and empty components removed and no
    trailing slash, or ``None`` when the path is not a safe project-relative
    path: not a string, empty, absolute, starting with "~", a Windows drive
    path, containing a NUL, containing a ".." component, or naming the root
    itself ("." or "./"). It never touches the disk; pair it with
    ``inside_root`` for the symlink check.
    """
    if not isinstance(path, str) or not path or "\0" in path:
        return None
    path = posix(path)
    if WINDOWS and ":" in path:         # a drive, or a second stream of a file
        return None
    if path.startswith("/") or path.startswith("~") or re.match(r"^[A-Za-z]:[\\/]", path):
        return None
    parts = [p for p in path.split("/") if p not in ("", ".")]
    if not parts or ".." in parts:
        return None
    return "/".join(parts)


def join_rel(base_dir, token):
    """Resolve ``token`` (a relative path as written in a file) against
    ``base_dir`` (relpath of the directory holding that file, "" for the root).

    ".." components are applied lexically. Returns the resulting relpath, or
    ``None`` if the token is absolute / "~" / empty, or the result leaves the
    root or is the root itself.
    """
    if not isinstance(token, str) or not token or "\0" in token:
        return None
    token = posix(token)
    if WINDOWS and re.match(r"[A-Za-z]:", token):
        return None
    if token.startswith("/") or token.startswith("~"):
        return None
    parts = [p for p in (base_dir or "").split("/") if p not in ("", ".")]
    for seg in token.split("/"):
        if seg in ("", "."):
            continue
        if seg == "..":
            if not parts:
                return None
            parts.pop()
        else:
            parts.append(seg)
    return "/".join(parts) if parts else None


def rel_of(root, path):
    """Relpath of an absolute (or root-relative) ``path`` under ``root``,
    computed lexically after ``os.path.abspath`` (symlinks are not resolved).
    Returns ``None`` when the path is the root itself or lies outside it."""
    root_abs = os.path.abspath(str(root))
    p = str(path)
    p_abs = os.path.abspath(p if os.path.isabs(p) else os.path.join(root_abs, p))
    if p_abs == root_abs:
        return None
    prefix = root_abs.rstrip(os.sep) + os.sep
    if not p_abs.startswith(prefix):
        return None
    return p_abs[len(prefix):].replace(os.sep, "/")


def inside_root(root, path, follow=True, allow_root=False):
    """True if ``path`` resolves to a location inside ``root``.

    ``path`` may be absolute or relative to ``root`` and need not exist: the
    deepest existing ancestor is resolved with ``realpath`` and the remaining
    components are appended, so a destination that is about to be created can
    be checked. A symlinked parent directory that leads out of the root makes
    the answer False, and so does any ".." that climbs out.

    follow=True (default): a final component that is a symlink is resolved
    too, so a link pointing outside the root is "outside". Use this before
    reading or writing content.
    follow=False: the final component is not resolved. Use this when the
    entry itself (for example a symlink being moved) is the subject.

    The root itself counts as inside only with allow_root=True.
    """
    root_real = os.path.realpath(str(root))
    p = str(path)
    if not p or "\0" in p:
        return False
    full = p if os.path.isabs(p) else os.path.join(str(root), p)
    if follow:
        real = os.path.realpath(full)
    else:
        full = os.path.normpath(full)
        parent, name = os.path.split(full)
        if not name:
            real = os.path.realpath(full)
        else:
            real = os.path.join(os.path.realpath(parent), name)
    if real == root_real:
        return bool(allow_root)
    return real.startswith(root_real.rstrip(os.sep) + os.sep)


def _real_rel(root, rel):
    """Relpath of the real file behind ``rel`` (symlinks resolved), or None if
    it is not an existing regular file inside the root."""
    full = os.path.join(str(root), rel)
    if not os.path.isfile(full):
        return None
    root_real = os.path.realpath(str(root))
    real = os.path.realpath(full)
    prefix = root_real.rstrip(os.sep) + os.sep
    if not real.startswith(prefix):
        return None
    return real[len(prefix):].replace(os.sep, "/")


def _on_disk_name(root, rel):
    """Spelling of ``rel`` as stored on disk (a case-insensitive file system
    answers to any spelling), or None if it does not exist."""
    cur = str(root)
    out = []
    for part in rel.split("/"):
        try:
            names = os.listdir(cur)
        except OSError:
            return None
        actual = None
        if part in names:
            actual = part
        elif os.path.lexists(os.path.join(cur, part)):
            want = nfc(part).casefold()
            for n in sorted(names):
                if nfc(n).casefold() == want:
                    actual = n
                    break
        if actual is None:
            return None
        out.append(actual)
        cur = os.path.join(cur, actual)
    return "/".join(out)


# --------------------------------------------------------- config and state

def _check_state_rel(value, where):
    rel = norm_rel(value) if isinstance(value, str) else None
    if rel is None:
        raise ConfigError("%s: state_dir must be a relative path inside the project, got %r"
                          % (where, value))
    if rel.split("/")[0].casefold() == ".git":
        raise ConfigError("%s: state_dir may not be inside .git" % where)
    return rel


def _read_config_file(path):
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except FileNotFoundError:
        return None
    except OSError as e:
        raise ConfigError("cannot read %s: %s" % (path, e))
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except (ValueError, UnicodeDecodeError) as e:
        raise ConfigError("malformed JSON in %s: %s" % (path, e))
    if not isinstance(data, dict):
        raise ConfigError("%s must hold a JSON object, found %s" % (path, type(data).__name__))
    return data


def _as_cmd(value, key, where, allow_none):
    if value is None and allow_none:
        return None
    if isinstance(value, str):
        try:
            value = split_command(value)
        except ValueError as e:
            raise ConfigError("%s: %s is not a parsable command: %s" % (where, key, e))
    if (not isinstance(value, list) or not value
            or not all(isinstance(x, str) for x in value)):
        raise ConfigError("%s: %s must be a non-empty list of strings (or one command string)"
                          % (where, key))
    return list(value)


def _validate_config(cfg, where):
    cfg["planner_cmd"] = _as_cmd(cfg["planner_cmd"], "planner_cmd", where, False)
    cfg["session_digest_cmd"] = _as_cmd(cfg["session_digest_cmd"], "session_digest_cmd",
                                        where, True)
    for key in ("planner_timeout", "stale_days", "kept_days", "quiet_minutes", "max_moves", "keep_runs",
                "status_dated_lines", "record_max_lines", "max_depth"):
        v = cfg[key]
        if isinstance(v, bool) or not isinstance(v, int) or v < 0:
            raise ConfigError("%s: %s must be a non-negative integer, got %r" % (where, key, v))
    if cfg["planner_timeout"] == 0:
        raise ConfigError("%s: planner_timeout must be at least 1 second" % where)
    v = cfg["sessions_dir"]
    if v is not None and (not isinstance(v, str) or not v):
        raise ConfigError("%s: sessions_dir must be a path string or null" % where)
    for key in ("external_ref_globs", "rule_scan_exclude", "depth_exempt", "name_exempt"):
        v = cfg[key]
        if v is None and key in ("rule_scan_exclude", "depth_exempt", "name_exempt"):
            cfg[key] = v = []
        if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
            raise ConfigError("%s: %s must be a list of strings" % (where, key))
    return cfg


def load_config(root):
    """Return the effective settings: ``DEFAULT_CONFIG`` overlaid with
    ``config.json`` from the state directory. Always a fresh dict; keys not in
    ``DEFAULT_CONFIG`` are passed through untouched.

    Where config.json is looked for:
    1. ``<root>/<start>/config.json`` where ``start`` is the environment
       variable ``PA_STATE_DIR`` if set, else ``DEFAULT_STATE_DIR``.
    2. If that file names a different ``state_dir``, state lives there, and
       ``<root>/<state_dir>/config.json`` (if present) is overlaid on top.
       Its own ``state_dir`` key is ignored: one redirect, no chains.

    The returned ``state_dir`` is a clean relpath. ``planner_cmd`` and
    ``session_digest_cmd`` are always lists of strings (a command written as
    one string is split shell-style); ``session_digest_cmd`` and
    ``sessions_dir`` are ``None`` when unset.

    Raises ``ConfigError`` (a ``ValueError``) naming the file when it is not
    valid JSON, not an object, or a known key has the wrong type; a missing
    file is not an error. Nothing is created or written.
    """
    root = str(root)
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    env = os.environ.get(STATE_DIR_ENV)
    start = _check_state_rel(env, "$" + STATE_DIR_ENV) if env else DEFAULT_STATE_DIR
    first_path = os.path.join(root, start, CONFIG_NAME)
    where = first_path
    first = _read_config_file(first_path)
    final = start
    if first is not None:
        cfg.update(first)
        if "state_dir" in first:
            final = _check_state_rel(first["state_dir"], first_path)
    if final != start:
        second_path = os.path.join(root, final, CONFIG_NAME)
        second = _read_config_file(second_path)
        if second is not None:
            second = dict(second)
            second.pop("state_dir", None)
            cfg.update(second)
            where = second_path
    cfg["state_dir"] = final
    return _validate_config(cfg, where)


def state_rel(root, config=None):
    """Relpath of the state directory (``config["state_dir"]``)."""
    if config is None:
        config = load_config(root)
    return _check_state_rel(config.get("state_dir", DEFAULT_STATE_DIR), "config")


def state_dir(root, config=None):
    """Absolute ``Path`` of the state directory. Does not create it."""
    return Path(str(root)) / state_rel(root, config)


def ensure_state(root, config=None):
    """Create the state directory and its sub-directories (``STATE_SUBDIRS``)
    if missing and return its ``Path``. Not for dry runs: a dry run must not
    change anything, the state directory included."""
    sd = state_dir(root, config)
    for sub in STATE_SUBDIRS:
        (sd / sub).mkdir(parents=True, exist_ok=True)
    return sd


# ------------------------------------------------------------------- names

_SKIP_DIRS_CF = frozenset(n.casefold() for n in SKIP_DIR_NAMES)
_SKIP_FILES_CF = frozenset(n.casefold() for n in SKIP_FILE_NAMES)


def _parts(relpath):
    return [p for p in str(relpath).replace(os.sep, "/").split("/") if p not in ("", ".")]


def _under(parts_cf, base_cf):
    return bool(base_cf) and parts_cf[:len(base_cf)] == base_cf


def is_skipped(relpath, state_rel=DEFAULT_STATE_DIR):
    """True if ``relpath`` is never scanned, listed, moved or edited:

    - it is the state directory (``state_rel``) or lies inside it;
    - any component is in ``SKIP_DIR_NAMES`` (.git, node_modules, __pycache__,
      virtualenv names, OS junk directories);
    - its last component is in ``SKIP_FILE_NAMES``, starts with "._", or is
      a temporary file of this tool (``<name>.pa-tmp-<pid>``).

    Names are compared case-insensitively. Pure name test, no disk access: a
    virtualenv with an unusual name is recognised by ``iter_entries`` from its
    ``pyvenv.cfg`` instead.

    One exception is made elsewhere, not here: a skipped item that a
    ``pa:discard`` glob lists can still be found (``iter_discard_listed``)
    and discarded, unless ``never_listed`` says no.
    """
    parts = _parts(relpath)
    if not parts:
        return False
    parts_cf = [nfc(p).casefold() for p in parts]
    if state_rel and _under(parts_cf, [nfc(p).casefold() for p in _parts(state_rel)]):
        return True
    if any(p in _SKIP_DIRS_CF for p in parts_cf):
        return True
    last = parts_cf[-1]
    return (last in _SKIP_FILES_CF or last.startswith(SKIP_FILE_PREFIXES)
            or bool(TMP_SUFFIX_RE.search(last)))


_VCS_DIRS_CF = frozenset(n.casefold() for n in VCS_DIR_NAMES)


def never_listed(relpath, state_rel=DEFAULT_STATE_DIR):
    """True for the skipped paths that stay invisible even when a
    ``pa:discard`` glob names them: the state directory and everything in it,
    repository data (any ``.git`` / ``.hg`` / ``.svn`` component), and this
    tool's own temporary files. Pure name test, case-insensitive."""
    parts = _parts(relpath)
    if not parts:
        return False
    parts_cf = [nfc(p).casefold() for p in parts]
    if state_rel and _under(parts_cf, [nfc(p).casefold() for p in _parts(state_rel)]):
        return True
    return (any(p in _VCS_DIRS_CF for p in parts_cf)
            or bool(TMP_SUFFIX_RE.search(parts_cf[-1])))


_TOKEN_WORD_RE = re.compile(r"(?<![a-z0-9])(?:token|secrets?|credentials?)(?![a-z0-9])")


def _glob_one_name(pattern):
    out = []
    for ch in pattern:
        out.append(".*" if ch == "*" else re.escape(ch))
    return "".join(out)


_CRED_NAME_RE = re.compile("^(?:%s)$" % "|".join(_glob_one_name(g) for g in CREDENTIAL_GLOBS),
                           re.S)


def is_credential(relpath, state_rel=DEFAULT_STATE_DIR):
    """True if ``relpath`` is credential-like: its content must never be read,
    moved, or put into a prompt or report.

    The name list is the one in scan-and-markers.md, tested case-insensitively
    against every path component (so a file inside a directory called
    ``secrets/`` counts too):

    - ``CREDENTIAL_GLOBS``: .env*, *.key, *.pem, *.p12, *.pfx, *.keystore,
      id_rsa*, id_ed25519*, .netrc, .npmrc, .pypirc, .mcp.json,
      *service-account*, *sa-key*, *-key.json, *_key.json, settings.local.json;
    - "token", "secret(s)", "credential(s)" as a whole word, i.e. not
      touching another ASCII letter or digit: ``api.token``, ``my_secret.txt``,
      ``secrets.yaml``, ``aws-credentials`` are credentials; ``tokenizer.py``,
      ``getTokenCount.m``, ``tokens.json`` (design or language tokens) and
      ``secretary-notes.md`` are not;
    - a file named ``config.toml`` or ``config.json`` with a dot-directory
      among its ancestors, unless it lies inside the state directory
      (``state_rel``).
    """
    parts = _parts(relpath)
    if not parts:
        return False
    low = [nfc(p).lower() for p in parts]
    for name in low:
        if _CRED_NAME_RE.match(name) or _TOKEN_WORD_RE.search(name):
            return True
    if low[-1] in CREDENTIAL_DOTDIR_CONFIGS and any(p.startswith(".") for p in low[:-1]):
        cf = [nfc(p).casefold() for p in parts]
        if not (state_rel and _under(cf, [nfc(p).casefold() for p in _parts(state_rel)])):
            return True
    return False


# --------------------------------------------------------------- redaction

_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)", re.S)
_JWT_RE = re.compile(r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{5,}\.eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]*")
_B = r"(?<![A-Za-z0-9])"
_PROVIDER_RE = re.compile("|".join([
    _B + r"sk-(?=[A-Za-z0-9_-]*[0-9A-Z])[A-Za-z0-9_-]{16,}",
    _B + r"(?:sk|pk|rk)_(?:live|test)_[A-Za-z0-9]{10,}",
    _B + r"gh[pousr]_[A-Za-z0-9]{20,}",
    _B + r"github_pat_[A-Za-z0-9_]{20,}",
    _B + r"glpat-[A-Za-z0-9_-]{16,}",
    _B + r"xox[abeoprs]-[A-Za-z0-9-]{10,}",
    _B + r"xapp-[A-Za-z0-9-]{10,}",
    _B + r"(?:AKIA|ASIA)[0-9A-Z]{16}(?![A-Za-z0-9])",
    _B + r"AIza[0-9A-Za-z_-]{30,}",
    _B + r"ya29\.[0-9A-Za-z_-]{20,}",
    _B + r"hf_[A-Za-z0-9]{20,}",
    _B + r"npm_[A-Za-z0-9]{30,}",
    _B + r"pypi-[A-Za-z0-9_-]{30,}",
    _B + r"tvly-[A-Za-z0-9_-]{16,}",
    _B + r"gsk_[A-Za-z0-9]{20,}",
    _B + r"r8_[A-Za-z0-9]{20,}",
    _B + r"xai-[A-Za-z0-9]{20,}",
    _B + r"pplx-[A-Za-z0-9]{20,}",
    _B + r"dop_v1_[a-f0-9]{40,}",
    _B + r"SG\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}",
    _B + r"[0-9]{8,10}:[A-Za-z0-9_-]{35}(?![A-Za-z0-9_-])",
    _B + r"[a-f0-9]{32}\.[A-Za-z0-9]{16}(?![A-Za-z0-9])",
]))
_URL_CRED_RE = re.compile(
    r"(?<![A-Za-z0-9+.-])([A-Za-z][A-Za-z0-9+.-]{0,31}://[^/\s:@]{1,256}):([^/\s@]{1,2048})@"
)
_BEARER_RE = re.compile(r"\b(bearer|basic)([ \t]+)([A-Za-z0-9._~+/=-]{16,})", re.I)
_ASSIGN_HEAD_RE = re.compile(r"""
    (?<![A-Za-z0-9_.\-])
    (?P<lq>["'`]?)(?P<name>-{0,2}[A-Za-z_][A-Za-z0-9_.\-]{0,63})(?P=lq)
    (?P<sep>[*_]{0,3}[ \t]*(?:=>|:=|=(?![=>~])|:(?![:/=]))[*_]{0,3}[ \t]*)
    """, re.X)
_ASSIGN_VAL_RE = re.compile(r"""
    (?P<val>"(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*'|`[^`\n]*`
             |(?:[^\s"'`,;|<>)\]}&]|&(?![A-Za-z_][\w.\-]*=))+)
    """, re.X)
_FLAG_RE = re.compile(r"(?<![A-Za-z0-9_.\-])(?P<name>--[A-Za-z][A-Za-z0-9-]*)(?P<sep>[ \t]+)"
                      r"(?P<val>[^\s\"'`,;|<>)\]}-][^\s\"'`,;|<>)\]}]*)")
_LONG_RE = re.compile(r"(?<![A-Za-z0-9+/_=-])[A-Za-z0-9+/_-]{32,}={0,2}(?![A-Za-z0-9+/_=-])")

# words that make "key" mean a credential: api_key, "access key", PRIVATE_KEY
_KEY_QUALIFIERS = frozenset("""
api auth access secret private pass license licence signing encryption master client app bot
service account sa ssh pgp gpg deploy webhook subscription consumer shared admin root bearer
oauth jwt
""".split())
_JOIN_PREFIXES = _KEY_QUALIFIERS | frozenset("csrf refresh session login user db database".split())


def _alt(words):
    return "(?:%s)" % "|".join(sorted(words, key=len, reverse=True))


_STRONG_NAME_RE = re.compile("^" + _alt(_JOIN_PREFIXES)
                             + r"?(?:password|passwd|passphrase|secret)s?$")
_TOKEN_NAME_RE = re.compile("^" + _alt(_JOIN_PREFIXES) + r"?token$")
_JOINED_KEY_RE = re.compile("^" + _alt(_KEY_QUALIFIERS) + r"keys?$")
# the value under such a name describes the secret, it is not the secret
_META_SUFFIXES = frozenset("""
file filename path dir name names id ids type types url uri prefix suffix length len size count
index format field column header label var env param hint help description expiry expires ttl
version algorithm alg kind source location ref
""".split())
_NAME_SEG_RE = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|[0-9]+")
_NOT_A_VALUE = frozenset(["true", "false", "null", "none", "nil", "yes", "no", "on", "off",
                          "todo", "tbd", "undefined", "required", "optional", "string"])
# stands for a secret without being one: $VAR, ${VAR}, $(cmd), %VAR%, {{ expr }}, ={{ expr }},
# <placeholder>, ****, xxxx, ..., your-key-here, a lone bracket
_REFERENCE_RE = re.compile(
    r"^(?:\$[A-Za-z_][A-Za-z0-9_.]*|\$[{(].*|%[A-Za-z_][A-Za-z0-9_]*%|=?\{\{.*"
    r"|<.*|\*+|[xX]{3,}|\.{3,}|[\[{(]|your[-_ ]?[A-Za-z0-9_ -]*)$", re.I | re.S)
_WORDY_RE = re.compile(r"^[A-Za-z]{1,14}(?:[-_. ][A-Za-z]{1,14})*$")
_CHUNK_RE = re.compile(r"[A-Z]?[a-z]+|[A-Z]+|[0-9]+")
_SRI_RE = re.compile(r"^sha(?:1|224|256|384|512)-")
_HASH_LABEL_RE = re.compile(
    r"(?:checksum|integrity|digest|hash|sha-?(?:1|224|256|384|512)|md5|etag|fingerprint)"
    r"[\w.-]*[ \t\"'>:=(\[]{1,6}$", re.I)


def _sensitive_kind(name, before=""):
    """'strong' (password / secret), 'weak' (key / token) or None.

    The word must be a whole segment of the name (API_KEY, apiKey, x-api-key,
    client_secret; not keyboard, tokenizer, monkey, secretary). ``token`` is
    taken in the singular only. ``key`` alone is too common a field name
    (citation_key, sort_key, "key": ...), so it counts only with a qualifier
    next to it (api, access, private, ... as another segment, joined as in
    ``apikey``, or as the word before the name: "API key: ...") or in an
    ALL_CAPS environment-style name (FOO_KEY). A name ending in a describing
    word (_file, _path, _id, _type, _count ...) is not sensitive.
    """
    segs = [x.lower() for x in _NAME_SEG_RE.findall(name)]
    if not segs or segs[-1] in _META_SUFFIXES:
        return None
    kind = None
    for seg in segs:
        if _STRONG_NAME_RE.match(seg):
            return "strong"
        if _TOKEN_NAME_RE.match(seg) or _JOINED_KEY_RE.match(seg):
            kind = "weak"
        elif seg in ("key", "keys"):
            others = set(segs) | set([before.lower()])
            if others & _KEY_QUALIFIERS or re.match(r"^[A-Z][A-Z0-9_]*$", name):
                kind = "weak"
    return kind


def _value_is_secret(inner, kind, quoted):
    v = inner.strip()
    if not v or v.startswith("[redacted"):
        return False
    low = v.lower()
    if low in _NOT_A_VALUE or _REFERENCE_RE.match(v):
        return False
    if not quoted and v[0] in "{[(":
        return False                 # the start of a structure, not a scalar
    if not quoted:
        # a reference in code, not a literal: os.environ[...], cfg.token, get_token(
        if "(" in v or "[" in v or re.match(r"^[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+$", v):
            return False
    if kind == "strong":
        return True
    if len(v) < 8 or re.match(r"^-?\d+(?:\.\d+)?$", v):
        return False
    if v.startswith(("/", "./", "../", "~")) or ("/" in v and re.search(r"\.[A-Za-z0-9]{1,5}$", v)):
        return False
    return not _WORDY_RE.match(v)


def _dense(core):
    """``core`` (letters and digits only) reads as generated: 20+ long, lower
    case, upper case and digits all present and finely interleaved. Words and
    camelCase names come out as long chunks and fail."""
    if (len(core) < 20 or len(re.findall(r"[a-z]", core)) < 3
            or len(re.findall(r"[A-Z]", core)) < 3 or not re.search(r"[0-9]", core)):
        return False
    return len(core) / float(len(_CHUNK_RE.findall(core))) < 2.75


def _looks_random(s):
    """True for a string that reads as a generated secret. Either one
    unbroken piece of it does, or the whole does while having hardly any
    separators: a file name such as ``20260102_runA_Vin100_Co0p67uF_ch6`` is
    cut into short pieces by its separators and is left alone."""
    pieces = [x for x in re.split(r"[^A-Za-z0-9]+", s) if x]
    if any(_dense(x) for x in pieces):
        return True
    core = "".join(pieces)
    return len(core) >= 28 and len(pieces) - 1 <= len(core) // 10 and _dense(core)


def _wordlike(segment):
    """A path segment made of words (``docs``, ``Projects``, ``text-to-speech``)."""
    core = re.sub(r"[^A-Za-z0-9]", "", segment)
    if re.match(r"^[a-z]{3,}$", core):
        return True
    return len(core) >= 6 and len(core) / float(len(_CHUNK_RE.findall(core))) >= 2.75


def redact(text):
    """Return ``text`` with secret-like strings replaced by ``[redacted]``.

    This is the single redaction function: every piece of file content that
    leaves a script (planner input, session digest, report) goes through it.
    It is for outbound copies only; never write its result back to a project
    file. Idempotent. Non-string input is returned unchanged.

    Replaced, in this order:
    1. private key blocks (``-----BEGIN ... PRIVATE KEY-----`` to the END line);
    2. JSON web tokens (``eyJ....eyJ....sig``);
    3. provider key prefixes: sk-, sk_live_/pk_live_/rk_live_ (and _test_),
       ghp_/gho_/ghu_/ghs_/ghr_, github_pat_, glpat-, xox?-, xapp-, AKIA/ASIA,
       AIza, ya29., hf_, npm_, pypi-, tvly-, gsk_, r8_, xai-, pplx-, dop_v1_,
       SG.x.y, bot tokens ``digits:35chars``, and ``32hex.16alnum`` keys;
    4. the password in ``scheme://user:password@host``;
    5. the token after ``Bearer`` / ``Basic`` (16+ characters with a digit,
       or 24+ characters);
    6. the value of an assignment (``NAME=value``, ``NAME: value``,
       ``"name": "value"``, ``name => value``, ``--name value``) whose name
       has, as a whole word, password / passwd / passphrase / secret, or
       token, or a qualified key (API_KEY, apiKey, x-api-key, "API key: ...",
       access_key, private_key, any ALL_CAPS ``..._KEY``). A password or
       secret value is always replaced. A key or token value is replaced when
       it looks like one: at least 8 characters, not a number, not a path,
       not plain words. Left alone: booleans, null, ``$VAR``,
       ``<placeholder>``, code references (``os.environ[...]``,
       ``cfg.token``), a name ending in a describing word (``key_file``,
       ``token_type``, ``password_hint``), a bare ``key`` (``citation_key``,
       ``"key": ...``), plural ``tokens``, and a plain sentence after the
       name ("Password: ask the owner");
    7. long mixed strings: a run of 32+ characters from ``A-Za-z0-9+/_-``
       in which lower case, upper case and digits are finely interleaved,
       either in one unbroken piece of 20+ characters or throughout a run
       with hardly any separators. Opaque identifiers of that shape (a
       document id in a URL) go too; do not pass through this function a
       path that a plan must refer to.

    Left alone on purpose: hexadecimal digests and UUIDs, ``sha512-...``
    integrity values, ``h1:`` sums and anything labelled checksum / digest /
    hash / integrity, file paths and file names of any length (their
    separators cut them into short pieces), camelCase identifiers, ordinary
    prose, ``max_tokens: 4096``, ``tokenizer``, ``keyboard``.

    Limits: a secret that is all lower-case hex with no telling name next to
    it cannot be told from a digest and is not caught; rule 7 is a net with
    holes (it catches roughly 19 in 20 random 40-character strings), so the
    first line of defence stays ``is_credential``: do not read such files.
    """
    if not isinstance(text, str) or not text:
        return text
    text = _PRIVATE_KEY_RE.sub(REDACTED, text)
    text = _JWT_RE.sub(REDACTED, text)
    text = _PROVIDER_RE.sub(REDACTED, text)
    if "://" in text and "@" in text:
        text = _URL_CRED_RE.sub(lambda m: m.group(1) + ":" + REDACTED + "@", text)

    def bearer(m):
        tok = m.group(3)
        if len(tok) >= 24 or re.search(r"\d", tok):
            return m.group(1) + m.group(2) + REDACTED
        return m.group(0)
    text = _BEARER_RE.sub(bearer, text)

    def _redact_assigns(s):
        out = []
        pos = 0
        last = 0
        while True:
            m = _ASSIGN_HEAD_RE.search(s, pos)
            if not m:
                break
            before = re.search(r"([A-Za-z0-9]+)[ \t]+[\"']?$",
                               s[max(0, m.start("name") - 40):m.start("name")])
            kind = _sensitive_kind(m.group("name"), before.group(1) if before else "")
            if not kind:
                pos = m.end()
                continue
            vm = _ASSIGN_VAL_RE.match(s, m.end())
            if not vm:
                pos = m.end()
                continue
            val = vm.group("val")
            quoted = len(val) >= 2 and val[0] in "\"'`" and val[-1] == val[0]
            inner = val[1:-1] if quoted else val
            if not _value_is_secret(inner, kind, quoted):
                pos = vm.end()
                continue
            if (not quoted and _WORDY_RE.match(inner)
                    and re.match(r"[ \t]+\w", s[vm.end():vm.end() + 8])):
                pos = vm.end()
                continue       # a sentence ("Password: ask the owner"), not a value
            q = val[0] if quoted else ""
            lq = m.group("lq") or ""
            out.append(s[last:m.start()])
            out.append(lq + m.group("name") + lq + m.group("sep") + q + REDACTED + q)
            last = pos = vm.end()
        if not out:
            return s
        out.append(s[last:])
        return "".join(out)

    def assign(m):
        before = re.search(r"([A-Za-z0-9]+)[ \t]+[\"']?$", m.string[max(0, m.start("name") - 40):
                                                                  m.start("name")])
        kind = _sensitive_kind(m.group("name"), before.group(1) if before else "")
        if not kind:
            return m.group(0)
        val = m.group("val")
        quoted = len(val) >= 2 and val[0] in "\"'`" and val[-1] == val[0]
        inner = val[1:-1] if quoted else val
        if not _value_is_secret(inner, kind, quoted):
            return m.group(0)
        if (not quoted and _WORDY_RE.match(inner)
                and re.match(r"[ \t]+\w", m.string[m.end():m.end() + 8])):
            return m.group(0)       # a sentence ("Password: ask the owner"), not a value
        q = val[0] if quoted else ""
        lq = m.groupdict().get("lq") or ""
        return lq + m.group("name") + lq + m.group("sep") + q + REDACTED + q
    text = _redact_assigns(text)
    text = _FLAG_RE.sub(assign, text)

    def long_run(m):
        run = m.group(0)
        if (_SRI_RE.match(run) or text[max(0, m.start() - 3):m.start()] == "h1:"
                or _HASH_LABEL_RE.search(text[max(0, m.start() - 48):m.start()])):
            return run
        if "/" in run and "+" not in run and not run.endswith("="):
            segs = run.split("/")
            if any(_wordlike(x) for x in segs):
                # a path or URL: judge each segment by itself
                return "/".join(REDACTED if len(x) >= 32 and _looks_random(x) else x
                                for x in segs)
        return REDACTED if _looks_random(run) else run
    return _LONG_RE.sub(long_run, text)


# ----------------------------------------------------------------- text I/O

_BINARY_EXTS = frozenset([
    ".pdf", ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".tif", ".tiff", ".webp", ".ico", ".heic",
    ".zip", ".gz", ".tgz", ".bz2", ".xz", ".7z", ".rar", ".tar", ".jar",
    ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".odt", ".ods", ".odp", ".epub",
    ".slx", ".slxc", ".mlx", ".mat", ".mexw64", ".mexmaci64", ".mexa64",
    ".pyc", ".pyo", ".so", ".dylib", ".dll", ".exe", ".o", ".a", ".class", ".wasm",
    ".mp3", ".mp4", ".mov", ".avi", ".mkv", ".wav", ".flac", ".ogg", ".m4a",
    ".ttf", ".otf", ".woff", ".woff2", ".eot",
    ".db", ".sqlite", ".sqlite3", ".bin", ".dat", ".iso", ".dmg", ".psd", ".sketch",
])


def is_text_file(path, max_bytes=MAX_TEXT_BYTES):
    """True if ``path`` is a regular file (symlinks are followed) that is safe
    to read and rewrite as text: at most ``max_bytes`` long, not a known
    binary or container extension (.pdf, .docx, .slx, .mlx, .zip, images ...),
    and its first 8192 bytes hold no NUL byte and almost no control bytes.
    An empty file is text. Any OS error gives False. Decided by content, not
    by an allow-list of extensions, so .c, .tex, .csv, Makefile all qualify.
    """
    p = str(path)
    try:
        st = os.stat(p)
        if not stat_mod.S_ISREG(st.st_mode) or st.st_size > max_bytes:
            return False
        if os.path.splitext(p)[1].lower() in _BINARY_EXTS:
            return False
        with open(p, "rb") as f:
            head = f.read(8192)
    except OSError:
        return False
    if not head:
        return True
    if b"\0" in head:
        return False
    ctrl = sum(1 for b in bytearray(head) if b < 9 or 13 < b < 32 and b != 27)
    return ctrl <= len(head) * 0.02


def dominant_newline(text):
    """The most frequent line ending in ``text``: "\\r\\n", "\\n" or "\\r";
    "\\n" when there is none or on a tie involving it."""
    crlf = text.count("\r\n")
    lf = text.count("\n") - crlf
    cr = text.count("\r") - crlf
    best = max(lf, crlf, cr)
    if best == 0 or lf == best:
        return "\n"
    return "\r\n" if crlf == best else "\r"


def read_text(path):
    """Read a text file without losing anything. Returns
    ``(text, encoding, newline)``; hand the last two back to ``write_text``.

    encoding: "utf-8-sig" if the file starts with a UTF-8 BOM, "utf-8" if it
    decodes as UTF-8, otherwise "latin-1". Latin-1 maps every byte to one
    character, so a GBK / Shift-JIS / other legacy file survives a read,
    an ASCII edit and a write byte for byte (its non-ASCII text is not
    readable as words, and is not meant to be).

    newline: "\\n", "\\r\\n" or "\\r" when the file uses that one style
    throughout (or has no line break: "\\n"); ``text`` then has every line
    ending normalised to "\\n". When the file mixes styles, newline is ""
    and ``text`` keeps the original line endings untouched, so that writing
    it back cannot change lines nobody edited (``dominant_newline(text)``
    says what to use for new lines).

    Raises OSError if the file cannot be read. Check ``is_text_file`` first.
    """
    with open(str(path), "rb") as f:
        raw = f.read()
    if raw.startswith(b"\xef\xbb\xbf"):
        try:
            text, encoding = raw[3:].decode("utf-8"), "utf-8-sig"
        except UnicodeDecodeError:
            text, encoding = raw.decode("latin-1"), "latin-1"
    else:
        try:
            text, encoding = raw.decode("utf-8"), "utf-8"
        except UnicodeDecodeError:
            text, encoding = raw.decode("latin-1"), "latin-1"
    crlf = text.count("\r\n")
    lf = text.count("\n") - crlf
    cr = text.count("\r") - crlf
    styles = sum(1 for n in (crlf, lf, cr) if n)
    if styles > 1:
        return text, encoding, ""
    if crlf:
        return text.replace("\r\n", "\n"), encoding, "\r\n"
    if cr:
        return text.replace("\r", "\n"), encoding, "\r"
    return text, encoding, "\n"


def write_text(path, text, encoding="utf-8", newline="\n"):
    """Write ``text`` with the encoding and line ending ``read_text`` reported.

    newline "\\r\\n" or "\\r": every "\\n" in ``text`` is written as that
    (text is first normalised, so a stray "\\r\\n" is not doubled). "\\n":
    written as given after the same normalisation. "": written verbatim.
    encoding "utf-8-sig" writes the BOM back.

    The write is atomic (temporary file in the same directory, then
    ``os.replace``) and keeps the permission bits of an existing file. If
    ``path`` is a symlink the file it points to is rewritten and the link is
    kept; a file with several hard links is rewritten in place so the links
    stay joined. The parent directory must exist.

    Raises UnicodeEncodeError, before touching the disk, if ``text`` cannot
    be expressed in ``encoding`` (for example CJK text into a latin-1 file).
    The caller is responsible for ``inside_root`` and for the backup.
    """
    if newline in ("\r\n", "\r", "\n"):
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        if newline != "\n":
            text = text.replace("\n", newline)
    data = text.encode(encoding)
    target = os.path.realpath(str(path))
    mode = None
    try:
        st = os.stat(target)
        mode = stat_mod.S_IMODE(st.st_mode)
        if st.st_nlink > 1:
            with open(target, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            return
    except FileNotFoundError:
        pass
    tmp = "%s.pa-tmp-%d" % (target, os.getpid())
    try:
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if mode is not None:
            os.chmod(tmp, mode)
        replace_file(tmp, target)
    except BaseException:
        drop_temp(tmp)
        raise


# ------------------------------------------ JSON, hashing, run ids, lock

def sha1_file(path):
    """Hex SHA-1 of the file's bytes (symlinks are followed). Raises OSError."""
    h = hashlib.sha1()
    with open(str(path), "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def atomic_write_json(path, data):
    """Write ``data`` as UTF-8 JSON (indent 2, non-ASCII kept, trailing
    newline) through a temporary file and ``os.replace``, so a killed run
    never leaves half a file. Creates missing parent directories."""
    path = str(path)
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    payload = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    tmp = "%s.pa-tmp-%d" % (path, os.getpid())
    try:
        with open(tmp, "wb") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        replace_file(tmp, path)
    except BaseException:
        drop_temp(tmp)
        raise


def read_json(path, default=None):
    """Parse a JSON file. A missing file returns ``default``. A file that
    exists and is not valid JSON raises ``ValueError`` naming the path: it is
    never silently replaced by the default, which would drop its content on
    the next save."""
    try:
        with open(str(path), "rb") as f:
            raw = f.read()
    except FileNotFoundError:
        return default
    try:
        return json.loads(raw.decode("utf-8-sig"))
    except (ValueError, UnicodeDecodeError) as e:
        raise ValueError("malformed JSON in %s: %s" % (path, e))


def _mend_last_line(path):
    """A crash can cut the last line of a JSON-lines file short. ``read_jsonl``
    drops such a line; a line added behind it would make it malformed for good,
    so it is cut off first (a complete one only lacks its line break)."""
    try:
        with open(path, "rb+") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            if not size:
                return
            f.seek(size - 1)
            if f.read(1) == b"\n":
                return
            f.seek(0)
            data = f.read()
            start = data.rfind(b"\n") + 1
            try:
                json.loads(data[start:].decode("utf-8"))
                f.write(b"\n")
            except ValueError:
                f.truncate(start)
    except FileNotFoundError:
        pass


def append_jsonl(path, obj):
    """Append ``obj`` as one JSON line and fsync, creating parent directories.
    For the journal: call it before the step it describes runs."""
    path = str(path)
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    line = json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n"
    _mend_last_line(path)
    with open(path, "ab") as f:
        f.write(line.encode("utf-8"))
        f.flush()
        os.fsync(f.fileno())


# ------------------------------------------------ files not to be disturbed

# Files of a project that name hook commands.
HOOK_FILES = (".claude/settings.json", ".codex/hooks.json")

PARTIAL_SUFFIXES = (".crdownload", ".part", ".partial", ".download", ".opdownload")
OFFICE_EXTS = (".doc", ".docx", ".docm", ".xls", ".xlsx", ".xlsm", ".ppt", ".pptx", ".pptm",
               ".odt", ".ods", ".odp", ".rtf")
SF_DATALESS = 0x40000000          # macOS: the content is only in the cloud
RECALL_ATTRIBUTES = 0x00401000    # Windows: RECALL_ON_DATA_ACCESS, OFFLINE
_CONFLICT_RE = re.compile(r"conflicted copy|conflicting copy|\.sync-conflict-\d{8}|冲突副本|冲突的副本|"
                          r"衝突副本|衝突的副本|競合コピー", re.I)
_BAD_NAME_RE = re.compile(r'[<>:"|?*\\\x00-\x1f]|[. ]$')
_DEVICE_NAME_RE = re.compile(r"(?:CON|PRN|AUX|NUL|(?:COM|LPT)[0-9\u00b9\u00b2\u00b3]|CONIN\$|CONOUT\$) *(?:\.|$)", re.I)


def busy_name(name, have):
    """Why a file called ``name`` is in use or
    not complete, or None: a download under way, or a document an office
    program holds open (its ``~$`` or ``.~lock.`` file is there). ``have``: the
    lower-case names in its folder, a set."""
    low = name.lower()
    if low.endswith(PARTIAL_SUFFIXES):
        return "is a download that is not finished"
    if name.startswith("~$") or name.startswith(".~lock."):
        return "is the lock of a document that is open"
    if any(low + s in have for s in PARTIAL_SUFFIXES):
        return "is still being downloaded"
    if low.endswith(OFFICE_EXTS):
        # Word puts "~$" in place of the first two letters of a longer name
        if have & set(("~$" + low, "~$" + low[2:], "~$" + low[1:], ".~lock." + low + "#")):
            return "is open in an office program (or its lock file was left behind)"
    return None


def cloud_only(path):
    """True when macOS or OneDrive keeps only the name here and the content in the cloud."""
    try:
        st = os.lstat(path)
        return bool(getattr(st, "st_flags", 0) & SF_DATALESS
                    or getattr(st, "st_file_attributes", 0) & RECALL_ATTRIBUTES)
    except OSError:
        return False


def cloud_placeholder(rel):
    """The name iCloud leaves for a file whose content it took away: ``.<name>.icloud``."""
    folder, _, name = rel.rpartition("/")
    return (folder + "/" if folder else "") + "." + name + ".icloud"


def conflict_copy(name):
    """True for the name a sync program gives the second version of a file."""
    return bool(_CONFLICT_RE.search(name))


def bad_new_name(name):
    """Why other systems cannot hold ``name``, or None."""
    if _BAD_NAME_RE.search(name):
        return 'has a character (< > : " | ? * \\) or an ending (dot, space) that Windows and ' \
               "some sync programs refuse"
    if WINDOWS and _DEVICE_NAME_RE.match(name):
        return "is a device name that Windows keeps for itself"
    if len(name.encode("utf-8", "surrogateescape")) > 255:
        return "is longer than 255 bytes"
    return None


def finding_key(f):
    """What makes two findings the same one, from one scan to the next. One
    rule file can hold several words that are explained twice."""
    return f.get("type"), f.get("path"), f.get("term")


def finding_where(f):
    """How a one-line list names the finding ``f``."""
    where = str(f.get("path") or f.get("detail") or "?")
    if f.get("term"):
        where = "“%s” in %s and %s" % (f["term"], where, ", ".join(f.get("members") or ()))
    if f.get("rule_file") and f.get("type") in ("dead-pointer", "missing-memory-file"):
        where += " (%s%s)" % (f["rule_file"], ":%s" % f["line"] if f.get("line") else "")
    return where


MOVES_NAME = "moves.tsv"          # never pruned: where did a file go


def note_moves(sd, run_id, moves):
    """Add ``(from, to)`` pairs to the list of all moves ever made here."""
    if moves:
        with open(os.path.join(str(sd), MOVES_NAME), "a", encoding="utf-8", errors="surrogateescape") as f:
            for a, b in moves:
                if not re.search(r"[\t\r\n]", a + b):
                    f.write("%s\t%s\t%s\n" % (run_id, a, b))


def moved_to(sd, rel):
    """Where moves of this tool took ``rel``, from the list, or None."""
    try:
        with open(os.path.join(str(sd), MOVES_NAME), "r", encoding="utf-8", errors="surrogateescape") as f:
            rows = [ln.rstrip("\n").split("\t") for ln in f]
    except OSError:
        return None
    rel = now = nfc(rel)
    for row in rows:
        if len(row) != 3:
            continue
        a, b = nfc(row[1]), nfc(row[2])
        for name in (rel, now):         # a newer file of the same name counts, not the older one
            if name == a or name.startswith(a + "/"):
                now = b + name[len(a):]
                break
    return now if now != rel else None


def read_jsonl(path):
    """List of the objects in a JSON-lines file ([] if the file is missing).
    Blank lines are skipped. A last line cut short by a crash is dropped; a
    malformed line anywhere else raises ``ValueError``."""
    try:
        with open(str(path), "rb") as f:
            lines = f.read().decode("utf-8").split("\n")
    except FileNotFoundError:
        return []
    while lines and not lines[-1].strip():
        lines.pop()
    out = []
    for i, line in enumerate(lines):
        if not line.strip():
            continue
        try:
            out.append(json.loads(line))
        except ValueError as e:
            if i == len(lines) - 1:
                break
            raise ValueError("malformed line %d in %s: %s" % (i + 1, path, e))
    return out


def now_iso():
    """Local time as ``YYYY-MM-DDTHH:MM:SS`` (the format scan output uses)."""
    return time.strftime("%Y-%m-%dT%H:%M:%S")


_issued_run_ids = set()
_last_run_ts = [0]


_RUN_ID_LOCATIONS = (
    ("plans", ".json"), ("journal", ".jsonl"), ("reports", ".md"),
    ("backups", ""), ("trash", ""),
)


def _max_existing_run_id(sd):
    best = None
    for sub, ext in _RUN_ID_LOCATIONS:
        try:
            names = os.listdir(str(sd / sub))
        except OSError:
            continue
        for name in names:
            if ext:
                if not name.endswith(ext):
                    continue
                cand = name[:-len(ext)]
            else:
                cand = name
            if RUN_ID_RE.match(cand) and (best is None or cand > best):
                best = cand
    try:
        st = read_json(sd / "state.json", None)
    except (OSError, ValueError):
        st = None
    if isinstance(st, dict):
        for key in ("last_run", "last_report_run", "last_run_id"):
            val = st.get(key)
            if isinstance(val, str) and RUN_ID_RE.match(val) and (best is None or val > best):
                best = val
    return best


def new_run_id(root=None, config=None):
    """A fresh run id ``YYYYMMDD-HHMMSS`` (local time).

    Never returns the same id twice in one process: a second call within the
    same second gets the next free second. With ``root`` given, returns an id
    strictly greater than every run id already present in the state directory
    (``plans/<id>.json``, ``journal/<id>.jsonl``, ``reports/<id>.md``,
    ``backups/<id>``, ``trash/<id>``) and greater than the last id recorded in
    ``state.json`` if present. Reads only; creates nothing.
    """
    sd = state_dir(root, config) if root is not None else None
    t = max(int(time.time()), _last_run_ts[0] + 1)
    floor_id = _max_existing_run_id(sd) if sd is not None else None
    if floor_id is not None:
        try:
            floor_ts = int(time.mktime(time.strptime(floor_id, "%Y%m%d-%H%M%S")))
            if floor_ts + 1 > t:
                t = floor_ts + 1
        except (ValueError, OverflowError):
            pass
    while True:
        rid = time.strftime("%Y%m%d-%H%M%S", time.localtime(t))
        taken = rid in _issued_run_ids or (floor_id is not None and rid <= floor_id)
        if not taken and sd is not None:
            taken = any(os.path.lexists(str(sd / sub / (rid + ext)))
                        for sub, ext in _RUN_ID_LOCATIONS)
        if not taken:
            break
        t += 1
    _issued_run_ids.add(rid)
    _last_run_ts[0] = t
    return rid


def _pid_alive(pid):
    if WINDOWS:                         # os.kill(pid, 0) would send it a Ctrl+C
        import ctypes
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.OpenProcess.restype = ctypes.c_void_p
        handle = k.OpenProcess(0x1000, False, pid)       # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ctypes.get_last_error() == 5          # it exists, access denied
        handle, code = ctypes.c_void_p(handle), ctypes.c_ulong()
        got = k.GetExitCodeProcess(handle, ctypes.byref(code))
        k.CloseHandle(handle)
        return not got or code.value == 259              # STILL_ACTIVE
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except (PermissionError, OSError):
        return True
    return True


def _lock_owner(lock):
    try:
        return read_json(os.path.join(lock, "owner.json"), None)
    except ValueError:
        return None


def _lock_is_stale(lock, stale_seconds):
    owner = _lock_owner(lock)
    started = None
    if isinstance(owner, dict):
        started = owner.get("started")
        pid = owner.get("pid")
        if (owner.get("host") == socket.gethostname() and isinstance(pid, int)
                and not isinstance(pid, bool) and pid > 0 and not _pid_alive(pid)):
            return True
    if not isinstance(started, (int, float)) or isinstance(started, bool):
        try:
            started = os.lstat(lock).st_mtime
        except OSError:
            return True
    return time.time() - started > stale_seconds


def acquire_lock(root, config=None, stale_seconds=LOCK_STALE_SECONDS):
    """Take the run lock ``<state>/lock/`` with an atomic ``mkdir``.

    Returns True when this process now holds the lock, False when another
    run holds it. A lock is taken over when it is stale: older than
    ``stale_seconds`` (default three hours), or its ``owner.json`` names a
    process on this host that no longer exists. Creates the state directory
    if needed and writes ``lock/owner.json`` ({pid, host, started}). The lock
    is not re-entrant: a second call from the holder returns False.
    """
    sd = str(state_dir(root, config))
    os.makedirs(sd, exist_ok=True)
    # held while a stale lock is judged and taken over: without it, one contender
    # could remove the fresh lock of another that was quicker
    if fcntl is None:                   # Windows: a directory cannot be opened, a file can
        guard = os.open(os.path.join(sd, LOCK_NAME + "-guard"), os.O_RDWR | os.O_CREAT)
    else:
        guard = os.open(sd, os.O_RDONLY)
    try:
        if fcntl is None:
            for tries_left in range(250, -1, -1):       # LK_LOCK would sleep whole seconds
                try:
                    msvcrt.locking(guard, msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if not tries_left:
                        return False    # others are at it: leave the run to them
                    time.sleep(0.02)
        else:
            try:
                fcntl.flock(guard, fcntl.LOCK_EX)
            except OSError:
                pass                    # a file system without flock
        return _take_lock(os.path.join(sd, LOCK_NAME), stale_seconds)
    finally:
        os.close(guard)


def _take_lock(lock, stale_seconds):
    for _ in range(3):
        try:
            os.mkdir(lock)
        except FileExistsError:
            if not _lock_is_stale(lock, stale_seconds):
                return False
            # rename is atomic: of several contenders only one removes the stale lock
            grave = "%s.stale-%d-%d" % (lock, os.getpid(), int(time.time() * 1e6))
            try:
                os.rename(lock, grave)
            except OSError:
                continue
            shutil.rmtree(grave, ignore_errors=True)
            continue
        atomic_write_json(os.path.join(lock, "owner.json"),
                          {"pid": os.getpid(), "host": socket.gethostname(),
                           "started": time.time()})
        return True
    return False


def live_lock(root, config=None):
    """When the run lock was taken (epoch seconds) if a run is going on, else None."""
    lock = os.path.join(str(state_dir(root, config)), LOCK_NAME)
    if not os.path.isdir(lock) or _lock_is_stale(lock, LOCK_STALE_SECONDS):
        return None
    owner = _lock_owner(lock)
    started = owner.get("started") if isinstance(owner, dict) else None
    if isinstance(started, (int, float)) and not isinstance(started, bool):
        return started
    try:
        return os.lstat(lock).st_mtime
    except OSError:
        return None


def release_lock(root, config=None, force=False):
    """Remove the run lock. Returns True if a lock was removed.

    Only the process that took the lock may release it; a lock owned by
    another process is left alone and False is returned, unless ``force`` is
    True. A missing lock returns False.
    """
    lock = os.path.join(str(state_dir(root, config)), LOCK_NAME)
    if not os.path.isdir(lock):
        return False
    owner = _lock_owner(lock)
    mine = (isinstance(owner, dict) and owner.get("pid") == os.getpid()
            and owner.get("host") == socket.gethostname())
    if not (mine or force):
        return False
    shutil.rmtree(lock, ignore_errors=True)
    return not os.path.lexists(lock)


# -------------------------------------------------------------------- globs

_glob_cache = {}


def _expand_braces(pattern, limit=64):
    m = re.search(r"\{([^{}]*,[^{}]*)\}", pattern)
    if not m:
        return [pattern]
    out = []
    for alt in m.group(1).split(","):
        out.extend(_expand_braces(pattern[:m.start()] + alt + pattern[m.end():], limit))
        if len(out) > limit:
            break
    return out[:limit]


def _segment_regex(seg):
    out = []
    i = 0
    while i < len(seg):
        c = seg[i]
        if c == "*":
            while i + 1 < len(seg) and seg[i + 1] == "*":
                i += 1
            out.append("[^/]*")
        elif c == "?":
            out.append("[^/]")
        elif c == "[":
            j = seg.find("]", i + 2)
            if j == -1:
                out.append(re.escape(c))
            else:
                body = seg[i + 1:j]
                neg = body[:1] in ("!", "^")
                if neg:
                    body = body[1:]
                body = body.replace("\\", "\\\\").replace("[", "\\[").replace("^", "\\^")
                out.append("[" + ("^/" if neg else "") + body + "]")
                i = j
        else:
            out.append(re.escape(c))
        i += 1
    return "".join(out)


def _glob_regex(pattern):
    pat = nfc(pattern.strip())
    while pat.startswith("./"):
        pat = pat[2:]
    anchored = pat.startswith("/")
    pat = pat.strip("/")
    if not pat:
        return None
    segs = []
    for seg in pat.split("/"):
        # "**/**" means the same as "**"; collapsing keeps the regex linear
        if seg and not (seg == "**" and segs and segs[-1] == "**"):
            segs.append(seg)
    if len(segs) > 1:
        anchored = True
    rx = ""
    for i, seg in enumerate(segs):
        last = i == len(segs) - 1
        if seg == "**":
            if not last:
                rx += "(?:[^/]+/)*"
            elif rx.endswith("/"):
                rx = rx[:-1] + "(?:/.*)?"
            else:
                rx += ".*"
        else:
            rx += _segment_regex(seg) + ("" if last else "/")
    if not anchored:
        rx = "(?:[^/]+/)*" + rx
    return rx


def glob_match(pattern, relpath, case_sensitive=True, ancestors=True):
    """True if the glob ``pattern`` matches ``relpath`` (a POSIX relpath; a
    trailing "/" and a leading "./" are ignored on both sides).

    Syntax:
    - ``*`` any run of characters inside one path segment, ``?`` one
      character, ``[abc]`` / ``[!abc]`` a character class; none of them
      crosses "/". Names starting with "." are matched like any other.
    - ``**`` as a whole segment matches any number of segments, including
      none: ``**/STATUS.md`` matches ``STATUS.md`` and ``a/b/STATUS.md``;
      ``docs/**`` matches ``docs`` and everything below it.
    - ``{a,b}`` alternatives: ``*.{pdf,docx}``.
    - A pattern without "/" (``*.pdf``, ``STATUS.md``) matches that name at
      any depth. A pattern containing "/" or starting with "/" is anchored at
      the project root (``docs/*.md`` does not match ``x/docs/a.md``).

    ancestors=True (default): the pattern also matches everything inside a
    directory it matches, so ``sources/raw``, ``sources/raw/`` and ``build``
    cover their whole contents. Pass False to test the path alone.

    Matching is case-sensitive by default. Protection checks (protected
    globs, rule files, credential names) should pass ``case_sensitive=False``:
    on a case-insensitive disk ``claude.md`` is ``CLAUDE.md``. Both sides are
    compared in Unicode NFC form. An empty pattern or path never matches.
    """
    if not isinstance(pattern, str) or not isinstance(relpath, str):
        return False
    pattern = posix(pattern)
    key = (pattern, bool(case_sensitive), bool(ancestors))
    rx = _glob_cache.get(key)
    if rx is None:
        alts = [r for r in (_glob_regex(p) for p in _expand_braces(pattern)) if r]
        if not alts:
            rx = False
        else:
            body = "(?:%s)" % "|".join("(?:%s)" % a for a in alts)
            tail = "(?:/.*)?" if ancestors else ""
            rx = re.compile("^" + body + tail + "$", re.S | (0 if case_sensitive else re.I))
        _glob_cache[key] = rx
    if rx is False:
        return False
    rel = nfc(relpath)
    while rel.startswith("./"):
        rel = rel[2:]
    rel = rel.strip("/")
    if not rel:
        return False
    return rx.match(rel) is not None


def glob_match_any(patterns, relpath, case_sensitive=True, ancestors=True):
    """The first pattern in ``patterns`` that matches ``relpath`` (see
    ``glob_match``), or ``None``."""
    for p in patterns:
        if glob_match(p, relpath, case_sensitive, ancestors):
            return p
    return None


def scoped_glob_match(pairs, relpath, case_sensitive=True, ancestors=True):
    """The first glob of ``pairs`` that matches ``relpath``, or ``None``.

    ``pairs`` is a list of ``(glob, scope)`` as returned by ``rule_areas``:
    ``scope`` is the directory governed by the rule file that wrote the glob
    ("" = the whole project). A glob only applies to paths below its scope
    and is matched against the path taken relative to it, so ``data/raw/``
    written in ``units/a/CLAUDE.md`` means ``units/a/data/raw/``. The other
    arguments are those of ``glob_match``.
    """
    if not isinstance(relpath, str):
        return None
    parts = _parts(relpath)

    def fold(items):
        return [nfc(p) if case_sensitive else nfc(p).casefold() for p in items]
    parts_f = fold(parts)
    for g, scope in pairs:
        sub = parts
        if scope:
            base = fold(_parts(scope))
            if len(parts) <= len(base) or parts_f[:len(base)] != base:
                continue
            sub = parts[len(base):]
        if glob_match(g, "/".join(sub), case_sensitive, ancestors):
            return g
    return None


# ------------------------------------------------------------------ walking

Entry = namedtuple("Entry", "rel kind size mtime_ns target")
Entry.__doc__ = """One thing found on disk by ``iter_entries``.

rel       relpath, spelled as on disk
kind      "file", "symlink" or "dir"
size      bytes (lstat; 0 for a directory)
mtime_ns  modification time in nanoseconds (lstat)
target    the raw link text for a symlink, else None
"""


def is_virtualenv_dir(path):
    """True if the directory ``path`` holds a ``pyvenv.cfg``."""
    return os.path.isfile(os.path.join(str(path), VIRTUALENV_MARKER))


def _is_repo_dir(path):
    return os.path.lexists(os.path.join(path, ".git"))


def iter_entries(root, config=None, dirs=False, nested=True):
    """Yield an ``Entry`` for every file and symlink under ``root``, in a
    stable order (names sorted inside each directory, depth first).

    Never yielded and never entered: anything ``is_skipped`` (the state
    directory, .git, node_modules, __pycache__, virtualenv names, OS junk)
    and any directory holding a ``pyvenv.cfg``. Sockets, FIFOs and devices
    are ignored. An unreadable directory is skipped silently.

    Symlinks are never followed, whether they point inside or outside the
    root, to a file or to a directory: each is yielded once as kind
    "symlink" with its link text in ``target``.

    dirs=True also yields each directory (kind "dir") just before its
    contents; this is the only way to see an empty directory.
    nested=False does not enter a directory that is its own repository (it
    holds ``.git``); with dirs=True the directory itself is still yielded.
    With nested=True (default) its files are yielded like any others; filter
    them with ``nested_repos`` / ``in_nested_repo``.

    Credential-like files are yielded: they are listed by name. Check
    ``is_credential`` before reading any content.
    """
    root = str(root)
    return _walk(root, "", state_rel(root, config), dirs, nested)


def _walk(abs_dir, rel_dir, st_rel, dirs, nested):
    try:
        with os.scandir(abs_dir) as it:
            items = sorted(it, key=lambda e: e.name)
    except OSError:
        return
    for e in items:
        rel = (rel_dir + "/" + e.name) if rel_dir else e.name
        if is_skipped(rel, st_rel):
            continue
        try:
            st = e.stat(follow_symlinks=False)
        except OSError:
            continue
        if stat_mod.S_ISLNK(st.st_mode) or is_junction(st):
            try:
                target = read_link(e.path)
            except OSError:
                target = ""
            yield Entry(rel, "symlink", st.st_size, st.st_mtime_ns, target)
        elif stat_mod.S_ISDIR(st.st_mode):
            if is_virtualenv_dir(e.path):
                continue
            if dirs:
                yield Entry(rel, "dir", 0, st.st_mtime_ns, None)
            if not nested and _is_repo_dir(e.path):
                continue
            for sub in _walk(e.path, rel, st_rel, dirs, nested):
                yield sub
        elif stat_mod.S_ISREG(st.st_mode):
            yield Entry(rel, "file", st.st_size, st.st_mtime_ns, None)


def nested_repos(root, config=None):
    """Sorted relpaths of directories below ``root`` that are their own git
    repository (they hold a ``.git`` directory or file). The root itself is
    never listed. Only the outermost repository of a chain is reported: the
    search does not continue inside one. Skipped directories and symlinks are
    not searched."""
    out = []
    for e in iter_entries(root, config, dirs=True, nested=False):
        if e.kind == "dir" and _is_repo_dir(os.path.join(str(root), e.rel)):
            out.append(e.rel)
    return sorted(out)


def in_nested_repo(relpath, repos):
    """True if ``relpath`` is one of ``repos`` (as returned by
    ``nested_repos``) or lies inside one."""
    parts = _parts(relpath)
    for r in repos:
        rp = _parts(r)
        if rp and parts[:len(rp)] == rp:
            return True
    return False


def iter_discard_listed(root, discard, config=None):
    """Yield an ``Entry`` for every item that ``iter_entries`` hides by name
    (node_modules, __pycache__, virtualenvs, OS junk) and that a
    ``pa:discard`` glob lists, in a stable order. This is the one exception
    to "skipped everywhere": such caches can be found and cleared.

    ``discard`` is the ``(glob, scope)`` list from ``rule_areas``. An item
    qualifies when its own path matches a glob: ``__pycache__/``,
    ``**/node_modules``, ``.DS_Store``. A glob that only reaches inside a
    hidden directory (``__pycache__/*.pyc``) lists nothing; name the
    directory. A listed directory is yielded once, as kind "dir", and is not
    entered. Symlinks are not followed.

    Never yielded: anything ``never_listed`` (the state directory, repository
    data, this tool's temporary files) and anything inside a nested
    repository. Items that are not hidden are not yielded either: they are
    already in ``iter_entries``.
    """
    root = str(root)
    pairs = [(g, s) for g, s in (discard or ()) if isinstance(g, str) and g.strip()]
    if not pairs:
        return iter(())
    return _walk_listed(root, "", state_rel(root, config), pairs)


def _walk_listed(abs_dir, rel_dir, st_rel, pairs):
    try:
        with os.scandir(abs_dir) as it:
            items = sorted(it, key=lambda e: e.name)
    except OSError:
        return
    for e in items:
        rel = (rel_dir + "/" + e.name) if rel_dir else e.name
        if never_listed(rel, st_rel):
            continue
        try:
            st = e.stat(follow_symlinks=False)
        except OSError:
            continue
        link = stat_mod.S_ISLNK(st.st_mode) or is_junction(st)
        is_dir = stat_mod.S_ISDIR(st.st_mode) and not link
        if is_skipped(rel, st_rel) or (is_dir and is_virtualenv_dir(e.path)):
            if scoped_glob_match(pairs, rel, True, False) is None:
                continue
            if link:
                try:
                    target = read_link(e.path)
                except OSError:
                    target = ""
                yield Entry(rel, "symlink", st.st_size, st.st_mtime_ns, target)
            elif is_dir:
                yield Entry(rel, "dir", 0, st.st_mtime_ns, None)
            elif stat_mod.S_ISREG(st.st_mode):
                yield Entry(rel, "file", st.st_size, st.st_mtime_ns, None)
        elif is_dir and not _is_repo_dir(e.path):
            for sub in _walk_listed(e.path, rel, st_rel, pairs):
                yield sub


def tool_version():
    """SHA-1 of what decides a run's outcome: the scripts and the planner prompt."""
    here = os.path.dirname(os.path.abspath(__file__))
    files = [os.path.join(here, n) for n in sorted(os.listdir(here)) if n.endswith(".py")]
    files.append(os.path.join(os.path.dirname(here), "assets", "planner-prompt.md"))
    h = hashlib.sha1()
    for path in files:
        try:
            h.update(sha1_file(path).encode("ascii"))
        except OSError:
            h.update(b"-")
    return h.hexdigest()


def fingerprint(root, config=None):
    """Hex SHA-1 that changes when the project changes and stays the same
    when only the tool's own state changed.

    Covers, sorted by relpath: every file (relpath, size, mtime_ns), every
    symlink (relpath, link text), every directory (relpath only, so an empty
    directory appearing or vanishing counts), plus the content SHA-1 of each
    rule file from ``find_rule_files``. Left out: everything ``iter_entries``
    skips (the state directory, .git, OS junk such as .DS_Store ...) and the
    contents of nested repositories, which are never rearranged. A skipped
    item that a ``pa:discard`` glob lists (``iter_discard_listed``) does
    count, by its path: a cache that came back is a reason to run again. No
    credential-like file is opened.

    The rest of the state directory is left out, with one exception: the
    settings that decide whether the scan reports ``status-history``,
    ``record-long``, ``too-deep`` and the name findings
    (``FINGERPRINT_CONFIG_KEYS``: ``status_dated_lines``, ``record_max_lines``,
    ``max_depth``, ``depth_exempt``, ``name_exempt``) are hashed in. Changing one can change the findings
    of an otherwise unchanged project, so it must end the daily run's "No
    change since last run". Writing them at their default values changes
    nothing. The scripts and the planner prompt are hashed in too: an upgraded
    skill looks at an unchanged project once more. No other setting is hashed in (``stale_days`` is not;
    ``rule_scan_exclude`` shows only through the rule files it hides or
    reveals, whose content hashes are part of the fingerprint).
    """
    root = str(root)
    if config is None:
        config = load_config(root)
    lines = []
    for e in iter_entries(root, config, dirs=True, nested=False):
        if e.kind == "file":
            lines.append("f\0%s\0%d\0%d" % (e.rel, e.size, e.mtime_ns))
        elif e.kind == "symlink":
            lines.append("l\0%s\0%s" % (e.rel, e.target))
        else:
            lines.append("d\0%s" % e.rel)
    details = rule_file_details(root, config=config)
    for e in iter_discard_listed(root, rule_areas(root, config, details)["discard"], config):
        lines.append("x\0%s\0%s" % (e.rel, e.kind))
    for key in FINGERPRINT_CONFIG_KEYS:
        lines.append("c\0%s\0%s" % (key, config.get(key, DEFAULT_CONFIG[key])))
    lines.append("v\0%s" % tool_version())
    lines.sort()
    for rel in [d["path"] for d in details]:
        try:
            lines.append("r\0%s\0%s" % (rel, sha1_file(os.path.join(root, rel))))
        except OSError:
            lines.append("r\0%s\0unreadable" % rel)
    h = hashlib.sha1()
    for line in lines:
        h.update(line.encode("utf-8", "surrogateescape"))
        h.update(b"\n")
    return h.hexdigest()


# ------------------------------------------------------------ dated records

# A record entry: a line starting with a date, after list or heading marks and
# at most a short label ("Date:", "日期：") or bold or a bracket.
ENTRY_DATE_RE = re.compile(r"(?:[^\s:：]{1,8}\s*[:：]\s*)?[\[(*_]*"
                           r"(\d{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01]))(?!\d)")
ENTRY_MARKS = " \t#>*+-|"
RECORD_BYTES_PER_LINE = 125


def split_lines(text):
    lines = re.split(r"\r\n|\r|\n", text)
    if lines and lines[-1] == "":
        lines.pop()
    return lines


_UNDATED_HEADING_RE = re.compile(r"\s{0,3}(#{1,6})\s")


def _entry_shape(line):
    """How a dated line is written: heading level, ``-``/``*``/``+``, ``1.``, ``|`` or plain,
    with its indent."""
    body = line.lstrip(" \t")
    m = re.match(r"#{1,6}(?=\s)|[-*+|]|\d{1,9}[.)](?=\s)", body)
    kind = m.group(0) if m else ""
    return ("1." if kind[:1].isdigit() else kind), len(line) - len(body)


def record_entries(text):
    """``(cuts, dates, n, shape)`` of a dated record: ``cuts[i]`` is the 1-based
    line where entry i begins, headings or blank lines right above it included,
    ``n`` the number of lines, ``shape`` how the entries are written. Dated
    headings are the entries when there are two or more; otherwise the dated
    lines of the commonest shape, so an ``Updated: 2026-01-02`` line in the
    header or a dated sub-item is not one. Lines inside code fences do not count."""
    lines, found, fence = split_lines(text), [], None
    for i, ln in enumerate(lines):
        m = re.match(r"\s*(`{3,}|~{3,})", ln)
        if m:
            fence = None if fence == m.group(1)[0] else fence or m.group(1)[0]
            continue
        if fence:
            continue
        m = ENTRY_DATE_RE.match(ln.lstrip(ENTRY_MARKS))
        if m:
            found.append((i, m.group(1), _entry_shape(ln)))
    counts = {}
    for f in found:
        counts[f[2]] = counts.get(f[2], 0) + 1
    if not counts:
        return [], [], len(lines), None
    heads = dict((k, v) for k, v in counts.items() if k[0].startswith("#") and v > 1)
    shape = max(heads or counts, key=lambda k: (counts[k], -k[1]))
    found = [f for f in found if f[2] == shape]
    cuts = []
    for k, (i, _, _) in enumerate(found):
        floor = found[k - 1][0] + 1 if k else i
        while i > floor and (not lines[i - 1].strip() or _UNDATED_HEADING_RE.match(lines[i - 1])):
            i -= 1
        cuts.append(i + 1)
    return cuts, [f[1] for f in found], len(lines), shape


def oldest_lines(text, limit):
    """``(from_line, to_line)`` of the oldest entries of a dated record longer
    than ``limit`` lines (or that many x 125 bytes), leaving about half the
    limit. None when it is not too long, when the dates do not run in one
    direction from first to last, or when a section of its own (a heading
    that no entry follows) lies among the lines that would go."""
    lines = split_lines(text)
    if not limit or (len(lines) <= limit and
                     len(text.encode("utf-8", "replace")) <= limit * RECORD_BYTES_PER_LINE):
        return None
    cuts, dates, n, shape = record_entries(text)
    if len(cuts) < 2 or dates[0] == dates[-1] or dates not in (sorted(dates),
                                                               sorted(dates, reverse=True)):
        return None
    ends = [c - 1 for c in cuts[1:]] + [n]
    oldest_first = dates[0] < dates[-1]
    order = range(len(cuts) - 1, -1, -1) if oldest_first else range(len(cuts))
    kept, size, bytes_ = 0, 0, 0
    for k in order:
        part = lines[cuts[k] - 1:ends[k]]
        size += len(part)
        bytes_ += sum(len(x.encode("utf-8", "replace")) + 1 for x in part)
        if kept and (size > limit // 2 or bytes_ > limit * RECORD_BYTES_PER_LINE // 2):
            break
        kept += 1
    if kept == len(cuts):
        return None
    gone = range(len(cuts) - kept) if oldest_first else range(kept, len(cuts))
    level = len(shape[0]) if shape[0].startswith("#") else 6
    for k in gone:
        inside = False
        for ln in lines[cuts[k] - 1:ends[k]]:
            m = _UNDATED_HEADING_RE.match(ln)
            if not inside:      # headings above the entry itself
                inside = _entry_shape(ln) == shape and bool(
                    ENTRY_DATE_RE.match(ln.lstrip(ENTRY_MARKS)))
            elif m and len(m.group(1)) <= level:
                return None
    return cuts[gone[0]], ends[gone[-1]]


def cuts_an_entry(text, first, last):
    """True when lines ``first``..``last`` begin or end inside a dated entry:
    on a line that is neither the start of an entry nor of a heading, list
    item or table row at the entries' own level."""
    cuts, _, n, shape = record_entries(text)
    if not cuts:
        return False
    lines = split_lines(text)
    level = len(shape[0]) if shape[0].startswith("#") else 0

    def ok(line):       # a cut just above this line parts no entry
        if line <= cuts[0] or line > n or line in cuts:
            return True
        ln = lines[line - 1]
        if not ln.strip():      # blank: judged by what follows it
            return ok(line + 1)
        m = _UNDATED_HEADING_RE.match(ln)
        if level:
            return bool(m) and len(m.group(1)) <= level
        kind, indent = _entry_shape(ln)
        return bool(m) or (indent <= shape[1] and (bool(kind) or bool(ENTRY_DATE_RE.match(ln.strip()))))
    return not (ok(first) and ok(last + 1))


# ----------------------------------------------------------------- markdown

_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})(.*)$")
_MARKER_RE = re.compile(r"^\s*<!--\s*(pa:[A-Za-z0-9_-]+)\s*-->\s*$")
_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}(?:\s|$)")
_LIST_RE = re.compile(r"^(\s*)(?:[-*+]|\d{1,9}[.)])\s+(.*)$")
_SPAN_RE = re.compile(r"(?<!`)(`+)(?!`)(.+?)(?<!`)\1(?!`)")
_TABLE_SEP_CELL_RE = re.compile(r"^:?-+:?$")
_COMMENT_RE = re.compile(r"<!--.*?-->")


def _blank(s):
    return " " * len(s)


def _split_lines(text):
    # not str.splitlines: that also breaks on form feeds and U+2028, which
    # would shift every later line number away from what an editor shows
    lines = re.split(r"\r\n|\r|\n", text)
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def _line_states(lines):
    """Classify each line: 'text', 'open' (fence start), 'body' (inside a
    fence), 'close' (fence end). Returns (states, infos) where infos[i] is
    the info string of an 'open' line."""
    states, infos = [], []
    fence = None
    for line in lines:
        m = _FENCE_RE.match(line)
        if fence is None:
            if m and not (m.group(1)[0] == "`" and "`" in m.group(2)):
                fence = m.group(1)
                states.append("open")
                infos.append(m.group(2).strip())
            else:
                states.append("text")
                infos.append("")
        else:
            if (m and m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence)
                    and not m.group(2).strip()):
                fence = None
                states.append("close")
            else:
                states.append("body")
            infos.append("")
    return states, infos


def backticked(text):
    """Contents of the inline code spans in ``text``, in order, stripped:
    ``backticked("see `a/b.md` and ``c d``")`` -> ``["a/b.md", "c d"]``."""
    return [m.group(2).strip() for m in _SPAN_RE.finditer(text) if m.group(2).strip()]


def _indent(ws):
    return len(ws.replace("\t", "    "))


def _list_item(raw, line_no, indent):
    raw = re.sub(r"^\[[ xX]\]\s+", "", raw.strip())
    pos = 0
    lead = []
    sep = re.compile(r"[\s,，、;；*_~\[]*")
    while True:
        pos = sep.match(raw, pos).end()
        m = _SPAN_RE.match(raw, pos)
        if not m:
            break
        if m.group(2).strip():
            lead.append(posix(m.group(2).strip()))
        pos = m.end()
        # a wrapped token: **`x`**, [`x`](x)
        w = re.match(r"(?:\*+|_+|~+)?(?:\]\([^)\n]*\))?(?:\*+|_+|~+)?", raw[pos:])
        pos += w.end()
    if lead:
        text = re.sub(r"^[\s\-—–:：→←|=>]+", "", raw[pos:]).strip()
    else:
        text = raw
    return {"line": line_no, "indent": indent, "raw": raw, "tokens": backticked(raw),
            "lead": lead, "text": text}


def _split_row(line):
    s = line.strip()
    cells, cur = [], []
    i, in_code = 0, None
    while i < len(s):
        c = s[i]
        if c == "\\" and i + 1 < len(s) and s[i + 1] == "|":
            cur.append("|")
            i += 2
            continue
        if c == "`":
            j = i
            while j < len(s) and s[j] == "`":
                j += 1
            ticks = s[i:j]
            if in_code is None:
                if s.find(ticks, j) != -1:
                    in_code = ticks
            elif ticks == in_code:
                in_code = None
            cur.append(ticks)
            i = j
            continue
        if c == "|" and in_code is None:
            cells.append("".join(cur).strip())
            cur = []
        else:
            cur.append(c)
        i += 1
    cells.append("".join(cur).strip())
    if s.startswith("|"):
        cells = cells[1:]
    if s.endswith("|") and not s.endswith("\\|") and cells:
        cells = cells[:-1]
    return cells


def _is_sep_row(cells):
    return bool(cells) and all(_TABLE_SEP_CELL_RE.match(c.replace(" ", "")) for c in cells)


def parse_markers(text):
    """Find ``<!-- pa:NAME -->`` markers and parse the block each applies to.

    A marker counts only when the comment stands alone on its line, outside
    fenced code blocks; a marker quoted in prose or shown inside a code fence
    is ignored. It applies to the next list, table or fenced code block,
    skipping blank lines and at most one heading line. Anything else in
    between (a paragraph, a second heading, another marker) means the marker
    has no block. Unknown ``pa:`` names are returned like known ones.

    Returns a list of dicts in document order:

    marker       "pa:tree", "pa:landing", ... (lower case, with the prefix)
    marker_line  line of the comment
    kind         "list", "table", "code", or "empty" when no block follows
                 (an empty ``pa:authority`` is not the same as none at all)
    start_line   first line of the block (for code: the opening fence)
    end_line     last line of the block (for code: the closing fence);
                 both equal marker_line when kind is "empty"
    items        list:  one dict per item {"line", "indent", "raw", "tokens",
                        "lead", "text"}: ``tokens`` = every backticked string
                        in the item; ``lead`` = the backticked strings that
                        open the item, before any other words; ``text`` =
                        what follows the lead tokens (the description), or
                        the whole item when it does not start with one.
                        Indented continuation lines are folded into the item.
                 table: one list of cell strings per data row; the header row
                        and the ``|---|`` row are removed. Cells are stripped,
                        ``\\|`` is unescaped, a "|" inside backticks does not
                        split. Use ``backticked(cell)`` for the tokens.
                 code:  the lines between the fences, as written
    lines        line number of each entry in ``items``
    header       table: the header cells, or None if the table has no
                 ``|---|`` row (then every row is in ``items``); else None
    info         code: the fence info string (""), else ""

    For ``pa:tree`` / ``pa:protected`` / ``pa:discard`` / ``pa:archive`` /
    ``pa:authority`` lists the governed path or name is ``lead``: an item such
    as "never delete; old items move to `archive/`" has a token but no lead,
    and names no entry. A list ends at the first line that is neither an
    item, an indented continuation, nor a blank line followed by one of those.
    """
    lines = _split_lines(text)
    states, infos = _line_states(lines)
    n = len(lines)
    blocks = []

    def is_marker(i):
        return states[i] == "text" and _MARKER_RE.match(lines[i])

    for i in range(n):
        m = is_marker(i)
        if not m:
            continue
        block = {"marker": m.group(1).lower(), "marker_line": i + 1, "kind": "empty",
                 "start_line": i + 1, "end_line": i + 1, "items": [], "lines": [],
                 "header": None, "info": ""}
        blocks.append(block)
        j = i + 1
        seen_heading = False
        while j < n:
            if states[j] == "text" and not lines[j].strip():
                j += 1
            elif (states[j] == "text" and _HEADING_RE.match(lines[j]) and not seen_heading):
                seen_heading = True
                j += 1
            else:
                break
        if j >= n or is_marker(j):
            continue
        if states[j] == "open":
            k = j + 1
            while k < n and states[k] == "body":
                block["items"].append(lines[k])
                block["lines"].append(k + 1)
                k += 1
            block.update(kind="code", start_line=j + 1, end_line=min(k, n - 1) + 1,
                         info=infos[j])
            continue
        if states[j] != "text":
            continue
        line = lines[j]
        if _LIST_RE.match(line):
            k = j
            last = j
            while k < n:
                if states[k] == "open":
                    # a fenced block inside an item: skip it whole
                    if not lines[k][:1].isspace() or not block["items"]:
                        break
                    k += 1
                    while k < n and states[k] == "body":
                        k += 1
                    last = min(k, n - 1)
                    k += 1
                    continue
                if states[k] != "text" or is_marker(k):
                    break
                cur = lines[k]
                lm = _LIST_RE.match(cur)
                if lm:
                    block["items"].append(_list_item(lm.group(2), k + 1, _indent(lm.group(1))))
                    block["lines"].append(k + 1)
                    last = k
                elif not cur.strip():
                    nxt = k + 1
                    while nxt < n and states[nxt] == "text" and not lines[nxt].strip():
                        nxt += 1
                    if (nxt < n and states[nxt] == "text" and not is_marker(nxt)
                            and (_LIST_RE.match(lines[nxt])
                                 or re.match(r"^(?: {2,}|\t)\S", lines[nxt]))):
                        k = nxt
                        continue
                    break
                elif re.match(r"^(?: {2,}|\t)", cur) and not _HEADING_RE.match(cur):
                    item = block["items"][-1]
                    merged = _list_item(item["raw"] + " " + cur.strip(), item["line"],
                                        item["indent"])
                    block["items"][-1] = merged
                    last = k
                else:
                    break
                k += 1
            block.update(kind="list", start_line=j + 1, end_line=last + 1)
            continue
        if "|" in line:
            nxt_sep = (j + 1 < n and states[j + 1] == "text" and "|" in lines[j + 1]
                       and _is_sep_row(_split_row(lines[j + 1])))
            if line.strip().startswith("|") or nxt_sep:
                rows, nums = [], []
                k = j
                while (k < n and states[k] == "text" and "|" in lines[k]
                       and lines[k].strip() and not is_marker(k)):
                    rows.append(_split_row(lines[k]))
                    nums.append(k + 1)
                    k += 1
                header = None
                if len(rows) >= 2 and _is_sep_row(rows[1]):
                    header = rows[0]
                    rows, nums = rows[2:], nums[2:]
                keep = [(r, ln) for r, ln in zip(rows, nums) if not _is_sep_row(r)]
                block.update(kind="table", start_line=j + 1, end_line=k,
                             items=[r for r, _ in keep], lines=[ln for _, ln in keep],
                             header=header)
    return blocks


def marker_blocks(text, name):
    """The blocks from ``parse_markers(text)`` whose marker is ``name``;
    ``name`` may be given as "tree" or "pa:tree"."""
    want = name.lower()
    if not want.startswith("pa:"):
        want = "pa:" + want
    return [b for b in parse_markers(text) if b["marker"] == want]


def unit_rows(text):
    """Rows of every ``pa:units`` table in ``text``, in document order:
    ``{"unit": "sb", "folder": "projects/sb/", "status": "projects/sb/STATUS.md",
    "line": 12}``.

    Columns are positional (``unit | folder | status file``). A cell is its
    first backticked string, else its plain text, stripped. Tokens are as
    written (a trailing "/" stays); resolving and checking them against the
    disk is the caller's. A row with fewer than three cells, and a ``pa:units``
    marker followed by anything but a table, yields nothing.
    """
    out = []
    for block in parse_markers(text):
        if block["marker"] != "pa:units" or block["kind"] != "table":
            continue
        for cells, line in zip(block["items"], block["lines"]):
            if len(cells) < 3:
                continue
            row = {"line": line}
            for key, cell in zip(("unit", "folder", "status"), cells):
                toks = backticked(cell)
                row[key] = toks[0] if toks else cell.strip(" *_")
            out.append(row)
    return out


# --- tree drawings

_TREE_CONN_RE = re.compile(r"^([\s│┃|]*?)[├└┣┗╰┝+`\\|][\-─━═]{1,4}[ \t]?")
_TREE_PREFIX_RE = re.compile(r"^[\s│┃|]*")
_TREE_CUT_RE = re.compile(r"\s+(?:←|<-|#|//|—|–|->|→|=>)|\t| {2,}|\s+-{1,2}\s+|\s*[:：]\s+")
_PLACEHOLDER_RE = re.compile(r"<[^<>]*>|\[[^\[\]]*\]|\{[^{}]*\}|\*|\.\.\.|…")


def parse_tree(lines):
    """Read a directory tree drawn as text (box-drawing ``├── └── │``, ASCII
    ``|-- +-- `--``, or plain indentation) into full paths.

    ``lines`` is the content of a code block. Returns a list of dicts in
    order: {"path": relpath built from the drawing's own nesting, "index":
    0-based index into ``lines``, "is_dir": the name was written with a
    trailing "/", "placeholder": the path has a ``<placeholder>``,
    ``[placeholder]``, ``{placeholder}``, ``*`` or ``...`` in it}.

    The text after the name (``← note``, ``# note``, two or more spaces then
    a note, `` - note``, ``(note)`` after a name ending in "/" or an
    extension) is dropped. When the drawing starts with a single top line
    that everything else hangs under (``project/`` or ``.``), that line is
    taken as the project root and is not part of the paths.
    """
    found = []
    for idx, raw in enumerate(lines):
        line = raw.replace("\t", "    ").rstrip()
        if not line.strip():
            continue
        m = _TREE_CONN_RE.match(line)
        if m:
            rest = line[m.end():]
            col = m.end() + (len(rest) - len(rest.lstrip()))
            rest = rest.lstrip()
        else:
            pm = _TREE_PREFIX_RE.match(line)
            rest = line[pm.end():]
            col = pm.end()
        if not rest:
            continue
        cut = _TREE_CUT_RE.search(rest)
        name = rest[:cut.start()] if cut else rest
        pm = re.match(r"^(.*?(?:/|\.[A-Za-z0-9]{1,8}))\s*[(（].*[)）]$", name)
        if pm:
            name = pm.group(1)
        name = name.strip().strip("`*\"'").strip()
        if not name or name in ("...", "…"):
            continue
        is_dir = name.endswith("/")
        name = name.strip("/")
        if not name:
            continue
        found.append((col, name, is_dir, idx))
    if not found:
        return []
    root_label = False
    first_col = found[0][0]
    if found[0][1] == ".":
        root_label = True
    elif len(found) > 1 and all(c > first_col for c, _, _, _ in found[1:]):
        root_label = True
    out = []
    stack = []
    for n, (col, name, is_dir, idx) in enumerate(found):
        while stack and stack[-1][0] >= col:
            stack.pop()
        if n == 0 and root_label:
            stack.append((col, None))
            continue
        parts = [s for _, s in stack if s is not None] + [name]
        stack.append((col, name))
        path = "/".join(parts)
        if ".." in path.split("/"):
            continue
        out.append({"path": path, "index": idx, "is_dir": is_dir,
                    "placeholder": bool(_PLACEHOLDER_RE.search(path))})
    return out


# --- path tokens

_KNOWN_EXTS = frozenset("""
md markdown txt rst json jsonl yaml yml toml ini cfg conf csv tsv xml html htm css scss less
py pyi ipynb m mlx slx slxc mat js mjs cjs ts tsx jsx vue svelte sh bash zsh fish ps1 bat cmd
c h cc cpp hpp cs java kt swift go rs rb php pl lua r jl f90 sql dart scala
tex bib sty cls bst pdf doc docx ppt pptx pptm xls xlsx xlsm odt ods odp rtf epub key pages numbers
png jpg jpeg gif svg webp bmp tif tiff ico eps ps heic psd ai sketch fig drawio
mp3 mp4 mov wav m4a avi mkv zip tar gz tgz bz2 xz 7z rar
lock log bak tmp env plist service timer db sqlite pem crt cer
kicad_pcb kicad_sch kicad_pro sch brd asc cir net sp lib gbr drl step stp stl dxf dwg
v sv vhd vhdl mk cmake gradle properties proto graphql dockerfile
""".split())
_KNOWN_BARE_NAMES = frozenset([
    "Makefile", "Dockerfile", "LICENSE", "README", "CHANGELOG", "Gemfile", "Procfile",
    "Rakefile", "Justfile", "Vagrantfile", "Brewfile", "CODEOWNERS", "NOTICE", "AUTHORS",
])
_KNOWN_DOT_NAMES = frozenset([
    ".env", ".git", ".venv", ".idea", ".codex", ".grok", ".tox", ".nox", ".npmrc", ".nvmrc",
    ".netrc", ".zshrc", ".vimrc", ".ssh", ".aws", ".claude", ".agents", ".github", ".vscode",
    ".cursor", ".husky", ".devcontainer", ".config", ".cache",
])
# how a one-word dot name that is a file usually ends (.gitignore, .eslintrc)
_DOTFILE_TAIL_RE = re.compile(r"(?:ignore|rc|config|attributes|modules|keep|file|profile)$", re.I)
# Extensions that are also everyday attribute names, and the objects such
# attributes hang on: `process.env`, `console.log`, `this.key` are not files.
_WORD_EXTS = frozenset("env key pages numbers service timer net lib lock log db fig cmd proto".split())
_OBJECT_WORDS = frozenset("""
this self process os sys math console config cfg item items obj object req res ctx user window
document module exports json event err args opts options params props state env payload response
request result node input output msg message meta settings client session logger
""".split())
_CATEGORY_RE = re.compile(r"^[a-z-]{2,8}\.[A-Z]{2}$")       # `cs.AI`: a subject class, not a file
_NUMERIC_RE = re.compile(r"^\d+(?:\.\d+)+/?$")             # `10.1109/`, `3.14`
_EXT_LIST_RE = re.compile(r"^\.[A-Za-z0-9]{1,6}(?:\s*[+/&]\s*\.[A-Za-z0-9]{1,6})+$")   # `.m+.slx`
_COMMAND_WORDS = frozenset("""
python python3 pip pip3 uv uvx pipx node npm npx pnpm yarn bun deno git gh cp mv rm ls cd cat
bash sh zsh make cmake docker cargo go ruby java javac gcc clang claude codex open echo grep
rg find curl wget sed awk mkdir touch chmod chown ln tar unzip zip brew apt sudo source export
matlab octave latexmk xelatex pdflatex lualatex bibtex biber pandoc ssh scp rsync kill launchctl
crontab osascript import from def class return if for while run exec test pytest tree head tail
less more diff patch sort wc tee xargs env set unset alias which cls dir copy del
""".split())
_SLASH_WORDS = frozenset([
    "and/or", "yes/no", "true/false", "on/off", "input/output", "read/write", "client/server",
    "his/her", "he/she", "km/h", "pass/fail", "start/stop", "open/close", "before/after",
    "in/out", "up/down", "left/right", "push/pull", "add/remove", "get/set", "tcp/ip",
    "ci/cd", "ui/ux", "either/or", "w/o", "n/a",
])
_TOKEN_BAD_CHARS = frozenset("*?[]{}<>|$%\"'`=;,()&!^#\\:")
_DOMAIN_RE = re.compile(r"^[\w-]+(?:\.[\w-]+)*\.(?:com|org|net|io|dev|ai|cn|app|co|edu|gov|me|ly|xyz)$",
                        re.I)
_LINE_SUFFIX_RE = re.compile(r"^(.*?):\d+(?:[-:]\d+)?$")
_REF_DEF_RE = re.compile(r"^\s{0,3}\[([^\]^][^\]]*)\]:\s*(<[^>]*>|\S+)")
_HTML_ATTR_RE = re.compile(r"\b(?:src|href)\s*=\s*(?:\"([^\"]*)\"|'([^']*)')", re.I)
_IMPORT_RE = re.compile(r"(?:^|(?<=\s))@([^\s@]+)")
_IMPORT_STOP_RE = re.compile(r"[,;，。；：、）)】》\"'`]")


def _ext_of(name):
    dot = name.rfind(".")
    return name[dot + 1:].lower() if dot > 0 else ""


def _path_shape(s, spaced=False):
    """``s`` if it reads as a relative path, else None. ``spaced`` applies the
    stricter test used for a string containing white space."""
    if not s or len(s) > 300 or s[0] in "/~@-+":
        return None
    if any(c in _TOKEN_BAD_CHARS for c in s) or "…" in s or "..." in s or "//" in s:
        return None
    if re.search(r"YYYY|XXX|NNN", s) or _NUMERIC_RE.match(s) or _EXT_LIST_RE.match(s):
        return None
    segs = [x for x in s.split("/") if x]
    if any(x != x.strip() for x in segs) or not [x for x in segs if x not in (".", "..")]:
        return None
    trailing = s.endswith("/")
    last = segs[-1]
    known_ext = _ext_of(last) in _KNOWN_EXTS
    if spaced:
        return s if (trailing or known_ext) else None
    if len(segs) > 1 or (s.startswith("./") or s.startswith("../")):
        named = [x for x in segs if x not in (".", "..")]
        if _DOMAIN_RE.match(segs[0]):
            return None
        if all(x.isdigit() for x in named):
            return None
        if not trailing and not known_ext and all(len(x) <= 2 for x in named):
            return None
        if s.casefold() in _SLASH_WORDS:
            return None
        return s
    if trailing:
        return s
    if last in _KNOWN_BARE_NAMES:
        return s
    if s.startswith("."):
        if re.match(r"^\.[A-Za-z0-9_-]+$", s):
            # one word after the dot: a dot file, or a bare extension / an
            # attribute (`.pdf`, `.length`)
            if s.lower() in _KNOWN_DOT_NAMES or (len(s) > 6 and _DOTFILE_TAIL_RE.search(s)):
                return s
            return None
        return s
    if not known_ext or _CATEGORY_RE.match(last):
        return None
    stem = last[:last.rfind(".")]
    if _ext_of(last) in _WORD_EXTS and stem in _OBJECT_WORDS:
        return None
    return s


def _arg_shape(word):
    """A word of a command line that names a path, else None."""
    w = _LINE_SUFFIX_RE.sub(r"\1", word)
    if _path_shape(w) is None:
        return None
    segs = [x for x in w.split("/") if x]
    if len(segs) > 1:
        if (w.endswith("/") or _ext_of(segs[-1]) in _KNOWN_EXTS or w.startswith("./")
                or w.startswith("../") or (segs[0].startswith(".") and segs[0] not in (".", ".."))):
            return w
        return None
    return w


def _span_tokens(span):
    """Path tokens named by the content of one inline code span."""
    s = posix(span.strip())
    if not s or "\n" in s:
        return []
    if not re.search(r"\s", s):
        tok = _path_shape(_LINE_SUFFIX_RE.sub(r"\1", s))
        return [tok] if tok else []
    words = s.split()
    is_cmd = (words[0].lower() in _COMMAND_WORDS or words[0].startswith(("./", "$"))
              or any(w.startswith("-") and len(w) > 1 for w in words[1:])
              or any(c in s for c in "|><;=&")
              or sum(1 for w in words if _ext_of(w.rstrip("/").split("/")[-1]) in _KNOWN_EXTS) > 1)
    if is_cmd:
        return [t for t in (_arg_shape(w) for w in words) if t]
    tok = _path_shape(s, spaced=True)
    return [tok] if tok else []


def _link_target(raw):
    t = raw.strip()
    if t.startswith("<") and t.endswith(">"):
        t = t[1:-1].strip()
    if not t or t.startswith("#") or re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", t):
        return None
    t = t.split("#", 1)[0].split("?", 1)[0]
    try:
        t = posix(unquote(t, errors="strict"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not t or t[0] in "/~" or "\\" in t or any(c in t for c in "<>*{}|$"):
        return None
    if "/" not in t and "." not in t:
        return None
    return t


def _links_in(line):
    """(col, raw target) for each inline ``[text](target)`` in ``line``."""
    out = []
    pos = 0
    while True:
        i = line.find("](", pos)
        if i == -1:
            break
        j = i + 2
        depth = 1
        while j < len(line):
            c = line[j]
            if c == "(":
                depth += 1
            elif c == ")":
                depth -= 1
                if depth == 0:
                    break
            j += 1
        if j >= len(line):
            pos = i + 2
            continue
        inner = line[i + 2:j].strip()
        m = re.match(r"^(<[^>]*>)(?:\s+.*)?$", inner)
        if m:
            inner = m.group(1)
        else:
            inner = re.sub(r"\s+(?:\"[^\"]*\"|'[^']*'|\([^)]*\))$", "", inner)
        out.append((i + 2, inner))
        pos = j + 1
    return out


def _token_skipped(tok):
    parts = [p for p in tok.split("/") if p not in ("", ".", "..")]
    return bool(parts) and is_skipped("/".join(parts), "")


def path_tokens(text):
    """Every reference to a project path written in a markdown rule file.

    Returns a list of ``(token, line_no, kind)`` in reading order. ``token``
    is the path as written (a trailing "/" and a leading "./" or "../" are
    kept; a ``:123`` line suffix, a ``#fragment`` and a ``?query`` are
    removed); resolve it with ``join_rel``. ``kind`` is one of:

    "backtick"  an inline code span that reads as a relative path: it has a
                "/" (``data/raw``, ``notes/``), or a known file extension
                (``STATUS.md``), or is a dotfile / well-known bare name
                (``.gitignore``, ``Makefile``). A span holding a command
                (``python3 tools/check.py --all``, ``cp a.md docs/b.md``)
                yields its path-like arguments instead; a span with spaces
                that is not a command counts as one path when it ends in a
                known extension or "/" (``draft v2.md``).
    "link"      the target of ``[text](target)``, ``![alt](target)``, a
                reference definition ``[id]: target`` or an HTML ``src`` /
                ``href``. Percent-encoding is decoded (``my%20file.md`` ->
                ``my file.md``); ``<a b.md>`` angle form is unwrapped.
    "import"    an ``@path`` import in running text (not in code).
    "tree"      an entry of a tree drawn in a fenced code block that follows
                a ``pa:tree`` marker, as a full path from the drawing's own
                nesting (see ``parse_tree``); directories end in "/".

    Never returned: URLs and anything with a scheme, bare domains, absolute
    paths, "~" paths, Windows paths, glob patterns, ``<placeholders>``,
    ``[placeholders]``, ``{placeholders}``, ``$VARIABLES``, bare extensions
    (``.pdf``), dotted identifiers that are not file names
    (``payload.parts``), option-like and ``@scoped`` strings, word pairs such
    as ``and/or`` or ``1/2``, names that ``is_skipped`` (``.git/``,
    ``node_modules/``), anything inside an HTML comment, and anything inside
    a fenced code block other than a ``pa:tree`` drawing. Tree lines holding
    a placeholder are skipped.

    Pure text function: nothing is checked against the disk, and ".." tokens
    are returned as written (whether they leave the root depends on the file
    that holds them).
    """
    lines = _split_lines(text)
    states, _ = _line_states(lines)
    out = []
    tree_lines = {}
    for block in parse_markers(text):
        if block["marker"] == "pa:tree" and block["kind"] == "code":
            for ent in parse_tree(block["items"]):
                if ent["placeholder"] or _token_skipped(ent["path"]):
                    continue
                tok = ent["path"] + ("/" if ent["is_dir"] else "")
                tree_lines.setdefault(block["lines"][ent["index"]], []).append(tok)
    in_comment = False
    for idx, line in enumerate(lines):
        no = idx + 1
        if states[idx] != "text":
            for tok in tree_lines.get(no, ()):
                out.append((tok, no, "tree"))
            continue
        # blank out HTML comments, keeping columns
        if in_comment:
            end = line.find("-->")
            if end == -1:
                continue
            line = _blank(line[:end + 3]) + line[end + 3:]
            in_comment = False
        line = _COMMENT_RE.sub(lambda m: _blank(m.group(0)), line)
        start = line.find("<!--")
        if start != -1:
            line = line[:start]
            in_comment = True
        found = []
        pieces = []
        pos = 0
        for m in _SPAN_RE.finditer(line):
            for tok in _span_tokens(m.group(2)):
                found.append((m.start(), tok, "backtick"))
            pieces.append(line[pos:m.start()])
            pieces.append(_blank(m.group(0)))
            pos = m.end()
        pieces.append(line[pos:])
        masked = "".join(pieces)     # code spans blanked: no links or imports inside them
        for col, raw in _links_in(masked):
            tok = _link_target(raw)
            if tok:
                found.append((col, tok, "link"))
        m = _REF_DEF_RE.match(masked)
        if m:
            tok = _link_target(m.group(2))
            if tok:
                found.append((m.start(2), tok, "link"))
        for m in _HTML_ATTR_RE.finditer(masked):
            tok = _link_target(m.group(1) if m.group(1) is not None else m.group(2))
            if tok:
                found.append((m.start(), tok, "link"))
        for m in _IMPORT_RE.finditer(masked):
            raw = m.group(1)
            stop = _IMPORT_STOP_RE.search(raw)
            if stop:
                raw = raw[:stop.start()]
            raw = raw.rstrip(".:!?")
            if not raw:
                continue
            tok = _path_shape(raw)
            if tok and ("/" in tok or "." in tok):
                found.append((m.start(), tok, "import"))
        found.sort(key=lambda x: x[0])
        for _, tok, kind in found:
            if not _token_skipped(tok):
                out.append((tok, no, kind))
    return out


# --------------------------------------------------------------- rule files

def resolve_entry_file(root):
    """Find the project's entry rule file.

    Looks, in order, for ``CLAUDE.md``, ``.claude/CLAUDE.md``, ``AGENTS.md``
    and ``.claude/AGENTS.md`` at the root; the first that leads to a regular file inside
    the root decides. A symlink is resolved in either direction
    (``CLAUDE.md -> AGENTS.md`` or ``AGENTS.md -> CLAUDE.md``).

    Returns ``(real, aliases)``: ``real`` is the relpath of the actual file
    (the one to read and edit), ``aliases`` the other candidate names that
    are symlinks or hard links to that same file, spelled as on disk.
    Examples: ("CLAUDE.md", ["AGENTS.md"]); ("AGENTS.md", ["CLAUDE.md"]);
    ("CLAUDE.md", []) when AGENTS.md is absent or a separate file;
    ("AGENTS.md", []) for a project that has only AGENTS.md. A project has
    no CLAUDE.md at the root exactly when "CLAUDE.md" is neither ``real``
    nor in ``aliases``.

    Returns ``None`` when no candidate exists, or every one is a dangling
    link, a directory, or a link to a file outside the root.
    """
    root = str(root)
    found = []
    for cand in ENTRY_CANDIDATES:
        disk = _on_disk_name(root, cand)
        if disk is None:
            continue
        real = _real_rel(root, disk)
        if real is not None:
            found.append((disk, real))
    if not found:
        return None
    real = found[0][1]
    real_abs = os.path.join(root, real)
    aliases = []
    for disk, target in found:
        if disk == real:
            continue
        same = target == real
        if not same:
            try:
                same = os.path.samefile(os.path.join(root, disk), real_abs)
            except OSError:
                same = False
        if same and disk not in aliases:
            aliases.append(disk)
    return real, aliases


def _frontmatter_has_paths(text):
    lines = _split_lines(text)
    if not lines or lines[0].strip() != "---":
        return False
    for line in lines[1:]:
        if line.strip() == "---":
            return False
        if re.match(r"^paths\s*:", line):
            return True
    return False


def _new_areas():
    return {"archive": [], "protected": [], "discard": []}


def _area_dir(root, scope, tok):
    """Root-relative directory named by a ``pa:archive`` token: read against
    the folder the rule file governs, then against the root; the one that
    exists wins. Spelled as on disk when it exists. None if unusable."""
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
        rel = join_rel(base, t)
        if rel and rel not in cands:
            cands.append(rel)
    for rel in cands:
        disk = _on_disk_name(root, rel)
        if disk is not None:
            return disk
    return cands[0] if cands else None


def _add_areas(root, scope, text, areas):
    for block in parse_markers(text):
        name = block["marker"]
        if block["kind"] != "list" or name not in ("pa:archive", "pa:protected", "pa:discard"):
            continue
        for item in block["items"]:
            for tok in item["lead"]:
                tok = tok.strip()
                if not tok:
                    continue
                if name == "pa:archive":
                    rel = _area_dir(root, scope, tok)
                    if rel and rel not in areas["archive"]:
                        areas["archive"].append(rel)
                    continue
                pairs = [(tok, scope)]
                if scope and name == "pa:protected":
                    pairs.append((tok, ""))
                for pair in pairs:
                    if pair not in areas[name[3:]]:
                        areas[name[3:]].append(pair)


def rule_areas(root, config=None, details=None):
    """What the project's rule files set aside with ``pa:archive``,
    ``pa:protected`` and ``pa:discard`` lists (only the backticked token that
    opens a list item counts).

    Returns ``{"archive": [relpath, ...], "protected": [(glob, scope), ...],
    "discard": [(glob, scope), ...]}`` in the order of the rule files:

    archive    directories. A token is read against the folder its rule file
               governs and then against the root; the reading that exists on
               disk wins and is returned in the disk's spelling.
    protected  globs for ``scoped_glob_match``. ``scope`` is the folder the
               rule file governs ("" = the project; the rule file's own
               folder for a nested ``CLAUDE.md``). A glob written in a nested
               rule file is listed under both readings, relative to that
               folder and relative to the root, so that nothing either
               reading protects is touched.
    discard    globs with their scope, one reading only.

    ``details`` is the result of ``rule_file_details`` when the caller has it
    already. Match with ``scoped_glob_match``; protection checks should pass
    ``case_sensitive=False``.
    """
    root = str(root)
    if details is None:
        details = rule_file_details(root, config=config)
    areas = _new_areas()
    for d in details:
        try:
            text = read_text(os.path.join(root, d["path"]))[0]
        except OSError:
            continue
        _add_areas(root, d.get("scope", ""), text, areas)
    return areas


def rule_file_details(root, extra=(), config=None):
    """The project's rule files with how each one is reached.

    Returns a list of dicts in the order of ``find_rule_files``:

    path       relpath of the real file (symlinks resolved); each file once
    via        "entry" | "nested" | "rules" | "import" | "routed" | "extra"
    source     relpath of the rule file that led here (import / routed), else None
    depth      import depth: 0 unless via is "import" (1..MAX_IMPORT_DEPTH)
    always_on  True if the file loads in every session: the entry file,
               ``.claude/rules`` files without ``paths:`` frontmatter, and
               files imported by an always-on file
    aliases    entry file only: other names for it (see resolve_entry_file)
    scope      the folder whose content the file's markers and relative
               paths are about: its own folder for a rule file that sits in
               a subfolder under the entry file's name (a nested
               ``CLAUDE.md``, however it was reached), the importing file's
               scope for an import, "" (the project) for everything else

    Order and membership:
    1. the entry file (``resolve_entry_file``);
    2. nested rule files: every file below the root named like the entry
       file ("CLAUDE.md", plus the entry's own name and aliases, so a
       project that keeps AGENTS.md with a CLAUDE.md link is followed the
       same way in sub-folders), sorted by path. Not looked for: under a
       dot-directory, inside a nested repository, inside an archive area
       (``pa:archive``) or a protected directory (``pa:protected``), and
       where a ``rule_scan_exclude`` glob of the config matches. Archive and
       protected areas are those declared by the entry file, by the files
       reached from it through 3-5, and by nested rule files higher up. A
       template or a copy of another project kept in such a place is
       therefore not a rule file unless ``pa:rules`` lists it;
    3. ``.claude/rules/**/*.md``, sorted;
    4. files pulled in by ``@path`` imports in any rule file, resolved
       against the importing file's directory and then the root, to
       ``MAX_IMPORT_DEPTH`` levels;
    5. files named in a list or table after a ``pa:rules`` marker in any rule
       file (in a list only the backticked token that opens an item counts;
       a directory stands for the ``.md`` files below it), resolved against
       the root and then the naming file's directory;
    6. ``extra`` relpaths (the ``--rule-file`` option).
    Imports and ``pa:rules`` lists inside files added by 4-6 are followed too.

    Left out: files that do not exist, lie outside the root, are skipped
    (``is_skipped``), sit inside a nested repository (found by 2 and 3), are
    credential-like, or are not text.
    """
    root = str(root)
    if config is None:
        config = load_config(root)
    # The entry file and what it leads to say where nested rule files are
    # not looked for, so they are read first, without the nested ones.
    areas = _new_areas()
    for d in _rule_files(root, (), config, None):
        try:
            _add_areas(root, d["scope"], read_text(os.path.join(root, d["path"]))[0], areas)
        except OSError:
            pass
    return _rule_files(root, extra, config, areas)


def _rule_files(root, extra, config, areas):
    """``rule_file_details`` proper. ``areas`` = None leaves nested rule
    files out; otherwise it holds the archive and protected areas known so
    far and grows as nested rule files are accepted."""
    st_rel = state_rel(root, config)
    out = []
    seen = set()
    scopes = {}
    names = set(["CLAUDE.md"])

    def usable(rel):
        real = _real_rel(root, rel) if rel else None
        if (real is None or real in seen or is_skipped(real, st_rel)
                or is_credential(real, st_rel)
                or not is_text_file(os.path.join(root, real))):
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

    entry = resolve_entry_file(root)
    if entry:
        add(entry[0], "entry", always_on=True, aliases=entry[1])
        names.update(n.rsplit("/", 1)[-1] for n in [entry[0]] + entry[1]
                     if "/" not in n or n.startswith(".claude/"))
    names_cf = set(n.casefold() for n in names)
    rules_prefix = RULES_DIR + "/"
    nested, rules = [], []
    for e in iter_entries(root, config, nested=False):
        if e.kind == "dir":
            continue
        base = e.rel.rsplit("/", 1)[-1]
        if e.rel.startswith(rules_prefix) and base.lower().endswith(".md"):
            rules.append(e.rel)
        elif areas is not None and "/" in e.rel and base.casefold() in names_cf:
            nested.append(e.rel)

    def text_of(rel):
        try:
            return read_text(os.path.join(root, rel))[0]
        except OSError:
            return None

    exclude = [g for g in config.get("rule_scan_exclude") or () if isinstance(g, str)]
    accepted = []
    # parents before children: a folder's rule file may set aside areas below it
    for rel in sorted(nested, key=lambda r: (r.count("/"), r.split("/"))):
        folder = rel.rsplit("/", 1)[0]
        if (any(p.startswith(".") for p in folder.split("/"))
                or glob_match_any(exclude, rel, case_sensitive=False)
                or any(folder == a or folder.startswith(a + "/") for a in areas["archive"])
                or scoped_glob_match(areas["protected"], folder, case_sensitive=False)):
            continue
        real = usable(rel)
        if real is None:
            continue
        accepted.append(rel)
        text = text_of(real)
        if text is not None:
            _add_areas(root, folder, text, areas)
    for rel in sorted(accepted, key=lambda r: r.split("/")):
        add(rel, "nested")
    for rel in sorted(rules, key=lambda r: r.split("/")):
        d = add(rel, "rules", always_on=True)
        if d:
            text = text_of(rel)
            if text is not None:
                d["always_on"] = not _frontmatter_has_paths(text)

    def resolve(tok, base_rel, root_first):
        base_dir = base_rel.rsplit("/", 1)[0] if "/" in base_rel else ""
        cands = [join_rel("", tok), join_rel(base_dir, tok)]
        if not root_first:
            cands.reverse()
        for c in cands:
            if c and os.path.lexists(os.path.join(root, c)) and inside_root(root, c):
                return c
        return None

    def expand_imports(d):
        if d["depth"] >= MAX_IMPORT_DEPTH:
            return
        text = text_of(d["path"])
        if text is None:
            return
        for tok, _, kind in path_tokens(text):
            if kind == "import":
                add(resolve(tok, d["path"], False), "import", d["path"], d["depth"] + 1,
                    d["always_on"])

    def expand_routed(d):
        text = text_of(d["path"])
        if text is None:
            return
        for block in parse_markers(text):
            if block["marker"] != "pa:rules":
                continue
            toks = []
            if block["kind"] == "list":
                for item in block["items"]:
                    toks.extend(item["lead"])
            elif block["kind"] == "table":
                for row in block["items"]:
                    for cell in row:
                        toks.extend(backticked(cell))
            for tok in toks:
                rel = resolve(tok, d["path"], True)
                if rel is None:
                    continue
                if os.path.isdir(os.path.join(root, rel)):
                    prefix = rel + "/"
                    below = [e.rel for e in iter_entries(root, config, nested=False)
                             if e.rel.startswith(prefix) and e.rel.lower().endswith(".md")]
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
    for rel in extra or ():
        clean = norm_rel(rel) if isinstance(rel, str) else None
        if clean:
            add(clean, "extra")
    settle()
    return out


def find_rule_files(root, extra=(), config=None):
    """Ordered relpaths of the project's rule files: the entry file, nested
    CLAUDE.md files, ``.claude/rules/**/*.md``, ``@imports`` found in rule
    files (to depth ``MAX_IMPORT_DEPTH``), files listed under a ``pa:rules``
    marker, then ``extra``. Real files only, each once; an alias such as an
    ``AGENTS.md`` link is not listed. See ``rule_file_details`` for the exact
    rules and for how each file is reached. ``[]`` when the project has no
    rule file."""
    return [d["path"] for d in rule_file_details(root, extra, config)]


# ------------------------------------------------------------- command line

def main(argv=None):
    """Small inspection commands; the other scripts import this module."""
    ap = argparse.ArgumentParser(
        prog="pa_common.py",
        description="Shared helpers for the project-architect scripts. "
                    "The sub-commands below only read; they are for inspection.")
    sub = ap.add_subparsers(dest="cmd")
    for name, text in (("config", "print the effective settings"),
                       ("rule-files", "list the rule files and how each is reached"),
                       ("fingerprint", "print the project fingerprint")):
        p = sub.add_parser(name, help=text)
        p.add_argument("--root", required=True, help="project folder")
    sub.add_parser("redact", help="copy stdin to stdout through the redaction function")
    args = ap.parse_args(argv)
    if args.cmd is None:
        ap.print_help()
        return 0
    if args.cmd == "redact":
        sys.stdout.write(redact(sys.stdin.read()))
        return 0
    if not os.path.isdir(args.root):
        sys.stderr.write("not a directory: %s\n" % args.root)
        return 2
    try:
        if args.cmd == "config":
            print(json.dumps(load_config(args.root), ensure_ascii=False, indent=2))
        elif args.cmd == "rule-files":
            print(json.dumps(rule_file_details(args.root), ensure_ascii=False, indent=2))
        else:
            print(fingerprint(args.root))
    except ConfigError as e:
        sys.stderr.write("%s\n" % e)
        return 4
    return 0


if __name__ == "__main__":
    sys.exit(main())
