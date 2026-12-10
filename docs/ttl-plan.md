# Plan: environments that tear themselves down (TTL)

Status: steps 1 to 3 of the [order of work](#order-of-work) are built: the
TTL as data, snapshots and `ttl teardown`, and the AWS side. Step 4, the
docs and the live test, is next; nothing has yet run in a real account. When it is built, the design below moves into
[DESIGN.md](DESIGN.md) and the usage into the [README](../README.md), and
this file goes.

## Goal

An environment can be given a lifetime. When it runs out, the environment is
destroyed, even if nobody is at a laptop: the case this is for is a demo left
running after an event. An environment without a TTL runs until someone runs
`down`, as today.

The teardown runs in AWS, from a one-off EventBridge schedule that starts a
CodeBuild build running `suse-demo down`. Where that cannot work (state on a
laptop) the TTL is recorded and shown, and `suse-demo ttl down` destroys what
has expired.

## What the user sees

### The environment file

```yaml
ttl: 8h                      # destroyed 8 hours after the first up starts

ttl:                         # the long form
  after: 2d
  teardown: local            # aws (the default with the s3 backend) or local
```

- `after` is a duration: `30m`, `8h`, `2d`, `1d12h`. `parse_duration` gains
  days.
- `teardown` says who destroys it. With `state.backend: s3` it defaults to
  `aws`; with `local` it defaults to `local`, and `aws` is a validation error,
  since a build in AWS cannot read state on a laptop.
- No `ttl:` means no lifetime.

### When the TTL is applied

The TTL is applied once, by the `up` that finds no expiry recorded for the
environment:

- **The first deploy.** The expiry is the start of that `up` plus `after`. For
  `aws` teardown the schedule is created before any stage runs, so a deploy
  that fails halfway is still torn down.
- **Added later.** Add `ttl:` to the file and run `up`. With no expiry
  recorded, it is applied, counting from that `up`. Every stage is already
  done, so nothing else runs.

After that, the file's `ttl:` is not applied again. If it changes, or is
removed, `up` and `validate` warn that the file no longer matches the
recorded expiry and name `ttl extend` and `ttl clear`. A safety net should not
change, or disappear, through an edit someone did not connect with it.

`ttl clear` records that the TTL was cleared, so the next `up` does not put it
back while the file still says `ttl:`. Once an `up` sees the file without
`ttl:`, the cleared record goes, so adding `ttl:` back later applies it again;
without that, nothing short of a full `down` could give the environment a TTL
again. A full `down` removes the record too, so the next deploy is a first
deploy again.

The record is `ttl.json` beside the status (`<env>/_demo/ttl.json` in the
bucket, or `.build/<env>/ttl.json`), not part of `status.json`: a run rewrites
the status whole each time a stage moves, which would undo a `ttl extend` made
while it runs. `migrate-state` carries it over, and makes `aws` teardown
`local` when the state moves to a laptop.

To end an environment sooner, run `down`. There is no command to shorten a TTL.

### Commands

| Command | What it does |
|---|---|
| `suse-demo ttl show [-e ENV]` | The expiry, the time left and who tears it down; every environment in `envs/` without `-e`. Also the last teardown's result and where its log is. |
| `suse-demo ttl extend -e ENV DURATION` | Moves the expiry later by DURATION, and the schedule with it. |
| `suse-demo ttl clear -e ENV` | Removes the expiry and deletes the schedule. |
| `suse-demo ttl down [-e ENV] [--yes]` | Runs `down` for each expired environment in `envs/`, or for ENV if it has expired. For `local` teardown, or for anyone who wants to script it. |

There is no `ttl install`: every AWS piece belongs to one environment, and
`up` creates it (see below).

`list`, `status` and the TUI show the expiry beside each environment, and an
expired environment, or a failed teardown, stands out.

## Who tears it down

### `teardown: aws`

```mermaid
flowchart LR
    Up["suse-demo up<br/>(on a laptop)"] -->|"snapshot, hashes"| S3[("state bucket<br/>env/_demo/ttl/")]
    Up -->|"one-off schedule"| Sched["EventBridge Scheduler"]
    Sched -->|"at expiry: StartBuild<br/>with the hashes"| CB["CodeBuild<br/>env-ttl"]
    CB -->|"fetch, check hashes"| S3
    CB -->|"tofu destroy"| AWS["the environment"]
    CB -->|"result, log"| S3
```

**Every piece is the environment's own** (`ttl_aws.py`), named after it and
tagged `demo:env`, so environments share nothing and `sweep` finds what is
left:

| Piece | Name | What for |
|---|---|---|
| Teardown role | `<env>-ttl-teardown` | What the build runs as. Its inline policy is what `permissions --policy` grants the environment, less the TTL's own actions, plus writing its log. |
| Scheduler role | `<env>-ttl-scheduler` | EventBridge Scheduler needs a role of its own; this one may call `codebuild:StartBuild` on that one project. |
| CodeBuild project | `<env>-ttl` | Runs the teardown. Amazon Linux 2023's standard image, no VPC, the buildspec in the project itself, logs to `<env>/_demo/ttl/logs/` in the state bucket, a 4-hour limit. |
| Schedule | `<env>-ttl`, in the `default` group | One-off, at the expiry in UTC. Its input holds the snapshot's hashes. AWS deletes it once it has fired (`ActionAfterCompletion: DELETE`). Schedules cannot be tagged, so `sweep` looks it up by name. |
| Snapshot | `<env>/_demo/ttl/snapshot/` | What the build runs, with `manifest.json` beside it. |

The plan began with one set of shared pieces per account, made by `ttl
install`. Two things ruled that out. A shared teardown role needs one policy
covering every environment, which each apply would rewrite, so two people
applying TTLs at once could drop each other's permissions. And IAM caps a
role's inline policies at 10,240 characters, while the example environment
alone needs about 5,300, so a second full environment would not fit.

**`up` creates or updates them all on every run** while the TTL is pending,
before any stage runs: the snapshot follows the components that `up`
deploys, only files whose hash changed are sent, and a schedule that went
missing comes back. Roles AWS has only just created are retried for a while,
since CodeBuild and the Scheduler refuse them for a few seconds. `ttl extend`
does the same with the deployed code; `ttl clear`, a full `down` and
`migrate-state` delete it all.

**If the caller may not create them**, `up` stops before deploying anything,
and the message names both ways on: get the actions `suse-demo permissions`
lists under "the TTL", or set `teardown: local`. It never falls back to local
teardown by itself: an environment that looks protected must be.

### What a teardown in AWS leaves behind

A build cannot delete the role it runs as, and it is simplest to leave the
other pieces with it. So after a teardown in AWS has destroyed the
environment, the two roles, the project and the files under
`<env>/_demo/ttl/` remain. They cost nothing. The TTL record is kept, marked
torn down, so that `ttl show`, `status`, `list` and `validate` say they are
there and how to remove them:

- `suse-demo down -e <env>` removes them all, and the record;
- `suse-demo sweep -e <env> --delete` removes the roles and the project;
- deploying the environment again reuses them, and its `ttl:` applies afresh.

### `teardown: local`

Nothing is created in AWS and nothing in AWS is checked. The expiry is
recorded with the environment's status, and `validate`, `ttl show`, `list`
and the TUI say that nothing destroys it automatically, and that `suse-demo
ttl down` does.

## The teardown run

### What runs is what was approved

Nothing in the build is trusted because it sits in the bucket. When the TTL
is applied, on the user's machine, after `up` has checked that every
component is trusted:

1. The tool snapshots what a teardown will run (`snapshot.py`), into
   `<env>/_demo/ttl/`:
   - **the tool itself, as a wheel** built from this install's files and
     metadata, bundled data included, whether it runs from a wheel or a
     checkout. A wheel rather than a folder, because the tool reads its
     version from its installed metadata, and components check it
     (`requires_tool`);
   - **`constraints.txt`**: the exact versions of its dependencies installed
     here, used as pip constraints, so a package another platform does not
     need is simply ignored;
   - **the environment file**;
   - **every non-bundled component** as deployed: an archive of exactly the
     files its content hash covers, so it unpacks to the content
     `env.lock` recorded, which the teardown checks. This covers `path:`
     components, which AWS cannot reach, and private git repositories, which
     would otherwise need credentials in the build;
   - **`snapshot.json`**: the environment, the tool's wheel and version, the
     Python it was built with, and each component's content hash.

   Archives are built the same way every time, so an unchanged environment
   gives the same hashes. `suse-demo ttl snapshot -e ENV -o DIR`, hidden from
   `--help`, writes one and prints its manifest.
2. The sha256 of each file goes into the schedule's input.

The build downloads the snapshot and checks each file against those hashes
before it runs anything; one mismatch stops it. That is the rule a laptop
applies, run only approved content, with the approval carried by the
schedule instead of `trust.json`. Changing the hashes needs permission to
edit schedules or start the build, and anyone with that could destroy the
environment anyway.

When the TTL is extended, or the environment is deployed again with changed
components, the snapshot and hashes are refreshed the same way.

### The build

1. Check the wheel's sha256 against the schedule's input in the buildspec
   itself, since the tool cannot vouch for itself before it runs; then
   `pip install` it with `-c constraints.txt`, and let the tool fetch its
   pinned OpenTofu as it already does, checksums checked.
2. Run `suse-demo ttl teardown --snapshot DIR` with the hashes in
   `SUSE_DEMO_TTL_MANIFEST` (or `--manifest`), an internal command hidden
   from `--help`. It:
   - checks every file against the hashes, and refuses the lot on one
     mismatch, a missing file or a path outside the snapshot;
   - unpacks each component, refusing an archive that would write outside
     its folder or does not unpack to its deployed content hash, and resolves
     the component to that folder rather than its source;
   - ignores `aws.profile`: the build's own role is the credential. It needs
     no SSH key and consults no `trust.json`;
   - checks the expiry in the TTL record, before taking the run lock and
     again after: if it was extended or cleared meanwhile (a race with `ttl
     extend`), it stops and does nothing;
   - refuses an environment whose teardown needs secrets or runs a
     playbook (see below);
   - waits for the run lock if a run holds it, for up to 30 minutes
     (`--lock-wait`), then gives up. It never force-releases a lock;
   - runs `down` for the whole environment, with no prompt;
   - writes the outcome into the TTL record as `last_run`, with the reason
     and the log's location: on success the record is marked torn down (see
     above); a refusal, a failure or giving up on the lock is shown by `ttl
     show`, `status`, `validate` and the TUI.
