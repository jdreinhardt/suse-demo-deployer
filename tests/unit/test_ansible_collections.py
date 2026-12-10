"""The tool's own Ansible collections: installed at the versions requirements.yml pins."""

import json
import subprocess

import pytest
import yaml

from suse_demo import paths, proc
from suse_demo.actions import ansible


@pytest.fixture
def galaxy(monkeypatch):
    """Stands in for ansible-galaxy: list reports `cached`, install is recorded."""
    monkeypatch.setattr(ansible, "_collections_checked", False)
    calls: dict = {"cached": {}, "installs": []}

    def fake_list(cmd, **kwargs):
        where = str(ansible.collections_path() / "ansible_collections")
        out = {
            where: {n: {"version": v} for n, v in calls["cached"].items()},
            "/elsewhere/ansible_collections": {"ansible.posix": {"version": "0.1.0"}},
        }
        return subprocess.CompletedProcess(cmd, 0, json.dumps(out), "")

    def fake_install(cmd, **kwargs):
        calls["installs"].append(cmd)
        return 0

    monkeypatch.setattr(ansible.subprocess, "run", fake_list)
    monkeypatch.setattr(proc, "run", fake_install)
    monkeypatch.setattr(ansible, "_bin", lambda name: name)
    return calls


def pinned() -> dict[str, str]:
    raw = yaml.safe_load(paths.collections_requirements().read_text())
    return {c["name"]: str(c["version"]) for c in raw["collections"]}


def test_every_bundled_collection_is_pinned():
    assert pinned() and all(v.count(".") == 2 for v in pinned().values())


def test_nothing_is_installed_when_the_cache_has_the_pinned_versions(galaxy, tmp_path):
    galaxy["cached"] = pinned()
    ansible.ensure_collections({}, log=None)
    assert galaxy["installs"] == []


def test_a_missing_collection_is_installed(galaxy):
    ansible.ensure_collections({}, log=None)
    (install,) = galaxy["installs"]
    assert install[:3] == ["ansible-galaxy", "collection", "install"] and "--force" not in install


def test_another_version_in_the_cache_is_replaced(galaxy):
    galaxy["cached"] = {**pinned(), "community.general": "1.0.0"}
    ansible.ensure_collections({}, log=None)
    (install,) = galaxy["installs"]
    assert install[-1] == "--force"
