"""envfile: edits that change only the lines they should."""

import difflib
from pathlib import Path

import pytest
import yaml

from suse_demo.envfile import EnvFile
from suse_demo.errors import DemoError

EXAMPLE = Path(__file__).resolve().parents[2] / "envs" / "example.yaml"


@pytest.fixture
def example(tmp_path) -> Path:
    path = tmp_path / "env.yaml"
    path.write_text(EXAMPLE.read_text())
    return path


def changed(path: Path, edited: EnvFile) -> tuple[list[str], list[str]]:
    """(lines removed, lines added) between the file on disk and the edit."""
    diff = list(difflib.ndiff(path.read_text().splitlines(), edited.text.splitlines()))
    return [d[2:] for d in diff if d.startswith("- ")], [d[2:] for d in diff if d.startswith("+ ")]


def test_an_unchanged_file_stays_byte_for_byte(example):
    edited = EnvFile.load(example)
    edited.update(edited.data)
    assert edited.text == example.read_text()


def test_a_scalar_keeps_its_comment_and_its_column(example):
    edited = EnvFile.load(example)
    edited.set(("aws", "keypair"), "other-key")
    assert changed(example, edited) == (
        ["  keypair: my-key-pair                 # EC2 key pair in that region"],
        ["  keypair: other-key                   # EC2 key pair in that region"],
    )


def test_inline_mappings_and_lists_stay_inline(example):
    edited = EnvFile.load(example)
    edited.set(("components", "mlm", "clients", "sles-01", "image"), "sles-15.7")
    edited.set(("network", "admin_cidrs"), ["203.0.113.4/32", "198.51.100.0/24"])
    removed, added = changed(example, edited)
    assert added == [
        "  admin_cidrs: [203.0.113.4/32, 198.51.100.0/24]  # who may SSH in and reach the UIs",
        "      sles-01: { image: sles-15.7 }",
    ]
    assert len(removed) == 2


def test_keys_are_added_where_they_belong(example):
    edited = EnvFile.load(example)
    edited.set(("components", "liz", "model"), "us.amazon.nova-pro-v1:0")
    edited.set(("components", "networking", "harvester_availability_zone"), "us-east-2a")
    edited.set(("components", "webserver"), {"source": "path:examples/components/webserver", "title": "Hi"})
    lines = edited.text.splitlines()
    liz = lines.index("  liz:")
    assert lines[liz + 1].startswith("    enabled: false") and lines[liz + 3] == "    model: us.amazon.nova-pro-v1:0"
    assert "  networking:\n    harvester_availability_zone: us-east-2a\n" in edited.text
    assert edited.text.endswith("  webserver:\n    source: path:examples/components/webserver\n    title: Hi\n")
    assert edited.data["components"]["mlm"] == yaml.safe_load(EXAMPLE.read_text())["components"]["mlm"]


def test_removing_a_component_takes_its_comments_and_nothing_else(example):
    edited = EnvFile.load(example)
    edited.remove(("components", "appco"))
    removed, added = changed(example, edited)
    assert added == [] and removed[0] == "  appco:" and len(removed) == 4
    assert "  eks:" in edited.text


def test_a_new_top_level_key_is_a_new_section(example):
    edited = EnvFile.load(example)
    edited.set(("ttl",), "8h")
    assert edited.text.endswith("\n\nttl: 8h\n")


def test_a_new_top_level_key_follows_the_one_before_it_in_the_target(example):
    edited = EnvFile.load(example)
    data = edited.data
    order = ["name", "aws", "state", "tags", "ttl", "network", "secrets", "components"]
    edited.update({key: ("8h" if key == "ttl" else data[key]) for key in order})
    removed, added = changed(example, edited)
    assert removed == [] and sorted(added) == ["", "ttl: 8h"]
    assert "  Owner: you\n\nttl: 8h\n\n# ttl: 8h" in edited.text  # after tags, above the hint


def test_replacing_a_block_keeps_the_lines_around_it(example):
    edited = EnvFile.load(example)
    edited.set(("state",), {"backend": "local"})
    text = edited.text
    assert "  backend: local                       # or local, for a quick try on one machine\n\ntags:" in text
    assert "my-demos-tf-states" not in text


def test_a_new_file_has_its_header_and_comments():
    made = EnvFile.new(
        {"name": "x", "aws": {"region": "us-east-2"}, "components": {"networking": {}, "mlm": {"clients": {"a": {"image": "sles-16.0"}}}}},
        header="An environment\nmade by suse-demo new",
        comments={("components", "mlm"): "SUSE Multi-Linux Manager"},
    )
    assert made.text == (
        "# An environment\n# made by suse-demo new\n\nname: x\n\naws:\n  region: us-east-2\n\n"
        "components:\n  networking: {}\n  # SUSE Multi-Linux Manager\n  mlm:\n    clients:\n      a:\n        image: sles-16.0\n"
    )


def test_lists_in_block_style_follow_the_file(tmp_path):
    path = tmp_path / "env.yaml"
    path.write_text("name: x\nnetwork:\n  admin_cidrs:\n  - 1.2.3.4/32\n")
    edited = EnvFile.load(path)
    edited.set(("network", "admin_cidrs"), ["1.2.3.4/32", "5.6.7.8/32"])
    assert edited.text == "name: x\nnetwork:\n  admin_cidrs:\n  - 1.2.3.4/32\n  - 5.6.7.8/32\n"


def test_write_checks_what_it_writes(example, tmp_path):
    edited = EnvFile.load(example)
    edited.set(("name",), "other")
    out = edited.write(tmp_path / "out.yaml")
    assert yaml.safe_load(out.read_text())["name"] == "other"
    edited.text += "name: [unclosed\n"
    with pytest.raises(DemoError, match="does not parse"):
        edited.write(tmp_path / "bad.yaml")
    assert not (tmp_path / "bad.yaml").exists()


def test_a_file_that_is_not_a_mapping_is_refused(tmp_path):
    path = tmp_path / "env.yaml"
    path.write_text("- a\n- b\n")
    with pytest.raises(DemoError, match="expected a mapping"):
        EnvFile.load(path)


def test_values_that_need_quotes_get_them(example):
    edited = EnvFile.load(example)
    for key, value in {"a": "yes", "b": "x: y", "c": "two\nlines", "d": "", "e": "al2023:arm64"}.items():
        edited.set(("components", "networking", key), value)
    assert edited.data["components"]["networking"] == {"a": "yes", "b": "x: y", "c": "two\nlines", "d": "", "e": "al2023:arm64"}
    assert "    e: al2023:arm64\n" in edited.text
