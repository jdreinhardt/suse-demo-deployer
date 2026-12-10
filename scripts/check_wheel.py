#!/usr/bin/env python3
"""Check what a built wheel bundles: the files git tracks, and nothing else.

    uv build --wheel
    scripts/check_wheel.py dist/suse_demo_deployer-*.whl

hatch_build.py packs components/, catalog/, ansible.cfg and requirements.yml
into suse_demo/_data from the files git lists, untracked but not ignored ones
included. This compares the wheel with git's tracked files, so a stray file
under components/ (a terraform.tfvars with account values, state, a plan)
fails here rather than shipping. Run it on a clean checkout, as CI does: an
untracked file that is not ignored is reported as a stray, since a commit
would not include it.

Only the standard library: runs with any python3.
"""

from __future__ import annotations

import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ["components", "catalog", "ansible.cfg", "requirements.yml"]
PREFIX = "suse_demo/_data/"
# Never in a wheel, whatever git says: local settings, state and plans.
FORBIDDEN_SUFFIXES = (".tfstate", ".tfstate.backup", ".tfplan", ".plan", ".pyc", "terraform.tfvars", ".auto.tfvars", ".auto.tfvars.json")
FORBIDDEN_PARTS = (".terraform", ".build", "__pycache__")
# Package files the tool cannot start without, beside the Python modules.
REQUIRED = ["suse_demo/cli.py", "suse_demo/tui/app.tcss"]


def tracked() -> set[str]:
    listed = subprocess.run(["git", "ls-files", "-z", "--", *DATA], cwd=ROOT, capture_output=True, check=True)
    return {p for p in listed.stdout.decode().split("\0") if p}


def problems(wheel: Path, expected: set[str]) -> list[str]:
    with zipfile.ZipFile(wheel) as zf:
        names = [n for n in zf.namelist() if not n.endswith("/")]
    bundled = {n.removeprefix(PREFIX) for n in names if n.startswith(PREFIX)}
    found = []
    found += [f"missing from the wheel: {p}" for p in sorted(expected - bundled)]
    found += [f"in the wheel but not tracked by git: {p}" for p in sorted(bundled - expected)]
    for name in names:
        if name.endswith(FORBIDDEN_SUFFIXES) or any(part in FORBIDDEN_PARTS for part in Path(name).parts):
            found.append(f"must never ship: {name}")
    found += [f"missing from the wheel: {p}" for p in REQUIRED if p not in names]
    return found


def main() -> None:
    if len(sys.argv) != 2:
        sys.exit(f"usage: {sys.argv[0]} WHEEL")
    wheel = Path(sys.argv[1])
    found = problems(wheel, tracked())
    if found:
        print(f"{wheel.name}: {len(found)} problem{'s' if len(found) != 1 else ''}", file=sys.stderr)
        for line in found:
            print(f"  {line}", file=sys.stderr)
        sys.exit(1)
    with zipfile.ZipFile(wheel) as zf:
        count = sum(1 for n in zf.namelist() if n.startswith(PREFIX) and not n.endswith("/"))
    print(f"{wheel.name}: {count} bundled files, matching git")


if __name__ == "__main__":
    main()
