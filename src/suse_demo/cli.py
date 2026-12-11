"""The `suse-demo` command."""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shlex
import shutil
import signal
import sys
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import click
import yaml
from botocore.exceptions import BotoCoreError, ClientError, NoCredentialsError
from click.shell_completion import BashComplete, CompletionItem, add_completion_class, get_completion_class
from rich.console import Console
from rich.markup import escape
from rich.table import Table
from rich.text import Text

from . import __version__, aws, costs, graph, migrate, operations, paths, proc, trust
from . import backend as backend_mod
from . import completion as completion_mod
from . import hosts as hosts_mod
from . import logs as logs_mod
from . import permissions as permissions_mod
from . import prices as prices_mod
from . import schema as schema_mod
from . import sources as sources_mod
from . import ttl as ttl_mod
from .actions import playbook_deps
from .errors import DemoError, ValidationError
from .model import Environment, load_component, load_environment, resolve_env_path, suggestion_problems
from .runner import Session, show_graph

console = Console()
err = Console(stderr=True)

# --- Shell completion (see "Shell completion" in the README) ----------------------
# Each reads only files, never AWS, so a Tab never waits on the network.


class _Bash(BashComplete):
    """click's bash script needs bash 4.4 (compopt, complete -o nosort), and
    macOS ships 3.2, where it fails to load. This one uses only what 3.2 has."""

    source_template = """\
_%(complete_func)s() {
    local IFS=$'\\n'
    local response completion type value
    response=$(env COMP_WORDS="${COMP_WORDS[*]}" COMP_CWORD=$COMP_CWORD %(complete_var)s=bash_complete $1)
    COMPREPLY=()
    for completion in $response; do
        IFS=',' read -r type value <<< "$completion"
        case $type in
            dir) COMPREPLY+=($(compgen -d -- "$value")) ;;
            file) COMPREPLY+=($(compgen -f -- "$value")) ;;
            plain) COMPREPLY+=("$value") ;;
        esac
    done
    return 0
}

complete -F _%(complete_func)s %(prog_name)s
"""

    @staticmethod
    def _check_version() -> None:
        pass


add_completion_class(_Bash, "bash")


def _complete_env(ctx: click.Context, param: click.Parameter, incomplete: str) -> list[CompletionItem]:
    """Names in envs/ under the current folder, where -e NAME looks; a file
    path once there is a slash in it, or where there is no envs/."""
    folder = Path("envs")
    if "/" in incomplete or incomplete.startswith((".", "~")) or not folder.is_dir():
        return [CompletionItem(incomplete, type="file")]
    names = sorted(path.stem for path in folder.glob("*.yaml"))
    return [CompletionItem(name) for name in names if name.startswith(incomplete)]


def _env_file(ctx: click.Context) -> tuple[Path, dict] | None:
    """The file -e names, and what it holds, or None if it cannot be read."""
    name = ctx.params.get("env_name")
    if not name:
        return None
    try:
        path = resolve_env_path(name)
        raw = yaml.safe_load(path.read_text())
    except (OSError, yaml.YAMLError):
        return None
    return (path, raw) if isinstance(raw, dict) else None


def _complete_components(ctx: click.Context, param: click.Parameter, incomplete: str) -> list[CompletionItem]:
    found = _env_file(ctx)
    components = (found[1].get("components") if found else None) or {}
    given = ctx.params.get(param.name) or ()
    given = set(given) if isinstance(given, tuple) else {given}
    return [CompletionItem(name) for name in components if name.startswith(incomplete) and name not in given]


def _complete_stages(ctx: click.Context, param: click.Parameter, incomplete: str) -> list[CompletionItem]:
    """component.stage, from the components' definitions (bundled ones too)."""
    found = _env_file(ctx)
    if found is None:
        return []
    try:
        env = load_environment(found[0], check=False)
    except Exception:  # noqa: BLE001 - nothing to offer is better than a traceback at a Tab
        return []
    ids = [f"{name}.{stage}" for name, config in env.components.items() for stage in config.definition.stages]
    return [CompletionItem(stage_id) for stage_id in ids if stage_id.startswith(incomplete)]


def _complete_logs(ctx: click.Context, param: click.Parameter, incomplete: str) -> list[CompletionItem]:
    found = _env_file(ctx)
    if found is None or not isinstance(found[1].get("name"), str):
        return []
    folder = paths.EnvPaths(found[0], found[1]["name"]).logs
    names = [logs_mod.name_of(path) for path in logs_mod.available(folder)]
    return [CompletionItem(name) for name in names if name.startswith(incomplete)]


ENV_OPTION = click.option(
    "-e",
    "--env",
    "env_name",
    required=True,
    metavar="ENV",
    help="Environment: a name in envs/ or a path to a YAML file",
    shell_complete=_complete_env,
)
COMPONENTS_ARGUMENT = click.argument("components", nargs=-1, shell_complete=_complete_components)


REPORT = operations.Reporter(console, err, click.confirm)


def _load(env_name: str, check: bool = True, shared: bool = True, **kwargs) -> Environment:
    return operations.load(REPORT, env_name, check=check, shared=shared, **kwargs)


_require_trust = operations.require_trust
_secrets_used_by_terraform = operations.secrets_used_by_terraform


def _in_worker(fn: Callable[[], bool]) -> bool:
    """Runs fn in a thread so Ctrl-C in the main thread can stop child processes cleanly."""
    result: dict[str, object] = {}

    def target() -> None:
        try:
            result["value"] = fn()
        except BaseException as exc:
            result["error"] = exc

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    try:
        while thread.is_alive():
            thread.join(timeout=0.5)
    except KeyboardInterrupt:
        err.print("[yellow]Interrupted: stopping (tofu is given time to save state)…[/yellow]")
        proc.cancel_all()
        thread.join()
        raise
    if "error" in result:
        raise result["error"]  # type: ignore[misc]
    return bool(result.get("value"))


def _preflight(env: Environment, secrets: set[str] | None = None, remote: bool = False, only: set[str] | None = None) -> None:
    operations.preflight(REPORT, env, secrets, remote, only)


@click.group(context_settings={"help_option_names": ["-h", "--help"]})
@click.version_option(__version__, prog_name="suse-demo")
def cli() -> None:
    """Deploys demo environments described by one YAML file each (envs/<name>.yaml)."""


@cli.command()
@ENV_OPTION
@click.option("--offline", is_flag=True, help="Skip the checks that call AWS")
@click.option("--principal", metavar="ARN", help="Check this IAM user's or role's permissions instead of your own")
def validate(env_name: str, offline: bool, principal: str | None) -> None:
    """Check the environment file, references, graph, local setup and AWS."""
    if not operations.validate(REPORT, env_name, offline, principal):
        sys.exit(1)


