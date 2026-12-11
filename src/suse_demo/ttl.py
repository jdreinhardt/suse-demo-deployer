"""How long an environment lives: the ttl: setting and its record.

The environment file's ttl: is applied once, by the up that finds no record
for the environment: its first deploy, or the first up after ttl: was added.
The record (ttl.json beside the status) then holds the expiry, and edits to
the file are only warned about: `suse-demo ttl extend` moves the expiry and
`suse-demo ttl clear` removes it. A safety net should not change, or vanish,
through an edit nobody connected with it.

A cleared record stays while the file still says ttl:, so the next up does
not put the TTL back. Once an up sees the file without ttl:, the cleared
record goes, and adding ttl: later applies it again. A full down removes the
record too, so the next deploy is a first deploy.

Who tears an expired environment down is the setting's teardown. `local`
means nobody does by themself: `suse-demo ttl down` does. `aws` means a build
in AWS at expiry (ttl_aws.py). One that succeeds marks the record torn down
rather than removing it, because it leaves its roles, project and snapshot
behind, and the record is what tells the user so; a full down removes them
and the record.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta

from .checks import Finding
from .model import Environment, TtlSetting

AWS = "a build in AWS tears {name} down when it expires"
LOCAL = "nothing tears {name} down by itself: once it has expired, 'suse-demo ttl down -e {name}' does"
LEFTOVERS = (
    "its teardown roles, CodeBuild project and snapshot are still in AWS (they cost nothing): "
    "'suse-demo down -e {name}' removes them, or 'suse-demo sweep -e {name} --delete' the roles and the project"
)


def now() -> datetime:
    return datetime.now(UTC)


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def when(moment: datetime) -> str:
    """A moment in this machine's time zone, to the minute."""
    return moment.astimezone().strftime("%Y-%m-%d %H:%M %Z").strip()


def span(delta: timedelta) -> str:
    """A length of time in its two largest units: 2d4h, 3h12m, 45m, under a minute."""
    minutes = int(abs(delta).total_seconds()) // 60
    days, minutes = divmod(minutes, 1440)
    hours, minutes = divmod(minutes, 60)
    if days:
        return f"{days}d{hours}h" if hours else f"{days}d"
    if hours:
        return f"{hours}h{minutes:02d}m" if minutes else f"{hours}h"
    return f"{minutes}m" if minutes else "under a minute"


@dataclass
class Record:
    """What ttl.json holds: the setting as it was applied, and the expiry."""

    after: str
    teardown: str
    applied: datetime
    expires: datetime
    cleared: datetime | None = None
    # The last teardown in AWS: {"at", "result", "message", "log"}. When its
    # result is destroyed, the record says what that left behind (LEFTOVERS).
    last_run: dict | None = None
    # Its webhook's pieces exist in AWS (ttl_notify.py), so ttl clear and down
    # remove them, and need the permissions to, even once the file drops it.
    webhook: bool = False

    @classmethod
    def new(cls, setting: TtlSetting, at: datetime) -> Record:
        return cls(setting.after, setting.teardown, at, at + timedelta(seconds=setting.seconds))

    @classmethod
    def from_dict(cls, data: dict | None) -> Record | None:
        if not data:
            return None
        try:
            return cls(
                str(data["after"]),
                str(data["teardown"]),
                _parse(data["applied"]),
                _parse(data["expires"]),
                _parse(data["cleared"]) if data.get("cleared") else None,
                data.get("last_run") if isinstance(data.get("last_run"), dict) else None,
                bool(data.get("webhook")),
            )
        except (KeyError, TypeError, ValueError):
            return None

    def to_dict(self) -> dict:
        data = {"after": self.after, "teardown": self.teardown, "applied": _iso(self.applied), "expires": _iso(self.expires)}
        if self.cleared:
            data["cleared"] = _iso(self.cleared)
        if self.last_run:
            data["last_run"] = self.last_run
        if self.webhook:
            data["webhook"] = True
        return data

    @property
    def active(self) -> bool:
        return self.cleared is None

    @property
    def torn_down(self) -> bool:
        """A build in AWS destroyed the environment; only its own pieces are left."""
        return bool(self.last_run) and self.last_run.get("result") == "destroyed"

    @property
    def pending(self) -> bool:
        """Something will, or should, still tear the environment down."""
        return self.active and not self.torn_down

    def expired(self, at: datetime | None = None) -> bool:
        return self.pending and (at or now()) >= self.expires

    def soon(self, warn_seconds: int, at: datetime | None = None) -> bool:
        """Inside the warning before the expiry (ttl.warn), and not past it."""
        at = at or now()
        return self.pending and not self.expired(at) and self.expires - at <= timedelta(seconds=warn_seconds)

    def describe(self, at: datetime | None = None) -> str:
        """One line: when it expires and how long that is from now."""
        at = at or now()
        if not self.active:
            return f"cleared {when(self.cleared)}" if self.cleared else "cleared"
        if self.torn_down:
            return f"was torn down in AWS {when(_parse(self.last_run['at']))}"
        if self.expired(at):
            return f"expired {when(self.expires)} ({span(at - self.expires)} ago)"
        return f"expires {when(self.expires)} (in {span(self.expires - at)})"

    def short(self, at: datetime | None = None) -> str:
        """A few characters for a column: in 3h12m, expired, cleared."""
        at = at or now()
        if not self.active:
            return "cleared"
        if self.torn_down:
            return "torn down"
        if self.expired(at):
            return "expired"
        return f"in {span(self.expires - at)}"

    def extended(self, seconds: int, at: datetime | None = None) -> Record:
        """The expiry moved later by seconds, counting from now if it has passed."""
        base = max(self.expires, at or now())
        return replace(self, expires=base + timedelta(seconds=seconds), last_run=None)

    def cleared_at(self, at: datetime | None = None) -> Record:
        return replace(self, cleared=at or now(), last_run=None)

    def with_run(self, result: str, message: str, at: datetime | None = None, log: str | None = None) -> Record:
        """The record with the outcome of a teardown in AWS."""
        run = {"at": _iso(at or now()), "result": result, "message": message}
        if log:
            run["log"] = log
        return replace(self, last_run=run)

    def last_run_text(self) -> str | None:
        """What the last teardown in AWS came to, and where its log is."""
        if not self.last_run:
            return None
        at = self.last_run.get("at")
        moment = when(_parse(at)) if at else "at an unknown time"
        text = f"the teardown at {moment} {self.last_run.get('result', 'failed')}: {self.last_run.get('message', '')}".rstrip(": ")
        if log := self.last_run.get("log"):
            text += f" (log: {log})"
        return text


