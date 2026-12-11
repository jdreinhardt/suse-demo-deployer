# Design: a general demo deployment tool

Status: **proposed** (2026-12-07). This document describes where the repo is
headed. [ARCHITECTURE.md](ARCHITECTURE.md) describes what is deployed today.

## Why

The repo began as a Makefile around a few OpenTofu modules and has grown to
five components (networking, MLM server, MLM clients, Rancher Prime,
SUSE Virtualization), each with Ansible configuration. The Terraform and
Ansible code works. The problems are in the layer that holds it together:

- **Config is spread across four places.** `.make_env`, a `terraform.tfvars`
  per module, `-var` flags assembled in the Makefile, and environment
  variables read by playbooks. `check-tfvars` exists only to catch the
  disagreements between them.
- **The order is written down but nothing waits for readiness.** Nobody ran a
  full `make deploy` in practice. Each component had to be checked by hand
  before starting the next (networking, then Rancher, then virtualization).
  MLM clients could not register until the server had finished syncing its
  repositories, and Make has no way to express "wait until ready".
- **Every component is wired in by hand.** A new component touches its own
  folder, the Makefile targets, a `*_VARS` line, the `init` block, and the
  README. Wiring Ansible to Terraform is done three different ways: a host
  passed inline as `-i "<ip>,"`, generated inventories, and two inventories
  merged for the Harvester import.
- **Only one environment can exist.** State keys, the `Project` tag and some
  AWS resource names are hardcoded.
- **It is hard to hand to someone else.** It needs make, tofu, ansible, the
  AWS CLI and jq installed, plus an understanding of the file tree.

The setup done after deploy (Liz, AppCo charts, EKS from the Rancher UI)
happened entirely by hand. After the last teardown, a Route53 zone and some
CloudFormation stacks had to be found and deleted by hand.

## Goals

1. **One file per environment** describes the whole deployment, tags
   included.
2. **One command** brings an environment up, in dependency order. It waits
   for real readiness between steps and resumes where it stopped.
3. **Several environments at once**, fully isolated from each other.
4. **New components cost one folder.** The tool does not change when a
   component is added, whether it ships with the tool or comes from elsewhere.
5. **Easy for others.** One install command, no source tree to manage, and
   a wizard that writes the environment file (`suse-demo new`).

## Non-goals

- **The tool does not replace Terraform or Ansible.** It supplies their
  inputs, runs them, and records the outcome. Resource definitions stay in
  HCL, and configuration stays in playbooks.
- **No templating language.** Environment files hold values, not logic.
  Component files may refer to values with `${{ ... }}` expressions, but there
  are no loops or conditionals.
