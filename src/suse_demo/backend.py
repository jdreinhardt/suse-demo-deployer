"""State backends, and where the tool's own progress and lock live.

A backend's type has to be written in the root module's configuration, so
component modules declare none. The tool writes `_backend.tf` into each
stage's copy of the module and fills in its settings with -backend-config.
State is always keyed `<env>/<component>/<stage>`.

Beside the state, under `<env>/_demo/`, the tool keeps its own files: the
stage progress (`status.json`), the run lock (`lock`) and which code each
external component resolved to and deployed with (`env.lock`). With the s3
backend those are the authoritative copies and `.build/<env>/` holds a cache;
with any other backend they live in `.build/<env>/` only.
"""

from __future__ import annotations

import json
import os
import socket
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING

from botocore.exceptions import ClientError

from . import aws
from .errors import DemoError

if TYPE_CHECKING:
    from .model import Environment

SUPPORTED = ("s3", "local", "gcs", "azurerm")


def problems(env: Environment) -> list[str]:
    kind = env.backend
    config = env.state.get("config") or {}
    if kind not in SUPPORTED:
        return [f"state.backend: {kind!r} is not supported yet (use {', '.join(SUPPORTED)})"]
    if kind == "s3" and not config.get("bucket"):
        return ["state.config.bucket: the s3 backend needs a bucket name"]
    return []


class Backend:
    def __init__(self, env: Environment):
        self.env = env
        self.kind = env.backend
        self.config = dict(env.state.get("config") or {})
        self.scratch_root: Path | None = None
        if found := problems(env):
            raise DemoError(found[0])

    def scratch(self, root: Path) -> None:
        """Plan against empty local state under root from now on, for an
        environment whose state bucket does not exist yet: nothing of it is
        deployed, so empty state is what the bucket would hold."""
        self.kind = "local"
        self.scratch_root = root

    # --- Terraform ---

    def tf_block(self) -> str:
        return f'terraform {{\n  backend "{self.kind}" {{}}\n}}\n'

    def key(self, component: str, stage: str) -> str:
        return f"{self.env.name}/{component}/{stage}/terraform.tfstate"

    def init_args(self, component: str, stage: str) -> list[str]:
        settings: dict[str, object] = {}
        if self.kind == "s3":
            settings = {
                "region": self.config.get("region", self.env.region),
                "use_lockfile": "true",
                "encrypt": "true",
                **{k: v for k, v in self.config.items()},
                "key": self.key(component, stage),
            }
            if self.env.aws.get("profile") and "profile" not in settings:
                settings["profile"] = self.env.aws["profile"]
        elif self.kind == "local":
            path = (self.scratch_root or self.env.paths.local_state) / component / f"{stage}.tfstate"
            self.env.paths.ensure(path.parent)
            settings = {"path": str(path)}
        elif self.kind == "gcs":
            settings = {**self.config, "prefix": f"{self.env.name}/{component}/{stage}"}
        elif self.kind == "azurerm":
            settings = {**self.config, "key": self.key(component, stage)}
        args = []
        for key, value in settings.items():
            if isinstance(value, bool):
                value = "true" if value else "false"
            args.append(f"-backend-config={key}={value}")
        return args

    def prepare(self) -> str | None:
        """Creates what the backend needs before the first apply. Returns a note, if any."""
        if self.kind == "s3":
            region = self.config.get("region", self.env.region)
            if aws.ensure_bucket(self.env, self.config["bucket"], region):
                return f"created state bucket {self.config['bucket']} (versioned, private)"
        return None

    # --- The tool's progress and lock ---

    def store(self) -> StatusStore:
        if self.kind == "s3":
            return S3Store(self.env, self.config["bucket"], self.config.get("region", self.env.region))
        return LocalStore(self.env)


class SharedLock:
    """env.lock beside the status in an s3 backend; .build/<env>/env.lock is a cache of it."""

    def __init__(self, s3, bucket: str, env_name: str):
        self.s3 = s3
        self.bucket = bucket
        self.key = f"{env_name}/_demo/env.lock"

    @property
    def where(self) -> str:
        return f"s3://{self.bucket}/{self.key}"

    def read(self) -> str | None:
        """The backend's copy, or None if there is none yet (a new environment, or no bucket yet)."""
        try:
            return self.s3.get_object(Bucket=self.bucket, Key=self.key)["Body"].read().decode()
        except ClientError as exc:
            if aws.error_code(exc) in ("NoSuchKey", "NoSuchBucket", "404"):
                return None
            raise DemoError(f"could not read {self.where} ({aws.error_code(exc) or exc})") from None

    def write(self, text: str) -> None:
        self.s3.put_object(Bucket=self.bucket, Key=self.key, Body=text.encode(), ContentType="application/yaml")


