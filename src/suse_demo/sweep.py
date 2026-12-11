"""Deleting what 'suse-demo sweep' finds: resources still tagged demo:env=<name>.

The tag is the only thing that marks a resource as the environment's, so only
what the tagging API lists is touched. Deletion runs in dependency order
(instances and load balancers before the network they sit in, the VPC last)
and retries a delete AWS refuses because something still depends on it: an
instance's network interface lingers for a minute after it terminates, an
endpoint's for longer.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass

import boto3
from botocore.exceptions import BotoCoreError, ClientError, WaiterError

from .aws import error_code, live_ec2_ids

# Errors that mean "not yet": something still depends on the resource, and
# that something is usually on its way out.
RETRY_CODES = {
    "DependencyViolation",
    "ResourceInUse",
    "InvalidNetworkInterface.InUse",
    "InvalidIPAddress.InUse",
    "VolumeInUse",
    "IncorrectState",
    "DeleteConflict",
    "PriorRequestNotComplete",
}
RETRY_FOR = 300  # seconds a single delete keeps retrying
RETRY_EVERY = 10


@dataclass(frozen=True)
class Resource:
    arn: str
    service: str
    kind: str
    id: str

    @property
    def label(self) -> str:
        return f"{self.kind} {self.id}"


def parse(arn: str) -> Resource:
    parts = arn.split(":", 5)
    service = parts[2] if len(parts) > 2 else "?"
    tail = parts[5] if len(parts) > 5 else ""
    kind, _, rest = tail.partition("/")
    if service == "elasticloadbalancing":
        # loadbalancer/net/<name>/<id>: the API wants the whole ARN
        return Resource(arn, service, kind, arn)
    if service == "iam":
        # role/<path>/<name>: the API wants the name
        return Resource(arn, service, kind, rest.rsplit("/", 1)[-1])
    return Resource(arn, service, kind, rest)


def _gone(exc: ClientError) -> bool:
    code = error_code(exc)
    return "NotFound" in code or code in {"NoSuchEntity", "NoSuchHostedZone", "InvalidAllocationID.NotFound"}


class Sweeper:
    def __init__(self, session: boto3.Session, say: Callable[[str], None]):
        self.session = session
        self.say = say
        self.ec2 = session.client("ec2")
        self.failed: list[tuple[Resource, str]] = []
        self.deleted: list[Resource] = []

    # --- Plumbing ---

    def _attempt(self, resource: Resource, action: Callable[[], None]) -> bool:
        """Runs one delete, retrying while AWS reports a dependency. True when it is gone."""
        deadline = time.monotonic() + RETRY_FOR
        waited = False
        while True:
            try:
                action()
                self.deleted.append(resource)
                self.say(f"  deleted {resource.label}")
                return True
            except ClientError as exc:
                if _gone(exc):
                    self.deleted.append(resource)
                    self.say(f"  {resource.label} was already gone")
                    return True
                if error_code(exc) in RETRY_CODES and time.monotonic() < deadline:
                    if not waited:
                        self.say(f"  {resource.label}: {error_code(exc)}, waiting for its dependants to go")
                        waited = True
                    time.sleep(RETRY_EVERY)
                    continue
                return self._fail(resource, str(exc))
            except (BotoCoreError, WaiterError) as exc:
                return self._fail(resource, str(exc))

    def _fail(self, resource: Resource, message: str) -> bool:
        self.failed.append((resource, message))
        self.say(f"  [red]failed[/red] {resource.label}: {message}")
        return False

    def _wait_gone(self, kind: str, items: list[Resource], what: str) -> None:
        """Polls EC2 until none of these are live. Not boto3's waiters: they
        fail on an id that has already vanished from the API."""
        if not items:
            return
        self.say(f"  waiting for {len(items)} {what} to go")
        ids = [r.id for r in items]
        deadline = time.monotonic() + RETRY_FOR
        while time.monotonic() < deadline:
            live = live_ec2_ids(self.ec2, kind, ids)
            if live == set():
                return
            time.sleep(RETRY_EVERY)
        self.say(f"  [yellow]{what} still not gone after {RETRY_FOR // 60} minutes; carrying on[/yellow]")

    # --- Kinds, in the order they are deleted ---

    def eks(self, clusters: list[Resource], nodegroups: list[Resource]) -> None:
        """Node groups first (EKS refuses to delete a cluster that has any), then
        the cluster, which takes its add-ons and access entries with it. Waits on
        each, since the node group's instances and the cluster's ENIs hold the
        subnets and security groups deleted later."""
        eks = self.session.client("eks")
        names = {r.id for r in clusters}
        groups: dict[str, list[Resource]] = {}
        for r in nodegroups:
            cluster, _, rest = r.id.partition("/")
            groups.setdefault(cluster, []).append(Resource(r.arn, r.service, r.kind, rest.split("/", 1)[0]))
        for name in names:
            try:
                for page in eks.get_paginator("list_nodegroups").paginate(clusterName=name):
                    for group in page["nodegroups"]:
                        if all(g.id != group for g in groups.get(name, [])):
                            groups.setdefault(name, []).append(Resource(f"{name}/{group}", "eks", "nodegroup", group))
            except ClientError as exc:
                if not _gone(exc):
                    self.say(f"  could not list node groups of {name}: {exc}")
        wait = {"Delay": 15, "MaxAttempts": 80}
        for cluster, items in groups.items():
            done = [g for g in items if self._attempt(g, lambda g=g, c=cluster: eks.delete_nodegroup(clusterName=c, nodegroupName=g.id))]
            if done:
                self.say(f"  waiting for {len(done)} node group(s) of {cluster} to go")
            for g in done:
                try:
                    eks.get_waiter("nodegroup_deleted").wait(clusterName=cluster, nodegroupName=g.id, WaiterConfig=wait)
                except WaiterError as exc:
                    self.say(f"  [yellow]node group {g.id} still not gone: {exc}; carrying on[/yellow]")
        for r in clusters:
            if self._attempt(r, lambda r=r: eks.delete_cluster(name=r.id)):
                self.say(f"  waiting for EKS cluster {r.id} to go")
                try:
                    eks.get_waiter("cluster_deleted").wait(name=r.id, WaiterConfig=wait)
                except WaiterError as exc:
                    self.say(f"  [yellow]EKS cluster {r.id} still not gone: {exc}; carrying on[/yellow]")

    def launch_templates(self, items: list[Resource]) -> None:
        for r in items:
            self._attempt(r, lambda r=r: self.ec2.delete_launch_template(LaunchTemplateId=r.id))

    def instances(self, items: list[Resource]) -> None:
        done = [r for r in items if self._attempt(r, lambda r=r: self.ec2.terminate_instances(InstanceIds=[r.id]))]
        self._wait_gone("instance", done, "instance(s)")

    def load_balancers(self, items: list[Resource]) -> None:
        elb = self.session.client("elbv2")
        done = [r for r in items if self._attempt(r, lambda r=r: elb.delete_load_balancer(LoadBalancerArn=r.id))]
        if done:
            self.say(f"  waiting for {len(done)} load balancer(s) to go")
            try:
                elb.get_waiter("load_balancers_deleted").wait(
                    LoadBalancerArns=[r.id for r in done], WaiterConfig={"Delay": 10, "MaxAttempts": RETRY_FOR // 10}
                )
            except WaiterError as exc:
                self.say(f"  [yellow]load balancers still not gone: {exc}; carrying on[/yellow]")

    def listeners(self, items: list[Resource]) -> None:
        elb = self.session.client("elbv2")
        for r in items:
            self._attempt(r, lambda r=r: elb.delete_listener(ListenerArn=r.id))

    def target_groups(self, items: list[Resource]) -> None:
        elb = self.session.client("elbv2")
        for r in items:
            self._attempt(r, lambda r=r: elb.delete_target_group(TargetGroupArn=r.id))

    def nat_gateways(self, items: list[Resource]) -> None:
        done = [r for r in items if self._attempt(r, lambda r=r: self.ec2.delete_nat_gateway(NatGatewayId=r.id))]
        self._wait_gone("natgateway", done, "NAT gateway(s)")

    def vpc_endpoints(self, items: list[Resource]) -> None:
        done = [r for r in items if self._attempt(r, lambda r=r: _check_unsuccessful(self.ec2.delete_vpc_endpoints(VpcEndpointIds=[r.id])))]
        self._wait_gone("vpc-endpoint", done, "VPC endpoint(s)")

    def elastic_ips(self, items: list[Resource]) -> None:
        for r in items:

            def release(r=r):
                found = self.ec2.describe_addresses(AllocationIds=[r.id])["Addresses"]
                if found and found[0].get("AssociationId"):
                    self.ec2.disassociate_address(AssociationId=found[0]["AssociationId"])
                self.ec2.release_address(AllocationId=r.id)

            self._attempt(r, release)

    def network_interfaces(self, items: list[Resource]) -> None:
        for r in items:
            self._attempt(r, lambda r=r: self.ec2.delete_network_interface(NetworkInterfaceId=r.id))

    def volumes(self, items: list[Resource]) -> None:
        for r in items:
            self._attempt(r, lambda r=r: self.ec2.delete_volume(VolumeId=r.id))

    def security_groups(self, groups: list[Resource], rules: list[Resource]) -> None:
        group_ids = {r.id for r in groups}
        # Which group each tagged rule is in, asked before the groups are emptied.
        rule_group: dict[str, str] = {}
        if rules:
            try:
                found = self.ec2.describe_security_group_rules(
                    Filters=[{"Name": "security-group-rule-id", "Values": [r.id for r in rules]}]
                )
                rule_group = {x["SecurityGroupRuleId"]: x["GroupId"] for x in found["SecurityGroupRules"]}
            except ClientError:
                pass
        # A group referenced by another group's rule cannot go, so empty them
        # all first. Their rules go with them.
        for r in groups:
            try:
                rules_of = self.ec2.describe_security_group_rules(Filters=[{"Name": "group-id", "Values": [r.id]}])["SecurityGroupRules"]
                _revoke(self.ec2, r.id, rules_of)
            except ClientError as exc:
                if not _gone(exc):
                    self.say(f"  [yellow]could not empty {r.label} first: {exc}[/yellow]")
        # Rules tagged on their own, in groups that stay.
        for r in rules:
            if rule_group.get(r.id) in group_ids:
                self.deleted.append(r)
                self.say(f"  removed {r.label} with its group")
                continue

            def revoke(r=r):
                found = self.ec2.describe_security_group_rules(SecurityGroupRuleIds=[r.id])["SecurityGroupRules"]
                if found and found[0]["GroupId"] not in group_ids:
                    _revoke(self.ec2, found[0]["GroupId"], found)

            self._attempt(r, revoke)
        for r in groups:

            def delete(r=r):
                found = self.ec2.describe_security_groups(Filters=[{"Name": "group-id", "Values": [r.id]}])["SecurityGroups"]
                if found and found[0]["GroupName"] == "default":
                    raise _Skip("a VPC's default security group; it goes with the VPC")
                self.ec2.delete_security_group(GroupId=r.id)

            self._attempt_skippable(r, delete)

    def route_tables(self, items: list[Resource]) -> None:
        for r in items:

            def delete(r=r):
                found = self.ec2.describe_route_tables(RouteTableIds=[r.id])["RouteTables"]
                for assoc in found[0].get("Associations", []) if found else []:
                    if assoc.get("Main"):
                        raise _Skip("the VPC's main route table; it goes with the VPC")
                    self.ec2.disassociate_route_table(AssociationId=assoc["RouteTableAssociationId"])
                self.ec2.delete_route_table(RouteTableId=r.id)

            self._attempt_skippable(r, delete)

    def internet_gateways(self, items: list[Resource]) -> None:
        for r in items:

            def delete(r=r):
                found = self.ec2.describe_internet_gateways(InternetGatewayIds=[r.id])["InternetGateways"]
                for attachment in found[0].get("Attachments", []) if found else []:
                    self.ec2.detach_internet_gateway(InternetGatewayId=r.id, VpcId=attachment["VpcId"])
                self.ec2.delete_internet_gateway(InternetGatewayId=r.id)

            self._attempt(r, delete)

    def subnets(self, items: list[Resource]) -> None:
        for r in items:
            self._attempt(r, lambda r=r: self.ec2.delete_subnet(SubnetId=r.id))

    def prefix_lists(self, items: list[Resource]) -> None:
        for r in items:
            self._attempt(r, lambda r=r: self.ec2.delete_managed_prefix_list(PrefixListId=r.id))

    def vpcs(self, items: list[Resource]) -> None:
        for r in items:

            def delete(r=r):
                found = self.ec2.describe_vpcs(VpcIds=[r.id])["Vpcs"]
                if found and found[0].get("IsDefault"):
                    raise _Skip("the account's default VPC is never deleted")
                self.ec2.delete_vpc(VpcId=r.id)

            self._attempt_skippable(r, delete)

    def hosted_zones(self, items: list[Resource]) -> None:
        route53 = self.session.client("route53")
        for r in items:

            def delete(r=r):
                pages = route53.get_paginator("list_resource_record_sets").paginate(HostedZoneId=r.id)
                zone_name = route53.get_hosted_zone(Id=r.id)["HostedZone"]["Name"]
                changes = [
                    {"Action": "DELETE", "ResourceRecordSet": record}
                    for page in pages
                    for record in page["ResourceRecordSets"]
                    if not (record["Type"] in ("SOA", "NS") and record["Name"] == zone_name)
                ]
                for start in range(0, len(changes), 500):
                    route53.change_resource_record_sets(HostedZoneId=r.id, ChangeBatch={"Changes": changes[start : start + 500]})
                route53.delete_hosted_zone(Id=r.id)

            self._attempt(r, delete)

    def instance_profiles(self, items: list[Resource]) -> None:
        iam = self.session.client("iam")
        for r in items:

            def delete(r=r):
                profile = iam.get_instance_profile(InstanceProfileName=r.id)["InstanceProfile"]
                for role in profile.get("Roles", []):
                    iam.remove_role_from_instance_profile(InstanceProfileName=r.id, RoleName=role["RoleName"])
                iam.delete_instance_profile(InstanceProfileName=r.id)

            self._attempt(r, delete)

    def roles(self, items: list[Resource]) -> None:
        iam = self.session.client("iam")
        for r in items:

            def delete(r=r):
                for page in iam.get_paginator("list_attached_role_policies").paginate(RoleName=r.id):
                    for policy in page["AttachedPolicies"]:
                        iam.detach_role_policy(RoleName=r.id, PolicyArn=policy["PolicyArn"])
                for page in iam.get_paginator("list_role_policies").paginate(RoleName=r.id):
                    for name in page["PolicyNames"]:
                        iam.delete_role_policy(RoleName=r.id, PolicyName=name)
                for page in iam.get_paginator("list_instance_profiles_for_role").paginate(RoleName=r.id):
                    for profile in page["InstanceProfiles"]:
                        iam.remove_role_from_instance_profile(InstanceProfileName=profile["InstanceProfileName"], RoleName=r.id)
                iam.delete_role(RoleName=r.id)

            self._attempt(r, delete)

    def schedules(self, items: list[Resource]) -> None:
        scheduler = self.session.client("scheduler")
        for r in items:
            group, _, name = r.id.rpartition("/")
            self._attempt(r, lambda group=group, name=name: scheduler.delete_schedule(Name=name, GroupName=group or "default"))

    def rules(self, items: list[Resource]) -> None:
        events = self.session.client("events")
        for r in items:

            def delete(r=r):
                targets = [t["Id"] for t in events.list_targets_by_rule(Rule=r.id).get("Targets", [])]
                if targets:
                    events.remove_targets(Rule=r.id, Ids=targets)
                events.delete_rule(Name=r.id)

            self._attempt(r, delete)

    def api_destinations(self, items: list[Resource]) -> None:
        events = self.session.client("events")
        for r in items:  # api-destination/<name>/<id>: the API wants the name
            self._attempt(r, lambda r=r: events.delete_api_destination(Name=r.id.split("/")[0]))

    def connections(self, items: list[Resource]) -> None:
        events = self.session.client("events")
        for r in items:  # connection/<name>/<id>
            self._attempt(r, lambda r=r: events.delete_connection(Name=r.id.split("/")[0]))

    def projects(self, items: list[Resource]) -> None:
        codebuild = self.session.client("codebuild")
        for r in items:
            self._attempt(r, lambda r=r: codebuild.delete_project(name=r.id))

    def _attempt_skippable(self, resource: Resource, action: Callable[[], None]) -> bool:
        try:
            return self._attempt(resource, action)
        except _Skip as skip:
            self.say(f"  left {resource.label}: {skip}")
            return False

    # --- Order ---

    def run(self, resources: list[Resource]) -> None:
        def by(service: str, kind: str) -> list[Resource]:
            return [r for r in resources if r.service == service and r.kind == kind]

        steps: list[tuple[str, Callable[[], None]]] = [
            ("EKS", lambda: self.eks(by("eks", "cluster"), by("eks", "nodegroup"))),
            ("instances", lambda: self.instances(by("ec2", "instance"))),
            ("launch templates", lambda: self.launch_templates(by("ec2", "launch-template"))),
            ("load balancer listeners", lambda: self.listeners(by("elasticloadbalancing", "listener"))),
            ("load balancers", lambda: self.load_balancers(by("elasticloadbalancing", "loadbalancer"))),
            ("target groups", lambda: self.target_groups(by("elasticloadbalancing", "targetgroup"))),
            ("NAT gateways", lambda: self.nat_gateways(by("ec2", "natgateway"))),
            ("VPC endpoints", lambda: self.vpc_endpoints(by("ec2", "vpc-endpoint"))),
            ("Elastic IPs", lambda: self.elastic_ips(by("ec2", "elastic-ip"))),
            ("network interfaces", lambda: self.network_interfaces(by("ec2", "network-interface"))),
            ("volumes", lambda: self.volumes(by("ec2", "volume"))),
            ("security groups", lambda: self.security_groups(by("ec2", "security-group"), by("ec2", "security-group-rule"))),
            ("route tables", lambda: self.route_tables(by("ec2", "route-table"))),
            ("internet gateways", lambda: self.internet_gateways(by("ec2", "internet-gateway"))),
            ("subnets", lambda: self.subnets(by("ec2", "subnet"))),
            ("prefix lists", lambda: self.prefix_lists(by("ec2", "prefix-list"))),
            ("VPCs", lambda: self.vpcs(by("ec2", "vpc"))),
            ("hosted zones", lambda: self.hosted_zones(by("route53", "hostedzone"))),
            # A TTL's teardown (ttl_aws.py): the schedule first, so it cannot start a build meanwhile.
            ("schedules", lambda: self.schedules(by("scheduler", "schedule"))),
            ("CodeBuild projects", lambda: self.projects(by("codebuild", "project"))),
            # A TTL's webhook (ttl_notify.py): the rule first, so nothing reaches the rest meanwhile.
            ("EventBridge rules", lambda: self.rules(by("events", "rule"))),
            ("API destinations", lambda: self.api_destinations(by("events", "api-destination"))),
            ("EventBridge connections", lambda: self.connections(by("events", "connection"))),
            ("instance profiles", lambda: self.instance_profiles(by("iam", "instance-profile"))),
            ("IAM roles", lambda: self.roles(by("iam", "role"))),
        ]
        for _name, step in steps:
            step()


SUPPORTED = (
    {
        ("ec2", k)
        for k in (
            "instance",
            "natgateway",
            "vpc-endpoint",
            "elastic-ip",
            "network-interface",
            "volume",
            "security-group",
            "security-group-rule",
            "route-table",
            "internet-gateway",
            "subnet",
            "prefix-list",
            "vpc",
            "launch-template",
        )
    }
    | {("elasticloadbalancing", k) for k in ("loadbalancer", "listener", "targetgroup")}
    | {
        ("route53", "hostedzone"),
        ("iam", "instance-profile"),
        ("iam", "role"),
        ("scheduler", "schedule"),
        ("codebuild", "project"),
        ("events", "rule"),
        ("events", "api-destination"),
        ("events", "connection"),
        # Add-ons and access entries go with their cluster.
        ("eks", "cluster"),
        ("eks", "nodegroup"),
        ("eks", "addon"),
        ("eks", "access-entry"),
    }
)


def supported(resource: Resource) -> bool:
    return (resource.service, resource.kind) in SUPPORTED


class _Skip(Exception):
    pass


def _check_unsuccessful(response: dict) -> None:
    """DeleteVpcEndpoints reports per-endpoint failures in the body, not as an error."""
    for item in response.get("Unsuccessful", []):
        error = item.get("Error", {})
        raise ClientError({"Error": {"Code": error.get("Code", "Unknown"), "Message": error.get("Message", "")}}, "DeleteVpcEndpoints")


def _revoke(ec2, group_id: str, rules: list[dict]) -> None:
    ingress = [r["SecurityGroupRuleId"] for r in rules if not r.get("IsEgress")]
    egress = [r["SecurityGroupRuleId"] for r in rules if r.get("IsEgress")]
    if ingress:
        ec2.revoke_security_group_ingress(GroupId=group_id, SecurityGroupRuleIds=ingress)
    if egress:
        ec2.revoke_security_group_egress(GroupId=group_id, SecurityGroupRuleIds=egress)
