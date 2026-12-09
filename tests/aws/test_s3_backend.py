"""The s3 backend through the CLI: what another machine sees, and the lock between them."""

import json
import shutil

import boto3
import pytest
import yaml
from builders import git, script_component

from suse_demo import aws, cli

BUCKET = "demo-state-test"
S3_STATE = {"backend": "s3", "config": {"bucket": BUCKET}}
RECORDING = '#!/bin/sh\necho "$SUSE_DEMO_COMPONENT.$SUSE_DEMO_STAGE $(cat "$(dirname "$0")/VERSION")" >> "$TOY_RECORD"\n'


def s3():
    return boto3.client("s3", region_name="us-east-2")


def stored(key: str) -> str:
    return s3().get_object(Bucket=BUCKET, Key=f"t1/_demo/{key}")["Body"].read().decode()


def keys() -> set[str]:
    return {o["Key"] for o in s3().list_objects_v2(Bucket=BUCKET).get("Contents", [])}


@pytest.fixture
def scripted(project):
    """Two script-only components (no OpenTofu, which cannot reach moto) on the s3 backend."""
    stages = {"one": {"action": {"script": {"run": "bin/run.sh"}}}, "two": {"after": ["one"], "action": {"script": {"run": "bin/run.sh"}}}}
    for name in ("base", "app"):
        extra = {"depends_on": ["base"]} if name == "app" else {}
        project.ws.component(script_component(name, stages, **extra), {"bin/run.sh": RECORDING, "bin/VERSION": "one\n"})
    project.env({"base": {"src": "base"}, "app": {"src": "app"}}, state=S3_STATE)
    return project


def another_machine(project):
    """What a teammate has: the same environment file, nothing in .build/."""
    shutil.rmtree(project.build())


def test_up_keeps_progress_and_env_lock_in_the_bucket(scripted):
    result = scripted.trusted_up()
    assert f"created state bucket {BUCKET} (versioned, private)" in result.output
    assert result.ran() == ["base.one", "base.two", "app.one", "app.two"]
    assert keys() == {"t1/_demo/status.json", "t1/_demo/env.lock"}  # the run lock is gone
    stages = json.loads(stored("status.json"))["stages"]
    assert {k: v["state"] for k, v in stages.items()} == dict.fromkeys(["base.one", "base.two", "app.one", "app.two"], "done")
    assert set(yaml.safe_load(stored("env.lock"))["deployed"]) == {"base", "app"}


def test_another_machine_sees_the_progress(scripted):
    scripted.trusted_up()
    another_machine(scripted)
    rows = [line.split()[:2] for line in scripted.demo("status", "-e", "t1").output.splitlines()[1:] if line.strip()]
    assert rows == [["base.one", "done"], ["base.two", "done"], ["app.one", "done"], ["app.two", "done"]]
    assert scripted.demo("up", "-e", "t1", "--skip-checks").ran() == []


def test_another_machine_takes_down_what_was_deployed(scripted):
    scripted.trusted_up()
    another_machine(scripted)
    scripted.demo("down", "-e", "t1", "-y")
    assert json.loads(stored("status.json"))["stages"] == {}
    assert "t1/_demo/lock" not in keys()


def test_a_run_elsewhere_holds_the_lock(scripted):
    scripted.trusted_up()
    holder = {"host": "teammate-laptop", "pid": 4242, "command": "down", "since": "2026-12-08T10:00:00+0000"}
    s3().put_object(Bucket=BUCKET, Key="t1/_demo/lock", Body=json.dumps(holder).encode())
    refused = scripted.demo("up", "-e", "t1", "--skip-checks", expect=1)
    assert "environment is locked by 'down' on teammate-laptop (pid 4242) since 2026-12-08T10:00:00+0000" in refused.output
    assert "Released the lock on t1." in scripted.demo("unlock", "-e", "t1").output
    assert "t1 was not locked." in scripted.demo("unlock", "-e", "t1").output
    scripted.demo("up", "-e", "t1", "--skip-checks")


# --- env.lock shared through the bucket -------------------------------------------------------------


@pytest.fixture
def from_git(project):
    repo = project.root / "repo"
    stages = {"only": {"action": {"script": {"run": "bin/run.sh"}}}}
    project.ws.component(script_component("gitc", stages), {"bin/run.sh": RECORDING, "bin/VERSION": "one\n"}, folder="../repo/gitc")
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "one")
    git(repo, "tag", "v1")
    project.env({"gitc": {"source": f"git::file://{repo}//gitc?ref=v1"}}, state=S3_STATE)
    project.repo = repo
    return project


def move_tag(repo):
    (repo / "gitc" / "bin" / "VERSION").write_text("two\n")
    git(repo, "commit", "-q", "-am", "two")
    git(repo, "tag", "-f", "v1")


def test_another_machine_uses_the_revision_in_the_bucket(from_git):
    first = git(from_git.repo, "rev-parse", "HEAD")
    from_git.trusted_up()
    move_tag(from_git.repo)
    another_machine(from_git)
    assert from_git.demo("up", "-e", "t1", "--skip-checks").ran() == []
    assert yaml.safe_load((from_git.build() / "env.lock").read_text())["resolved"]["gitc"]["revision"] == first


def test_update_on_one_machine_reaches_the_others(from_git):
    from_git.trusted_up()
    first_machine = from_git.build() / "env.lock"
    kept = first_machine.read_text()
    move_tag(from_git.repo)
    another_machine(from_git)
    from_git.demo("update", "-e", "t1", "-y")
    second = git(from_git.repo, "rev-parse", "HEAD")
    assert yaml.safe_load(stored("env.lock"))["resolved"]["gitc"]["revision"] == second

    first_machine.write_text(kept)  # back on the first machine, with its old copy
    result = from_git.demo("up", "-e", "t1", "--skip-checks")
    assert f"env.lock: using the copy in s3://{BUCKET}/t1/_demo/env.lock" in result.output
    assert result.ran() == ["gitc.only"]
    assert from_git.runs()[-1] == "gitc.only two"


@pytest.mark.parametrize("command", [["trust", "-e", "t1", "-y"], ["status", "-e", "t1"], ["up", "-e", "t1", "--skip-checks"]])
def test_no_credentials_is_said_plainly(scripted, monkeypatch, capsys, command):
    """Loading an environment on the s3 backend reads the bucket, so with no
    credentials every command stops there: with the message, not a traceback."""
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("sys.argv", ["demo", *command])
    with pytest.raises(SystemExit) as stopped:
        cli.main()
    assert stopped.value.code == 1
    said = " ".join(capsys.readouterr().err.split())
    assert "Error: no AWS credentials found." in said
    assert "Traceback" not in said and "Unexpected error" not in said
    assert scripted.demo(*command, expect=1).output.endswith(f"Error: {aws.NO_CREDENTIALS}\n")
