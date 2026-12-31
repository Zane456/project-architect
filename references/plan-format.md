# Plans, scripts and guarantees

The model judges and writes a plan. Scripts scan, execute, journal and undo. This file is the contract between the two. Together with `scan-and-markers.md` it is the whole of what the scripts do; their source adds nothing a plan needs, and `--dry-run` answers what a given plan would do.

Scripts: `scripts/pa_scan.py`, `scripts/pa_apply.py`, `scripts/pa_undo.py`, `scripts/pa_report.py`, `scripts/pa_daily.py`, `scripts/pa_sessions.py`, `scripts/pa_schedule.py`, `scripts/pa_common.py` (shared code).

## Contents
- State directory
- Plan JSON
- `pa_apply.py` — what it enforces
- `pa_undo.py`
- `pa_report.py`
- Report

Markers, finding types, credential-like file names and redaction are in `scan-and-markers.md`.

## State directory

`<project>/.claude/project-architect/` by default. A project whose rules reserve another place moves it in one of two ways: a `config.json` at the default location containing only `state_dir` (a relative path inside the project), or the environment variable `PA_STATE_DIR`. The scheduled job exports the variable when it was set at install time.

| Path | Holds |
|---|---|
| `config.json` | optional settings (see `daily.md`) |
| `state.json` | last fingerprint, last run id, session cursor |
| `plans/<run>.json` | the plan that was applied |
| `journal/<run>.jsonl` | one line per step, written before the step runs |
| `backups/<run>/` | pre-change copy of every edited file |
| `reports/<run>.md`, `last-report.md` | what the user reads |
| `pending.json` | open questions, never re-asked once listed. When the user has answered one and its plan is applied, set `"answered": "<the answer, with the date>"` on it, directly in the file; until then it counts as open |
| `moves.tsv` | every move ever made, old path and new; never pruned. `pa_scan.py --related <old path>` reads it |
| `trash/<run>/` | discarded items, kept until the run is pruned |
| `lock/` | atomic run lock (on Windows also `lock-guard`, an empty file) |

Run id = `YYYYMMDD-HHMMSS`, always greater than every run id already used in this state directory. The state directory is never scanned, moved or edited by a plan; `config.json` and `pending.json` are edited directly, and the report says so.

## Plan JSON

```json
{
  "run_note": "one line: what this run is for",
  "actions": [
    {"op": "mkdir",  "path": "archive/2026"},
    {"op": "move",   "from": "draft v2.md", "to": "archive/2026/draft v2.md", "class": "archive-stale", "why": "superseded by v3", "fixes": "F4"},
    {"op": "edit",   "file": "CLAUDE.md", "old": "`docs/old.md`", "new": "`docs/guide.md`", "class": "fix-rule-facts", "why": "file was renamed", "fixes": "F1"},
    {"op": "write",  "file": "DECISIONS.md", "content": "# Decisions\n", "why": "rules name it, file absent", "fixes": "F6"},
    {"op": "append", "file": "DECISIONS.md", "text": "- 2026-01-02 chose X over Y", "class": "update-memory", "why": "decided in session", "source": "session:ab12"},
    {"op": "discard", "path": "build/cache.bin", "class": "discard", "why": "regenerable cache, rule allows removal", "fixes": "F8"},
    {"op": "archive-lines", "file": "DECISIONS.md", "from_line": 5, "to_line": 180, "to": "archive/DECISIONS-2025.md", "class": "archive-stale", "why": "record over its length limit", "fixes": "F9"}
  ],
  "observations": [{"about": "data/raw", "note": "two files look like duplicates; content not compared", "finding": "F9"}],
  "questions": [{"id": "which-version-is-current", "ask": "...", "options": ["...", "..."], "default": "...", "paths": ["..."]}]
}
```

