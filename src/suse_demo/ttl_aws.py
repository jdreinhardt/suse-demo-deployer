"""The AWS side of a TTL with teardown: aws.

At expiry, a one-off EventBridge schedule starts a CodeBuild build, which
installs the tool from the environment's snapshot (snapshot.py) and runs
`suse-demo ttl teardown`. Every piece is the environment's own, named after
it and tagged demo:env, so environments share nothing and sweep finds what is
left:

- <env>-ttl-teardown: the role the build runs as. Its policy holds exactly
  the actions the environment's components and the tool need
  (permissions.needed), as a policy written for the environment would.
- <env>-ttl-scheduler: the role the schedule starts the build with, allowed
  that one call on that one project.
- <env>-ttl: the CodeBuild project. Its buildspec checks the wheel and the
  constraints against the hashes before it installs anything; the tool
  checks the rest.
- <env>-ttl: the schedule, in the default group, at the expiry. Its input
  holds the snapshot's hashes, which are the approval: the build runs only
  what they match. AWS deletes it once it has fired.
- In the state bucket, under <env>/_demo/ttl/: the snapshot, its manifest,
  and the build's logs.
- With ttl.notify, the webhook's pieces and the warning's schedule
  (ttl_notify.py).

A build cannot delete the role it runs as, so a teardown in AWS leaves the
roles, the project and the files in the bucket behind. They cost nothing,
and ttl show says so: 'suse-demo down' removes them all, 'suse-demo sweep'
the roles and the project.
"""

from __future__ import annotations

import json
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import yaml
from botocore.exceptions import ClientError

from . import permissions, ttl_notify
from .aws import error_code, session
from .errors import DemoError

if TYPE_CHECKING:
    import boto3

    from .model import Environment

# CodeBuild's Amazon Linux 2023 image, and the Pythons it offers.
IMAGE = "aws/codebuild/amazonlinux-x86_64-standard:5.0"
PYTHONS = ("3.11", "3.12", "3.13")
TIMEOUT_MINUTES = 240  # the slowest teardown (EKS, Harvester) with time to spare
INLINE_POLICY_LIMIT = 10240  # IAM's cap on a role's inline policies, without whitespace
POLICY_NAME = "suse-demo-ttl"
MANIFEST_ENV = "SUSE_DEMO_TTL_MANIFEST"
# A role just created takes a few seconds to be usable by CodeBuild and the
# Scheduler, which refuse it until then.
PROPAGATION_WAIT = 90
PROPAGATION_POLL = 5


@dataclass(frozen=True)
class Names:
    teardown_role: str
    scheduler_role: str
    project: str
    schedule: str
    bucket: str
    prefix: str  # <env>/_demo/ttl/

    @property
    def snapshot_prefix(self) -> str:
        return f"{self.prefix}snapshot/"

    @property
    def manifest_key(self) -> str:
        return f"{self.prefix}manifest.json"

    @property
    def logs(self) -> str:
        """Where CodeBuild writes each build's log, as <build id>.gz."""
        return f"{self.bucket}/{self.prefix}logs"


def names(env: Environment) -> Names:
    if env.backend != "s3":
        raise DemoError(f"{env.name}: teardown: aws needs the s3 state backend")
    return Names(
        teardown_role=f"{env.name}-ttl-teardown",
        scheduler_role=f"{env.name}-ttl-scheduler",
        project=f"{env.name}-ttl",
        schedule=f"{env.name}-ttl",
        bucket=env.state["config"]["bucket"],
        prefix=f"{env.name}/_demo/ttl/",
    )


def tags(env: Environment) -> dict[str, str]:
    return {**env.tags, "demo:env": env.name, "demo:component": "ttl"}


def _arn(env: Environment, service: str, account: str, resource: str) -> str:
    region = "" if service == "iam" else env.region
    return f"arn:{permissions.partition(env.region)}:{service}:{region}:{account}:{resource}"


def project_arn(env: Environment, account: str) -> str:
    return _arn(env, "codebuild", account, f"project/{env.name}-ttl")


