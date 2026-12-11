"""Runs an environment's stage graph: up, plan, down, and the outputs between stages."""

from __future__ import annotations

import concurrent.futures as cf
import hashlib
import json
import threading
import time
import traceback
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.markup import escape

from . import costs, proc, refs
from . import graph as graphs
from .actions import StageRun
from .actions import ansible as ansible_action
from .actions import http as http_action
from .actions import script as script_action
from .actions import terraform as terraform_action
from .actions.terraform import Terraform
from .backend import Backend
from .errors import DemoError
from .model import ComponentConfig, Environment, Stage
from .secrets import Secret, SecretResolver

FALSY = (None, "", False, "false", 0, [], {})


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def _fmt_duration(seconds: float) -> str:
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m{seconds % 60:02d}s"
    return f"{seconds // 3600}h{(seconds % 3600) // 60:02d}m"


class Session:
    """One command's view of an environment: status, outputs, secrets and logs."""

    def __init__(
        self,
        env: Environment,
        console: Console,
        verbose: bool = False,
        on_status: Callable[[str, dict | None], None] | None = None,
    ):
        self.env = env
        self.console = console
        self.verbose = verbose
        # Told of every stage's progress as it is saved: (stage id, a copy of its
        # entry), or None when the entry is removed. From the thread running the stage.
        self.on_status = on_status
        self.backend = Backend(env)
        self.store = self.backend.store()
        self.secrets = SecretResolver(env.secret_refs)
        self.status: dict = {}
        self._outputs: dict[str, dict] = {}
        self._sensitive: dict[str, set[str]] = {}
        self._outputs_lock = threading.Lock()
        self._status_lock = threading.Lock()
        self._print_lock = threading.Lock()
        env.paths.ensure(env.paths.root)
        env.paths.ensure(env.paths.logs)
        self.tool_log = (env.paths.logs / "_tool.log").open("a")

    # --- Printing ---

    def say(self, message: str, style: str | None = None) -> None:
        with self._print_lock:
            self.console.print(message, style=style, highlight=False)

    def _echo_for(self, stage_id: str) -> Callable[[str], None] | None:
        if not self.verbose:
            return None
        return lambda line: self.say(f"[dim]{stage_id}[/dim] {escape(line)}")

    # --- Status ---

    def load_status(self) -> None:
        self.status = self.store.load() or {}
        self.status.setdefault("stages", {})
        self.status["env"] = self.env.name

    def stage_status(self, stage_id: str) -> dict:
        return self.status.get("stages", {}).get(stage_id, {})

    def set_status(self, stage_id: str, **fields: Any) -> None:
        with self._status_lock:
            entry = self.status.setdefault("stages", {}).setdefault(stage_id, {})
            entry.update(fields)
            entry["updated"] = _now()
            self.status["updated"] = _now()
            self.store.save(self.status)
            copy = dict(entry)
        if self.on_status:
            self.on_status(stage_id, copy)

    def clear_status(self, stage_id: str) -> None:
        with self._status_lock:
            removed = self.status.get("stages", {}).pop(stage_id, None) is not None
            if removed:
                self.store.save(self.status)
        if removed and self.on_status:
            self.on_status(stage_id, None)

    def deployed_components(self) -> set[str]:
        return {
            sid.split(".")[0]
            for sid, s in self.status.get("stages", {}).items()
            if s.get("state") in ("done", "running", "failed", "interrupted")
        }

    # --- Outputs and references ---

    def stage_run(self, config: ComponentConfig, stage: Stage, log=None, echo=None) -> StageRun:
        return StageRun(
            env=self.env,
            config=config,
            stage=stage,
            backend=self.backend,
            log=log or self.tool_log,
            echo=echo,
            note=self.say,
            earlier_outputs=lambda: self._earlier_outputs(config, stage),
        )

    def stage_outputs(self, component: str, stage_name: str) -> dict:
        stage_id = f"{component}.{stage_name}"
        with self._outputs_lock:
            if stage_id in self._outputs:
                return self._outputs[stage_id]
        config = self.env.components[component]
        stage = config.definition.stages[stage_name]
        if stage.kind == "terraform":
            terraform = Terraform(self.stage_run(config, stage))
            outputs = terraform.outputs()
            with self._outputs_lock:
                self._sensitive[stage_id] = terraform.sensitive
            if not outputs:
                raise refs.Unavailable(f"{stage_id} is not deployed")
        else:
            entry = self.stage_status(stage_id)
            if entry.get("state") != "done":
                raise refs.Unavailable(f"{stage_id} has not run")
            outputs = entry.get("outputs") or {}
        with self._outputs_lock:
            self._outputs[stage_id] = outputs
        return outputs

    def assume_outputs(self, stage_id: str, outputs: dict) -> None:
        """Planned outputs for a stage that is not deployed, so plan can plan
        the stages after it. Only plan does this, and only for its session."""
        with self._outputs_lock:
            self._outputs[stage_id] = outputs

    def public_outputs(self, component: str, stage_name: str) -> dict:
        """A stage's outputs without the sensitive ones, for display."""
        outputs = self.stage_outputs(component, stage_name)
        hidden = self._sensitive.get(f"{component}.{stage_name}", set())
        return {k: v for k, v in outputs.items() if k not in hidden and not isinstance(v, Secret)}

    def component_outputs(self, component: str) -> dict:
        merged: dict = {}
        definition = self.env.components[component].definition
        found = False
        for stage in definition.stages.values():
            if stage.kind not in ("terraform", "script"):
                continue
            try:
                merged.update(self.stage_outputs(component, stage.name))
                found = True
            except refs.Unavailable:
                continue
        if not found:
            raise refs.Unavailable(f"component {component} is not deployed")
        return merged

    def _earlier_outputs(self, config: ComponentConfig, stage: Stage) -> dict:
        found = {}
        for other in config.definition.stages.values():
            if other.name == stage.name:
                break
            if other.kind not in ("terraform", "script"):
                continue
            try:
                found[other.name] = self.stage_outputs(config.name, other.name)
            except refs.Unavailable:
                pass
        return found

    def context(self, config: ComponentConfig) -> refs.Context:
        return refs.Context(
            self.env,
            config,
            stage_outputs=self.stage_outputs,
            component_outputs=self.component_outputs,
            secret=self.secrets.get,
            work_dir=str(self.env.paths.component(config.name)),
        )

    def resolve(self, config: ComponentConfig, value: Any) -> Any:
        return refs.resolve(value, self.context(config))

    def stage_hashes(self, stage: Stage, resolved: Any, run: StageRun) -> list[str]:
        """The stage's hash, then any older ways of hashing the same stage that a
        done stage may have stored and that still count as current (see
        ansible_action.content_hashes)."""
        contents = {
            "terraform": lambda: [terraform_action.content_hash(run)],
            "ansible": lambda: ansible_action.content_hashes(run),
            "script": lambda: [script_action.content_hash(run)],
            "http": lambda: [""],
        }[stage.kind]()
        # Scripts read every input through SUSE_DEMO_INPUTS, so any input change re-runs them.
        extra = {"terraform": run.config.terraform_vars, "script": run.config.inputs}.get(stage.kind, {})
        hashes = []
        for content in contents:
            payload = json.dumps({"kind": stage.kind, "spec": resolved, "extra": extra, "content": content}, sort_keys=True, default=str)
            hashes.append(hashlib.sha256(payload.encode()).hexdigest())
        return hashes

    # --- Running one stage ---

    def execute(self, stage: Stage, resolved: dict, run: StageRun) -> dict:
        """Runs a stage's action once. Returns its outputs."""
        if stage.kind == "terraform":
            outputs = Terraform(run).apply(resolved.get("vars") or {})
            with self._outputs_lock:
                self._outputs[stage.id] = outputs
            return outputs
        if stage.kind == "ansible":
            ansible_action.run_playbook(run, resolved)
            return {}
        if stage.kind == "script":
            outputs = script_action.run_script(run, resolved)
            with self._outputs_lock:
                self._outputs[stage.id] = outputs
            return outputs
        http_action.probe(run, resolved)
        return {}

    def execute_with_retry(self, stage: Stage, resolved: dict, run: StageRun) -> dict:
        if not stage.retry:
            return self.execute(stage, resolved, run)
        start = time.monotonic()
        attempt = 0
        last_report = 0.0
        while True:
            attempt += 1
            try:
                return self.execute(stage, resolved, run)
            except DemoError as exc:
                elapsed = time.monotonic() - start
                if elapsed + stage.retry.interval > stage.retry.timeout:
                    raise DemoError(f"not ready after {_fmt_duration(elapsed)} ({attempt} attempts): {escape(str(exc))}") from None
                run.log.write(f"--- attempt {attempt} not ready: {escape(str(exc))}\n")
                if attempt == 1 or elapsed - last_report >= 600:
                    self.say(
                        f"  [yellow]…[/yellow] {stage.id} not ready yet ({_fmt_duration(elapsed)} of "
                        f"{_fmt_duration(stage.retry.timeout)}); checking every {_fmt_duration(stage.retry.interval)}"
                    )
                    last_report = elapsed
                proc.sleep(stage.retry.interval)

    def tail(self, log_path: Path, lines: int = 25) -> str:
        try:
            return "\n".join(deque(log_path.read_text(errors="replace").splitlines(), maxlen=lines))
        except OSError:
            return ""

    def close(self) -> None:
        self.tool_log.close()

    def __enter__(self) -> Session:
        return self

    def __exit__(self, *_exc) -> None:
        self.close()


