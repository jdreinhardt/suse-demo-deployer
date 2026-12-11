"""AWS calls the tool makes itself (boto3): the state bucket, preflight checks and sweep."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import boto3
import botocore.session
from botocore.exceptions import BotoCoreError, ClientError, NoCredentialsError

from .errors import DemoError

if TYPE_CHECKING:
    from .model import Environment


NO_CREDENTIALS = (
    "no AWS credentials found. Set aws.profile in the environment file, or AWS_PROFILE or "
    "AWS_ACCESS_KEY_ID in your shell, and sign in to that profile if it needs it "
    '(see "AWS credentials" in the README).'
)


def boto_session(profile: str | None, region: str, env_name: str) -> boto3.Session:
    """A session whose calls carry app/demo.tool.<env> in their user agent, as
    stages tag theirs (see permissions.TOOL_TAG)."""
    core = botocore.session.Session()
    core.set_config_variable("user_agent_appid", f"demo.tool.{env_name}")
    return boto3.Session(botocore_session=core, profile_name=profile, region_name=region)


def session(env: Environment) -> boto3.Session:
    return boto_session(env.aws.get("profile"), env.region, env.name)


def error_code(exc: ClientError) -> str:
    return exc.response.get("Error", {}).get("Code", "")


def identity(env: Environment) -> dict:
    try:
        return session(env).client("sts").get_caller_identity()
    except NoCredentialsError:
        raise DemoError(NO_CREDENTIALS) from None
    except (ClientError, BotoCoreError) as exc:
        raise DemoError(f"AWS credentials do not work: {exc}") from None


def ensure_bucket(env: Environment, bucket: str, region: str) -> bool:
    """Creates the state bucket (versioned, private) if missing. True if it was created."""
    s3 = session(env).client("s3", region_name=region)
    try:
        s3.head_bucket(Bucket=bucket)
        return False
    except ClientError as exc:
        if error_code(exc) not in ("404", "NoSuchBucket", "NotFound"):
            raise DemoError(f"state bucket {bucket} exists but is not accessible ({error_code(exc)}); is it in another account?") from None
    kwargs = {"Bucket": bucket}
    if region != "us-east-1":
        kwargs["CreateBucketConfiguration"] = {"LocationConstraint": region}
    s3.create_bucket(**kwargs)
    s3.put_bucket_versioning(Bucket=bucket, VersioningConfiguration={"Status": "Enabled"})
    s3.put_public_access_block(
        Bucket=bucket,
        PublicAccessBlockConfiguration={
            "BlockPublicAcls": True,
            "IgnorePublicAcls": True,
            "BlockPublicPolicy": True,
            "RestrictPublicBuckets": True,
        },
    )
    return True


def keypair_exists(env: Environment) -> bool:
    try:
        session(env).client("ec2").describe_key_pairs(KeyNames=[env.aws["keypair"]])
        return True
    except ClientError as exc:
        if error_code(exc) == "InvalidKeyPair.NotFound":
            return False
        raise


# --- IAM permissions ---------------------------------------------------------


def policy_principal(env: Environment, caller_arn: str) -> str | None:
    """The IAM ARN whose policies apply to the caller, for the policy simulator.

    An assumed role (SSO included) is simulated as its role, whose path STS
    leaves out, so it is read with iam:GetRole. None for the root user, which
    no policy limits."""
    kind = caller_arn.split(":", 5)[-1]
    if kind == "root":
        return None
    if kind.startswith("user/"):
        return caller_arn
    if kind.startswith("assumed-role/"):
        role = kind.split("/")[1]
        return session(env).client("iam").get_role(RoleName=role)["Role"]["Arn"]
    raise DemoError(f"cannot check the permissions of {caller_arn}: only IAM users and roles can be simulated")


def simulate(env: Environment, principal: str, actions: list[str], resources: list[str] | None = None) -> dict[str, str]:
    """{action: why it is refused} for the actions principal may not run; allowed ones are left out.

    Uses iam:SimulatePrincipalPolicy, which applies the principal's own policies,
    its permissions boundary and the Organizations SCPs over the account, with
    aws:RequestedRegion set to the environment's region."""
    iam = session(env).client("iam")
    refused: dict[str, str] = {}
    context = [{"ContextKeyName": "aws:RequestedRegion", "ContextKeyValues": [env.region], "ContextKeyType": "string"}]
    for start in range(0, len(actions), 50):
        kwargs = {"PolicySourceArn": principal, "ActionNames": actions[start : start + 50], "ContextEntries": context}
        if resources:
            kwargs["ResourceArns"] = resources
        for page in iam.get_paginator("simulate_principal_policy").paginate(**kwargs):
            for result in page["EvaluationResults"]:
                if result["EvalDecision"] == "allowed":
                    continue
                if result.get("OrganizationsDecisionDetail", {}).get("AllowedByOrganizations") is False:
                    why = "denied by an Organizations SCP"
                elif result.get("PermissionsBoundaryDecisionDetail", {}).get("AllowedByPermissionsBoundary") is False:
                    why = "outside the permissions boundary"
                elif result["EvalDecision"] == "explicitDeny":
                    why = "explicitly denied"
                else:
                    why = "not granted"
                refused[result["EvalActionName"]] = why
    return refused


