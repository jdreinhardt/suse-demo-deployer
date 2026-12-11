"""What the commands do, apart from how they are asked for.

The CLI and the TUI both drive environments through these functions. Each
takes a Reporter: the consoles it writes to and how it asks a yes/no
question. Neither front end's way of stopping (an exit code, a closed
screen) is decided here: functions return what happened and raise
DemoError, ValidationError or KeyboardInterrupt.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import tempfile
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path

import boto3
from botocore.exceptions import BotoCoreError, ClientError
from rich.console import Console, Group
from rich.markup import escape
from rich.rule import Rule
from rich.table import Table
from rich.text import Text

from . import aws, checks, costs, graph, refs, trust, ttl_aws, ttl_notify
from . import backend as backend_mod
from . import hosts as hosts_mod
from . import prices as prices_mod
from . import snapshot as snapshot_mod
from . import sweep as sweep_mod
from . import ttl as ttl_mod
from .actions.terraform import Terraform
from .errors import DemoError, ValidationError
from .model import Environment, load_environment, resolve_env_path
from .runner import Down, Planned, Session, Up, plan


@dataclass
class Reporter:
    """Where a command's lines go, and how it asks before acting."""

    out: Console
    err: Console
    confirm: Callable[[str], bool]


def direct(fn: Callable[[], bool]) -> bool:
    """Runs fn here: for callers already on a worker thread."""
    return fn()


# --- Loading and the checks before a run ---------------------------------------


def load(r: Reporter, env_name: str, check: bool = True, shared: bool = True, **kwargs) -> Environment:
    """Loads the environment. shared reads env.lock from the state backend first,
    so this machine uses the code every other one does; commands that never touch
    the backend pass False and read the copy in .build/."""
    env = load_environment(resolve_env_path(env_name), check=check, shared=shared, **kwargs)
    for note in env.notes:
        r.err.print(f"[yellow]![/yellow] {escape(note)}", highlight=False)
    return env


def require_trust(env: Environment, env_name: str, names: set[str] | list[str] | None = None) -> None:
    """External components run code here, so each must be approved first (suse-demo trust)."""
    waiting = trust.untrusted(env, sorted(names) if names else None)
    if waiting:
        listed = "; ".join(f"{c.name} ({c.source.describe()})" for c in waiting)
        raise DemoError(f"not trusted yet: {listed}. Review them, then run 'suse-demo trust -e {env_name}'.")


def record_deployed(r: Reporter, env: Environment, names: set[str]) -> None:
    """Writes what up is about to run into env.lock, so down runs the same code."""
    lock = env.lock
    if lock is None:
        return
    for name in sorted(names):
        config = env.components[name]
        entry = config.source.lock_entry(config.definition.version)
        before = lock.deployed.get(name)
        if config.source.spec.kind == "path" and before and before.get("content") not in (None, entry["content"]):
            r.out.print(f"[dim]{name}: {config.source.spec.raw} changed since the last up; stages whose files changed run again.[/dim]")
        lock.set_deployed(name, entry)
    lock.save()  # also stores what the run resolved in the backend's copy


def preflight(r: Reporter, env: Environment, secrets: set[str] | None = None, remote: bool = False, only: set[str] | None = None) -> None:
    """The checks a command needs before it starts. With remote, also validate's
    AWS checks (key pair, quotas, images, state bucket), so a missing AMI or a
    full quota stops the run here rather than half an hour into it."""
    findings = checks.local(env, secrets if secrets is not None else checks.secrets_needed(env, only))
    errors = [f.message for f in findings if f.level == "error"]
    if errors:
        raise ValidationError(errors)
    if not remote:
        aws.identity(env)
        return
    findings = checks.remote(env, only)
    for finding in findings:
        if finding.level == "warn":
            r.err.print(f"[yellow]![/yellow] {escape(finding.message)}", highlight=False)
    errors = [f.message for f in findings if f.level == "error"]
    if errors:
        # The credentials check comes first and nothing else runs without it;
        # skipping the checks would not get past it either.
        signed_in = any(f.level == "ok" for f in findings)
        raise ValidationError(errors, hint="Fix these, or start anyway with --skip-checks." if signed_in else None)
    r.out.print(f"[dim]AWS checks passed: {len([f for f in findings if f.level == 'ok'])} ok.[/dim]")


def secrets_used_by_terraform(env: Environment, teardown: bool = False) -> set[str]:
    """Secrets that plan, or with teardown down, can need: those in terraform
    stages (their vars are passed to plan and again to destroy), plus destroy
    stages for down. Other stages do not run in either, so neither waits on
    credentials that only setup uses."""
    used: set[str] = set()
    for config in env.components.values():
        definition = config.definition
        stages = [s for s in definition.stages.values() if s.kind == "terraform"]
        if teardown:
            stages += list(definition.teardown.values())
        for stage in stages:
            for expr in list(refs.find(stage.spec)) + list(refs.find(stage.when or "")):
                parts = expr.split(".")
                if parts[0] == "secrets" and len(parts) > 1:
                    used.add(parts[1])
    return used


# --- Commands ---------------------------------------------------------------------


ICONS = {"ok": "[green]✔[/green]", "warn": "[yellow]![/yellow]", "error": "[red]✖[/red]"}


def validate(r: Reporter, env_name: str, offline: bool = False, principal: str | None = None) -> bool:
    """Checks the file, references, graph, local setup and (unless offline) AWS. True when nothing is an error."""
    if offline and principal:
        raise DemoError("--principal needs AWS; leave out --offline")
    env = load(r, env_name, shared=not offline)
    enabled = list(env.enabled())
    r.out.print(f"[green]✔[/green] {env.file}: schema, references and stage graph ({', '.join(enabled)})")
    findings = checks.sources(env, env_name) + checks.local(env) + ([] if offline else checks.remote(env, principal=principal))
    findings += ttl_findings(env, offline)
    for finding in findings:
        r.out.print(f"{ICONS[finding.level]} {escape(finding.message)}", highlight=False)
    return not any(f.level == "error" for f in findings)


def ttl_findings(env: Environment, offline: bool) -> list[checks.Finding]:
    """validate's lines on the TTL: what the next up would do with it, from the
    record in the state backend (which --offline does not read)."""
    if offline:
        if env.ttl is None:
            return []
        return [
            checks.Finding("ok", f"ttl: {env.ttl.after} (teardown: {env.ttl.teardown}); its record was not read (--offline)"),
            ttl_mod.teardown_finding(env.name, env.ttl.teardown),
            *aws_teardown_findings(env, None, offline=True),
            *webhook_findings(env, None, offline=True),
        ]
    try:
        record = ttl_mod.Record.from_dict(backend_mod.Backend(env).store().load_ttl())
    except Exception as exc:  # noqa: BLE001 - reported, like the other remote checks
        return [checks.Finding("warn", f"the TTL record could not be read ({type(exc).__name__}: {exc})")] if env.ttl else []
    return ttl_mod.review(env, record, applying=False)[2] + aws_teardown_findings(env, record) + webhook_findings(env, record)


def webhook_findings(env: Environment, record: ttl_mod.Record | None, offline: bool = False) -> list[checks.Finding]:
    """For ttl.notify: whether its reference can be read (1Password is not
    asked), and once the TTL is applied, whether its pieces are in AWS."""
    if not ttl_notify.wanted(env):
        return []
    from .secrets import SecretResolver

    problems = SecretResolver({"ttl.notify": env.ttl.notify}).problems()
    if problems:
        return [checks.Finding("error", f"{problem}: up cannot set up the webhook") for problem in problems]
    warn = ttl_mod.span(timedelta(seconds=env.ttl.warn_seconds))
    found = [checks.Finding("ok", f"ttl.notify: a warning {warn} before the expiry, and the teardown's outcome, go to a webhook")]
    if offline or record is None or not record.pending or record.expired():
        return found
    try:
        host = ttl_notify.endpoint_host(env, aws.session(env))
    except Exception as exc:  # noqa: BLE001 - reported, like the other remote checks
        return [*found, checks.Finding("warn", f"the webhook's API destination could not be read ({type(exc).__name__}: {exc})")]
    if host is None:
        found.append(checks.Finding("error", f"{env.name}'s webhook is not set up in AWS: 'suse-demo up -e {env.name}' sets it up"))
    else:
        found.append(checks.Finding("ok", f"the webhook at {host} is set up; 'suse-demo ttl ping -e {env.name}' sends it a test"))
    return found


