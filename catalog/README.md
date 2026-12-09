# Image catalog

`images.tfvars.json` is the one list of operating system images that
components can launch. It is passed to each module that needs it as
`-var-file`, which is why it is JSON in Terraform's variable-file shape
(`{"image_catalog": {...}}`).

Keys name the product and version (`sles-16.0`), so bumping a release is a
visible change wherever the key is used rather than a silent AMI swap. They do
not name an architecture: one entry covers every build of that release.

Each entry has fields that are true of the OS wherever it runs, and a
`sources` block with one entry per cloud provider saying how to find it
there. Today only `aws` exists; see "Other providers" below.

```json
"sl-micro-6.1": {
  "name": "SUSE Linux Micro 6.1",
  "transactional": true,
  "mlm_base_channels": {
    "x86_64": "sl-micro-6.1-pool-x86_64",
    "arm64": "sl-micro-6.1-pool-aarch64"
  },
  "sources": {
    "aws": {
      "ssh_user": "ec2-user",
      "ssm_parameters": {
        "x86_64": "/aws/service/suse/sle-micro/6.1/x86_64/ltd/latest",
        "arm64": "/aws/service/suse/sle-micro/6.1/arm64/ltd/latest"
      }
    }
  }
}
```

Architectures are spelled the way AWS reports them for instance types,
`x86_64` and `arm64`, whatever the publisher calls them in its own paths.

| Field | Meaning |
|---|---|
| `name` | Human-readable product name, for menus and docs |
| `transactional` | `true` for an immutable root managed by `transactional-update` (SL Micro). Package installs need a reboot to take effect, and `zypper install` exits 0 without installing anything. Default `false` |
| `mlm_base_channels` | The MLM base channel a client registers against, per architecture; SUSE spells arm64 `aarch64` in channel names. A missing architecture fails client registration by name. List what a server has with `mgrctl exec -- mgr-sync list channels` |
| `sources.aws.ssm_parameters` | Per architecture, the SSM parameter that points at the current AMI. The architectures listed here are the ones the image can be launched on in AWS. Preferred over a name filter: it is the publisher's own pointer, so it cannot match an unexpected sibling image |
| `sources.aws.ssh_user` | Login user for Ansible. Per provider, because clouds set it differently |
| `sources.aws.private` | `true` for an image you build yourself rather than one a vendor publishes. It exists only in the regions you built it in, so it has to be checked before a deploy. Default `false` |
| `sources.aws.boot_mode` | Boot mode the image must have, where it matters (`uefi` for Harvester). The plan fails if the AMI boots otherwise; `uefi-preferred` satisfies either mode, and an AMI with none set counts as legacy BIOS on x86_64 and UEFI on arm64 |

## Referring to an image

Components take an image as `<key>`, optionally followed by `:<arch>` and
`@<ami id>`:

```hcl
image = "sles-16.0"                                  # architecture follows the instance type
image = "sles-16.0:arm64"                            # pinned arch; amd64/amd and aarch64/arm work too
image = "suse-virtualization@ami-0123456789abcdef0"  # pinned AMI
```

A pinned AMI replaces the SSM lookup for that one deployment - a one-off
build, or a region where a private image's parameter was never published.
AMI ids are per region, which is why they go in the deployment and never in
the catalog. The catalog entry still supplies everything else (login user,
boot mode requirement, base channel).

The architecture comes from, in order: the suffix; a pinned AMI's own
architecture; the instance type, since AWS reports which architectures each
type supports (`m7g.large` is arm64); and otherwise `x86_64`. Where a component picks the instance type itself (an
MLM client without `instance_type`), it picks one of the resolved
architecture.

Every AMI in use, pinned or published, is then read back from EC2, and the
plan fails and names the entry when:

- the suffix, the AMI and the instance type disagree on architecture;
- the image has no build for the architecture;
- the SSM parameter is not published in the region (private images);
- the AMI's boot mode does not satisfy the catalog's `boot_mode`.

[`resolver/`](resolver/) is the Terraform module that does this, shared by
every component that launches instances. It also looks up the AMI, so only
builds a deployment actually uses are read, and an entry costs nothing until
something selects it.

Each component decides which images it accepts:

- **MLM clients:** any public image.
- **Rancher server and nodes:** `sles-16.0` and `sl-micro-6.1` only.
- **Harvester:** the private `suse-virtualization` or `harvester` image,
  chosen with `harvester_image`. These are built by the upstream
  harvester-on-aws project's `make ami`, which publishes the parameter in the
  region it runs in.

## Other providers

A second cloud adds a key beside `aws` under `sources` - for example
`"azure": {"publisher": ..., "offer": ..., "sku": ...}` or
`"gcp": {"project": ..., "family": ...}`, again per architecture - and its
own `ssh_user`. The fields outside `sources` stay shared, and so does the
`<key>:<arch>` naming. Each provider's Terraform reads only its own
block, and an image with no source for the environment's provider is simply
not offered there. Instance types stay out of the catalog: they are per
provider and belong to each component's defaults.
