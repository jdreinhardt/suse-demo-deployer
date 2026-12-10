"""A component's inputs as a form, for the wizard; nothing here draws anything.

fields_for turns the `inputs:` a component declares into Fields: one per
input, nested for objects and for dotted names (server.instance_type and
server.data_disk_size become a `server` group). values_from_entry fills them
from an environment file's entry; entry_from_values turns what the form holds
back into an entry, leaving out every value that equals its default, so a
component left on its defaults is written as `{}`. problems says what is
wrong, against the field it is wrong in.

A new component needs no code here: its inputs are the form.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import yaml

from . import schema

NO_DEFAULT = object()
ARCHES = ["x86_64", "arm64"]


@dataclass
class Field:
    key: str  # the name within its parent
    path: tuple[str, ...]  # from the component's entry
    kind: str  # one of schema.TYPES
    description: str = ""
    default: Any = NO_DEFAULT
    optional: bool = False
    choices: list = field(default_factory=list)  # an enum's values; an image's catalog names
    arches: dict[str, list[str]] = field(default_factory=dict)  # image name -> arches it is built for
    names: dict[str, str] = field(default_factory=dict)  # image name -> what the catalog calls it
    only_with: list[str] = field(default_factory=list)  # asked for only when one of these components is chosen
    suggestions: list = field(default_factory=list)  # well-known values, from the component's suggestions file
    extras: dict[str, dict] = field(default_factory=dict)  # suggestion_extras: key -> its label and total texts
    suggest_from: list[str] = field(default_factory=list)  # <component>.<input> whose names are offered
    offered: list | None = None  # what suggest_from comes to in this environment; the wizard sets it
    minimum: int | float | None = None
    maximum: int | float | None = None
    item: Field | None = None  # a list's items
    value: Field | None = None  # a map's values
    children: list[Field] = field(default_factory=list)  # an object's properties, or a group's inputs
    group: bool = False  # a group of dotted names rather than an object input

    @property
    def picks(self) -> list:
        """The values to offer as a pick list: the suggestions file's, and the names suggest_from found."""
        return [*self.suggestions, *(self.offered or [])]

    @property
    def label(self) -> str:
        return self.key.replace("_", " ").capitalize()

    @property
    def has_default(self) -> bool:
        return self.default is not NO_DEFAULT

    @property
    def required(self) -> bool:
        return not self.optional and not self.has_default and not self.group

    @property
    def initial(self) -> Any:
        """What the form starts with when the entry does not set it."""
        if self.has_default:
            return self.default
        if self.kind == "object":
            return {child.key: child.initial for child in self.children}
        return None


def fields_for(inputs: dict, catalog: dict | None = None, prefix: tuple[str, ...] = (), folder: Path | None = None) -> list[Field]:
    """The fields for a component's inputs, in the order they are declared.
    folder is the component's, where suggestions files are read from."""
    catalog = catalog or {}
    nested: dict[str, Any] = {}
    for name, spec in inputs.items():
        if name in schema.RESERVED_ENTRY_KEYS:
            continue
        head, _, rest = name.partition(".")
        if rest:
            nested.setdefault(head, {"__dotted__": {}})["__dotted__"][rest] = spec
        else:
            nested[name] = spec
    return [_field(name, spec, (*prefix, name), catalog, folder) for name, spec in nested.items()]


def visible(fields: list[Field], chosen: set[str] | list[str]) -> list[Field]:
    """The fields to ask for when chosen are the environment's components: an
    input marked only_with one of them is left out unless one is there."""
    kept = []
    for f in fields:
        if f.only_with and not set(f.only_with) & set(chosen):
            continue
        if f.group:
            f = replace(f, children=visible(f.children, chosen))
            if not f.children:
                continue
        kept.append(f)
    return kept


def shape(fields: list[Field]) -> tuple:
    """Which fields there are, nested: two forms with one shape ask the same things."""
    return tuple((f.key, shape(f.children)) for f in fields)


