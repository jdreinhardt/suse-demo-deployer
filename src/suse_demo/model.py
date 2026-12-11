"""Environments, components and stages, loaded from YAML and validated."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from . import __version__, paths, schema, sources
from .errors import DemoError, ValidationError

ACTION_KINDS = ("terraform", "ansible", "script", "http")
REQUIREMENTS = "requirements.yml"  # a component's own Ansible collections, beside component.yaml


@dataclass
class Retry:
    timeout: float  # seconds
    interval: float


@dataclass
class Stage:
    component: str
    name: str
    kind: str  # terraform | ansible | script | http
    spec: dict
    description: str = ""
    after: list[str] = field(default_factory=list)
    when: str | None = None
    retry: Retry | None = None
    # Destroy-only stages
    teardown: bool = False
    before: list[str] = field(default_factory=list)
    best_effort: bool = False

    @property
    def id(self) -> str:
        return f"{self.component}.{self.name}"


@dataclass
class Component:
    name: str
    path: Path
    version: str
    requires_tool: str
    description: str
    providers: list[str]
    depends_on: list[str]
    quotas: dict[str, int]
    inputs: dict
    secrets: dict[str, dict]
    stages: dict[str, Stage]  # in definition order
    teardown: dict[str, Stage]
    ready: str
    show: dict
    hosts: dict[str, str]
    entry_schema: dict
    collections: list[dict] = field(default_factory=list)  # from the component's own requirements.yml
    permissions: list[str] = field(default_factory=list)  # AWS actions, as service:Action

    @property
    def requirements(self) -> Path | None:
        """The component's own Ansible requirements.yml, if it ships one."""
        file = self.path / REQUIREMENTS
        return file if self.collections else None

    def terraform_stages(self) -> list[Stage]:
        return [s for s in self.stages.values() if s.kind == "terraform"]


@dataclass
class ComponentConfig:
    """One component as an environment uses it: its definition plus the values given for it."""

    definition: Component
    enabled: bool
    inputs: dict
    terraform_vars: dict
    source: sources.Resolved
    version_constraint: str | None = None

    @property
    def name(self) -> str:
        return self.definition.name


@dataclass(frozen=True)
class TtlSetting:
    """The environment file's ttl: how long the environment lives, and who
    tears it down when that runs out (see ttl.py)."""

    after: str  # as written: 8h, 2d
    seconds: int
    teardown: str  # aws or local
    warn_seconds: int = 3600  # how long before the expiry list, the TUI and the webhook warn
    warn: str = ""  # as written; empty for the default
    notify: str | None = None  # a secret reference to the webhook's URL (ttl_notify.py)
    notify_format: str | None = None  # slack, discord, ntfy or json; None to tell from the URL


TEARDOWNS = ("aws", "local")
NOTIFY_FORMATS = ("slack", "discord", "ntfy", "json")
DEFAULT_WARN = 3600


def ttl_setting(raw: dict, problems: list[str]) -> TtlSetting | None:
    """The ttl key in either form (8h, or {after: 8h, teardown: local}), with
    teardown defaulting from the state backend: a build in AWS cannot read
    state kept on a laptop."""
    value = raw.get("ttl")
    if value is None:
        return None
    entry = {"after": value} if isinstance(value, str) else dict(value)
    backend = (raw.get("state") or {}).get("backend", "s3")
    teardown = entry.get("teardown") or ("aws" if backend == "s3" else "local")
    if teardown == "aws" and backend != "s3":
        problems.append(f"ttl.teardown: aws needs the s3 state backend, since the teardown runs in AWS; this environment's is {backend}")
        return None
    try:
        seconds = int(parse_duration(entry["after"]))
    except ValueError as exc:
        problems.append(f"ttl: {exc}")
        return None
    if seconds < 60:
        problems.append("ttl: an environment needs to live at least a minute")
        return None
    warn, warn_seconds = str(entry.get("warn") or "").strip(), DEFAULT_WARN
    if warn:
        try:
            warn_seconds = int(parse_duration(warn))
        except ValueError as exc:
            problems.append(f"ttl.warn: {exc}")
            return None
        if warn_seconds >= seconds:
            problems.append(f"ttl.warn: {warn} is not shorter than the TTL ({entry['after']}), so the warning would come before the deploy")
            return None
    notify, notify_format = entry.get("notify"), None
    if isinstance(notify, dict):
        notify, notify_format = notify.get("url"), notify.get("format")
    if notify is not None and teardown != "aws":
        problems.append(
            "ttl.notify needs teardown: aws, and so the s3 state backend: the warning and the teardown's outcome are sent from AWS"
        )
        return None
    return TtlSetting(str(entry["after"]).strip(), seconds, teardown, warn_seconds, warn, notify, notify_format)


