# 0010. TTL notifications go to a webhook, through EventBridge

Status: accepted. Applies to `ttl.notify` (`src/suse_demo/ttl_notify.py`).

## Context

A TTL tears an environment down while nobody is at a laptop. Whoever owns it
should hear beforehand, in time to extend it, and afterwards, especially when
the teardown failed and the environment is still costing money. The tool
cannot send these itself: at the warning's time nothing of it runs, and the
teardown runs in a CodeBuild build. So something in AWS sends them, and the
setting needs `teardown: aws` (and so the s3 state backend).

The options were:

- **SNS, with email.** Built for this and nearly free, but each address has
  to confirm its subscription before anything arrives. With a topic per
  environment, that is a confirmation email for every new environment, and
  again after each full `down`. A shared topic avoids it but is a piece no
  environment owns, which `down` and `sweep` cannot clean up.
- **A webhook, called by the build and the schedule directly.** Neither can
  make an HTTP call: Scheduler's targets are AWS APIs, and the build would
  need the URL, which is a secret, in its environment.
- **A webhook through an EventBridge API destination.** A rule on the default
  bus passes the tool's events to an API destination, which posts them to the
  URL, shaped for the service by an input transformer. Scheduler can put the
  warning on the bus, and the build can put its outcome there with one call.
  Slack, Discord, ntfy and anything that takes JSON work with no confirmation
  step.

## Decision

`ttl.notify` names the webhook's URL as a secret reference (`env:`,
`op://` or `file:`), never the URL. At `up` the tool reads it and creates,
per environment and named `<env>-ttl-notify`, the API destination holding the
URL, the connection every API destination needs (its header is a
placeholder: a webhook's secret is its URL), the rule, and a role the rule
calls the destination as. A one-off schedule, `<env>-ttl-warn`, puts the
warning on the bus `ttl.warn` before the expiry. The teardown build puts
"retrying", "destroyed", "failed", "refused" or "gave up" there. The format
(the body's shape) is told from the URL, or set with `format:`.

The webhook's pieces follow the file on every `up`: a new URL updates the
destination, and removing `notify` removes them. The TTL record says whether
they exist, so `ttl clear` and `down` remove them, and `permissions` lists
what that needs, even once the file no longer asks for them.

## Consequences

- No confirmation, so a webhook works from the first `up`; `suse-demo ttl
  ping` sends a test through the same path.
- The URL is stored in EventBridge's API destination, readable by anyone in
  the account who may describe it. It is never written to `.build/`, the
  snapshot or a log.
- EventBridge keeps each connection's credentials in Secrets Manager, about
  $0.40 a month, prorated, while the environment exists.
- A webhook that refuses a message (a 4xx) is not retried; EventBridge's
  `FailedInvocations` metric for the rule shows it.
- Connections and API destinations cannot be tagged, so `sweep` finds them,
  like the schedules, by name.
- Email would need SNS, or a webhook service that sends email; neither is
  built in.
