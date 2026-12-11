# Decisions

Why things are the way they are, where the reason is not visible in the code
and the obvious change would break something. Each record is short: what was
decided, what it was up against, and what follows from it. The code keeps a
few lines at the spot it applies and points here.

| # | Decision | Where |
|---|---|---|
| [0001](0001-mlm-scc-credentials-on-payg.md) | MLM needs SCC credentials on PAYG too | `mlm` |
| [0002](0002-nat-gateway-is-load-bearing.md) | The NAT gateway stays: clients need egress at first boot | `networking` |
| [0003](0003-rancher-prime-chart-and-registry.md) | Rancher Prime, from the Prime chart and registry | `rancher` |
| [0004](0004-rancher-server-url-is-a-hostname.md) | Rancher is reached at a hostname, private by default | `rancher` |
| [0005](0005-harvester-vip-controller-role.md) | A small instance role for Harvester's VIP controller | `harvester` |
| [0006](0006-liz-installed-with-helm.md) | Liz is installed with helm, not Rancher's catalog | `liz` |
| [0007](0007-longhorn-host-packages-first.md) | Longhorn's host packages go in before the clusters exist | `rancher` |
| [0008](0008-ttl-teardown-in-codebuild.md) | A TTL teardown runs in CodeBuild, with pieces per environment | `ttl` |
| [0009](0009-cost-estimate-from-chained-plans.md) | The cost estimate prices chained tofu plans from a bundled table | `plan` |
| [0010](0010-ttl-webhook-through-eventbridge.md) | TTL notifications go to a webhook, through EventBridge | `ttl` |

A new record takes the next number, and the same headings: Context,
Decision, Consequences. Records are not rewritten when a decision changes; a
new one says what replaced it, and the old one's status says so.
