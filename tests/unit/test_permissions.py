import json

import pytest
from builders import script_component

from suse_demo import permissions
from suse_demo.cli import MANAGED_POLICY_LIMIT

BUCKET = "test-states"


@pytest.fixture
def env(workspace):
    workspace.component(
        script_component(
            "web",
            permissions={
                "ec2": ["RunInstances", "DescribeInstances"],
                "iam": ["CreateRole", "PassRole", "CreateInstanceProfile", "CreateServiceLinkedRole"],
                "route53": ["ChangeResourceRecordSets"],
            },
        )
    )
    workspace.component(script_component("dns", permissions={"route53": ["ChangeResourceRecordSets"], "ec2": ["DescribeInstances"]}))
    return workspace.load(
        workspace.env({"web": {"src": "web"}, "dns": {"src": "dns"}}, state={"backend": "s3", "config": {"bucket": BUCKET}})
    )


def test_resources_are_scoped(env):
    needs = permissions.needed(env, account="123456789012")
    assert needs.resources["iam:CreateRole"] == "arn:aws:iam::123456789012:role/t1-*"
    assert needs.resources["iam:PassRole"] == "arn:aws:iam::123456789012:role/t1-*"
    assert needs.resources["iam:CreateInstanceProfile"] == "arn:aws:iam::123456789012:instance-profile/t1-*"
    assert needs.resources["iam:CreateServiceLinkedRole"] == "arn:aws:iam::123456789012:role/aws-service-role/*"
    assert needs.resources["s3:ListBucket"] == f"arn:aws:s3:::{BUCKET}"
    assert needs.resources["s3:PutObject"] == f"arn:aws:s3:::{BUCKET}/t1/*"
    assert needs.resources["ec2:RunInstances"] is None


def test_owners(env):
    needs = permissions.needed(env)
    assert needs.owners["ec2:DescribeInstances"] == {"web", "dns", "the tool"}
    assert needs.owners["route53:ChangeResourceRecordSets"] == {"web", "dns"}
    by_owner = needs.by_owner()
    assert list(by_owner)[:2] == ["dns", "web"]  # components first, then the tool and the backend
    assert "the tool" in by_owner and "the state backend" in by_owner


def test_only_the_named_components(env):
    needs = permissions.needed(env, ["dns"])
    assert "ec2:RunInstances" not in needs.owners
    assert "ec2:DescribeKeyPairs" in needs.owners  # the tool's own


def test_policy_only_actions_are_left_out_of_the_check(env):
    assert "iam:SimulatePrincipalPolicy" not in permissions.needed(env).owners
    assert "iam:SimulatePrincipalPolicy" in permissions.needed(env, for_policy=True).owners


def test_an_action_needed_on_two_resources_is_needed_on_any():
    needs = permissions.Needs()
    needs.add("s3:GetObject", "a", "arn:aws:s3:::x/*", "One")
    needs.add("s3:GetObject", "b", "arn:aws:s3:::y/*", "Two")
    needs.add("s3:GetObject", "c", "arn:aws:s3:::x/*", "One")
    assert needs.resources["s3:GetObject"] is None


def test_policy_statements(env):
    document = permissions.policy(env, permissions.needed(env, for_policy=True))
    statements = {s["Sid"]: s for s in document["Statement"]}
    assert set(statements) == {
        "DemoRegional",
        "DemoGlobal",
        "DemoRoles",
        "DemoInstanceProfiles",
        "DemoServiceLinkedRoles",
        "DemoStateBucket",
        "DemoStateObjects",
    }
    regional = statements["DemoRegional"]
    assert regional["Condition"] == {"StringEquals": {"aws:RequestedRegion": "us-east-2"}}
    assert "ec2:RunInstances" in regional["Action"]
    assert not any(a.startswith(("iam:", "route53:")) for a in regional["Action"])
    assert "route53:ChangeResourceRecordSets" in statements["DemoGlobal"]["Action"]
    assert statements["DemoRoles"]["Resource"] == "arn:aws:iam::*:role/t1-*"
    every = [a for s in document["Statement"] for a in s["Action"]]
    assert len(every) == len(set(every)), "an action granted twice"


@pytest.mark.parametrize(("region", "part"), [("us-east-2", "aws"), ("cn-north-1", "aws-cn"), ("us-gov-west-1", "aws-us-gov")])
def test_partition(region, part):
    assert permissions.partition(region) == part


