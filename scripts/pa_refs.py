"""What a move would break in code and configuration without any quoted path
naming it: a bare file name in a shell script or config file, a module import,
a script that finds its files from its own location. Used by ``pa_apply.Mover``.

Every function returns a 1-based line number, or None. Nothing is executed."""

import os
import re

import pa_common as pc

PY_EXTS = (".py", ".pyw", ".pyi")
JS_EXTS = (".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts", ".vue", ".svelte")
_JS_TRY = JS_EXTS + (".json", ".css", ".scss")
SHELL_EXTS = (".sh", ".bash", ".zsh", ".fish", ".ps1", ".bat", ".cmd", ".mk")
SHELL_NAMES = ("makefile", "gnumakefile", "justfile", "dockerfile", "containerfile", "procfile")
CONFIG_EXTS = (".yml", ".yaml", ".toml", ".ini", ".cfg", ".conf", ".service", ".plist", ".properties",
               ".cmake")
LATEX_EXTS = (".tex", ".sty", ".cls", ".ltx")

_CUT_RE = re.compile(r"[\s\"'`(){}\[\],;|&<>=]+|:(?=\s|$)")
_VALUE_RE = re.compile(r"^\s*(?:-\s+)?([\w.-]+)\s*[:=]\s*[\"']?([^\"'#]+?)[\"']?\s*(?:#.*)?$")
_PROSE_KEY_RE = re.compile(r"^\s*(?:-\s+)?[\"']?(?:description|title|summary|message|msg|name|note|comment|help|"
                           r"label|about|text)s?[\"']?\s*[:=]", re.I)
_JSON_CMD_RE = re.compile(r"\"([^\"]+)\"\s*:\s*\"((?:[^\"\\]|\\.)*)\"")
_CMAKE_DIR_RE = re.compile(r"^\s*(?:add_subdirectory|include_directories|target_include_directories|install|file)\s*\(",
                           re.I)
_HEREDOC_RE = re.compile(r"^\s*(?:cat|tee|echo|read)\b.*<<-?\s*[\"']?(\w+)")
_PATH_KEY_RE = re.compile(r"^build$|path|dir|folder|root|source|src|input|output|file|context|workdir|volume", re.I)
_FILE_CMD_RE = re.compile(r"(?:^\s*(?:-\s+)?|[;&|(`]\s*|\b(?:then|do|else|RUN|run:)\s+)(?:@|sudo\s+)?"
                          r"(?:COPY|ADD|cp|mv|rm|ls|cat|tar|zip|rsync|scp|find|du|chmod|cd|pushd"
                          + (r"|(?i:copy|xcopy|robocopy|move|del|type|dir|md|rd|start|call|"
                             r"(?:Copy|Move|Remove)-Item|Get-(?:ChildItem|Content)|(?:Set|Push)-Location)"
                             if pc.WINDOWS else "") + r")\s")
_MATLAB_CMD_RE = re.compile(r"^\s*(?:load|run|open|type|delete|edit|publish)\s+([^\s;,%(=]+)")
_TEX_ARG_RE = re.compile(r"\\[A-Za-z@]+\*?\s*(?:\[[^\]]*\]\s*)*\{([^{}]+)\}(?:\s*\{([^{}]+)\})?")
_PY_LEAD = r"^\s*(?:(?:try|else|finally)\s*:|(?:if|except|with)\b[^:]*:)?\s*"
_PY_IMPORT_RE = re.compile(_PY_LEAD + r"import\s+(.+)$")
_PY_FROM_RE = re.compile(_PY_LEAD + r"from\s+(\.*)([\w.]*)\s+import\s+(.+)$")
_JS_FROM_RE = re.compile(r"(?:\bfrom|\bimport|\brequire\s*\(|\bimport\s*\()\s*[\"'](\.{1,2}(?:/[^\"']*)?)[\"']")
_SELF_RE = re.compile(r"__file__|__dirname|__filename|import\.meta\.(?:url|dirname|filename)|\bmfilename\b"
                      r"|BASH_SOURCE|dirname\s+(?:--\s+)?[\"']?\$\{?0|\$PSScriptRoot|%~dp0|\$\{0:[ah]"
                      + (r"|(?i:\$\{?PSScriptRoot|\$PSCommandPath|\$MyInvocation\.MyCommand\.(?:Path|Definition|Source)"
                         r"|%~\w*[dpf]\w*0)" if pc.WINDOWS else ""))
