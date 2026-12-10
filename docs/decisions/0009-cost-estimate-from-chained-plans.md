# 0009. The cost estimate prices chained tofu plans from a bundled table

Status: accepted. Applies to `suse-demo plan` (`src/suse_demo/costs.py`,
`src/suse_demo/prices.py`, `plan` in `src/suse_demo/runner.py`).

## Context

`suse-demo plan` should say what an environment costs before it is
deployed, which is when the answer matters. Two things were in the way.

**What gets created.** Instance types, counts and disk sizes are often not
in the environment file: many default inside a component's Terraform, and
some are computed (Rancher's node count is a sum over its `clusters` map).
`plan` used to skip every stage whose inputs came from a component that was
not deployed, so on a new environment only `networking` was planned.

**Prices.** AWS publishes on-demand prices as public files, but EC2's for
one region is about 300 MB. The Price List query API needs credentials and
a call per item.

The options for what gets created were:

- **A `costs:` block in each component.yaml.** Fast, but the reference
  language only reads values: it cannot sum over a map or apply Terraform's
  defaults, so each component would repeat its Terraform's defaults, and
  the two would drift.
- **Only what `plan` could already plan.** Accurate, and nearly empty for a
  new environment.
- **Chained plans.** Plan the stages in order, and hand each stage that is
  not deployed on to the next as its planned outputs, with a stand-in for
  what only the apply knows.

## Decision

Chained plans, priced by rules per resource type, from a price table that
ships with the tool.

- A stage that is not deployed hands its plan's outputs on, with
  `(known after apply)` for unknown parts. A plan made against those that
  fails is reported as not planned, not as a failure.
- The estimate reads `tofu show -json` of each plan. Instances are priced
  for their AMI's usage operation, which is the price list's operation code.
- `catalog/prices.json` holds us-east-1 only: every instance type and EBS
  type (so other sizes and families need no update) and the services the
  rules use. `suse-demo prices update` refreshes it into the cache. Which
  AWS files it reads follows from the resource types to price, found in the
  components' Terraform, an environment's state, or `--include`.

Checked on the bundled components in a real account before building it:
every Terraform stage planned against stand-ins, about 3 seconds each.

## Consequences

- A new environment is planned whole, so `plan` also shows every stage's
  changes before the first `up`, not only `networking`'s.
- The plan logs show `(known after apply)` as a literal value where a real
  one is not known yet; `plan` says which stages were planned that way.
- A module that validates or parses an upstream id cannot be planned before
  that upstream is deployed. It is listed, and left out of the totals.
- A new billable resource type needs a rule in `costs.py`; until then it is
  listed as not priced. Free types go in `FREE`.
- Prices are us-east-1's, and charges by use and Marketplace fees are left
  out. The estimate says all three, and calls itself an estimate.
- The bundled table ages: refresh it with
  `suse-demo prices update -o catalog/prices.json` before a release.
