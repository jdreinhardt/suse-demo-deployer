"""validate's AWS checks: IAM through the policy simulator, the key pair,
quotas, images and the state bucket."""

import json

import boto3
import pytest
from botocore.exceptions import ClientError
from builders import script_component

from suse_demo import aws, checks

ACCOUNT = "123456789012"
CALLER = f"arn:aws:iam::{ACCOUNT}:user/moto"  # who moto's STS says we are


class FakeIAM:
    """The policy simulator, which moto lacks. decisions maps an action to
    (EvalDecision, extra result fields); anything else is allowed. Pages hold
    at most two results, so paging is exercised too."""

    def __init__(self, decisions=None, roles=None, error=None):
        self.decisions = decisions or {}
        self.roles = roles or {}
        self.error = error
        self.calls: list[dict] = []

    def get_role(self, RoleName):
        return {"Role": {"Arn": self.roles[RoleName]}}

    def get_paginator(self, name):
        assert name == "simulate_principal_policy"
        return self

    def paginate(self, **kwargs):
        if self.error:
            raise ClientError({"Error": {"Code": self.error, "Message": "no"}}, "SimulatePrincipalPolicy")
        self.calls.append(kwargs)
        results = []
        for action in kwargs["ActionNames"]:
            decision, extra = self.decisions.get(action, ("allowed", {}))
            results.append({"EvalActionName": action, "EvalDecision": decision, **extra})
        for start in range(0, len(results), 2):
            yield {"EvaluationResults": results[start : start + 2]}


@pytest.fixture
def make_env(workspace):
    def make(permissions=("ec2:DescribeVpcs", "ec2:RunInstances"), quotas=None, inputs=None, entry=None, **overrides):
        grouped: dict[str, list[str]] = {}
        for action in permissions:
            service, _, name = action.partition(":")
            grouped.setdefault(service, []).append(name)
        extra = {"permissions": grouped}
        if quotas:
            extra["quotas"] = quotas
        if inputs:
            extra["inputs"] = inputs
        workspace.component(script_component("app", **extra))
        path = workspace.env({"app": {"src": "app", **(entry or {})}}, **overrides)
        return workspace.load(path, check=False)

    return make


def by_level(findings, level):
    return [f.message for f in findings if f.level == level]


# --- IAM ---------------------------------------------------------------------------------


def test_every_action_allowed(make_env, clients):
    env = make_env()
    iam = clients.add("iam", FakeIAM())
    found = checks.permissions(env, CALLER)
    asked = [a for call in iam.calls for a in call["ActionNames"]]
    assert {"ec2:DescribeVpcs", "ec2:RunInstances", "ec2:DescribeKeyPairs", "ssm:GetParameters"} <= set(asked)
    assert by_level(found, "ok") == [f"IAM: moto may run the {len(set(asked))} AWS actions this environment needs"]
    call = iam.calls[0]
    assert call["PolicySourceArn"] == CALLER
    assert call["ContextEntries"] == [
        {"ContextKeyName": "aws:RequestedRegion", "ContextKeyValues": ["us-east-2"], "ContextKeyType": "string"}
    ]


def test_refusals_say_why_and_whose(make_env, clients):
    env = make_env(permissions=["ec2:DescribeVpcs", "ec2:RunInstances", "ec2:CreateVpc", "ec2:DeleteVpc"])
    clients.add(
        "iam",
        FakeIAM(
            {
                "ec2:RunInstances": ("implicitDeny", {"OrganizationsDecisionDetail": {"AllowedByOrganizations": False}}),
                "ec2:CreateVpc": ("implicitDeny", {"PermissionsBoundaryDecisionDetail": {"AllowedByPermissionsBoundary": False}}),
                "ec2:DeleteVpc": ("explicitDeny", {}),
                "ssm:GetParameters": ("implicitDeny", {}),
            }
        ),
    )
    found = checks.permissions(env, CALLER)
    assert by_level(found, "error") == [
        "IAM: moto lacks 3 of the actions app needs. denied by an Organizations SCP: ec2:RunInstances; "
        "explicitly denied: ec2:DeleteVpc; outside the permissions boundary: ec2:CreateVpc",
        "IAM: moto lacks 1 of the actions the tool needs. not granted: ssm:GetParameters",
    ]
    assert len(by_level(found, "warn")) == 1 and "start with --skip-checks" in by_level(found, "warn")[0]


