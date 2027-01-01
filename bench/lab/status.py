#!/usr/bin/env python3
"""Check docs/status.json and render MASTER_STATUS.md from it.

  lab/status.py                 check, then write the page
  lab/status.py --check         check only, fail also when the page is stale
  lab/status.py --links         check the local links of every Markdown document
  lab/status.py set M27 PARTIAL --accelerator KVM --date 2026-12-29 \\
      --evidence .local-mmi/linux/qa/L140.json --result "..." --blocker "..."

A state change needs its own evidence. Nothing is written when a check fails.
"""
import argparse
from collections import Counter
from datetime import date
import json
from os.path import normpath
from pathlib import Path
import re
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parent.parent
SOURCE, PAGE = "docs/status.json", "MASTER_STATUS.md"
IDS = [f"M{n:02}" for n in range(1, 61)]
STATES = ("PASS", "PARTIAL", "FAIL", "NOT TESTED")
# TCG and KVM results never share a row. OFFLINE means that no machine was running.
ACCELERATORS = ("TCG", "KVM", "OFFLINE")
FIELDS = {"id", "title", "state", "accelerator", "date", "result", "evidence", "blocker"}
HEADER = """# Stato delle milestone M01–M60

Pagina generata da [status.json](docs/status.json) con [lab/status.py](lab/status.py). Non modificarla a mano. I [criteri](PROJECT_STATE.md#criteri-di-accettazione) definiscono i quattro stati. La colonna Banco separa le prove TCG dalle prove KVM. I loro numeri non si confrontano. OFFLINE indica una prova senza macchina virtuale.

"""


def local(target):
    """Drop the anchor and the line suffix from a link target."""
    return re.sub(r":\d+(?:-\d+)?$", "", unquote(target).split("#")[0])


def problems(rows, root=ROOT):
    if [row.get("id") for row in rows] != IDS:
        yield "Expected M01 to M60 once each and in order"
    for row in rows:
        name, state = row.get("id"), row.get("state")
        if row.keys() != FIELDS:
            yield f"{name}: fields differ from {sorted(FIELDS)}"
            continue
        if state not in STATES or not row["title"]:
            yield f"{name}: missing title or unknown state {state!r}"
        if (state == "PASS") == bool(row["blocker"]):
            yield f"{name}: every state except PASS needs a blocker"
        if state != "NOT TESTED" and not (row["evidence"] and row["result"]
                                          and row["accelerator"] in ACCELERATORS and row["date"]):
            yield f"{name}: {state} needs evidence, result, accelerator and date"
        if row["date"]:
            try:
                date.fromisoformat(row["date"])
            except ValueError:
                yield f"{name}: invalid date {row['date']!r}"
        for item in row["evidence"]:
            path = Path(normpath(root / local(item)))
            if not path.is_relative_to(root) or not path.exists():
                yield f"{name}: missing evidence {item}"


def render(rows):
    count = Counter(row["state"] for row in rows)
    lines = [" · ".join(f"**{state}** {count[state]}" for state in STATES), "",
             "| ID | Capacità | Stato | Banco | Data | Esito e limiti | Prove | Cosa manca |",
             "|---|---|---|---|---|---|---|---|"]
    for row in rows:
        links = ", ".join(f"[{Path(local(p)).name}]({p})" for p in row["evidence"])
        cells = (f'<a id="{row["id"].lower()}"></a>{row["id"]}', row["title"], row["state"], row["accelerator"],
                 row["date"], row["result"], links, row["blocker"])
        lines.append("| " + " | ".join((c or "—").replace("|", "\\|") for c in cells) + " |")
    return HEADER + "\n".join(lines) + "\n"


def broken_links(root=ROOT):
    for page in sorted([*root.glob("*.md"), *root.glob("docs/**/*.md")]):
        text = re.sub(r"```.*?```|~~~.*?~~~", "", page.read_text(), flags=re.S)
        for match in re.finditer(r"\]\(([^)\s]+)\)|^\[[^\]]+\]:\s*(\S+)", text, re.M):
            target = match[1] or match[2]
            if not re.match(r"\w+:|#", target) and not (page.parent / local(target)).exists():
                yield f"{page.relative_to(root)}: missing {target}"


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--links", action="store_true")
    change = parser.add_subparsers(dest="command").add_parser("set", allow_abbrev=False)
    change.add_argument("id", choices=IDS, metavar="Mxx")
    change.add_argument("state", choices=STATES)
    change.add_argument("--evidence", nargs="+", required=True, help="Paths from the repository root")
    change.add_argument("--accelerator", choices=ACCELERATORS, required=True)
    change.add_argument("--date", required=True, help="Day of the evidence, Europe/Rome")
    change.add_argument("--result", required=True)
    change.add_argument("--blocker")
    args = parser.parse_args()

    rows = json.loads((ROOT / SOURCE).read_text())
    if args.command:
        rows[IDS.index(args.id)].update({k: getattr(args, k) for k in FIELDS - {"title"}})
    failures = list(problems(rows))
    if args.links:
        failures += broken_links()
    if args.check and not failures and (ROOT / PAGE).read_text() != render(rows):
        failures.append(f"{PAGE} is stale, run lab/status.py")
    if failures:
        absent = [name for name in (".local-mmi", "source", "tools") if not (ROOT / name).exists()]
        if absent:
            failures.append(f"Outside Git and absent here: {', '.join(absent)}. Use the bench or a restored copy")
        raise SystemExit("\n".join(failures))
    if not (args.check or args.links):
        (ROOT / SOURCE).write_text(json.dumps(rows, ensure_ascii=False, indent=1) + "\n")
        (ROOT / PAGE).write_text(render(rows))
    print(" · ".join(f"{state} {n}" for state, n in Counter(r["state"] for r in rows).items()))


if __name__ == "__main__":
    main()
