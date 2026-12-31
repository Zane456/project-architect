# The daily unattended run

Read this when the user wants the folder kept tidy by itself, when it is opened or at night, or asks what such a run did.

## Contents
- What the run does
- Pipeline
- What it may and may not change
- Installing: when opened, or at night
- config.json
- When a run fails

## What the run does

At most once a day, or less often, with nobody watching: put files where the rules say, repair facts in the rules that the disk has outrun, keep memory clean, record the day's decisions and status changes from the project's sessions, and leave one short report. It asks nothing during the run; open questions go to `pending.json` and the report.

## Pipeline

```
python3 scripts/pa_daily.py --root <project> [--dry-run]
```

1. **Lock.** One run at a time; a stale lock older than three hours is taken over. With `--every N` (always set for runs started on opening) it stops here when a run called the planner in the last N days (that run may ask once more after a malformed answer); a check that found no change does not count.
2. **Scan and fingerprint.** If the fingerprint equals the last run's and no session for this project has changed since, write `No change since last run` and stop. No model is called.
3. **Build the planner input** by script: rule file text, findings, the file listing (names, sizes, dates), the first lines of files that findings point at, the tail of each memory file, and a digest of the day's sessions (`pa_sessions.py`: what the user typed, what the agent replied, and the project paths each session's tools read or wrote — paths only, never their content), and every action of runs the user undid, so they are not planned again. Credential-like files are never read and never included, and every excerpt passes through the redaction function (`scan-and-markers.md`). Sessions come from Claude Code, Codex, pi and Grok, without prompts a program started; Antigravity sessions are only counted, and the report says so.
4. **Plan.** The input goes to the planner command on stdin with `assets/planner-prompt.md`. The planner has no tools and cannot touch the disk; it returns plan JSON as text.
5. **Validate.** Output that is not a well-formed plan is asked for once more, with the parse error and a note to keep the reasoning short and print the whole JSON (a planner that runs out of output mid-answer may print only its continuation); each call has the full `planner_timeout`. A second such answer means a failed run: nothing is applied, the report says so. Outside a dry run the outputs are kept in `plans/<run>.rejected.txt` and `plans/<run>.rejected-retry.txt`.
6. **Apply** with `pa_apply.py --mode unattended`.
7. **Rescan.** A run that left the folder worse (new dead pointers) is undone automatically.
8. **Report** to `last-report.md`; update `state.json` and `pending.json`.

`--dry-run` performs steps 2–5, prints the plan and what would be refused, and changes nothing.

## What it may and may not change

May, subject to the project's `pa:authority` list:
- move files and folders to where the landing rules put them;
- move superseded versions and stale items to the archive;
- sort the inbox;
- fix facts in rule files: a dead path, a map line for a new top-level entry, a missing memory file;
- append to memory files, bring the status file up to date, replace the one line of a fact that changed, add a note to the end of a decision that was reversed;
- move the oldest entries of an over-long record to the archive, exactly the lines the scan names;
- discard regenerable items the project's rules list under `pa:discard`.

May not, enforced by script:
- flatten the tree: `too-deep` and `single-child-chain` are reported, and the moves wait for a session.
- rename: `unclear-name`, `look-alike-names` and `mixed-axis` are reported, and the renames wait for a session.
- change what a rule means. Adding a kind of content, changing where something goes, rewriting red lines — these happen only in a session with the user present. The reason: the rules are what every later run obeys, so a wrong rule written at night misplaces files the next night.
- touch protected paths, nested repositories, credential-like files, or files modified in the last few minutes, downloads that are not finished, documents open in an office program, and files that are only in the cloud;
- delete or overwrite anything.

Anything it wanted to do and could not is listed in the report under "Noticed, not handled".

## Installing: when opened, or at night

Only when the user asks for it on a named project. Two ways; the user chooses, so ask and explain both unless they already said which:

| | `--when open` | `--when nightly` |
|---|---|---|
| starts | in the background, when the folder is opened in an agent | at a fixed time |
| on Windows | Claude Code, with Git Bash installed; the other agents are untried there | not available |
| computer off or folder unused | nothing is missed or spent | that night is skipped; asleep: runs on waking (launchd) |
| works with | a session in Claude Code, Codex, Grok, pi, Antigravity | any agent, or none |
| files may move | in the first minutes of the user's work | while nobody works |