3. The schedule deleted itself when it fired. The rest stays until `down`.

A failed teardown is not retried automatically: `ttl show`, `list` and the
TUI show it, and the user runs `down` or `sweep`. Whether one retry is worth
having is an open question below.

### What `teardown: aws` refuses

`validate` (and so `up`) refuses `teardown: aws` for an environment whose
teardown would need something only the user's machine has:

- **Secrets in terraform stages or teardown hooks**
  (`secrets_used_by_terraform(teardown=True)`): `env:`, `op://` and `file:`
  references cannot be resolved in the build. No bundled component has any;
  every bundled secret is used only by Ansible stages, which `down` does not
  run.
- **Teardown hooks that run Ansible or scripts over SSH**, which need the
  private key. No bundled component has teardown hooks.

The message says why, and that `teardown: local` works.

## Permissions and checks

There are two principals:

| Who | Needs | Checked by |
|---|---|---|
| Whoever runs `up` with a TTL, `extend`, `clear` or `down` | On roles `<env>-*` (the components' rule): create, tag, update the trust policy, put, list and delete inline policies, delete, pass. On project `<env>-ttl`: get, create, update, delete. On schedule `default/<env>-ttl`: get, create, update, delete. S3 under `<env>/`, as today. | `validate` and `up`, with the simulation they already run (`aws.simulate`): `permissions.needed` adds them, as "the TTL", for an environment whose `ttl:` has `teardown: aws` |
| The teardown role | What a policy written for the environment grants, and writing its log to the bucket | Nothing checks it: the tool writes it. `validate` reports a policy too long for IAM |

`validate` reports, for an environment with a TTL: who tears it down; for
`aws`, the refusals above, whether the teardown role's policy fits, and
whether the schedule is there and fires at the expiry (if not, `up` fixes
it); and the last teardown's result.

`permissions` lists the TTL actions under "the TTL", so a policy written from
it covers TTLs too. `sweep`'s policy-only actions gain deleting the schedule
and the project.

## Changes by area

- **`model.py`, `schema.py`, `envfile.py`:** the `ttl` key, both forms; days
  in `parse_duration`; the backend rule. The env file schema and its docs.
- **`ttl.py`:** the expiry record
  (`{expires, after, applied, cleared, teardown, last_run}`) and the apply
  rules. **`snapshot.py`:** snapshots and their hashes. **`ttl_aws.py`:** the
  AWS pieces, the buildspec and the schedule.
- **`operations.py`:** `up` applies a TTL that has not been applied, and
  schedules a pending `aws` one, before the first stage; `down` removes the
  record and the AWS pieces; the `ttl` operations, shared by the CLI and the
  TUI, and the build's `teardown` entry.
- **`model.py`:** resolving components from a snapshot folder.
- **`sweep.py`, `aws.py`:** deleting CodeBuild projects and schedules; finding
  the schedule by name.
- **`permissions.py`, `checks.py`:** the TTL actions and the findings above.
- **`cli.py`:** the `ttl` group. The README's command list must name it
  (`test_docs.py` checks).
- **TUI:** the expiry on the home screen and the environment screen; extend and
  clear on the environment screen. The wizard offers `ttl` in `new`.

## Tests

- **unit:** parsing both forms and days; the backend rule; the refusals; when
  `up` applies, warns or leaves alone (first deploy, added later, changed,
  removed, cleared); snapshot hashing and the mismatch check; the buildspec
  and policies as generated.
- **aws (moto):** install, re-install and update; uninstall refusing while a
  schedule exists; apply, extend and clear against Scheduler, CodeBuild, IAM
  and S3; the permission findings. moto covers Scheduler, CodeBuild and IAM;
  if a call it lacks turns up, it is stubbed as other tests here do.
- **local:** `ttl down` on toy components, expired and not; `ttl teardown`
  run in-process from a snapshot, including a tampered file and a held lock;
  `ttl show` and `list` output.
- **live** (opt-in, costs money): a toy environment with `ttl: 15m` and
  `teardown: aws`, checked to be gone, with its schedule, after about 20
  minutes.

## Order of work

Each step can be merged and used on its own.

1. **The TTL as data.** The `ttl` key, the expiry record, the apply rules,
   `ttl show`, `extend`, `clear` and `ttl down`, and the expiry in `list`,
   `status` and the TUI. Everything works with `teardown: local`; `aws` is
   accepted but `validate` says it is not built yet.
2. **Snapshots and the teardown entry.** Building, hashing and checking
   snapshots; `ttl teardown`; resolving from a snapshot. Tested locally,
   with no AWS. *Built.* `validate` does not yet apply the refusals below
   to `teardown: aws`; the teardown itself does, and step 3 adds them to
   `validate`.
3. **The AWS side.** Per environment rather than shared, with no `ttl
   install` (see [`teardown: aws`](#teardown-aws)): the roles, project and
   schedule, the snapshot upload, the permission checks, `validate`'s
   findings, and `up`, `extend`, `clear`, `down`, `migrate-state` and `sweep`
   acting on them. Tested against moto. *Built.*
4. **Docs and the live test.** README, DESIGN.md, a decision record for
   running the teardown in CodeBuild, and the live test.

## Open questions

- **One automatic retry** of a failed teardown, say 30 minutes later, or none.
  A retry helps with a lock held by a run that was finishing; it also doubles
  the cost of a teardown that fails for a reason that will not go away.
- **A warning before expiry.** Nothing tells anyone an environment is about to
  go. `ttl show` and `list` say so when asked. An SNS notification, or a
  second schedule an hour before, could come later.
- **Names across state buckets.** The pieces are named after the
  environment, as the components' IAM roles already are, so two environments
  of one name in one account collide however their state is kept. That is
  the tool's existing rule, not a new one.
- **Build time limit.** Set to 4 hours. A measured teardown of the full
  example environment, in the live test, would confirm it.
- **The build's Python.** The project asks the image for this machine's
  Python (3.11 to 3.13; the nearest otherwise), and pip installs the pinned
  dependencies' Linux wheels. The live test is the first real proof.
