"""A TTL with teardown: aws (ttl_aws.py), against moto: what up, ttl extend,
ttl clear, down, migrate-state and sweep do to the environment's roles,
CodeBuild project, schedule and snapshot. Whether a build in AWS really runs
the teardown is the live tier's to show."""

import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import boto3
import pytest
import yaml
from botocore.exceptions import ClientError
from builders import script_component

from suse_demo import operations, ttl, ttl_aws
from suse_demo.model import load_environment

REGION = "us-east-2"
ACCOUNT = "123456789012"
BUCKET = "my-demos-tf-states"
S3_STATE = {"backend": "s3", "config": {"bucket": BUCKET}}
ROLES = ["t1-ttl-scheduler", "t1-ttl-teardown"]


@pytest.fixture
def scripted(project, codebuild):
    project.ws.component(script_component("app"))
    project.env({"app": {"src": "app"}}, state=S3_STATE, ttl="8h")
    return project


def roles() -> list[str]:
    return sorted(r["RoleName"] for r in boto3.client("iam").list_roles()["Roles"] if r["RoleName"].startswith("t1-ttl"))


def project_settings() -> dict | None:
    found = boto3.client("codebuild", region_name=REGION).batch_get_projects(names=["t1-ttl"])["projects"]
    return found[0] if found else None


def schedule() -> dict | None:
    try:
        return boto3.client("scheduler", region_name=REGION).get_schedule(Name="t1-ttl", GroupName="default")
    except ClientError:
        return None


def keys(prefix: str = "t1/_demo/ttl/") -> set[str]:
    found = boto3.client("s3").list_objects_v2(Bucket=BUCKET, Prefix=prefix).get("Contents", [])
    return {o["Key"].removeprefix(prefix) for o in found}


def record() -> dict | None:
    try:
        return json.loads(boto3.client("s3").get_object(Bucket=BUCKET, Key="t1/_demo/ttl.json")["Body"].read())
    except ClientError:
        return None


def nothing_left() -> bool:
    return roles() == [] and project_settings() is None and schedule() is None and keys() == set()


def test_up_schedules_the_teardown(scripted):
    out = scripted.trusted_up().output
    assert "Teardown in AWS scheduled for" in out and "a build in AWS tears t1 down when it expires" in out
    expires = record()["expires"]

    found = schedule()
    assert found["ScheduleExpression"] == f"at({expires.removesuffix('Z')})" and found["ScheduleExpressionTimezone"] == "UTC"
    assert found["ActionAfterCompletion"] == "DELETE"
    target = found["Target"]
    assert target["Arn"] == "arn:aws:scheduler:::aws-sdk:codebuild:startBuild"
    assert target["RoleArn"] == f"arn:aws:iam::{ACCOUNT}:role/t1-ttl-scheduler"
    start = json.loads(target["Input"])
    assert start["ProjectName"] == "t1-ttl"
    (variable,) = start["EnvironmentVariablesOverride"]
    manifest = json.loads(boto3.client("s3").get_object(Bucket=BUCKET, Key="t1/_demo/ttl/manifest.json")["Body"].read())
    assert variable["Name"] == "SUSE_DEMO_TTL_MANIFEST" and json.loads(variable["Value"]) == manifest
    assert keys() == {"manifest.json", *(f"snapshot/{name}" for name in manifest)}
    assert "components/app.tar.gz" in manifest

    settings = project_settings()
    assert settings["serviceRole"] == f"arn:aws:iam::{ACCOUNT}:role/t1-ttl-teardown"
    assert "suse-demo ttl teardown --snapshot snapshot" in settings["source"]["buildspec"]
    variables = {v["name"]: v["value"] for v in settings["environment"]["environmentVariables"]}
    assert variables["SUSE_DEMO_TTL_BUCKET"] == BUCKET and variables["SUSE_DEMO_TTL_SNAPSHOT"] == "t1/_demo/ttl/snapshot/"
    assert settings["logsConfig"]["s3Logs"]["location"] == f"{BUCKET}/t1/_demo/ttl/logs"

    iam = boto3.client("iam")
    assert roles() == ROLES
    teardown = iam.get_role(RoleName="t1-ttl-teardown")["Role"]
    assert {t["Key"]: t["Value"] for t in teardown["Tags"]}["demo:env"] == "t1"
    (trust,) = teardown["AssumeRolePolicyDocument"]["Statement"]
    assert trust["Principal"] == {"Service": "codebuild.amazonaws.com"}
    assert trust["Condition"] == {"StringEquals": {"aws:SourceAccount": ACCOUNT}}
    policy = iam.get_role_policy(RoleName="t1-ttl-teardown", PolicyName="suse-demo-ttl")["PolicyDocument"]
    sids = {s["Sid"] for s in policy["Statement"]}
    assert {"DemoStateObjects", "DemoTtlLogs"} <= sids and "DemoTtlProject" not in sids  # it cannot remake itself
    starts = iam.get_role_policy(RoleName="t1-ttl-scheduler", PolicyName="suse-demo-ttl")["PolicyDocument"]["Statement"]
    assert starts == [
        {"Effect": "Allow", "Action": "codebuild:StartBuild", "Resource": f"arn:aws:codebuild:{REGION}:{ACCOUNT}:project/t1-ttl"},
        {"Effect": "Allow", "Action": "events:PutEvents", "Resource": f"arn:aws:events:{REGION}:{ACCOUNT}:event-bus/default"},
    ]
    assert "DemoTtlNotify" in sids  # the build tells the webhook what came of it
    assert webhook_pieces() == {}  # no ttl.notify: no webhook


