"""Builders for environment files and components on disk."""

from __future__ import annotations

import copy
import os
import subprocess
from pathlib import Path
from typing import Any

import yaml

from suse_demo.model import Environment, load_environment

BASE_ENV: dict[str, Any] = {
    "aws": {"region": "us-east-2", "keypair": "test-key"},
    "state": {"backend": "local"},
    "network": {"domain": "test.demo", "admin_cidrs": ["203.0.113.4/32"]},
}


GIT = ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false"]


def git(repo: Path, *args: str) -> str:
    """Runs git in repo with a throwaway identity and no signing; returns its output."""
    return subprocess.run([*GIT, *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def script_component(name: str, stages: dict | None = None, **extra: Any) -> dict:
    """A component.yaml whose stages run run.sh unless given."""
    spec = {"name": name, "version": "1.0.0", "stages": stages or {"only": {"action": {"script": {"run": "run.sh"}}}}}
    spec.update(extra)
    return spec


class Workspace:
    def __init__(self, root: Path):
        self.root = root
        (root / "envs").mkdir()
        self.key = root / "test-key.pem"
        self.key.write_text("not a key\n")
        self.key.chmod(0o600)

    def component(self, spec: dict, files: dict[str, str] | None = None, folder: str | None = None) -> Path:
        """Writes a component folder under src/ and returns it. Script stages
        get an executable that exits 0 unless files supplies it."""
        path = self.root / "src" / (folder or spec["name"])
        path.mkdir(parents=True, exist_ok=True)
        (path / "component.yaml").write_text(yaml.safe_dump(spec, sort_keys=False))
        wanted = dict(files or {})
        for stage in list((spec.get("stages") or {}).values()) + list((spec.get("destroy") or {}).values()):
            action = stage.get("action") or {}
            if "script" in action:
                wanted.setdefault(action["script"]["run"], "#!/bin/sh\nexit 0\n")
            if "terraform" in action:
                wanted.setdefault(f"{action['terraform']['module']}/main.tf", "")
            if "ansible" in action:
                wanted.setdefault(action["ansible"]["playbook"], "- hosts: all\n  tasks: []\n")
        for rel, content in wanted.items():
            file = path / rel
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(content)
            if content.startswith("#!"):
                file.chmod(0o755)
        return path

    def env(self, components: dict, name: str = "t1", **overrides: Any) -> Path:
        """Writes envs/<name>.yaml. A component entry with a 'src' key gets
        source: path:../src/<src>."""
        raw = copy.deepcopy(BASE_ENV)
        raw["name"] = name
        raw["aws"]["private_key"] = str(self.key)
        entries = {}
        for key, entry in components.items():
            entry = dict(entry or {})
            if "src" in entry:
                entry["source"] = f"path:../src/{entry.pop('src')}"
            entries[key] = entry
        raw["components"] = entries
        for key, value in overrides.items():
            raw[key] = value
        path = self.root / "envs" / f"{name}.yaml"
        path.write_text(yaml.safe_dump(raw, sort_keys=False))
        return path

    def load(self, path: Path, check: bool = True, **kwargs: Any) -> Environment:
        return load_environment(path, check=check, **kwargs)


def executable(path: Path) -> bool:
    return os.access(path, os.X_OK)
