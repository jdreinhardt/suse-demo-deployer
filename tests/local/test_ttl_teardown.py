"""suse-demo ttl teardown: an expired environment torn down from its snapshot,
the way a build in AWS will, with real OpenTofu on the toy components.

A build in AWS shares the environment's state through the s3 backend. Here the
backend is local, so the snapshot's .build/ is a link to the project's, which
stands in for that sharing."""

import io
import json
import os
import socket
from datetime import UTC, datetime, timedelta

import pytest
from rich.console import Console

from suse_demo import operations, paths, snapshot


def reporter() -> tuple[operations.Reporter, io.StringIO]:
    out = io.StringIO()
    console = Console(file=out, width=200)
    return operations.Reporter(console, console, lambda question: True), out


def without_the_secret(project) -> None:
    """toy-net passes a secret to OpenTofu, which a teardown in AWS cannot read;
    this gives it a plain value instead."""
    data = project.component_yaml("toy-net")
    data.pop("secrets", None)
    data["stages"]["vpc"]["action"]["terraform"]["vars"]["token"] = "not-a-secret"
    project.write_component_yaml("toy-net", data)


def record(project) -> dict | None:
    path = project.build() / "ttl.json"
    return json.loads(path.read_text()) if path.exists() else None


def expire_now(project) -> None:
    data = record(project)
    data["expires"] = (datetime.now(UTC) - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    (project.build() / "ttl.json").write_text(json.dumps(data))


@pytest.fixture
def deployed(project, tmp_path):
    """t1 up with an 8h TTL, and its snapshot: (the snapshot folder, its manifest)."""
    without_the_secret(project)
    project.env(ttl="8h")
    project.trusted_up()
    r, _ = reporter()
    folder = tmp_path / "snap"
    manifest = operations.ttl_snapshot(r, "t1", folder)
    (folder / ".build").symlink_to(project.build().parent)
    return folder, manifest


def test_an_expired_environment_is_torn_down_from_its_snapshot(project, deployed, tmp_path):
    folder, manifest = deployed
    expire_now(project)
    (paths.config_dir() / "trust.json").unlink()  # the hashes approve the code, not this machine's trust
    project.ws.key.unlink()  # and a build in AWS has no SSH key
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    out = project.demo("ttl", "teardown", "--snapshot", str(folder), "--manifest", f"@{tmp_path / 'manifest.json'}").output
    assert "Teardown: destroyed." in out
    assert project.states() == {} and record(project) is None
    assert "toy-net.vpc" in out and "destroyed" in out


def test_nothing_happens_before_the_expiry(project, deployed):
    folder, manifest = deployed
    r, out = reporter()
    assert operations.ttl_teardown(r, folder, manifest) == "not expired"
    assert "nothing to do yet" in out.getvalue()
    assert project.states()["toy-net.vpc"] == "done"


def test_a_cleared_ttl_is_left_alone(project, deployed):
    folder, manifest = deployed
    expire_now(project)
    project.demo("ttl", "clear", "-e", "t1")
    r, _ = reporter()
    assert operations.ttl_teardown(r, folder, manifest) == "no ttl"
    assert project.states()["toy-net.vpc"] == "done"


def test_a_tampered_snapshot_runs_nothing(project, deployed):
    folder, manifest = deployed
    expire_now(project)
    with open(folder / "components" / "toy-app.tar.gz", "ab") as archive:
        archive.write(b"\0")
    r, _ = reporter()
    with pytest.raises(snapshot.SnapshotError, match="toy-app.tar.gz: its content is not what was approved"):
        operations.ttl_teardown(r, folder, manifest)
    assert project.states()["toy-net.vpc"] == "done" and not (folder / "unpacked").exists()


def test_a_teardown_that_needs_secrets_is_refused_and_says_so(project, tmp_path):
    project.env(ttl="8h")  # toy-net as it is: its OpenTofu stage reads a secret
    project.trusted_up()
    r, out = reporter()
    folder = tmp_path / "snap"
    manifest = operations.ttl_snapshot(r, "t1", folder)
    (folder / ".build").symlink_to(project.build().parent)
    expire_now(project)
    assert operations.ttl_teardown(r, folder, manifest) == "refused"
    assert "needs secrets that only this machine can read (token)" in out.getvalue()
    assert record(project)["last_run"]["result"] == "refused"
    assert "teardown at" in project.demo("ttl", "show", "-e", "t1").output
    assert project.states()["toy-net.vpc"] == "done"


def hold_the_lock(project) -> None:
    """The lock a run on this machine holds while it is going."""
    holder = {"host": socket.gethostname(), "pid": os.getpid(), "command": "up", "since": "2026-12-10T09:00:00+0000", "run": "x"}
    (project.build() / "lock").write_text(json.dumps(holder))


def test_a_teardown_waits_for_a_run_and_then_gives_up(project, deployed):
    folder, manifest = deployed
    expire_now(project)
    hold_the_lock(project)
    waits: list[float] = []
    r, out = reporter()
    assert operations.ttl_teardown(r, folder, manifest, wait=0, poll=1, sleep=waits.append) == "gave up"
    assert "stayed locked" in out.getvalue() and "by 'up' on" in out.getvalue()
    assert record(project)["last_run"]["result"] == "gave up"
    assert project.states()["toy-net.vpc"] == "done"


def test_an_extension_made_while_it_waits_wins(project, deployed):
    folder, manifest = deployed
    expire_now(project)
    hold_the_lock(project)

    def meanwhile(seconds: float) -> None:  # the run finishes, and someone extends the TTL
        project.demo("ttl", "extend", "-e", "t1", "1d")
        (project.build() / "lock").unlink()

    r, _ = reporter()
    assert operations.ttl_teardown(r, folder, manifest, wait=600, poll=1, sleep=meanwhile) == "not expired"
    assert project.states()["toy-net.vpc"] == "done"
    assert not (project.build() / "lock").exists()  # its own lock is released


# --- The second try, and the webhook --------------------------------------------------


def with_webhook(project) -> None:
    """The record as an up that set up a webhook leaves it (ttl_notify.py)."""
    data = record(project)
    data["webhook"] = True
    (project.build() / "ttl.json").write_text(json.dumps(data))


def fails_first(work) -> bool:
    """A run whose first down fails, as one does while AWS still holds what a load balancer used."""
    fails_first.calls += 1
    return False if fails_first.calls == 1 else work()


def test_a_failed_down_is_tried_once_more_and_the_webhook_hears_each_step(project, deployed):
    folder, manifest = deployed
    expire_now(project)
    with_webhook(project)
    fails_first.calls = 0
    waits: list[float] = []
    sent: list[dict] = []
    r, out = reporter()
    outcome = operations.ttl_teardown(r, folder, manifest, run=fails_first, sleep=waits.append, notify=sent.append)
    assert outcome == "destroyed" and waits == [operations.RETRY_WAIT] and project.states() == {}
    assert "trying once more in 10m" in out.getvalue()
    assert [d["event"] for d in sent] == ["retrying", "destroyed"]
    assert "torn down by its TTL on the second try" in sent[1]["text"] and sent[1]["env"] == "t1"


def test_a_down_that_fails_twice_is_reported_with_what_to_run(project, deployed):
    folder, manifest = deployed
    expire_now(project)
    with_webhook(project)
    sent: list[dict] = []
    r, _ = reporter()
    outcome = operations.ttl_teardown(r, folder, manifest, run=lambda work: False, sleep=lambda s: None, notify=sent.append)
    assert outcome == "failed"
    assert [d["event"] for d in sent] == ["retrying", "failed"]
    assert "suse-demo down -e t1" in sent[1]["text"] and "suse-demo sweep -e t1 --delete" in sent[1]["text"]
    assert "twice, 10m apart" in record(project)["last_run"]["message"]


def test_an_extension_during_the_wait_stops_the_second_try(project, deployed):
    folder, manifest = deployed
    expire_now(project)
    r, _ = reporter()

    def extended(seconds):
        project.demo("ttl", "extend", "-e", "t1", "2h")

    assert operations.ttl_teardown(r, folder, manifest, run=lambda work: False, sleep=extended) == "not expired"


def test_without_a_webhook_nothing_is_sent_and_a_webhook_that_fails_is_only_noted(project, deployed):
    from suse_demo.errors import DemoError

    folder, manifest = deployed
    expire_now(project)
    sent: list[dict] = []
    r, _ = reporter()
    assert operations.ttl_teardown(r, folder, manifest, notify=sent.append) == "destroyed" and sent == []

    project.trusted_up()
    expire_now(project)
    with_webhook(project)

    def refused(data):
        raise DemoError("EventBridge did not take the notification: AccessDenied")

    r, out = reporter()
    assert operations.ttl_teardown(r, folder, manifest, notify=refused) == "destroyed"
    assert "The webhook was not told: EventBridge did not take the notification" in out.getvalue()
