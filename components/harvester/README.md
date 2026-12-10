# harvester: SUSE Virtualization on EC2

A separate, opt-in component: a Harvester (SUSE Virtualization) cluster on EC2
instances with nested virtualization enabled, imported into the Rancher Prime
server so it appears under Virtualization Management alongside the K3s and RKE2
clusters.

Nothing is nested twice. Harvester itself runs on bare EC2 instances; the only
virtual machines involved are the guests Harvester runs.

The Terraform lives in [`terraform/`](terraform),
which is a thin root module around
[`modules/harvester-on-aws`](terraform/modules/harvester-on-aws) - a copy of
the module from the upstream [harvester-on-aws][upstream] project, kept close to
upstream so it can be re-vendored. Everything that project's readme says about
MTU, TLS SANs, promotion and the overlay applies unchanged. The local changes
are marked `LOCAL DELTA` in that directory, so
`grep -rn "LOCAL DELTA" components/harvester/terraform/modules` finds all of them. Four are
new and additive - the `additional_tls_sans` variable and the
`node_public_ips`, `node_primary_eni_ids` and `nlb_security_group_id` outputs -
and the fifth folds that variable into the module's existing `tls_sans` local.

[upstream]: https://github.com/jdreinhardt/harvester-on-aws

Default topology:

```
harvester-1..3   Harvester v1.9, 3-node etcd quorum   m8i.4xlarge   3 instances
                 management VIP at 10.0.30.250, Longhorn replica_count 3
```

It is off in the example environment, for two reasons: it is the most
expensive thing in this repo, and it has prerequisites nothing else here has.
To deploy it:

1. Build the AMI first - see below. Without it the module cannot even plan,
   and the plan names the SSM parameter it looked for.
2. Set `enabled: true` under `components.harvester`, with any sizes and
   options (inputs, or Terraform variables under `terraform_vars`)
3. Run `suse-demo up -e <name> harvester`. It brings up Rancher too, because
   this component imports into that server; the Harvester nodes build while
   Rancher installs, and only the import waits for it.

Expect 20 to 40 minutes. The `cluster` stage returns as soon as EC2 has
the instances, long before Harvester has installed itself; the import step waits
that out before it does anything.

## The AMI is a prerequisite

There is no published Harvester AMI. The upstream project builds one with
`make ami`, registers it, and publishes a **private SSM parameter** pointing at
it:

```
/suse/ami/<arch>/latest        a SUSE Virtualization build   catalog: suse-virtualization
/harvester/ami/<arch>/latest   an upstream Harvester build   catalog: harvester
```

Both are entries in the shared [image catalog](../../catalog/README.md), marked
`private`. The component's `image` input picks one (default `suse-virtualization`), and
`instance_type` picks the architecture.

AMIs and SSM parameters are both per-region, so an image built in one region is
invisible in another - and `aws.region` is yours to set. The plan reports
which parameter it looked for and in which region when it is missing, rather
than leaving you with a bare `ParameterNotFound`. Pick the `image`
matching the path your build actually wrote, or pin a specific AMI in this
region:

```yaml
    harvester:
      image: suse-virtualization@ami-0123456789abcdef0
```

The AMI's boot mode must be `uefi`: Harvester dropped legacy BIOS support. The
plan checks it, for a pinned AMI and a published one alike, along with the
AMI's architecture against `instance_type`. `suse-demo validate` catches the
commonest problem earlier: no build in the region. It checks that the image's
SSM parameter exists there, for the architecture the `:arch` suffix or the
instance type picks, and that this account can see the AMI it points at.

## Sizing

Inputs `node_count`, `replica_count` and `instance_type` set the first three;
the rest go under `terraform_vars`.

