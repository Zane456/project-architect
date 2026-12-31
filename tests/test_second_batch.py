#!/usr/bin/env python3
"""Hooks that a move would break, files in use, cloud and sync leftovers,
rule files too long together, sessions of other agents, quoted evidence.

Run: python3 -m unittest discover -s <repo>/tests -p "test_second_batch.py"
"""
import json
import os
import shutil
import tempfile
import time
import unittest
from unittest import mock

from test_agents_name import NameCase
from test_apply import ApplyCase, edit, move, write
import pa_common as pc
import pa_sessions as ps
import pa_undo as pu

LANDING = "\n<!-- pa:landing -->\n| what | pattern | where |\n|---|---|---|\n| d | `*.docx` | `docs/` |\n"


class CommandReferenceTests(ApplyCase):
    def setUp(self):
        super().setUp()
        self.entry()
        self.w("scripts/a.sh", "echo\n")

    def held(self, rel, text, src="scripts/a.sh"):
        self.w(rel, text)
        self.refused([move(src, "tools/" + src.rsplit("/", 1)[-1])], "%s:1" % rel)
        os.unlink(self.path(rel))

    def test_commands_hold_the_script_in_place(self):
        for cmd in ("sh scripts/a.sh", "$CLAUDE_PROJECT_DIR/scripts/a.sh", "./scripts/a.sh --x",
                    "\\\"$CLAUDE_PROJECT_DIR\\\"/scripts/a.sh", "${ROOT}/scripts/a.sh && ls"):
            self.held(".claude/settings.json", '{"command": "%s"}\n' % cmd)
        self.held(".claude/settings.local.json", '{"command": "sh scripts/a.sh"}\n')
        self.held(".git/hooks/pre-commit", 'exec "$ROOT/scripts/a.sh"\n')
        self.held("Makefile", "all: ; sh scripts/a.sh\n")

    def test_the_local_settings_are_not_quoted(self):
        self.w(".claude/settings.local.json", '{"command": "K=hunter2 sh scripts/a.sh"}\n')
        res = self.refused([move("scripts/a.sh", "tools/a.sh")], "settings.local.json:1")
        self.assertNotIn("hunter2", res.out)

    def test_a_folder_and_a_file_at_the_root(self):
        self.held("run.sh", "sh scripts/a.sh\n", src="scripts")
        self.w("go.sh", "echo\n")
        self.held("other.sh", 'bash "$ROOT"/go.sh\n', src="go.sh")
        self.held("other.sh", "bash go.sh\n", src="go.sh")
        for cmd in ("python3 -u go.sh", "uv run go.sh"):
            self.held("other.sh", cmd + "\n", src="go.sh")
        for cmd in ("scripts/a.sh", "exec scripts/a.sh", "bash -e scripts/a.sh", "cd scripts && ls"):
            self.held(".git/hooks/pre-commit", cmd + "\n", src="scripts")

    def test_more_ways_to_name_a_script(self):
        for cmd in ('sh "$(dirname "$0")/scripts/a.sh"', "$(CURDIR)/scripts/a.sh", "${ROOT:-.}/scripts/a.sh"):
            self.held("run.sh", cmd + "\n")
            self.held("run.sh", cmd + "\n", src="scripts")
        self.held("bin/run.sh", "sh ../scripts/a.sh\n")
        self.held("Makefile", "all: ; make -C scripts\n", src="scripts")
        self.w("tool.py", "x")
        self.held(".mcp.json", '{"command": "python3", "args": ["tool.py"]}\n', src="tool.py")

    def test_a_sibling_of_the_same_name_and_words_do_not_hold(self):
        self.w("other/scripts/a.sh", "x")
        self.w("other/run.sh", "./scripts/a.sh\n")
        self.w("p.py", 'print("see the scripts/readme")\n')
        self.ok([move("scripts", "tools/scripts")])

    def test_prose_and_home_paths_do_not_hold_a_folder(self):
        self.w("data/x.csv", "1")
        self.w("notes/n.md", "x")
        self.w("a.py", 'HELP = "Plot the source data"\n')
        self.w("package.json", '{"description": "Get the source data"}\n')
        self.w("s.sh", 'cp x "$HOME/notes/"\n')
        self.ok([move("data", "in/data"), move("notes", "in/notes")])

    def test_what_is_not_a_command_does_not_hold_it(self):
        self.w("other.sh", "# sh scripts/a.sh\nsh xscripts/a.sh\nsh scripts/a.sh.bak\n")
        self.w("data.csv", "sh scripts/a.sh\n")
        self.w(".git/hooks/pre-push.sample", "sh scripts/a.sh\n")
        self.ok([move("scripts/a.sh", "tools/a.sh")])


