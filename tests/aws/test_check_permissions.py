"""suse-demo component check-permissions: CloudTrail's record of a deploy against what components list."""

import json
from datetime import UTC, datetime, timedelta

import pytest
from builders import script_component

AGENT = "Boto3/1.40 md/Botocore#1.40 ua/2.1 os/linux lang/python#3.13 cfg/retry-mode#standard"


def event(name: str, source: str = "ec2", owner: str = "t1.app.deploy", error: str | None = None, **params) -> dict:
    agent = f"{AGENT} app/demo.{owner}" if owner else "console.amazonaws.com"
    found = {"eventSource": f"{source}.amazonaws.com", "eventName": name, "userAgent": agent, "requestParameters": params or None}
    if error:
        found["errorCode"] = error
    return found


class FakeTrail:
    """CloudTrail's LookupEvents, which moto lacks, two events to a page."""

    def __init__(self, events):
        self.events = events
        self.calls: list[dict] = []

    def lookup_events(self, **kwargs):
        self.calls.append(kwargs)
        start = int(kwargs.get("NextToken", 0))
        page = {"Events": [{"CloudTrailEvent": json.dumps(e)} for e in self.events[start : start + 2]]}
        if start + 2 < len(self.events):
            page["NextToken"] = str(start + 2)
        return page


@pytest.fixture
def trail(project, clients):
    project.ws.component(script_component("app", permissions={"ec2": ["DescribeVpcs", "CreateVpc", "DeleteVpc"]}))
    project.ws.component(script_component("quiet", permissions={"s3": ["ListAllMyBuckets"]}))
    project.env({"app": {"src": "app"}, "quiet": {"src": "quiet"}}, state={"backend": "s3", "config": {"bucket": "demo-state-test"}})

    def give(regional, global_=()):
        return clients.add("cloudtrail", FakeTrail(list(regional)), "us-east-2"), clients.add(
            "cloudtrail", FakeTrail(list(global_)), "us-east-1"
        )

    return give


def check(project, *args, expect=0):
    return project.demo("component", "check-permissions", "-e", "t1", "--since", "2h", *args, expect=expect)


def test_every_call_listed(project, trail):
    regional, global_ = trail([event("DescribeVpcs"), event("CreateVpc"), event("DescribeVpcs", owner="t1.app.configure")])
    result = check(project)
    assert "3 events, 3 from t1's stages and the tool." in result.output
    assert "app (app.configure, app.deploy): 2 actions in 3 calls" in result.output
    assert "✔ every call it made is listed" in result.output
    assert "listed but not called in this period (1): ec2:DeleteVpc" in result.output
    assert "No calls seen from quiet in this period." in result.output
    for fake in (regional, global_):
        call = fake.calls[0]
        assert call["LookupAttributes"] == [{"AttributeKey": "Username", "AttributeValue": "moto"}]
        assert timedelta(hours=2) - timedelta(minutes=1) < call["EndTime"] - call["StartTime"] <= timedelta(hours=2, minutes=1)


def test_a_call_not_listed_fails_with_what_to_add(project, trail):
    trail(
        [event("DescribeVpcs"), event("CreateTags"), event("CreateTags", error="UnauthorizedOperation")],
        [event("CreateRole", source="iam"), event("ChangeResourceRecordSets", source="route53")],
    )
    result = check(project, expect=1)
    assert "✖ not listed: ec2:CreateTags (2 calls, 1 refused)" in result.output
    assert "✖ not listed: iam:CreateRole (1 call)" in result.output  # from us-east-1, where IAM is recorded
    assert "    ec2: [CreateTags]\n    iam: [CreateRole]\n    route53: [ChangeResourceRecordSets]" in result.output
    assert "app/component.yaml:" in result.output


def test_other_environments_the_console_and_the_state_bucket_are_left_out(project, trail):
    trail(
        [
            event("DescribeVpcs"),
            event("RunInstances", owner="t2.app.deploy"),
            event("TerminateInstances", owner=None),
            event("PutObject", source="s3", bucketName="demo-state-test"),
            event("PutObject", source="s3", owner="tool.t1", bucketName="demo-state-test"),
            event("DescribeKeyPairs", owner="tool.t1"),
            event("GetCallerIdentity", source="sts"),
            event("LookupEvents", source="cloudtrail", owner="tool.t1"),
        ]
    )
    result = check(project)
    assert "8 events, 2 from t1's stages and the tool." in result.output
    assert "the tool: 1 actions in 1 calls" in result.output


def test_nothing_tagged_explains_why(project, trail):
    trail([event("RunInstances", owner=None)])
    result = check(project, expect=1)
    assert "No tagged calls from t1." in result.output


def test_one_component(project, trail):
    trail([event("DescribeVpcs"), event("GetObject", source="s3", owner="t1.quiet.only", bucketName="other")])
    result = check(project, "quiet", expect=1)
    assert "quiet (quiet.only)" in result.output and "not listed: s3:GetObject" in result.output
    assert "\napp (" not in result.output and "\nthe tool:" not in result.output


def test_an_unknown_component(project, trail):
    trail([])
    assert "nope not in" in check(project, "nope", expect=1).output


def test_another_user(project, trail):
    regional, _ = trail([event("DescribeVpcs")])
    check(project, "--user", "ci-runner")
    assert regional.calls[0]["LookupAttributes"][0]["AttributeValue"] == "ci-runner"


def test_the_period_starts_at_the_first_run_in_the_logs(project, trail):
    regional, _ = trail([event("DescribeVpcs")])
    refused = project.demo("component", "check-permissions", "-e", "t1", expect=1)
    assert "no stage has run for t1 in the last 90 days" in refused.output and "give --since" in refused.output

    first = (datetime.now(UTC) - timedelta(hours=5)).replace(microsecond=0)
    logs = project.build() / "logs"
    logs.mkdir(parents=True)
    (logs / "app.deploy.log").write_text(f"===== {first:%Y-%m-%dT%H:%M:%S%z} up app.deploy\n")
    (logs / "app.later.log").write_text(f"===== {first + timedelta(hours=1):%Y-%m-%dT%H:%M:%S%z} down app.deploy\n")
    (logs / "ancient.log").write_text("===== 2020-01-01T00:00:00+0000 up app.deploy\n")  # older than CloudTrail keeps
    project.demo("component", "check-permissions", "-e", "t1")
    assert regional.calls[-1]["StartTime"] == first - timedelta(minutes=1)


@pytest.mark.parametrize("since", ["soon", "2026-13-01"])
def test_a_bad_since(project, trail, since):
    trail([])
    assert (
        "give 90m, 6h, 2d or an ISO time" in project.demo("component", "check-permissions", "-e", "t1", "--since", since, expect=1).output
    )
