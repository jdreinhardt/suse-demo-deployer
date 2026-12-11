#!/usr/bin/env python3
"""Refresh catalog/prices.json from AWS's public Price List, and say what changed.

    scripts/bump_prices.py              rebuild the table and report the changes
    scripts/bump_prices.py --check      say whether AWS has published newer prices; change nothing
    scripts/bump_prices.py --dry-run    rebuild and report, write nothing

plan prices environments from the table that ships in catalog/, unless the
user has run 'suse-demo prices update', so this table is what most estimates
use. Like 'suse-demo prices update' without -e, it prices what the bundled
components' Terraform declares, keeping every instance type and EBS volume
type. Reading EC2's file (about 300 MB) takes a minute or two.

--check reads only the first lines of each file, where AWS puts its
Publication Date, so it takes seconds. It exits 0 when the table is
current, 1 when any file is newer, and 2 when it could not tell (AWS could
not be reached), so a scheduled job can tell the three apart
(.github/workflows/prices.yml).

Run it with the project's Python (.venv/bin/python): it uses the suse_demo package.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Iterable
from pathlib import Path

from suse_demo import costs, prices
from suse_demo.errors import DemoError

ROOT = Path(__file__).resolve().parent.parent
TABLE = ROOT / "catalog" / "prices.json"
COMPONENTS = ROOT / "components"
SHOWN = 12  # repriced instance types listed, biggest change first


def sources() -> set[str]:
    """The Price List files the bundled components need."""
    found, _ = costs.sources_for(costs.terraform_types(COMPONENTS))
    return found


def newer(table: dict, dates: dict[str, str]) -> list[str]:
    """A line for each file AWS has published since the table was built. A
    table from before source_dates were kept is compared by its newest date."""
    kept = table.get("source_dates") or {}
    lines = []
    for source, date in sorted(dates.items()):
        was = kept.get(source) or table.get("published", "")
        if date and date > was:
            lines.append(f"{source}: published {date[:10]}, the table has {was[:10] or 'none'}")
    return lines


def _flat(value: object, path: str = "") -> dict[str, object]:
    """A section as path -> value, so two can be compared entry by entry."""
    if isinstance(value, dict):
        flat: dict[str, object] = {}
        for key, inner in value.items():
            flat.update(_flat(inner, f"{path}.{key}" if path else str(key)))
        return flat
    return {path: value}


def _change(old: float, new: float) -> str:
    return f"{old:g} → {new:g} ({(new - old) / old:+.1%})" if old else f"{old:g} → {new:g}"


def changes(old: dict, new: dict) -> list[str]:
    """What differs between two tables, as lines to print: instance types
    added, removed and repriced (the biggest changes listed), and every other
    entry that changed."""
    old_sections, new_sections = old.get("sections") or {}, new.get("sections") or {}
    lines: list[str] = []
    old_types = (old_sections.get("instances") or {}).get("types") or {}
    new_types = (new_sections.get("instances") or {}).get("types") or {}
    operations = (new_sections.get("instances") or {}).get("operations") or []
    added = sorted(set(new_types) - set(old_types))
    removed = sorted(set(old_types) - set(new_types))
    if added:
        lines.append(f"instance types added ({len(added)}): {', '.join(added)}")
    if removed:
        lines.append(f"instance types removed ({len(removed)}): {', '.join(removed)}")
    repriced: list[tuple[float, str]] = []
    for kind in sorted(set(old_types) & set(new_types)):
        if old_types[kind] == new_types[kind]:
            continue
        moves = []
        for index, (was, now) in enumerate(zip(old_types[kind], new_types[kind], strict=False)):
            if was == now:
                continue
            name = prices.OPERATIONS.get(operations[index], operations[index]) if index < len(operations) else str(index)
            if was is None or now is None:
                moves.append((1.0, f"{name} {'now priced' if was is None else 'no longer priced'}"))
            else:
                moves.append((abs(now - was) / was if was else 1.0, f"{name} {_change(was, now)}"))
        if moves:
            repriced.append((max(size for size, _ in moves), f"{kind}: {'; '.join(text for _, text in moves)}"))
    if repriced:
        repriced.sort(key=lambda item: -item[0])
        lines.append(f"instance types repriced ({len(repriced)}){', the biggest changes:' if len(repriced) > SHOWN else ':'}")
        lines.extend(f"  {text}" for _, text in repriced[:SHOWN])
    for name in sorted((set(old_sections) | set(new_sections)) - {"instances"}):
        was, now = _flat(old_sections.get(name)), _flat(new_sections.get(name))
        for path in sorted(set(was) | set(now)):
            if was.get(path) != now.get(path):
                before, after = was.get(path), now.get(path)
                if isinstance(before, (int, float)) and isinstance(after, (int, float)):
                    lines.append(f"{name}.{path}: {_change(before, after)}")
                else:
                    lines.append(f"{name}.{path}: {json.dumps(before)} → {json.dumps(after)}")
    return lines


def main(argv: list[str] | None = None, read: Callable[[str], Iterable[str]] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--check", action="store_true", help="say whether AWS has published newer prices; change nothing")
    parser.add_argument("--dry-run", action="store_true", help="rebuild and report the changes without writing them")
    args = parser.parse_args(argv)
    try:
        return run(args, read)
    except DemoError as exc:  # AWS's files could not be fetched
        print(f"error: {exc}", file=sys.stderr)
        return 2


def run(args: argparse.Namespace, read: Callable[[str], Iterable[str]] | None) -> int:
    try:
        old = json.loads(TABLE.read_text())
    except (OSError, ValueError):
        old = {}
    needed = sources()
    if args.check:
        lines = newer(old, prices.published_dates(needed, read=read))
        for line in lines:
            print(line)
        if lines:
            print("Newer prices are published: scripts/bump_prices.py rebuilds the table.")
            return 1
        print(f"{TABLE.relative_to(ROOT)} is current: nothing newer than {old.get('published', '?')[:10]}.")
        return 0
    new = prices.build(needed, read=read, say=lambda line: print(line, file=sys.stderr))
    lines = changes(old, new)
    print(f"published: {old.get('published', 'none')[:10] or 'none'} → {new['published'][:10]}")
    for line in lines or ["no price changed"]:
        print(line)
    if old.get("sections") == new["sections"] and old.get("source_dates") == new["source_dates"]:
        print(f"{TABLE.relative_to(ROOT)} is already this table; nothing written.")
        return 0
    if args.dry_run:
        print(f"(dry run: {TABLE.relative_to(ROOT)} unchanged)")
        return 0
    prices.write(new, TABLE)
    print(f"Wrote {TABLE.relative_to(ROOT)}. Check an estimate ('suse-demo plan -e <name> --costs'), then commit it.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
