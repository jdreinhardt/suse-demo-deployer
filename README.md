# SUSE Demo Deployer

Builds SUSE demo environments on AWS from one YAML file. Describe an
environment in `envs/<name>.yaml`, and the `suse-demo` command brings it up in
dependency order, resumes it after a failure, and tears it down. It drives
OpenTofu and Ansible for you; a terminal UI (`suse-demo ui`) does the same
with a wizard for writing the file.

The bundled components:

| Component | What it deploys |
|---|---|
| `networking` | A VPC, subnets, a NAT gateway and a private Route 53 zone |
| `mlm` | SUSE Multi-Linux Manager, with SLES, SL Micro, Ubuntu and Amazon Linux clients registered to it |
| `rancher` | Rancher Prime on RKE2, plus K3s and RKE2 downstream clusters |
| `liz` | Liz, the AI assistant in Rancher, backed by Amazon Bedrock |
| `appco` | SUSE Application Collection charts on the downstream clusters, through Fleet |
| `eks` | An Amazon EKS cluster, imported into Rancher |
| `harvester` | A SUSE Virtualization (Harvester) cluster on EC2, imported into Rancher |

You can add your own; see [docs/writing-a-component.md](docs/writing-a-component.md).
[docs/DESIGN.md](docs/DESIGN.md) explains how the tool works and
[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) what it deploys.

These are demo environments, not production ones: admin UIs are reachable
from the CIDRs you allow, credentials are written to local files under
`.build/`, and sizes are chosen to show the products, not to run workloads.

### It costs money: tear down when you are done

Everything runs in your AWS account and is billed to it while it exists.

- Most instances use SUSE **pay-as-you-go** images, which add a licence charge
  to the EC2 price. The NAT gateway, load balancers and EBS volumes are billed
  by the hour too. `mlm` and `rancher` with the example's clients and clusters
  come to about ten instances.
- `eks` adds the EKS control plane charge; `harvester` runs three
  `m8i.4xlarge` instances by default and is the most expensive component by
  far. Both are off in the example environment.
- `liz` calls Amazon Bedrock, billed per token.

When you are finished:

```bash
suse-demo down -e <name>     # destroys every component, in reverse order
suse-demo sweep -e <name>    # lists anything still tagged for the environment
```

`sweep --delete` removes what `down` could not (after a lost state file, say).
The S3 state bucket is kept; delete it yourself if you no longer need it.

### Prerequisites