def each_field(fields: list[Field]):
    """Every field, nested ones too: an object's children, a list's item and a map's value."""
    for f in fields:
        yield f
        yield from each_field(f.children)
        for inner in (f.item, f.value):
            if inner is not None:
                yield from each_field([inner])


def _field(name: str, spec: dict, path: tuple[str, ...], catalog: dict, folder: Path | None = None) -> Field:
    if "__dotted__" in spec:
        return Field(name, path, "object", group=True, children=fields_for(spec["__dotted__"], catalog, path, folder))
    kind = spec["type"]
    made = Field(
        name,
        path,
        kind,
        description=spec.get("description", ""),
        default=spec.get("default", NO_DEFAULT),
        optional=bool(spec.get("optional")),
        minimum=spec.get("min"),
        maximum=spec.get("max"),
        only_with=list(spec.get("only_with") or []),
        suggest_from=list(spec.get("suggest_from") or []),
        suggestions=_suggestions(folder, spec.get("suggestions")),
        extras=dict(spec.get("suggestion_extras") or {}),
    )
    if kind == "enum":
        made.choices = list(spec.get("values") or [])
    elif kind == "image":
        allowed = spec.get("images")
        made.choices = [i for i in allowed if i in catalog] if allowed else sorted(catalog)
        made.arches = {key: _arches(catalog[key]) for key in made.choices}
        made.names = {key: catalog[key].get("name") or key for key in made.choices}
    elif kind == "list" and "items" in spec:
        made.item = _field("item", spec["items"], (), catalog, folder)
    elif kind == "map" and "values" in spec:
        made.value = _field("value", spec["values"], (), catalog, folder)
    elif kind == "object":
        made.children = [_field(k, v, (*path, k), catalog, folder) for k, v in (spec.get("properties") or {}).items()]
    return made


def _suggestions(folder: Path | None, name: str | None) -> list:
    """The well-known values a suggestions file lists; none when it cannot be read."""
    if not name or folder is None:
        return []
    try:
        found = yaml.safe_load((folder / name).read_text())
    except (OSError, yaml.YAMLError):
        return []
    return found if isinstance(found, list) else []


def suggestion_value(item: Field | None, suggestion: Any) -> Any:
    """What a suggestion puts in the file: for an object, only the keys the
    input has (a suggestions file may say more about each, such as its size)."""
    if item is not None and item.kind == "object" and isinstance(suggestion, dict):
        keys = {c.key for c in item.children}
        return {k: v for k, v in suggestion.items() if k in keys}
    return suggestion


def extras_of(item: Field | None, suggestion: Any) -> dict:
    """What a suggestion carries beyond the input's own keys, leaving out note
    and requires, which mean the same for every component."""
    if item is None or item.kind != "object" or not isinstance(suggestion, dict):
        return {}
    own = {c.key for c in item.children} | schema.SUGGESTION_KEYS
    return {k: v for k, v in suggestion.items() if k not in own}


def extra_labels(f: Field, suggestion: Any) -> list[tuple[str, bool]]:
    """Each extra a suggestion carries, as the pick list shows it beside the
    entry, and whether the component declared how. A declared label has
    {value} replaced, and a blank one hides the extra; any other extra is
    shown as "key value"."""
    shown = []
    for key, value in extras_of(f.item, suggestion).items():
        label = (f.extras.get(key) or {}).get("label")
        if label is None:
            shown.append((f"{key} {_plain(value)}", False))
        elif label:
            shown.append((label.replace("{value}", _plain(value)), True))
    return shown


def extra_totals(f: Field, offered: list, ticked: list) -> list[str]:
    """A line per declared total: its text with {value} replaced by the sum
    over the ticked suggestions. Left out when no suggestion offered has a
    number for it."""
    lines = []
    for key, how in f.extras.items():
        if not how.get("total") or not any(_number(extras_of(f.item, s).get(key)) is not None for s in offered):
            continue
        total = sum(n for s in ticked if (n := _number(extras_of(f.item, s).get(key))) is not None)
        lines.append(how["total"].replace("{value}", _plain(total)))
    return lines