| Variable | Default | Notes |
|---|---|---|
| `harvester_node_count` | `3` | 1, 3 or 5. Nothing between - the promote controller returns early below three nodes, so a two-node cluster never promotes the second |
| `harvester_replica_count` | `3` | Longhorn replicas. **Fixed at bootstrap and immutable**, so plan it with the node count; `1` for a single node |
| `harvester_instance_type` | `m8i.4xlarge` | Must offer nested virtualization (or be a Graviton `*.metal` type) and clear Harvester's 32 GiB floor, and must be offered in the subnet's availability zone |
| `harvester_volume_size` | `250` | GiB per node, holding the OS, etcd and every Longhorn replica - so every guest VM disk. 250 is the installer's own floor |
| `harvester_volume_iops` / `harvester_volume_throughput` | baseline | Per node root volume. Do **not** run write-active VMs at gp3's 3,000 IOPS / 125 MiB/s baseline: it caps the whole cluster's VM writes and can destabilize etcd. Both change in place, with no node replacement - but each instance type has its own EBS ceiling, beyond which provisioning is paid for and unusable (`m8i.4xlarge`: 20,000 IOPS, 625 MB/s) |
| `harvester_cluster_name` | `harvester` | The name in Rancher. It becomes a Kubernetes object name, so it must be a DNS label; `harvester_cluster_description` carries the readable version |

Three nodes of `m8i.4xlarge` is 48 vCPUs and 750 GiB of gp3, plus the load
balancer. Unlike every other instance here, these carry **no PAYG licence
charge** - the AMI is one you built - so for this component the instance size is
what matters rather than the instance count.

## How it is addressed

- The management endpoint is an **internet-facing NLB on 443 with its own
  Elastic IP**, which is how the UI is reachable from outside AWS. The module
  lists that public address in the nodes' TLS SANs. Note that on v1.9.1 the
  certificate Harvester actually serves on 443 carries only the VIP and its
  own internal names, not the Elastic IP or the FQDN - the UI is reachable on
  both regardless, and since the certificate is self-signed a browser warns
  whichever address you use.
- **The UI is open on 443, and only the UI.** `harvester_ui_allowed_cidrs`
  defaults to `0.0.0.0/0`, so the dashboard can be opened from a conference
  network without editing anything first - the same choice this repo already
  makes for the MLM and Rancher dashboards. SSH and the Kubernetes API on 6443
  stay on `ssh_allowed_ips`, which is the distinction worth keeping: neither is
  needed to show the demo, since Rancher proxies `kubectl` and the Harvester
  console through its own 443, and an exposed kube-apiserver is the part of a
  wide-open security group that actually matters. Set
  `harvester_ui_allowed_cidrs: []` to put the UI back behind
  `ssh_allowed_ips`.

  This takes **two** security group rules, in
  [`security_groups.tf`](terraform/security_groups.tf): a
  Network Load Balancer with instance targets preserves the client IP and
  cannot be told not to, so a browser's packets reach the node carrying the
  browser's own address. Opening the balancer's group alone would admit the
  connection at the balancer and drop it at the node.
- Inside the VPC it is also **`virtualization.<private_domain_name>`**, a Route53 A
  record for the management VIP, and passed to the cluster through
  `additional_tls_sans` (see the caveat above on what Harvester serves). Each
  node gets `harvester-N.<private_domain_name>` and a PTR record.
- The **VIP is highly available**. `vip-controller` watches kube-vip's lease and
  moves the VIP's secondary private address to the elected node with a single
  `AssignPrivateIpAddresses` call, so it does not need the node it is taking the
  address from to be alive. The upstream project deliberately creates no IAM -
  its readme has you make the role by hand - so [`iam.tf`](terraform/iam.tf)
  creates it here, scoped to the Harvester subnet. Without that role the
  controller runs and moves nothing, which is the failure mode worth knowing
  about.
- `harvester_control_plane_via_nlb` also puts 6443 behind the load balancer, for
  `kubectl` from outside the VPC. Off by default: it needs an AMI whose
  `configure.sh` writes the RKE2 tls-san drop-in on every node, and without that
  `kubectl` fails verification whenever the balancer does not pick node 1.
  Driving the cluster through Rancher's proxy needs none of it.