def teardown_note(name: str, teardown: str) -> str:
    return (AWS if teardown == "aws" else LOCAL).format(name=name)


def teardown_finding(name: str, teardown: str) -> Finding:
    """Who tears the environment down: fine for aws, a warning for local."""
    return Finding("ok" if teardown == "aws" else "warn", teardown_note(name, teardown))


def leftovers_note(name: str) -> str:
    return LEFTOVERS.format(name=name)


def review(
    env: Environment, record: Record | None, at: datetime | None = None, applying: bool = True
) -> tuple[Record | None, bool, list[Finding]]:
    """What an up does with the TTL, or with applying False what validate says
    it would. Returns (the record afterwards, whether it changed and must be
    saved, what to tell the user)."""
    at = at or now()
    setting = env.ttl
    name = env.name
    findings: list[Finding] = []

    if record is not None and record.torn_down:
        # The environment is gone, so the next up is a first deploy. The
        # record stays only to say what the teardown left behind.
        if setting is None or not applying:
            findings.append(Finding("warn", f"{name} {record.describe(at)}; {leftovers_note(name)}"))
        if setting is None:
            return record, False, findings
        record = None

    if record is None:
        if setting is None:
            return None, False, []
        if not applying:
            findings.append(Finding("ok", f"ttl: {setting.after} from the next up (teardown: {setting.teardown})"))
            findings.append(teardown_finding(name, setting.teardown))
            return None, False, findings
        new = Record.new(setting, at)
        findings.append(Finding("ok", f"ttl: {name} {new.describe(at)}, {setting.after} from now"))
        findings.append(teardown_finding(name, setting.teardown))
        return new, True, findings

    if not record.active:
        if setting is None:
            # The file no longer says ttl:, so the clear has been taken in;
            # adding ttl: later applies it again.
            return (None, True, []) if applying else (record, False, [])
        findings.append(
            Finding(
                "warn",
                f"ttl: {setting.after} in the file is not applied: the TTL was cleared {when(record.cleared)}. "
                "Remove ttl: from the file to stop this note; adding it back later applies it again.",
            )
        )
        return record, False, findings

    if setting is None:
        findings.append(
            Finding(
                "warn",
                f"the file has no ttl:, but {name} still {record.describe(at)}. 'suse-demo ttl clear -e {name}' removes it.",
            )
        )
    elif (setting.after, setting.teardown) != (record.after, record.teardown):
        findings.append(
            Finding(
                "warn",
                f"the file says ttl: {setting.after} (teardown: {setting.teardown}), but the expiry was set from "
                f"{record.after} (teardown: {record.teardown}) on {when(record.applied)}, and the file is not applied again. "
                f"'suse-demo ttl extend -e {name}' moves the expiry; 'suse-demo ttl clear -e {name}' removes it.",
            )
        )
    if record.expired(at):
        findings.append(
            Finding(
                "warn",
                f"{name} {record.describe(at)}. 'suse-demo ttl down -e {name}' destroys it; 'suse-demo ttl extend -e {name}' keeps it.",
            )
        )
    else:
        findings.append(Finding("ok", f"ttl: {name} {record.describe(at)}"))
        findings.append(teardown_finding(name, record.teardown))
    if last := record.last_run_text():
        findings.append(Finding("warn", last[0].upper() + last[1:]))
    return record, False, findings