class InUseTests(ApplyCase):
    def setUp(self):
        super().setUp()
        self.entry()

    def test_downloads_and_open_documents_stay(self):
        for name, beside in (("a.pdf.crdownload", None), ("a.pdf", "a.pdf.part"),
                             ("report.docx", "~$port.docx"), ("ab.docx", "~$ab.docx"),
                             ("t.xlsx", "~$t.xlsx"), ("t.odt", ".~lock.t.odt#")):
            self.w("in/" + name, "x")
            if beside:
                self.w("in/" + beside, "x")
            for src in ("in/" + name, "in"):
                self.refused([move(src, "out/" + src)], "leave it for a later run")
            shutil.rmtree(self.path("in"))
        self.w("in/report.docx", "x")
        self.w("in/~$other.docx", "x")
        self.ok([move("in/report.docx", "out/report.docx")])

    def test_a_placeholder_counts_as_the_file(self):
        self.w(".NOTES.md.icloud", "x")
        self.refused([write("NOTES.md", "# n\n")], "only in the cloud")
        self.w("a.md", "x")
        self.refused([move("a.md", "NOTES.md")], "only in the cloud")
        self.w("z/x.zip.download/x.zip", "x")
        self.refused([move("z/x.zip.download", "y/x.zip.download")], "not finished")

    def test_names_other_systems_refuse(self):
        self.w("a.md", "x")
        self.refused([{"op": "mkdir", "path": "what?"}], "the new name")
        for bad in ("b c?.md", "b.", "b" * 260 + ".md"):
            self.refused([move("a.md", bad)], "the new name")
        if os.name == "nt":
            return                      # no such name can exist there
        self.w("odd: d/x.md", "x")
        self.ok([move("odd: d", "docs/odd: d")])          # a name it already has may stay

    def test_a_rewritten_path_does_not_freshen_the_status_file(self):
        self.w("docs/a.md", "x")
        self.w("STATUS.md", "see `docs/a.md`\n", mtime=1500000000)
        self.ok([move("docs/a.md", "docs/b.md")])
        self.assertEqual(self.r("STATUS.md"), "see `docs/b.md`\n")
        self.assertEqual(int(os.path.getmtime(self.path("STATUS.md"))), 1500000000)


