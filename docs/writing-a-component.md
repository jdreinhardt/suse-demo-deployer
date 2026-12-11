# Writing a component

A component is one deployable piece of a demo environment: a VPC, a Rancher
server, an MLM server and its clients. It is a folder holding a
`component.yaml`, which says what the component asks for and how it is
deployed, and the OpenTofu modules, playbooks and scripts its stages run.
`suse-demo` reads the file, builds a graph of stages across every component in the
environment, and runs it.

This guide covers writing one, from the folder layout to publishing it. The
worked example is [`examples/components/webserver`](../examples/components/webserver):
one instance serving a page, configured by a playbook and checked over HTTP.
Everything below is taken from it or from the bundled components.

The exact format of `component.yaml` is the JSON Schema in
[`component.schema.json`](component.schema.json) (`suse-demo component schema`
prints it). [DESIGN.md](DESIGN.md#the-component-definition) explains why the
format is what it is.

## Contents

- [The folder](#the-folder)
- [component.yaml at a glance](#componentyaml-at-a-glance)
- [Inputs](#inputs)
- [Secrets](#secrets)
- [Stages and actions](#stages-and-actions)
- [References](#references)
- [Order](#order)
- [Teardown](#teardown)
- [What `suse-demo outputs` shows](#what-suse-demo-outputs-shows)
- [AWS permissions and quotas](#aws-permissions-and-quotas)
- [When a stage runs again](#when-a-stage-runs-again)
- [Trying it out](#trying-it-out)
- [Versions and publishing](#versions-and-publishing)
- [Checklist](#checklist)

## The folder

```
webserver/
  component.yaml        what it asks for and how it is deployed
  terraform/            an OpenTofu root module (one per terraform stage)
    environment.tf      env_name, aws_region, tags and the provider
    inputs.tf           variables the stage's vars: fill
    main.tf, outputs.tf
  ansible/
    site.yml            a playbook, with any roles beside it
  requirements.yml      optional: Ansible collections the playbooks need
```

The names inside are yours; `component.yaml` points at them. Keep each
module and script in its own folder: such a stage re-runs when anything in
its folder changes. Playbooks can share a folder, since a playbook stage
re-runs only when something it uses changes (see
[When a stage runs again](#when-a-stage-runs-again)).

A component outside `components/` is used through a `source:` in the
environment file (see [Trying it out](#trying-it-out)). Its folder can be
called anything; its identity is the `name` in `component.yaml`.

## component.yaml at a glance

```yaml
# yaml-language-server: $schema=../../../docs/component.schema.json
name: webserver               # the key under components: in an environment file
version: 0.1.0
requires_tool: ">=0.1"        # versions of demo it works with
description: One instance serving a static page, as a worked example of a component
providers: [aws]
depends_on: [networking]      # components whose outputs it uses

permissions: { ec2: [RunInstances, ...] }   # AWS actions it needs
inputs:  { ... }              # what an environment file may set
secrets: { ... }              # secrets it needs, by name
stages:  { ... }              # what up runs
destroy: { ... }              # extra steps for down (optional)
ready: configure              # optional: when dependants may start
hosts:   { ... }              # machines for suse-demo outputs
show:    { ... }              # lines for suse-demo outputs
```

The first line points editors that use the YAML language server (VS Code's
YAML extension, among others) at the schema, so they complete keys and flag
mistakes as you type. Adjust the relative path to where your copy of the
schema is.

Only `name`, `version` and `stages` are required.

## Inputs

Inputs are what an environment file may set for the component:

```yaml
inputs:
  image:
    type: image
    default: sles-16.0
    description: Catalog image to run, such as sles-16.0 or sles-16.0:arm64
  instance_type:
    type: string
    default: t3.small
    description: EC2 instance type.
```

```yaml
# in an environment file
components:
  webserver:
    instance_type: t3.medium
```

Each definition is turned into JSON Schema, so `validate` checks the
environment file against it. `suse-demo inputs -e ENV COMPONENT` lists them with
their defaults, and the wizard (`suse-demo new`, `suse-demo edit`) is generated from them. Write
`description` for someone choosing a value, not for yourself.

| Key | Meaning |
|---|---|
| `type` | `string`, `int`, `number`, `bool`, `list`, `map`, `object`, `enum` or `image` |
| `default` | Used when the environment file leaves the input out |
| `optional: true` | May be left out with no default; a reference to it gives null, and a Terraform variable set to null is left out, so the module's own default applies |
| `description` | One or two sentences |
| `items` | For a `list`: each item's definition |
| `values` | For an `enum`: the allowed values. For a `map`: each value's definition |
| `properties` | For an `object`: its fields, each a definition |
| `min`, `max` | Bounds on a number, or on a list's length |
| `images` | For an `image`: the catalog keys it accepts. The wizard offers only these, by their catalog names, and `validate` rejects others |
| `only_with` | Components the input is for. The wizard asks for it only when one of them is in the environment (networking's `harvester_availability_zone` is `only_with: [harvester]`) |
| `suggestions` | A YAML file in the component's folder listing well-known values, which the wizard offers as a pick list. For a list of objects, an entry may carry more than the input's keys: `note` is shown beside it, `requires` names other entries ticked with it, and any other key is an extra (see `suggestion_extras`). Only the input's keys are written. See `components/mlm/products.yaml` |
| `suggestion_extras` | For a list with `suggestions`: how the wizard shows each extra its entries carry, keyed by the extra's name. `label` is shown beside each entry that has it, with `{value}` replaced (blank hides it); `total` is shown under the list, with `{value}` replaced by the sum over what is ticked. An extra not named here is shown as `key value`. MLM's `products` declares `size_gb` this way |
| `suggest_from` | `<component>.<input>` references whose names the wizard offers: a map's keys, a list's items, or a string, as the wizard holds them or by default. appco's `clusters` offers `rancher.clusters` and `eks.rancher_name` |

An input with neither `default` nor `optional` must be set in every
environment that uses the component. Give a `default` where there is one,
rather than leaving it to the Terraform module: the wizard shows it, and can
offer it (as `suggest_from` does with Rancher's default clusters).

`images`, `only_with`, `suggestions`, `suggestion_extras` and `suggest_from`
are for the wizard; only `images` changes what `validate` accepts.

`image` is a key in the image catalog
([catalog/README.md](../catalog/README.md)), with an optional architecture and
pinned AMI: `sles-16.0`, `sles-16.0:arm64`, `suse-virtualization@ami-0abc…`.
`validate` checks the key exists.

**Dotted names nest.** `server.instance_type` and `server.image` are set as

```yaml
components:
  rancher:
    server:
      instance_type: m6a.xlarge
```

and referenced as `${{ inputs.server.instance_type }}`.

**Structured inputs** describe their shape, so mistakes are caught before
anything runs (from `mlm`):

```yaml
  clients:
    type: map
    default: {}
    description: Client instances to create and register, keyed by hostname.
    values:
      type: object
      properties:
        image: { type: image }
        instance_type: { type: string, optional: true }
```

The names `enabled`, `source`, `version`, `sha256` and `terraform_vars` are
taken by the environment file and cannot be inputs.

## Secrets

A component names the secrets it needs; the environment file says where each
comes from, as a reference and never the value:

```yaml
# component.yaml
secrets:
  scc_username:
    description: SUSE Customer Center organization (mirroring) username
```

```yaml
# environment file
secrets:
  scc_username: env:MLM_SCC_USERNAME      # or op://vault/item/field, or file:path
```

Use them as `${{ secrets.scc_username }}`. Pass them to a terraform stage's
`vars:` (they reach OpenTofu as `TF_VAR_*` environment variables, never a
file) or an ansible stage's `extra_vars:` (a 0600 file deleted when the run
ends). Mark Terraform outputs derived from them `sensitive = true`. Don't pass
them in a script's `args:`, which other users of the machine can see in the
process list.

## Stages and actions

Each stage runs exactly one action, keyed by its type:

| Type | Runs | Outputs |
|---|---|---|
| `terraform` | `tofu apply` on `module` with `vars` | the module's outputs |
| `ansible` | `ansible-playbook` on `playbook` | none |
| `script` | an executable, under the contract below | the JSON object it writes to `$SUSE_DEMO_OUTPUTS` |
| `http` | a GET of `url`, checking the status | none |

A stage may also have:

- `description`: shown while it runs.
- `after`: stages that must finish first (see [Order](#order)).
- `when`: a reference; the stage is skipped when it resolves to null, `""`,
  `false`, `0` or an empty list or map. `mlm` skips registering clients when
  there are none: `when: ${{ inputs.clients }}`.
- `retry: { timeout, interval }`: run again until it succeeds or the timeout
  passes. This is how to wait for something; there is no separate wait. The
  interval defaults to 30s; durations are written `30s`, `2m`, `6h`, `1h30m`.

### terraform

```yaml
  server:
    action:
      terraform:
        module: terraform
        vars:
          networking: ${{ components.networking.outputs }}
          image_catalog: ${{ catalog.images }}
          image: ${{ inputs.image }}
          keypair_name: ${{ env.aws.keypair }}
```

- **One root module per stage.** Its state is its own:
  `<env>/<component>/<stage>/terraform.tfstate` in the backend. The tool writes the
  backend block (`_backend.tf`); don't write one.
- **Copy [`environment.tf`](../examples/components/webserver/terraform/environment.tf)**
  into each module and change only the `demo:component` tag. The tool passes
  `env_name`, `aws_region` and `tags` to every module that declares them, and
  the provider's `default_tags` put `demo:env` on everything, which is how
  `suse-demo sweep` finds what a failed teardown left behind.
- **`vars:` may only set variables the module declares.** A typo is an error
  before anything runs, not an ignored value.
- **Take other components' outputs as one object variable**, declaring only
  the attributes you use. The rest of the value is ignored, so the other
  component can add outputs freely:

  ```hcl
  variable "networking" {
    type = object({
      demo_vpc_id       = string
      rancher_subnet_id = string
    })
  }
  ```

- **Prefix account-wide names with `env_name`**: IAM roles and instance
  profiles, security group name prefixes, anything AWS makes unique per
  account. The permission check and the generated policy grant IAM role
  actions on `<env>-*` only, so a role named otherwise is refused.
- **Images come from the catalog resolver.** Pass `${{ catalog.images }}` as
  `image_catalog` and call the shared module. The tool copies a module to
  `components/<name>/<module>` beside `catalog/` before running it, whatever
  the component's source, so the relative path depends only on how deep the
  module is: `../../../catalog/resolver` for `terraform/`,
  `../../../../catalog/resolver` for `terraform/server/`.

  ```hcl
  module "images" {
    source        = "../../../catalog/resolver"
    image_catalog = var.image_catalog
    requests      = { server = { image = var.image, instance_type = var.instance_type } }
  }
  # module.images.images["server"].ami, .ssh_user, .arch, ...
  ```

- **Output an inventory as `inventory_yaml`** for every set of machines a
  playbook will configure: a YAML Ansible inventory with `ansible_host`,
  `ansible_user` and, where there is one, `private_ip`. Playbooks, other
  components and `suse-demo outputs` all read that shape.
- **Mark secret outputs `sensitive = true`.** `suse-demo outputs --all` hides them
  and references to them stay secret.
- Variables for a module that the inputs don't cover can still be set from
  the environment file, under `terraform_vars:` on the component's entry.

Nothing is written into the component's folder: each stage runs on a copy in
`.build/<env>/<component>/_stages/<stage>/`, and `terraform.tfvars` files
there are ignored.

### ansible

```yaml
  configure:
    after: [server]
    action:
      ansible:
        playbook: ansible/site.yml
        inventory: ${{ stages.server.outputs.inventory_yaml }}
        extra_vars:
          webserver_title: ${{ inputs.title }}
```

- `inventory` is YAML text, usually a terraform stage's `inventory_yaml`; a
  list of them is merged (`mlm` registers clients from the server's play with
  both inventories).
- Inputs reach a playbook only through `extra_vars`. A null value is dropped,
  so a role's default applies.
- `demo_work_dir` is always set: the component's folder in `.build/<env>/`.
  Write generated credentials there and point a `show:` line at the file.
- `files:` writes values to that folder (0600) for content a playbook needs
  as a file, such as a private key: the playbook reads
  `{{ demo_work_dir }}/<name>`.
- `limit` is passed as `--limit`.
- Start with `ansible.builtin.wait_for_connection`: a new instance takes a
  minute or two to accept SSH.
- Make playbooks idempotent. A stage runs again whenever its inputs or its
  folder change, and after a failure.
- Collections: `ansible.posix` and `community.general` ship with the tool.
  For others, add a `requirements.yml` (collections only) beside
  `component.yaml`, with exact versions:

  ```yaml
  collections:
    - name: kubernetes.core
      version: 6.2.0
  ```

  They are installed into the tool's cache and come first for this
  component's playbooks only.

### script

The escape hatch for anything else. The tool runs `run` (relative to the
component, and executable) with `args`, in the component's folder, with:

| Variable | Contents |
|---|---|
| `SUSE_DEMO_ENV`, `SUSE_DEMO_COMPONENT`, `SUSE_DEMO_STAGE` | where it is running |
| `SUSE_DEMO_INPUTS` | path to a JSON file of the component's resolved inputs |
| `SUSE_DEMO_STAGE_OUTPUTS` | path to a JSON file of earlier stages' outputs |
| `SUSE_DEMO_OUTPUTS` | where to write a JSON object, which becomes this stage's outputs |
| `SUSE_DEMO_WORK_DIR` | the component's folder in `.build/<env>/` |
| `AWS_REGION`, `AWS_PROFILE` | from the environment file |

Exit 0 is success. A script must be idempotent, and it is not undone on
`down` unless a `destroy` step undoes it.

### http

```yaml
  reachable:
    after: [configure]
    retry: { timeout: 5m, interval: 10s }
    action:
      http:
        url: ${{ stages.server.outputs.url }}
        # expect_status: [200, 302]
        # insecure_tls: true          # for a self-signed certificate
```

One GET, successful when the status is `expect_status` (default 200). With
`retry:` it is a readiness wait, so `up` finishes only once the thing works.

## References

`${{ ... }}` is resolved just before a stage runs. Only property access:
no filters or conditions; logic belongs in the module or the playbook.

| Reference | Is |
|---|---|
| `inputs.<name>` | this component's input, with defaults applied |
| `secrets.<name>` | a secret declared under `secrets:` |
| `env.name`, `env.aws.region`, `env.aws.keypair`, `env.aws.private_key`, `env.network.domain`, `env.network.admin_cidrs`, `env.tags` | settings from the environment file |
| `stages.<stage>.outputs.<name>` | an output of one of this component's stages |
| `components.<name>.outputs.<name>` | an output of a component in `depends_on` |
| `catalog.images` | the image catalog |
| `paths.work_dir` | the component's folder in `.build/<env>/` |

A value that is exactly one reference keeps its type, so
`${{ components.networking.outputs }}` passes a whole map. A reference inside
longer text is formatted into it: `https://${{ stages.server.outputs.ip }}`.
`validate` checks every reference: that the path exists, and that the stage
using it waits for the stage or component it reads.

## Order

Stages run as soon as what they wait for is done, across components, up to
`--parallel` at once.

- `after: [server]` waits for a stage of this component.
- Reading `components.X.outputs` waits for X's **ready** stage: its last
  stage, or the one `ready:` names. Set `ready:` when the last stage is not
  the one that makes the component usable.
- `after: [X.stage]` waits for one stage of another component, for a stage
  that needs part of X sooner than its ready stage. X must be in
  `depends_on`.
- A dependency nothing waits for in either way is waited for whole, by the
  component's first stages.

`suse-demo plan --graph` prints the result without touching anything. See
[DESIGN.md](DESIGN.md#order-between-components) for how `eks` overlaps its
control plane with Rancher's install this way.

## Teardown

`down` destroys a component's terraform stages in reverse order, and
components in reverse dependency order: dependants first. Other actions are
not undone. For anything that must happen before the resources go, add a
`destroy` step (from `harvester`):

```yaml
destroy:
  unimport:
    before: [cluster]       # just before this stage is destroyed; without it, first
    best_effort: true       # a failure warns and the teardown goes on
    action:
      ansible:
        playbook: ansible/harvester-unimport.yml
        inventory: ${{ components.rancher.outputs.inventory_yaml }}
```

A step whose references can no longer be resolved (the thing it would act on
is gone) is skipped. Use `best_effort` for clean-up in something else, such
as dropping a cluster from Rancher, that should not block the teardown.

## What `suse-demo outputs` shows

```yaml
show:
  Page: ${{ stages.server.outputs.url }}
  Admin credentials: { file: rancher-credentials.txt }   # a file in the work folder

hosts:
  server: ${{ stages.server.outputs.inventory_yaml }}
  clients: ${{ stages.clients.outputs.clients }}         # or a map keyed by host name
```

`show:` lines are printed in order; a line whose reference has no value yet is
left out. `hosts:` builds the host table from inventories or from maps keyed
by host name, reading `ansible_host`, `public_ip`, `private_ip`, `fqdn` and
`ansible_user` (or `ssh_user`).

## AWS permissions and quotas

List the AWS actions OpenTofu needs to create, update and destroy the
component's resources, by service:

```yaml
permissions:
  ec2: [RunInstances, TerminateInstances, DescribeInstances, CreateTags, ...]
  ssm: [GetParametersByPath]
```

`validate` and `up` check them against the caller's IAM policies, and
`suse-demo permissions --policy` turns them into a policy. To build the list:

1. Start from a bundled component with similar resources.
2. Deploy and tear down a test environment with `suse-demo up` and `suse-demo down`.
3. Run `suse-demo component check-permissions -e ENV webserver`. It reads the calls
   each stage made from CloudTrail and prints, ready to paste, any the list
   is missing.

CloudTrail does not record everything a deploy needs: `iam:PassRole` and the
tagging actions used when a resource is created (`ec2:CreateTags` and the
like) never show up, so add them by hand. See the README's
[AWS permissions](../README.md#aws-permissions) section.

`quotas:` declares what one deployment uses of the regional limits `validate`
checks: `vpcs` and `eips` (Elastic IPs). An instance's ordinary public IP is
not an Elastic IP.

## When a stage runs again

`up` skips a stage that has already run and whose inputs and code are the
same. A stage's hash covers:

- its resolved action (every reference already filled in), so an input or an
  upstream output that changes re-runs it, and then whatever uses its outputs;
- for `terraform`, the module folder and the image catalog, plus the
  component's `terraform_vars`;
- for `ansible`, what the playbook uses, and `requirements.yml` (below);
- for `script`, the script's folder and every input, since `SUSE_DEMO_INPUTS`
  carries them all.

A playbook stage reads its playbook to find what it uses:

- the playbook, and the playbooks, task files and vars files it imports or
  includes, followed in turn;
- each role it names, in `roles:`, `include_role`, `import_role` or a role's
  `meta/main.yml` dependencies, as the role's whole folder, and the roles
  that role names;
- files named in `template`, `copy` and `lookup('file', ...)`;
- the folders Ansible reads by itself beside a playbook: `group_vars`,
  `host_vars`, `library`, `module_utils`, `files`, `templates`, `collections`
  and any `*_plugins`.

So editing one role re-runs only the stages whose playbooks use it, and
editing a teardown playbook re-runs nothing on `up`.

Name roles and files literally. When a role name or a path outside a role is
templated (`"{{ which }}"`), or names something that is not there, the stage
cannot tell what it uses and hashes the playbook's whole folder instead, as
`suse-demo component validate` points out. That is safe, only slower: a
change anywhere in the folder re-runs it. Inside a role, a templated path
such as `"{{ ansible_os_family }}.yml"` is fine, because the role's folder
is hashed whole. A file read through a variable (`lookup('file', some_var)`)
is not followed; keep those for generated files in `demo_work_dir`.

## Trying it out

Use the folder from an environment file with `path:`, which reads it live on
every run (a relative path is relative to the environment file):

```yaml
name: webex
aws: { region: us-east-2, keypair: my-key, private_key: ~/.ssh/my-key.pem }
state: { backend: local }
network: { domain: webex.demo, admin_cidrs: [203.0.113.4/32] }
components:
  networking: {}
  webserver:
    source: path:../examples/components/webserver
    title: Worked example
```

Then, from the quickest check to a real deploy:

```
suse-demo component validate examples/components/webserver   # the folder on its own
suse-demo trust -e webex                       # approve it to run on this machine
suse-demo validate -e webex --offline          # with the environment: inputs, references, graph
suse-demo plan -e webex --graph                # which stage waits for which
suse-demo up -e webex --until webserver.server # just the instance, and what it needs
suse-demo up -e webex
suse-demo outputs -e webex
suse-demo down -e webex
suse-demo component check-permissions -e webex webserver
suse-demo sweep -e webex                       # anything left tagged demo:env=webex
```

`suse-demo component validate` checks what one folder can show: the schema, each
`after:` against real stages, and that every module, playbook and script
exists. It also names any playbook hashed by its whole folder. `validate` with an environment adds the inputs, every reference and
the graph across components.

When a stage fails, its log is in `.build/<env>/logs/<component>.<stage>.log`,
and `-v` streams tofu and Ansible output as it runs. Fix the cause and run
`up` again; it resumes at the failed stage.

## Versions and publishing

- `version` is recorded in `env.lock` and matched against an environment's
  `version:` constraint (`~> 1.2`, `>= 1.2, < 2`). Raise it whenever you
  publish a change.
- `requires_tool` says which versions of `suse-demo` the component works with;
  raise it when you use a feature a newer tool added.
- `suse-demo component pack FOLDER` writes `<name>-<version>.tar.gz`, the same
  bytes for the same files, and prints the `sha256` an environment needs to
  download it. A git repository works as a source as well:
  `git::https://github.com/<org>/<repo>//webserver?ref=v0.1.0`.
- Every external component must be approved with `suse-demo trust` before it runs
  on a machine, and again whenever its content changes.

The README's [External components](../README.md#external-components) section
covers the source forms, `env.lock` and `suse-demo update`.

## Checklist

- [ ] `name` matches the key environments will use; `version` raised.
- [ ] Every input has a `description`, and a `default` or `optional` unless
      it truly has to be chosen.
- [ ] Modules copy `environment.tf` with this component's tag; account-wide
      names start with `env_name`.
- [ ] Secret outputs are `sensitive`; secrets never go in `args:`.
- [ ] Machines a playbook configures are in an `inventory_yaml` output, and
      in `hosts:`.
- [ ] Playbooks wait for SSH, and are idempotent.
- [ ] Anything that must be ready before `up` ends has a `retry:` check.
- [ ] Anything not undone by `tofu destroy` has a `destroy:` step.
- [ ] `permissions:` confirmed with `check-permissions` after a deploy and a
      teardown; `quotas:` declared.
- [ ] `suse-demo component validate` passes, and `suse-demo sweep` finds nothing after
      `down`.
