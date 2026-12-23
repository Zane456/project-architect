"""Moves that would break code or configuration without a quoted path naming it."""
import os
import time
import unittest

import test_apply as ta
from test_apply import move


class RefsCase(ta.ApplyCase):
    pass


class BareNames(RefsCase):
    def test_refused_where_a_script_or_config_names_the_file_without_quotes(self):
        for i, (name, text) in enumerate([
                ("run.sh", "#!/bin/sh\ncat d.csv\n"), ("in.sh", "sort < d.csv\n"), ("v.sh", "DATA=d.csv\n"),
                ("c.yml", "data: d.csv\n"), ("l.yaml", "files:\n  - d.csv\n"), ("a.ini", "[x]\ndata=d.csv\n"),
                ("Makefile", "out: d.csv\n\tcp d.csv out\n"), ("Dockerfile", "FROM x\nCOPY d.csv /app/\n"),
                ("CMakeLists.txt", "configure_file(d.csv out.csv)\n"), ("Procfile", "web: serve d.csv\n"),
                ("p.m", "load d.csv\n"), ("t.tex", "\\csvreader{d.csv}{}{}\n")]):
            with self.subTest(name):
                self.w("d.csv", "1\n")
                f = "case%d/%s" % (i, name)
                self.w(f, text)
                self.refused([move("d.csv", "data/d.csv")], "runs or names it by path")
                os.remove(self.path(f))

    def test_a_folder_named_as_a_path(self):
        self.w("inputs/a.csv", "1\n")
        for name, text in [("Dockerfile", "COPY inputs /app\n"), ("c.yml", "data_dir: inputs\n"),
                           ("s.sh", "cp -r inputs /tmp/x\n")]:
            with self.subTest(name):
                self.w(name, text)
                self.refused([move("inputs", "data/inputs")], "runs or names it by path")
                os.remove(self.path(name))

    def test_words_that_are_not_paths_do_not_stop_a_move(self):
        self.w("d.csv", "1\n")
        self.w("notes/a.txt", "x")
        self.w("run.sh", "# reads d.csv\necho d.csv is gone\ncat other-d.csv my.d.csv\n")
        self.w("c.yml", "title: notes\nurl: https://x.org/d.csv\nx: 1  # d.csv\n")
        self.w("log.csv", "d.csv,1\n")
        self.ok([move("d.csv", "data/d.csv"), move("notes", "docs/notes")])


class Imports(RefsCase):
    def test_python_script_and_the_module_beside_it(self):
        self.w("main.py", "import os\nimport util\n")
        self.w("util.py", "x = 1\n")
        self.refused([move("main.py", "sc/main.py")], "main.py:2 imports")
        self.refused([move("util.py", "lib/util.py")], "main.py:2 imports")
        self.refused([move("util.py", "helpers.py")], "main.py:2 imports")

    def test_python_packages(self):
        self.w("pkg/__init__.py", "")
        self.w("pkg/a.py", "from .b import f\nfrom . import b\n")
        self.w("pkg/b.py", "def f(): pass\n")
        self.w("tests/test_a.py", "from pkg.a import f\n")
        self.refused([move("pkg/b.py", "pkg/sub/b.py")], "imports")
        self.refused([move("pkg", "src/pkg")], "tests/test_a.py:1 imports")
        self.ok([move("tests", "checks")])

    def test_python_standard_library_names_and_prose(self):
        self.w("json/readme.md", "x")
        self.w("main.py", "import json\n# import util\n")
        self.w("util.py", "")
        self.ok([move("json", "docs/json"), move("util.py", "lib/util.py")])

    def test_javascript_without_an_extension(self):
        self.w("app/main.js", "const u = require('./util')\n")
        self.w("app/util.js", "")
        self.w("lib/index.ts", "")
        self.w("app/x.ts", "import y from \"../lib\"\nexport * from './util'\n")
        self.refused([move("app/util.js", "lib/util.js")], "imports")
        self.refused([move("app/main.js", "main.js")], "imports")
        self.refused([move("lib/index.ts", "lib/main.ts")], "imports")

    def test_a_folder_whose_files_import_each_other_moves(self):
        self.w("tool/main.py", "import util\n")
        self.w("tool/util.py", "")
        self.w("web/a.js", "import './b'\n")
        self.w("web/b.js", "")
        self.ok([move("tool", "tools/tool"), move("web", "site/web")])


