[English](README.md) | 简体中文

<div align="center">

# project-architect

<img src="docs/hero-zh.png" alt="project-architect：整理项目文件夹、AGENTS.md 规则和项目记忆的 AI skill，可撤回" width="640" />

**让 AI 整理一个项目文件夹，写清东西该放哪，每一步都能撤回。**

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Platform: Claude Code | Codex | pi](https://img.shields.io/badge/Platform-Claude%20Code%20%7C%20Codex%20%7C%20pi-blueviolet.svg)]()
[![Python: 3.9+](https://img.shields.io/badge/Python-3.9%2B-blue.svg)]()
[![OS: macOS](https://img.shields.io/badge/OS-macOS-lightgrey.svg)]()

</div>

---

## 特点

1. **看名字就能找到文件。** 文件放进名字对得上的文件夹，旧版本进归档。
2. **AI 不用猜。** 一份短规则告诉它东西在哪、新文件放哪、什么不能碰。
3. **做过的决定找得回来。** 现在做到哪、定过什么，各有一个文件，决定带日期。
4. **随时能退回。** 旧文件只归档，不删。一条命令撤回整次整理，你之后改的内容会留下。
5. **什么项目都能用。** 办公文档、代码、研究、搬家、开店都行。

---

## 介绍

这是给 Claude Code、Codex 这类编程 AI 用的 skill。你指定一个项目文件夹，让它整理。AI 先读规则和文件，写出计划，再由脚本执行。

脚本每做一步都先记日志。看得出会弄坏东西的移动，它会拒绝，比如：

- 有脚本写着这个文件名
- 有 Python 代码引用它
- 有自动触发的命令要用它
- 项目外面有链接指向它

我做它，是因为自己的项目文件夹总会越用越乱。规则写的是一套，磁盘上是另一套，每次新开会话都要重新问东西在哪。

它先动手，再汇报。只想检查的话，说一句“别改任何东西”。

防弄坏的检查只看文字，不会运行你的代码。程序临时拼出来的路径它看不见。整理完代码项目，请看一遍汇报。

你的规则写明可以清掉的缓存，会移进回收文件夹，保留最近 30 次整理的量。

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
│   └── daily.md              # 每晚自动整理和它的设置
├── scripts/
│   ├── pa_scan.py            # 找问题，不改任何东西
│   ├── pa_apply.py           # 执行计划，每步先记日志
│   ├── pa_undo.py            # 撤回一次整理
│   ├── pa_refs.py            # 找出移动后会坏的代码
│   ├── pa_report.py          # 列出最终汇报必须写到的事
│   ├── pa_daily.py           # 每晚自动整理
│   ├── pa_sessions.py        # 给每晚整理读取当天的 AI 对话
│   ├── pa_schedule.py        # 安装或移除每晚的定时任务
│   └── pa_common.py          # 其他脚本共用的代码
├── assets/
│   └── planner-prompt.md     # 每晚整理用的提示词
├── tests/
│   ├── test_agents_name.py   # 从 CLAUDE.md 改名到 AGENTS.md
│   ├── test_apply.py         # 执行计划
│   ├── test_borrowed.py      # 旧路径、失效命令、双链
│   ├── test_common.py        # 共用代码、密钥遮盖
│   ├── test_daily.py         # 每晚自动整理
│   ├── test_refs.py          # 会弄坏代码的移动
│   ├── test_report.py        # 汇报清单
│   ├── test_scan.py          # 扫描会报的每种问题
│   ├── test_schedule.py      # 定时任务
│   ├── test_second_batch.py  # 后来的修复
│   ├── test_sessions.py      # 读取对话
│   └── test_undo.py          # 撤回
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

需要 Python 3.9 或更新版本。在 macOS 上测过。Linux 应该能用，还没测。不支持 Windows。

Claude Code：

```bash
git clone https://github.com/Zane456/project-architect ~/.claude/skills/project-architect
```

Codex、pi 和其他读取 `~/.agents/skills` 的 AI：

```bash
git clone https://github.com/Zane456/project-architect ~/.agents/skills/project-architect
```

然后在 AI 里打开你的项目文件夹，说“整理这个项目文件夹”。

每晚自动整理是可选的，你不开口就不会装。它会把这些内容发给你设定的模型，默认是 `claude -p`：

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
