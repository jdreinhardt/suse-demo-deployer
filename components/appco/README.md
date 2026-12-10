# appco: Application Collection charts

The `appco` component deploys charts from the SUSE Application Collection to
the Rancher downstream clusters, through Fleet on the Rancher server: one
Fleet `HelmOp` per chart in `fleet-default`, installed straight from the
AppCo registry. No Git repository is involved. It needs the `rancher`
component and an Application Collection user (or service account) and
access token:

```yaml
secrets:
  appco_username: op://Work/Application Collection/username
  appco_token: op://Work/Application Collection/token

components:
  appco:
    # clusters: [k3s-demo, eks-demo]   # default: every downstream cluster
    charts:                             # merged over the defaults
      postgresql: { version: 17.5.0, clusters: [eks-demo] }
      redis: {}                         # any AppCo chart, by name
      # cert-manager: { enabled: false }
```

The defaults are `cert-manager` and `postgresql`, with the values each needs
to work, so they are not rediscovered by hand:

- AppCo's **cert-manager** ships with its CRDs turned off (`crds.enabled:
  false`), unlike the upstream chart, so a default install leaves the
  cainjector crash-looping and the release failed. The component sets
  `crds.enabled` and `crds.keep`.
- AppCo's **postgresql** needs `podSecurityContext.fsGroup: 1000` to write to
  its volume, and a default storage class for its 8 GiB claim.
- **Every chart needs a pull secret.** The Rancher UI adds
  `global.imagePullSecrets` when it installs an AppCo chart; nothing else
  does. The component stores the credentials as `application-collection` in
  `fleet-default`, Fleet copies that secret to each target cluster, and every
  chart is given it.

A chart entry takes `chart`, an OCI reference (default
`oci://dp.apps.rancher.io/charts/<name>`),
`version` (default the latest), `namespace` (default the chart name),
`values`, `clusters`, and `enabled`. Clusters that join later, such as an EKS
import or a cluster added to `rancher.clusters`, get the charts when they
arrive. A chart that keeps data needs a default storage class on its
clusters: K3s has `local-path`, EKS (with the `eks` component) has `gp3`, and
RKE2 clusters get Longhorn unless their `storage` is `none` (see
[Storage](../rancher/README.md#storage)). `up` waits up to 15 minutes in all for every chart to
be ready on every target.

Changing a chart's storage after it is deployed (turning persistence on or
off, or resizing it) fails with `volumeClaimTemplates ... field is immutable`:
Kubernetes cannot change a StatefulSet's volumes in place. Set the chart to
`enabled: false`, run `suse-demo up`, then set it back and run `suse-demo up` again.
Removing it deletes the release, and the old volume stays behind (Helm keeps
StatefulSet claims).