@cli.command(name="plan")
@ENV_OPTION
@COMPONENTS_ARGUMENT
@click.option("--graph", "graph_only", is_flag=True, help="Only show which stages wait for which; touches nothing")
@click.option("--costs", "costs_only", is_flag=True, help="Print only the cost estimate; tofu's output goes to the logs")
@click.option("--json", "as_json", is_flag=True, help="Print only the cost estimate, as JSON")
@click.option("--parallel", default=4, show_default=True, type=click.IntRange(min=1), help="Stages planned at once")
def plan_cmd(env_name: str, components: tuple[str, ...], graph_only: bool, costs_only: bool, as_json: bool, parallel: int) -> None:
    """tofu plan every terraform stage, and estimate what the result costs to run.

    Stages after one that is not deployed yet are planned against its planned
    outputs, so a new environment is planned, and priced, whole."""
    env = _load(env_name, shared=not graph_only)
    if graph_only:
        show_graph(graph.build(env, graph.with_dependencies(env, list(components) or list(env.enabled()))), console.print)
        return
    _require_trust(env, env_name, graph.with_dependencies(env, list(components)) if components else None)
    _preflight(env, _secrets_used_by_terraform(env))
    quiet = as_json or costs_only
    holder: dict = {}
    # Quietly, tofu's output goes only to the logs, and a spinner on stderr
    # says which stage is being planned: a first plan of a big environment
    # takes a minute or more, mostly tofu init.
    reporter = operations.Reporter(Console(file=io.StringIO()), err, click.confirm) if quiet else REPORT
    with err.status("Planning…") if quiet else contextlib.nullcontext() as status:

        def on_progress(running: list[str], finished: int, total: int) -> None:
            if status is not None and running:
                status.update(f"Planning {', '.join(running)} ({finished} of {total} done)…")

        def work() -> bool:
            holder["report"] = operations.plan_costs(
                reporter, env, list(components), echo=not quiet, parallel=parallel, on_progress=on_progress
            )
            return holder["report"].ok

        ok = _in_worker(work)
    report: operations.CostReport = holder["report"]
    if as_json:
        click.echo(json.dumps(report.to_dict(), indent=2))
    else:
        console.print()
        console.print(operations.estimate_view(report.to_dict()), highlight=False)
    if not ok:
        sys.exit(1)


@cli.command()
@ENV_OPTION
@COMPONENTS_ARGUMENT
@click.option("--until", metavar="COMPONENT.STAGE", help="Stop after this stage (and what it needs)", shell_complete=_complete_stages)
@click.option("--parallel", default=4, show_default=True, type=click.IntRange(min=1), help="Stages run at once")
@click.option("-v", "--verbose", is_flag=True, help="Stream tofu and ansible output")
@click.option("--skip-checks", is_flag=True, help="Skip the AWS checks validate runs (key pair, quotas, images, state bucket)")
def up(env_name: str, components: tuple[str, ...], until: str | None, parallel: int, verbose: bool, skip_checks: bool) -> None:
    """Bring the environment (or COMPONENTS and what they need) up, resuming where it stopped."""
    try:
        ok, env = operations.up(REPORT, env_name, list(components), until, parallel, verbose, skip_checks)
    except KeyboardInterrupt:
        console.print("[yellow]Stopped. Run the same command again to resume.[/yellow]")
        sys.exit(130)
    if not ok:
        console.print("[red]Failed.[/red] Fix the problem and run the same command again to resume.")
        sys.exit(1)
    console.print(f"[green]{env.name} is up.[/green] 'suse-demo outputs -e {env_name}' shows URLs and credentials.")


@cli.command()
@ENV_OPTION
@COMPONENTS_ARGUMENT
@click.option("--cascade", is_flag=True, help="Also take down components that depend on COMPONENTS")
@click.option("-y", "--yes", is_flag=True, help="Do not ask for confirmation")
@click.option("-v", "--verbose", is_flag=True, help="Stream tofu and ansible output")
def down(env_name: str, components: tuple[str, ...], cascade: bool, yes: bool, verbose: bool) -> None:
    """Destroy the environment, or COMPONENTS, in reverse dependency order."""
    try:
        result = operations.down(REPORT, env_name, list(components), cascade, yes, verbose, run=_in_worker)
    except KeyboardInterrupt:
        sys.exit(130)
    if result is None:
        sys.exit(1)
    ok, names, env = result
    if not ok:
        sys.exit(1)
    console.print(f"[green]Down: {', '.join(names)}.[/green] 'suse-demo sweep -e {env_name}' lists anything still tagged for {env.name}.")


@cli.command()
@ENV_OPTION
def status(env_name: str) -> None:
    """Show each stage's progress."""
    env = _load(env_name, check=False)
    with Session(env, console) as session:
        session.load_status()
        record = ttl_mod.Record.from_dict(session.store.load_ttl())
    if line := operations.ttl_summary(env, record):
        style = "red" if record is not None and record.expired() else "dim"
        console.print(f"[{style}]{escape(line)}[/{style}]", highlight=False)
    table = Table(box=None, pad_edge=False)
    for column in ("stage", "state", "finished", "took", "note"):
        table.add_column(column)
    for row in operations.stage_rows(env, session.status):
        style = operations.STATE_STYLES.get(row.state, "dim")
        table.add_row(row.stage, f"[{style}]{row.state}[/]", row.finished, row.took, escape(row.note))
    console.print(table)


HOST_HEADERS = {"host": "Host", "group": "Group", "public_ip": "Public IP", "private_ip": "Private IP", "fqdn": "FQDN", "user": "User"}


def _show_value(value: str) -> None:
    console.print(value, highlight=False, markup=False)


def _print_component(name: str, data: dict) -> None:
    console.rule(f"[bold]{name}")
    for label, value in data["show"].items():
        if "\n" in value:
            console.print(f"[bold]{escape(label)}:[/bold]")
            _show_value(value)
        else:
            console.print(f"[bold]{escape(label)}:[/bold] {escape(value)}", highlight=False)
    if data["hosts"]:
        columns = [c for c in hosts_mod.COLUMNS if any(row.get(c) for row in data["hosts"])]
        table = Table(box=None, pad_edge=False, header_style="bold")
        for column in columns:
            table.add_column(HOST_HEADERS[column], overflow="fold")
        for row in data["hosts"]:
            table.add_row(*[escape(str(row.get(c) or "")) for c in columns])
        console.print()
        console.print(table)
    for stage, values in data["outputs"].items():
        console.print()
        console.print(f"[bold cyan]{name}.{stage}[/bold cyan]")
        for key, value in values.items():
            if isinstance(value, (dict, list)) or (isinstance(value, str) and "\n" in value):
                text = value if isinstance(value, str) else yaml.safe_dump(value, sort_keys=False, default_flow_style=False)
                console.print(f"  [bold]{escape(key)}:[/bold]")
                _show_value("\n".join("    " + line for line in text.rstrip().splitlines()))
            else:
                console.print(f"  [bold]{escape(key)}:[/bold] {escape(str(value))}", highlight=False)


