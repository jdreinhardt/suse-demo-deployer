"""The cost estimate: pricing planned resources (costs.py), and the plan pieces it relies on."""

from datetime import timedelta

import pytest

from suse_demo import costs, operations, ttl
from suse_demo.runner import UNKNOWN, planned_outputs

OPS = ["RunInstances", "RunInstances:000g", "RunInstances:0010", "RunInstances:1010", "RunInstances:0g00", "RunInstances:0002"]
TABLE = {
    "published": "2026-12-10T00:00:00Z",
    "sections": {
        "instances": {
            "operations": OPS,
            "types": {
                "t3.medium": [0.0416, 0.0979, 0.0704, None, None, 0.06],
                "t3.large": [0.0832, 0.1395, None, None, None, None],
                "m6a.xlarge": [0.1728, 0.2291, None, None, None, None],
            },
        },
        "ebs": {
            "gp3": {"gb_month": 0.08, "iops_month": {"0": 0.005}, "mibps_month": 0.04},
            "io1": {"gb_month": 0.125, "iops_month": {"0": 0.065}},
            "io2": {"gb_month": 0.125, "iops_month": {"0": 0.065, "32000": 0.0455, "64000": 0.03185}},
        },
        "nat_gateway": {"hour": 0.045},
        "public_ipv4": {"hour": 0.005},
        "load_balancer": {"network": 0.0225, "application": 0.0225},
        "eks_cluster": {"hour": 0.1},
        "route53_zone": {"month": 0.5},
        "vpc_endpoint": {"hour": 0.01},
    },
}
SLES = "ami-sles"
MARKET = "ami-market"


def ami(image_id: str, operation: str, root_gb: str, marketplace: bool = False, name: str = "") -> dict:
    return {
        "mode": "data",
        "type": "aws_ami",
        "address": f'data.aws_ami.x["{image_id}"]',
        "values": {
            "id": image_id,
            "name": name or image_id,
            "usage_operation": operation,
            "root_device_name": "/dev/sda1",
            "block_device_mappings": [{"device_name": "/dev/sda1", "ebs": {"volume_size": root_gb, "volume_type": "gp3"}}],
            "product_codes": [{"product_code_id": "abc", "product_code_type": "marketplace"}] if marketplace else [],
        },
    }


def change(kind: str, name: str, after: dict | None, actions: tuple[str, ...] = ("create",)) -> dict:
    return {"address": f"{kind}.{name}", "mode": "managed", "type": kind, "change": {"actions": list(actions), "after": after}}


def plan_doc(changes: list[dict], data: list[dict] | None = None) -> dict:
    return {"resource_changes": changes, "prior_state": {"values": {"root_module": {"child_modules": [{"resources": data or []}]}}}}


def priced(estimate: costs.Estimate) -> dict[str, float]:
    found: dict[str, float] = {}
    for item in estimate.items:
        found[item.what] = round(found.get(item.what, 0) + item.hourly, 6)
    return found


def hourly(monthly: float) -> float:
    return round(monthly / costs.HOURS_PER_MONTH, 6)


def test_an_instance_is_priced_for_its_images_operating_system_with_its_disks_and_address():
    doc = plan_doc(
        [
            change(
                "aws_instance",
                "server",
                {
                    "instance_type": "m6a.xlarge",
                    "ami": MARKET,
                    "associate_public_ip_address": True,
                    "root_block_device": [{"volume_size": 40, "volume_type": "gp3"}],
                    "ebs_block_device": [
                        {"volume_size": 500, "volume_type": "gp3"},
                        {"volume_size": 50, "volume_type": "io1", "iops": 2500},
                    ],
                },
            ),
            change("aws_instance", "client", {"instance_type": "t3.medium", "ami": SLES, "root_block_device": []}),
        ],
        [
            ami(SLES, "RunInstances:000g", "10"),
            ami(MARKET, "RunInstances", "10", marketplace=True, name="suse-multi-linux-manager-server-5-1-v20261209-x86_64"),
        ],
    )
    estimate = costs.estimate([costs.StagePlan("mlm", "server", doc)], TABLE)
    assert priced(estimate) == {
        "m6a.xlarge (Linux)": 0.1728,
        "root 40 GB gp3": hourly(40 * 0.08),
        "500 GB gp3": hourly(500 * 0.08),
        "50 GB io1, 2500 IOPS": hourly(50 * 0.125 + 2500 * 0.065),
        "public IPv4": 0.005,
        "t3.medium (SUSE)": 0.0979,
        "root 10 GB gp3": hourly(10 * 0.08),  # the plan gives no size: the image's
    }
    assert any("suse-multi-linux-manager-server-5-1." in note for note in estimate.notes)  # without its build suffix
    assert any("image's size" in note for note in estimate.notes)
    assert estimate.notes[0].startswith("Prices are us-east-1")


