# rancher: Rancher Prime and downstream clusters

A separate, opt-in component: Rancher Prime on its own instance plus the
downstream clusters it provisions, each node a plain EC2 instance. Nothing is
nested.

Terraform provisions the instances; Ansible installs Kubernetes on them. Same
split as the MLM component: a `provision` stage then a `configure` stage, with
the inventory generated from a Terraform output in between.

Default topology, all on SLES 16:

```
rancher         Rancher Prime on single-node RKE2  m7i.xlarge  1 instance
k3s-demo-1..3   k3s-demo cluster (3-member etcd)   t3.medium   3 instances
rke2-demo-1..3  rke2-demo cluster (3-member etcd)  t3.medium   3 instances
```

It is seven more instances than the MLM demo needs, so leave it out of the
environment file, or set `enabled: false`, when you do not want it. To deploy
just this component (and the networking it needs):

1. Optionally define the clusters under `components.rancher.clusters` in the
   environment file (see below; the defaults suit a demo)
2. Run `suse-demo up -e <name> rancher`
3. Log in with the URL and credentials from `suse-demo outputs`, also written to
   `.build/<env>/rancher/rancher-credentials.txt`

The clusters appear under Cluster Management. Expect 25 to 40 minutes: a
3-node RKE2 cluster joins one node at a time.

## Defining the clusters

`clusters` under the rancher component in the environment file, keyed by
cluster name - the same shape as the mlm component's `clients`. Each entry becomes `node_count`
instances named `<cluster>-1..N`, all of which join that cluster as
etcd + control plane + worker members.

```yaml
components:
  rancher:
    clusters:
      k3s-demo:  { distro: k3s, node_count: 3 }
      rke2-demo: { distro: rke2, node_count: 3, image: sl-micro-6.1 }
```

