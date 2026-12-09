MLM Clients
===========

Registers Terraform-provisioned clients with a SUSE Multi-Linux Manager server.

Registration is **pushed from the server**: `system.bootstrapWithPrivateSshKey`
SSHes to each client, installs the Salt bundle from the bootstrap repository,
and registers it against the base channel carried by its activation key.
Nothing runs on the clients, which is what lets this be a separate step run
once the channel sync has finished, rather than something wired into instance
creation where it would race the sync by several hours.

The role therefore targets the **MLM server**, not the clients.

Order of operations
-------------------

1. **Log in** to the API and hold the session cookie.
2. **Check a product has finished syncing, then build the bootstrap
   repositories.** Clients cannot register without one. Readiness is tested with
   `mgr-create-bootstrap-repo -l`, which lists only distributions whose products
   are synced — it filters against the database, not the disk, which matters
   because `pub/repositories` does not exist at all until the first repository is
   generated. Generation itself only runs on a daily schedule, so the role runs
   `--auto` rather than waiting for it.
3. **Create one activation key per image** — not per client. The key carries the
   base channel, so every client built from the same image shares one.
4. **Skip clients that are already registered**, via `system.getId`.
5. **Bootstrap the rest.**
6. **Reboot transactional clients**, so the staged Salt bundle actually starts.
7. **Set the `instance_id` grain and restart the minion**, working around a
   susemanager bug — see *PAYG clients rejected as BYOS* below.
8. **Wait for each client to appear as a system.** The bootstrap call returning
   success only means the server finished its side; checking in is the only
   evidence that registration worked.

Steps 3–8 are idempotent, so the role is safe to re-run — which matters, because
the first attempt often lands before the sync has finished.

Requirements
------------

- The `mlm-server` role has run, and its channel sync has completed.
- `mlm-bootstrap-key`, written by the register stage from the MLM server's
  Terraform output into its working directory (`demo_work_dir`).
- `mlm-credentials.txt` in the same directory, written by the `mlm-server`
  role.
- Clients reachable from the server by FQDN, with the registration public key in
  the default user's `authorized_keys` (both handled by the client Terraform).
- The client and server security groups allowing traffic between each other —
  the server needs SSH to the clients for the push, and the clients need 4505
  and 4506 back to the server for the Salt minion connections.
- **Outbound internet on the clients**, for PAYG images. See below.

Both paths are built from `demo_work_dir`, which suse-demo passes as an
absolute path; without it they fall back to the playbook's directory.
`mlm_clients` reaches the role as an inventory variable, from the clients'
`inventory_yaml` Terraform output passed as a second `-i`.

Role Variables
--------------

| Variable | Default | Description |
| --- | --- | --- |
| `mlm_clients` | *required* | The clients' Terraform output, keyed by hostname |
| `mlm_bootstrap_key_path` | `<demo_work_dir>/mlm-bootstrap-key` | Key the server uses to reach clients |
| `mlm_bootstrap_key_passphrase` | `""` | Passphrase for that key |
| `mlm_credentials_file` | `<demo_work_dir>/mlm-credentials.txt` | Where the admin password was written |
| `mlm_admin_login` | `admin` | MLM administrator login |
| `mlm_client_ssh_port` | `22` | SSH port on the clients |
| `mlm_client_salt_ssh` | `false` | `true` keeps clients agentless over Salt SSH |
| `mlm_activation_key_entitlements` | `[]` | Add-on entitlements for created keys |
| `mlm_activation_key_description` | `Created by the mlm-clients role` | Description recorded on created keys |
| `mlm_activation_key_include_recommended` | `true` | Attach recommended child channels to each key |
| `mlm_wait_for_bootstrap_repo` | `true` | Gate on a synced product before registering |
| `mlm_bootstrap_repo_retries` / `_delay` | `5` / `60` | How long to wait for one |
| `mlm_create_bootstrap_repos` | `true` | Run `mgr-create-bootstrap-repo --auto` |
| `mlm_bootstrap_timeout` | `900` | Seconds per bootstrap call |
| `mlm_reboot_transactional` | `true` | Reboot clients flagged `transactional` |
| `mlm_jump_user` / `mlm_jump_key` | `ec2-user` / `~/.ssh/my-key-pair.pem` | The MLM server as jump host for that reboot |
| `mlm_set_instance_id_grain` | `true` | Work around the `public_cloud` grain bug |
| `mlm_wait_for_checkin` | `true` | Verify clients actually register |
| `mlm_checkin_retries` / `_delay` | `30` / `20` | How long to wait for check-in |
| `mlm_api_validate_certs` | `true` | Validate the server certificate |

