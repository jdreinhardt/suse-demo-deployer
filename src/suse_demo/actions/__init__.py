"""The four action types. Each takes a resolved spec (references already
substituted) and a StageRun carrying the environment, log and helpers."""

from __future__ import annotations

import hashlib
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, TextIO

if TYPE_CHECKING:
    from ..backend import Backend
    from ..model import ComponentConfig, Environment, Stage


@dataclass
class StageRun:
    env: Environment
    config: ComponentConfig
    stage: Stage
    backend: Backend
    log: TextIO
    echo: Callable[[str], None] | None = None
    note: Callable[[str], None] = lambda _msg: None
    earlier_outputs: Callable[[], dict] = field(default=lambda: {})

    @property
    def component_dir(self) -> Path:
        return self.config.definition.path

    @property
    def work_dir(self) -> Path:
        return self.env.paths.ensure(self.env.paths.component(self.config.name))

    def base_env(self) -> dict[str, str]:
        """The tool's own environment plus the AWS settings from the environment file."""
        environ = dict(os.environ)
        environ["AWS_REGION"] = self.env.region
        environ["AWS_DEFAULT_REGION"] = self.env.region
        if profile := self.env.aws.get("profile"):
            environ["AWS_PROFILE"] = profile
        # Tag the stage's AWS calls in their user agent, which CloudTrail records,
        # so 'suse-demo component check-permissions' can tell which stage made each
        # call even when stages run side by side. OpenTofu's AWS provider reads
        # TF_APPEND_USER_AGENT; the AWS SDKs and CLI read AWS_SDK_UA_APP_ID and
        # write it as app/<id>. Environment and component names have no dots, so
        # demo.<env>.<component>.<stage> splits back apart (permissions.event_owner).
        app_id = f"demo.{self.env.name}.{self.stage.id}"
        tag = f"app/{app_id}"
        environ["TF_APPEND_USER_AGENT"] = f"{environ['TF_APPEND_USER_AGENT']} {tag}" if environ.get("TF_APPEND_USER_AGENT") else tag
        environ["AWS_SDK_UA_APP_ID"] = app_id
        return environ


SKIP_DIRS = {".terraform", "__pycache__", ".git"}
SKIP_SUFFIXES = (".tfstate", ".tfstate.backup", ".tfvars", ".tfvars.json", ".pyc")


def tree_files(root: Path) -> list[Path]:
    """The files under root that make up its content, in a fixed order: not
    generated or local-only ones (state, tfvars, caches)."""
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        for name in sorted(filenames):
            if name.endswith(SKIP_SUFFIXES) or name == "terraform.tfvars.example":
                continue
            found.append(Path(dirpath) / name)
    return found


def tree_hash(*roots: Path) -> str:
    """Content hash of the files under roots, ignoring generated and local-only files."""
    digest = hashlib.sha256()
    for root in roots:
        for path in tree_files(root):
            digest.update(str(path.relative_to(root)).encode())
            digest.update(path.read_bytes())
    return digest.hexdigest()


def paths_hash(base: Path, roots: list[Path]) -> str:
    """Content hash of some files and folders, each named relative to base,
    so moving a file changes it as editing one does."""
    digest = hashlib.sha256()
    base = base.resolve()
    for root in roots:
        for path in [root] if root.is_file() else tree_files(root):
            digest.update(os.path.relpath(path, base).encode() + b"\0")
            digest.update(path.read_bytes() + b"\0")
    return digest.hexdigest()


def write_private(path: Path, content: str) -> None:
    """Writes a file only its owner can read, never briefly readable by others."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(content)
    path.chmod(0o600)
