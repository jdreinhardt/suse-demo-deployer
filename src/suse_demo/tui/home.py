"""The first screen: every environment file in envs/, with its status, and
the highlighted one's stages beneath. Up, Down and Validate open the
environment's own screen and start there, so the run can be followed."""

from __future__ import annotations

import io
from pathlib import Path

from rich.console import Console, Group
from rich.markup import escape
from rich.table import Table
from rich.text import Text
from textual import work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, VerticalScroll
from textual.screen import Screen
from textual.widgets import Button, DataTable, Header, Static

from .. import costs, operations
from . import bridge

# Buttons that act on the highlighted environment, so need one that loads.
ON_ENV = ("open", "edit", "validate", "up", "down", "sweep")


class Home(Screen):
    BINDINGS = [
        Binding("enter", "open", "Open"),
        Binding("n", "new", "New"),
        Binding("e", "edit", "Edit"),
        Binding("v", "validate", "Validate"),
        Binding("u", "up", "Up"),
        Binding("d", "down", "Down"),
        Binding("w", "sweep", "Sweep"),
        Binding("r", "refresh", "Refresh"),
        Binding("q", "app.quit", "Quit"),
    ]

    def __init__(self, envs: Path):
        super().__init__()
        self.envs = envs
        self.rows: list[operations.EnvRow] = []

    def compose(self) -> ComposeResult:
        yield Header()
        with Horizontal(id="actions", classes="bar"):
            yield Button("Open", id="open", variant="primary", compact=True)
            yield Button("New", id="new", compact=True)
            yield Button("Edit", id="edit", compact=True)
            yield Button("Validate", id="validate", compact=True)
            yield Button("Up", id="up", variant="success", compact=True)
            yield Button("Down", id="down", variant="error", compact=True)
            yield Button("Sweep", id="sweep", compact=True, tooltip="List what is still tagged for it in AWS, and delete it after asking")
            yield Button("Refresh", id="refresh", compact=True)
        yield Static("", id="home-note", classes="note")
        yield DataTable(id="envs", cursor_type="row", zebra_stripes=True)
        with VerticalScroll(id="env-detail", classes="panel"):
            yield Static("", id="env-stages")
        with Horizontal(classes="bar nav"):
            yield Button("Keys", id="keys", compact=True, tooltip="Keyboard shortcuts (?)")
            yield Static(classes="spacer")
            yield Button("Quit", id="quit", compact=True)

    def on_mount(self) -> None:
        self.title = "suse-demo"
        self.sub_title = f"environments in {self.envs}/"
        table = self.query_one(DataTable)
        table.add_columns("env", "status", "region", "components", "updated", "ttl", "est. cost", "lock")
        self.query_one("#env-detail").border_title = "stages"
        self._enable(None)
        self.action_refresh()

    def action_refresh(self) -> None:
        self.query_one("#home-note", Static).update("[dim]Reading each environment's progress…[/dim]")
        self.load_rows()

    @work(thread=True, exclusive=True, group="home")
    def load_rows(self) -> None:
        rows = operations.env_rows(self.envs, Console(file=io.StringIO()))
        bridge.deliver(self, self.show_rows, rows)

    def show_rows(self, rows: list[operations.EnvRow]) -> None:
        table = self.query_one(DataTable)
        keep = self._current()
        self.rows = sorted(rows, key=lambda row: (row.file.name if row.error else row.name).casefold())
        rows = self.rows
        table.clear()
        for row in rows:
            table.add_row(
                row.name if not row.error else row.file.name,
                self._status(row),
                row.region,
                row.components,
                row.updated,
                operations.ttl_text(row),
                operations.cost_text(row),
                operations.lock_text(row),
                key=str(row.file),
            )
        if keep is not None and str(keep.file) in table.rows:
            table.move_cursor(row=table.get_row_index(str(keep.file)))
        note = (
            "[dim]Enter opens an environment: its stages, outputs and logs, and its runs.[/dim]"
            if rows
            else f"No environment files in {escape(str(self.envs))}/ yet. Press n to make one."
        )
        self.query_one("#home-note", Static).update(note)
        self._detail(self._current())
        table.focus()

    @staticmethod
    def _status(row: operations.EnvRow) -> Text:
        return operations.status_text(row)

    def _detail(self, row: operations.EnvRow | None) -> None:
        """The highlighted environment's stages, a line per component, each
        stage in the colour of its state."""
        self._enable(row)
        box = self.query_one("#env-stages", Static)
        if row is None:
            box.update("")
            return
        if row.error:
            box.update(
                f"[red]{escape(row.file.name)} does not load:[/red] {escape(row.error)}\n[dim]Fix the file, or press e to edit it.[/dim]"
            )
            return
        heading = Text.assemble((row.name, "bold"), "  ", self._status(row), (f"  ·  updated {row.updated}" if row.updated else "", "dim"))
        if row.ttl is not None and row.ttl.active:
            style = "red" if row.ttl.expired() else "yellow" if row.ttl.soon(row.ttl_warn) else "dim"
            heading = Text.assemble(heading, "\n", (f"TTL {row.ttl.describe()}", style))
        if row.estimate is not None:
            hourly = float(row.estimate.get("hourly") or 0)
            amount = f"{costs.money(hourly)} an hour, {costs.money(hourly * 24)} a day"
            age = operations.estimate_age(row.estimate)
            cost = f"Would cost {amount} once deployed ({age})" if row.not_deployed else f"Estimated {amount} ({age})"
            if row.estimate.get("stale"):
                cost += f"; {operations.stale_text(row.estimate)}"
            heading = Text.assemble(heading, "\n", (cost, "yellow" if row.estimate.get("stale") else "dim"))
        if advice := operations.lock_advice(row.lock, row.lock_alive, row.run_died):
            heading = Text.assemble(heading, "\n", (advice, "yellow" if row.lock_alive is not True else "cyan"))
        if not row.stages:
            box.update(heading)
            return
        by_component: dict[str, list[operations.StageRow]] = {}
        for stage in row.stages:
            by_component.setdefault(stage.stage.split(".")[0], []).append(stage)
        grid = Table.grid(padding=(0, 3))
        grid.add_column(style="bold")
        grid.add_column()
        for component, stages in by_component.items():
            line = Text("   ").join(
                Text(f"● {s.stage.split('.', 1)[1]}", style=operations.STATE_STYLES.get(s.state, "dim")) for s in stages
            )
            grid.add_row(component, line)
        legend = Text("   ").join(Text(f"● {state}", style=style) for state, style in operations.STATE_STYLES.items() if state != "skipped")
        box.update(Group(heading, Text(""), grid, Text(""), legend))

    def _enable(self, row: operations.EnvRow | None) -> None:
        for name in ON_ENV:
            self.query_one(f"#{name}", Button).disabled = row is None or (row.error is not None and name != "edit")
        if row is not None and not row.error:
            self.query_one("#down", Button).disabled = not self._deployed(row)

    @staticmethod
    def _deployed(row: operations.EnvRow) -> bool:
        """Whether there may be something to take down. Unknown progress counts:
        better a Down that finds nothing than none when something is there."""
        return row.status != "not deployed"

    def _current(self) -> operations.EnvRow | None:
        table = self.query_one(DataTable)
        if not self.rows or table.cursor_row is None or table.cursor_row >= len(self.rows):
            return None
        return self.rows[table.cursor_row]

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        self._detail(self._current())

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        self.action_open()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.id == "quit":
            self.app.exit()
            return
        if event.button.id == "keys":
            self.app.action_keys()
            return
        getattr(self, f"action_{event.button.id}")()

    def action_open(self, then: str | None = None) -> None:
        row = self._current()
        if row is None:
            return
        if row.error:
            self.notify(row.error, title=row.file.name, severity="error")
            return
        from .environment import EnvironmentScreen

        self.app.push_screen(EnvironmentScreen(str(row.file), then=then), lambda _: self.action_refresh())

    def action_validate(self) -> None:
        self.action_open(then="validate")

    def action_up(self) -> None:
        self.action_open(then="up")

    def action_down(self) -> None:
        row = self._current()
        if row is not None and not row.error and not self._deployed(row):
            self.notify(f"{row.name} is not deployed: nothing to take down.")
            return
        self.action_open(then="down")  # down asks first, on that screen

    def action_sweep(self) -> None:
        self.action_open(then="sweep")  # it lists first, and deletes only after asking

    def action_new(self) -> None:
        self.app.open_wizard(None)

    def action_edit(self) -> None:
        row = self._current()
        if row is not None:
            self.app.open_wizard(str(row.file))