def trail_events(env: Environment, user: str, start, end, region: str, progress=None):
    """CloudTrail management events by user (an IAM user name, or the session
    name of an assumed role) between start and end, from region's event history.

    LookupEvents allows two calls a second, so the client backs off adaptively;
    progress(count) is called after each page."""
    from botocore.config import Config

    client = session(env).client("cloudtrail", region_name=region, config=Config(retries={"mode": "adaptive", "max_attempts": 12}))
    kwargs = {
        "StartTime": start,
        "EndTime": end,
        "LookupAttributes": [{"AttributeKey": "Username", "AttributeValue": user}],
        "MaxResults": 50,
    }
    count = 0
    while True:
        page = client.lookup_events(**kwargs)
        for event in page["Events"]:
            count += 1
            yield json.loads(event["CloudTrailEvent"])
        if progress:
            progress(count)
        if not page.get("NextToken"):
            return
        kwargs["NextToken"] = page["NextToken"]


# Service Quotas codes for the per-region limits a demo environment uses.
QUOTA_CODES = {
    "vpcs": ("vpc", "L-F678F1CE", "VPCs per region"),
    "eips": ("ec2", "L-0263D0A3", "EC2-VPC Elastic IPs"),
}


def quota_usage(env: Environment) -> dict[str, tuple[int, int, int]]:
    """{resource: (limit, in use by others, in use by this env)}."""
    sess = session(env)
    ec2 = sess.client("ec2")
    quotas = sess.client("service-quotas")
    result = {}
    tag = "demo:env"

    def mine(tags: list[dict] | None) -> bool:
        return any(t["Key"] == tag and t["Value"] == env.name for t in tags or [])

    vpcs = ec2.describe_vpcs()["Vpcs"]
    addresses = ec2.describe_addresses()["Addresses"]
    used = {
        "vpcs": ([v for v in vpcs if not v.get("IsDefault")], vpcs),
        "eips": (addresses, addresses),
    }
    for key, (service, code, _label) in QUOTA_CODES.items():
        try:
            limit = int(quotas.get_service_quota(ServiceCode=service, QuotaCode=code)["Quota"]["Value"])
        except ClientError:
            limit = int(quotas.get_aws_default_service_quota(ServiceCode=service, QuotaCode=code)["Quota"]["Value"])
        _counted, all_items = used[key]
        ours = sum(1 for item in all_items if mine(item.get("Tags")))
        result[key] = (limit, len(all_items) - ours, ours)
    return result


