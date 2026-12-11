"""ttl.warn and ttl.notify: the setting, the webhook's formats, and the
record's part (ttl.py, ttl_notify.py). What up creates in AWS is the aws
tier's to check (tests/aws/test_ttl_aws.py)."""

import json
import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from suse_demo import ttl, ttl_notify
from suse_demo.errors import DemoError, ValidationError
from suse_demo.model import TtlSetting

S3 = {"backend": "s3", "config": {"bucket": "my-demos-tf-states"}}
AT = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)


def load(workspace, **overrides):
    return workspace.load(workspace.env({}, **overrides), check=False)


def test_warn_and_notify_are_read_in_both_notify_forms(workspace):
    setting = load(workspace, state=S3, ttl={"after": "2d", "warn": "3h", "notify": "env:HOOK"}).ttl
    assert setting == TtlSetting("2d", 172800, "aws", 10800, "3h", "env:HOOK", None)
    setting = load(workspace, state=S3, ttl={"after": "8h", "notify": {"url": "op://Demos/hook/url", "format": "ntfy"}}).ttl
    assert (setting.notify, setting.notify_format, setting.warn_seconds) == ("op://Demos/hook/url", "ntfy", 3600)


@pytest.mark.parametrize(
    ("value", "state", "problem"),
    [
        ({"after": "1h", "warn": "1h"}, S3, "ttl.warn: 1h is not shorter than the TTL (1h)"),
        ({"after": "8h", "notify": "env:HOOK"}, None, "ttl.notify needs teardown: aws"),
        ({"after": "8h", "teardown": "local", "notify": "env:HOOK"}, S3, "ttl.notify needs teardown: aws"),
        ({"after": "8h", "notify": "https://hooks.slack.com/x"}, S3, "ttl.notify"),  # a reference, never the URL itself
        ({"after": "8h", "notify": {"url": "env:HOOK", "format": "teams"}}, S3, "ttl.notify"),
    ],
)
def test_a_warning_or_webhook_that_cannot_work_is_refused(workspace, value, state, problem):
    with pytest.raises(ValidationError, match=problem.replace("(", r"\(").replace(")", r"\)")):
        workspace.load(workspace.env({}, ttl=value, **({"state": state} if state else {})))


@pytest.mark.parametrize(
    ("url", "fmt"),
    [
        ("https://hooks.slack.com/services/T0/B0/x", "slack"),
        ("https://discord.com/api/webhooks/1/x", "discord"),
        ("https://discordapp.com/api/webhooks/1/x", "discord"),
        ("https://discord.com/channels/1", "json"),
        ("https://ntfy.sh/my-demos", "ntfy"),
        ("https://ntfy.example.com/alerts", "ntfy"),
        ("https://chat.example.com/hooks/abc", "json"),
    ],
)
def test_the_format_is_told_from_the_url(url, fmt):
    assert ttl_notify.guess_format(url) == fmt


def test_ntfy_is_sent_to_its_root_with_the_topic_in_the_body():
    assert ttl_notify.target("https://ntfy.sh/my-demos", "ntfy") == (
        "https://ntfy.sh/",
        '{"topic": "my-demos", "title": <title>, "message": <text>}',
    )
    assert ttl_notify.target("https://example.com/ntfy/alerts/", "ntfy")[0] == "https://example.com/ntfy"
    with pytest.raises(DemoError, match="names its topic"):
        ttl_notify.target("https://ntfy.sh/", "ntfy")
    assert ttl_notify.target("https://hooks.slack.com/x", "slack") == ("https://hooks.slack.com/x", '{"text": <text>}')


def test_every_template_reads_only_fields_every_event_has():
    data = ttl_notify.detail(SimpleNamespace(name="t1"), "test", "a title", 'a "quoted" text')
    for template in ttl_notify.TEMPLATES.values():
        for field in re.findall(r"<(\w+)>", template):
            assert field in data and field in ttl_notify.FIELDS


def env(notify: str | None, warn: int = 3600) -> SimpleNamespace:
    return SimpleNamespace(name="t1", region="us-east-2", ttl=TtlSetting("8h", 28800, "aws", warn, "", notify, None))


def test_the_url_is_read_from_its_reference_and_never_shown(monkeypatch):
    monkeypatch.setenv("HOOK", "https://hooks.slack.com/services/T0/B0/secret-part")
    assert ttl_notify.resolve(env("env:HOOK")) == ("https://hooks.slack.com/services/T0/B0/secret-part", "slack")
    monkeypatch.setenv("HOOK", "http://hooks.example.com/secret-part")
    with pytest.raises(DemoError) as caught:
        ttl_notify.resolve(env("env:HOOK"))
    assert "env:HOOK does not hold an https:// URL" in str(caught.value) and "secret-part" not in str(caught.value)


def test_the_warning_says_when_and_how_to_keep_it():
    expires = AT + timedelta(hours=8)
    warning = ttl_notify.warning(env("env:HOOK", warn=1800), expires)
    assert warning["event"] == "warning" and warning["title"] == "t1 is torn down in 30m"
    assert "suse-demo ttl extend -e t1 4h" in warning["text"] and warning["expires"] == "2026-12-10T17:00:00+00:00"
    assert ttl_notify.warn_at(env("env:HOOK", warn=1800), expires) == expires - timedelta(minutes=30)
    json.dumps(warning)  # what the schedule's input carries


def test_the_record_keeps_its_webhook_through_an_extension_but_not_a_clear():
    kept = ttl.Record("8h", "aws", AT, AT + timedelta(hours=8), webhook=True)
    assert ttl.Record.from_dict(kept.to_dict()).webhook is True
    assert kept.extended(3600).webhook is True
    assert "webhook" not in ttl.Record("8h", "aws", AT, AT + timedelta(hours=8)).to_dict()


def test_soon_is_the_warning_window_before_the_expiry():
    record = ttl.Record("8h", "aws", AT, AT + timedelta(hours=8))
    assert not record.soon(3600, AT + timedelta(hours=6, minutes=59))
    assert record.soon(3600, AT + timedelta(hours=7, minutes=30))
    assert not record.soon(3600, AT + timedelta(hours=8, minutes=1))  # expired, which is red, not yellow


def test_the_ttl_column_is_yellow_inside_the_warning_and_red_once_expired(monkeypatch):
    from pathlib import Path

    from suse_demo import operations

    row = operations.EnvRow("t1", Path("envs/t1.yaml"), ttl=ttl.Record("8h", "aws", AT, AT + timedelta(hours=8)), ttl_warn=3600)
    for at, style in ((AT + timedelta(hours=6), ""), (AT + timedelta(hours=7, minutes=30), "yellow"), (AT + timedelta(hours=9), "red")):
        monkeypatch.setattr(ttl, "now", lambda at=at: at)
        assert operations.ttl_text(row).style == style
