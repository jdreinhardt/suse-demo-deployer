"""Which external components may run: `suse-demo trust`.

External components run code on this machine (scripts, playbooks, Terraform
providers), so each must be approved before `up`, `plan` or `down` runs it.
A git or archive source is approved by content hash: a new commit or archive
needs approval again. A `path:` source is approved by folder, since its
content changes with every edit while it is being developed. Bundled
components ship with the tool and need none.

Approvals live in ~/.config/suse-demo/trust.json (XDG_CONFIG_HOME), shared by
every environment on the machine.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import TYPE_CHECKING

from . import paths

if TYPE_CHECKING:
    from .model import ComponentConfig, Environment


def store_path() -> Path:
    return paths.config_dir() / "trust.json"


def _load() -> dict:
    try:
        return json.loads(store_path().read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _key(config: ComponentConfig) -> str:
    source = config.source
    if source.spec.kind == "path":
        return f"path:{source.folder}"
    return f"content:{source.content_hash}"


def is_trusted(config: ComponentConfig) -> bool:
    if not config.source.spec.external:
        return True
    return _key(config) in _load()


def untrusted(env: Environment, names: list[str] | None = None) -> list[ComponentConfig]:
    chosen = names or [n for n, c in env.components.items() if c.enabled]
    return [env.components[n] for n in chosen if n in env.components and not is_trusted(env.components[n])]


def approve(config: ComponentConfig) -> None:
    data = _load()
    data[_key(config)] = {
        "name": config.definition.name,
        "version": config.definition.version,
        "source": config.source.spec.raw,
        "revision": config.source.revision,
        "approved": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
    path = store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True))
    tmp.replace(path)


def summary(config: ComponentConfig) -> list[str]:
    """What a reviewer should know before approving: where it is, what it runs."""
    definition = config.definition
    lines = [
        f"{definition.name} {definition.version}: {definition.description}".rstrip(": "),
        f"  source:  {config.source.describe()}",
        f"  files:   {config.source.folder}",
    ]
    for stage in list(definition.stages.values()) + list(definition.teardown.values()):
        what = {"terraform": "module", "ansible": "playbook", "script": "run"}.get(stage.kind)
        target = stage.spec.get(what, "") if what else ""
        lines.append(f"  {'destroy' if stage.teardown else 'stage'} {stage.name}: {stage.kind} {target}".rstrip())
    if definition.collections:
        lines.append(f"  installs Ansible collections ({definition.requirements.name}): {collections_text(definition.collections)}")
    return lines


def collections_text(collections: list[dict]) -> str:
    return ", ".join(f"{c['name']} {c.get('version') or '(any version)'}" for c in collections)
