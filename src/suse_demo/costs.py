"""The cost estimate in suse-demo plan: what the planned resources cost to run.

Every resource a tofu plan keeps or creates is priced by a rule for its type
(RULES) from the price table (prices.py), as an hourly rate. A resource type
with no rule and not known to be free (FREE) is listed as not priced, so a
gap shows up in the estimate rather than going unnoticed.

It is an estimate: us-east-1 on-demand prices, and charges by use (data
through a NAT gateway or a load balancer, requests, snapshots) are left out,
as are AWS Marketplace software fees.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

HOURS_PER_MONTH = 730  # AWS's own figure for turning monthly prices into hourly ones

NOTES = {
    "region": "Prices are us-east-1 on-demand rates; other regions differ a little. Actual charges will vary.",
    "usage": "Charges by use are not included: data through the NAT gateway and load balancers, transfer out, requests and snapshots.",
    "marketplace": "AWS Marketplace software fees are not included for: {}.",
    "assumed_root": "Root disks the plan does not size are counted at the image's size, or 8 GB where that is not known either.",
    "assumed_os": "Instances whose image the plan does not name are priced as Linux.",
    "node_disk": "EKS node disks the plan does not size are counted at EKS's default 20 GB gp3.",
}
# gp3 includes this much performance in its storage price.
GP3_FREE_IOPS = 3000
GP3_FREE_MIBPS = 125
EKS_NODE_DISK_GB = 20
DEFAULT_ROOT_GB = 8


class NoPrice(Exception):
    """A resource that has a rule but cannot be priced: its price or size is missing."""


@dataclass
class Item:
    component: str
    stage: str
    address: str
    what: str
    hourly: float


@dataclass
class Unpriced:
    component: str
    stage: str
    address: str
    type: str
    reason: str


@dataclass
class Estimate:
    items: list[Item] = field(default_factory=list)
    unpriced: list[Unpriced] = field(default_factory=list)
    skipped: dict[str, str] = field(default_factory=dict)  # stage id -> why it was not planned
    notes: list[str] = field(default_factory=list)
    published: str = ""

    @property
    def hourly(self) -> float:
        return sum(item.hourly for item in self.items)

    def by_component(self) -> dict[str, float]:
        totals: dict[str, float] = {}
        for item in self.items:
            totals[item.component] = totals.get(item.component, 0.0) + item.hourly
        return totals

    def to_dict(self) -> dict:
        return {
            "region": "us-east-1",
            "prices_published": self.published,
            "hourly": round(self.hourly, 4),
            "daily": round(self.hourly * 24, 2),
            "components": {name: round(total, 4) for name, total in self.by_component().items()},
            "items": [
                {"component": i.component, "stage": i.stage, "address": i.address, "what": i.what, "hourly": round(i.hourly, 5)}
                for i in self.items
            ],
            "unpriced": [vars(u) for u in self.unpriced],
            "not_planned": self.skipped,
            "notes": self.notes,
        }


@dataclass
class StagePlan:
    """One stage's plan, as tofu show -json gives it."""

    component: str
    stage: str
    doc: dict


# --- What the plans say about images -------------------------------------------------


@dataclass
class Image:
    operation: str  # the price list operation: RunInstances, RunInstances:000g ...
    root_gb: float | None
    root_type: str | None
    marketplace: bool
    name: str


def _data_sources(module: dict) -> Iterable[dict]:
    for resource in module.get("resources") or []:
        if resource.get("mode") == "data":
            yield resource
    for child in module.get("child_modules") or []:
        yield from _data_sources(child)


def images(plans: Iterable[StagePlan]) -> dict[str, Image]:
    """Every AMI the plans looked up, by id."""
    found: dict[str, Image] = {}
    for plan in plans:
        root = ((plan.doc.get("prior_state") or {}).get("values") or {}).get("root_module") or {}
        for resource in _data_sources(root):
            if resource.get("type") != "aws_ami":
                continue
            values = resource.get("values") or {}
            if not values.get("id"):
                continue
            root_gb, root_type = None, None
            for mapping in values.get("block_device_mappings") or []:
                if mapping.get("device_name") == values.get("root_device_name") and mapping.get("ebs"):
                    ebs = mapping["ebs"]
                    root_gb = float(ebs["volume_size"]) if str(ebs.get("volume_size") or "").isdigit() else None
                    root_type = ebs.get("volume_type") or None
            codes = values.get("product_codes") or []
            found[values["id"]] = Image(
                operation=values.get("usage_operation") or "RunInstances",
                root_gb=root_gb,
                root_type=root_type,
                marketplace=any(code.get("product_code_type") == "marketplace" for code in codes),
                name=values.get("name") or values["id"],
            )
    return found


