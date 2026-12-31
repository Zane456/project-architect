#!/usr/bin/env python3
"""Install, inspect or remove the unattended run of one project.

    python3 pa_schedule.py install   --root <project> --when open [--agents claude,codex]
    python3 pa_schedule.py install   --root <project> --when nightly [--hour H] [--minute M]
                                     [--no-hook]
    python3 pa_schedule.py status    --root <project>
    python3 pa_schedule.py uninstall --root <project>

Options for all three: [--launch-agents-dir DIR] [--no-load] [--print]

--when is the user's choice and has no default. Installing one takes the
other away. --every N, with either: at least N days between two runs that
call the planner; a check that finds nothing changed does not count.

--when open: a session-start hook in the project for each of --agents
(default: those found on PATH) that runs "pa_daily.py --on-open", which
starts the run in the background. No scheduled job. Claude Code's hook goes
into .claude/settings.json, the others' files are in pa_hooks.py.

--when nightly does two things and prints both:
1. a scheduled job that runs pa_daily.py with this Python once a day.
   macOS: a launchd property list in ~/Library/LaunchAgents (or
   --launch-agents-dir), loaded with launchctl unless --no-load is given or
   another directory was named. Elsewhere: the crontab line is printed and
   the crontab is left alone. Not on Windows: use --when open there.
2. a SessionStart hook merged into <project>/.claude/settings.json that runs
   "pa_daily.py --hook-summary". Existing keys and hooks are kept; installing
   twice leaves one entry. --no-hook leaves settings.json alone, for a
   project whose rules keep tools out of .claude/.

When PA_STATE_DIR is set at install time, the job and the hook carry it, so
both find the state directory the project's rules reserve.

uninstall removes exactly these things and keeps the state directory.
--print shows what would be written or removed and changes nothing.

The job label is "com.project-architect." + a slug of the folder name + "-"
+ the first 8 hex digits of the SHA-1 of the folder's absolute path.

Exit codes: 0 done (status: fully installed), 1 not or partly installed /
could not finish, 2 bad arguments, 4 settings.json or config.json unusable.

Standard library only, Python 3.9+.
"""
import argparse
import copy
import hashlib
import json
import os
import plistlib
import re
import shlex
import subprocess
import sys

SCRIPTS = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPTS)
import pa_common as pc  # noqa: E402
import pa_hooks  # noqa: E402

LABEL_PREFIX = "com.project-architect."
DAILY = os.path.join(SCRIPTS, "pa_daily.py")
HOOK_FLAGS = ("--hook-summary", "--on-open")
HOOK_TIMEOUT = 10
RECORD_NAME = "schedule.json"     # what install created, so uninstall removes exactly that
LOG_NAME = "daily.log"
SETTINGS_REL = ".claude/settings.json"
FALLBACK_PATH = "/usr/local/bin:/usr/bin:/bin"
PASS_ENV = (pc.STATE_DIR_ENV, "CLAUDE_CONFIG_DIR", "CODEX_HOME", "PI_CODING_AGENT_DIR", "GROK_HOME")


class SettingsError(Exception):
    """settings.json cannot be merged into safely."""


# ------------------------------------------------------------------ naming

def project_label(root):
    """The scheduler label for the project at the absolute path ``root``."""
    name = os.path.basename(root.rstrip(os.sep))
    slug = re.sub(r"[^A-Za-z0-9]+", "-", name).strip("-").lower()[:40].strip("-") or "project"
    digest = hashlib.sha1(root.encode("utf-8", "surrogateescape")).hexdigest()[:8]
    return "%s%s-%s" % (LABEL_PREFIX, slug, digest)


def python_path():
    return sys.executable or "python3"


def daily_argv(root, every=1):
    argv = [python_path(), DAILY, "--root", root]
    return argv + ["--every", str(every)] if every > 1 else argv


def env_prefix(names):
    """``NAME=value `` for each of ``names`` set in this environment, as a
    shell prefix; "" when none is."""
    parts = ["%s=%s" % (n, shlex.quote(os.environ[n])) for n in names if os.environ.get(n)]
    return " ".join(parts) + " " if parts else ""


def hook_command(root):
    """The SessionStart command. It ends in "|| true" so that a moved skill
    or a missing interpreter can never break the start of a session."""
    return "%s%s %s --hook-summary --root %s 2>/dev/null || true" % (
        env_prefix((pc.STATE_DIR_ENV,)), shlex.quote(python_path()), shlex.quote(DAILY),
        shlex.quote(root))


def open_argv(root, agent, every=1):
    return daily_argv(root, every) + ["--on-open", "--agent", agent]


def open_command(root, agent, every=1):
    """The session-start command of ``--when open``, for any agent."""
    return "%s%s 2>/dev/null || %s" % (
        env_prefix(PASS_ENV), " ".join(shlex.quote(a) for a in open_argv(root, agent, every)),
        "echo '{}'" if agent == "agy" else "true")