class OwnLocation(RefsCase):
    CASES = [("a.py", "import os\np = os.path.join(os.path.dirname(__file__), 'd.csv')\n"),
             ("b.py", "from pathlib import Path\np = Path(__file__).parent / 'd.csv'\n"),
             ("c.sh", "cat \"$(dirname \"$0\")/d.csv\"\n"), ("e.js", "read(__dirname + '/d.csv')\n")]

    def test_alone_it_stays(self):
        for name, text in self.CASES:
            with self.subTest(name):
                self.w(name, text)
                self.refused([move(name, "sc/" + name)], "from its own location")

    def test_renamed_in_place_or_put_in_the_archive_it_goes(self):
        self.entry("\n<!-- pa:archive -->\n- `archive`\n")
        self.w("b.py", self.CASES[1][1])
        self.w("old.py", self.CASES[1][1])
        self.ok([move("b.py", "read_data.py"), move("old.py", "archive/old.py")])

    def test_a_folder_goes_unless_a_line_climbs_out_of_it(self):
        self.w("tool/b.py", self.CASES[1][1])
        self.w("tool/d.csv", "1")
        self.ok([move("tool", "tools/tool")])
        self.w("up/b.py", "from pathlib import Path\np = Path(__file__).parent.parent / 'd.csv'\n")
        self.refused([move("up", "deep/er/up")], "from its own location")

    def test_a_climb_through_a_variable(self):
        for text in ["H = Path(__file__).resolve().parent\nR = H.parent.parent\n",
                     "H = os.path.dirname(__file__)\nc = os.path.join(H, '..', '..', 'c')\n"]:
            self.w("a/tools/r.py", text)
            self.refused([move("a", "z/a")], "r.py:2 finds other files")
        self.w("a/tools/r.py", "H = Path(__file__).resolve().parent\nR = H.parent / 'x'\n")
        self.ok([move("a", "z/a")])

    def test_going_down_and_back_up_stays_inside(self):
        self.w("t/a.py", "led = os.path.join(os.path.dirname(__file__), 'x.log')\nos.makedirs(os.path.dirname(led))\n")
        self.w("t/b.py", "S = Path(__file__).parent\nt = S / name\nt.parent.mkdir()\n")
        self.w("t/c.mjs", "const d = path.dirname(fileURLToPath(import.meta.url));\nconst o = path.join(d, 'o');\n")
        self.ok([move("t", "tools/t")])
        self.w("t/a/x.sh", 'D="$(cd "$(dirname "$0")" && pwd)"\nP="$(dirname "$(dirname "$D")")"\n')
        self.refused([move("t", "z/t")], "x.sh:2 finds")

    def test_a_logger_name_is_no_path(self):
        self.w("s.py", "log = logging.getLogger(__file__)\n")
        self.ok([move("s.py", "sc/s.py")])


class SecondReview(RefsCase):
    def each(self, src, cases, stays):
        for name, text in cases:
            with self.subTest(name + ": " + text):
                self.w(name, text)
                if stays:
                    self.refused([move(src, "zz/" + src)], "")
                else:
                    res = self.apply([move(src, "zz/" + src)], dry=True)
                    self.assertEqual(res.code, 0, res.out)
                os.remove(self.path(name))

    def test_file_named_in_a_command(self):
        self.w("data.csv", "1")
        self.each("data.csv", [
            ("r.sh", "echo $(cat data.csv)\n"), ("r.sh", 'echo "n=$(wc -l < data.csv)"\n'),
            ("r.sh", "printf '%s' `cat data.csv`\n"), ("package.json", '{"scripts": {"x": "tsx seed data.csv"}}\n'),
            ("n.ipynb", '{"source": ["pd.read_csv(\\"data.csv\\")\\n"]}\n')], True)

    def test_folder_named_in_a_command(self):
        self.w("assets/a", "1")
        self.each("assets", [
            ("r.sh", "[ -d out ] && cp -r assets out\n"), ("r.sh", "if true; then cp -r assets o; fi\n"),
            ("r.sh", "x=$(ls assets)\n"), ("Dockerfile", "RUN cp -r assets /x\n"),
            ("r.sh", "scp -r assets host:\n"), ("docker-compose.yml", "services:\n  w:\n    build: assets\n"),
            ("CMakeLists.txt", "add_subdirectory(assets)\n"),
            ("package.json", '{"scripts": {"build": "cp -r assets dist"}}\n'), ("a.py", 'D = "assets"\n')], True)

    def test_folder_whose_name_is_only_a_word(self):
        self.w("data/a", "1")
        self.each("data", [
            ("a.py", 'x = row["data"]\ny = {"data": 1}\n'), ("p.json", '{"data": {"a": 1}}\n'),
            ("package.json", '{"keywords": ["docs",\n "data"], "scripts": {"data": "jest"}}\n'),
            ("r.sh", "tar --exclude data -cf x.tar .\n"), ("c.yml", "name: data\n")], False)

    def test_file_only_mentioned(self):
        self.w("guide.md", "x")
        self.each("guide.md", [
            ("r.sh", 'git commit -m "update guide.md"\n'), ("r.sh", "cat <<EOF\nPlease read guide.md first.\nEOF\n"),
            ("c.yml", "description: see guide.md for details\n")], False)

    def test_import_layouts(self):
        self.w("pk/__init__.py", "")
        self.w("pk/m.py", "")
        self.each("pk/m.py", [
            ("a.py", "from pk import (\n    m,\n)\n"), ("a.py", "import os; import pk.m\n"),
            ("a.py", "try: import pk.m\nexcept ImportError: pass\n"), ("a.py", "import os, \\\n    pk.m\n")], True)

    def test_a_long_line_stays_fast(self):
        self.w("d/data.csv", "1")
        self.w("c.json", '{"a": "%s"}\n' % ("data.csv " * 40000))
        t = time.time()
        self.apply([move("d/data.csv", "e/data.csv")], dry=True)
        self.assertLess(time.time() - t, 8)


if __name__ == "__main__":
    unittest.main()