@dataclass
class Environment:
    file: Path
    name: str
    aws: dict
    state: dict
    tags: dict[str, str]
    network: dict
    secret_refs: dict[str, str]
    components: dict[str, ComponentConfig]  # every component the file lists, enabled or not
    catalog: dict
    paths: paths.EnvPaths
    lock: sources.Lock | None = None
    notes: list[str] = field(default_factory=list)  # things worth saying once the environment is loaded
    ttl: TtlSetting | None = None  # how long it lives, if the file says

    @property
    def region(self) -> str:
        return self.aws["region"]

    @property
    def backend(self) -> str:
        return self.state.get("backend", "s3")

    def enabled(self) -> dict[str, ComponentConfig]:
        return {n: c for n, c in self.components.items() if c.enabled}

    def view(self) -> dict:
        """What `${{ env.* }}` sees."""
        aws = dict(self.aws)
        aws["private_key"] = str(Path(aws["private_key"]).expanduser())
        return {
            "name": self.name,
            "aws": aws,
            "network": self.network,
            "tags": self.tags,
            "state": self.state,
        }


# --- Durations and versions ---------------------------------------------------

_DURATION = re.compile(r"^(?:(\d+)d)?(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?$")


def parse_duration(text: str) -> float:
    match = _DURATION.match(str(text).strip())
    if not match or not any(match.groups()):
        raise ValueError(f"{text!r} is not a duration such as 30s, 2m, 4h, 1h30m or 2d")
    days, hours, minutes, seconds = (int(g or 0) for g in match.groups())
    return days * 86400 + hours * 3600 + minutes * 60 + seconds


def _version_tuple(text: str) -> tuple[int, ...]:
    return tuple(int(p) for p in re.findall(r"\d+", text)[:3])


def version_satisfies(version: str, spec: str) -> bool:
    """A minimal version check: comma-separated clauses with >=, >, <=, <, ==,
    != or ~> (Terraform's: ~> 1.2 means >= 1.2 and < 2.0; ~> 1.2.3 means
    >= 1.2.3 and < 1.3.0). A bare version means ==."""
    have = _version_tuple(version)
    for clause in (c.strip() for c in spec.split(",") if c.strip()):
        match = re.match(r"^(>=|<=|==|!=|~>|>|<)?\s*v?([\d.]+)$", clause)
        if not match:
            raise ValueError(f"cannot read version requirement {clause!r}")
        op, want = match.group(1) or "==", _version_tuple(match.group(2))
        if op == "~>":
            if len(want) < 2:
                raise ValueError(f"{clause!r}: ~> needs at least major.minor")
            upper = (*want[:-2], want[-2] + 1)
            if not (_padded(have, want)[0] >= _padded(have, want)[1] and _padded(have, upper)[0] < _padded(have, upper)[1]):
                return False
            continue
        a, b = _padded(have, want)
        if not {">=": a >= b, "<=": a <= b, "==": a == b, "!=": a != b, ">": a > b, "<": a < b}[op]:
            return False
    return True


def _padded(a: tuple[int, ...], b: tuple[int, ...]) -> tuple[tuple[int, ...], tuple[int, ...]]:
    width = max(len(a), len(b))
    return a + (0,) * (width - len(a)), b + (0,) * (width - len(b))


# --- Loading ------------------------------------------------------------------


def _read_yaml(path: Path) -> Any:
    try:
        with path.open() as handle:
            return yaml.safe_load(handle)
    except FileNotFoundError:
        raise DemoError(f"{path} does not exist") from None
    except yaml.YAMLError as exc:
        raise DemoError(f"{path} is not valid YAML: {exc}") from None


