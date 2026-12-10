"""Moving an environment's state to another backend: `suse-demo migrate-state`.

Each Terraform stage that has state where the environment file says is
initialized there as usual, then re-initialized against the target with
`tofu init -migrate-state -force-copy`, which copies the state across. The copy
is checked (the same resources and outputs) before moving on. The
tool's own progress moves with it, and the environment file's `state:` block is
rewritten last. The old state is left where it was, as a backup.
"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

import yaml
from botocore.exceptions import ClientError

from . import aws, proc
from .actions.terraform import Terraform, forget
from .backend import Backend
from .envfile import EnvFile
from .errors import DemoError

if TYPE_CHECKING:
    from .model import ComponentConfig, Environment, Stage
    from .runner import Session


def target_state(kind: str, pairs: tuple[str, ...]) -> dict:
    config: dict[str, str] = {}
    for pair in pairs:
        key, sep, value = pair.partition("=")
        if not sep or not key:
            raise DemoError(f"--config {pair!r}: expected KEY=VALUE")
        config[key.strip()] = value.strip()
    return {"backend": kind, "config": config} if config else {"backend": kind}


def describe(state: dict) -> str:
    config = state.get("config") or {}
    detail = ", ".join(f"{k}={v}" for k, v in config.items())
    return f"{state.get('backend', 's3')}{f' ({detail})' if detail else ''}"


class Migration:
    def __init__(self, session: Session, target: dict, say: Callable[[str], None]):
        self.session = session
        self.env = session.env
        self.say = say
        self.source = session.backend
        self.target_env: Environment = dataclasses.replace(self.env, state=target)
        self.target = Backend(self.target_env)  # raises on a bad target config
        if (self.env.backend, self.env.state.get("config") or {}) == (target["backend"], target.get("config") or {}):
            raise DemoError(f"state is already in {describe(target)}")

    # --- What there is to move ---

    def terraform_stages(self) -> list[tuple[ComponentConfig, Stage]]:
        return [(config, stage) for config in self.env.components.values() for stage in config.definition.terraform_stages()]

    def _exists(self, backend: Backend, component: str, stage: str) -> bool | None:
        """Whether this backend holds state for the stage; None when it cannot tell without tofu."""
        if backend.kind == "local":
            path = backend.env.paths.local_state / component / f"{stage}.tfstate"
            return path.is_file() and path.stat().st_size > 0
        if backend.kind == "s3":
            region = backend.config.get("region", self.env.region)
            s3 = aws.session(self.env).client("s3", region_name=region)
            try:
                s3.head_object(Bucket=backend.config["bucket"], Key=backend.key(component, stage))
                return True
            except ClientError as exc:
                if aws.error_code(exc) in ("404", "NoSuchKey", "NotFound", "NoSuchBucket"):
                    return False
                raise
        return None

    def plan(self) -> list[tuple[ComponentConfig, Stage]]:
        """The stages to move. Refuses when the target already holds state for one of them."""
        moving, clashes = [], []
        for config, stage in self.terraform_stages():
            if self._exists(self.source, config.name, stage.name) is False:
                continue
            moving.append((config, stage))
            if self._exists(self.target, config.name, stage.name):
                clashes.append(f"{config.name}.{stage.name}")
        if clashes:
            raise DemoError(
                f"{describe(self.target_env.state)} already holds state for {', '.join(clashes)}; "
                "move or delete it first, so nothing is overwritten"
            )
        return moving

    # --- Moving ---

    def _pull(self, tf: Terraform) -> dict:
        result = proc.capture([_tofu(), "state", "pull"], cwd=tf.module, env=tf._tf_env())
        if result.returncode != 0:
            raise DemoError(f"cannot read state for {tf.stage.id}: {result.stderr.strip()}")
        return json.loads(result.stdout) if result.stdout.strip() else {}

    def move(self, config: ComponentConfig, stage: Stage) -> bool:
        """Copies one stage's state. False when the source has none worth copying."""
        run = self.session.stage_run(config, stage)
        tf = Terraform(run)
        forget(self.env.name, stage.id)
        tf.prepare()  # copies the module and inits it against the current backend
        before = self._pull(tf)
        if not before.get("resources") and not before.get("outputs"):
            # tofu does not copy an empty state (what a teardown leaves), and
            # there is nothing in it to keep.
            self.say(f"  {stage.id}: empty, nothing to move")
            return False

        (tf.module / "_backend.tf").write_text(self.target.tf_block())
        code = proc.run(
            [
                _tofu(),
                "init",
                "-input=false",
                "-migrate-state",
                "-force-copy",
                "-no-color",
                *self.target.init_args(config.name, stage.name),
            ],
            cwd=tf.module,
            env=tf._tf_env(),
            log=run.log,
        )
        forget(self.env.name, stage.id)
        if code != 0:
            raise DemoError(f"tofu init -migrate-state failed for {stage.id}; see {Path(run.log.name)}")
        after = self._pull(tf)
        # Resources and outputs, not lineage or serial: tofu gives the copy a
        # new lineage when it moves state between backend types.
        if (before.get("resources"), before.get("outputs")) != (after.get("resources"), after.get("outputs")):
            raise DemoError(
                f"{stage.id}: the copy in {describe(self.target_env.state)} does not match the original. The original is untouched; delete the copy before trying again"
            )
        count = len(after.get("resources") or [])
        self.say(f"  moved {stage.id} ({count} resource{'s' if count != 1 else ''})")
        return True

    def unschedule(self, ttl: dict) -> dict:
        """The TTL's pieces in AWS read the old bucket, so a teardown in AWS
        would act on the state left there: they go. Returns the record for
        the new backend, whose teardown is local when it is not s3, since a
        build in AWS cannot read state kept on a laptop."""
        from botocore.exceptions import BotoCoreError, ClientError

        from . import ttl_aws

        try:
            gone = ttl_aws.remove(self.env)
            if gone:
                self.say(f"  removed the TTL's {', '.join(gone)}; {_unschedule_note(self.env.name, self.target.kind)}")
        except (ClientError, BotoCoreError, DemoError) as exc:
            self.say(
                f"  ! the TTL's pieces in AWS could not be removed ({exc}): delete schedule {self.env.name}-ttl "
                "before it fires, or 'suse-demo sweep' its roles and project"
            )
        return ttl if self.target.kind == "s3" else {**ttl, "teardown": "local"}

    def run(self) -> int:
        stages = self.plan()
        if note := self.target.prepare():
            self.say(f"  {note}")
        moved = sum(1 for config, stage in stages if self.move(config, stage))
        # The tool's progress and env.lock go with the state. The command loaded
        # env.lock from the old backend, so the copy in .build/ is current; a
        # backend that keeps no copy of its own (local) uses that one as is.
        store = self.target.store()
        store.save(self.session.status)
        if (ttl := self.session.store.load_ttl()) is not None:
            if ttl.get("teardown") == "aws":
                ttl = self.unschedule(ttl)
            store.save_ttl(ttl)
        lock = self.env.lock
        if lock is not None and lock.path.exists():
            store.write_lock(lock.path.read_text())
        return moved


def _unschedule_note(env_name: str, target_kind: str) -> str:
    if target_kind == "s3":
        return f"'suse-demo up -e {env_name}' schedules it again from the new bucket"
    return f"teardown is now local: 'suse-demo ttl down -e {env_name}' takes it down once it has expired"


def _tofu() -> str:
    from .actions.terraform import tofu

    return tofu()


# --- The environment file ----------------------------------------------------


def rewrite_state_block(path: Path, state: dict) -> bool:
    """Sets the file's top-level `state:` block (or adds one), changing only its
    lines; comments elsewhere are kept. Returns False, leaving the file as it
    was, when the file cannot be edited safely."""
    try:
        edited = EnvFile.load(path)
        edited.set(("state",), state)
        if (yaml.safe_load(edited.text) or {}).get("state") != state:
            return False
        edited.write()
    except (DemoError, yaml.YAMLError):
        return False
    return True