| Field | Default | Notes |
|-------|---------|-------|
| `distro` | required | `k3s` or `rke2` |
| `node_count` | `3` | Must be odd - every node is an etcd member. `1` for a single-node cluster |
| `image` | `sles-16.0` | `sles-16.0` or `sl-micro-6.1`. Architecture follows `instance_type`, or pin it with a suffix: `sles-16.0:arm64` |
| `instance_type` | `node_instance_type` | Per-cluster override |
| `kubernetes_version` | the Ansible role's per-distro default | Must carry the distro's suffix (`+k3s1` / `+rke2r1`); the module checks |
| `storage` | `longhorn` on rke2, `none` on k3s | `longhorn` installs Longhorn as the default storage class; see [Storage](#storage) |

Add, remove or resize a cluster by editing this map and re-running
`suse-demo up -e <name> rancher`. Only `k3s` and `rke2` can be provisioned this way - a
hosted cluster such as EKS is a different Rancher cluster type.

## Storage

`storage: longhorn` on a cluster installs Longhorn (SUSE Storage) once the
cluster is up, from Rancher's own chart catalog: the same install as Apps ->
Charts -> Longhorn, done through Rancher's API, so it appears under that
cluster's Installed Apps and its images come from Rancher's registry. It
becomes the default storage class, with one replica per node up to three
(more replicas than nodes leaves every volume degraded).

It is the default on RKE2 clusters, which otherwise have no storage class, so
a PVC there would wait forever. K3s clusters default to `none` and keep
K3s's `local-path` class; with `longhorn`, `local-path` stops being the
default. The version is the newest stable one this Rancher's catalog offers;
pin it with `longhorn_version` on the component (e.g. `110.1.1+up1.12.2`).
Longhorn needs roughly 0.5 to 1 GiB of memory per node.

## Images

Both images are SUSE enterprise PAYG: SLES 16 (`sles-16.0`) and SLE Micro
6.1 (`sl-micro-6.1`), from the same [catalog](../../catalog/README.md) `mlm-clients`
uses. Each is published for x86_64 and arm64, and the build is picked from the
instance type, so a Graviton `t4g`/`m7g` type gets the arm64 image.
Nothing here uses openSUSE or Leap.

Either image works for the Rancher server, which runs RKE2 installed with
`INSTALL_RKE2_METHOD=rpm` - zypper on SLES 16, `transactional-update` on SLE
Micro. The role reboots when an install stages one (`/run/reboot-needed`, the
same signal `mlm-server` watches), which is what a transactional image needs
before the packages are active and persistent. The default is SLES 16 only
because it is the plainer of the two to debug mid-demo.

Downstream nodes are different: `rancher-system-agent` installs the distro
there, so the install method is Rancher's choice and cannot be pinned to rpm
the way the server's own RKE2 can. The role still reboots a node when
something staged an update, but SLE Micro is the less-travelled path for
downstream nodes for that reason.

The roles also skip their package task on a transactional image, where
`zypper install` exits 0 without installing anything.

`suse-demo down -e <name> rancher --cascade` tears down just this component and
the Harvester import that depends on it; `suse-demo down -e <name>` includes it.

## Notes

- Rancher is reached at **`rancher.<private_domain_name>`** in the networking
  module's private Route53 zone, with Rancher's own generated CA. The
  downstream nodes and a Harvester in the same subnet are in that VPC, so the
  VPC resolver answers for them and their agents pin that CA on first contact.
  No public hostname and no Let's Encrypt.
- **An EKS cluster created from the Rancher UI is not in that VPC** (the
  [`eks` component](../eks/README.md) avoids this) unless you
  pick the demo subnets yourself: Rancher's default is to build EKS its own
  VPC, which has no peering to the demo VPC and is not associated with the
  private zone. The cluster provisions fine and then never registers -
  `cattle-cluster-agent` fails with `Could not resolve host:
  rancher.suse.demo`, while Rancher's UI keeps showing "Waiting for cluster to
  finish creating". The condition to read is `Ready: Cluster agent is not
  connected`. Either select the demo VPC's subnets when creating the cluster,
  or associate a second private zone for `<private_domain_name>` with the EKS
  VPC holding an A record for `rancher.` that points at the Rancher Elastic IP
  - the public address works because Rancher's 443 is open and its certificate
  covers that name.
- Because the hostname is private, **browsing the UI needs one of**: an
  `/etc/hosts` entry pointing it at the Elastic IP (the
  `rancher_browser_access` output prints the exact line), a VPN, or an SSH
  tunnel into the VPC.
- Set `public_hostname: true` if something *outside* the VPC must
  register, or you want a browser-trusted certificate. That switches Rancher
  to `rancher.<elastic-ip>.sslip.io` with Let's Encrypt. `rancher_hostname`
  and `rancher_tls_source` (under `terraform_vars`) override either choice; a `check` block warns if
  you ask for Let's Encrypt on a name that cannot answer the ACME challenge,
  since that hangs rather than failing cleanly.
- The downstream clusters are Rancher *custom* clusters: every node runs etcd,
  control plane and worker. That is the right shape for a demo, not for
  production.
- Demo applications are not installed by this component. The
  [`appco` component](../appco/README.md) deploys Application
  Collection charts to the clusters through Fleet.
- **Longhorn's host prerequisites are installed for you**, even though
  Longhorn itself is not. `longhorn-manager` runs `iscsiadm` in the host mount
  namespace and crashloops without `open-iscsi`, which SL Micro does not ship;
  every PVC then sits Pending because no storage class is ever created, which
  looks like a Longhorn bug and is a missing RPM. The `rancher-downstream`
  role installs `open-iscsi` and `nfs-client` and enables `iscsid` before the
  clusters are built - on a transactional node that means a new snapshot and a
  reboot, which is why it runs while the nodes are still empty rather than
  against three live etcd members. Set
  `downstream_install_storage_prereqs: false` under `terraform_vars` to skip it.
- The Rancher server is **one node at 4 vCPU / 16 GiB** (`m7i.xlarge`), which
  is Rancher's documented "Small" tier for an upstream node. That tier covers
  up to *150* clusters, so attaching a handful - the local cluster plus
  downstream K3s, RKE2, EKS and an imported Harvester - is well inside it:
  the binding constraint is the per-node floor, not the cluster count. The
  instance is deliberately not burstable, because a server with several
  clusters permanently attached carries continuous load rather than bursts
  and would exhaust T-family CPU credits. Two `check` blocks warn at plan
  time if you size below the floor or pick a burstable type with
  `cpu_credits = "standard"`.
- Going to **three Rancher nodes buys availability, not capacity** - that
  table is per node, so HA means 3x the same size. Worth it for production,
  not for making one server hold more clusters.
- This is **Rancher Prime**, not community Rancher: the chart comes from
  `charts.rancher.com/server-charts/prime` and that chart's own
  `systemDefaultRegistry` default is `registry.rancher.com`, so the images
  come from the Prime registry too. No pull secret is needed - the registry
  issues an anonymous token for `rancher/rancher`.
- The Prime install runs **unregistered** by default, which works fine for a
  demo. To register it with the SUSE Customer Center, pass a code at run time
  rather than committing one:
  `ansible-playbook ... -e rancher_scc_reg_code="$RANCHER_SCC_REG_CODE"`.
- For EKS, use the [`eks` component](../eks/README.md), which builds the
  cluster in the demo VPC and imports it. Creating one from the Rancher UI
  instead needs a **cloud credential** (an IAM user's access key and secret),
  not an instance role on the Rancher server: Rancher stores the credential
  and calls AWS with it.
- Every instance carries its image's PAYG licence charge on top of the EC2
  price, which on types this small is a large share of the total - instance
  count matters more here than instance size.
