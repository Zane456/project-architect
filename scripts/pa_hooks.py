#!/usr/bin/env python3
"""Session-start hooks for the agents that are not Claude Code.

A library for pa_schedule.py ("install --when open"). Every agent gets the
same command, "pa_daily.py --on-open"; only the file that names it differs.
All files are inside the project:

    codex   .codex/hooks.json                      merged
    agy     .agents/hooks.json                     merged
    grok    .grok/hooks/project-architect.json     a file of our own
    pi      .pi/extensions/project-architect.ts    a file of our own

Hermes has user-wide hooks only: its lines are printed, never written.

Standard library only, Python 3.9+.
"""
import json
import os
import shutil

import pa_common as pc

AGENTS = ("claude", "codex", "grok", "pi", "agy")
FILES = {"codex": ".codex/hooks.json", "grok": ".grok/hooks/project-architect.json",
         "pi": ".pi/extensions/project-architect.ts", "agy": ".agents/hooks.json"}
OUR_KEY = "project-architect"
APPROVE = {
    "claude": "accept the folder's trust question if it is shown",
    "codex": "open Codex in this folder and approve the hook in /hooks (again after a reinstall "
             "that changes it)",
    "grok": "open Grok in this folder and run /hooks-trust",
    "pi": "open pi in this folder and trust the project when asked",
    "agy": "open Antigravity in this folder and trust it when asked",
}

PI_EXTENSION = '''// Written by project-architect (pa_schedule.py install --when open). Runs pa_daily.py --on-open.
import { spawn } from "node:child_process";

export default function (pi: any) {
  pi.on("session_start", (event: any, ctx: any) => {
    if (!ctx.hasUI || event.reason === "reload" || event.reason === "fork") return;
    try {
      const child = spawn(%(program)s, %(args)s, { stdio: ["pipe", "pipe", "ignore"]%(env)s });
      let out = "";
      child.on("error", () => {});
      child.stdin.on("error", () => {});
      child.stdout.on("data", (d: any) => { out += d; });
      child.on("close", () => {
        const text = out.trim();
        if (!text) return;
        try {
          pi.sendMessage({ customType: "project-architect", content: text, display: true },
                         { deliverAs: "nextTurn" });
        } catch {}
      });
      child.stdin.end(JSON.stringify({ cwd: ctx.cwd }));
    } catch {}
  });
}
'''


def installed_agents():
    """The agents found on PATH; Claude Code when none is. On Windows only
    Claude Code: the others are untried there, and have to be named."""
    known = ("claude",) if pc.WINDOWS else AGENTS
    return [a for a in known if shutil.which(a)] or ["claude"]


def is_ours(text):
    return isinstance(text, str) and "pa_daily.py" in text and "--on-open" in text


def content(agent, argv, command, env):
    """What the file of ``agent`` holds for us: the whole text for pi, else JSON data."""
    if agent == "pi":
        extra = ", env: { ...process.env, ...%s }" % json.dumps(env, ensure_ascii=False) if env else ""
        return PI_EXTENSION % {"program": json.dumps(argv[0], ensure_ascii=False), "args": json.dumps(argv[1:], ensure_ascii=False),
                               "env": extra}
    hook = {"type": "command", "command": command, "timeout": 10}
    if agent == "agy":
        return {"SessionStart": [hook]}
    matcher = {"codex": "startup|resume|clear", "grok": "new|load"}[agent]
    return {"hooks": {"SessionStart": [{"matcher": matcher, "hooks": [hook]}]}}