_UP_RE = re.compile(r"(?<![\w.])\.\.(?![\w.])")


def _ext(rel):
    return os.path.splitext(rel)[1].lower()


def _is_shell(rel):
    name = rel.rsplit("/", 1)[-1].lower()
    return (_ext(rel) in SHELL_EXTS or name in SHELL_NAMES or name.startswith("dockerfile.")
            or rel.startswith((".husky/", ".githooks/", ".git/hooks/")))


def _is_config(rel):
    return _ext(rel) in CONFIG_EXTS or rel.rsplit("/", 1)[-1].lower() == "cmakelists.txt"


def _lines(text):
    return enumerate(re.split(r"\r\n|\r|\n", text), 1)


def _parent(rel):
    return rel.rpartition("/")[0]


def _bare_words(line):
    line = re.sub(r"(?:^|\s)#(?!!).*$", "", line)
    line = re.sub(r"\b(?:echo|printf)\b[^>|;&<$`]*", "", line)      # printed, not opened
    line = re.sub(r"\s(?:-m|--message|--exclude)[ =](?:\"[^\"]*\"|'[^']*'|\S+)", " ", line)
    return [w for w in _CUT_RE.split(line) if w]


def named_bare(mv, text, rel):
    """A shell script, config file, LaTeX or MATLAB file outside the moved item
    names it without quotes: ``cat d.csv``, ``data: d.csv``, ``COPY src /app``."""
    shell, config, ext = _is_shell(rel), _is_config(rel), _ext(rel)
    if ext == ".json":
        return _json_command(mv, text, rel)
    if not (shell or config or ext == ".m" or ext in LATEX_EXTS):
        return None
    here = _parent(rel)
    heredoc = None

    def hit(word):
        word = word.rstrip("/") if mv.is_dir else word
        if not word or word.startswith(("/", "~", "$", "-")) or "://" in word:
            return False
        return any(c is not None and mv.tail(c) == [] and mv.exists(c)
                   for c in (pc.join_rel(here, word), pc.join_rel("", word)))

    for n, line in _lines(text):
        if shell or config:
            line = pc.command_line(line)
        if shell:
            if heredoc:                     # text a script prints
                heredoc = None if line.strip() == heredoc else heredoc
                continue
            m = _HEREDOC_RE.match(line)
            heredoc = m.group(1) if m else None
        if not mv.has(line, mv.names):
            if not (ext in LATEX_EXTS and mv.has(line, [os.path.splitext(x)[0] for x in mv.names])):
                continue
        if re.match(r"\s*(?:#(?!!)|//|;|%|::|rem\s)", line, re.I) or (config and _PROSE_KEY_RE.match(line)):
            continue
        if ext in LATEX_EXTS:
            if not mv.is_dir and any(hit(g.strip()) for m in _TEX_ARG_RE.finditer(line)
                                     for g in m.groups() if g):
                return n
        elif ext == ".m":
            m = _MATLAB_CMD_RE.match(line)
            if m and not mv.is_dir and (hit(m.group(1)) or hit(m.group(1) + ".mat")):
                return n
        elif mv.is_dir:
            m = _VALUE_RE.match(line)
            if m and config and _PATH_KEY_RE.search(m.group(1)) and hit(m.group(2).strip()):
                return n
            if (_FILE_CMD_RE.search(line) or (config and _CMAKE_DIR_RE.match(line))) and any(
                    hit(w) for w in _bare_words(line)):
                return n
        elif "." in mv.base[1:] or shell:
            if "." not in mv.base[1:] and not _FILE_CMD_RE.search(line):
                continue            # an extensionless name is a common word
            if any(hit(w) for w in _bare_words(line)):
                return n
            m = _VALUE_RE.match(line)
            if m and hit(m.group(2).strip()):       # a value with spaces
                return n
    return None


