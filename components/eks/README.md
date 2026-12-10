# eks: an EKS cluster in Rancher

The `eks` component: an Amazon EKS cluster built by OpenTofu inside the demo
VPC and imported into Rancher Prime, so it sits under Cluster Management next
to the K3s and RKE2 clusters. Opt-in, and it needs the `rancher` component.

```yaml
components:
  eks:
    node_count: 2                    # default 2 x t3.large
    # node_instance_type: m7g.large  # a Graviton type gets arm64 nodes
    # kubernetes_version: "1.34"     # default: EKS's current default
    # admin_principal_arns: [arn:aws:iam::123456789012:role/Team]
```

`suse-demo up -e <name> eks` brings up Rancher too if it is not there. The EKS
cluster builds while Rancher is still installing; only the import waits for
Rancher. Expect about 20 minutes: the control plane takes 10 or more, then
the node group, then the import waits for Rancher's agent to connect from
inside the cluster. `suse-demo
outputs` prints the `aws eks update-kubeconfig` command for using it directly.

What it builds:

- **Two private subnets** in the demo VPC (`10.0.40.0/24` and
  `10.0.41.0/24`, one per availability zone, since EKS needs two), behind the
  demo NAT gateway. Set `subnet_cidrs` to move them.
- **The cluster**, with its API reachable privately inside the VPC and
  publicly (`api_public_cidrs`, default anywhere; IAM still decides who gets
  in). OpenTofu uses the public endpoint from wherever it runs, on deploy and
  on teardown, so restricting it to your current address can break a later
  `down` from somewhere else. Support is set to standard, so an old version
  is upgraded by EKS rather than moved to extended support at six times the
  price.
- **A managed node group** on Amazon Linux 2023, the image EKS manages. The
  nodes carry the environment's tags through a launch template, so `suse-demo
  sweep` sees them.
- **The EBS CSI driver** and a default `gp3` storage class, so PVCs bind.
  Volumes it creates are tagged too: delete PVCs before tearing down, or
  `suse-demo sweep -e <name> --delete` removes the volumes left behind.
- **Access entries** instead of the `aws-auth` ConfigMap. Whoever deploys is
  cluster admin; `admin_principal_arns` adds others. The old limit (only the
  creator can reach an EKS cluster) no longer applies.

The import runs on the Rancher server, which reaches the cluster's private
API endpoint inside the VPC. The server has no AWS identity, so OpenTofu
creates a `rancher-import` service account in `kube-system` with
cluster-admin, and the import applies Rancher's registration manifest with
its token. Its agent then resolves Rancher's private name through the VPC
resolver, which is why the cluster has to be in the demo VPC. `suse-demo down`
removes Rancher's record of the cluster first, then the cluster.
