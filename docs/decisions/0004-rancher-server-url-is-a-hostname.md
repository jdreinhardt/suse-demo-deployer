# 0004. Rancher is reached at a hostname, private by default

Status: accepted. Applies to `components/rancher` (`local.rancher_hostname` in
`terraform/main.tf`, and the `public_hostname` input).

## Context

Every downstream cluster agent connects to Rancher's `server-url`, one value
shared by all of them, and verifies the server certificate's hostname. A raw
IP address would tie the certificate and every agent to one address.

## Decision

Rancher is reached at a name. By default it is the private Route 53 name
(`rancher.<domain>`), which everything in the VPC resolves: the downstream
nodes, a Harvester cluster in the same VPC, and the node group of an EKS
cluster Rancher provisions there. Nothing public is involved.

`public_hostname: true` swaps in an sslip.io name derived from the Elastic IP
(sslip.io resolves `a-b-c-d.sslip.io` to `a.b.c.d` with no zone to manage).
That is what Let's Encrypt needs: a publicly resolvable name, reachable on
port 80 for the ACME challenge.

## Consequences

- **A cluster outside the demo VPC cannot register** with the private name.
  Its `cattle-cluster-agent` fails with "Could not resolve host", and Rancher
  shows the cluster as waiting, with "Waiting for cluster to finish creating";
  the telling condition is "Ready: Cluster agent is not connected". It reads
  as a cloud provider problem and is DNS. This was hit with an EKS cluster
  created from the Rancher UI, which built its own VPC.
- Fixes, in order of preference: create the cluster in the demo VPC (the `eks`
  component does); or associate a private zone for the same domain with the
  cluster's VPC, holding the Rancher name pointed at Rancher's Elastic IP.
  That works because Rancher's 443 is open to the internet and its
  certificate is for that exact name; or use `public_hostname`.
