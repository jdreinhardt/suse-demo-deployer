"""The state bucket, and the progress, run lock and env.lock kept beside the state in S3."""

import json
import os
import socket

import boto3
import pytest
from botocore.exceptions import ClientError
from builders import script_component

from suse_demo import aws, backend
from suse_demo.errors import DemoError

BUCKET = "demo-state-test"


def s3(region="us-east-2"):
    return boto3.client("s3", region_name=region)


@pytest.fixture
def env(workspace):
    workspace.component(script_component("app"))
    path = workspace.env({"app": {"src": "app"}}, state={"backend": "s3", "config": {"bucket": BUCKET}})
    return workspace.load(path, check=False)


# --- The bucket ---------------------------------------------------------------------


@pytest.mark.parametrize("region", ["us-east-2", "us-east-1"])
def test_the_state_bucket_is_created_versioned_and_private(env, region):
    assert aws.ensure_bucket(env, BUCKET, region) is True
    client = s3(region)
    assert client.get_bucket_versioning(Bucket=BUCKET)["Status"] == "Enabled"
    block = client.get_public_access_block(Bucket=BUCKET)["PublicAccessBlockConfiguration"]
    assert block == {"BlockPublicAcls": True, "IgnorePublicAcls": True, "BlockPublicPolicy": True, "RestrictPublicBuckets": True}
    location = client.get_bucket_location(Bucket=BUCKET)["LocationConstraint"]
    assert location == (None if region == "us-east-1" else region)
    assert aws.ensure_bucket(env, BUCKET, region) is False  # already there


def test_a_bucket_this_account_cannot_reach_is_refused(env, clients):
    class Forbidden:
        def head_bucket(self, Bucket):
            raise ClientError({"Error": {"Code": "403", "Message": "Forbidden"}}, "HeadBucket")

    clients.add("s3", Forbidden())
    with pytest.raises(DemoError, match=f"state bucket {BUCKET} exists but is not accessible \\(403\\); is it in another account"):
        aws.ensure_bucket(env, BUCKET, "us-east-2")


def test_prepare_says_when_it_created_the_bucket(env):
    note = backend.Backend(env).prepare()
    assert note == f"created state bucket {BUCKET} (versioned, private)"
    assert backend.Backend(env).prepare() is None


# --- Progress ---------------------------------------------------------------------------


@pytest.fixture
def store(env):
    aws.ensure_bucket(env, BUCKET, "us-east-2")
    found = backend.Backend(env).store()
    assert isinstance(found, backend.S3Store)
    return found


def test_progress_is_kept_in_the_bucket_and_cached(store, env):
    assert store.load() == {}
    data = {"stages": {"app.only": {"state": "done"}}}
    store.save(data)
    stored = s3().get_object(Bucket=BUCKET, Key="t1/_demo/status.json")["Body"].read()
    assert json.loads(stored) == data
    assert json.loads(env.paths.status.read_text()) == data


def test_another_machine_reads_the_progress_from_the_bucket(store, env):
    store.save({"stages": {"app.only": {"state": "done"}}})
    env.paths.status.unlink()  # a machine that has never run this environment
    assert store.load() == {"stages": {"app.only": {"state": "done"}}}
    assert env.paths.status.exists()


def test_the_bucket_wins_over_a_stale_cache(store, env):
    store.save({"stages": {"app.only": {"state": "done"}}})
    env.paths.status.write_text(json.dumps({"stages": {}}))
    assert store.load()["stages"] == {"app.only": {"state": "done"}}


def test_progress_before_the_bucket_exists_is_empty(env):
    assert backend.Backend(env).store().load() == {}


# --- The run lock --------------------------------------------------------------------------


def test_one_run_at_a_time(store, env):
    store.acquire("up")
    holder = json.loads(s3().get_object(Bucket=BUCKET, Key="t1/_demo/lock")["Body"].read())
    assert holder["command"] == "up" and holder["host"] == socket.gethostname() and holder["pid"] == os.getpid()
    other = backend.Backend(env).store()
    with pytest.raises(DemoError, match=f"environment is locked by 'up' on {socket.gethostname()} \\(pid {os.getpid()}\\)"):
        other.acquire("down")
    store.release()
    other.acquire("down")
    other.release()


def test_a_lock_left_in_the_bucket_is_never_taken_over(store, env):
    """Unlike the local lock, there is no telling from here whether its run is alive."""
    s3().put_object(Bucket=BUCKET, Key="t1/_demo/lock", Body=json.dumps({"host": socket.gethostname(), "pid": 0, "command": "up"}))
    with pytest.raises(DemoError, match="suse-demo unlock"):
        store.acquire("up")
    assert store.force_release() is True
    assert store.force_release() is False
    store.acquire("up")


def test_the_holder_is_read_from_the_bucket(store, env):
    assert store.holder() is None
    store.acquire("up")
    other = backend.Backend(env).store()  # another screen, or another machine
    assert (other.holder()["command"], backend.run_alive(other.holder())) == ("up", True)
    store.release()
    assert other.holder() is None
    s3().put_object(Bucket=BUCKET, Key="t1/_demo/lock", Body=b"not json")
    assert other.holder() == {} and backend.run_alive({}) is None


def test_release_leaves_a_lock_another_run_took_after_an_unlock(store, env):
    store.acquire("up")
    assert store.force_release() is True  # someone ran unlock while it was going
    other = backend.Backend(env).store()
    other.acquire("down")
    store.release()  # the first run ends: the lock is no longer its own
    assert other.holder()["command"] == "down"
    other.release()
    assert other.holder() is None


def test_an_unreadable_lock_still_refuses(store):
    s3().put_object(Bucket=BUCKET, Key="t1/_demo/lock", Body=b"not json")
    with pytest.raises(
        DemoError,
        match="^environment is locked, and its lock cannot be read to say by what. If no run is going, release it with 'suse-demo unlock'.$",
    ):
        store.acquire("up")


# --- env.lock in the backend -------------------------------------------------------------------


def test_env_lock_lives_beside_the_state(store):
    shared = store.shared_lock
    assert shared.where == f"s3://{BUCKET}/t1/_demo/env.lock"
    assert shared.read() is None
    store.write_lock("resolved: {}\n")
    assert shared.read() == "resolved: {}\n"


def test_no_bucket_yet_means_no_shared_env_lock(env):
    assert backend.SharedLock(s3(), BUCKET, "t1").read() is None


def test_an_unreadable_env_lock_stops_the_load(env):
    class Denied:
        def get_object(self, Bucket, Key):
            raise ClientError({"Error": {"Code": "AccessDenied", "Message": "no"}}, "GetObject")

    with pytest.raises(DemoError, match=f"could not read s3://{BUCKET}/t1/_demo/env.lock \\(AccessDenied\\)"):
        backend.SharedLock(Denied(), BUCKET, "t1").read()


def test_only_an_s3_backend_shares_env_lock():
    raw = {"name": "t1", "aws": {"region": "us-east-2"}}
    assert backend.shared_lock({**raw, "state": {"backend": "local"}}) is None
    assert backend.shared_lock({**raw, "state": {"backend": "s3"}}) is None  # no bucket: the schema refuses it elsewhere
    found = backend.shared_lock({**raw, "state": {"backend": "s3", "config": {"bucket": BUCKET, "region": "eu-west-1"}}})
    assert found.where == f"s3://{BUCKET}/t1/_demo/env.lock"
    assert found.s3.meta.region_name == "eu-west-1"
