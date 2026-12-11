"""Dialogs over the current screen: yes/no, trusting a component, editing one
entry, and the keyboard shortcuts."""

from __future__ import annotations

import copy
import re
from typing import Any

from rich.markup import escape
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Label, Static

from .. import forms


class Confirm(ModalScreen[bool]):
    """A yes/no question. Escape is no."""

    BINDINGS = [Binding("escape", "no", "Cancel")]

    def __init__(self, question: str, yes: str = "Yes", no: str = "Cancel", danger: bool = False):
        super().__init__()
        self.question, self.yes, self.no, self.danger = question, yes, no, danger

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Static(escape(self.question), classes="question")
            with Horizontal(classes="buttons"):
                yield Button(self.yes, id="yes", variant="error" if self.danger else "primary", compact=True)
                yield Button(self.no, id="no", compact=True)

    def on_mount(self) -> None:
        self.query_one("#no" if self.danger else "#yes", Button).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "yes")

    def action_no(self) -> None:
        self.dismiss(False)


def key_name(key: str) -> str:
    """A binding's key as people write it: ctrl+n is Ctrl+N, escape is Esc."""
    names = {"escape": "Esc", "enter": "Enter", "question_mark": "?", "tab": "Tab"}
    return "+".join(names.get(part, part.capitalize() if len(part) > 1 else part) for part in key.split("+"))


# Keys every screen has, from the app and Textual, after the screen's own.
APP_KEYS = [
    ("?", "These shortcuts"),
    ("Tab / Shift+Tab", "Move between controls"),
    ("Ctrl+P", "Command palette"),
    ("Ctrl+Q", "Quit (refused while a run is going)"),
]


class Shortcuts(ModalScreen[None]):
    """The current screen's keyboard shortcuts: its bindings, then the app's.
    Escape, ? or Close closes it."""

    BINDINGS = [Binding("escape", "close", "Close"), Binding("question_mark", "close", "Close")]

    def __init__(self, title: str, keys: list[tuple[str, str]]):
        super().__init__()
        self.heading, self.keys = title, keys

    def compose(self) -> ComposeResult:
        from rich.table import Table

        table = Table(box=None, pad_edge=False, show_header=False)
        table.add_column(style="bold", no_wrap=True)
        table.add_column()
        for key, what in [*self.keys, *APP_KEYS]:
            table.add_row(key, what)
        with Vertical(classes="dialog narrow"):
            yield Static(f"[b]Keys: {escape(self.heading)}[/b]", classes="question")
            yield Static(table)
            with Horizontal(classes="buttons"):
                yield Button("Close", id="close", variant="primary", compact=True)

    def on_mount(self) -> None:
        self.query_one("#close", Button).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        self.dismiss(None)

    def action_close(self) -> None:
        self.dismiss(None)


class TrustReview(ModalScreen[bool]):
    """An external component's summary (where it is, what it runs) and whether to trust it."""

    BINDINGS = [Binding("escape", "no", "Cancel")]

    def __init__(self, name: str, lines: list[str]):
        super().__init__()
        self.name_, self.lines = name, lines

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog wide"):
            yield Static(f"[b]{escape(self.name_)}[/b] runs code on this machine. Read its files before trusting it.", classes="question")
            yield Static(escape("\n".join(self.lines)), classes="summary")
            with Horizontal(classes="buttons"):
                yield Button(f"Trust {self.name_}", id="yes", variant="warning", compact=True)
                yield Button("Not now", id="no", compact=True)

    def on_mount(self) -> None:
        self.query_one("#no", Button).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "yes")

    def action_no(self) -> None:
        self.dismiss(False)


def numbered(prefix: str, count: int, taken: set[str]) -> list[str]:
    """count names <prefix>-1, -2, ... skipping any already taken."""
    names: list[str] = []
    n = 0
    while len(names) < count:
        n += 1
        if f"{prefix}-{n}" not in taken:
            names.append(f"{prefix}-{n}")
    return names


def name_after(image: str | None) -> str | None:
    """A hostname-like prefix from an image value: sles-16.0:arm64 gives sles-16-0-arm64."""
    name, arch, _ = forms.split_image(image)
    if not name:
        return None
    return re.sub(r"[^a-z0-9]+", "-", f"{name}-{arch}" if arch else name.lower()).strip("-") or None


class EntryEditor(ModalScreen[list[tuple[str | None, Any]] | None]):
    """One entry of a map or list of objects, as a form: [(its key, its value)],
    or None if cancelled. A new entry of a map can be several: How many gives
    each a numbered name, after the name typed or, when that is blank, after
    the entry's image."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(
        self, title: str, template: forms.Field, value: Any, key: str | None = None, keyed: bool = True, taken: set[str] | None = None
    ):
        super().__init__()
        self.title_, self.template, self.value, self.key, self.keyed, self.taken = title, template, value, key, keyed, taken or set()
        self.batch = keyed and key is None  # a new map entry: there can be several
        self.image_key = next((c.key for c in template.children if c.kind == "image"), None) if template.kind == "object" else None

    def compose(self) -> ComposeResult:
        from .fields import FieldInput, Form

        with Vertical(classes="dialog wide"):
            yield Label(self.title_, classes="question")
            with VerticalScroll(classes="entry-form"):
                if self.batch:
                    with Horizontal(classes="row"):
                        yield Input(
                            placeholder="name" + (", or blank to name it after the image" if self.image_key else ""),
                            id="entry-key",
                            compact=True,
                        )
                        yield Label(" How many ", classes="count-label")
                        yield Input("1", type="integer", id="entry-count", classes="count", compact=True)
                    yield Label("", id="entry-key-error", classes="error")
                elif self.keyed:
                    yield Input(self.key or "", placeholder="name", id="entry-key", compact=True)
                    yield Label("", id="entry-key-error", classes="error")
                if self.template.kind == "object" and self.template.children:
                    yield Form(self.template.children, self.value if isinstance(self.value, dict) else {}, id="entry-form")
                else:
                    yield FieldInput(self.template, self.value, id="entry-value")
            with Horizontal(classes="buttons"):
                yield Button("Save", id="save", variant="primary", compact=True)
                yield Button("Cancel", id="cancel", compact=True)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "cancel":
            self.dismiss(None)
            return
        from .fields import FieldInput, Form

        found = self.query(Form)
        if found:  # an object: only what was filled in, as in a component's entry
            written = self.value if isinstance(self.value, dict) else None
            value = forms.entry_from_values(self.template.children, found.first().value, written=written)
        else:
            value = self.query_one(FieldInput).value
        if not self.keyed:
            self.dismiss([(None, value)])
            return
        key = self.query_one("#entry-key", Input).value.strip()
        count = forms.parse_number(self.query_one("#entry-count", Input).value, "int") if self.batch else 1
        error = ""
        if not isinstance(count, int) or count < 1:
            error = "how many: a whole number, 1 or more"
        elif not key and not (self.batch and isinstance(value, dict) and name_after(value.get(self.image_key or ""))):
            error = "a name is needed" + (" (or an image to name it after)" if self.image_key and self.batch else "")
        elif count == 1 and key and key in self.taken and key != self.key:
            error = f"{key} is already there"
        self.query_one("#entry-key-error", Label).update(error)
        if error:
            return
        if count == 1 and key:
            names = [key]
        else:
            names = numbered(key or name_after(value.get(self.image_key or "")) or "", count, self.taken)
        self.dismiss([(name, copy.deepcopy(value)) for name in names])

    def action_cancel(self) -> None:
        self.dismiss(None)
