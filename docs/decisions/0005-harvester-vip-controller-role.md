# 0005. A small instance role for Harvester's VIP controller

Status: accepted. Applies to `components/harvester` (`terraform/iam.tf`).

## Context

The Harvester management address is a VIP that has to move to a healthy node
when one is lost. `vip-controller` does that by moving a secondary private IP
between the nodes' network interfaces, and, with guest VM reachability on,
repointing the overlay route at the new holder.

The upstream module deliberately creates no IAM: its readme has you make the
role by hand with the AWS CLI. Without permission the controller still runs
and watches the lease, and moves nothing, so `vip_controller = true` alone
gives a VIP that does not fail over.

## Decision

This component creates the instance role and profile itself, with only:

| Action | For |
|---|---|
| `ec2:DescribeNetworkInterfaces` | finding which interface holds the VIP |
| `ec2:AssignPrivateIpAddresses` | claiming it, with `AllowReassignment`, so the previous holder need not be alive |
| `ec2:DescribeRouteTables` | reading the overlay route (overlay on only) |
| `ec2:ReplaceRoute` | repointing it at the new holder (overlay on only) |

## Consequences

The nodes run IMDS with a hop limit of 2, which the EFS CSI controller needs.
So every pod on a node can assume this role, not just `vip-controller`; that
is the reason to keep it this small. Add to it only what the controller
itself needs.