# --- up -------------------------------------------------------------------------


class Up:
    def __init__(self, session: Session, components: list[str], until: str | None, parallel: int):
        self.s = session
        self.env = session.env
        names = graphs.with_dependencies(self.env, components or list(self.env.enabled()))
        disabled = [n for n in names if not self.env.components[n].enabled]
        if disabled:
            raise DemoError(f"{', '.join(disabled)} {'is' if len(disabled) == 1 else 'are'} disabled in {self.env.file}")
        graph = graphs.build(self.env, names)
        if until:
            if until not in graph.nodes:
                raise DemoError(f"--until {until}: no such stage (use <component>.<stage>, e.g. {next(iter(graph.nodes))})")
            graph = graph.restrict(graph.ancestors(until) | {until})
        self.graph = graph
        self.order = graph.topo()
        self.parallel = parallel
        self.ran: set[str] = set()
        self.started: dict[str, float] = {}

    def stage(self, stage_id: str) -> str:
        """Runs one stage if needed. Returns done, current, skipped, failed or cancelled."""
        s = self.s
        stage = self.graph.nodes[stage_id]
        config = self.env.components[stage.component]
        log_path = self.env.paths.logs / f"{stage_id}.log"
        with log_path.open("a") as log:
            log.write(f"\n===== {_now()} up {stage_id}\n")
            run = s.stage_run(config, stage, log=log, echo=s._echo_for(stage_id))
            try:
                if stage.when is not None and s.resolve(config, stage.when) in FALSY:
                    s.set_status(stage_id, state="skipped", finished=_now())
                    return "skipped"
                resolved = s.resolve(config, stage.spec)
                digest, *older = s.stage_hashes(stage, resolved, run)
                previous = s.stage_status(stage_id)
                upstream_ran = bool(self.graph.deps[stage_id] & self.ran)
                if previous.get("state") == "done" and previous.get("hash") in (digest, *older) and not upstream_ran:
                    if previous.get("hash") != digest:
                        s.set_status(stage_id, hash=digest)  # stored the older way: kept current, stored the new way
                    return "current"
                self.started[stage_id] = time.monotonic()
                s.say(f"[cyan]▶[/cyan] {stage_id:<24} {stage.description or stage.kind}")
                s.set_status(stage_id, state="running", started=_now(), error=None)
                outputs = s.execute_with_retry(stage, resolved, run)
                duration = time.monotonic() - self.started[stage_id]
                s.set_status(
                    stage_id,
                    state="done",
                    hash=digest,
                    finished=_now(),
                    duration=round(duration),
                    outputs=outputs if stage.kind == "script" else None,
                )
                s.say(f"[green]✔[/green] {stage_id:<24} {_fmt_duration(duration)}")
                return "done"
            except proc.Cancelled:
                s.set_status(stage_id, state="interrupted", finished=_now())
                s.say(f"[yellow]■[/yellow] {stage_id:<24} interrupted")
                return "cancelled"
            except DemoError as exc:
                log.write(f"ERROR: {escape(str(exc))}\n")
                s.set_status(stage_id, state="failed", finished=_now(), error=str(exc))
                s.say(f"[red]✖[/red] {stage_id:<24} {escape(str(exc))}")
                if tail := s.tail(log_path):
                    s.say(f"[dim]{escape(tail)}[/dim]")
                s.say(f"  full log: {log_path}")
                return "failed"
            except Exception as exc:  # noqa: BLE001 - anything else still ends the stage as failed, not left running
                message = f"{type(exc).__name__}: {exc}"
                log.write(f"ERROR: {escape(message)}\n{traceback.format_exc()}")
                s.set_status(stage_id, state="failed", finished=_now(), error=message)
                s.say(f"[red]✖[/red] {stage_id:<24} unexpected error: {escape(message)}")
                s.say(f"  full log: {log_path}")
                return "failed"

    def run(self) -> bool:
        s = self.s
        pending = list(self.order)
        finished: set[str] = set()
        failed: list[str] = []
        current: list[str] = []
        futures: dict[cf.Future, str] = {}
        last_heartbeat = time.monotonic()
        with cf.ThreadPoolExecutor(max_workers=self.parallel) as pool:
            try:
                while pending or futures:
                    if not failed and not proc.CANCEL.is_set():
                        for stage_id in [p for p in pending if self.graph.deps[p] <= finished]:
                            pending.remove(stage_id)
                            futures[pool.submit(self.stage, stage_id)] = stage_id
                    if not futures:
                        break
                    done, _ = cf.wait(futures, timeout=30, return_when=cf.FIRST_COMPLETED)
                    for future in done:
                        stage_id = futures.pop(future)
                        result = future.result()
                        if result in ("done", "current", "skipped"):
                            finished.add(stage_id)
                            if result == "done":
                                self.ran.add(stage_id)
                            if result == "current":
                                current.append(stage_id)
                        else:
                            failed.append(stage_id)
                    if time.monotonic() - last_heartbeat >= 300:
                        last_heartbeat = time.monotonic()
                        for stage_id in futures.values():
                            if stage_id in self.started:
                                s.say(f"  [dim]… {stage_id} running for {_fmt_duration(time.monotonic() - self.started[stage_id])}[/dim]")
            except KeyboardInterrupt:
                s.say("[yellow]Interrupted: stopping running stages (tofu is given time to save state)…[/yellow]")
                proc.cancel_all()
                for future in futures:
                    future.result()
                raise
        if current:
            s.say(f"[dim]Up to date, skipped: {', '.join(current)}[/dim]")
        if failed:
            blocked = [p for p in pending]
            if blocked:
                s.say(f"[dim]Not started: {', '.join(blocked)}[/dim]")
            return False
        return True


