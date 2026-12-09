"""The ansible action: ansible-playbook with generated inventories and extra vars.

Inventories arrive as YAML text (a Terraform output) and are written to the
component's work directory. extra_vars go into a 0600 file that is deleted
when the run ends, because they may carry secrets. demo_work_dir is always
set: roles write credentials there and read generated files from it.

Collections come from the tool's requirements.yml, installed once into
~/.cache/suse-demo/collections. A component may ship its own requirements.yml
beside component.yaml; those are installed into
~/.cache/suse-demo/collections/<hash of that file> and come first on that
component's playbook runs, so two components can pin different versions.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import yaml

from .. import paths, proc
from ..errors import DemoError
from . import StageRun, tree_hash, write_private

_collections_checked = False
_collections_lock = threading.Lock()
_component_locks: dict[str, threading.Lock] = {}


def _bin(name: str) -> str:
    sibling = Path(sys.executable).parent / name
    if sibling.exists():
        return str(sibling)
    found = shutil.which(name)
    if not found:
        raise DemoError(f"{name} is not installed; it comes with ansible-core")
    return found


def collections_path() -> Path:
    return paths.cache_dir() / "collections"


def ensure_collections(base_env: dict[str, str], log) -> None:
    """Installs the collections the playbooks use into the tool's cache, once."""
    global _collections_checked
    with _collections_lock:
        if _collections_checked:
            return
        requirements = paths.collections_requirements()
        wanted = {c["name"] for c in (yaml.safe_load(requirements.read_text()) or {}).get("collections", [])}
        env = dict(base_env, ANSIBLE_COLLECTIONS_PATH=_collections_env(base_env))
        listed = subprocess.run(
            [_bin("ansible-galaxy"), "collection", "list", "--format", "json"], env=env, capture_output=True, text=True
        )
        have: set[str] = set()
        if listed.returncode == 0 and listed.stdout.strip():
            for found in json.loads(listed.stdout).values():
                have.update(found)
        if not wanted <= have:
            code = proc.run(
                [_bin("ansible-galaxy"), "collection", "install", "-r", str(requirements), "-p", str(collections_path())],
                cwd=paths.home(),
                env=env,
                log=log,
            )
            if code != 0:
                raise DemoError("could not install the Ansible collections in requirements.yml")
        _collections_checked = True


def component_collections(requirements: Path, base_env: dict[str, str], log) -> Path:
    """Installs a component's own requirements.yml, once per content, and returns the
    folder to put first on its playbooks' collections path."""
    text = requirements.read_bytes()
    final = collections_path() / hashlib.sha256(text).hexdigest()[:16]
    with _collections_lock:
        lock = _component_locks.setdefault(final.name, threading.Lock())
    with lock:
        if (final / ".complete").is_file():
            return final
        # Into a fresh folder, renamed into place when complete, so a run that
        # dies half way (or another demo process) never sees a partial install.
        tmp = collections_path() / f".tmp-{final.name}-{os.getpid()}"
        shutil.rmtree(tmp, ignore_errors=True)
        tmp.mkdir(parents=True)
        (tmp / "requirements.yml").write_bytes(text)
        # Only the new folder on the path, so it gets every dependency itself
        # rather than relying on what happens to be installed elsewhere.
        env = dict(base_env, ANSIBLE_COLLECTIONS_PATH=str(tmp))
        code = proc.run(
            [_bin("ansible-galaxy"), "collection", "install", "-r", str(tmp / "requirements.yml"), "-p", str(tmp)],
            cwd=tmp,
            env=env,
            log=log,
        )
        if code != 0:
            shutil.rmtree(tmp, ignore_errors=True)
            raise DemoError(f"could not install the Ansible collections in {requirements}")
        (tmp / ".complete").write_text("")
        try:
            tmp.rename(final)
        except OSError:
            shutil.rmtree(tmp, ignore_errors=True)  # another process installed it first
            if not (final / ".complete").is_file():
                raise
        return final


def _collections_env(base_env: dict[str, str], first: Path | None = None) -> str:
    parts = ([str(first)] if first else []) + [str(collections_path())]
    if existing := base_env.get("ANSIBLE_COLLECTIONS_PATH"):
        parts.append(existing)
    parts += [str(Path.home() / ".ansible" / "collections"), "/usr/share/ansible/collections"]
    return ":".join(parts)


def content_hash(run: StageRun) -> str:
    """The playbook's folder, plus the component's requirements.yml when it has one,
    so a changed collection version runs the stage again."""
    folder = tree_hash((run.component_dir / run.stage.spec["playbook"]).parent)
    requirements = run.config.definition.requirements
    if requirements is None:
        return folder
    return hashlib.sha256(folder.encode() + requirements.read_bytes()).hexdigest()


def run_playbook(run: StageRun, spec: dict) -> None:
    work = run.work_dir
    inventories = spec.get("inventory") or []
    if isinstance(inventories, str):
        inventories = [inventories]

    args = [_bin("ansible-playbook"), "-v"]
    for index, inventory in enumerate(inventories):
        if inventory is None or not str(inventory).strip():
            raise DemoError(f"{run.stage.id}: inventory {index + 1} is empty")
        path = work / f"inventory-{run.stage.name}-{index + 1}.yml"
        write_private(path, str(inventory))
        args += ["-i", str(path)]

    for name, content in (spec.get("files") or {}).items():
        if content is None:
            raise DemoError(f"{run.stage.id}: file {name} has no content")
        text = str(content)
        write_private(work / name, text if text.endswith("\n") else text + "\n")

    extra = {k: v for k, v in (spec.get("extra_vars") or {}).items() if v is not None}
    extra.setdefault("demo_work_dir", str(work))
    extra_file = work / f".extra-vars-{run.stage.name}.json"
    write_private(extra_file, json.dumps(extra, default=str))
    args += ["-e", f"@{extra_file}"]

    key = Path(run.env.aws["private_key"]).expanduser()
    args += ["--private-key", str(key)]
    if limit := spec.get("limit"):
        args += ["--limit", str(limit)]
    args.append(str(run.component_dir / spec["playbook"]))

    environ = run.base_env()
    environ.update(
        {
            "ANSIBLE_CONFIG": str(paths.ansible_cfg()),
            "ANSIBLE_NOCOLOR": "1",
            "ANSIBLE_RETRY_FILES_ENABLED": "0",
            "PYTHONUNBUFFERED": "1",
        }
    )
    ensure_collections(environ, run.log)
    own = None
    if (requirements := run.config.definition.requirements) is not None:
        own = component_collections(requirements, environ, run.log)
    environ["ANSIBLE_COLLECTIONS_PATH"] = _collections_env(environ, own)
    try:
        code = proc.run(args, cwd=run.component_dir, env=environ, log=run.log, echo=run.echo)
    finally:
        extra_file.unlink(missing_ok=True)
    if code != 0:
        raise DemoError(f"ansible-playbook {spec['playbook']} failed (exit {code})")