def describe_amis(env: Environment, ami_ids: list[str]) -> dict[str, dict]:
    """The pinned AMIs that exist and are visible to this account, by id."""
    if not ami_ids:
        return {}
    ec2 = session(env).client("ec2")
    found = {}
    # One call per AMI: DescribeImages fails the whole call when any id is malformed or unknown.
    for ami in ami_ids:
        try:
            images = ec2.describe_images(ImageIds=[ami], IncludeDeprecated=True)["Images"]
        except ClientError as exc:
            if error_code(exc).startswith("InvalidAMIID"):
                continue
            raise
        if images:
            found[ami] = images[0]
    return found


# EC2 resource types the tagging API keeps listing after deletion, with how
# to ask EC2 whether they still exist. Filters, not ID parameters: asking for
# a fully deleted ID by ID is an error (NatGatewayNotFound and the like), while
# a filter just matches nothing. (describe call, filter, result key, id key,
# state path, states that mean gone)
_EC2_LIVE_CHECKS = {
    "instance": ("describe_instances", "instance-id", None, "InstanceId", ("State", "Name"), {"terminated", "shutting-down"}),
    "natgateway": ("describe_nat_gateways", "nat-gateway-id", "NatGateways", "NatGatewayId", ("State",), {"deleted", "deleting"}),
    "volume": ("describe_volumes", "volume-id", "Volumes", "VolumeId", ("State",), {"deleted", "deleting"}),
    "vpc": ("describe_vpcs", "vpc-id", "Vpcs", "VpcId", None, set()),
    "subnet": ("describe_subnets", "subnet-id", "Subnets", "SubnetId", None, set()),
    "security-group": ("describe_security_groups", "group-id", "SecurityGroups", "GroupId", None, set()),
    "security-group-rule": (
        "describe_security_group_rules",
        "security-group-rule-id",
        "SecurityGroupRules",
        "SecurityGroupRuleId",
        None,
        set(),
    ),
    "route-table": ("describe_route_tables", "route-table-id", "RouteTables", "RouteTableId", None, set()),
    "internet-gateway": ("describe_internet_gateways", "internet-gateway-id", "InternetGateways", "InternetGatewayId", None, set()),
    "vpc-endpoint": (
        "describe_vpc_endpoints",
        "vpc-endpoint-id",
        "VpcEndpoints",
        "VpcEndpointId",
        ("State",),
        {"deleted", "deleting", "Deleted", "Deleting"},
    ),
    "elastic-ip": ("describe_addresses", "allocation-id", "Addresses", "AllocationId", None, set()),
    "network-interface": ("describe_network_interfaces", "network-interface-id", "NetworkInterfaces", "NetworkInterfaceId", None, set()),
    "prefix-list": (
        "describe_managed_prefix_lists",
        "prefix-list-id",
        "PrefixLists",
        "PrefixListId",
        ("State",),
        {"delete-complete", "delete-in-progress"},
    ),
}


def _ec2_type_and_id(arn: str) -> tuple[str, str] | None:
    """('instance', 'i-123') from an EC2 ARN; None for other services."""
    parts = arn.split(":", 5)
    if len(parts) < 6 or parts[2] != "ec2" or "/" not in parts[5]:
        return None
    kind, ident = parts[5].split("/", 1)
    return kind, ident


def live_ec2_ids(ec2, kind: str, ids: list[str]) -> set[str] | None:
    """The ids of this kind EC2 still has; None when it cannot be asked."""
    method, filter_name, key, id_key, state_path, gone_states = _EC2_LIVE_CHECKS[kind]
    live: set[str] = set()
    try:
        for start in range(0, len(ids), 100):
            response = getattr(ec2, method)(Filters=[{"Name": filter_name, "Values": ids[start : start + 100]}])
            if key is None:  # describe_instances nests them in reservations
                items = [i for r in response["Reservations"] for i in r["Instances"]]
            else:
                items = response[key]
            for item in items:
                state = item
                for step in state_path or ():
                    state = state.get(step, {}) if isinstance(state, dict) else state
                if state_path and state in gone_states:
                    continue
                live.add(item[id_key])
    except (ClientError, BotoCoreError):
        return None
    return live