- **Python 3.11 or later** and [uv](https://docs.astral.sh/uv/) (or pipx).
- **An AWS account and credentials** for it, with permission to create what
  the environment needs: see [AWS credentials](#aws-credentials) and
  [AWS permissions](#aws-permissions). PowerUserAccess is not enough for
  `mlm`, `eks` or `harvester`, which create IAM roles.
- **An EC2 key pair** in the target region, and its private key on this
  machine. The tool and Ansible use it to reach the instances.
- **SUSE Customer Center credentials** (an organisation's mirroring user and
  password) for `mlm` to sync its repositories. `liz` needs an Amazon Bedrock
  API key, `appco` an Application Collection user and token, and `harvester`
  an AMI you build first (see [SUSE Virtualization demo](#suse-virtualization-demo)).
- **OpenTofu** is optional: one on your `PATH` (1.10 or later) is used, and
  otherwise a pinned release is downloaded on first use and checked against a
  checksum that ships with the tool. Set `SUSE_DEMO_TOFU` to use a particular
  binary.
- **Ansible** comes with the package (`ansible-core`); its collections are
  installed on first use. The AWS CLI, Make and jq are not needed.

### Install

Install the tool from git. The bundled components ship inside the package, so
it runs from any folder:

```bash
uv tool install git+https://github.com/jdreinhardt/suse-demo-deployer
```

`pipx install git+https://github.com/jdreinhardt/suse-demo-deployer` does the
same, as does `uv tool install .` in a checkout. Then work from a folder
holding an `envs/` directory (copy [envs/example.yaml](envs/example.yaml)
into it); `.build/` is created beside it, and `suse-demo new` writes a new
environment file with the wizard.

To work on the tool or the components, install it editable instead, so it
runs the code and components in this checkout:

```bash
uv venv && uv pip install -e . --group dev
```

Then put `.venv/bin` on your `PATH` (in fish: `fish_add_path
$PWD/.venv/bin`), or call `.venv/bin/suse-demo`. [tests/README.md](tests/README.md)
explains the test suite.

### AWS credentials

The tool doesn't sign you in and doesn't need the AWS CLI. It reads
credentials the standard AWS way, and so do OpenTofu, Ansible and component
scripts. It passes them `AWS_PROFILE` when the env file sets `aws.profile`,
and `AWS_REGION` always. Any of these works:

- **A profile:** set `aws.profile` in the env file, or `AWS_PROFILE` in your
  shell. The profile in `~/.aws/config` can be IAM Identity Center (SSO), an
  `aws login` session, an assumed role, or a `credential_process` helper such
  as aws-vault or granted.
- **Keys in the environment:** `AWS_ACCESS_KEY_ID` and
  `AWS_SECRET_ACCESS_KEY`, plus `AWS_SESSION_TOKEN` for temporary keys.
- **From 1Password:** keep the keys in a vault and let `op` supply them for
  one run:

  ```bash
  printf 'AWS_ACCESS_KEY_ID=op://Private/aws-demo/access key id\nAWS_SECRET_ACCESS_KEY=op://Private/aws-demo/secret access key\n' > aws.env
  op run --env-file=aws.env -- suse-demo up -e <name>
  ```

- **An instance or CI role** when the tool runs on EC2 or in a pipeline.

SSO and `aws login` sessions expire after some hours, and only the AWS CLI
can sign in again (`aws sso login` or `aws login`). When one has expired,
`suse-demo` stops with the AWS message saying so, before it changes anything. AWS
credentials don't go in the env file as `env:`/`op://` references. Those are
for the components' own secrets; use one of the routes above instead.

### AWS permissions

`validate` and `up` check that you may run the AWS actions the environment
needs, before anything is created. Each component lists the actions its
OpenTofu module calls under `permissions:` in its `component.yaml`; the tool
adds its own (the checks, and the state bucket). They are checked with AWS's
IAM policy simulator, which takes in your role's policies, its permissions
boundary and any Organizations SCPs, for the environment's region.

- AWS's PowerUserAccess is not enough for `mlm`, `harvester` or `eks`: they
  create IAM roles. `networking` and `rancher` need no IAM actions.
- `validate --principal <role or user ARN>` checks someone else's role, for
  example before handing an environment file to a colleague.
- `suse-demo permissions -e <name> [COMPONENTS]` lists the actions per component;
  with `--policy` it prints an IAM policy granting them, for whoever sets up
  the role that deploys the environment. It needs no AWS access. The policy
  grants:
  - regional actions in the environment's region only;
  - IAM actions on roles and instance profiles named `<env>-*` only (the
    modules name everything account-wide that way), so `iam:PassRole`
    cannot hand any other role to EC2 or EKS;
  - the state bucket's actions on the bucket and `<env>/*` in it;
  - what the check itself and `suse-demo sweep` call.

  All components together come to about 5,300 of the 6,144 characters a
  managed policy may hold; the command warns when a policy is too long, and
  one per component (`suse-demo permissions -e <name> eks --policy`) can be
  attached side by side. IAM Access Analyzer still warns about the wildcards
  in the `iam:PassRole` and `iam:CreateServiceLinkedRole` resources.
- `suse-demo component check-permissions -e <name>` keeps the lists honest. Each
  stage tags its AWS calls in their user agent (`app/demo.<env>.<component>.<stage>`,
  through `TF_APPEND_USER_AGENT` for OpenTofu and `AWS_SDK_UA_APP_ID` for the
  AWS SDKs and CLI), and the tool tags its own `app/demo.tool.<env>`. The command
  reads CloudTrail's event history for your calls since the environment's
  first logged run (or `--since 6h`), in its region and us-east-1, and
  reports, per component, every action it called but does not list (with a
  snippet to paste under `permissions:`), and those it lists but did not
  call. Deploy and tear down first, and allow CloudTrail 5 to 15 minutes. It
  exits 1 when something is missing, and needs `cloudtrail:LookupEvents`.
- The check asks about any resource, except IAM roles (`<env>-*`) and the
  state bucket. A policy that grants an action only on other particular
  resources shows as not granted, and `up --skip-checks` gets past it.
  Checking needs `iam:GetRole` (to find an SSO role's path) and
  `iam:SimulatePrincipalPolicy`; without them the check is skipped with a
  warning.

### Quick start

1. Copy [envs/example.yaml](envs/example.yaml) to `envs/<name>.yaml` and fill it
   in, or run `suse-demo new` for the wizard. It holds
   everything the environment needs: name, region, key pair, state bucket,
   tags, private domain, admin CIDRs, secret references and each component's
   settings. `envs/*` is gitignored apart from the example.
2. Make the secrets it references available. The example reads the SCC
   credentials from `MLM_SCC_USERNAME` and `MLM_SCC_PASSWORD`; `op://` and
   `file:` references work too.
3. `suse-demo validate -e <name>` checks the file, the references between
   components, the local tools, and AWS: credentials, permissions, key pair, quotas, pinned
   AMIs, each image's SSM parameter (and, for the private Harvester images,
   the AMI it points at) and the state bucket.
4. `suse-demo up -e <name>` deploys every enabled component in dependency order,
   running independent stages in parallel. It runs the same checks first,
   AWS ones included (for just the components it is about to deploy), and
   stops before creating anything if one fails; `--skip-checks` skips the AWS
   ones. It waits for the MLM channel sync before registering the clients, so
   a first run takes a while.
5. `suse-demo outputs -e <name>` prints the URLs, credentials, and every host with
   its public and private IP and FQDN.
6. `suse-demo down -e <name>` destroys it all.

### Commands

```
suse-demo validate -e ENV [--offline]       check everything, change nothing
              [--principal ARN]             check another role's AWS permissions
suse-demo plan -e ENV [COMPONENTS]          tofu plan the stages whose inputs exist
              [--graph]                     only show which stage waits for which
suse-demo up -e ENV [COMPONENTS]            deploy, resuming where the last run stopped
              [--until COMPONENT.STAGE]     stop after this stage
              [--parallel N] [-v]
              [--skip-checks]               skip validate's AWS checks first
suse-demo down -e ENV [COMPONENTS]          destroy, in reverse dependency order
              [--cascade] [-y]              --cascade takes dependents down too
suse-demo status -e ENV                     each stage's progress
suse-demo outputs -e ENV [COMPONENTS]       URLs, credentials and a table of hosts
              [--all] [--json]              --all adds every stage output; --json for scripts
suse-demo inputs -e ENV COMPONENT           a component's inputs, defaults included
suse-demo permissions -e ENV [COMPONENTS]   the AWS actions they need, per component
              [--policy]                    as an IAM policy (JSON)
suse-demo migrate-state -e ENV --to KIND    move the state to another backend
              [--config KEY=VALUE] [-y]     and point the environment file at it
suse-demo trust -e ENV [COMPONENTS]         approve external components to run here
suse-demo update -e ENV [COMPONENTS]        fetch git and archive sources afresh
suse-demo component validate FOLDER         check a component folder on its own
suse-demo component schema [-o FILE]        the JSON Schema for component.yaml
suse-demo component pack FOLDER [-o DIR]    archive a component, print its sha256
suse-demo component check-permissions       compare the AWS calls each stage made
              -e ENV [COMPONENTS]           (from CloudTrail) with permissions:
              [--since WHEN] [--user NAME]
suse-demo sweep -e ENV                      AWS resources still tagged with the env
              [--delete] [-y]               --delete removes them, after asking
suse-demo list                              every environment in envs/
suse-demo unlock -e ENV                     release a lock left by a run that died
suse-demo ui                                the TUI: environments, runs you can watch
suse-demo new [NAME]                        a new environment file, with the wizard
suse-demo edit -e ENV                       an environment file, with the wizard
```

`suse-demo up mlm` brings up `mlm` and what it depends on. A re-run skips every
stage whose inputs and code are unchanged, so after a failure fix the cause and
run the same command again.

### The TUI

`suse-demo ui` opens a terminal UI over the same commands. The home screen lists
the environments in `envs/` with each one's status (up, partly up, failed,
stopped, running, not deployed), and the highlighted one's stages beneath,
coloured by state, sorted by name. Its buttons open, make, edit, validate,
bring up, take down or sweep an environment (Down is greyed out while
nothing is deployed); Validate, Up, Down and Sweep open the environment's own
screen and start there. That screen shows its stages, which update live during a
run (a switched-off component's are left out unless they ran), its outputs
and host table, the run's log, each stage's log file, and the file itself.
Validate, Up, Down, Stop, Sweep, Unlock and Edit act on it. Down asks first,
naming what it destroys; Stop stops the way Ctrl-C does, so the next Up
resumes. Sweep lists what is still tagged for the environment in AWS and
deletes it only if you say so. Quit (home) and Back (an environment) sit at
the bottom right, where the wizard's buttons are. A lock column says what
holds an environment's run lock; when a run died mid-stage (its stages say
running, but its process is gone), the status reads "stopped (run died)" and
the panel says whether Up resumes or Unlock is needed first. `suse-demo list`
uses the same status words and lock column.
Without AWS (logged out, offline) it still shows the plan: every stage and
what it waits for, with the progress this machine last saw.

![The home screen](docs/images/tui-home.svg)

![The environment screen](docs/images/tui-environment.svg)

`suse-demo new` makes an environment file with a wizard, and `suse-demo edit -e <name>`
opens the wizard on an existing one. Its steps are basics, network and state,
components, one page per component built from that component's inputs,
secrets, and a review, listed in a sidebar: pick one to go back to it, or
forward, which checks each step on the way and stops at the first with a
problem. Ticking a component ticks what it depends on, and a
page asks only what applies to the components chosen. An external component
is added on the components step by its source (`path:`, `git::` or an
archive); it is fetched, named from its `component.yaml` and gets a page like
the bundled ones, and Up asks to trust it before it runs. Image lists offer only
the images a component takes; MLM's products are picked from a list with what
each takes to sync; AppCo's clusters are picked from those the Rancher and EKS
pages define. A new map entry, such as an MLM client, can be several at once,
numbered after a name or the image. Secrets go in the file as references
(`env:`, `op://`, `file:`), never values. Without a password manager, paste
the value itself into the secrets step: it is hidden, and on Write it is kept
in a file of its own under `~/.config/suse-demo/secrets/<env>/`, mode 0600, which
the reference names. With
AWS credentials it offers regions, key pairs, buckets and your public address
to pick from; without them, every field is plain text. An edit changes only
the lines it must, so comments and layout stay, and the review shows the diff
before anything is written. Check with AWS on the review runs what
`suse-demo validate` checks (credentials, permissions, key pair, quotas, images)
on the file as it would be written, before it is.

![A component page in the wizard](docs/images/tui-wizard.svg)

### Layout

```
envs/<name>.yaml               one environment each (gitignored but the example)
components/<name>/component.yaml   the component's inputs, secrets and stages
components/<name>/terraform/   root module(s) for the component
components/<name>/ansible/     its playbooks, with their roles beside them
catalog/images.tfvars.json     the OS images any component can launch
examples/components/           components that do not ship, such as the guide's example
docs/writing-a-component.md    how to write a component
docs/component.schema.json     the JSON Schema for component.yaml
docs/decisions/                why things are the way they are
src/suse_demo/                 the CLI
scripts/bump_tofu.py           pin a new OpenTofu release from its signed
                               checksums (needs gpg, cosign or sigstore)
scripts/bump_collections.py    pin newer Ansible collections, listing the
                               changes that could break the playbooks
.build/<env>/                  generated per environment: Terraform working
                               data, inventories, credentials (gitignored)
```

### Environments

Each environment is one file in `envs/`. Terraform state lives at
`<env>/<component>/<stage>/terraform.tfstate` in the state bucket, generated
files under `.build/<env>/`, and account-wide resource names (IAM roles, load
balancers) start with `<env>-`. Every resource is tagged `demo:env` and
`demo:component`, plus the file's `tags`.

To move an environment's state, say from `local` to a bucket once it is worth
sharing, run `suse-demo migrate-state -e <name> --to s3 --config bucket=<bucket>`.
It copies each stage's state with `tofu init -migrate-state`, checks the copy
has the same resources and outputs, moves `suse-demo status`'s progress with it
and rewrites the file's `state:` block. It refuses if the target already holds
state for the environment, and leaves the old state in place until you remove
it. Empty states (what a teardown leaves) are skipped.

A component is deployed when the file lists it, unless it sets
`enabled: false`. Its settings are the inputs `suse-demo inputs` lists; any other
Terraform variable goes under `terraform_vars`. Components pass values to each
other through declared outputs, never by reading each other's state.

A component's `depends_on` lists the components it cannot exist without: `up`
brings them along, `down` removes dependants first. Stages, though, wait only
for what they use. A stage that references `${{ components.X.outputs... }}`
waits for X's `ready` stage, and `after:` can name another component's stage
as `X.stage`; a dependency that no stage waits for either way holds back the
component's first stages until it is ready. So the EKS control plane builds
while Rancher is still installing, and only the import waits for Rancher.
`suse-demo plan -e <name> --graph` shows what each stage waits for.

### External components

The components in `components/` ship with the tool. Others come from a
`source:` on the entry; the key must be the component's `name` from its
`component.yaml`, whatever its folder is called. To write one, see
[docs/writing-a-component.md](docs/writing-a-component.md).

```yaml
components:
  my-app:
    source: path:../my-components/my-app        # a folder, read live
  eks:
    source: git::https://github.com/<org>/demo-components//eks?ref=v1.2.0
    version: "~> 1.2"                           # optional: >= 1.2, < 2.0
  storage:
    source: https://example.com/storage-0.3.0.tar.gz
    sha256: "9f2c…"                             # required for a download; quote it
  local-zip:
    source: file:./downloads/storage-0.3.0.zip
```

- `git::` and archive sources are fetched once into `~/.cache/suse-demo/components`
  and recorded in the environment's `env.lock`, so later commands use that exact
  commit or archive offline, and a tag that moves changes nothing.
  `suse-demo update -e <name> [COMPONENT...]` fetches them afresh and shows what
  changed. `suse-demo up` records what it deployed, and `suse-demo down` tears down with
  that code even after an update or an edit to `source:`.
- `path:` is read live on every run, for working on a component; `up` notes
  when its files changed since the last run. `down` on another machine needs
  the same folder there, and warns when its files differ from what deployed.
- After `//`, a folder inside the repository or archive. Without one, the
  archive's top folder (or its single top-level folder) must hold
  `component.yaml`.
- Archives are `.tar.gz`, `.tgz` or `.zip`. Entries outside the folder,
  absolute paths, symlinks and devices are refused.
- `version:` takes `>=`, `>`, `<=`, `<`, `==`, `!=` and Terraform's `~>`,
  comma-separated. `validate` fails when the component does not match.
- A component that needs Ansible collections the tool does not ship lists them
  in a `requirements.yml` beside its `component.yaml` (`collections:` only;
  put roles in the component). They are installed once per version of that
  file into `~/.cache/suse-demo/collections/<hash>` and come first for that
  component's playbooks, so two components can pin different versions. `suse-demo
  trust` shows them, and `validate` warns about any without an exact version.
- **External components run code on this machine**, so each must be approved
  before `up`, `plan` or `down` runs it: `suse-demo trust -e <name>` shows where
  each comes from and what its stages run, and asks. Approval is tied to the
  content, so a new commit or archive asks again; a `path:` folder is approved
  once, since it changes with every edit. Approvals are kept in
  `~/.config/suse-demo/trust.json`.
- `suse-demo component pack <folder>` writes `<name>-<version>.tar.gz`, the same
  bytes for the same files, and prints its `sha256`. In a git repository it
  packs the files git tracks; local state and `terraform.tfvars` never go in.

With the `s3` backend, `env.lock` is kept beside the state
(`s3://<bucket>/<env>/_demo/env.lock`), so every machine runs the same code:
commands that use the backend read that copy first and say so when it differs
from this machine's, and only `up` and `update` change it. `.build/<env>/env.lock`
is a cache of it, read by `validate --offline` and `plan --graph`, which never
touch the backend. With any other backend, `env.lock` lives in `.build/` on
this machine only, and other machines resolve sources afresh on first use; pin
git sources to a tag or commit you will not move.

## Rancher Prime demo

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

### Defining the clusters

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

### Storage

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

### Images

Both images are SUSE enterprise PAYG: SLES 16 (`sles-16.0`) and SLE Micro
6.1 (`sl-micro-6.1`), from the same [catalog](catalog/README.md) `mlm-clients`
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

### Notes

- Rancher is reached at **`rancher.<private_domain_name>`** in the networking
  module's private Route53 zone, with Rancher's own generated CA. The
  downstream nodes and a Harvester in the same subnet are in that VPC, so the
  VPC resolver answers for them and their agents pin that CA on first contact.
  No public hostname and no Let's Encrypt.
- **An EKS cluster created from the Rancher UI is not in that VPC** (the
  [`eks` component](#eks-in-rancher) avoids this) unless you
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
  [`appco` component](#application-collection-charts) deploys Application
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
- For EKS, use the [`eks` component](#eks-in-rancher), which builds the
  cluster in the demo VPC and imports it. Creating one from the Rancher UI
  instead needs a **cloud credential** (an IAM user's access key and secret),
  not an instance role on the Rancher server: Rancher stores the credential
  and calls AWS with it.
- Every instance carries its image's PAYG licence charge on top of the EC2
  price, which on types this small is a large share of the total - instance
  count matters more here than instance size.

## EKS in Rancher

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

## Liz, the AI assistant

The `liz` component installs Liz, the SUSE AI Assistant, on the Rancher
server: the `rancher-ai-agent` chart and the `rancher-ai-ui` extension,
answering through Amazon Bedrock. It needs the `rancher` component and a
Bedrock API key:

```yaml
secrets:
  bedrock_token: op://Work/Bedrock/api key

components:
  liz:
    model: us.amazon.nova-pro-v1:0     # the default
    # bedrock_region: us-east-1        # default: the environment's region
```

- The model and key are chart values, so a reinstall or `suse-demo up` keeps them.
  Set by hand under Global Settings -> AI Assistant, a later `helm upgrade`
  blanks them.
- **Agent 1.1.1 cannot hold a conversation with the Claude 5-5 models.** It
  replays thinking blocks after rewriting earlier messages, so the first
  answer works and the second fails with `Invalid signature in thinking
  block`. It looks like a dead connection, not an error. Nova Pro has no
  thinking blocks and works.
- The agent is installed with `helm`, not from Rancher's catalog. Every
  published chart declares `rancher-version < 2.14` and `kube-version <
  1.35`, so the catalog refuses it on this Rancher; the annotations are
  stale and the agent runs fine.

## Application Collection charts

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
[Storage](#storage)). `up` waits up to 15 minutes in all for every chart to
be ready on every target.

Changing a chart's storage after it is deployed (turning persistence on or
off, or resizing it) fails with `volumeClaimTemplates ... field is immutable`:
Kubernetes cannot change a StatefulSet's volumes in place. Set the chart to
`enabled: false`, run `suse-demo up`, then set it back and run `suse-demo up` again.
Removing it deletes the release, and the old volume stays behind (Helm keeps
StatefulSet claims).

## SUSE Virtualization demo

A separate, opt-in component: a Harvester (SUSE Virtualization) cluster on EC2
instances with nested virtualization enabled, imported into the Rancher Prime
server so it appears under Virtualization Management alongside the K3s and RKE2
clusters.

Nothing is nested twice. Harvester itself runs on bare EC2 instances; the only
virtual machines involved are the guests Harvester runs.

The Terraform lives in [`components/harvester/terraform/`](components/harvester/terraform),
which is a thin root module around
[`modules/harvester-on-aws`](components/harvester/terraform/modules/harvester-on-aws) - a copy of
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

### The AMI is a prerequisite

There is no published Harvester AMI. The upstream project builds one with
`make ami`, registers it, and publishes a **private SSM parameter** pointing at
it:

```
/suse/ami/<arch>/latest        a SUSE Virtualization build   catalog: suse-virtualization
/harvester/ami/<arch>/latest   an upstream Harvester build   catalog: harvester
```

Both are entries in the shared [image catalog](catalog/README.md), marked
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

### Sizing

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

### How it is addressed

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
  [`security_groups.tf`](components/harvester/terraform/security_groups.tf): a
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
  its readme has you make the role by hand - so [`iam.tf`](components/harvester/terraform/iam.tf)
  creates it here, scoped to the Harvester subnet. Without that role the
  controller runs and moves nothing, which is the failure mode worth knowing
  about.
- `harvester_control_plane_via_nlb` also puts 6443 behind the load balancer, for
  `kubectl` from outside the VPC. Off by default: it needs an AMI whose
  `configure.sh` writes the RKE2 tls-san drop-in on every node, and without that
  `kubectl` fails verification whenever the balancer does not pick node 1.
  Driving the cluster through Rancher's proxy needs none of it.

### The Rancher import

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

### Reaching guest VMs from the VPC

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

When done, `suse-demo down -e <name>` tears down all of the environment's
infrastructure, and `suse-demo sweep -e <name>` lists anything still tagged with it.
Other environments in the bucket are left alone.

If something survives a teardown (a failed `down`, or a lost `.build/` folder
with local state), `suse-demo sweep -e <name> --delete` deletes what the listing
shows: instances, load balancers, NAT gateways, endpoints and the rest of the
network, VPC last, plus tagged IAM roles and Route 53 zones. It touches only
resources tagged `demo:env=<name>`, never the account's default VPC, and lists
any type it cannot delete for you to remove by hand. Prefer `suse-demo down` while
the state is intact: sweep leaves OpenTofu state that still lists what it
deleted.
