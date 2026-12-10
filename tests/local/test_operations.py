"""operations.py driven directly, as the TUI drives it: a reporter in place of
the terminal, and the status hook a dashboard follows a run by."""

import io

from rich.console import Console

from suse_demo import operations


def reporter(answer: bool = True) -> tuple[operations.Reporter, list[str], io.StringIO]:
    asked: list[str] = []
    out = io.StringIO()
    console = Console(file=out, width=200)

    def confirm(question: str) -> bool:
        asked.append(question)
        return answer

    return operations.Reporter(console, console, confirm), asked, out


def test_up_reports_each_stage_as_it_changes(project):
    project.env()
    project.demo("trust", "-e", "t1", "-y")
    r, _, out = reporter()
    seen: list[tuple[str, str | None]] = []
    ok, env = operations.up(r, "t1", skip_checks=True, on_status=lambda sid, entry: seen.append((sid, entry and entry["state"])))
    assert ok and env.name == "t1"
    assert seen == [
        ("toy-net.vpc", "running"),
        ("toy-net.vpc", "done"),
        ("toy-app.prepare", "running"),
        ("toy-app.prepare", "done"),
        ("toy-app.configure", "running"),
        ("toy-app.configure", "done"),
        ("toy-app.check", "skipped"),
    ]
    assert "▶ toy-net.vpc" in out.getvalue()  # run lines go to the reporter's console

    removed: list[tuple[str, str | None]] = []
    result = operations.down(r, "t1", yes=True, on_status=lambda sid, entry: removed.append((sid, entry)))
    assert result is not None and result[0] and result[1] == ["toy-app", "toy-net"]
    assert {sid for sid, entry in removed if entry is None} == {"toy-net.vpc", "toy-app.prepare", "toy-app.configure", "toy-app.check"}


def test_down_asks_through_the_reporter(project):
    project.env()
    project.trusted_up()
    r, asked, _ = reporter(answer=False)
    assert operations.down(r, "t1") is None
    assert asked == ["Destroy toy-app, toy-net in t1 (us-east-2)?"]
    assert project.states()["toy-net.vpc"] == "done"  # nothing was touched


def test_rows_for_status_and_list(project):
    project.env()
    project.trusted_up()
    r, _, _ = reporter()
    env = operations.load(r, "t1", check=False)
    from suse_demo.runner import Session

    session = Session(env, r.out)
    session.load_status()
    rows = {row.stage: row.state for row in operations.stage_rows(env, session.status)}
    session.close()
    assert rows == {"toy-net.vpc": "done", "toy-app.prepare": "done", "toy-app.configure": "done", "toy-app.check": "skipped"}
    (listed,) = operations.env_rows(project.root / "envs", r.out)
    assert (listed.name, listed.components, listed.error, listed.status_error) == ("t1", "toy-net, toy-app", None, None)
    assert "3 done" in listed.progress and "1 skipped" in listed.progress
    assert operations.unlock(r, "t1") is False


def test_the_list_falls_back_to_the_cached_progress_without_aws(project):
    project.env(state={"backend": "s3", "config": {"bucket": "a-bucket"}})  # every boto3 client fails here
    quiet = Console(file=io.StringIO())
    (row,) = operations.env_rows(project.root / "envs", quiet)
    assert row.status_error and row.status_error.startswith("status unavailable")
    project.build().mkdir(parents=True)
    (project.build() / "status.json").write_text('{"stages": {"toy-net.vpc": {"state": "done"}}, "updated": "2026-12-01T10:00:00"}')
    (row,) = operations.env_rows(project.root / "envs", quiet)
    assert (row.progress, row.updated, row.status_error) == ("1 done (cached)", "2026-12-01 10:00", None)


def gone_pid() -> int:
    """A pid that ran on this machine and has ended."""
    import subprocess

    child = subprocess.Popen(["true"])
    child.wait()
    return child.pid


def left_running(project, lock: dict | None) -> operations.EnvRow:
    """t1 as a run leaves it when its process dies mid-stage: a stage still
    running, and (or not) its lock."""
    import json
    import socket

    project.env()
    project.trusted_up()
    status = json.loads((project.build() / "status.json").read_text())
    status["stages"]["toy-app.configure"]["state"] = "running"
    (project.build() / "status.json").write_text(json.dumps(status))
    if lock is not None:
        (project.build() / "lock").write_text(
            json.dumps({"host": socket.gethostname(), "command": "up", "since": "2026-12-09T10:00:00+0000", **lock})
        )
    (row,) = operations.env_rows(project.root / "envs", Console(file=io.StringIO()))
    return row


def test_a_run_that_died_leaves_a_stale_lock(project):
    row = left_running(project, {"pid": gone_pid()})
    assert row.lock_alive is False and row.run_died
    assert row.status == "stopped (run died)"
    assert row.lock_note == "stale"
    assert "that process is gone. Up resumes" in operations.lock_advice(row.lock, row.lock_alive, row.run_died)
    listed = project.demo("list").output
    assert "stopped (run died)" in listed and "stale" in listed and "t1: Locked by 'up' on " in listed


def test_a_run_that_died_without_its_lock(project):
    row = left_running(project, None)
    assert row.run_died and row.lock is None and row.lock_note == ""
    assert operations.lock_advice(row.lock, row.lock_alive, row.run_died).startswith("A run stopped without finishing")


def test_a_run_going_here_or_elsewhere_is_running(project):
    import os

    here = left_running(project, {"pid": os.getpid()})
    assert (here.status, here.lock_alive, here.lock_note) == ("running", True, "up here")
    (project.build() / "lock").write_text('{"host": "elsewhere", "pid": 1, "command": "down"}')
    (there,) = operations.env_rows(project.root / "envs", Console(file=io.StringIO()))
    assert (there.status, there.lock_alive, there.lock_note) == ("running", None, "down on elsewhere")
    (project.build() / "lock").write_text("not json")
    (unreadable,) = operations.env_rows(project.root / "envs", Console(file=io.StringIO()))
    assert (unreadable.status, unreadable.lock_note) == ("running", "unreadable")


def test_list_says_status_in_words(project):
    project.env()
    assert "not deployed" in project.demo("list").output
    project.trusted_up()
    listed = project.demo("list").output
    assert " up " in listed and "lock" not in listed  # no lock column while nothing holds one


def test_a_refused_run_closes_its_session(project, monkeypatch):
    """The TUI is one process: a run refused before it starts must not leave its log open."""
    import pytest

    from suse_demo import runner
    from suse_demo.errors import DemoError

    opened: list[runner.Session] = []
    real_init = runner.Session.__init__

    def tracking_init(self, *args, **kwargs):
        real_init(self, *args, **kwargs)
        opened.append(self)

    monkeypatch.setattr(runner.Session, "__init__", tracking_init)
    project.env()
    project.demo("trust", "-e", "t1", "-y")
    r, _, _ = reporter()
    with pytest.raises(DemoError, match="--until nope"):
        operations.up(r, "t1", until="nope", skip_checks=True)
    with pytest.raises(DemoError, match="not in"):
        operations.down(r, "t1", components=["nope"], yes=True)
    assert len(opened) == 2 and all(s.tool_log.closed for s in opened)