def _json_command(mv, text, rel):
    """A script of package.json, or a value under ``command``."""
    whole = rel.rsplit("/", 1)[-1].lower() in ("package.json", "composer.json")
    for n, line in _lines(text):
        if not mv.has(line, mv.names):
            continue
        for m in _JSON_CMD_RE.finditer(line):
            key, value = m.group(1), m.group(2).replace('\\"', '"')
            if (whole and " " in value and not _PROSE_KEY_RE.match(key + ":")) or key in ("command", "cmd", "run"):
                if named_bare(mv, value, _parent(rel) + "/x.sh" if _parent(rel) else "x.sh"):
                    return n
    return None


def only_a_word(line, start, end):
    """The quoted text at ``start:end`` is a key (``"data": 1``) or a subscript
    (``row["data"]``), so it does not name the folder of that name."""
    after = line[end + 1:].lstrip()
    before = line[:max(0, start - 1)].rstrip()
    return after.startswith(":") or (after.startswith("]") and bool(re.search(r"[\w)\]]\[$", before)))


# ------------------------------------------------------------------ imports

def _py_statements(text):
    """(line number, import statement): brackets and backslashes joined, ``;`` split."""
    held, start = "", 0
    for n, line in _lines(text):
        if held:
            held += " " + line.split("#")[0].strip()
        elif re.search(r"\bimport\b", line):
            held, start = line.split("#")[0].rstrip(), n
        else:
            continue
        if held.endswith("\\"):
            held = held[:-1]
            continue
        if held.count("(") > held.count(")") and len(held) < 20000:
            continue
        for part in held.split(";"):
            yield start, part
        held = ""


def _has_py(mv, rel):
    return mv.world.kind(rel) == "dir" and any(x.endswith(".py") for x in mv.world.listdir(rel))


def _py_module(mv, base, dotted):
    """Path of the deepest module or package ``dotted`` names under ``base``."""
    found, at = None, base
    for part in [p for p in dotted.split(".") if p]:
        at = pc.join_rel(at, part)
        if at is None:
            break
        if mv.world.kind(at + ".py") == "file":
            return at + ".py"
        if not _has_py(mv, at) and mv.world.kind(at) != "dir":
            break
        if _has_py(mv, at):
            found = at
    return found


def _py_targets(mv, rel, line):
    """(module path, folder the import is resolved from) for each project
    module an import line names."""
    here, wanted = _parent(rel), []
    m = _PY_FROM_RE.match(line)
    if m:
        names = [w.split()[0] for w in re.sub(r"[()]", " ", m.group(3)).split(",") if w.split()]
        if m.group(1):
            base = here
            for _ in range(len(m.group(1)) - 1):
                base = _parent(base)
            bases = [base]
        else:
            bases = [here, ""]
        mods = [m.group(2) + ("." if m.group(2) else "") + x for x in names if x != "*"] + [m.group(2)]
    else:
        m = _PY_IMPORT_RE.match(line)
        if not m:
            return []
        bases = [here, ""]
        mods = [w.split()[0] for w in m.group(1).split("#")[0].split(",") if w.split()]
    for mod in mods:
        for base in bases:
            hit = _py_module(mv, base, mod) if mod else None
            if hit and hit != rel:
                wanted.append((hit, base))
                break
    return wanted