def test_gp3_charges_only_for_performance_beyond_what_it_includes_and_io2_by_tier():
    ctx = costs.Context(TABLE, {})
    assert ctx.volume("gp3", 100, iops=3000, throughput=125) == pytest.approx(100 * 0.08 / 730)
    assert ctx.volume("gp3", 100, iops=16000, throughput=250) == pytest.approx((100 * 0.08 + 13000 * 0.005 + 125 * 0.04) / 730)
    io2 = (40000 - 32000) * 0.0455 + 32000 * 0.065
    assert ctx.volume("io2", 10, iops=40000) == pytest.approx((10 * 0.125 + io2) / 730)


def test_the_rest_of_the_bundled_resource_types():
    doc = plan_doc(
        [
            change("aws_eip", "nat", {"domain": "vpc"}),
            change("aws_nat_gateway", "main", {"connectivity_type": "public"}),
            change("aws_lb", "mgmt", {"load_balancer_type": "network"}),
            change("aws_eks_cluster", "this", {}),
            change(
                "aws_eks_node_group",
                "default",
                {"instance_types": ["t3.large"], "scaling_config": [{"desired_size": 2}], "disk_size": None},
            ),
            change("aws_route53_zone", "forward", {}),
            change("aws_vpc_endpoint", "s3", {"vpc_endpoint_type": "Gateway"}),
            change("aws_vpc_endpoint", "ssm", {"vpc_endpoint_type": "Interface", "subnet_ids": ["a", "b"]}),
            change("aws_security_group", "open", {}),
            change("kubernetes_namespace_v1", "apps", {}),
        ]
    )
    estimate = costs.estimate([costs.StagePlan("net", "vpc", doc)], TABLE)
    assert priced(estimate) == {
        "Elastic IP (public IPv4)": 0.005,
        "NAT gateway": 0.045,
        "network load balancer": 0.0225,
        "EKS control plane": 0.1,
        "2 × t3.large nodes": 0.1664,
        "2 × 20 GB gp3 node disks": round(2 * hourly(20 * 0.08), 6),
        "Route 53 hosted zone": hourly(0.5),
        "interface endpoint in 2 zones": 0.02,
    }
    assert estimate.unpriced == []  # security groups and cluster objects cost nothing by themselves
    assert any("Charges by use" in note for note in estimate.notes)


def test_what_cannot_be_priced_is_listed_not_counted():
    doc = plan_doc(
        [
            change("aws_kms_key", "disks", {}),  # no rule
            change("aws_instance", "big", {"instance_type": "x9z.huge"}),  # not in the table
            change("aws_instance", "rhel_ha", {"instance_type": "t3.medium", "ami": "ami-ha"}),  # no price for that OS
            change("aws_ebs_volume", "later", {"size": None, "type": "gp3"}),  # size known only after apply
            change("aws_instance", "gone", {"instance_type": "t3.medium"}, actions=("delete",)),  # removed by the plan
        ],
        [ami("ami-ha", "RunInstances:1010", "10")],
    )
    estimate = costs.estimate([costs.StagePlan("app", "main", doc)], TABLE)
    assert estimate.items == []
    assert {u.address: u.reason for u in estimate.unpriced} == {
        "aws_kms_key.disks": "no pricing rule for this resource type",
        "aws_instance.big": "no price for instance type x9z.huge",
        "aws_instance.rhel_ha": "no price for t3.medium on RHEL with HA",
        "aws_ebs_volume.later": "its size is not known until it is created",
    }


