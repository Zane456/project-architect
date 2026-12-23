# Markers in rule files, and what the scan reports

Read this before adding markers to a rule file or interpreting scan output. The plan format and what the executor enforces are in `plan-format.md`.

## Contents
- Markers in rule files
- `pa_scan.py` — findings, fingerprint, credential-like files, redaction, `--related`

## Markers in rule files

Markers are HTML comments. Claude Code strips block-level HTML comments before loading a rule file, so they cost it no context; other agents may see them. A marker applies to the next list, table or code block (skipping blank lines and one heading). A marker in a nested entry file governs that folder only, its globs taken relative to it; a request scoped to one folder writes its markers there, never into the root entry (a root `no-check` outside the request goes to the report). All are optional; a folder with none still gets the generic checks.

In list blocks only the backticked token that **opens** an item counts; backticked text later in the line is description. So `- never delete; move to `archive/`` protects nothing, while `- `sources/raw/` — never edited` protects `sources/raw/`. A marker followed by no block is `empty`: an empty `pa:authority` allows nothing, an empty list elsewhere means no entries.

| Marker | The block after it | Script use |
|---|---|---|
| `<!-- pa:tree -->` | list, one entry per line: a backticked path relative to the project root, then a description; or a tree drawing in a code block | top-level disk entries missing from it → `unmapped`; entries not on disk → `dead-pointer` |
| `<!-- pa:landing -->` | table `what | pattern | where`; `pattern` = one or more backticked globs, `where` = one backticked directory | rows are tried in order, first match wins; a file at the project root or in the inbox whose row points elsewhere → `misplaced`; a row whose `what` cell contains `strict` is checked project-wide |
| `<!-- pa:memory -->` | table `kind | file | written when`; kinds: `status`, `decisions`, `facts`, `people`, `inbox`, `log`, `annoyances` | missing file → `missing-memory-file`; status older than content → `stale-status`; inbox not empty → `inbox-items` |
| `<!-- pa:archive -->` | list of backticked directories | archive area: never scanned for `misplaced`, valid destination for stale items |
| `<!-- pa:protected -->` | list of backticked globs | never moved or edited by any plan, any mode |
| `<!-- pa:discard -->` | list of backticked globs for regenerable items the project's own rules allow removing (build caches and the like) | matching items → `discardable`; the only things a `discard` action accepts |
| `<!-- pa:authority -->` | list of backticked action classes the unattended run may perform | unattended plans are limited to these; see below |
| `<!-- pa:units -->` | table `unit | folder | status file`; `unit` = a short id (letters, digits, `-`) | the ids that names in shared areas use; each unit's status file is where its links to shared items live |
| `<!-- pa:shared -->` | list of backticked directories holding items of all units (deliverables, sources) | each item directly inside must carry a unit id in its name and be listed in that unit's status file → `untagged`, `unlinked` |
| `<!-- pa:check -->` | list: backticked commands or one-line criteria that tell whether work in this project is correct | none — read by the model after a change; never executed by the unattended run. Absent in an entry file → `no-check` |
| `<!-- pa:rules -->` | list of backticked paths of rule files that the entry file routes to | these files are parsed for path tokens and markers too |

Action classes: `move-files`, `move-dirs`, `fix-rule-facts`, `update-memory`, `archive-stale`, `clear-inbox`, `discard`. With no `pa:authority` marker the unattended run may do all seven.

## pa_scan.py

```
python3 scripts/pa_scan.py --root <project> [--rule-file <rel> ...] [--json <out>] [--fingerprint-only]
```

Read-only. Prints JSON:

```json
{
  "root": "...", "fingerprint": "sha1...",
  "rule_files": [{"path": "CLAUDE.md", "lines": 41, "bytes": 2310, "always_on": true, "resolved": "CLAUDE.md"}],
  "entries": [{"path": "notes", "type": "dir", "files": 12, "newest": "2026-01-02T10:00:00"}],
  "findings": [{"id": "F1", "type": "dead-pointer", "path": "docs/old.md", "rule_file": "CLAUDE.md", "line": 17, "detail": "..."}],
  "symlinks": [{"path": "...", "target": "...", "inside_root": true, "broken": false}],
  "inbound": [{"from": "/abs/other/project/link", "to": "skills/x"}]
}
```