# --- Rules ------------------------------------------------------------------------------


@dataclass
class Context:
    table: dict
    images: dict[str, Image]
    notes: set[str] = field(default_factory=set)
    marketplace: set[str] = field(default_factory=set)

    def section(self, name: str) -> dict:
        found = self.table.get("sections", {}).get(name)
        if not found:
            raise NoPrice(f"the price table has no {name} prices: run 'suse-demo prices update'")
        return found

    def instance(self, kind: str, operation: str) -> float:
        section = self.section("instances")
        prices = section["types"].get(kind)
        if prices is None:
            raise NoPrice(f"no price for instance type {kind}")
        if operation not in section["operations"]:
            raise NoPrice(f"no price for {kind} with operating system {operation}")
        price = prices[section["operations"].index(operation)]
        if price is None:
            raise NoPrice(f"no price for {kind} on {OS_NAMES.get(operation, operation)}")
        return price

    def volume(self, kind: str | None, size: Any, iops: Any = None, throughput: Any = None) -> float:
        """A volume's hourly price: storage, and the IOPS and throughput it is given beyond what is included."""
        kind = kind or "gp3"
        prices = self.section("ebs").get(kind)
        if prices is None:
            raise NoPrice(f"no price for EBS volume type {kind}")
        if not isinstance(size, (int, float)):
            raise NoPrice("its size is not known until it is created")
        monthly = size * prices["gb_month"]
        iops = iops if isinstance(iops, (int, float)) else 0
        tiers = sorted((int(start), rate) for start, rate in (prices.get("iops_month") or {}).items())
        charged = max(0, iops - GP3_FREE_IOPS) if kind == "gp3" else iops
        for index, (start, rate) in enumerate(tiers):
            end = tiers[index + 1][0] if index + 1 < len(tiers) else None
            above = max(0, charged - start) if end is None else max(0, min(charged, end) - start)
            monthly += above * rate
        if kind == "gp3" and isinstance(throughput, (int, float)) and prices.get("mibps_month"):
            monthly += max(0, throughput - GP3_FREE_MIBPS) * prices["mibps_month"]
        return monthly / HOURS_PER_MONTH


OS_NAMES = {
    "RunInstances": "Linux",
    "RunInstances:000g": "SUSE",
    "RunInstances:0010": "RHEL",
    "RunInstances:1010": "RHEL with HA",
    "RunInstances:0g00": "Ubuntu Pro",
    "RunInstances:0002": "Windows",
}

Priced = list[tuple[str, float]]  # (what, hourly)


def _volume_text(size: Any, kind: str | None, iops: Any = None) -> str:
    """500 GB gp3; 50 GB io1, 2500 IOPS where the IOPS are what costs."""
    size_text = f"{size:g}" if isinstance(size, (int, float)) else "?"
    text = f"{size_text} GB {kind or 'gp3'}"
    if isinstance(iops, (int, float)) and (kind in ("io1", "io2") or ((kind or "gp3") == "gp3" and iops > GP3_FREE_IOPS)):
        text += f", {iops:g} IOPS"
    return text


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str) and value.replace(".", "", 1).isdigit():
        return float(value)
    return None


def short_image_name(name: str) -> str:
    """suse-sle-micro-6-1 from suse-sle-micro-6-1-v20261209-hvm-ssd-x86_64-ltd-prod-jpg5e6eilb3vk:
    the product, without its build date and listing suffix."""
    return re.split(r"-v\d{8}", name, maxsplit=1)[0]


def price_instance(after: dict, ctx: Context) -> Priced:
    kind = after.get("instance_type")
    if not isinstance(kind, str):
        raise NoPrice("its instance type is not known until it is created")
    image = ctx.images.get(str(after.get("ami")))
    if image is None:
        ctx.notes.add("assumed_os")
    operation = image.operation if image else "RunInstances"
    if image and image.marketplace:
        ctx.marketplace.add(short_image_name(image.name))
    priced: Priced = [(f"{kind} ({OS_NAMES.get(operation, operation)})", ctx.instance(kind, operation))]
    root = (after.get("root_block_device") or [{}])[0] or {}
    size = _number(root.get("volume_size"))
    kind_of_root = root.get("volume_type") or None
    if size is None:
        size = image.root_gb if image and image.root_gb else DEFAULT_ROOT_GB
        kind_of_root = kind_of_root or (image.root_type if image else None)
        ctx.notes.add("assumed_root")
    priced.append(
        (
            f"root {_volume_text(size, kind_of_root, _number(root.get('iops')))}",
            ctx.volume(kind_of_root, size, _number(root.get("iops")), _number(root.get("throughput"))),
        )
    )
    for disk in after.get("ebs_block_device") or []:
        size, kind_of_disk = _number(disk.get("volume_size")), disk.get("volume_type")
        priced.append(
            (
                _volume_text(size, kind_of_disk, _number(disk.get("iops"))),
                ctx.volume(kind_of_disk, size, _number(disk.get("iops")), _number(disk.get("throughput"))),
            )
        )
    if after.get("associate_public_ip_address") is True:
        priced.append(("public IPv4", ctx.section("public_ipv4")["hour"]))
    return priced


