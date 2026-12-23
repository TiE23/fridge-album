#!/usr/bin/env python3
"""Validate server/households.json and print the quota shares.

Usage: python3 tools/validate_households.py [path-to-file] [pool]

Exit code 1 when there are ERRORS (deploy.sh stops there); warnings
print but do not fail. Shares come from the same households_lib the
backend uses, so what prints here is what the album will actually do:
explicit quotas kept, the rest of the pool split evenly among the
households without one, remainders to the first in file order.
"""
import json
import os
import sys

SERVER = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "server")
sys.path.insert(0, SERVER)
from households_lib import compute_shares, normalize, validate


def main() -> int:
    path = sys.argv[1] if len(sys.argv) > 1 else os.path.join(SERVER, "households.json")
    total = int(sys.argv[2]) if len(sys.argv) > 2 else 36
    try:
        data = json.load(open(path))
    except Exception as e:
        print(f"ERROR: cannot read {path}: {e}")
        return 1
    errors, warnings = validate(data, total)
    for w in warnings:
        print(f"warning: {w}")
    for e in errors:
        print(f"ERROR: {e}")
    for g in normalize(data):
        shares = compute_shares(g["households"], total)
        parts = ", ".join(f"{h['name']} {shares.get(h['name'], 0)}" for h in g["households"])
        print(f"group {g['name']}: {parts}")
    if errors:
        print(f"{len(errors)} error(s) - fix the file before deploying.")
        return 1
    print("households file OK" + (f" ({len(warnings)} warning(s))" if warnings else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