`warnings` says what the scan could not read or see. One of them: the root lies inside a folder with an entry file of its own (a root that is its own git repository is exempt), so references from that folder into this one go unseen; when both are one workspace (the outer entry file maps this folder or gives it rules), rescan with `--root` on the outer folder; otherwise stay in this one.

Finding types:

| Type | Meaning |
|---|---|
| `dead-pointer` | a path token in a rule file does not exist on disk (see resolution order below); when exactly one file of that name exists in the project, or under the rule file's folder, `found` names it |
| `struck-path` | a path with a folder part, struck out on one line of a rule file (`~~`…`~~`), that exists nowhere: history kept in a rule (a name the same line also gives unstruck is checked as a pointer instead; a kind of cache `pa:discard` lets go is skipped, as for `dead-pointer`). Move the line to the decisions file with its date, unless the project's own records keep retired entries this way; then say so in an observation |
| `unresolved-mention` | a bare file name (no directory part) outside any marker block that resolves nowhere — often a deleted file named in a warning, or a file that lives outside the project. Information for the model to judge; never triggers a rollback and never has to be fixed |
| `needs-path` | a bare file name in backticks that is neither at the root nor beside the rule file, while exactly one file of that name exists elsewhere in the project: write that path (`scripts/run.sh`, not `run.sh`). Information; never triggers a rollback |
| `discardable` | an item matching a `pa:discard` glob |
| `untagged` | an item directly inside a `pa:shared` directory whose name contains no unit id. A unit id matches as a whole token: separated from the rest of the name by `_ - + . space` or the start/end, case-insensitive |
| `unlinked` | an item in a `pa:shared` directory whose name carries unit id U, while U's status file does not mention the item's path (a status file may list items whose names do not carry its id — that is allowed) |
| `status-history` | a status file (kind `status` in `pa:memory`, the status column of `pa:units`, and a root `STATUS.md` when no project-level `pa:memory` row names a status file) has more than `status_dated_lines` (default 8) lines containing a date `YYYY-MM-DD` — history has crept into what should be the present state |
| `record-long` | a memory file of kind `decisions`, `log` or `annoyances` is longer than `record_max_lines` (default 300) lines, or the whole file than that many × 125 bytes. `oldest_lines` (`from_line`, `to_line`) are the whole entries to archive so that about half the limit stays; absent when the entries carry no dates, when the dates do not run in one direction, or when an undated section lies among them: then choose the lines by reading, in a session |
| `no-check` | the entry file has no `pa:check` block (information) |
| `unmapped` | a top-level entry missing from the map. The map is the `pa:tree` block; without the marker, a tree drawing in the entry file counts as the map; only when there is neither does any mention in a rule file count |
| `misplaced` | matches a landing pattern, sits elsewhere |
| `missing-memory-file` | a `pa:memory` row names a file that is absent |
| `stale-status` | status file older than the newest content file by more than `stale_days` (default 3) |
| `not-kept` | a record whose writing has stopped. A record is a `.md`, `.markdown` or `.txt` file named by a `pa:memory` row of a kind other than `status` and `inbox`, or by a rule pointer, with at least three lines that start with a date `YYYY-MM-DD` (after list or heading marks, bold, a bracket or a short label such as `Date:`). Reported when the newest of those dates that is not in the future is more than `kept_days` (default 30; 0 = off) days older than the newest content file in the scope of the rule file that names it. One finding per file; `rule_file` and `line` are where it is named, `last_entry` and `newest` give both sides. Report it; correct what the rules claim about its upkeep, or ask whether the writing should resume |
| `inbox-items` | inbox holds entries |
| `always-on-long` | an always-loaded rule file is over 200 lines or 25 KB |
| `chain-long` | the rule files from the root down to one folder are together over 32 KB (`members`; the longest of `count` such chains): Codex stops reading there, and the file nearest to the work is the one it loses. Move detail to files read on demand |
| `heavy-import` | an `@import` pulls in a file over 60 lines or 7.5 KB |
| `dead-command` | a rule names `npm run X` or `make X` at the start of a command, in backticks or a shell code fence, and the `package.json` or `Makefile` beside the rule file or at the root defines no `X`. Read, never run. Left out: commands that work elsewhere (`cd`, `-C`, `--prefix`, …), and Makefiles with includes or pattern rules. Correct the rule when the new name is certain, else report |
| `dead-hook` | a hook in `.claude/settings.json` or `.codex/hooks.json` runs a script of the project that is not there: what the hook guarded is unguarded. Find where the script went; the settings file is the user's to change, so report the line to write |
| `unrouted-skill` | the rules name some of the skills kept in `.claude/skills/` or `.agents/skills/` and leave out `members`: route each, or say in the rules that the list is not complete |
| `defined-twice` | a rule file says what a word means (`word = …`, `word means …`, 是指) and `members` say it in other words. Read both; it may be two different things. The same thing in other words: keep one, let the others name it. Opposite: put it to the user with both texts; told not to ask, leave both and report |
| `parallel-versions` | siblings whose names differ only by a version or date suffix |
| `too-deep` | items more than `max_depth` (default 3; 0 = off) folders below the root; an empty folder counts as an item. One finding per top-level entry: `members` lists every folder at the limit that holds deeper items, `limit` the limit used. A bundle counts as one item and its inside is not judged. A bundle is a directory holding a build, package or dataset manifest (`package.json`, `pyproject.toml`, `setup.py`, `Cargo.toml`, `go.mod`, `pom.xml`, `Makefile`, `CMakeLists.txt`, `SKILL.md`, `Contents.m`, `.project`, `latexmkrc`, `project.godot`, `hugo.toml`, `mkdocs.yml`, `dataset_description.json`, …), a project file (`*.prj`, `*.sln`, `*.kicad_pro`, `*.pro`, `*.uvprojx`, `*.ioc`, `*.uproject`, `*.cls`, `*.sty`, …), a project folder (`*.xcodeproj`, `*.xcworkspace`), a MATLAB package or class folder holding MATLAB code (`+pkg`, `@Class`), or a `.tex` with `\documentclass` in its first 64 KB; a directory named `build`, `dist`, `target`, `_build`, `slprj`, `codegen` or ending in `_rtw`; a macOS package or library (`*.app`, `*.bundle`, `*.framework`, `*.xcassets`, `*.plugin`, `*.photoslibrary`, `*.musiclibrary`, `*.tvlibrary`, `*.fcpbundle`, `*.lrdata`); a nested repository. Not judged and not counted at all: archive, protected and discardable areas, credential-like names, `depth_exempt` globs, and names starting with "." |
| `single-child-chain` | a folder that holds only one folder, which again holds only one folder (names starting with "." and areas not judged aside); `end` is the last folder of the chain. One wrapper level is not reported, nor a chain ending in a bundle |
| `unclear-name` | a folder or file whose name says nothing about what it holds; `reason` is `catch-all` (`misc`, `other`, `stuff`, `general`, `其他`, `杂项`, …), `placeholder` (`New Folder`, `untitled`, `新建文件夹`, `未命名`, `新しいフォルダー`, and for files `Document1`, `Book1`, …), `state-word` (folders only: `new`, `old`, `final`, `latest`, `current`, `最新`, `旧`, `当前`, …) or `no-words` (folders only: no letter at all, such as `1` or `45`). Matching ignores width (`Ｍｉｓｃ`, `２０２４`), case, separators and a trailing copy or version number (`final_v2`, `Untitled (3)`). Dates (`2024`, `2024-05`, `2024-05-03_0930`, `2024Q1`, `2023-2024`, `0214`, and a bare `05` or `01` under date folders, as in `2024/05/01`) and versions (`3.9`) are names; `temp` and `tmp` name what they hold. Not judged, inside or out: names starting with ".", archive, protected, discardable and credential-like areas, declared inboxes, `name_exempt` globs, folders a tool names (`build`, `dist`, `target`, `cache`, `caches`, `__pycache__`, `node_modules`, `site-packages`, macOS packages); a bundle's own name is judged, its inside is not |
| `look-alike-names` | sibling folders whose names are equal once case, spaces and the separators `_ - . ·` are ignored (`My Notes`, `my_notes`); `members` lists them. Names that differ by a version or date suffix are `parallel-versions` instead |
| `mixed-axis` | a folder holding at least two sub-folders named only by a date and at least two whose names hold no date at all: the level splits by date and by topic at once. `dated` and `topics` list them; a name with both a date and words is on neither side. `path` is `.` for the root |
| `sync-conflict` | files a sync program made as a second version of one (`… conflicted copy …`, `.sync-conflict-…`, `STATUS 2.md` beside a rule or memory file). Compare the two: when one holds everything the other does, archive the other; when both have something of their own, merge and archive, asking where they contradict. The unattended run only reports |
| `no-landing` | where landing rows exist: a file type (extension) on disk that no row names; a bare catch-all row (`*`) does not count. One finding per scope and type, with `count` and up to 20 `members`. Left out: inboxes and the folder a catch-all row points to, bundles, archive (except scripts and logs, `.sh .bash .zsh .py .js .mjs .ts .rb .pl .ps1 .bat .cmd .m .log`, when no row's last pattern segment takes the file's name), protected, discardable and credential-like areas, rule and memory files, files the rules name exactly, files with no extension, and readme/license-style files. The unattended run reports it and adds no row |
| `broken-symlink` | symlink whose target is missing |
| `dead-link` | in a markdown file that is not a rule file, link and image targets that open nothing from that file's folder. One finding per file, with `count` and up to 20 `members` (`line`, `target`, and `found` when exactly one file of that name exists elsewhere). Memory files count. Left out: dot folders, archive, protected, discardable and credential-like areas, nested repositories, and the inside of bundles |
| `wrong-case` | a rule spells a path in other upper and lower case than the disk (`found`). It opens on this disk and not on one that tells case apart: correct the rule. Never triggers a rollback |
| `no-entry-file` | neither `AGENTS.md` nor `CLAUDE.md` at the root or in `.claude/` |
| `claude-name` | rule files still named `CLAUDE.md` (`members`) or links between that name and `AGENTS.md` (`links`). One finding; `named_by` lists the code and config files (with `lines`, first 20 of `named_count`) that name `CLAUDE.md`. What to do: `standard.md`, "Moving to AGENTS.md" |
| `agents-shadowed` | the root has an `AGENTS.md` that Claude Code does not load, because a `CLAUDE.md`, `.claude/CLAUDE.md` or `CLAUDE.local.md` in the root or a folder above (`by`) comes first and neither links to nor imports it |
| `other-agent-rules` | rule files only some agents read (`GEMINI.md`, `AGENTS.override.md`, `QWEN.md`, `.hermes.md`, `.cursorrules`, `.windsurfrules`, `.clinerules`, `.github/copilot-instructions.md`, and the rule folders of Cursor, Windsurf, Cline, Grok, Antigravity and Copilot) that hold text of their own; `members`. A link to the entry file, or a file of at most 10 lines that names it, is only a pointer and not reported; `AGENTS.override.md` always is, because Codex reads it in place of `AGENTS.md`, even empty. What to do: `standard.md`, "Moving to AGENTS.md" |
| `unfinished-run` | a run of this tool (`run`) that was cut off before its end: some of its steps are done (`members`: paths they touched), the rest of its plan is not. Until it is settled an unattended run moves, archives and discards nothing. Settle it before planning anything else: `standard.md`, "Before planning", says when to undo it and when to finish what its plan (`plans/<run>.json`) left and close it with `pa_undo.py --keep` |
| `nested-repo` | a directory that is its own git repository (information; never rearranged) |

