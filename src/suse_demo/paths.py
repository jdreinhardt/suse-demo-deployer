"""Where things live: the component tree the tool ships with, and the per-environment build folder."""

from __future__ import annotations

import os
from pathlib import Path

from .errors import DemoError


def _is_home(path: Path) -> bool:
    return (path / "components").is_dir() and (path / "catalog").is_dir()


def home() -> Path:
    """The folder holding the bundled components/, catalog/ and ansible.cfg.

    In order: SUSE_DEMO_HOME, for testing a component tree elsewhere; the package's
    own data (suse_demo/_data, packed into the wheel by hatch_build.py); and the
    repository the package runs from, for an editable install.
    """
    if env := os.environ.get("SUSE_DEMO_HOME"):
        return Path(env).expanduser().resolve()
    here = Path(__file__).resolve()
    if _is_home(here.parent / "_data"):
        return here.parent / "_data"
    for parent in here.parents:
        if _is_home(parent):
            return parent
    raise DemoError("Cannot find the bundled components. Reinstall the tool, or set SUSE_DEMO_HOME to a repository checkout.")


def components_dir() -> Path:
    return home() / "components"


def catalog_file() -> Path:
    return home() / "catalog" / "images.tfvars.json"


def ansible_cfg() -> Path:
    return home() / "ansible.cfg"


def collections_requirements() -> Path:
    return home() / "requirements.yml"


def _move_old(base: Path, marks: tuple[str, ...]) -> Path:
    """base/suse-demo, after moving base/demo there once if it holds one of
    marks. The tool was called `demo` before it was published; the marks keep
    it from taking over some other tool's demo/ folder."""
    path, old = base / "suse-demo", base / "demo"
    if not path.exists() and any((old / mark).exists() for mark in marks):
        try:
            old.rename(path)
        except OSError:
            pass  # a folder appeared meanwhile, or another filesystem: start afresh
    return path


def cache_dir() -> Path:
    """~/.cache/suse-demo (XDG_CACHE_HOME): OpenTofu releases, Ansible collections, fetched components."""
    path = _move_old(Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache"), ("tofu", "collections", "components"))
    path.mkdir(parents=True, exist_ok=True)
    return path


def config_dir() -> Path:
    """~/.config/suse-demo (XDG_CONFIG_HOME): component approvals and saved secrets."""
    return _move_old(Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"), ("trust.json", "secrets"))


def secrets_dir() -> Path:
    """Where the wizard keeps secret values typed into it, one file each: in
    the user's config folder, outside any repository."""
    return config_dir() / "secrets"


def build_root(env_file: Path) -> Path:
    """.build/ beside the envs/ folder, or beside the file when it is elsewhere."""
    parent = env_file.resolve().parent
    if parent.name == "envs":
        parent = parent.parent
    return parent / ".build"


class EnvPaths:
    """Every generated path for one environment, under .build/<env>/."""

    def __init__(self, env_file: Path, name: str):
        self.root = build_root(env_file) / name
        self.logs = self.root / "logs"
        self.status = self.root / "status.json"
        self.ttl = self.root / "ttl.json"
        self.estimate = self.root / "estimate.json"  # plan's last cost estimate of the whole environment
        self.lock = self.root / "lock"
        self.known_hosts = self.root / "known_hosts"  # suse-demo ssh's host keys, gone with a full down
        self.local_state = self.root / "state"

    def component(self, component: str) -> Path:
        """Writable folder for one component: inventories, credentials, generated files."""
        return self.root / component

    def stage(self, component: str, stage: str) -> Path:
        """Terraform work directory for one stage: module copy plus .terraform/."""
        return self.root / component / "_stages" / stage

    def ensure(self, path: Path, private: bool = True) -> Path:
        path.mkdir(parents=True, exist_ok=True)
        if private:
            path.chmod(0o700)
        return path
