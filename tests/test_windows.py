#!/usr/bin/env python3
"""What only goes wrong on Windows. Skipped elsewhere.

Run: python -m unittest discover -s <repo>/tests -p "test_windows.py"
"""
import contextlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_apply  # noqa: E402
from test_apply import append, discard, move  # noqa: E402
import pa_common as pc  # noqa: E402
import pa_daily  # noqa: E402
import pa_schedule  # noqa: E402

SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts")


def junction(link, target):
    subprocess.run(["cmd", "/c", "mklink", "/J", link, target], check=True,
                   stdout=subprocess.DEVNULL)


class WindowsCase(test_apply.ApplyCase):
    def undo(self, run_id):
        p = subprocess.run([sys.executable, "-B", os.path.join(SCRIPTS, "pa_undo.py"), "--root",
                            self.root, run_id], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(p.returncode, 0, p.stderr)


@unittest.skipUnless(os.name == "nt", "Windows only")
class ReferenceTests(WindowsCase):
    """A move that would break something is refused however the path is written."""

    def setUp(self):
        test_apply.ApplyCase.setUp(self)
        self.entry()
        self.w("data/in.csv", "1\n")

    def held(self, rel, text, src="data/in.csv", dst="archive/in.csv"):
        self.w(rel, text)
        self.refused([move(src, dst)], rel + ":")
        os.unlink(self.path(rel))

    def test_backslash_paths_in_code(self):
        self.held("a.py", "open(r'data\\in.csv')\n")
        self.held("b.py", "open('data\\\\in.csv')\n")
        self.held("c.m", "x = load('data\\in.csv');\n")
        self.held("d.json", '{"file": "data\\\\in.csv"}\n')

    def test_batch_and_powershell(self):
        self.w("tools/go.py", "print(1)\n")
        for text in ("python tools\\go.py\n", "@python %~dp0tools\\go.py\n", "call %ROOT%\\tools\\go.py\n"):
            self.held("run.bat", text, "tools/go.py", "archive/go.py")
        self.held("run.ps1", "python $PSScriptRoot\\tools\\go.py\n", "tools/go.py", "archive/go.py")
        self.held("copy.cmd", "copy data\\in.csv out\n")
        self.held("copy.cmd", "robocopy data out\n", "data", "archive/data")

    def test_variables_and_own_folder(self):
        self.w("tools/go.py", "print(1)\n")
        go = ("tools/go.py", "archive/go.py")
        for text in ("python !ROOT!\\tools\\go.py\n", "python %DIR%tools\\go.py\n",
                     "python %PROGRAM_DIR%\\tools\\go.py\n", "python %SYSTEM_ROOT_DIR%\\tools\\go.py\n"):
            self.held("run.bat", text, *go)
        for text in ("python $env:ROOT\\tools\\go.py\n", "python ${env:ROOT}\\tools\\go.py\n",
                     "& python \"$env:ROOT\\tools\\go.py\"\n"):
            self.held("run.ps1", text, *go)
        self.held("bin/run.bat", "python %~dp0..\\tools\\go.py\n", *go)
        self.held(".claude/settings.json", json.dumps({"hooks": {"Stop": [{"hooks": [
            {"type": "command", "command": 'python "$env:CLAUDE_PROJECT_DIR\\tools\\go.py"'}]}]}}), *go)
        self.w("run.bat", "python %USERPROFILE%\\tools\\go.py\npython %SystemRoot%\\tools\\go.py\n"
                          "\"%ProgramFiles(x86)%\\tools\\go.py\"\n")      # another folder's
        self.ok([move(*go)])

    def test_a_script_that_finds_its_own_folder(self):
        for name, text in (("a.ps1", "$d = Split-Path -Parent $MyInvocation.MyCommand.Path\n"),
                           ("b.ps1", "cd (Split-Path $PSCommandPath)\n"), ("c.bat", "set F=%~f0\n"),
                           ("d.bat", "set F=%~dpn0.log\n"), ("e.bat", "cd /d %~dp0\n")):
            self.w("tools/" + name, text)
            self.refused([move("tools/" + name, "bin/" + name)], "its own location")
        self.w("tools/f.bat", "echo %~nx0\n")          # only its name
        self.ok([move("tools/f.bat", "bin/f.bat")])

    def test_letter_case_does_not_hide_a_reference(self):
        self.w("tools/go.py", "print(1)\n")
        go = ("tools/go.py", "archive/go.py")
        self.held("run.bat", "PYTHON TOOLS\\GO.PY\n", *go)
        self.held("bin/run.bat", "python %~dp0..\\Tools\\Go.py\n", *go)
        self.held("a.py", "P = 'Data/IN.csv'\n")
        self.w("notes/n.md", "`Tools/Go.py`\n")
        self.ok([move(*go)])
        self.assertEqual(self.r("notes/n.md"), "`archive/go.py`\n")

    def test_a_word_in_another_letter_case_is_not_the_folder(self):
        for name in ("api", "test"):
            self.w(name + "/x.txt", "x")
        texts = {"notes/n.md": "The `API` is public, HTTP field `Test`.\n", "notes/t.rst": "the \"Test\" button\n",
                 "a.py": "print(row, \"Test\", 'API')\n", "b.json": '{"title": "Test", "proto": "API/2 text"}\n',
                 "c.yml": "stage: \"Test\"\n", "d.sh": "echo done  # API/2\nexport P=\"API/2\"\n"}
        for rel, text in texts.items():
            self.w(rel, text)
        self.ok([move("api", "lib/api"), move("test", "lib/test")])
        for rel, text in texts.items():
            self.assertEqual(self.r(rel), text, rel)

    def test_a_folder_in_another_letter_case_is_still_found(self):
        for rel, text in (("run.bat", "cd Data\n"), ("run.bat", "cd \"DATA\"\n"), ("run.bat", "xcopy DATA out\n"),
                          ("a.py", "open('Data/in.csv')\n"), ("a.json", '{"file": "DATA/in.csv"}\n')):
            self.held(rel, text, "data", "archive/data")
        self.w("notes/n.md", "See `Data/in.csv` and [x](../DATA/).\n")
        self.ok([move("data", "archive/data")])
        self.assertEqual(self.r("notes/n.md"), "See `archive/data/in.csv` and [x](../archive/data/).\n")

    def test_a_read_only_document_is_still_rewritten(self):
        self.w("notes/n.md", "`data/in.csv`\n")
        os.chmod(self.path("notes/n.md"), stat.S_IREAD)
        self.addCleanup(os.chmod, self.path("notes/n.md"), 0o600)
        res = self.ok([move("data/in.csv", "archive/in.csv")])
        self.assertEqual(self.r("notes/n.md"), "`archive/in.csv`\n")
        self.assertFalse(os.stat(self.path("notes/n.md")).st_mode & stat.S_IWRITE)
        self.undo(res.run_id)
        self.assertEqual(self.r("notes/n.md"), "`data/in.csv`\n")
        self.assertEqual([n for n in os.listdir(self.path("notes")) if "pa-tmp" in n], [])

    def test_a_comment_in_a_batch_file_holds_nothing(self):
        self.w("run.bat", "rem python tools\\go.py\n:: tools\\go.py\n")
        self.w("tools/go.py", "print(1)\n")
        self.ok([move("tools/go.py", "archive/go.py")])

    def test_absolute_paths_in_every_spelling(self):
        full = self.path("data/in.csv")
        bash = "/" + full[0].lower() + full[2:].replace("\\", "/")
        for spelling in (full, full.replace("\\", "/"), full.replace("\\", "\\\\"), bash,
                         full[0].lower() + full[1:]):
            self.held("a.py", "P = '%s'\n" % spelling)

    def test_a_document_keeps_its_way_of_writing(self):
        self.w("notes/n.md", "See `data\\in.csv` and `data/in.csv` and [x](..\\data\\in.csv).\n")
        self.ok([move("data/in.csv", "archive/2026/in.csv")])
        self.assertEqual(self.r("notes/n.md"), "See `archive\\2026\\in.csv` and `archive/2026/in.csv` "
                                               "and [x](..\\archive\\2026\\in.csv).\n")

    def test_latex_commands_are_not_paths(self):
        self.w("fig/p.tex", "x\n")
        self.held("main.tex", "\\input{fig/p}\n", "fig/p.tex", "archive/p.tex")


@unittest.skipUnless(os.name == "nt", "Windows only")
class PathTests(WindowsCase):
    def setUp(self):
        test_apply.ApplyCase.setUp(self)
        self.entry(extra="\n<!-- pa:protected -->\n- `keep/**`\n")

    def test_plan_paths(self):
        self.assertEqual(pc.norm_rel("docs\\a.md"), "docs/a.md")
        for bad in ("..\\x", "a\\..\\..\\x", "C:x", "C:\\x", "a.md:stream", "\\\\server\\x"):
            self.assertIsNone(pc.norm_rel(bad), bad)

    def test_no_other_spelling_gets_past_a_red_line(self):
        self.w("keep/long name here.txt", "x")
        for spelling in ("keep/long name here.txt", "keep\\long name here.txt", "KEEP/LONG name here.txt",
                         "keep./long name here.txt", "keep/long name here.txt."):
            self.refused([move(spelling, "notes/x.txt")], "")
        self.assertTrue(self.exists("keep/long name here.txt"))

    def test_rules_written_with_backslashes(self):
        for glob in ("sealed\\", "sealed\\notes\\", ".\\sealed\\", "**\\a.md", "sealed\\notes\\*.md"):
            self.entry(extra="\n<!-- pa:protected -->\n- `%s`\n" % glob)
            self.w("sealed/notes/a.md", "x")
            self.refused([move("sealed/notes/a.md", "notes/a.md")], "protected")
            self.assertTrue(pc.scoped_glob_match(pc.rule_areas(self.root)["protected"], "sealed/notes/a.md"))
        self.entry(extra="\n<!-- pa:discard -->\n- `out\\*.tmp`\n")
        self.w("out/a.tmp", "x")
        self.ok([discard("out/a.tmp")])

    def test_device_names(self):
        self.w("a.txt", "x")
        for name in ("CON", "aux.md", "com1", "nul.tar.gz"):
            self.refused([move("a.txt", "notes/" + name)], "device name")
        self.ok([move("a.txt", "notes/console.txt")])

    def test_a_file_in_use_is_put_back(self):
        self.w("a.txt", "1")
        self.w("notes/b.txt", "2")
        before = self.project_snap()
        with open(self.path("notes/b.txt")):    # open without delete sharing, as most programs do
            res = self.apply([move("a.txt", "notes/a.txt"), move("notes/b.txt", "archive/b.txt")])
        self.assertEqual(res.code, 3)
        self.assertEqual(self.project_snap(), before)

    def test_round_trip(self):
        self.w("报告 终稿.txt", "x\r\ny\r\n")
        self.w("notes/n.md", "`报告 终稿.txt`\r\n")
        before = self.project_snap()
        res = self.ok([move("报告 终稿.txt", "archive/报告.txt"), append("STATUS.md", "x")]
                      if self.exists("STATUS.md") else [move("报告 终稿.txt", "archive/报告.txt")])
        self.assertEqual(self.r("notes/n.md"), "`archive/报告.txt`\r\n")
        self.undo(res.run_id)
        self.assertEqual(self.project_snap(), before)


@unittest.skipUnless(os.name == "nt", "Windows only")
class JunctionTests(test_apply.ApplyCase):
    """A junction is a link: never entered, never emptied, its target not moved."""

    def setUp(self):
        test_apply.ApplyCase.setUp(self)
        self.entry(extra="\n<!-- pa:discard -->\n- `cache/`\n")
        self.outside = os.path.join(self.tmp, "outside")
        os.makedirs(self.outside)
        with open(os.path.join(self.outside, "precious.txt"), "w") as f:
            f.write("x")

    def test_not_entered(self):
        junction(self.path("link"), self.outside)
        got = {e.rel: e.kind for e in pc.iter_entries(self.root, dirs=True)}
        self.assertEqual(got.get("link"), "symlink")
        self.assertNotIn("link/precious.txt", got)
        self.refused([move("link/precious.txt", "notes/p.txt")], "goes through")

    def test_target_stays(self):
        self.w("real/a.txt", "x")
        junction(self.path("link"), self.path("real"))
        self.refused([move("real", "archive/real")], "link")

    def test_pruning_never_reaches_through(self):
        self.w("cache/x.bin", "x")
        junction(self.path("cache/j"), self.outside)
        self.ok([discard("cache")])
        trash = os.path.join(self.sd, "trash")
        for name in os.listdir(trash):
            pc.rm_tree(os.path.join(trash, name))
        self.assertEqual(os.listdir(trash), [])
        self.assertTrue(os.path.exists(os.path.join(self.outside, "precious.txt")))


@unittest.skipUnless(os.name == "nt", "Windows only")
class ProcessTests(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_lock(self):
        self.assertTrue(pc.acquire_lock(self.tmp))
        self.assertFalse(pc.acquire_lock(self.tmp))         # asking does not end the owner
        self.assertTrue(pc._pid_alive(os.getpid()))
        child = subprocess.Popen([sys.executable, "-c", ""])
        child.wait()
        self.assertFalse(pc._pid_alive(child.pid))
        self.assertTrue(pc.release_lock(self.tmp))

    def test_one_winner_takes_a_stale_lock(self):
        lock = os.path.join(str(pc.ensure_state(self.tmp)), pc.LOCK_NAME)
        code = ("import sys, time; sys.path.insert(0, %r); import pa_common as pc; "
                "got = pc.acquire_lock(%r); print(int(got), flush=True); time.sleep(3)" % (SCRIPTS, self.tmp))
        for _ in range(4):
            os.makedirs(lock)
            pc.atomic_write_json(os.path.join(lock, "owner.json"), {"pid": 1, "host": "x", "started": 0})
            procs = [subprocess.Popen([sys.executable, "-B", "-c", code], stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE) for _ in range(6)]
            outs = [p.communicate() for p in procs]
            self.assertEqual(sorted(o.strip() for o, _ in outs), [b"0"] * 5 + [b"1"], outs)
            shutil.rmtree(lock)

    def test_a_program_lying_in_the_project_is_not_run(self):
        with open(os.path.join(self.tmp, "planner-x.cmd"), "w") as f:
            f.write("@echo from the project\n")
        old, path = os.getcwd(), os.environ["PATH"]
        os.chdir(self.tmp)
        os.environ["PATH"] = os.pathsep.join([".", "", path])
        try:
            with self.assertRaises(pa_daily.CommandMissing):
                pa_daily.run_process(["planner-x"], cwd=self.tmp)
        finally:
            os.chdir(old)
            os.environ["PATH"] = path

    def test_read_only_files_are_removed(self):
        p = os.path.join(self.tmp, "d", "x")
        os.makedirs(os.path.dirname(p))
        open(p, "w").close()
        os.chmod(p, stat.S_IREAD)
        pc.rm_tree(os.path.dirname(p))
        self.assertEqual(os.listdir(self.tmp), [])

    def test_split_command(self):
        self.assertEqual(pc.split_command('C:\\a\\b.exe -p "x y" \'C:\\c d\' ""'),
                         ["C:\\a\\b.exe", "-p", "x y", "C:\\c d", ""])
        self.assertEqual(pc._as_cmd("C:\\T\\claude.exe -p", "planner_cmd", "c", False),
                         ["C:\\T\\claude.exe", "-p"])

    def test_a_cmd_planner_gets_its_arguments(self):
        with open(os.path.join(self.tmp, "fake.cmd"), "w") as f:
            f.write('@"%s" -c "import sys, json; print(json.dumps(sys.argv[1:]))" %%*\n' % sys.executable)
        old = os.environ["PATH"]
        os.environ["PATH"] = self.tmp + os.pathsep + old
        try:
            args = pc.DEFAULT_CONFIG["planner_cmd"][1:]
            code, out, err = pa_daily.run_process(["fake"] + args, stdin_text="", timeout=60)
        finally:
            os.environ["PATH"] = old
        self.assertEqual((code, json.loads(out)), (0, args), err)

    def test_a_timeout_ends_the_whole_tree(self):
        flag = os.path.join(self.tmp, "flag")
        inner = "import time; time.sleep(6); open(%r, 'w').close()" % flag
        outer = "import subprocess, sys; subprocess.run([sys.executable, '-c', %r])" % inner
        with self.assertRaises(pa_daily.CommandTimeout):
            pa_daily.run_process([sys.executable, "-c", outer], timeout=2, group=True)
        import time
        time.sleep(6)
        self.assertFalse(os.path.exists(flag))

    def test_nightly_says_no(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = pa_schedule.main(["install", "--root", self.tmp, "--when", "nightly"])
        self.assertIn("use --when open", err.getvalue())
        self.assertEqual(code, 2)
        self.assertEqual(os.listdir(self.tmp), [])

    def test_output_is_utf8_in_any_console(self):
        env = {k: v for k, v in os.environ.items() if k not in ("PYTHONUTF8", "PYTHONIOENCODING")}
        p = subprocess.run([sys.executable, "-B", os.path.join(SCRIPTS, "pa_report.py"), "--root",
                            os.path.join(self.tmp, "没有 😀")], env=env, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE)
        self.assertIn("没有 😀", p.stderr.decode("utf-8"))


if __name__ == "__main__":
    unittest.main()
