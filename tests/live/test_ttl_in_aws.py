"""A TTL with teardown: aws on real AWS: up schedules it, and once it
expires a CodeBuild build tears the environment down with nobody at the
laptop; then down removes what the build leaves behind.

The environment is the bundled networking component (a VPC, a NAT gateway,
a private DNS zone) and one SSM parameter (components/ttl-probe), a path:
component the build can only have from the snapshot. So the build destroys
real infrastructure with its own role's permissions, from a bundled and an
external component. About 20 to 30 minutes, mostly waiting, and a few cents:
the NAT gateway for that long, and the build. It needs a borrowed
environment with s3 state. Whatever happens, it ends with down, the TTL's
pieces removed, and a sweep of anything still tagged demo:env=livettl.

Its ttl.notify is a fresh topic on ntfy.sh, which keeps what it is sent for
hours and gives it back to anyone who asks, so the test reads there that the
test ping, the warning and the teardown's outcome all arrived through
EventBridge. Topic names are unguessable but public: the messages hold only
the environment's name and region, and the commands to run.
"""

from __future__ import annotations

import gzip
import json
import time
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path

import boto3
import pytest
import yaml
from botocore.exceptions import ClientError
from driver import demo

from suse_demo import ttl_aws
from suse_demo.model import load_environment

NAME = "livettl"
PROBE = Path(__file__).resolve().parent / "components" / "ttl-probe"
PARAMETER = f"/{NAME}/ttl-probe"
TTL = "10m"  # longer than up takes, so the build does not wait on up's lock
BUILD_WAIT = 30 * 60  # after the expiry: the schedule fires, the build installs and destroys
POLL = 60
WARN = "5m"  # after up has scheduled it, and before the expiry
TOPIC = f"suse-demo-livettl-{uuid.uuid4().hex[:16]}"
HOOK_VARIABLE = "SUSE_DEMO_LIVE_HOOK"


@pytest.fixture
def say(capsys):
    def say(line: str) -> None:
        with capsys.disabled():
            print(f"\n[live {datetime.now():%H:%M:%S}] {line}", flush=True)

    return say


def write_env(workspace, live) -> Path:
    raw = {
        "name": NAME,
        "aws": {k: live.aws[k] for k in ("region", "keypair", "private_key")},
        "state": live.state,
        "tags": live.tags,
        "ttl": {"after": TTL, "teardown": "aws", "warn": WARN, "notify": f"env:{HOOK_VARIABLE}"},
        "network": {"domain": f"{NAME}.demo", "admin_cidrs": live.admin_cidrs},
        "components": {"networking": {}, "ttl-probe": {"source": f"path:{PROBE}"}},
    }
    raw = {k: v for k, v in raw.items() if v}
    path = workspace.root / "envs" / f"{NAME}.yaml"
    path.write_text(yaml.safe_dump(raw, sort_keys=False))
    return path


def s3(live):
    return boto3.client("s3", region_name=live.state["config"].get("region") or live.region)


def record(live) -> dict | None:
    try:
        body = s3(live).get_object(Bucket=live.state["config"]["bucket"], Key=f"{NAME}/_demo/ttl.json")["Body"].read()
    except ClientError:
        return None
    return json.loads(body)


def parameter_exists(live) -> bool:
    try:
        boto3.client("ssm", region_name=live.region).get_parameter(Name=PARAMETER)
        return True
    except ClientError:
        return False


def pieces(live) -> list[str]:
    """The TTL's pieces AWS still has, as ttl_aws names them."""
    found = []
    iam = boto3.client("iam")
    for role in (f"{NAME}-ttl-teardown", f"{NAME}-ttl-scheduler"):
        try:
            iam.get_role(RoleName=role)
            found.append(f"role {role}")
        except ClientError:
            pass
    if boto3.client("codebuild", region_name=live.region).batch_get_projects(names=[f"{NAME}-ttl"])["projects"]:
        found.append(f"project {NAME}-ttl")
    try:
        boto3.client("scheduler", region_name=live.region).get_schedule(Name=f"{NAME}-ttl", GroupName="default")
        found.append(f"schedule {NAME}-ttl")
    except ClientError:
        pass
    events = boto3.client("events", region_name=live.region)
    for kind, describe in (("rule", events.describe_rule), ("API destination", events.describe_api_destination)):
        try:
            describe(Name=f"{NAME}-ttl-notify")
            found.append(f"{kind} {NAME}-ttl-notify")
        except ClientError:
            pass
    try:
        events.describe_connection(Name=f"{NAME}-ttl-notify")
        found.append(f"connection {NAME}-ttl-notify")
    except ClientError:
        pass
    try:
        iam.get_role(RoleName=f"{NAME}-ttl-notify")
        found.append(f"role {NAME}-ttl-notify")
    except ClientError:
        pass
    listed = s3(live).list_objects_v2(Bucket=live.state["config"]["bucket"], Prefix=f"{NAME}/_demo/ttl/").get("KeyCount", 0)
    if listed:
        found.append(f"{listed} files under {NAME}/_demo/ttl/")
    return found


def log_tail(live, location: str | None, lines: int = 80) -> str:
    """The end of the build's log, for a failure message."""
    if not location:
        return "(no log recorded)"
    bucket, _, key = location.removeprefix("s3://").partition("/")
    try:
        text = gzip.decompress(s3(live).get_object(Bucket=bucket, Key=key)["Body"].read()).decode(errors="replace")
    except (ClientError, OSError) as exc:
        return f"(the log at {location} could not be read: {exc})"
    return "\n".join(text.splitlines()[-lines:])


