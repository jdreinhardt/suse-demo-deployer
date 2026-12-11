"""The test files themselves."""

from collections import Counter
from pathlib import Path

TESTS = Path(__file__).resolve().parents[1]


def test_no_two_test_files_share_a_name():
    # The tiers have no __init__.py, so pytest imports each file by its bare
    # name, and a second file of the same name stops collection. The live
    # tier is collected (then deselected) in CI too, so a clash with it
    # fails CI even though no live test runs there.
    names = Counter(path.name for path in TESTS.rglob("test_*.py"))
    assert [name for name, count in names.items() if count > 1] == []