def test_the_next_up_resends_only_what_changed(scripted):
    scripted.trusted_up()
    scripted.demo("up", "-e", "t1", "--skip-checks")
    s3 = boto3.client("s3")
    versions = s3.list_object_versions(Bucket=BUCKET, Prefix="t1/_demo/ttl/snapshot/")["Versions"]
    assert all(v["IsLatest"] for v in versions)  # one version each: nothing was sent twice

    scripted.edit("app/component.yaml", lambda text: text + "\n# changed\n")
    scripted.trusted_up()
    versions = s3.list_object_versions(Bucket=BUCKET, Prefix="t1/_demo/ttl/snapshot/")["Versions"]
    sent = {v["Key"].removeprefix("t1/_demo/ttl/snapshot/") for v in versions if not v["IsLatest"]}
    assert sent == {"components/app.tar.gz", "snapshot.json"}  # the archive, and the content hash it records


def test_extend_moves_the_schedule(scripted, codebuild):
    scripted.trusted_up()
    before = record()["expires"]
    out = scripted.demo("ttl", "extend", "-e", "t1", "1d").output
    after = record()["expires"]
    assert after > before and "Teardown in AWS scheduled for" in out
    assert schedule()["ScheduleExpression"] == f"at({after.removesuffix('Z')})"
    assert codebuild.updates and codebuild.updates[-1]["name"] == "t1-ttl"


def test_clear_removes_it_all(scripted):
    scripted.trusted_up()
    out = scripted.demo("ttl", "clear", "-e", "t1").output
    assert "Removed the TTL's schedule t1-ttl, CodeBuild project t1-ttl" in out
    assert nothing_left()
    assert record()["cleared"]


def test_down_removes_it_all(scripted):
    scripted.trusted_up()
    scripted.demo("down", "-e", "t1", "-y")
    assert nothing_left() and record() is None


def test_what_a_teardown_in_aws_leaves_is_shown_until_down(scripted):
    scripted.trusted_up()
    # What a build in AWS leaves: the environment gone, and the record saying so.
    boto3.client("s3").delete_object(Bucket=BUCKET, Key="t1/_demo/status.json")
    gone = ttl.Record.from_dict(record()).with_run("destroyed", "", log=f"s3://{BUCKET}/t1/_demo/ttl/logs/abc.gz")
    boto3.client("s3").put_object(Bucket=BUCKET, Key="t1/_demo/ttl.json", Body=json.dumps(gone.to_dict()).encode())
    boto3.client("scheduler", region_name=REGION).delete_schedule(Name="t1-ttl", GroupName="default")  # it deleted itself

    shown = scripted.demo("ttl", "show", "-e", "t1").output
    assert "was torn down in AWS" in shown and "'suse-demo down -e t1' removes them" in shown and "logs/abc.gz" in shown
    assert "torn down" in scripted.demo("ttl", "show").output
    assert roles() == ROLES and project_settings() is not None

    scripted.demo("down", "-e", "t1", "-y")
    assert nothing_left() and record() is None