def test_many_refusals_are_summed_up(make_env, clients):
    actions = [f"ec2:Describe{n}" for n in "ABCDEFGHIJ"]
    env = make_env(permissions=actions)
    clients.add("iam", FakeIAM(dict.fromkeys(actions, ("explicitDeny", {}))))
    (error,) = by_level(checks.permissions(env, CALLER), "error")
    assert error.startswith("IAM: moto lacks 10 of the actions app needs. explicitly denied: ec2:DescribeA, ")
    assert error.endswith("ec2:DescribeH and 2 more")


def test_actions_are_asked_fifty_at_a_time(make_env, clients):
    env = make_env(permissions=[f"ec2:Action{n:03d}" for n in range(120)])
    iam = clients.add("iam", FakeIAM())
    checks.permissions(env, CALLER)
    assert max(len(c["ActionNames"]) for c in iam.calls) == 50
    assert sum(len(c["ActionNames"]) for c in iam.calls) == len({a for c in iam.calls for a in c["ActionNames"]})


def test_roles_and_buckets_are_asked_about_their_own_resources(make_env, clients):
    env = make_env(permissions=["iam:CreateRole", "ec2:DescribeVpcs"], state={"backend": "s3", "config": {"bucket": "b1-state"}})
    iam = clients.add("iam", FakeIAM())
    checks.permissions(env, CALLER)
    resources = {tuple(c.get("ResourceArns") or ["*"]): c["ActionNames"] for c in iam.calls}
    assert resources[(f"arn:aws:iam::{ACCOUNT}:role/t1-*",)] == ["iam:CreateRole"]
    assert "s3:CreateBucket" in resources[("arn:aws:s3:::b1-state",)]
    assert "s3:PutObject" in resources[("arn:aws:s3:::b1-state/t1/*",)]
    assert "ec2:DescribeVpcs" in resources[("*",)]


def test_an_assumed_role_is_checked_as_its_role(make_env, clients):
    env = make_env()
    iam = clients.add("iam", FakeIAM(roles={"Admin": f"arn:aws:iam::{ACCOUNT}:role/aws-reserved/sso/Admin"}))
    found = checks.permissions(env, f"arn:aws:sts::{ACCOUNT}:assumed-role/Admin/someone@example.invalid")
    assert iam.calls[0]["PolicySourceArn"] == f"arn:aws:iam::{ACCOUNT}:role/aws-reserved/sso/Admin"
    assert by_level(found, "ok")[0].startswith("IAM: Admin may run")


def test_another_principal_can_be_checked(make_env, clients):
    env = make_env()
    iam = clients.add("iam", FakeIAM())
    checks.permissions(env, CALLER, principal=f"arn:aws:iam::{ACCOUNT}:role/demo-runner")
    assert iam.calls[0]["PolicySourceArn"] == f"arn:aws:iam::{ACCOUNT}:role/demo-runner"


def test_the_root_user_is_not_simulated(make_env, clients):
    iam = clients.add("iam", FakeIAM())
    found = checks.permissions(make_env(), f"arn:aws:iam::{ACCOUNT}:root")
    assert by_level(found, "ok") == ["IAM: the root user may run every action"] and iam.calls == []


@pytest.mark.parametrize(
    "caller, fake, message",
    [
        (CALLER, FakeIAM(error="AccessDenied"), "IAM permissions not checked for moto: it may not call iam:SimulatePrincipalPolicy"),
        (f"arn:aws:sts::{ACCOUNT}:federated-user/bob", FakeIAM(), "IAM permissions not checked: cannot check the permissions of"),
    ],
)
def test_when_permissions_cannot_be_checked_it_says_so(make_env, clients, caller, fake, message):
    clients.add("iam", fake)
    (warning,) = by_level(checks.permissions(make_env(), caller), "warn")
    assert warning.startswith(message)


# --- Key pair, quotas, AMIs, the bucket -------------------------------------------------------------


class FakeQuotas:
    """Service Quotas, which moto only models for VPC; limits by quota code.
    Codes in applied_missing have only the AWS default (no account value)."""

    def __init__(self, limits, applied_missing=()):
        self.limits = limits
        self.applied_missing = set(applied_missing)

    def get_service_quota(self, ServiceCode, QuotaCode):
        if QuotaCode in self.applied_missing:
            raise ClientError({"Error": {"Code": "NoSuchResourceException", "Message": "none"}}, "GetServiceQuota")
        return {"Quota": {"Value": float(self.limits[QuotaCode])}}

    def get_aws_default_service_quota(self, ServiceCode, QuotaCode):
        return {"Quota": {"Value": float(self.limits[QuotaCode])}}


VPC_CODE, EIP_CODE = aws.QUOTA_CODES["vpcs"][1], aws.QUOTA_CODES["eips"][1]


