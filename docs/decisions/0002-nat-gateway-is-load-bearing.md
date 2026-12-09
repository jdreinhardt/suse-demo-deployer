# 0002. The NAT gateway stays: clients need egress at first boot

Status: accepted. Applies to `components/networking` (`aws_nat_gateway.demos`
and the private route table the `mlm_clients` subnet uses).

## Context

The MLM clients have no reason to accept connections from the internet, so
they sit in a private subnet. They do need to reach out: the PAYG images
(SLES, SLE Micro, Amazon Linux 2023, Ubuntu) contact their vendor's licence
and update infrastructure at first boot to validate the instance. Before the
NAT gateway, clients were given public IPs purely for that egress.

The NAT gateway costs about $33 a month, billed while it exists whether or not
traffic flows, so it looks like cost to cut. Two cheaper shapes were
considered:

- **A fully isolated subnet, no egress.** Rejected: first-boot validation
  fails and the clients do not register.
- **An egress-only internet gateway.** Not possible: it carries IPv6 only, and
  the VPC is IPv4-only.

## Decision

Keep the NAT gateway, in the MLM subnet's availability zone, with the clients'
subnet pinned to the same zone. The private route table also carries an S3
gateway endpoint, so S3 traffic does not pay NAT charges.

## Consequences

- Do not remove the NAT gateway, or move clients to a subnet with no egress,
  without first confirming every client image registers without it.
- If its cost matters, replace it with a NAT instance (fck-nat on a
  t4g.nano, for example), not with nothing.
- Its Elastic IP counts toward the region's quota (`quotas: eips: 1` in the
  networking component).
