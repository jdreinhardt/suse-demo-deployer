"""suse-demo logs: finding a stage's log, its last run, and following it (logs.py)."""

import pytest

from suse_demo import logs
from suse_demo.errors import DemoError

RUNS = "===== 2026-12-10 09:00 up app.only\nfirst\n===== 2026-12-10 10:00 up app.only\nsecond\nthird\n"


@pytest.fixture
def folder(tmp_path):
    for name in ("app.only", "app.only.plan", "web.server", "web.configure", "_tool"):
        (tmp_path / f"{name}.log").write_text(RUNS)
    return tmp_path


def test_the_logs_are_listed_by_name_with_the_tools_last(folder):
    assert [logs.name_of(p) for p in logs.available(folder)] == ["app.only", "app.only.plan", "web.configure", "web.server", "tool"]


@pytest.mark.parametrize(
    ("wanted", "file"),
    [("app.only", "app.only.log"), ("app.only.plan", "app.only.plan.log"), ("app", "app.only.log"), ("tool", "_tool.log")],
)
def test_a_log_is_named_by_stage_plan_component_or_tool(folder, wanted, file):
    assert logs.find(folder, wanted) == folder / file


def test_a_stage_that_has_not_run_is_found_for_following(folder):
    assert logs.find(folder, "web.reachable", ["web.reachable"]) == folder / "web.reachable.log"


def test_an_unclear_or_unknown_log_lists_the_choices(folder, tmp_path):
    with pytest.raises(DemoError, match="web has logs for web.configure, web.server: name one"):
        logs.find(folder, "web")
    with pytest.raises(DemoError, match="no log 'db'; there are app.only"):
        logs.find(folder, "db")
    with pytest.raises(DemoError, match="nothing has run on this machine"):
        logs.find(tmp_path / "none", "db")


def test_the_last_run_starts_at_its_header():
    assert logs.last_run(RUNS) == "===== 2026-12-10 10:00 up app.only\nsecond\nthird\n"
    assert logs.last_run("no header\n") == "no header\n"
    # An up that found the stage done wrote only its header: the run before is shown.
    assert logs.last_run(RUNS + "===== 2026-12-10 11:00 up app.only\n") == "===== 2026-12-10 10:00 up app.only\nsecond\nthird\n"


def test_following_prints_what_is_added_and_waits_for_a_new_log(tmp_path):
    path = tmp_path / "app.only.log"
    written: list[str] = []
    steps = iter(
        [
            lambda: path.write_text("one\n"),  # the log appears
            lambda: path.open("a").write("two\n"),
            lambda: path.write_text("new\n"),  # replaced: from the top again
        ]
    )

    def sleep(_seconds):
        next(steps, lambda: None)()

    rounds = iter(range(8))
    logs.follow(path, written.append, keep_going=lambda: next(rounds, None) is not None, sleep=sleep)
    assert "".join(written) == "one\ntwo\nnew\n"