def heard() -> list[dict]:
    """What the ntfy topic has been sent: each message's title and text."""
    with urllib.request.urlopen(f"https://ntfy.sh/{TOPIC}/json?poll=1&since=all", timeout=30) as response:  # noqa: S310
        lines = response.read().decode().splitlines()
    return [m for m in (json.loads(line) for line in lines if line.strip()) if m.get("event") == "message"]


def wait_to_hear(words: str, within: float = 180) -> dict:
    """The first message whose title holds words, waiting for EventBridge to deliver it."""
    deadline = time.time() + within
    while True:
        found = [m for m in heard() if words in m.get("title", "")]
        if found or time.time() >= deadline:
            assert found, f"ntfy.sh/{TOPIC} did not hear {words!r} in {within:.0f}s; it heard {[m.get('title') for m in heard()]}"
            return found[0]
        time.sleep(15)


def vpcs(live) -> list[str]:
    tagged = [{"Name": "tag:demo:env", "Values": [NAME]}]
    return [v["VpcId"] for v in boto3.client("ec2", region_name=live.region).describe_vpcs(Filters=tagged)["Vpcs"]]


def done_stages(output: str) -> set[str]:
    return {line.split()[0] for line in output.splitlines() if len(line.split()) > 1 and line.split()[1] == "done"}


def test_a_build_in_aws_tears_an_expired_environment_down(live, workspace, say, monkeypatch):
    if live.state.get("backend") != "s3":
        pytest.skip("teardown: aws needs s3 state: borrow an environment whose state: is s3")
    monkeypatch.setenv(HOOK_VARIABLE, f"https://ntfy.sh/{TOPIC}")
    assert not parameter_exists(live) and not vpcs(live), f"a previous run left {NAME} running; run 'suse-demo down -e {NAME}' first"
    path = write_env(workspace, live)
    finished = False
    try:
        demo("trust", "-e", NAME, "-y")
        say("validate")
        assert "a build in AWS tears livettl down when it expires" in demo("validate", "-e", NAME).output

        say(f"up: networking and the probe, with ttl: {TTL} (teardown: aws); about 3 minutes")
        up = demo("up", "-e", NAME)
        assert "Teardown in AWS scheduled for" in up.output, up.output
        assert "Ntfy webhook at ntfy.sh gets a warning at" in up.output, up.output
        assert parameter_exists(live) and vpcs(live)
        expires = datetime.fromisoformat(record(live)["expires"].replace("Z", "+00:00"))
        assert {f"role {NAME}-ttl-teardown", f"project {NAME}-ttl", f"schedule {NAME}-ttl"} <= set(pieces(live))
        assert {f"rule {NAME}-ttl-notify", f"API destination {NAME}-ttl-notify", f"role {NAME}-ttl-notify"} <= set(pieces(live))
        validated = demo("validate", "-e", NAME).output
        assert "teardown scheduled in AWS" in validated and "the webhook at ntfy.sh is set up" in validated, validated

        say(f"ttl ping, read back from ntfy.sh/{TOPIC}")
        demo("ttl", "ping", "-e", NAME)
        ping = wait_to_hear("a test from suse-demo")
        assert "TTL notifications reach here" in ping["message"]
        say(f"the warning, {WARN} before the expiry")
        warning = wait_to_hear(f"{NAME} is torn down in 5m", within=10 * 60)
        assert f"suse-demo ttl extend -e {NAME} 4h" in warning["message"]

        say(f"waiting for the expiry at {expires:%H:%M:%S} UTC and the build (up to {BUILD_WAIT // 60} minutes after)")
        deadline = expires.timestamp() + BUILD_WAIT
        while (found := record(live)) is not None and not found.get("last_run") and time.time() < deadline:
            time.sleep(POLL)
        last = (found or {}).get("last_run")
        assert last, f"no teardown had finished {BUILD_WAIT // 60} minutes after the expiry; see the {NAME}-ttl project in CodeBuild"
        assert last["result"] == "destroyed", f"the teardown {last['result']}: {last.get('message')}\n{log_tail(live, last.get('log'))}"
        say(f"torn down by the build; its log is {last.get('log')}")
        destroyed = wait_to_hear(f"{NAME} was torn down by its TTL")
        assert f"suse-demo down -e {NAME}" in destroyed["message"]

        assert not parameter_exists(live) and not vpcs(live)
        assert done_stages(demo("status", "-e", NAME).output) == set()
        shown = demo("ttl", "show", "-e", NAME).output
        assert "was torn down in AWS" in shown and f"'suse-demo down -e {NAME}' removes them" in shown, shown
        left = pieces(live)
        assert f"role {NAME}-ttl-teardown" in left and f"schedule {NAME}-ttl" not in left, left  # the schedule deleted itself

        say("down removes what the build left")
        demo("down", "-e", NAME, "-y")
        assert pieces(live) == [] and record(live) is None
        finished = True
    finally:
        if not finished:
            cleanup(live, path, say)


def cleanup(live, path: Path, say) -> None:
    """After a failure: down, the TTL's pieces, and a sweep; reported, never
    raised, so the test's own failure is the one shown."""
    try:
        demo("down", "-e", NAME, "-y", expect=None)
        env = load_environment(path, check=False)
        if gone := ttl_aws.remove(env, webhook=True):  # pieces made before up saved the record, which down does not know of
            say(f"cleanup: removed {', '.join(gone)}")
        swept = demo("sweep", "-e", NAME, expect=None)
        if "Nothing tagged" not in swept.output:
            say("cleanup: sweep --delete")
            demo("sweep", "-e", NAME, "--delete", "-y", expect=None)
    except Exception as exc:  # noqa: BLE001 - reported for a person to finish by hand
        say(
            f"cleanup failed ({exc}); the env file is in {path.parent}. Run 'suse-demo down -e {NAME}' and "
            f"'suse-demo sweep -e {NAME} --delete' from there, and delete the SSM parameter {PARAMETER} if it is still there."
        )
