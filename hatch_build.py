"""Packs the bundled components into the wheel as suse_demo/_data.

Only files git tracks, or would track (new and not ignored), are taken. The
component folders also hold local, gitignored files - terraform.tfvars with
real account values, state, plans - and those must never ship. Outside a git checkout (building from an sdist,
which hatch already filters by .gitignore) every file under the data folders
is taken.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from hatchling.builders.hooks.plugin.interface import BuildHookInterface

DATA = ["components", "catalog", "ansible.cfg", "requirements.yml"]
TARGET = "suse_demo/_data"
# Never packed, even when git tracks them or there is no git to ask.
NEVER = (".terraform", ".build", "__pycache__")
NEVER_SUFFIXES = (".tfstate", ".tfstate.backup", ".tfplan", ".plan", ".pyc")


def _tracked(root: Path) -> list[str] | None:
    try:
        result = subprocess.run(
            # Tracked, and new files not yet added: a file written but not
            # committed still ships, while anything .gitignore covers never does.
            ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", *DATA],
            cwd=root,
            capture_output=True,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    return [p for p in result.stdout.decode().split("\0") if p]


def _walked(root: Path) -> list[str]:
    files = []
    for name in DATA:
        path = root / name
        if path.is_file():
            files.append(name)
        elif path.is_dir():
            files.extend(str(p.relative_to(root)) for p in path.rglob("*") if p.is_file())
    return files


def _keep(relative: str) -> bool:
    parts = Path(relative).parts
    return not any(part in NEVER for part in parts) and not relative.endswith(NEVER_SUFFIXES)


class CustomBuildHook(BuildHookInterface):
    def initialize(self, version: str, build_data: dict) -> None:
        # An editable install runs from the repository, which paths.home() finds.
        if self.target_name != "wheel" or version == "editable":
            return
        root = Path(self.root)
        files = _tracked(root)
        if files is None:
            files = _walked(root)
        files = sorted(f for f in files if _keep(f) and (root / f).is_file())
        if not any(f.startswith("components/") for f in files):
            raise RuntimeError("no components found to pack; build from the repository or its sdist")
        for relative in files:
            build_data["force_include"][str(root / relative)] = f"{TARGET}/{relative}"
