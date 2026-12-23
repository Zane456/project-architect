English | [简体中文](README.zh-CN.md)

<div align="center">

# project-architect

<img src="docs/hero-en.png" alt="project-architect: an agent skill that tidies a project folder, its AGENTS.md rules and its project memory, with undo" width="640" />

**An agent skill that tidies one project folder, writes down where things go, and can take every move back.**

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Platform: Claude Code | Codex | pi](https://img.shields.io/badge/Platform-Claude%20Code%20%7C%20Codex%20%7C%20pi-blueviolet.svg)]()
[![Python: 3.9+](https://img.shields.io/badge/Python-3.9%2B-blue.svg)]()
[![OS: macOS](https://img.shields.io/badge/OS-macOS-lightgrey.svg)]()

</div>

---

## Features

1. **You find files by their names.** Each file goes where its folder name says it is, and old versions move to an archive.
2. **Your agent stops guessing.** One short rule file tells it where things are, where new files go and what it must not touch.
3. **Decisions stay findable.** What you are doing now and what you decided, with dates, each have their own file.
4. **You can take it back.** Old files are archived, not deleted. One command puts a whole run back, and edits you made afterwards are kept.
5. **Any kind of project.** Office documents, code, research, a move, a small business.

---

## What It Is

A skill for coding agents such as Claude Code and Codex. Point it at one project folder and ask for a tidy-up. The agent reads your rules and files, writes a plan, and scripts carry it out. The scripts log each step before doing it and refuse moves they can see would break something: a script that names the file, a Python import, a hook, a link from outside.

I built it because my project folders kept rotting. The rule file said one thing, the disk said another, and each new session started by asking where things were.

It acts first and reports after. If you only want a check, say "don't change anything".

The break check reads text and does not run your code. It cannot see a path a program builds from pieces, so look over the report after tidying a code project.

Caches your own rules list as disposable go to a trash folder, which keeps the last 30 runs.

---

## See It in Action

A folder for opening a cafe. The rule file names a `suppliers/` folder and a budget file that do not exist:

```text
cafe-opening/
├── CLAUDE.md            purpose, decisions, status and rules in one list
├── docs/budget-2026.xlsx
├── lease-signed.pdf
├── menu_final.docx
├── menu_v1.docx
├── menu_v2.docx
├── New Folder/          a floor plan and some notes
├── quote-fridge.pdf
└── quote-roaster.pdf
```

```text
You ❯ Tidy this project folder
```

Afterwards:

```text
cafe-opening/
├── AGENTS.md            map, where new files go, red lines
├── STATUS.md            waiting for the fire inspection date
├── DECISIONS.md         two decisions, with their dates
├── archive/             menu_v1.docx, menu_v2.docx
├── contracts/           lease-signed.pdf
├── docs/                budget-2026.xlsx
├── menu/                menu.docx
├── premises/            floor-plan.png, notes.txt
└── suppliers/           quote-fridge.pdf, quote-roaster.pdf
```

The first scan reported 13 problems, the last one none. Then:

```text
You ❯ Undo that

Undone run 20261223-083424: 15 steps reversed.
```

Every file was back in its old place with its old content. The cafe is made up. The two folder listings, the counts and the undo line come from running the scripts on it.

---

## Repository Structure

```text
project-architect/
├── SKILL.md                  # what the agent reads first: which use fits, the five steps, the limits
├── references/
│   ├── kinds.md              # how to judge what kind of project this is and where each file belongs
│   ├── standard.md           # what good rules, layout, names and memory look like
│   ├── plan-format.md        # the plan file, and what is refused
│   ├── scan-and-markers.md   # the markers in a rule file and every problem the scan reports
│   └── daily.md              # the nightly run and its settings
├── scripts/
│   ├── pa_scan.py            # finds problems; changes nothing
│   ├── pa_apply.py           # carries out a plan and logs each step first
│   ├── pa_undo.py            # takes a run back
│   ├── pa_refs.py            # finds code that a move would break
│   ├── pa_report.py          # lists what the final message must cover
│   ├── pa_daily.py           # the nightly run
│   ├── pa_sessions.py        # reads the day's agent conversations for the nightly run
│   ├── pa_schedule.py        # installs or removes the nightly schedule
│   └── pa_common.py          # code the other scripts share
├── assets/
│   └── planner-prompt.md     # the prompt for the nightly planner
├── tests/
│   ├── test_agents_name.py   # moving from CLAUDE.md to AGENTS.md
│   ├── test_apply.py         # carrying out plans
│   ├── test_borrowed.py      # moved paths, dead commands, wiki links
│   ├── test_common.py        # shared code, hiding of secrets
│   ├── test_daily.py         # the nightly run
│   ├── test_refs.py          # moves that would break code
│   ├── test_report.py        # the report list
│   ├── test_scan.py          # every problem the scan reports
│   ├── test_schedule.py      # the schedule
│   ├── test_second_batch.py  # later fixes
│   ├── test_sessions.py      # reading conversations
│   └── test_undo.py          # taking runs back
├── docs/
│   ├── hero-en.png           # banner for the English README
│   └── hero-zh.png           # banner for the Chinese README
├── .gitignore                # keeps caches out of git
├── LICENSE                   # MIT
├── README.md                 # English README
└── README.zh-CN.md           # Chinese README
```

---

## Install

Needs Python 3.9 or newer. Tested on macOS. Linux should work but has not been tested. Windows is not supported.

Claude Code:

```bash
git clone https://github.com/Zane456/project-architect ~/.claude/skills/project-architect
```

Codex, pi and other agents that read `~/.agents/skills`:

```bash
git clone https://github.com/Zane456/project-architect ~/.agents/skills/project-architect
```

Then open your project folder in the agent and say "tidy this project folder".

A nightly run is optional and off until you ask for it. It sends your rule files, file names, short excerpts and that day's agent conversations about the project to the model you configure (`claude -p` by default). Known key formats are blanked out first.

Run the tests:

```bash
cd ~/.claude/skills/project-architect && python3 -m unittest discover -s tests
```

<div align="center">

MIT License © [Zane456](https://github.com/Zane456)

</div>