## The Rancher import

The `import` stage does what Virtualization Management -> Import
Existing does in the UI, through the API:

1. A `provisioning.cattle.io/v1 Cluster` in `fleet-default`, labelled
   `provider.cattle.io: harvester` and with no `rkeConfig` at all - that is what
   makes it an *imported* cluster rather than one Rancher provisions, and what
   puts it under Virtualization Management rather than in the ordinary cluster
   list.
2. Rancher assigns the cluster ID, a `ClusterRegistrationToken` goes in that
   namespace, and the token publishes a registration manifest URL.
3. Harvester's `cluster-registration-url` setting is pointed at it. Harvester's
   own controller fetches the manifest and brings up the `cattle-cluster-agent`.

Registration is **pulled by Harvester**, so Rancher needs no inbound path to it;
the networking module's `rancher_https_vpc` rule already lets anything in the
VPC reach Rancher on 443. Two consequences worth knowing:

- **The nodes need internet egress.** The agent pulls
  `rancher/rancher-agent` from docker.io, and that image is not in the AMI. It
  is why the Harvester subnet is public, on the IGW route table, rather than
  behind the NAT gateway.
- **Harvester must trust Rancher's CA first.** Harvester v1.8 and later validate
  the server certificate when fetching that manifest - the fix for
  CVE-2025-71261 - so against Rancher's own generated CA the registration fails
  outright. The role fetches Rancher's CA from its `/cacerts` endpoint, the same
  one Rancher's own agents read, and sets Harvester's `additional-ca` setting
  before registering. It skips that when Rancher has a Let's Encrypt
  certificate, which needs no extra trust. If the import ever stalls here, the
  other way out is `public_hostname: true` for the rancher component, which
  gives Rancher a publicly trusted certificate.

The role also installs the **Harvester UI extension**, which Rancher 2.10 and
later need before the Harvester console opens inside Rancher rather than the
cluster merely being listed. SUSE documents a one-click button for this, not a
command, so that step is deliberately non-fatal: if it fails the run continues
and tells you to click Install under Virtualization Management, using the
repository the role added.

`suse-demo down -e <name> harvester` removes Rancher's record of the cluster before
destroying it, so Rancher is not left showing a cluster that cannot be reached.
`suse-demo down -e <name>` includes this component.

## Reaching guest VMs from the VPC

Off by default. Harvester guests live on a kube-ovn overlay that nothing in the
VPC can reach, which is fine for a demo that shows VMs in the Harvester and
Rancher UIs. `harvester_vm_overlay_enabled: true` under `terraform_vars` makes a guest reachable from
the rest of the deployment - the MLM server, the Rancher nodes, a workstation on
a VPN.

Four things have to line up, and missing any one drops the traffic silently,
which is why it is one flag rather than four:

- a VPC route for `harvester_vm_overlay_cidr` pointing at a Harvester node's
  ENI, added to **both** route tables so every subnet in the VPC follows it
- EC2's source/destination check disabled on the nodes, so a node may forward
  for addresses that are not its own
- the nodes opened to the VPC CIDR on **all protocols**, because security group
  rules match on source and port and never on destination. This is the reason it
  is not on by default: it also lets anything in the VPC reach the nodes' own
  ports, etcd and Longhorn included
- a kube-ovn `Subnet` with `natOutgoing`, which the Ansible role creates, for the
  VMs to attach to

With it on, `vip-controller` is also given the route table ids, so it repoints
that route with `ReplaceRoute` when the VIP moves - otherwise guest
reachability would be pinned to node 1 even though the VIP is not. The overlay
CIDR must sit **outside** the VPC's own CIDR: a VPC's local route always wins
over a route to an ENI, so an overlapping overlay would never leave the subnet
it was sent from. A `check` block says so at plan time.

The overlay half of this is written from the upstream project's examples rather
than from a cluster this repo has run it on. Try it before you demo it.
