# Kinds of content, by project scenario

Use this to decide what a given project's framework should contain. Nothing here is mandatory except the entry file. A kind earns a place when the scenario calls for it **or** the disk already holds that kind of material without a rule.

## Contents
- Reading the scenario
- Ownership decides what may be touched
- Where anything goes: role first, then one axis per role
- The kinds
- Scenario → kinds
- Memory in detail
- The authority list

## Reading the scenario

Decide the scenario yourself from two sources: what the user said the folder is for, and what is on disk (file types, existing rule text, tool directories, git remotes). Ask only when the purpose cannot be inferred at all (an empty folder and no word from the user): that one question comes before the plan. Told not to ask: write a neutral entry and list the purpose as open in the status file.

A project has one **ownership** class and any number of **content tags**.

## Ownership decides what may be touched

| Ownership | Signs | What the skill does |
|---|---|---|
| own working project | user-written rule file, mixed working files | full treatment |
| published mirror / release copy | git remote the user pushes to, README for outsiders | rules about the mirror only; never rearrange published layout |
| upstream clone | git remote owned by someone else, no local rule file | one map line in the parent; nothing inside is touched |
| sandbox | rule text says disposable / scratch | light rules: one subfolder per task, a register, migrate-out note |
| remnant | no activity for months, superseded elsewhere | propose archiving as a whole; do not polish |
| parallel copy | same origin as a sibling folder | ask which is primary before writing rules for either |

## Where anything goes: role first, then one axis per role

Classification has two levels, and the first level is never the topic. Decide an item's **role** with the questions below, in order; the first yes settles it. The role then fixes the single axis its second level is organised by. Using the same axis for every role is what makes a layout feel arbitrary: a deck and a simulation do not behave alike.