def aws_teardown_findings(env: Environment, record: ttl_mod.Record | None, offline: bool = False) -> list[checks.Finding]:
    """For teardown: aws, what would stop the build in AWS, and whether its
    schedule is there and fires at the expiry."""
    teardown = record.teardown if record is not None and record.pending else (env.ttl.teardown if env.ttl else None)
    if teardown != "aws":
        return []
    found = [
        checks.Finding("error", f"teardown: aws cannot work: {problem}. Use teardown: local") for problem in remote_teardown_problems(env)
    ]
    if problem := ttl_aws.teardown_policy_problem(env):
        found.append(checks.Finding("error", f"teardown: aws cannot work: {problem}"))
    if offline or record is None or not record.pending or record.expired():
        return found
    try:
        fires = ttl_aws.scheduled(env)
    except Exception as exc:  # noqa: BLE001 - reported, like the other remote checks
        return [*found, checks.Finding("warn", f"the teardown's schedule could not be read ({type(exc).__name__}: {exc})")]
    if fires is None:
        found.append(checks.Finding("error", f"{env.name} has no teardown scheduled in AWS: 'suse-demo up -e {env.name}' schedules it"))
    elif abs((fires - record.expires).total_seconds()) > 60:
        found.append(
            checks.Finding(
                "warn",
                f"the teardown is scheduled for {ttl_mod.when(fires)}, not the expiry: 'suse-demo up -e {env.name}' moves it",
            )
        )
    else:
        found.append(checks.Finding("ok", f"teardown scheduled in AWS for {ttl_mod.when(fires)} ({ttl_aws.names(env).schedule})"))
    return found


def schedule_teardown(r: Reporter, env: Environment, record: ttl_mod.Record) -> ttl_mod.Record:
    """For teardown: aws: snapshots what the teardown runs (the components as
    env resolved them) and creates or updates the AWS side to run it at the
    expiry, with ttl.notify's webhook as the file says now. Returns the record
    saying whether the webhook's pieces exist. Raises DemoError, naming the
    ways on, when it cannot."""
    if problems := remote_teardown_problems(env):
        raise DemoError(f"{env.name} has ttl: with teardown: aws, but {'; '.join(problems)}. Use teardown: local")
    webhook = ttl_notify.resolve(env) if ttl_notify.wanted(env) else None
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp) / "snapshot"
        manifest = snapshot_mod.build(env, folder)
        try:
            ttl_aws.ensure(env, folder, manifest, record.expires, webhook=webhook, had_webhook=record.webhook)
        except (ClientError, BotoCoreError) as exc:
            raise DemoError(
                f"{env.name}: could not set up its teardown in AWS ({exc}). Nothing was deployed or changed. Either get the "
                f"actions under 'the TTL' in 'suse-demo permissions -e {env.name}' (--policy writes them as a policy), "
                f"or set teardown: local under ttl: in {env.file}"
            ) from None
    r.out.print(f"[green]✔[/green] Teardown in AWS scheduled for {ttl_mod.when(record.expires)}", highlight=False)
    if webhook is not None:
        url, fmt = webhook
        warn = ttl_notify.warn_at(env, record.expires)
        when = f"a warning at {ttl_mod.when(warn)}" if warn > ttl_mod.now() + timedelta(minutes=1) else "no warning (its time has passed)"
        r.out.print(
            f"[green]✔[/green] {fmt.capitalize() if fmt != 'json' else 'The'} webhook at {ttl_notify.host(url)} gets {when} "
            "and the teardown's outcome",
            highlight=False,
        )
    return replace(record, webhook=webhook is not None)


def apply_ttl(r: Reporter, env: Environment, session: Session) -> None:
    """Applies the file's ttl: if the environment has no TTL record yet, and
    says what the record holds; see ttl.py for the rules. Before any stage
    runs, so a deploy that fails halfway still has its expiry."""
    record = ttl_mod.Record.from_dict(session.store.load_ttl())
    after, changed, findings = ttl_mod.review(env, record)
    for finding in findings:
        r.out.print(f"{ICONS[finding.level]} {escape(finding.message)}", highlight=False)
    if after is not None and after.teardown == "aws" and after.pending and not after.expired():
        # Every up, not only the first: the snapshot follows the components
        # this up deploys, a schedule that went missing comes back, and the
        # webhook follows the file.
        scheduled = schedule_teardown(r, env, after)
        if scheduled != after:
            after, changed = scheduled, True
    if changed:
        session.store.save_ttl(after.to_dict() if after else None)


StatusHook = Callable[[str, dict | None], None]


def up(
    r: Reporter,
    env_name: str,
    components: list[str] | None = None,
    until: str | None = None,
    parallel: int = 4,
    verbose: bool = False,
    skip_checks: bool = False,
    on_status: StatusHook | None = None,
) -> tuple[bool, Environment]:
    """Brings the environment (or components and what they need) up, resuming
    where it stopped. Returns (every stage done, the environment);
    KeyboardInterrupt passes through once the lock is released."""
    env = load(r, env_name)
    with Session(env, r.out, verbose=verbose, on_status=on_status) as session:
        runner = Up(session, list(components or []), until, parallel)
        running = {sid.split(".")[0] for sid in runner.graph.nodes}
        require_trust(env, env_name, running)
        preflight(r, env, remote=not skip_checks, only=running)
        if note := session.backend.prepare():
            r.out.print(f"[dim]{note}[/dim]")
        session.store.acquire("up")
        try:
            apply_ttl(r, env, session)
            record_deployed(r, env, running)
            session.load_status()
            return runner.run(), env
        finally:
            session.store.release()


def down(
    r: Reporter,
    env_name: str,
    components: list[str] | None = None,
    cascade: bool = False,
    yes: bool = False,
    verbose: bool = False,
    run: Callable[[Callable[[], bool]], bool] = direct,
    on_status: StatusHook | None = None,
) -> tuple[bool, list[str], Environment] | None:
    """Destroys the environment, or components, in reverse dependency order.
    Returns (ok, the components taken down, the environment), or None when the
    confirmation was declined. run is how the teardown is run (the CLI's keeps
    Ctrl-C clean)."""
    env = load(r, env_name, sources_mode="teardown")
    preflight(r, env, secrets_used_by_terraform(env, teardown=True))
    with Session(env, r.out, verbose=verbose, on_status=on_status) as session:
        session.load_status()
        runner = Down(session, list(components or []), cascade)
        require_trust(env, env_name, runner.names)
        names = sorted(runner.names)
        if not yes and not r.confirm(f"Destroy {', '.join(names)} in {env.name} ({env.region})?"):
            return None
        session.store.acquire("down")
        try:
            ok = run(runner.run)
            forget_ttl_if_gone(r, session, ok)
            if ok and not session.status.get("stages"):
                env.paths.known_hosts.unlink(missing_ok=True)  # the next deploy's hosts have new keys
            return ok, names, env
        finally:
            session.store.release()


def forget_ttl_if_gone(r: Reporter, session: Session, ok: bool) -> bool:
    """After a down: when nothing is left, removes the TTL record, so the next
    up is a first deploy and its ttl: applies afresh, and for teardown: aws
    the pieces in AWS. True when it was removed."""
    if not ok or session.status.get("stages"):
        return False
    data = session.store.load_ttl()
    if data is None:
        return False
    record = ttl_mod.Record.from_dict(data)
    if record is not None and record.teardown == "aws" and session.env.backend == "s3":
        try:
            gone = ttl_aws.remove(session.env, webhook=record.webhook or ttl_notify.wanted(session.env))
        except (ClientError, BotoCoreError) as exc:
            r.err.print(
                f"[yellow]![/yellow] The TTL's pieces in AWS could not be removed ({escape(str(exc))}); the record stays, so "
                f"'suse-demo down -e {session.env.name}' can try again",
                highlight=False,
            )
            return False
        if gone:
            r.out.print(f"Removed the TTL's {', '.join(gone)}.", highlight=False)
    session.store.save_ttl(None)
    return True


