"""The aws tier: the tool's own AWS code, against moto and stand-in clients.

moto stands in for S3, EC2, IAM, STS, Route 53 and the tagging API. Where
moto has no model (the IAM policy simulator, CloudTrail's event history,
Service Quotas for EC2), a test hands the code a stand-in client through
`clients`. Credentials are fake and every request stays in this process.
"""

from __future__ import annotations

import boto3
import boto3.session
import pytest
from driver import Project, reset_module_state
from moto import mock_aws

from suse_demo import sweep

ACCOUNT = "123456789012"  # moto's account
REGION = "us-east-2"  # builders.BASE_ENV's


def pytest_collection_modifyitems(items):
    for item in items:
        if "/aws/" in str(item.fspath):
            item.add_marker(pytest.mark.aws)


@pytest.fixture(autouse=True)
def aws_tier(isolated, monkeypatch):
    reset_module_state(monkeypatch)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
    monkeypatch.setattr(sweep, "RETRY_EVERY", 0)
    monkeypatch.setattr(sweep, "RETRY_FOR", 2)  # seconds a delete keeps retrying; moto deletes at once
    with mock_aws():
        yield


class Clients:
    """Stand-in clients by service (and optionally region); anything else is moto's."""

    def __init__(self, monkeypatch):
        self.fakes: dict[tuple[str, str | None], object] = {}
        real = boto3.session.Session.client

        def client(session, service_name, *args, **kwargs):
            region = kwargs.get("region_name") or session.region_name
            for key in ((service_name, region), (service_name, None)):
                if key in self.fakes:
                    return self.fakes[key]
            return real(session, service_name, *args, **kwargs)

        monkeypatch.setattr(boto3.session.Session, "client", client)

    def add(self, service: str, fake, region: str | None = None):
        self.fakes[(service, region)] = fake
        return fake


@pytest.fixture
def clients(monkeypatch) -> Clients:
    return Clients(monkeypatch)


@pytest.fixture
def project(workspace, tmp_path, monkeypatch) -> Project:
    return Project(workspace, tmp_path, monkeypatch)


@pytest.fixture
def codebuild(clients):
    """moto's CodeBuild, with the UpdateProject it does not have, and taking
    a NO_SOURCE project without a location, as CodeBuild does."""
    real = boto3.client("codebuild", region_name=REGION)

    def located(settings: dict) -> dict:
        return {**settings, "source": {"location": "none", **settings["source"]}}

    class CodeBuild:
        updates: list[dict] = []

        def __getattr__(self, name):
            return getattr(real, name)

        def create_project(self, **settings):
            return real.create_project(**located(settings))

        def update_project(self, **settings):
            self.updates.append(settings)
            real.delete_project(name=settings["name"])
            real.create_project(**located(settings))

    return clients.add("codebuild", CodeBuild())
