"""Secrets, external sources, trust and the environment lock, through the CLI."""

import http.server
import json
import os
import subprocess
import threading
from functools import partial

import pytest
import yaml
from builders import git, script_component
from driver import TOY_TOKEN as TOKEN

from suse_demo import sources

# --- Secrets ------------------------------------------------------------------------------


def test_a_secret_is_never_written_to_disk(project):
    project.env()
    project.trusted_up()
    leaks = [str(p) for p in project.build().rglob("*") if p.is_file() and TOKEN.encode() in p.read_bytes()]
    assert leaks == []
    tfvars = json.loads((project.build() / "toy-net" / "_stages" / "vpc" / "vars.tfvars.json").read_text())
    assert "token" not in tfvars and tfvars["cidr"] == "10.0.0.0/16"
    assert not list(project.build().rglob(".extra-vars-*"))  # the playbook's variables file is removed
    shown = project.demo("outputs", "-e", "t1", "--all").output
    assert TOKEN not in shown and "token_length" not in shown


def test_a_missing_secret_stops_up_before_anything_runs(project, monkeypatch):
    monkeypatch.delenv("TOY_TOKEN")
    project.env()
    project.demo("trust", "-e", "t1", "-y")
    refused = project.demo("up", "-e", "t1", "--skip-checks", expect=1)
    assert "secret token: environment variable TOY_TOKEN is not set" in refused.output
    assert project.states() == {}


# --- Trust ----------------------------------------------------------------------------------


def test_up_refuses_untrusted_components(project):
    project.env()
    refused = project.demo("up", "-e", "t1", "--skip-checks", expect=1)
    assert "not trusted yet: toy-app (path:../src/toy-app); toy-net (path:../src/toy-net)" in refused.output
    assert "run 'suse-demo trust -e t1'" in refused.output


def test_trust_asks_and_remembers(project):
    project.env()
    declined = project.demo("trust", "-e", "t1", stdin="n\nn\n", expect=None)
    assert "stage prepare: script scripts/run.sh" in declined.output
    project.demo("up", "-e", "t1", "--skip-checks", expect=1)
    project.demo("trust", "-e", "t1", stdin="y\ny\n")
    project.demo("up", "-e", "t1", "--skip-checks")


# --- git sources ------------------------------------------------------------------------------

RECORDING = '#!/bin/sh\necho "$SUSE_DEMO_STAGE $(cat "$(dirname "$0")/VERSION")" >> "$TOY_RECORD"\n'


@pytest.fixture
def repo(project):
    """A repository holding component gitc under gitc/, tagged v1."""
    path = project.root / "repo"
    spec = script_component(
        "gitc",
        {"only": {"action": {"script": {"run": "bin/run.sh"}}}},
        destroy={"cleanup": {"action": {"script": {"run": "bin/run.sh"}}}},
    )
    project.ws.component(spec, {"bin/run.sh": RECORDING, "bin/VERSION": "one\n"}, folder="../repo/gitc")
    git(path, "init", "-q", "-b", "main")
    git(path, "add", ".")
    git(path, "commit", "-q", "-m", "one")
    git(path, "tag", "v1")
    project.env({"gitc": {"source": f"git::file://{path}//gitc?ref=v1"}})
    return path


def commit_two(repo):
    (repo / "gitc" / "bin" / "VERSION").write_text("two\n")
    git(repo, "commit", "-q", "-am", "two")
    git(repo, "tag", "-f", "v1")


def lock(project):
    return yaml.safe_load((project.build() / "env.lock").read_text())


def test_a_git_source_is_pinned_until_update(project, repo):
    first_commit = git(repo, "rev-parse", "HEAD")
    project.trusted_up()
    assert project.runs() == ["only one"]
    assert lock(project)["resolved"]["gitc"]["revision"] == first_commit
    assert lock(project)["deployed"]["gitc"]["revision"] == first_commit

    commit_two(repo)  # the tag moves; nothing changes until update (a script stage hashes its own folder)
    assert project.demo("up", "-e", "t1", "--skip-checks").ran() == []

    updated = project.demo("update", "-e", "t1", stdin="n\n")
    assert "Not trusted yet: gitc. 'suse-demo trust -e t1' when ready." in updated.output
    assert f"gitc: 1.0.0 ({first_commit[:12]}) → 1.0.0 ({git(repo, 'rev-parse', 'HEAD')[:12]})" in updated.output
    refused = project.demo("up", "-e", "t1", "--skip-checks", expect=1)
    assert "not trusted yet: gitc" in refused.output
    assert project.trusted_up().ran() == ["gitc.only"]
    assert project.runs()[-1] == "only two"