def price_volume(after: dict, ctx: Context) -> Priced:
    size, kind = _number(after.get("size")), after.get("type")
    return [
        (
            _volume_text(size, kind, _number(after.get("iops"))),
            ctx.volume(kind, size, _number(after.get("iops")), _number(after.get("throughput"))),
        )
    ]


def price_eip(after: dict, ctx: Context) -> Priced:
    return [("Elastic IP (public IPv4)", ctx.section("public_ipv4")["hour"])]


def price_nat(after: dict, ctx: Context) -> Priced:
    ctx.notes.add("usage")
    return [("NAT gateway", ctx.section("nat_gateway")["hour"])]


def price_lb(after: dict, ctx: Context) -> Priced:
    kind = after.get("load_balancer_type") or "application"
    hourly = ctx.section("load_balancer").get(kind)
    if hourly is None:
        raise NoPrice(f"no price for a {kind} load balancer")
    ctx.notes.add("usage")
    return [(f"{kind} load balancer", hourly)]


def price_classic_lb(after: dict, ctx: Context) -> Priced:
    ctx.notes.add("usage")
    return [("classic load balancer", ctx.section("load_balancer")["classic"])]


def price_eks_cluster(after: dict, ctx: Context) -> Priced:
    return [("EKS control plane", ctx.section("eks_cluster")["hour"])]


def price_node_group(after: dict, ctx: Context) -> Priced:
    kinds = after.get("instance_types") or ["t3.medium"]
    kind = kinds[0]
    scaling = (after.get("scaling_config") or [{}])[0] or {}
    count = _number(scaling.get("desired_size"))
    if count is None:
        raise NoPrice("its node count is not known until it is created")
    operation = "RunInstances:0002" if str(after.get("ami_type") or "").startswith("WINDOWS") else "RunInstances"
    each = ctx.instance(kind, operation)
    size = _number(after.get("disk_size"))
    if size is None:
        size = EKS_NODE_DISK_GB
        ctx.notes.add("node_disk")
    count = int(count)
    return [
        (f"{count} × {kind} nodes", each * count),
        (f"{count} × {_volume_text(size, 'gp3')} node disks", ctx.volume("gp3", size) * count),
    ]


def price_zone(after: dict, ctx: Context) -> Priced:
    return [("Route 53 hosted zone", ctx.section("route53_zone")["month"] / HOURS_PER_MONTH)]


def price_endpoint(after: dict, ctx: Context) -> Priced:
    if (after.get("vpc_endpoint_type") or "Gateway") == "Gateway":
        return []  # gateway endpoints (S3, DynamoDB) are free
    subnets = after.get("subnet_ids")
    zones = len(subnets) if isinstance(subnets, list) and subnets else 1
    ctx.notes.add("usage")
    return [(f"interface endpoint in {zones} zone{'s' if zones != 1 else ''}", ctx.section("vpc_endpoint")["hour"] * zones)]


@dataclass(frozen=True)
class Rule:
    price: Callable[[dict, Context], Priced]
    sources: tuple[str, ...]  # the Price List files its prices come from (prices.SOURCES)


RULES: dict[str, Rule] = {
    "aws_instance": Rule(price_instance, ("ec2", "vpc")),
    "aws_ebs_volume": Rule(price_volume, ("ec2",)),
    "aws_eip": Rule(price_eip, ("vpc",)),
    "aws_nat_gateway": Rule(price_nat, ("ec2",)),
    "aws_lb": Rule(price_lb, ("elb",)),
    "aws_alb": Rule(price_lb, ("elb",)),
    "aws_elb": Rule(price_classic_lb, ("elb",)),
    "aws_eks_cluster": Rule(price_eks_cluster, ("eks",)),
    "aws_eks_node_group": Rule(price_node_group, ("ec2",)),
    "aws_route53_zone": Rule(price_zone, ("route53",)),
    "aws_vpc_endpoint": Rule(price_endpoint, ("vpc",)),
}

