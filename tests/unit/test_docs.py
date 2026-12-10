"""The documentation stays in step with the code: links resolve, and the
README's command list names every command the CLI has."""

import re
from pathlib import Path

import click
import pytest

from suse_demo.cli import cli

REPO = Path(__file__).resolve().parents[2]
DOCS = sorted(
    [
        REPO / "README.md",
        REPO / "tests" / "README.md",
        *(REPO / "docs").rglob("*.md"),
        *(REPO / "catalog").glob("*.md"),
        *(REPO / "components").rglob("*.md"),
        *(REPO / "examples").rglob("*.md"),
    ]
)


def anchors(markdown: Path) -> set[str]:
    found = set()
    for line in re.sub(r"```.*?```", "", markdown.read_text(), flags=re.S).splitlines():
        if heading := re.match(r"^#+\s+(.*)", line):
            found.add(re.sub(r"[^\w\- ]", "", heading.group(1).strip().lower()).replace(" ", "-"))
    return found


@pytest.mark.parametrize("doc", DOCS, ids=lambda p: str(p.relative_to(REPO)))
def test_relative_links_resolve(doc):
    text = re.sub(r"```.*?```", "", doc.read_text(), flags=re.S)
    broken = []
    for target in re.findall(r"\]\(([^)\s]+)\)", text):
        if target.startswith(("http://", "https://", "mailto:")):
            continue
        path, _, fragment = target.partition("#")
        dest = (doc.parent / path).resolve() if path else doc
        if not dest.exists():
            broken.append(f"{target} (no such file)")
        elif fragment and dest.suffix == ".md" and fragment not in anchors(dest):
            broken.append(f"{target} (no such heading)")
    assert not broken


def commands(group: click.Group, prefix: str = "") -> set[str]:
    names = set()
    for name, command in group.commands.items():
        if command.hidden:  # internal, such as what a TTL teardown in AWS runs
            continue
        if isinstance(command, click.Group):
            names |= commands(command, f"{prefix}{name} ")
        else:
            names.add(f"{prefix}{name}")
    return names


def test_readme_lists_every_command():
    block = (REPO / "README.md").read_text().split("## Commands", 1)[1].split("```")[1]
    groups = {name for name, command in cli.commands.items() if isinstance(command, click.Group)}
    listed = {
        " ".join(line.split()[1:3]) if line.split()[1] in groups else line.split()[1]
        for line in block.splitlines()
        if line.startswith("suse-demo ")
    }
    assert listed == commands(cli)
