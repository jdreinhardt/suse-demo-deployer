"""Finds the OpenTofu binary, downloading a pinned release when there is none to use.

In order:

1. SUSE_DEMO_TOFU, a path to a binary, used as given.
2. tofu on PATH, when its version is in SUPPORTED.
3. The pinned release in the cache (~/.cache/suse-demo/tofu/<version>/tofu).
4. The pinned release downloaded from OpenTofu's GitHub releases into that
   cache, once. The zip is checked against the SHA256 recorded below, which
   ships with the tool, so a download is trusted no more than the tool
   itself: a changed file on the release host is refused, not run.

Bump PINNED and CHECKSUMS with scripts/bump_tofu.py, which takes them from the
release's SHA256SUMS after verifying OpenTofu's signature on it.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import urllib.request
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from . import paths
from .errors import DemoError
from .model import version_satisfies

# What the component modules accept (their versions.tf say >= 1.10).
SUPPORTED = ">=1.10,<2"
PINNED = "1.13.11"
CHECKSUMS = {
    "darwin_amd64": "52cb9745f7d2c0c60429afa2f775c5462345baed6888168c1df42b8ac32d873e",
    "darwin_arm64": "4566b9368d342ea4761705f2b617a05af78fac37970aa9e7b572bd5027c50449",
    "linux_amd64": "3bbd03884e96daa05e11c94ae3d785ba4506d945993c636868eb9b847e3298ba",
    "linux_arm64": "9ac9aba534832edfa9d667a818841374ec04c3355dd22d746fc3ca66a50f4c6a",
}
URL = "https://github.com/opentofu/opentofu/releases/download/v{version}/tofu_{version}_{platform}.zip"


@dataclass(frozen=True)
class Tofu:
    path: str
    version: str | None
    source: str  # SUSE_DEMO_TOFU | PATH | cache | download

    def describe(self) -> str:
        where = {"SUSE_DEMO_TOFU": "from SUSE_DEMO_TOFU", "PATH": "on PATH", "cache": "cached", "download": "downloaded"}[self.source]
        return f"OpenTofu {self.version or '(unknown version)'} {where}: {self.path}"


_lock = threading.Lock()
_found: Tofu | None = None


def platform_key() -> str | None:
    system = {"darwin": "darwin", "linux": "linux"}.get(sys.platform)
    machine = platform.machine().lower()
    arch = {"x86_64": "amd64", "amd64": "amd64", "arm64": "arm64", "aarch64": "arm64"}.get(machine)
    return f"{system}_{arch}" if system and arch else None


def cached_path(version: str = PINNED) -> Path:
    return paths.cache_dir() / "tofu" / version / "tofu"


def version_of(binary: str) -> str | None:
    """The binary's version: from `version -json`, or else the first line of `version`."""
    try:
        result = subprocess.run([binary, "version", "-json"], capture_output=True, text=True, timeout=30)
        return json.loads(result.stdout).get("terraform_version")
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    try:
        result = subprocess.run([binary, "version"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    match = re.search(r"v(\d+\.\d+\.\d+)", result.stdout)
    return match.group(1) if match else None


def find_local() -> tuple[Tofu | None, str | None]:
    """A binary that needs no download, or None with the reason the PATH one was passed over."""
    if forced := os.environ.get("SUSE_DEMO_TOFU"):
        path = Path(forced).expanduser()
        if not (path.is_file() and os.access(path, os.X_OK)):
            raise DemoError(f"SUSE_DEMO_TOFU={forced} is not an executable file")
        return Tofu(str(path), version_of(str(path)), "SUSE_DEMO_TOFU"), None
    skipped = None
    if on_path := shutil.which("tofu"):
        version = version_of(on_path)
        if version and version_satisfies(version, SUPPORTED):
            return Tofu(on_path, version, "PATH"), None
        skipped = f"tofu on PATH is {version or 'an unknown version'}, outside {SUPPORTED}"
    cached = cached_path()
    if cached.is_file() and os.access(cached, os.X_OK):
        return Tofu(str(cached), PINNED, "cache"), skipped
    return None, skipped


def _download(note: Callable[[str], None] | None) -> Tofu:
    key = platform_key()
    if key not in CHECKSUMS:
        raise DemoError(
            f"No OpenTofu build is pinned for this platform ({sys.platform} {platform.machine()}); "
            f"install OpenTofu {SUPPORTED} yourself, or point SUSE_DEMO_TOFU at a binary"
        )
    url = URL.format(version=PINNED, platform=key)
    target = cached_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    if note:
        note(f"Downloading OpenTofu {PINNED} ({key}) into {target.parent}")
    digest = hashlib.sha256()
    with tempfile.NamedTemporaryFile(dir=target.parent, suffix=".zip", delete=False) as handle:
        archive = Path(handle.name)
        try:
            with urllib.request.urlopen(url, timeout=60) as response:
                while chunk := response.read(1 << 20):
                    digest.update(chunk)
                    handle.write(chunk)
        except OSError as exc:
            archive.unlink(missing_ok=True)
            raise DemoError(f"Could not download OpenTofu from {url}: {exc}") from exc
    try:
        if digest.hexdigest() != CHECKSUMS[key]:
            raise DemoError(
                f"The OpenTofu {PINNED} download for {key} does not match the checksum this tool "
                f"ships with (got {digest.hexdigest()}); refusing to use it"
            )
        # Only the binary is taken from the zip, by name; nothing else in it is extracted.
        with zipfile.ZipFile(archive) as bundle:
            if "tofu" not in bundle.namelist():
                raise DemoError(f"The OpenTofu {PINNED} download has no tofu binary in it")
            with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as out:
                staged = Path(out.name)
                with bundle.open("tofu") as binary:
                    shutil.copyfileobj(binary, out)
        staged.chmod(0o755)
        os.replace(staged, target)  # atomic, so a parallel run sees all of it or none
    finally:
        archive.unlink(missing_ok=True)
        if "staged" in locals() and staged.exists():
            staged.unlink()
    return Tofu(str(target), PINNED, "download")


def locate(note: Callable[[str], None] | None = None) -> Tofu:
    """The binary to run, downloading the pinned release the first time one is needed."""
    global _found
    with _lock:
        if _found is None:
            found, skipped = find_local()
            if found is None:
                if skipped and note:
                    note(skipped)
                found = _download(note)
            _found = found
        return _found


def path(note: Callable[[str], None] | None = None) -> str:
    return locate(note).path
