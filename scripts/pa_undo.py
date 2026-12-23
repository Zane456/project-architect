#!/usr/bin/env python3
"""Reverse one project-architect run from its journal.

    python3 pa_undo.py --root <project> <run_id> [--dry-run]

The journal is replayed last step first. Moved files and folders go back,
edited files get their pre-run bytes and modification time back, discarded
items return from the trash, symlinks get their old target, and folders the
run created are removed if they are empty. A file edited after the run is
left alone together with every other step of the action it belongs to, so
references and the files they point at stay consistent; it is listed as a
conflict, the exit code is 1 and the run is not marked as undone. Nothing is
deleted: a file the run created is moved into the run's trash.

Exit codes: 0 undone, 1 conflicts (not complete), 2 refused (unknown run,
already undone, another run holds the lock).

This file also holds the layer pa_apply.py is built on: the disk and
dry-run "worlds", the journal reader and the reversal of one journaled step.
Standard library only, Python 3.9+.
"""
import argparse
import difflib
import errno
import hashlib
import json
import os
import stat as stat_mod
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import pa_common as pc  # noqa: E402

EXIT_OK, EXIT_CONFLICT, EXIT_REFUSED = 0, 1, 2
JOURNAL_VERSION = 1


# -------------------------------------------------------------------- paths

def under(path, base):
    """True if relpath ``path`` is ``base`` or lies inside it."""
    return path == base or path.startswith(base + "/")


def parent_of(rel):
    return rel.rsplit("/", 1)[0] if "/" in rel else ""


def join(*parts):
    return "/".join(p for p in parts if p)


def sha1_bytes(data):
    return hashlib.sha1(data).hexdigest()


# ------------------------------------------------------------------- worlds