@cli.command()
@ENV_OPTION
@COMPONENTS_ARGUMENT
@click.option("--all", "show_all", is_flag=True, help="Also every stage output (sensitive ones are hidden)")
@click.option("--json", "as_json", is_flag=True, help="Print everything as JSON, for scripts (implies --all)")
def outputs(env_name: str, components: tuple[str, ...], show_all: bool, as_json: bool) -> None:
    """Show URLs, credentials and hosts of what is deployed, for COMPONENTS or all."""
    env = _load(env_name)
    unknown = [c for c in components if c not in env.components]
    if unknown:
        raise DemoError(f"{', '.join(unknown)} not in {env.file}")
    names = [n for n in graph.with_dependencies(env, list(env.enabled())) if not components or n in components]
    collected = {}
    with Session(env, console) as session:
        session.load_status()
        for name in names:
            data = operations.component_outputs(session, name, show_all or as_json)
            if data["show"] or data["hosts"] or data["outputs"]:
                collected[name] = data
    if as_json:
        click.echo(json.dumps(collected, indent=2, default=str))
        return
    if not collected:
        console.print("Nothing deployed yet.")
        return
    for name, data in collected.items():
        _print_component(name, data)


@cli.command()
@click.option(
    "-e",
    "--env",
    "env_name",
    metavar="ENV",
    help="Environment: a name in envs/ or a path to a YAML file. Without it, every file in envs/",
    shell_complete=_complete_env,
)
@click.option("--orphans", is_flag=True, help="List what is tagged for an environment no file in envs/ names")
@click.option("--region", "regions", multiple=True, metavar="REGION", help="With --orphans: also look in this region (repeatable)")
@click.option("--delete", is_flag=True, help="Delete what is found (asks first); needs -e or --orphans")
@click.option("-y", "--yes", is_flag=True, help="With -e and --delete: do not ask for confirmation")
def sweep(env_name: str | None, orphans: bool, regions: tuple[str, ...], delete: bool, yes: bool) -> None:
    """List AWS resources still tagged demo:env=<name>; --delete removes them.

    Without -e, lists what is left for every environment file in envs/.
    --orphans finds what is left for environments with no file any more."""
    if regions and not orphans:
        raise click.UsageError("--region goes with --orphans; an environment's region comes from its file.")
    if orphans:
        if env_name:
            raise click.UsageError("--orphans looks for environments without a file, so it takes no -e.")
        if yes:
            raise click.UsageError("--orphans --delete asks about each environment; -y is not taken, since no file says whose it is.")
        if not operations.sweep_orphans(REPORT, Path("envs"), list(regions), delete=delete):
            sys.exit(1)
        return
    if env_name is None:
        if delete:
            raise click.UsageError("--delete needs -e ENV (or --orphans): sweep deletes one environment's resources at a time.")
        if not operations.sweep_all(REPORT, Path("envs")):
            sys.exit(1)
        return
    result = operations.sweep(
        REPORT, env_name, delete=delete, yes=yes, hint=f"'suse-demo sweep -e {env_name} --delete' deletes them, after asking."
    )
    if result in ("declined", "none deletable", "partly"):
        sys.exit(1)


@cli.command(name="migrate-state")
@ENV_OPTION
@click.option("--to", "kind", required=True, type=click.Choice(backend_mod.SUPPORTED), help="Backend to move the state to")
@click.option("--config", "pairs", multiple=True, metavar="KEY=VALUE", help="Target backend setting, e.g. bucket=NAME (repeatable)")
@click.option("-y", "--yes", is_flag=True, help="Do not ask for confirmation")
def migrate_state(env_name: str, kind: str, pairs: tuple[str, ...], yes: bool) -> None:
    """Move the environment's state to another backend, and update its file."""
    env = _load(env_name, check=False)
    target = migrate.target_state(kind, pairs)
    with Session(env, console) as session:
        session.load_status()
        migration = migrate.Migration(session, target, lambda line: console.print(line, highlight=False))
        session.store.acquire("migrate-state")
        try:
            stages = migration.plan()
            names = ", ".join(f"{c.name}.{s.name}" for c, s in stages) or "none"
            console.print(f"State in {escape(migrate.describe(env.state))}: {names}", highlight=False)
            if not yes and not click.confirm(
                f"Copy it to {migrate.describe(target)} and point {env.file.name} there? The old state is kept as a backup."
            ):
                sys.exit(1)
            counted: dict[str, int] = {}
            _in_worker(lambda: bool(counted.setdefault("moved", migration.run())) or True)
            moved = counted["moved"]
        finally:
            session.store.release()
    if migrate.rewrite_state_block(env.file, target):
        console.print(
            f"[green]Moved {moved} stage{'s' if moved != 1 else ''}; {escape(str(env.file))} now uses {escape(migrate.describe(target))}.[/green]"
        )
    else:
        console.print(
            f"[yellow]Moved {moved} stage(s), but could not update {escape(str(env.file))} safely. Set its state block to:[/yellow]"
        )
        console.print(yaml.safe_dump({"state": target}, sort_keys=False), highlight=False, markup=False)
    console.print(
        f"[dim]The old state is still in {escape(migrate.describe(env.state))}; remove it once the new one checks out ('suse-demo status', 'suse-demo plan').[/dim]"
    )


def _approve(configs: list, yes: bool) -> list[str]:
    """Shows each component and asks before trusting it. Returns the names approved."""
    approved = []
    for config in configs:
        for line in trust.summary(config):
            console.print(escape(line), highlight=False)
        if yes or click.confirm(f"Trust {config.name} to run on this machine?", default=False):
            trust.approve(config)
            approved.append(config.name)
        console.print()
    return approved


@cli.command(name="trust")
@ENV_OPTION
@COMPONENTS_ARGUMENT
@click.option("-y", "--yes", is_flag=True, help="Approve without asking")
def trust_cmd(env_name: str, components: tuple[str, ...], yes: bool) -> None:
    """Approve the environment's external components (or COMPONENTS) to run here."""
    env = _load(env_name, check=False)
    unknown = [c for c in components if c not in env.components]
    if unknown:
        raise DemoError(f"{', '.join(unknown)} not in {env.file}")
    waiting = trust.untrusted(env, list(components) or None)
    if not waiting:
        console.print("[green]Every external component is trusted.[/green]" if not components else "[green]Already trusted.[/green]")
        return
    console.print(
        f"[bold]{len(waiting)} external component{'s' if len(waiting) != 1 else ''} to review.[/bold] Each runs code on this machine; read its files before approving.\n"
    )
    approved = _approve(waiting, yes)
    left = len(waiting) - len(approved)
    console.print(f"Trusted {len(approved)}." + (f" [yellow]{left} still not trusted.[/yellow]" if left else ""))
    if left:
        sys.exit(1)


