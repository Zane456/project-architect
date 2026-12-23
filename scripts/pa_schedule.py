#!/usr/bin/env python3
"""Install, inspect or remove the daily schedule of one project.

    python3 pa_schedule.py install   --root <project> [--hour H] [--minute M] [--no-hook]
    python3 pa_schedule.py status    --root <project>
    python3 pa_schedule.py uninstall --root <project>

Options for all three: [--launch-agents-dir DIR] [--no-load] [--print]

install does two things and prints both:
1. a scheduled job that runs pa_daily.py with this Python once a day.
   macOS: a launchd property list in ~/Library/LaunchAgents (or
   --launch-agents-dir), loaded with launchctl unless --no-load is given or
   another directory was named. Elsewhere: the crontab line is printed and
   the crontab is left alone.
2. a SessionStart hook merged into <project>/.claude/settings.json that runs
   "pa_daily.py --hook-summary". Existing keys and hooks are kept; installing
   twice leaves one entry. --no-hook leaves settings.json alone, for a
   project whose rules keep tools out of .claude/.

When PA_STATE_DIR is set at install time, the job and the hook carry it, so
both find the state directory the project's rules reserve.

uninstall removes exactly these two things and keeps the state directory.
--print shows what would be written or removed and changes nothing.

The job label is "com.project-architect." + a slug of the folder name + "-"
+ the first 8 hex digits of the SHA-1 of the folder's absolute path.

Exit codes: 0 done (status: fully installed), 1 not or partly installed /
could not finish, 2 bad arguments, 4 settings.json or config.json unusable.

Standard library only, Python 3.9+.
"""
import argparse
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

LABEL_PREFIX = "com.project-architect."
DAILY = os.path.join(SCRIPTS, "pa_daily.py")
HOOK_MARKS = ("pa_daily.py", "--hook-summary")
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


def daily_argv(root):
    return [python_path(), DAILY, "--root", root]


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


def default_agents_dir():
    return os.path.join(os.path.expanduser("~"), "Library", "LaunchAgents")


# ----------------------------------------------------------------- launchd

