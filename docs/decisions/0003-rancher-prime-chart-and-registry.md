# 0003. Rancher Prime, from the Prime chart and registry

Status: accepted. Applies to `components/rancher` (`rancher_repo_url` and
the server install in the `rancher-server` role).

## Context

The demo is of Rancher Prime, SUSE's supported build, not community Rancher.
Which one is installed is decided by two separate things, and both have to be
Prime:

- **The chart.** Prime is served from the `server-charts/prime` repository;
  its chart describes itself as "Install SUSE Rancher Prime to manage
  Kubernetes clusters across providers" and carries the `rancher-prime`
  keyword. Community Rancher is the separate `server-charts/stable` and
  `server-charts/latest` repositories.
- **The images.** The Prime chart's own default is
  `systemDefaultRegistry: registry.rancher.com`, the Prime registry, so the
  server image resolves to `registry.rancher.com/rancher/rancher:v<appVersion>`.
  Community charts leave the registry empty and fall through to Docker Hub.

## Decision

Install from the `prime` chart repository and leave the chart's registry
default alone; nothing needs to be set in values to get Prime images.

## Consequences

- No `imagePullSecrets` are needed for the server images:
  registry.rancher.com answers an anonymous bearer token from
  `scc.suse.com/api/registry/authorize` for `rancher/rancher`.
- Changing the chart repository URL to a community one silently changes the
  product being demonstrated; the images would come from Docker Hub.
- Registering the install with SUSE Customer Center is separate and optional.
