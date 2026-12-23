# The standard: what a clear project framework looks like

A project's framework is the text that governs the folder: the entry file at the root (`AGENTS.md`; `CLAUDE.md` where the project keeps that name) plus every rule file it leads to. Checking means comparing the framework with this standard and with the disk. Upgrading means rewriting the framework until it meets the standard. Writing a new one means producing a framework that meets it from the start.

## Contents
- How a rule actually reaches the model
- The eleven criteria
- Choosing where each rule lives
- Moving to AGENTS.md
- Shape of the entry file
- Rewriting an existing framework
- Flattening a deep tree
- Names that lead the way
- Before planning
- What to leave alone

## How a rule actually reaches the model

A rule only works if it is in context when the decision is made. There are three ways in, and they are not equally reliable.

| Route | What loads this way | Reliability |
|---|---|---|
| **Always on** — loaded at session start, re-read after compaction | the root entry file, entry files in folders above; in Claude Code also `.claude/rules/*.md` without `paths` and files pulled in with `@path` | certain, but costs context every session |
| **On touch** — loaded by the harness when the model opens a file there | an entry file inside a subfolder (some agents load it only when started there); in Claude Code also `.claude/rules/*.md` with `paths:` frontmatter | certain once a file there has been read, free otherwise; **not** when the first act there is creating a file |
| **By choice** — the model decides to open it | a file named in a "where to look" line; memory topic files | depends on the model noticing; can be missed |

Other facts that shape the design:
- An entry file is guidance, not enforcement. Something that must never happen needs a hook; text alone cannot guarantee it.
- An always-on file should stay under about 200 lines or 25 KB, whichever comes first. Longer files are followed less well. Shorten one by moving content out, never by joining lines.
- `@path` imports organise a file but save no context: the imported text loads with it.
- `@path` and `.claude/rules/` are Claude Code features. Other agents do not load them.
- Claude Code (2.1.277 or later) loads `AGENTS.md` only when no `CLAUDE.md`, `.claude/CLAUDE.md` or `CLAUDE.local.md` sits in the folder it starts in or any folder above.

## The eleven criteria

1. **One entry, readable by every agent.** The root holds one real `AGENTS.md`; a subfolder's rules sit in an `AGENTS.md` inside it. No second copy and no link. Move `.claude/AGENTS.md` to the root. A project that still has `CLAUDE.md`, or a link between the two names: "Moving to AGENTS.md" below decides whether the name changes; until it does, new rule files there are named `CLAUDE.md` too.
2. **The entry is short and only holds what every session needs.** One line of purpose, the directory map, the line that sends the reader to the current status, where to look, red lines. No progress notes, no incident stories, no counts that go stale.
3. **Every top-level entry on disk is in the map, and everything the map or a route names exists.** Name each file by its path from the rule file's folder (`scripts/run.sh`, not `run.sh`), so it opens as written. This is checked by script. By hand: each map line names the folder's role and stays true for everything under it; when one member would make it false (it alone holds a subtree of its own, it alone comes from elsewhere), name that member in the line or give it one line of its own. Bundles, nested repositories and vendored trees still take one line.
4. **Every kind of thing the project produces has exactly one landing place.** A newcomer can answer "where does this go" for any new file without asking. Decide the place by the item's role first and by topic only where the role calls for it (`kinds.md`, "Where anything goes"); every relation the tree cannot show is written as a path, never made by copying (a copy a toolchain needs in place stays). Besides what is on disk, count each output path inside the project that its own scripts, scheduled jobs and CI config name, even for a job not running now: it needs a row too, or a line saying the tool owns that folder. A bare catch-all row (`*` → inbox) says where unknown things wait, not where a kind the project keeps producing belongs. A kind the project made itself (scripts, logs, exports) keeps or gets a row while its archive still holds one: the next one needs a home. The row names its path now, and the plan creates that folder when it is missing; a line that only defers the path ("make a folder and add a row when one appears") is not a row and is rewritten to name it (a line the user wrote: ask instead). A file that must remain where its row says it does not belong (code loads or writes it by that path, a toolchain needs it there) stays, and the row gets that exception written beside it, so rule and disk agree. Partly checked by script (`no-landing`).
5. **Old things have somewhere to go.** An archive area and a rule for versions: which one is current, where superseded ones move. Regenerable caches the project is willing to lose are listed once (`pa:discard`) so they can be cleared instead of archived.
6. **Work can be checked.** The entry file says how to tell that work here is correct (`pa:check`): a validator to run, a build that must pass, a criterion to meet. After any change, the skill checks against it.
7. **Memory is assigned.** For each kind the project needs — status, decisions, facts, people, inbox — the rules say which file, and when it is written. Status and decisions always get a row in the memory table; one the project does not keep says so in its row and names no file, so no session guesses or invents a place. A folder too small for a memory table says the same in one line. See `kinds.md`. What the rules say about upkeep must hold. For each file they call kept (by hand or by a tool), compare its newest dated entry (its modification time if it has no dates) with the modification time of the most recently changed file outside the archive and caches. More than a month behind means the file has stopped being kept (`pa_scan.py` reports a dated record that the rules name as `not-kept`; check other kept files by hand): report it, naming who or what was meant to write it, then correct the claim, or put it in the plan's `questions` when the user may want the writing resumed instead.
8. **Each rule is delivered by a route that matches the cost of missing it** (next section). Conclusions are core; the history of how they were reached is not.
9. **One fact, one place.** No rule stated in two files, no two rules that contradict. Rules and disk agree; where they disagree, one of them changes.
10. **The tree is shallow.** Whatever a person looks for sits at most `max_depth` folders below the root (default 3), and no folder holds only a folder that again holds only a folder. A set whose inner layout a tool dictates (a code project, a LaTeX document, a MATLAB package, a skill, a nested repository, build output) counts as one item: its inside is never judged or rearranged. Checked by script (`too-deep`, `single-child-chain`; what counts as a bundle and what is exempt: `scan-and-markers.md`).
11. **Names alone lead the way.** With no rule file open, a newcomer who knows what they want picks the right folder at every level by its name alone. Names come first and the rules' routes add to them, never stand in for them. Partly checked by script (`unclear-name`, `look-alike-names`, `mixed-axis`); the rest is judged against "Names that lead the way" below.