def plist_bytes(root, label, hour, minute, log_path):
    env = {"PATH": os.environ.get("PATH") or FALLBACK_PATH,
           "LANG": os.environ.get("LANG") or "en_US.UTF-8"}
    for name in PASS_ENV:
        if os.environ.get(name):
            env[name] = os.environ[name]
    data = {
        "Label": label,
        "ProgramArguments": daily_argv(root),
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


def cron_line(root, label, hour, minute, log_path):
    cmd = env_prefix(PASS_ENV) + " ".join(shlex.quote(a) for a in daily_argv(root))
    line = "%d %d * * * %s >> %s 2>&1 # %s" % (minute, hour, cmd, shlex.quote(log_path), label)
    return line.replace("%", "\\%")      # "%" is a line break to cron


# ----------------------------------------------------------- settings.json

def is_our_hook(h):
    return (isinstance(h, dict) and isinstance(h.get("command"), str)
            and all(mark in h["command"] for mark in HOOK_MARKS))


def read_settings(path):
    """``(data, style)`` for settings.json; a missing file is an empty
    object. ``style`` = (indent, ensure_ascii, trailing newline) as found, so
    the file is written back the way it was. Raises ``SettingsError`` when
    the file is not a JSON object."""
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except FileNotFoundError:
        return {}, ("  ", False, True)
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
    return data, (m.group(1) if m else "  ", ascii_only, text.endswith("\n") or not text)


def dump_settings(data, style):
    indent, ascii_only, newline = style
    return json.dumps(data, ensure_ascii=ascii_only, indent=indent) + ("\n" if newline else "")


def _session_start(data, create):
    """The SessionStart list, or None. Raises on a shape that cannot be merged."""
    hooks = data.get("hooks")
    if hooks is None:
        if not create:
            return None
        hooks = data["hooks"] = {}
    if not isinstance(hooks, dict):
        raise SettingsError('"hooks" in settings.json is not an object; it was left untouched')
    ss = hooks.get("SessionStart")
    if ss is None:
        if not create:
            return None
        ss = hooks["SessionStart"] = []
    if not isinstance(ss, list):
        raise SettingsError('"hooks.SessionStart" in settings.json is not a list; '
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


def merge_hook(data, command):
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
    ss.append({"hooks": [{"type": "command", "command": command, "timeout": HOOK_TIMEOUT}]})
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

def cmd_install(ctx):
    a = ctx.args
    ctx.check_project()
    want_hook = not a.no_hook
    command = hook_command(ctx.root)
    data, style, changed, created = None, None, False, {"hooks": False, "session_start": False}
    settings_existed = os.path.lexists(ctx.settings)
    claude_dir_existed = os.path.isdir(os.path.dirname(ctx.settings))
    if want_hook:
        # read and merge before anything is written: an unusable settings.json stops the install
        ctx.check_settings_target()
        data, style = read_settings(ctx.settings)
        changed, created = merge_hook(data, command)
    payload = plist_bytes(ctx.root, ctx.label, a.hour, a.minute, ctx.log) if ctx.launchd else None
    line = None if ctx.launchd else cron_line(ctx.root, ctx.label, a.hour, a.minute, ctx.log)

    say("Daily run for %s at %02d:%02d" % (ctx.root, a.hour, a.minute))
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
        return 0

    os.makedirs(ctx.sd, exist_ok=True)
    old = ctx.record() or {}
    old_created = old.get("created") if isinstance(old.get("created"), dict) else {}
    record = {
        "label": ctx.label,
        "scheduler": "launchd" if ctx.launchd else "cron",
        "plist": ctx.plist if ctx.launchd else None,
        "hour": a.hour, "minute": a.minute,
        "hook": want_hook or bool(old.get("hook")),
        "hook_command": command if want_hook else old.get("hook_command"),
        "installed_at": pc.now_iso(),
        "created": {
            "settings_file": bool(old_created.get("settings_file"))
            or (want_hook and not settings_existed),
            "claude_dir": bool(old_created.get("claude_dir"))
            or (want_hook and not claude_dir_existed),
            "hooks": bool(old_created.get("hooks")) or created["hooks"],
            "session_start": bool(old_created.get("session_start")) or created["session_start"],
        },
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
    say("Remove with: python3 %s uninstall --root %s"
        % (shlex.quote(os.path.join(SCRIPTS, "pa_schedule.py")), shlex.quote(ctx.root)))
    return code


def cmd_uninstall(ctx):
    a = ctx.args
    record = ctx.record()
    created = record.get("created") if record and isinstance(record.get("created"), dict) else None
    dry = a.print
    say("%s the daily run of %s" % ("Would remove" if dry else "Removing", ctx.root))
    if dry:
        say("Nothing is removed (--print).")
    code = 0

    # 1. the scheduled job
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
    else:
        say("Remove the crontab line ending in \"# %s\" with `crontab -e` "
            "(the crontab is not edited for you)." % ctx.label)

    # 2. the hook
    if record and record.get("hook") is False:
        say("No SessionStart hook was installed (--no-hook): %s is left alone." % ctx.settings)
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

    if not dry and record is not None:
        try:
            os.unlink(ctx.record_path)
        except OSError:
            pass
    say("The state directory %s: %s" % ("would be kept" if dry else "is kept", ctx.sd))
    return code


def cmd_status(ctx):
    record = ctx.record()
    say("Project: %s" % ctx.root)
    say("Label:   %s" % ctx.label)
    job = None
    if ctx.launchd:
        found = read_plist(ctx.plist) if os.path.isfile(ctx.plist) else None
        job = bool(found) and found.get("Label") == ctx.label
        if job:
            when = found.get("StartCalendarInterval") or {}
            say("Job:     %s, daily at %02d:%02d" % (ctx.plist, int(when.get("Hour", 0)),
                                                   int(when.get("Minute", 0))))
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
    ap.add_argument("--hour", type=int, default=3, help="hour of the daily run, 0-23 (default 3)")
    ap.add_argument("--minute", type=int, default=0, help="minute, 0-59 (default 0)")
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


def main(argv=None):
    args = build_parser().parse_args(argv)
    if not os.path.isdir(args.root):
        sys.stderr.write("not a directory: %s\n" % args.root)
        return 2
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