@cli.command()
@ENV_OPTION
@COMPONENTS_ARGUMENT
@click.option("-y", "--yes", is_flag=True, help="Trust the new versions without asking")
def update(env_name: str, components: tuple[str, ...], yes: bool) -> None:
    """Fetch git and archive sources afresh (all, or COMPONENTS) and record what they resolve to."""
    before = _load(env_name, check=False)
    fetched = [n for n, c in before.components.items() if c.source.spec.kind in ("git", "archive")]
    unknown = [c for c in components if c not in before.components]
    if unknown:
        raise DemoError(f"{', '.join(unknown)} not in {before.file}")
    chosen = [n for n in (components or fetched) if n in fetched]
    if not chosen:
        console.print("Nothing to update: no git or archive sources" + (f" among {', '.join(components)}." if components else "."))
        return
    after = _load(env_name, check=False, refresh=set(chosen))
    if after.lock is not None and after.lock.unshared:
        store = backend_mod.Backend(after).store()
        store.acquire("update")
        try:
            after.lock.save()
        finally:
            store.release()
    changed = []
    for name in chosen:
        old, new = before.components[name], after.components[name]
        was = f"{old.definition.version} ({old.source.revision[:12]})"
        now = f"{new.definition.version} ({new.source.revision[:12]})"
        if old.source.revision == new.source.revision:
            console.print(f"  {name}: {now}, unchanged", highlight=False)
        else:
            console.print(f"  {name}: {was} → {now}", highlight=False)
            changed.append(name)
    if not changed:
        return
    where = after.lock.shared.where if after.lock and after.lock.shared else sources_mod.lock_path(after.paths.root)
    console.print(f"Recorded in {escape(str(where))}. The next 'suse-demo up' re-runs the stages whose code changed.")
    deployed = [n for n in changed if after.lock and n in after.lock.deployed]
    if deployed:
        console.print(f"[dim]Until then 'suse-demo down' keeps using the code that deployed {', '.join(deployed)}.[/dim]")
    waiting = trust.untrusted(after, changed)
    if waiting:
        console.print()
        approved = _approve(waiting, yes)
        if len(approved) < len(waiting):
            console.print(
                f"[yellow]Not trusted yet: {', '.join(c.name for c in waiting if c.name not in approved)}. 'suse-demo trust -e {env_name}' when ready.[/yellow]"
            )


@cli.group()
def component() -> None:
    """Work on components themselves."""


TRAIL_DAYS = 90  # how far back CloudTrail's event history goes
_MARKER = re.compile(r"^===== (\S+) (?:up|down|teardown) ")


def _since(text: str | None, env: Environment) -> datetime:
    """--since as 6h, 2d, 90m or an ISO time; by default the first stage run in
    the environment's logs that CloudTrail still has."""
    now = datetime.now(UTC)
    floor = now - timedelta(days=TRAIL_DAYS)
    if text:
        if found := re.fullmatch(r"(\d+)([mhd])", text.strip()):
            amount, unit = int(found[1]), found[2]
            unit_name = {"m": "minutes", "h": "hours", "d": "days"}[unit]
            start = now - timedelta(**{unit_name: amount})
        else:
            try:
                start = datetime.fromisoformat(text)
            except ValueError:
                raise DemoError(f"--since {text!r}: give 90m, 6h, 2d or an ISO time such as 2026-12-08T11:00") from None
            if start.tzinfo is None:
                start = start.astimezone()
        return max(start, floor)
    starts = []
    for log in env.paths.logs.glob("*.log"):
        for line in log.read_text(errors="replace").splitlines():
            if found := _MARKER.match(line):
                try:
                    starts.append(datetime.strptime(found[1], "%Y-%m-%dT%H:%M:%S%z"))
                except ValueError:
                    pass
    starts = [t for t in starts if t >= floor]
    if not starts:
        raise DemoError(f"no stage has run for {env.name} in the last {TRAIL_DAYS} days ({env.paths.logs}); give --since")
    return min(starts) - timedelta(minutes=1)


def _yaml_actions(actions: list[str], indent: str = "    ") -> list[str]:
    by_service: dict[str, list[str]] = {}
    for action in sorted(actions):
        service, _, name = action.partition(":")
        by_service.setdefault(service, []).append(name)
    return [f"{indent}{service}: [{', '.join(names)}]" for service, names in by_service.items()]


@component.command(name="check-permissions")
@ENV_OPTION
@COMPONENTS_ARGUMENT
@click.option("--since", metavar="WHEN", help="Start of the period: 90m, 6h, 2d or an ISO time (default: the first run in the logs)")
@click.option("--user", metavar="NAME", help="Whose calls to read: an IAM user name or a role session name (default: yours)")
def check_permissions(env_name: str, components: tuple[str, ...], since: str | None, user: str | None) -> None:
    """Compare the AWS calls the environment's stages made, from CloudTrail,
    with the actions each component lists under permissions:.

    Deploy and tear down with this version of suse-demo first: it tags each stage's
    calls so they can be told apart. Reads CloudTrail's event history (the last
    90 days) in the environment's region and us-east-1, where IAM and Route 53
    are recorded. Exits 1 when a component made a call it does not list."""
    env = _load(env_name, check=False, shared=False)
    unknown = [c for c in components if c not in env.components]
    if unknown:
        raise DemoError(f"{', '.join(unknown)} not in {env.file}")
    who = aws.identity(env)["Arn"]
    user = user or who.rsplit("/", 1)[-1]
    start, end = _since(since, env), datetime.now(UTC)
    regions = list(dict.fromkeys([env.region, "us-east-1"]))
    console.print(
        f"Reading CloudTrail in {' and '.join(regions)} for calls by {escape(user)} since {start.astimezone():%Y-%m-%d %H:%M}…",
        highlight=False,
    )
    events: list[dict] = []
    with console.status("") as spinner:
        for region in regions:
            for event in aws.trail_events(env, user, start, end, region, lambda n, r=region: spinner.update(f"{r}: {n} events")):
                events.append(event)
    found, ours = permissions_mod.usage(events, env)
    console.print(f"{len(events)} events, {ours} from {env.name}'s stages and the tool.", highlight=False)
    if not found:
        console.print(
            f"[yellow]No tagged calls from {env.name}.[/yellow] Stages tag their calls from this version of suse-demo on; "
            "run up (and down) with it, wait a few minutes for CloudTrail, and try again."
        )
        sys.exit(1)

    chosen = list(components) or [n for n in env.components if n in found or env.components[n].definition.permissions]
    missing_any = False
    for owner in [n for n in chosen if n in found] + (["the tool"] if "the tool" in found and not components else []):
        seen = found[owner]
        listed = permissions_mod.declared(env, owner)
        missing = sorted(a for a in seen.calls if a not in listed)
        unused = sorted(a for a in listed if a not in seen.calls)
        stages = f" ({', '.join(sorted(seen.stages))})" if seen.stages else ""
        console.print(
            f"\n[bold]{escape(owner)}[/bold]{escape(stages)}: {len(seen.calls)} actions in {sum(seen.calls.values())} calls",
            highlight=False,
        )
        if missing:
            missing_any = True
            for action in missing:
                refused = f", {seen.denied[action]} refused" if seen.denied[action] else ""
                console.print(
                    f"  [red]✖[/red] not listed: {action} ({seen.calls[action]} call{'s' if seen.calls[action] != 1 else ''}{refused})",
                    highlight=False,
                )
            if owner != "the tool":
                where = env.components[owner].definition.path / "component.yaml"
                console.print(f"  Add under permissions: in {escape(str(where))}:", highlight=False)
                for line in _yaml_actions(missing):
                    console.print(line, highlight=False, markup=False)
        else:
            console.print("  [green]✔[/green] every call it made is listed", highlight=False)
        if unused and owner != "the tool":
            console.print(f"  [dim]listed but not called in this period ({len(unused)}): {', '.join(unused)}[/dim]", highlight=False)
    silent = [n for n in chosen if n not in found and env.components[n].definition.permissions]
    if silent:
        console.print(f"\n[dim]No calls seen from {', '.join(silent)} in this period.[/dim]", highlight=False)
    if missing_any:
        sys.exit(1)