def unlock(r: Reporter, env_name: str) -> bool:
    """Releases a lock left by a run that died. True when there was one."""
    env = load(r, env_name, check=False, shared=False)
    with Session(env, r.out) as session:
        return session.store.force_release()


def sweep(r: Reporter, env_name: str, delete: bool = False, yes: bool = False, hint: str | None = None) -> str:
    """Lists AWS resources still tagged demo:env=<name>; with delete, deletes
    the kinds it can, after asking. Returns what came of it: "clean" (nothing
    tagged), "listed", "declined", "none deletable", "deleted", or "partly"
    (some could not be deleted, or are kinds sweep leaves). hint is said after
    a listing without delete."""
    env = load(r, env_name, check=False)
    arns = aws.tagged_resources(env)
    if not arns:
        r.out.print(f"[green]Nothing tagged demo:env={env.name} in {env.region}.[/green]")
        return "clean"
    resources = [sweep_mod.parse(a) for a in arns]
    kinds = Counter(x.kind or "?" for x in resources)
    r.out.print(
        f"{len(arns)} resources still tagged demo:env={env.name} in {env.region} ({', '.join(f'{n} {k}' for k, n in kinds.most_common())}):"
    )
    for arn in sorted(arns):
        r.out.print(f"  {arn}", highlight=False, markup=False)
    if not delete:
        if hint:
            r.out.print(f"[dim]{escape(hint)}[/dim]")
        return "listed"

    targets = [x for x in resources if sweep_mod.supported(x)]
    unsupported = [x for x in resources if not sweep_mod.supported(x)]
    if unsupported:
        r.out.print(
            f"[yellow]Not deleted by sweep (remove by hand): {', '.join(sorted({x.service + '/' + x.kind for x in unsupported}))}[/yellow]"
        )
    if not targets:
        return "none deletable"
    with Session(env, r.out) as session:
        session.load_status()
        deployed = session.deployed_components()
        if deployed:
            r.out.print(
                f"[yellow]Status still lists {', '.join(sorted(deployed))} as deployed. 'suse-demo down -e {env_name}' is the clean way: "
                "deleting here leaves OpenTofu state that still lists these resources.[/yellow]"
            )
        account = aws.identity(env)["Account"]
        if not yes and not r.confirm(
            f"Delete these {len(targets)} resources from account {account} ({env.region})? This cannot be undone."
        ):
            return "declined"
        session.store.acquire("sweep --delete")
        sweeper = sweep_mod.Sweeper(aws.session(env), lambda line: r.out.print(line, highlight=False))
        try:
            sweeper.run(targets)
        finally:
            session.store.release()
    r.out.print(f"Deleted {len(sweeper.deleted)} of {len(targets)}.", highlight=False)
    if sweeper.failed:
        r.out.print(f"[red]{len(sweeper.failed)} could not be deleted:[/red]")
        for resource, message in sweeper.failed:
            r.out.print(f"  {escape(resource.label)}: {escape(message)}", highlight=False)
    if sweeper.failed or unsupported:
        return "partly"
    r.out.print(
        f"[dim]The tagging API can go on listing deleted resources for up to an hour; 'suse-demo sweep -e {escape(env_name)}' filters out the EC2 ones it can confirm are gone.[/dim]"
    )
    return "deleted"


def sweep_all(r: Reporter, folder: Path) -> bool:
    """sweep's listing for every environment file in folder: what a failed down
    or a lost .build/ left behind, wherever it was. Files that name the same
    environment in the same account and region are looked at once. False when
    a file does not load or AWS could not be asked about one."""
    files = sorted(folder.glob("*.yaml"))
    if not files:
        r.out.print(f"No environment files in {escape(str(folder))}/.")
        return True
    ok = True
    seen: set[tuple] = set()
    found: list[str] = []
    for file in files:
        try:
            env = load_environment(file, check=False)
        except DemoError as exc:
            r.err.print(f"[yellow]![/yellow] {escape(file.name)} does not load: {escape(str(exc).splitlines()[0])}", highlight=False)
            ok = False
            continue
        key = (env.name, env.region, env.aws.get("profile"))
        if key in seen:
            continue
        seen.add(key)
        try:
            if sweep(r, str(file)) == "listed":
                found.append(env.name)
        except (ClientError, BotoCoreError, DemoError) as exc:
            r.err.print(
                f"[yellow]![/yellow] {escape(env.name)}: could not ask AWS ({escape(type(exc).__name__)}: {escape(str(exc))})",
                highlight=False,
            )
            ok = False
    if found:
        r.out.print(
            f"[dim]'suse-demo down -e <name>' is the clean way while the state is there; 'suse-demo sweep -e <name> --delete' "
            f"deletes what is listed, after asking. Left: {escape(', '.join(found))}.[/dim]"
        )
    return ok


@dataclass
class Orphan:
    """Resources tagged demo:env=<name> where no environment file names <name>
    for that account and region."""

    name: str
    account: str
    region: str  # where its resources are; global when they are all IAM or Route 53
    profile: str | None  # the profile it was found with, and is deleted with
    resources: dict[str, dict[str, str]]  # ARN -> its tags

    def common_tags(self) -> dict[str, str]:
        """The tags every tagged resource of it shares, beside demo:*: often
        an Owner or Project that says whose it is."""
        tagged = [tags for tags in self.resources.values() if tags]
        if not tagged:
            return {}
        common = {k: v for k, v in tagged[0].items() if not k.startswith("demo:")}
        for tags in tagged[1:]:
            common = {k: v for k, v in common.items() if tags.get(k) == v}
        return common


def find_orphans(r: Reporter, folder: Path, regions: list[str] | None = None) -> tuple[list[Orphan], dict[str, list[str]], bool]:
    """Everything tagged demo:env in the accounts and regions the files in
    folder use (and regions), whose environment no file names there. Returns
    the orphans, where it looked (account -> regions), and False when a file
    did not load or an account could not be asked, so the look is partial."""
    ok = True
    places: dict[tuple[str | None, str], set[str]] = {}
    for file in sorted(folder.glob("*.yaml")):
        try:
            env = load_environment(file, check=False)
        except DemoError as exc:
            r.err.print(
                f"[yellow]![/yellow] {escape(file.name)} does not load, so what it names may be listed: {escape(str(exc).splitlines()[0])}",
                highlight=False,
            )
            ok = False
            continue
        places.setdefault((env.aws.get("profile"), env.region), set()).add(env.name)
    for region in regions or []:
        for profile in {profile for profile, _ in places} or {None}:
            places.setdefault((profile, region), set())
    sessions: dict[tuple[str | None, str], tuple[boto3.Session, str]] = {}
    for profile, region in places:
        try:
            sess = aws.boto_session(profile, region, "sweep")  # a profile that does not exist fails here
            sessions[(profile, region)] = (sess, sess.client("sts").get_caller_identity()["Account"])
        except (ClientError, BotoCoreError) as exc:
            r.err.print(
                f"[yellow]![/yellow] {escape(profile or 'default credentials')}: could not ask AWS ({escape(type(exc).__name__)}: {escape(str(exc))})",
                highlight=False,
            )
            ok = False
    known = {(account, region, name) for (profile, region), (_, account) in sessions.items() for name in places[(profile, region)]}
    known_anywhere = {(account, name) for account, _, name in known}
    orphans: dict[tuple[str, str, str], Orphan] = {}
    global_left: dict[tuple[str, str], Orphan] = {}
    looked: dict[str, list[str]] = {}
    for (profile, region), (sess, account) in sessions.items():
        if region in looked.get(account, []):
            continue
        looked.setdefault(account, []).append(region)
        try:
            found = aws.tagged_by_env(sess, region)
            first_here = len(looked[account]) == 1
            globals_found = (found if region == "us-east-1" else aws.tagged_by_env(sess, "us-east-1")) if first_here else {}
            for name, arns in found.items():
                regional = {arn: tags for arn, tags in arns.items() if arn.split(":")[2] not in aws.GLOBAL_SERVICES}
                if not regional or (account, region, name) in known:
                    continue
                live = list(dict.fromkeys(aws.without_gone(sess, list(regional)) + aws.ttl_untagged(sess, name)))
                if live:
                    orphans[(account, region, name)] = Orphan(name, account, region, profile, {arn: regional.get(arn, {}) for arn in live})
            for name, arns in globals_found.items():
                global_only = {arn: tags for arn, tags in arns.items() if arn.split(":")[2] in aws.GLOBAL_SERVICES}
                if global_only and (account, name) not in known_anywhere:
                    global_left[(account, name)] = Orphan(name, account, "global", profile, global_only)
        except (ClientError, BotoCoreError) as exc:
            r.err.print(
                f"[yellow]![/yellow] {escape(account)} {escape(region)}: could not list tagged resources ({escape(type(exc).__name__)}: {escape(str(exc))})",
                highlight=False,
            )
            ok = False
    # An orphan's IAM roles and Route 53 zones go with its regional resources
    # when there is one place they can belong to.
    for (account, name), left in global_left.items():
        homes = [o for (acct, _, n), o in orphans.items() if acct == account and n == name]
        if len(homes) == 1:
            homes[0].resources.update(left.resources)
        else:
            orphans[(account, "global", name)] = left
    return sorted(orphans.values(), key=lambda o: (o.account, o.name, o.region)), looked, ok


