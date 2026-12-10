"""The webserver example on real AWS, from up to sweep.

One test, in order, since each step needs the one before: validate; up
(networking, then the webserver); the page answers; a changed title re-runs
only the playbook, from a second machine when state is in S3; down; nothing
left behind; and every AWS call each component made, read back from
CloudTrail, is one it lists under permissions:. Whatever happens, it ends
with down and a sweep of anything still tagged demo:env=livetest.

About 8 minutes, up to half an hour when CloudTrail lags, and a few cents: a
NAT gateway, an Elastic IP and a t3.small for a few minutes.
"""

from __future__ import annotations

import shutil
import time
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path

import boto3
import pytest
import yaml
from driver import demo

from suse_demo.actions import terraform as terraform_action

NAME = "livetest"
WEBSERVER = Path(__file__).resolve().parents[2] / "examples" / "components" / "webserver"
FIRST_RUN = {"networking.vpc", "webserver.server", "webserver.configure", "webserver.reachable"}
CLOUDTRAIL_WAIT = 25 * 60  # CloudTrail's event history lags by up to 15 minutes
SWEEP_WAIT = 10 * 60


@pytest.fixture
def say(capsys):
    """Progress on the terminal, since a run takes several minutes."""

    def say(line: str) -> None:
        with capsys.disabled():
            print(f"\n[live {datetime.now():%H:%M:%S}] {line}", flush=True)

    return say


def new_process() -> None:
    """Forget the OpenTofu working folders this process set up, as a new run of
    suse-demo would: once .build is moved away they no longer exist."""
    terraform_action._initialized.clear()


def write_env(workspace, live, title: str) -> Path:
    raw = {
        "name": NAME,
        "aws": {k: live.aws[k] for k in ("region", "keypair", "private_key")},
        "state": live.state,
        "tags": live.tags,
        "network": {"domain": f"{NAME}.demo", "admin_cidrs": live.admin_cidrs},
        "components": {
            "networking": {},
            "webserver": {"source": f"path:{WEBSERVER}", "title": title},
        },
    }
    raw = {k: v for k, v in raw.items() if v}
    path = workspace.root / "envs" / f"{NAME}.yaml"
    path.write_text(yaml.safe_dump(raw, sort_keys=False))
    return path


def page(url: str) -> str:
    """The page's text, allowing a few seconds for a restarted server."""
    for attempt in range(6):
        try:
            with urllib.request.urlopen(url, timeout=10) as response:
                return response.read().decode()
        except OSError:
            if attempt == 5:
                raise
            time.sleep(5)
    raise AssertionError("unreachable")


def page_url() -> str:
    found = demo("outputs", "-e", NAME, "--json")
    return yaml.safe_load(found.output)["webserver"]["show"]["Page"]


def left_running(live) -> list[str]:
    """What AWS itself (not the tagging API, which lags) still has of livetest."""
    session = boto3.Session(region_name=live.region)
    ec2 = session.client("ec2")
    tagged = [{"Name": "tag:demo:env", "Values": [NAME]}]
    found = []
    for reservation in ec2.describe_instances(
        Filters=[*tagged, {"Name": "instance-state-name", "Values": ["pending", "running", "stopping", "stopped"]}]
    )["Reservations"]:
        found += [f"instance {i['InstanceId']}" for i in reservation["Instances"]]
    found += [f"vpc {v['VpcId']}" for v in ec2.describe_vpcs(Filters=tagged)["Vpcs"]]
    found += [
        f"NAT gateway {n['NatGatewayId']}"
        for n in ec2.describe_nat_gateways(Filters=tagged)["NatGateways"]
        if n["State"] not in ("deleted", "failed")
    ]
    found += [f"Elastic IP {a['PublicIp']}" for a in ec2.describe_addresses(Filters=tagged)["Addresses"]]
    zones = session.client("route53").list_hosted_zones_by_name(DNSName=f"{NAME}.demo.")["HostedZones"]
    found += [f"hosted zone {z['Name']}" for z in zones if z["Name"].rstrip(".").endswith(f"{NAME}.demo")]
    return found


def done_stages(output: str) -> set[str]:
    """Stage ids suse-demo status shows as done."""
    return {line.split()[0] for line in output.splitlines() if len(line.split()) > 1 and line.split()[1] == "done"}


def sections(output: str) -> dict[str, str]:
    """check-permissions output split by owner: {"networking": "...", "the tool": "..."}."""
    found: dict[str, str] = {}
    owner = None
    for line in output.splitlines():
        if line and not line.startswith(" ") and ": " in line and " actions in " in line:
            owner = line.split(" (")[0].split(":")[0]
            found[owner] = ""
        elif owner and line.startswith("  "):
            found[owner] += line + "\n"
        else:
            owner = None
    return found