Base channels
-------------

There is no channel map to configure here. Each client arrives carrying its own
`base_channel`, set per architecture beside its image under
`mlm_base_channels` in the shared catalog, `catalog/images.tfvars.json`:

    "sl-micro-6.1": {
      "mlm_base_channels": {
        "x86_64": "sl-micro-6.1-pool-x86_64",
        "arm64": "sl-micro-6.1-pool-aarch64"
      },
      ...
    }

The role derives the image-to-channel map from the clients it was given, so
clients sharing an image collapse onto one activation key, and images in the
catalog but never instantiated are never looked at — an unfilled `base_channel`
on an unused image costs nothing.

Labels are architecture-specific, and SUSE spells arm64 `aarch64`. Get them from
the server with `mgrctl exec -- mgr-sync list channels`. An image in use whose
`base_channel` is still empty fails the run by name, before any key is created
or any client touched.

Activation key naming
---------------------

Keys are named after the image build, `<image>-<arch>` with dots dropped
(`activation_key` in the Terraform output), so x86_64 and arm64 clients of the
same image get separate keys with their own base channels. The server prefixes
them with the organization ID — `sl-micro-61-x86_64` becomes
`1-sl-micro-61-x86_64`, and the prefix is
not knowable in advance. The role compares and looks up on the suffix rather
than reconstructing the full name, so it works in any organization and never
double-creates.

Recommended child channels
--------------------------

`activationkey.create` takes only a base channel. The WebUI's *include
recommended channels* toggle is not a flag on that call — the UI resolves the
recommended set itself and posts the child channels separately — so the role
does the same, with `activationkey.addChildChannels`.

The set comes from `sync.content.listProducts`. Every channel belonging to a
recommended extension carries `parent` set to the base channel it hangs off, so
the channels for a key can be selected by parent without first locating the
product they belong to. Two filters then apply:

- `optional` is rejected, matching the mandatory-only rule used when enabling
  channels in the `mlm-server` role.
- `status` must be `INSTALLED`, meaning the channel exists on this server.
  `addChildChannels` rejects the entire call if any label is unknown, so an
  unfiltered list would fail the run whenever a channel is enabled but has not
  finished syncing.

The consequence of skipping this is quiet rather than loud: clients register
fine against the bare base channel, but have no client tools channel, so
`venv-salt-minion` never receives updates. Disable with
`mlm_activation_key_include_recommended: false`.

Usage
-----

    suse-demo up -e <env> mlm   # runs the register stage, after the clients stage

The clients' inventory is rendered from the clients stage's Terraform output, so fields added to `outputs.tf` (`instance_id`,
`transactional`, `base_channel`) only reach the role after the state is
refreshed. A stale output silently skips the features that depend on them.

When no distribution is ready
-----------------------------

`mgr-create-bootstrap-repo -l` lists a distribution only when *every* product
behind it is present — an OS product plus its client tools product. If the role
stops here, re-run the listing with `--force`, which relaxes that to "any of
them":

    mgrctl exec -- mgr-create-bootstrap-repo -l --force

Anything appearing only with `--force` has its OS product synced and is missing
the companion. To name it:

    mgrctl exec -i -- spacewalk-sql --select-mode - <<'SQL'
    SELECT sp.product_id, sp.friendly_name,
           COUNT(c.label) AS channels_added,
           COUNT(ct.mandatory) AS channels_required
      FROM suseProducts sp
      JOIN suseChannelTemplate ct ON ct.product_id = sp.id
      LEFT JOIN rhnChannel c ON ct.channel_label = c.label
     WHERE ct.mandatory = 'Y'
     GROUP BY sp.product_id, sp.friendly_name
    HAVING COUNT(c.label) < COUNT(ct.mandatory);
    SQL

Client tools ship as a *recommended extension*, so `mlm_include_recommended` in
the `mlm-server` role (default true) normally pulls them in. Don't reach for
`--force` to get past this: it builds a bootstrap repository without the
packages clients need, so registration fails later and less clearly.

PAYG clients rejected as BYOS
-----------------------------

If registration fails with this in `/var/log/rhn/rhn_web_ui.log`:

> Registration of '&lt;host&gt;' on SUSE Multi-Linux Manager Server rejected.
> To manage BYOS clients you have to configure SCC Credentials at
> Admin => Setup Wizard => Organization Credentials. If the instance being
> onboarded is PAYG, ensure the `python-instance-billing-flavor-check`
> package is installed and try again.