def suggestion_problems(definition: Component) -> list[str]:
    """Suggestions files an input names that are not in the component's folder.
    Only the wizard reads them, and it does without, so this is for 'demo
    component validate' rather than a reason the component cannot load."""
    return [
        f"{definition.name}/component.yaml inputs: suggestions file {listed!r} not found in {definition.path}"
        for listed in sorted(_suggestion_files(definition.inputs))
        if not (definition.path / listed).is_file()
    ]


def _suggestion_files(spec) -> set[str]:
    """Every suggestions file an input definition names, nested ones too."""
    found: set[str] = set()
    if isinstance(spec, dict):
        if isinstance(spec.get("suggestions"), str):
            found.add(spec["suggestions"])
        for value in spec.values():
            found |= _suggestion_files(value)
    return found


def load_catalog() -> dict:
    with paths.catalog_file().open() as handle:
        return json.load(handle)["image_catalog"]


def _parse_stage(component: str, name: str, raw: dict, teardown: bool, problems: list[str]) -> Stage | None:
    action = raw["action"]
    kind = next(iter(action))
    retry = None
    if "retry" in raw:
        try:
            retry = Retry(
                timeout=parse_duration(raw["retry"]["timeout"]),
                interval=parse_duration(raw["retry"].get("interval", "30s")),
            )
        except ValueError as exc:
            problems.append(f"{component}.{name}.retry: {exc}")
    return Stage(
        component=component,
        name=name,
        kind=kind,
        spec=action[kind] or {},
        description=raw.get("description", ""),
        after=list(raw.get("after", [])),
        when=raw.get("when"),
        retry=retry,
        teardown=teardown,
        before=list(raw.get("before", [])),
        best_effort=bool(raw.get("best_effort", False)),
    )


def load_component(name: str, folder: Path | None = None) -> Component:
    """A component definition. folder is where a source resolved to; without
    one, the bundled component of that name."""
    bundled = folder is None
    folder = folder or paths.components_dir() / name
    file = folder / "component.yaml"
    if not file.is_file():
        if bundled:
            known = sorted(p.parent.name for p in paths.components_dir().glob("*/component.yaml"))
            raise ValidationError(
                [f"components.{name}: no such bundled component (known: {', '.join(known)}); an external one needs source:"]
            )
        raise ValidationError([f"components.{name}: no component.yaml in {folder}"])
    raw = _read_yaml(file) or {}
    problems = schema.validate(raw, schema.COMPONENT_SCHEMA, f"{name}/component.yaml")
    schema.check_or_raise(problems)
    if raw["name"] != name:
        if bundled:
            problems.append(f"{name}/component.yaml: name is {raw['name']!r} but the folder is {name!r}")
        else:
            problems.append(
                f"components.{name}: the source holds component {raw['name']!r}; the key in the environment file must be its name"
            )
    reserved = sorted(set(raw.get("inputs") or {}) & schema.RESERVED_ENTRY_KEYS)
    if reserved:
        problems.append(f"{name}/component.yaml: inputs may not be called {', '.join(reserved)}; the environment file uses those names")

    stages = {}
    for stage_name, stage_raw in raw["stages"].items():
        if (stage := _parse_stage(name, stage_name, stage_raw, False, problems)) is not None:
            stages[stage_name] = stage
    teardown = {}
    for stage_name, stage_raw in (raw.get("destroy") or {}).items():
        if stage_name in stages:
            problems.append(f"{name}: destroy stage {stage_name!r} has the same name as a stage")
        if (stage := _parse_stage(name, stage_name, stage_raw, True, problems)) is not None:
            teardown[stage_name] = stage

    for stage in list(stages.values()) + list(teardown.values()):
        depends_on = raw.get("depends_on") or []
        for ref in stage.after:
            other, dot, other_stage = ref.partition(".")
            if not dot:
                if ref not in stages:
                    problems.append(f"{stage.id}: after names unknown stage {ref!r}")
            elif other == name:
                problems.append(f"{stage.id}: after names {ref!r}; a stage of this component is just {other_stage!r}")
            elif not other_stage:
                problems.append(f"{stage.id}: after names {ref!r}; another component's stage is <component>.<stage>")
            elif other not in depends_on:
                problems.append(f"{stage.id}: after names {ref!r}, but {other} is not in depends_on")
        for ref in stage.before:
            if ref not in stages:
                problems.append(f"{stage.id}: before names unknown stage {ref!r}")
        if stage.kind == "terraform" and not (folder / stage.spec["module"]).is_dir():
            problems.append(f"{stage.id}: module {stage.spec['module']!r} is not a folder in {folder}")
        if stage.kind == "ansible" and not (folder / stage.spec["playbook"]).is_file():
            problems.append(f"{stage.id}: playbook {stage.spec['playbook']!r} not found in {folder}")
        if stage.kind == "script" and not (folder / stage.spec["run"]).is_file():
            problems.append(f"{stage.id}: script {stage.spec['run']!r} not found in {folder}")

    ready = raw.get("ready") or list(stages)[-1]
    if ready not in stages:
        problems.append(f"{name}: ready names unknown stage {ready!r}")

    try:
        entry_schema = schema.component_entry_schema(raw.get("inputs") or {}, name)
    except ValueError as exc:
        problems.append(f"{name}/component.yaml inputs: {exc}")
        entry_schema = {}

    collections = _collections(name, folder, problems)
    if collections and not any(s.kind == "ansible" for s in list(stages.values()) + list(teardown.values())):
        problems.append(f"{name}/{REQUIREMENTS}: lists Ansible collections, but no stage runs a playbook")

    requires = raw.get("requires_tool", "")
    if requires:
        try:
            if not version_satisfies(__version__, requires):
                problems.append(f"{name} {raw['version']} needs tool version {requires}; this is {__version__}")
        except ValueError as exc:
            problems.append(f"{name}: {exc}")

    schema.check_or_raise(problems)
    return Component(
        name=name,
        path=folder,
        version=str(raw["version"]),
        requires_tool=requires,
        description=raw.get("description", ""),
        providers=list(raw.get("providers", ["aws"])),
        depends_on=list(raw.get("depends_on", [])),
        quotas=dict(raw.get("quotas", {})),
        inputs=raw.get("inputs") or {},
        secrets={k: (v or {}) for k, v in (raw.get("secrets") or {}).items()},
        stages=stages,
        teardown=teardown,
        ready=ready,
        show=raw.get("show") or {},
        hosts=raw.get("hosts") or {},
        entry_schema=entry_schema,
        collections=collections,
        permissions=[f"{service}:{action}" for service, actions in (raw.get("permissions") or {}).items() for action in actions],
    )


