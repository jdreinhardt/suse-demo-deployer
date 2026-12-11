"""The price table: reading AWS's Price List files, writing and loading the table (prices.py)."""

import json

import pytest
from price_files import EC2_ROWS, box, price_file

from suse_demo import prices


def test_a_price_file_gives_its_header_and_rows():
    meta, found = prices.rows(price_file([box("t3.medium", "RunInstances", "0.0416")]))
    assert meta["Publication Date"] == "2026-12-01T00:00:00Z"
    (row,) = list(found)
    assert row["Instance Type"] == "t3.medium" and row["PricePerUnit"] == "0.0416"


def test_ec2_keeps_shared_on_demand_instances_by_operating_system_and_every_volume_type():
    _, found = prices.rows(price_file(EC2_ROWS))
    section = prices.extract_ec2(found)
    instances = section["instances"]
    linux, suse = instances["operations"].index("RunInstances"), instances["operations"].index("RunInstances:000g")
    assert instances["types"]["t3.medium"][linux] == 0.0416  # dedicated, reserved, SQL and unused rows ignored
    assert instances["types"]["t3.medium"][suse] == 0.0979
    assert instances["types"]["m7i.metal-24xl"][linux] == 4.8384  # bare metal too
    assert instances["types"]["m7i.metal-24xl"][suse] is None
    assert section["ebs"]["gp3"] == {"gb_month": 0.08, "iops_month": {"0": 0.005}, "mibps_month": 0.04}  # single-zone only
    assert section["ebs"]["io1"] == {"gb_month": 0.125, "iops_month": {"0": 0.065}}
    assert section["ebs"]["io2"]["iops_month"] == {"0": 0.065, "32000": 0.0455, "64000": 0.03185}
    assert section["nat_gateway"] == {"hour": 0.045, "gb": 0.045}


def test_the_smaller_files_give_their_hourly_and_monthly_prices():
    on_demand = {"TermType": "OnDemand"}
    vpc = [
        {**on_demand, "usageType": "USE1-PublicIPv4:InUseAddress", "PricePerUnit": "0.005"},
        {**on_demand, "usageType": "USE1-VpcEndpoint-Hours", "PricePerUnit": "0.01"},
    ]
    elb = [
        {**on_demand, "usageType": "LoadBalancerUsage", "operation": "LoadBalancing:Network", "PricePerUnit": "0.0225"},
        {**on_demand, "usageType": "LoadBalancerUsage", "operation": "LoadBalancing", "PricePerUnit": "0.025"},
        {**on_demand, "usageType": "LCUUsage", "operation": "LoadBalancing:Network", "PricePerUnit": "0.006"},
    ]
    eks = [
        {**on_demand, "usageType": "USE1-AmazonEKS-Hours:perCluster", "PricePerUnit": "0.1"},
        {**on_demand, "usageType": "USE1-AmazonEKS-Local-Outposts-Hours:perCluster", "PricePerUnit": "0.9"},
    ]
    zone = [{**on_demand, "usageType": "HostedZone", "StartingRange": "0", "PricePerUnit": "0.5"}]
    assert prices.extract_vpc(vpc) == {"public_ipv4": {"hour": 0.005}, "vpc_endpoint": {"hour": 0.01}}
    assert prices.extract_elb(elb) == {"load_balancer": {"network": 0.0225, "classic": 0.025}}
    assert prices.extract_eks(eks) == {"eks_cluster": {"hour": 0.1}}
    assert prices.extract_route53(zone) == {"route53_zone": {"month": 0.5}}


def test_build_reads_only_the_sources_asked_for(tmp_path):
    read: list[str] = []

    def fake(url):
        read.append(url)
        return price_file(EC2_ROWS, published="2026-12-02T00:00:00Z")

    table = prices.build({"ec2"}, read=fake)
    assert read == [prices.SOURCES["ec2"]]
    assert table["published"] == "2026-12-02T00:00:00Z" and table["region"] == "us-east-1"
    assert set(table["sections"]) == {"instances", "ebs", "nat_gateway"}
    path = tmp_path / "prices.json"
    prices.write(table, path)
    assert json.loads(path.read_text()) == json.loads(json.dumps(table))
    assert '      "t3.medium": [0.0416, 0.0979' in path.read_text()  # one instance type a line


def test_load_takes_each_section_from_the_newer_table(tmp_path):
    bundled, user = tmp_path / "bundled.json", tmp_path / "user.json"
    bundled.write_text(json.dumps({"published": "2026-12-01", "sections": {"nat_gateway": {"hour": 0.045}, "eks_cluster": {"hour": 0.1}}}))
    user.write_text(json.dumps({"published": "2026-12-09", "sections": {"nat_gateway": {"hour": 0.05}}}))
    table = prices.load(bundled, user)
    assert table["sections"] == {"nat_gateway": {"hour": 0.05}, "eks_cluster": {"hour": 0.1}}
    assert table["published"] == "2026-12-09"
    user.write_text(json.dumps({"published": "2026-11-01", "sections": {"nat_gateway": {"hour": 0.04}}}))
    assert prices.load(bundled, user)["sections"]["nat_gateway"] == {"hour": 0.045}  # an older table loses


@pytest.mark.parametrize("content", [None, "not json", '{"no": "sections"}'])
def test_an_unreadable_table_is_left_out(tmp_path, content):
    bundled = tmp_path / "bundled.json"
    bundled.write_text(json.dumps({"published": "2026-12-01", "sections": {"eks_cluster": {"hour": 0.1}}}))
    user = tmp_path / "user.json"
    if content is not None:
        user.write_text(content)
    assert prices.load(bundled, user)["sections"] == {"eks_cluster": {"hour": 0.1}}


def test_the_bundled_table_covers_the_bundled_components():
    table = prices.load(user=prices.bundled_path().parent / "no-such-file.json")
    sections = table["sections"]
    assert {"instances", "ebs", "nat_gateway", "public_ipv4", "load_balancer", "eks_cluster", "route53_zone"} <= set(sections)
    assert len(sections["instances"]["types"]) > 500 and "t3.medium" in sections["instances"]["types"]


def test_publication_dates_are_read_from_the_header_alone():
    read_rows: list[str] = []

    def read(url):
        def lines():
            for line in price_file(EC2_ROWS, "2026-12-03T00:00:00Z"):
                read_rows.append(line)
                yield line

        return lines()

    dates = prices.published_dates(["ec2", "vpc"], read=read)
    assert dates == {"ec2": "2026-12-03T00:00:00Z", "vpc": "2026-12-03T00:00:00Z"}
    assert len(read_rows) < 2 * 6  # the header and the column names of each, not their rows
