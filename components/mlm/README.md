# mlm: SUSE Multi-Linux Manager and its clients

The `mlm` component deploys a SUSE Multi-Linux Manager 5.1 server from SUSE's
pay-as-you-go image, enables and syncs the products you list, and registers
client instances to it: SLES 16, SL Micro 6.1, Ubuntu 24.04 and Amazon Linux
2023. It needs the `networking` component and SUSE Customer Center
credentials.

```yaml
secrets:
  scc_username: env:MLM_SCC_USERNAME
  scc_password: env:MLM_SCC_PASSWORD

components:
  mlm:
    server:
      instance_type: m6a.xlarge        # the default; 4 vCPU / 16 GiB is the minimum
      data_disk_size: 500              # GiB for repositories: size it for your products
      db_disk_size: 50                 # optional: the database on its own volume
    # products:                        # default: SLES 16.0, SL Micro 6.1, Ubuntu 24.04 and AL2023, x86_64
    #   - { name: SUSE Linux Enterprise Server 16.0 x86_64, arch: x86_64 }
    clients:                           # keyed by hostname; empty skips the wait and registration
      sles-01: { image: sles-16.0 }
      slem-01: { image: sl-micro-6.1 }
      ubuntu-01: { image: ubuntu-24.04, instance_type: t3.medium }
```

`suse-demo outputs -e <name> mlm` prints the web UI's address, the server's
FQDN and the admin credentials, which are also written to
`.build/<env>/mlm/mlm-credentials.txt`.

## What it builds, and how long it takes

The stages run in this order; `suse-demo plan -e <name> --graph` shows it too.

| Stage | What it does |
|---|---|
| `server` | The server instance, its repository volume (and database volume, if set) and its IAM role |
| `setup` | Installs MLM, adds the SCC credentials, enables the products and starts their first sync |
| `clients` | The client instances; built while `setup` runs, since they only need the server's registration key |
| `synced` | Waits for every channel's first sync, checking every 2 minutes for up to 6 hours |
| `register` | Creates an activation key per image and architecture, and bootstraps each client |

The first sync is what takes the time: hours for the default products. With
no `clients`, `synced` and `register` are skipped and `up` returns once the
syncs are queued; watch them under **Admin > Setup Wizard > Products** in the
web UI. If `synced` reaches its 6 hours, `up` fails, and running it again
picks up the wait where the syncs are.

## Products

Each entry is a product's exact friendly name, as
`mgrctl exec -- mgr-sync list products` shows it on the server, and its
architecture (x86_64 when left out). The wizard offers the ones in
[products.yaml](products.yaml), with what each takes to sync:

| Product | For clients of | Repository space |
|---|---|---|
| SUSE Linux Enterprise Server 16.0 x86_64 | `sles-16.0` | about 43 GiB |
| SUSE Linux Micro 6.1 x86_64 | `sl-micro-6.1` | about 23 GiB |
| Ubuntu 24.04 (`arch: amd64-deb`) | `ubuntu-24.04` | about 78 GiB |
| Amazon Linux 2023 x86_64 | `al2023` | about 165 GiB |

- **Size `server.data_disk_size` for the products you sync.** The four
  defaults come to about 310 GiB, and the input's default is 350 GiB; add
  tens of GiB for each other product, and leave room for updates. The
  example environment sets 500.
- **Each client needs its product synced**, for its architecture. A client
  registers against its image's base channel, which the
  [image catalog](../../catalog/README.md) names per architecture
  (`mlm_base_channels`), and that channel exists only once its product has
  synced.
- Selecting a product enables its mandatory channels, not its optional
  modules; client tools arrive as recommended extensions. See the
  [mlm-server role](ansible/roles/mlm-server/README.md) for adding channels by
  label.

## Clients

`clients` is a map keyed by hostname. Each client gets
`<hostname>.<network.domain>` in the private zone, lives in the private
client subnet with no inbound path from the internet, and is registered by
the server over the private network.

| Field | Default | Notes |
|---|---|---|
| `image` | required | `sles-16.0`, `sl-micro-6.1`, `ubuntu-24.04` or `al2023`, optionally with an architecture (`sles-16.0:arm64`) or a pinned AMI (`sles-16.0@ami-...`) |
| `instance_type` | `t3.small`, or `t4g.small` for an `:arm64` image | Without a suffix on the image, the type decides the architecture: a Graviton type such as `t4g.small` makes an arm64 client |
| `ssh_user` | the image's login user from the catalog | `ec2-user`, `ubuntu`, ... |

Clients built from the same image and architecture share one activation key,
named after the build (`sl-micro-61-x86_64`).

**arm64 clients need the arm64 (aarch64) version of their product** in
`products`; the defaults are all x86_64. Find its exact name with
`mgr-sync list products`. Ubuntu 24.04 has no arm64 base channel in the
catalog, so an `ubuntu-24.04:arm64` client fails registration by name. SL Micro
clients are transactional, so each is rebooted after bootstrap.

To add, remove or replace clients, edit the map and run
`suse-demo up -e <name> mlm` again.

## SCC credentials, even on pay-as-you-go

The server's cloud entitlement mirrors SUSE products without a SUSE Customer
Center account, but it covers neither the client tools every client needs to
bootstrap nor content for another architecture. So `scc_username` and
`scc_password` are required: an organization's mirroring credentials, from a
basic (free) account. Without them the server installs and syncs, and then no
client can register. [Decision 0001](../../docs/decisions/0001-mlm-scc-credentials-on-payg.md)
has the details.

## Reaching it

- The web UI is at `https://<the server's public IP>`, open on 80 and 443 to
  anywhere, like the other dashboards here, so it can be shown from any
  network. Log in as `admin` with the password from `suse-demo outputs`.
- SSH to the server is open only to `network.admin_cidrs`. The clients have
  no public address; reach them through the server
  (`ssh -J ec2-user@<server> <user>@<client>`).
- Inside the VPC the server is `mlm.<network.domain>`.

## More

- [docs/ARCHITECTURE.md](../../docs/ARCHITECTURE.md#provisioning-and-registration-flow):
  how registration works, and the two workarounds it carries (the
  `instance_id` grain, and rebooting transactional clients).
- The [mlm-server](ansible/roles/mlm-server/README.md) and
  [mlm-clients](ansible/roles/mlm-clients/README.md) roles: every variable,
  and the details behind products, channels and activation keys.