def _number(value: Any) -> int | float | None:
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _plain(value: Any) -> str:
    """A value as words: a list's items joined, a float to two places."""
    if isinstance(value, list):
        return ", ".join(_plain(v) for v in value)
    if isinstance(value, float):
        value = round(value, 2)
        return str(int(value)) if value.is_integer() else str(value)
    return str(value)


def suggest_sources(inputs: dict) -> set[str]:
    """The components an input's suggest_from names, anywhere in inputs."""
    found: set[str] = set()

    def walk(spec: Any) -> None:
        if isinstance(spec, dict):
            for ref in spec.get("suggest_from") or []:
                if isinstance(ref, str):
                    found.add(ref.split(".")[0])
            for value in spec.values():
                walk(value)

    walk(inputs)
    return found


def _arches(entry: dict) -> list[str]:
    found = list(((entry.get("sources") or {}).get("aws") or {}).get("ssm_parameters") or {})
    return [a for a in ARCHES if a in found] or found


# --- Image values -------------------------------------------------------------------

_ARCH_NAMES = {"x86_64": "x86_64", "amd64": "x86_64", "amd": "x86_64", "arm64": "arm64", "aarch64": "arm64", "arm": "arm64"}


def split_image(value: str | None) -> tuple[str | None, str | None, str | None]:
    """<name>[:<arch>][@<ami>] as (name, arch, ami); arch spelled x86_64 or arm64."""
    if not value:
        return None, None, None
    match = re.match(schema.IMAGE_PATTERN, value)
    if not match:
        return value, None, None
    return match.group(1), _ARCH_NAMES.get(match.group(2) or "", None), match.group(3)


def join_image(name: str | None, arch: str | None = None, ami: str | None = None) -> str | None:
    if not name:
        return None
    return name + (f":{arch}" if arch else "") + (f"@{ami}" if ami else "")


# --- Between the form and the file ------------------------------------------------


def values_from_entry(fields: list[Field], entry: dict | None) -> dict:
    """What the form holds for an entry: its values, and the defaults for the rest."""
    entry = entry or {}
    values = {}
    for f in fields:
        if f.kind == "object" and (f.group or f.children):
            sub = entry.get(f.key)
            values[f.key] = values_from_entry(f.children, sub if isinstance(sub, dict) else {})
        else:
            values[f.key] = entry[f.key] if f.key in entry else f.initial
    return values


def entry_from_values(fields: list[Field], values: dict, written: dict | None = None) -> dict:
    """The entry for what the form holds: values that differ from their defaults,
    every required one, and (when editing) every one the file already sets, so
    a value someone wrote out on purpose stays. Empty text and unset optional
    values are left out."""
    written = written if isinstance(written, dict) else {}
    entry = {}
    for f in fields:
        value = values.get(f.key)
        if f.kind == "object" and (f.group or f.children):
            sub = entry_from_values(f.children, value or {}, written.get(f.key))
            if sub:
                entry[f.key] = sub
            continue
        if (value is None or value == "") and not f.required:
            continue
        if f.has_default and value == f.default and f.key not in written:
            continue
        entry[f.key] = value
    return entry


def merge_entry(existing: dict | None, inputs: dict, fields: list[Field]) -> dict:
    """The component's entry with its inputs replaced by inputs: every other key
    (enabled, source, terraform_vars, anything unknown) stays as it was."""
    owned = {f.key for f in fields}
    kept = {k: v for k, v in (existing or {}).items() if k not in owned}
    return {**kept, **inputs}


def problems(entry: dict, inputs: dict, name: str, catalog_keys: set[str]) -> list[tuple[tuple, str]]:
    """What is wrong with a component's entry: (the path to the value, the message)."""
    entry_schema = schema.component_entry_schema(inputs, name)
    return schema.problems_at(entry, entry_schema, catalog_keys)


def parse_number(text: str, kind: str) -> int | float | None:
    """A typed number from a text field, or None when it is not one."""
    text = text.strip()
    if not text:
        return None
    try:
        return int(text) if kind == "int" else float(text) if "." in text or "e" in text.lower() else int(text)
    except ValueError:
        return None