def _collections(name: str, folder: Path, problems: list[str]) -> list[dict]:
    """The collections in a component's requirements.yml, as {name, version?, ...}.

    Only collections: the tool installs them with 'ansible-galaxy collection
    install'. Roles belong in the component itself."""
    file = folder / REQUIREMENTS
    where = f"{name}/{REQUIREMENTS}"
    if not file.is_file():
        return []
    try:
        raw = yaml.safe_load(file.read_text())
    except yaml.YAMLError as exc:
        problems.append(f"{where} is not valid YAML ({exc})")
        return []
    if raw is None:
        return []
    if not isinstance(raw, dict):
        problems.append(f"{where}: must be a mapping with a collections: list")
        return []
    if raw.get("roles"):
        problems.append(f"{where}: roles are not installed; put the roles in the component (ansible/roles/)")
    unknown = sorted(set(raw) - {"collections", "roles"})
    if unknown:
        problems.append(f"{where}: unknown keys {', '.join(unknown)} (only collections: is used)")
    found = []
    for index, entry in enumerate(raw.get("collections") or []):
        if isinstance(entry, str):
            entry = {"name": entry}
        if not isinstance(entry, dict) or not isinstance(entry.get("name"), str) or not entry["name"].strip():
            problems.append(f"{where}: collections[{index}] needs a name")
            continue
        found.append({k: str(v) for k, v in entry.items() if v is not None})
    return found


def resolve_env_path(name_or_path: str) -> Path:
    """`-e reinvent` means envs/reinvent.yaml; anything with a slash or suffix is a path."""
    candidate = Path(name_or_path).expanduser()
    if candidate.suffix in (".yaml", ".yml") or "/" in name_or_path:
        return candidate
    return Path("envs") / f"{name_or_path}.yaml"


