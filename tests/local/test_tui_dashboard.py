"""The environment screen, driven headless with Textual's Pilot: real runs on
the toy components through operations.py, followed live through on_status."""

from __future__ import annotations

import asyncio
from pathlib import Path

from textual.widgets import Button, Checkbox, DataTable, RichLog

from suse_demo.tui.app import DemoApp
from suse_demo.tui.environment import EnvironmentScreen
from suse_demo.tui.modals import Confirm, TrustReview


def dashboard(env: str = "t1") -> DemoApp:
    return DemoApp(start="environment", env_name=env, envs=Path("envs"))


def states(screen: EnvironmentScreen) -> dict[str, str]:
    table = screen.query_one("#stages", DataTable)
    return {str(key.value): str(table.get_row(key)[1]) for key in table.rows}


def log(screen: EnvironmentScreen) -> str:
    return "\n".join(screen.transcript)


async def until(pilot, condition, timeout: float = 60) -> None:
    """Lets the app run until condition() holds."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not condition():
        assert loop.time() < deadline, "timed out"
        await pilot.pause(0.1)


async def start(pilot, action: str, skip_checks: bool = True) -> EnvironmentScreen:
    screen = pilot.app.screen
    await until(pilot, lambda: screen.env is not None)
    screen.query_one("#skip-checks", Checkbox).value = skip_checks  # the AWS checks would leave the local tier
    screen.query_one(f"#{action}", Button).press()
    await pilot.pause()
    return screen


def shown_text(widget) -> str:
    """What a Static shows, as plain text, whatever renderable it holds."""
    import io

    from rich.console import Console

    console = Console(width=200, file=io.StringIO(), record=True)
    console.print(widget.content)
    return console.export_text()


async def test_up_shows_each_stage_live_then_the_outputs(project, monkeypatch):
    project.env()
    project.demo("trust", "-e", "t1", "-y")
    seen: list[tuple[str, str]] = []
    shown = EnvironmentScreen.stage_changed

    def stage_changed(self, stage_id, entry):
        shown(self, stage_id, entry)
        seen.append((stage_id, states(self)[stage_id]))  # as the table shows it, on the app's thread

    monkeypatch.setattr(EnvironmentScreen, "stage_changed", stage_changed)
    app = dashboard()
    async with app.run_test(size=(160, 50)) as pilot:
        await until(pilot, lambda: app.screen.env is not None)
        assert set(states(app.screen).values()) == {"pending"}
        screen = await start(pilot, "up")
        await until(pilot, lambda: screen.running is None)
        await app.workers.wait_for_complete()
        await pilot.pause()
        final = states(screen)
        outputs = screen.outputs
    assert final == {"toy-net.vpc": "done", "toy-app.prepare": "done", "toy-app.configure": "done", "toy-app.check": "skipped"}
    assert seen == [
        ("toy-net.vpc", "running"),
        ("toy-net.vpc", "done"),
        ("toy-app.prepare", "running"),
        ("toy-app.prepare", "done"),
        ("toy-app.configure", "running"),
        ("toy-app.configure", "done"),
        ("toy-app.check", "skipped"),
    ]
    assert "/" in outputs["toy-app"]["show"]["Seen CIDR"]  # toy-net's cidr, passed on
    assert [h["host"] for h in outputs["toy-app"]["hosts"]] == ["toy"]
    assert project.states() == final


async def test_a_failure_is_shown_and_up_resumes(project):
    project.env()
    project.demo("trust", "-e", "t1", "-y")
    project.fail_flag.touch()
    app = dashboard()
    async with app.run_test(size=(160, 50)) as pilot:
        screen = await start(pilot, "up")
        await until(pilot, lambda: screen.running is None)
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert states(screen)["toy-app.prepare"] == "failed"
        assert states(screen)["toy-net.vpc"] == "done"
        assert "toy-app.prepare" in log(screen)
        project.fail_flag.unlink()
        screen.query_one("#up", Button).press()
        await pilot.pause()
        await until(pilot, lambda: screen.running is None)
        await app.workers.wait_for_complete()
        assert states(screen)["toy-app.configure"] == "done"


async def test_stop_leaves_the_stage_interrupted(project):
    spec = project.component_yaml("toy-app")
    spec["stages"]["check"]["retry"] = {"timeout": "5m", "interval": "1s"}
    project.write_component_yaml("toy-app", spec)
    project.env({"toy-net": {"src": "toy-net"}, "toy-app": {"src": "toy-app", "url": "http://127.0.0.1:9/"}})
    project.demo("trust", "-e", "t1", "-y")
    app = dashboard()
    async with app.run_test(size=(160, 50)) as pilot:
        screen = await start(pilot, "up")
        await until(pilot, lambda: states(screen)["toy-app.check"] == "running")
        assert not screen.query_one("#stop", Button).disabled
        screen.query_one("#stop", Button).press()
        await until(pilot, lambda: screen.running is None, timeout=30)
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert states(screen)["toy-app.check"] == "interrupted"
    assert project.states()["toy-app.check"] == "interrupted"
    assert not (project.build() / "lock").exists()  # released, so a terminal run may start


async def test_down_asks_first_and_cancelling_touches_nothing(project):
    project.env()
    project.trusted_up()
    app = dashboard()
    async with app.run_test(size=(160, 50)) as pilot:
        screen = await start(pilot, "down")
        await until(pilot, lambda: isinstance(app.screen, Confirm) and app.screen.is_mounted)
        assert "Destroy toy-app, toy-net in t1 (us-east-2)?" in app.screen.question
        app.screen.query_one("#no", Button).press()
        await until(pilot, lambda: screen.running is None)
        assert project.states()["toy-net.vpc"] == "done"

        screen.query_one("#down", Button).press()
        await until(pilot, lambda: isinstance(app.screen, Confirm) and app.screen.is_mounted)
        app.screen.query_one("#yes", Button).press()
        await until(pilot, lambda: screen.running is None)
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert set(states(screen).values()) == {"pending"}
    assert project.states() == {}


async def test_an_untrusted_component_is_reviewed_before_up(project):
    project.env()
    app = dashboard()
    async with app.run_test(size=(160, 50)) as pilot:
        screen = await start(pilot, "up")
        await until(pilot, lambda: isinstance(app.screen, TrustReview) and app.screen.is_mounted)
        assert app.screen.name_ in ("toy-net", "toy-app")
        app.screen.query_one("#no", Button).press()
        await until(pilot, lambda: screen.running is None)
        await app.workers.wait_for_complete()
        assert "not trusted" in log(screen)
    assert project.states() == {}  # nothing ran


async def test_validate_reports_into_the_log(project):
    project.env()
    project.demo("trust", "-e", "t1", "-y")
    app = dashboard()
    async with app.run_test(size=(160, 50)) as pilot:
        screen = await start(pilot, "validate")
        await until(pilot, lambda: screen.running is None)
        await app.workers.wait_for_complete()
        assert screen.query_one("#log", RichLog).lines
        assert "validate t1" in log(screen)


async def test_without_aws_it_still_shows_the_plan(project):
    """An s3-backed environment while AWS cannot be reached (here: every boto3
    client fails, as the local tier makes it): the stages and what each waits
    for, from the file; progress unknown until a copy of it is cached here."""
    project.env(state={"backend": "s3", "config": {"bucket": "a-bucket"}})
    app = dashboard()
    async with app.run_test(size=(160, 50)) as pilot:
        screen = app.screen
        await until(pilot, lambda: screen.env is not None)
        assert states(screen) == dict.fromkeys(["toy-net.vpc", "toy-app.prepare", "toy-app.configure", "toy-app.check"], "unknown")
        table = screen.query_one("#stages", DataTable)
        assert str(table.get_row("toy-app.prepare")[2]) == "toy-net.vpc"  # waits for
        summary = str(screen.query_one("#env-summary").render())
        assert "AWS could not be reached" in summary and "Progress unknown" in summary

        cache = project.build() / "status.json"
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text('{"stages": {"toy-net.vpc": {"state": "done"}}, "updated": "2026-12-01T10:00:00"}')
        screen.action_refresh()
        await until(pilot, lambda: states(screen)["toy-net.vpc"] == "done")
        assert states(screen)["toy-app.prepare"] == "pending"
        assert "last copy, from 2026-12-01 10:00" in str(screen.query_one("#env-summary").render())


async def test_a_switched_off_component_s_stages_are_not_listed(project):
    """Its stages would only ever say "disabled"; the summary names it instead.
    Stages it ran before it was switched off stay, since down still undoes them."""
    project.env({"toy-net": {"src": "toy-net"}, "toy-app": {"src": "toy-app", "enabled": False}})
    app = dashboard()
    async with app.run_test(size=(160, 50)) as pilot:
        screen = app.screen
        await until(pilot, lambda: screen.env is not None)
        assert list(states(screen)) == ["toy-net.vpc"]
        assert "switched off: toy-app" in str(screen.query_one("#env-summary").render())

        cache = project.build() / "status.json"
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text('{"stages": {"toy-app.prepare": {"state": "done"}}}')
        screen.action_refresh()
        await until(pilot, lambda: "toy-app.prepare" in states(screen))
        assert states(screen)["toy-app.prepare"] == "done"


async def test_home_shows_each_environment_s_status_and_starts_up(project, monkeypatch):
    """The status column and the highlighted environment's stages come from
    the progress (here the cached copy); Up opens that environment's screen
    and starts there."""
    from suse_demo import operations
    from suse_demo.tui.home import Home

    up = operations.up
    monkeypatch.setattr(operations, "up", lambda *a, **k: up(*a, **{**k, "skip_checks": True}))  # the AWS checks would leave the local tier
    project.env()
    project.demo("trust", "-e", "t1", "-y")
    cache = project.build() / "status.json"
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text('{"stages": {"toy-net.vpc": {"state": "done"}}, "updated": "2026-12-01T10:00:00"}')
    app = DemoApp(start="home", envs=Path("envs"))
    async with app.run_test(size=(160, 50)) as pilot:
        home = app.screen
        await until(pilot, lambda: home.rows)
        table = home.query_one("#envs", DataTable)
        assert str(table.get_row_at(0)[1]) == "partly up (1 of 4 stages)"
        detail = shown_text(home.query_one("#env-stages"))
        assert "toy-net" in detail and "● vpc" in detail and "● prepare" in detail

        home.query_one("#up", Button).press()
        # The toy run can start and finish between two looks under load, so
        # wait for its end on the environment screen, not to catch it running.
        await until(pilot, lambda: isinstance(app.screen, EnvironmentScreen) and "t1 is up" in log(app.screen))
        screen = app.screen
        await until(pilot, lambda: screen.running is None)
        assert "▶ toy-app.prepare" in log(screen)  # it ran here, not on the home screen
        await pilot.press("escape")
        await until(pilot, lambda: isinstance(app.screen, Home) and str(table.get_row_at(0)[1]) == "up")


async def test_leaving_before_the_read_finishes_drops_it(project, monkeypatch):
    """Escape while the environment screen still reads (AWS can be slow): the
    late result is dropped, not drawn on a screen whose widgets are going."""
    import threading

    from suse_demo.tui import bridge, environment
    from suse_demo.tui.home import Home

    project.env()
    release, handing, handed = threading.Event(), threading.Event(), threading.Event()
    shown: list[EnvironmentScreen] = []
    problems: list[BaseException] = []
    load, deliver, back, show = environment.load_environment, bridge.deliver, EnvironmentScreen.action_back, EnvironmentScreen.show

    def slow_load(*args, **kwargs):
        release.wait(30)
        return load(*args, **kwargs)

    def watched_deliver(screen, callback, *args):
        if not isinstance(screen, EnvironmentScreen):
            return deliver(screen, callback, *args)
        handing.set()
        try:
            deliver(screen, callback, *args)
        except BaseException as exc:
            problems.append(exc)
            raise
        finally:
            handed.set()

    def back_as_the_read_ends(self):
        back(self)  # off the screen stack at once; its widgets go a moment later
        release.set()
        handing.wait(30)  # the read hands its result over in that moment

    def watched_show(self, *args, **kwargs):
        shown.append(self)
        show(self, *args, **kwargs)

    monkeypatch.setattr(environment, "load_environment", slow_load)
    monkeypatch.setattr(bridge, "deliver", watched_deliver)
    monkeypatch.setattr(EnvironmentScreen, "action_back", back_as_the_read_ends)
    monkeypatch.setattr(EnvironmentScreen, "show", watched_show)
    app = DemoApp(start="home", envs=Path("envs"))
    async with app.run_test(size=(160, 50)) as pilot:
        home = app.screen
        await until(pilot, lambda: home.rows)
        home.query_one("#open", Button).press()
        await until(pilot, lambda: isinstance(app.screen, EnvironmentScreen) and app.screen.is_mounted)
        await pilot.press("escape")
        await until(pilot, lambda: isinstance(app.screen, Home) and handed.is_set())
        await pilot.pause()
    assert shown == [] and problems == []


async def test_quit_is_refused_while_a_run_asks(project):
    """Ctrl+Q while down asks Destroy? leaves the question up; answered, quit works."""
    project.env()
    project.trusted_up()
    app = dashboard()
    async with app.run_test(size=(160, 50)) as pilot:
        screen = await start(pilot, "down")
        await until(pilot, lambda: isinstance(app.screen, Confirm) and app.screen.is_mounted)
        await pilot.press("ctrl+q")
        await pilot.pause()
        assert app.is_running and isinstance(app.screen, Confirm)
        app.screen.query_one("#no", Button).press()
        await until(pilot, lambda: screen.running is None)
        await pilot.press("ctrl+q")
        await until(pilot, lambda: not app.is_running)
    assert project.states()["toy-net.vpc"] == "done"  # nothing destroyed


async def test_a_question_left_open_ends_with_the_app(project, monkeypatch):
    """A test that fails with a dialog open closes the app around a run still
    waiting for its answer: the wait ends as a no, rather than for ever."""
    import threading

    from suse_demo.tui import bridge

    project.env()
    project.trusted_up()
    returned = threading.Event()
    wait_for = bridge.wait_for

    def watched(*args):
        try:
            return wait_for(*args)
        finally:
            returned.set()

    monkeypatch.setattr(bridge, "wait_for", watched)
    app = dashboard()

    async def leave_the_question_open() -> None:
        async with app.run_test(size=(160, 50)) as pilot:
            await start(pilot, "down")
            await until(pilot, lambda: isinstance(app.screen, Confirm) and app.screen.is_mounted)
            app.exit()

    await asyncio.wait_for(leave_the_question_open(), 30)
    assert await asyncio.to_thread(returned.wait, 10)
    assert project.states()["toy-net.vpc"] == "done"  # the no destroyed nothing


async def test_estimate_fills_the_costs_tab_and_is_kept(project):
    from textual.widgets import TabbedContent

    from suse_demo import costs

    project.env()
    project.demo("trust", "-e", "t1", "-y")
    app = dashboard()
    async with app.run_test(size=(160, 50)) as pilot:
        screen = app.screen
        await until(pilot, lambda: screen.env is not None)
        assert "No estimate yet" in shown_text(screen.query_one("#costs"))
        screen.query_one("#estimate", Button).press()
        await pilot.pause()
        assert screen.query_one("#tabs", TabbedContent).active == "tab-costs"
        await until(pilot, lambda: screen.running is None)
        await app.workers.wait_for_complete()
        await pilot.pause()
        shown = shown_text(screen.query_one("#costs"))
        progress_hidden = not screen.query_one("#cost-progress").has_class("shown")
    assert "Estimated just now" in shown and "total" in shown and "Actual charges will vary" in shown
    assert progress_hidden
    assert "toy-net.vpc" in log(screen) and "tofu plan" in log(screen)
    assert (project.root / ".build" / "t1" / "estimate.json").exists()
    assert costs.money(0) in shown

    assert "not deployed, so this is what it would cost" in shown

    app = dashboard()  # a new visit shows the saved one at once
    async with app.run_test(size=(160, 50)) as pilot:
        screen = app.screen
        await until(pilot, lambda: screen.env is not None)
        assert "Estimated just now" in shown_text(screen.query_one("#costs"))

    app = DemoApp(start="home", envs=Path("envs"))  # home says what it would cost once deployed
    async with app.run_test(size=(160, 50)) as pilot:
        home = app.screen
        await until(pilot, lambda: home.rows)
        detail = shown_text(home.query_one("#env-stages"))
        cell = home.query_one("#envs", DataTable).get_row_at(0)[6]  # est. cost
    assert "Would cost $0.0000 an hour" in detail and "once deployed" in detail
    assert str(cell) == "$0.0000/h" and cell.style == "dim"


async def test_keys_lists_each_screen_s_shortcuts(project):
    from suse_demo.tui.modals import Shortcuts

    project.env()
    app = DemoApp(envs=Path("envs"))
    async with app.run_test(size=(160, 50)) as pilot:
        await pilot.press("question_mark")
        await until(pilot, lambda: isinstance(app.screen, Shortcuts) and app.screen.is_mounted)
        home_keys = dict(app.screen.keys)
        await pilot.press("escape")
        await until(pilot, lambda: not isinstance(app.screen, Shortcuts))
        await pilot.press("enter")
        await until(pilot, lambda: isinstance(app.screen, EnvironmentScreen) and app.screen.env is not None)
        app.screen.query_one("#keys", Button).press()
        await until(pilot, lambda: isinstance(app.screen, Shortcuts) and app.screen.is_mounted)
        env_keys = dict(app.screen.keys)
        app.screen.query_one("#close", Button).press()
        await until(pilot, lambda: isinstance(app.screen, EnvironmentScreen))
    assert home_keys["Enter"] == "Open" and home_keys["q"] == "Quit"
    assert env_keys["c"] == "Estimate costs" and env_keys["Esc"] == "Back"
