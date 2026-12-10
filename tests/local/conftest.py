"""The local tier: the real CLI, in this process, on toy components.

Stages really run: tofu with the local backend on terraform_data modules,
ansible-playbook on localhost, scripts and HTTP checks. AWS is never reached:
aws.identity (the one call every command makes) is faked, and creating any
other boto3 client fails the test.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import boto3.session
import pytest
from driver import Project, reset_module_state

from suse_demo import aws

IDENTITY = {"Account": "123456789012", "Arn": "arn:aws:iam::123456789012:user/tester", "UserId": "AIDATEST"}


def pytest_collection_modifyitems(items):
    for item in items:
        if "/local/" in str(item.fspath):
            item.add_marker(pytest.mark.local)


@pytest.fixture(scope="session")
def tools():
    missing = [name for name in ("tofu", "git") if not shutil.which(name)]
    if missing:
        # In CI a skipped tier would pass unseen, so a missing tool fails it.
        if os.environ.get("CI"):
            pytest.fail(f"CI is set and {', '.join(missing)} is not on PATH; the local tier must run")
        pytest.skip(f"needs {', '.join(missing)} on PATH")


@pytest.fixture(scope="session")
def collections_cache(tmp_path_factory):
    """The Ansible collections the tool installs on a first playbook, shared by
    the session: copied from this machine's cache when it has them, so the
    tests need no network; otherwise installed once from Galaxy."""
    shared = tmp_path_factory.mktemp("collections")
    real = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "suse-demo" / "collections"
    if real.is_dir():
        shutil.copytree(real, shared, dirs_exist_ok=True)
    return shared


@pytest.fixture(autouse=True)
def local_tier(tools, collections_cache, isolated, monkeypatch):
    """Module state reset between tests, AWS fenced off, collections shared."""
    reset_module_state(monkeypatch)
    monkeypatch.setattr(aws, "identity", lambda env: IDENTITY)

    def no_aws(self, service_name, *args, **kwargs):
        raise AssertionError(f"the local tier must not reach AWS (boto3 client {service_name!r})")

    monkeypatch.setattr(boto3.session.Session, "client", no_aws)
    monkeypatch.setattr(boto3.session.Session, "resource", no_aws)
    cache = isolated / ".cache" / "suse-demo"
    cache.mkdir(parents=True, exist_ok=True)
    (cache / "collections").symlink_to(collections_cache)
    yield


@pytest.fixture
def project(workspace, tmp_path, monkeypatch) -> Project:
    return Project(workspace, tmp_path, monkeypatch)