@component.command(name="schema")
@click.option(
    "-o", "--out", "out_file", type=click.Path(dir_okay=False, path_type=Path), help="Write it to this file instead of printing it"
)
def component_schema(out_file: Path | None) -> None:
    """Print the JSON Schema for component.yaml, for editors and other tools.

    It checks one file's shape; 'suse-demo component validate' also checks what
    needs the folder (stages after: names, module and playbook paths)."""
    text = json.dumps(schema_mod.COMPONENT_SCHEMA, indent=2) + "\n"
    if out_file:
        out_file.write_text(text)
        console.print(f"Wrote {escape(str(out_file))}", highlight=False)
    else:
        click.echo(text, nl=False)


@component.command(name="validate")
@click.argument("folder", type=click.Path(exists=True, file_okay=False, path_type=Path))
def component_validate(folder: Path) -> None:
    """Check a component folder the way an environment would load it: the
    schema, stage references, module, playbook and script paths, and
    requirements.yml. Needs no environment file and touches nothing."""
    file = folder / "component.yaml"
    if not file.is_file():
        raise DemoError(f"{folder} has no component.yaml")
    raw = yaml.safe_load(file.read_text()) or {}
    definition = load_component(str(raw.get("name", "")), folder.resolve())
    if missing := suggestion_problems(definition):
        raise ValidationError(missing)
    kinds = sorted({s.kind for s in definition.stages.values()})

    def count(n: int, word: str) -> str:
        return f"{n} {word}{'' if n == 1 else 's'}"

    console.print(
        f"[green]✔[/green] {escape(definition.name)} {escape(definition.version)}: "
        f"{count(len(definition.stages), 'stage')} ({', '.join(kinds)}), {count(len(definition.inputs), 'input')}, "
        f"{count(len(definition.secrets), 'secret')}, {count(len(definition.permissions), 'AWS action')}",
        highlight=False,
    )
    for stage in definition.stages.values():
        if stage.kind != "ansible":
            continue
        playbook = definition.path / stage.spec["playbook"]
        try:
            playbook_deps.uses(playbook)
        except playbook_deps.Unresolved as exc:
            console.print(
                f"[yellow]![/yellow] {escape(stage.name)}: {escape(str(exc))}. Its resume hash covers all of "
                f"{escape(playbook.parent.name)}/, so editing anything there re-runs it",
                highlight=False,
            )