def shared_lock(raw: dict) -> SharedLock | None:
    """The backend copy of env.lock for an environment file that is still being
    loaded (so from its raw settings). None when the backend keeps it in .build/."""
    state = raw.get("state") or {}
    config = state.get("config") or {}
    if state.get("backend", "s3") != "s3" or not config.get("bucket"):
        return None
    settings = raw["aws"]
    s3 = aws.boto_session(settings.get("profile"), settings["region"], raw["name"]).client(
        "s3", region_name=config.get("region", settings["region"])
    )
    return SharedLock(s3, config["bucket"], raw["name"])


def cached_ttl(path: Path) -> dict | None:
    """The TTL record in .build/<env>/ttl.json: the record itself for the local
    backend, this machine's last copy for s3."""
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return None


class StatusStore:
    """Stage progress. The authoritative copy is beside the state; .build/<env>/status.json is a cache."""

    def __init__(self, env: Environment):
        self.env = env
        # The lock this store acquired, so release() removes that one only: after
        # an unlock, another run may hold the lock, and it is not ours to delete.
        self._held: dict | None = None

    def _cache_write(self, data: dict) -> None:
        self.env.paths.ensure(self.env.paths.root)
        tmp = self.env.paths.status.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True))
        tmp.replace(self.env.paths.status)

    def _cache_read(self) -> dict | None:
        try:
            return json.loads(self.env.paths.status.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            return None

    def load(self) -> dict:
        raise NotImplementedError

    def save(self, data: dict) -> None:
        raise NotImplementedError

    # The TTL record (ttl.py) is kept apart from the status: a run rewrites
    # status.json whole each time a stage moves, which would undo a ttl extend
    # made while it runs.

    def load_ttl(self) -> dict | None:
        raise NotImplementedError

    def save_ttl(self, data: dict | None) -> None:
        """Stores the TTL record, or removes it with None."""
        raise NotImplementedError

    def _ttl_cache_write(self, data: dict | None) -> None:
        if data is None:
            self.env.paths.ttl.unlink(missing_ok=True)
            return
        self.env.paths.ensure(self.env.paths.root)
        tmp = self.env.paths.ttl.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True))
        tmp.replace(self.env.paths.ttl)

    def acquire(self, command: str) -> None:
        raise NotImplementedError

    def release(self) -> None:
        """Releases the lock acquire() took, if this run still holds it."""
        held, self._held = self._held, None
        if held is None:
            return
        try:
            current = self.holder()
        except Exception:  # noqa: BLE001 - unreadable: leave it, unlock can release it
            return
        if current is not None and current.get("run") == held["run"]:
            self._delete_lock()

    def _delete_lock(self) -> None:
        raise NotImplementedError

    def force_release(self) -> bool:
        raise NotImplementedError

    def holder(self) -> dict | None:
        """Who holds the run lock: None when nobody does, {} when it cannot be read."""
        raise NotImplementedError

    def write_lock(self, text: str) -> None:
        """Stores env.lock beside the state. Only the s3 backend keeps a copy there."""

    @staticmethod
    def _holder(command: str) -> dict:
        return {
            "host": socket.gethostname(),
            "pid": os.getpid(),
            "command": command,
            "since": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "run": uuid.uuid4().hex,
        }

    @staticmethod
    def _locked(holder: dict) -> DemoError:
        if not holder.get("command"):
            return DemoError(
                "environment is locked, and its lock cannot be read to say by what. If no run is going, release it with 'suse-demo unlock'."
            )
        return DemoError(f"environment is locked by {describe_holder(holder)}. If that run is gone, release it with 'suse-demo unlock'.")


class LocalStore(StatusStore):
    def load(self) -> dict:
        return self._cache_read() or {}

    def save(self, data: dict) -> None:
        self._cache_write(data)

    def load_ttl(self) -> dict | None:
        return cached_ttl(self.env.paths.ttl)

    def save_ttl(self, data: dict | None) -> None:
        self._ttl_cache_write(data)

    def acquire(self, command: str) -> None:
        lock = self.env.paths.lock
        self.env.paths.ensure(lock.parent)
        for _ in range(2):
            try:
                fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                try:
                    holder = json.loads(lock.read_text())
                except (OSError, json.JSONDecodeError):
                    holder = {}
                if holder.get("host") == socket.gethostname() and not _alive(holder.get("pid", 0)):
                    lock.unlink(missing_ok=True)  # left by a run that died
                    continue
                raise self._locked(holder) from None
            holder = self._holder(command)
            with os.fdopen(fd, "w") as handle:
                json.dump(holder, handle)
            self._held = holder
            return

    def _delete_lock(self) -> None:
        self.env.paths.lock.unlink(missing_ok=True)

    def force_release(self) -> bool:
        existed = self.env.paths.lock.exists()
        self._delete_lock()
        return existed

    def holder(self) -> dict | None:
        try:
            text = self.env.paths.lock.read_text()
        except FileNotFoundError:
            return None
        except OSError:
            return {}
        return _parse_holder(text)


