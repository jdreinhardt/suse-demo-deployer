"""Where a component's files come from: bundled, `path:`, `git::` or an archive.

  (no source)                      bundled with the tool: components/<name>
  path:../my-components/my-app     a local folder, read live on every run
  git::https://host/org/repo//sub?ref=v1.2.0
                                   a git repository, a folder in it, at a ref
  file:./downloads/app-0.3.0.tar.gz
  https://example.com/app-0.3.0.zip  (sha256: required)
                                   an archive, .zip, .tar.gz or .tgz

git and archive sources are fetched once into ~/.cache/suse-demo/components and
recorded in env.lock, so later runs use exactly that copy without going to
the network, and a moved tag changes nothing until `suse-demo update`. The lock has
two sections: `resolved` (what the environment uses now) and `deployed` (what
`up` last ran, per component), which `down` uses so a teardown runs the code
that deployed.

With the s3 backend the authoritative env.lock is beside the state
(`<env>/_demo/env.lock`) and .build/<env>/env.lock is a cache of it, so every
machine resolves the same code; otherwise the copy in .build/ is the only one.
Commands that use the backend read its copy first. Changes reach the backend
only from `up` and `update`, under the environment lock.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import os
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import time
import urllib.request
import zipfile
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

from . import __version__, paths
from .actions import tree_hash
from .errors import DemoError

ARCHIVE_SUFFIXES = (".tar.gz", ".tgz", ".zip")
GIT_TIMEOUT = 300
DOWNLOAD_TIMEOUT = 120


@dataclass(frozen=True)
class SourceSpec:
    kind: str  # bundled | path | git | archive
    raw: str | None  # the source line as written; None when bundled
    location: str = ""  # a folder, a repository URL, a file or a URL
    subdir: str = ""
    ref: str | None = None
    sha256: str | None = None

    @property
    def external(self) -> bool:
        return self.kind != "bundled"

    @property
    def remote_archive(self) -> bool:
        return self.kind == "archive" and self.location.startswith(("https://", "http://"))

    def key(self) -> dict:
        """What the lock compares to decide whether the env file still names the same source."""
        return {"source": self.raw, "sha256": self.sha256}


def _split_subdir(text: str) -> tuple[str, str]:
    """('https://h/org/repo', 'sub/dir') from 'https://h/org/repo//sub/dir'."""
    scheme = text.find("://")
    start = scheme + 3 if scheme >= 0 else 0
    cut = text.find("//", start)
    if cut < 0:
        return text, ""
    return text[:cut], text[cut + 2 :].strip("/")


def _safe_subdir(subdir: str, where: str) -> str:
    if subdir and (PurePosixPath(subdir).is_absolute() or ".." in PurePosixPath(subdir).parts):
        raise DemoError(f"{where}: the folder after // must stay inside the source")
    return subdir


def parse(name: str, raw: str | None, sha256: str | None, base_dir: Path) -> SourceSpec:
    where = f"components.{name}.source"
    if sha256 is not None and not isinstance(sha256, str):
        raise DemoError(f'components.{name}.sha256: YAML read it as a number; quote it: sha256: "<64 hex digits>"')
    if sha256 is not None and not re.fullmatch(r"[0-9a-f]{64}", sha256):
        raise DemoError(f"components.{name}.sha256: expected 64 lowercase hex digits")
    if not raw:
        if sha256:
            raise DemoError(f"components.{name}.sha256: only an archive source takes a checksum")
        return SourceSpec("bundled", None)
    if raw.startswith("path:"):
        folder = (base_dir / Path(raw[5:]).expanduser()).resolve()
        return SourceSpec("path", raw, str(folder))
    if raw.startswith("git::"):
        rest = raw[5:]
        rest, _, query = rest.partition("?")
        ref = None
        for part in filter(None, query.split("&")):
            key, _, value = part.partition("=")
            if key != "ref" or not value:
                raise DemoError(f"{where}: only ?ref=<tag, branch or commit> is understood after the URL")
            ref = value
        url, subdir = _split_subdir(rest)
        if url.startswith("file://"):
            url = "file://" + str((base_dir / url[7:]).resolve()) if not url[7:].startswith("/") else url
        return SourceSpec("git", raw, url, _safe_subdir(subdir, where), ref, None)
    if raw.startswith(("file:", "https://", "http://")):
        location, subdir = _split_subdir(raw)
        if location.startswith("file:"):
            location = str((base_dir / Path(location[5:]).expanduser()).resolve())
        elif not sha256:
            raise DemoError(f"components.{name}: a remote archive needs sha256: (suse-demo component pack prints it)")
        if not location.endswith(ARCHIVE_SUFFIXES):
            raise DemoError(f"{where}: an archive must be {', '.join(ARCHIVE_SUFFIXES)}")
        return SourceSpec("archive", raw, location, _safe_subdir(subdir, where), None, sha256)
    raise DemoError(f"{where}: expected path:<folder>, git::<url>, file:<archive> or https://<archive>")


@dataclass
class Resolved:
    """A source turned into a folder holding component.yaml."""

    spec: SourceSpec
    folder: Path
    revision: str  # git commit, archive sha256, "live" for path:, "bundled"

    @cached_property
    def content_hash(self) -> str:
        return tree_hash(self.folder)

    def describe(self) -> str:
        if self.spec.kind == "bundled":
            return "bundled"
        if self.spec.kind == "git":
            return f"{self.spec.raw} at {self.revision[:12]}"
        if self.spec.kind == "archive":
            return f"{self.spec.raw} (sha256 {self.revision[:12]}…)"
        return str(self.spec.raw)

    def lock_entry(self, version: str) -> dict:
        entry = {**self.spec.key(), "revision": self.revision, "version": version, "content": self.content_hash}
        return {k: v for k, v in entry.items() if v is not None}


# --- The cache -----------------------------------------------------------------


def cache_root() -> Path:
    root = paths.cache_dir() / "components"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _component_root(base: Path, subdir: str, where: str) -> Path:
    """The folder with component.yaml: the subdir if given, the top, or a single top-level folder."""
    if subdir:
        folder = base / subdir
        if not (folder / "component.yaml").is_file():
            raise DemoError(f"{where}: no component.yaml in {subdir}/")
        return folder
    if (base / "component.yaml").is_file():
        return base
    tops = [p for p in base.iterdir() if p.is_dir() and not p.name.startswith(".")]
    if len(tops) == 1 and (tops[0] / "component.yaml").is_file():
        return tops[0]
    raise DemoError(
        f"{where}: no component.yaml at the top of the source, or in its single top-level folder; name the folder with //<folder>"
    )


def _settle(tmp: Path, final: Path) -> Path:
    """Moves a finished download into place; a copy that got there first wins."""
    try:
        tmp.rename(final)
    except OSError:
        shutil.rmtree(tmp, ignore_errors=True)
        if not final.is_dir():
            raise
    return final


# --- git -------------------------------------------------------------------------


def _git(args: list[str], cwd: Path) -> subprocess.CompletedProcess:
    environ = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    try:
        return subprocess.run(["git", *args], check=False, cwd=cwd, env=environ, capture_output=True, text=True, timeout=GIT_TIMEOUT)
    except FileNotFoundError:
        raise DemoError("git is not installed; it is needed for git:: component sources") from None
    except subprocess.TimeoutExpired:
        raise DemoError(f"git {args[0]} timed out after {GIT_TIMEOUT}s") from None


def fetch_git(spec: SourceSpec, commit: str | None, where: str) -> tuple[Path, str]:
    """(folder, commit): the repository at the locked commit, or at spec.ref resolved now."""
    if commit:
        final = cache_root() / f"git-{commit}"
        if final.is_dir():
            return final, commit
    tmp = Path(tempfile.mkdtemp(prefix=".fetch-", dir=cache_root()))
    try:
        for args in (["init", "-q"], ["remote", "add", "origin", spec.location]):
            if (r := _git(args, tmp)).returncode != 0:
                raise DemoError(f"{where}: git {args[0]} failed: {r.stderr.strip()}")
        want = commit or spec.ref or "HEAD"
        fetched = _git(["fetch", "-q", "--depth", "1", "origin", want], tmp)
        if fetched.returncode != 0:
            # Some servers refuse a shallow fetch of a bare commit; fetch it all.
            fetched = _git(["fetch", "-q", "origin"], tmp)
            if fetched.returncode != 0:
                raise DemoError(f"{where}: cannot fetch {spec.location}: {fetched.stderr.strip()}")
            target = want
        else:
            target = "FETCH_HEAD"
        checkout = _git(["checkout", "-q", "--detach", target], tmp)
        if checkout.returncode != 0:
            raise DemoError(f"{where}: {want!r} is not a tag, branch or commit in {spec.location}")
        resolved = _git(["rev-parse", "HEAD"], tmp).stdout.strip()
        if commit and resolved != commit:
            raise DemoError(f"{where}: fetched {resolved[:12]}, but env.lock records {commit[:12]}")
        shutil.rmtree(tmp / ".git")
        return _settle(tmp, cache_root() / f"git-{resolved}"), resolved
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise


# --- Archives --------------------------------------------------------------------


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _member_path(name: str, where: str) -> PurePosixPath:
    path = PurePosixPath(name.replace("\\", "/"))
    outside = path.is_absolute() or ".." in path.parts or (bool(path.parts) and ":" in path.parts[0])
    if outside:
        raise DemoError(f"{where}: the archive holds {name!r}, which would land outside its folder")
    return path


def _extract(archive: Path, dest: Path, where: str) -> None:
    """Unpacks regular files and folders only: no absolute paths, no '..', no links or devices."""
    if archive.name.endswith(".zip"):
        with zipfile.ZipFile(archive) as zf:
            for info in zf.infolist():
                path = _member_path(info.filename, where)
                mode = info.external_attr >> 16
                if stat.S_ISLNK(mode):
                    raise DemoError(f"{where}: the archive holds a symlink, {info.filename!r}; symlinks are refused")
                target = dest.joinpath(*path.parts)
                if info.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info) as src, target.open("wb") as out:
                    shutil.copyfileobj(src, out)
                if mode & 0o111:
                    target.chmod(0o755)
        return
    with tarfile.open(archive, "r:gz") as tf:
        members = tf.getmembers()
        for member in members:
            _member_path(member.name, where)
            if not (member.isfile() or member.isdir()):
                raise DemoError(f"{where}: the archive holds {member.name!r}, which is not a file or folder; links and devices are refused")
        tf.extractall(dest, members=members, filter="data")


def _download(url: str, dest: Path, where: str) -> None:
    request = urllib.request.Request(url, headers={"User-Agent": f"suse-demo/{__version__}"})
    try:
        with urllib.request.urlopen(request, timeout=DOWNLOAD_TIMEOUT) as response, dest.open("wb") as out:
            shutil.copyfileobj(response, out)
    except OSError as exc:
        raise DemoError(f"{where}: cannot download {url}: {exc}") from None


def fetch_archive(spec: SourceSpec, where: str) -> tuple[Path, str]:
    """(folder, sha256) of the unpacked archive, from the cache when it is there."""
    if spec.remote_archive:
        assert spec.sha256
        final = cache_root() / f"archive-{spec.sha256}"
        if final.is_dir():
            return final, spec.sha256
    else:
        file = Path(spec.location)
        if not file.is_file():
            raise DemoError(f"{where}: {file} does not exist")
        digest = file_sha256(file)
        if spec.sha256 and digest != spec.sha256:
            raise DemoError(f"{where}: {file} has sha256 {digest}, not the {spec.sha256} the environment file expects")
        final = cache_root() / f"archive-{digest}"
        if final.is_dir():
            return final, digest

    tmp = Path(tempfile.mkdtemp(prefix=".fetch-", dir=cache_root()))
    try:
        suffix = next(s for s in ARCHIVE_SUFFIXES if spec.location.endswith(s))
        archive = tmp / f"archive{suffix}"
        if spec.remote_archive:
            _download(spec.location, archive, where)
            digest = file_sha256(archive)
            if digest != spec.sha256:
                raise DemoError(f"{where}: the download has sha256 {digest}, not {spec.sha256}; refusing it")
        else:
            shutil.copyfile(spec.location, archive)
        unpacked = tmp / "files"
        unpacked.mkdir()
        try:
            _extract(archive, unpacked, where)
        except (zipfile.BadZipFile, tarfile.TarError, EOFError) as exc:
            raise DemoError(f"{where}: cannot unpack the archive: {exc}") from None
        archive.unlink()
        # The cache folder holds what the archive held, nothing else.
        holder = Path(tempfile.mkdtemp(prefix=".fetch-", dir=cache_root()))
        holder.rmdir()
        unpacked.rename(holder)
        shutil.rmtree(tmp)
        return _settle(holder, final), digest
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise


# --- The lock file ------------------------------------------------------------------


@dataclass
class Lock:
    path: Path
    resolved: dict[str, dict] = field(default_factory=dict)
    deployed: dict[str, dict] = field(default_factory=dict)
    changed: bool = False  # not yet written to .build/
    shared: Any = None  # backend.SharedLock, when the backend keeps the authoritative copy
    unshared: bool = False  # not yet written to the backend's copy

    @classmethod
    def load(cls, path: Path, shared: Any = None, notes: list[str] | None = None) -> Lock:
        """Reads env.lock: the backend's copy when shared is given (refreshing the
        cache in .build/ from it), else the copy in .build/."""
        try:
            local = path.read_text()
        except FileNotFoundError:
            local = None
        text, unshared = local, False
        if shared is not None:
            remote = shared.read()
            if remote is None:
                # Nothing in the backend yet: a new environment, or one deployed
                # before env.lock was kept there. The next up or update stores ours.
                unshared = local is not None
            else:
                text = remote
                if remote != local:
                    if local is not None and notes is not None:
                        if differ := _differing(_parse(local, path), _parse(remote, shared.where)):
                            notes.append(
                                f"env.lock: using the copy in {shared.where}, which differs from this machine's for "
                                f"{', '.join(differ)} (another machine ran up or update)"
                            )
                    _write(path, remote)
        raw = _parse(text, shared.where if text is not local else path) if text else {}
        return cls(path, dict(raw.get("resolved") or {}), dict(raw.get("deployed") or {}), shared=shared, unshared=unshared)

    def save(self, remote: bool = True) -> None:
        """Writes the cache in .build/ if it changed and, with remote, the backend's
        copy too. Only up and update pass remote, holding the environment lock."""
        if not (self.resolved or self.deployed):
            return
        if self.changed:
            body = {
                "tool": __version__,
                "updated": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                "resolved": self.resolved,
                "deployed": self.deployed,
            }
            header = (
                "# Written by suse-demo. 'resolved' is what this environment's external components\n"
                "# use now; 'deployed' is what 'suse-demo up' last ran, which 'suse-demo down' uses.\n"
                "# 'suse-demo update' refreshes 'resolved'. With the s3 backend this is a cache of\n"
                "# <env>/_demo/env.lock in the state bucket, which wins when they differ.\n"
            )
            _write(self.path, header + yaml.safe_dump(body, sort_keys=False))
            self.changed = False
        if remote and self.shared is not None and self.unshared:
            self.shared.write(self.path.read_text())
            self.unshared = False

    def set_resolved(self, name: str, entry: dict) -> None:
        if self.resolved.get(name) != entry:
            self.resolved[name] = entry
            self.changed = self.unshared = True

    def set_deployed(self, name: str, entry: dict) -> None:
        if self.deployed.get(name) != entry:
            self.deployed[name] = entry
            self.changed = self.unshared = True


def _parse(text: str, where: object) -> dict:
    try:
        return yaml.safe_load(text) or {}
    except yaml.YAMLError as exc:
        raise DemoError(f"{where} is not valid YAML ({exc}); delete it to resolve every source afresh") from None


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(text)
    tmp.replace(path)


def _differing(local: dict, remote: dict) -> list[str]:
    """Components whose entry is in both copies of env.lock but not the same."""
    names = set()
    for section in ("resolved", "deployed"):
        mine, theirs = local.get(section) or {}, remote.get(section) or {}
        names.update(n for n in mine.keys() & theirs.keys() if mine[n] != theirs[n])
    return sorted(names)


def _matches(spec: SourceSpec, entry: dict | None) -> bool:
    return bool(entry) and {"source": entry.get("source"), "sha256": entry.get("sha256")} == spec.key()


def resolve(name: str, spec: SourceSpec, lock: Lock, mode: str, notes: list[str], base_dir: Path) -> Resolved:
    """The folder for one component.

    mode: "use" takes the lock's resolved entry when the env file still names
    the same source, fetching and recording otherwise; "teardown" prefers the
    deployed entry; "refresh" ignores the lock and records what it finds.
    """
    where = f"components.{name}"
    entry = None
    if mode == "teardown" and lock.deployed.get(name):
        entry = lock.deployed[name]
        if not _matches(spec, entry):
            notes.append(
                f"{name}: tearing down with the source that deployed it ({entry.get('source') or 'bundled'}), not the one the file names now"
            )
            spec = parse(name, entry.get("source"), entry.get("sha256"), base_dir)
    elif mode != "refresh" and _matches(spec, lock.resolved.get(name)):
        entry = lock.resolved[name]

    if spec.kind == "bundled":
        return Resolved(spec, paths.components_dir() / name, "bundled")
    if spec.kind == "path":
        folder = Path(spec.location)
        if not (folder / "component.yaml").is_file():
            if mode == "teardown" and entry:
                raise DemoError(
                    f"{where}: deployed from {spec.raw}, which is not on this machine ({folder}); "
                    "run down where it was deployed, or put the same code there"
                )
            raise DemoError(f"{where}.source: no component.yaml in {folder}")
        resolved = Resolved(spec, folder, "live")
        if mode == "teardown" and entry and entry.get("content") not in (None, resolved.content_hash):
            notes.append(f"{name}: {spec.raw} is not the code that deployed it (its files differ); tearing down with what is there now")
        return resolved

    if spec.kind == "git":
        base, revision = fetch_git(spec, entry.get("revision") if entry else None, where)
    else:
        base, revision = fetch_archive(spec, where)
        if entry and entry.get("revision") and revision != entry["revision"] and mode == "use":
            notes.append(f"{name}: {spec.location} changed since it was recorded; using the new contents")
    return Resolved(spec, _component_root(base, spec.subdir, where), revision)


def lock_path(env_root: Path) -> Path:
    return env_root / "env.lock"


def pack(folder: Path, out_dir: Path) -> tuple[Path, str, str, str]:
    """A reproducible <name>-<version>.tar.gz of a component folder: (file, sha256, name, version)."""
    file = folder / "component.yaml"
    if not file.is_file():
        raise DemoError(f"{folder} has no component.yaml")
    raw = yaml.safe_load(file.read_text()) or {}
    name, version = raw.get("name"), raw.get("version")
    if not name or not version:
        raise DemoError(f"{file} needs name and version")
    files = _pack_files(folder)
    top = f"{name}-{version}"
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / f"{top}.tar.gz"
    buffer = io.BytesIO()
    # gzip's own header carries a timestamp and file name; mtime=0 and no name keep it stable.
    with (
        gzip.GzipFile(filename="", mode="wb", fileobj=buffer, mtime=0) as gz,
        tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tf,
    ):
        dirs = sorted({str(PurePosixPath(*p.parts[:i])) for p in files for i in range(1, len(p.parts))})
        for d in [""] + dirs:
            info = tarfile.TarInfo(f"{top}/{d}".rstrip("/"))
            info.type, info.mode, info.mtime = tarfile.DIRTYPE, 0o755, 0
            tf.addfile(info)
        for rel in files:
            path = folder / rel
            data = path.read_bytes()
            info = tarfile.TarInfo(f"{top}/{rel.as_posix()}")
            info.size, info.mtime = len(data), 0
            info.mode = 0o755 if path.stat().st_mode & 0o111 else 0o644
            tf.addfile(info, io.BytesIO(data))
    target.write_bytes(buffer.getvalue())
    return target, hashlib.sha256(buffer.getvalue()).hexdigest(), name, str(version)


_PACK_SKIP_DIRS = {".git", ".terraform", ".build", "__pycache__"}
_PACK_SKIP = re.compile(r"(\.tfstate(\..*)?|\.tfplan|terraform\.tfvars|\.auto\.tfvars(\.json)?|\.pyc|\.DS_Store)$")


def _pack_files(folder: Path) -> list[PurePosixPath]:
    """Files git tracks when the folder is in a repository, otherwise every file; never local state or links."""
    listed = subprocess.run(["git", "ls-files", "-z", "--", "."], check=False, cwd=folder, capture_output=True, text=True)
    if listed.returncode == 0 and listed.stdout:
        candidates = [PurePosixPath(p) for p in listed.stdout.split("\0") if p]
    else:
        candidates = []
        for dirpath, dirnames, filenames in os.walk(folder):
            dirnames[:] = sorted(d for d in dirnames if d not in _PACK_SKIP_DIRS)
            for name in filenames:
                candidates.append(PurePosixPath(Path(dirpath, name).relative_to(folder).as_posix()))
    result = []
    for rel in sorted(set(candidates)):
        path = folder / rel
        if any(part in _PACK_SKIP_DIRS for part in rel.parts) or _PACK_SKIP.search(rel.name):
            continue
        if path.is_symlink():
            raise DemoError(f"{rel} is a symlink; archives may not hold links")
        if path.is_file():
            result.append(rel)
    return result