# --- plan -----------------------------------------------------------------------


def show_graph(graph: graphs.Graph, say: Callable[[str], None]) -> None:
    """Prints each stage with the stages it waits for: anything not upstream of
    a stage can run beside it."""
    say("Stages and what each waits for (a stage runs beside any it does not wait for):")
    width = max(len(sid) for sid in graph.nodes)
    for stage_id, deps in graphs.waits(graph):
        say(f"  {stage_id:<{width}}  {'after ' + ', '.join(deps) if deps else '[dim]first[/dim]'}")


UNKNOWN = "(known after apply)"  # stands in for an output a plan cannot know


def planned_outputs(doc: dict) -> dict:
    """A plan's outputs as they will be once applied, with UNKNOWN for the
    parts only the apply can tell (an id, an address). Downstream stages are
    planned against these when the stage is not deployed yet."""

    def fill(after: Any, unknown: Any) -> Any:
        if unknown is True:
            return UNKNOWN
        if isinstance(after, dict) and isinstance(unknown, dict):
            return {key: fill(after.get(key), unknown.get(key, False)) for key in {*after, *unknown}}
        if isinstance(after, list) and isinstance(unknown, list):
            return [fill(value, unknown[i] if i < len(unknown) else False) for i, value in enumerate(after)]
        return after

    return {
        name: fill(change.get("after"), change.get("after_unknown", False)) for name, change in (doc.get("output_changes") or {}).items()
    }


