---
name: project-architect
description: Project folder architecture expert - keeps ONE project folder clear over time by managing, from a single source, its rules (AGENTS.md or CLAUDE.md and the files it routes to), its file layout, and its project memory (status, decisions, facts, inbox). ALWAYS invoke when the user wants a project folder set up, checked, upgraded, tidied, or kept tidy on a schedule - "新建项目文件夹", "搭项目架构", "给这个文件夹写 AGENTS.md/CLAUDE.md/路由", "检查/提升这个项目的规则", "路由乱了", "文件夹乱了", "名字乱、找不到文件", "整理这个项目文件夹", "项目记忆/决策记录/状态文件怎么管", "每天自动整理", "撤销昨晚的整理", "set up this project folder", "audit/upgrade this project's CLAUDE.md", "tidy this project", "keep it organized daily". It rewrites rules and moves files and folders through a journaled, undoable plan, and never deletes. Do not restructure a project's CLAUDE.md or move its files by hand - use this skill first. Not for doc-vs-code sync at the end of a coding session (neat-freak), a plain /init codebase summary, one-off Downloads cleanup, disk space, or auditing a skill (skill-checkup).
---

# project-architect

One project, three things kept clear:

- **Rules** — `AGENTS.md` (older: `CLAUDE.md`) and the rule files it leads to.
- **Files** — everything sits where the rules say.
- **Memory** — status, decisions, facts, inbox.

You write a plan; scripts scan, apply, journal and undo. Never move or edit project files by hand: that cannot be undone. Exceptions: `config.json` and `pending.json` in the state directory.

## Which use

| Situation | Use |
|---|---|
| empty folder | **New** |
| folder that has files | **Upgrade** |
| "just check", "don't change anything" | Upgrade steps 1–3, then report; apply nothing |
| "every day", "when I open it", "what did last night's run do" | **Daily** → read `references/daily.md` |
| "record this decision", "update the status" | one-action plan, step 4's commands |
| "undo that" | `python3 <skill>/scripts/pa_undo.py --root <project> <run ids>` (all of that request: your undo line, else `.claude/project-architect/reports/`); report conflicts |
| "what is related to X" | `python3 <skill>/scripts/pa_scan.py --root <project> --related <X>` |
| "what is pending" | read `pending.json` and `last-report.md` in `<project>/.claude/project-architect/`; act on an answer through a plan, then set `"answered"` on that question |

`<skill>`: this skill's directory; call scripts by full path, on Windows with `python`. `<project>`: the project folder, never its parent, unless the outer folder's rules map this one (the scan warns).

## The run — five steps for New and Upgrade

End each step with one printed line: `[project-architect] <step>: …`.

1. **Read.** `python3 <skill>/scripts/pa_scan.py --root <project> --json <tmp>/scan.json`. Then read the entry file, every rule file it reaches, the memory files, and enough of the disk to know each top-level entry. Print findings by type.
2. **Judge the scenario.** Read `references/kinds.md` in full. Print ownership, tags and kinds.
3. **Compare.** Read `references/standard.md` in full, then three passes; print the count from each:
   - *Rules*: all criteria, every scan finding, each rule's delivery route against the cost of missing it.
   - *Files*: every item against the landing rules as they will read after your fixes; versions, names, strays, archive and discard candidates. An item kept against its rule: the plan writes that exception beside it.
   - *Memory*: status current? each file the rules call kept still written? decisions scattered? a fact stated twice? inbox full? a repeated annoyance not yet a rule? project facts only in the agent's own memory?
4. **Plan and apply.** Read `references/plan-format.md`, and `references/scan-and-markers.md` when the plan adds markers. Write one plan: rule rewrites, new rule and memory files, moves. First run the `pa:check` items that write nothing; note failures in `observations` as old. Run `python3 <skill>/scripts/pa_apply.py --root <project> --plan <plan.json> --mode session --dry-run`, fix what it refuses, then run it for real. Rescan, run the project's `pa:check` items (builds: only as `standard.md` allows), repeat until no finding you can settle remains. A check that newly fails: fix by plan or undo the run, and say so. Print applied, refused, run id.
5. **Report.** Run `python3 <skill>/scripts/pa_report.py --root <project> <run ids>` with every run of this request, and write the final message in the layout it prints, in the user's language. Every numbered item is in it, by file name and why. Told not to ask: list the choices made and what stays open. Never call the folder clean while a finding is open.

**New**: the plan writes the entry, status, decisions and the mapped folders; no other file for a kind with nothing yet.

A narrow request changes only what it names; report the rest.

## How bold to be

- Restructure in one pass, folders too; an entry file mixing rules, history and status gets rebuilt.
- Decide yourself. Two readings equally supported: put it in the plan's `questions` and carry on. Told not to ask: decide those, and report it.
- What one undo reverses needs no approval first.

## Limits that hold in every use

- Never delete. Superseded material goes to the archive, caches to `discard`.
- Never rename or move the project folder itself.
- Leave nested repositories, upstream clones, tool-owned directories, files a toolchain needs in place, and anything the project's red lines protect.
- A project's own architecture (templates, index, validator) stays: work inside it and run its validator.
- Never open or quote credential-like files (scan-marked), nor put secrets in a plan, prompt or report.
- Work in place, never on a copy.
- Never loosen or overrule a rule or fact the user wrote to fit your plan; ask instead.
- Install the unattended run only when the user asks for it on a named project.

## Files

Never read the scripts' source or test them on a copy: `--dry-run` or a rescan shows what a reference leaves open.