def test_without_permission_up_stops_before_deploying(scripted, clients):
    real = boto3.client("iam")

    class NoRoles:
        def __getattr__(self, name):
            return getattr(real, name)

        def create_role(self, **kwargs):
            raise ClientError({"Error": {"Code": "AccessDenied", "Message": "not allowed"}}, "CreateRole")

    clients.add("iam", NoRoles())
    out = scripted.trusted_up(expect=1).output
    assert "could not set up its teardown in AWS" in out and "Nothing was deployed" in out
    assert "'suse-demo permissions -e t1'" in out and "teardown: local" in out
    assert scripted.runs() == [] and record() is None


def test_validate_says_whether_the_teardown_is_scheduled(scripted):
    scripted.trusted_up()
    env = load_environment(scripted.root / "envs" / "t1.yaml", check=False)
    found = operations.aws_teardown_findings(env, ttl.Record.from_dict(record()))
    assert [f.level for f in found] == ["ok"] and "teardown scheduled in AWS" in found[0].message

    boto3.client("scheduler", region_name=REGION).delete_schedule(Name="t1-ttl", GroupName="default")
    (missing,) = operations.aws_teardown_findings(env, ttl.Record.from_dict(record()))
    assert missing.level == "error" and "'suse-demo up -e t1' schedules it" in missing.message


def test_the_ttl_actions_are_checked_and_written_into_a_policy(scripted):
    out = scripted.demo("permissions", "-e", "t1").output
    assert "the TTL (17)" in out and "CreateSchedule" in out and "CreateProject" in out
    policy = json.JSONDecoder().raw_decode(scripted.demo("permissions", "-e", "t1", "--policy").output)[0]
    by_sid = {s["Sid"]: s for s in policy["Statement"]}
    assert by_sid["DemoTtlSchedule"]["Resource"] == f"arn:aws:scheduler:{REGION}:*:schedule/default/t1-ttl*"
    assert "iam:PassRole" in by_sid["DemoRoles"]["Action"] and by_sid["DemoRoles"]["Resource"] == "arn:aws:iam::*:role/t1-*"


def test_the_ttl_actions_stay_listed_while_a_teardown_is_scheduled_without_ttl_in_the_file(scripted):
    scripted.trusted_up()
    path = scripted.root / "envs" / "t1.yaml"
    path.write_text(path.read_text().replace("ttl: 8h\n", ""))
    assert "ttl:" not in path.read_text()
    assert "the TTL (17)" in scripted.demo("permissions", "-e", "t1").output  # ttl clear and down still need them
    scripted.demo("ttl", "clear", "-e", "t1")
    assert "the TTL" not in scripted.demo("permissions", "-e", "t1").output


def test_moving_the_state_to_a_laptop_removes_the_teardown_in_aws(scripted):
    scripted.trusted_up()
    out = scripted.demo("migrate-state", "-e", "t1", "--to", "local", "-y").output
    assert "removed the TTL's schedule t1-ttl" in out and "teardown is now local" in out
    assert schedule() is None and roles() == []
    assert json.loads((scripted.build() / "ttl.json").read_text())["teardown"] == "local"


class Tagging:
    """The tagging API as AWS has it, which lists CodeBuild projects and IAM
    roles by their tags; moto's does not."""

    def __init__(self, arns):
        self.arns = arns

    def get_paginator(self, name):
        return self

    def paginate(self, **kwargs):
        yield {"ResourceTagMappingList": [{"ResourceARN": a} for a in self.arns]}


def test_sweep_finds_the_schedule_by_name_and_deletes_it_with_the_rest(scripted, clients):
    scripted.trusted_up()
    clients.add("resourcegroupstaggingapi", Tagging([f"arn:aws:codebuild:{REGION}:{ACCOUNT}:project/t1-ttl"]), REGION)
    clients.add("resourcegroupstaggingapi", Tagging([f"arn:aws:iam::{ACCOUNT}:role/{role}" for role in ROLES]), "us-east-1")
    listed = scripted.demo("sweep", "-e", "t1").output
    assert "schedule" in listed and "t1-ttl" in listed
    scripted.demo("sweep", "-e", "t1", "--delete", "-y")
    assert schedule() is None and project_settings() is None and roles() == []


# --- The webhook (ttl_notify.py) ---------------------------------------------------

HOOK = "https://hooks.slack.com/services/T000/B000/not-to-be-written-anywhere"


@pytest.fixture
def hooked(project, codebuild, monkeypatch):
    monkeypatch.setenv("DEMO_HOOK", HOOK)
    project.ws.component(script_component("app"))
    project.env({"app": {"src": "app"}}, state=S3_STATE, ttl={"after": "8h", "notify": "env:DEMO_HOOK"})
    return project


