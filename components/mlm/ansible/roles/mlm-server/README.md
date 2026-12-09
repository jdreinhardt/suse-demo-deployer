MLM Server
=========

Deploys SUSE Multi-Linux Manager 5.1 on a fresh host and takes it all the way
to a usable state: base install, first user and organization, product
catalogue refresh, and an initial repository sync of the products you ask for.

The intent is that after the play finishes you can open the URL, log in, and
find the server already set up, with channel syncs running in the background.

What the role does
------------------

1. `prerequisites.yml` - patch the OS and reboot if required.
2. `volumes.yml` - hand the unmounted data (and optional DB) disks to
   `mgr-storage-server`.
3. `install.yml` - generate the admin and SSL passwords, write them to
   `mlm_credentials_file` on the controller (`.build/<env>/mlm/`), and run `mgradm install podman`
   with a 0600 config file that also carries the admin login, name, email,
   organization and time zone. The config file is removed afterwards.
4. `setup.yml` - everything that otherwise has to be clicked through in
   **Admin > Setup Wizard** after first login.

Steps 1-3 are guarded by `/var/.mlm_installed`, step 4's catalogue refresh by
`/var/.mlm_scc_refreshed`, so re-running the play is cheap.

How the setup step works
------------------------

`setup.yml` drives the JSON-over-HTTP API on the server itself
(`https://<fqdn>/rhn/manager/api`, where a namespace like `sync.content`
becomes the path `sync/content`). In order:

| Call | Purpose |
| --- | --- |
| `auth.login` | Session cookie; doubles as the readiness probe |
| `sync.content.addCredentials` | Organization (mirror) credentials - PAYG and BYOS alike |
| `sync.content.synchronizeChannelFamilies` / `Products` / `Repositories` / `Subscriptions` | The API equivalent of `mgr-sync refresh` |
| `sync.content.listProducts` | Resolve product names to channel labels |
| `sync.content.addChannels` | Enable a channel plus its mandatory parents |
| `channel.software.syncRepo` | Queue an immediate reposync in Taskomatic |

Two things worth knowing if you extend this:

- **`mgr-sync add product <name>` cannot be scripted.** It ignores any product
  given on the command line and always opens its interactive picker. Only
  `mgr-sync add channel <label>` takes arguments - and it does exactly the
  `addChannels` + `syncRepo` pair above.
- **The catalogue refresh must come first.** `addChannels` rejects the call
  with *"Product Data refresh needed"* if it has not run.

Requirements
------------

- A host built from a SUSE Multi-Linux Manager 5.x image, with `mgradm`,
  `mgrctl` and `mgr-storage-server` on the path.
- `community.general` (for `random_string`).
- One unmounted data disk, and a second one if `db_disk_enabled` is true.

Role Variables
--------------

Sizing, passed in by the setup stage from the server's Terraform outputs:

| Variable | Description |
| --- | --- |
| `data_disk_size` | Size of the data disk, with scale, e.g. `150G` |
| `db_disk_size` | Size of the database disk, e.g. `50G` |
| `db_disk_enabled` | Whether a separate database disk was provisioned |

Identity of the first user and organization, applied during `mgradm install`:

| Variable | Default |
| --- | --- |
| `mlm_admin_login` | `admin` |
| `mlm_admin_first_name` | `MLM` |
| `mlm_admin_last_name` | `Administrator` |
| `mlm_admin_email` | `admin@example.com` |
| `mlm_organization` | `SUSE Demo` |
| `mlm_email_from` | `""` (keeps the mgradm default) |
| `mlm_timezone` | `UTC` |

The admin password is generated, not configured. It is written to
`mlm_credentials_file` (`.build/<env>/mlm/mlm-credentials.txt` when run by the
demo tool) and reused on subsequent runs.

Setup and content:

| Variable | Default | Description |
| --- | --- | --- |
| `mlm_setup_enabled` | `true` | Run `setup.yml` at all |
| `mlm_scc_username` / `mlm_scc_password` | `""` | Organization credentials. Needed on PAYG too - see below |
| `mlm_products` | `[]` | Products to enable, as `{name, arch}` |
| `mlm_channels` | `[]` | Extra channel labels on top of those |
| `mlm_sync_channels` | `true` | Queue the initial reposync |
| `mlm_force_refresh` | `false` | Refresh the catalogue even if already done |
| `mlm_refresh_timeout` | `1800` | Seconds per refresh call |
| `mlm_api_validate_certs` | `true` | Validate the server certificate |

