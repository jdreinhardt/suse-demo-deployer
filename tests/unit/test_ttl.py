"""The ttl: setting, its record, and when an up applies it (ttl.py)."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from suse_demo import ttl
from suse_demo.errors import ValidationError
from suse_demo.model import TtlSetting

AT = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)
EIGHT_HOURS = TtlSetting("8h", 8 * 3600, "local")


def env(setting: TtlSetting | None = EIGHT_HOURS) -> SimpleNamespace:
    """What review reads of an environment: its name and its setting."""
    return SimpleNamespace(name="t1", ttl=setting)


def record(after: str = "8h", expires: datetime = AT + timedelta(hours=8), cleared: datetime | None = None) -> ttl.Record:
    return ttl.Record(after, "local", AT, expires, cleared)


def messages(findings) -> str:
    return "\n".join(f.message for f in findings)


# --- The setting -------------------------------------------------------------------


def load(workspace, **overrides):
    return workspace.load(workspace.env({}, **overrides), check=False)


def test_the_short_form_takes_its_teardown_from_the_backend(workspace):
    assert load(workspace, ttl="8h").ttl == TtlSetting("8h", 28800, "local")
    s3 = {"backend": "s3", "config": {"bucket": "my-demos-tf-states"}}
    assert load(workspace, ttl="2d", state=s3).ttl == TtlSetting("2d", 172800, "aws")


def test_the_long_form(workspace):
    s3 = {"backend": "s3", "config": {"bucket": "my-demos-tf-states"}}
    assert load(workspace, ttl={"after": "1d12h", "teardown": "local"}, state=s3).ttl == TtlSetting("1d12h", 129600, "local")


def test_no_ttl_means_no_lifetime(workspace):
    assert load(workspace).ttl is None


@pytest.mark.parametrize(
    ("value", "problem"),
    [
        ({"after": "8h", "teardown": "aws"}, "ttl.teardown: aws needs the s3 state backend"),
        ("30s", "at least a minute"),
        ("8 hours", "ttl: '8 hours' is not valid"),
        ({"teardown": "local"}, "'after' is a required property"),
    ],
)
def test_a_ttl_that_cannot_work_is_refused(workspace, value, problem):
    with pytest.raises(ValidationError) as caught:
        load(workspace, ttl=value)
    assert any(problem in p for p in caught.value.problems), caught.value.problems


# --- The record --------------------------------------------------------------------


def test_a_record_survives_its_json():
    for original in (record(), record(cleared=AT + timedelta(hours=1))):
        assert ttl.Record.from_dict(original.to_dict()) == original


def test_an_unreadable_record_counts_as_none():
    assert ttl.Record.from_dict({"after": "8h"}) is None
    assert ttl.Record.from_dict({}) is None


def test_extending_adds_to_the_expiry_or_to_now_once_it_has_passed():
    assert record().extended(3600, AT).expires == AT + timedelta(hours=9)
    late = AT + timedelta(hours=10)
    assert record().extended(3600, late).expires == late + timedelta(hours=1)


def test_what_a_record_says():
    assert record().short(AT + timedelta(hours=4, minutes=48)) == "in 3h12m"
    assert record().short(AT + timedelta(hours=9)) == "expired"
    assert record(cleared=AT).short(AT) == "cleared"
    assert record().describe(AT).endswith("(in 8h)")
    assert record().describe(AT + timedelta(hours=10)).endswith("(2h ago)")
    assert not record(cleared=AT).expired(AT + timedelta(days=1))  # a cleared TTL never expires


@pytest.mark.parametrize(
    ("delta", "text"),
    [
        (timedelta(seconds=20), "under a minute"),
        (timedelta(minutes=45), "45m"),
        (timedelta(hours=3), "3h"),
        (timedelta(days=2, hours=4), "2d4h"),
    ],
)
def test_spans(delta, text):
    assert ttl.span(delta) == text


# --- When an up applies it ---------------------------------------------------------


def test_the_first_up_applies_it():
    after, changed, findings = ttl.review(env(), None, AT)
    assert changed and after == ttl.Record("8h", "local", AT, AT + timedelta(hours=8))
    assert "8h from now" in messages(findings) and "'suse-demo ttl down -e t1'" in messages(findings)


def test_validate_says_what_the_next_up_would_do_and_changes_nothing():
    after, changed, findings = ttl.review(env(), None, AT, applying=False)
    assert (after, changed) == (None, False)
    assert "ttl: 8h from the next up" in messages(findings)


def test_no_setting_and_no_record_is_silent():
    assert ttl.review(env(None), None, AT) == (None, False, [])


def test_a_later_up_keeps_the_expiry():
    kept = record()
    after, changed, findings = ttl.review(env(), kept, AT + timedelta(hours=2))
    assert (after, changed) == (kept, False)
    assert "expires" in messages(findings) and "file says" not in messages(findings)


def test_a_changed_setting_is_warned_about_and_not_applied():
    kept = record()
    after, changed, findings = ttl.review(env(TtlSetting("12h", 43200, "local")), kept, AT)
    assert (after, changed) == (kept, False)
    assert "the file says ttl: 12h" in messages(findings) and "ttl extend" in messages(findings)


def test_a_removed_setting_is_warned_about_and_the_expiry_stays():
    kept = record()
    after, changed, findings = ttl.review(env(None), kept, AT)
    assert (after, changed) == (kept, False)
    assert "the file has no ttl:" in messages(findings) and "ttl clear" in messages(findings)


def test_an_expired_environment_says_how_to_destroy_or_keep_it():
    findings = ttl.review(env(), record(), AT + timedelta(hours=9))[2]
    assert "expired" in messages(findings) and "ttl down" in messages(findings) and "ttl extend" in messages(findings)


def test_a_cleared_ttl_is_not_put_back_while_the_file_still_says_ttl():
    cleared = record(cleared=AT)
    after, changed, findings = ttl.review(env(), cleared, AT + timedelta(hours=1))
    assert (after, changed) == (cleared, False)
    assert "is not applied: the TTL was cleared" in messages(findings)


def test_once_the_file_drops_ttl_a_cleared_record_goes():
    cleared = record(cleared=AT)
    assert ttl.review(env(None), cleared, AT) == (None, True, [])
    assert ttl.review(env(None), cleared, AT, applying=False) == (cleared, False, [])


def test_aws_teardown_is_fine_and_local_teardown_is_a_warning():
    aws = ttl.review(env(TtlSetting("8h", 28800, "aws")), None, AT)[2]
    assert ("ok", "a build in AWS tears t1 down when it expires") in [(f.level, f.message) for f in aws]
    local = ttl.review(env(), None, AT)[2]
    assert any(f.level == "warn" and "nothing tears t1 down by itself" in f.message for f in local)


def torn_down() -> ttl.Record:
    return ttl.Record("8h", "aws", AT, AT + timedelta(hours=8)).with_run(
        "destroyed", "", AT + timedelta(hours=8, minutes=3), log="s3://my-demos-tf-states/t1/_demo/ttl/logs/abc.gz"
    )


def test_a_teardown_in_aws_leaves_a_record_that_says_what_is_left():
    gone = torn_down()
    assert gone.torn_down and not gone.pending and not gone.expired(AT + timedelta(days=1))
    assert gone.short() == "torn down" and gone.describe().startswith("was torn down in AWS ")
    assert ttl.Record.from_dict(gone.to_dict()) == gone

    kept, changed, findings = ttl.review(env(None), gone, AT + timedelta(days=1))
    assert kept is gone and not changed
    assert "'suse-demo down -e t1' removes them" in messages(findings)


def test_the_next_up_after_a_teardown_in_aws_applies_the_ttl_afresh():
    later = AT + timedelta(days=1)
    new, changed, findings = ttl.review(env(TtlSetting("8h", 28800, "aws")), torn_down(), later)
    assert changed and new.pending and new.expires == later + timedelta(hours=8) and new.last_run is None
    assert "removes them" not in messages(findings)  # the next up reuses them


def test_a_failed_teardown_shows_with_its_log():
    failed = record().with_run("gave up", "the environment stayed locked", AT, log="s3://b/t1/_demo/ttl/logs/x.gz")
    assert failed.pending
    text = messages(ttl.review(env(), failed, AT)[2])
    assert "The teardown at " in text and "gave up: the environment stayed locked (log: s3://b/t1/_demo/ttl/logs/x.gz)" in text