class ScanTests(NameCase):
    def test_dead_hook(self):
        self.w("AGENTS.md")
        self.w("ok.sh")
        self.w("s/ok.sh")
        self.w(".claude/settings.json", json.dumps({"hooks": {"Stop": [{"hooks": [
            {"command": c} for c in ("$CLAUDE_PROJECT_DIR/s/gone.sh", "sh s/ok.sh", "./ok.sh", "cd x && sh s/n.sh",
                                     "python3 ~/x/y.py", "/usr/bin/z.sh", "echo 'a/b.sh is fine'",
                                     "$(git rev-parse --show-toplevel)/s/g.sh",
                                     '"$CLAUDE_PROJECT_DIR"/s/also.py --flag')]}]}}))
        self.assertEqual([f["path"] for f in self.found("dead-hook")], ["s/also.py", "s/gone.sh"])

    def test_unrouted_skill(self):
        for n in ("one", "two", "x-a", "x-b"):
            self.w(".claude/skills/%s/SKILL.md" % n)
        self.w("AGENTS.md", "none named\n")
        self.assertEqual(self.found("unrouted-skill"), [])
        self.w("AGENTS.md", "`one`, and `x-*` for x\n")
        f, = self.found("unrouted-skill")
        self.assertEqual(f["members"], [".claude/skills/two"])

    def test_a_word_explained_twice(self):
        self.w("AGENTS.md", "- **Direction** = one folder with its own rules\n- Cell means one unit of work\n")
        self.w("p/about.md", "> Direction = only a prefix of a name\n\nx = 5 + y of it\n")
        self.w("p/same.md", "- **Direction** = one folder with its own rules\n`cell = 12345`\n")
        self.w("p/code.md", "```\nCell = something else here\n```\nThis means nothing at all\n")
        f, = self.found("defined-twice")
        self.assertEqual((f["path"], f["members"]), ("AGENTS.md", ["p/about.md"]))
        self.assertIn("only a prefix", f["detail"])
        self.w("AGENTS.md", "- **Direction** = one folder with its own rules\n- 「单元」是指一次实验\n"
               "- LANG = en_US.UTF-8\n- Order = one sale\n\n<!-- pa:memory -->\n| Kind | File |\n|---|---|\n| decisions | `DEC.md` |\n")
        self.w("p/two.md", "**单元** = 总目标\n<!--\nOrder = a hidden thing\n-->\n\n    Order = some code\n"
               "$$\nOrder = a + b\n$$\nLANG = ja_JP.UTF-8\nOrder = one sale.\n")
        self.w("DEC.md", "- Order = an older idea\n")
        self.w("vendor/x/README.md", "Order = their own thing\n")
        both = self.found("defined-twice")
        self.assertEqual(sorted(f["term"] for f in both), ["Direction", "单元"])
        self.assertEqual(len(set(map(pc.finding_key, both))), 2)
        self.assertIn("“单元” in AGENTS.md and p/two.md", [pc.finding_where(f) for f in both])
        self.w("p/two.md", "x\n")
        self.w("p/about.md", "Direction: see `AGENTS.md`.\n")
        self.assertEqual(self.found("defined-twice"), [])

    def test_two_folders_with_rules_of_their_own_may_use_one_word(self):
        self.w("AGENTS.md")
        self.w("a/AGENTS.md", "Output = the printed page\n")
        self.w("b/AGENTS.md", "Output = the sound file\n")
        self.assertEqual(self.found("defined-twice"), [])

    def test_chain_long(self):
        self.w("AGENTS.md", "x" * 20000)
        self.w("a/AGENTS.md", "x" * 5000)
        self.assertEqual(self.found("chain-long"), [])
        self.w("a/b/AGENTS.md", "x" * 9000)
        self.w("c/AGENTS.md", "x" * 9000)
        f, = self.found("chain-long")
        self.assertEqual(f["members"], ["AGENTS.md", "a/AGENTS.md", "a/b/AGENTS.md"])

    def test_sync_conflicts(self):
        self.w("AGENTS.md", "<!-- pa:memory -->\n| kind | file | w |\n|---|---|---|\n| status | `STATUS.md` | s |\n")
        for n in ("STATUS.md", "STATUS 2.md", "Chapter.md", "Chapter 2.md",
                  "n (Bo's conflicted copy 2026-01-01).md", "p.sync-conflict-20260101-1.md"):
            self.w(n)
        f, = self.found("sync-conflict")
        self.assertEqual(sorted(f["members"]), ["STATUS 2.md", "n (Bo's conflicted copy 2026-01-01).md",
                                                "p.sync-conflict-20260101-1.md"])

    def test_placeholder_is_not_missing(self):
        self.w("AGENTS.md", "<!-- pa:memory -->\n| kind | file | w |\n|---|---|---|\n| status | `m/STATUS.md` | s |\n")
        self.assertEqual(len(self.found("missing-memory-file")), 1)
        self.w("m/.STATUS.md.icloud")
        self.assertEqual(self.found("missing-memory-file"), [])

    def test_wrong_case(self):
        self.w("docs/Guide.md")
        self.w("AGENTS.md", "See `Docs/guide.md` and `docs/Guide.md`.\n")
        if os.path.exists(os.path.join(self.root, "DOCS")):
            f, = self.found("wrong-case")
            self.assertEqual(f["found"], "docs/Guide.md")