- **The tool keeps no state about resources.** Terraform state remains the
  only record of what exists. The tool stores only stage progress (see
  [Lifecycle](#lifecycle)).
- **Every component must still be runnable by hand** with `tofu` and
  `ansible-playbook`, for debugging.

## Concepts

| Term | Meaning |
|---|---|
| **Environment** | One deployment: a name, AWS settings, tags, and the components it uses with their inputs. One YAML file. |
| **Component** | A reusable unit, such as `networking`, `mlm`, `rancher` or `harvester`. A folder containing `component.yaml` plus the Terraform, playbooks and scripts it runs. |
| **Stage** | One step inside a component: provision, configure, wait, register. Stages form a dependency graph. |
| **Action** | What a stage does: run a Terraform module, run a playbook, run a script, or probe an endpoint. |
| **Source** | Where a component comes from: bundled with the tool, a local folder, or a pinned git ref. |

## The environment file

```yaml
# envs/reinvent.yaml
name: reinvent            # DNS label, 11 characters max; see "Isolation"

aws:
  region: us-east-2
  keypair: my-key-pair
  private_key: ~/.ssh/my-key-pair.pem

state:                    # see "State backend"; local is the other built-in choice
  backend: s3
  config: { bucket: my-demos-tf-states }

tags:                     # merged into every resource's default_tags
  Project: re:Invent 2026
  Owner: you

network:
  domain: suse.demo
  admin_cidrs: [203.0.113.4/32]

secrets:                  # references only, never values
  scc_username: env:MLM_SCC_USERNAME
  scc_password: op://Demos/SCC/password

components:
  networking: {}
  mlm:
    server:  { instance_type: m7i.2xlarge }
    clients:                      # keyed by hostname
      sles-01:     { image: sles-16.0 }
      slem-01:     { image: sl-micro-6.1 }
      al23-arm-01: { image: "al2023:arm64" }
  rancher:
    clusters:
      k3s-demo:  { distro: k3s,  node_count: 3, instance_type: t3a.large }
      rke2-demo: { distro: rke2, node_count: 3, image: sl-micro-6.1 }
  harvester:
    enabled: false
    node_count: 3
    instance_type: m8i.4xlarge
```

The tool validates the file against a schema built from the inputs each
component declares, so a typo or a wrong type fails before anything runs.

Any Terraform variable the schema does not cover yet can be passed through
directly:

```yaml
  harvester:
    terraform_vars:
      harvester_volume_iops: 16000
```

Two tags are always added: `demo:env = <name>` and
`demo:component = <component>`. `suse-demo sweep` depends on them.

## The component definition

```yaml
# components/mlm/component.yaml (abridged; see the real file)
name: mlm
version: 1.4.0
requires_tool: ">=0.3"
description: SUSE Multi-Linux Manager server and registered clients

depends_on: [networking]          # components this one cannot exist without

inputs:                           # becomes the schema, the docs and the wizard
  server.instance_type:
    type: string
    default: m7i.2xlarge
    description: MLM server instance type (needs 16 GiB or more)
  clients:
    type: map                     # keyed by hostname
    values:
      type: object
      properties:
        image: { type: image }    # a catalog name, checked against the catalog
        instance_type: { type: string, optional: true }

secrets:                          # named here, referenced in the env file
  scc_username: { description: SUSE Customer Center username }
  scc_password: { description: SUSE Customer Center password }

stages:
  server:
    action:
      terraform:
        module: terraform/server
        vars:
          instance_type: ${{ inputs.server.instance_type }}

  setup:
    after: [server]
    action:
      ansible:
        playbook: ansible/mlm-host.yml
        inventory: ${{ stages.server.outputs.inventory_yaml }}
        extra_vars:
          mlm_scc_username: ${{ secrets.scc_username }}
          mlm_scc_password: ${{ secrets.scc_password }}

  synced:
    after: [setup]
    action:
      ansible:
        playbook: ansible/checks/repos-synced.yml
        inventory: ${{ stages.server.outputs.inventory_yaml }}
    when: ${{ inputs.clients }}   # skipped when there is nothing to register
    retry: { timeout: 6h, interval: 2m }

  clients:
    after: [server]               # runs while the server is still syncing
    action:
      terraform:
        module: terraform/clients
        vars:
          clients: ${{ inputs.clients }}

  register:
    after: [synced, clients]
    action:
      ansible:
        playbook: ansible/mlm-clients.yml
        inventory:                # several inventories are merged
          - ${{ stages.server.outputs.inventory_yaml }}
          - ${{ stages.clients.outputs.inventory_yaml }}
        files:                    # written 0600 to the component's work dir
          mlm-bootstrap-key: ${{ stages.server.outputs.registration_private_key }}

ready: register                   # what a stage using mlm's outputs waits for; defaults to the last stage

hosts:                            # the host table in `suse-demo outputs`: inventories or name-keyed maps
  server: ${{ stages.server.outputs.inventory_yaml }}
  clients: ${{ stages.clients.outputs.clients }}

show:                             # what `suse-demo outputs` prints
  MLM web UI: https://${{ stages.server.outputs.smlm_public_ip }}
  Admin credentials: { file: mlm-credentials.txt }
```

Other keys: `quotas` (what the component adds to the region's VPC and
Elastic IP counts, for `validate`), `providers`, and `requires_tool`. A stage
may set `when:`, a reference that skips the stage when it resolves to
something empty or false.

### Actions

Every stage has exactly **one** `action`, keyed by its type. Each type takes
named fields rather than a positional list, because most actions need more
than one argument.

| Type | Does | Outputs |
|---|---|---|
| `terraform` | `tofu init` and `apply` on `module`, with `vars` written to a generated `*.tfvars.json`. Undone automatically on `down`. | Every Terraform output |
| `ansible` | `ansible-playbook` with the given `inventory`, `extra_vars` and `limit`. | none |
| `script` | Runs any executable (`run`, `args`) under the contract below. This is the escape hatch for anything else. | Whatever the script writes to `$SUSE_DEMO_OUTPUTS` |
| `http` | Probes a URL (`url`, `expect_status`, `insecure_tls`). | none |

**A wait is not a separate concept.** Any action becomes a readiness check by
adding `retry: { timeout, interval }`: it is run again until it succeeds or
the timeout passes. So a check can be a playbook (as with `synced` above), a
script, or an `http` probe. This replaces the separate `wait:` key from the
first sketch.

**Script contract.** The tool runs the script with the working directory set
to the component's folder and these environment variables:

| Variable | Contents |
|---|---|
| `SUSE_DEMO_ENV` | Environment name |
| `SUSE_DEMO_COMPONENT` / `SUSE_DEMO_STAGE` | Where it is running |
| `SUSE_DEMO_INPUTS` | Path to a JSON file holding the component's resolved inputs |
| `SUSE_DEMO_STAGE_OUTPUTS` | Path to a JSON file holding outputs of earlier stages |
| `SUSE_DEMO_OUTPUTS` | Path the script may write a JSON object to; it becomes this stage's outputs |
| `SUSE_DEMO_WORK_DIR` | Writable per-environment folder for this component |
| `AWS_REGION`, `AWS_PROFILE` | From the environment file |

Exit code 0 means success; anything else is a failure, which is retried if the
stage has `retry`.

**Teardown.** `terraform` stages are undone automatically, in reverse
dependency order. Other actions do nothing on `down` unless the component
declares a `destroy` stage of its own:

```yaml
# components/harvester/component.yaml (excerpt)
destroy:
  unimport:
    before: [cluster]             # runs before the terraform stage is destroyed
    best_effort: true             # failure warns; teardown continues
    action:
      ansible:
        playbook: ansible/harvester-unimport.yml
        inventory: ${{ components.rancher.outputs.inventory_yaml }}
```

### References

`${{ ... }}` expressions are resolved by the tool before an action runs. They
can refer to:

- `inputs.*` — this component's inputs from the environment file
- `env.*` — top-level environment settings (`env.aws.region`, `env.network.domain`)
- `secrets.*` — resolved at run time and never written to disk except into
  the action's own temporary input
- `stages.<stage>.outputs.*` — outputs of an earlier stage in this component
- `components.<name>.outputs.*` — outputs of a component listed in
  `depends_on`
- `catalog.images` — the image catalog, and `paths.work_dir` — the
  component's folder in `.build/<env>/`

A reference that is the whole value keeps its type (a map stays a map); one
embedded in a longer string is formatted into it. `validate` checks every
path, and that a stage or component whose outputs are used is in `after` or
`depends_on`.

Only property access is allowed: no filters, loops or conditionals. Anything
that needs logic belongs in the Terraform or the playbook.

### Order between components

A stage waits for what it needs, not for whole components:

- A stage whose action or `when:` uses `${{ components.X.outputs... }}` waits
  for X's `ready` stage. A component's outputs are only complete, and the
  thing behind them only usable, once it is ready.
- `after:` may name another component's stage as `X.stage`, for a stage that
  needs part of X without using its outputs, or needs it sooner than `ready`.
  X must be in `depends_on`.
- A dependency that no stage of the component waits for in either way is
  waited for whole: the component's first stages (no `after` inside the
  component) wait for its `ready` stage.

So in `eks` the `cluster` stage, which uses only networking's outputs, builds
the control plane while Rancher's 10 to 20 minute install runs, and `import`,
which uses Rancher's inventory, waits for `rancher.configure`:

```
networking.vpc     first
rancher.provision  after networking.vpc
rancher.configure  after rancher.provision
eks.cluster        after networking.vpc
eks.import         after eks.cluster, rancher.configure
```

`suse-demo plan --graph` prints this for an environment without touching anything.
`up --until eks.cluster` brings up only what that stage waits for, so here
not Rancher.

`depends_on` keeps its whole-component meaning everywhere else: `up` brings a
component's dependencies with it, `down` refuses to remove a component that
deployed components depend on (or takes them too with `--cascade`), and
teardown is whole-component, dependants first, whatever the stages wait for.

This replaces `terraform_remote_state`. Today, components read each other's
state directly. With references, the tool passes the values explicitly, so a
component's inputs fully describe it and the components no longer depend on
each other's backends.

## Lifecycle

```
suse-demo validate -e envs/reinvent.yaml     # schema, references, graph, quotas, pinned AMIs
suse-demo plan     -e envs/reinvent.yaml     # tofu plan for every terraform stage
suse-demo plan     -e envs/reinvent.yaml --graph   # which stage waits for which
suse-demo up       -e envs/reinvent.yaml     # whole graph, independent branches in parallel
suse-demo up       -e envs/reinvent.yaml rancher            # one component (+ its dependencies)
suse-demo up       -e envs/reinvent.yaml --until mlm.clients
suse-demo status   -e envs/reinvent.yaml     # per stage: done / running / waiting / failed
suse-demo outputs  -e envs/reinvent.yaml     # URLs and credentials
suse-demo down     -e envs/reinvent.yaml [component]
suse-demo sweep    -e envs/reinvent.yaml     # anything still tagged demo:env=reinvent
suse-demo sweep    -e envs/reinvent.yaml --delete   # ...and delete it, in dependency order
suse-demo list                               # environments with status
suse-demo inputs   -e reinvent mlm           # a component's inputs, defaults included
suse-demo unlock   -e reinvent               # release a lock left by a run that died
```

`-e` takes a name in `envs/` or a path.

**Resume.** Each stage's result (done, its inputs hash, outputs, timestamp) is
recorded. Running `suse-demo up` again skips stages that are done and whose inputs
have not changed, and continues from the first stage that is not. A 4-hour
repository sync can be interrupted with Ctrl-C and resumed later.

**Where progress is stored.** The authoritative copy goes in the state bucket
next to the Terraform state (`s3://<bucket>/<env>/_demo/status.json`), so
`suse-demo status` gives the same answer on any machine. A local copy is kept in
`.build/<env>/` as a cache. `env.lock`, which records the code each external
component resolved to and deployed with, is kept the same way
(`_demo/env.lock`).

**Re-running after a change.** If an input changes, the stage that uses it
runs again, and so does every stage that depends on it. Terraform and
idempotent playbooks make this safe. Scripts must be idempotent too.

## Isolation between environments

Running `reinvent` and `mlm-only` at the same time needs more than separate
Terraform state:

| Shared today | Isolated by |
|---|---|
| Terraform state key | `<env>/<component>/<stage>/terraform.tfstate` |
| `.terraform/` folder written by `tofu init` inside each module | Each Terraform stage runs from its own work directory, `.build/<env>/<component>/_stages/<stage>/` (see [State backend](#state-backend)). Component code is never written to, which also lets bundled components run from a read-only install. |
| Inventories, `clients.json`, bootstrap key, credentials files in `ansible/` | `.build/<env>/<component>/`, mode 0600 for anything secret |
| Account-wide resource names (the MLM IAM role was hardcoded as `smlm-payg-role`) | Every named resource is prefixed with `<env>-`. The env name is capped at 11 characters, because `<env>-harvester` must fit the Harvester module's 21-character prefix (target group name limit). Done in Phase 1. |
| Two runs against one environment | Per-environment lock, plus `use_lockfile = true` on the S3 backend |
| Region quotas | `suse-demo validate` counts what the environment needs against current quotas. A full environment uses 3 Elastic IPs (NAT, Rancher, Harvester load balancer) against a default limit of 5 per region, and one VPC against a default of 5. |

Overlapping VPC ranges (`10.0.0.0/16` in every environment) are fine while
VPCs are not peered. Revisit if peering is ever added.

## State backend

Today S3 is required for two reasons: each module hardcodes
`backend "s3"`, and downstream modules read upstream state through
`terraform_remote_state` with an S3 config. Once values pass between
components as [references](#references), no component reads another's state.
The tool reads outputs with `tofu output -json`, which works the same on any
backend. So the backend becomes a setting in the environment file:

```yaml
state:
  backend: s3          # s3 | local | any other OpenTofu backend type
  config:              # passed through as -backend-config
    bucket: my-demos-tf-states
```

**How the tool sets it.** A backend's *type* has to be written in the root
module's configuration; `-backend-config` can only fill in its settings. So
component modules declare **no** backend block. For each Terraform stage, the
tool copies the module into the stage's work directory
(`.build/<env>/<component>/_stages/<stage>/`) and adds a generated `_backend.tf`. The
component source stays untouched and can be read-only. The state key or path
is always `<env>/<component>/<stage>`, whatever the backend.

| Backend | Good for | Watch out for |
|---|---|---|
| `s3` (default) | Normal use; the environment is visible and can be torn down from any machine. Locking with `use_lockfile`. | The tool creates the bucket, versioned and encrypted, on first `up`. |
| `local` | Trying the tool, single-machine use; nothing to set up first. | State lives in `.build/<env>/`. **Losing that folder leaves resources running with nothing that can destroy them**; `suse-demo sweep` can still find them by tag. The state holds secrets (the MLM bootstrap private key, among others), so the folder is mode 0700. |
| `gcs`, `azurerm` | Teams that already run one. | Config passed through unchecked; the tool sets only the key (`prefix` for gcs). Other types are refused until someone needs one. |

The tool's own stage progress (see [Lifecycle](#lifecycle)) is stored next to
the state for `s3` and `local`. For any other backend it stays in `.build/`
only, and the tool says so, which means `suse-demo status` there reflects only the
machine that ran it.

`suse-demo migrate-state -e <env> --to <backend> [--config key=value]` moves an
environment between backends with `tofu init -migrate-state -force-copy` per
stage, then moves the status and rewrites the file's `state:` block. The copy
is checked by resources and outputs, not lineage: tofu gives a migrated state
a new lineage. tofu does not copy an empty state, so stages a teardown left
empty are skipped. A target that already holds state for the environment is
refused, and the old state is kept as a backup. The Makefile's
`migrate-region` went with the Makefile; a region move is a rebuild.

## Distribution and dependencies

The tool is written in **Python** and installed with `uv tool install`.
Ansible is Python already, so this keeps the machine requirements smallest:

- `ansible-core` is a dependency of the tool, so it is not a separate install.
- `boto3` replaces the AWS CLI for creating the state bucket, quota checks
  and sweep.
- `tofu` is downloaded on first use as a pinned, checksum-verified binary in
  the tool's cache, unless a suitable one is already installed (see
  `src/suse_demo/tofu.py`): `SUSE_DEMO_TOFU` if set, else `tofu` on `PATH` when it is
  within the supported range (`>=1.10,<2`, what the modules accept), else the
  pinned release. The SHA256 of each platform's zip ships with the tool, so a
  download is trusted no more than the tool itself; only the `tofu` binary is
  taken from the zip.
- Make and jq are no longer needed.

What remains on the machine: Python (via uv), AWS credentials, an SSH key.

**Names.** The repository and Python distribution are `suse-demo-deployer`,
the command is `suse-demo` and the module `suse_demo`. Before it was
published the tool was called `demo`, which is unsearchable and taken on PyPI.
Its environment variables are `SUSE_DEMO_*` and its folders
`~/.config/suse-demo` and `~/.cache/suse-demo`; an existing `~/.config/demo`
holding approvals or saved secrets is moved there on first use. Names already
written into AWS accounts and state buckets keep the old prefix, so
environments deployed before the rename still sweep and resume: the
`demo:env` and `demo:component` tags, the `app/demo.*` user-agent ids and the
`<env>/_demo/` state keys. If components split out, they go in a repository
of their own beside this one.

Go was considered and would give a single binary. But the machine would still
need Python and Ansible, so it removes nothing.

## Component sources and versions

**Core components ship inside the tool**, as package data in the same repo.
Additional components come from a local folder, a pinned git ref, or an
archive:

```yaml
components:
  eks:
    source: git::https://github.com/<org>/demo-components//eks?ref=v1.2.0
    version: "~> 1.2"             # optional; checked against component.yaml
  my-app:
    source: path:../my-components/my-app
  rancher-next:
    source: https://example.com/components/rancher-1.1.0.tar.gz
    sha256: "9f2c…"               # required for a remote archive
  local-zip:
    source: file:./downloads/storage-0.3.0.zip
```

**Identity comes from `component.yaml`, not the folder.** `name` and
`version` in the file are what the tool reads; the folder an external
component sits in can be called anything, so `path:../rancher-v1.1.0` works
for trying two versions side by side. Bundled components keep folder = name,
because that is how the tool finds them without a `source`. The environment
file's key is the component's `name`, since `depends_on` and references use
it.

**Versions are not encoded in folder names.** A folder per version is a full
copy of the code per version, which makes diffs and fixes across versions
painful, and choosing a version is the environment file's job: the git ref,
the archive, or a `path:` pick one. An optional `version:` constraint on the
entry is checked against the component's `version`, so a source that moved
to an incompatible release fails `validate` instead of deploying.

**Archives are a source type, not an import step.** `.zip` and `.tar.gz`,
local (`file:`) or remote (`https://`, with a required `sha256`). The
`source` line is "the right place": nobody has to unpack a component into a
particular folder. The tool unpacks into its cache keyed by the archive's
hash, refusing entries that would land outside the target folder, absolute
paths and symlinks. From there an archive is treated exactly like a git
source. A `suse-demo component pack <dir>` command can produce archives
consistently.

**External sources are fetched once, recorded, and refreshed only when
asked.** They are not read fresh on every run:

| Source | When it is read | Notes |
|---|---|---|
| bundled | with the tool | always current |
| `path:` | live, every run | the development loop; `env.lock` records its hash and the tool warns when it changed |
| `git::`, archives | once, into `~/.cache/suse-demo/components/<hash>` | refreshed only by `suse-demo update [component]`, which shows the version change and asks for trust again |

The reasons:

- **Teardown must run the code that deployed.** `down` runs a component's
  destroy stages and its Terraform. With a fresh read, a source that moved
  since `up` would tear down with different code. `env.lock` points `down`
  at the exact cached copy that deployed.
- **Trust is tied to the content hash.** A fresh read would either ask for
  approval on every change or quietly run code nobody approved.
- **Git tags can move.** The lock records the commit a ref resolved to, not
  just the ref.
- **Speed and offline use**: `plan`, `status` and `outputs` download
  nothing.

A component's content hash already feeds each stage's hash, so after
`suse-demo update` the next `up` re-runs exactly the stages whose code changed.

Other rules:

- Every component carries `version` and `requires_tool`. The tool refuses a
  component that needs a newer tool.
- `env.lock` records the tool version and each component's source,
  resolved ref or hash, and version at deploy time. With the s3 backend it
  is kept beside the state, and `.build/<env>/env.lock` is a cache. `down` with a
  different version warns first.
- **External components run code** (scripts and playbooks). As with
  `rodeo trust`, an external component must be approved with `suse-demo trust`
  before it runs, and approval is tied to its content hash, so a changed ref
  or archive needs approval again.

**Why core stays in this repo for now:** the `component.yaml` format will
change several times before it settles. With components in a separate repo,
every format change would need coordinated releases in two repos. Core
components are loaded through **the same resolver** as external ones and may
not use anything external components cannot. That keeps moving them out
later a simple move rather than a rewrite. Reasons to split them out later:
other people contribute components, or components need to release on a
different schedule from the tool. If they do split, a setting naming the
components repository (and a version) would supply the default components,
so `networking: {}` keeps working with no `source:`; the tool itself would
ship none.

## Secrets

The environment file holds references only:

- `env:NAME` — an environment variable
- `op://vault/item/field` — 1Password, through the `op` CLI
- `file:path` — a local file, which must be mode 0600

Values are resolved at run time and passed to the action. They are never
written into `.build/`, Terraform variable files or logs. Credentials that
components generate (the MLM and Rancher admin passwords) are stage outputs,
shown by `suse-demo outputs`.

## Cost estimate

`suse-demo plan` ends with what the planned environment costs to run, per
component, per hour and per day, and for its TTL. See
[decision 0009](decisions/0009-cost-estimate-from-chained-plans.md) for why
it is built this way.

**From the plans.** What a component creates is decided by its Terraform:
defaults in variables, loops over maps (Rancher's nodes are a sum over its
`clusters` input). Only a plan knows the result, so the estimate reads each
stage's plan (`tofu plan -out`, then `tofu show -json`), not the environment
file. Every resource the plan keeps or creates is priced; deleted ones are
not.

**Chained plans.** Before a first deploy, every stage after `networking`
needs outputs that do not exist yet. `plan` therefore plans the stages in
order, and a stage that is not deployed hands its planned outputs on, with
the stand-in `(known after apply)` for the parts only the apply can tell.
The bundled modules pass such values straight to resources, so they plan
cleanly. A module that rejects the stand-in (a validation that parses an id)
is reported as not planned rather than as a failure, since the stand-in may
be all that is wrong. A stage that needs a script's outputs before it has
run cannot be planned. When the state bucket does not exist yet, nothing is
deployed, so `plan` plans against empty local state under `.build/<env>/`.
Stages that do not wait for each other are planned at once, four at a time
as `up` runs them, each once the stages before it have handed on their
outputs.

**Kept.** An estimate of the whole environment (not of a few components) is
saved to `.build/<env>/estimate.json` with when it was made and digests of
what it was made from: the environment file, each component's code (the
digest its lock entry keeps) and the price table's sections. `list` and the
TUI show it without planning, and mark it once any of those no longer
matches, naming which. Only the sections are compared, so a price table
rebuilt with the same prices leaves the estimate current. An estimate saved
before the code and prices were kept is checked against the file alone. A
plan that was stopped saves nothing.

**Rules.** `costs.py` holds a rule for each billable resource type: an
instance's type and its image's platform (the AMI's usage operation, the
same code the price list uses, so SLES pay-as-you-go is priced as SUSE),
its disks and public address; EBS volumes by type, size, IOPS and
throughput; Elastic IPs, the NAT gateway, load balancers, the EKS control
plane and node groups, Route 53 zones and interface endpoints. Types that
cost nothing by themselves (security groups, routes, IAM, Kubernetes
objects) are listed as free. Anything else is shown as not priced, so a new
billable type in a component is visible rather than silently cheap. Monthly
prices are turned into hourly ones at AWS's 730 hours a month.

**Prices.** AWS's Price List for EC2 in one region is about 300 MB, too
large to read at plan time. `prices.py` reads it once, with the smaller
files for VPC, ELB, EKS and Route 53, and keeps what the rules need in a
100 KB table: every instance type at its Linux, SUSE, RHEL, Ubuntu Pro and
Windows rates, and every EBS volume type with its IOPS tiers and throughput
charge. Which files it reads follows from the resource types to price: those
the bundled components' Terraform declares, plus `-e` (an environment's
components, the modules they fetched and its deployed state) and
`--include`. The table ships in `catalog/prices.json`; `prices update`
writes a newer one to the cache, and `plan` takes each section from the
newer of the two. `scripts/bump_prices.py` rebuilds the shipped table and
lists what changed; the table keeps each file's publication date, so
`--check` can tell from the first lines of each file, in seconds, whether
AWS has published newer prices. `.github/workflows/prices.yml` runs that
check on the 1st and 15th of each month and, when there is something newer,
opens (or updates) one pull request with the rebuilt table and the list of
changes, so the shipped prices are reviewed rather than pushed. Only us-east-1 is kept: other regions differ by a few
percent, and the estimate says so.

**Left out.** Charges by use (data processing, transfer, requests), AWS
Marketplace software fees (named in the estimate), Bedrock tokens, and the
few cents a TTL teardown build costs.

## Lifetimes (TTL)

A demo left running after an event costs money until someone notices. An
environment can be given a lifetime, and when it runs out the environment is
destroyed, even if nobody is at a laptop. Without one it runs until someone
runs `down`.

```yaml
ttl: 8h                      # 30m, 8h, 2d, 1d12h

ttl:                         # the long form
  after: 2d
  teardown: local            # aws (the default with s3 state) or local
```

**Applied once.** The `up` that finds no expiry recorded applies `ttl:`: the
first deploy, or the first `up` after `ttl:` was added. The expiry counts from
the start of that `up`. After that, edits to the file are only warned about;
`suse-demo ttl extend` moves the expiry and `suse-demo ttl clear` removes it.
A safety net should not change, or vanish, through an edit nobody connected
with it. `ttl clear` leaves a cleared record, so the next `up` does not put
the TTL back while the file still says `ttl:`; once an `up` sees the file
without it, the record goes, and adding `ttl:` later applies it again. A full
`down` removes the record, so the next deploy is a first deploy.

**The record** is `ttl.json` beside the status (`<env>/_demo/ttl.json`), not
part of `status.json`: a run rewrites the status whole each time a stage
moves, which would undo a `ttl extend` made while it runs. `migrate-state`
carries it over.

**Who tears it down** is `teardown`:

- **`local`.** Nothing is created in AWS. `suse-demo ttl down` destroys every
  expired environment in `envs/`; run it by hand or from a scheduler of your
  own. `validate`, `list` and `ttl show` say that nothing else will.
- **`aws`** needs the s3 backend, since a build in AWS cannot read state on a
  laptop. At expiry a one-off EventBridge schedule starts a CodeBuild build,
  which runs `suse-demo ttl teardown`. Why CodeBuild, and why the pieces are
  per environment: [decision 0008](decisions/0008-ttl-teardown-in-codebuild.md).

**What runs is what was approved.** Nothing in the build is trusted because
it sits in the bucket. Each `up` (after its trust check) and each `ttl
extend` writes a snapshot of what a teardown would run (`snapshot.py`) to
`<env>/_demo/ttl/snapshot/`:

- the tool as a wheel, built from this install's own files and metadata, so
  the build runs the version that deployed and components' `requires_tool`
  checks still hold;
- `constraints.txt`, the exact dependency versions installed here;
- the environment file;
- each non-bundled component as deployed, an archive of exactly the files
  its content hash covers. This covers `path:` components, which AWS cannot
  reach, and private git repositories, which would need credentials;
- `snapshot.json`: the environment, the tool's version, the Python it was
  built with, and each component's content hash.

Archives are built the same way every time and hold no time, so an unchanged
environment gives the same hashes and an `up` that changes nothing sends
nothing. The sha256 of every file goes into the schedule's input. The build
checks the wheel and the constraints against those hashes in its buildspec,
before pip reads either; the tool then checks every file, refuses an archive
that would write outside its folder or does not unpack to its deployed hash,
and resolves each component to its unpacked folder. That is the rule a
laptop applies, run only approved content, with the approval carried by the
schedule instead of `trust.json`. Changing the hashes needs permission to
edit the schedule or start the build, and anyone with that could destroy the
environment anyway.

**The teardown** ignores `aws.profile` (the build's role is the credential),
needs no SSH key, and refuses an environment whose teardown needs secrets or
runs a playbook; `validate` reports both, and that `teardown: local` works. It
checks the expiry before taking the run lock and again after, so a `ttl
extend` made meanwhile wins; it waits up to 30 minutes for a lock another run
holds and never forces it. Its outcome goes into the record as `last_run`,
with the log's location (`<env>/_demo/ttl/logs/` in the bucket), and `ttl
show`, `status`, `validate` and the TUI report a refusal or failure. A down
that fails is run once more, 10 minutes later: AWS often holds network
interfaces and security groups for minutes after a load balancer or cluster
is deleted, and down resumes where it stopped. The expiry is checked again
first, so an extension made meanwhile wins. A second failure is left to the
user's `down` or `sweep`.

**Notifications.** With `teardown: aws`, `ttl.notify` names a webhook (a
secret reference to its URL) that hears a warning `ttl.warn` before the
expiry (1 hour by default) and what the teardown came to. A rule on the
default bus passes the tool's events to an EventBridge API destination
holding the URL; a one-off schedule puts the warning there, and the build
puts its outcome there. Why that and not SNS email:
[decision 0010](decisions/0010-ttl-webhook-through-eventbridge.md). Unlike
the expiry, the webhook and the warning follow the file at every `up`: they
are not a safety net, and a new URL should simply take effect. The TTL record
says whether the webhook's pieces exist, so `ttl clear`, `down` and
`permissions` act on them after the file stops asking for them. `list` and
the TUI show the expiry in yellow inside the warning, with or without a
webhook.

**What it leaves.** A build cannot delete the role it runs as, so after a
teardown in AWS the two roles, the CodeBuild project and the files under
`<env>/_demo/ttl/` remain. They cost nothing. The record stays, marked torn
down, so `ttl show`, `status`, `list` and `validate` say they are there:
`down` removes them all and the record, `sweep` the roles and the project,
and deploying again reuses them.

**Permissions.** For an environment with `teardown: aws`, `permissions.needed`
adds what `up`, `extend`, `clear` and `down` call, as "the TTL": creating,
updating and deleting roles named `<env>-*` (the components' own rule), the
project `<env>-ttl` and the schedules `default/<env>-ttl*` (the teardown's
and the warning's). With `ttl.notify` it adds the EventBridge rule, API
destination and connection named `<env>-ttl-notify`, the Secrets Manager
secret EventBridge keeps for that connection, and `events:PutEvents` on the
default bus, while the file asks for a webhook or the record says one exists
(`permissions.webhook_in_aws`). `validate` and `up` simulate them with the
rest. They are added when the file asks for
`teardown: aws`, and also while the record says a teardown in AWS is
scheduled or left its pieces, so removing `ttl:` from the file does not hide
what `ttl clear` and `down` still need (`permissions.ttl_in_aws`). Without them `up` stops before deploying and
names both ways on; it never falls back to local teardown by itself, since an
environment that looks protected must be.


## Phases

### Phase 0: fixes (no structural change) — done

- Deleted `scripts/setup.sh` and its `make setup` target. It was never used,
  and the wizard in Phase 4 replaces it.
- `make help` now lists only targets that exist.
- README quick start corrected (`.make_env_example`; domain, IPs and keypair
  are set in `.make_env`, not tfvars).
- `ARCHITECTURE.md` describes what is actually deployed: a single Rancher
  server plus K3s and RKE2 downstream clusters, and no EKS.
- `docs/` committed.

### Phase 1: prepare the modules — done

- Code moved into `components/<name>/{terraform,ansible}`. The vendored
  Harvester module is at `components/harvester/terraform/modules/harvester-on-aws`.
- Every root module pins OpenTofu `>= 1.10` and the AWS provider `~> 6.74`
  (`versions.tf`); all lock files are on the same provider release.
- Every module takes `env_name`, `tags` and `aws_region` (`environment.tf`).
  The provider tags every resource with `demo:env` and `demo:component` plus
  `tags`; the hardcoded `Project` tag is gone. Account-wide names (the MLM IAM
  role, the Harvester load balancer, target groups and IAM role) carry
  `<env>-`.
- The backend block is alone in `backend.tf` with no key; the key,
  `<env>/<component>/terraform.tfstate`, is supplied at init. S3 native
  locking (`use_lockfile`) is on.
- One image catalog, `catalog/images.tfvars.json`, passed as `-var-file`. It is
  JSON in Terraform's variable-file shape rather than the YAML first planned,
  so Make can pass it without a conversion step; the CLI can read it as-is.
  Only images in use are looked up. Provider-specific details sit under
  `sources.aws`, and the private Harvester images are in it too, selected by
  `harvester_image`. Entries are per release, not per architecture: components
  name `sles-16.0`, `sles-16.0:arm64` or `suse-virtualization@ami-…`, and a
  shared resolver module (`catalog/resolver`) takes the architecture from the
  suffix, a pinned AMI or the instance type. It fails the plan on an
  architecture mismatch, a parameter missing from the region, or an AMI whose
  boot mode the catalog rules out. Harvester's `harvester_ami_id` and
  `harvester_ami_ssm_parameter` overrides are replaced by the pin.
- `terraform_remote_state` is gone. Cross-component values are typed input
  variables (`inputs.tf`) written from upstream outputs to
  `.build/<env>/inputs/`; the MLM private key never goes into one.
- MLM server and clients have `inventory_yaml` outputs, so every playbook is
  driven by generated inventories.
- Generated files (Terraform working data via `TF_DATA_DIR`, inventories,
  credentials, the bootstrap key) live in `.build/<env>/`, so two environments
  can be worked on side by side with Make already.
- **Deferred:** moving the long explanatory comments into `docs/decisions/`.
  It is a separate editorial pass, best reviewed on its own rather than mixed
  into a structural change this size. Done before Phase 4 (item 5 below).

### Phase 2: the CLI — done

- Environment and component schemas, plus a loader for both.
- Dependency graph, runner with parallel branches, `retry`, resume and
  locking.
- The four action types with their outputs, and `destroy` stages.
- Secret resolution.
- Write `component.yaml` for the four existing components.
- Commands: `validate`, `plan`, `up`, `down`, `status`, `outputs`, `sweep`,
  `list`.
- `validate` checks, before any Terraform runs:
  - the environment file against the schema, its references, and the
    dependency graph;
  - region quotas (see [Isolation between environments](#isolation-between-environments));
  - pinned AMIs (`<image>@ami-…`), with one `DescribeImages` call each. An ID
    that does not exist in the region, or is not shared with the account, gets
    a clear message instead of the provider's generic "Your query returned no
    results". The architecture and boot-mode checks stay in the resolver
    (`catalog/resolver`), so a plain `tofu plan` still gets them.
- Remove the Makefile.

Built as planned, in `src/suse_demo/`, with these differences and additions:

- **Inputs follow the Terraform variables** they feed (`node_count`, not
  `nodes`), and MLM clients are a map keyed by hostname rather than a list
  with counts, the shape the module already had.
- **component.yaml gained** `secrets` (declared once, referenced as
  `secrets.*`), `when` on a stage, `files` on an ansible action (files such as
  keys, written 0600 to the component's work directory), several `inventory` entries,
  `show` and `hosts` for `suse-demo outputs`, and `quotas` for `validate`.
- **Work directories** for Terraform stages are
  `.build/<env>/<component>/_stages/<stage>/`, apart from the inventories and
  credentials that playbooks write to the component's folder. Each holds a copy of
  the module and the catalog resolver, the generated `_backend.tf`, its own
  `TF_DATA_DIR`, and `vars.tfvars.json` (0600). Secrets reach tofu as
  `TF_VAR_*` variables, never through that file. Providers come from a shared
  plugin cache in `~/.cache/suse-demo/plugins`.
- **Resume** compares a hash of each stage's resolved action, its code, and
  the inputs it sees; a stage also re-runs when anything upstream of it ran in
  the same run. A playbook's code is what it uses: the playbook, what it
  imports and includes, and the roles it names, each role as its whole
  folder (`actions/playbook_deps.py`). Anything it cannot pin down, such as a
  templated role name, makes it hash the playbook's whole folder instead,
  since hashing too much costs a needless re-run while hashing too little
  would skip changed code. A stage done before playbooks were hashed this
  way stored the whole-folder hash; that still counts as current and is
  replaced, so upgrading re-runs nothing.
- **Locking** is an S3 object written with `If-None-Match: *` (a lock file
  with the local backend). `suse-demo unlock` clears one left by a run that died.
- **Two more commands**: `suse-demo inputs` shows a component's inputs as the
  environment resolves them, and `suse-demo unlock`.
- **Backends**: `s3`, `local`, `gcs` and `azurerm`. Status lives beside the
  state for `s3` and `local` only.
- **Ansible** is `ansible-core` from the package's dependencies; the
  collections in `requirements.yml` are installed on first use into
  `~/.cache/suse-demo/collections`.
- The MLM `synced` stage is a playbook (`ansible/checks/repos-synced.yml`)
  that asks the MLM API whether every channel has synced, retried for up to
  six hours.
- `backend.tf` is gone from every module, and so are `.build/<env>/inputs/`
  and the Makefile's `-var` plumbing from Phase 1: the tool writes each
  stage's variables itself.
- `migrate-state` and the unpinned-image check in `validate` were left over,
  and done in Phase 3.

### Phase 3: distribution and new components — done

- Package for `uv tool install` with core components as package data —
  **done**. `hatch_build.py` packs the files git tracks under `components/`
  and `catalog/`, plus `ansible.cfg` and `requirements.yml`, into the wheel
  as `demo/_data`; local, gitignored files (`terraform.tfvars`, state) never
  ship. The tool looks for its components in `SUSE_DEMO_HOME`, then the package
  data, then the checkout it runs from (an editable install). It runs from a
  read-only install: Terraform working copies are made writable, and nothing
  is written into the component tree. `plan`, like `down`, now checks only
  the secrets its stages use.
- OpenTofu download and cache — **done**. Pinned to 1.13.11 for macOS and
  Linux on amd64 and arm64; `validate` reports which binary will run, or that
  the pinned one will be downloaded. `scripts/bump_tofu.py` bumps the pin
  from the release's signed `SHA256SUMS` (see "Before Phase 4" below).
- External sources (`path:`, `git::` and archives) with the rules in
  [Component sources and versions](#component-sources-and-versions) —
  **done**. Identity comes from `component.yaml`, so an external component's
  folder can be called anything. As built:
  - `version:` uses Terraform's `~>` (`~> 1.2` is `>= 1.2, < 2.0`) rather
    than the `~1.2` sketched above, plus `>=`, `>`, `<=`, `<`, `==`, `!=`.
  - `env.lock` has two sections: `resolved` (what the env uses now, written
    on first fetch and by `suse-demo update`) and `deployed` (written by `up` for
    the components it runs, bundled ones included). `down` resolves from
    `deployed`, so it runs the code that deployed even after an update or an
    edited `source:`.
  - The cache is `~/.cache/suse-demo/components/git-<commit>` and
    `archive-<sha256>`. A local `file:` archive is re-hashed on each load;
    a downloaded one is not fetched again.
  - Trust is by content hash for git and archives, and by folder for
    `path:` (by hash it would ask after every edit). Stored in
    `~/.config/suse-demo/trust.json`.
  - `sha256:` must be quoted: YAML reads an all-digit value as a number.
  - Inputs may not be named `enabled`, `source`, `version`, `sha256` or
    `terraform_vars`.
  - Terraform modules are copied to `components/<name>/<module>` in the
    stage's work folder whatever the source, so the relative path to
    `catalog/resolver` works for external components too.
  - `env.lock` lived in `.build/` only, so another machine resolved sources
    afresh; it is now kept beside the state (see "Before Phase 4" below).
    External components could not add Ansible collections; they can now
    (see "Before Phase 4" below).
- `suse-demo migrate-state`, and checking unpinned images' SSM parameters (the
  private Harvester ones above all) in `validate`, both left over from
  Phase 2 — **done**. `sweep --delete` was added along the way.
- `up` runs validate's AWS checks (key pair, quotas, pinned AMIs, image SSM
  parameters, state bucket) before creating anything — **done**. Quotas and
  images are checked for the components the run deploys only, so `up mlm`
  is not stopped by a missing Harvester build. `--skip-checks` skips them;
  credentials are still checked. IAM permissions are now checked as well
  (see "Before Phase 4" below).
- New components: EKS in the demo VPC (imported into Rancher), and demo apps
  (Helm values for Liz and the AppCo charts, so the CRD and pull-secret
  settings are kept in code rather than repeated by hand). As built:
  - `eks`: OpenTofu builds the cluster, a managed node group, two private
    subnets and the IAM roles, plus the EBS CSI add-on and a default gp3
    class. Access entries replace `aws-auth`. The Rancher server has no AWS
    identity, so the module creates a `rancher-import` service account and
    passes its token (a sensitive output) to the import stage, which runs on
    the Rancher server and applies the registration manifest over the VPC.
    Rancher provisioning EKS itself (with a cloud credential) was rejected:
    the cluster would sit outside OpenTofu state, and teardown would depend
    on Rancher.
  - Demo apps became two components, `liz` and `appco`, because a
    component's secrets are required whenever it is enabled: one component
    would ask for a Bedrock key from an environment that only wants AppCo
    charts. No Fleet GitRepos for now.
  - `appco` makes one Fleet `HelmOp` per chart in `fleet-default` (Fleet
    0.16, Rancher 2.15), pulling from the AppCo OCI registry with a
    basic-auth secret, and copies a dockerconfigjson pull secret to each
    target cluster with `downstreamResources`. Defaults: cert-manager (CRDs
    on) and postgresql (fsGroup 1000). Clusters that join later get the
    charts when they arrive.
  - Longhorn is a per-cluster `storage` setting on `rancher.clusters`
    (default `longhorn` on RKE2, `none` on K3s), not an AppCo chart: it is
    cluster plumbing that must exist before charts with volumes, it comes
    from Rancher's `rancher-charts` catalog rather than AppCo, and replicas
    follow the node count. It is installed through Rancher's API (the
    Apps -> Charts install request), so it shows under the cluster's
    Installed Apps.
  - Testing `appco` found the Rancher roles setting
    `net.bridge.bridge-nf-call-iptables` to 0. With K3s's bridged flannel,
    pod-to-Service replies on the same node then skip netfilter, so pod DNS
    through the cluster DNS Service timed out. Both roles now load
    `br_netfilter` and set it to 1.
  - `validate` and `up` now check only the secrets the enabled (or running)
    components declare, so a secret kept in the file for a disabled
    component does not fail them.
  - `sweep --delete` handles EKS (node groups, then the cluster) and launch
    templates.
  - A stage now waits for the parts of other components it needs, not for
    every component in `depends_on` (see "Order between components"): a
    stage that uses `components.X.outputs` waits for X's `ready` stage, and
    `after:` takes `X.stage`. The EKS and Harvester `cluster` stages build
    while Rancher is still being configured; only their `import` stages wait
    for it, which saves 10 minutes or more per deploy. Teardown order is
    unchanged.

### Before Phase 4: loose ends, then a test suite

The parts of Phases 1–3 left unbuilt, in order, followed by a test suite
that covers them:

1. **`env.lock` beside the status in the backend — done.** The backend copy
   (`<env>/_demo/env.lock`) is authoritative and `.build/<env>/env.lock` is
   a cache, the arrangement `status.json` already has. Commands that do not
   touch the backend (`validate`, `plan --graph`) read the cache; `up`,
   `down`, `update`, `status` and `outputs` fetch the backend copy first. It
   is written under the environment lock, and `migrate-state` moves it.
   `.build/` as a whole is not stored: everything else in it is rebuilt by
   each run from the env file and the backend, and a stored copy would hold
   a second set of secrets and drift. Anything only `.build/` holds is
   either a cache or a bug (the `local` backend's state aside). As built:
   - Only the s3 backend keeps a copy; with `local` the file in `.build/` is
     the authoritative one, and with `gcs` and `azurerm` it stays on one
     machine, as the status does.
   - Loading reads the backend's copy and rewrites the cache from it, with a
     note naming any component whose entry differs from this machine's.
     Entries only this machine has (sources resolved offline) are dropped
     and resolved again.
   - `up` writes the backend's copy after taking the lock, with what it
     resolved and deployed; `update` takes the lock to write it. Other
     commands write the cache only.
   - An environment deployed before this change has no backend copy; the
     next `up` or `update` stores this machine's.
   - A `path:` component's folder exists only where it was deployed from, so
     `down` elsewhere says so when the folder is missing, and warns when its
     files differ from the content hash `up` recorded.
2. **Ansible collections for external components — done.** A component may ship
   `requirements.yml`; its collections go to
   `~/.cache/suse-demo/collections/<hash>` and come before the tool's on that
   component's playbook runs, so two components can pin different versions.
   The file is covered by `suse-demo trust`, and `validate` lists it. As built:
   - The file sits beside `component.yaml` and may hold `collections:` only;
     `roles:` is refused (roles ship in the component), as is a file in a
     component with no playbook stage.
   - It is installed into a temporary folder with only that folder on the
     collections path, so it carries its own dependencies, then renamed into
     place: a run that dies part way, or a second `suse-demo` process, never sees
     a partial install. The hash is of the file's bytes, so a changed pin
     installs afresh and the old folder is left in the cache.
   - The file is part of the stage hash of that component's playbooks, so a
     changed pin runs them again.
   - `validate` warns about any collection without an exact version (a git
     or URL source counts as pinned by its ref), since the cache is per
     machine and a range resolves to whatever is newest when installed.
   - The order on the path is the component's collections, the tool's, then
     any `ANSIBLE_COLLECTIONS_PATH` set in the shell, then the user and
     system defaults.
3. **IAM permission checks — done.** Each component lists the AWS actions it needs
   (like `quotas`). `validate` and `up` check them with
   `iam:SimulatePrincipalPolicy` for the caller's role: a denied action is a
   problem, a refused simulation a warning. As built:
   - `permissions:` maps a service to its actions (`ec2: [RunInstances, …]`).
     The lists came from CloudTrail for the `ekt` test deploy and teardown
     (OpenTofu's calls, by stage window), plus what CloudTrail does not log
     (`iam:PassRole`, tag-on-create such as `ec2:CreateTags`,
     `iam:CreateServiceLinkedRole`) and, for MLM and Harvester, which that
     deploy did not include, their modules' resource types. `liz` and `appco`
     call no AWS API.
   - The simulator reports Organizations SCP and permissions-boundary
     decisions itself, and takes `aws:RequestedRegion` as context, so the
     EC2 `DryRun` cross-check was dropped: it needs real parameters (an AMI, a
     subnet that may not exist yet) and would add little.
   - An SSO session is simulated as its role, read with `iam:GetRole` for the
     path STS leaves out. The root user is not checked.
   - The tool adds its own actions; the state backend's are simulated
     against the bucket and `<env>/*`, since bucket policies are commonly
     limited to them. Component actions are simulated against `*`, so a
     policy limited to particular resources shows as not granted; the
     message says so and points to `--skip-checks`.
   - `validate --principal ARN` checks another user's or role's permissions.
   - `suse-demo permissions [--policy]` lists the actions per component, or
     writes an identity policy granting them, offline. Regional actions are
     limited to the environment's region (IAM and Route 53 are global, so
     left out of that condition); IAM role and instance-profile actions to
     `<env>-*`, the naming rule from Phase 1, which the check uses too; the
     state bucket's to the bucket and `<env>/*`. It adds what the check and
     `sweep` call. Verified with IAM Access Analyzer's `ValidatePolicy`
     (it caught `tagging:` for the tagging API, whose IAM prefix is `tag:`)
     and the simulator. Access Analyzer still warns about wildcards in the
     `iam:PassRole` and `iam:CreateServiceLinkedRole` resources: an
     `iam:PassedToService` or `iam:AWSServiceName` condition would clear
     them, but the check would then need to know which service each
     component passes roles to, and would reject the policy without it.
   - A policy built from these lists has the lists' gaps. The MLM and
     Harvester lists come from resource types, not CloudTrail; a deploy of
     each, compared with CloudTrail, would confirm them.
   - `suse-demo component check-permissions` does that comparison. Time windows
     cannot attribute calls once stages run side by side (EKS and Harvester
     build together), so every stage tags its calls in the user agent,
     which CloudTrail records in full: `app/demo.<env>.<component>.<stage>`,
     through `TF_APPEND_USER_AGENT` (OpenTofu's AWS provider) and
     `AWS_SDK_UA_APP_ID` (the AWS SDKs and CLI, so scripts and Ansible
     are covered). Environment and component names have no dots, so the tag
     splits back apart, and it stays within the SDKs' 50-character app id.
     The tool's own boto3 calls carry `app/demo.tool.<env>`. The command reads
     CloudTrail's event history (`LookupEvents`, by user, adaptive retries
     for its two calls a second) in the region and us-east-1, maps each
     event to its IAM action (`tagging` is `tag`, versioned event names
     lose their date), leaves out calls on the state bucket and what needs
     no permission, and reports per component what was called but is not
     listed, and what is listed but was not called. Runs from before the
     tags cannot be attributed.
   - Refused actions are reported per component, grouped by reason (not
     granted, explicitly denied, SCP, boundary), eight at a time.
4. **OpenTofu signatures at pin time — done.** The checksums ship in the package,
   so a run-time signature check adds nothing. A script for bumping the pin
   fetches the release's `SHA256SUMS` and its signature, verifies them
   against OpenTofu's signing key (pinned by fingerprint), and writes
   `CHECKSUMS`. As built, `scripts/bump_tofu.py [VERSION] [--check]
   [--dry-run]`:
   - OpenTofu signs `SHA256SUMS` two ways, with GPG and keylessly with
     Sigstore. The script runs every verifier installed (`gpg`, `cosign`,
     the `sigstore` CLI), needs at least one, and fails if any fails. GPG
     accepts the key from get.opentofu.org only if its fingerprint is
     `E3E6E43D84CB852EADB0051D0C0AF313E5FD9F80`, confirmed against the
     issuer in the 1.13.11 signature and OpenTofu's own install scripts.
     Sigstore requires a certificate issued by GitHub Actions to
     `opentofu/opentofu`'s `release.yml` on the release's branch
     (`refs/heads/v1.13` for 1.13.x).
   - `--check` verifies the current pin and changes nothing; without a
     version it pins the latest release.
   - Standard library only, so it runs with any `python3`; it lives in
     `scripts/`, outside the package.
5. **Explanatory comments into `docs/decisions/`, the guide to writing a
   component, and a JSON Schema for `component.yaml` — done.** As built:
   - [`docs/component.schema.json`](component.schema.json) is
     `COMPONENT_SCHEMA` from `src/suse_demo/schema.py`, the one the tool validates
     with, now with a description on every key and the inputs type language
     as a recursive definition (`$defs.input`). `suse-demo component schema`
     prints it; the bundled components point editors at it with a
     `yaml-language-server` comment.
   - The schema is stricter than before: a secret takes only `description`,
     `show:` entries are text or `{file}`, `quotas:` keys are the ones
     `validate` checks, and stage names and input names have patterns.
   - Validation messages name the alternative that was probably meant when
     a value can take several forms, quote at most 60 characters of the
     offending value, and show the image check's own explanation (before,
     only "is not a 'demo-image'").
   - `suse-demo component validate FOLDER` checks one component without an
     environment: the schema plus what needs the folder (`after:` names,
     module, playbook and script paths, `requirements.yml`).
   - [docs/writing-a-component.md](writing-a-component.md) is the guide. Its
     worked example, `examples/components/webserver`, is a real component
     (one instance, a playbook, an HTTP readiness check) that validates,
     passes `tofu validate` and the playbook syntax check; it has not been
     deployed.
   - [docs/decisions/](decisions/README.md) holds seven records. The code
     keeps a few lines and a pointer at each spot. Two stale comments were
     corrected on the way (both said nothing in the repo installs Longhorn;
     clusters take `storage: longhorn` now), and the NAT gateway, which had
     no comment, got one. Field documentation, such as the shape of the
     `clusters` variable, stays where it is.
6. **The test suite.** pytest, in four tiers; the default run is the first
   three, and needs no AWS account and no network:
   - **unit** — pure functions on fixture data: schemas and their messages,
     references, the stage graph, component and environment loading,
     sources and `env.lock`, permissions and CloudTrail attribution, hosts,
     secrets, trust, the OpenTofu pin and `scripts/bump_tofu.py`, and the
     docs (links resolve; the README lists every command). **Done**: 305
     tests in under two seconds. Each test gets its own HOME, XDG folders
     and an AWS configuration with no credentials, so nothing touches the
     real cache, trust store or an account. Found one bug, in the schema
     published by item 5 (an input with no `type` was taken for an enum).
   - **local** — the real CLI on toy components: `script` and `http`
     stages, `terraform_data` modules (no provider, so `tofu` runs offline
     with the local backend) and playbooks on localhost. Covers `up`,
     `down`, resume after a failure, re-running only what an input change
     touches, `retry`, `when:`, `--until`, parallel stages, `destroy:`
     steps, secrets kept out of files and logs, every source kind, `pack`,
     trust and the environment lock, and that `up` with the local backend
     and `--skip-checks` makes no AWS call but STS `GetCallerIdentity`
     (faked; every other boto3 client fails the test). **Done**: 37 tests in
     about 50 seconds, in-process through click's runner, with toy
     components in `tests/fixtures/components/`. Coverage with unit: 69%.
     Found one bug: `down`'s refusal read "toy-app depends on toy-net and
     are deployed". Worth knowing, not changed: a stage re-runs whenever a
     stage before it ran, even if that stage's outputs came out the same;
     a script stage re-runs on any input change (it sees them all as
     `SUSE_DEMO_INPUTS`); and it hashes only its script's folder, so a script
     reading a file elsewhere in the component won't re-run when that file
     changes.
   - **aws** — moto's S3 for the s3 status store, the shared lock, `env.lock`
     in the backend and `migrate-state`; botocore's Stubber for IAM
     simulation, CloudTrail, Service Quotas and `sweep`, where moto is thin.
     **Done**: 80 tests in about 30 seconds. moto covers S3, EC2, STS, SSM,
     IAM and Route 53; where it has no model (the policy simulator,
     CloudTrail's event history, Service Quotas for EC2) or falls short (its
     tagging API lists no Elastic IPs, IAM or Route 53, and it cannot filter
     endpoints by id), small stand-in clients took Stubber's place: they
     answer by action rather than by call order, so a test does not break
     when the tool asks in a different order. Covered: the state bucket; progress,
     the run lock and `env.lock` in S3, through the CLI as two machines
     would use them; `migrate-state` between local and s3 for everything
     but OpenTofu's own copy; every check `validate` makes against AWS;
     `check-permissions` on CloudTrail events; `sweep` listing, deleting in
     order and retrying. Found one bug: a lock that could not be read
     refused the run as "locked by 'None' on None (pid None)".
   - **live** — the webserver example deployed, checked with
     `check-permissions`, torn down and swept. Costs money: only with
     `-m live` and `SUSE_DEMO_LIVE=1`, run by hand. Also how the MLM and
     Harvester permission lists get confirmed. **Done**:
     one test, `tests/live/test_webserver.py`, deploys `networking` and the
     webserver example as environment `livetest`, borrowing `aws:`,
     `state:`, `network.admin_cidrs` and `tags:` from the environment named
     by `SUSE_DEMO_LIVE_FROM`. In order: `validate`; `up`; the page answers; a
     changed title re-runs only `configure` and `reachable`, from a second
     machine (no `.build/`) when state is in S3, which covers OpenTofu's S3
     backend; `down`; EC2 and Route 53 confirm nothing is left and `sweep`
     lists nothing; and `check-permissions`, polled until CloudTrail shows
     the teardown, finds every call listed. A failure still ends with
     `down` and `sweep --delete`. About 8 minutes (up to half an hour when
     CloudTrail lags) and a few cents. MLM and Harvester are confirmed by hand
     the same way: deploy, tear down, `suse-demo component check-permissions`.
     The first runs found two gaps in the permission lists: the webserver
     example made `ec2:DescribeVpcs` and `ec2:GetInstanceUefiData` calls it
     did not list, and `suse-demo sweep`, which asks EC2 whether each listed
     resource still exists, made `Describe*` calls the tool's own list
     lacked. They also found two problems in the test itself: Ansible's SSH
     sockets under the test's deep HOME passed macOS's 104-byte limit, and a
     "second machine" in the same process reused OpenTofu working folders
     the move had taken away. With those fixed it passed in 7m37s;
     CloudTrail recorded the teardown within two minutes of `down`.

   Not covered on purpose: OpenTofu's S3 backend against moto (OpenTofu's
   code, not ours; the live tier covers it) and the product playbooks
   (Rancher, MLM, Harvester), which need real machines.

### Phase 4: the TUI — done

Planned as a wizard only; widened to one Textual app with two halves, a
wizard that makes and edits environment files and a dashboard that runs
them. `suse-demo ui` opens the dashboard, `suse-demo new [NAME]` and `suse-demo edit -e ENV`
the wizard. Textual is imported only by those three commands.

- **One engine, two front ends.** What the commands do moved out of `cli.py`
  into `operations.py`, behind a small `Reporter` (two consoles and a
  confirm). The CLI passes the terminal and `click.confirm`; the TUI passes
  a console that writes into its log and a confirm that opens a dialog and
  waits. Nothing behaves differently from the terminal.
- **Live progress from one hook.** `Session(on_status=...)` is told of each
  stage's entry as it is saved (or None when removed). The dashboard updates
  that row from it, through `app.call_from_thread`. Runs go on worker threads;
  Stop calls `proc.cancel_all()`, Ctrl-C's path, so tofu saves state and the
  stage is left `interrupted`. Locks work as in the CLI, so a TUI run and a
  terminal run cannot overlap.
- **Edits keep the file.** `envfile.py` edits the text in place, using
  ruamel.yaml only to find where each key sits, so an edit changes only the
  lines it must; comments, spacing and flow style stay. `migrate-state`
  rewrites the `state:` block with it too. New files get a header comment and
  each component's description above its entry.
- **Forms from inputs.** `forms.py` turns a component's `inputs:` into a field
  tree: dotted names become groups, a map or list of objects becomes a table
  edited in a dialog built from its item schema, `image` becomes a catalog
  pick plus an architecture and an optional AMI, and anything without a shape
  becomes YAML text. Only values that differ from defaults are written, except
  ones the file already sets. Problems from the component's schema appear
  under the field they belong to.
- **Lookups, read-only and optional.** `lookups.py` offers profiles, regions,
  key pairs (with the matching `~/.ssh` file), state buckets, and this
  machine's address from `checkip.amazonaws.com`. Each has short timeouts and
  returns None on any failure; the field then stays plain text.
  `suse-demo permissions` lists the three calls under "suse-demo new / edit".
- **Secrets as references.** The file holds only where each secret the
  chosen components declare is read from, and the wizard says whether an
  `env:` variable is set now and whether a `file:` exists with mode 0600. For
  someone with neither a password manager nor a shell variable to keep a
  value in, text with no `env:`, `op:` or `file:` in front is taken as the
  value itself: hidden as it is typed, held in memory (never in the data the
  review and file are made from), and written on Write to
  `~/.config/suse-demo/secrets/<env>/<name>`, mode 0600, before the environment
  file, which names only that file.
- **Wizard hints in the input definitions.** After first use, four input keys
  were added so the forms say what a person needs: `images` (which catalog
  images an image input takes; also enforced by validate), `only_with` (an
  input asked for only with some component, such as networking's Harvester
  zone), `suggestions` (a file of well-known values, such as MLM's products
  with their sync sizes) and `suggest_from` (names another component defines,
  such as the clusters AppCo can target). Defaults that lived only in a
  Terraform module (Rancher's clusters, EKS's name in Rancher, MLM's products
  and data disk) moved into component.yaml so the wizard can show them.
  A fifth, `suggestion_extras`, came later: the pick list had shown and
  totalled MLM's `size_gb` by name, so the tool knew one component's data.
  Now the component says how each extra in its suggestions file is labelled
  and totalled, and the tool knows only `note` and `requires`, which mean
  the same for any list.
- **Without AWS, the plan still shows.** The environment screen falls back to
  the file and `.build/<env>/status.json` when the state backend cannot be
  reached, and `suse-demo list` does the same, marking such progress "(cached)".
- **Review before writing.** The last step shows the new file, or the diff of
  an edit, and checks it offline (schema, references, stage graph) the way
  `load_environment` does. Check with AWS runs `suse-demo validate`'s checks on
  the same unwritten text, from a probe file beside where it will go; a
  secret pasted as a value is left out, since its file is written only on
  Write.
- **External components by source.** The components step fetches a
  `path:`, `git::` or archive source into the cache as up would, takes the
  name from its `component.yaml`, and adds it ticked, with what it depends
  on. Nothing is recorded in env.lock and nothing is trusted: the next load
  records it, and Up (or `suse-demo trust`) shows its code for review.
- **Locks and runs that died.** `StatusStore.holder()` reads who holds the
  run lock, from the bucket or `.build/`. Stages left "running" with no lock,
  or with a lock whose process is gone from this machine, read "stopped (run
  died)": Up re-runs those stages. On another machine's lock nothing can tell
  whether its run is alive, so it is named, not judged. A local lock left by
  a dead process is taken over by the next run; a bucket lock never is, and
  needs Unlock.
- **Moving around the wizard.** A sidebar lists every step; until the
  components step is passed, the component pages are the ones what is ticked
  would give. Going back is free; going forward runs Next through each step
  between, so nothing is skipped unchecked and the first problem stops it.
- **Status at a glance.** The home screen gives each environment one status
  from its switched-on components' stages (`operations.overall`: running,
  failed, stopped, up, partly up, not deployed) and draws the highlighted
  one's stages per component, coloured by state. Its Up, Down, Validate and
  Sweep open the environment's own screen and start there, so a run is
  always watched from the screen that can stop it. Down is greyed out while
  nothing is deployed (unknown progress counts as maybe). The environment
  screen leaves out a switched-off component's stages unless they ran.
- **Sweep in the TUI.** `sweep` moved from `cli.py` into `operations.py`
  like the other runs. From the TUI it lists into the log, then asks in a
  red Delete dialog; declining deletes nothing.
- **One look.** Every control and button is compact (one line, no border);
  rows of buttons are one-line bars, actions at the top left and the way out
  (Quit, Back, the wizard's steps) at the bottom right; a field is label,
  description, control, hint and problem, then a blank line. `app.tcss`
  opens with these rules.

`migrate-state`, `update`, `component check-permissions` and `permissions`
stay CLI-only; the dashboard names them.

## Future work and open questions

- **How long to wait for a sync.** A full product set can take far longer
  than the `synced` stage's 6-hour limit. Whether that limit should be an
  input, or a timed-out wait should be resumed by hand, is still open; the
  small product set in a test environment avoids it.

- **When to split components into their own repo**: see
  [Component sources and versions](#component-sources-and-versions).
- **A component registry or index**, if there are enough external components
  to be worth listing.
- **Other cloud providers.** The image catalog is already shaped for it:
  fields true of the OS sit beside a `sources` block keyed by provider (see
  [catalog/README.md](../catalog/README.md)), so a new cloud adds entries
  rather than changing the format. The real cost is elsewhere:
  - **Networking needs one implementation per provider** that produces the
    same outputs (subnet per tier, private DNS zone, domain), so components
    above it stay unchanged. A component could hold `terraform/aws/` and
    `terraform/azure/` and pick one by the environment's `provider:`.
  - **Some components are AWS-only by nature:** Harvester-on-AWS depends on
    EC2 nested virtualization and calls EC2 APIs for VIP failover, and the MLM
    `instance_id` grain workaround exists for AWS PAYG billing.
    `component.yaml` declares `providers: [aws]`, so the tool refuses an
    unsupported combination before anything runs.
  Not worth building until there is a concrete need.