**The advice in that message is usually wrong.** At least four unrelated causes
produce it, and in most of them the package is installed and working. The check
only runs at all under one specific condition, from
`RegisterMinionEventMessageAction`:

```java
if (cloudPaygManager.isPaygInstance() && !cloudPaygManager.hasSCCCredentials()) {
```

— a **PAYG server with no SCC credentials**. Set `mlm_scc_username` /
`mlm_scc_password` in the `mlm-server` role and the whole path is skipped for
every client. That is the blunt fix if you don't need a pure-PAYG demo.

Otherwise, work through the causes in order. They are distinguishable, and the
error text does not distinguish them.

**1. The client has no outbound internet.** `instance-flavor-check` determines
flavour by querying SUSE's cloud RMT servers, whose IPs `cloud-regionsrv-client`
writes into `/etc/hosts` at registration. Without egress the instance never
registers, so there is nothing to query. Note an internet gateway alone is not
enough — an IGW only routes for instances that have a public IP, so a private
client needs either a public IP or a NAT gateway.

    # on the client
    sudo registercloudguest --force-new    # "None of the region servers responded" == no egress
    grep susecloud.net /etc/hosts

**2. cloud-init is wiping those entries.** `manage_etc_hosts: true` is
`PER_ALWAYS`, so it re-renders `/etc/hosts` from the distro template on *every*
boot, discarding the `susecloud.net` lines. Registration then works on first
boot and breaks on the next reboot — including the reboot this role performs.
Leave it out of the client cloud-init; the private Route53 zone already handles
name resolution.

**3. The check ran and genuinely says BYOS.** Exit codes matter here:

    sudo instance-flavor-check; echo "exit=$?"

`10` is PAYG, `11` is BYOS, and **`12` means "unknown"** — the tool prints
`BYOS` as a safe default when it cannot determine the flavour, so `BYOS` on its
own tells you nothing. Only `11` is a real BYOS verdict.

**4. The `instance_id` grain is missing** — the current default on Salt 3006,
and what the role works around. `sumautil.instance_flavor` short-circuits before
ever running the tool:

```python
if "instance_id" not in __grains__:
    return "This minion does not run in a public cloud."
```

That grain comes from susemanager's `public_cloud.py` grain module, which
crashes on load:

    [ERROR] Exception raised when processing __virtual__ function for
    salt.loaded.ext.grains.public_cloud. Module will not be loaded:
    Cannot run the event loop while another loop is running

`__virtual__()` calls `salt.utils.http.query()`, which drives a tornado IOLoop,
and that raises when a loop is already running during grain loading. The module
never loads, so **PAYG client registration to a PAYG server is impossible
without SCC credentials** on this Salt version, regardless of the client being
genuinely PAYG. Worth reporting upstream.

The role repairs it: Terraform already knows each instance ID, so it carries
`instance_id` through the `clients` output, sets the grain with
`grains.setval`, and restarts the minion — registration only fires on a minion
start event, so the grain alone changes nothing. Disable with
`mlm_set_instance_id_grain: false`.

Confirming which one you have:

    mgrctl exec -- salt <fqdn> grains.get instance_id      # empty  => cause 4
    mgrctl exec -- salt <fqdn> sumautil.instance_flavor    # "not in a public cloud" => cause 4
    mgrctl exec -- grep -i <hostname> /var/log/rhn/rhn_web_ui.log

Note `mgrctl exec` re-parses its arguments through a shell, so `|` in a regex
becomes a pipe and `bash -c "..."` loses everything after the first word. Use
single-pattern greps, or `mgrctl cp server:<path> <local>` and work locally.

A note on timing
----------------

`system.bootstrapWithPrivateSshKey` is **synchronous** and throws on failure, so
a success means the server finished installing and configuring the minion. It
does *not* mean the client has registered — the minion still has to start,
connect back, and be onboarded, which is why the role waits on `system.getId`
rather than trusting the bootstrap result.

Transactional clients (SL Micro) stage `venv-salt-minion` into a new snapshot
and only run it after a reboot, so onboarding cannot begin until they restart.
The role reboots them; MLM would schedule that itself, but only once the minion
has checked in, which is exactly what the reboot enables.

On a re-run against a client that was bootstrapped but never registered, the
bootstrap call returns *"A salt key for this host seems to already exist"*. That
is a refusal to redo work, not a failure — the role only treats a bootstrap
error as fatal when the client also failed to check in.

License
-------

MIT-0