def _js_target(mv, rel, spec):
    base = pc.join_rel(_parent(rel), spec)
    if base is None:
        return None
    if base and mv.world.kind(base) == "file":
        return base
    stem, ext = os.path.splitext(base)
    tries = [base + e for e in _JS_TRY] + [(base + "/" if base else "") + "index" + e for e in _JS_TRY]
    if ext in (".js", ".mjs", ".cjs", ".jsx"):       # TypeScript imports name the output
        tries += [stem + e for e in (".ts", ".tsx", ".mts", ".cts")]
    for t in tries:
        if mv.world.kind(t) == "file":
            return t
    return None


def imports(mv, text, rel):
    """An import that resolves now and would not after the move, whether the
    importing file, the imported one, or both move."""
    ext, new_here, here = _ext(rel), _parent(mv.map(rel)), _parent(rel)

    def rel_of(path, folder):
        return os.path.relpath("/" + path, "/" + folder)

    if ext in PY_EXTS:
        for n, line in _py_statements(text):
            for target, base in _py_targets(mv, rel, line):
                if base == here:
                    broken = rel_of(mv.map(target), new_here) != rel_of(target, here)
                else:
                    # from the root (or, relative, a parent package): run from there still
                    broken = mv.map(target) != target if not base else (
                        rel_of(mv.map(target), new_here) != rel_of(target, here))
                if broken:
                    return n
    elif ext in JS_EXTS:
        for n, line in _lines(text):
            if re.match(r"\s*(?://|\*)", line):
                continue
            for m in _JS_FROM_RE.finditer(line):
                target = _js_target(mv, rel, m.group(1))
                if target and rel_of(mv.map(target), new_here) != rel_of(target, here):
                    return n
    return None


# ----------------------------------------------------- finds its own location

def self_located(mv, text, rel):
    """The moved file ``rel`` works out paths from its own location. Alone in
    another folder it finds other files there; inside a moved folder only a
    line that climbs out of that folder matters."""
    if _parent(mv.map(rel)) == _parent(rel) or not _SELF_RE.search(text):
        return None
    inside = len(rel.split("/")) - mv.depth       # 1 = directly in the moved folder
    known = {}                                   # variable -> folders above the file's own
    for n, line in _lines(text):
        if re.match(r"\s*(?:#(?!!)|//|\*|%|::)", line):
            continue
        line = re.sub(r"(?:getLogger|basename|print)\s*\(\s*__file__\s*\)", "", line)
        here = _SELF_RE.search(line)
        if here and not mv.is_dir:
            return n
        used = [known[v] for v in re.findall(r"[A-Za-z_]\w*", line) if v in known] if known else []
        if not here and not used:
            continue
        ups = (len(_UP_RE.findall(line)) + len(re.findall(r"\.parent\b|\b(?:dirname|fileparts)(?:\s*\(|\s+[\"'$-])", line))
               + sum(int(x) + 1 for x in re.findall(r"\.parents\[(\d+)\]", line)))
        if pc.WINDOWS:
            ups += len(re.findall(r"\bSplit-Path\b(?!.*-Leaf)", line, re.I))
        # __file__ and $0 are the file; __dirname and its like are its folder already
        ups += max(used) if used else (0 if re.search(
            r"__dirname|PSScriptRoot|%~dp0|\$\{0:[ah]", line, re.I if pc.WINDOWS else 0) or ("import.meta" in line and "dirname(" not in line) else -1)
        if ups >= inside:
            return n
        m = re.match(r"\s*(?:export\s+|local\s+|const\s+|let\s+|var\s+|\$)?([A-Za-z_]\w*)\s*=(?!=)", line)
        if m:
            # what is joined on goes back down: HERE / "data" / name
            down = sum(len([p for p in re.split(r"[\\/]", a or b) if p.strip(".")])
                       for a, b in re.findall(r"\"([^\"]*)\"|'([^']*)'", line)
                       if re.match(r"[\w .*{}%/\\-]+$", a or b))
            known[m.group(1)] = ups - down - len(re.findall(r"\s/\s*[A-Za-z_]", line))
    return None