def how_often(every):
    return "at most once every %d days" % every if isinstance(every, int) and every > 1 \
        else "at most once a day"


def default_agents_dir():
    return os.path.join(os.path.expanduser("~"), "Library", "LaunchAgents")


# ----------------------------------------------------------------- launchd

def plist_bytes(root, label, hour, minute, log_path, every=1):
    env = {"PATH": os.environ.get("PATH") or FALLBACK_PATH,
           "LANG": os.environ.get("LANG") or "en_US.UTF-8"}
    for name in PASS_ENV:
        if os.environ.get(name):
            env[name] = os.environ[name]
    data = {
        "Label": label,
        "ProgramArguments": daily_argv(root, every),
        "StartCalendarInterval": {"Hour": hour, "Minute": minute},
        "EnvironmentVariables": env,
        "StandardOutPath": log_path,
        "StandardErrorPath": log_path,
        "RunAtLoad": False,
        "ProcessType": "Background",
    }
    return plistlib.dumps(data, sort_keys=False)


def read_plist(path):
    try:
        with open(path, "rb") as f:
            data = plistlib.load(f)
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def launchctl(args):
    """The only place launchctl is ever called from."""
    try:
        proc = subprocess.run(["launchctl"] + list(args), stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
    except (OSError, subprocess.SubprocessError) as e:
        return 1, str(e)
    return proc.returncode, (proc.stderr or proc.stdout).decode("utf-8", "replace").strip()


def cron_line(root, label, hour, minute, log_path, every=1):
    cmd = env_prefix(PASS_ENV) + " ".join(shlex.quote(a) for a in daily_argv(root, every))
    line = "%d %d * * * %s >> %s 2>&1 # %s" % (minute, hour, cmd, shlex.quote(log_path), label)
    return line.replace("%", "\\%")      # "%" is a line break to cron


# ----------------------------------------------------------- settings.json

def is_our_hook(h):
    return (isinstance(h, dict) and isinstance(h.get("command"), str)
            and "pa_daily.py" in h["command"] and any(f in h["command"] for f in HOOK_FLAGS))


def read_settings(path):
    """``(data, style)`` for settings.json; a missing file is an empty
    object. ``style`` = (indent or None, ensure_ascii, line end after the last line) as found, so
    the file is written back in that style (one line or indented, line ends). Raises ``SettingsError`` when
    the file is not a JSON object."""
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except FileNotFoundError:
        return {}, ("  ", False, "\n")
    except OSError as e:
        raise SettingsError("cannot read %s: %s" % (path, e))
    try:
        text = raw.decode("utf-8-sig")
        data = json.loads(text) if text.strip() else {}
    except (ValueError, UnicodeDecodeError) as e:
        raise SettingsError("%s is not valid JSON (%s); it was left untouched" % (path, e))
    if not isinstance(data, dict):
        raise SettingsError("%s does not hold a JSON object; it was left untouched" % path)
    m = re.search(r"\n([ \t]+)\"", text)
    ascii_only = bool(text.strip()) and all(ord(ch) < 128 for ch in text)
    one_line = data and "\n" not in text.strip()
    end = ("\r\n" if "\r\n" in text else "\n") if text.endswith("\n") or not text else ""
    return data, (None if one_line else m.group(1) if m else "  ", ascii_only,
                  end or ("\r\n" in text and "\r") or "")


def dump_settings(data, style):
    indent, ascii_only, end = style
    text = json.dumps(data, ensure_ascii=ascii_only, indent=indent)
    if "\r" in end:
        text = text.replace("\n", "\r\n")
    return text + ("" if end == "\r" else end)


def _session_start(data, create):
    """The SessionStart list, or None. Raises on a shape that cannot be merged."""
    hooks = data.get("hooks")
    if hooks is None:
        if not create:
            return None
        hooks = data["hooks"] = {}
    if not isinstance(hooks, dict):
        raise SettingsError('"hooks" in the hook file is not an object; it was left untouched')
    ss = hooks.get("SessionStart")
    if ss is None:
        if not create:
            return None
        ss = hooks["SessionStart"] = []
    if not isinstance(ss, list):
        raise SettingsError('"hooks.SessionStart" in the hook file is not a list; '
                            'it was left untouched')
    return ss


def find_our_hooks(data):
    """Every hook entry of ours in SessionStart, as ``(group, hook or None)``;
    ``hook`` is None when the group itself is a bare command entry."""
    found = []
    ss = _session_start(data, False)
    for group in ss or []:
        if is_our_hook(group):
            found.append((group, None))
        elif isinstance(group, dict) and isinstance(group.get("hooks"), list):
            found.extend((group, h) for h in group["hooks"] if is_our_hook(h))
    return found


def merge_hook(data, command, matcher=None):
    """Put our SessionStart hook into ``data`` (in place). Returns
    ``(changed, created)``; ``created`` says which containers did not exist
    before. An entry of ours already present is updated, never doubled."""
    created = {"hooks": data.get("hooks") is None,
               "session_start": not isinstance(data.get("hooks"), dict)
               or "SessionStart" not in data["hooks"]}
    ss = _session_start(data, True)
    ours = find_our_hooks(data)
    if ours:
        changed = False
        group, hook = ours[0]
        target = group if hook is None else hook
        if target.get("command") != command:
            target["command"] = command
            changed = True
        for group, hook in ours[1:]:       # left by an older install: keep one
            _drop(ss, group, hook)
            changed = True
        return changed, created
    group = {"hooks": [{"type": "command", "command": command, "timeout": HOOK_TIMEOUT}]}
    ss.append(dict({"matcher": matcher}, **group) if matcher else group)
    return True, created


def _drop(ss, group, hook):
    if hook is None:
        ss[:] = [g for g in ss if g is not group]
        return
    group["hooks"] = [h for h in group["hooks"] if h is not hook]
    if not group["hooks"]:
        ss[:] = [g for g in ss if g is not group]


def remove_hook(data, created=None):
    """Take our hook out of ``data`` (in place). Containers are removed only
    when install created them (``created`` from the install record) or, with
    no record, when removing our entry is what emptied them. Returns the
    number of entries removed."""
    ours = find_our_hooks(data)
    if not ours:
        return 0
    ss = _session_start(data, False)
    for group, hook in ours:
        _drop(ss, group, hook)
    hooks = data["hooks"]
    if not ss and (created is None or created.get("session_start")):
        del hooks["SessionStart"]
        if not hooks and (created is None or created.get("hooks")):
            del data["hooks"]
    return len(ours)


def write_file(path, payload):
    """Atomic write that keeps the permission bits. A link is written
    through, so a settings.json that is a link stays one."""
    path = os.path.realpath(path)
    tmp = "%s.pa-tmp-%d" % (path, os.getpid())
    try:
        with open(tmp, "wb") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        if os.path.exists(path):
            os.chmod(tmp, os.stat(path).st_mode & 0o777)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ------------------------------------------------- hooks of the other agents

def plan_agent(ctx, agent, old):
    """What installing the hook of ``agent`` writes: ``(path, bytes, note)``.
    Raises ``SettingsError`` when its file cannot be used."""
    rel = pa_hooks.FILES[agent]
    path = os.path.join(ctx.root, *rel.split("/"))
    if not pc.inside_root(ctx.root, rel):
        raise SettingsError("%s leads outside the project; it was left untouched" % path)
    env = {n: os.environ[n] for n in PASS_ENV if os.environ.get(n)}
    want = pa_hooks.content(agent, open_argv(ctx.root, agent, ctx.args.every),
                            open_command(ctx.root, agent, ctx.args.every), env)
    note = {"file": rel, "created": bool(old.get("created")) or not os.path.lexists(path),
            "dirs": old.get("dirs") or missing_dirs(ctx.root, rel)}
    if agent == "pi" or agent == "grok":        # a file of our own
        if os.path.lexists(path) and not pa_hooks.is_ours(_text(path)):
            raise SettingsError("%s is not a file of this tool; it was left untouched" % path)
        text = want if agent == "pi" else dump_settings(want, ("  ", False, "\n"))
        return path, text.encode("utf-8"), note
    data, style = read_settings(path)
    if agent == "codex":
        try:
            _session_start(copy.deepcopy(data), True)
        except SettingsError as e:
            raise SettingsError("%s: %s" % (path, e))
    if agent == "agy":
        if pa_hooks.OUR_KEY in data and not pa_hooks.is_ours(json.dumps(data[pa_hooks.OUR_KEY])):
            raise SettingsError("%s already has a \"%s\" entry of another kind; it was left "
                                "untouched" % (path, pa_hooks.OUR_KEY))
        data[pa_hooks.OUR_KEY] = want
    else:
        group = want["hooks"]["SessionStart"][0]
        _, made = merge_hook(data, group["hooks"][0]["command"], group["matcher"])
        was = old.get("containers") if isinstance(old.get("containers"), dict) else {}
        note["containers"] = {k: bool(was.get(k)) or made[k] for k in made}
    return path, dump_settings(data, style).encode("utf-8"), note


def _text(path):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def missing_dirs(root, rel):
    """The folders above ``rel`` that do not exist yet, deepest first."""
    out, parts = [], rel.split("/")[:-1]
    while parts:
        if not os.path.isdir(os.path.join(root, *parts)):
            out.append("/".join(parts))
        parts.pop()
    return out


def drop_agent(ctx, agent, note, dry):
    """Take our hook of ``agent`` out again. Returns whether it was there."""
    rel = pa_hooks.FILES[agent]
    path = os.path.join(ctx.root, *rel.split("/"))
    if not os.path.lexists(path) or not pc.inside_root(ctx.root, rel):
        return False
    payload = None                              # None: the file goes
    if agent == "pi" or agent == "grok":
        if not pa_hooks.is_ours(_text(path)):
            return False
    else:
        data, style = read_settings(path)
        if agent == "agy":
            if not pa_hooks.is_ours(json.dumps(data.get(pa_hooks.OUR_KEY))):
                return False
            del data[pa_hooks.OUR_KEY]
        elif not remove_hook(data, note.get("containers")):
            return False
        if data or not note.get("created"):
            payload = dump_settings(data, style).encode("utf-8")
    say("%s %s hook: %s" % ("Would remove" if dry else "Removed", agent, path))
    if dry:
        return True
    if payload is not None:
        write_file(path, payload)
        return True
    os.unlink(path)
    for d in note.get("dirs") or ():
        try:
            os.rmdir(os.path.join(ctx.root, *d.split("/")))      # only if empty
        except OSError:
            break
    return True


def agent_notes(record):
    notes = (record or {}).get("agents")
    notes = notes if isinstance(notes, dict) else {}
    return {a: (notes[a] if isinstance(notes.get(a), dict) else {}) for a in pa_hooks.FILES}


def check_leaving(ctx, staying):
    """Before anything is written: every file a hook is about to be taken out
    of can be read. Raises ``SettingsError``."""
    paths = {"claude": ctx.settings}
    paths.update({g: os.path.join(ctx.root, *pa_hooks.FILES[g].split("/"))
                  for g in ("codex", "agy")})
    for g, path in paths.items():
        if g not in staying and has_our_flag(_text(path)):
            read_settings(path)


def has_our_flag(text):
    return "pa_daily.py" in text and any(f in text for f in HOOK_FLAGS)


def installed_hooks(ctx):
    """The agents whose hook file holds our hook now, Claude Code aside."""
    return [a for a, rel in pa_hooks.FILES.items()
            if pa_hooks.is_ours(_text(os.path.join(ctx.root, *rel.split("/"))))]


# ------------------------------------------------------------------ context

class Context(object):
    def __init__(self, args):
        self.args = args
        self.root = os.path.realpath(args.root)
        self.config = pc.load_config(self.root)
        self.sd = str(pc.state_dir(self.root, self.config))
        self.label = project_label(self.root)
        self.launchd = (args.scheduler or ("launchd" if sys.platform == "darwin" else "cron")) \
            == "launchd"
        self.agents_dir = os.path.abspath(os.path.expanduser(
            args.launch_agents_dir or default_agents_dir()))
        self.plist = os.path.join(self.agents_dir, self.label + ".plist")
        self.log = os.path.join(self.sd, LOG_NAME)
        self.settings = os.path.join(self.root, *SETTINGS_REL.split("/"))
        self.record_path = os.path.join(self.sd, RECORD_NAME)
        # Loading is for the real agents directory only: a job file somewhere
        # else is a preview or a test.
        self.may_load = self.launchd and not args.no_load and args.launch_agents_dir is None

    def record(self):
        try:
            data = pc.read_json(self.record_path, None)
        except (ValueError, OSError):
            return None
        return data if isinstance(data, dict) else None

    def check_project(self):
        """Refuse the home directory and the file system root (neither is a
        project; the home's .claude/settings.json is the user-wide file) and
        a state directory that leads out of the project."""
        home = os.path.realpath(os.path.expanduser("~"))
        if self.root == home or os.path.dirname(self.root) == self.root:
            raise SettingsError("%s is not a project folder: nothing is scheduled for the home "
                                "directory or the file system root, and the user-wide "
                                "settings file is never edited" % self.root)
        if not pc.inside_root(self.root, pc.state_rel(self.root, self.config)):
            raise SettingsError("the state directory resolves outside the project: %s" % self.sd)

    def check_settings_target(self):
        """Refuse to write through a link that leaves the project."""
        self.check_project()
        if not pc.inside_root(self.root, SETTINGS_REL):
            raise SettingsError("%s leads outside the project; it was left untouched"
                                % self.settings)

    def domain(self):
        return "gui/%d" % os.getuid()


def say(text=""):
    sys.stdout.write(text + "\n")


# ----------------------------------------------------------------- commands

def created_record(old, want_hook, settings_existed, claude_dir_existed, created):
    """What install created in settings.json's place, this time or before."""
    was = old.get("created") if old.get("hook") and isinstance(old.get("created"), dict) else {}
    return {"settings_file": bool(was.get("settings_file")) or (want_hook and not settings_existed),
            "claude_dir": bool(was.get("claude_dir")) or (want_hook and not claude_dir_existed),
            "hooks": bool(was.get("hooks")) or created["hooks"],
            "session_start": bool(was.get("session_start")) or created["session_start"]}


def install_open(ctx, old, extra, claude, command, settings_existed, claude_dir_existed):
    """``install --when open``: hooks only, no scheduled job."""
    data, style, changed, created = claude
    dry, want_claude = ctx.args.print, data is not None
    notes = agent_notes(old)
    say("Run for %s when it is opened, %s" % (ctx.root, how_often(ctx.args.every)))
    if dry:
        say("Nothing is written (--print).")
        if want_claude:
            say("Would %s the hook in %s:" % ("write" if changed else "keep", ctx.settings))
            say("  %s" % command)
        for g, (path, payload, _) in extra.items():
            say("Would write %s:" % path)
            say(payload.decode("utf-8").rstrip("\n"))
        for g in installed_hooks(ctx):
            if g not in extra:
                drop_agent(ctx, g, notes[g], True)
        if not want_claude:
            drop_claude(ctx, old, True)
        remove_job(ctx, old, True)
        return 0
    os.makedirs(ctx.sd, exist_ok=True)
    record = {"when": "open", "every": ctx.args.every, "label": ctx.label,
              "scheduler": old.get("scheduler"), "plist": old.get("plist"),
              "hook": want_claude, "hook_command": command if want_claude else None,
              "agents": dict({g: n for g, n in notes.items() if n},
                             **{g: note for g, (_, _, note) in extra.items()}),
              "installed_at": pc.now_iso(),
              "created": created_record(old, want_claude, settings_existed, claude_dir_existed,
                                        created)}
    pc.atomic_write_json(ctx.record_path, record)      # first, so a half install can be removed
    code = remove_job(ctx, old, False)
    if want_claude:
        if changed or not settings_existed:
            os.makedirs(os.path.dirname(ctx.settings), exist_ok=True)
            write_file(ctx.settings, dump_settings(data, style).encode("utf-8"))
        say("claude hook: %s" % ctx.settings)
    else:
        code = max(code, drop_claude(ctx, old, False))
    for g in installed_hooks(ctx):
        if g not in extra:                  # chosen before, not now
            drop_agent(ctx, g, notes[g], False)
            record["agents"].pop(g, None)
    for g, (path, payload, _) in extra.items():
        os.makedirs(os.path.dirname(path), exist_ok=True)
        write_file(path, payload)
        say("%s hook: %s" % (g, path))
    record["plist"] = None
    if record["scheduler"] != "cron":       # its line may still be there: uninstall says so again
        record["scheduler"] = None
    pc.atomic_write_json(ctx.record_path, record)
    say("The user has to allow each once:")
    for g in (["claude"] if want_claude else []) + list(extra):
        say("  %s: %s" % (g, pa_hooks.APPROVE[g]))
    say("Hermes has user-wide hooks only. To add it, in ~/.hermes/config.yaml, under "
        "hooks: on_session_start:")
    say("  - command: %s" % json.dumps(ensure_ascii=False, obj=" ".join(shlex.quote(x)
                                                for x in open_argv(ctx.root, "hermes", ctx.args.every))))
    say("These files hold paths of this computer: keep them out of a shared repository.")
    say("Log: %s" % ctx.log)
    say("Remove with: " + pc.PYTHON + " %s uninstall --root %s"
        % (shlex.quote(os.path.join(SCRIPTS, "pa_schedule.py")), shlex.quote(ctx.root)))
    return code


def cmd_install(ctx):
    a = ctx.args
    ctx.check_project()
    old = ctx.record() or {}
    if a.every is None:
        a.every = old["every"] if isinstance(old.get("every"), int) and old["every"] > 0 else 1
    opening = a.when == "open"
    agents = a.agents if opening else []
    want_hook = "claude" in agents if opening else not a.no_hook
    command = open_command(ctx.root, "claude", a.every) if opening else hook_command(ctx.root)
    notes = agent_notes(old)
    data, style, changed, created = None, None, False, {"hooks": False, "session_start": False}
    settings_existed = os.path.lexists(ctx.settings)
    claude_dir_existed = os.path.isdir(os.path.dirname(ctx.settings))
    if want_hook:
        # read and merge before anything is written: an unusable settings.json stops the install
        ctx.check_settings_target()
        data, style = read_settings(ctx.settings)
        changed, created = merge_hook(data, command)
    extra = {g: plan_agent(ctx, g, notes[g]) for g in agents if g != "claude"}
    if opening or old.get("when") == "open":
        check_leaving(ctx, agents if opening else (["claude"] if want_hook else []))
    if opening:
        return install_open(ctx, old, extra, (data, style, changed, created), command,
                            settings_existed, claude_dir_existed)
    payload = plist_bytes(ctx.root, ctx.label, a.hour, a.minute, ctx.log, a.every) \
        if ctx.launchd else None
    line = None if ctx.launchd else cron_line(ctx.root, ctx.label, a.hour, a.minute, ctx.log,
                                               a.every)

    say("Run for %s at %02d:%02d, %s" % (ctx.root, a.hour, a.minute, how_often(a.every)))
    say("Label: %s" % ctx.label)
    if a.print:
        say("Nothing is written (--print).")
        if ctx.launchd:
            say("Would write %s:" % ctx.plist)
            say(payload.decode("utf-8").rstrip("\n"))
        else:
            say("Crontab line to add with `crontab -e`:")
            say(line)
        if want_hook:
            say("Would %s the SessionStart hook in %s:" % ("add" if changed else "keep",
                                                          ctx.settings))
            say(json.dumps({"type": "command", "command": command, "timeout": HOOK_TIMEOUT},
                           ensure_ascii=False))
        else:
            say("No SessionStart hook (--no-hook): %s is left alone." % ctx.settings)
        for g in installed_hooks(ctx):
            drop_agent(ctx, g, notes[g], True)
        return 0

    os.makedirs(ctx.sd, exist_ok=True)
    for g in installed_hooks(ctx):          # from "--when open"
        drop_agent(ctx, g, notes[g], False)
    if old.get("when") == "open" and old.get("hook") and not want_hook:
        drop_claude(ctx, old, False)
        old = {}
    record = {
        "when": "nightly", "every": a.every,
        "label": ctx.label,
        "scheduler": "launchd" if ctx.launchd else "cron",
        "plist": ctx.plist if ctx.launchd else None,
        "hour": a.hour, "minute": a.minute,
        "hook": want_hook or bool(old.get("hook")),
        "hook_command": command if want_hook else old.get("hook_command"),
        "installed_at": pc.now_iso(),
        "created": created_record(old, want_hook, settings_existed, claude_dir_existed, created),
    }
    # the record goes first: an install that stops half-way can still be removed
    pc.atomic_write_json(ctx.record_path, record)

    if want_hook:
        if changed or not settings_existed:
            os.makedirs(os.path.dirname(ctx.settings), exist_ok=True)
            write_file(ctx.settings, dump_settings(data, style).encode("utf-8"))
        say("SessionStart hook %s in %s" % ("added" if changed else "already present",
                                            ctx.settings))
        say("  %s" % command)
    else:
        say("No SessionStart hook (--no-hook): %s is left alone." % ctx.settings)

    code = 0
    if ctx.launchd:
        os.makedirs(ctx.agents_dir, exist_ok=True)
        write_file(ctx.plist, payload)
        say("Scheduled job written: %s" % ctx.plist)
        if ctx.may_load:
            launchctl(["bootout", "%s/%s" % (ctx.domain(), ctx.label)])
            rc, msg = launchctl(["bootstrap", ctx.domain(), ctx.plist])
            if rc == 0:
                say("Loaded into launchd.")
            else:
                say("Written but NOT loaded: launchctl bootstrap failed (%s)" % (msg or rc))
                code = 1
        else:
            say("Not loaded (%s). To load it: launchctl bootstrap %s %s"
                % ("--no-load" if a.no_load else "custom directory", ctx.domain(),
                   shlex.quote(ctx.plist)))
    else:
        say("This system has no launchd. Add this line with `crontab -e` "
            "(the crontab is not edited for you):")
        say(line)
    say("Log: %s" % ctx.log)
    say("Remove with: " + pc.PYTHON + " %s uninstall --root %s"
        % (shlex.quote(os.path.join(SCRIPTS, "pa_schedule.py")), shlex.quote(ctx.root)))
    return code


def remove_job(ctx, record, dry, ask=False):
    """Take the scheduled job away. ``ask``: also say so when there is none."""
    a = ctx.args
    code = 0
    if ctx.launchd:
        plist = ctx.plist
        if record and isinstance(record.get("plist"), str) and a.launch_agents_dir is None:
            plist = record["plist"]
        # launchd is only asked about a job that lives in the real agents directory
        unload = ctx.may_load and os.path.dirname(plist) == default_agents_dir()
        found = read_plist(plist) if os.path.isfile(plist) else None
        if found is None and os.path.lexists(plist):
            say("Left alone, not a job file of this tool: %s" % plist)
            code = 1
        elif found is None:
            if ask:
                say("No scheduled job file: %s" % plist)
        elif found.get("Label") != ctx.label:
            say("Left alone, it carries another label: %s" % plist)
            code = 1
        else:
            if dry:
                say("Would remove scheduled job: %s" % plist)
            else:
                if unload:
                    launchctl(["bootout", "%s/%s" % (ctx.domain(), ctx.label)])
                os.unlink(plist)
                say("Scheduled job removed: %s%s" % (plist, "" if unload else
                                                     " (launchd was not asked to unload it)"))
    elif ask or (record and record.get("scheduler") == "cron"):
        say("Remove the crontab line ending in \"# %s\" with `crontab -e` "
            "(the crontab is not edited for you)." % ctx.label)
    return code


def drop_claude(ctx, record, dry):
    """Take our hook out of .claude/settings.json. Returns 0, or 4 when the
    file cannot be used."""
    created = record.get("created") if record and isinstance(record.get("created"), dict) else None
    if record and record.get("hook") is False and not has_our_flag(_text(ctx.settings)):
        say("No SessionStart hook was installed%s: %s is left alone."
            % ("" if record.get("when") == "open" else " (--no-hook)", ctx.settings))
    else:
        try:
            ctx.check_settings_target()
            data, style = read_settings(ctx.settings)
            removed = remove_hook(data, created)
        except SettingsError as e:
            say("Hook not removed: %s" % e)
            return 4
        if not removed:
            say("No SessionStart hook of this tool in %s" % ctx.settings)
        else:
            made_file = bool(created and created.get("settings_file"))
            if dry:
                say("Would remove SessionStart hook from %s%s"
                    % (ctx.settings, " (the file was created by install and would be removed)"
                       if made_file and not data else ""))
            else:
                if made_file and not data:
                    os.unlink(ctx.settings)
                    if created.get("claude_dir"):
                        try:
                            os.rmdir(os.path.dirname(ctx.settings))   # only if empty
                        except OSError:
                            pass
                else:
                    write_file(ctx.settings, dump_settings(data, style).encode("utf-8"))
                say("SessionStart hook removed from %s%s"
                    % (ctx.settings, " (the file was created by install and is removed)"
                       if made_file and not data else ""))
    return 0


def cmd_uninstall(ctx):
    a = ctx.args
    record = ctx.record()
    dry = a.print
    say("%s the daily run of %s" % ("Would remove" if dry else "Removing", ctx.root))
    if dry:
        say("Nothing is removed (--print).")

    opening = bool(record) and record.get("when") == "open"
    code = remove_job(ctx, record, dry, ask=not opening)
    if opening:
        say("If a line was added to ~/.hermes/config.yaml for this project, it does nothing now; "
            "the user can remove it.")
    failed = 0
    notes = agent_notes(record)
    for g in installed_hooks(ctx):
        try:
            drop_agent(ctx, g, notes[g], dry)
        except SettingsError as e:
            say("Hook not removed: %s" % e)
            failed = 4
    failed = drop_claude(ctx, record, dry) or failed
    if failed:
        return failed

    if not dry and record is not None:
        try:
            os.unlink(ctx.record_path)
        except OSError:
            pass
    say("The state directory %s: %s" % ("would be kept" if dry else "is kept", ctx.sd))
    return code


def say_last_run(ctx):
    try:
        state = pc.read_json(os.path.join(ctx.sd, "state.json"), None)
    except (ValueError, OSError):
        state = None
    if isinstance(state, dict) and state.get("last_attempt_at"):
        say("Last run: %s (%s)%s" % (state.get("last_attempt_at"), state.get("last_status", "?"),
                                    ", report run %s" % state["last_report_run"]
                                    if state.get("last_report_run") else ""))
        say("Report:  %s" % os.path.join(ctx.sd, "last-report.md"))
    else:
        say("Last run: none yet")


def status_open(ctx, record):
    say("When:    opened, %s" % how_often(record.get("every")))
    here = installed_hooks(ctx)
    try:
        if find_our_hooks(read_settings(ctx.settings)[0]):
            here.insert(0, "claude")
    except SettingsError as e:
        say("Hook:    unknown: %s" % e)
    want = (["claude"] if record.get("hook") else []) + \
        [g for g, n in agent_notes(record).items() if n]
    missing = [g for g in want if g not in here]
    say("Hooks:   %s%s" % (", ".join(here) or "none",
                           "; missing: " + ", ".join(missing) if missing else ""))
    say("Whether an agent allowed its hook is not visible from here.")
    say_last_run(ctx)
    if not record:
        say("The install record is missing, so these hooks start nothing: run install again.")
    full = bool(here) and not missing and bool(record)
    say("Installed: %s" % ("yes" if full else "partly" if here else "no"))
    return 0 if full else 1


def cmd_status(ctx):
    record = ctx.record()
    say("Project: %s" % ctx.root)
    say("Label:   %s" % ctx.label)
    if (record or {}).get("when") == "open" or installed_hooks(ctx) \
            or "--on-open" in _text(ctx.settings):
        return status_open(ctx, record or {})
    job = None
    if ctx.launchd:
        found = read_plist(ctx.plist) if os.path.isfile(ctx.plist) else None
        job = bool(found) and found.get("Label") == ctx.label
        if job:
            when = found.get("StartCalendarInterval") or {}
            say("Job:     %s, at %02d:%02d, %s"
                % (ctx.plist, int(when.get("Hour", 0)), int(when.get("Minute", 0)),
                   how_often((record or {}).get("every"))))
            if ctx.may_load:
                rc, _ = launchctl(["print", "%s/%s" % (ctx.domain(), ctx.label)])
                say("Loaded:  %s" % ("yes" if rc == 0 else "no"))
        else:
            say("Job:     not installed (%s)" % ctx.plist)
    else:
        job = bool(record) and record.get("scheduler") == "cron"
        say("Job:     %s; look for the crontab line ending in \"# %s\""
            % ("install was run for cron" if job else "not installed", ctx.label))
    hook = False
    try:
        data, _ = read_settings(ctx.settings)
        hook = bool(find_our_hooks(data))
        say("Hook:    %s (%s)" % ("installed" if hook else "not installed", ctx.settings))
    except SettingsError as e:
        say("Hook:    unknown: %s" % e)
    say_last_run(ctx)
    hook_wanted = not (record and record.get("hook") is False)
    full = bool(job) and (hook or not hook_wanted)
    say("Installed: %s" % ("yes%s" % ("" if hook_wanted else " (without the hook, as installed)")
                           if full else ("partly" if job or hook else "no")))
    return 0 if full else 1


# ------------------------------------------------------------ command line

def build_parser():
    ap = argparse.ArgumentParser(
        prog="pa_schedule.py",
        description="Install, inspect or remove the daily run of one project: a scheduled "
                    "job (launchd on macOS, a printed crontab line elsewhere) and a "
                    "SessionStart hook in the project's .claude/settings.json.")
    ap.add_argument("command", choices=("install", "status", "uninstall"))
    ap.add_argument("--root", required=True, help="project folder")
    ap.add_argument("--when", choices=("open", "nightly"),
                    help="install, required, the user's choice: open = in the background when the "
                         "folder is opened in an agent; nightly = at a fixed time")
    ap.add_argument("--agents", help="with --when open: comma-separated, from %s (default: those "
                                     "found on PATH)" % ", ".join(pa_hooks.AGENTS))
    ap.add_argument("--every", type=int, metavar="DAYS",
                    help="at least this many days between two runs (default: as installed "
                         "before, else 1)")
    ap.add_argument("--hour", type=int, help="nightly: hour, 0-23 (default 3)")
    ap.add_argument("--minute", type=int, help="nightly: minute, 0-59 (default 0)")
    ap.add_argument("--launch-agents-dir",
                    help="write the launchd job file here instead of ~/Library/LaunchAgents; "
                         "a job in another directory is never loaded")
    ap.add_argument("--no-load", action="store_true",
                    help="write or remove the job file without calling launchctl")
    ap.add_argument("--print", action="store_true",
                    help="show what would be written or removed and change nothing")
    ap.add_argument("--no-hook", action="store_true",
                    help="install: do not add the SessionStart hook; .claude/settings.json "
                         "is left alone")
    ap.add_argument("--scheduler", choices=("launchd", "cron"), help=argparse.SUPPRESS)
    return ap


def install_options(args):
    """Check the options of install that belong together. Returns the problem, or None."""
    if args.when is None:
        return ("--when is missing. Ask the user: \"open\" (in the background when the folder is "
                "opened in an agent) or \"nightly\" (at a fixed time)")
    if args.every is not None and args.every < 1:
        return "--every must be 1 or more"
    if args.when == "nightly" and pc.WINDOWS and not args.scheduler:
        return "--when nightly is not available on Windows; use --when open"
    if args.when == "nightly":
        return "--agents belongs to --when open" if args.agents else None
    if args.no_hook or args.hour is not None or args.minute is not None:
        return "--hour, --minute and --no-hook belong to --when nightly"
    if args.agents is None:
        args.agents = pa_hooks.installed_agents()
        return None
    args.agents = [x.strip() for x in args.agents.split(",") if x.strip()]
    unknown = [x for x in args.agents if x not in pa_hooks.AGENTS]
    if unknown or not args.agents:
        return "--agents takes %s" % ", ".join(pa_hooks.AGENTS)
    return None


def main(argv=None):
    args = build_parser().parse_args(argv)
    if not os.path.isdir(args.root):
        sys.stderr.write("not a directory: %s\n" % args.root)
        return 2
    if args.command == "install":
        problem = install_options(args)
        if problem:
            sys.stderr.write(problem + "\n")
            return 2
    args.hour = 3 if args.hour is None else args.hour
    args.minute = args.minute or 0
    if not (0 <= args.hour <= 23 and 0 <= args.minute <= 59):
        sys.stderr.write("--hour must be 0-23 and --minute 0-59\n")
        return 2
    try:
        ctx = Context(args)
        if args.command == "install":
            return cmd_install(ctx)
        if args.command == "uninstall":
            return cmd_uninstall(ctx)
        return cmd_status(ctx)
    except (SettingsError, pc.ConfigError) as e:
        sys.stderr.write("%s\n" % e)
        return 4
    except OSError as e:
        sys.stderr.write("could not finish: %s\n" % e)
        return 1


if __name__ == "__main__":
    sys.exit(main())