def test_every_bundled_component_fits_one_managed_policy(workspace):
    from pathlib import Path

    from suse_demo.model import load_component

    names = sorted(p.parent.name for p in (Path(__file__).resolve().parents[2] / "components").glob("*/component.yaml"))
    secrets = {s: "env:X" for n in names for s in load_component(n).secrets}
    inputs = {"harvester": {"image": "suse-virtualization@ami-0123456789abcdef0"}}
    env = workspace.load(
        workspace.env({n: inputs.get(n, {}) for n in names}, secrets=secrets, state={"backend": "s3", "config": {"bucket": BUCKET}}),
        check=False,
    )
    document = permissions.policy(env, permissions.needed(env, for_policy=True))
    assert len(json.dumps(document, separators=(",", ":"))) <= MANAGED_POLICY_LIMIT


# --- CloudTrail --------------------------------------------------------------------


def event(name, source="ec2.amazonaws.com", agent="app/demo.t1.web.server", **extra):
    return {"eventName": name, "eventSource": source, "userAgent": f"aws-sdk-go/1.0 {agent} os/linux", **extra}


@pytest.mark.parametrize(
    ("raw", "action"),
    [
        (event("RunInstances"), "ec2:RunInstances"),
        (event("GetResources", "tagging.amazonaws.com"), "tag:GetResources"),
        (event("CreateFunction20150331", "lambda.amazonaws.com"), "lambda:CreateFunction"),
        (event("UpdateFunctionCode20150331v2", "lambda.amazonaws.com"), "lambda:UpdateFunctionCode"),
        (event("ListDistributions2020_05_31", "cloudfront.amazonaws.com"), "cloudfront:ListDistributions"),
        (event("GetAuthorizationToken", "api.ecr.amazonaws.com"), "ecr:GetAuthorizationToken"),
        (event("GetCallerIdentity", "sts.amazonaws.com"), None),
        (event("ConsoleLogin", "signin.amazonaws.com"), None),
    ],
)
def test_event_action(raw, action):
    assert permissions.event_action(raw) == action


@pytest.mark.parametrize(
    ("agent", "owner"),
    [
        ("app/demo.t1.web.server", "web.server"),
        ("app/demo.t1.web.wait_for-it", "web.wait_for-it"),
        ("app/demo.t2.web.server", None),
        ("app/demo.tool.t1", "the tool"),
        ("app/demo.tool.t10", None),
        ("app/demo.tool.t1-b", None),
        ("console.amazonaws.com", None),
    ],
)
def test_event_owner(agent, owner):
    assert permissions.event_owner(event("X", agent=agent), "t1") == owner


def test_an_environment_called_tool(workspace):
    assert permissions.event_owner(event("X", agent="app/demo.tool.app.vpc"), "tool") == "app.vpc"
    assert permissions.event_owner(event("X", agent="app/demo.tool.app"), "app") == "the tool"


def test_usage(env):
    events = [
        event("RunInstances"),
        event("RunInstances", agent="app/demo.t1.web.clients"),
        event("RunInstances", errorCode="Client.UnauthorizedOperation"),
        event("DescribeKeyPairs", agent="app/demo.tool.t1"),
        event("PutObject", "s3.amazonaws.com", requestParameters={"bucketName": BUCKET}),
        event("PutObject", "s3.amazonaws.com", requestParameters={"bucketName": "other"}),
        event("RunInstances", agent="app/demo.other.web.server"),
        event("GetCallerIdentity", "sts.amazonaws.com"),
    ]
    found, ours = permissions.usage(events, env)
    assert ours == 5
    web = found["web"]
    assert web.calls == {"ec2:RunInstances": 3, "s3:PutObject": 1}
    assert web.denied == {"ec2:RunInstances": 1}
    assert web.stages == {"web.server", "web.clients"}
    assert found["the tool"].calls == {"ec2:DescribeKeyPairs": 1}


def test_declared(env):
    assert "ec2:RunInstances" in permissions.declared(env, "web")
    tool = permissions.declared(env, "the tool")
    assert {"ec2:DescribeKeyPairs", "s3:PutObject", "iam:SimulatePrincipalPolicy"} <= tool


def test_the_tool_lists_every_describe_sweep_uses():
    """sweep asks EC2 which tagged resources still exist; a generated policy must allow it."""
    from suse_demo import aws

    needed = {"ec2:" + "".join(w.title() for w in method.split("_")) for method, *_ in aws._EC2_LIVE_CHECKS.values()}
    assert needed <= set(permissions.POLICY_ONLY_ACTIONS["suse-demo sweep"])
