"""suse-demo migrate-state between the local and s3 backends: the tool's side of it.

OpenTofu's own copy (tofu init -migrate-state) needs a real S3 endpoint, so
these environments have no state in OpenTofu to move; the live tier covers it.
What is checked here: the progress and env.lock go along, the environment file
is rewritten, the old copy is kept, and a target that already holds state is refused.
"""

import json

import boto3
import pytest
import yaml
from builders import script_component

BUCKET = "demo-state-test"
S3_STATE = {"backend": "s3", "config": {"bucket": BUCKET}}


def s3():
    return boto3.client("s3", region_name="us-east-2")


def keys() -> set[str]:
    return {o["Key"] for o in s3().list_objects_v2(Bucket=BUCKET).get("Contents", [])}


def state_block(project) -> dict:
    return yaml.safe_load((project.root / "envs" / "t1.yaml").read_text())["state"]


@pytest.fixture
def scripted(project):
    project.ws.component(script_component("app"))
    return project


def test_local_to_s3(scripted):
    scripted.env({"app": {"src": "app"}})
    scripted.trusted_up()
    moved = scripted.demo("migrate-state", "-e", "t1", "--to", "s3", "--config", f"bucket={BUCKET}", "-y")
    assert "Moved 0 stages" in moved.output and "now uses s3 (bucket=demo-state-test)" in moved.output
    assert state_block(scripted) == S3_STATE
    assert keys() == {"t1/_demo/status.json", "t1/_demo/env.lock"}
    assert s3().get_bucket_versioning(Bucket=BUCKET)["Status"] == "Enabled"
    stages = json.loads(s3().get_object(Bucket=BUCKET, Key="t1/_demo/status.json")["Body"].read())["stages"]
    assert stages["app.only"]["state"] == "done"

    (scripted.build() / "status.json").unlink()  # now the bucket is where progress comes from
    assert scripted.demo("up", "-e", "t1", "--skip-checks").ran() == []


def test_s3_to_local_keeps_the_bucket_as_a_backup(scripted):
    scripted.env({"app": {"src": "app"}}, state=S3_STATE)
    scripted.trusted_up()
    before = keys()
    scripted.demo("migrate-state", "-e", "t1", "--to", "local", "-y")
    assert state_block(scripted) == {"backend": "local"}
    assert keys() == before
    assert scripted.states() == {"app.only": "done"}
    assert scripted.demo("up", "-e", "t1", "--skip-checks").ran() == []


def test_the_file_keeps_its_comments(scripted):
    path = scripted.env({"app": {"src": "app"}})
    path.write_text("# my demo\n" + path.read_text().replace("network:", "# the network\nnetwork:"))
    scripted.demo("migrate-state", "-e", "t1", "--to", "s3", "--config", f"bucket={BUCKET}", "-y")
    text = path.read_text()
    assert text.startswith("# my demo\n") and "# the network\nnetwork:" in text


def test_declining_changes_nothing(scripted):
    path = scripted.env({"app": {"src": "app"}})
    before = path.read_text()
    scripted.demo("migrate-state", "-e", "t1", "--to", "s3", "--config", f"bucket={BUCKET}", stdin="n\n", expect=1)
    assert path.read_text() == before
    assert s3().list_buckets()["Buckets"] == []  # the bucket is made only once it is agreed
    assert not (scripted.build() / "lock").exists()


def test_a_target_that_already_holds_state_is_refused(project):
    """toy-net.vpc has state here and in the bucket: nothing is copied over it."""
    project.env({"toy-net": {"src": "toy-net"}})
    local_state = project.build() / "state" / "toy-net" / "vpc.tfstate"
    local_state.parent.mkdir(parents=True)
    local_state.write_text('{"version": 4}')
    s3().create_bucket(Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": "us-east-2"})
    s3().put_object(Bucket=BUCKET, Key="t1/toy-net/vpc/terraform.tfstate", Body=b"{}")
    refused = project.demo("migrate-state", "-e", "t1", "--to", "s3", "--config", f"bucket={BUCKET}", "-y", expect=1)
    assert "s3 (bucket=demo-state-test) already holds state for toy-net.vpc; move or delete it first" in refused.output
    assert state_block(project) == {"backend": "local"}
    assert not (project.build() / "lock").exists()


def test_a_stage_with_no_state_is_not_moved(project):
    project.env({"toy-net": {"src": "toy-net"}})
    moved = project.demo("migrate-state", "-e", "t1", "--to", "s3", "--config", f"bucket={BUCKET}", "-y")
    assert "State in local: none" in moved.output and "Moved 0 stages" in moved.output


@pytest.mark.parametrize(
    "args, message",
    [
        (["--to", "local"], "state is already in local"),
        (["--to", "s3"], "the s3 backend needs a bucket name"),
        (["--to", "s3", "--config", "bucket"], "--config 'bucket': expected KEY=VALUE"),
    ],
)
def test_refused_targets(scripted, args, message):
    scripted.env({"app": {"src": "app"}})
    assert message in scripted.demo("migrate-state", "-e", "t1", *args, "-y", expect=1).output


def test_the_ttl_record_goes_with_the_state(scripted):
    scripted.env({"app": {"src": "app"}}, ttl="8h")
    scripted.trusted_up()
    local = json.loads((scripted.build() / "ttl.json").read_text())
    scripted.demo("migrate-state", "-e", "t1", "--to", "s3", "--config", f"bucket={BUCKET}", "-y")
    assert json.loads(s3().get_object(Bucket=BUCKET, Key="t1/_demo/ttl.json")["Body"].read()) == local


def test_a_ttl_moved_to_local_state_is_torn_down_locally(scripted, codebuild):
    scripted.env({"app": {"src": "app"}}, state=S3_STATE, ttl="8h")
    scripted.trusted_up()
    assert json.loads(s3().get_object(Bucket=BUCKET, Key="t1/_demo/ttl.json")["Body"].read())["teardown"] == "aws"
    scripted.demo("migrate-state", "-e", "t1", "--to", "local", "-y")
    assert json.loads((scripted.build() / "ttl.json").read_text())["teardown"] == "local"
    assert "the file says" not in scripted.demo("up", "-e", "t1", "--skip-checks").output