def test_a_missing_section_says_how_to_get_it():
    table = {"published": "", "sections": {}}
    doc = plan_doc([change("aws_eks_cluster", "this", {})])
    (entry,) = costs.estimate([costs.StagePlan("eks", "cluster", doc)], table).unpriced
    assert "suse-demo prices update" in entry.reason


def test_an_instance_whose_image_is_unknown_is_priced_as_linux_and_says_so():
    doc = plan_doc([change("aws_instance", "x", {"instance_type": "t3.medium", "ami": UNKNOWN})])
    estimate = costs.estimate([costs.StagePlan("app", "main", doc)], TABLE)
    assert priced(estimate)["t3.medium (Linux)"] == 0.0416
    assert priced(estimate)["root 8 GB gp3"] == hourly(8 * 0.08)
    assert any("priced as Linux" in note for note in estimate.notes)


def test_totals_by_component_and_as_json():
    estimate = costs.estimate(
        [
            costs.StagePlan("net", "vpc", plan_doc([change("aws_nat_gateway", "a", {})])),
            costs.StagePlan("app", "main", plan_doc([change("aws_eip", "b", {})])),
        ],
        TABLE,
        skipped={"app.later": "not deployed"},
    )
    assert estimate.by_component() == {"net": 0.045, "app": 0.005}
    data = estimate.to_dict()
    assert data["hourly"] == 0.05 and data["daily"] == 1.2 and data["not_planned"] == {"app.later": "not deployed"}
    assert data["prices_published"] == "2026-12-10T00:00:00Z"


def test_the_types_a_terraform_folder_declares(tmp_path):
    (tmp_path / "main.tf").write_text('resource "aws_instance" "a" {}\n  resource "aws_eip" "b" {\n}\n# resource "aws_x" "c"\n')
    (tmp_path / "modules" / "m").mkdir(parents=True)
    (tmp_path / "modules" / "m" / "lb.tf").write_text('resource "aws_lb" "c" {}\n')
    assert costs.terraform_types(tmp_path) == {"aws_instance", "aws_eip", "aws_lb"}
    sources, unknown = costs.sources_for({"aws_instance", "aws_lb", "aws_vpc", "random_password", "aws_kms_key"})
    assert sources == {"ec2", "vpc", "elb"} and unknown == {"aws_kms_key"}


def test_planned_outputs_stand_in_for_what_only_the_apply_knows():
    doc = {
        "output_changes": {
            "vpc_id": {"after": None, "after_unknown": True},
            "cidr": {"after": "10.0.0.0/16", "after_unknown": False},
            "subnets": {"after": {"a": None, "b": "subnet-1"}, "after_unknown": {"a": True}},
            "ips": {"after": [None, "1.2.3.4"], "after_unknown": [True, False]},
        }
    }
    assert planned_outputs(doc) == {
        "vpc_id": UNKNOWN,
        "cidr": "10.0.0.0/16",
        "subnets": {"a": UNKNOWN, "b": "subnet-1"},
        "ips": [UNKNOWN, "1.2.3.4"],
    }


class FakeEnv:
    def __init__(self, seconds: int | None):
        self.ttl = None if seconds is None else type("Setting", (), {"seconds": seconds})()


def test_a_ttl_turns_the_hourly_rate_into_a_total():
    assert operations.ttl_cost(FakeEnv(8 * 3600), None, 2.0) == (8.0, 16.0, False)  # not applied yet: the whole TTL
    assert operations.ttl_cost(FakeEnv(None), None, 2.0) is None
    now = ttl.now()
    running = ttl.Record("8h", "local", now - timedelta(hours=6), now + timedelta(hours=2))
    hours, cost, left = operations.ttl_cost(FakeEnv(8 * 3600), running, 2.0)
    assert left and hours == pytest.approx(2, abs=0.01) and cost == pytest.approx(4, abs=0.05)  # the time left
    expired = ttl.Record("8h", "local", now - timedelta(hours=9), now - timedelta(hours=1))
    assert operations.ttl_cost(FakeEnv(8 * 3600), expired, 2.0) is None
    cleared = ttl.Record("8h", "local", now, now + timedelta(hours=8), cleared=now)
    assert operations.ttl_cost(FakeEnv(8 * 3600), cleared, 2.0) is None  # the file's TTL is not applied