GLOBAL_SERVICES = {"iam", "route53"}


def _tagged_arns(sess: boto3.Session, name: str, region: str) -> list[str]:
    tagging = sess.client("resourcegroupstaggingapi", region_name=region)
    arns: list[str] = []
    for page in tagging.get_paginator("get_resources").paginate(TagFilters=[{"Key": "demo:env", "Values": [name]}]):
        arns.extend(r["ResourceARN"] for r in page["ResourceTagMappingList"])
    return arns


def tagged_resources(env: Environment) -> list[str]:
    """ARNs still tagged demo:env=<name> in the region (and global ones), minus ones EC2 reports as gone."""
    sess = session(env)
    arns = _tagged_arns(sess, env.name, env.region)
    # Global resources (IAM, Route 53) are listed from us-east-1 only.
    if env.region != "us-east-1":
        try:
            arns.extend(a for a in _tagged_arns(sess, env.name, "us-east-1") if a.split(":")[2] in GLOBAL_SERVICES)
        except (ClientError, BotoCoreError):
            pass  # an account that blocks us-east-1: the regional list still stands
    return list(dict.fromkeys(without_gone(sess, arns) + ttl_untagged(sess, env.name)))


def without_gone(sess: boto3.Session, arns: list[str]) -> list[str]:
    """arns, less the EC2 ones EC2 confirms are gone: the tagging API keeps
    listing deleted resources for up to an hour. Anything it cannot confirm stays."""
    ec2 = sess.client("ec2")
    by_kind: dict[str, list[str]] = {}
    for arn in arns:
        if (parsed := _ec2_type_and_id(arn)) and parsed[0] in _EC2_LIVE_CHECKS:
            by_kind.setdefault(parsed[0], []).append(parsed[1])
    gone: set[str] = set()
    for kind, ids in by_kind.items():
        live = live_ec2_ids(ec2, kind, ids)
        if live is not None:
            gone.update(i for i in ids if i not in live)
    return [a for a in arns if not ((parsed := _ec2_type_and_id(a)) and parsed[1] in gone)]


def ttl_untagged(sess: boto3.Session, name: str) -> list[str]:
    """The environment's TTL pieces found by their names (ttl_aws.py,
    ttl_notify.py): the teardown's and the warning's schedules and the
    webhook's API destination and connection, which cannot be tagged, and its
    rule, which is, so a sweep without tag:GetResources still finds it. Their
    ARNs; none where there is none, or no permission to look."""
    found = []
    scheduler = sess.client("scheduler")
    for schedule in (f"{name}-ttl", f"{name}-ttl-warn"):
        try:
            found.append(scheduler.get_schedule(Name=schedule, GroupName="default")["Arn"])
        except (ClientError, BotoCoreError):
            pass
    events = sess.client("events")
    for describe, key in (
        (events.describe_rule, "Arn"),
        (events.describe_api_destination, "ApiDestinationArn"),
        (events.describe_connection, "ConnectionArn"),
    ):
        try:
            found.append(describe(Name=f"{name}-ttl-notify")[key])
        except (ClientError, BotoCoreError):
            pass
    return found


def tagged_by_env(sess: boto3.Session, region: str) -> dict[str, dict[str, dict[str, str]]]:
    """Everything in region tagged demo:env, whatever its value: for each
    environment name, each ARN with its tags. sweep --orphans reads this."""
    tagging = sess.client("resourcegroupstaggingapi", region_name=region)
    found: dict[str, dict[str, dict[str, str]]] = {}
    for page in tagging.get_paginator("get_resources").paginate(TagFilters=[{"Key": "demo:env"}]):
        for mapping in page["ResourceTagMappingList"]:
            tags = {tag["Key"]: tag["Value"] for tag in mapping.get("Tags") or []}
            found.setdefault(tags.get("demo:env", ""), {})[mapping["ResourceARN"]] = tags
    return found