- `move` handles files and directories. `to` is the full new path, not the parent.
- `edit`: `old` must occur exactly once in the file. Only prose documents (`.md`, `.txt`, `.rst`, `.org`, `.adoc`) can be edited, except `.txt` files a build or installer reads (`CMakeLists.txt`, `*requirements*.txt`, `*constraints*.txt`, `.txt` under `requirements/`, `runtime.txt`, `packages.txt`, `apt.txt`), which count as config; an edit of code, LaTeX or a config file is refused.
- `write` creates a file that does not exist; it refuses to recreate a code, LaTeX or config file at a path this run moved or discarded it from, since that is an edit by another route; the move or discard that would empty the place for such a write is refused too, so the original stays. `append` adds lines to the end of an existing prose document.
- `archive-lines` moves lines `from_line`..`to_line` (1-based, inclusive) of a memory file of kind `decisions`, `log` or `annoyances` to the end of `to` (created if absent, must lie inside an archive area). Both files are backed up; undo restores both. A range that begins or ends inside a dated entry is refused.
- `discard` takes a file or a directory that matches a `pa:discard` glob and moves it into `trash/<run>/` under the state directory, keeping its relative path.
- `class` is required in unattended mode for every action, `mkdir` included, and optional in session mode.
- `observations`: everything noticed and not acted on. They all reach the report. A defect you only worked around counts: where two files disagree and you followed one, record both and that the other still stands as it was.
- `questions`: only where no unique correct answer exists. `id` is a stable slug so the same question is never asked twice. Told not to ask: leave it empty. What only the user can answer (the content of their work, not its layout, rules or which file is current) goes as open items into the project's status file, and the report says where without posing a question. Decide the rest and put each choice in `observations` with how to change it; a rule or fact the user wrote stays as written.

## pa_apply.py

```
python3 scripts/pa_apply.py --root <project> --plan <plan.json> --mode session|unattended [--dry-run]
```

Enforced in every mode. A refused action is skipped and reported; the rest of the plan continues.

