"""The stage graph.

Within a component, stages are ordered by `after`. Between components, each
stage waits only for what it needs:

- a stage that references `${{ components.X.outputs... }}` waits for X's
  `ready` stage;
- `after:` may name another component's stage as `X.stage`;
- a dependency that no stage of the component waits for either way is waited
  for the old way: the component's first stages (those with no `after` inside
  the component) wait for its `ready` stage.

So a stage that only needs the network can run while another dependency is
still being configured. `depends_on` still says which components must exist
for this one to: it decides what `up` brings along, what `down` refuses or
cascades, and teardown order, which stays whole-component (dependants first).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from . import refs
from .errors import DemoError

if TYPE_CHECKING:
    from .model import Component, Environment, Stage


@dataclass
class Graph:
    nodes: dict[str, Stage] = field(default_factory=dict)
    deps: dict[str, set[str]] = field(default_factory=dict)

    def topo(self) -> list[str]:
        order: list[str] = []
        state: dict[str, int] = {}

        def visit(node: str, path: list[str]) -> None:
            if state.get(node) == 2:
                return
            if state.get(node) == 1:
                cycle = path[path.index(node) :] + [node]
                raise DemoError(f"stage cycle: {' -> '.join(cycle)}")
            state[node] = 1
            for dep in sorted(self.deps[node]):
                visit(dep, path + [node])
            state[node] = 2
            order.append(node)

        for node in self.nodes:
            visit(node, [])
        return order

    def ancestors(self, node: str) -> set[str]:
        seen: set[str] = set()
        todo = list(self.deps[node])
        while todo:
            current = todo.pop()
            if current not in seen:
                seen.add(current)
                todo.extend(self.deps[current])
        return seen

    def restrict(self, keep: set[str]) -> Graph:
        return Graph(
            {k: v for k, v in self.nodes.items() if k in keep},
            {k: {d for d in v if d in keep} for k, v in self.deps.items() if k in keep},
        )


def with_dependencies(env: Environment, names: Iterable[str]) -> list[str]:
    """names plus everything they depend on, in dependency order."""
    order: list[str] = []

    def visit(name: str, path: list[str]) -> None:
        if name in order:
            return
        if name in path:
            raise DemoError(f"component cycle: {' -> '.join(path + [name])}")
        if name not in env.components:
            raise DemoError(f"{name} is not in {env.file}")
        for dep in env.components[name].definition.depends_on:
            visit(dep, path + [name])
        order.append(name)

    for name in names:
        visit(name, [])
    return order


def dependants(env: Environment, names: Iterable[str]) -> set[str]:
    """Components that depend on any of names, directly or not."""
    wanted = set(names)
    found: set[str] = set()
    changed = True
    while changed:
        changed = False
        for name, config in env.components.items():
            if name not in found and wanted.union(found) & set(config.definition.depends_on):
                found.add(name)
                changed = True
    return found - wanted


def split_after(entry: str) -> tuple[str | None, str]:
    """An `after` entry as (component, stage); component is None for a stage of the same component."""
    component, dot, stage = entry.partition(".")
    return (component, stage) if dot else (None, entry)


def cross_needs(definition: Component, stage: Stage) -> set[tuple[str, str | None]]:
    """What stage needs from other components: (component, stage name), with
    None for the component's ready stage (its outputs are referenced)."""
    needs: set[tuple[str, str | None]] = set()
    for entry in stage.after:
        component, name = split_after(entry)
        if component is not None:
            needs.add((component, name))
    for expr in list(refs.find(stage.spec)) + list(refs.find(stage.when or "")):
        parts = expr.split(".")
        if parts[0] == "components" and len(parts) > 1 and parts[1] in definition.depends_on:
            needs.add((parts[1], None))
    return needs


def build(env: Environment, components: Iterable[str]) -> Graph:
    components = list(components)
    graph = Graph()
    for name in components:
        definition = env.components[name].definition
        covered: set[str] = set()
        for stage in definition.stages.values():
            graph.nodes[stage.id] = stage
            deps = {f"{name}.{s}" for c, s in map(split_after, stage.after) if c is None}
            for dep, dep_stage in cross_needs(definition, stage):
                covered.add(dep)
                if dep not in components:
                    continue
                dep_def = env.components[dep].definition
                dep_stage = dep_stage or dep_def.ready
                if dep_stage not in dep_def.stages:
                    raise DemoError(f"{stage.id}: after names {dep}.{dep_stage}, but {dep} has no stage {dep_stage!r}")
                deps.add(f"{dep}.{dep_stage}")
            graph.deps[stage.id] = deps
        # Dependencies nothing above waits for: the first stages wait for them to be ready.
        for dep in definition.depends_on:
            if dep in covered or dep not in components:
                continue
            ready = f"{dep}.{env.components[dep].definition.ready}"
            for stage in definition.stages.values():
                if not any(c is None for c, _ in map(split_after, stage.after)):
                    graph.deps[stage.id].add(ready)
    return graph


def teardown_order(graph: Graph, components: list[str]) -> list[str]:
    """The order `down` destroys stages in: components in reverse dependency
    order (components lists dependencies first, as with_dependencies does),
    each component's stages in reverse. Stage-level waits between components
    do not change it: a component is gone before anything it depends on goes."""
    order = list(reversed(graph.topo()))
    return [sid for name in reversed(components) for sid in order if graph.nodes[sid].component == name]


def waits(graph: Graph) -> list[tuple[str, list[str]]]:
    """Each stage, in run order, with the stages it waits for, leaving out
    any that one of the others already waits for."""
    result = []
    for sid in graph.topo():
        implied = set().union(*(graph.ancestors(d) for d in graph.deps[sid]))
        result.append((sid, sorted(graph.deps[sid] - implied)))
    return result


def check(env: Environment) -> list[str]:
    try:
        names = with_dependencies(env, env.enabled())
        build(env, names).topo()
    except DemoError as exc:
        return [str(exc)]
    return []
