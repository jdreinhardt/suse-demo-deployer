"""Editing environment files the way a person would: only what changed.

An environment file is written by hand and full of comments, and the wizard
edits it. A YAML library that loads and dumps the whole file rewrites lines
nobody touched (flow-style spacing, blank lines, quoting), so EnvFile edits
the text instead. ruamel.yaml finds where each key sits; an edit replaces,
inserts or removes the lines of one entry, and leaves every other line,
comments included, as it was. Each edit is checked by parsing the result.
"""

from __future__ import annotations

import copy
import io
import json
import re
from pathlib import Path
from typing import Any

import yaml
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq
from ruamel.yaml.error import YAMLError as RuamelError

from .errors import DemoError


def plain(value: Any) -> Any:
    """ruamel's types (CommentedMap, ScalarFloat, ...) as plain Python values."""
    if isinstance(value, dict):
        return {str(k): plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [plain(v) for v in value]
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float):
        return float(value)
    if isinstance(value, str):
        return str(value)
    return value


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _inside(line: str, column: int) -> bool:
    """Whether line belongs to an entry whose key is at column: deeper, or a
    sequence item written level with the key."""
    indent = _indent(line)
    return indent > column or (indent == column and line.lstrip(" ").startswith("- "))


def _is_filler(line: str) -> bool:
    """A blank or comment-only line."""
    stripped = line.strip()
    return not stripped or stripped.startswith("#")


def _flow(value: Any, spaced: bool) -> str:
    """A value on one line, as YAML flow style."""
    if isinstance(value, dict):
        inner = ", ".join(f"{_scalar(k)}: {_flow(v, spaced)}" for k, v in value.items())
        return "{}" if not value else (f"{{ {inner} }}" if spaced else f"{{{inner}}}")
    if isinstance(value, list):
        inner = ", ".join(_flow(v, spaced) for v in value)
        return "[]" if not value else (f"[ {inner} ]" if spaced else f"[{inner}]")
    return _scalar(value)


def _scalar(value: Any) -> str:
    """One scalar inside flow style ({ } or [ ]), quoted only where that needs it."""
    return yaml.safe_dump([value], default_flow_style=True, width=1 << 20).strip()[1:-1]


def _plain_scalar(value: Any) -> str:
    """One scalar as a block mapping's value, quoted only where that needs it."""
    if isinstance(value, str) and "\n" in value:
        return json.dumps(value)  # a double-quoted YAML string, on one line
    return yaml.safe_dump({"k": value}, default_flow_style=False, width=1 << 20)[3:].rstrip("\n")


def _eol_comment(line: str, start: int) -> tuple[int, str] | None:
    """The comment at the end of line, looking from column start: (its column, its text)."""
    quote = None
    for i in range(start, len(line)):
        ch = line[i]
        if quote:
            if ch == quote:
                quote = None
        elif ch in "'\"":
            quote = ch
        elif ch == "#" and i > 0 and line[i - 1] in " \t":
            return i, line[i:].rstrip("\n")
    return None


def _with_comment(text: str, comment: tuple[int, str] | None) -> str:
    """text with the comment at the column it had, or two spaces after when text is now longer."""
    if not comment:
        return text
    column, body = comment
    return text + (" " * (column - len(text)) if len(text) < column - 1 else "  ") + body