def teardown_recorded(output: str) -> bool:
    """CloudTrail has caught up once the last deletes of each component show."""
    parts = sections(output)
    return all(
        owner in parts and action not in parts[owner].split("listed but not called")[-1]
        for owner, action in (("networking", "ec2:DeleteVpc"), ("webserver", "ec2:TerminateInstances"))
    )


def test_webserver_up_down_and_permissions(live, workspace, say):
    left = left_running(live)
    assert not left, (
        f"a previous run left {', '.join(left)}; take it down ('suse-demo down -e {NAME}' or 'suse-demo sweep -e {NAME} --delete') first"
    )
    started = datetime.now(UTC) - timedelta(minutes=1)
    s3 = live.state.get("backend") == "s3"
    say(f"deploying {NAME} in {live.region} as {live.identity}, state in {live.state.get('backend')}; workspace {workspace.root}")
    write_env(workspace, live, "First title")
    finished = False
    try:
        demo("trust", "-e", NAME, "-y")
        say("validate")
        demo("validate", "-e", NAME)

        say("up: networking and the webserver (about 3 minutes)")
        first = demo("up", "-e", NAME)
        assert set(first.ran()) == FIRST_RUN, first.output
        url = page_url()
        assert "First title" in page(url)
        assert f"Environment {NAME}" in page(url)

        if s3:
            # Another machine: nothing local, everything from the bucket.
            say("a second machine: .build removed, state from S3")
            shutil.move(workspace.root / ".build" / NAME, workspace.root / ".build" / f"{NAME}-first")
            new_process()
            assert done_stages(demo("status", "-e", NAME).output) == FIRST_RUN
        write_env(workspace, live, "Second title")
        say("up after a title change: only the playbook and the check re-run")
        again = demo("up", "-e", NAME)
        assert again.ran() == ["webserver.configure", "webserver.reachable"], again.output
        assert "Second title" in page(page_url())

        say("down")
        demo("down", "-e", NAME, "-y")
        assert done_stages(demo("status", "-e", NAME).output) == set()
        left = left_running(live)
        assert not left, f"down left {', '.join(left)}"
        swept = demo("sweep", "-e", NAME)
        deadline = time.monotonic() + SWEEP_WAIT
        while "Nothing tagged" not in swept.output and time.monotonic() < deadline:
            say("the tagging API still lists resources; waiting for it to catch up")
            time.sleep(60)
            swept = demo("sweep", "-e", NAME)
        if "Nothing tagged" not in swept.output:
            # Listed for longer than usual: deleting proves whether they exist.
            cleared = demo("sweep", "-e", NAME, "--delete", "-y", expect=None)
            assert "  deleted " not in cleared.output and cleared.exit_code == 0, f"down left these behind:\n{cleared.output}"

        say("check-permissions: waiting for CloudTrail to record the teardown (up to 25 minutes)")
        since = started.isoformat(timespec="seconds")
        deadline = time.monotonic() + CLOUDTRAIL_WAIT
        while True:
            checked = demo("component", "check-permissions", "-e", NAME, "--since", since, expect=None)
            if teardown_recorded(checked.output) or time.monotonic() > deadline:
                break
            time.sleep(120)
        assert teardown_recorded(checked.output), (
            f"CloudTrail had not recorded the teardown after {CLOUDTRAIL_WAIT // 60} minutes:\n{checked.output}"
        )
        assert checked.exit_code == 0, f"calls not listed under permissions:\n{checked.output}"
        parts = sections(checked.output)
        for owner in ("networking", "webserver"):
            assert "every call it made is listed" in parts[owner], checked.output
        say("done: every call each component made is listed")
        finished = True
    finally:
        if not finished:
            cleanup(workspace, say)


def cleanup(workspace, say) -> None:
    """After a failure: down, then a sweep of whatever is still tagged; reported,
    never raised, so the test's own failure is the one shown."""
    try:
        new_process()
        if done_stages(demo("status", "-e", NAME, expect=None).output):
            say("cleanup: down")
            demo("down", "-e", NAME, "-y", expect=None)
        swept = demo("sweep", "-e", NAME, expect=None)
        if "Nothing tagged" not in swept.output:
            say("cleanup: sweep --delete")
            result = demo("sweep", "-e", NAME, "--delete", "-y", expect=None)
            if result.exit_code:
                say(f"cleanup could not delete everything; the env file is in {workspace.root}/envs:\n{result.output}")
    except Exception as exc:  # noqa: BLE001 - reported for a person to finish by hand
        say(
            f"cleanup failed ({exc}); the env file is in {workspace.root}/envs. Run 'suse-demo down -e {NAME}' and 'suse-demo sweep -e {NAME} --delete' from there."
        )
