"""A TTL's notifications: a webhook told of the warning before the expiry
and of what the teardown in AWS came to.

Only with teardown: aws, since something in AWS has to send them. Everything
goes through EventBridge's default bus in the environment's region:

- <env>-ttl-notify: a rule matching the tool's events for this environment
  (source suse-demo.ttl, detail.env), whose target is
- <env>-ttl-notify: an API destination holding the webhook's URL, with
- <env>-ttl-notify: the connection every API destination needs. Webhooks
  carry their secret in the URL, so its header is a placeholder; EventBridge
  keeps it in Secrets Manager all the same.
- <env>-ttl-notify: the role the rule calls the API destination as.
- <env>-ttl-warn: a one-off schedule that puts the warning on the bus.

The teardown build puts its outcome on the bus itself (send), and
'suse-demo ttl ping' puts a test there. The URL is read from its secret
reference at up and handed to EventBridge; it is never written to .build/,
the snapshot or a log. Connections and API destinations cannot be tagged, so
sweep finds them by name (aws.ttl_untagged).
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING
from urllib.parse import urlsplit, urlunsplit

from botocore.exceptions import BotoCoreError, ClientError

from . import ttl as ttl_mod
from .aws import error_code
from .errors import DemoError
from .secrets import SecretResolver

if TYPE_CHECKING:
    import boto3

    from .model import Environment

SOURCE = "suse-demo.ttl"
DETAIL_TYPE = "suse-demo TTL"
TARGET_ID = "webhook"
# The placeholder header the connection sends: the URL is the webhook's secret.
HEADER = ("X-Sent-By", "suse-demo")
FIELDS = ("text", "title", "env", "event", "expires")
# The body each format sends, as an EventBridge input template: <name> is the
# event's detail.name, quoted and escaped where it stands bare.
TEMPLATES = {
    "slack": '{"text": <text>}',
    "discord": '{"content": <text>}',
    "ntfy": '{"topic": TOPIC, "title": <title>, "message": <text>}',
    "json": '{"text": <text>, "title": <title>, "env": <env>, "event": <event>, "expires": <expires>}',
}


def name(env: Environment) -> str:
    """The rule's, the API destination's, the connection's and the role's name."""
    return f"{env.name}-ttl-notify"


def warn_schedule(env: Environment) -> str:
    return f"{env.name}-ttl-warn"


def wanted(env: Environment) -> bool:
    return env.ttl is not None and env.ttl.notify is not None


# --- The webhook ----------------------------------------------------------------------


def resolve(env: Environment) -> tuple[str, str]:
    """(the webhook's URL, its format), read from ttl.notify's reference."""
    if env.ttl is None or env.ttl.notify is None:
        raise DemoError(f"{env.name} has no ttl.notify")
    url = SecretResolver._read("ttl.notify", env.ttl.notify).strip()
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.netloc:
        # Never the URL itself: it is the secret.
        raise DemoError(f"ttl.notify: {env.ttl.notify} does not hold an https:// URL")
    return url, env.ttl.notify_format or guess_format(url)


def guess_format(url: str) -> str:
    parts = urlsplit(url)
    host = parts.hostname or ""
    if host == "hooks.slack.com":
        return "slack"
    if host in ("discord.com", "discordapp.com") and parts.path.startswith("/api/webhooks/"):
        return "discord"
    if host == "ntfy.sh" or host.startswith("ntfy."):
        return "ntfy"
    return "json"


def host(url: str) -> str:
    """What can be said of a webhook without giving its secret away."""
    return urlsplit(url).hostname or "?"


def target(url: str, fmt: str) -> tuple[str, str]:
    """(the endpoint to call, the input template) for a webhook. ntfy takes
    JSON at its root with the topic in the body, so its topic URL is split."""
    if fmt != "ntfy":
        return url, TEMPLATES[fmt]
    parts = urlsplit(url)
    base, _, topic = parts.path.rstrip("/").rpartition("/")
    if not topic:
        raise DemoError("ttl.notify: an ntfy URL names its topic, such as https://ntfy.sh/my-demos")
    return urlunsplit((parts.scheme, parts.netloc, base or "/", "", "")), TEMPLATES["ntfy"].replace("TOPIC", json.dumps(topic))


def detail(env: Environment, event: str, title: str, text: str, expires: datetime | None = None) -> dict[str, str]:
    """An event's detail: every field the templates read, so none is missing."""
    return {
        "env": env.name,
        "event": event,
        "title": title,
        "text": text,
        "expires": expires.isoformat(timespec="seconds") if expires else "",
    }


def warning(env: Environment, expires: datetime) -> dict[str, str]:
    warn = ttl_mod.span(timedelta(seconds=env.ttl.warn_seconds if env.ttl else 0))
    return detail(
        env,
        "warning",
        f"{env.name} is torn down in {warn}",
        f"{env.name} ({env.region}) will be torn down by its TTL at {ttl_mod.when(expires)}, in {warn}. "
        f"To keep it: suse-demo ttl extend -e {env.name} 4h",
        expires,
    )


# --- Sending --------------------------------------------------------------------------


def send(sess: boto3.Session, region: str, data: dict[str, str]) -> None:
    """Puts an event on the default bus; the rule passes it to the webhook.
    Raises DemoError when EventBridge does not take it."""
    try:
        answer = sess.client("events", region_name=region).put_events(
            Entries=[{"Source": SOURCE, "DetailType": DETAIL_TYPE, "Detail": json.dumps(data), "EventBusName": "default"}]
        )
    except (ClientError, BotoCoreError) as exc:
        raise DemoError(f"EventBridge did not take the notification: {exc}") from None
    if answer.get("FailedEntryCount"):
        failed = (answer.get("Entries") or [{}])[0]
        raise DemoError(f"EventBridge did not take the notification: {failed.get('ErrorCode')} {failed.get('ErrorMessage', '')}".strip())


# --- Creating and removing ------------------------------------------------------------


def _missing(exc: ClientError) -> bool:
    return error_code(exc) in ("ResourceNotFoundException", "NoSuchEntity", "NotFoundException")


def _arn(env: Environment, account: str, resource: str) -> str:
    from .permissions import partition

    return f"arn:{partition(env.region)}:events:{env.region}:{account}:{resource}"


def bus_arn(env: Environment, account: str) -> str:
    return _arn(env, account, "event-bus/default")


def role_policy(env: Environment, account: str) -> dict:
    return {
        "Version": "2012-10-17",
        "Statement": [
            {"Effect": "Allow", "Action": "events:InvokeApiDestination", "Resource": _arn(env, account, f"api-destination/{name(env)}/*")}
        ],
    }


def ensure(
    env: Environment,
    sess: boto3.Session,
    account: str,
    url: str,
    fmt: str,
    expires: datetime,
    put_role: Callable[..., None],
    until_usable: Callable[[Callable[[], object]], object],
    role_tags: dict[str, str],
    scheduler_role_arn: str,
    now: datetime | None = None,
) -> None:
    """Creates the notification pieces, or brings them up to date: the role,
    the connection, the API destination (with url), the rule and its target,
    and the warning's schedule, unless the warning time has passed."""
    from .ttl_aws import trust_policy

    n = name(env)
    put_role(
        sess.client("iam"),
        n,
        trust_policy("events.amazonaws.com", account),
        role_policy(env, account),
        role_tags,
        f"Sends {env.name}'s TTL notifications to its webhook (suse-demo ttl)",
    )
    events = sess.client("events")
    try:
        connection = events.describe_connection(Name=n)["ConnectionArn"]
    except ClientError as exc:
        if not _missing(exc):
            raise
        connection = events.create_connection(
            Name=n,
            Description=f"{env.name}'s TTL webhook (suse-demo ttl)",
            AuthorizationType="API_KEY",
            AuthParameters={"ApiKeyAuthParameters": {"ApiKeyName": HEADER[0], "ApiKeyValue": HEADER[1]}},
        )["ConnectionArn"]
    endpoint, template = target(url, fmt)
    destination = {"Name": n, "ConnectionArn": connection, "InvocationEndpoint": endpoint, "HttpMethod": "POST"}
    try:
        found = events.describe_api_destination(Name=n)
        if found.get("InvocationEndpoint") != endpoint or found.get("ConnectionArn") != connection:
            events.update_api_destination(**destination)
        destination_arn = found["ApiDestinationArn"]
    except ClientError as exc:
        if not _missing(exc):
            raise
        destination_arn = events.create_api_destination(**destination, InvocationRateLimitPerSecond=1)["ApiDestinationArn"]
    events.put_rule(
        Name=n,
        EventPattern=json.dumps({"source": [SOURCE], "detail": {"env": [env.name]}}),
        State="ENABLED",
        Description=f"Sends {env.name}'s TTL notifications to its webhook (suse-demo ttl)",
        Tags=[{"Key": k, "Value": v} for k, v in role_tags.items()],
    )
    webhook = {
        "Id": TARGET_ID,
        "Arn": destination_arn,
        "RoleArn": _role_arn(env, account),
        "InputTransformer": {"InputPathsMap": {field: f"$.detail.{field}" for field in FIELDS}, "InputTemplate": template},
        "RetryPolicy": {"MaximumRetryAttempts": 20, "MaximumEventAgeInSeconds": 3600},
    }

    def put_target() -> None:
        answer = events.put_targets(Rule=n, Targets=[webhook])
        if answer.get("FailedEntryCount"):
            failed = answer["FailedEntries"][0]
            raise ClientError({"Error": {"Code": failed.get("ErrorCode", ""), "Message": failed.get("ErrorMessage", "")}}, "PutTargets")

    until_usable(put_target)
    schedule_warning(env, sess, account, expires, scheduler_role_arn, until_usable, now)


def _role_arn(env: Environment, account: str) -> str:
    from .permissions import partition

    return f"arn:{partition(env.region)}:iam::{account}:role/{name(env)}"


def warn_at(env: Environment, expires: datetime) -> datetime:
    return expires - timedelta(seconds=env.ttl.warn_seconds if env.ttl else 0)


def schedule_warning(
    env: Environment,
    sess: boto3.Session,
    account: str,
    expires: datetime,
    scheduler_role_arn: str,
    until_usable: Callable[[Callable[[], object]], object],
    now: datetime | None = None,
) -> datetime | None:
    """Schedules the warning before expires, or removes it when that time has
    passed (a short TTL, or one extended to less than the warning). Returns
    when it fires, or None."""
    from .ttl_aws import at_expression

    scheduler = sess.client("scheduler")
    at = warn_at(env, expires)
    if at <= (now or ttl_mod.now()) + timedelta(minutes=1):
        _delete_schedule(scheduler, warn_schedule(env))
        return None
    settings = {
        "Name": warn_schedule(env),
        "GroupName": "default",
        "Description": f"Warns {env.name}'s webhook before its TTL runs out (suse-demo ttl)",
        "ScheduleExpression": at_expression(at),
        "ScheduleExpressionTimezone": "UTC",
        "FlexibleTimeWindow": {"Mode": "OFF"},
        "ActionAfterCompletion": "DELETE",
        "State": "ENABLED",
        "Target": {
            "Arn": bus_arn(env, account),
            "RoleArn": scheduler_role_arn,
            "EventBridgeParameters": {"DetailType": DETAIL_TYPE, "Source": SOURCE},
            "Input": json.dumps(warning(env, expires)),
            "RetryPolicy": {"MaximumRetryAttempts": 5, "MaximumEventAgeInSeconds": 900},
        },
    }
    try:
        scheduler.get_schedule(Name=settings["Name"], GroupName="default")
        until_usable(lambda: scheduler.update_schedule(**settings))
    except ClientError as exc:
        if not _missing(exc):
            raise
        until_usable(lambda: scheduler.create_schedule(**settings))
    return at


def _delete_schedule(scheduler, schedule: str) -> bool:
    try:
        scheduler.delete_schedule(Name=schedule, GroupName="default")
        return True
    except ClientError as exc:
        if not _missing(exc):
            raise
        return False


def remove(env: Environment, sess: boto3.Session) -> list[str]:
    """Deletes every notification piece that exists. Returns what it deleted."""
    n = name(env)
    gone = []
    if _delete_schedule(sess.client("scheduler"), warn_schedule(env)):
        gone.append(f"schedule {warn_schedule(env)}")
    events = sess.client("events")
    try:
        targets = [t["Id"] for t in events.list_targets_by_rule(Rule=n).get("Targets", [])]
        if targets:
            events.remove_targets(Rule=n, Ids=targets)
        events.delete_rule(Name=n)
        gone.append(f"EventBridge rule {n}")
    except ClientError as exc:
        if not _missing(exc):
            raise
    for kind, delete in (("API destination", events.delete_api_destination), ("connection", events.delete_connection)):
        try:
            delete(Name=n)
            gone.append(f"EventBridge {kind} {n}")
        except ClientError as exc:
            if not _missing(exc):
                raise
    iam = sess.client("iam")
    try:
        for page in iam.get_paginator("list_role_policies").paginate(RoleName=n):
            for policy in page["PolicyNames"]:
                iam.delete_role_policy(RoleName=n, PolicyName=policy)
        iam.delete_role(RoleName=n)
        gone.append(f"IAM role {n}")
    except ClientError as exc:
        if not _missing(exc):
            raise
    return gone


def endpoint_host(env: Environment, sess: boto3.Session) -> str | None:
    """The host the API destination calls, or None when there is none."""
    try:
        return host(sess.client("events").describe_api_destination(Name=name(env))["InvocationEndpoint"])
    except ClientError as exc:
        if not _missing(exc):
            raise
        return None
