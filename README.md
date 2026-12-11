`suse-demo` builds SUSE demo environments on AWS from one YAML file. You list
the components you want (Multi-Linux Manager, Rancher, EKS, Harvester and
more) in `envs/<name>.yaml`, and the tool brings them up in dependency order,
resumes after a failure and tears it all down again. It drives OpenTofu and
Ansible for you. A terminal UI (`suse-demo ui`) does the same, with a wizard
for writing the file.

These are demo environments, not production ones: admin UIs are reachable
from the CIDRs you allow, credentials are written to local files under
`.build/`, and sizes are chosen to show the products, not to run workloads.

## Quickstart

You need Python 3.11 or later, [uv](https://docs.astral.sh/uv/), AWS
credentials on this machine, and an EC2 key pair in the region you will use.
[Prerequisites](#prerequisites) has the full list, including what each
component needs. Everything it builds is billed to your AWS account while
it exists; see [Costs and cleanup](#costs-and-cleanup).

1. **Install the tool.** OpenTofu and Ansible come with it, or are fetched on
   first use.

   ```bash
   uv tool install git+https://github.com/jdreinhardt/suse-demo-deployer
   ```

2. **Make a working folder and an environment file.** The tool reads
   environment files from `envs/` in the current folder, and writes what it
   generates to `.build/` beside it.

   ```bash
   mkdir my-demos && cd my-demos
   suse-demo new demo
   ```

   The wizard asks for the region, key pair, state bucket, the components
   you want and their settings, then writes `envs/demo.yaml`. To write the
   file by hand instead, copy [envs/example.yaml](envs/example.yaml) to
   `envs/demo.yaml` and edit it.

3. **Sign in to AWS and supply the secrets.** Any standard AWS credentials
   work; see [AWS credentials](#aws-credentials). The environment file holds
   references to secrets, never the values. The example reads the SUSE
   Customer Center credentials that `mlm` needs from the shell:

   ```bash
   export AWS_PROFILE=my-profile
   export MLM_SCC_USERNAME=my-scc-user
   export MLM_SCC_PASSWORD=my-scc-password
   ```

   `op://` (1Password) and `file:` references work too.

4. **Check it, and see what it will cost.** `validate` checks the file, the
   local tools, and AWS: credentials, permissions, key pair, quotas and
   images. `plan --costs` estimates the cost per hour and per day.

   ```bash
   suse-demo validate -e demo
   suse-demo plan -e demo --costs
   ```

5. **Deploy it.** Components come up in dependency order, independent stages
   in parallel. The first run takes a while, because `mlm` waits for its
   channels to sync. If a run fails, fix the cause and run the same command
   again: it picks up where it stopped.

   ```bash
   suse-demo up -e demo
   ```

6. **Use it.** `outputs` prints the URLs, credentials and every host with its
   addresses; `ssh` logs in to a host.

   ```bash
   suse-demo outputs -e demo
   suse-demo ssh -e demo mlm
   ```

7. **Tear it down when you are done.** It is billed by the hour while it
   exists. `sweep` then lists anything still tagged for the environment, which
   should be nothing.

   ```bash
   suse-demo down -e demo
   suse-demo sweep -e demo
   ```

Next steps:

- Run `suse-demo ui` to do all of this from one screen, with each stage's
  progress live. See [The TUI](#the-tui).
- Add `ttl: 8h` to the file so the environment tears itself down after the
  event. See [Give an environment a lifetime](#give-an-environment-a-lifetime).
- Run `suse-demo completion` once for Tab completion of commands, environment
  and component names. See [Shell completion](#shell-completion).
- Read the page of each component you deploy (linked below) before a demo.

## What it deploys

| Component | What it deploys |
|---|---|
| [`networking`](components/networking/README.md) | A VPC, subnets, a NAT gateway and a private Route 53 zone |
| [`mlm`](components/mlm/README.md) | SUSE Multi-Linux Manager, with SLES, SL Micro, Ubuntu and Amazon Linux clients registered to it |
| [`rancher`](components/rancher/README.md) | Rancher Prime on RKE2, plus K3s and RKE2 downstream clusters |
| [`liz`](components/liz/README.md) | Liz, the AI assistant in Rancher, backed by Amazon Bedrock |
| [`appco`](components/appco/README.md) | SUSE Application Collection charts on the downstream clusters, through Fleet |
| [`eks`](components/eks/README.md) | An Amazon EKS cluster, imported into Rancher |
| [`harvester`](components/harvester/README.md) | A SUSE Virtualization (Harvester) cluster on EC2, imported into Rancher |

Each component's page covers its settings, defaults, timings and the things
worth knowing before a demo. `suse-demo inputs -e <name> <component>` lists
its settings with their values.

To go further:

- [docs/writing-a-component.md](docs/writing-a-component.md): add a component
  of your own.
- [docs/DESIGN.md](docs/DESIGN.md): how the tool works.
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md): what it builds in AWS.
- [docs/decisions/](docs/decisions/): why some things are the way they are.

The rest of this page goes into detail: setup, how environments run, the
TUI, costs and cleanup, external components, and every command.

## Setup

The [Quickstart](#quickstart) is the short version. This is what it assumes,
and the choices it skips.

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
  an AMI you build first (see [its AMI](components/harvester/README.md#the-ami-is-a-prerequisite)).
- **OpenTofu** is optional: one on your `PATH` (1.10 or later) is used, and
  otherwise a pinned release is downloaded on first use and checked against a
  checksum that ships with the tool. Set `SUSE_DEMO_TOFU` to use a particular
  binary.
- **Ansible** comes with the package (`ansible-core`); its collections are
  installed on first use. The AWS CLI, Make and jq are not needed.

### Install

The [Quickstart](#quickstart) installs from git with uv. The bundled
components ship inside the package, so it runs from any folder.
`pipx install git+https://github.com/jdreinhardt/suse-demo-deployer` does the
same, as does `uv tool install .` in a checkout. To upgrade, run
`uv tool upgrade suse-demo-deployer` (or `pipx upgrade suse-demo-deployer`).

Work from a folder holding an `envs/` directory; `.build/` is created beside
it. Both are per folder, so one folder can hold all your environments.

To work on the tool or the components, install it editable instead, so it
runs the code and components in this checkout:

```bash
uv venv && uv pip install -e . --group dev
```

Then put `.venv/bin` on your `PATH` (in fish: `fish_add_path
$PWD/.venv/bin`), or call `.venv/bin/suse-demo`. [tests/README.md](tests/README.md)
explains the test suite.

### Shell completion

Tab completion fills in commands, options, environment names, and,
from the chosen environment file, component names, `--until` stages and
log names. It reads only files, never AWS. Environment names come from
`envs/` in the current folder, where `-e NAME` looks too; anywhere else
`-e` completes file paths. To turn it on, run this once from the shell you
use, then open a new one:

```bash
suse-demo completion
```

It finds the shell it was run from (name one, as in `suse-demo completion
zsh`, to choose). fish gets `~/.config/fish/completions/suse-demo.fish`.
zsh and bash get a script in `~/.local/share/suse-demo/` and a line in
`~/.zshrc`, or `~/.bash_profile` (`~/.bashrc` on Linux), that loads it; for
zsh, the lines also run `compinit` if nothing has yet. Running it again
rewrites the script and adds nothing twice. The script asks `suse-demo`
what to offer on each Tab, so it keeps working after upgrades. bash 3.2,
the one macOS ships, works. `--print` prints the script instead, the same
one `_SUSE_DEMO_COMPLETE=<shell>_source suse-demo` gives, for a setup of
your own.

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

  All components together come to about 5,400 of the 6,144 characters a
  managed policy may hold (5,800 with a TTL torn down in AWS); the command warns when a policy is too long, and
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

## Environments

Each environment is one file in `envs/`, and `-e <name>` names it. It holds
everything the environment needs: name, region, key pair, state bucket, tags,
private domain, admin CIDRs, secret references and each component's
settings. [envs/example.yaml](envs/example.yaml) shows every part of one,
with comments.

A component is deployed when the file lists it, unless it sets
`enabled: false`. Its settings are the inputs `suse-demo inputs` lists; any other
Terraform variable goes under `terraform_vars`. Components pass values to each
other through declared outputs, never by reading each other's state.

### How a deploy runs

`suse-demo validate -e <name>` checks the file, the references between
components, the local tools, and AWS: credentials, permissions, key pair,
quotas, pinned AMIs, each image's SSM parameter (and, for the private
Harvester images, the AMI it points at) and the state bucket. It changes
nothing.

`suse-demo up -e <name>` deploys every enabled component, and
`suse-demo up -e <name> mlm` only `mlm` and what it depends on. It runs the
same checks first, the AWS ones for just the components it is about to
deploy, and stops before creating anything if one fails; `--skip-checks`
skips the AWS ones. `--until
mlm.server` stops after that stage.

A re-run skips every stage whose inputs and code are unchanged, so after a
failure fix the cause and run the same command again. `suse-demo status -e
<name>` shows each stage's progress, and `suse-demo unlock -e <name>`
releases the lock a run left if its process died.

A component's `depends_on` lists the components it cannot exist without: `up`
brings them along, `down` removes dependants first. Stages, though, wait only
for what they use. A stage that references `${{ components.X.outputs... }}`
waits for X's `ready` stage, and `after:` can name another component's stage
as `X.stage`; a dependency that no stage waits for either way holds back the
component's first stages until it is ready. So the EKS control plane builds
while Rancher is still installing, and only the import waits for Rancher.
`suse-demo plan -e <name> --graph` shows what each stage waits for.

### Where things live

Terraform state lives at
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

### Hosts and logs

- **`suse-demo ssh -e <name> <host>`** logs in to a host that `outputs`
  lists, with the environment's key and the host's user. The host can be
  named by its name, its FQDN or the start of its name; without one, the
  command lists the hosts. Anything after `--` runs on the host instead
  (`suse-demo ssh -e demo mlm -- uptime`). A host with
  only a private IP, such as an MLM client, is reached through a host of the
  same component that has a public one. Host keys are kept in
  `.build/<name>/known_hosts` rather than `~/.ssh`, and a full `down` clears
  them; if a host was replaced without one, delete that file. `--print`
  prints the ssh command instead of running it.
- **`suse-demo logs -e <name> <stage>`** prints a stage's log
  (`mlm.server`) from the last run that did something; `--all` prints every
  run, and `-f` keeps printing as a running stage writes. It also takes
  `mlm.server.plan` for the plan, a component with one logged stage, and
  `tool` for the tool's own log. Without a name it lists the logs. These are
  the runs on this machine; a run elsewhere keeps its logs there.

## The TUI

`suse-demo ui` opens a terminal UI over the same commands.

- **The home screen** lists the environments in `envs/` with each one's
  status (up, partly up, failed, stopped, running, not deployed) and, beneath,
  the highlighted one's stages coloured by state. Its buttons open, make,
  edit, validate, bring up, take down or sweep an environment; Down is greyed
  out while nothing is deployed. Validate, Up, Down and Sweep open the
  environment's own screen and start there. The est. cost column is the
  last estimate per hour (see [Estimating the cost](#estimating-the-cost)).
- **An environment's screen** shows its stages, updated live during a run (a
  switched-off component's are left out unless they ran), its outputs and
  host table, the run's log, each stage's log file, and the file itself.
  Validate, Estimate, Up, Down, Stop, Sweep, Unlock and Edit act on it:
  - Estimate (`c`) plans every stage and fills the Costs tab with what the
    environment costs to run, with a progress bar naming the stages being
    planned. It changes nothing. The tab shows the last estimate at once,
    with its age, and says when the file, a component's code or the prices
    have changed since.
  - Down asks first, naming what it destroys.
  - Stop stops the way Ctrl-C does, so the next Up resumes.
  - Sweep lists what is still tagged for the environment in AWS and deletes
    it only if you say so.
- **Locks and dead runs.** A lock column says what holds an environment's run
  lock. When a run died mid-stage (its stages say running, but its process is
  gone), the status reads "stopped (run died)" and the panel says whether Up
  resumes or Unlock is needed first. `suse-demo list` uses the same status
  words and lock column.
- **Offline.** Without AWS (logged out, offline) it still shows the plan:
  every stage and what it waits for, with the progress this machine last saw.

The bar at the bottom has Keys at the left, which lists the screen's
keyboard shortcuts (`?` does too), and the way out at the right: Quit on the
home screen, Back on an environment's, and the wizard's steps.

![The home screen](docs/images/tui-home.svg)

![The environment screen](docs/images/tui-environment.svg)

### The wizard

`suse-demo new` makes an environment file with a wizard, and
`suse-demo edit -e <name>` opens the wizard on an existing one. Its steps are
basics, network and state, components, one page per component built from
that component's inputs, secrets, and a review. They are listed in a sidebar:
pick one to go back to it, or forward, which checks each step on the way and
stops at the first with a problem.

- **Components.** Ticking a component ticks what it depends on, and a page
  asks only what applies to the components chosen. An external component is
  added by its source (`path:`, `git::` or an archive); it is fetched, named
  from its `component.yaml` and gets a page like the bundled ones, and Up
  asks to trust it before it runs.
- **Pick lists.** Image lists offer only the images a component takes; MLM's
  products are picked from a list with what each takes to sync; AppCo's
  clusters are picked from those the Rancher and EKS pages define. A new map
  entry, such as an MLM client, can be several at once, numbered after a name
  or the image. With AWS credentials it offers regions, key pairs, buckets
  and your public address; without them, every field is plain text.
- **Lifetime.** The network and state step sets the environment's `ttl:`
  (see [Give an environment a lifetime](#give-an-environment-a-lifetime)):
  how long it runs after `up`, and whether a build in AWS or
  `suse-demo ttl down` destroys it. It is checked as `validate` checks it,
  and written in the short form (`ttl: 8h`) when the teardown is the one
  the state backend implies.
- **Secrets** go in the file as references (`env:`, `op://`, `file:`), never
  values. Without a password manager, paste the value itself into the secrets
  step: it is hidden, and on Write it is kept in a file of its own under
  `~/.config/suse-demo/secrets/<env>/`, mode 0600, which the reference names.
- **Writing.** An edit changes only the lines it must, so comments and layout
  stay, and the review shows the diff before anything is written. Check with
  AWS on the review runs what `suse-demo validate` checks (credentials,
  permissions, key pair, quotas, images) on the file as it would be written,
  before it is.

![A component page in the wizard](docs/images/tui-wizard.svg)

## Costs and cleanup

Everything runs in your AWS account and is billed to it while it exists.

- Most instances use SUSE **pay-as-you-go** images, which add a licence charge
  to the EC2 price. The NAT gateway, load balancers and EBS volumes are billed
  by the hour too. `mlm` and `rancher` with the example's clients and clusters
  come to about ten instances.
- `eks` adds the EKS control plane charge; `harvester` runs three
  `m8i.4xlarge` instances by default and is the most expensive component by
  far. Both are off in the example environment.
- `liz` calls Amazon Bedrock, billed per token.

`suse-demo plan` estimates the bill before you deploy; `down` and `sweep`
clean up afterwards; and a TTL tears an environment down by itself if nobody
does.

### Estimating the cost

`suse-demo plan -e <name>` plans every Terraform stage and ends with an
estimate of what the result costs to run:

```
                            per hour  per day
networking                   $0.0514    $1.23
  NAT gateway                $0.0450
  ...
mlm                          $0.5427   $13.03
  m6a.xlarge (Linux)         $0.1728
  50 GB io1, 2500 IOPS       $0.2312
  ...
total                        $0.5941   $14.26
For its 8h TTL: about $4.75
```

It works before anything is deployed. A stage whose inputs come from a
component that is not deployed yet is planned against that component's
planned outputs, with a stand-in for values only the apply can tell (an id,
an address). A stage that cannot be planned that way is listed as not
planned, and left out of the totals. With a TTL running, the last line is
the cost until it expires.

It is an estimate, and actual charges will vary:

- Prices are **us-east-1 on-demand** rates; other regions differ a little.
- Instances are priced for their image's operating system, so SLES
  pay-as-you-go images include the SUSE charge. **AWS Marketplace fees**
  (the MLM server, SL Micro) are not included; the estimate names the images.
- **Charges by use** are left out: data through the NAT gateway and load
  balancers, transfer out, requests, snapshots, and Bedrock tokens for `liz`.
- A resource type the estimate has no rule for is listed as **not priced**.

The prices come from AWS's public Price List and ship with suse-demo in
`catalog/prices.json`, so planning reads no price data over the network.
`suse-demo prices update` fetches current ones to
`~/.cache/suse-demo/prices.json`, which `plan` uses when it is newer. It
keeps every instance type and EBS volume type, and prices the services the
bundled components use; `-e <name>` adds what that environment's components
and deployed state use, and `--include aws_<type>` adds one by name.
`plan --costs` prints only the estimate, with a progress line while it plans
(tofu's output still goes to `.build/<name>/logs/`). Stages that do not wait
for each other are planned at the same time, four at once (`--parallel`), so
the example environment takes about 10 seconds; a first plan takes longer,
because each stage runs `tofu init` first. `plan --json` prints the estimate,
every item included, for scripts.

The last estimate of a whole environment is kept in
`.build/<name>/estimate.json`. `suse-demo list` and the TUI's home screen
show it per hour, and the TUI's Costs tab shows it in full. It is marked
with `*` once the environment file, a component's code or the price table
has changed since; the Costs tab says which. For an environment that is not
deployed the cost is dim: it is what the environment would cost, not what
it costs now.

### Tearing down

When you are finished:

```bash
suse-demo down -e <name>     # destroys every component, in reverse order
suse-demo sweep -e <name>    # lists anything still tagged for the environment
```

`down` touches only this environment; other environments in the same bucket
are left alone. `sweep` should then list nothing. The S3 state bucket is
kept; delete it yourself if you no longer need it.

If something survives a teardown (a failed `down`, or a lost `.build/` folder
with local state), `sweep --delete` deletes what the listing shows: instances,
load balancers, NAT gateways, endpoints and the rest of the network, VPC last,
plus tagged IAM roles and Route 53 zones. It touches only resources tagged
`demo:env=<name>`, never the account's default VPC, and lists any type it
cannot delete for you to remove by hand. It leaves OpenTofu state that still
lists what it deleted, so use `down` first, while the state is intact.

`suse-demo sweep` without `-e` lists what is left for every file in
`envs/`, a quick check that nothing is still running anywhere.
`suse-demo sweep --orphans` finds what the files cannot: resources tagged
`demo:env` in the accounts and regions your files use (`--region` adds
others) for an environment no file names there, such as one whose file was
deleted before `down`, or moved to another region. Each is shown with its
other tags, since in a shared account an environment deployed from someone
else's machine has no file here either. `--orphans --delete` asks about each
environment before deleting its resources, and takes no `-y`.

### Give an environment a lifetime

For a demo that might be left running after the event, give the environment
file a `ttl:`:

```yaml
ttl: 8h                      # or 30m, 2d, 1d12h
```

The first `up` sets the expiry: when it started, plus the TTL. Later runs of
`up` keep it, even if the file's `ttl:` changes; they warn about the change
instead. Adding `ttl:` to a deployed environment and running `up` gives it an
expiry from then. `suse-demo ttl extend -e <name> 4h` moves the expiry later,
`suse-demo ttl clear -e <name>` removes it, and `suse-demo ttl show` lists
every environment's. A full `down` forgets the expiry, so the next deploy sets
a new one.

Who tears an expired environment down depends on where its state is:

```yaml
ttl:
  after: 2d
  teardown: aws              # the default with S3 state; local with local state
```

- **`teardown: aws`.** At expiry a build in your AWS account runs `down` by
  itself, so nobody needs to be at a laptop. `up` sets this up for the
  environment alone: two IAM roles (`<env>-ttl-teardown` and
  `<env>-ttl-scheduler`), a CodeBuild project (`<env>-ttl`) and a one-off
  EventBridge schedule (`<env>-ttl`) at the expiry, plus a snapshot of the
  tool and the environment's components under `<env>/_demo/ttl/` in the state
  bucket. The build runs only that snapshot, checked against hashes kept in
  the schedule, so code changed after the last `up` never runs. `ttl extend`
  moves the schedule; `ttl clear` and `down` delete it all.

  **A teardown in AWS leaves some of this behind.** The build cannot delete
  the role it runs as, so after it has destroyed the environment the two
  roles, the CodeBuild project and the files under `<env>/_demo/ttl/` remain.
  They cost nothing, and `ttl show`, `status` and `list` say they are there.
  Run `suse-demo down -e <name>` to remove them all; `suse-demo sweep -e
  <name> --delete` removes the roles and the project. Deploying the
  environment again reuses them.

  It needs the IAM rights to create those roles (named `<env>-*`, like the
  components' own), and CodeBuild and Scheduler rights on that project and
  schedule. `suse-demo permissions -e <name>` lists them under "the TTL",
  and `validate` and `up` check them. They stay listed and checked while a
  teardown is scheduled or its leftovers remain, even once `ttl:` has left
  the file, since `ttl clear` and `down` still need them. Without them `up` stops before
  deploying anything and says so: it never falls back to local teardown by
  itself. An environment whose teardown needs secrets or runs a playbook
  cannot be torn down this way, and `validate` says to use `teardown: local`.
  The build's log goes to `<env>/_demo/ttl/logs/` in the bucket. A down that
  fails is tried once more after 10 minutes, since AWS often takes that long
  to let go of what a deleted load balancer or cluster held; a teardown that
  still fails is shown by `ttl show` with the log's location.
- **`teardown: local`.** Nothing is created in AWS. `suse-demo ttl down`
  destroys every environment in `envs/` that has expired, asking first unless
  given `-y`. Run it yourself, or from a scheduler of your own.

### TTL notifications

`list`, `ttl show` and the TUI show an expiry in yellow once it is within
`warn` of now (1 hour unless the file says), and in red once it has passed.
With `teardown: aws`, a webhook can be told too, so the warning reaches you
when nothing of the tool is running:

```yaml
ttl:
  after: 2d
  warn: 2h                               # when to warn; default 1h
  notify: op://Demos/ttl-webhook/url     # or env:NAME, or file:path
  # notify: { url: env:DEMO_HOOK, format: ntfy }
```

`notify` is a secret reference to the webhook's URL, never the URL itself.
Slack (`hooks.slack.com`), Discord (`discord.com/api/webhooks/...`) and ntfy
(`ntfy.sh/<topic>`, or a host named `ntfy.*`) are told from the URL; any
other gets a JSON body with `text`, `title`, `env`, `event` and `expires`,
which Mattermost, Google Chat and most others read. `format:` (`slack`,
`discord`, `ntfy` or `json`) overrides the guess. The webhook hears:

- the warning, `warn` before the expiry, with the command that keeps the
  environment (`suse-demo ttl extend -e <name> 4h`);
- what the teardown came to: torn down, retrying after a failed down, or
  failed, refused or gave up, with what to run and where the log is.

`up` reads the URL and hands it to EventBridge in your account, where an API
destination posts to it: the rule, API destination, connection and role are
named `<env>-ttl-notify`, and the warning's schedule `<env>-ttl-warn`. The
URL is never written to `.build/`, the snapshot or a log, but anyone in the
account who may describe EventBridge's API destinations can read it.
EventBridge keeps the connection's placeholder header in Secrets Manager,
about $0.40 a month while the environment exists. `ttl extend` moves the
warning, a new URL takes effect at the next `up`, and removing `notify`,
`ttl clear` or `down` removes it all. `suse-demo ttl ping -e <name>` sends a
test the same way. Why a webhook and not email:
[decision 0010](docs/decisions/0010-ttl-webhook-through-eventbridge.md).

## External components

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

## Commands

Every command takes `--help`. `-e ENV` is the name of a file in `envs/`, or
the path of an environment file anywhere.

```
suse-demo validate -e ENV [--offline]       check everything, change nothing
              [--principal ARN]             check another role's AWS permissions
suse-demo plan -e ENV [COMPONENTS]          tofu plan every stage, and estimate the cost
              [--graph] [--costs] [--json]  only the order; only the estimate; it as JSON
suse-demo prices update [-e ENV]            fetch current prices for plan's estimate
              [--include TYPE] [-o FILE]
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
suse-demo ssh -e ENV [HOST] [-- COMMAND]    log in to a host, or run COMMAND there
              [-l USER] [--print]           without HOST, list the hosts
suse-demo logs -e ENV [LOG] [-f] [--all]    a stage's log from its last run here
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
suse-demo sweep [-e ENV]                    AWS resources still tagged for the env, or
              [--delete] [-y]               for each in envs/; --delete (with -e) removes them
suse-demo sweep --orphans [--region R]      what is tagged for an env no file names any more
              [--delete]                    --delete asks about each
suse-demo ttl show [-e ENV]                 when environments expire, and who tears them down
suse-demo ttl extend -e ENV DURATION        move an expiry later: 30m, 4h, 2d
suse-demo ttl clear -e ENV                  remove an expiry
suse-demo ttl ping -e ENV                   send a test to the environment's webhook (ttl.notify)
suse-demo ttl down [-e ENV] [-y]            take down every environment that has expired
suse-demo list                              every environment in envs/
suse-demo unlock -e ENV                     release a lock left by a run that died
suse-demo ui                                the TUI: environments, runs you can watch
suse-demo new [NAME]                        a new environment file, with the wizard
suse-demo edit -e ENV                       an environment file, with the wizard
suse-demo completion [SHELL] [--print]      set up Tab completion in fish, zsh or bash
```

## Layout

```
envs/<name>.yaml               one environment each (gitignored but the example)
components/<name>/component.yaml   the component's inputs, secrets and stages
components/<name>/README.md    what the component deploys and how to set it up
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
scripts/bump_prices.py         refresh catalog/prices.json from AWS's price
                               list, listing what changed (--check: is it current)
scripts/check_wheel.py         check a built wheel bundles exactly what git tracks
.github/workflows/ci.yml       lint, the tiers that need no AWS, and the wheel
.github/workflows/prices.yml   on the 1st and 15th, a pull request refreshing
                               catalog/prices.json when AWS has newer prices
.build/<env>/                  generated per environment: Terraform working
                               data, inventories, credentials (gitignored)
```