class S3Store(StatusStore):
    def __init__(self, env: Environment, bucket: str, region: str):
        super().__init__(env)
        self.bucket = bucket
        self.s3 = aws.session(env).client("s3", region_name=region)
        self.status_key = f"{env.name}/_demo/status.json"
        self.ttl_key = f"{env.name}/_demo/ttl.json"
        self.lock_key = f"{env.name}/_demo/lock"
        self.shared_lock = SharedLock(self.s3, bucket, env.name)

    def load(self) -> dict:
        try:
            body = self.s3.get_object(Bucket=self.bucket, Key=self.status_key)["Body"].read()
            data = json.loads(body)
        except ClientError as exc:
            if aws.error_code(exc) not in ("NoSuchKey", "NoSuchBucket", "404"):
                raise
            data = {}
        self._cache_write(data)
        return data

    def save(self, data: dict) -> None:
        self.s3.put_object(
            Bucket=self.bucket,
            Key=self.status_key,
            Body=json.dumps(data, indent=2, sort_keys=True).encode(),
            ContentType="application/json",
        )
        self._cache_write(data)

    def load_ttl(self) -> dict | None:
        try:
            data = json.loads(self.s3.get_object(Bucket=self.bucket, Key=self.ttl_key)["Body"].read())
        except ClientError as exc:
            if aws.error_code(exc) not in ("NoSuchKey", "NoSuchBucket", "404"):
                raise
            data = None
        self._ttl_cache_write(data)
        return data

    def save_ttl(self, data: dict | None) -> None:
        if data is None:
            self.s3.delete_object(Bucket=self.bucket, Key=self.ttl_key)
        else:
            body = json.dumps(data, indent=2, sort_keys=True).encode()
            self.s3.put_object(Bucket=self.bucket, Key=self.ttl_key, Body=body, ContentType="application/json")
        self._ttl_cache_write(data)

    def acquire(self, command: str) -> None:
        holder = self._holder(command)
        try:
            self.s3.put_object(Bucket=self.bucket, Key=self.lock_key, Body=json.dumps(holder).encode(), IfNoneMatch="*")
        except ClientError as exc:
            if aws.error_code(exc) not in ("PreconditionFailed", "ConditionalRequestConflict"):
                raise
            try:
                holder = json.loads(self.s3.get_object(Bucket=self.bucket, Key=self.lock_key)["Body"].read())
            except (ClientError, json.JSONDecodeError):
                holder = {}
            raise self._locked(holder) from None
        self._held = holder

    def _delete_lock(self) -> None:
        self.s3.delete_object(Bucket=self.bucket, Key=self.lock_key)

    def force_release(self) -> bool:
        try:
            self.s3.head_object(Bucket=self.bucket, Key=self.lock_key)
        except ClientError:
            return False
        self._delete_lock()
        return True

    def holder(self) -> dict | None:
        try:
            body = self.s3.get_object(Bucket=self.bucket, Key=self.lock_key)["Body"].read()
        except ClientError as exc:
            if aws.error_code(exc) in ("NoSuchKey", "NoSuchBucket", "404"):
                return None
            raise
        return _parse_holder(body)

    def write_lock(self, text: str) -> None:
        self.shared_lock.write(text)


def _parse_holder(text: str | bytes) -> dict:
    try:
        holder = json.loads(text)
    except json.JSONDecodeError:
        return {}
    return holder if isinstance(holder, dict) else {}


def describe_holder(holder: dict) -> str:
    """'up' on host (pid 123) since 2026-12-09T10:00:00+0000."""
    return f"'{holder.get('command')}' on {holder.get('host')} (pid {holder.get('pid')}) since {holder.get('since')}"


def run_alive(holder: dict) -> bool | None:
    """Whether the run holding a lock is still going. Known only on the host it
    runs on; None elsewhere, or when the lock cannot be read."""
    if not holder or holder.get("host") != socket.gethostname():
        return None
    try:
        return _alive(int(holder.get("pid") or 0))
    except (TypeError, ValueError):
        return None


def _alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def stage_state_path(env: Environment, component: str, stage: str) -> Path:
    return env.paths.local_state / component / f"{stage}.tfstate"
