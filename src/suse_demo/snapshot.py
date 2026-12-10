"""What a teardown away from this machine runs, and the hashes that approve it.

A TTL teardown in AWS (see docs/ttl-plan.md) cannot use this machine's files
or its trust.json. So when the TTL is applied, the tool writes a snapshot of
everything the teardown will run:

  suse_demo_deployer-<version>-py3-none-any.whl
                     the tool as it runs here, bundled components included,
                     built from this install's own files and metadata
  constraints.txt    the exact versions of its dependencies installed here
  env.yaml           the environment file
  components/<name>.tar.gz
                     each component that is not bundled, as deployed
  snapshot.json      what the rest is: environment, tool, Python, and each
                     component's content hash

and keeps the sha256 of each file apart from it, where only someone allowed
to schedule the teardown can change it. The teardown checks every file
against those hashes before it uses any (verify), so it runs only content a
person approved when the TTL was set: the rule trust.json applies here, with
the approval carried by the hashes.

Archives are built the same way every time (sorted entries, no timestamps),
so an unchanged environment gives the same hashes.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import io
import json
import os
import re
import shutil
import sys
import tarfile
import zipfile
from datetime import UTC, datetime
from importlib import metadata
from pathlib import Path, PurePosixPath

from . import __version__, paths
from .actions import tree_files, tree_hash
from .errors import DemoError
from .model import Environment

DIST = "suse-demo-deployer"
CONSTRAINTS = "constraints.txt"
ENV_FILE = "env.yaml"
INFO = "snapshot.json"
UNPACKED = "unpacked"
NAME = re.compile(r"^[a-z][a-z0-9-]*$")
SHA256 = re.compile(r"^[0-9a-f]{64}$")

# The tool's own files go in as hatch_build.py packs the wheel: never local
# state, plans, tfvars with account values, or caches.
SKIP_DIRS = {".git", ".terraform", ".build", "__pycache__"}
SKIP_FILES = re.compile(r"(\.tfstate(\..*)?|\.tfplan|\.plan|terraform\.tfvars|\.auto\.tfvars(\.json)?|\.pyc|\.DS_Store)$")
# Fixed for every entry, so the archives do not change when nothing in them does.
ZIP_TIME = (1980, 1, 1, 0, 0, 0)


class SnapshotError(DemoError):
    """The snapshot is not what was approved, or cannot be used."""


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# --- Building ----------------------------------------------------------------------


def _plain_files(root: Path) -> list[Path]:
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        for name in sorted(filenames):
            if not SKIP_FILES.search(name):
                found.append(Path(dirpath) / name)
    return found


def _tool_entries() -> list[tuple[str, Path]]:
    """(path in the wheel, file) for the package and its bundled data. An
    installed wheel carries the data as suse_demo/_data; a checkout keeps it
    beside the package, so it is put where the wheel would have it."""
    package = Path(__file__).resolve().parent
    entries = [(f"suse_demo/{p.relative_to(package).as_posix()}", p) for p in _plain_files(package)]
    if not (package / "_data").is_dir():
        home = paths.home()
        for name in ("components", "catalog"):
            entries += [(f"suse_demo/_data/{p.relative_to(home).as_posix()}", p) for p in _plain_files(home / name)]
        for name in ("ansible.cfg", "requirements.yml"):
            if (home / name).is_file():
                entries.append((f"suse_demo/_data/{name}", home / name))
    return sorted(entries)


def _record_line(name: str, data: bytes) -> str:
    digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
    return f"{name},sha256={digest},{len(data)}"


def tool_wheel(dest: Path) -> Path:
    """A wheel of the tool as it runs here, so a machine without this checkout
    or install can pip install the same code, at the same version."""
    try:
        dist = metadata.distribution(DIST)
    except metadata.PackageNotFoundError:
        raise SnapshotError(f"{DIST} is not installed here, so there is no metadata to build its wheel from") from None
    version = dist.version
    info = f"suse_demo_deployer-{version}.dist-info"
    files: list[tuple[str, bytes, int]] = []
    for arcname, path in _tool_entries():
        files.append((arcname, path.read_bytes(), 0o755 if path.stat().st_mode & 0o111 else 0o644))
    wheel_meta = "Wheel-Version: 1.0\nGenerator: suse-demo snapshot\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
    files.append((f"{info}/METADATA", (dist.read_text("METADATA") or "").encode(), 0o644))
    files.append((f"{info}/WHEEL", wheel_meta.encode(), 0o644))
    if entry_points := dist.read_text("entry_points.txt"):
        files.append((f"{info}/entry_points.txt", entry_points.encode(), 0o644))
    record = "\n".join([*(_record_line(n, d) for n, d, _ in files), f"{info}/RECORD,,"]) + "\n"
    files.append((f"{info}/RECORD", record.encode(), 0o644))

    target = dest / f"suse_demo_deployer-{version.replace('-', '_')}-py3-none-any.whl"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data, mode in files:
            entry = zipfile.ZipInfo(name, ZIP_TIME)
            entry.external_attr = (0o100000 | mode) << 16
            entry.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(entry, data)
    target.write_bytes(buffer.getvalue())
    return target


def pinned_dependencies() -> list[str]:
    """name==version for every package the tool needs, as installed here. Used
    as pip constraints: a pin for a package another platform does not need is
    ignored, and one it needs that this one does not is resolved freely."""
    from packaging.requirements import Requirement
    from packaging.utils import canonicalize_name

    pins: dict[str, str] = {}
    done: set[tuple[str, frozenset[str]]] = set()
    todo: list[tuple[str, frozenset[str]]] = [(DIST, frozenset())]
    while todo:
        name, extras = todo.pop()
        key = (canonicalize_name(name), extras)
        if key in done:
            continue
        done.add(key)
        try:
            dist = metadata.distribution(name)
        except metadata.PackageNotFoundError:
            continue
        found = canonicalize_name(dist.metadata["Name"])
        if found != canonicalize_name(DIST):
            pins[found] = dist.version
        for line in dist.requires or []:
            requirement = Requirement(line)
            if requirement.marker is not None and not any(requirement.marker.evaluate({"extra": e}) for e in (extras or {""})):
                continue
            todo.append((requirement.name, frozenset(requirement.extras)))
    return [f"{name}=={version}" for name, version in sorted(pins.items())]


def component_archive(folder: Path) -> bytes:
    """A tar.gz of the files tree_hash counts, so the folder it unpacks to has
    the content hash the component was deployed with."""
    buffer = io.BytesIO()
    with (
        gzip.GzipFile(filename="", mode="wb", fileobj=buffer, mtime=0) as gz,
        tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tf,
    ):
        for path in tree_files(folder):
            data = path.read_bytes()
            entry = tarfile.TarInfo(path.relative_to(folder).as_posix())
            entry.size, entry.mtime = len(data), 0
            entry.mode = 0o755 if path.stat().st_mode & 0o111 else 0o644
            tf.addfile(entry, io.BytesIO(data))
    return buffer.getvalue()


def build(env: Environment, dest: Path, at: datetime | None = None) -> dict[str, str]:
    """Writes env's snapshot into dest, which must be empty or new. env must be
    loaded for teardown, so its components are the code that deployed. Returns
    the manifest: each file's path in the snapshot and its sha256."""
    if dest.exists() and any(dest.iterdir()):
        raise SnapshotError(f"{dest} is not empty; a snapshot is written to a fresh folder")
    dest.mkdir(parents=True, exist_ok=True)
    written: list[Path] = [tool_wheel(dest)]
    constraints = dest / CONSTRAINTS
    constraints.write_text("".join(f"{pin}\n" for pin in pinned_dependencies()))
    written.append(constraints)
    env_copy = dest / ENV_FILE
    shutil.copyfile(env.file, env_copy)
    written.append(env_copy)
    contents: dict[str, str] = {}
    for name, config in sorted(env.components.items()):
        if config.source.spec.kind == "bundled":
            continue
        archive = dest / "components" / f"{name}.tar.gz"
        archive.parent.mkdir(exist_ok=True)
        archive.write_bytes(component_archive(config.source.folder))
        written.append(archive)
        contents[name] = config.source.content_hash
    info = {
        "env": env.name,
        "tool": written[0].name,
        "version": __version__,
        "python": f"{sys.version_info.major}.{sys.version_info.minor}",
        "created": (at or datetime.now(UTC)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "components": contents,
    }
    (dest / INFO).write_text(json.dumps(info, indent=2, sort_keys=True) + "\n")
    written.append(dest / INFO)
    return {path.relative_to(dest).as_posix(): sha256(path.read_bytes()) for path in written}


# --- Checking and unpacking --------------------------------------------------------


def _safe(name: str) -> bool:
    path = PurePosixPath(name)
    return bool(name) and not path.is_absolute() and ".." not in path.parts and "\\" not in name


def verify(folder: Path, manifest: dict[str, str]) -> dict:
    """Checks every file the manifest names against its hash, and that the
    manifest names everything a teardown needs. Returns snapshot.json's
    content. Raises SnapshotError listing every problem."""
    if not isinstance(manifest, dict) or not manifest:
        raise SnapshotError("the snapshot's manifest is empty or not a mapping of file to sha256")
    problems = []
    for name, digest in sorted(manifest.items()):
        if not isinstance(name, str) or not _safe(name):
            problems.append(f"{name!r}: not a path inside the snapshot")
        elif not isinstance(digest, str) or not SHA256.match(digest):
            problems.append(f"{name}: {digest!r} is not a sha256")
        elif not (folder / name).is_file():
            problems.append(f"{name}: missing")
        elif sha256((folder / name).read_bytes()) != digest:
            problems.append(f"{name}: its content is not what was approved")
    if problems:
        raise SnapshotError("the snapshot does not match its approval:\n  " + "\n  ".join(problems))
    for required in (ENV_FILE, INFO):
        if required not in manifest:
            problems.append(f"{required}: not in the manifest")
    if problems:
        raise SnapshotError("the snapshot's manifest is incomplete:\n  " + "\n  ".join(problems))
    info = json.loads((folder / INFO).read_text())
    for needed in [info.get("tool"), CONSTRAINTS, *(f"components/{n}.tar.gz" for n in info.get("components") or {})]:
        if needed not in manifest:
            problems.append(f"{needed}: named by {INFO} but not in the manifest")
    if problems:
        raise SnapshotError("the snapshot's manifest is incomplete:\n  " + "\n  ".join(problems))
    return info


def unpack(folder: Path, info: dict) -> dict[str, Path]:
    """Unpacks each component of a verified snapshot under unpacked/, and
    checks it has the content hash it was deployed with. Returns each
    component's folder."""
    found: dict[str, Path] = {}
    for name, content in sorted((info.get("components") or {}).items()):
        if not NAME.match(name):
            raise SnapshotError(f"{INFO}: {name!r} is not a component name")
        target = folder / UNPACKED / name
        if target.exists():
            shutil.rmtree(target)
        target.mkdir(parents=True)
        try:
            with tarfile.open(folder / "components" / f"{name}.tar.gz") as tf:
                tf.extractall(target, filter="data")
        except (tarfile.TarError, OSError) as exc:
            raise SnapshotError(f"components/{name}.tar.gz cannot be unpacked safely: {exc}") from None
        if tree_hash(target) != content:
            raise SnapshotError(f"components/{name}.tar.gz does not unpack to the content {name} was deployed with")
        found[name] = target
    return found
