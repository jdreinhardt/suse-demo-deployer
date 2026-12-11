# suse-demo-deployer

`suse-demo` is a Python CLI and Textual TUI that deploys SUSE demo
environments to AWS. One YAML file per environment names the components to
run; each component is a stage graph of OpenTofu, Ansible, script and http
actions, and the tool runs those stages in order, resumes after a failure and
tears down.

Read before changing things:

- [README.md](README.md): what it does and how it is used; each bundled
  component's own setup and caveats are in `components/<name>/README.md`.
- [docs/DESIGN.md](docs/DESIGN.md): why it is shaped this way (environment
  file, component definition, lifecycle, resume, state, secrets, names).
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md): the AWS side: network,
  modules and state, provisioning, VIP failover, costs.
- [docs/writing-a-component.md](docs/writing-a-component.md): components.
- [docs/decisions/](docs/decisions/): read these before "simplifying"
  infrastructure. Several odd-looking choices are load-bearing (the NAT
  gateway, SCC credentials on PAYG, Rancher's private hostname, Liz via helm).
- [tests/README.md](tests/README.md): the test tiers.

## Layout

- `src/suse_demo/`: the package. `cli.py` parses commands;
  `operations.py` is what the CLI and TUI share (each takes a Reporter);
  `runner.py` runs a stage graph; `model.py`, `envfile.py` and `schema.py`
  load and check files; `actions/` holds the action kinds; `tui/` the app.
- `components/`: the bundled components; `catalog/`: image catalog.
- `envs/example.yaml`: the only environment file in git.
- `tests/`: `unit/`, `local/` (real CLI on toy components), `aws/` (moto),
  `live/` (real AWS, costs money).

## Setup and checks

```bash
uv venv && uv pip install -e . --group dev
.venv/bin/pytest                      # every tier but live; about 3 minutes
.venv/bin/ruff check src tests scripts
.venv/bin/ruff format src tests scripts hatch_build.py   # --check to only look
uv build --wheel && python3 scripts/check_wheel.py dist/*.whl
```

The local tier needs `tofu`, `ansible-playbook` and `git` on PATH, and skips
itself without them (CI fails instead). `.github/workflows/ci.yml` runs all of
the above on every push to `main` and every pull request. Run the full suite in the background. Never run the live
tier (`-m live` with `SUSE_DEMO_LIVE=1`) unless asked: it deploys for real.

If schema code changes, regenerate the published schema (a unit test fails
until you do):

```bash
.venv/bin/suse-demo component schema -o docs/component.schema.json
```

`tests/unit/test_docs.py` checks that relative links resolve and that the
README lists every command, so docs changes are tested too.

## Rules

- Never commit `envs/*` other than `example.yaml`, `.build/`, `*.tfvars`
  (only `*.tfvars.example`), or anything holding credentials. Use
  placeholders such as `my-key-pair` and `my-demos-tf-states` in examples.
- `hatch_build.py` packs `components/`, `catalog/`, `ansible.cfg` and
  `requirements.yml` into the wheel from the files git lists, untracked but
  not ignored ones included. A stray file under `components/` ships, so check
  `git status` before building; `scripts/check_wheel.py` reports any file in
  the wheel that git does not track.
- A stage's resume hash covers its code, so editing a bundled component makes
  existing environments re-run that stage, and those downstream of it, on the
  next `up`. Keep component edits idempotent. A playbook stage hashes only the
  files and roles its playbook uses, so name roles and task files literally;
  `tests/unit/test_playbook_deps.py` fails if a bundled playbook falls back to
  hashing its whole folder.
- Some names keep the tool's old name `demo` on purpose, because they are
  written into AWS and into state: the tags `demo:env` and `demo:component`,
  the Kubernetes label `demo/component`, the `app/demo.<env>` user-agent ids,
  the `<env>/_demo/` S3 state keys, the Ansible variable `demo_work_dir` and
  the schema format `demo-image`. Renaming any of them would stop `sweep`,
  `down` and resume finding existing environments. Everything user-facing is
  `suse-demo` / `SUSE_DEMO_*`. See "Names" in DESIGN.md.

## TUI

- Worker threads hand results to a screen with `bridge.deliver(screen, ...)`,
  not `app.call_from_thread` directly: it drops a result whose screen was
  left (Escape while AWS is slow) and does nothing once the app has quit.
  Questions go through `bridge.ask` / `bridge.wait_for`, which give up if the
  app closes.
- Back and Ctrl+Q are refused while a run is going.
- In tests, wait for end states that stay true (a log line, `running is
  None`), not passing ones like `running == "up"`. Wait for a dialog with
  `isinstance(app.screen, Confirm) and app.screen.is_mounted` before touching
  its buttons, and press buttons with `Button.press()`. A TUI test that hangs
  instead of failing usually means a worker thread is waiting on something.

## Writing

Docs, comments and commit messages are plain English: short sentences that
say what happens and why. Commit subjects are imperative and sentence case,
with no type prefix; the body explains the why.
