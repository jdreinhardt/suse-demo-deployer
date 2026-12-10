"""Widgets for forms.Field: one control per input kind, so any component's
inputs become a form with no code written for it."""

from __future__ import annotations

from typing import Any

import yaml
from rich.markup import escape
from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.widgets import Button, Checkbox, DataTable, Input, Label, Select, Static, TextArea

from .. import forms
from .modals import EntryEditor

SCALARS = {"string", "int", "number", "bool", "enum", "image"}


def summary(value: Any) -> str:
    """A value on one line, for a table cell."""
    if isinstance(value, dict):
        return ", ".join(f"{k}={summary(v)}" for k, v in value.items() if v not in (None, "", {}, []))
    if isinstance(value, list):
        return ", ".join(summary(v) for v in value)
    return "" if value is None else str(value)


def _default_text(f: forms.Field) -> str:
    if not f.has_default or f.default in ({}, [], None, "") or f.picks or isinstance(f.default, (list, dict)):
        return ""  # a list or map's default is what the form starts with; it would not fit on the line
    return f"default {summary(f.default)}"


class EntryTable(Vertical):
    """A map or list of objects: a table of entries, each edited in a dialog."""

    def __init__(self, f: forms.Field, value: Any, **kwargs):
        super().__init__(**kwargs)
        self.add_class("entries")
        self.field = f
        self.keyed = f.kind == "map"
        self.template = f.value if self.keyed else f.item
        self.data: Any = dict(value or {}) if self.keyed else list(value or [])

    def compose(self) -> ComposeResult:
        yield DataTable(cursor_type="row", zebra_stripes=True)
        with Horizontal(classes="entry-buttons"):
            yield Button("Add", classes="add", compact=True)
            yield Button("Edit", classes="edit", compact=True)
            yield Button("Remove", classes="remove", compact=True)

    def on_mount(self) -> None:
        table = self.query_one(DataTable)
        table.add_columns("name" if self.keyed else "#", "settings")
        self.refresh_rows()

    def refresh_rows(self) -> None:
        table = self.query_one(DataTable)
        table.clear()
        items = self.data.items() if self.keyed else enumerate(self.data, 1)
        for key, value in items:
            table.add_row(str(key), summary(value), key=str(key))
        table.display = bool(self.data)

    @property
    def value(self) -> Any:
        return self.data or None  # nothing added: left out of the file

    def _selected(self) -> str | None:
        table = self.query_one(DataTable)
        if not self.data or table.cursor_row is None:
            return None
        return str(table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        template = self.template or forms.Field("value", (), "map")
        if event.button.has_class("add"):
            self.app.push_screen(
                EntryEditor(
                    f"New {self.field.label.lower()} entry",
                    template,
                    template.initial,
                    keyed=self.keyed,
                    taken=set(self.data) if self.keyed else None,
                ),
                self._saved(None),
            )
            return
        selected = self._selected()
        if selected is None:
            return
        if event.button.has_class("remove"):
            if self.keyed:
                del self.data[selected]
            else:
                del self.data[int(selected) - 1]
            self.refresh_rows()
        else:
            current = self.data[selected] if self.keyed else self.data[int(selected) - 1]
            self.app.push_screen(
                EntryEditor(
                    f"{self.field.label}: {selected}",
                    template,
                    current,
                    key=selected if self.keyed else None,
                    keyed=self.keyed,
                    taken=set(self.data) if self.keyed else None,
                ),
                self._saved(selected),
            )

    def _saved(self, old: str | None):
        def done(result: list[tuple[str | None, Any]] | None) -> None:
            if not result:
                return
            for key, value in result:  # several only for a new map entry
                if self.keyed:
                    if old is not None and old != key:
                        self.data = {(key if k == old else k): (value if k == old else v) for k, v in self.data.items()}
                    else:
                        self.data[key] = value
                elif old is None:
                    self.data.append(value)
                else:
                    self.data[int(old) - 1] = value
            self.refresh_rows()

        return done


class KeyValues(Vertical):
    """Text pairs, such as tags: a key box and a value box per row, with an
    empty row to type the next one into."""

    def __init__(self, value: dict | None, what: str = "pair", **kwargs):
        super().__init__(**kwargs)
        self.add_class("pairs")
        self.initial = dict(value or {})
        self.what = what

    @staticmethod
    def _row(key: str = "", value: str = "") -> Horizontal:
        return Horizontal(
            Input(key, placeholder="Key", classes="pair-key", compact=True),
            Input(value, placeholder="value", classes="pair-value", compact=True),
            Button("✕", classes="remove-pair", compact=True, tooltip="Remove"),
            classes="pair",
        )

    def compose(self) -> ComposeResult:
        for key, value in self.initial.items():
            yield self._row(str(key), "" if value is None else str(value))
        yield self._row()
        yield Button(f"Add a {self.what}", classes="add-pair", compact=True)

    async def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.has_class("add-pair"):
            row = self._row()
            await self.mount(row, before=event.button)
            row.query_one(".pair-key", Input).focus()
        elif event.button.has_class("remove-pair") and event.button.parent is not None:
            await event.button.parent.remove()

    def pairs(self) -> list[tuple[str, str]]:
        return [
            (row.query_one(".pair-key", Input).value.strip(), row.query_one(".pair-value", Input).value.strip())
            for row in self.query(".pair")
        ]

    @property
    def value(self) -> dict[str, str]:
        return {key: value for key, value in self.pairs() if key}

    def problems(self) -> list[str]:
        found, seen = [], set()
        for key, value in self.pairs():
            if not key and value:
                found.append(f"{value!r} has no key")
            elif key in seen:
                found.append(f"{key} is there twice")
            seen.add(key)
        return found


class PickList(Vertical):
    """A list input with values to pick from: those its suggestions file
    lists and the names its suggest_from finds (the clusters other components
    define). Anything else the file holds, or that is added here, is listed
    too, ticked. A suggestion's extras are shown beside it and totalled as
    the input's suggestion_extras says (MLM's products, with what each takes
    to sync); its note is shown, and what it requires is ticked with it."""

    def __init__(self, f: forms.Field, value: Any, **kwargs):
        super().__init__(**kwargs)
        self.add_class("picks")
        self.field = f
        self.choices: list = [forms.suggestion_value(f.item, p) for p in f.picks]
        self.details: list = list(f.picks)  # each pick as offered, with any size or note
        current = list(value or [])
        self.order = current  # what was already set keeps its order, so an unchanged list stays unchanged
        self.ticked = {i for i, c in enumerate(self.choices) if c in current}
        for item in current:
            if item not in self.choices:  # in the file, but not offered: kept, ticked
                self.choices.append(item)
                self.details.append(None)
                self.ticked.add(len(self.choices) - 1)

    def _label(self, i: int) -> Text:
        value, detail = self.choices[i], self.details[i] if i < len(self.details) else None
        if isinstance(value, dict):
            text = Text(str(value.get("name") or summary(value)))
            rest = {k: v for k, v in value.items() if k != "name"}
            if rest:
                text.append("  " + summary(rest), "dim")
        else:
            text = Text(str(value))
        if isinstance(detail, dict):
            for shown, declared in forms.extra_labels(self.field, detail):
                text.append(f"  {shown}", "cyan" if declared else "dim")
            if detail.get("note"):
                text.append(f"  {detail['note']}", "dim")
        elif detail is None and i >= len(self.field.picks):
            text.append("  not one offered here", "yellow")
        return text

    def compose(self) -> ComposeResult:
        from textual.widgets import SelectionList

        f = self.field
        if f.suggest_from and not f.offered:
            yield Static(f"[dim]None of {escape(', '.join(r.split('.')[0] for r in f.suggest_from))} defines one yet.[/dim]")
        yield SelectionList(*((self._label(i), i, i in self.ticked) for i in range(len(self.choices))), classes="pick-list", compact=True)
        yield Static("", classes="pick-total description")
        yield Button("Add another", classes="add-pick", compact=True)

    def on_mount(self) -> None:
        self._total()

    def _selected(self) -> list[int]:
        from textual.widgets import SelectionList

        return sorted(self.query_one(".pick-list", SelectionList).selected)

    def _total(self) -> None:
        selected = set(self._selected())
        lines = forms.extra_totals(self.field, self.details, [d for i, d in enumerate(self.details) if i in selected])
        self.query_one(".pick-total", Static).update(Text("\n".join(lines)))  # Text: a component's words are not markup

    def on_selection_list_selected_changed(self, event) -> None:
        event.stop()
        selection = event.selection_list
        names = {str(c.get("name")): i for i, c in enumerate(self.choices) if isinstance(c, dict)}
        for i in list(selection.selected):
            detail = self.details[i] if i < len(self.details) else None
            for needed in (detail or {}).get("requires", []) if isinstance(detail, dict) else []:
                if needed in names and names[needed] not in selection.selected:
                    selection.select(names[needed])
        self._total()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        template = self.field.item or forms.Field("item", (), "string")
        self.app.push_screen(EntryEditor(f"Another {self.field.label.lower()} entry", template, template.initial, keyed=False), self._added)

    def _added(self, result: list | None) -> None:
        from textual.widgets import SelectionList

        if not result:
            return
        for _, value in result:
            if value in (None, "", {}):
                continue
            self.choices.append(value)
            self.details.append(None)
            self.query_one(".pick-list", SelectionList).add_option((self._label(len(self.choices) - 1), len(self.choices) - 1, True))
        self._total()

    @property
    def value(self) -> list | None:
        picked = [self.choices[i] for i in self._selected()]
        picked.sort(key=lambda v: self.order.index(v) if v in self.order else len(self.order))
        if picked or self.field.has_default:
            return picked
        return None  # nothing ticked: left out, so the input's own meaning of unset applies


class ImageInput(Horizontal):
    """A catalog image, an optional architecture, and an optional pinned AMI."""

    def __init__(self, f: forms.Field, value: str | None, **kwargs):
        super().__init__(**kwargs)
        self.add_class("image")
        self.field = f
        self.initial = forms.split_image(value)

    def compose(self) -> ComposeResult:
        name, arch, ami = self.initial
        f = self.field
        names = [(Text.assemble(f.names.get(n, n), (f" ({n})", "dim")), n) for n in f.choices]
        if name and name not in f.choices:  # written in the file, but not one it offers: kept, so validate can say why
            names.append((Text.assemble(name, ("  not offered here", "red")), name))
        yield Select(names, value=name or Select.NULL, allow_blank=True, prompt="image", classes="image-name", compact=True)
        yield Select(self._arch_options(name), value=arch or "any", allow_blank=False, classes="image-arch", compact=True)
        yield Input(ami or "", placeholder="ami-… (optional)", classes="image-ami", compact=True)

    def _arch_options(self, name: str | None) -> list[tuple[str, str]]:
        """Any, and the architectures the image is built for (all of them before one is picked)."""
        arches = self.field.arches.get(name or "") or forms.ARCHES
        return [("any arch", "any"), *((a, a) for a in arches)]

    def on_select_changed(self, event: Select.Changed) -> None:
        if not event.select.has_class("image-name"):
            return
        arch = self.query_one(".image-arch", Select)
        current = arch.value
        options = self._arch_options(None if event.value is Select.NULL else str(event.value))
        arch.set_options(options)
        arch.value = current if any(value == current for _, value in options) else "any"

    @property
    def value(self) -> str | None:
        name = self.query_one(".image-name", Select).value
        arch = self.query_one(".image-arch", Select).value
        ami = self.query_one(".image-ami", Input).value.strip()
        if name is Select.NULL or name is None:
            return None
        return forms.join_image(str(name), None if arch == "any" else str(arch), ami or None)


class FieldInput(Vertical):
    """One input: its label, description, control and any problem with it."""

    def __init__(self, f: forms.Field, value: Any, **kwargs):
        super().__init__(**kwargs)
        self.add_class("field")
        self.field = f
        self.initial = value

    def compose(self) -> ComposeResult:
        f = self.field
        if f.kind == "object" and (f.group or f.children):
            yield Label(f"[b]{escape(f.label)}[/b]", classes="group-title")
            if f.description:
                yield Static(escape(f.description), classes="description")
            yield Form(f.children, self.initial if isinstance(self.initial, dict) else {}, classes="group")
            yield Label("", classes="error")
            return
        required = " [red]*[/red]" if f.required else ""
        default = _default_text(f)
        yield Label(f"[b]{escape(f.label)}[/b]{required}" + (f"  [dim]{escape(default)}[/dim]" if default else ""))
        if f.description:
            yield Static(escape(f.description), classes="description")
        yield self._control()
        yield Label("", classes="error")

    def _control(self):
        f, value = self.field, self.initial
        if f.kind == "string":
            return Input("" if value is None else str(value), classes="control", compact=True)
        if f.kind in ("int", "number"):
            # Blank is fine unless the input must be set; otherwise the box turns red when left empty.
            return Input(
                "" if value is None else str(value),
                type="integer" if f.kind == "int" else "number",
                valid_empty=not f.required,
                classes="control",
                compact=True,
            )
        if f.kind == "bool":
            if f.optional and not f.has_default:
                return Select(
                    [("yes", True), ("no", False)],
                    value=value if isinstance(value, bool) else Select.NULL,
                    allow_blank=True,
                    prompt="(not set)",
                    classes="control",
                    compact=True,
                )
            return Checkbox("yes", bool(value), classes="control", compact=True)
        if f.kind == "enum":
            choices = [(str(c), c) for c in f.choices]
            return Select(
                choices, value=value if value in f.choices else Select.NULL, allow_blank=not f.required, classes="control", compact=True
            )
        if f.kind == "image":
            return ImageInput(f, value, classes="control")
        if f.kind == "list" and (f.picks or f.suggest_from):
            return PickList(f, value, classes="control")
        if f.kind == "list" and (f.item is None or f.item.kind in SCALARS) and f.item is not None:
            return TextArea("\n".join(str(v) for v in value or []), classes="control lines", show_line_numbers=False, compact=True)
        if (f.kind == "map" and f.value is not None) or (f.kind == "list" and f.item is not None):
            return EntryTable(f, value, classes="control")
        # Anything without a shape to follow (a free-form map or list): YAML.
        text = "" if value in (None, {}, []) else yaml.safe_dump(value, sort_keys=False, default_flow_style=False)
        return TextArea(text, classes="control yaml", show_line_numbers=False, compact=True)

    @property
    def value(self) -> Any:
        f = self.field
        if f.kind == "object" and (f.group or f.children):
            return self.query_one(Form).value
        control = self.query_one(".control")
        if isinstance(control, (EntryTable, ImageInput, PickList)):
            return control.value
        if isinstance(control, Checkbox):
            return control.value
        if isinstance(control, Select):
            return None if control.value is Select.NULL else control.value
        if isinstance(control, Input):
            text = control.value
            if f.kind in ("int", "number"):
                number = forms.parse_number(text, f.kind)
                return number if number is not None or not text.strip() else text
            return text
        if isinstance(control, TextArea):
            text = control.text
            if control.has_class("lines"):
                items = [line.strip() for line in text.splitlines() if line.strip()]
                if f.item is not None and f.item.kind in ("int", "number"):
                    items = [forms.parse_number(i, f.item.kind) if forms.parse_number(i, f.item.kind) is not None else i for i in items]
                return items or None
            if not text.strip():
                return None
            try:
                return yaml.safe_load(text)
            except yaml.YAMLError:
                return text
        return None  # pragma: no cover

    def show_error(self, message: str) -> None:
        label = self.query_one(".error", Label)
        label.update(escape(message))
        label.set_class(bool(message), "shown")


class Form(Vertical):
    """A FieldInput per field; .value is the form's values, nested like the fields."""

    def __init__(self, fields: list[forms.Field], values: dict, **kwargs):
        super().__init__(**kwargs)
        self.add_class("form")
        self.fields = fields
        self.values = values

    def compose(self) -> ComposeResult:
        yield Label("", classes="form-error error")
        for f in self.fields:
            yield FieldInput(f, self.values.get(f.key, f.initial))

    @property
    def value(self) -> dict:
        return {child.field.key: child.value for child in self.children if isinstance(child, FieldInput)}

    def show_problems(self, problems: list[tuple[tuple, str]]) -> None:
        """Shows each problem under the field its path falls in (the deepest
        one), or at the top when none matches."""
        inputs = list(self.query(FieldInput))
        for item in inputs:
            item.show_error("")
        general = []
        found: dict[FieldInput, list[str]] = {}
        for path, message in problems:
            best = max(
                (i for i in inputs if tuple(path[: len(i.field.path)]) == i.field.path), key=lambda i: len(i.field.path), default=None
            )
            if best is None:
                general.append(message if not path else f"{'.'.join(map(str, path))}: {message}")
            else:
                rest = path[len(best.field.path) :]
                found.setdefault(best, []).append(f"{'.'.join(map(str, rest))}: {message}" if rest else message)
        for item, messages in found.items():
            item.show_error("; ".join(messages))
        top = self.query_one(".form-error", Label)
        top.update(escape("; ".join(general)))
        top.set_class(bool(general), "shown")
