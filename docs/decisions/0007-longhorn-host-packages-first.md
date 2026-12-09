# 0007. Longhorn's host packages go in before the clusters exist

Status: accepted. Applies to `components/rancher` (the `rancher-downstream`
role's `tasks/storage.yml`).

## Context

Longhorn (SUSE Storage) needs `open-iscsi` and its daemon on every node. The
chart cannot supply them: they have to exist in the host's mount namespace,
not in a container. Without them `longhorn-manager` crashloops on every node
with

```
failed to check environment, please make sure you have iscsiadm/open-iscsi
installed on the host: nsenter: failed to execute iscsiadm: No such file or directory
```

and every PVC stays Pending, because no storage class is ever created. It
reads as a Longhorn problem and is a missing package.

SL Micro ships without `open-iscsi` and has a read-only `/usr`, so `zypper
install` cannot fix a running node: the package goes into a new snapshot with
`transactional-update` and the node has to reboot into it.

## Decision

The downstream role installs `open-iscsi` and `nfs-client` (for RWX volumes)
and starts `iscsid` on every downstream node, before any cluster is created.
At that point the nodes are empty, so the reboot costs nothing; after the
clusters exist it would mean rebooting live etcd members.

It does so on every node, not only those of clusters with `storage:
longhorn`, so Longhorn can also be added to a cluster later from Rancher's
chart catalog. `downstream_install_storage_prereqs: false` turns it off for
an environment that will never want Longhorn.

## Consequences

- The daemon has to be running, not just installed: Longhorn checks for it.
- With the prerequisites turned off, adding Longhorn to an existing cluster
  needs the same packages first, with a reboot per SL Micro node.