def sweep_orphans(r: Reporter, folder: Path, regions: list[str] | None = None, delete: bool = False) -> bool:
    """sweep --orphans: lists, and with delete deletes after asking about each,
    what is tagged for an environment no file in folder names. False when the
    look was partial, a delete was declined, or something was not deleted."""
    orphans, looked, ok = find_orphans(r, folder, regions)
    if not looked:
        if ok:
            r.out.print(f"No environment files in {escape(str(folder))}/ to say which accounts and regions to look in; --region adds one.")
        return ok
    where = "; ".join(f"account {account}: {', '.join(sorted(rs))}" for account, rs in sorted(looked.items()))
    if not orphans:
        r.out.print(
            f"[green]No orphans: everything tagged demo:env in {escape(where)} belongs to a file in {escape(str(folder))}/.[/green]"
        )
        return ok
    r.out.print(
        f"Tagged for an environment no file in {escape(str(folder))}/ names in that account and region ({escape(where)}). "
        "One deployed from another machine has no file here either: check the tags before deleting.\n"
    )
    for orphan in orphans:
        kinds = Counter(sweep_mod.parse(arn).kind or "?" for arn in orphan.resources)
        r.out.print(
            f"[bold]{escape(orphan.name)}[/bold] in account {escape(orphan.account)}, {escape(orphan.region)}: "
            f"{len(orphan.resources)} resources ({escape(', '.join(f'{n} {k}' for k, n in kinds.most_common()))})",
            highlight=False,
        )
        if tags := orphan.common_tags():
            r.out.print(f"  [dim]tags: {escape(', '.join(f'{k}={v}' for k, v in sorted(tags.items())))}[/dim]", highlight=False)
        for arn in sorted(orphan.resources):
            r.out.print(f"  {arn}", highlight=False, markup=False)
    if not delete:
        r.out.print("[dim]'suse-demo sweep --orphans --delete' deletes them, asking about each environment.[/dim]")
        return ok
    for orphan in orphans:
        resources = [sweep_mod.parse(arn) for arn in orphan.resources]
        targets = [x for x in resources if sweep_mod.supported(x)]
        unsupported = [x for x in resources if not sweep_mod.supported(x)]
        r.out.print()
        if unsupported:
            ok = False
            r.out.print(
                f"[yellow]{escape(orphan.name)}: not deleted by sweep (remove by hand): "
                f"{escape(', '.join(sorted({x.service + '/' + x.kind for x in unsupported})))}[/yellow]"
            )
        if not targets:
            continue
        question = (
            f"Delete these {len(targets)} resources tagged demo:env={orphan.name} from account {orphan.account} ({orphan.region})? "
            "No file here names it, so make sure nobody else is using it. This cannot be undone."
        )
        if not r.confirm(question):
            ok = False
            continue
        region = "us-east-1" if orphan.region == "global" else orphan.region
        sweeper = sweep_mod.Sweeper(aws.boto_session(orphan.profile, region, orphan.name), lambda line: r.out.print(line, highlight=False))
        sweeper.run(targets)
        r.out.print(f"{escape(orphan.name)}: deleted {len(sweeper.deleted)} of {len(targets)}.", highlight=False)
        for resource, message in sweeper.failed:
            ok = False
            r.out.print(f"  [red]{escape(resource.label)}: {escape(message)}[/red]", highlight=False)
    return ok


# --- What there is to show ----------------------------------------------------------


STATE_STYLES = {"done": "green", "running": "cyan", "failed": "red", "interrupted": "yellow", "skipped": "dim", "pending": "dim"}


@dataclass
class StageRow:
    stage: str
    state: str
    finished: str
    took: str
    note: str
    after: str = ""  # the stages it waits for


def stage_rows(env: Environment, status: dict) -> list[StageRow]:
    """suse-demo status's rows: every stage in run order, with its progress in
    status (a session's, or the cached copy)."""
    from . import graph

    stages = status.get("stages", {})
    rows = []
    for stage_id, waits_for in graph.waits(graph.build(env, graph.with_dependencies(env, list(env.components)))):
        component = stage_id.split(".")[0]
        entry = stages.get(stage_id, {})
        state = entry.get("state", "pending")
        if not env.components[component].enabled and state == "pending":
            state = "disabled"
        took = entry.get("duration")
        rows.append(
            StageRow(
                stage_id,
                state,
                (entry.get("finished") or "")[:19].replace("T", " "),
                f"{took // 60}m{took % 60:02d}s" if isinstance(took, int) else "",
                (entry.get("error") or "")[:80],
                ", ".join(waits_for),
            )
        )
    return rows


def cached_status(env: Environment) -> dict | None:
    """The copy of the stage progress this machine last saw (.build/<env>/status.json),
    for when the state backend cannot be reached."""
    try:
        return json.loads(env.paths.status.read_text())
    except (OSError, json.JSONDecodeError):
        return None


def component_outputs(session: Session, name: str, show_all: bool) -> dict:
    """What `suse-demo outputs` knows about one component: show entries, hosts, and (with all) every stage output."""
    env = session.env
    config = env.components[name]
    definition = config.definition
    result: dict = {"show": {}, "hosts": [], "outputs": {}}
    for label, entry in definition.show.items():
        if isinstance(entry, dict) and "file" in entry:
            path = env.paths.component(name) / entry["file"]
            value = path.read_text().rstrip() if path.is_file() else None
        else:
            try:
                value = session.resolve(config, entry)
            except refs.Unavailable:
                value = None
        if value not in (None, ""):
            result["show"][label] = str(value)
    seen: set[str] = set()
    for label, entry in definition.hosts.items():
        try:
            value = session.resolve(config, entry)
        except refs.Unavailable:
            continue
        for row in hosts_mod.collect(value, label):
            if row["host"] not in seen:
                seen.add(row["host"])
                result["hosts"].append(row)
    if show_all:
        for stage in definition.stages.values():
            if stage.kind not in ("terraform", "script"):
                continue
            try:
                values = session.public_outputs(name, stage.name)
            except refs.Unavailable:
                continue
            values = {k: v for k, v in values.items() if k != "inventory_yaml"}
            if values:
                result["outputs"][stage.name] = values
    return result


