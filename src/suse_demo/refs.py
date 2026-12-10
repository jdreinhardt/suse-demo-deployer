"""`${{ ... }}` references in component definitions.

Only property access: `inputs.clients`, `stages.server.outputs.inventory_yaml`.
A value that is exactly one reference keeps its type (a map stays a map); a
reference inside longer text is formatted into it.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING, Any

from .errors import DemoError
from .secrets import Secret

if TYPE_CHECKING:
    from .model import ComponentConfig, Environment, Stage

REF = re.compile(r"\$\{\{\s*([^{}]*?)\s*\}\}")
SEGMENT = r"[A-Za-z0-9_][A-Za-z0-9_-]*"
EXPR = re.compile(rf"^{SEGMENT}(\.{SEGMENT})*$")
NAMESPACES = ("inputs", "env", "secrets", "stages", "components", "catalog", "paths")
ENV_KEYS = {
    "name": None,
    "aws": {"region", "profile", "keypair", "private_key"},
    "network": {"domain", "admin_cidrs"},
    "tags": None,
    "state": None,
}


class Unavailable(DemoError):
    """A referenced output does not exist yet: its stage has not been deployed."""


_MISSING = object()


def _walk(value: Any, keys: list[str], where: str) -> Any:
    for key in keys:
        if isinstance(value, dict):
            value = value.get(key, _MISSING)
        elif isinstance(value, list) and key.isdigit() and int(key) < len(value):
            value = value[int(key)]
        else:
            value = _MISSING
        if value is _MISSING:
            raise Unavailable(f"{where} has no {'.'.join(keys)}")
    return value


class Context:
    """Everything a component's references can see while one stage runs."""

    def __init__(
        self,
        env: Environment,
        config: ComponentConfig,
        stage_outputs: Callable[[str, str], dict],
        component_outputs: Callable[[str], dict],
        secret: Callable[[str], Secret],
        work_dir: str,
    ):
        self.env = env
        self.config = config
        self.stage_outputs = stage_outputs
        self.component_outputs = component_outputs
        self.secret = secret
        self.work_dir = work_dir

    def lookup(self, expr: str) -> Any:
        parts = expr.split(".")
        ns, rest = parts[0], parts[1:]
        if ns == "inputs":
            try:
                return _walk(self.config.inputs, rest, "inputs")
            except Unavailable:
                return None  # an optional input that was not set
        if ns == "env":
            try:
                return _walk(self.env.view(), rest, "env")
            except Unavailable:
                return None
        if ns == "secrets":
            return self.secret(rest[0])
        if ns == "stages":
            outputs = self.stage_outputs(self.config.name, rest[0])
            return _walk(outputs, rest[2:], f"stage {self.config.name}.{rest[0]}")
        if ns == "components":
            outputs = self.component_outputs(rest[0])
            return _walk(outputs, rest[2:], f"component {rest[0]}")
        if ns == "catalog":
            return self.env.catalog
        if ns == "paths":
            return self.work_dir
        raise DemoError(f"unknown reference {expr!r}")