`mlm_products[].name` must match the product's `friendly_name` exactly, which
includes the architecture suffix — `SUSE Linux Micro 6.1 x86_64`, not
`SUSE Linux Micro 6.1`. To see the available names:

    mgrctl exec -- mgr-sync list products

A requested product that is missing from the catalogue, or that the server is
not entitled to, fails the play with both lists named.

Every client OS also needs its **client tools** product
-------------------------------------------------------

Syncing an OS product alone is not enough to register clients on it. A bootstrap
repository is only built once *all* the products behind it are present, and each
OS is paired with a client tools product that supplies `venv-salt-minion`.

Client tools are published as a **recommended extension**, not a mandatory
channel, so `mlm_include_recommended` (default true) pulls them in — the same
behaviour the WebUI and `mgr-sync` have by default. Set it to false and you get
a perfectly synced OS that nothing can be bootstrapped onto.

If you would rather be explicit, name the product too. It tracks the major line
(`Micro 6`), not the point release:

    mlm_products:
      - name: SUSE Linux Micro 6.1 x86_64
        arch: x86_64
      - name: SUSE Multi-Linux Manager Client Tools for SUSE Linux Micro 6 x86_64
        arch: x86_64

When client tools are missing, everything looks healthy — the OS channel syncs
and the WebUI shows it complete — but `mgr-create-bootstrap-repo -l` stays empty
and registration cannot start. The `mlm-clients` role detects that case
specifically; its README has the query that names the missing product.

Selecting a product enables its mandatory channels and its installer-update
channels, but not its optional modules - the same rule `mgr-sync` applies. Add
optional modules by label through `mlm_channels`.

PAYG still needs SCC credentials
--------------------------------

A PAYG instance mirrors through the cloud update infrastructure rather than SCC,
which makes it tempting to leave `mlm_scc_username` / `mlm_scc_password` empty.
That works right up until you try to register a client. The PAYG entitlement
covers "all versions of the same product family and architecture as the one
installed in the PAYG instance", which excludes two things you will want:

- **Client tools.** The documentation is explicit that "a basic SCC account is
  required ... for accessing the SUSE Multi-Linux Manager client tools for
  bootstrapping regardless of PAYG instances".
- **Other architectures.** An x86_64 server cannot mirror aarch64 content.
  Syncing, say, `managertools-el9-updates-aarch64-amazon` onto one fails with:

      RepoMDError: Cannot access repository.
      Repository type can't be determined.

  The cloud RMT returns a non-repository for the unentitled path, so the error
  describes the response rather than the cause.

A basic (free) SCC account is enough — the client OS content itself comes from
public mirrors, so no client-OS subscriptions are needed. Note that a base
channel from a non-SUSE mirror (`amazonlinux2023-aarch64` comes from
`cdn.amazonlinux.com`) syncs fine either way, so the symptom is usually a
*mandatory sub-channel* failing while its base channel looks healthy.

Setting these does not replace the PAYG connection. Keep `mlm_payg_trigger` on:
a basic SCC account does not entitle the SUSE products themselves, which still
mirror through the cloud entitlement.

See [Connect PAYG instance](https://documentation.suse.com/multi-linux-manager/5.1/en/docs/installation-and-upgrade/connect-payg.html)
for both statements.

Example Playbook
----------------

    - name: Configure MLM server
      hosts: all
      become: true
      roles:
        - role: mlm-server
          vars:
            mlm_organization: reInvent Demo
            mlm_admin_email: demo@example.com
            mlm_products:
              - name: SUSE Linux Enterprise Server 15 SP6
                arch: x86_64
              - name: SUSE Linux Enterprise Live Patching 15 SP6
            mlm_channels:
              - sle-module-desktop-applications15-sp6-pool-x86_64

A note on timing
----------------

The play does not wait for the content to download - a full SLES product is
hours and tens of gigabytes. It queues the syncs and returns. Watch progress
under **Admin > Setup Wizard > Products** in the web UI, or on the server:

    mgrctl exec -- tail -f /var/log/rhn/reposync/*.log

License
-------

MIT-0
