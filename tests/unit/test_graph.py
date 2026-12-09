import pytest
from builders import script_component

from suse_demo import graph
from suse_demo.errors import DemoError, ValidationError


def script(after=None, args=None, when=None):
    stage = {"action": {"script": {"run": "run.sh", **({"args": args} if args else {})}}}
    if after:
        stage["after"] = after
    if when:
        stage["when"] = when
    return stage


@pytest.fixture
def env(workspace):
    """net (vpc), dns (zone after vpc, ready: zone) and app, which uses net's
    outputs in 'infra', waits for dns.zone by name in 'config', and so needs
    nothing whole."""
    workspace.component(script_component("net", {"vpc": script(), "extra": script(after=["vpc"])}, ready="vpc"))
    workspace.component(script_component("dns", {"zone": script(), "records": script(after=["zone"])}, depends_on=["net"]))
    workspace.component(
        script_component(
            "app",
            {
                "infra": script(args=["${{ components.net.outputs.id }}"]),
                "config": script(after=["infra", "dns.zone"]),
            },
            depends_on=["net", "dns"],
        )
    )
    return workspace.load(workspace.env({"app": {"src": "app"}, "dns": {"src": "dns"}, "net": {"src": "net"}}))


def built(env, *names):
    return graph.build(env, graph.with_dependencies(env, names or env.components))


def test_with_dependencies_lists_dependencies_first(env):
    assert graph.with_dependencies(env, ["app"]) == ["net", "dns", "app"]
    assert graph.with_dependencies(env, ["dns"]) == ["net", "dns"]


def test_dependants(env):
    assert graph.dependants(env, ["net"]) == {"dns", "app"}
    assert graph.dependants(env, ["dns"]) == {"app"}
    assert graph.dependants(env, ["app"]) == set()


def test_stage_waits(env):
    g = built(env)
    assert g.deps["net.vpc"] == set()
    assert g.deps["net.extra"] == {"net.vpc"}
    # dns uses nothing of net's, so its first stage waits for net whole: its ready stage.
    assert g.deps["dns.zone"] == {"net.vpc"}
    # app.infra reads net's outputs: net's ready stage, not net.extra.
    assert g.deps["app.infra"] == {"net.vpc"}
    assert g.deps["app.config"] == {"app.infra", "dns.zone"}


def test_a_dependency_waited_for_by_name_is_not_also_waited_for_whole(env):
    # app names dns.zone, so dns.records (dns's ready stage) is not waited for.
    assert "dns.records" not in built(env).ancestors("app.config")


def test_topo_respects_every_wait(env):
    g = built(env)
    order = g.topo()
    for node, deps in g.deps.items():
        for dep in deps:
            assert order.index(dep) < order.index(node)


def test_waits_leaves_out_what_is_implied(env):
    waits = dict(graph.waits(built(env)))
    assert waits["app.config"] == ["app.infra", "dns.zone"]
    assert waits["net.extra"] == ["net.vpc"]


def test_teardown_order_is_dependants_first_each_in_reverse(env):
    g = built(env)
    order = graph.teardown_order(g, graph.with_dependencies(env, env.components))
    assert order == ["app.config", "app.infra", "dns.records", "dns.zone", "net.extra", "net.vpc"]


def test_restrict_drops_edges_to_removed_nodes(env):
    g = built(env).restrict({"app.config", "app.infra"})
    assert g.deps == {"app.infra": set(), "app.config": {"app.infra"}}


def test_a_cycle_inside_a_component_is_reported(workspace):
    workspace.component(script_component("loop", {"a": script(after=["b"]), "b": script(after=["a"])}))
    with pytest.raises(ValidationError, match="stage cycle: loop.a -> loop.b -> loop.a"):
        workspace.load(workspace.env({"loop": {"src": "loop"}}))


def test_a_component_cycle_is_reported(workspace):
    workspace.component(script_component("a", depends_on=["b"]))
    workspace.component(script_component("b", depends_on=["a"]))
    with pytest.raises(ValidationError, match="component cycle"):
        workspace.load(workspace.env({"a": {"src": "a"}, "b": {"src": "b"}}))


def test_after_a_stage_of_another_component_needs_depends_on(workspace):
    workspace.component(script_component("a"))
    workspace.component(script_component("b", {"s": script(after=["a.only"])}))
    with pytest.raises(ValidationError, match="after names 'a.only', but a is not in depends_on"):
        workspace.load(workspace.env({"a": {"src": "a"}, "b": {"src": "b"}}))


def test_after_an_unknown_stage_of_a_dependency(workspace):
    workspace.component(script_component("a"))
    workspace.component(script_component("b", {"s": script(after=["a.nope"])}, depends_on=["a"]))
    with pytest.raises(ValidationError, match="after names a.nope, but a has no stage 'nope'"):
        workspace.load(workspace.env({"a": {"src": "a"}, "b": {"src": "b"}}))


def test_a_disabled_or_missing_dependency_is_reported(workspace):
    workspace.component(script_component("a"))
    workspace.component(script_component("b", depends_on=["a"]))
    with pytest.raises(ValidationError, match="depends on a, which is disabled"):
        workspace.load(workspace.env({"a": {"src": "a", "enabled": False}, "b": {"src": "b"}}))
    with pytest.raises(ValidationError, match="depends on a, which the environment does not list"):
        workspace.load(workspace.env({"b": {"src": "b"}}))


def test_unknown_component_name(env):
    with pytest.raises(DemoError, match="nope is not in"):
        graph.with_dependencies(env, ["nope"])