def test_down_runs_the_code_that_deployed(project, repo):
    project.trusted_up()
    commit_two(repo)
    project.demo("update", "-e", "t1", "-y")
    project.demo("down", "-e", "t1", "-y")
    assert project.runs()[-1] == "cleanup one"


def test_a_missing_ref(project, repo):
    project.env({"gitc": {"source": f"git::file://{repo}//gitc?ref=v9"}})
    assert "v9" in project.demo("validate", "-e", "t1", "--offline", expect=1).output


# --- Archives over HTTP ----------------------------------------------------------------------


@pytest.fixture
def served(project):
    folder = project.root / "www"
    folder.mkdir()
    handler = partial(http.server.SimpleHTTPRequestHandler, directory=str(folder))
    handler.log_message = lambda *a: None
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield folder, f"http://127.0.0.1:{httpd.server_port}"
    httpd.shutdown()


def test_a_downloaded_archive_is_checked(project, served):
    folder, base = served
    component = project.ws.component(script_component("arc"))
    archive, digest, _, _ = sources.pack(component, folder)
    project.env({"arc": {"source": f"{base}/{archive.name}", "sha256": "0" * 64}})
    refused = project.demo("validate", "-e", "t1", "--offline", expect=1)
    assert "the download has sha256" in refused.output and "refusing it" in refused.output
    project.env({"arc": {"source": f"{base}/{archive.name}", "sha256": digest}})
    project.trusted_up()
    assert lock(project)["resolved"]["arc"]["revision"] == digest


# --- The environment lock ------------------------------------------------------------------------


def hold_lock(project, pid):
    path = project.build() / "lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"host": os.uname().nodename, "pid": pid, "command": "up", "since": "earlier"}))
    return path


def test_a_held_lock_stops_a_second_run(project):
    project.env()
    project.demo("trust", "-e", "t1", "-y")
    hold_lock(project, os.getpid())
    refused = project.demo("up", "-e", "t1", "--skip-checks", expect=1)
    assert "environment is locked by 'up'" in refused.output and "suse-demo unlock" in refused.output
    assert "Released the lock on t1." in project.demo("unlock", "-e", "t1").output
    assert "t1 was not locked." in project.demo("unlock", "-e", "t1").output
    project.demo("up", "-e", "t1", "--skip-checks")


def test_release_leaves_a_lock_another_run_took_after_an_unlock(project):
    from suse_demo.backend import Backend
    from suse_demo.model import load_environment

    env = load_environment(project.env(), check=False)
    first, second = Backend(env).store(), Backend(env).store()
    first.acquire("up")
    assert second.force_release() is True
    second.acquire("down")
    first.release()
    assert second.holder()["command"] == "down"
    second.release()
    assert second.holder() is None


def test_a_lock_left_by_a_dead_run_is_taken_over(project):
    project.env()
    project.demo("trust", "-e", "t1", "-y")
    dead = subprocess.Popen(["true"])
    dead.wait()
    hold_lock(project, dead.pid)
    project.demo("up", "-e", "t1", "--skip-checks")
    assert not (project.build() / "lock").exists()


def test_a_packed_component_deploys_from_a_file_archive(project):
    component = project.ws.component(script_component("arc"))
    packed = project.demo("component", "pack", str(component), "-o", "dist")
    archive = project.root / "dist" / "arc-1.0.0.tar.gz"
    assert f"source: file:{archive.resolve()}" in packed.output
    again = project.demo("component", "pack", str(component), "-o", "dist2")
    assert (project.root / "dist2" / archive.name).read_bytes() == archive.read_bytes()  # the same bytes every time
    assert "sha256" in again.output
    project.env({"arc": {"source": f"file:{archive.resolve()}"}})
    assert project.trusted_up().ran() == ["arc.only"]


def test_an_unreadable_lock_still_refuses(project):
    project.env()
    project.demo("trust", "-e", "t1", "-y")
    lock = project.build() / "lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text("{half a lock")
    refused = project.demo("up", "-e", "t1", "--skip-checks", expect=1)
    assert "environment is locked, and its lock cannot be read to say by what" in refused.output
