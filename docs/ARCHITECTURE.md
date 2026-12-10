# Architecture

An automated deployment system for demo environments. The deployed environment contains:
  - 1 SUSE Multi-Linux Manager server
  - Any number of clients (configurable), registered to MLM automatically
  - 1 SUSE Rancher Prime server on single-node RKE2 (opt-in)
  - Downstream K3s and RKE2 clusters provisioned by Rancher, 3 nodes each by
    default (opt-in, with Rancher)
  - 1 SUSE Virtualization (Harvester) cluster, imported into Rancher (opt-in)
  - 1 Amazon EKS cluster in the demo VPC, imported into Rancher (opt-in)
  - Liz, the AI assistant in Rancher, backed by Amazon Bedrock (opt-in)
  - Application Collection charts on the downstream clusters, through Fleet (opt-in)

Each component has its own README under `components/<name>/`. An EKS
cluster created from the Rancher UI instead of by the `eks` component must be
placed in the demo VPC's subnets to register; see
[rancher's notes](../components/rancher/README.md#notes).

Everything is driven by the `suse-demo` CLI (`src/suse_demo/`) from one environment
file, `envs/<name>.yaml` (see [`envs/example.yaml`](../envs/example.yaml)). It
runs OpenTofu for provisioning and Ansible for configuration, as the stages
each component declares in its `component.yaml`; see [DESIGN.md](DESIGN.md).

## Network topology

```mermaid
flowchart TB
    Internet(("Internet"))
    Operator["Operator"]

    subgraph VPC["VPC"]
        IGW["Internet Gateway"]
        NAT["NAT Gateway"]
        S3EP["S3 Gateway Endpoint"]
        R53["Route 53 private zone"]

        subgraph MLMSub["MLM Subnet (public)"]
            MLM["Multi-Linux Manager"]
        end

        subgraph CliSub["MLM Clients Subnet (private)"]
            C1["SL Micro 6.1"]
            C2["Ubuntu 24.04"]
            C3["Amazon Linux 2023"]
            C4["SLES 16.0"]
        end

        subgraph RanSub["Rancher Subnet (public)"]
            RanServer["Rancher Prime<br/>single-node RKE2 + EIP"]
            subgraph K3s["k3s-demo cluster"]
            direction RL
                K0["K3s"]
                K1["K3s"]
                K2["K3s"]
            end
            subgraph RKE2["rke2-demo cluster"]
            direction RL
                R0["RKE2"]
                R1["RKE2"]
                R2["RKE2"]
            end
        end

        subgraph HarvSub["Harvester Subnet (public)"]
            NLB["Management NLB + EIP"]
            subgraph HarvCluster["Harvester Cluster"]
            direction RL
                H0["Harvester + VIP"]
                H1["Harvester"]
                H2["Harvester"]
            end
        end
    end

    Operator -->|"SSH + HTTPS"| MLM
    Operator -->|"HTTPS"| NLB
    Operator -->|"HTTPS"| RanServer
    NLB --> HarvCluster
    MLM --> IGW
    RanSub --> IGW
    HarvSub --> IGW
    NAT --> IGW
    IGW <--> Internet
    CliSub -->|"egress only"| NAT
    CliSub -.->|"S3 traffic"| S3EP
    S3EP -.-> Internet
    MLM <==>|"management + repos"| CliSub
    K3s ==>|"registers with"| RanServer
    RKE2 ==>|"registers with"| RanServer
    MLM -.-> R53
    CliSub -.-> R53
    RanSub --> R53
    HarvSub --> R53
    HarvCluster ==>|"registers with"| RanServer
```

The NAT gateway sits in the **public** subnet — the clients borrow its route to
the IGW. It is load-bearing rather than optional: the PAYG images must reach
their licence and update infrastructure at first boot to validate activation,
which is why the clients aren't fully isolated. Before this split they carried
public IPs purely to get that egress.

The IGW default route lives on an explicit `aws_route_table.public` rather than
on the VPC's main route table. A subnet with no association falls back to the
main table which is private until something says otherwise.

Both default routes are standalone `aws_route` resources rather than inline
`route` blocks on the tables. An inline block is authoritative for the whole
table - Terraform deletes any route it does not know about - and the
`harvester` module adds one of its own when the Harvester VM overlay is
enabled. The two forms cannot be mixed on one table.

The Harvester subnet is public for two reasons beyond the Elastic IP: an EIP
only works where the default route is the internet gateway, and at import time
Harvester pulls `rancher/rancher-agent` from docker.io, which is not in its AMI.
Its availability zone is left to AWS rather than pinned the way `mlm_clients` is
- it shares no NAT gateway - but the instance types Harvester needs are not
offered in every zone, so `harvester_availability_zone` is there when the zone
AWS picks cannot place one.

`mlm_clients` pins `availability_zone` to the MLM subnet's. NAT gateways are
AZ-scoped so best to link them.

## Terraform modules and state

Each Terraform stage is a separate root module under `components/`, with its
own state key, `<env>/<component>/<stage>/terraform.tfstate`, in one versioned
bucket (`state.config.bucket`). The modules declare no backend; the tool
generates one per stage, so they hold no environment-specific configuration.

Modules do not read each other's state. A downstream module declares what it
needs as a typed input variable (`networking`, `mlm_server`; see each module's
`inputs.tf`), and the stage's `component.yaml` passes it from the upstream
module's outputs (`${{ components.networking.outputs }}`). A module's inputs therefore describe it
completely, and it works with any state backend.

```mermaid
flowchart LR
    NET["networking"]
    SRV["mlm-server"]
    CLI["mlm-clients"]
    RAN["rancher"]
    VIRT["harvester"]
    S3[("state backend<br/>(S3)")]

    NET -->|"subnet + SG ids,<br/>zone ids, domain"| SRV
    NET -->|"subnet + SG ids,<br/>zone ids, domain"| CLI
    SRV -->|"registration public key"| CLI
    NET -.-> RAN
    NET -->|"subnet id + CIDR + ARN,<br/>route tables, zone ids"| VIRT

    NET --- S3
    SRV --- S3
    CLI --- S3
    RAN --- S3
    VIRT --- S3
```

`harvester` takes nothing from the `rancher` module, even though the import
needs both. Rancher's hostname and TLS source reach the import play as
variables in the inventory that module already generates, and
its `import` stage passes both inventories - so the two components stay
independent in Terraform and meet only in Ansible.

It cannot plan until a Harvester AMI exists in the region, a prerequisite of
that component alone, so it is off (`enabled: false`) unless an environment
turns it on.

Images come from one shared catalogue,
[catalog/images.tfvars.json](../catalog/images.tfvars.json) — one entry per
release, with an AMI SSM parameter and MLM base channel per architecture, the
SSH user, and whether the image is transactional — passed to `mlm-clients`,
`rancher` and `harvester` as `-var-file`. Components name an image as
`sles-16.0` or `sles-16.0:arm64`; the shared
[catalog/resolver](../catalog/resolver/) module takes the architecture from the
suffix or the instance type and looks up only the builds in use.
`mlm-clients` accepts any public entry; `rancher` only the SUSE ones its roles
support. See [catalog/README.md](../catalog/README.md).

## Provisioning and registration flow

```mermaid
sequenceDiagram
    participant Op as Operator (suse-demo up)
    participant TF as OpenTofu
    participant MLM as Multi-Linux Manager
    participant C as Client (private subnet)

    Op->>TF: networking.vpc<br>mlm.server, mlm.clients
    TF-->>Op: outputs to S3 state

    Op->>MLM: mlm.setup (Ansible via public IP)
    MLM->>MLM: install MLM
    MLM->>MLM: add organization credentials
    MLM->>MLM: sync channels
    Op->>MLM: mlm.synced (retry until every channel has synced)

    Op->>TF: read server + clients inventories
    Op->>MLM: mlm.register (+ bootstrap private key)
    MLM->>MLM: mgr-create-bootstrap-repo
    MLM->>C: bootstrapWithPrivateSshKey over private network
    C->>MLM: venv-salt-minion checks in
    MLM->>C: set instance_id grain, restart minion
    Op->>MLM: poll until client registered
```

Registration is **pushed from the server**, which is why the clients need no
inbound path from the internet. `components/mlm/ansible/mlm-clients.yml` targets the MLM server
rather than the clients; nothing in the play runs on a client directly. Where
the role does need a direct SSH connection — rebooting transactional images — it
proxies through the server as a jump host using `mlm_jump_key` / `mlm_jump_user`.

Terraform generates the ED25519 bootstrap keypair. The public half is injected
via cloud-init at client launch. The private half is a server-stage output,
which the `register` stage writes to `.build/<env>/mlm/mlm-bootstrap-key` (mode
0600) and the role hands to the MLM API for the bootstrap call.

There is deliberately **no committed Ansible inventory**. Every module Ansible
uses has an `inventory_yaml` output, which the tool writes to
`.build/<env>/<component>/` before each run. The client list reaches the registration role
as `mlm_clients`, a variable in the clients' inventory passed alongside the
server's. Threading it through Terraform outputs rather than discovering hosts
by tag keeps the run deterministic — it
cannot pick up a stray instance left running in the account — and carries the
per-client metadata (`base_channel`, `ssh_user`, `transactional`) that tag
discovery has no way to supply.

Two workarounds worth knowing about, both documented at their call sites:

- **`instance_id` grain.** The `susemanager` `public_cloud` grain module crashes
  under Salt 3006, so MLM can't distinguish PAYG from BYOS clients. Terraform
  already knows the instance ID, so the role sets the grain by hand and restarts
  the minion to re-fire registration.
- **Transactional reboots.** SL Micro applies package changes to a new snapshot,
  so clients flagged `transactional = true` are rebooted after bootstrap.

## VIP failover on EC2

Harvester's management VIP is a secondary private address on a node, not an
address that floats by itself: inside a VPC an address only reaches an instance
if EC2 knows it is there, so kube-vip's ARP election alone moves nothing.

`vip-controller`, which the AMI carries and node 1 deploys at first boot, closes
that gap. It watches kube-vip's lease and calls
`AssignPrivateIpAddresses ... --allow-reassignment` for the elected node, which
is a single call that does not need the previous holder to be alive. With the VM
overlay enabled it also calls `ReplaceRoute` on the route tables it is given, so
the VPC route for the overlay CIDR follows the VIP rather than pinning guest
reachability to node 1. It only ever repoints a route that already exists, which
is why Terraform creates that route and then ignores changes to its target.

All of which needs an instance role, and the upstream project creates none on
purpose. `components/harvester/terraform/iam.tf` does, with the smallest grant that works:
`DescribeNetworkInterfaces`, `AssignPrivateIpAddresses` conditioned on
`ec2:Subnet` being the Harvester subnet, and - only with the overlay enabled -
`DescribeRouteTables` and `ReplaceRoute` on the two named tables. The nodes run
IMDS with a hop limit of 2, which the EFS CSI driver needs, so every pod on a
node can assume this role; that is the reason to keep it this small.

## Cost notes

The NAT gateway bills for runtime plus per-GB processing. `suse-demo down` tears
it down.

The S3 gateway endpoint is free and keeps S3-backed repository traffic off the
NAT's metered path.

The `harvester` component dominates everything else: three nodes of a
nested-virtualization instance type, 750 GiB of gp3 and a network load balancer.
It is the reason that component is off unless an environment enables it, and
still part of `suse-demo down`. It is also the only component whose instances carry no
PAYG licence charge, since its AMI is one you built - so there, instance size
matters more than instance count, which is the opposite of everywhere else
here.