def env_hosts(r: Reporter, env_name: str) -> tuple[Environment, list[dict]]:
    """Every host the deployed components list (as outputs shows them), each
    with its component, for suse-demo ssh."""
    env = load(r, env_name, check=False)
    rows: list[dict] = []
    seen: set[str] = set()
    with Session(env, r.out) as session:
        session.load_status()
        for name in graph.with_dependencies(env, list(env.enabled())):
            for row in component_outputs(session, name, show_all=False)["hosts"]:
                if row["host"] not in seen:
                    seen.add(row["host"])
                    rows.append({**row, "component": name})
    return env, rows


def ssh_command(r: Reporter, env_name: str, host: str, user: str | None = None, command: tuple[str, ...] = ()) -> list[str]:
    """The ssh command line that logs in to host (see hosts.ssh_command)."""
    env, rows = env_hosts(r, env_name)
    target = hosts_mod.pick(rows, host)
    env.paths.ensure(env.paths.root)
    key = str(Path(env.aws["private_key"]).expanduser())
    return hosts_mod.ssh_command(target, rows, key, str(env.paths.known_hosts), user, command)


@dataclass
class CostReport:
    """plan's result with its cost estimate: shared by plan and the TUI."""

    planned: Planned
    estimate: costs.Estimate
    table: dict  # the price table it used
    ttl_cost: tuple[float, float, bool] | None  # see ttl_cost

    @property
    def ok(self) -> bool:
        return self.planned.ok

    def to_dict(self) -> dict:
        data = {"ok": self.ok, "priced": bool(self.table.get("sections")), **self.estimate.to_dict(), "failed": self.planned.failed}
        if self.ttl_cost:
            hours, cost, until_expiry = self.ttl_cost
            data["ttl"] = {"hours": round(hours, 2), "cost": round(cost, 2), "until_expiry": until_expiry}
        return data


def plan_costs(
    r: Reporter,
    env: Environment,
    components: list[str],
    echo: bool = True,
    parallel: int = 4,
    on_progress: Callable[[list[str], int, int], None] | None = None,
) -> CostReport:
    """Plans every terraform stage (runner.plan) and prices the result. Lines
    go to r.out; echo also streams tofu's output there. An estimate of the
    whole environment is saved for the TUI and list to show without planning."""
    with Session(env, r.out) as session:
        session.load_status()
        planned = plan(session, components, echo=echo, parallel=parallel, on_progress=on_progress)
        try:
            record = ttl_mod.Record.from_dict(session.store.load_ttl())
        except Exception:  # noqa: BLE001 - the TTL only adds a line to the estimate
            record = None
    table = prices_mod.load()
    estimate = costs.estimate(planned.plans, table, planned.skipped)
    report = CostReport(planned, estimate, table, ttl_cost(env, record, estimate.hourly))
    if not components and not planned.cancelled:
        save_estimate(env, report)
    return report


def _file_digest(env: Environment) -> str:
    try:
        return hashlib.sha256(env.file.read_bytes()).hexdigest()
    except OSError:
        return ""


def _code_digests(env: Environment) -> dict[str, str]:
    """Each switched-on component's code, as the digest its lock entry keeps."""
    digests = {}
    for name in env.enabled():
        try:
            digests[name] = env.components[name].source.content_hash
        except (KeyError, OSError):
            continue
    return digests


def _prices_digest(table: dict) -> str:
    return hashlib.sha256(json.dumps(table.get("sections") or {}, sort_keys=True).encode()).hexdigest()


def save_estimate(env: Environment, report: CostReport) -> None:
    """Keeps the estimate in .build/<env>/estimate.json, with when it was made
    and digests of what it was made from (the file, each component's code and
    the price table), so a change to any of them shows it is old."""
    data = {
        "saved": ttl_mod.now().isoformat(timespec="seconds"),
        "file_sha256": _file_digest(env),
        "code": _code_digests(env),
        "prices_sha256": _prices_digest(report.table),
        **report.to_dict(),
    }
    env.paths.ensure(env.paths.root)
    with tempfile.NamedTemporaryFile("w", dir=env.paths.root, delete=False, suffix=".tmp") as handle:
        json.dump(data, handle, indent=2)
    os.replace(handle.name, env.paths.estimate)


