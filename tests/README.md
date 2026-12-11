# Tests

```
uv pip install --group dev        # pytest, pytest-asyncio, pytest-cov, moto and ruff, into the project's venv
.venv/bin/pytest                  # every tier but live
.venv/bin/pytest tests/unit       # one tier
.venv/bin/pytest --cov=suse_demo       # with coverage
.venv/bin/ruff check src scripts tests
.venv/bin/ruff format src scripts tests hatch_build.py
```

CI (`.github/workflows/ci.yml`) runs on every push to `main` and every pull
request: ruff, then every tier but live on the oldest and newest Python
`pyproject.toml` allows, with the OpenTofu version `tofu.py` pins. It also
builds the wheel, checks with `scripts/check_wheel.py` that it bundles exactly
the files git tracks, and validates each bundled component from a fresh
install. The live tier never runs in CI.

| Folder | Tier | Needs |
|---|---|---|
| `unit/` | pure functions on fixture data | nothing |
| `local/` | the real CLI on toy components | `tofu`, `ansible-playbook`, `git` |
| `aws/` | AWS code against moto and stand-in clients | nothing |
| `live/` | a real deploy; **costs money** | AWS credentials; `-m live` and `SUSE_DEMO_LIVE=1` |

Every test runs with its own HOME, `XDG_CACHE_HOME` and `XDG_CONFIG_HOME`,
and an AWS configuration with no credentials (`conftest.py`), so nothing
touches `~/.cache/suse-demo`, `~/.config/suse-demo/trust.json` or an AWS account
unless a live test is asked for.

`builders.py` writes environment files and components: the `workspace`
fixture is a project folder with `envs/`, as the current directory, and
`workspace.component(...)` puts a component under `src/` that an environment
uses with `{"src": "<name>"}`.

The local tier runs `suse-demo` in-process on the toy components in
`fixtures/components/` (`toy-net`, a `terraform_data` module; `toy-app`, a
script, a playbook on localhost and an http check). `local/conftest.py`
fakes STS `GetCallerIdentity` and fails any test that opens another boto3
client; `project.demo(...)` returns the exit code and output the way
`main()` reports errors, and `project.runs()` lists what the toy scripts
recorded. It skips itself without `tofu` or `git`, unless `CI` is set: then
it fails, so a CI run cannot pass with the tier silently skipped.

The TUI is tested headless with Textual's Pilot (`app.run_test()`; the
tests are `async`, run by pytest-asyncio). The wizard and home screen are in
the unit tier, with `lookups` stubbed offline unless a test says otherwise;
the environment screen is in the local tier and runs the toy components for
real, following each stage's row as `on_status` reports it. Tests press
buttons with `Button.press()` rather than `pilot.click`, since two clicks on
one spot in quick succession count as a double click, which a button ignores.

The aws tier runs inside moto's `mock_aws` with fake credentials. Where moto
has no model of a service, a test hands the code a stand-in client with the
`clients` fixture (`clients.add("cloudtrail", FakeTrail(...), "us-east-1")`);
every other client is moto's. Its CLI tests use script-only components,
since OpenTofu's S3 backend cannot reach moto.

The live tier deploys for real and **costs money**, so it runs only when
asked for twice:

```
SUSE_DEMO_LIVE=1 SUSE_DEMO_LIVE_FROM=<env> .venv/bin/pytest -m live
```

`SUSE_DEMO_LIVE_FROM` names an environment file whose `aws:` (region, key pair,
private key, profile), `state:`, `network.admin_cidrs` and `tags:` it
borrows; the test's own environment is `livetest`, and the borrowed one is
not touched. `admin_cidrs` must include this machine's address, since the
test fetches the page and Ansible connects over SSH. The credentials are
resolved once, before each test gets its own HOME, and passed on as
environment variables, so they must last the run (about 8 minutes, up to half an hour when
CloudTrail lags). With an
S3 backend the test also plays a second machine. It refuses to start while
anything of `livetest` still runs, and after a failure it takes everything
down and sweeps; if that fails too, it prints where the environment file is.

`test_ttl_in_aws.py` checks a TTL with `teardown: aws` end to end: `up`
with a 5-minute TTL schedules the teardown, a CodeBuild build in your account
destroys the environment once it expires, and `down` removes the roles,
project and snapshot the build leaves. Its environment, `livettl`, is a
single SSM parameter (`live/components/ttl-probe`), so it costs a cent or
two of build time. It needs a borrowed environment with S3 state, and is
skipped otherwise. It takes 15 to 25 minutes, mostly waiting; the build
runs as its own role, so only the `up` and `down` at either end use your
credentials. Run it alone with `-k ttl_in_aws`. When the build fails, the
test prints the end of its log. Its `ttl.notify` is a fresh topic on the
public ntfy.sh, which it reads back to check that the test ping, the warning
and the teardown's outcome arrived; the messages hold only the environment's
name and region.

`test_plan_in_aws.py` runs `plan --json` on the webserver example without
deploying it: OpenTofu reads real AWS (the image, the zones), and the
estimate must price the NAT gateway, the instance, its public address and
the zones, with nothing left unpriced. Nothing is created, so
it costs nothing; it takes two to four minutes, mostly `tofu init`. Its
environment is `liveplan`. Run it alone with `-k plan_in_aws`.

The plan, and what each tier covers, is in
[docs/DESIGN.md](../docs/DESIGN.md#before-phase-4-loose-ends-then-a-test-suite).