@pytest.fixture
def remote(clients):
    """checks.remote with every action allowed, the given limits and no images to check."""
    clients.add("iam", FakeIAM())

    def run(env, limits=None, applied_missing=()):
        clients.add("service-quotas", FakeQuotas(limits or {VPC_CODE: 5, EIP_CODE: 5}, applied_missing))
        return checks.remote(env)

    return run


def ec2():
    return boto3.client("ec2", region_name="us-east-2")


def test_the_key_pair(make_env, remote):
    env = make_env()
    assert "aws.keypair: test-key does not exist in us-east-2" in by_level(remote(env), "error")
    ec2().create_key_pair(KeyName="test-key")
    found = remote(env)
    assert "key pair test-key exists in us-east-2" in by_level(found, "ok")
    assert found[0].message == f"AWS account {ACCOUNT} as moto"


def tag(resource_id: str, env_name: str) -> None:
    ec2().create_tags(Resources=[resource_id], Tags=[{"Key": "demo:env", "Value": env_name}])


def test_quotas_count_what_others_use_but_not_this_environment(make_env, remote, clients):
    """moto starts with the default VPC; one more is this environment's, one another's."""
    clients.add("service-quotas", FakeQuotas({VPC_CODE: 5, EIP_CODE: 5}))
    tag(ec2().create_vpc(CidrBlock="10.1.0.0/16")["Vpc"]["VpcId"], "t1")
    tag(ec2().create_vpc(CidrBlock="10.2.0.0/16")["Vpc"]["VpcId"], "other")
    tag(ec2().allocate_address(Domain="vpc")["AllocationId"], "other")
    assert aws.quota_usage(make_env()) == {"vpcs": (5, 2, 1), "eips": (5, 1, 0)}

    fits = remote(make_env(quotas={"vpcs": 3, "eips": 4}))
    assert "VPCs per region: needs 3, 3 of 5 free" in by_level(fits, "ok")
    assert "EC2-VPC Elastic IPs: needs 4, 4 of 5 free" in by_level(fits, "ok")
    full = remote(make_env(quotas={"vpcs": 4}))
    assert "VPCs per region: this environment needs 4, but only 3 of 5 are free in us-east-2" in by_level(full, "error")


def test_a_quota_with_no_account_value_uses_the_default(make_env, remote):
    found = remote(make_env(quotas={"eips": 1}), {VPC_CODE: 5, EIP_CODE: 7}, applied_missing=[EIP_CODE])
    assert "EC2-VPC Elastic IPs: needs 1, 7 of 7 free" in by_level(found, "ok")


def test_quotas_unreadable_is_a_warning(make_env, clients):
    clients.add("iam", FakeIAM())

    class Denied:
        def get_service_quota(self, **kwargs):
            raise ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "GetServiceQuota")

        get_aws_default_service_quota = get_service_quota

    clients.add("service-quotas", Denied())
    found = checks.remote(make_env(quotas={"vpcs": 1}))
    assert any(w.startswith("could not check quotas:") for w in by_level(found, "warn"))


def test_the_state_bucket(make_env, remote):
    env = make_env(state={"backend": "s3", "config": {"bucket": "b1-state"}})
    assert "state bucket b1-state will be created on first 'suse-demo up'" in by_level(remote(env), "ok")
    boto3.client("s3", region_name="us-east-2").create_bucket(
        Bucket="b1-state", CreateBucketConfiguration={"LocationConstraint": "us-east-2"}
    )
    assert "state bucket b1-state" in by_level(remote(env), "ok")


def test_no_credentials_stops_the_checks(make_env, monkeypatch):
    env = make_env()
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
        monkeypatch.delenv(name)
    (finding,) = checks.remote(env)
    assert finding.level == "error" and finding.message.startswith("no AWS credentials found")


# --- AMIs and images -------------------------------------------------------------------------------


def an_ami(name="demo-image") -> str:
    instance = ec2().run_instances(ImageId=_any_moto_ami(), MinCount=1, MaxCount=1)["Instances"][0]["InstanceId"]
    return ec2().create_image(InstanceId=instance, Name=name)["ImageId"]


def _any_moto_ami() -> str:
    return ec2().describe_images(Owners=["amazon"])["Images"][0]["ImageId"]


def test_describe_amis_skips_ones_it_cannot_see(make_env):
    env = make_env()
    mine = an_ami()
    assert set(aws.describe_amis(env, [mine, "ami-0123456789abcdef0", "ami-bogus"])) == {mine}


IMAGE_INPUTS = {"node.image": {"type": "image", "default": "al2023"}, "node.instance_type": {"type": "string", "default": "t3.small"}}


