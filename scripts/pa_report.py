#!/usr/bin/env python3
"""List what the final message to the user has to say.

    python3 pa_report.py --root <project> [<run_id> ...]

Read-only. One request often takes several runs, and ``last-report.md`` holds
only the last of them. This gathers what every given run noted or refused, the
open questions, and the findings a fresh scan still has, as one numbered list.
Without run ids: open questions and findings only.

Exit codes: 0 listed, 2 bad arguments, an unknown run or an unusable scan.

Standard library only, Python 3.9+.
"""
import argparse
import os
import shlex
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import pa_apply  # noqa: E402
import pa_common as pc  # noqa: E402
import pa_undo  # noqa: E402

EXIT_OK, EXIT_BAD = 0, 2
MAX_TEXT = 600       # characters per item
MAX_NAMES = 20       # names per finding type
MAX_DETAILED = 5     # a type with at most this many findings shows their detail


# Printed after the list: the last thing read before the message is written.
LAYOUT = """\
Now write the final message. The reader saw none of the work and reads it once: about one screen, \
these parts in this order, headings in the user's language.

<one or two sentences: how the folder is now, and what the user has to do, or that it is nothing>
**Needs you** (leave out when empty)
- <file>: <what goes wrong if left>. <what you suggest>
**What changed** (at most 6 lines, no sub-lists)
- <what is different for the user: where things are now, which rule is new; not file by file>
**Chosen for you** (leave out when empty)
- <the choice>. <how to change it>
**Left as it is**
- <file>: <why> (one short line; items with the same reason share a line)
**Undo**
<the command; details of each run are in the reports folder>

Every numbered item above has its place in one of these. Say a thing once. Everyday words: no \
finding types, run counts, checksums or names of this tool's steps."""


class ReportError(Exception):
    pass


def clean(text, limit=MAX_TEXT):
    return pa_apply.one_line(pc.redact(str(text)), limit)


def read_run(sd, run_id):
    """(changes, items, undone) of one run; items: what it noted, left and refused."""
    path = pa_undo.journal_file(sd, run_id)
    if not pc.RUN_ID_RE.match(run_id) or not os.path.isfile(path):
        raise ReportError("no run %s in %s" % (run_id, sd))
    try:
        journal = pa_undo.read_journal(path)
        plan = pc.read_json(os.path.join(sd, "plans", run_id + ".json"), {})
    except (OSError, ValueError) as e:
        raise ReportError("run %s cannot be read (%s)" % (run_id, clean(e, 160)))
    if journal["undone"] is not None:
        return [], [], True
    items = []
    for o in (plan.get("observations") if isinstance(plan, dict) else None) or []:
        if isinstance(o, dict):
            note = o.get("note") or ""
            items.append(clean("%s: %s" % (o["about"], note) if o.get("about") else note))
    end = journal["end"]
    if end is None or end.get("status") == "kept":
        kept, end = end is not None, {"done": pa_undo.step_lines(journal)}
        if kept:
            items.append("run %s was cut off before it finished and kept as it was" % run_id)
        elif journal["steps"]:
            items.append("run %s was cut off before it finished: %d step(s) are on record, the "
                         "rest of its plan was not done" % (run_id, len(journal["steps"])))
    items += [clean(n) for n in end.get("left") or []]
    items += ["refused: " + clean(n) for n in end.get("refusals") or []]
    return [clean(n) for n in end.get("done") or []], items, False


def finding_lines(findings):
    groups = {}
    for f in findings:
        if isinstance(f, dict) and f.get("type") not in pa_apply.INFO_FINDINGS:
            groups.setdefault(f.get("type") or "finding", []).append(f)
    lines = []
    for kind, fs in groups.items():
        if kind == "defined-twice":        # the two texts are the finding
            parts = [clean(f.get("detail") or f.get("path")) for f in fs]
        elif len(fs) <= MAX_DETAILED:
            parts = []
            for f in fs:
                path, detail = f.get("path"), f.get("detail")
                parts.append(clean(" — ".join(str(x) for x in (path, detail) if x), 260))
        else:
            parts = list(dict.fromkeys(clean(f.get("path") or f.get("detail") or "?", 200)
                                       for f in fs))
        more = len(parts) - MAX_NAMES
        lines.append("%s (%d): %s%s" % (kind, len(fs), "; ".join(parts[:MAX_NAMES]),
                                        "; +%d more" % more if more > 0 else ""))
    return lines


def build(root, config, sd, run_ids):
    ids = sorted(set(run_ids))
    changed, noted, undone = [], [], []
    for rid in ids:
        did, items, gone = read_run(sd, rid)
        changed += did
        noted += items
        if gone:
            undone.append(rid)
    noted = list(dict.fromkeys(noted))      # a later run often repeats an earlier note
    _, known, problem = pa_apply.read_pending(sd)
    if problem:
        raise ReportError("pending.json could not be read (%s)" % problem)
    questions = [pa_apply.question_line(q, False)[2:] for q in known if pa_apply.question_open(q)]
    try:
        scan = pa_apply.check_scan(pa_apply.run_scan(root), root)
    except pa_apply.ScanError as e:
        raise ReportError(str(e))
    findings = finding_lines(scan.get("findings", []))

    lines, n = (["Changed by these runs:"] + changed) if changed else [], 0
    for title, items in (
            ("Needs the user's decision", questions),
            ("Noted, left or refused by these runs (for each, state the problem itself, not only "
             "what you did: one you worked around is still there; leave out only what a later "
             "run settled)", noted),
            ("Still open in the scan (name each one the request covers; "
             "the others may be grouped by reason)", findings)):
        lines.append("%s (%d):" % (title, len(items)))
        for item in items:
            n += 1
            lines.append("%d. %s" % (n, item))
    if undone:
        lines.append("Already undone, left out: %s" % ", ".join(undone))
    live = [r for r in reversed(ids) if r not in undone]
    if live:
        lines.append("Undo: " + pc.PYTHON + " %s --root %s %s" % (
            shlex.quote(pa_apply.UNDO_SCRIPT), shlex.quote(root), " ".join(live)))
    return ["%d item%s for the final message" % (n, "" if n == 1 else "s")] + lines + [""] + LAYOUT.split("\n")


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="pa_report.py",
        description="List what the final message must say: what the given runs noted or "
                    "refused, open questions, findings still open. Changes nothing.")
    ap.add_argument("--root", required=True, help="project folder")
    ap.add_argument("run_id", nargs="*", help="every run made for this request")
    args = ap.parse_args(argv)
    if not os.path.isdir(args.root):
        sys.stderr.write("not a directory: %s\n" % args.root)
        return EXIT_BAD
    root = os.path.abspath(args.root)
    try:
        config = pc.load_config(root)
        lines = build(root, config, str(pc.state_dir(root, config)), args.run_id)
    except (pc.ConfigError, ReportError) as e:
        sys.stderr.write("%s\n" % e)
        return EXIT_BAD
    sys.stdout.write("\n".join(lines) + "\n")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
