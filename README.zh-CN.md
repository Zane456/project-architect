[English](README.md) | 简体中文

<div align="center">

# project-architect

<img src="docs/hero-zh.png" alt="project-architect：AI 整理文件夹的 skill，整理项目文件夹、CLAUDE.md 和 AGENTS.md 规则、项目记忆，可撤回" width="640" />

**文件夹乱了、CLAUDE.md 太长了？让 AI 来整理，不满意就撤回。**

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Platform: Claude Code | Codex | pi](https://img.shields.io/badge/Platform-Claude%20Code%20%7C%20Codex%20%7C%20pi-blueviolet.svg)]()
[![Python: 3.9+](https://img.shields.io/badge/Python-3.9%2B-blue.svg)]()
[![OS: macOS | Windows](https://img.shields.io/badge/OS-macOS%20%7C%20Windows-lightgrey.svg)]()

</div>

---

## 特点

1. **AI 看得明白的规则。** 又长又过时的 CLAUDE.md 或 AGENTS.md，会重写成短短一份。它写清东西在哪、新文件放哪、什么别碰。
2. **文件找得到了。** 乱放的文件归进名字清楚的文件夹，旧版本进归档。
3. **换个会话也接得上。** 做到哪了、定过什么，都记在项目文件里。新会话读一下就能继续。
4. **不满意就撤回。** 你的文件只归档，不删。一条命令退回一次整理，你后来改的内容会留下。最近 30 次都能撤回。
5. **不只给代码用。** 办公文档、研究资料都能整理。搬家、开店也行。

---

## 介绍

这是一个 AI skill，给 Claude Code、Codex 和 pi 用。它整理一个项目文件夹，管三样东西：文件、规则、项目记忆。

在 AI 里打开文件夹，说一句“整理这个项目文件夹”。它先读规则和文件，写出计划。计划由脚本执行，每一步先记日志。

它先动手，再汇报。只想检查的话，说一句“别改任何东西”。

CLAUDE.md 一般会改名为 AGENTS.md，这样别的 AI 也能读同一份规则。改名会弄坏东西时，保留原名。

看得出会弄坏东西的移动，脚本会拒绝。比如有脚本或代码正在用这个文件。这个检查只看文字，不会运行代码。程序临时拼出来的路径它看不见。整理完代码项目，请看一遍汇报。

撤回时，如果分不清哪部分是你后来改的，它会原样留下并告诉你。你在规则里写明可以清掉的缓存，会移进回收文件夹，过了 30 次整理才清空。

我做它，是因为自己的项目文件夹总是越用越乱。规则写的是一套，磁盘上是另一套。每次新开会话，都要重新问东西在哪。

---

## 展示

一个筹备咖啡馆的文件夹。规则里写着 `suppliers/` 文件夹和一份预算表，磁盘上都没有：

```text
cafe-opening/
├── CLAUDE.md            用途、决定、进度、规则全写在一起
├── docs/budget-2026.xlsx
├── lease-signed.pdf
├── menu_final.docx
├── menu_v1.docx
├── menu_v2.docx
├── New Folder/          一张平面图和几句笔记
├── quote-fridge.pdf
└── quote-roaster.pdf
```

```text
你 ❯ 整理这个项目文件夹
```

整理之后：

```text
cafe-opening/
├── AGENTS.md            目录、新文件放哪、红线
├── STATUS.md            正在等消防检查的日期
├── DECISIONS.md         两条决定，带日期
├── archive/             menu_v1.docx, menu_v2.docx
├── contracts/           lease-signed.pdf
├── docs/                budget-2026.xlsx
├── menu/                menu.docx
├── premises/            floor-plan.png, notes.txt
└── suppliers/           quote-fridge.pdf, quote-roaster.pdf
```

第一次扫描报了 13 个问题，最后一次是 0 个。然后：

```text
你 ❯ 撤回刚才的整理

Undone run 20261223-083424: 15 steps reversed.
```

所有文件回到原位，内容和原来一样。咖啡馆是虚构的。两份目录、问题数量和撤回那行，都来自在它上面真实运行脚本的结果。

---

## 仓库结构

```text
project-architect/
├── SKILL.md                  # AI 最先读的文件：选哪种用法、五个步骤、不能碰的线
├── references/
│   ├── kinds.md              # 怎么判断项目类型，每个文件该放哪
│   ├── standard.md           # 规则、目录、命名和记忆的标准
│   ├── plan-format.md        # 计划文件的写法，哪些动作会被拒绝
│   ├── scan-and-markers.md   # 规则文件里的标记，扫描会报的每种问题
│   └── daily.md              # 自动整理和它的设置
├── scripts/
│   ├── pa_scan.py            # 找问题，不改任何东西
│   ├── pa_apply.py           # 执行计划，每步先记日志
│   ├── pa_undo.py            # 撤回一次整理
│   ├── pa_refs.py            # 找出移动后会坏的代码
│   ├── pa_report.py          # 列出最终汇报必须写到的事
│   ├── pa_daily.py           # 自动整理
│   ├── pa_sessions.py        # 给自动整理读取当天的 AI 对话
│   ├── pa_schedule.py        # 安装或移除自动整理
│   ├── pa_hooks.py           # 各家 AI 的“打开时整理”设置
│   └── pa_common.py          # 其他脚本共用的代码
├── assets/
│   └── planner-prompt.md     # 自动整理用的提示词
├── tests/
│   ├── test_agents_name.py   # 从 CLAUDE.md 改名到 AGENTS.md
│   ├── test_apply.py         # 执行计划
│   ├── test_borrowed.py      # 旧路径、失效命令、双链
│   ├── test_common.py        # 共用代码、密钥遮盖
│   ├── test_daily.py         # 自动整理
│   ├── test_on_open.py       # 打开时整理
│   ├── test_refs.py          # 会弄坏代码的移动
│   ├── test_report.py        # 汇报清单
│   ├── test_scan.py          # 扫描会报的每种问题
│   ├── test_schedule.py      # 安装和移除自动整理
│   ├── test_second_batch.py  # 后来的修复
│   ├── test_sessions.py      # 读取对话
│   ├── test_undo.py          # 撤回
│   ├── test_windows.py       # 只在 Windows 上会出的问题
│   └── windows_help.py       # 让其他测试能在 Windows 上跑
├── docs/
│   ├── hero-en.png           # 英文 README 头图
│   └── hero-zh.png           # 中文 README 头图
├── .gitignore                # 不让缓存进 git
├── LICENSE                   # MIT
├── README.md                 # 英文说明
└── README.zh-CN.md           # 中文说明
```

---

## 安装

需要 Python 3.9 或更新版本。在 macOS 和 Windows 11 上测过。Linux 应该能用，还没测。

在 Windows 上，`python3` 要写成 `python`。有三处不同：不能定时整理；打开时整理需要 Git Bash，只在 Claude Code 上试过；如果移动文件要改动链接，脚本会拒绝。

一条命令装好，它会问你装给哪个 AI：

```bash
npx skills add Zane456/project-architect -g
```

或者用 git，装给 Claude Code：

```bash
git clone https://github.com/Zane456/project-architect ~/.claude/skills/project-architect
```

Codex、pi 和其他读取 `~/.agents/skills` 的 AI：

```bash
git clone https://github.com/Zane456/project-architect ~/.agents/skills/project-architect
```

然后在 AI 里打开你的项目文件夹，说“整理这个项目文件夹”。

自动整理是可选的，你不开口就不会装。装的时候选一种：

- **打开时整理**：你在 AI 里打开这个文件夹，它就在后台整理，一天最多一次。支持 Claude Code、Codex、Grok、pi 和 Antigravity，每家要你允许一次
- **定时整理**：夜里固定时间跑，不用打开文件夹

两种都可以设成隔几天一次。文件夹和相关对话都没变化时，它不调用模型。有变化时，它会把这些内容发给你设定的模型，默认是 `claude -p`：

- 规则文件和文件名
- 文件的简短摘录
- 当天和这个项目有关的 AI 对话

发送前会遮掉已知格式的密钥。

运行测试：

```bash
cd ~/.claude/skills/project-architect && python3 -m unittest discover -s tests
```

<div align="center">

MIT License © [Zane456](https://github.com/Zane456)

</div>