def webhook_pieces() -> dict:
    """What of the webhook is in AWS: rule, destination (its endpoint), connection, role, warning."""
    events = boto3.client("events", region_name=REGION)
    found: dict = {}
    for kind, call, key in (
        ("rule", events.describe_rule, "Arn"),
        ("destination", events.describe_api_destination, "InvocationEndpoint"),
        ("connection", events.describe_connection, "ConnectionArn"),
    ):
        try:
            found[kind] = call(Name="t1-ttl-notify")[key]
        except ClientError:
            pass
    try:
        found["warning"] = boto3.client("scheduler", region_name=REGION).get_schedule(Name="t1-ttl-warn", GroupName="default")
    except ClientError:
        pass
    if "t1-ttl-notify" in [r["RoleName"] for r in boto3.client("iam").list_roles()["Roles"]]:
        found["role"] = True
    return found


def test_up_sets_up_the_webhook_and_its_warning(hooked):
    out = hooked.trusted_up().output
    assert "Slack webhook at hooks.slack.com gets a warning at" in out and "not-to-be-written" not in out
    pieces = webhook_pieces()
    assert set(pieces) == {"rule", "destination", "connection", "warning", "role"} and pieces["destination"] == HOOK
    assert record()["webhook"] is True

    events = boto3.client("events", region_name=REGION)
    assert json.loads(events.describe_rule(Name="t1-ttl-notify")["EventPattern"]) == {
        "source": ["suse-demo.ttl"],
        "detail": {"env": ["t1"]},
    }
    (target,) = events.list_targets_by_rule(Rule="t1-ttl-notify")["Targets"]
    assert target["RoleArn"] == f"arn:aws:iam::{ACCOUNT}:role/t1-ttl-notify"
    assert target["InputTransformer"]["InputTemplate"] == '{"text": <text>}'
    trust = boto3.client("iam").get_role(RoleName="t1-ttl-notify")["Role"]["AssumeRolePolicyDocument"]["Statement"][0]
    assert trust["Principal"] == {"Service": "events.amazonaws.com"}

    warning = pieces["warning"]
    expires = datetime.fromisoformat(record()["expires"].replace("Z", "+00:00"))
    assert warning["ScheduleExpression"] == f"at({(expires - timedelta(hours=1)):%Y-%m-%dT%H:%M:%S})"
    assert warning["Target"]["Arn"] == f"arn:aws:events:{REGION}:{ACCOUNT}:event-bus/default"
    assert warning["Target"]["EventBridgeParameters"] == {"DetailType": "suse-demo TTL", "Source": "suse-demo.ttl"}
    sent = json.loads(warning["Target"]["Input"])
    assert sent["env"] == "t1" and sent["event"] == "warning" and "suse-demo ttl extend -e t1" in sent["text"]

    # The URL is the webhook's secret: in EventBridge only, not in .build/ or the bucket.
    assert not [p for p in (hooked.root / ".build").rglob("*") if p.is_file() and HOOK.encode() in p.read_bytes()]
    s3 = boto3.client("s3")
    for key in s3.list_objects_v2(Bucket=BUCKET).get("Contents", []):
        assert HOOK.encode() not in s3.get_object(Bucket=BUCKET, Key=key["Key"])["Body"].read(), key["Key"]

    out = hooked.demo("permissions", "-e", "t1").output
    assert "CreateApiDestination" in out and "CreateConnection" in out and "secretsmanager: CreateSecret" in out
    assert "ttl.notify: a warning 1h before the expiry" in hooked.demo("validate", "-e", "t1", "--offline").output


def test_the_webhook_follows_the_file(hooked, monkeypatch):
    hooked.trusted_up()
    monkeypatch.setenv("DEMO_HOOK", "https://ntfy.sh/my-demos")
    hooked.demo("up", "-e", "t1", "--skip-checks")
    assert webhook_pieces()["destination"] == "https://ntfy.sh/"
    (target,) = boto3.client("events", region_name=REGION).list_targets_by_rule(Rule="t1-ttl-notify")["Targets"]
    assert target["InputTransformer"]["InputTemplate"] == '{"topic": "my-demos", "title": <title>, "message": <text>}'

    path = hooked.root / "envs" / "t1.yaml"
    raw = yaml.safe_load(path.read_text())
    raw["ttl"] = "8h"
    path.write_text(yaml.safe_dump(raw))
    hooked.demo("up", "-e", "t1", "--skip-checks")
    assert webhook_pieces() == {} and "webhook" not in record()
    assert "CreateApiDestination" not in hooked.demo("permissions", "-e", "t1").output