def schedule_arn(env: Environment, account: str) -> str:
    return _arn(env, "scheduler", account, f"schedule/default/{env.name}-ttl")


# --- What is created -------------------------------------------------------------


def trust_policy(service: str, account: str) -> dict:
    """Lets service assume the role for this account only."""
    return {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Principal": {"Service": service},
                "Action": "sts:AssumeRole",
                "Condition": {"StringEquals": {"aws:SourceAccount": account}},
            }
        ],
    }


def teardown_policy(env: Environment, account: str = "*") -> dict:
    """What the build may do: what a policy written for the environment grants,
    less the TTL's own actions, plus writing its log to the state bucket."""
    doc = permissions.policy(env, permissions.needed(env, account=account, ttl=False, webhook=False))
    bucket = f"arn:{permissions.partition(env.region)}:s3:::{names(env).bucket}"
    doc["Statement"].append(
        {"Sid": "DemoTtlLogs", "Effect": "Allow", "Action": ["s3:GetBucketAcl", "s3:GetBucketLocation"], "Resource": bucket}
    )
    # Its outcome, for the webhook (ttl_notify.py); with no rule, nobody hears it.
    doc["Statement"].append(
        {"Sid": "DemoTtlNotify", "Effect": "Allow", "Action": "events:PutEvents", "Resource": ttl_notify.bus_arn(env, account)}
    )
    return doc


def policy_size(doc: dict) -> int:
    return len(json.dumps(doc, separators=(",", ":")))


def teardown_policy_problem(env: Environment) -> str | None:
    """Why the teardown role's policy cannot be created, or None."""
    size = policy_size(teardown_policy(env, "123456789012"))
    if size > INLINE_POLICY_LIMIT:
        return (
            f"the teardown role's policy would be {size} characters, over IAM's limit of {INLINE_POLICY_LIMIT} for a role's "
            "inline policies; fewer components, or teardown: local, would fit"
        )
    return None


def scheduler_policy(env: Environment, account: str) -> dict:
    """Starting the build, and putting the warning on the bus (ttl_notify.py)."""
    return {
        "Version": "2012-10-17",
        "Statement": [
            {"Effect": "Allow", "Action": "codebuild:StartBuild", "Resource": project_arn(env, account)},
            {"Effect": "Allow", "Action": "events:PutEvents", "Resource": ttl_notify.bus_arn(env, account)},
        ],
    }


def python_for_build() -> str:
    """The build's Python: this one, if the image has it, else the nearest."""
    here = f"{sys.version_info.major}.{sys.version_info.minor}"
    if here in PYTHONS:
        return here
    return PYTHONS[0] if sys.version_info < (3, 11) else PYTHONS[-1]


# Runs in the build before anything is installed: the tool cannot vouch for
# itself, so the wheel, and the constraints pip will read, are checked here.
CHECK = """\
import hashlib, json, os, sys
approved = json.loads(os.environ["SUSE_DEMO_TTL_MANIFEST"])
wheels = [name for name in approved if name.endswith(".whl") and "/" not in name]
if len(wheels) != 1 or "constraints.txt" not in approved:
    sys.exit("the manifest does not name one wheel and constraints.txt: nothing installed")
for name in (wheels[0], "constraints.txt"):
    try:
        digest = hashlib.sha256(open(os.path.join("snapshot", name), "rb").read()).hexdigest()
    except OSError as exc:
        sys.exit(f"{name}: {exc}: nothing installed")
    if digest != approved[name]:
        sys.exit(f"{name}: its content is not what was approved: nothing installed")
open("wheel.txt", "w").write(wheels[0])
"""