1. Nothing is deleted by a plan. `discard` moves an item into the trash of the state directory, where undo can bring it back until that run is pruned (`keep_runs`, default 30 runs; pruning is the only deletion the tool ever performs, it only touches its own state directory, and each pruned run is named in the report). Undo works on whole runs: to bring back one item, undo its run and plan the rest again. A `discard` of anything not matching a `pa:discard` glob is refused. No overwrite: a destination that exists (including a dangling symlink) is refused.
2. Every path resolves inside the project root after `realpath`. Absolute paths and `..` escapes are refused.
3. Protected globs, credential-like files, `.git/`, the state directory and anything inside a nested repository are never touched.
4. An unfinished download, a document open in an office program (its `~$` or `.~lock.` file is there), and a folder holding one, are not moved. A new name with `< > : " | ? * \`, a dot or space at its end, or over 255 bytes is refused. A file that is only in the cloud counts as present; nothing is written over it.
   A move whose source is the target of an inbound reference from outside the project is refused and listed.
5. Journal first: each step is written to the journal before it runs. Any exception rolls the step back from backup and marks the run `failed`.
6. Reference rewrite after a move. What is rewritten is exactly what the scan checks: in markdown, backticked path tokens (including a slash-less name when it is the whole old path, such as `` `docs` ``), link targets (percent-encoding in either case decoded), `@imports` and tree lines; in `.txt`, `.rst`, `.org`, `.adoc`, quoted strings that are the old path. Code, LaTeX and config files resolve paths at run time against a working directory the tool cannot know, so they are never rewritten: a move that one of them names by its old path (or a moved code file whose own relative paths would break) is refused with the file and line — leave that item in place and report it. That covers names without quotes in shell scripts, build files and configs (`cat d.csv`, `data: d.csv`, `COPY src /app`), Python imports and relative JavaScript/TypeScript imports, and a script that finds files from its own location (`__file__`, `$(dirname "$0")`); a script moved to the archive is exempt from the last two for its own needs. Each hit is replaced with the correctly recomputed new path, relative to the root or to the referencing file as it was written. The moved file's own relative links are fixed. Mentions in plain prose and inside fenced code blocks are not rewritten; they are listed in the report. Only files that are certainly text are touched: no NUL byte anywhere in the file, and either valid UTF-8 or a known text extension; encoding and line endings are preserved byte for byte outside the replaced tokens.
   A command counts as well: a script, hook, task or config file that runs the item by path (`sh a/b.sh`, `"$CLAUDE_PROJECT_DIR"/a/b.sh`, `./a/b.sh`), git's own hooks, `.claude/settings.local.json` and `.mcp.json` included (matched by script; nothing but the line number is shown). A `[[wiki link]]` that the move would break (a new name, or a link that spells the folder) refuses it too.
   This is matching on text, not running the code. Not seen: a path a program puts together from pieces, and modules other languages find by name (a MATLAB function, a Go or Java package). Before moving code, search for its name.
7. Symlinks inside the project that pointed at a moved path are retargeted.
8. After the last step the project is rescanned. If the run introduced a `dead-pointer` that the plan did not also fix, the run is undone automatically and reported as failed.

Extra limits in `--mode unattended`:

- Each action's `class` must be allowed by `pa:authority`.
- Under class `update-memory`: memory files named in `pa:memory` may be appended to, and the status file edited. In a `facts` file an `edit` may replace one whole entry line by one line that still holds every word and number of the old one, a bracket at its end aside (`- fee: 7 (2026-01-05, was 5)`); in a `decisions` file it may only add to the end of one line. Both need `source` (`session:<id>`). An append to either gets ` (session:<id>)` at its end when its text does not name the session.
- `archive-lines` takes only the range a fresh count gives as the oldest entries (`oldest_lines` of the `record-long` finding). A file that changed since the scan therefore gives a refusal, never a wrong cut.
- An `edit` of a rule file must carry `fixes` naming a current finding, and is limited to the token: for a `dead-pointer`, `old` and `new` may differ only in that one path token, and the new path must exist on disk (or be created by the same plan); for `unmapped`, the edit may only insert one new line for that entry inside the map block. Anything else on the line stays byte-identical. No other finding type permits a rule edit.
- No `write` or `append` to a rule file, to any file a rule file imports or lists under `pa:rules`, or of any text containing a `pa:` marker.
- No flattening: a `move-files` or `move-dirs` move is refused when its `fixes` names a `too-deep` or `single-child-chain` finding, when its source is, holds or lies inside a folder a `too-deep` finding lists in `members`, or when it is, holds or lies inside a `single-child-chain` finding's `path`.
- No renaming: a `move-files` or `move-dirs` move is refused when its `fixes` names an `unclear-name`, `look-alike-names` or `mixed-axis` finding, or when its source is, holds or lies inside an item an `unclear-name` finding's `path` or a `look-alike-names` finding's `members` names, a folder a `mixed-axis` finding lists in `dated` or `topics`, or that finding's own folder.
- While an `unfinished-run` is open, every `move`, `discard`, `archive-lines` and `mkdir` is refused.
- Files modified within the last `quiet_minutes` (default 10) are skipped: someone may be working.
- At most `max_moves` moves per run (default 200); beyond that the rest become observations.

`--dry-run` prints what would be applied and refused, and changes nothing, state directory included. It predicts the real run: the same refusals (destinations taken by an earlier action of the plan, case-insensitive name clashes) and the same rollback — it evaluates the dead-pointer check against the rule files as they would read and the paths as they would be after the plan.

Exit codes: `0` applied, `2` some actions refused, `3` run failed and was rolled back, `4` plan malformed (nothing applied).

## pa_undo.py

```
python3 scripts/pa_undo.py --root <project> <run_id> [<run_id> ...] [--dry-run]
```

Several run ids are undone newest first, whatever order they are given in, and the undo stops at the first run that does not complete. When a session made more than one run, the final message gives one command naming all of them, never a sequence of commands for the user to order.

`--keep` instead of an undo settles a run that was cut off (`unfinished-run`) and whose result stays; it changes no project file.

Reverses the journal last step first, including bringing discarded items back from the trash. What the user did since stays: a moved file that was edited goes back with the edit; an edited rule or memory file loses only the run's own lines; a file the run created and somebody worked on stays. A conflict, left alone and listed, is only what cannot be told apart: the same lines changed on both sides, the old place taken by another file, something a later run touched (undo that run first). With a conflict the undo exits non-zero and is not marked complete; the rest is put back. Directories the run created are removed only if empty. Undoing twice is refused.

## pa_report.py

```
python3 scripts/pa_report.py --root <project> [<run_id> ...]
```

Read-only. Prints what the given runs changed, then one numbered list: open questions; what every given run noted, left or refused; findings a fresh scan still has, by type. Then one undo command for all the runs given, and last the layout of the final message. `last-report.md` covers only the last run, so give every run made for the request. A run already undone or rolled back is left out; one that was cut off is named as such, with the steps it did. No run ids: questions and findings only. Exit codes: `0` listed, `2` bad arguments, unknown run or unusable scan.

## Report

`last-report.md` is plain text, under 40 lines when nothing unusual happened:

```
<verdict line>
Done (N): grouped one line each
Noticed, not handled (N): every observation and every open finding
Needs your decision (N): question, options, default (told not to ask: choices made, and where open items were recorded)
Refused (N): action and the rule that refused it
Undo: python3 <skill>/scripts/pa_undo.py --root <project> <run_id>
```

Verdict line: `No change since last run`, `Applied N changes, M open items`, or `FAILED: <reason>, rolled back`. It never says the folder is clean while any open finding, observation or question exists.