def saved_estimate(env: Environment, table: dict | None = None) -> dict | None:
    """The last saved estimate, with stale listing what has changed since it
    was made: "the file", a component's "<name>'s code", "the prices". Empty
    when nothing has. table is the price table plan would use now (read when
    not given). None when there is no estimate, or it does not read."""
    try:
        data = json.loads(env.paths.estimate.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or "hourly" not in data:
        return None
    stale = []
    if data.get("file_sha256") != _file_digest(env):
        stale.append("the file")
    if isinstance(data.get("code"), dict):  # estimates from before it was kept say nothing on code
        now = _code_digests(env)
        stale += [f"{name}'s code" for name in sorted(now) if name in data["code"] and data["code"][name] != now[name]]
    if data.get("prices_sha256"):
        if _prices_digest(prices_mod.load() if table is None else table) != data["prices_sha256"]:
            stale.append("the prices")
    data["stale"] = stale
    return data


def stale_text(data: dict) -> str:
    """What has changed since a saved estimate: "the file and the prices have changed since"."""
    stale = list(data.get("stale") or [])
    if not stale:
        return ""
    what = stale[0] if len(stale) == 1 else f"{', '.join(stale[:-1])} and {stale[-1]}"
    return f"{what} {'has' if len(stale) == 1 else 'have'} changed since"


def estimate_age(data: dict) -> str:
    """How long ago a saved estimate was made: '20 minutes ago'."""
    try:
        saved = datetime.fromisoformat(data["saved"])
    except (KeyError, TypeError, ValueError):
        return "at an unknown time"
    seconds = max(0.0, (ttl_mod.now() - saved).total_seconds())
    if seconds < 60:
        return "just now"
    return f"{ttl_mod.span(timedelta(seconds=seconds))} ago"


def estimate_view(data: dict, ttl: tuple[float, float, bool] | None = None, heading: bool = True) -> Group:
    """An estimate (CostReport.to_dict, or a saved one) as rich renderables:
    each component with its items, the total, then what was left out and why.
    ttl, when given, replaces the one in data: a saved one goes out of date."""
    if not data.get("priced", True):
        return Group(Text("No price table, so no cost estimate: 'suse-demo prices update' makes one.", style="yellow"))
    parts: list = [Rule("[bold]Estimated cost")] if heading else []
    grid = Table(box=None, pad_edge=False, show_header=True, header_style="bold")
    grid.add_column("")
    grid.add_column("per hour", justify="right")
    grid.add_column("per day", justify="right")
    items = data.get("items") or []
    for component, total in (data.get("components") or {}).items():
        grid.add_row(Text(component, style="bold"), costs.money(total), costs.money(total * 24))
        grouped: dict[str, list[float]] = {}
        for item in items:
            if item["component"] == component:
                grouped.setdefault(item["what"], []).append(item["hourly"])
        for what, rates in grouped.items():
            label = f"{len(rates)} × {what}" if len(rates) > 1 else what
            grid.add_row(Text(f"  {label}", style="dim"), Text(costs.money(sum(rates)), style="dim"), "")
    hourly = float(data.get("hourly") or 0)
    daily = float(data.get("daily", hourly * 24))
    grid.add_row(Text("total", style="bold"), Text(costs.money(hourly), style="bold"), Text(costs.money(daily), style="bold"))
    parts.append(grid)
    if ttl is None and data.get("ttl"):
        ttl = (data["ttl"]["hours"], data["ttl"]["cost"], data["ttl"]["until_expiry"])
    if ttl:
        hours, cost, until_expiry = ttl
        span = ttl_mod.span(timedelta(hours=hours))
        what = f"Until it expires, in {span}" if until_expiry else f"For its {span} TTL"
        parts.append(Text(f"{what}: about {costs.money(cost)}", style="bold"))
    if data.get("failed"):
        parts.append(Text("\nPlan failed", style="red") + Text(", so not in the totals:"))
        parts.extend(Text(f"  {stage_id}: see {log}") for stage_id, log in data["failed"].items())
    if data.get("unpriced"):
        parts.append(Text("\nNot priced", style="yellow") + Text(" (left out of the totals):"))
        parts.extend(Text(f"  {u['component']}: {u['address']}: {u['reason']}") for u in data["unpriced"])
    if data.get("not_planned"):
        parts.append(Text("\nNot planned", style="yellow") + Text(", so not in the totals:"))
        parts.extend(Text(f"  {stage_id}: {reason}") for stage_id, reason in data["not_planned"].items())
    parts.append(Text(""))
    parts.extend(Text(note, style="dim") for note in data.get("notes") or [])
    if published := data.get("prices_published"):
        parts.append(Text(f"Prices as AWS published them on {published[:10]}.", style="dim"))
    return Group(*parts)


def ttl_cost(env: Environment, record: ttl_mod.Record | None, hourly: float) -> tuple[float, float, bool] | None:
    """(hours, cost, whether that is the time left) for plan's estimate: the
    time left when a TTL is running, or the whole TTL the file sets when it
    has not been applied yet. None without one."""
    if record is not None and record.pending:
        if record.expired():
            return None
        hours = (record.expires - ttl_mod.now()).total_seconds() / 3600
        return hours, hourly * hours, True
    if env.ttl is not None and (record is None or record.torn_down):
        hours = env.ttl.seconds / 3600
        return hours, hourly * hours, False
    return None


def resource_types(r: Reporter, env_name: str) -> set[str]:
    """The resource types an environment's components declare, modules they
    fetched included, and those in its deployed state: what suse-demo prices
    update -e prices beyond the bundled components."""
    env = load(r, env_name, check=False)
    found: set[str] = set()
    for config in env.components.values():
        found |= costs.terraform_types(config.source.folder)
    with Session(env, r.out) as session:
        session.load_status()
        for name, config in env.components.items():
            for stage in config.definition.stages.values():
                if stage.kind != "terraform":
                    continue
                modules = env.paths.stage(name, stage.name) / "tfdata" / "modules"
                if modules.is_dir():
                    found |= costs.terraform_types(modules)
                if not session.stage_status(stage.id):
                    continue  # never run: no state to read
                try:
                    found |= Terraform(session.stage_run(config, stage)).resource_types()
                except DemoError as exc:
                    r.out.print(f"[yellow]![/yellow] {escape(str(exc))}", highlight=False)
    return found


@dataclass
class EnvRow:
    name: str
    file: Path
    region: str = ""
    components: str = ""
    progress: str = ""
    updated: str = ""
    error: str | None = None  # the file does not load
    status_error: str | None = None  # it loads, but its progress cannot be read
    stages: list[StageRow] = field(default_factory=list)  # the switched-on components' stages, with their progress
    cached: bool = False  # the progress is this machine's last copy
    lock: dict | None = None  # who holds the run lock: None when nobody does, {} when it cannot be read
    lock_alive: bool | None = None  # whether that run is still going; None when this machine cannot tell
    ttl: ttl_mod.Record | None = None  # its TTL record, if it has one
    ttl_setting: str = ""  # the file's ttl:, as written
    ttl_warn: int = 3600  # how long before the expiry to warn (ttl.warn)
    estimate: dict | None = None  # plan's last saved cost estimate (saved_estimate)

    @property
    def run_died(self) -> bool:
        """Stages say running, but no run is: the lock is gone, or its process
        ended on this machine. Up resumes; a lock left behind needs Unlock."""
        if self.cached or not any(s.state == "running" for s in self.stages):
            return False
        return self.lock is None or self.lock_alive is False

    @property
    def not_deployed(self) -> bool:
        """No stage has run, so it costs nothing. False when that is unknown."""
        return not_deployed(self.stages)

    @property
    def status(self) -> str:
        """One word or so for the whole environment, from its stages."""
        if not self.stages:
            return ""
        return RUN_DIED if self.run_died else overall([s.state for s in self.stages])

    @property
    def lock_note(self) -> str:
        """A word or two for a column: what holds the lock, or that its run is
        gone. lock_advice says the rest."""
        if self.lock is None:
            return ""
        if not self.lock.get("command"):
            return "unreadable"
        if self.lock_alive is False:
            return "stale"
        command = self.lock.get("command")
        return f"{command} here" if self.lock_alive else f"{command} on {self.lock.get('host')}"


def overall(states: list[str]) -> str:
    """up, partly up, failed, stopped, running or not deployed, from stage states."""
    for state, word in (("running", "running"), ("failed", "failed"), ("interrupted", "stopped")):
        if state in states:
            return word
    finished = sum(s in ("done", "skipped") for s in states)
    if finished and finished == len(states):
        return "up"
    return f"partly up ({finished} of {len(states)} stages)" if finished else "not deployed"


def not_deployed(stages: list[StageRow]) -> bool:
    """Every stage is still pending: nothing is up, so nothing costs. False
    for no stages, or ones whose progress is unknown."""
    return bool(stages) and all(stage.state == "pending" for stage in stages)


RUN_DIED = "stopped (run died)"
STATUS_STYLES = {"up": "green", "running": "cyan", "failed": "red", "stopped": "yellow", RUN_DIED: "yellow", "not deployed": "dim"}


def status_text(row: EnvRow) -> Text:
    """The status column of suse-demo list and the TUI's home: a word or so, coloured."""
    if row.error:
        return Text(row.error, style="red")
    if row.status_error and not row.stages:
        return Text(row.status_error, style="yellow")
    word = row.status or row.progress
    style = STATUS_STYLES.get(word, "yellow" if word.startswith("partly") else "")
    return Text.assemble((word, style), (" (cached)" if row.cached else "", "dim"))


def lock_advice(lock: dict | None, alive: bool | None, died: bool) -> str:
    """A sentence on the run lock and a run that died, for a person deciding
    whether to Up, wait, or Unlock. Empty when there is nothing to say."""
    if lock is None:
        return "A run stopped without finishing: its process ended. Up resumes where it stopped." if died else ""
    if not lock.get("command"):
        return "Locked, and the lock cannot be read to say by what. If no run is going anywhere, Unlock releases it."
    who = backend_mod.describe_holder(lock)
    if alive is False:
        return f"Locked by {who}, and that process is gone. Up resumes where it stopped; if it says the environment is locked, Unlock releases it."
    if alive:
        return f"Running here: {who}."
    return f"Locked by {who}. Only that machine can tell whether it is still going; Unlock only if it is not."


def lock_text(row: EnvRow) -> Text:
    return Text(row.lock_note, style="red" if row.lock_alive is False or row.lock == {} else "cyan")


def env_rows(folder: Path, console: Console) -> list[EnvRow]:
    """suse-demo list's rows: each environment file in folder with its progress."""
    rows = []
    table = prices_mod.load()  # once, for every saved estimate
    for file in sorted(folder.glob("*.yaml")):
        try:
            env = load_environment(file, check=False)
        except DemoError as exc:
            rows.append(EnvRow("?", file, error=str(exc).splitlines()[0][:60]))
            continue
        row = EnvRow(
            env.name,
            file,
            env.region,
            ", ".join(env.enabled()),
            ttl_setting=env.ttl.after if env.ttl else "",
            ttl_warn=ttl_warn_seconds(env),
        )
        row.estimate = saved_estimate(env, table)
        try:
            with Session(env, console) as session:
                session.load_status()
                row.ttl = ttl_mod.Record.from_dict(session.store.load_ttl())
            stages = session.status.get("stages", {})
            states = Counter(s.get("state") for s in stages.values())
            row.progress = ", ".join(f"{n} {k}" for k, n in states.items()) or "not deployed"
            row.updated = (session.status.get("updated") or "")[:16].replace("T", " ")
            status: dict | None = session.status
            try:  # after the progress: a run that ends in between shows as died until the next look
                row.lock = session.store.holder()
            except Exception:  # noqa: BLE001 - an unreadable lock is a lock nobody can vouch for
                row.lock = {}
            row.lock_alive = backend_mod.run_alive(row.lock) if row.lock else None
        except Exception as exc:  # noqa: BLE001 - one unreadable status should not hide the others
            status = cached_status(env)
            row.ttl = ttl_mod.Record.from_dict(backend_mod.cached_ttl(env.paths.ttl))
            if status and status.get("stages"):
                states = Counter(s.get("state") for s in status["stages"].values())
                row.progress = ", ".join(f"{n} {k}" for k, n in states.items()) + " (cached)"
                row.updated = (status.get("updated") or "")[:16].replace("T", " ")
                row.cached = True
            else:
                row.status_error = f"status unavailable: {type(exc).__name__}"
        if status is not None:
            try:
                row.stages = [s for s in stage_rows(env, status) if s.state != "disabled"]
            except Exception:  # noqa: BLE001 - a stage graph that does not build: the row keeps its counts
                pass
        rows.append(row)
    return rows


# --- TTL ----------------------------------------------------------------------------


def ttl_text(row: EnvRow) -> Text:
    """The TTL column of suse-demo list and the TUI's home: in 3h12m, expired, or
    the file's ttl: for an environment it has not been applied to yet."""
    if row.ttl is not None:
        if not row.ttl.active:
            return Text("cleared", style="dim")
        if row.ttl.torn_down:
            return Text("torn down", style="yellow")
        return Text(row.ttl.short(), style="red" if row.ttl.expired() else "yellow" if row.ttl.soon(row.ttl_warn) else "")
    return Text(f"{row.ttl_setting} from up", style="dim") if row.ttl_setting else Text("")


def cost_text(row: EnvRow) -> Text:
    """The cost column of suse-demo list and the TUI's home: plan's last
    estimate per hour; dim when the environment is not deployed, so costs
    nothing yet, and with a * when what it was made from has changed."""
    if row.estimate is None:
        return Text("")
    text = f"{costs.money(float(row.estimate.get('hourly') or 0))}/h"
    if not row.estimate.get("ok", True):
        text += "?"
    if row.estimate.get("stale"):
        text += "*"
    return Text(text, style="dim" if row.not_deployed else "")


STALE_NOTE = "* the file, a component's code or the prices have changed since this estimate: plan --costs makes a new one."
UNDEPLOYED_NOTE = "est. cost is dim for an environment that is not deployed: it is what it would cost."


def ttl_warn_seconds(env: Environment) -> int:
    """How long before the expiry to warn: ttl.warn, or its default."""
    from .model import DEFAULT_WARN

    return env.ttl.warn_seconds if env.ttl else DEFAULT_WARN


def ttl_style(env: Environment, record: ttl_mod.Record | None) -> str:
    """How the TTL is shown: red once expired, yellow inside the warning, else dim."""
    if record is None:
        return "dim"
    if record.expired():
        return "red"
    return "yellow" if record.soon(ttl_warn_seconds(env)) else "dim"


def ttl_summary(env: Environment, record: ttl_mod.Record | None) -> str | None:
    """A line on the environment's TTL for status and the TUI, or None without one."""
    if record is not None:
        if not record.active:
            return f"TTL {record.describe()}"
        if record.torn_down:
            return f"{env.name} {record.describe()}; {ttl_mod.leftovers_note(env.name)}"
        line = f"TTL {record.describe()}; {ttl_mod.teardown_note(env.name, record.teardown)}"
        if last := record.last_run_text():
            line += f". Note: {last}"
        return line
    if env.ttl is not None:
        return f"TTL {env.ttl.after} from the next up; {ttl_mod.teardown_note(env.name, env.ttl.teardown)}"
    return None


@dataclass
class TtlRow:
    file: Path
    env: Environment | None = None
    record: ttl_mod.Record | None = None
    error: str | None = None  # the file does not load, or its record cannot be read


def ttl_rows(folder: Path, env_name: str | None = None) -> list[TtlRow]:
    """Each environment in folder (or just env_name) with its TTL record. With
    env_name a problem is raised; across a folder it is kept in the row."""
    files = [resolve_env_path(env_name)] if env_name else sorted(folder.glob("*.yaml"))
    rows = []
    for file in files:
        row = TtlRow(file)
        try:
            row.env = load_environment(file, check=False)
            with Session(row.env, Console(file=io.StringIO())) as session:
                row.record = ttl_mod.Record.from_dict(session.store.load_ttl())
        except Exception as exc:  # noqa: BLE001 - one environment failing should not hide the others
            if env_name:
                raise
            row.error = str(exc).splitlines()[0][:80] if isinstance(exc, DemoError) else f"{type(exc).__name__}: {exc}"[:80]
        rows.append(row)
    return rows


def ttl_extend(r: Reporter, env_name: str, duration: str) -> tuple[Environment, ttl_mod.Record]:
    """Moves the expiry later by duration (from now, if it has passed)."""
    from .model import parse_duration

    try:
        seconds = int(parse_duration(duration))
    except ValueError as exc:
        raise DemoError(str(exc)) from None
    env = load(r, env_name, check=False, shared=False)
    with Session(env, r.out) as session:
        record = ttl_mod.Record.from_dict(session.store.load_ttl())
        if record is None or not record.pending:
            raise DemoError(f"{env.name} has no TTL to extend. Add ttl: to {env.file} and run 'suse-demo up -e {env_name}' to give it one.")
        record = record.extended(seconds)
        if record.teardown == "aws":
            # The snapshot is of the code that deployed, as a down would run.
            record = schedule_teardown(r, load(r, env_name, check=False, sources_mode="teardown"), record)
        session.store.save_ttl(record.to_dict())
    return env, record


def ttl_clear(r: Reporter, env_name: str) -> tuple[Environment, ttl_mod.Record | None]:
    """Removes the expiry, remembering it was cleared (see ttl.py). Returns the
    cleared record, or None when there was no TTL."""
    env = load(r, env_name, check=False, shared=False)
    with Session(env, r.out) as session:
        record = ttl_mod.Record.from_dict(session.store.load_ttl())
        if record is None or not record.pending:
            return env, None
        if record.teardown == "aws" and env.backend == "s3":
            try:
                gone = ttl_aws.remove(env, webhook=record.webhook or ttl_notify.wanted(env))
            except (ClientError, BotoCoreError) as exc:
                raise DemoError(f"{env.name}: could not remove its teardown in AWS ({exc}); the TTL is unchanged") from None
            if gone:
                r.out.print(f"Removed the TTL's {', '.join(gone)}.", highlight=False)
        record = replace(record.cleared_at(), webhook=False)
        session.store.save_ttl(record.to_dict())
    return env, record


def ttl_ping(r: Reporter, env_name: str) -> str:
    """Sends a test through the environment's webhook, the way the warning and
    the teardown's outcome go. Returns the host it goes to."""
    env = load(r, env_name, check=False, shared=False)
    if not ttl_notify.wanted(env):
        raise DemoError(f"{env.name} has no ttl.notify: add a webhook under ttl: in {env.file} (see 'TTL notifications' in the README)")
    sess = aws.session(env)
    try:
        host = ttl_notify.endpoint_host(env, sess)
    except (ClientError, BotoCoreError) as exc:
        raise DemoError(f"{env.name}: could not read its webhook's API destination ({exc})") from None
    if host is None:
        raise DemoError(f"{env.name}'s webhook is not set up in AWS yet: 'suse-demo up -e {env_name}' sets it up")
    ttl_notify.send(
        sess,
        env.region,
        ttl_notify.detail(
            env,
            "test",
            f"{env.name}: a test from suse-demo",
            f"A test from 'suse-demo ttl ping': {env.name}'s TTL notifications reach here.",
        ),
    )
    return host


def ttl_down(
    r: Reporter,
    folder: Path,
    env_name: str | None = None,
    yes: bool = False,
    verbose: bool = False,
    run: Callable[[Callable[[], bool]], bool] = direct,
) -> dict[str, str]:
    """Takes down each environment in folder (or env_name) whose TTL has run
    out. Returns what came of each expired one: destroyed, failed or declined."""
    outcomes: dict[str, str] = {}
    for row in ttl_rows(folder, env_name):
        if row.env is None or row.record is None or not row.record.expired():
            continue
        r.out.print(f"[bold]{escape(row.env.name)}[/bold] {escape(row.record.describe())}: taking it down.", highlight=False)
        result = down(r, str(row.file), yes=yes, verbose=verbose, run=run)
        outcomes[row.env.name] = "declined" if result is None else ("destroyed" if result[0] else "failed")
    return outcomes


def remote_teardown_problems(env: Environment) -> list[str]:
    """What a teardown away from this machine cannot do for env: read its
    secrets, or run a playbook, which needs the SSH key only this machine has."""
    problems = []
    if secrets := secrets_used_by_terraform(env, teardown=True):
        problems.append(f"its teardown needs secrets that only this machine can read ({', '.join(sorted(secrets))})")
    for config in env.components.values():
        for stage in config.definition.teardown.values():
            if stage.kind == "ansible":
                problems.append(f"{stage.id} runs a playbook at teardown, which needs the SSH key")
    return problems


def acquire_waiting(
    store: backend_mod.StatusStore,
    command: str,
    wait: float,
    poll: float,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> dict | None:
    """Takes the run lock, waiting up to wait seconds while another run holds
    it; never forces it. Returns None once it is taken, or the holder it gave
    up on."""
    deadline = clock() + wait
    vanished = 0
    while True:
        try:
            store.acquire(command)
            return None
        except DemoError:
            holder = store.holder()
            if holder is None:  # released in between: try again at once, a few times
                vanished += 1
                if vanished > 3:
                    raise
                continue
            if clock() >= deadline:
                return holder
            sleep(poll)


RETRY_WAIT = 600  # before the build's second try at a down that failed


def ttl_teardown(
    r: Reporter,
    folder: Path,
    manifest: dict[str, str],
    wait: float = 1800,
    poll: float = 60,
    at=None,
    run: Callable[[Callable[[], bool]], bool] = direct,
    sleep: Callable[[float], None] = time.sleep,
    retry_wait: float = RETRY_WAIT,
    notify: Callable[[dict[str, str]], None] | None = None,
) -> str:
    """Tears an expired environment down from a snapshot (see snapshot.py), as
    a build in AWS does: no trust.json, no SSH key, no AWS profile. Only what
    the manifest approves runs. A down that fails is run once more after
    retry_wait: AWS often takes minutes to let go of what a deleted load
    balancer or cluster held. Returns destroyed, not expired, no ttl,
    refused, failed or gave up; all but the middle two are kept in the TTL
    record for ttl show, with where the build's log is, and, when the record
    says it has a webhook, sent there (notify, by default through
    EventBridge). Raises SnapshotError when the snapshot is not what was
    approved."""
    info = snapshot_mod.verify(folder, manifest)
    folders = snapshot_mod.unpack(folder, info)
    env = load_environment(folder / snapshot_mod.ENV_FILE, sources_mode="teardown", snapshot=folders)
    if env.name != info.get("env"):
        raise snapshot_mod.SnapshotError(f"the snapshot is for {info.get('env')!r}, but its environment file names {env.name!r}")
    env.aws.pop("profile", None)  # the machine's own credentials: in AWS, the build's role
    log = build_log()
    where = f" Log: {log}" if log else ""
    send = notify or (lambda data: ttl_notify.send(aws.session(env), env.region, data))

    with Session(env, r.out) as session:
        record = ttl_mod.Record.from_dict(session.store.load_ttl())

        def tell(event: str, title: str, text: str) -> None:
            """Sends to the webhook, if the environment has one; a failure to is only noted."""
            if record is None or not record.webhook:
                return
            try:
                send(ttl_notify.detail(env, event, title, text, record.expires))
            except DemoError as exc:
                r.err.print(f"[yellow]![/yellow] The webhook was not told: {escape(str(exc))}", highlight=False)

        def still_due() -> str | None:
            if record is None or not record.pending:
                r.out.print(f"{env.name} no longer has a TTL: nothing to do.")
                return "no ttl"
            if not record.expired(at):
                r.out.print(f"{env.name} {record.describe(at)}: nothing to do yet.")
                return "not expired"
            return None

        def give_up(result: str, message: str) -> str:
            r.err.print(f"[red]✖[/red] {escape(env.name)}: teardown {result}: {escape(message)}", highlight=False)
            if record is not None:
                session.store.save_ttl(record.with_run(result, message, log=log).to_dict())
            tell(
                result,
                f"{env.name}: the TTL's teardown {result}",
                f"{env.name} ({env.region}) was not torn down: {message}. It may be partly up and still costing money: "
                f"'suse-demo down -e {env.name}' or 'suse-demo sweep -e {env.name} --delete'.{where}",
            )
            return result

        if outcome := still_due():
            return outcome
        if problems := remote_teardown_problems(env):
            return give_up("refused", "; ".join(problems))
        if errors := [f.message for f in checks.local(env, set(), key=False) if f.level == "error"]:
            return give_up("failed", "; ".join(errors))
        holder = acquire_waiting(session.store, "ttl teardown", wait, poll, sleep)
        if holder is not None:
            who = backend_mod.describe_holder(holder) if holder else "a lock that cannot be read"
            return give_up("gave up", f"the environment stayed locked for {ttl_mod.span(timedelta(seconds=wait))}, by {who}")
        try:
            record = ttl_mod.Record.from_dict(session.store.load_ttl())  # it may have been extended or cleared meanwhile
            if outcome := still_due():
                return outcome
            session.load_status()
            runner = Down(session, [], cascade=False)
            r.out.print(f"{env.name} {record.describe(at)}: tearing down {', '.join(sorted(runner.names)) or 'nothing'}.", highlight=False)
            ok = run(runner.run) and not session.status.get("stages")
            second = False
            if not ok:
                pause = ttl_mod.span(timedelta(seconds=retry_wait))
                r.out.print(f"[yellow]Down did not finish: trying once more in {pause}.[/yellow]", highlight=False)
                tell(
                    "retrying",
                    f"{env.name}: the TTL's teardown failed; retrying",
                    f"Tearing {env.name} ({env.region}) down failed; trying once more in {pause}.{where}",
                )
                sleep(retry_wait)
                record = ttl_mod.Record.from_dict(session.store.load_ttl())
                if outcome := still_due():  # extended or cleared meanwhile
                    return outcome
                session.load_status()
                ok, second = run(Down(session, [], cascade=False).run) and not session.status.get("stages"), True
            if not ok:
                return give_up(
                    "failed", f"down did not finish, twice, {ttl_mod.span(timedelta(seconds=retry_wait))} apart; the log says why"
                )
            message = "on the second try" if second else ""
            if record.teardown == "aws":
                # The record stays to say what this build leaves behind (ttl.LEFTOVERS).
                session.store.save_ttl(record.with_run("destroyed", message, log=log).to_dict())
            else:
                session.store.save_ttl(None)
            tell(
                "destroyed",
                f"{env.name} was torn down by its TTL",
                f"{env.name} ({env.region}) was torn down by its TTL{' ' + message if message else ''}. "
                f"'suse-demo down -e {env.name}' removes the TTL's own pieces it leaves.",
            )
            return "destroyed"
        finally:
            session.store.release()


def build_log() -> str | None:
    """Where CodeBuild writes this build's log, when this runs in one."""
    logs, build = os.environ.get("SUSE_DEMO_TTL_LOGS"), os.environ.get("CODEBUILD_BUILD_ID")
    return f"{logs}{build.rsplit(':', 1)[-1]}.gz" if logs and build else None


def ttl_snapshot(r: Reporter, env_name: str, dest: Path) -> dict[str, str]:
    """Writes what a teardown away from this machine would run (see snapshot.py)
    into dest, and returns its manifest. Components are the code that deployed."""
    env = load(r, env_name, check=False, sources_mode="teardown")
    return snapshot_mod.build(env, dest)