def buildspec(python: str | None = None) -> str:
    spec = {
        "version": 0.2,
        "env": {"shell": "bash"},
        "phases": {
            "install": {
                "runtime-versions": {"python": python or python_for_build()},
                "commands": [
                    'aws s3 cp --recursive --only-show-errors "s3://$SUSE_DEMO_TTL_BUCKET/$SUSE_DEMO_TTL_SNAPSHOT" snapshot',
                    f"python3 - <<'CHECK'\n{CHECK}CHECK",
                    "python3 -m venv /tmp/suse-demo",
                    '/tmp/suse-demo/bin/pip install --quiet --disable-pip-version-check -c snapshot/constraints.txt "snapshot/$(cat wheel.txt)"',
                ],
            },
            "build": {"commands": ["/tmp/suse-demo/bin/suse-demo ttl teardown --snapshot snapshot"]},
        },
    }
    return yaml.dump(spec, Dumper=_BlockDumper, sort_keys=False, width=1000)


class _BlockDumper(yaml.SafeDumper):
    """Writes strings of several lines as | blocks, so the buildspec reads as
    written in the CodeBuild console."""


_BlockDumper.add_representer(
    str,
    lambda dumper, text: dumper.represent_scalar("tag:yaml.org,2002:str", text, style="|" if "\n" in text else None),
)


def project_settings(env: Environment, account: str) -> dict:
    """create_project's and update_project's arguments."""
    n = names(env)
    variables = {
        "SUSE_DEMO_TTL_BUCKET": n.bucket,
        "SUSE_DEMO_TTL_SNAPSHOT": n.snapshot_prefix,
        "SUSE_DEMO_TTL_LOGS": f"s3://{n.logs}/",
        "NO_COLOR": "1",
    }
    return {
        "name": n.project,
        "description": f"Tears {env.name} down when its TTL runs out (suse-demo ttl)",
        "source": {"type": "NO_SOURCE", "buildspec": buildspec()},
        "artifacts": {"type": "NO_ARTIFACTS"},
        "environment": {
            "type": "LINUX_CONTAINER",
            "image": IMAGE,
            "computeType": "BUILD_GENERAL1_SMALL",
            "environmentVariables": [{"name": k, "value": v, "type": "PLAINTEXT"} for k, v in variables.items()],
        },
        "serviceRole": _arn(env, "iam", account, f"role/{n.teardown_role}"),
        "timeoutInMinutes": TIMEOUT_MINUTES,
        "logsConfig": {
            "cloudWatchLogs": {"status": "DISABLED"},
            "s3Logs": {"status": "ENABLED", "location": n.logs, "encryptionDisabled": False},
        },
        "tags": [{"key": k, "value": v} for k, v in tags(env).items()],
    }


def at_expression(moment: datetime) -> str:
    return f"at({moment.astimezone(UTC).strftime('%Y-%m-%dT%H:%M:%S')})"


def schedule_settings(env: Environment, account: str, expires: datetime, manifest: dict[str, str]) -> dict:
    """create_schedule's and update_schedule's arguments: StartBuild at expires,
    with the snapshot's hashes as the build's approval."""
    n = names(env)
    start = {
        "ProjectName": n.project,
        "EnvironmentVariablesOverride": [
            {"Name": MANIFEST_ENV, "Value": json.dumps(manifest, sort_keys=True, separators=(",", ":")), "Type": "PLAINTEXT"}
        ],
    }
    return {
        "Name": n.schedule,
        "GroupName": "default",
        "Description": f"Tears {env.name} down when its TTL runs out (suse-demo ttl)",
        "ScheduleExpression": at_expression(expires),
        "ScheduleExpressionTimezone": "UTC",
        "FlexibleTimeWindow": {"Mode": "OFF"},
        "ActionAfterCompletion": "DELETE",
        "State": "ENABLED",
        "Target": {
            "Arn": "arn:aws:scheduler:::aws-sdk:codebuild:startBuild",
            "RoleArn": _arn(env, "iam", account, f"role/{n.scheduler_role}"),
            "Input": json.dumps(start, sort_keys=True),
            "RetryPolicy": {"MaximumRetryAttempts": 5, "MaximumEventAgeInSeconds": 3600},
        },
    }


# --- Creating, updating and removing ----------------------------------------------