@component.command()
@click.argument("folder", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.option(
    "-o",
    "--out",
    "out_dir",
    default=".",
    show_default=True,
    type=click.Path(file_okay=False, path_type=Path),
    help="Where to write the archive",
)
def pack(folder: Path, out_dir: Path) -> None:
    """Pack a component folder into <name>-<version>.tar.gz, the same bytes every time."""
    file = folder / "component.yaml"
    if not file.is_file():
        raise DemoError(f"{folder} has no component.yaml")
    raw = yaml.safe_load(file.read_text()) or {}
    load_component(str(raw.get("name", "")), folder.resolve())  # refuses a component the tool could not load
    target, digest, name, version = sources_mod.pack(folder.resolve(), out_dir)
    console.print(f"[green]Packed {name} {version}[/green] → {escape(str(target))}", highlight=False)
    console.print(f"sha256 {digest}\n\nIn an environment file:\n", highlight=False)
    console.print(
        f'  {name}:\n    source: https://<where you publish it>/{target.name}\n    sha256: "{digest}"', highlight=False, markup=False
    )
    console.print(f"\nor, from this machine:\n\n  {name}:\n    source: file:{target.resolve()}", highlight=False, markup=False)


@cli.command(name="list")
@click.option("--dir", "folder", default="envs", show_default=True, type=click.Path(path_type=Path))
def list_cmd(folder: Path) -> None:
    """List environments in envs/ with their progress."""
    rows = operations.env_rows(folder, console)
    if not rows:
        console.print(f"No environment files in {folder}/.")
        return
    locks = any(row.lock is not None for row in rows)
    ttls = any(row.ttl is not None or row.ttl_setting for row in rows)
    priced = any(row.estimate is not None for row in rows)
    table = Table(box=None, pad_edge=False)
    columns = ("env", "file", "region", "components", "status", "updated")
    for column in columns + (("ttl",) if ttls else ()) + (("est. cost",) if priced else ()) + (("lock",) if locks else ()):
        table.add_column(column)
    for row in rows:
        cells = [row.name, str(row.file), row.region, row.components, operations.status_text(row), row.updated]
        table.add_row(
            *cells,
            *([operations.ttl_text(row)] if ttls else []),
            *([operations.cost_text(row)] if priced else []),
            *([operations.lock_text(row)] if locks else []),
        )
    console.print(table)
    if any(row.estimate and row.estimate.get("stale") for row in rows):
        console.print(f"[dim]{escape(operations.STALE_NOTE)}[/dim]", highlight=False)
    if any(row.estimate and row.not_deployed for row in rows):
        console.print(f"[dim]{escape(operations.UNDEPLOYED_NOTE)}[/dim]", highlight=False)
    for row in rows:
        if advice := operations.lock_advice(row.lock, row.lock_alive, row.run_died):
            console.print(f"[yellow]{escape(row.name)}:[/yellow] {escape(advice)}", highlight=False)


@cli.group()
def ttl() -> None:
    """How long environments live: see, extend or clear a TTL; take down expired ones.

    An environment file's ttl: (such as 8h or 2d) is applied by its first up.
    After that, changing the file does not change the expiry: these commands
    do."""


@ttl.command(name="show")
@click.option("-e", "--env", "env_name", metavar="ENV", help="One environment; every one in --dir without it", shell_complete=_complete_env)
@click.option("--dir", "folder", default="envs", show_default=True, type=click.Path(path_type=Path))
def ttl_show(env_name: str | None, folder: Path) -> None:
    """Show when environments expire, and who tears them down."""
    rows = operations.ttl_rows(folder, env_name)
    if env_name:
        row = rows[0]
        style = operations.ttl_style(row.env, row.record)
        line = escape(operations.ttl_summary(row.env, row.record) or f"{row.env.name} has no TTL.")
        console.print(f"[{style}]{line}[/{style}]" if style != "dim" else line, highlight=False)
        if row.record is not None:
            console.print(
                f"[dim]Set from ttl: {escape(row.record.after)} (teardown: {row.record.teardown}) on {ttl_mod.when(row.record.applied)}.[/dim]",
                highlight=False,
            )
            if row.record.torn_down and (log := row.record.last_run.get("log")):
                console.print(f"[dim]The teardown's log: {escape(log)}[/dim]", highlight=False)
        return
    if not rows:
        console.print(f"No environment files in {folder}/.")
        return
    table = Table(box=None, pad_edge=False)
    for column in ("env", "ttl", "expires", "left", "teardown"):
        table.add_column(column)
    for row in rows:
        if row.env is None:
            table.add_row(row.file.name, "", Text(row.error or "", style="red"), "", "")
            continue
        record = row.record
        if record is None:
            setting = row.env.ttl
            table.add_row(
                row.env.name,
                setting.after if setting else "",
                "from the next up" if setting else "",
                "",
                setting.teardown if setting else "",
            )
            continue
        if not record.active:
            expires = Text("cleared", style="dim")
        elif record.torn_down:
            expires = Text("torn down", style="yellow")
        else:
            style = operations.ttl_style(row.env, record)
            expires = Text(ttl_mod.when(record.expires), style="" if style == "dim" else style)
        left = record.short() if record.pending and not record.expired() else ""
        table.add_row(row.env.name, record.after, expires, left, record.teardown)
    console.print(table)
    for row in rows:
        if row.record is not None and row.record.torn_down:
            note = ttl_mod.leftovers_note(row.env.name)
            console.print(f"[yellow]{escape(row.env.name)}:[/yellow] {escape(note[0].upper() + note[1:])}.", highlight=False)
        elif row.record is not None and (last := row.record.last_run_text()):
            console.print(f"[red]{escape(row.env.name)}:[/red] {escape(last[0].upper() + last[1:])}.", highlight=False)


@ttl.command(name="extend")
@ENV_OPTION
@click.argument("duration")
def ttl_extend(env_name: str, duration: str) -> None:
    """Move the expiry later by DURATION (30m, 4h, 2d), from now if it has passed."""
    env, record = operations.ttl_extend(REPORT, env_name, duration)
    console.print(f"{env.name} now {escape(record.describe())}.", highlight=False)


@ttl.command(name="clear")
@ENV_OPTION
def ttl_clear(env_name: str) -> None:
    """Remove the expiry: the environment runs until it is taken down."""
    env, record = operations.ttl_clear(REPORT, env_name)
    if record is None:
        console.print(f"{env.name} has no TTL.")
        return
    console.print(f"{env.name} no longer expires. The file's ttl: is not applied again while it stays in the file.")


@ttl.command(name="ping")
@ENV_OPTION
def ttl_ping(env_name: str) -> None:
    """Send a test to the environment's webhook (ttl.notify), as the warning goes."""
    host = operations.ttl_ping(REPORT, env_name)
    console.print(
        f"[green]✔[/green] Sent a test to the webhook at {escape(host)}; it should arrive within a minute. If it does not, "
        "EventBridge's FailedInvocations metric for the rule says the webhook refused it.",
        highlight=False,
    )


@ttl.command(name="down")
@click.option("-e", "--env", "env_name", metavar="ENV", help="Only this environment, if it has expired", shell_complete=_complete_env)
@click.option("--dir", "folder", default="envs", show_default=True, type=click.Path(path_type=Path))
@click.option("-y", "--yes", is_flag=True, help="Do not ask before destroying each one")
@click.option("-v", "--verbose", is_flag=True, help="Stream tofu and ansible output")
def ttl_down(env_name: str | None, folder: Path, yes: bool, verbose: bool) -> None:
    """Take down every environment whose TTL has run out (or ENV, if it has)."""
    try:
        outcomes = operations.ttl_down(REPORT, folder, env_name, yes, verbose, run=_in_worker)
    except KeyboardInterrupt:
        sys.exit(130)
    if not outcomes:
        what = f"{env_name} has no TTL that has run out" if env_name else f"no environment in {folder}/ has expired"
        console.print(f"Nothing to do: {what}.")
        return
    for name, outcome in outcomes.items():
        style = {"destroyed": "green", "failed": "red"}.get(outcome, "yellow")
        console.print(f"[{style}]{escape(name)}: {outcome}[/{style}]", highlight=False)
    if "failed" in outcomes.values():
        sys.exit(1)


# Internal: what a teardown in AWS runs ("Lifetimes" in docs/DESIGN.md). Hidden from --help.


@ttl.command(name="snapshot", hidden=True)
@ENV_OPTION
@click.option("-o", "--out", "dest", required=True, type=click.Path(path_type=Path), help="An empty or new folder")
def ttl_snapshot(env_name: str, dest: Path) -> None:
    """Write what a teardown away from here would run, and print its manifest."""
    click.echo(json.dumps(operations.ttl_snapshot(REPORT, env_name, dest), indent=2, sort_keys=True))


@ttl.command(name="teardown", hidden=True)
@click.option("--snapshot", "folder", required=True, type=click.Path(path_type=Path, file_okay=False, exists=True))
@click.option(
    "--manifest",
    envvar="SUSE_DEMO_TTL_MANIFEST",
    required=True,
    help="The approved hashes, as JSON {file: sha256}, or @FILE holding them",
)
@click.option("--lock-wait", default="30m", show_default=True, help="How long to wait while another run holds the lock")
@click.option("-v", "--verbose", is_flag=True, help="Stream tofu output")
def ttl_teardown(folder: Path, manifest: str, lock_wait: str, verbose: bool) -> None:
    """Tear an expired environment down from a snapshot, checking it first."""
    from .model import parse_duration

    try:
        text = Path(manifest[1:]).read_text() if manifest.startswith("@") else manifest
        hashes = json.loads(text)
        wait = parse_duration(lock_wait)
    except (OSError, ValueError) as exc:
        raise DemoError(f"--manifest or --lock-wait: {exc}") from None
    outcome = operations.ttl_teardown(REPORT, folder, hashes, wait=wait, run=_in_worker)
    console.print(f"Teardown: {outcome}.")
    if outcome in ("refused", "failed", "gave up"):
        sys.exit(1)


MANAGED_POLICY_LIMIT = 6144  # characters, not counting whitespace


@cli.command(name="permissions")
@ENV_OPTION
@COMPONENTS_ARGUMENT
@click.option("--policy", "as_policy", is_flag=True, help="Print an IAM policy that grants them, as JSON")
def permissions_cmd(env_name: str, components: tuple[str, ...], as_policy: bool) -> None:
    """List the AWS actions the environment (or COMPONENTS and what they need) calls.

    With --policy, print an identity policy granting them, for a role that
    deploys this environment: regional actions in its region only, IAM and
    Route 53 anywhere, and the state bucket's actions on the bucket and the
    environment's prefix in it. Needs no AWS access."""
    env = _load(env_name, shared=False)
    unknown = [c for c in components if c not in env.components]
    if unknown:
        raise DemoError(f"{', '.join(unknown)} not in {env.file}")
    names = graph.with_dependencies(env, list(components)) if components else list(env.enabled())
    # This machine's copy of the TTL record, since this needs no AWS access.
    record = backend_mod.cached_ttl(env.paths.ttl)
    needs = permissions_mod.needed(
        env,
        set(names),
        for_policy=as_policy,
        ttl=permissions_mod.ttl_in_aws(env, record),
        webhook=permissions_mod.webhook_in_aws(env, record),
    )
    if as_policy:
        document = permissions_mod.policy(env, needs)
        click.echo(json.dumps(document, indent=2))
        size = len(json.dumps(document, separators=(",", ":")))
        err.print(
            f"[dim]{len(needs.owners)} actions for {', '.join(names)}; {size} of the {MANAGED_POLICY_LIMIT} characters "
            "a managed policy may hold.[/dim]",
            highlight=False,
        )
        if size > MANAGED_POLICY_LIMIT:
            err.print(
                "[yellow]Too long for one managed policy: make one per component "
                f"('suse-demo permissions -e {env_name} COMPONENT --policy') and attach them all.[/yellow]",
                highlight=False,
            )
        return
    for owner, actions in needs.by_owner().items():
        console.print(f"[bold]{escape(owner)}[/bold] ({len(actions)})", highlight=False)
        by_service: dict[str, list[str]] = {}
        for action in actions:
            service, _, name = action.partition(":")
            by_service.setdefault(service, []).append(name)
        for service, names_ in by_service.items():
            console.print(f"  {service}: {', '.join(names_)}", highlight=False)
    console.print(
        f"[dim]{len(needs.owners)} actions. 'suse-demo validate' checks that you may run them; '--policy' writes them as an IAM policy.[/dim]"
    )


@cli.command()
@ENV_OPTION
def unlock(env_name: str) -> None:
    """Release a lock left by a run that died."""
    env = _load(env_name, check=False, shared=False)
    if operations.unlock(REPORT, env_name):
        console.print(f"Released the lock on {env.name}.")
    else:
        console.print(f"{env.name} was not locked.")


@cli.command()
@ENV_OPTION
@click.argument("host", required=False)
@click.argument("command", nargs=-1)
@click.option("-l", "--user", help="Log in as this user rather than the one the host lists")
@click.option("--print", "print_only", is_flag=True, help="Print the ssh command rather than running it")
def ssh(env_name: str, host: str | None, command: tuple[str, ...], user: str | None, print_only: bool) -> None:
    """Log in to HOST over SSH, or run COMMAND there (after --); list the hosts without HOST.

    HOST is a name from 'suse-demo outputs', its FQDN, or the start of a name.
    The key is aws.private_key. A host with only a private IP is reached
    through a host of the same component that has a public one."""
    if host is None:
        env, rows = operations.env_hosts(REPORT, env_name)
        if not rows:
            console.print("No hosts: nothing that lists hosts is deployed.")
            return
        table = Table(box=None, pad_edge=False, header_style="bold")
        for column in ("host", "component", "public_ip", "private_ip", "user"):
            table.add_column(HOST_HEADERS.get(column, column.capitalize()))
        for row in rows:
            table.add_row(*[escape(str(row.get(c) or "")) for c in ("host", "component", "public_ip", "private_ip", "user")])
        console.print(table)
        console.print(f"[dim]'suse-demo ssh -e {escape(env_name)} HOST' logs in to one.[/dim]", highlight=False)
        return
    argv = operations.ssh_command(REPORT, env_name, host, user, command)
    if print_only:
        click.echo(shlex.join(argv))
        return
    if shutil.which("ssh") is None:
        raise DemoError("ssh is not on PATH")
    sys.stdout.flush()
    os.execvp("ssh", argv)


@cli.command()
@ENV_OPTION
@click.argument("stage", required=False, shell_complete=_complete_logs)
@click.option("-f", "--follow", "follow_on", is_flag=True, help="Keep printing what the log gains, until Ctrl-C")
@click.option("--all", "whole", is_flag=True, help="Every run in the log, not only the last")
def logs(env_name: str, stage: str | None, follow_on: bool, whole: bool) -> None:
    """Show STAGE's log from its last run on this machine; list the logs without STAGE.

    STAGE is component.stage, component.stage.plan for its plan, a component
    with one logged stage, or tool for the tool's own log. Only runs on this
    machine wrote here; a run on another machine keeps its logs there."""
    env = _load(env_name, check=False, shared=False)
    folder = env.paths.logs
    if stage is None:
        found = logs_mod.available(folder)
        if not found:
            console.print(f"No logs in {folder}: nothing has run on this machine.", highlight=False)
            return
        table = Table(box=None, pad_edge=False, header_style="bold")
        for column in ("log", "last written", "size"):
            table.add_column(column)
        for path in found:
            info = path.stat()
            written = datetime.fromtimestamp(info.st_mtime).strftime("%Y-%m-%d %H:%M")
            table.add_row(logs_mod.name_of(path), written, f"{info.st_size / 1024:.1f} KB")
        console.print(table)
        console.print(f"[dim]'suse-demo logs -e {escape(env_name)} LOG' shows one; -f follows it.[/dim]", highlight=False)
        return
    stage_ids = [f"{name}.{s}" for name, config in env.components.items() for s in config.definition.stages]
    path = logs_mod.find(folder, stage, stage_ids)
    shown = 0
    if path.exists():
        data = path.read_bytes()
        shown = len(data)
        text = data.decode(errors="replace")
        click.echo(text if whole else logs_mod.last_run(text), nl=False)
    elif not follow_on:
        raise DemoError(f"{stage} has no log yet: it has not run on this machine")
    if follow_on:
        try:
            logs_mod.follow(path, lambda chunk: click.echo(chunk, nl=False), start=shown)
        except KeyboardInterrupt:
            pass


@cli.command()
@ENV_OPTION
@click.argument("component", shell_complete=_complete_components)
def inputs(env_name: str, component: str) -> None:
    """Show COMPONENT's inputs as the environment resolves them, defaults included."""
    env = _load(env_name, check=False, shared=False)
    if component not in env.components:
        raise DemoError(f"{component} is not in {env.file}")
    config = env.components[component]
    console.print(yaml.safe_dump({"inputs": config.inputs, "terraform_vars": config.terraform_vars}, sort_keys=False), highlight=False)


@cli.command()
@click.option("--dir", "folder", default="envs", show_default=True, type=click.Path(path_type=Path))
def ui(folder: Path) -> None:
    """Open the TUI: environments, their stages and outputs, and runs you can watch."""
    from . import tui

    tui.run("home", envs=folder)


@cli.command()
@click.argument("name", required=False)
@click.option("--dir", "folder", default="envs", show_default=True, type=click.Path(path_type=Path))
def new(name: str | None, folder: Path) -> None:
    """Make a new environment file with the wizard."""
    from . import tui

    written = tui.run("wizard", new_name=name, envs=folder)
    if written:
        console.print(f"Wrote {written}. Next: suse-demo validate -e {written.stem}")


@cli.command()
@ENV_OPTION
def edit(env_name: str) -> None:
    """Edit an environment file with the wizard; comments and layout are kept."""
    from . import tui
    from .model import resolve_env_path

    path = resolve_env_path(env_name)
    if not path.is_file():
        raise DemoError(f"No environment file {path}")
    written = tui.run("wizard", env_name=str(path), envs=path.parent)
    if written:
        console.print(f"Wrote {written}.")


def _terminate_as_interrupt(signum, frame) -> None:
    raise KeyboardInterrupt


@cli.group()
def prices() -> None:
    """The price table behind plan's cost estimate."""


@prices.command("update")
@click.option(
    "-e",
    "--env",
    "env_names",
    multiple=True,
    metavar="ENV",
    shell_complete=_complete_env,
    help="Also what this environment's components declare and its deployed state holds (repeatable)",
)
@click.option("--include", multiple=True, metavar="TYPE", help="Also price this resource type, such as aws_eks_cluster (repeatable)")
@click.option(
    "-o", "--output", type=click.Path(dir_okay=False, path_type=Path), help="Where to write it (default ~/.cache/suse-demo/prices.json)"
)
def prices_update(env_names: tuple[str, ...], include: tuple[str, ...], output: Path | None) -> None:
    """Fetch current us-east-1 prices from AWS's public price list.

    Prices what the bundled components' Terraform declares, and what -e and
    --include add. Every instance type and EBS volume type is kept, so other
    sizes and families are priced too. plan uses the newer of this table and
    the one that ships with suse-demo."""
    kinds = costs.terraform_types(paths.home() / "components")
    for name in env_names:
        kinds |= operations.resource_types(REPORT, name)
    for kind in include:
        if kind not in costs.RULES:
            why = "costs nothing by itself" if costs.is_free(kind) else "has no pricing rule yet, so plan cannot price it"
            console.print(f"[yellow]![/yellow] {escape(kind)} {why}", highlight=False)
    kinds |= set(include)
    sources, unknown = costs.sources_for(kinds)
    table = prices_mod.build(sources, say=lambda line: console.print(f"[dim]{escape(line)}[/dim]", highlight=False))
    target = output or prices_mod.user_path()
    prices_mod.write(table, target)
    sections = table["sections"]
    count = len(sections.get("instances", {}).get("types", {}))
    console.print(
        f"[green]✔[/green] Wrote {escape(str(target))}: {count} instance types and {', '.join(s for s in sections if s != 'instances')}",
        highlight=False,
    )
    if unknown:
        console.print(
            f"[yellow]![/yellow] No pricing rule for {', '.join(sorted(unknown))}: plan lists them as not priced.", highlight=False
        )


@cli.command()
@click.argument("shell", required=False, type=click.Choice(completion_mod.SHELLS))
@click.option("--print", "print_only", is_flag=True, help="Print the completion script rather than installing it")
def completion(shell: str | None, print_only: bool) -> None:
    """Set up Tab completion for SHELL (fish, zsh or bash; default: the shell you run this from).

    fish gets ~/.config/fish/completions/suse-demo.fish. zsh and bash get a
    script in ~/.local/share/suse-demo/ and a line in ~/.zshrc, or
    ~/.bash_profile (~/.bashrc on Linux), that loads it. Running it again
    rewrites the script and adds nothing twice."""
    shell = shell or completion_mod.detect()
    if shell is None:
        raise DemoError("could not tell which shell this is: name it, as in 'suse-demo completion zsh'")
    source = get_completion_class(shell)(cli, {}, "suse-demo", "_SUSE_DEMO_COMPLETE").source()
    if print_only:
        click.echo(source, nl=not source.endswith("\n"))
        return
    for line in completion_mod.install(shell, source):
        console.print(f"[green]✔[/green] {escape(line)}", highlight=False)
    console.print(f"Open a new {shell} to use it.")


def main() -> None:
    # A kill, a closed terminal or a stopped background job gets the same clean
    # stop as Ctrl-C: tofu is signalled and waited for, the stage is recorded as
    # interrupted, and the lock is released. Without this the process died
    # holding the lock, with its stage still marked running.
    for name in ("SIGTERM", "SIGHUP"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), _terminate_as_interrupt)
    try:
        cli(standalone_mode=False)
    except ValidationError as exc:
        err.print(f"[red]{len(exc.problems)} problem{'s' if len(exc.problems) != 1 else ''}:[/red]")
        for problem in exc.problems:
            err.print(f"  [red]✖[/red] {escape(problem)}", highlight=False)
        if exc.hint:
            err.print(escape(exc.hint), highlight=False)
        sys.exit(1)
    except DemoError as exc:
        err.print(f"[red]Error:[/red] {escape(str(exc))}", highlight=False)
        sys.exit(1)
    except click.exceptions.Abort:
        err.print("Aborted.")
        sys.exit(1)
    except click.ClickException as exc:
        exc.show()
        sys.exit(exc.exit_code)
    except KeyboardInterrupt:
        sys.exit(130)
    except NoCredentialsError:
        err.print(f"[red]Error:[/red] {escape(aws.NO_CREDENTIALS)}", highlight=False)
        sys.exit(1)
    except (ClientError, BotoCoreError) as exc:
        err.print(f"[red]AWS error:[/red] {escape(str(exc))}", highlight=False)
        _traceback_hint(exc)
        sys.exit(1)
    except Exception as exc:  # noqa: BLE001 - last resort: one line here, the traceback on file
        err.print(f"[red]Unexpected error:[/red] {escape(type(exc).__name__)}: {escape(str(exc))}", highlight=False)
        _traceback_hint(exc)
        sys.exit(1)


def _traceback_hint(exc: BaseException) -> None:
    """Keeps a traceback out of the way but available: on file, or printed with SUSE_DEMO_DEBUG=1."""
    import traceback

    text = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    if os.environ.get("SUSE_DEMO_DEBUG"):
        err.print(text, highlight=False, markup=False)
        return
    try:
        path = paths.cache_dir() / "last-error.txt"
        path.write_text(text)
        err.print(f"[dim]Traceback saved to {escape(str(path))}; set SUSE_DEMO_DEBUG=1 to print it.[/dim]", highlight=False)
    except OSError:
        err.print("[dim]Set SUSE_DEMO_DEBUG=1 to print the traceback.[/dim]")
