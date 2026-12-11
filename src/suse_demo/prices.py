"""The price table behind the cost estimate in suse-demo plan.

The table holds us-east-1 on-demand prices, taken from AWS's public Price
List files (https://pricing.us-east-1.amazonaws.com). Those files are large
(EC2's is about 300 MB), so suse-demo never reads them while planning: it
reads catalog/prices.json, which ships with the tool, and a newer table that
`suse-demo prices update` writes to ~/.cache/suse-demo/prices.json.

Each section of the table comes from one AWS file (SOURCES). Which files an
update reads follows from the resource types it is asked to price: costs.RULES
says which sections each type needs.
"""

from __future__ import annotations

import csv
import io
import json
import re
import urllib.request
from collections.abc import Callable, Iterable, Iterator
from datetime import UTC, datetime
from pathlib import Path

from . import paths
from .errors import DemoError

REGION = "us-east-1"
BASE = "https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws"
# The AWS files each source reads. Route 53 is global, so it has no region.
SOURCES = {
    "ec2": f"{BASE}/AmazonEC2/current/{REGION}/index.csv",
    "vpc": f"{BASE}/AmazonVPC/current/{REGION}/index.csv",
    "elb": f"{BASE}/AWSELB/current/{REGION}/index.csv",
    "eks": f"{BASE}/AmazonEKS/current/{REGION}/index.csv",
    "route53": f"{BASE}/AmazonRoute53/current/index.csv",
}
# The operating systems an instance is priced for, by the AMI's usage
# operation (its platform), which is also the price list's operation.
OPERATIONS = {
    "RunInstances": "Linux",
    "RunInstances:000g": "SUSE",
    "RunInstances:0010": "RHEL",
    "RunInstances:1010": "RHEL with HA",
    "RunInstances:0g00": "Ubuntu Pro",
    "RunInstances:0002": "Windows",
}
# io2's IOPS tiers start here; the price list names them .tier2 and .tier3.
IOPS_TIERS = {"": 0, "tier2": 32000, "tier3": 64000}
TIMEOUT = 120


def bundled_path() -> Path:
    return paths.home() / "catalog" / "prices.json"


def user_path() -> Path:
    return paths.cache_dir() / "prices.json"


# --- Reading the table ----------------------------------------------------------------


def load(bundled: Path | None = None, user: Path | None = None) -> dict:
    """The table: the bundled one, with each section a newer user table has
    taken from there. Empty if neither can be read."""
    tables = []
    for path in (bundled or bundled_path(), user or user_path()):
        try:
            table = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(table, dict) and isinstance(table.get("sections"), dict):
            tables.append(table)
    tables.sort(key=lambda table: str(table.get("published", "")))
    merged: dict = {"region": REGION, "published": "", "sections": {}}
    for table in tables:
        merged["sections"].update(table["sections"])
        merged["published"] = table.get("published", "")
    return merged


# --- Reading AWS's files ---------------------------------------------------------------


def rows(lines: Iterable[str]) -> tuple[dict[str, str], Iterator[dict[str, str]]]:
    """(the file's header fields, such as Publication Date; its price rows)
    from a Price List CSV: a few "key","value" lines, then a CSV table."""
    reader = csv.reader(lines)
    meta: dict[str, str] = {}
    for record in reader:
        if len(record) == 2:
            meta[record[0]] = record[1]
            continue
        columns = record
        break
    else:
        return meta, iter(())
    return meta, (dict(zip(columns, record, strict=False)) for record in reader)


def fetch(url: str) -> Iterator[str]:
    """The lines of a Price List file, streamed, so EC2's 300 MB never sits in memory."""
    try:
        response = urllib.request.urlopen(url, timeout=TIMEOUT)  # noqa: S310 - a fixed https URL
    except OSError as exc:
        raise DemoError(f"could not fetch {url}: {exc}") from exc
    with response:
        yield from io.TextIOWrapper(response, encoding="utf-8", newline="")


def _price(row: dict[str, str]) -> float:
    return float(row["PricePerUnit"])


def _on_demand(row: dict[str, str]) -> bool:
    return row.get("TermType") == "OnDemand"


def extract_ec2(found: Iterable[dict[str, str]]) -> dict:
    """Instances (shared tenancy, by operating system), EBS and the NAT gateway."""
    instances: dict[str, dict[str, float]] = {}
    ebs: dict[str, dict] = {}
    nat: dict[str, float] = {}
    for row in found:
        if not _on_demand(row):
            continue
        family, usage = row.get("Product Family", ""), row.get("usageType", "")
        if family.startswith("Compute Instance"):
            if (
                row.get("Tenancy") == "Shared"
                and row.get("CapacityStatus") == "Used"
                and row.get("Pre Installed S/W") == "NA"
                and usage.startswith("BoxUsage")
                and row.get("operation") in OPERATIONS
            ):
                instances.setdefault(row["Instance Type"], {})[row["operation"]] = _price(row)
            continue
        if "MULTI_AZ" in usage:
            continue
        volume = row.get("Volume API Name", "")
        if family == "Storage" and volume and re.fullmatch(r"EBS:VolumeUsage(\.[a-z0-9]+)?", usage):
            ebs.setdefault(volume, {})["gb_month"] = _price(row)
        elif family == "System Operation" and volume and usage.startswith("EBS:VolumeP-IOPS."):
            tier = usage.split(".")[2] if usage.count(".") >= 2 else ""
            if tier in IOPS_TIERS:
                ebs.setdefault(volume, {}).setdefault("iops_month", {})[str(IOPS_TIERS[tier])] = _price(row)
        elif family == "Provisioned Throughput" and volume and usage.startswith("EBS:VolumeP-Throughput."):
            # Listed per GiBps-month; per MiBps is what a volume sets.
            ebs.setdefault(volume, {})["mibps_month"] = round(_price(row) / 1024, 6)
        elif family == "NAT Gateway" and usage == "NatGateway-Hours":
            nat["hour"] = _price(row)
        elif family == "NAT Gateway" and usage == "NatGateway-Bytes":
            nat["gb"] = _price(row)
    order = list(OPERATIONS)
    return {
        "instances": {
            "operations": order,
            "types": {name: [prices.get(op) for op in order] for name, prices in sorted(instances.items())},
        },
        "ebs": {name: ebs[name] for name in sorted(ebs) if "gb_month" in ebs[name]},
        "nat_gateway": nat,
    }


