# 0008. A TTL teardown runs in CodeBuild, with pieces per environment

Status: accepted. Applies to `teardown: aws` TTLs (`src/suse_demo/ttl_aws.py`).

## Context

An environment with a TTL must be destroyed when it expires, even if nobody
is at a laptop: the case it is for is a demo left running after an event.
Something in AWS has to run `suse-demo down` at a set time. It has to run
OpenTofu and Python for as long as the slowest teardown takes (EKS and
Harvester take longest), with the components that deployed the environment.

The options were:

- **Lambda.** Its 15-minute limit is shorter than some teardowns, and the
  tool, OpenTofu and providers would have to be packed into a layer or image.
- **ECS on Fargate.** It runs long enough, but needs a VPC with egress, an
  image to build and keep, and a cluster.
- **CodeBuild.** It runs a standard Linux image with Python for up to 36
  hours, needs no VPC, and the build's commands can live in the project.
  EventBridge Scheduler can start a build directly, at a set time, and
  delete its schedule after it has fired.
- **A cron job on someone's machine.** That is `teardown: local` and `ttl
  down`, for whoever wants it; it is not fire and forget.

The first design shared one set of pieces per account and region, created
once by a `ttl install`: one teardown role, one project, one scheduler role.
The shared teardown role needed one policy covering every scheduled
environment, rewritten by each one that applied a TTL. Two people applying
at once could drop each other's statements, and IAM caps a role's inline
policies at 10,240 characters, while the full example environment alone
needs about 5,400.

## Decision

The teardown runs in CodeBuild, started by a one-off EventBridge schedule at
the expiry. Every piece belongs to one environment, is named after it
(`<env>-ttl-teardown`, `<env>-ttl-scheduler`, the project and schedule
`<env>-ttl`) and is tagged `demo:env`. `up` creates or updates them, and there
is no `ttl install`.

## Consequences

- Each teardown role holds only its own environment's permissions, and no
  apply touches another environment's.
- The roles are named `<env>-*`, the rule the components' roles already
  follow, so an environment's deployer can usually create them without new
  IAM rights beyond the CodeBuild and Scheduler ones.
- A build cannot delete the role it runs as. After a teardown in AWS the two
  roles, the project and the snapshot in the bucket remain, at no cost, and
  `ttl show`, `status`, `list` and `validate` say so until `suse-demo down`
  removes them (`sweep` removes the roles and the project). Do not try to
  have the build delete its own role at the end: once its policy is gone the
  delete is refused, and whether it gets through depends on how quickly IAM
  applies the change.
- Schedules cannot be tagged, so `sweep` looks the schedule up by name.
- The build installs the tool from the snapshot's wheel with pip, and
  OpenTofu and its providers from the internet, each time: a few minutes per
  teardown, against keeping an image up to date.