# Resources that cost nothing by themselves (or only by use, which the
# estimate leaves out). Anything else without a rule is listed as not priced.
FREE = {
    "aws_vpc", "aws_subnet", "aws_internet_gateway", "aws_egress_only_internet_gateway",
    "aws_route_table", "aws_route_table_association", "aws_route", "aws_main_route_table_association",
    "aws_default_route_table", "aws_default_security_group", "aws_default_network_acl",
    "aws_network_acl", "aws_network_acl_rule", "aws_vpc_dhcp_options", "aws_vpc_dhcp_options_association",
    "aws_security_group", "aws_security_group_rule",
    "aws_vpc_security_group_ingress_rule", "aws_vpc_security_group_egress_rule",
    "aws_ec2_managed_prefix_list", "aws_ec2_managed_prefix_list_entry", "aws_ec2_tag",
    "aws_key_pair", "aws_placement_group", "aws_volume_attachment", "aws_eip_association",
    "aws_launch_template", "aws_network_interface", "aws_network_interface_attachment",
    "aws_iam_role", "aws_iam_role_policy", "aws_iam_role_policy_attachment", "aws_iam_policy",
    "aws_iam_instance_profile", "aws_iam_openid_connect_provider", "aws_iam_service_linked_role",
    "aws_route53_record", "aws_route53_zone_association",
    "aws_lb_target_group", "aws_lb_target_group_attachment", "aws_lb_listener", "aws_lb_listener_rule",
    "aws_alb_target_group", "aws_alb_target_group_attachment", "aws_alb_listener",
    "aws_eks_addon", "aws_eks_access_entry", "aws_eks_access_policy_association", "aws_eks_pod_identity_association",
    "aws_ssm_parameter", "aws_cloudwatch_log_group",
    "aws_s3_bucket", "aws_s3_bucket_policy", "aws_s3_bucket_versioning", "aws_s3_bucket_public_access_block",
    "aws_s3_bucket_server_side_encryption_configuration", "aws_s3_object",
}  # fmt: skip
# Providers whose resources live outside AWS's bill or in a cluster the estimate already counts.
FREE_PROVIDERS = {"kubernetes", "helm", "random", "tls", "null", "local", "time", "terraform", "cloudinit", "http", "external", "archive"}


RESOURCE = re.compile(r'^\s*resource\s+"([A-Za-z0-9_]+)"', re.MULTILINE)


def terraform_types(folder: Path) -> set[str]:
    """The resource types the .tf files under folder declare, modules included."""
    found: set[str] = set()
    for path in folder.rglob("*.tf"):
        try:
            found.update(RESOURCE.findall(path.read_text(errors="replace")))
        except OSError:
            continue
    return found


def is_free(kind: str) -> bool:
    return kind in FREE or kind.split("_", 1)[0] in FREE_PROVIDERS


def sources_for(kinds: Iterable[str]) -> tuple[set[str], set[str]]:
    """(the Price List sources the priced types need, the types neither priced
    nor free). EC2 is always one: instances and volumes, which nearly every
    environment has."""
    sources: set[str] = {"ec2"}
    unknown: set[str] = set()
    for kind in kinds:
        if kind in RULES:
            sources.update(RULES[kind].sources)
        elif not is_free(kind):
            unknown.add(kind)
    return sources, unknown


# --- The estimate -----------------------------------------------------------------------


def _kept(change: dict) -> bool:
    """Whether a resource exists once the plan is applied."""
    return change.get("actions") != ["delete"] and change.get("after") is not None


def estimate(plans: list[StagePlan], table: dict, skipped: dict[str, str] | None = None) -> Estimate:
    ctx = Context(table, images(plans))
    result = Estimate(skipped=dict(skipped or {}), published=table.get("published", ""))
    for plan in plans:
        for change in plan.doc.get("resource_changes") or []:
            if change.get("mode") != "managed" or not _kept(change.get("change") or {}):
                continue
            kind, address = change["type"], change["address"]
            rule = RULES.get(kind)
            if rule is None:
                if not is_free(kind):
                    result.unpriced.append(Unpriced(plan.component, plan.stage, address, kind, "no pricing rule for this resource type"))
                continue
            try:
                priced = rule.price(change["change"]["after"], ctx)
            except NoPrice as exc:
                result.unpriced.append(Unpriced(plan.component, plan.stage, address, kind, str(exc)))
                continue
            for what, hourly in priced:
                result.items.append(Item(plan.component, plan.stage, address, what, hourly))
    order = ["region", "usage", "assumed_os", "assumed_root", "node_disk"]
    result.notes = [NOTES[key] for key in order if key == "region" or key in ctx.notes]
    if ctx.marketplace:
        result.notes.append(NOTES["marketplace"].format(", ".join(sorted(ctx.marketplace))))
    return result


def money(amount: float) -> str:
    """$0.0123 for under a dollar a time, $1.23 above."""
    return f"${amount:,.4f}" if amount < 1 else f"${amount:,.2f}"
