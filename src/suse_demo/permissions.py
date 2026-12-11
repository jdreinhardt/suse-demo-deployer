"""The AWS actions an environment needs: each component's `permissions:` plus
the tool's own. validate and up simulate them for the caller's role, and
`suse-demo permissions --policy` writes them out as an IAM policy."""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .model import Environment

# What the tool itself calls: validate's checks.
TOOL_ACTIONS = [
    "ec2:DescribeKeyPairs", "ec2:DescribeImages", "ec2:DescribeInstanceTypes", "ec2:DescribeVpcs",
    "ec2:DescribeAddresses", "ec2:DescribeInstances", "servicequotas:GetServiceQuota",
    "servicequotas:GetAWSDefaultServiceQuota", "ssm:GetParameters",
]  # fmt: skip
# Only in a generated policy: the permission check itself, and what suse-demo sweep
# lists and deletes beyond the components' own actions. Simulating them would
# say nothing (the check needs them to run at all) or block up for a command
# it does not run.
POLICY_ONLY_ACTIONS = {
    "the permission check": ["iam:GetRole", "iam:SimulatePrincipalPolicy"],
    # The wizard's pick lists (lookups.py); it falls back to text fields without them.
    "suse-demo new / edit": ["ec2:DescribeRegions", "ec2:DescribeKeyPairs", "s3:ListAllMyBuckets"],
    "suse-demo sweep": [
        "tag:GetResources", "ec2:DeleteVolume",
        # Asking EC2 which listed resources still exist (aws.live_ec2_ids).
        "ec2:DescribeInstances", "ec2:DescribeNatGateways", "ec2:DescribeVolumes", "ec2:DescribeVpcs",
        "ec2:DescribeSubnets", "ec2:DescribeSecurityGroups", "ec2:DescribeSecurityGroupRules",
        "ec2:DescribeRouteTables", "ec2:DescribeInternetGateways", "ec2:DescribeVpcEndpoints",
        "ec2:DescribeAddresses", "ec2:DescribeNetworkInterfaces", "ec2:DescribeManagedPrefixLists",
        # What a TTL's teardown in AWS leaves (ttl_aws.py).
        "scheduler:GetSchedule", "scheduler:DeleteSchedule", "codebuild:DeleteProject",
        "events:DescribeRule", "events:ListTargetsByRule", "events:RemoveTargets", "events:DeleteRule",
        "events:DescribeConnection", "events:DeleteConnection", "events:DescribeApiDestination", "events:DeleteApiDestination",
    ],
}  # fmt: skip
# IAM actions on the roles and instance profiles components create. Their names
# are account-wide, so they carry the environment's name (<env>-...), and these
# are granted, and checked, on <env>-* only.
IAM_ROLE_ACTIONS = {
    "CreateRole", "DeleteRole", "GetRole", "TagRole", "UntagRole", "UpdateRole", "UpdateAssumeRolePolicy", "PassRole",
    "AttachRolePolicy", "DetachRolePolicy", "ListAttachedRolePolicies", "ListRolePolicies",
    "PutRolePolicy", "GetRolePolicy", "DeleteRolePolicy", "ListInstanceProfilesForRole",
}  # fmt: skip
IAM_PROFILE_ACTIONS = {
    "CreateInstanceProfile", "DeleteInstanceProfile", "GetInstanceProfile", "TagInstanceProfile",
    "AddRoleToInstanceProfile", "RemoveRoleFromInstanceProfile",
}  # fmt: skip
# The s3 state backend: the tool's own files and OpenTofu's state and lock
# files, all under <env>/ in the bucket.
S3_BUCKET_ACTIONS = ["s3:ListBucket", "s3:CreateBucket", "s3:PutBucketVersioning", "s3:PutBucketPublicAccessBlock"]
S3_OBJECT_ACTIONS = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"]
# What up, ttl extend, ttl clear and down call for a TTL with teardown: aws
# (ttl_aws.py): the environment's two roles, its CodeBuild project and its
# schedule. The roles are <env>-ttl-*, inside the <env>-* the components' roles use.
TTL_ROLE_ACTIONS = [
    "iam:CreateRole", "iam:GetRole", "iam:TagRole", "iam:UpdateAssumeRolePolicy", "iam:PutRolePolicy",
    "iam:ListRolePolicies", "iam:DeleteRolePolicy", "iam:DeleteRole", "iam:PassRole",
]  # fmt: skip
TTL_PROJECT_ACTIONS = ["codebuild:BatchGetProjects", "codebuild:CreateProject", "codebuild:UpdateProject", "codebuild:DeleteProject"]
TTL_SCHEDULE_ACTIONS = ["scheduler:GetSchedule", "scheduler:CreateSchedule", "scheduler:UpdateSchedule", "scheduler:DeleteSchedule"]
# A TTL's webhook (ttl_notify.py): the rule, the API destination and the
# connection named <env>-ttl-notify, the secret EventBridge keeps the
# connection's header in, and putting events on the default bus (ttl ping).
# Its role and its schedule (<env>-ttl-warn) come under the two lists above.
TTL_RULE_ACTIONS = [
    "events:PutRule", "events:DescribeRule", "events:DeleteRule", "events:PutTargets", "events:RemoveTargets",
    "events:ListTargetsByRule", "events:TagResource",
]  # fmt: skip
TTL_CONNECTION_ACTIONS = ["events:CreateConnection", "events:DescribeConnection", "events:DeleteConnection"]
TTL_DESTINATION_ACTIONS = [
    "events:CreateApiDestination", "events:DescribeApiDestination", "events:UpdateApiDestination", "events:DeleteApiDestination",
]  # fmt: skip
TTL_SECRET_ACTIONS = [
    "secretsmanager:CreateSecret", "secretsmanager:DescribeSecret", "secretsmanager:PutSecretValue",
    "secretsmanager:UpdateSecret", "secretsmanager:DeleteSecret", "secretsmanager:TagResource",
]  # fmt: skip
# Services with no region: aws:RequestedRegion is us-east-1 for them whatever
# region the environment is in, so a region condition would block them.
GLOBAL_SERVICES = {"iam", "route53", "sts", "organizations", "cloudfront"}