```
python3 scripts/pa_schedule.py install --root <project> --when open [--every <days>] [--agents claude,codex,grok,pi,agy]
python3 scripts/pa_schedule.py install --root <project> --when nightly [--every <days>] [--hour 3] [--minute 30]
python3 scripts/pa_schedule.py status  --root <project>
python3 scripts/pa_schedule.py uninstall --root <project>
```

`--every 3` leaves at least three days between two runs that call the planner; without it, the interval installed before, else one. A failed run is tried again the next day. Say so when cost comes up: a run costs the same however few files changed. Installing one replaces the other, and installing again changes the interval. `uninstall` removes either and leaves the state directory. A crontab line is the user's to remove: pass that on.

Before installing: run the Upgrade use once in the session so the rules carry markers, then `pa_daily.py --dry-run` and show the user the result. Install after that dry run looks right.

**`--when open`** puts one session-start hook per agent into the project (default: the agents found on PATH), all calling `pa_daily.py --on-open`. The hook returns at once; the run goes on when the window is closed, and the next session shows its report. Pass on what `install` prints: each agent asks the user to allow the hook once, and Hermes needs a line the user adds. Tell the user what it does not do:
- It fires only for a session opened in the project folder itself. Claude Code reads no hook of a parent folder, so a session in a subfolder starts nothing (Grok does look upwards, inside one git repository).
- Codex, Antigravity and Hermes fire it with the first message, not when the window opens.
- A file added after a run waits for the next one that is due.
- It starts nothing after a compaction, in a fork, from a copy of the project, or for `claude -p`. A headless run of another agent may start one.
- The planner runs with the provider settings of the session that was opened.

**`--when nightly`** adds a scheduled job (launchd on macOS, a crontab line to paste elsewhere) and a SessionStart hook in `.claude/settings.json` that prints at most three lines when a report is unread or questions are pending.

## config.json

All optional. Edited directly, not through a plan; name the change in the report.

| Key | Default | Meaning |
|---|---|---|
| `planner_cmd` | `["claude", "-p", "--tools", "", "--strict-mcp-config", "--settings", "{\"disableAllHooks\":true}"]` | hooks are off so that the user's own session hooks neither record this call nor add text to the plan; a replacement `claude` command keeps that option. Command that reads the prompt on stdin and prints the plan; replace to use another model or provider |
| `planner_timeout` | `900` | seconds per planner call (a malformed answer is asked for once more) |
| `session_digest_cmd` | none | command printing a digest of today's sessions for this project; when unset, `pa_sessions.py` reads the transcripts of the agents it knows. Set it for an agent it does not know |
| `sessions_dir` | derived from the project path | where the agent stores this project's session transcripts; when set, only this folder is read |
| `stale_days` | `3` | status older than content by this much is stale |
| `kept_days` | `30` | a record's newest entry older than content by this many days is `not-kept`; `0` turns the check off |
| `quiet_minutes` | `10` | files modified more recently are skipped |
| `max_moves` | `200` | per run |
| `status_dated_lines` | `8` | dated lines a status file may hold before `status-history` |
| `record_max_lines` | `300` | length limit for decisions, log and annoyances files; the whole file may also hold at most this many × 125 bytes (300 → 37.5 KB) |
| `max_depth` | `3` | folder levels below the root before `too-deep`; `0` turns the check off |
| `depth_exempt` | none | globs whose inside is not judged for depth |
| `name_exempt` | none | globs whose name and inside the name checks do not judge |
| `keep_runs` | `30` | runs whose journal, backups and trash are kept; older ones are pruned and named in the report |
| `external_ref_globs` | `~/Library/LaunchAgents/*.plist`, `~/.config/systemd/user/*.service`, `*.timer`, `~/.claude/settings.json` | files outside the project searched for references into it |
| `rule_scan_exclude` | none | globs where nested rule files are not looked for |
| `state_dir` | `.claude/project-architect` | where state lives; see `plan-format.md` for how to move it |

## When a run fails

The report's first line says `FAILED` with the reason. A failed run is rolled back. A killed run is not rolled back: the next scan and report name it `unfinished-run`; undo it; finish its plan and settle it with `pa_undo.py --root <project> <run_id> --keep` only when the user has since built on its result. Check `journal/<run>.jsonl` for the step that failed. A planner that is unavailable is a failed run with no changes; the next day's run retries.

To reverse a successful run: the undo command is the last line of its report.