def extract_vpc(found: Iterable[dict[str, str]]) -> dict:
    ipv4: dict[str, float] = {}
    endpoint: dict[str, float] = {}
    for row in found:
        if not _on_demand(row):
            continue
        usage = row.get("usageType", "")
        if usage.endswith("PublicIPv4:InUseAddress"):
            ipv4["hour"] = _price(row)
        elif usage.endswith("-VpcEndpoint-Hours"):
            endpoint["hour"] = _price(row)
        elif usage.endswith("-VpcEndpoint-Bytes") and row.get("StartingRange") in ("0", ""):
            endpoint["gb"] = _price(row)
    return {"public_ipv4": ipv4, "vpc_endpoint": endpoint}


LOAD_BALANCERS = {
    "LoadBalancing:Application": "application",
    "LoadBalancing:Network": "network",
    "LoadBalancing:Gateway": "gateway",
    "LoadBalancing": "classic",
}


def extract_elb(found: Iterable[dict[str, str]]) -> dict:
    hourly: dict[str, float] = {}
    for row in found:
        if _on_demand(row) and row.get("usageType") == "LoadBalancerUsage" and row.get("operation") in LOAD_BALANCERS:
            hourly[LOAD_BALANCERS[row["operation"]]] = _price(row)
    return {"load_balancer": hourly}


def extract_eks(found: Iterable[dict[str, str]]) -> dict:
    cluster: dict[str, float] = {}
    for row in found:
        usage = row.get("usageType", "")
        if _on_demand(row) and usage.endswith("-AmazonEKS-Hours:perCluster") and "Outposts" not in usage:
            cluster["hour"] = _price(row)
    return {"eks_cluster": cluster}


def extract_route53(found: Iterable[dict[str, str]]) -> dict:
    zone: dict[str, float] = {}
    for row in found:
        if _on_demand(row) and row.get("usageType") == "HostedZone" and row.get("StartingRange") in ("0", ""):
            zone["month"] = _price(row)
    return {"route53_zone": zone}


EXTRACT: dict[str, Callable[[Iterable[dict[str, str]]], dict]] = {
    "ec2": extract_ec2,
    "vpc": extract_vpc,
    "elb": extract_elb,
    "eks": extract_eks,
    "route53": extract_route53,
}


def build(sources: Iterable[str], read: Callable[[str], Iterable[str]] | None = None, say: Callable[[str], None] = lambda _: None) -> dict:
    """A table from the named sources, read with read (the network by default)."""
    read = read or fetch
    sections: dict = {}
    dates: dict[str, str] = {}
    for source in sorted(set(sources)):
        say(f"reading {SOURCES[source]}")
        meta, found = rows(read(SOURCES[source]))
        sections.update(EXTRACT[source](found))
        if meta.get("Publication Date"):
            dates[source] = meta["Publication Date"]
    return {
        "region": REGION,
        "published": max(dates.values()) if dates else datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "note": "On-demand prices from AWS's public Price List. Written by 'suse-demo prices update'; do not edit.",
        "source_dates": dates,  # each file's own Publication Date, so a newer one of any is seen
        "sections": sections,
    }


def published_dates(sources: Iterable[str], read: Callable[[str], Iterable[str]] | None = None) -> dict[str, str]:
    """Each source's Publication Date, from the first lines of its file only:
    a quick way to see whether AWS has published newer prices."""
    read = read or fetch
    dates: dict[str, str] = {}
    for source in sorted(set(sources)):
        lines = read(SOURCES[source])
        meta, _ = rows(lines)
        if close := getattr(lines, "close", None):
            close()  # stop the download: the header is all that is wanted
        dates[source] = meta.get("Publication Date", "")
    return dates


def write(table: dict, path: Path) -> None:
    """Writes the table compactly: one instance type, or one section, per line."""
    sections = table["sections"]
    lines = ["{"]
    for key in ("region", "published", "note", "source_dates"):
        if key in table:
            lines.append(f"  {json.dumps(key)}: {json.dumps(table[key], sort_keys=True)},")
    lines.append('  "sections": {')
    names = list(sections)
    for index, name in enumerate(names):
        comma = "," if index < len(names) - 1 else ""
        value = sections[name]
        if name == "instances":
            types = value["types"]
            lines.append(f'    "instances": {{"operations": {json.dumps(value["operations"])}, "types": {{')
            for number, (kind, prices) in enumerate(types.items()):
                lines.append(f"      {json.dumps(kind)}: {json.dumps(prices)}{',' if number < len(types) - 1 else ''}")
            lines.append(f"    }}}}{comma}")
        else:
            lines.append(f"    {json.dumps(name)}: {json.dumps(value, sort_keys=True)}{comma}")
    lines += ["  }", "}"]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n")