## Choosing where each rule lives

Ask of every rule: *what happens if the model does not read it?*

| If missing it means… | Deliver it… | Typical content |
|---|---|---|
| a wrong action that is hard to notice: a file in the wrong place, something moved that must stay, a naming scheme broken | always on, or on touch | landing places, red lines, naming and version rules |
| only an extra lookup | by choice, as a "where to look" line | history of decisions, background, people pages, how-to detail |

Then pick the cheapest route that is still certain:

- Needed in every session → the entry file itself.
- Tied to one subfolder → an `AGENTS.md` inside that subfolder. Prefer this: the rule sits beside the files it governs and is visible to anyone opening the folder. Creating a file there loads nothing, so what a new file must obey (its place, its name) is also reachable from the root entry: the landing row itself, or a line "before adding to `x/` read `x/AGENTS.md`".
- Tied to files scattered across several folders → one rule file, named in the entry file with the work that calls for it; the part whose loss would cause a wrong action stays in the entry file.
- Current status → a status file that holds only the present state, and a line near the top of the entry: read `STATUS.md` before starting work. A running log goes in a separate file.
- Reference material → a plain file, named in "where to look" with the situation that calls for it ("before changing something already decided → …").

A rule already sitting in the entry file is not a defect by itself. Keep it there when missing it would cause a wrong action; move it out only when it is detail.

**Use only routes every agent can follow**: entry files and "where to look" lines. Add no `@` import and no `.claude/rules/` file. When the request covers the whole project or its rules as a whole, replace an existing `@` import with a "read … before …" line, and move each rule that only `.claude/rules/` holds to a route from the list above, archiving the emptied file.

## Moving to AGENTS.md

The scan reports `claude-name` when rule files are still named `CLAUDE.md` (`members`) or a link gives one file both names (`links`). When the request covers the whole project or its rules as a whole, end with one real `AGENTS.md` per folder and no link. A request about one subfolder, one unit or one file is narrow: leave the names, report it.

All or none: with both names in one project, Claude Code started in a folder that has `CLAUDE.md` skips the `AGENTS.md` above it. Rename no rule file and move no link, and say in the report what stands in the way and what would clear it, when:

- a program opens a rule file by the name `CLAUDE.md`. Read each line in the finding's `named_by`; a comment or a message does not count. The list stops at 20 files; when `named_count` is higher, search the project for the rest. Code is never edited, and after a rename the program would fail or silently skip the file. Name the program, the line, and the change to make there;
- a folder above the project holds a `CLAUDE.md`, `.claude/CLAUDE.md` (the user's own `~/.claude/CLAUDE.md` aside) or `CLAUDE.local.md`: Claude Code would then skip this project's `AGENTS.md`. Leave that file alone;
- the project's own red lines fix the entry file's name;
- the user works with Claude Code and `claude --version` prints less than 2.1.277: that version does not load `AGENTS.md`.

Otherwise, in one plan and in this order:

1. For each link: `edit` the lines that name the link so they name the real file, or drop its map line; then `move` the link to the archive under a dated name.
2. `move` every `CLAUDE.md` to `AGENTS.md` in its folder (`.claude/CLAUDE.md` to the root). References are rewritten with the move. An `edit` of a renamed file comes after its move and uses the new name.
3. Two real files side by side: merge them into `AGENTS.md` and archive the other; a contradiction between them goes into the plan's `questions`, both wordings kept until answered.
4. Fix what the rewrite does not reach: plain mentions, a template that creates `CLAUDE.md`.

A new rule file takes the name the project's other rule files have after this plan: `CLAUDE.md` where they keep it. The first entry file of a project is `AGENTS.md`, unless the second or last case above holds: then `CLAUDE.md`, and the report says why.

`other-agent-rules`: files such as `GEMINI.md` or `.cursorrules` that only some agents read, so those agents may follow other rules than the rest. Read each and compare it with the entry file. When the request covers the project's rules: a rule still valid for everyone moves to the entry file; where the two contradict, `questions` (told not to ask: the entry file wins, reported); then archive the file. While the entry stays `CLAUDE.md`, leave the file and report. Leave it too, and report which of its lines differ, when it holds what only that agent can use (its own settings, tool names, file scoping) or when you do not know that this agent reads `AGENTS.md`: Codex, Cursor, Grok, Hermes and Antigravity do. Never edit it: most of these are not files a plan may edit. A narrow request: report only.

`agents-shadowed`: Claude Code skips this project's `AGENTS.md` because of the file named in `by`. Inside the project, settle it as above. Above the project, do not touch it; tell the user which file it is and that Claude Code will not load these rules until it is renamed or moved.

## Shape of the entry file

```markdown
# <Project name>

<One sentence: what this folder is for.>

<!-- pa:tree -->
## Map
- `deliverables/` — final versions handed to others
- `sources/raw/` — material as received, never edited
- `sources/notes/` — processed notes
- `archive/` — superseded, kept
- `STATUS.md` — where things stand now
- `DECISIONS.md` — what was decided, dated

## Now
Read `STATUS.md` before starting work.

<!-- pa:landing -->
## Where new things go
| What | Pattern | Where |
|---|---|---|
| final documents | `*.pdf`, `*.docx` | `deliverables/` |
| anything unsorted | `*` | `inbox/` |

<!-- pa:memory -->
## Memory
| Kind | File | Written when |
|---|---|---|
| status | `STATUS.md` | a stage of work ends; before a session stops |
| decisions | `DECISIONS.md` | the user settles something |
| inbox | `inbox/` | anything without a home; cleared by the daily run |

Where an agent's own memory says otherwise, these files win.

## Where to look
- before changing something already decided → `DECISIONS.md`

<!-- pa:check -->
## Check your work
- `<command that validates the project>` — must pass after any change

<!-- pa:protected -->
## Red lines
- `sources/raw/` — never edited or moved
- never delete; superseded items move to the archive
```

Headings and file names follow the language and habits of the project; the names above are placeholders. Only the markers are fixed. Under `pa:protected` a path is protected only when it opens the item in backticks; the other lines are red lines for the reader. Keep only the sections the project needs: a three-file folder does not need a memory table.

The landing table is ordered: the first matching row wins, so a catch-all row goes last. Rows describe where **new** files belong; a file is only reported as misplaced when it sits at the project root or in the inbox, or when its row says `strict` in the What column.

## Rewriting an existing framework

Be thorough, not timid: if the entry file is a 400-line mix of rules, history and status, restructure it in one pass. The safety net is the journal and the undo, not hesitation.

1. Read everything first: entry file, every routed rule file, nested entry files, then the disk.
2. Sort every block of the existing text into: purpose, map, landing rule, memory rule, red line, status, history/incident, how-to detail, obsolete.
3. Rebuild the entry from the blocks that every session needs. Move status to the status file, history and decisions to the decisions file with their dates, detail to a rule file placed by the table above, obsolete text to the archive area as a dated file (not deleted).
4. Add what the standard requires and the project lacks, within what the request covers (the rest goes to the report) — usually landing rules for kinds that exist on disk (for a kind the project made itself, the archive counts) or that the project's own scripts and jobs name as their output (a tool-owned output folder gets a line saying so instead), a version rule, memory assignments.
5. Keep the user's own wording for red lines and dated decisions. Reorganise; do not paraphrase their meaning away.
6. Add markers so the scripts can check the result every day.
7. Emit all of it as plan actions. Never edit by hand.

An existing project that already has a working architecture of its own — its own templates, index files, validation scripts, lifecycle rules, hooks that enforce its rules — keeps it. Work inside that architecture: follow its procedure for adding a unit, put things where its rules say, run its validator after a change, and repair the places where its own layers contradict each other. Do not replace it with the shape above. When the request is for the whole project or for its rules, it still gets the markers: they are comments, and without them the scripts cannot see its memory or its units' status files (`pa:units`). Where its own conventions keep history inside a status file, leave the history there and put the choice in `questions`: move it to a log file, or raise `status_dated_lines`.

Where rules and disk disagree, decide by evidence: recent, consistent practice on disk usually means the rule is stale; a single stray file usually means the file is misplaced. Ask only when both readings are equally supported.

When an item fits two classes and the rules do not settle it, look for evidence before asking: what refers to it (a status table, a script, a document), how recent it is, whether a newer version exists. Evidence that points one way decides it. Equal evidence is a question; the item stays where it is until answered, and everything else proceeds. When the user answers, write the answer into the rules — a landing row, a version rule, or a dated decision — so the same conflict never comes back.

## Flattening a deep tree

A deep tree hides things: each extra level is one more folder to open and one more place a file could be. Fix `too-deep` and `single-child-chain` in a session, never in the nightly run.

- **Lift** a folder that holds only one folder: its content moves up one level, or the two names join into one (`reports/round3/a/` → `reports/round3-a/`).
- **Join names** instead of nesting when a level only narrows the one above (`2026/submitted/portal/` → `2026-submitted-portal/`). A date or a qualifier belongs in a name, not in a folder of its own.
- **Promote** a unit buried inside another unit to sit beside its siblings, and record the relation as a path in both status files.
- **Share by kind**: deliverables and sources nested deep inside a unit move to the shared folder for their kind (`kinds.md`), named with the unit's id.
- Move a bundle whole; never split it. A move that a reference in code would break is refused: report it and leave that part as it is.
- Office files can link to each other by relative path (a chart linked to a workbook, an embedded sheet). Move such a group together, or leave it.
- Never move files out of a layout that a program or a standard keeps pointers into: a photo or music library, a dataset in a fixed scheme, a site generator's content tree.
- Within one folder, group by one level only. A folder whose children are a mix of files and two-level sub-trees usually needs one of the moves above.

A layout set deeper on purpose, by the project's own rules or by a program or standard it follows, stays: list the area under `depth_exempt` in `config.json` (or raise `max_depth`) and say so in the report.

## Names that lead the way

Names are the one guide every reader has: a person opening the folder, and a model before it has read any rule. Routes and references in the rules make finding things faster, but only on top of names that already lead there; a route that is stale or never read leaves the names alone to do the work. The test: a newcomer who knows what they want, with no rule file open, picks the right folder at every level by its name alone.

- **One question per level.** Each level splits its items by one question the seeker can answer: role first, then the role's own axis (`kinds.md`, "Where anything goes"). Every name at that level answers that question. A level that splits by two questions at once, some folders by year and others by topic, leaves two right answers for one file. Put the date in the item's name instead. The script reports only the plain case (`mixed-axis`: two folders named only by a date beside two with no date); judge every level by the same test.
- **Siblings exclude each other.** If one file could go into either of two siblings, the cut is wrong: cut again, or name the difference (`raw-data/` and `cleaned-data/`, not `data/` and `data2/`; `look-alike-names` catches names that differ only in case or separators).
- **The name says what is inside**, in the words a person here would search with: the project's language and the terms its people use every day. An abbreviation or code only its author knows is written out.
- **No catch-alls, placeholders or state words.** `misc`, `other`, `其他`, `杂项`, `New Folder`, `未命名`, `Untitled-1` say nothing about their content; a folder named `new`, `old`, `final`, `current`, `最新`, or any word that stops being true with the next version, misleads (`unclear-name`). There is no `current/` folder: the current version stays in place and superseded ones go to the archive (criterion 5); version words in file names are that rule's business (`parallel-versions`). Unsorted material has one inbox named as such. A received file keeps its received name or takes a citation key; a placeholder name (`Document1.pdf`) takes the key.
- **The archive is not a hiding place.** Moving a folder to the archive fixes its name only when its content is really finished with; live content with a bad name is renamed where it is.
- **A number alone is not a name.** `1/`, `45/` mean nothing without the word they count: `run-01/`, `phase-45deg/`. Dates and versions are names when the level is ordered by them.
- **Order shows in the name** when order matters: a two-digit prefix (`01-intake/`) or an ISO date (`2026-03-14_…`), so that sorting by name gives the order.
- **A folder does not repeat its parent** (`paper/paper-figures/` → `paper/figures/`). A file that travels alone, such as a deliverable sent out, carries its context in its own name (`kinds.md`).
- **A naming pattern binds new files.** Adding one to the rules is no reason to rename what is there: an existing file is renamed when its own name misleads (`unclear-name`) or the user asks.
- **Renaming is a move.** It goes through a plan, and every reference to the old name is rewritten with it. Fix name findings in a session; the nightly run only reports them.
- Leave alone names that a tool or a standard dictates (inside a bundle, build output, caches), the top-level folder's own name, archive contents, and names other programs point to. A name the project keeps on purpose goes under `name_exempt` in `config.json`; say so in the report.

## Before planning

- `unfinished-run`: undo it with `pa_undo.py` and plan afresh. Finish it and settle it with `--keep` only when the user has since built on its result.
- Numbered copies (`STATUS 2.md`): look for them yourself; the scan sees them only beside a file the rules already name. Merge into one, archive the other, ask where they contradict.
- A finding this file does not cover: follow its row in `scan-and-markers.md`.

## What to leave alone

- Nested git repositories, vendored trees, upstream clones, published mirrors: map them in one line, never rearrange inside them.
- Anything the project's red lines protect.
- Files a toolchain expects in place: build inputs and the auxiliary files a compiler, simulator or package manager writes next to its sources. A crowded directory is not a reason to move them; map them in one line and leave them. Regenerable or not, they are not caches: the next run reads them back (LaTeX cross-references, bibliography, index), so never add them to `pa:discard` yourself; the project's own clean command removes them. A `pa:discard` line the user wrote for them stands.
- Program source, LaTeX and configs: never edited, not even a path inside them. A data file that code loads, writes or `\input`s by a relative path stays where the code expects it; say so in the report. The tool refuses such a move and such an edit.
- Folders a build reads its sources from (LaTeX chapter folders, a package's source tree), even when the user asks to tidy the bundle around them: move nothing out of them, notes included. A build may glob the folder, and the user expects its contents as they left them; name what looks misplaced there in the report, without judging it.
- Builds and other commands that write into the project: a move is proven safe by paths, not by a run. Never run a build on a copy to test a move; the run the end of this bullet allows still happens, and passing it does not replace the path check. Check that every path a build reads still exists, under its new name where the plan renamed it: what its config names, and the input list it records (LaTeX's `.fls`) when there is one, which covers only the last run. A folder a build globs counts as a folder it reads its sources from (above). A path that no longer resolves is moved back in the next plan; what stays unproven goes in the report. Run such a command only when the project's validator, or a check the rules already held before this run, names it and the occasion that rule gives has come ("after editing a source" is not a move), once per applied plan, after its moves: each run writes outputs that no journal records, and a failed one can destroy the last good ones. A build check you add yourself is for later work; do not run it now.
- Tool-owned directories (`.git`, `.venv`, `node_modules`, build output).
- The top-level folder's own name and location: renaming it breaks things outside the project (session history, schedules, other projects' links). Report the wish; do not do it.
