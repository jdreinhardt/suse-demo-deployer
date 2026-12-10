#!/usr/bin/env python3
"""Pin newer Ansible collections in requirements.yml, and say what could break.

    scripts/bump_collections.py                      every collection to its latest release
    scripts/bump_collections.py community.general    one, to its latest
    scripts/bump_collections.py community.general=14.2.0
    scripts/bump_collections.py --check              list what is newer, change nothing
    scripts/bump_collections.py --dry-run            report as for a bump, write nothing
    scripts/bump_collections.py --all                also list changes to modules not in use

The tool installs the collections in requirements.yml at the exact versions it
pins, so a bump is deliberate. For each one this reads Galaxy for the new
release, then reads that release's own changelogs/changelog.yaml and prints
every breaking change and removal between the pinned version and the new one,
marking those that name a module the bundled playbooks use. It also checks the
release's requires_ansible against the ansible-core floor in pyproject.toml.

What it cannot do is run the playbooks: after a bump, deploy the components
that use the flagged modules (it lists them) before relying on it.

Run it with the project's Python (.venv/bin/python), which has PyYAML.
--check exits 1 when a newer release exists, so it can run in CI.
"""

from __future__ import annotations

import argparse
import io
import json
import re
import sys
import tarfile
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
REQUIREMENTS = ROOT / "requirements.yml"
PYPROJECT = ROOT / "pyproject.toml"
PLAYBOOK_ROOTS = [ROOT / "components", ROOT / "examples" / "components"]
GALAXY = "https://galaxy.ansible.com"
INDEX = GALAXY + "/api/v3/plugin/ansible/content/published/collections/index/{namespace}/{name}/"
# The changelog sections that can break a playbook that worked before.
RISKY = ("breaking_changes", "removed_features")


def fail(message: str, code: int = 2) -> None:
    print(f"error: {message}", file=sys.stderr)
    sys.exit(code)


def fetch(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "suse-demo-bump-collections"})
    with urllib.request.urlopen(request, timeout=120) as response:
        return response.read()


def fetch_json(url: str) -> dict:
    return json.loads(fetch(url if url.startswith("http") else GALAXY + url))


# --- Versions ----------------------------------------------------------------------


def version_tuple(text: str) -> tuple[int, ...]:
    if not re.fullmatch(r"\d+(\.\d+)*", str(text)):
        raise ValueError(f"{text!r} is not a release version such as 14.1.0")
    return tuple(int(p) for p in str(text).split("."))


def satisfies(version: str, spec: str) -> bool:
    """Whether version meets a requires_ansible spec such as '>=2.16.0' or '>=2.15,<2.20'."""
    have = version_tuple(version)
    for clause in (c.strip() for c in spec.split(",") if c.strip()):
        found = re.fullmatch(r"(>=|<=|==|!=|>|<)\s*([\d.]+)", clause)
        if not found:
            continue  # a form this does not read: not a reason to refuse
        op, wanted = found[1], version_tuple(found[2])
        width = max(len(have), len(wanted))
        a, b = have + (0,) * (width - len(have)), wanted + (0,) * (width - len(wanted))
        if not {">=": a >= b, "<=": a <= b, "==": a == b, "!=": a != b, ">": a > b, "<": a < b}[op]:
            return False
    return True


def ansible_core_floor() -> str | None:
    """The lowest ansible-core pyproject.toml allows: what a user may have installed."""
    found = re.search(r'"ansible-core\s*>=\s*([\d.]+)', PYPROJECT.read_text())
    return found[1] if found else None


# --- requirements.yml ----------------------------------------------------------------


def read_pins() -> dict[str, str]:
    raw = yaml.safe_load(REQUIREMENTS.read_text()) or {}
    pins = {}
    for entry in raw.get("collections") or []:
        if not entry.get("version"):
            fail(f"{REQUIREMENTS.name}: {entry.get('name')} has no version; pin it by hand first")
        pins[entry["name"]] = str(entry["version"])
    return pins


