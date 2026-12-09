# 0006. Liz is installed with helm, not Rancher's catalog

Status: accepted. Applies to `components/liz` (`ansible/liz.yml`).

## Context

Liz, the SUSE AI Assistant, is two charts: `rancher-ai-agent` (the backend)
and the `rancher-ai-ui` extension (the chat panel in Rancher's UI). Both go on
the Rancher server's own cluster.

Every published agent chart declares `catalog.cattle.io/rancher-version:
'< 2.14'` and `kube-version: '< 1.35'`, so Rancher's app catalog refuses it on
a newer Rancher. The annotations are stale: the agent runs fine there.

The LLM settings can also be set in Rancher's UI (Global Settings, AI
Assistant), but they live in the chart's `llm-config` ConfigMap and
`llm-secret`, so a reinstall or upgrade of the chart blanks settings made in
the UI.

## Decision

Install both with `helm`, which does not read the catalog annotations, and
pass the LLM settings (model, region, Bedrock token) as chart values.

## Consequences

- A reinstall or upgrade keeps the model and credentials, because they come
  from the component's inputs and secrets each time.
- Anything else that upgrades the release (a `helm upgrade` by hand, or the
  Rancher UI) without those values blanks them; run `suse-demo up` again to
  restore them.
- Not every Bedrock model works with the agent; see the Liz section of the
  README.