def test_extend_moves_the_warning_and_clear_removes_the_webhook(hooked):
    hooked.trusted_up()
    hooked.demo("ttl", "extend", "-e", "t1", "1d")
    expires = datetime.fromisoformat(record()["expires"].replace("Z", "+00:00"))
    assert webhook_pieces()["warning"]["ScheduleExpression"] == f"at({(expires - timedelta(hours=1)):%Y-%m-%dT%H:%M:%S})"
    out = hooked.demo("ttl", "clear", "-e", "t1").output
    assert "EventBridge API destination t1-ttl-notify" in out
    assert webhook_pieces() == {} and nothing_left() and "webhook" not in record()


def test_down_removes_the_webhook(hooked):
    hooked.trusted_up()
    hooked.demo("down", "-e", "t1", "-y")
    assert webhook_pieces() == {} and nothing_left() and record() is None


def test_a_warning_whose_time_has_passed_is_not_scheduled(project, codebuild, monkeypatch):
    monkeypatch.setenv("DEMO_HOOK", HOOK)
    project.ws.component(script_component("app"))
    project.env({"app": {"src": "app"}}, state=S3_STATE, ttl={"after": "30m", "notify": "env:DEMO_HOOK"})
    out = project.trusted_up().output
    assert "no warning (its time has passed)" in out
    assert set(webhook_pieces()) == {"rule", "destination", "connection", "role"}


def test_sweep_finds_the_webhook_by_name_and_deletes_it(hooked):
    hooked.trusted_up()
    listed = hooked.demo("sweep", "-e", "t1").output
    for arn in ("api-destination/t1-ttl-notify/", "connection/t1-ttl-notify/", "rule/t1-ttl-notify", "schedule/default/t1-ttl-warn"):
        assert arn in listed
    hooked.demo("sweep", "-e", "t1", "--delete", "-y")
    assert set(webhook_pieces()) <= {"role"}  # the role is found by its tag, which moto's tagging API does not list here


def test_ping_sends_a_test_once_the_webhook_is_set_up(hooked, monkeypatch):
    from suse_demo import ttl_notify

    sent: list[dict] = []
    monkeypatch.setattr(ttl_notify, "send", lambda sess, region, data: sent.append(data))
    refused = hooked.demo("ttl", "ping", "-e", "t1", expect=1).output
    assert "not set up in AWS yet: 'suse-demo up -e t1' sets it up" in refused
    hooked.trusted_up()
    out = hooked.demo("ttl", "ping", "-e", "t1").output
    assert "Sent a test to the webhook at hooks.slack.com" in out
    assert [(d["env"], d["event"]) for d in sent] == [("t1", "test")]


# --- What is created, before any of it is ---------------------------------------


def test_the_build_checks_the_wheel_before_it_installs_it(scripted, tmp_path):
    env = load_environment(scripted.root / "envs" / "t1.yaml", check=False)
    run_in = tmp_path / "build"
    manifest = operations.snapshot_mod.build(env, run_in / "snapshot")
    check = yaml.safe_load(ttl_aws.buildspec("3.12"))["phases"]["install"]["commands"][1]

    def run(approved: dict) -> subprocess.CompletedProcess:
        environ = {"SUSE_DEMO_TTL_MANIFEST": json.dumps(approved), "PATH": f"{Path(sys.executable).parent}:/usr/bin:/bin"}
        return subprocess.run(["bash", "-c", check], cwd=run_in, env=environ, capture_output=True, text=True)

    assert run(manifest).returncode == 0 and (run_in / "wheel.txt").read_text().endswith(".whl")
    wheel = (run_in / "wheel.txt").read_text()
    for changed in (wheel, "constraints.txt"):
        refused = run({**manifest, changed: "0" * 64})
        assert refused.returncode != 0 and f"{changed}: its content is not what was approved" in refused.stderr


def test_a_schedule_fires_at_the_expiry_in_utc(scripted):
    env = load_environment(scripted.root / "envs" / "t1.yaml", check=False)
    moment = datetime(2026, 12, 10, 17, 30, 5, tzinfo=UTC)
    assert ttl_aws.schedule_settings(env, ACCOUNT, moment, {})["ScheduleExpression"] == "at(2026-12-10T17:30:05)"
