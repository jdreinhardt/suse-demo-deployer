"""The live tier: a real deploy to AWS. It costs money, so it runs only when
asked for twice: with -m live, and with SUSE_DEMO_LIVE=1 in the environment.

    SUSE_DEMO_LIVE=1 SUSE_DEMO_LIVE_FROM=<env> .venv/bin/pytest -m live

SUSE_DEMO_LIVE_FROM names an environment file (envs/<env>.yaml, or a path) whose
aws:, state:, network.admin_cidrs and tags: the test borrows, so it deploys
with your key pair, state bucket and addresses. Its own environment is called
livetest; nothing of the borrowed environment is touched. The credentials are
resolved once, from that file's AWS profile (or your default), and handed to
every test as plain environment variables, since each test runs with its own
HOME.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

import boto3
import pytest
import yaml
from botocore.exceptions import BotoCoreError, ClientError, NoCredentialsError
from driver import reset_module_state

from suse_demo import cli

REPO = Path(__file__).resolve().parents[2]
# Read before the shared conftest gives each test a private HOME and AWS setup.
REAL = dict(os.environ)
REAL_HOME = Path(REAL.get("HOME") or Path.home())
REAL_CACHE = Path(REAL.get("XDG_CACHE_HOME") or REAL_HOME / ".cache") / "suse-demo"


def pytest_collection_modifyitems(items):
    for item in items:
        if "/live/" in str(item.fspath):
            item.add_marker(pytest.mark.live)


@dataclass
class Live:
    """What the live test deploys with, borrowed from SUSE_DEMO_LIVE_FROM."""

    source: Path
    aws: dict
    state: dict
    admin_cidrs: list[str]
    tags: dict
    credentials: dict[str, str]
    identity: str

    @property
    def region(self) -> str:
        return self.aws["region"]


def _borrowed_file(name: str) -> Path:
    for candidate in (Path(name).expanduser(), REPO / "envs" / f"{name}.yaml", REPO / "envs" / name):
        if candidate.is_file():
            return candidate
    raise pytest.UsageError(f"SUSE_DEMO_LIVE_FROM={name}: no such environment file (looked for it as a path and in envs/)")


@pytest.fixture(scope="session")
def live() -> Live:
    if REAL.get("SUSE_DEMO_LIVE") != "1":
        pytest.skip("deploys to AWS and costs money: set SUSE_DEMO_LIVE=1 as well as -m live")
    name = REAL.get("SUSE_DEMO_LIVE_FROM")
    if not name:
        pytest.skip("set SUSE_DEMO_LIVE_FROM to an environment whose aws:, state: and network.admin_cidrs the test can borrow")
    missing = [tool for tool in ("ansible-playbook",) if not shutil.which(tool)]
    if missing:
        pytest.skip(f"needs {', '.join(missing)} on PATH")
    source = _borrowed_file(name)
    raw = yaml.safe_load(source.read_text()) or {}
    aws = dict(raw.get("aws") or {})
    if not {"region", "keypair", "private_key"} <= aws.keys():
        raise pytest.UsageError(f"{source}: aws: needs region, keypair and private_key")
    # ~ means your home, not the test's; a relative path, the repository (where suse-demo runs).
    key = str(aws["private_key"])
    key = REAL_HOME / key[2:] if key.startswith("~/") else Path(key)
    aws["private_key"] = str(key if key.is_absolute() else (REPO / key).resolve())
    profile = aws.pop("profile", None) or REAL.get("AWS_PROFILE")

    # Resolve the credentials with your real HOME and AWS settings (SSO caches
    # live under ~/.aws), then pass them on frozen.
    with pytest.MonkeyPatch.context() as patch:
        for variable in (
            "HOME",
            "AWS_CONFIG_FILE",
            "AWS_SHARED_CREDENTIALS_FILE",
            "AWS_ACCESS_KEY_ID",
            "AWS_SECRET_ACCESS_KEY",
            "AWS_SESSION_TOKEN",
        ):
            if variable in REAL:
                patch.setenv(variable, REAL[variable])
            else:
                patch.delenv(variable, raising=False)
        try:
            session = boto3.Session(profile_name=profile, region_name=aws["region"])
            found = session.get_credentials()
            if found is None:
                raise NoCredentialsError()
            frozen = found.get_frozen_credentials()
            identity = session.client("sts").get_caller_identity()["Arn"]
        except (BotoCoreError, ClientError) as exc:
            raise pytest.UsageError(f"AWS credentials for profile {profile or '(default)'}: {exc}") from None
    credentials = {"AWS_ACCESS_KEY_ID": frozen.access_key, "AWS_SECRET_ACCESS_KEY": frozen.secret_key}
    if frozen.token:
        credentials["AWS_SESSION_TOKEN"] = frozen.token
    network = raw.get("network") or {}
    return Live(
        source=source,
        aws=aws,
        state=raw.get("state") or {"backend": "local"},
        admin_cidrs=list(network.get("admin_cidrs") or []),
        tags=dict(raw.get("tags") or {}),
        credentials=credentials,
        identity=identity,
    )


@pytest.fixture(autouse=True)
def live_tier(live, isolated, monkeypatch):
    """Real credentials as environment variables; the provider plugins and
    Ansible collections shared with this machine's cache, so a run does not
    download them again."""
    reset_module_state(monkeypatch)
    for console in (cli.console, cli.err):  # check-permissions' long lines unwrapped
        monkeypatch.setattr(console, "_width", 2000)
    for variable, value in live.credentials.items():
        monkeypatch.setenv(variable, value)
    cache = isolated / ".cache" / "suse-demo"
    cache.mkdir(parents=True, exist_ok=True)
    for shared in ("plugins", "collections"):
        if (REAL_CACHE / shared).is_dir():
            (cache / shared).symlink_to(REAL_CACHE / shared)
    # SSH's control sockets go under HOME, and the test's HOME is too deep for
    # macOS's 104-byte socket paths.
    sockets = Path(tempfile.mkdtemp(prefix="demo-cp-", dir="/tmp"))
    monkeypatch.setenv("ANSIBLE_SSH_CONTROL_PATH_DIR", str(sockets))
    yield
    shutil.rmtree(sockets, ignore_errors=True)