def _missing(exc: ClientError) -> bool:
    return error_code(exc) in ("NoSuchEntity", "ResourceNotFoundException", "NoSuchKey", "404")


def _until_usable(call: Callable[[], object], wait: float = PROPAGATION_WAIT, sleep: Callable[[float], None] = time.sleep):
    """Calls call, retrying while AWS refuses a role it has not finished creating."""
    deadline = time.monotonic() + wait
    while True:
        try:
            return call()
        except ClientError as exc:
            message = str(exc).lower()
            refused_role = error_code(exc) in ("InvalidInputException", "ValidationException") and (
                "assume" in message or "role" in message
            )
            if not refused_role or time.monotonic() >= deadline:
                raise
            sleep(PROPAGATION_POLL)


def _put_role(iam, name: str, trust: dict, policy: dict, role_tags: dict[str, str], description: str) -> None:
    try:
        iam.get_role(RoleName=name)
        iam.update_assume_role_policy(RoleName=name, PolicyDocument=json.dumps(trust))
        iam.tag_role(RoleName=name, Tags=[{"Key": k, "Value": v} for k, v in role_tags.items()])
    except ClientError as exc:
        if not _missing(exc):
            raise
        iam.create_role(
            RoleName=name,
            AssumeRolePolicyDocument=json.dumps(trust),
            Description=description,
            Tags=[{"Key": k, "Value": v} for k, v in role_tags.items()],
        )
    iam.put_role_policy(RoleName=name, PolicyName=POLICY_NAME, PolicyDocument=json.dumps(policy, separators=(",", ":")))


def upload(env: Environment, sess: boto3.Session, folder: Path, manifest: dict[str, str]) -> int:
    """Puts the snapshot in the state bucket, sending only the files whose hash
    changed since the last upload, and removing files it no longer has.
    Returns how many files were sent."""
    n = names(env)
    s3 = sess.client("s3", region_name=env.state["config"].get("region") or env.region)
    try:
        previous = json.loads(s3.get_object(Bucket=n.bucket, Key=n.manifest_key)["Body"].read())
    except (ClientError, ValueError) as exc:
        if isinstance(exc, ClientError) and not _missing(exc):
            raise
        previous = {}
    sent = 0
    for name, digest in sorted(manifest.items()):
        if previous.get(name) != digest:
            s3.put_object(Bucket=n.bucket, Key=n.snapshot_prefix + name, Body=(folder / name).read_bytes())
            sent += 1
    for name in sorted(set(previous) - set(manifest)):
        s3.delete_object(Bucket=n.bucket, Key=n.snapshot_prefix + name)
    s3.put_object(Bucket=n.bucket, Key=n.manifest_key, Body=json.dumps(manifest, indent=2, sort_keys=True).encode())
    return sent