def _format(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return json.dumps(value)
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def resolve(value: Any, ctx: Context) -> Any:
    if isinstance(value, str):
        whole = REF.fullmatch(value.strip())
        if whole:
            return ctx.lookup(whole.group(1))
        if "${{" not in value:
            return value
        secret = False

        def substitute(match: re.Match) -> str:
            nonlocal secret
            found = ctx.lookup(match.group(1))
            secret = secret or isinstance(found, Secret)
            return _format(found)

        text = REF.sub(substitute, value)
        return Secret(text) if secret else text
    if isinstance(value, dict):
        return {k: resolve(v, ctx) for k, v in value.items()}
    if isinstance(value, list):
        return [resolve(v, ctx) for v in value]
    return value


def find(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        for match in REF.finditer(value):
            yield match.group(1)
    elif isinstance(value, dict):
        for v in value.values():
            yield from find(v)
    elif isinstance(value, list):
        for v in value:
            yield from find(v)


# --- Static checks -------------------------------------------------------------


def _input_path_problem(schema: dict, keys: list[str]) -> str | None:
    node = schema
    for i, key in enumerate(keys):
        if "anyOf" in node:
            node = node["anyOf"][0]
        if node.get("type") != "object":
            return None  # a list or scalar: deeper access is the action's business
        props = node.get("properties")
        if props and key in props:
            node = props[key]
            continue
        if isinstance(node.get("additionalProperties"), dict) or node.get("additionalProperties") is True:
            return None  # a map: any key
        if not props:
            return None
        known = sorted(k for k in props if k not in ("enabled", "source", "terraform_vars"))
        return f"inputs.{'.'.join(keys[: i + 1])} is not an input (known: {', '.join(known) or 'none'})"
    return None


def _stage_ancestors(config: ComponentConfig, stage: Stage) -> set[str]:
    stages = config.definition.stages
    seen: set[str] = set()
    todo = list(stage.after)
    while todo:
        name = todo.pop()
        if name in seen or name not in stages:
            continue
        seen.add(name)
        todo.extend(stages[name].after)
    return seen


def check_expr(env: Environment, config: ComponentConfig, expr: str, stage: Stage | None) -> str | None:
    """Why expr cannot be resolved for this stage (None for show entries), or None if it can."""
    if not EXPR.match(expr):
        return f"{expr!r} is not a property path; only a.b.c access is allowed"
    parts = expr.split(".")
    ns = parts[0]
    definition = config.definition
    if ns not in NAMESPACES:
        return f"{expr!r}: unknown namespace {ns!r} (use {', '.join(NAMESPACES)})"
    if ns == "inputs":
        return _input_path_problem(definition.entry_schema, parts[1:]) if len(parts) > 1 else None
    if ns == "env":
        if len(parts) < 2 or parts[1] not in ENV_KEYS:
            return f"{expr!r}: env has {', '.join(ENV_KEYS)}"
        allowed = ENV_KEYS[parts[1]]
        if allowed and len(parts) > 2 and parts[2] not in allowed:
            return f"{expr!r}: env.{parts[1]} has {', '.join(sorted(allowed))}"
        return None
    if ns == "secrets":
        if len(parts) != 2 or parts[1] not in definition.secrets:
            return f"{expr!r}: declare the secret under secrets: in {definition.name}/component.yaml"
        return None
    if ns == "stages":
        if len(parts) < 3 or parts[2] != "outputs":
            return f"{expr!r}: use stages.<stage>.outputs.<name>"
        if parts[1] not in definition.stages:
            return f"{expr!r}: no stage {parts[1]!r} in {definition.name}"
        if stage is not None and not stage.teardown and parts[1] not in _stage_ancestors(config, stage):
            return f"{expr!r}: {stage.id} must list {parts[1]} in after (directly or through another stage) to use its outputs"
        return None
    if ns == "components":
        if len(parts) < 3 or parts[2] != "outputs":
            return f"{expr!r}: use components.<name>.outputs.<name>"
        if parts[1] not in definition.depends_on:
            return f"{expr!r}: {definition.name} must list {parts[1]} in depends_on to use its outputs"
        return None
    if ns == "catalog":
        return None if parts[1:] == ["images"] else f"{expr!r}: only catalog.images exists"
    if ns == "paths":
        return None if parts[1:] == ["work_dir"] else f"{expr!r}: only paths.work_dir exists"
    return None


def check_static(env: Environment) -> list[str]:
    problems = []
    for config in env.enabled().values():
        definition = config.definition
        for stage in list(definition.stages.values()) + list(definition.teardown.values()):
            for expr in list(find(stage.spec)) + list(find(stage.when or "")):
                if problem := check_expr(env, config, expr, stage):
                    problems.append(f"{stage.id}: {problem}")
        for key in ("show", "hosts"):
            for label, entry in getattr(definition, key).items():
                for expr in find(entry):
                    if problem := check_expr(env, config, expr, None):
                        problems.append(f"{definition.name}.{key}.{label}: {problem}")
    return problems
