"""Secret references from the environment file: env:NAME, op://vault/item/field, file:path.

Values are resolved when an action needs them and are never written into
.build/, variable files or logs. A resolved value is a Secret, a str subclass,
so the code passing it on can tell it apart and keep it out of files.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import threading
from pathlib import Path

from .errors import DemoError

# Long enough to approve an unlock prompt; short enough that a run (or a TUI
# worker) does not wait for ever on one nobody sees.
OP_TIMEOUT = 120


class Secret(str):
    def __repr__(self) -> str:
        return "Secret(***)"


class SecretResolver:
    def __init__(self, refs: dict[str, str]):
        self.refs = refs
        self._cache: dict[str, Secret] = {}
        self._lock = threading.Lock()

    def get(self, name: str) -> Secret:
        with self._lock:
            if name not in self._cache:
                if name not in self.refs:
                    raise DemoError(f"secret {name!r} is not defined under secrets: in the environment file")
                self._cache[name] = Secret(self._read(name, self.refs[name]))
            return self._cache[name]

    @staticmethod
    def _read(name: str, ref: str) -> str:
        if ref.startswith("env:"):
            var = ref[4:]
            if var not in os.environ:
                raise DemoError(f"secret {name}: environment variable {var} is not set")
            return os.environ[var]
        if ref.startswith("op://"):
            if not shutil.which("op"):
                raise DemoError(f"secret {name}: {ref} needs the 1Password CLI (op), which is not installed")
            try:
                result = subprocess.run(["op", "read", "--no-newline", ref], capture_output=True, text=True, timeout=OP_TIMEOUT)
            except subprocess.TimeoutExpired:
                raise DemoError(f"secret {name}: op read gave no answer in {OP_TIMEOUT}s; is 1Password unlocked?") from None
            if result.returncode != 0:
                raise DemoError(f"secret {name}: op read failed: {result.stderr.strip()}")
            return result.stdout
        if ref.startswith("file:"):
            path = Path(ref[5:]).expanduser()
            problem = SecretResolver._file_problem(path)
            if problem:
                raise DemoError(f"secret {name}: {problem}")
            return path.read_text().rstrip("\n")
        raise DemoError(f"secret {name}: {ref!r} is not env:, op:// or file:")

    @staticmethod
    def _file_problem(path: Path) -> str | None:
        if not path.is_file():
            return f"{path} does not exist"
        if path.stat().st_mode & (stat.S_IRWXG | stat.S_IRWXO):
            return f"{path} is readable by others; chmod 600 it"
        return None

    def problems(self) -> list[str]:
        """What would stop each secret resolving, without reading 1Password."""
        found = []
        for name, ref in self.refs.items():
            if ref.startswith("env:") and ref[4:] not in os.environ:
                found.append(f"secret {name}: environment variable {ref[4:]} is not set")
            elif ref.startswith("op://") and not shutil.which("op"):
                found.append(f"secret {name}: needs the 1Password CLI (op)")
            elif ref.startswith("file:") and (p := self._file_problem(Path(ref[5:]).expanduser())):
                found.append(f"secret {name}: {p}")
        return found


def store_in_file(env_name: str, name: str, value: str) -> str:
    """Writes a secret's value to its own file, readable by the owner only,
    and returns the file: reference to put in the environment file. For anyone
    without a password manager or a shell variable to keep it in."""
    from . import paths

    folder = paths.secrets_dir() / env_name
    for level in (paths.secrets_dir().parent, paths.secrets_dir(), folder):
        level.mkdir(mode=0o700, exist_ok=True, parents=True)
        level.chmod(0o700)
    fd = os.open(folder / name, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)  # an existing file keeps its mode through O_CREAT
    with os.fdopen(fd, "w") as handle:
        handle.write(value)
    return file_ref(env_name, name)


def file_ref(env_name: str, name: str) -> str:
    """The file: reference for a value store_in_file keeps: under ~ when it can be."""
    from . import paths

    path = paths.secrets_dir() / env_name / name
    home = Path.home()
    return f"file:~/{path.relative_to(home)}" if path.is_relative_to(home) else f"file:{path}"


def contains_secret(value) -> bool:
    if isinstance(value, Secret):
        return True
    if isinstance(value, dict):
        return any(contains_secret(v) for v in value.values())
    if isinstance(value, list):
        return any(contains_secret(v) for v in value)
    return False


def redact(value):
    if isinstance(value, Secret):
        return "***"
    if isinstance(value, dict):
        return {k: redact(v) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v) for v in value]
    return value
