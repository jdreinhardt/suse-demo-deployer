"""scripts/bump_prices.py against stand-in Price List files and a copy of the table."""

import importlib.util
import json
import sys
from pathlib import Path

import pytest
from price_files import EC2_ROWS, box, price_file

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "bump_prices.py"


@pytest.fixture
def bump(tmp_path, monkeypatch):
    """The script, writing to a table in tmp_path."""
    spec = importlib.util.spec_from_file_location("bump_prices", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "TABLE", tmp_path / "prices.json")
    monkeypatch.setattr(module, "ROOT", tmp_path)
    return module


def aws(published: str = "2026-12-01T00:00:00Z", ec2_rows: list[dict] | None = None):
    """Price List files as read would serve them, each published on published."""

    def read(url: str) -> list[str]:
        return price_file(EC2_ROWS if ec2_rows is None else ec2_rows if "AmazonEC2" in url else [], published)

    return read


def test_a_rebuild_writes_the_table_with_each_file_s_date(bump, capsys):
    assert bump.main([], read=aws()) == 0
    table = json.loads(bump.TABLE.read_text())
    assert table["sections"]["instances"]["types"]["t3.medium"][0] == 0.0416
    assert set(table["source_dates"]) == {"ec2", "vpc", "elb", "eks", "route53"}
    assert "Wrote prices.json" in capsys.readouterr().out


def test_a_dry_run_reports_and_writes_nothing(bump, capsys):
    assert bump.main(["--dry-run"], read=aws()) == 0
    assert not bump.TABLE.exists()
    assert "dry run" in capsys.readouterr().out


def test_the_same_table_is_not_written_again(bump, capsys):
    bump.main([], read=aws())
    before = bump.TABLE.stat().st_mtime_ns
    bump.main([], read=aws())
    assert "nothing written" in capsys.readouterr().out and bump.TABLE.stat().st_mtime_ns == before


def test_check_says_which_files_are_newer(bump, capsys):
    bump.main([], read=aws("2026-12-01T00:00:00Z"))
    capsys.readouterr()
    assert bump.main(["--check"], read=aws("2026-12-01T00:00:00Z")) == 0
    assert "is current" in capsys.readouterr().out
    assert bump.main(["--check"], read=aws("2026-12-09T00:00:00Z")) == 1
    out = capsys.readouterr().out
    assert "ec2: published 2026-12-09, the table has 2026-12-01" in out and "rebuilds the table" in out


def test_check_on_a_table_without_file_dates_uses_its_newest(bump):
    bump.TABLE.write_text(json.dumps({"published": "2026-12-05T00:00:00Z", "sections": {}}))
    assert bump.main(["--check"], read=aws("2026-12-01T00:00:00Z")) == 0
    assert bump.main(["--check"], read=aws("2026-12-06T00:00:00Z")) == 1


def test_changes_lists_types_added_removed_and_repriced_biggest_first(bump):
    old = {
        "sections": {
            "instances": {
                "operations": ["RunInstances", "RunInstances:000g"],
                "types": {"a.1": [1.0, 2.0], "b.1": [1.0, None], "c.1": [1.0, 1.5], "gone.1": [1.0, 1.0]},
            },
            "nat_gateway": {"hour": 0.045, "gb": 0.045},
        }
    }
    new = {
        "sections": {
            "instances": {
                "operations": ["RunInstances", "RunInstances:000g"],
                "types": {"a.1": [1.1, 2.0], "b.1": [1.0, 1.2], "c.1": [1.0, 1.5], "new.1": [3.0, 3.5]},
            },
            "nat_gateway": {"hour": 0.05, "gb": 0.045},
        }
    }
    lines = bump.changes(old, new)
    assert "instance types added (1): new.1" in lines and "instance types removed (1): gone.1" in lines
    at = lines.index("instance types repriced (2):")
    assert lines[at + 1 : at + 3] == ["  b.1: SUSE now priced", "  a.1: Linux 1 → 1.1 (+10.0%)"]
    assert "nat_gateway.hour: 0.045 → 0.05 (+11.1%)" in lines and not any(line.startswith("nat_gateway.gb") for line in lines)


def test_a_repriced_type_shows_in_a_rebuild(bump, capsys):
    bump.main([], read=aws())
    rows = [box("t3.medium", "RunInstances", "0.05"), *EC2_ROWS[1:]]  # the first is t3.medium's Linux rate
    capsys.readouterr()
    bump.main(["--dry-run"], read=aws("2026-12-02T00:00:00Z", rows))
    out = capsys.readouterr().out
    assert "published: 2026-12-01 → 2026-12-02" in out and "t3.medium: Linux 0.0416 → 0.05 (+20.2%)" in out


def test_when_aws_cannot_be_reached_it_exits_2(bump, capsys):
    from suse_demo.errors import DemoError

    def unreachable(url):
        raise DemoError(f"could not fetch {url}: no network")

    assert bump.main(["--check"], read=unreachable) == 2
    assert bump.main([], read=unreachable) == 2
    assert "error: could not fetch" in capsys.readouterr().err and not bump.TABLE.exists()
