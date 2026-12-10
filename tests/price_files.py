"""Small Price List files in AWS's layout, for the price table's tests."""

import csv
import io

COLUMNS = [
    "SKU", "TermType", "Product Family", "PricePerUnit", "Unit", "StartingRange", "Instance Type", "Tenancy",
    "CapacityStatus", "Pre Installed S/W", "usageType", "operation", "Volume API Name",
]  # fmt: skip


def price_file(rows: list[dict], published: str = "2026-12-01T00:00:00Z") -> list[str]:
    """A Price List CSV as AWS writes it: "key","value" lines, then the table."""
    out = io.StringIO()
    writer = csv.writer(out, quoting=csv.QUOTE_ALL)
    for meta in (["FormatVersion", "v1.0"], ["Publication Date", published], ["OfferCode", "AmazonEC2"]):
        writer.writerow(meta)
    writer.writerow(COLUMNS)
    for row in rows:
        writer.writerow([row.get(column, "") for column in COLUMNS])
    return out.getvalue().splitlines(keepends=True)


def box(kind: str, operation: str, price: str, **extra) -> dict:
    row = {
        "TermType": "OnDemand", "Product Family": "Compute Instance", "PricePerUnit": price, "Instance Type": kind,
        "Tenancy": "Shared", "CapacityStatus": "Used", "Pre Installed S/W": "NA", "usageType": f"BoxUsage:{kind}",
        "operation": operation,
    }  # fmt: skip
    row.update(extra)
    return row


EC2_ROWS = [
    box("t3.medium", "RunInstances", "0.0416"),
    box("t3.medium", "RunInstances:000g", "0.0979"),
    box("t3.medium", "RunInstances", "0.9", Tenancy="Dedicated"),  # not shared tenancy
    box("t3.medium", "RunInstances", "0.9", TermType="Reserved"),
    box("t3.medium", "RunInstances:0200", "0.9", **{"Pre Installed S/W": "SQL Web"}),
    box("t3.medium", "RunInstances", "0.9", CapacityStatus="UnusedCapacityReservation"),
    box("m7i.metal-24xl", "RunInstances", "4.8384", **{"Product Family": "Compute Instance (bare metal)"}),
    {"TermType": "OnDemand", "Product Family": "Storage", "PricePerUnit": "0.08", "usageType": "EBS:VolumeUsage.gp3", "Volume API Name": "gp3"},
    {"TermType": "OnDemand", "Product Family": "Storage", "PricePerUnit": "0.1", "usageType": "EBS:VolumeUsage.gp3.MULTI_AZ_1", "Volume API Name": "gp3"},
    {"TermType": "OnDemand", "Product Family": "Storage", "PricePerUnit": "0.125", "usageType": "EBS:VolumeUsage.piops", "Volume API Name": "io1"},
    {"TermType": "OnDemand", "Product Family": "Storage", "PricePerUnit": "0.125", "usageType": "EBS:VolumeUsage.io2", "Volume API Name": "io2"},
    {"TermType": "OnDemand", "Product Family": "System Operation", "PricePerUnit": "0.005", "usageType": "EBS:VolumeP-IOPS.gp3", "Volume API Name": "gp3"},
    {"TermType": "OnDemand", "Product Family": "System Operation", "PricePerUnit": "0.065", "usageType": "EBS:VolumeP-IOPS.piops", "Volume API Name": "io1"},
    {"TermType": "OnDemand", "Product Family": "System Operation", "PricePerUnit": "0.065", "usageType": "EBS:VolumeP-IOPS.io2", "Volume API Name": "io2"},
    {"TermType": "OnDemand", "Product Family": "System Operation", "PricePerUnit": "0.0455", "usageType": "EBS:VolumeP-IOPS.io2.tier2", "Volume API Name": "io2"},
    {"TermType": "OnDemand", "Product Family": "System Operation", "PricePerUnit": "0.03185", "usageType": "EBS:VolumeP-IOPS.io2.tier3", "Volume API Name": "io2"},
    {"TermType": "OnDemand", "Product Family": "Provisioned Throughput", "PricePerUnit": "40.96", "usageType": "EBS:VolumeP-Throughput.gp3", "Volume API Name": "gp3"},
    {"TermType": "OnDemand", "Product Family": "NAT Gateway", "PricePerUnit": "0.045", "usageType": "NatGateway-Hours"},
    {"TermType": "OnDemand", "Product Family": "NAT Gateway", "PricePerUnit": "0.045", "usageType": "NatGateway-Bytes"},
]  # fmt: skip
