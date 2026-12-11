"""One environment: its stages, outputs, logs and file, and runs you can watch.

Runs go through operations.up/down/validate on a worker thread. Each stage's
progress arrives through the session's on_status hook and updates its row;
the run's lines go to the Log tab. Stop cancels the way Ctrl-C does in the
CLI: tofu is signalled and given time to save state, and the stage is
recorded as interrupted.

Estimate plans every stage (operations.plan_costs) and fills the Costs tab.
It changes nothing, but it is a run like the others, so only one goes at a
time and Stop ends it. The last estimate is saved, so the tab shows it at
once, with its age.
"""

from __future__ import annotations

import io

from rich.console import Console
from rich.markup import escape
from rich.syntax import Syntax
from rich.table import Table
from rich.text import Text
from textual import work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, VerticalScroll
from textual.screen import Screen
from textual.widgets import (
    Button,
    Checkbox,
    DataTable,
    Header,
    ProgressBar,
    RichLog,
    Select,
    Static,
    TabbedContent,
    TabPane,
    TextArea,
)

from .. import costs, operations, proc, trust
from .. import ttl as ttl_mod
from ..backend import cached_ttl, run_alive
from ..errors import DemoError, ValidationError
from ..model import Environment, load_environment, resolve_env_path
from ..runner import Session
from . import bridge
from .modals import Confirm, TrustReview

CLI_ONLY = "Also from the command line: suse-demo migrate-state, update, component check-permissions, permissions."