class Disk(object):
    """The project on disk. Every path is a relpath under the root."""

    dry = False

    def __init__(self, root):
        self.root = os.path.abspath(str(root))

    def path(self, rel):
        return os.path.join(self.root, *rel.split("/")) if rel else self.root

    # --- reading

    def kind(self, rel):
        """None, "file", "dir", "symlink" or "other"; never follows the last
        component."""
        try:
            mode = os.lstat(self.path(rel)).st_mode
        except (OSError, ValueError):
            return None
        if stat_mod.S_ISLNK(mode):
            return "symlink"
        if stat_mod.S_ISDIR(mode):
            return "dir"
        if stat_mod.S_ISREG(mode):
            return "file"
        return "other"

    def listdir(self, rel):
        try:
            return sorted(os.listdir(self.path(rel)))
        except OSError:
            return []

    def read_bytes(self, rel):
        with open(self.path(rel), "rb") as f:
            return f.read()

    def readlink(self, rel):
        return os.readlink(self.path(rel))

    def times(self, rel):
        st = os.lstat(self.path(rel))
        return st.st_atime_ns, st.st_mtime_ns

    def size(self, rel):
        return os.lstat(self.path(rel)).st_size

    def sha1(self, rel):
        return pc.sha1_file(self.path(rel))

    def is_text(self, rel):
        return pc.is_text_file(self.path(rel))

    def confined(self, rel):
        """True if ``rel`` stays inside the root once its parent directories
        are resolved (the last component is not followed)."""
        return pc.inside_root(self.root, rel, follow=False)

    def same_entry(self, a, b):
        """True if ``a`` and ``b`` are two spellings of one directory entry
        (a case-only or normalisation-only difference on a disk that ignores
        it)."""
        if a == b or parent_of(a) != parent_of(b):
            return False
        na, nb = a.rsplit("/", 1)[-1], b.rsplit("/", 1)[-1]
        if pc.nfc(na).casefold() != pc.nfc(nb).casefold():
            return False
        names = self.listdir(parent_of(a))
        return (na in names) != (nb in names)

    # --- writing

    def mkdir(self, rel):
        os.mkdir(self.path(rel))

    def rename(self, src, dst):
        if self.kind(dst) is not None and not self.same_entry(src, dst):
            raise FileExistsError(errno.EEXIST, "destination exists", self.path(dst))
        os.rename(self.path(src), self.path(dst))

    def write_bytes(self, rel, data):
        """Replace the content of an existing file, keeping its mode. Atomic
        unless the file has several hard links (those stay joined)."""
        target = self.path(rel)
        st = os.stat(target)
        if st.st_nlink > 1:
            with open(target, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            return
        tmp = "%s.pa-tmp-%d" % (target, os.getpid())
        try:
            with open(tmp, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp, stat_mod.S_IMODE(st.st_mode))
            os.replace(tmp, target)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def create_bytes(self, rel, data):
        """Create a file that must not exist yet."""
        target = self.path(rel)
        with open(target, "xb") as f:
            try:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            except BaseException:
                # our own half-written file, created a moment ago
                try:
                    os.unlink(target)
                except OSError:
                    pass
                raise

    def set_link(self, rel, target):
        path = self.path(rel)
        tmp = "%s.pa-tmp-%d" % (path, os.getpid())
        os.symlink(target, tmp)
        try:
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def utime(self, rel, atime_ns, mtime_ns):
        path = self.path(rel)
        if os.utime in os.supports_follow_symlinks:
            os.utime(path, ns=(atime_ns, mtime_ns), follow_symlinks=False)
        elif not os.path.islink(path):
            os.utime(path, ns=(atime_ns, mtime_ns))

    def rmdir(self, rel):
        os.rmdir(self.path(rel))

    def makedirs(self, rel):
        """Create ``rel`` and its missing parents; returns the created ones,
        outermost first."""
        made = []
        cur = ""
        for part in rel.split("/") if rel else []:
            cur = join(cur, part)
            if self.kind(cur) is None:
                self.mkdir(cur)
                made.append(cur)
        return made


def _is_case_insensitive(root):
    """True when the filesystem holding ``root`` is case-insensitive.
    Read-only: inspects existing entries in ``root`` or its ancestors on the
    same device without writing anything."""
    cur = os.path.realpath(root)
    try:
        root_dev = os.lstat(cur).st_dev
    except OSError:
        return sys.platform in ("darwin", "win32")
    for _ in range(16):
        try:
            st = os.lstat(cur)
        except OSError:
            break
        if st.st_dev != root_dev:
            break
        try:
            names = os.listdir(cur)
        except OSError:
            names = []
        name_set = set(names)
        for name in names:
            swapped = name.swapcase()
            if swapped == name or swapped in name_set:
                continue
            try:
                s1 = os.lstat(os.path.join(cur, name))
            except OSError:
                continue
            try:
                s2 = os.lstat(os.path.join(cur, swapped))
            except OSError:
                return False
            return (s1.st_dev, s1.st_ino) == (s2.st_dev, s2.st_ino)
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return sys.platform in ("darwin", "win32")


class Shadow(Disk):
    """The project as it would be: same interface, every change stays in
    memory. Used for --dry-run, so that a later action sees what an earlier
    one would have done while the disk is never written."""

    dry = True

    def __init__(self, root, case_insensitive=None):
        Disk.__init__(self, root)
        self._ci = (_is_case_insensitive(self.root) if case_insensitive is None
                    else bool(case_insensitive))
        self.moves = []         # (src_parts, dst_kparts, src_kparts), in order
        self.files = {}         # _k(rel) -> bytes (created or rewritten)
        self.dirs = set()       # _k(rel) of virtual directories created
        self.links = {}         # _k(rel) -> link text
        self.gone = set()       # _k(rel) of virtual paths removed
        self.stamp = {}         # _k(rel) -> (atime_ns, mtime_ns)
        self._dir_entries = {}  # _k(dir_rel) -> {_k(name): name}

    def _k(self, rel):
        return pc.nfc(rel).casefold() if self._ci else rel

    def _real(self, rel):
        """Relpath on disk behind a virtual path, or None if the path was
        vacated by a move."""
        if not rel:
            return ""
        parts = rel.split("/")
        kparts = [self._k(c) for c in parts]
        for src_p, dst_k, src_k in reversed(self.moves):
            n = len(dst_k)
            if len(kparts) >= n and kparts[:n] == dst_k:
                parts = src_p + parts[n:]
                kparts = src_k + kparts[n:]
            elif len(kparts) >= len(src_k) and kparts[:len(src_k)] == src_k:
                return None
        return "/".join(parts)

    def _ensure_dir(self, rel):
        rk = self._k(rel)
        if rk in self._dir_entries:
            return self._dir_entries[rk]
        entries = {}
        real = self._real(rel) if rel else ""
        if real is not None and Disk.kind(self, real) == "dir":
            for name in Disk.listdir(self, real):
                entries[self._k(name)] = name
        self._dir_entries[rk] = entries
        return entries

    def kind(self, rel):
        if not rel:
            return "dir"
        parts = rel.split("/")
        kparts = [self._k(c) for c in parts]
        for i in range(len(kparts)):
            parent_k = "/".join(kparts[:i])
            if parent_k in self._dir_entries and kparts[i] not in self._dir_entries[parent_k]:
                return None
            pk = "/".join(kparts[:i + 1])
            if pk in self.gone:
                return None
            if i + 1 < len(kparts) and (pk in self.files or pk in self.links):
                return None
        rk = "/".join(kparts)
        if rk in self.files:
            return "file"
        if rk in self.links:
            return "symlink"
        if rk in self.dirs:
            return "dir"
        real = self._real(rel)
        return None if real is None else Disk.kind(self, real)

    def listdir(self, rel):
        if rel and self.kind(rel) != "dir":
            return []
        return sorted(self._ensure_dir(rel).values())

    def _backing(self, rel):
        real = self._real(rel)
        if real is None:
            raise FileNotFoundError(errno.ENOENT, "no such file", rel)
        return real

    def read_bytes(self, rel):
        rk = self._k(rel)
        if rk in self.files:
            return self.files[rk]
        return Disk.read_bytes(self, self._backing(rel))

    def readlink(self, rel):
        rk = self._k(rel)
        if rk in self.links:
            return self.links[rk]
        return Disk.readlink(self, self._backing(rel))

    def times(self, rel):
        rk = self._k(rel)
        if rk in self.stamp:
            return self.stamp[rk]
        if rk in self.files or rk in self.links or rk in self.dirs:
            now = time.time_ns()
            return now, now
        return Disk.times(self, self._backing(rel))

    def size(self, rel):
        rk = self._k(rel)
        if rk in self.files:
            return len(self.files[rk])
        return Disk.size(self, self._backing(rel))

    def sha1(self, rel):
        rk = self._k(rel)
        if rk in self.files:
            return sha1_bytes(self.files[rk])
        return Disk.sha1(self, self._backing(rel))

    def confined(self, rel):
        real = self._real(rel)
        return Disk.confined(self, rel) and (real is None or Disk.confined(self, real))

    def is_text(self, rel):
        rk = self._k(rel)
        if rk in self.files:
            data = self.files[rk]
            return len(data) <= pc.MAX_TEXT_BYTES and b"\0" not in data[:8192]
        real = self._real(rel)
        return real is not None and Disk.is_text(self, real)

    # --- writing (in memory)

    def mkdir(self, rel):
        if self.kind(rel) is not None:
            raise FileExistsError(errno.EEXIST, "exists", rel)
        rk = self._k(rel)
        name = rel.rsplit("/", 1)[-1]
        self._ensure_dir(parent_of(rel))[self._k(name)] = name
        self._dir_entries[rk] = {}
        self.gone.discard(rk)
        self.dirs.add(rk)

    def rename(self, src, dst):
        if self.kind(dst) is not None and not self.same_entry(src, dst):
            raise FileExistsError(errno.EEXIST, "destination exists", dst)
        if self.kind(src) is None:
            raise FileNotFoundError(errno.ENOENT, "no such file", src)
        sk, dk = self._k(src), self._k(dst)
        sn, dn = src.rsplit("/", 1)[-1], dst.rsplit("/", 1)[-1]
        src_entries = self._ensure_dir(parent_of(src))
        dst_entries = self._ensure_dir(parent_of(dst))
        src_entries.pop(self._k(sn), None)
        dst_entries[self._k(dn)] = dn

        def moved(k):
            return dk + k[len(sk):] if under(k, sk) else k
        if sk != dk:
            self.gone = set(g for g in self.gone if not under(g, dk))
        else:
            self.gone.discard(dk)
        self.files = dict((moved(k), v) for k, v in self.files.items())
        self.links = dict((moved(k), v) for k, v in self.links.items())
        self.stamp = dict((moved(k), v) for k, v in self.stamp.items())
        self.dirs = set(moved(k) for k in self.dirs)
        self.gone = set(moved(k) for k in self.gone)
        self._dir_entries = dict((moved(k), v) for k, v in self._dir_entries.items())
        self.moves.append((src.split("/"), dk.split("/"), sk.split("/")))

    def write_bytes(self, rel, data):
        if self.kind(rel) != "file":
            raise FileNotFoundError(errno.ENOENT, "no such file", rel)
        rk = self._k(rel)
        self.files[rk] = bytes(data)
        now = time.time_ns()
        self.stamp[rk] = (now, now)

    def create_bytes(self, rel, data):
        if self.kind(rel) is not None:
            raise FileExistsError(errno.EEXIST, "exists", rel)
        rk = self._k(rel)
        name = rel.rsplit("/", 1)[-1]
        self._ensure_dir(parent_of(rel))[self._k(name)] = name
        self.gone.discard(rk)
        self.files[rk] = bytes(data)
        now = time.time_ns()
        self.stamp[rk] = (now, now)

    def set_link(self, rel, target):
        rk = self._k(rel)
        self.gone.discard(rk)
        self.links[rk] = target
        name = rel.rsplit("/", 1)[-1]
        ent = self._ensure_dir(parent_of(rel))
        nk = self._k(name)
        if nk not in ent:
            ent[nk] = name

    def utime(self, rel, atime_ns, mtime_ns):
        self.stamp[self._k(rel)] = (atime_ns, mtime_ns)

    def rmdir(self, rel):
        if self.listdir(rel):
            raise OSError(errno.ENOTEMPTY, "directory not empty", rel)
        rk = self._k(rel)
        name = rel.rsplit("/", 1)[-1]
        self._ensure_dir(parent_of(rel)).pop(self._k(name), None)
        self._dir_entries.pop(rk, None)
        self.dirs.discard(rk)
        self.gone.add(rk)


# ------------------------------------------------------------------ journal

def journal_file(sd, run_id):
    return os.path.join(str(sd), "journal", run_id + ".jsonl")


def read_journal(path):
    """The journal of one run as a dict: ``start`` (record or None), ``steps``
    (in order), ``reversed`` (seq numbers already undone), ``undone`` (record
    or None), ``end`` (record or None), ``pending`` (question ids the run
    added). Raises ValueError on a damaged file."""
    out = {"start": None, "steps": [], "reversed": set(), "undone": None, "end": None,
           "pending": []}
    for rec in pc.read_jsonl(path):
        if not isinstance(rec, dict):
            continue
        t = rec.get("t")
        if t == "start":
            out["start"] = rec
        elif t == "step" and isinstance(rec.get("seq"), int):
            out["steps"].append(rec)
        elif t == "undo-step":
            out["reversed"].add(rec.get("seq"))
        elif t == "undo-intent":
            for s in out["steps"]:
                if s["seq"] == rec.get("seq"):
                    s["_intent"] = rec.get("sha")
        elif t == "undone":
            out["undone"] = rec
        elif t == "end":
            out["end"] = rec
        elif t == "pending" and isinstance(rec.get("added"), list):
            out["pending"].extend(x for x in rec["added"] if isinstance(x, str))
    return out


def unfinished_runs(root, config=None, holding=False):
    """Runs cut off before they ended (killed, power lost) that changed
    something and were neither undone nor kept: ``[(run id, open steps, paths)]``.
    A run in progress is not one of them; ``holding``: this process has the lock,
    so none is."""
    sd = str(pc.state_dir(root, config))
    folder = os.path.join(sd, "journal")
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return []
    owner = None if holding else pc.live_lock(root, config)
    out = []
    for name in names:
        rid, ext = os.path.splitext(name)
        if ext != ".jsonl" or not pc.RUN_ID_RE.match(rid):
            continue
        path = os.path.join(folder, name)
        try:
            if owner is not None and os.path.getmtime(path) >= owner:
                continue
            j = read_journal(path)
        except (OSError, ValueError):
            continue
        steps = [s for s in j["steps"] if s["seq"] not in j["reversed"]]
        if j["end"] is None and j["undone"] is None and steps:
            paths = [s[k] for s in steps for k in _STEP_PATHS.get(s.get("op"), ())
                     if isinstance(s.get(k), str)]
            out.append((rid, len(steps), list(dict.fromkeys(paths))))
    return out


def keep_run(root, run_id, config=None):
    """Close the journal of a cut-off run whose result stays. Returns an error text or None."""
    if run_id not in [r[0] for r in unfinished_runs(root, config, holding=True)]:
        return "run %s is not an unfinished run" % run_id
    sd = pc.state_dir(root, config)
    j = read_journal(journal_file(sd, run_id))
    pc.note_moves(sd, run_id, [(s["from"], s["to"]) for s in j["steps"]
                               if s.get("op") == "rename" and s["seq"] not in j["reversed"]])
    pc.append_jsonl(journal_file(sd, run_id),
                    {"t": "end", "time": pc.now_iso(), "status": "kept"})
    return None


def step_lines(journal):
    """What a run without a list of its own changed, from its steps, one line each."""
    out = []
    for s in journal["steps"]:
        if s["seq"] in journal["reversed"] or s.get("op") == "mkdir":
            continue
        at = [str(s[k]) for k in _STEP_PATHS.get(s.get("op"), ()) if s.get(k)]
        out.append("%s %s" % (s.get("op"), " → ".join(at)))
    return out


# ------------------------------------------------------------ step reversal

_STEP_PATHS = {"mkdir": ("path",), "rename": ("from", "to"), "discard": ("from", "to"),
               "rewrite": ("file",), "create": ("file",), "retarget": ("link",)}


def _step_ok(world, step):
    """A journal entry is only acted on when its paths are plain relpaths
    inside the root; a damaged journal must not reach outside."""
    keys = _STEP_PATHS.get(step.get("op"))
    if keys is None:
        return False
    for k in keys:
        v = step.get(k)
        if pc.norm_rel(v) != v or not pc.inside_root(world.root, v, follow=False):
            return False
    if "files" in step:
        files = step["files"]
        if not isinstance(files, dict):
            return False
        for k, v in files.items():
            if (pc.norm_rel(k) != k or not isinstance(v, list) or len(v) != 2
                    or not isinstance(v[0], int) or isinstance(v[0], bool)
                    or not isinstance(v[1], int) or isinstance(v[1], bool)):
                return False
    if "links" in step:
        links = step["links"]
        if not isinstance(links, dict):
            return False
        for k, v in links.items():
            if pc.norm_rel(k) != k or not isinstance(v, str):
                return False
    return True


def _backup_rel(st_rel, step):
    return _state_rel_of(st_rel, step.get("backup"))


def _state_rel_of(st_rel, b):
    if not isinstance(b, str) or pc.norm_rel(b) != b:
        return None
    return join(st_rel, b)


MERGE_MAX_LINES = 20000


def unmerge(after, before, now):
    """``now`` with the change ``before`` -> ``after`` taken out of it and
    everything else in it kept, or None when the two touch the same lines.
    All three are bytes, compared line by line."""
    a, b, c = (x.splitlines(True) for x in (after, before, now))
    if max(len(a), len(b), len(c)) > MERGE_MAX_LINES:
        return None
    at = {}
    for m in difflib.SequenceMatcher(None, a, c, autojunk=False).get_matching_blocks():
        for k in range(m.size):
            at[m.a + k] = m.b + k
    out = list(c)
    for tag, i1, i2, j1, j2 in reversed(
            difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes()):
        if tag == "equal":
            continue
        if i1 < i2:
            if any(at.get(i1 + k) != at.get(i1, -1) + k for k in range(i2 - i1)) or i1 not in at:
                return None
            start, end = at[i1], at[i1] + i2 - i1
        elif i1 - 1 in at:
            start = end = at[i1 - 1] + 1
        elif i1 in at:
            start = end = at[i1]
        else:
            return None
        out[start:end] = b[j1:j2]
    # a last line without a break may have others behind it now
    nl = next((x[len(x.rstrip(b"\r\n")):] for x in c + a + b if x.endswith((b"\n", b"\r"))), b"\n")
    return b"".join(x if x.endswith((b"\n", b"\r")) else x + nl for x in out[:-1]) + b"".join(out[-1:])


def _unmerged(world, st_rel, step):
    """What an edited file reads once this step's change is taken out, or None."""
    names = [_state_rel_of(st_rel, step.get(k)) for k in ("after", "backup")]
    if None in names:
        return None
    try:
        after, before = (world.read_bytes(n) for n in names)
        if sha1_bytes(after) != step.get("sha_after") or sha1_bytes(before) != step.get("sha_before"):
            return None
        return unmerge(after, before, world.read_bytes(step["file"]))
    except OSError:
        return None


def _check_moved(world, base, orig_base, step, restored_files=None, restored_links=None):
    """Verify the moved item at ``base`` still matches the size/mtime_ns (or
    symlink target) recorded when the step ran. Returns None, or a text that
    says what is different."""
    k = world.kind(base)
    expected_kind = step.get("kind")
    if expected_kind and k != expected_kind:
        return "%s is no longer a %s" % (base, expected_kind)
    if k == "file":
        sz, mt = step.get("size"), step.get("mtime_ns")
        if (isinstance(sz, int) and not isinstance(sz, bool)
                and isinstance(mt, int) and not isinstance(mt, bool)):
            if restored_files and base in restored_files:
                cur_sz, cur_mt = restored_files[base]
            else:
                cur_sz, cur_mt = world.size(base), world.times(base)[1]
            if cur_sz != sz or cur_mt != mt:
                return "%s was edited after the run" % base
    elif k == "symlink":
        expected = step.get("link_target")
        if isinstance(expected, str):
            cur_t = (restored_links[base] if (restored_links and base in restored_links)
                     else world.readlink(base))
            if cur_t != expected:
                return "symlink %s was changed after the run" % base
    elif k == "dir":
        files = step.get("files")
        if isinstance(files, dict):
            for sub_rel in sorted(files):
                sz, mt = files[sub_rel]
                full = join(base, sub_rel)
                orig_full = join(orig_base, sub_rel)
                if restored_files and full in restored_files:
                    cur_sz, cur_mt = restored_files[full]
                    if cur_sz != sz or cur_mt != mt:
                        return "%s was edited after the run" % full
                    continue
                sk = world.kind(full)
                if sk is None:
                    return "%s is no longer at %s" % (orig_full, full)
                if sk != "file":
                    return "%s is no longer a file" % full
                if world.size(full) != sz or world.times(full)[1] != mt:
                    return "%s was edited after the run" % full
        links = step.get("links")
        if isinstance(links, dict):
            for sub_rel in sorted(links):
                expected = links[sub_rel]
                full = join(base, sub_rel)
                orig_full = join(orig_base, sub_rel)
                if restored_links and full in restored_links:
                    if restored_links[full] != expected:
                        return "symlink %s was changed after the run" % full
                    continue
                sk = world.kind(full)
                if sk is None:
                    return "%s is no longer at %s" % (orig_full, full)
                if sk != "symlink":
                    return "%s is no longer a symlink" % full
                if world.readlink(full) != expected:
                    return "symlink %s was changed after the run" % full
    return None


def assess(world, st_rel, step, restored_files=None, restored_links=None, later=None):
    """What reversing ``step`` would mean right now.

    Returns ``(verdict, text)``: "do" (reverse it; ``text``, if any, says what
    of a later edit stays), "noop" (already as it was before the step), "keep"
    (a created folder that is not empty, a created file worked on since: left
    in place, not a conflict) or "conflict" (left alone; ``text`` says why).
    ``later``: path -> id of a later run, not undone, that touched it.
    """
    op = step.get("op")
    if not _step_ok(world, step):
        return "conflict", "journal entry %s is not usable" % step.get("seq")
    if op == "mkdir":
        p = step["path"]
        if world.kind(p) != "dir":
            return "noop", None
        if world.listdir(p):
            return "keep", "%s kept: no longer empty" % p
        return "do", None
    if op in ("rename", "discard"):
        cur, orig = step["to"], step["from"]
        kc, ko = world.kind(cur), world.kind(orig)
        for p in sorted(later or ()):
            if under(p, cur):
                return "conflict", "%s was changed by run %s; undo that run first" % (p, later[p])
        up = parent_of(orig)
        while up:
            if world.kind(up) not in (None, "dir"):
                return "conflict", "%s is in the way of %s; not overwriting it" % (up, orig)
            up = parent_of(up)
        if kc is None:
            if ko is not None:
                if step.get("_intent"):
                    return "noop", None         # an undo that was cut off had put it back
                if _check_moved(world, orig, orig, step) is None:
                    return "noop", None
            return "conflict", "%s is no longer at %s" % (orig, cur)
        if ko is not None and not world.same_entry(cur, orig):
            return "conflict", "%s exists again; not overwriting it" % orig
        err = _check_moved(world, cur, orig, step, restored_files, restored_links)
        if err is not None:
            if world.kind(cur) != (step.get("kind") or world.kind(cur)):
                return "conflict", err
            # nothing is in the way at the old place: it goes back as it is now
            return "do", "%s; it went back with that change" % err
        return "do", None
    if op == "rewrite":
        f = step["file"]
        k = world.kind(f)
        if k != "file":
            return "conflict", "%s is %s" % (f, "gone" if k is None else "no longer a file")
        sha = world.sha1(f)
        if sha == step.get("sha_before") or (step.get("_intent") and sha == step["_intent"]):
            return "noop", None
        if sha != step.get("sha_after"):
            if _unmerged(world, st_rel, step) is None:
                return "conflict", "%s was edited after the run in the same lines; left alone" % f
            return "do", "%s was edited after the run; those edits stay in it" % f
        b = _backup_rel(st_rel, step)
        try:
            if b is None or sha1_bytes(world.read_bytes(b)) != step.get("sha_before"):
                return "conflict", "backup of %s is damaged" % f
        except OSError:
            return "conflict", "backup of %s is missing" % f
        return "do", None
    if op == "create":
        f = step["file"]
        k = world.kind(f)
        if k is None:
            return "noop", None
        if k != "file" or world.sha1(f) != step.get("sha_after"):
            if k == "file" and not step.get("why"):
                return "keep", "%s, which the run created, was edited since and stays" % f
            return "conflict", "%s was edited after the run; left alone" % f
        return "do", None
    if op == "retarget":
        link = step["link"]
        if world.kind(link) != "symlink":
            return "conflict", "%s is no longer a symlink" % link
        cur = world.readlink(link)
        if cur == step.get("old"):
            return "noop", None
        if cur != step.get("new"):
            return "conflict", "symlink %s was changed after the run; left alone" % link
        return "do", None
    return "conflict", "unknown journal entry %r" % op


def _free_name(world, rel):
    cand, n = rel, 1
    while world.kind(cand) is not None:
        n += 1
        cand = "%s.%d" % (rel, n)
    return cand


def reverse(world, st_rel, run_id, step, intend=None):
    """Reverse one step that ``assess`` judged "do". ``intend(step, sha)`` is
    called first with what the file will be: an undo that is cut off before it
    could note the step as done knows it again by that."""
    op = step["op"]
    if op == "mkdir":
        world.rmdir(step["path"])
    elif op in ("rename", "discard"):
        if intend:
            intend(step, "moved")
        world.makedirs(parent_of(step["from"]))
        world.rename(step["to"], step["from"])
    elif op == "rewrite":
        whole = world.sha1(step["file"]) == step.get("sha_after")
        data = world.read_bytes(_backup_rel(st_rel, step)) if whole else _unmerged(world, st_rel, step)
        if data is None:
            raise RuntimeError("%s changed while the undo was running" % step["file"])
        if intend:
            intend(step, sha1_bytes(data))
        world.write_bytes(step["file"], data)
        if whole and isinstance(step.get("mtime_ns"), int):
            world.utime(step["file"], step.get("atime_ns", step["mtime_ns"]), step["mtime_ns"])
    elif op == "create":
        # never deleted: the file the run made goes to the run's trash
        dest = _free_name(world, join(st_rel, "trash", run_id, "undone", step["file"]))
        world.makedirs(parent_of(dest))
        world.rename(step["file"], dest)
    elif op == "retarget":
        world.set_link(step["link"], step["old"])
        if isinstance(step.get("mtime_ns"), int):
            world.utime(step["link"], step.get("atime_ns", step["mtime_ns"]), step["mtime_ns"])


def rollback(world, st_rel, run_id, steps, mark=None):
    """Put back the steps of one action that failed half-way, newest first.
    A step that never ran is skipped. Returns the problems met (empty when
    the project is as it was before the action)."""
    problems = []
    for step in reversed(steps):
        try:
            verdict, text = assess(world, st_rel, step)
            if verdict == "do":
                reverse(world, st_rel, run_id, step)
            elif verdict == "conflict":
                problems.append(text)
            if mark and verdict in ("do", "noop"):
                mark(step)
        except Exception as e:      # keep going: put back as much as possible
            problems.append("could not put back step %s: %s" % (step.get("seq"), e))
    return problems


def undo_steps(world, st_rel, run_id, steps, mark=None, later=None, intend=None):
    """Reverse ``steps`` action by action, newest action first.

    An action whose steps cannot all be reversed is left alone as a whole.
    Returns ``(reversed, conflicts, kept)``: number of steps reversed, and
    two lists of text lines. ``mark(step)`` is called after each step that is
    now undone.
    """
    groups, order = {}, []
    for step in steps:
        key = step.get("action")
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(step)
    done, conflicts, kept = 0, [], []
    held = []       # paths of actions left alone: they stay as the run made them
    for key in reversed(order):
        group = groups[key]
        restored_files, restored_links = {}, {}
        bad = []
        for s in reversed(group):
            verdict, text = assess(world, st_rel, s, restored_files, restored_links, later)
            if verdict == "conflict":
                bad.append(text)
            elif verdict == "do":
                if s.get("op") == "rewrite" and text is None:
                    b = _backup_rel(st_rel, s)
                    if b is not None and isinstance(s.get("mtime_ns"), int):
                        restored_files[s["file"]] = (world.size(b), s["mtime_ns"])
                elif s.get("op") == "retarget":
                    restored_links[s["link"]] = s.get("old")
        for s in group:
            # an earlier move is not taken back from under a later action that stays
            if s.get("op") in ("rename", "discard") and isinstance(s.get("to"), str):
                inside = [h for h in held if under(h, s["to"])]
                if inside:
                    bad.append("%s stays where the run put it: %s was left alone"
                               % (s["to"], inside[0]))
        if bad:
            for text in bad:
                if text not in conflicts:
                    conflicts.append(text)
            for s in group:
                for k in ("file", "to", "link"):
                    if isinstance(s.get(k), str) and s[k] not in held:
                        held.append(s[k])
            continue
        for step in reversed(group):
            # judged again: an earlier reversal of this action may have changed it
            verdict, text = assess(world, st_rel, step, later=later)
            if verdict == "do":
                reverse(world, st_rel, run_id, step, intend)
                done += 1
                if text and text not in kept:
                    kept.append(text)
            elif verdict == "keep":
                kept.append(text)
                continue
            elif verdict == "conflict":
                if text not in conflicts:
                    conflicts.append(text)
                continue
            if mark:
                mark(step)
    return done, conflicts, kept


# ------------------------------------------------------------------ pending

def pending_items(doc):
    """The list of questions inside a pending.json document, or None."""
    if isinstance(doc, list):
        return doc
    if isinstance(doc, dict):
        key = "questions" if "questions" in doc or "items" not in doc else "items"
        items = doc.setdefault(key, [])
        return items if isinstance(items, list) else None
    return None


def drop_pending(sd, run_id, ids):
    """Remove from pending.json the questions run ``run_id`` added."""
    if not ids:
        return 0
    path = os.path.join(str(sd), "pending.json")
    try:
        doc = pc.read_json(path, None)
    except ValueError:
        return 0
    items = pending_items(doc)
    if not items:
        return 0
    keep = [q for q in items if not (isinstance(q, dict) and q.get("id") in ids
                                     and q.get("run") == run_id)]
    removed = len(items) - len(keep)
    if removed:
        items[:] = keep
        pc.atomic_write_json(path, doc)
    return removed


# --------------------------------------------------------------------- undo

def undo_run(root, run_id, dry_run=False, config=None, auto=False, world=None):
    """Undo run ``run_id``. The caller holds the run lock.

    Returns a dict: ``status`` ("undone", "conflict" or "refused"),
    ``message`` (for "refused"), ``reversed`` (steps reversed), ``conflicts``
    and ``kept`` (text lines), ``exit`` (the exit code).
    """
    root = os.path.abspath(str(root))
    if config is None:
        config = pc.load_config(root)
    st_rel = pc.state_rel(root, config)
    sd = str(pc.state_dir(root, config))
    res = {"run": run_id, "status": "refused", "message": None, "reversed": 0,
           "conflicts": [], "kept": [], "dry_run": bool(dry_run), "exit": EXIT_REFUSED}
    if not isinstance(run_id, str) or not pc.RUN_ID_RE.match(run_id):
        res["message"] = "not a run id: %r (expected YYYYMMDD-HHMMSS)" % (run_id,)
        return res
    if not pc.inside_root(root, st_rel):
        res["message"] = "the state directory resolves outside the project"
        return res
    jpath = journal_file(sd, run_id)
    if not os.path.isfile(jpath):
        res["message"] = "no journal for run %s (never ran, changed nothing, or was pruned)" % run_id
        return res
    try:
        journal = read_journal(jpath)
    except ValueError as e:
        res["message"] = "journal of run %s is damaged: %s" % (run_id, e)
        return res
    if journal["undone"] is not None:
        res["message"] = "run %s was already undone (%s)" % (
            run_id, journal["undone"].get("time", "earlier"))
        return res

    if world is None:  # a dry run of several runs passes one Shadow, so an older run sees the newer undone
        world = Shadow(root) if dry_run else Disk(root)
    else:
        dry_run = res["dry_run"] = world.dry

    def mark(step):
        if not dry_run:
            pc.append_jsonl(jpath, {"t": "undo-step", "seq": step["seq"]})

    def intend(step, sha):
        if not dry_run:
            pc.append_jsonl(jpath, {"t": "undo-intent", "seq": step["seq"], "sha": sha})

    todo = [s for s in journal["steps"] if s["seq"] not in journal["reversed"]]
    done, conflicts, kept = undo_steps(world, st_rel, run_id, todo, mark,
                                       _later_paths(sd, run_id, getattr(world, "undone_runs", ())), intend)
    if not dry_run:
        back = read_journal(jpath)["reversed"]
        pc.note_moves(sd, run_id + "-undo", [(s["to"], s["from"]) for s in reversed(todo)
                                             if s.get("op") == "rename" and s["seq"] in back])
    res.update(reversed=done, conflicts=conflicts, kept=kept)
    if conflicts:
        res.update(status="conflict", exit=EXIT_CONFLICT)
        if not dry_run:
            pc.append_jsonl(jpath, {"t": "undo-conflict", "time": pc.now_iso(),
                                    "conflicts": conflicts})
        return res
    res.update(status="undone", exit=EXIT_OK)
    if dry_run:
        world.undone_runs = set(getattr(world, "undone_runs", ())) | set([run_id])
    if not dry_run:
        pc.append_jsonl(jpath, {"t": "undone", "time": pc.now_iso(), "auto": bool(auto)})
        drop_pending(sd, run_id, set(journal["pending"]))
        if not auto:
            _note_in_reports(sd, run_id)
    return res


def _later_paths(sd, run_id, but=()):
    """Paths that runs after ``run_id``, ``but`` aside, touched and that were not undone: path -> run id."""
    out = {}
    folder = os.path.join(sd, "journal")
    for name in sorted(os.listdir(folder)):
        rid, ext = os.path.splitext(name)
        if ext != ".jsonl" or rid <= run_id or rid in but or not pc.RUN_ID_RE.match(rid):
            continue
        try:
            j = read_journal(os.path.join(folder, name))
        except (OSError, ValueError):
            continue
        for s in j["steps"] if j["undone"] is None else ():
            if s["seq"] not in j["reversed"] and s.get("op") != "mkdir":
                for k in _STEP_PATHS.get(s.get("op"), ()):
                    if isinstance(s.get(k), str):
                        out[s[k]] = rid
    return out


def _note_in_reports(sd, run_id):
    """Say in the run's report (and in last-report.md when it is that run's)
    that the run was undone."""
    line = "Undone %s: the changes of run %s were reversed.\n" % (pc.now_iso(), run_id)
    own = os.path.join(sd, "reports", run_id + ".md")
    last = os.path.join(sd, "last-report.md")
    try:
        with open(own, "rb") as f:
            body = f.read()
    except OSError:
        return
    for path in (own, last):
        try:
            with open(path, "rb") as f:
                same = f.read() == body
            if same:
                with open(path, "ab") as f:
                    f.write(line.encode("utf-8"))
        except OSError:
            pass


def lock_or_parent(root, config):
    """Take the run lock. Returns "taken", "parent" (the process that started
    this one holds it, so the lock already covers this call) or None."""
    if pc.acquire_lock(root, config):
        return "taken"
    lock = os.path.join(str(pc.state_dir(root, config)), pc.LOCK_NAME)
    try:
        owner = pc.read_json(os.path.join(lock, "owner.json"), None)
    except ValueError:
        owner = None
    if isinstance(owner, dict) and owner.get("pid") == os.getppid():
        return "parent"
    return None


def format_result(res):
    lines = []
    dry = "Dry run: " if res["dry_run"] else ""
    if res["status"] == "refused":
        lines.append("Refused: %s" % res["message"])
        return lines
    if res["status"] == "undone":
        lines.append("%s%s run %s: %d step%s reversed." % (
            dry, "would undo" if res["dry_run"] else "Undone", res["run"], res["reversed"],
            "" if res["reversed"] == 1 else "s"))
    else:
        lines.append("%sNOT complete for run %s: %d step%s reversed, %d conflict%s." % (
            dry, res["run"], res["reversed"], "" if res["reversed"] == 1 else "s",
            len(res["conflicts"]), "" if len(res["conflicts"]) == 1 else "s"))
        lines.append("Conflicts (%d), left alone:" % len(res["conflicts"]))
        lines += ["- " + c for c in res["conflicts"]]
        lines.append("Everything else was put back. Settle these by hand (or take the later edit out), then run the undo again.")
    if res["kept"]:
        lines.append("Kept (%d):" % len(res["kept"]))
        lines += ["- " + k for k in res["kept"]]
    return lines


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="pa_undo.py",
        description="Reverse runs of pa_apply.py from their journals, last step first. "
                    "Several run ids are undone newest first, stopping at the first that is "
                    "not complete. Nothing is deleted and nothing edited after a run is "
                    "overwritten. Exit codes: 0 undone, 1 conflicts (not complete), 2 refused.")
    ap.add_argument("--root", required=True, help="project folder")
    ap.add_argument("run_id", nargs="+",
                    help="run(s) to undo, YYYYMMDD-HHMMSS (the last line of each report); "
                         "give every run of one session to undo them all")
    ap.add_argument("--dry-run", action="store_true",
                    help="show what would be reversed and what would conflict; change nothing")
    ap.add_argument("--json", action="store_true", help="print the result as JSON")
    ap.add_argument("--keep", action="store_true",
                    help="undo nothing: mark a run that was cut off as settled, its result stays")
    args = ap.parse_args(argv)
    if not os.path.isdir(args.root):
        sys.stderr.write("not a directory: %s\n" % args.root)
        return EXIT_REFUSED
    root = os.path.abspath(args.root)
    try:
        config = pc.load_config(root)
    except pc.ConfigError as e:
        sys.stderr.write("%s\n" % e)
        return EXIT_REFUSED
    # run ids are timestamps: newest first, each once
    ids = sorted(set(args.run_id), reverse=True)
    held = None
    if not args.dry_run and os.path.isdir(str(pc.state_dir(root, config))):
        held = lock_or_parent(root, config)
        if held is None:
            sys.stderr.write("another run holds the lock; try again when it has finished\n")
            return EXIT_REFUSED
    results = []
    shadow = Shadow(root) if args.dry_run else None
    try:
        if args.keep:
            if args.dry_run:
                sys.stderr.write("--keep takes no --dry-run\n")
                return EXIT_REFUSED
            for rid in ids:
                problem = keep_run(root, rid, config)
                if problem:
                    sys.stderr.write(problem + "\n")
                    return EXIT_REFUSED
                print("run %s: kept as it is; it can still be undone" % rid)
            return EXIT_OK
        for rid in ids:
            res = undo_run(root, rid, dry_run=args.dry_run, config=config, world=shadow)
            results.append(res)
            if res["exit"] != EXIT_OK:
                break
    finally:
        if held == "taken":
            pc.release_lock(root, config)
    left = ids[len(results):]
    if args.json:
        print(json.dumps(results[0] if len(ids) == 1 else
                         {"results": results, "not_attempted": left},
                         ensure_ascii=False, indent=2))
    else:
        out = []
        for res in results:
            out += format_result(res)
        if left:
            out.append("Stopped; not attempted (older runs): %s" % ", ".join(left))
        print("\n".join(out))
    return results[-1]["exit"]


if __name__ == "__main__":
    sys.exit(main())