@dataclass
class Needs:
    """Every action, who needs it, and the resource it is granted and checked on."""

    owners: dict[str, set[str]] = field(default_factory=dict)  # action -> components, or "the tool"
    resources: dict[str, str | None] = field(default_factory=dict)  # action -> ARN pattern, or None for any
    sids: dict[str, str] = field(default_factory=dict)  # ARN pattern -> policy statement id

    def add(self, action: str, owner: str, resource: str | None = None, sid: str | None = None) -> None:
        if action in self.owners and self.resources.get(action) != resource:
            resource = None  # needed on two different resources: any
        self.owners.setdefault(action, set()).add(owner)
        self.resources[action] = resource
        if resource and sid:
            self.sids[resource] = sid

    def groups(self) -> list[tuple[list[str], str | None]]:
        """Actions grouped by the resource they are checked against (None: any)."""
        by_resource: dict[str | None, list[str]] = {}
        for action in sorted(self.owners):
            by_resource.setdefault(self.resources.get(action), []).append(action)
        return [(actions, resource) for resource, actions in by_resource.items()]

    def by_owner(self) -> dict[str, list[str]]:
        result: dict[str, list[str]] = {}
        for action in sorted(self.owners):
            for owner in self.owners[action]:
                result.setdefault(owner, []).append(action)
        return dict(sorted(result.items(), key=lambda item: (item[0].startswith(("the ", "demo ")), item[0])))


def partition(region: str) -> str:
    if region.startswith("cn-"):
        return "aws-cn"
    if region.startswith("us-gov-"):
        return "aws-us-gov"
    return "aws"


def ttl_in_aws(env: Environment, record: dict | None = None) -> bool:
    """Whether env has, or is to have, a TTL's pieces in AWS (ttl_aws.py): its
    file asks for teardown: aws, or its TTL record (ttl.json, as a dict) says a
    teardown in AWS is still scheduled or left its pieces behind. Either way
    up, ttl extend, ttl clear or down acts on them. A cleared record does not
    count: ttl clear removed them."""
    if env.backend != "s3":
        return False
    if env.ttl is not None and env.ttl.teardown == "aws":
        return True
    return bool(record) and record.get("teardown") == "aws" and not record.get("cleared")


def webhook_in_aws(env: Environment, record: dict | None = None) -> bool:
    """Whether env has, or is to have, a TTL webhook's pieces (ttl_notify.py):
    its file sets ttl.notify, or its TTL record says an up created them."""
    if env.backend != "s3":
        return False
    if env.ttl is not None and env.ttl.notify is not None and env.ttl.teardown == "aws":
        return True
    return bool(record) and bool(record.get("webhook"))