def load_environment(
    path: Path,
    check: bool = True,
    sources_mode: str = "use",
    refresh: set[str] | None = None,
    shared: bool = False,
    snapshot: dict[str, Path] | None = None,
) -> Environment:
    """Loads and validates an environment file and every component it lists.

    With check, also validates references and the stage graph; every problem
    found is reported together. sources_mode is how external sources are
    resolved (see sources.resolve): "use", or "teardown" for down. refresh
    names components whose sources are re-resolved, ignoring the lock
    (suse-demo update). With shared, env.lock is read from the state backend
    first (see sources), which needs AWS credentials for the s3 backend.
    snapshot gives the folder of every component that is not bundled, unpacked
    from a TTL teardown's snapshot (see snapshot.py): those are used as they
    are, never fetched.
    """
    raw = _read_yaml(path)
    if not isinstance(raw, dict):
        raise DemoError(f"{path} must be a mapping")
    problems = schema.validate(raw, schema.ENV_SCHEMA, path.name)
    schema.check_or_raise(problems)
    raw = schema.apply_defaults(raw, schema.ENV_SCHEMA)

    env_paths = paths.EnvPaths(path, raw["name"])
    notes: list[str] = []
    remote = None
    if shared:
        from .backend import shared_lock

        remote = shared_lock(raw)
    lock = sources.Lock.load(sources.lock_path(env_paths.root), remote, notes)
    base_dir = path.resolve().parent
    catalog = load_catalog()
    components: dict[str, ComponentConfig] = {}
    for name, entry in (raw.get("components") or {}).items():
        entry = dict(entry or {})
        try:
            spec = sources.parse(name, entry.get("source"), entry.get("sha256"), base_dir)
            mode = "refresh" if refresh is not None and name in refresh else sources_mode
            if snapshot is not None and spec.kind != "bundled":
                if name not in snapshot:
                    raise DemoError(f"components.{name}: not in the teardown's snapshot")
                resolved = sources.Resolved(spec, snapshot[name], "snapshot")
            else:
                resolved = sources.resolve(name, spec, lock, mode, notes, base_dir)
            definition = load_component(name, None if resolved.spec.kind == "bundled" else resolved.folder)
        except ValidationError as exc:
            problems.extend(exc.problems)
            continue
        except DemoError as exc:
            problems.append(str(exc))
            continue
        constraint = entry.pop("version", None)
        entry.pop("sha256", None)
        found = schema.validate(entry, definition.entry_schema, f"components.{name}", set(catalog))
        if found:
            problems.extend(found)
            continue
        entry = schema.apply_defaults(entry, definition.entry_schema)
        if constraint is not None:
            try:
                if not version_satisfies(definition.version, str(constraint)):
                    problems.append(
                        f"components.{name}: version {constraint!r} is not met by {definition.version} from {resolved.describe()}"
                    )
            except ValueError as exc:
                problems.append(f"components.{name}.version: {exc}")
        if "aws" not in definition.providers:
            problems.append(f"components.{name}: supports {definition.providers}, not aws")
        enabled = entry.pop("enabled", True)
        entry.pop("source", None)
        terraform_vars = entry.pop("terraform_vars", {}) or {}
        components[name] = ComponentConfig(definition, enabled, entry, terraform_vars, resolved, constraint)
        if resolved.spec.kind in ("git", "archive") and sources_mode != "teardown":
            lock.set_resolved(name, resolved.lock_entry(definition.version))

    for name, config in components.items():
        if not config.enabled:
            continue
        for dep in config.definition.depends_on:
            if dep not in components:
                problems.append(f"components.{name}: depends on {dep}, which the environment does not list")
            elif not components[dep].enabled:
                problems.append(f"components.{name}: depends on {dep}, which is disabled")
        for secret in config.definition.secrets:
            if secret not in raw["secrets"]:
                problems.append(f"components.{name}: needs secret {secret!r}; add it under secrets: as env:NAME, op://... or file:path")

    ttl = ttl_setting(raw, problems)
    schema.check_or_raise(problems)
    env = Environment(
        file=path,
        name=raw["name"],
        aws=raw["aws"],
        state=raw["state"],
        tags=raw["tags"],
        network=raw["network"],
        secret_refs=raw["secrets"],
        components=components,
        catalog=catalog,
        paths=env_paths,
        lock=lock,
        notes=notes,
        ttl=ttl,
    )
    lock.save(remote=False)  # the backend's copy is written by up and update, under the environment lock
    if check:
        from . import graph, refs

        problems.extend(refs.check_static(env))
        problems.extend(graph.check(env))
        schema.check_or_raise(problems)
    return env