def ensure(
    env: Environment,
    folder: Path,
    manifest: dict[str, str],
    expires: datetime,
    sess: boto3.Session | None = None,
    sleep: Callable[[float], None] = time.sleep,
    webhook: tuple[str, str] | None = None,
    had_webhook: bool = False,
) -> None:
    """Creates the environment's TTL pieces, or brings them up to date, and
    schedules its teardown at expires with the snapshot in folder. With
    webhook, (its URL, its format), the notification pieces too; without,
    had_webhook removes those an earlier up created."""
    if problem := teardown_policy_problem(env):
        raise DemoError(f"{env.name}: {problem}")
    sess = sess or session(env)
    account = sess.client("sts").get_caller_identity()["Account"]
    n = names(env)
    upload(env, sess, folder, manifest)

    iam = sess.client("iam")
    role_tags = tags(env)
    _put_role(
        iam,
        n.teardown_role,
        trust_policy("codebuild.amazonaws.com", account),
        teardown_policy(env, account),
        role_tags,
        f"Tears {env.name} down when its TTL runs out (suse-demo ttl)",
    )
    _put_role(
        iam,
        n.scheduler_role,
        trust_policy("scheduler.amazonaws.com", account),
        scheduler_policy(env, account),
        role_tags,
        f"Starts {env.name}'s TTL teardown (suse-demo ttl)",
    )

    codebuild = sess.client("codebuild")
    settings = project_settings(env, account)
    if codebuild.batch_get_projects(names=[n.project]).get("projects"):
        _until_usable(lambda: codebuild.update_project(**settings), sleep=sleep)
    else:
        _until_usable(lambda: codebuild.create_project(**settings), sleep=sleep)

    scheduler = sess.client("scheduler")
    wanted = schedule_settings(env, account, expires, manifest)
    try:
        scheduler.get_schedule(Name=n.schedule, GroupName="default")
        _until_usable(lambda: scheduler.update_schedule(**wanted), sleep=sleep)
    except ClientError as exc:
        if not _missing(exc):
            raise
        _until_usable(lambda: scheduler.create_schedule(**wanted), sleep=sleep)

    if webhook is not None:
        ttl_notify.ensure(
            env,
            sess,
            account,
            *webhook,
            expires,
            put_role=_put_role,
            until_usable=lambda call: _until_usable(call, sleep=sleep),
            role_tags=role_tags,
            scheduler_role_arn=_arn(env, "iam", account, f"role/{n.scheduler_role}"),
        )
    elif had_webhook:
        ttl_notify.remove(env, sess)


def unschedule(env: Environment, sess: boto3.Session | None = None) -> bool:
    """Deletes the schedule. True if there was one."""
    sess = sess or session(env)
    try:
        sess.client("scheduler").delete_schedule(Name=names(env).schedule, GroupName="default")
        return True
    except ClientError as exc:
        if not _missing(exc):
            raise
        return False


def remove(env: Environment, sess: boto3.Session | None = None, webhook: bool = False) -> list[str]:
    """Deletes every TTL piece of the environment that exists: the schedule,
    the project, both roles and the files in the bucket, and with webhook the
    notification pieces (ttl_notify.py). Returns what it deleted."""
    sess = sess or session(env)
    n = names(env)
    gone = []
    if unschedule(env, sess):
        gone.append(f"schedule {n.schedule}")
    if webhook:
        gone += ttl_notify.remove(env, sess)

    codebuild = sess.client("codebuild")
    if codebuild.batch_get_projects(names=[n.project]).get("projects"):
        codebuild.delete_project(name=n.project)
        gone.append(f"CodeBuild project {n.project}")

    iam = sess.client("iam")
    for role in (n.teardown_role, n.scheduler_role):
        try:
            for page in iam.get_paginator("list_role_policies").paginate(RoleName=role):
                for policy in page["PolicyNames"]:
                    iam.delete_role_policy(RoleName=role, PolicyName=policy)
            iam.delete_role(RoleName=role)
            gone.append(f"IAM role {role}")
        except ClientError as exc:
            if not _missing(exc):
                raise

    s3 = sess.client("s3", region_name=env.state["config"].get("region") or env.region)
    keys = [
        obj["Key"]
        for page in s3.get_paginator("list_objects_v2").paginate(Bucket=n.bucket, Prefix=n.prefix)
        for obj in page.get("Contents", [])
    ]
    for start in range(0, len(keys), 1000):
        s3.delete_objects(Bucket=n.bucket, Delete={"Objects": [{"Key": k} for k in keys[start : start + 1000]], "Quiet": True})
    if keys:
        gone.append(f"{len(keys)} files under s3://{n.bucket}/{n.prefix}")
    return gone


def scheduled(env: Environment, sess: boto3.Session | None = None) -> datetime | None:
    """When the schedule fires, or None when there is none."""
    sess = sess or session(env)
    try:
        expression = sess.client("scheduler").get_schedule(Name=names(env).schedule, GroupName="default")["ScheduleExpression"]
    except ClientError as exc:
        if not _missing(exc):
            raise
        return None
    try:
        return datetime.strptime(expression, "at(%Y-%m-%dT%H:%M:%S)").replace(tzinfo=UTC)
    except ValueError:
        return None