class EnvironmentScreen(Screen):
    BINDINGS = [
        Binding("v", "validate", "Validate"),
        Binding("c", "estimate", "Estimate costs"),
        Binding("u", "up", "Up"),
        Binding("d", "down", "Down"),
        Binding("s", "stop", "Stop"),
        Binding("w", "sweep", "Sweep"),
        Binding("e", "edit", "Edit"),
        Binding("r", "refresh", "Refresh"),
        Binding("escape", "back", "Back"),
    ]

    def __init__(self, env_name: str, then: str | None = None):
        super().__init__()
        self.env_name = env_name
        self.then = then  # validate, up, down or sweep: started once the screen is up
        self.path = resolve_env_path(env_name)
        self.env: Environment | None = None
        self.running: str | None = None
        self.outputs: dict = {}  # each component's show entries and hosts, as last read
        self.transcript: list[str] = []  # every line of the runs, as plain text
        self.not_deployed = False  # every stage pending, as last read: the estimate is what it would cost

    # --- Layout -----------------------------------------------------------------

    def compose(self) -> ComposeResult:
        yield Header()
        with Horizontal(id="actions", classes="bar"):
            yield Button("Validate", id="validate", compact=True)
            yield Button("Estimate", id="estimate", compact=True, tooltip="tofu plan every stage and estimate what it costs to run")
            yield Button("Up", id="up", variant="success", compact=True)
            yield Checkbox("skip AWS checks", False, id="skip-checks", compact=True)
            yield Button("Down", id="down", variant="error", compact=True)
            yield Button("Stop", id="stop", variant="warning", compact=True, disabled=True)
            yield Button("Sweep", id="sweep", compact=True, tooltip="List what is still tagged for it in AWS, and delete it after asking")
            yield Button("Unlock", id="unlock", compact=True)
            yield Button("Edit", id="edit", compact=True)
        yield Static("", id="env-summary", classes="note")
        with TabbedContent(id="tabs"):
            with TabPane("Stages", id="tab-stages"):
                yield DataTable(id="stages", cursor_type="row", zebra_stripes=True)
            with TabPane("Outputs", id="tab-outputs"):
                with VerticalScroll():
                    yield Static("", id="outputs")
            with TabPane("Costs", id="tab-costs"):
                with Horizontal(id="cost-progress"):
                    yield ProgressBar(id="cost-bar", show_eta=False)
                    yield Static("", id="cost-status")
                with VerticalScroll():
                    yield Static("", id="costs")
            with TabPane("Log", id="tab-log"):
                yield RichLog(id="log", markup=False, highlight=False, wrap=True)
            with TabPane("Stage logs", id="tab-stage-logs"):
                yield Select([], id="stage-log-choice", prompt="stage log", compact=True)
                yield TextArea("", id="stage-log", read_only=True, show_line_numbers=False, compact=True)
            with TabPane("File", id="tab-file"):
                with VerticalScroll():
                    yield Static("", id="file")
        with Horizontal(classes="bar nav"):
            yield Button("Keys", id="keys", compact=True, tooltip="Keyboard shortcuts (?)")
            yield Static(classes="spacer")
            yield Button("Back", id="back", compact=True)

    def on_mount(self) -> None:
        table = self.query_one("#stages", DataTable)
        table.add_columns("stage", "state", "waits for", "finished", "took", "note")
        self.action_refresh()
        if self.then in ("validate", "up", "down", "sweep"):
            self.call_after_refresh(getattr(self, f"action_{self.then}"))

    # --- Reading ------------------------------------------------------------------

    def action_refresh(self) -> None:
        self.load()

    @work(thread=True, exclusive=True, group="read")
    def load(self) -> None:
        """Reads the file, the stage progress and the outputs. Without AWS (logged
        out, offline) it still shows the plan: the stages from the file, with
        the progress this machine last saw."""
        quiet = Console(file=io.StringIO())
        notes: list[str] = []
        try:
            env = load_environment(self.path, check=False, shared=True)
            reachable = True
        except Exception as first:  # noqa: BLE001 - the shared lock needs AWS; try without it
            try:
                env = load_environment(self.path, check=False)
            except Exception as exc:  # noqa: BLE001 - a file that does not load: shown, not raised
                bridge.deliver(self, self.show_problem, str(exc) if isinstance(exc, DemoError) else f"{type(exc).__name__}: {exc}")
                return
            reachable = False
            notes.append(f"AWS could not be reached ({type(first).__name__}).")
        status: dict | None = None
        outputs: dict = {}
        lock: dict | None = None
        lock_read = False
        record = None
        if reachable:
            session = None
            try:
                session = Session(env, quiet)
                session.load_status()
                status = session.status
                record = ttl_mod.Record.from_dict(session.store.load_ttl())
                try:
                    lock = session.store.holder()
                except Exception:  # noqa: BLE001 - unreadable: said as such, not raised
                    lock = {}
                lock_read = True
                for name in env.enabled():
                    try:
                        data = operations.component_outputs(session, name, show_all=False)
                    except Exception:  # noqa: BLE001 - one component's outputs failing hides only those
                        continue
                    if data["show"] or data["hosts"]:
                        outputs[name] = data
            except Exception as exc:  # noqa: BLE001
                notes.append(f"Progress could not be read ({type(exc).__name__}: {exc}).")
            finally:
                if session is not None:
                    session.close()
        if record is None and not reachable:
            record = ttl_mod.Record.from_dict(cached_ttl(env.paths.ttl))
        if status is None:
            status = operations.cached_status(env)
            if status is not None:
                notes.append(f"Progress shown is this machine's last copy, from {(status.get('updated') or '?')[:16].replace('T', ' ')}.")
            elif env.backend == "s3":
                notes.append("Progress unknown: this machine has no copy of it.")
        try:
            rows = operations.stage_rows(env, status or {})
        except Exception as exc:  # noqa: BLE001 - a stage graph that does not build: shown, not raised
            bridge.deliver(self, self.show_problem, f"{type(exc).__name__}: {exc}")
            return
        if status is None and env.backend == "s3":
            for row in rows:
                if row.state == "pending":
                    row.state = "unknown"
        advice = ""
        if lock_read:
            alive = run_alive(lock) if lock else None
            died = any(row.state == "running" for row in rows) and (lock is None or alive is False)
            advice = operations.lock_advice(lock, alive, died)
        estimate = operations.saved_estimate(env)
        ttl = operations.ttl_cost(env, record, float(estimate.get("hourly") or 0)) if estimate else None
        ttl_line = (operations.ttl_summary(env, record) or "", operations.ttl_style(env, record))
        bridge.deliver(self, self.show, env, rows, outputs, notes, advice, ttl_line, (estimate, ttl))

    def show_problem(self, message: str) -> None:
        self.query_one("#env-summary", Static).update(f"[red]{escape(message)}[/red]")
        try:
            self.query_one("#file", Static).update(Syntax(self.path.read_text(), "yaml", line_numbers=True))
        except OSError:
            pass

    def show(
        self,
        env: Environment,
        rows: list[operations.StageRow],
        outputs: dict,
        notes: list[str] | None = None,
        lock_advice: str = "",
        ttl_line: tuple[str, str] = ("", "dim"),  # the line, and its style (operations.ttl_style)
        estimate: tuple[dict | None, tuple[float, float, bool] | None] = (None, None),
    ) -> None:
        self.env = env
        self.title = f"suse-demo · {env.name}"
        self.sub_title = str(env.file)
        backend = env.state.get("backend", "s3")
        where = f"s3://{env.state.get('config', {}).get('bucket')}" if backend == "s3" else ".build/"
        # A switched-off component's stages are left out unless they ran: then down still has them to undo.
        hidden = sorted({row.stage.split(".")[0] for row in rows if row.state == "disabled"})
        rows = [row for row in rows if row.state != "disabled"]
        self.not_deployed = operations.not_deployed(rows)
        off = f" · [dim]switched off: {escape(', '.join(hidden))}[/dim]" if hidden else ""
        notes = list(notes or [])
        if lock_advice and not self.running:  # during its own run, the lock and the running stages are this app's
            notes.append(lock_advice)
        self.query_one("#env-summary", Static).update(
            f"[b]{escape(env.name)}[/b] in {escape(env.region)} · components: {escape(', '.join(env.enabled()))}{off} · state: {escape(where)}\n"
            + (f"[{ttl_line[1]}]{escape(ttl_line[0])}[/{ttl_line[1]}]\n" if ttl_line[0] else "")
            + (f"[yellow]{escape(' '.join(notes))}[/yellow]" if notes else f"[dim]{escape(CLI_ONLY)}[/dim]")
        )
        if not self.running:  # Down only when something may be up; unknown progress counts
            self.query_one("#down", Button).disabled = not any(row.state not in ("pending", "skipped") for row in rows)
        table = self.query_one("#stages", DataTable)
        table.clear()
        for row in rows:
            table.add_row(row.stage, self._state(row.state), row.after, row.finished, row.took, row.note, key=row.stage)
        self.outputs = outputs
        self.query_one("#outputs", Static).update(self._outputs(outputs))
        self.query_one("#file", Static).update(Syntax(env.file.read_text(), "yaml", line_numbers=True))
        logs = sorted(p.name for p in env.paths.logs.glob("*.log")) if env.paths.logs.is_dir() else []
        self.query_one("#stage-log-choice", Select).set_options([(name, name) for name in logs])
        self.show_costs(*estimate)

    def show_costs(self, data: dict | None, ttl: tuple[float, float, bool] | None) -> None:
        box = self.query_one("#costs", Static)
        if data is None:
            box.update(
                "No estimate yet. Press c, or Estimate, to plan every stage and price what it would run.\n"
                "[dim]Nothing is changed. The first estimate runs tofu init for each stage, so it can take a "
                "minute or two; after that, a few seconds a stage.[/dim]"
            )
            return
        from rich.console import Group

        heading = Text.assemble(("Estimated ", "dim"), (operations.estimate_age(data), "dim"))
        if data.get("stale"):
            heading.append(f"  ·  {operations.stale_text(data)}: press c for a new estimate", style="yellow")
        if self.not_deployed:
            heading.append("  ·  not deployed, so this is what it would cost", style="dim")
        if not data.get("ok", True):
            heading.append("  ·  some stages could not be planned", style="yellow")
        box.update(Group(heading, Text(""), operations.estimate_view(data, ttl, heading=False)))

    def cost_progress(self, running: list[str], finished: int, total: int) -> None:
        self.query_one("#cost-bar", ProgressBar).update(total=max(total, 1), progress=finished)
        what = f"Planning {', '.join(running)}" if running else "Pricing"
        self.query_one("#cost-status", Static).update(f"{escape(what)}  [dim]({finished} of {total} stages done)[/dim]")

    @staticmethod
    def _state(state: str) -> Text:
        return Text(state, style=operations.STATE_STYLES.get(state, "dim"))

    @staticmethod
    def _outputs(outputs: dict):
        if not outputs:
            return "Nothing deployed yet."
        from rich.console import Group

        parts = []
        for name, data in outputs.items():
            parts.append(Text(name, style="bold underline"))
            for label, value in data["show"].items():
                parts.append(Text.assemble((f"{label}: ", "bold"), value))
            if data["hosts"]:
                table = Table(box=None, pad_edge=False, header_style="bold")
                columns = [c for c in ("host", "group", "public_ip", "private_ip", "fqdn", "user") if any(r.get(c) for r in data["hosts"])]
                for column in columns:
                    table.add_column(column)
                for row in data["hosts"]:
                    table.add_row(*[str(row.get(c) or "") for c in columns])
                parts.append(table)
            parts.append(Text(""))
        return Group(*parts)

    def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.id != "stage-log-choice" or event.value is Select.NULL or self.env is None:
            return
        lines = (self.env.paths.logs / str(event.value)).read_text(errors="replace").splitlines()[-400:]
        area = self.query_one("#stage-log", TextArea)
        area.load_text("\n".join(lines))
        area.scroll_end(animate=False)

    # --- Running ------------------------------------------------------------------

    def on_button_pressed(self, event: Button.Pressed) -> None:
        action = event.button.id
        if action == "keys":
            self.app.action_keys()
            return
        if action in ("validate", "estimate", "up", "down", "stop", "sweep", "unlock", "edit", "back"):
            getattr(self, f"action_{action}")()

    def _start(self, what: str, tab: str = "tab-log") -> bool:
        if self.running:
            self.notify(f"{self.running} is still running", severity="warning")
            return False
        self.running = what
        for button in self.query("#actions Button"):
            button.disabled = button.id != "stop"
        self.query_one("#tabs", TabbedContent).active = tab
        self.write(f"── {what} {self.env_name} ──")
        return True

    def _finished(self, message: str, severity: str = "information") -> None:
        self.running = None
        self.query_one("#cost-progress").remove_class("shown")
        for button in self.query("#actions Button"):
            button.disabled = button.id == "stop"
        self.write(message)
        self.notify(message, severity=severity)
        self.load()

    def write(self, line: str) -> None:
        text = Text.from_ansi(line)
        self.transcript.append(text.plain)
        self.query_one("#log", RichLog).write(text)

    def stage_changed(self, stage_id: str, entry: dict | None) -> None:
        table = self.query_one("#stages", DataTable)
        if stage_id not in table.rows:
            return
        state = (entry or {}).get("state", "pending")
        columns = {str(column.label): key for key, column in table.columns.items()}
        table.update_cell(stage_id, columns["state"], self._state(state))
        if entry and entry.get("finished"):
            table.update_cell(stage_id, columns["finished"], entry["finished"][:19].replace("T", " "))
        took = (entry or {}).get("duration")
        table.update_cell(stage_id, columns["took"], f"{took // 60}m{took % 60:02d}s" if isinstance(took, int) else "")
        table.update_cell(stage_id, columns["note"], ((entry or {}).get("error") or "")[:80])

    def _hook(self):
        return lambda stage_id, entry: bridge.deliver(self, self.stage_changed, stage_id, entry)

    def action_validate(self) -> None:
        if self._start("validate"):
            self.run_validate(self.query_one("#skip-checks", Checkbox).value)

    @work(thread=True, exclusive=True, group="run")
    def run_validate(self, offline: bool) -> None:
        r = bridge.reporter(self.app, self.write)
        try:
            ok = operations.validate(r, self.env_name, offline=offline)
        except Exception as exc:  # noqa: BLE001 - AWS errors too: shown in the log, the app stays up
            self._report(exc)
            return
        bridge.deliver(self, self._finished, "Valid." if ok else "Problems found; see the Log tab.", "information" if ok else "error")

    def action_estimate(self) -> None:
        if self._start("estimate", tab="tab-costs"):
            self.query_one("#cost-progress").add_class("shown")
            self.cost_progress([], 0, 0)
            self.run_estimate()

    @work(thread=True, exclusive=True, group="run")
    def run_estimate(self) -> None:
        r = bridge.reporter(self.app, self.write)
        if not self._trusted(r):
            return
        proc.CANCEL.clear()
        try:
            env = operations.load(r, self.env_name)
            operations.preflight(r, env, operations.secrets_used_by_terraform(env))
            report = operations.plan_costs(
                r,
                env,
                [],
                echo=False,
                on_progress=lambda running, finished, total: bridge.deliver(self, self.cost_progress, running, finished, total),
            )
        except KeyboardInterrupt:
            bridge.deliver(self, self._finished, "Estimate stopped; nothing was saved.", "warning")
            return
        except Exception as exc:  # noqa: BLE001 - shown in the log, the app stays up
            self._report(exc)
            return
        if report.planned.cancelled:
            bridge.deliver(self, self._finished, "Estimate stopped; nothing was saved.", "warning")
        elif report.ok:
            bridge.deliver(self, self._finished, f"Estimated {costs.money(report.estimate.hourly)} an hour. See the Costs tab.")
        else:
            bridge.deliver(self, self._finished, "Some stages could not be planned; see the Costs tab.", "warning")

    def action_up(self) -> None:
        if self._start("up"):
            self.run_up(self.query_one("#skip-checks", Checkbox).value)

    @work(thread=True, exclusive=True, group="run")
    def run_up(self, skip_checks: bool) -> None:
        r = bridge.reporter(self.app, self.write)
        if not self._trusted(r):
            return
        proc.CANCEL.clear()
        try:
            ok, env = operations.up(r, self.env_name, skip_checks=skip_checks, on_status=self._hook())
        except KeyboardInterrupt:
            bridge.deliver(self, self._finished, "Stopped. Up again resumes where it stopped.", "warning")
            return
        except Exception as exc:  # noqa: BLE001 - shown in the log, the app stays up
            self._report(exc)
            return
        if ok:
            bridge.deliver(self, self._finished, f"{env.name} is up. See the Outputs tab.")
        elif proc.CANCEL.is_set():
            bridge.deliver(self, self._finished, "Stopped. Up again resumes where it stopped.", "warning")
        else:
            bridge.deliver(self, self._finished, "Failed. Fix the problem and run up again to resume.", "error")

    def action_down(self) -> None:
        if not self.running and self.query_one("#down", Button).disabled:
            self.notify("Nothing is deployed: nothing to take down.")
            return
        if self._start("down"):
            self.run_down()

    @work(thread=True, exclusive=True, group="run")
    def run_down(self) -> None:
        r = bridge.reporter(self.app, self.write)
        proc.CANCEL.clear()
        try:
            result = operations.down(r, self.env_name, on_status=self._hook())
        except Exception as exc:  # noqa: BLE001
            self._report(exc)
            return
        if result is None:
            bridge.deliver(self, self._finished, "Down cancelled; nothing was touched.")
            return
        ok, names, env = result
        if ok:
            bridge.deliver(self, self._finished, f"Down: {', '.join(names)}. 'suse-demo sweep -e {env.name}' lists anything still tagged.")
        else:
            bridge.deliver(self, self._finished, "Down did not finish; see the Log tab, then run down again.", "error")

    def action_sweep(self) -> None:
        if self._start("sweep"):
            self.run_sweep()

    @work(thread=True, exclusive=True, group="run")
    def run_sweep(self) -> None:
        r = bridge.reporter(self.app, self.write)
        try:
            result = operations.sweep(r, self.env_name, delete=True)
        except Exception as exc:  # noqa: BLE001 - AWS errors too: shown in the log, the app stays up
            self._report(exc)
            return
        message, severity = {
            "clean": ("Nothing left in AWS for it.", "information"),
            "declined": ("Nothing deleted.", "information"),
            "none deletable": ("Nothing sweep can delete; see the Log tab.", "warning"),
            "deleted": ("Swept: everything tagged for it is deleted.", "information"),
            "partly": ("Some could not be deleted; see the Log tab.", "error"),
        }.get(result, ("Done.", "information"))
        bridge.deliver(self, self._finished, message, severity)

    def action_stop(self) -> None:
        if self.running in ("up", "down", "estimate") and not proc.CANCEL.is_set():
            self.write("Stopping: tofu is given time to save state…")
            self.stop_children()

    @work(thread=True, group="stop")
    def stop_children(self) -> None:
        proc.cancel_all()  # waits for tofu to save state, so not on the app's thread

    def action_unlock(self) -> None:
        if self.running:
            return

        def answered(yes: bool | None) -> None:
            if yes:
                released = operations.unlock(
                    operations.Reporter(Console(file=io.StringIO()), Console(file=io.StringIO()), lambda q: False), self.env_name
                )
                self.notify("Lock released." if released else "It was not locked.")

        self.app.push_screen(Confirm("Release the lock? Only if no run of this environment is going anywhere.", yes="Release"), answered)

    def action_edit(self) -> None:
        if not self.running:
            self.app.open_wizard(self.env_name, after=self.load)

    def action_back(self) -> None:
        if self.running:
            self.notify(f"{self.running} is running; Stop it first", severity="warning")
            return
        self.dismiss(None)

    # --- Helpers ------------------------------------------------------------------

    def _trusted(self, r: operations.Reporter) -> bool:
        """Asks about each external component not yet trusted. False when one is declined."""
        try:
            env = load_environment(self.path, check=False)
        except Exception as exc:  # noqa: BLE001
            self._report(exc)
            return False
        for config in trust.untrusted(env):
            if not bridge.wait_for(self.app, TrustReview(config.name, trust.summary(config))):
                bridge.deliver(self, self._finished, f"Not started: {config.name} is not trusted.", "warning")
                return False
            trust.approve(config)
        return True

    def _report(self, exc: BaseException) -> None:
        if isinstance(exc, ValidationError):
            lines = [f"✖ {p}" for p in exc.problems] + ([exc.hint] if exc.hint else [])
        else:
            lines = [f"Error: {exc}" if isinstance(exc, DemoError) else f"{type(exc).__name__}: {exc}"]
        for line in lines:
            bridge.deliver(self, self.write, line)
        bridge.deliver(self, self._finished, lines[0], "error")
