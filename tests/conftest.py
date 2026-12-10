"""Shared fixtures. Every test runs with its own HOME, cache and config
folders and with no way to reach AWS, so nothing here touches the real
~/.cache/suse-demo, ~/.config/suse-demo/trust.json or an AWS account."""

from __future__ import annotations

import pytest
from builders import Workspace

from suse_demo import prices

AWS_VARIABLES = (
    "AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN",
    "AWS_REGION", "AWS_DEFAULT_REGION", "AWS_ROLE_ARN", "AWS_WEB_IDENTITY_TOKEN_FILE", "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI",
)  # fmt: skip


@pytest.fixture(autouse=True)
def isolated(tmp_path_factory, monkeypatch):
    """A private HOME, XDG folders and AWS configuration for one test."""
    home = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CACHE_HOME", str(home / ".cache"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    for name in ("SUSE_DEMO_HOME", "SUSE_DEMO_TOFU", "SUSE_DEMO_LIVE", *AWS_VARIABLES):
        monkeypatch.delenv(name, raising=False)
    # No credentials anywhere, and no instance metadata to fall back on.
    monkeypatch.setenv("AWS_CONFIG_FILE", str(home / "no-aws-config"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(home / "no-aws-credentials"))
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")

    def no_price_list(url):
        raise AssertionError(f"tests must not fetch AWS's price list ({url}); replace prices.fetch")

    monkeypatch.setattr(prices, "fetch", no_price_list)
    return home


@pytest.fixture
def workspace(tmp_path, monkeypatch) -> Workspace:
    """A project folder with envs/, as the current directory."""
    monkeypatch.chdir(tmp_path)
    return Workspace(tmp_path)
