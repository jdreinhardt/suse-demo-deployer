"""What an Ansible playbook uses, so its stage's resume hash covers only that.

A playbook stage used to hash the whole folder its playbook is in, so editing
one role re-ran every playbook beside it. uses() reads the playbook instead
and returns the files and folders it needs:

- the playbook, and the playbooks, task files and vars files it imports or
  includes, followed recursively;
- each role it names (in roles:, include_role, import_role, or a role's
  meta/main.yml dependencies) as its whole folder, and the roles those
  roles include in turn. A role's own task files and templates are found at
  run time, so the role is the unit rather than its files;
- the folders Ansible reads by itself beside a playbook: group_vars,
  host_vars, library, module_utils, files, templates, collections and any
  *_plugins.

Hashing too much only re-runs a stage for nothing; hashing too little skips
a stage whose code changed. So whenever it cannot be sure, uses() raises
Unresolved and the stage hashes the whole folder as before: a templated role
name, a templated path outside a role, or a role or file it cannot find.
Inside a role a templated path that stays in the role, such as
"{{ ansible_os_family }}.yml", is fine: the role's folder is hashed whole.
Roles from collections (a dotted name with no local folder) are covered by
requirements.yml, which the stage hashes too.

A file read through a variable (lookup('file', some_var)) cannot be
followed. The bundled playbooks read only generated files that way, from the
work directory, which is not component code.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

AUTO_DIRS = ("group_vars", "host_vars", "library", "module_utils", "files", "templates", "collections")
PREFIXES = ("ansible.builtin.", "ansible.legacy.")
ROLE_KEYS = {"include_role", "import_role"}
TASK_KEYS = {"include_tasks", "import_tasks", "import_playbook"}
VARS_KEYS = {"include_vars"}
SRC_MODULES = {"template", "copy", "unarchive", "assemble"}
LOOKUP = re.compile(r"""lookup\(\s*['"](?:file|template)['"]\s*,\s*['"]([^'"]+)['"]""")


class Unresolved(Exception):
    """The playbook uses something uses() cannot pin down; the message says what."""


def _short(key: Any) -> str:
    key = str(key)
    for prefix in PREFIXES:
        if key.startswith(prefix):
            return key[len(prefix) :]
    return key


def _templated(value: str) -> bool:
    return "{{" in value or "{%" in value


def _load(path: Path) -> list[Any]:
    try:
        return [doc for doc in yaml.safe_load_all(path.read_text()) if doc is not None]
    except (OSError, yaml.YAMLError) as exc:
        raise Unresolved(f"{path.name} could not be read as YAML ({exc.__class__.__name__})") from exc


def _within(path: Path, folder: Path) -> bool:
    return path == folder or folder in path.parents


class _Walk:
    def __init__(self, playbook: Path):
        self.playbook = playbook.resolve()
        self.base = self.playbook.parent
        self.files: set[Path] = set()
        self.dirs: set[Path] = set()
        self.seen: set[Path] = set()

    # --- Finding things ---

    def find_file(self, value: str, where: str, near: list[Path], role: Path | None) -> Path | None:
        """The file a relative path names, searched in near; None when it
        lies inside role (hashed whole) or is templated inside role."""
        if _templated(value):
            if role is not None and not value.startswith("/") and ".." not in value:
                return None
            raise Unresolved(f"{where} names a templated path ({value})")
        for folder in near:
            candidate = (folder / value).resolve()
            if candidate.is_file() or candidate.is_dir():
                return None if role is not None and _within(candidate, role) else candidate
        raise Unresolved(f"{where}: {value} was not found")

    def find_role(self, name: str, where: str, folders: list[Path]) -> Path | None:
        """A role's folder, searched in folders, or None for a collection's role."""
        if _templated(name):
            raise Unresolved(f"{where} names a templated role ({name})")
        for folder in folders:
            candidate = (folder / name).resolve()
            if candidate.is_dir():
                return candidate
        if "." in name and "/" not in name:
            return None  # namespace.collection.role: requirements.yml covers it
        raise Unresolved(f"{where}: role {name} was not found")

    # --- Walking ---

    def add_file(self, path: Path, role: Path | None) -> None:
        if path in self.seen:
            return
        self.seen.add(path)
        if path.is_dir():
            self.dirs.add(path)
            return
        self.files.add(path)
        if path.suffix in (".yml", ".yaml"):
            self.scan(path, role)

    def add_role(self, folder: Path) -> None:
        if folder in self.seen:
            return
        self.seen.add(folder)
        self.dirs.add(folder)
        meta = folder / "meta" / "main.yml"
        if meta.is_file():
            for doc in _load(meta):
                for dep in (doc.get("dependencies") or []) if isinstance(doc, dict) else []:
                    self.role_ref(dep, f"{folder.name}/meta/main.yml", [folder.parent, *self.role_dirs(self.base)])
        for sub in ("tasks", "handlers"):
            for path in sorted((folder / sub).rglob("*.y*ml")) if (folder / sub).is_dir() else []:
                self.scan(path, folder)

    def role_ref(self, ref: Any, where: str, folders: list[Path]) -> None:
        name = ref if isinstance(ref, str) else (ref.get("role") or ref.get("name")) if isinstance(ref, dict) else None
        if not isinstance(name, str) or not name:
            raise Unresolved(f"{where} names a role in a form that is not understood")
        if (folder := self.find_role(name, where, folders)) is not None:
            self.add_role(folder)

    @staticmethod
    def role_dirs(folder: Path) -> list[Path]:
        """Where Ansible looks for a role a file in folder names: roles/ beside
        it, then folder itself."""
        return [folder / "roles", folder]

    def scan(self, path: Path, role: Path | None) -> None:
        """Follows what one YAML file (a playbook, task file or role file) uses."""
        where = str(path.relative_to(self.base)) if _within(path, self.base) else str(path)
        near = [path.parent] + ([role / "tasks", role] if role is not None else []) + [self.base]
        roles = [*self.role_dirs(path.parent), *([role.parent] if role is not None else []), *self.role_dirs(self.base)]
        if role is None:
            self.auto_dirs(path.parent)
        for doc in _load(path):
            self.node(doc, where, near, roles, role)

    def node(self, value: Any, where: str, near: list[Path], roles: list[Path], role: Path | None) -> None:
        if isinstance(value, str):
            for found in LOOKUP.findall(value):
                spots = [*(folder / sub for folder in near for sub in ("files", "templates")), *near]
                if (target := self.find_file(found, where, spots, role)) is not None:
                    self.add_file(target, role)
            return
        if isinstance(value, list):
            for item in value:
                self.node(item, where, near, roles, role)
            return
        if not isinstance(value, dict):
            return
        for raw_key, item in value.items():
            key = _short(raw_key)
            if key == "roles" and isinstance(item, list):
                for ref in item:
                    self.role_ref(ref, where, roles)
            elif key in ROLE_KEYS:
                self.role_ref(item.get("name") if isinstance(item, dict) else item, where, roles)
            elif key in TASK_KEYS:
                target = item.get("file") if isinstance(item, dict) else item
                if isinstance(target, str) and (found := self.find_file(target, where, near, role)) is not None:
                    self.add_file(found, role)
            elif key in VARS_KEYS:
                target = (item.get("file") or item.get("dir")) if isinstance(item, dict) else item
                if isinstance(target, str):
                    spots = [*near, *(folder / "vars" for folder in near)]
                    if (found := self.find_file(target, where, spots, role)) is not None:
                        self.add_file(found, role)
            elif key == "vars_files":
                for target in _flatten(item):
                    if isinstance(target, str) and (found := self.find_file(target, where, near, role)) is not None:
                        self.add_file(found, role)
            elif key in SRC_MODULES and isinstance(item, dict) and isinstance(item.get("src"), str) and _local_src(item):
                sub = "templates" if key == "template" else "files"
                spots = [*(folder / sub for folder in near), *near]
                if (found := self.find_file(item["src"], where, spots, role)) is not None:
                    self.add_file(found, role)
            else:
                self.node(item, where, near, roles, role)

    def auto_dirs(self, folder: Path) -> None:
        for sub in sorted(folder.iterdir()):
            if sub.is_dir() and (sub.name in AUTO_DIRS or sub.name.endswith("_plugins")):
                self.dirs.add(sub.resolve())


def _local_src(args: dict) -> bool:
    """Whether a copy or unarchive src is on this machine, not the target."""
    return str(args.get("remote_src", "")).lower() not in ("true", "yes", "1") and str(args.get("copy", "")).lower() not in (
        "false",
        "no",
        "0",
    )


def _flatten(value: Any) -> list[Any]:
    if isinstance(value, list):
        return [inner for item in value for inner in _flatten(item)]
    return [value]


def uses(playbook: Path) -> list[Path]:
    """The files and folders the playbook needs, in a fixed order; a folder
    stands for everything in it. Raises Unresolved when unsure."""
    walk = _Walk(playbook)
    if not walk.playbook.is_file():
        raise Unresolved(f"{playbook.name} was not found")
    walk.add_file(walk.playbook, None)
    folders = sorted(walk.dirs)
    kept = [f for f in folders if not any(other != f and other in f.parents for other in folders)]
    files = [f for f in walk.files if not any(folder in f.parents for folder in kept)]
    return sorted(kept + files)
