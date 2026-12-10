# networking: the VPC every other component builds in

The `networking` component creates the environment's network: a VPC with a
subnet per tier, an internet gateway, a NAT gateway for the private subnet,
the security groups, the SSH allow-list, and private forward and reverse DNS
zones. Every other bundled component needs it, directly or through
`rancher`, so `suse-demo up` brings it along. It takes its settings from the
environment file's `network:` block:

```yaml
network:
  domain: example.demo                 # the private Route 53 zone
  admin_cidrs: [203.0.113.4/32]        # who may SSH in

components:
  networking: {}
  # networking:
  #   harvester_availability_zone: us-east-2b   # only with harvester
```

## What it builds

| Piece | Address | Notes |
|---|---|---|
| VPC | `10.0.0.0/16` | One per environment |
| MLM subnet | `10.0.1.0/24`, public | The MLM server |
| MLM clients subnet | `10.0.10.0/24`, private | No public addresses; egress through the NAT gateway, in the same availability zone as the MLM subnet |
| Rancher subnet | `10.0.20.0/24`, public | The Rancher server and the downstream cluster nodes |
| Harvester subnet | `10.0.30.0/24`, public | Only used by `harvester` |
| Private zones | `<network.domain>` and `0.10.in-addr.arpa` | Forward and reverse records for the hosts |

The `eks` component adds its own two private subnets (`10.0.40.0/24` and
`10.0.41.0/24`) behind the same NAT gateway.

- **The NAT gateway is load-bearing.** The pay-as-you-go images validate
  their licence at first boot, so the private clients need outbound access;
  without it they never register. It costs about $33 a month whether or not
  traffic flows. An S3 gateway endpoint keeps S3 traffic off it.
  [Decision 0002](../../docs/decisions/0002-nat-gateway-is-load-bearing.md)
  covers the alternatives.
- **SSH** is open only to `network.admin_cidrs`: the MLM and Rancher groups
  use a managed prefix list built from it, and `harvester` applies the same
  addresses in its own groups. The web UIs (MLM, Rancher, Harvester) are open
  on 443 so a demo can be shown from any network; each component's README
  says what it exposes.
- `harvester_availability_zone` pins the Harvester subnet's zone, for when the
  one AWS picks does not offer the Harvester instance type.
  `harvester_subnet_cidr` (under `terraform_vars`) moves that subnet.

It uses one VPC and one Elastic IP (for the NAT gateway) of the region's
quotas; `suse-demo validate` checks both.

## Outputs

Other components read these through `${{ components.networking.outputs }}`:
the VPC id and CIDR, each subnet's id (and the Harvester subnet's CIDR and
ARN), the security group ids for the MLM server, its clients and Rancher, the
private domain and both zone ids, and the public and private route table ids.
`suse-demo outputs -e <name> networking --all` lists them with their values.

## More

[docs/ARCHITECTURE.md](../../docs/ARCHITECTURE.md#network-topology) has the
topology diagram, and why the route tables and default routes are shaped the
way they are.