def needed(
    env: Environment,
    names: list[str] | set[str] | None = None,
    for_policy: bool = False,
    account: str = "*",
    ttl: bool | None = None,
    webhook: bool | None = None,
) -> Needs:
    """What the components in names (default: every enabled one) and the tool need.

    for_policy adds what a policy should grant but a check should not ask
    about (see POLICY_ONLY_ACTIONS). account goes in IAM ARNs: a policy can use
    "*", the simulator needs the real one. ttl says whether to add what a TTL
    with teardown: aws needs: by default, when the file asks for one; callers
    that have the TTL record pass ttl_in_aws(env, record), which also covers
    a teardown still scheduled after ttl: left the file. webhook is the same
    for ttl.notify's pieces (webhook_in_aws)."""
    part = partition(env.region)
    iam = f"arn:{part}:iam::{account}"
    needs = Needs()
    for name, config in env.enabled().items():
        if names is None or name in names:
            for action in config.definition.permissions:
                service, _, verb = action.partition(":")
                if service == "iam" and verb in IAM_ROLE_ACTIONS:
                    needs.add(action, name, f"{iam}:role/{env.name}-*", "DemoRoles")
                elif service == "iam" and verb in IAM_PROFILE_ACTIONS:
                    needs.add(action, name, f"{iam}:instance-profile/{env.name}-*", "DemoInstanceProfiles")
                elif action == "iam:CreateServiceLinkedRole":
                    needs.add(action, name, f"{iam}:role/aws-service-role/*", "DemoServiceLinkedRoles")
                else:
                    needs.add(action, name)
    for action in TOOL_ACTIONS:
        needs.add(action, "the tool")
    if for_policy:
        for owner, actions in POLICY_ONLY_ACTIONS.items():
            for action in actions:
                needs.add(action, owner)
    if (ttl_in_aws(env) if ttl is None else ttl) and env.backend == "s3":
        for action in TTL_ROLE_ACTIONS:
            needs.add(action, "the TTL", f"{iam}:role/{env.name}-*", "DemoRoles")
        for action in TTL_PROJECT_ACTIONS:
            needs.add(action, "the TTL", f"arn:{part}:codebuild:{env.region}:{account}:project/{env.name}-ttl", "DemoTtlProject")
        for action in TTL_SCHEDULE_ACTIONS:  # <env>-ttl, and the webhook's <env>-ttl-warn
            needs.add(action, "the TTL", f"arn:{part}:scheduler:{env.region}:{account}:schedule/default/{env.name}-ttl*", "DemoTtlSchedule")
    if (webhook_in_aws(env) if webhook is None else webhook) and env.backend == "s3":
        events = f"arn:{part}:events:{env.region}:{account}"
        hook = f"{env.name}-ttl-notify"
        for action in TTL_RULE_ACTIONS:
            needs.add(action, "the TTL", f"{events}:rule/{hook}", "DemoTtlRule")
        for action in TTL_CONNECTION_ACTIONS:
            needs.add(action, "the TTL", f"{events}:connection/{hook}/*", "DemoTtlConnection")
        for action in TTL_DESTINATION_ACTIONS:
            needs.add(action, "the TTL", f"{events}:api-destination/{hook}/*", "DemoTtlApiDestination")
        needs.add("events:PutEvents", "the TTL", f"{events}:event-bus/default", "DemoTtlBus")
        secret = f"arn:{part}:secretsmanager:{env.region}:{account}:secret:events!connection/{hook}/*"
        for action in TTL_SECRET_ACTIONS:
            needs.add(action, "the TTL", secret, "DemoTtlSecret")
    if env.backend == "s3":
        # Bucket policies are often limited to the bucket, so simulate (and
        # grant) against it rather than "*".
        bucket = env.state["config"]["bucket"]
        arn = f"arn:{part}:s3:::{bucket}"
        for action in S3_BUCKET_ACTIONS:
            needs.add(action, "the state backend", arn, "DemoStateBucket")
        for action in S3_OBJECT_ACTIONS:
            needs.add(action, "the state backend", f"{arn}/{env.name}/*", "DemoStateObjects")
    return needs