def write_pins(changes: dict[str, str]) -> None:
    """Rewrites only the version lines, so comments and layout stay."""
    lines = REQUIREMENTS.read_text().splitlines(keepends=True)
    current = None
    for i, line in enumerate(lines):
        if found := re.match(r"\s*-\s*name:\s*(\S+)", line):
            current = found[1]
        elif current in changes and (found := re.match(r"(\s*version:\s*)\S+", line)):
            lines[i] = f"{found[1]}{changes[current]}\n"
            current = None
    REQUIREMENTS.write_text("".join(lines))
    if (left := {n: v for n, v in changes.items() if read_pins().get(n) != v}) != {}:
        fail(f"could not rewrite {REQUIREMENTS.name} for {', '.join(left)}")


# --- What could break ------------------------------------------------------------------


def modules_used(collection: str) -> dict[str, set[str]]:
    """Module -> the components whose playbooks call it by its full name."""
    pattern = re.compile(re.escape(collection) + r"\.([a-z0-9_]+)")
    used: dict[str, set[str]] = {}
    for root in PLAYBOOK_ROOTS:
        for path in root.rglob("*.y*ml"):
            for module in pattern.findall(path.read_text(errors="replace")):
                used.setdefault(module, set()).add(path.relative_to(root).parts[0])
    return used


@dataclass
class Release:
    name: str
    version: str
    requires_ansible: str
    repository: str
    changelog: dict = field(default_factory=dict)  # changelog.yaml's releases


def release(name: str, version: str | None) -> Release:
    namespace, _, short = name.partition(".")
    index = fetch_json(INDEX.format(namespace=namespace, name=short))
    version = version or index["highest_version"]["version"]
    try:
        detail = fetch_json(f"{index['versions_url']}{version}/")
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            fail(f"{name} {version} is not on Galaxy")
        raise
    archive = fetch(detail["download_url"])
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tf:
        try:
            member = tf.extractfile("changelogs/changelog.yaml")
        except KeyError:
            member = None
        changelog = (yaml.safe_load(member.read()) or {}).get("releases", {}) if member else {}
    return Release(name, version, detail.get("requires_ansible") or "", (detail.get("metadata") or {}).get("repository") or "", changelog)


def risky_changes(new: Release, pinned: str) -> list[tuple[str, str, str]]:
    """(version, section, entry) for each breaking change or removal after pinned, up to new."""
    low, high = version_tuple(pinned), version_tuple(new.version)
    found = []
    for version in sorted(new.changelog, key=version_tuple):
        if low < version_tuple(version) <= high:
            changes = (new.changelog[version] or {}).get("changes") or {}
            for section in RISKY:
                found += [(version, section, " ".join(str(e).split())) for e in changes.get(section) or []]
    return found


def changelog_gap(new: Release, pinned: str) -> str | None:
    """A changelog.yaml can start at the new release's major, leaving out the
    releases between the pin and that. Says so, when it does."""
    if not new.changelog:
        return f"{new.name} {new.version} ships no changelogs/changelog.yaml; read {new.repository or 'its changelog'} instead"
    first = min(new.changelog, key=version_tuple)
    if version_tuple(first) > version_tuple(pinned) and version_tuple(first)[0] > version_tuple(pinned)[0] + 1:
        return f"its changelog starts at {first}; read the releases between {pinned} and {first} in {new.repository or 'its repository'}"
    return None


def mentions(entry: str, collection: str, module: str) -> bool:
    return re.search(rf"(?<![\w.]){re.escape(module)}\b|{re.escape(collection)}\.{re.escape(module)}\b", entry) is not None


def subject(entry: str) -> str | None:
    """The module or plugin an entry is about, from its usual 'name - text' or
    'name become plugin - text' form; None for an entry about the whole collection."""
    found = re.match(r"([\w.]+)(?:\s+[a-z ]+?)?\s+-\s", entry)
    return found[1].rsplit(".", 1)[-1] if found else None


# --- The command ----------------------------------------------------------------------------


