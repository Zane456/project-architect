English | [简体中文](README.zh-CN.md)

<div align="center">

# project-architect

<img src="docs/hero-en.png" alt="project-architect: agent skill that tidies a messy project folder, its CLAUDE.md or AGENTS.md rules and its project memory, with undo" width="640" />

**Tidy a messy project folder and its CLAUDE.md or AGENTS.md, and undo it if you don't like the result.**

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Platform: Claude Code | Codex | pi](https://img.shields.io/badge/Platform-Claude%20Code%20%7C%20Codex%20%7C%20pi-blueviolet.svg)]()
[![Python: 3.9+](https://img.shields.io/badge/Python-3.9%2B-blue.svg)]()
[![OS: macOS | Windows](https://img.shields.io/badge/OS-macOS%20%7C%20Windows-lightgrey.svg)]()

</div>

---

## Features

1. **A rule file your agent can follow.** A long, stale CLAUDE.md or AGENTS.md is rebuilt into a short one that says where things are, where new files go and what to leave alone.
2. **Files you can find again.** A messy project folder gets a folder structure with clear names, and old versions move to an archive.
3. **A new session knows where you stopped.** Current status and dated decisions are kept in project files that any session can read.
4. **You can undo it.** Your files are archived, not deleted. One command puts a run back and keeps the edits you made since. The last 30 runs can be undone.
5. **Not only for code.** Use it for office documents, research, a house move or a small business.

---

## What It Is

An agent skill for Claude Code, Codex and pi. It organizes the files, the rules and the project memory of one folder. Open the folder in your agent and ask it to tidy this project folder. The agent reads your rules and files and writes a plan. Scripts carry it out and log each step first.

It acts first and reports after. If you only want a check, say "don't change anything".

CLAUDE.md is usually renamed to AGENTS.md, so that other agents read the same rules. It keeps its name when renaming would break something.

The scripts refuse moves they can see would break something, such as a file that a script, an import or a hook uses. This check reads text and does not run your code. It cannot see a path that a program builds from pieces, so read the report after tidying a code project.

If undo cannot tell a change apart from your later work, it leaves that part alone and tells you. Caches that your own rules list as disposable go to a trash folder, which is emptied after 30 runs.

I built it because my project folders kept rotting. The rule file said one thing, the disk said another, and each new session started by asking where things were.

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
│   └── daily.md              # automatic tidying and its settings
├── scripts/
│   ├── pa_scan.py            # finds problems; changes nothing
│   ├── pa_apply.py           # carries out a plan and logs each step first
│   ├── pa_undo.py            # takes a run back
│   ├── pa_refs.py            # finds code that a move would break
│   ├── pa_report.py          # lists what the final message must cover
│   ├── pa_daily.py           # the automatic run
│   ├── pa_sessions.py        # reads the day's agent conversations for the automatic run
│   ├── pa_schedule.py        # installs or removes automatic tidying
│   ├── pa_hooks.py           # the "when opened" settings for each agent
│   └── pa_common.py          # code the other scripts share
├── assets/
│   └── planner-prompt.md     # the prompt for the automatic run
├── tests/
│   ├── test_agents_name.py   # moving from CLAUDE.md to AGENTS.md
│   ├── test_apply.py         # carrying out plans
│   ├── test_borrowed.py      # moved paths, dead commands, wiki links
│   ├── test_common.py        # shared code, hiding of secrets
│   ├── test_daily.py         # the automatic run
│   ├── test_on_open.py       # tidying when opened
│   ├── test_refs.py          # moves that would break code
│   ├── test_report.py        # the report list
│   ├── test_scan.py          # every problem the scan reports
│   ├── test_schedule.py      # installing and removing
│   ├── test_second_batch.py  # later fixes
│   ├── test_sessions.py      # reading conversations
│   ├── test_undo.py          # taking runs back
│   ├── test_windows.py       # what only goes wrong on Windows
│   └── windows_help.py       # lets the other tests run on Windows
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

Needs Python 3.9 or newer. Tested on macOS and Windows 11. Linux should work but has not been tested.

On Windows, write `python` for `python3`. Three things differ there: tidying at a fixed time is not available, tidying when opened needs Git Bash and has been tried with Claude Code only, and a move that would have to change a link is refused.

With one command. It asks which agents to install for:

```bash
npx skills add Zane456/project-architect -g
```

Or with git, for Claude Code:

```bash
git clone https://github.com/Zane456/project-architect ~/.claude/skills/project-architect
```

Codex, pi and other agents that read `~/.agents/skills`:

```bash
git clone https://github.com/Zane456/project-architect ~/.agents/skills/project-architect
```

Then open your project folder in the agent and say "tidy this project folder".

Automatic tidying is optional and off until you ask for it. You pick one when you install it:

- **When opened**: opening the folder in your agent starts a tidy in the background, at most once a day. Works with Claude Code, Codex, Grok, pi and Antigravity. Each asks you to allow it once.
- **At night**: runs at a fixed time, whether or not you open the folder.

Either can be set to run only every few days. It calls no model when neither the folder nor its conversations changed. Otherwise it sends your rule files, file names, short excerpts and that day's agent conversations about the project to the model you configure (`claude -p` by default). Known key formats are blanked out first.

Run the tests:

```bash
cd ~/.claude/skills/project-architect && python3 -m unittest discover -s tests
```

<div align="center">

MIT License © [Zane456](https://github.com/Zane456)

</div>