class EnvFile:
    def __init__(self, text: str, path: Path | None = None):
        self.path = path
        self.text = text
        self._order: list[str] = []  # update's top-level keys, in the order wanted
        self._yaml = YAML()
        self._yaml.preserve_quotes = True
        sequence = re.search(r"^( *)\S[^\n]*:\s*\n\1( *)- ", text, re.M)
        self.seq_offset = len(sequence.group(2)) if sequence else 2
        self._parse()

    # --- Reading ----------------------------------------------------------------

    @classmethod
    def load(cls, path: Path) -> EnvFile:
        return cls(Path(path).read_text(), Path(path))

    def _parse(self) -> None:
        try:
            tree = self._yaml.load(self.text) if self.text.strip() else CommentedMap()
        except RuamelError as exc:
            raise DemoError(f"{self.path or 'environment file'} is not valid YAML: {exc}") from None
        if tree is None:
            tree = CommentedMap()
        if not isinstance(tree, CommentedMap):
            raise DemoError(f"{self.path or 'environment file'}: expected a mapping at the top")
        self.tree = tree
        self.lines = self.text.splitlines(keepends=True)

    @property
    def data(self) -> dict:
        return plain(self.tree)

    def get(self, keys: tuple, default: Any = None) -> Any:
        node: Any = self.data
        for key in keys:
            if not isinstance(node, dict) or key not in node:
                return default
            node = node[key]
        return node

    # --- Editing ----------------------------------------------------------------

    def set(self, keys: tuple, value: Any) -> None:
        target = self.data
        node = target
        for key in keys[:-1]:
            if not isinstance(node.get(key), dict):
                node[key] = {}
            node = node[key]
        node[keys[-1]] = value
        self.update(target)

    def remove(self, keys: tuple) -> None:
        target = self.data
        node = target
        for key in keys[:-1]:
            node = node.get(key)
            if not isinstance(node, dict):
                return
        if keys[-1] in node:
            del node[keys[-1]]
            self.update(target)

    def update(self, target: dict) -> None:
        """Edits the text until it parses to target, one entry at a time. A new
        top-level key goes after the one before it in target, not at the end."""
        target = copy.deepcopy(target)
        self._order = list(target)
        while (change := self._first_change(self.tree, target, ())) is not None:
            kind, path, value = change
            before = self.text
            getattr(self, f"_{kind}")(path, value)
            if self.text == before:
                raise DemoError(f"could not {kind} {'.'.join(map(str, path))} in the environment file")
            self._parse()

    def _first_change(self, node: CommentedMap, target: dict, path: tuple) -> tuple | None:
        for key in list(node):
            if key not in target:
                return ("delete", (*path, key), None)
        for key, want in target.items():
            if key not in node:
                return ("insert", (*path, key), want)
            have = node[key]
            if plain(have) == want:
                continue
            if isinstance(have, CommentedMap) and have and not have.fa.flow_style() and isinstance(want, dict) and want:
                found = self._first_change(have, want, (*path, key))
                if found:
                    return found
                continue
            return ("replace", (*path, key), want)
        return None

    def _node(self, path: tuple) -> Any:
        node: Any = self.tree
        for key in path:
            node = node[key]
        return node

    def _entry_range(self, path: tuple) -> tuple[int, int]:
        """Line range [start, end) of the entry for path: its key line, what it
        holds, and no trailing blank or comment lines at its own indent."""
        parent = self._node(path[:-1])
        line, column = parent.lc.key(path[-1])
        end = line + 1
        while end < len(self.lines) and (_is_filler(self.lines[end]) or _inside(self.lines[end], column)):
            end += 1
        while end - 1 > line and (
            not self.lines[end - 1].strip() or (_is_filler(self.lines[end - 1]) and _indent(self.lines[end - 1]) <= column)
        ):
            end -= 1
        return line, end

    def _render(
        self, key: str, value: Any, column: int, comment: tuple[int, str] | None = None, flow: bool | None = None, spaced: bool = True
    ) -> list[str]:
        """The lines of `key: value` at column. Scalars, and collections that
        were written inline, stay on one line; others are block style."""
        pad = " " * column
        head = f"{pad}{_scalar(key)}:"
        inline = not isinstance(value, (dict, list)) or not value or bool(flow)
        if inline:
            text = _flow(value, spaced) if isinstance(value, (dict, list)) else _plain_scalar(value)
            return [_with_comment(f"{head} {text}", comment) + "\n"]
        body = self._block(value, column + 2)
        return [_with_comment(head, comment) + "\n", *body]

    def _block(self, value: Any, column: int) -> list[str]:
        dumper = YAML()
        dumper.indent(mapping=2, sequence=2 + self.seq_offset, offset=self.seq_offset)
        dumper.width = 1 << 20
        out = io.StringIO()
        dumper.dump(_commented(value), out)
        pad = " " * column
        if isinstance(value, list):
            # Sequence items sit seq_offset past their key, not a full mapping indent.
            pad = " " * (column - 2 + self.seq_offset)
            lines = [
                line[self.seq_offset :] if line.startswith(" " * self.seq_offset) else line
                for line in out.getvalue().splitlines(keepends=True)
            ]
        else:
            lines = out.getvalue().splitlines(keepends=True)
        return [pad + line if line.strip() else line for line in lines]

    def _splice(self, start: int, end: int, new: list[str]) -> None:
        lines = self.lines[:start] + new + self.lines[end:]
        self.text = "".join(lines)

    def _replace(self, path: tuple, value: Any) -> None:
        parent = self._node(path[:-1])
        line, column = parent.lc.key(path[-1])
        start, end = self._entry_range(path)
        old = parent[path[-1]]
        value_col = parent.lc.value(path[-1])[1] if not isinstance(old, (CommentedMap, CommentedSeq)) or old.fa.flow_style() else column
        key_line = self.lines[line]
        comment = _eol_comment(key_line, value_col if parent.lc.value(path[-1])[0] == line else len(key_line.rstrip("\n")))
        if not comment and isinstance(old, (CommentedMap, CommentedSeq)) and not old.fa.flow_style():
            comment = _eol_comment(key_line, column + len(str(path[-1])) + 1)
        flow = isinstance(old, (CommentedMap, CommentedSeq)) and old.fa.flow_style()
        spaced = "{ " in key_line or "[ " in key_line
        self._splice(start, end, self._render(path[-1], value, column, comment, flow=flow and _small(value), spaced=spaced))

    def _delete(self, path: tuple, _: Any) -> None:
        start, end = self._entry_range(path)
        self._splice(start, end, [])

    def _insert(self, path: tuple, value: Any) -> None:
        parent_path, key = path[:-1], path[-1]
        parent = self._node(parent_path)
        if parent_path and (not isinstance(parent, CommentedMap) or not parent or parent.fa.flow_style()):
            # An empty or inline parent: write the parent afresh with the new key.
            want = plain(parent) if isinstance(parent, dict) else {}
            want[key] = value
            self._replace(parent_path, want)
            return
        if parent:
            last = list(parent)[-1]
            column = parent.lc.key(last)[1]
            if parent_path:
                # After the parent's last line, so commented-out hints in it stay above.
                _, end = self._entry_range(parent_path)
            else:
                end = self._after_previous(parent, key)
                if end is None:
                    end = len(self.lines)
                    while end > 0 and not self.lines[end - 1].strip():
                        end -= 1
            new = self._render(key, value, column)
            if not parent_path:
                new = ["\n", *new]  # top-level sections are separated by a blank line
            self._splice(end, end, new)
        else:  # an empty file
            self._splice(len(self.lines), len(self.lines), self._render(key, value, 0))

    def _after_previous(self, top: CommentedMap, key: str) -> int | None:
        """Where a new top-level key goes: just after the entry of the key
        before it in update's target that the file already has. None when it
        has none of them, or the key is not in the target."""
        if key not in self._order:
            return None
        for previous in reversed(self._order[: self._order.index(key)]):
            if previous in top:
                return self._entry_range((previous,))[1]
        return None

    # --- Writing ----------------------------------------------------------------

    def write(self, path: Path | None = None, expect: dict | None = None) -> Path:
        """Writes the text, after checking it parses to what was meant."""
        path = Path(path or self.path)
        try:
            parsed = yaml.safe_load(self.text) or {}
        except yaml.YAMLError as exc:
            raise DemoError(f"not writing {path}: the result does not parse ({exc})") from None
        if parsed != (expect if expect is not None else self.data):
            raise DemoError(f"not writing {path}: the result does not read back as intended")
        path.write_text(self.text)
        self.path = path
        return path

    @classmethod
    def new(cls, data: dict, header: str | None = None, comments: dict[tuple, str] | None = None) -> EnvFile:
        """A fresh file: header as a comment block, data in block style, and a
        comment line above each key path in comments."""
        made = cls("", None)
        made.update(data)
        lines = made.text.splitlines(keepends=True)
        for keys, text in sorted((comments or {}).items(), key=lambda item: -made._node(item[0][:-1]).lc.key(item[0][-1])[0]):
            line, column = made._node(keys[:-1]).lc.key(keys[-1])
            lines[line:line] = [f"{' ' * column}# {part}\n".rstrip() + "\n" for part in text.splitlines()]
        top = [f"# {part}".rstrip() + "\n" for part in (header or "").splitlines()]
        made.text = "".join(top + (["\n"] if top else []) + lines)
        made._parse()
        return made


def _small(value: Any) -> bool:
    return len(_flow(value, True)) <= 60 and not any(
        isinstance(v, (dict, list)) and v for v in (value.values() if isinstance(value, dict) else value)
    )


def _commented(value: Any) -> Any:
    if isinstance(value, dict):
        node = CommentedMap()
        for k, v in value.items():
            node[k] = _commented(v)
        return node
    if isinstance(value, list):
        return CommentedSeq([_commented(v) for v in value])
    return value