@dataclass
class Planned:
    """What plan found: whether every plan that should work did, each stage's
    plan as JSON, and the stages it could not plan, with why."""

    ok: bool = True
    plans: list[costs.StagePlan] = field(default_factory=list)
    skipped: dict[str, str] = field(default_factory=dict)
    failed: dict[str, str] = field(default_factory=dict)  # stage id -> its plan log
    cancelled: bool = False  # stopped part way (Ctrl-C, or Stop in the TUI)


def plan(
    session: Session,
    components: list[str],
    echo: bool = True,
    parallel: int = 4,
    on_progress: Callable[[list[str], int, int], None] | None = None,
) -> Planned:
    """tofu plan every terraform stage, up to parallel at a time, each once the
    stages it waits for are planned. A stage that is not deployed hands its
    planned outputs on, with UNKNOWN for what only the apply can tell, so the
    stages after it are planned too. A plan made against those that fails is
    reported as not planned rather than as a failure: the missing values may
    be all that is wrong. on_progress is told (the stages being planned, how
    many are finished, how many there are) whenever that changes."""
    env = session.env
    names = graphs.with_dependencies(env, components or list(env.enabled()))
    graph = graphs.build(env, names)
    show_graph(graph, session.say)
    result = Planned()
    if env.backend == "s3":
        from botocore.exceptions import ClientError

        from . import aws

        bucket = env.state["config"]["bucket"]
        try:
            aws.session(env).client("s3").head_bucket(Bucket=bucket)
        except ClientError:
            session.say(f"[dim]State bucket {bucket} does not exist yet, so nothing is deployed: planning against empty state.[/dim]")
            session.backend.scratch(env.paths.root / "plan-state")
    order = graph.topo()
    total = sum(1 for sid in order if graph.nodes[sid].kind == "terraform")
    assumed: set[str] = set()  # stages whose outputs are planned, not real
    plans: dict[str, costs.StagePlan] = {}
    lock = threading.Lock()

    def plan_stage(stage_id: str) -> None:
        stage = graph.nodes[stage_id]
        config = env.components[stage.component]
        log_path = env.paths.logs / f"{stage_id}.plan.log"
        with log_path.open("w") as log:
            say_line = (lambda line: session.say(f"[dim]{stage_id}[/dim] {escape(line)}")) if echo else None
            run = session.stage_run(config, stage, log=log, echo=say_line)
            try:
                resolved = session.resolve(config, stage.spec)
            except refs.Unavailable as exc:
                with lock:
                    result.skipped[stage_id] = str(exc)
                session.say(f"[dim]– {stage_id:<24} not planned: {escape(str(exc))}[/dim]")
                return
            with lock:
                upstream = sorted(graph.ancestors(stage_id) & assumed)
            against = f" (against planned outputs of {', '.join(upstream)})" if upstream else ""
            session.say(f"[cyan]▶[/cyan] {stage_id:<24} tofu plan{against}")
            terraform = Terraform(run)
            planfile = terraform.stage_dir / "plan.tfplan"
            try:
                code = terraform.plan(resolved.get("vars") or {}, out=planfile)
                doc = terraform.show_plan(planfile) if code == 0 else None
            except DemoError as exc:
                code, doc = 1, None
                log.write(f"{exc}\n")
            finally:
                planfile.unlink(missing_ok=True)  # it can hold secret values
            if doc is None:
                if proc.CANCEL.is_set():
                    raise proc.Cancelled()
                if upstream:
                    reason = f"could not be planned before {', '.join(upstream)} {'is' if len(upstream) == 1 else 'are'} deployed; see {log_path}"
                    with lock:
                        result.skipped[stage_id] = reason
                    session.say(f"[yellow]–[/yellow] {stage_id} {escape(reason)}")
                else:
                    with lock:
                        result.ok = False
                        result.failed[stage_id] = str(log_path)
                    session.say(f"[red]✖[/red] {stage_id} plan failed; see {escape(str(log_path))}")
                return
            with lock:
                plans[stage_id] = costs.StagePlan(stage.component, stage.name, doc)
            try:
                session.stage_outputs(stage.component, stage.name)
            except refs.Unavailable:
                session.assume_outputs(stage_id, planned_outputs(doc))
                with lock:
                    assumed.add(stage_id)

    pending = list(order)
    finished: set[str] = set()
    futures: dict[cf.Future, str] = {}
    planned_count = 0
    with cf.ThreadPoolExecutor(max_workers=parallel) as pool:
        while pending or futures:
            ready = True
            while ready and not proc.CANCEL.is_set():  # stages that are not terraform finish at once
                ready = False
                for stage_id in [p for p in pending if graph.deps[p] <= finished]:
                    stage = graph.nodes[stage_id]
                    if stage.kind == "terraform":
                        if len(futures) < parallel:  # so on_progress names only those really running
                            pending.remove(stage_id)
                            futures[pool.submit(plan_stage, stage_id)] = stage_id
                        continue
                    pending.remove(stage_id)
                    if stage.kind == "script" and session.stage_status(stage_id).get("state") != "done":
                        with lock:
                            assumed.add(stage_id)  # its outputs come only from running it
                    finished.add(stage_id)
                    ready = True
            if on_progress is not None and futures:
                on_progress(sorted(futures.values()), planned_count, total)
            if not futures:
                break
            done, _ = cf.wait(futures, return_when=cf.FIRST_COMPLETED)
            for future in done:
                stage_id = futures.pop(future)
                try:
                    future.result()
                except proc.Cancelled:
                    result.cancelled = True
                finished.add(stage_id)
                planned_count += 1
    if proc.CANCEL.is_set():
        result.cancelled = True
    if result.cancelled:
        result.ok = False
        session.say("[yellow]Stopped: not every stage was planned.[/yellow]")
    if on_progress is not None:
        on_progress([], planned_count, total)
    result.plans = [plans[sid] for sid in order if sid in plans]
    return result