Path tokens = backticked strings that look like relative paths, markdown link targets, `@imports`. Tokens containing glob characters, URLs, `~`, absolute paths outside the root, `..` paths leaving the root, placeholders in `<angle brackets>` or `[square brackets]`, bare extensions (`.pdf`), and dotted identifiers that are not file names (`payload.parts`) are not existence-checked.

Resolution order before a token is called dead: (1) relative to the project root; (2) relative to the rule file's own directory; (3) as a path suffix of any existing path in the project — rule files written for a multi-level project routinely name things relative to the unit being described (`MATLAB/plots`, `protocols.md`), and those are not dead. A token that only resolves by (3) to more than one place is still not a finding. Tokens inside a tree drawn in a code block are resolved against the tree's own nesting, and lines containing placeholders are skipped.

Skipped everywhere: `.git/`, the state directory, `node_modules/`, virtualenvs, `__pycache__/`, OS junk. One exception: a skipped name that a `pa:discard` glob lists is still found and reported as `discardable`, so caches can be cleared.

Nested rule files (an entry file in a subfolder: `CLAUDE.md`, and `AGENTS.md` where the root uses that name) are discovered everywhere except: dot-directories (other than `.claude/rules/`), archive and protected areas, nested repositories, and paths matching `rule_scan_exclude` in `config.json`. Templates and copies of other projects therefore do not become rule files; list one under `pa:rules` to include it.

