"""plan --json on real AWS: the webserver example, never deployed, planned
whole and priced, with nothing created.

The other tiers plan toy modules with no provider calls, so only here does
OpenTofu read real AWS (the image, the zones) and price real resource types
from the bundled price table. It deploys nothing, so it costs nothing and
takes two to four minutes, most of it tofu init. Its environment is liveplan.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import boto3
import yaml
from driver import demo

NAME = "liveplan"
WEBSERVER = Path(__file__).resolve().parents[2] / "examples" / "components" / "webserver"
STAGES = {"networking.vpc", "webserver.server"}  # the terraform stages
# What the estimate must price, by resource type: what makes the bill. The S3
# endpoint is a gateway endpoint, which is free, so it has no line.
PRICED = {"aws_nat_gateway", "aws_instance", "aws_eip", "aws_route53_zone"}


def write_env(workspace, live) -> Path:
    raw = {
        "name": NAME,
        "aws": {k: live.aws[k] for k in ("region", "keypair", "private_key")},
        "state": live.state,
        "tags": live.tags,
        "network": {"domain": f"{NAME}.demo", "admin_cidrs": live.admin_cidrs or ["192.0.2.0/24"]},
        "components": {"networking": {}, "webserver": {"source": f"path:{WEBSERVER}"}},
    }
    path = workspace.root / "envs" / f"{NAME}.yaml"
    path.write_text(yaml.safe_dump({k: v for k, v in raw.items() if v}, sort_keys=False))
    return path


def kind(address: str) -> str:
    """aws_route53_zone from module.x.aws_route53_zone.zone["a.b"]."""
    return re.sub(r"\[.*\]$", "", address).split(".")[-2]


def tagged(live) -> list[str]:
    """Anything EC2 has tagged demo:env=liveplan: there should never be any."""
    ec2 = boto3.Session(region_name=live.region).client("ec2")
    tag = [{"Name": "tag:demo:env", "Values": [NAME]}]
    found = [v["VpcId"] for v in ec2.describe_vpcs(Filters=tag)["Vpcs"]]
    for reservation in ec2.describe_instances(Filters=tag)["Reservations"]:
        found += [i["InstanceId"] for i in reservation["Instances"] if i["State"]["Name"] != "terminated"]
    return found


def test_plan_json_prices_a_new_environment_whole_and_creates_nothing(live, workspace):
    write_env(workspace, live)
    demo("trust", "-e", NAME, "-y")
    data = json.loads(demo("plan", "-e", NAME, "--json").output)

    assert data["ok"] is True and data["priced"] is True and not data["failed"], data
    assert data["not_planned"] == {}, "the webserver is planned against networking's planned outputs"
    planned = {item["component"] + "." + item["stage"] for item in data["items"]}
    assert planned == STAGES, planned
    types = {kind(item["address"]) for item in data["items"]}
    assert types >= PRICED, f"not priced: {sorted(PRICED - types)}"
    assert all(item["hourly"] > 0 for item in data["items"] if kind(item["address"]) in {"aws_nat_gateway", "aws_instance"})
    assert data["unpriced"] == [], "the real image and every resource type should be priced"
    # A NAT gateway, a t3.small, a public address and two zones:
    # a few cents an hour, whatever the month's prices.
    assert 0.03 < data["hourly"] < 0.5, data["hourly"]
    assert abs(data["hourly"] - sum(data["components"].values())) < 0.001
    assert data["daily"] == round(data["hourly"] * 24, 2)

    saved = json.loads((workspace.root / ".build" / NAME / "estimate.json").read_text())
    assert saved["hourly"] == data["hourly"] and set(saved["code"]) == {"networking", "webserver"}
    listed = demo("list").output
    assert NAME in listed and "it is what it would cost" in listed  # not deployed

    assert "done" not in demo("status", "-e", NAME).output
    assert tagged(live) == [], "plan created something"