# --- down -----------------------------------------------------------------------


class Down:
    def __init__(self, session: Session, components: list[str], cascade: bool):
        self.s = session
        self.env = env = session.env
        if components:
            unknown = [c for c in components if c not in env.components]
            if unknown:
                raise DemoError(f"{', '.join(unknown)} not in {env.file}")
            deployed = session.deployed_components()
            blocking = sorted(graphs.dependants(env, components) & deployed)
            if blocking and not cascade:
                one = len(blocking) == 1
                raise DemoError(
                    f"{', '.join(blocking)} {'depends' if one else 'depend'} on {', '.join(components)} and "
                    f"{'is' if one else 'are'} deployed. Take {'it' if one else 'them'} down first, or add --cascade."
                )
            names = list(dict.fromkeys(list(components) + blocking))
        else:
            names = list(env.components)
        # Order by the full graph so dependencies are destroyed after dependants.
        self.everything = graphs.with_dependencies(env, names)
        self.graph = graphs.build(env, self.everything)
        self.names = set(names)

    def run(self) -> bool:
        s = self.s
        order = [sid for sid in graphs.teardown_order(self.graph, self.everything) if sid.split(".")[0] in self.names]
        done_teardown: set[str] = set()
        started_components: set[str] = set()
        for stage_id in order:
            stage = self.graph.nodes[stage_id]
            config = self.env.components[stage.component]
            definition = config.definition
            log_path = self.env.paths.logs / f"{stage_id}.log"
            with log_path.open("a") as log:
                log.write(f"\n===== {_now()} down {stage_id}\n")
                run = s.stage_run(config, stage, log=log, echo=s._echo_for(stage_id))
                if stage.component not in started_components:
                    started_components.add(stage.component)
                    for teardown in definition.teardown.values():
                        if not teardown.before:
                            self._teardown(config, teardown, done_teardown)
                for teardown in definition.teardown.values():
                    if stage.name in teardown.before:
                        self._teardown(config, teardown, done_teardown)
                if stage.kind != "terraform":
                    s.clear_status(stage_id)
                    continue
                tf = Terraform(run)
                try:
                    count = tf.resource_count()
                except DemoError as exc:
                    s.say(f"[red]✖[/red] {stage_id:<24} {escape(str(exc))}")
                    return False
                if count == 0:
                    s.say(f"[dim]– {stage_id:<24} nothing deployed[/dim]")
                    s.clear_status(stage_id)
                    continue
                try:
                    resolved = s.resolve(config, stage.spec)
                except refs.Unavailable as exc:
                    s.say(
                        f"[red]✖[/red] {stage_id:<24} has {count} resources but its inputs are gone ({escape(str(exc))}). "
                        "Bring the dependency back with 'suse-demo up', or destroy this stage by hand."
                    )
                    return False
                s.say(f"[cyan]▶[/cyan] {stage_id:<24} destroying {count} resources")
                start = time.monotonic()
                try:
                    tf.destroy(resolved.get("vars") or {})
                except proc.Cancelled:
                    s.say(f"[yellow]■[/yellow] {stage_id} interrupted")
                    return False
                except DemoError as exc:
                    s.say(f"[red]✖[/red] {stage_id:<24} {escape(str(exc))}")
                    if tail := s.tail(log_path):
                        s.say(f"[dim]{escape(tail)}[/dim]")
                    s.say(f"  full log: {log_path}")
                    return False
                s.clear_status(stage_id)
                s.say(f"[green]✔[/green] {stage_id:<24} destroyed in {_fmt_duration(time.monotonic() - start)}")
        for name in self.names:
            self._clean_work_dir(name)
        return True

    def _teardown(self, config: ComponentConfig, stage: Stage, done: set[str]) -> None:
        if stage.id in done:
            return
        done.add(stage.id)
        s = self.s
        log_path = self.env.paths.logs / f"{stage.id}.log"
        with log_path.open("a") as log:
            log.write(f"\n===== {_now()} teardown {stage.id}\n")
            run = s.stage_run(config, stage, log=log, echo=s._echo_for(stage.id))
            try:
                resolved = s.resolve(config, stage.spec)
                s.say(f"[cyan]▶[/cyan] {stage.id:<24} {stage.description or stage.kind}")
                s.execute(stage, resolved, run)
                s.say(f"[green]✔[/green] {stage.id}")
            except refs.Unavailable as exc:
                s.say(f"[dim]– {stage.id:<24} skipped: {escape(str(exc))}[/dim]")
            except DemoError as exc:
                if not stage.best_effort:
                    raise
                s.say(f"[yellow]![/yellow] {stage.id:<24} failed, continuing: {escape(str(exc))}")

    def _clean_work_dir(self, component: str) -> None:
        """Removes generated inventories, credentials and keys; keeps the Terraform work directories."""
        folder = self.env.paths.component(component)
        if not folder.is_dir():
            return
        for item in folder.iterdir():
            if item.is_file():
                item.unlink()