class OtherAgentSessionTests(unittest.TestCase):
    def setUp(self):
        self.home = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.home, True)
        env = mock.patch.dict(os.environ, HOME=self.home, USERPROFILE=self.home)
        env.start()
        self.addCleanup(env.stop)
        for k in ("CODEX_HOME", "PI_CODING_AGENT_DIR", "GROK_HOME", "CLAUDE_CONFIG_DIR"):
            os.environ.pop(k, None)
        self.root = os.path.join(self.home, "proj")
        os.makedirs(self.root)
        self.now = time.time()

    def lines(self, rel, *objs):
        p = os.path.join(self.home, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            f.write("".join(json.dumps(o) + "\n" for o in objs) + "{broken\n")

    def codex(self, name, cwd, *events, **meta):
        at = ps.iso_utc(self.now)
        self.lines(".codex/sessions/2026/01/02/rollout-%s.jsonl" % name,
                   {"type": "session_meta", "timestamp": at, "payload": dict({"id": "id-" + name, "cwd": cwd}, **meta)},
                   *[{"type": "event_msg", "timestamp": at, "payload": e} for e in events])

    def test_all_three_are_read_and_named(self):
        at = ps.iso_utc(self.now)
        def item(kind, **kw):
            return {"type": "item_completed", "item": dict({"type": kind}, **kw)}
        self.codex("0000aaaa11112222", self.root,
                   item("UserMessage", content=[{"type": "text", "text": "use blue"}]),
                   item("AgentMessage", content=[{"type": "Text", "text": "blue it is"}]),
                   item("FileChange", changes={self.root + "/a.md": {}, "/elsewhere/b.md": {}}))
        self.codex("old", self.root + "/sub", {"type": "user_message", "message": "older format"})
        self.codex("other", "/elsewhere", {"type": "user_message", "message": "NOT MINE"})
        self.codex("helper", self.root, {"type": "user_message", "message": "NOT TYPED"}, thread_source="subagent")
        self.lines(".pi/agent/sessions/x/s.jsonl", {"type": "session", "id": "pi1", "cwd": self.root},
                   {"type": "message", "timestamp": at, "message": {"role": "user", "content": [{"type": "text", "text": "hello pi"}]}},
                   {"type": "message", "timestamp": at, "message": {"role": "assistant", "content": [
                       {"type": "toolCall", "name": "read", "arguments": {"path": "c.md"}}]}},
                   {"type": "message", "timestamp": at, "message": {"role": "toolResult", "content": [{"type": "text", "text": "RESULT"}]}})
        self.lines(".grok/sessions/x/g1/updates.jsonl", *[
            {"timestamp": int(self.now), "params": {"update": {"sessionUpdate": k, "content": {"type": "text", "text": t}}}}
            for k, t in (("user_message_chunk", "hello grok"), ("agent_message_chunk", "yes "), ("agent_message_chunk", "sir"))])
        with open(os.path.join(self.home, ".grok/sessions/x/g1/summary.json"), "w") as f:
            json.dump({"info": {"id": "g1", "cwd": self.root}}, f)
        text, info = ps.digest(self.root, self.now - 60, dict(pc.DEFAULT_CONFIG))
        self.assertEqual(info["agents"], {"Claude Code": 0, "Codex": 2, "pi": 1, "Grok": 1})
        for want in ("user: use blue", "assistant: blue it is", "· Codex", "user: older format", "user: hello pi",
                     "· pi", "assistant: yes sir", "· Grok", "paths touched by session 11112222: a.md\n",
                     "paths touched by session pi1: c.md"):
            self.assertIn(want, text)
        for no in ("NOT MINE", "NOT TYPED", "RESULT", "elsewhere"):
            self.assertNotIn(no, text)
        self.assertEqual(ps.digest(self.root, self.now + 60, dict(pc.DEFAULT_CONFIG))[0], "")

    @unittest.skipIf(os.name == "nt", "chmod 0 does not lock a file on Windows")
    def test_one_unreadable_file_costs_only_itself_and_is_told(self):
        self.codex("good", self.root, {"type": "user_message", "message": "kept"})
        self.codex("bad", self.root, {"type": "user_message", "message": "lost"})
        os.chmod(os.path.join(self.home, ".codex/sessions/2026/01/02/rollout-bad.jsonl"), 0)
        text, info = ps.digest(self.root, self.now - 60, dict(pc.DEFAULT_CONFIG))
        self.assertIn("kept", text)
        self.assertEqual(info["unread"], [("Codex", 1)])

    def test_a_prompt_nobody_typed_is_left_out(self):
        self.codex("w", self.root, {"type": "user_message", "message": "worker"}, source="exec")
        self.assertEqual(ps.digest(self.root, self.now - 60, dict(pc.DEFAULT_CONFIG))[0], "")

    def test_a_configured_folder_is_the_only_one(self):
        self.codex("a", self.root, {"type": "user_message", "message": "x"})
        self.assertEqual(ps.digest(self.root, self.now - 60, dict(pc.DEFAULT_CONFIG, sessions_dir="none"))[0], "")

    def test_antigravity_is_counted(self):
        import sqlite3
        db = os.path.join(self.home, ".gemini/antigravity-cli/conversation_summaries.db")
        os.makedirs(os.path.dirname(db))
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE conversation_summaries (workspace_uris text, last_modified_time datetime)")
        root = self.root if os.name != "nt" else "/" + self.root.replace("\\", "/")
        for uri in ("file://" + root, "file://%s-other" % root, "file://" + root + "/sub"):
            con.execute("INSERT INTO conversation_summaries VALUES (?, ?)",
                        ('["%s"]' % uri, time.strftime("%Y-%m-%d %H:%M:%S.123456789+00:00", time.gmtime(self.now))))
        con.commit()
        con.close()
        self.assertEqual(ps.unread_agents(self.root, self.now - 60), [("Antigravity", 2)])


class ArchivedPlaceTests(ApplyCase):
    def test_a_sentence_about_an_archived_place_is_pointed_out(self):
        self.entry()
        self.w("Thesis/a.md", "x")
        self.w("guide.md", "Put chapters in `Thesis/`.\n")
        self.assertIn("guide.md now names archive/Thesis in the archive", self.ok([move("Thesis", "archive/Thesis")]).out)
        self.w("Draft/a.md", "x")
        self.w("guide.md", "See `Draft/`.\n")
        self.assertNotIn("in the archive", self.ok([move("Draft", "docs/Draft")]).out)


class WikiLinkTests(ApplyCase):
    def setUp(self):
        super().setUp()
        self.entry()
        self.w("n/meeting.md", "x")
        self.w("n/chart.png", "x")

    def test_a_new_name_breaks_the_link_a_new_folder_does_not(self):
        self.w("index.md", "a\n[[Meeting|the talk]] ![[chart.png]]\n")
        self.refused([move("n/meeting.md", "n/talk.md")], "index.md:2 links to it as [[meeting]]")
        self.refused([move("n/chart.png", "n/c.png")], "index.md:2")
        self.ok([move("n/meeting.md", "m/meeting.md"), move("n/chart.png", "m/chart.png")])

    def test_tables_partial_paths_and_code(self):
        self.w("v/sub/n.md", "x")
        for text in ("| [[n\\|alias]] |", "[[sub/n]]"):
            self.w("index.md", text + "\n")
            self.refused([move("v/sub/n.md", "v/other/m.md")], "index.md:1")
        self.refused([move("v/sub", "v/other")], "index.md:1")
        self.ok([move("v", "w")])
        self.w("index.md", "`[[n]]`\n```\n[[ n ]]\n```\n")
        self.ok([move("w/sub/n.md", "w/sub/m.md")])

    def test_a_link_that_spells_the_folder(self):
        self.w("index.md", "[[n/meeting#part]]\n")
        self.refused([move("n/meeting.md", "m/meeting.md")], "index.md:1")
        self.refused([move("n", "m")], "index.md:1")
        self.ok([move("n/chart.png", "m/chart.png")])


class WhereDidItGoTests(NameCase):
    def test_related_follows_old_paths(self):
        self.w("AGENTS.md")
        self.w("a/x.md")
        ids = []
        for src, dst in (("a", "b"), ("b/x.md", "c/y.md")):
            plan = os.path.join(self.top, "p.json")
            with open(plan, "w") as f:
                json.dump({"run_note": "", "actions": [{"op": "move", "from": src, "to": dst}]}, f)
            p = self.run_script("pa_apply.py", "--plan", plan, "--mode", "session")
            self.assertEqual(p.returncode, 0, p.stdout)
            ids.append(json.loads(p.stdout.splitlines()[-1])["run_id"])
        p = self.run_script("pa_scan.py", "--related", "a/x.md")
        self.assertIn("a/x.md was moved to c/y.md", p.stdout + p.stderr)
        self.assertEqual(self.run_script("pa_undo.py", ids[1]).returncode, 0)
        p = self.run_script("pa_scan.py", "--related", "a/x.md")
        self.assertIn("a/x.md was moved to b/x.md", p.stdout + p.stderr)


class OverdueTests(NameCase):
    def test_an_installed_run_that_never_starts_is_told(self):
        import pa_scan
        import pa_schedule
        self.w("AGENTS.md")
        agents = os.path.join(self.top, "agents")
        os.makedirs(agents)
        def warned():
            with mock.patch.object(pa_schedule, "default_agents_dir", lambda: agents):
                return [w for w in pa_scan.scan(self.root)["warnings"] if "daily run" in w]
        self.assertEqual(warned(), [])
        plist = os.path.join(agents, pa_schedule.project_label(self.root) + ".plist")
        with open(plist, "w") as f:
            f.write("x")
        self.assertEqual(warned(), [])
        os.utime(plist, (1500000000,) * 2)
        self.assertEqual(len(warned()), 1)
        self.w(".claude/project-architect/state.json", json.dumps({"last_attempt_at": ps.iso_utc(time.time())}))
        self.assertEqual(warned(), [])

    def test_an_empty_override_file(self):
        self.w("AGENTS.md")
        self.w("AGENTS.override.md", "")
        f, = self.found("other-agent-rules")
        self.assertIn("even an empty one", f["detail"])


class CutOffUndoTests(ApplyCase):
    """An undo killed between a change and its note in the journal, then run again."""

    def setUp(self):
        super().setUp()
        self.entry()

    def cut(self, rid):
        real = pc.append_jsonl

        def die(path, obj):
            if obj.get("t") == "undo-step":
                raise KeyboardInterrupt
            return real(path, obj)
        with mock.patch.object(pc, "append_jsonl", die):
            with self.assertRaises(KeyboardInterrupt):
                pu.undo_run(self.root, rid)
        return pu.undo_run(self.root, rid)

    def test_a_line_of_the_user_equal_to_the_runs_line_stays(self):
        self.w("n.md", "# todo\n- milk\n")
        res = self.ok([{"op": "append", "file": "n.md", "text": "- call Bob", "why": "t"}])
        self.w("n.md", "# todo\n- milk\n- call Bob\n- other\n- call Bob\n", mtime=None)
        self.assertEqual(self.cut(res.run_id)["status"], "undone")
        self.assertEqual(self.r("n.md"), "# todo\n- milk\n- other\n- call Bob\n")

    def test_an_edited_file_that_is_back_already(self):
        self.w("a.md", "x\n")
        res = self.ok([move("a.md", "b/a.md")])
        self.w("b/a.md", "mine\n", mtime=None)
        self.assertEqual(self.cut(res.run_id)["status"], "undone")
        self.assertEqual(self.r("a.md"), "mine\n")

    def test_a_file_where_a_folder_was(self):
        self.w("old/a.md", "x\n")
        res = self.ok([move("old/a.md", "new/a.md")])
        os.rmdir(self.path("old"))
        self.w("old", "a file\n")
        got = pu.undo_run(self.root, res.run_id)
        self.assertIn("old is in the way", got["conflicts"][0])

    def test_dry_run_of_two_runs_and_a_later_file_in_a_moved_folder(self):
        self.w("a.md", "x\n")
        r1 = self.ok([move("a.md", "b.md")]).run_id
        r2 = self.ok([{"op": "append", "file": "b.md", "text": "y", "why": "t"}]).run_id
        self.w("b.md", "x\ny\nmine\n", mtime=None)
        world = pu.Shadow(self.root)
        self.assertEqual([pu.undo_run(self.root, r, dry_run=True, world=world)["status"] for r in (r2, r1)],
                         ["undone", "undone"])
        self.w("d/one.md", "x\n")
        r3 = self.ok([move("d", "e")]).run_id
        self.ok([write("e/new.md", "n\n")])
        self.assertEqual(pu.undo_run(self.root, r3)["status"], "conflict")
        self.assertTrue(self.exists("e/new.md"))

    def test_moved_to_takes_the_newest_file_of_a_name(self):
        pc.ensure_state(self.root)
        sd = pc.state_dir(self.root)
        pc.note_moves(sd, "r", [("a.md", "old/a.md"), ("a.md", "new/b.md"), ("new", "far")])
        self.assertEqual(pc.moved_to(sd, "a.md"), "far/b.md")
        self.assertEqual(pc.moved_to(sd, "old/a.md"), None)


class PlanOrderTests(unittest.TestCase):
    def test_lines_are_archived_before_anything_is_added(self):
        import pa_daily
        plan = pa_daily.validate_plan({"actions": [
            {"op": "append", "file": "D.md", "text": "x"},
            {"op": "archive-lines", "file": "D.md", "from_line": 2, "to_line": 9, "to": "archive/D.md"},
            {"op": "mkdir", "path": "y"}]})
        self.assertEqual([a["op"] for a in plan["actions"]], ["archive-lines", "append", "mkdir"])


class UnmergeTests(unittest.TestCase):
    def test_cases(self):
        for after, before, now, want in (
                (b"a\nB\nc\n", b"a\nb\nc\n", b"x\na\nB\nc\ny\n", b"x\na\nb\nc\ny\n"),
                (b"a\nB\nc\n", b"a\nb\nc\n", b"a\nB!\nc\n", None),
                (b"a\nnew\n", b"a\n", b"a\nnew\nmine\n", b"a\nmine\n"),
                (b"a\nX\nY\nb\n", b"a\nb\n", b"a\nX\nmid\nY\nb\n", None),
                (b"a\nrun\n", b"a", b"a\nrun\nmine\n", b"a\nmine\n"),
                (b"x\r\nrun\r\n", b"x", b"x\r\nrun\r\nmine\r\n", b"x\r\nmine\r\n"),
                (b"", b"a\n", b"mine\n", None)):
            self.assertEqual(pu.unmerge(after, before, now), want)


if __name__ == "__main__":
    unittest.main()
