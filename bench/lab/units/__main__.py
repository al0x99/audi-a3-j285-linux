"""Offline SIMULATED unit network.

    python3 -m lab.units --table               units, buses, dependencies and proof level
    python3 -m lab.units --check               all scenarios, exit 1 on a failed expectation
    python3 -m lab.units --scenario faults     one JSON snapshot per command
"""
import argparse
import json
import sys

from .cluster import LEVELS, LINKS, outgoing
from .models import UNITS
from .scenarios import SCENARIOS, build, run


def table():
    rows = ["| Unit | Funzione | Bus | Dipende da | Verso il J285 originale |", "|---|---|---|---|---|"]
    for unit in UNITS:
        links = [f"{link.signal} {link.level}" + f" ({link.scope})" * bool(link.scope) for level in LEVELS for link in LINKS
                 if link.unit == unit.name and link.level == level]
        rows.append(f"| {unit.name} | {unit.title} | {', '.join(unit.buses)} | {', '.join(unit.reads) or 'nessuna'} "
                    f"| {', '.join(links) or 'OFFLINE'} |")
    return "\n".join(rows)


parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
mode = parser.add_mutually_exclusive_group(required=True)
mode.add_argument("--table", action="store_true")
mode.add_argument("--check", action="store_true")
mode.add_argument("--scenario", choices=SCENARIOS)
args = parser.parse_args()
if args.table:
    print(table())
elif args.check:
    reports = [run(name) for name in SCENARIOS]
    json.dump(reports, sys.stdout, indent=1, default=str)
    print()
    sys.exit(any(r["failures"] for r in reports))
else:
    network, commands = build(args.scenario)
    for t_ms, label, name, value in commands:
        row = network.command(t_ms, name, value)
        plan = outgoing(row)
        plan["records"] = {f"{k:03x}": v.hex() for k, v in plan["records"].items()}
        print(json.dumps(dict(row, label=label, to_cluster=plan), allow_nan=False))