Credential-like files are listed by name only (one exception: before a move, a script matches the moved path against `.claude/settings.local.json` and `.mcp.json`, and shows a line number at most); their content is never read otherwise, never moved, never included in any prompt or report: `.env*`, `*.key`, `*.pem`, `*.p12`, `*.pfx`, `*.keystore`, `id_rsa*`, `id_ed25519*`, `.netrc`, `.npmrc`, `.pypirc`, `.mcp.json`, `settings.local.json`, `*service-account*`, `*sa-key*`, `*-key.json`, `*_key.json`, names where `token`, `secret(s)` or `credential(s)` is a whole word (`api.token`, `secrets.yaml`, `aws-credentials` — not `tokenizer.py`, `tokens.json` or `secretary-notes.md`), and `config.toml` / `config.json` under a dot-directory other than the state directory. The test applies to every component of the path.

File names are not enough: exports and logs embed keys. Every piece of file content that leaves a script — excerpts in the planner input, the session digest, reports — passes through one redaction function (`pa_common.redact`, whose docstring is the exact definition) that replaces secret-like strings — private key blocks, provider key prefixes, bearer tokens, JSON web tokens, values assigned to names that mean password/secret/key/token, and generated-looking long strings — with `[redacted]`. Paths in file listings are not redacted: a plan must be able to name them.

### Relations of one item — `--related`

```
python3 scripts/pa_scan.py --root <project> --related <path> [--depth N] [--json <out>]
```

Answers "what is connected to this" from the files alone, the way a link graph would. Read-only. For the item (a file or a folder):

- **incoming** — every text file that names it: path tokens and links in markdown (rule files, status files, documents), quoted paths in scripts and configuration; with file and line.
- **outgoing** — every project path the item itself names (when it is a text file), resolved by the same order as `dead-pointer`.
- **units** — the unit ids its name carries (`pa:units`), and the status files that list it.
- a path that is gone and that this tool moved is followed to where it is now, and the first line says so.
- **same content** — other files with identical bytes (a duplicate is a broken relation: two homes).

`--depth N` (default 1, at most 3) follows incoming and outgoing edges N steps and prints each item once with the path it was reached by. Plain-prose mentions of a bare file name are listed separately as unconfirmed.


`inbound` = symlinks elsewhere under the project's parent directory (depth 4) that point into this project, plus paths found in files matched by `external_ref_globs` in `config.json`. A move whose source appears there is refused.