| # | Question | Role | Second level organised by | Naming | End of life |
|---|---|---|---|---|---|
| 1 | Can a tool regenerate it, and does no tool read it back on its next run? | cache | nothing — it stays where the tool writes it | tool's own | cleared (`pa:discard`) |
| 2 | Does it describe the project itself — rules, status, decisions, log, index? | record | the level it describes: workspace, unit, sub-unit | fixed file names | status rewritten; decisions and log archived by age |
| 3 | Is it a tool of the project — scripts used across units, templates, configuration? | tooling | type of tool | by function | replaced; old version archived |
| 4 | Is it part of a **working set**: files that refer to each other and are edited together (code with its data, a paper's sources)? | working set | **unit (topic)**, then type inside the unit | short; the folder carries the topic | whole unit archived when finished |
| 5 | Is it a **finished, self-contained output** — a deck, a poster, a submitted PDF? | deliverable | **type**, one folder for all units | `date_occasion_topic[+topic]` | superseded versions to the archive |
| 6 | Did it come from outside and is only read — papers, datasheets, received files? | source | type or origin, shared by all units | as received, or citation key | kept; never edited |
| — | None of the above can be decided yet | inbox | none | as is | sorted on the next run |

Consequences:

- Before a finished unit goes to the archive, read its status, decisions and facts: what still holds for the rest of the project (a decision others rely on, a value still in use, an open item) is first written to the project's own memory files with the unit's name; then the unit moves whole.

- A file that concerns several units is only a problem for a working set, and a working set belongs to exactly one unit by definition. If two units truly share one (a thesis fed by two sub-projects), the set belongs to their parent unit.
- A deliverable never needs a topic folder: its topics are in its name, so one that spans three units needs no decision at all.
- Every relation the tree cannot show is a written path: the unit's status file lists the deliverables and sources it uses. Those paths are checked by the scan and rewritten on a move.
- Temporary files are not a role. They are working-set files with a short life: the rules name where they sit. No script clears them by age: list the ones a tool can regenerate under `pa:discard`, and name leftovers in the report.

When writing a project's rules, state this table's rows that apply as its landing rules, and say in one line which unit axis the working sets use.

## The kinds

| Kind | What it is | Form |
|---|---|---|
| entry | the always-loaded rule file | `AGENTS.md` |
| map | every top-level entry with one line | section in the entry |
| landing rules | where each kind of new file goes | table in the entry |
| red lines | what must never happen | short list in the entry |
| authority list | what may be done without asking | list in the entry |
| status | where the work stands now | one short file the entry says to read first |
| decisions | what the user settled, dated, with the reason | append-only file |
| facts | stable truths about the project: parameters, accounts, environments, constraints | one file, edited in place |
| people | who is involved, what each expects, how to address them | one file or one page each |
| inbox | anything without a home yet | one folder or file, with a clearing rule |
| log | what was done when | append-only, separate from status |
| raw sources | material as received | folder, never edited |
| processed sources | notes, extracts, summaries | folder, linked back to raw |
| deliverables | what leaves the project | folder with a version rule |
| archive | superseded but kept | folder; items keep a dated name |
| templates | scaffolds for repeated items | folder |
| regenerable caches | build output, tool caches the project says may be removed; not the auxiliary files a compiler reads back (`standard.md`, What to leave alone) | a `pa:discard` list in the entry; never a landing place |
| subproject rules | rules for one subfolder | `AGENTS.md` inside it |
| style / taste | how output should read or look | one file, routed by choice |
| annoyances | things that went wrong repeatedly and the fix | one file; each entry becomes a rule or is removed |

## Scenario → kinds

Always: entry, map, red lines. Then add by tag.

| Content tag | Add |
|---|---|
| research / writing workspace | status, decisions, raw + processed sources, deliverables with versions, archive, style |
| skill or tool development | status, decisions, log, templates, archive; test material area |
| hardware / EDA / embedded | facts (parts, constraints), deliverables with versions, raw sources (datasheets), archive, subproject rules |
| app / automation / operations | facts (environments, endpoints — never secrets), log, decisions, landing rule for scripts |
| knowledge base / corpus | raw + processed sources, a single index file, archive; little memory |
| multi-person or client work | people, decisions, deliverables with versions, inbox |
| personal documents / applications | deliverables with versions, raw sources, people; keep rules minimal |
| long-running, many sessions | status, decisions, inbox, authority list |

When the disk shows a kind the table did not predict — for example five files named `plan v2` to `plan v6` — add the rule for it (here: a version rule and an archive).

Do not add a kind just because it is on the list. An unused empty file is noise.

## Memory in detail

Project memory is the set of files that let a new session continue without the user repeating themselves.

| Kind | Holds | Written when | Kept clean by |
|---|---|---|---|
| status | four fixed parts: **now** (what is in progress), **next** (the next step), **blocked** (what it waits on), **left open** (what the last session did not finish); plus the unit's links to shared items | a stage ends; before a session stops | rewriting in place; nothing historical stays |
| decisions | date, the decision, the reason, what it replaced | the moment the user settles something | append-only; a reversed decision gets a new entry, the old one is marked superseded; the current conclusion also goes into the rule it affects, the history stays here |
| facts | values worth knowing again. One that will change (a price, a version, a count) carries its date, or is written as the place to look it up | when learned | edit in place; one fact once |
| people | role, preferences, open commitments | when learned | edit in place |
| inbox | unsorted captures | any time | cleared on each daily run: every item moves to its home or becomes a question |
| log | dated actions | when they happen | append-only; over the length limit, the oldest lines move to the archive (`archive-lines`) |
| annoyances | dated corrections the user had to make to the agent, one line each | the user corrects the agent | an entry that recurs becomes a rule in the rule files and is marked done; the file never grows into a second rule book |

Rules for what goes where:
- A fact true only for this project lives in the project. A preference of the user that holds across projects belongs to the agent's own cross-project memory, not here.
- Project facts found only in the agent's auto memory are copied into the project's files: auto memory is local to one machine and is not loaded by subagents.
- A dated decision sitting in the entry file or the status file is moved to the decisions file.
- An entry marked `(unconfirmed)` was inferred by an unattended run: the agent proposed it and the user did not object, or said it only in passing. Do not build on it. In the next session with the user ask once, then drop the mark or mark the entry withdrawn; told not to ask, leave the mark and report it.
- Secrets never go into memory files. Record where the secret is kept, not the secret.

Repeated corrections are the most valuable memory there is. When the same kind of correction appears a second time in annoyances, turn it into a rule where it applies (entry file, a unit's rule file) and mark the annoyance as absorbed. In an unattended run this is an observation with the proposed rule text; the rule itself is written in a session.

On each run, check memory for: status older than the work, decisions scattered outside the decisions file, the same fact in two places with different values (ask which is right), inbox items, entries that no longer apply (move to archive).

In the daily run, new memory comes from the day's sessions for this project: decisions the user made, changes of status, new facts. Decisions and facts are appended with their date; the script adds the session they came from. A changed fact has its one line replaced, the old value kept in brackets; a reversed decision gets a note at the end of its line. The status file has its stale part replaced. No memory file is regenerated wholesale.

## The authority list

Write into every long-running project what may be done without asking. It is what makes an unattended run safe to be bold.

```markdown
<!-- pa:authority -->
## May be done without asking
- `move-files` — put files where the landing rules say
- `move-dirs` — the same for whole folders
- `fix-rule-facts` — repair paths and map lines in the rules
- `update-memory` — record decisions and facts from sessions, bring the status file up to date
- `archive-stale` — move superseded versions to the archive
- `clear-inbox` — sort inbox items to their homes
- `discard` — remove regenerable caches the rules list as removable
```

Leave out a class to forbid it for unattended runs. Deleting and renaming the project folder are never on the list.
