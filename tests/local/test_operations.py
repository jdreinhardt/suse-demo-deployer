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