def parse_targets(args: list[str], pins: dict[str, str]) -> dict[str, str | None]:
    if not args:
        return dict.fromkeys(pins)
    targets: dict[str, str | None] = {}
    for arg in args:
        name, _, version = arg.partition("=")
        if name not in pins:
            fail(f"{name} is not in {REQUIREMENTS.name} ({', '.join(pins)})")
        if version:
            try:
                version_tuple(version)
            except ValueError as exc:
                fail(str(exc))
        targets[name] = version or None
    return targets


def report(new: Release, pinned: str, floor: str | None, show_all: bool = False) -> list[str]:
    """Prints what a bump from pinned to new means: every breaking change or
    removal that names a module the playbooks use (marked !) or is about the
    whole collection, and a count of those about other modules (listed with
    show_all). Returns the components to deploy and check."""
    used = modules_used(new.name)
    print(f"\n{new.name} {pinned} -> {new.version}")
    if new.requires_ansible and floor and not satisfies(floor, new.requires_ansible):
        print(f"  ! needs ansible-core {new.requires_ansible}; pyproject.toml allows {floor}. Raise ansible-core's floor there too.")
    changes = risky_changes(new, pinned)
    flagged: set[str] = set()
    elsewhere = 0
    for version, section, entry in changes:
        hits = sorted(m for m in used if mentions(entry, new.name, m))
        if not hits and subject(entry) is not None and not show_all:
            elsewhere += 1
            continue
        mark = "  ! " if hits else "    "
        print(f"{mark}{version} {section.replace('_', ' ')}: {entry}")
        for module in hits:
            flagged.update(used[module])
    if not changes:
        print("    no breaking changes or removals in its changelog")
    if elsewhere:
        print(f"    and {elsewhere} about modules and plugins the playbooks do not use (--all lists them)")
    if gap := changelog_gap(new, pinned):
        print(f"  ! {gap}")
    in_use = ", ".join(f"{m} ({', '.join(sorted(c))})" for m, c in sorted(used.items())) or "none"
    print(f"  modules the playbooks use: {in_use}")
    if new.repository:
        print(f"  changelog: {new.repository}")
    return sorted(flagged)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("collections", nargs="*", metavar="NAME[=VERSION]", help="collections to bump (default: all, to their latest)")
    parser.add_argument("--check", action="store_true", help="list newer releases; change nothing; exit 1 if there are any")
    parser.add_argument("--dry-run", action="store_true", help="report as for a bump without writing requirements.yml")
    parser.add_argument("--all", action="store_true", help="also list changes to modules the playbooks do not use")
    args = parser.parse_args()

    pins = read_pins()
    targets = parse_targets(args.collections, pins)
    floor = ansible_core_floor()
    changes: dict[str, str] = {}
    to_check: set[str] = set()
    for name, wanted in targets.items():
        new = release(name, wanted)
        if version_tuple(new.version) == version_tuple(pins[name]):
            print(f"{name} {pins[name]} is the {'requested' if wanted else 'latest'} release")
            continue
        if version_tuple(new.version) < version_tuple(pins[name]) and not wanted:
            print(f"{name} {pins[name]} is newer than Galaxy's highest ({new.version}); leaving it")
            continue
        to_check.update(report(new, pins[name], floor, show_all=args.all))
        changes[name] = new.version

    if not changes:
        return
    if args.check:
        sys.exit(1)
    print()
    if args.dry_run:
        print("(dry run: requirements.yml unchanged)")
        return
    write_pins(changes)
    print(f"Wrote {REQUIREMENTS.name}. The next ansible stage installs them into the tool's cache.")
    print("Then run the tests (.venv/bin/pytest), and deploy before relying on it:")
    if to_check:
        print(f"  a change above names a module these components use: {', '.join(to_check)}. Deploy them and run their playbooks.")
    else:
        print("  nothing above names a module the playbooks use; a deploy of mlm and rancher still runs every one of them.")


if __name__ == "__main__":
    main()