def test_a_pinned_ami(make_env, remote):
    mine = an_ami()
    found = remote(make_env(inputs=IMAGE_INPUTS, entry={"node": {"image": f"al2023@{mine}"}}))
    assert f"pinned {mine} (demo-image)" in by_level(found, "ok")
    gone = remote(make_env(inputs=IMAGE_INPUTS, entry={"node": {"image": "al2023@ami-0123456789abcdef0"}}))
    assert "pinned ami-0123456789abcdef0 does not exist in us-east-2, or is not shared with this account" in by_level(gone, "error")


def test_a_public_image_by_its_ssm_parameter(make_env, remote):
    """moto publishes the Amazon Linux parameters, as AWS does in every region."""
    found = remote(make_env(inputs=IMAGE_INPUTS))
    (image,) = [m for m in by_level(found, "ok") if m.startswith("image ")]
    assert image.startswith("image al2023 (x86_64): ami-")


def test_the_instance_type_picks_the_architecture(make_env, remote):
    found = remote(make_env(inputs=IMAGE_INPUTS, entry={"node": {"instance_type": "t4g.small"}}))
    assert any(m.startswith("image al2023 (arm64): ami-") for m in by_level(found, "ok"))


def test_a_private_image_must_be_built_in_the_region(make_env, remote):
    env = make_env(inputs=IMAGE_INPUTS, entry={"node": {"image": "harvester"}})
    (missing,) = [m for m in by_level(remote(env), "error") if m.startswith("image ")]
    assert missing == (
        "image harvester (x86_64) for app: SSM parameter /harvester/ami/amd64/latest does not exist in us-east-2. "
        "Build it there (harvester-on-aws `make ami`) or pin an AMI with @ami-…."
    )
    ssm = boto3.client("ssm", region_name="us-east-2")
    ssm.put_parameter(Name="/harvester/ami/amd64/latest", Value="ami-0123456789abcdef0", Type="String")
    (unseen,) = [m for m in by_level(remote(env), "error") if m.startswith("image ")]
    assert "points at ami-0123456789abcdef0, which this account cannot see in us-east-2" in unseen
    ssm.put_parameter(Name="/harvester/ami/amd64/latest", Value=an_ami("harvester-v1.5"), Type="String", Overwrite=True)
    assert any(m.startswith("image harvester (x86_64): ami-") and m.endswith("(harvester-v1.5)") for m in by_level(remote(env), "ok"))


# --- A TTL's actions -----------------------------------------------------------------

TTL_BUCKET = "my-demos-tf-states"


def ttl_record(**fields) -> None:
    """A TTL record in the state bucket, as up writes it."""
    s3 = boto3.client("s3")
    s3.create_bucket(Bucket=TTL_BUCKET, CreateBucketConfiguration={"LocationConstraint": "us-east-2"})
    record = {"after": "8h", "teardown": "aws", "applied": "2026-12-10T09:00:00Z", "expires": "2026-12-10T17:00:00Z", **fields}
    s3.put_object(Bucket=TTL_BUCKET, Key="t1/_demo/ttl.json", Body=json.dumps(record).encode())


@pytest.mark.parametrize(
    ("record", "checked"),
    [
        ({}, True),  # still scheduled: up refreshes it, and clear and down remove it
        ({"last_run": {"at": "2026-12-10T17:04:00Z", "result": "destroyed", "message": ""}}, True),  # down removes the leftovers
        ({"cleared": "2026-12-10T10:00:00Z"}, False),  # ttl clear removed it all
        (None, False),
    ],
)
def test_a_ttl_left_in_aws_is_checked_after_ttl_leaves_the_file(make_env, clients, record, checked):
    env = make_env(state={"backend": "s3", "config": {"bucket": TTL_BUCKET}})  # no ttl: in the file
    if record is not None:
        ttl_record(**record)
    fake = clients.add("iam", FakeIAM(decisions={"scheduler:CreateSchedule": ("implicitDeny", {})}))
    found = checks.permissions(env, CALLER)
    asked = {action for call in fake.calls for action in call["ActionNames"]}
    assert ("scheduler:DeleteSchedule" in asked) is checked
    errors = [f.message for f in found if f.level == "error"]
    assert any("the TTL needs" in m and "scheduler:CreateSchedule" in m for m in errors) is checked


def test_the_ttl_in_the_file_is_checked_before_there_is_a_record(make_env, clients):
    env = make_env(state={"backend": "s3", "config": {"bucket": TTL_BUCKET}}, ttl="8h")
    fake = clients.add("iam", FakeIAM())
    checks.permissions(env, CALLER)  # the bucket does not exist yet: no record to read
    assert "codebuild:CreateProject" in {action for call in fake.calls for action in call["ActionNames"]}
