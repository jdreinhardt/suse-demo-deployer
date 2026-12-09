# 0001. MLM needs SCC credentials on PAYG too

Status: accepted. Applies to `components/mlm` (the `scc_username` and
`scc_password` secrets; `mlm_scc_*` in the `mlm-server` role).

## Context

A pay-as-you-go MLM server is entitled through the cloud: it mirrors SUSE
products through the region's update infrastructure with no SUSE Customer
Center account. That suggests a PAYG demo needs no SCC credentials at all.

The cloud entitlement covers "all versions of the same product family and
architecture as the one installed in the PAYG instance" (MLM documentation,
connect-payg.html). Two things fall outside it:

- **Client tools**, which every client needs to bootstrap. The documentation
  says a basic SCC account is required for the client tools "regardless of
  PAYG".
- **Anything for another architecture.** Mirroring aarch64 content onto an
  x86_64 server fails in reposync with "Repository type can't be determined":
  the cloud RMT answers the unentitled path with something that is not a
  repository.

## Decision

The `mlm` component requires `scc_username` and `scc_password` (SCC
organization, or mirroring, credentials) and adds them to MLM during setup.
A basic, free account is enough: client OS content comes from public mirrors.

The PAYG connection stays on as well (`mlm_payg_trigger`), because SUSE
products still mirror through the cloud entitlement, which a basic SCC
account does not cover.

## Consequences

- Every environment with `mlm` needs the two secrets, even on PAYG.
- `mgradm install` does not add them, even if passed: it uses SCC credentials
  only to authenticate against registry.suse.com. The role adds them through
  the API after the install.