def policy(env: Environment, needs: Needs) -> dict:
    """An identity policy granting needs: regional actions in the environment's
    region only, global ones (IAM, Route 53) anywhere, IAM roles and instance
    profiles named <env>-* only, and the state bucket's actions on the bucket
    and the environment's prefix in it."""
    regional, global_, scoped = [], [], {}
    for actions, resource in needs.groups():
        if resource:
            scoped.setdefault(resource, []).extend(actions)
            continue
        for action in actions:
            (global_ if action.split(":")[0] in GLOBAL_SERVICES else regional).append(action)
    statements = []
    if regional:
        statements.append(
            {
                "Sid": "DemoRegional",
                "Effect": "Allow",
                "Action": regional,
                "Resource": "*",
                "Condition": {"StringEquals": {"aws:RequestedRegion": env.region}},
            }
        )
    if global_:
        statements.append({"Sid": "DemoGlobal", "Effect": "Allow", "Action": global_, "Resource": "*"})
    for resource, actions in sorted(scoped.items(), key=lambda item: needs.sids.get(item[0], item[0])):
        statements.append({"Sid": needs.sids.get(resource, "DemoScoped"), "Effect": "Allow", "Action": actions, "Resource": resource})
    return {"Version": "2012-10-17", "Statement": statements}


# --- What CloudTrail says the stages called -----------------------------------

# Stages tag their calls app/demo.<env>.<component>.<stage> (see StageRun.base_env)
# and the tool its own app/demo.tool.<env> (aws.boto_session).
STAGE_TAG = re.compile(r"app/demo\.([a-z][a-z0-9-]*)\.([a-z][a-z0-9-]*)\.(\S+)")
TOOL_TAG = re.compile(r"app/demo\.tool\.([a-z][a-z0-9-]*)(?:\s|$)")
# CloudTrail names a service by its endpoint; IAM by its own prefix. Where they differ:
SERVICE_PREFIX = {"tagging": "tag", "monitoring": "cloudwatch", "email": "ses", "ecr": "ecr"}
# Allowed to everyone, or only what this report itself calls.
IGNORED = {"sts:GetCallerIdentity", "cloudtrail:LookupEvents"}
DENIED = {"AccessDenied", "AccessDeniedException", "UnauthorizedOperation", "Client.UnauthorizedOperation", "Client.AccessDenied"}


def event_action(event: dict) -> str | None:
    """The IAM action a CloudTrail event was, or None for one that needs no permission."""
    service = event.get("eventSource", "").removesuffix(".amazonaws.com").removeprefix("api.")
    service = SERVICE_PREFIX.get(service, service)
    # Some services version the event name: CreateFunction20150331, ...2020_05_31.
    name = re.sub(r"(\d{8}|\d{4}_\d{2}_\d{2})(v\d+)?$", "", event.get("eventName", ""))
    action = f"{service}:{name}"
    if not name or service == "signin" or action in IGNORED:
        return None
    return action


def event_owner(event: dict, env_name: str) -> str | None:
    """ "<component>.<stage>" for a call one of env_name's stages made, "the tool"
    for the tool's own, None for anything else (another environment, the console)."""
    agent = event.get("userAgent", "")
    if found := STAGE_TAG.search(agent):
        return f"{found[2]}.{found[3]}" if found[1] == env_name else None
    if found := TOOL_TAG.search(agent):
        return "the tool" if found[1] == env_name else None
    return None


@dataclass
class Usage:
    """What one component (or the tool) was seen calling."""

    calls: Counter = field(default_factory=Counter)  # action -> calls
    denied: Counter = field(default_factory=Counter)  # action -> calls refused
    stages: set[str] = field(default_factory=set)


def usage(events, env: Environment) -> tuple[dict[str, Usage], int]:
    """{component or "the tool": Usage} from CloudTrail events, and how many
    events belonged to this environment. Calls on the state bucket are left out:
    they are the state backend's, whichever stage's OpenTofu made them."""
    bucket = (env.state.get("config") or {}).get("bucket") if env.backend == "s3" else None
    found: dict[str, Usage] = {}
    ours = 0
    for event in events:
        owner = event_owner(event, env.name)
        action = event_action(event)
        if owner is None or action is None:
            continue
        if bucket and action.startswith("s3:") and (event.get("requestParameters") or {}).get("bucketName") == bucket:
            continue
        ours += 1
        name = owner if owner == "the tool" else owner.split(".", 1)[0]
        entry = found.setdefault(name, Usage())
        entry.calls[action] += 1
        if owner != "the tool":
            entry.stages.add(owner)
        if event.get("errorCode") in DENIED:
            entry.denied[action] += 1
    return found, ours


def declared(env: Environment, owner: str) -> set[str]:
    """What owner (a component, or "the tool") lists."""
    if owner == "the tool":
        everything = set(TOOL_ACTIONS) | set(S3_BUCKET_ACTIONS) | set(S3_OBJECT_ACTIONS)
        for actions in POLICY_ONLY_ACTIONS.values():
            everything.update(actions)
        return everything
    return set(env.components[owner].definition.permissions)
