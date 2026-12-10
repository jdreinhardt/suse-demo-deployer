import pytest
from builders import script_component

from suse_demo import refs
from suse_demo.errors import ValidationError
from suse_demo.secrets import Secret


def script(run="run.sh", **extra):
    return {"action": {"script": {"run": run, **extra}}}


@pytest.fixture
def env(workspace):
    workspace.component(script_component("base", {"make": script()}))
    workspace.component(
        script_component(
            "app",
            {
                "first": script(args=["${{ inputs.size }}"]),
                "second": {"after": ["first"], **script(args=["${{ stages.first.outputs.ip }}", "${{ components.base.outputs.vpc }}"])},
            },
            depends_on=["base"],
            inputs={
                "size": {"type": "int", "default": 2},
                "server.type": {"type": "string", "optional": True},
                "tags": {"type": "map", "default": {}},
            },
            secrets={"token": {"description": "t"}},
        )
    )
    return workspace.load(
        workspace.env({"base": {"src": "base"}, "app": {"src": "app", "tags": {"a": "b"}}}, secrets={"token": "env:TOKEN"})
    )


def context(env, stage_outputs=None, component_outputs=None):
    stage_outputs = stage_outputs or {}
    component_outputs = component_outputs or {}
    return refs.Context(
        env,
        env.components["app"],
        stage_outputs=lambda component, stage: stage_outputs.get(stage, {}),
        component_outputs=lambda name: component_outputs.get(name, {}),
        secret=lambda name: Secret(f"value-of-{name}"),
        work_dir="/work/app",
    )


def test_a_whole_reference_keeps_its_type(env):
    ctx = context(env, component_outputs={"base": {"vpc": {"id": "v-1", "cidrs": ["10.0.0.0/16"]}}})
    assert refs.resolve("${{ inputs.size }}", ctx) == 2
    assert refs.resolve("${{ inputs.tags }}", ctx) == {"a": "b"}
    assert refs.resolve(" ${{ components.base.outputs.vpc }} ", ctx) == {"id": "v-1", "cidrs": ["10.0.0.0/16"]}


def test_an_embedded_reference_is_formatted(env):
    ctx = context(env, stage_outputs={"first": {"ip": "10.0.0.5", "up": True, "list": [1]}})
    assert refs.resolve("https://${{ stages.first.outputs.ip }}:443", ctx) == "https://10.0.0.5:443"
    assert refs.resolve("x=${{ stages.first.outputs.up }}", ctx) == "x=true"
    assert refs.resolve("x=${{ stages.first.outputs.list }}", ctx) == "x=[1]"
    assert refs.resolve("x=${{ inputs.server.type }}", ctx) == "x="


def test_resolve_walks_maps_and_lists_and_leaves_other_values(env):
    ctx = context(env)
    assert refs.resolve({"a": ["${{ inputs.size }}", 3, None], "b": "plain"}, ctx) == {"a": [2, 3, None], "b": "plain"}


def test_secrets_stay_secret_inside_text(env):
    ctx = context(env)
    whole = refs.resolve("${{ secrets.token }}", ctx)
    embedded = refs.resolve("Bearer ${{ secrets.token }}", ctx)
    assert isinstance(whole, Secret) and isinstance(embedded, Secret)
    assert embedded == "Bearer value-of-token"
    assert "value-of" not in repr(embedded)


def test_unset_optional_input_and_env_keys_are_null(env):
    ctx = context(env)
    assert refs.resolve("${{ inputs.server.type }}", ctx) is None
    assert refs.resolve("${{ env.aws.profile }}", ctx) is None
    assert refs.resolve("${{ env.name }}", ctx) == "t1"


def test_a_missing_output_is_unavailable(env):
    with pytest.raises(refs.Unavailable, match="stage app.first has no ip"):
        refs.resolve("${{ stages.first.outputs.ip }}", context(env))


def test_lists_are_indexed_by_number(env):
    ctx = context(env, stage_outputs={"first": {"ips": ["a", "b"]}})
    assert refs.resolve("${{ stages.first.outputs.ips.1 }}", ctx) == "b"
    with pytest.raises(refs.Unavailable):
        refs.resolve("${{ stages.first.outputs.ips.2 }}", ctx)


def test_env_private_key_is_expanded(env):
    assert not refs.resolve("${{ env.aws.private_key }}", context(env)).startswith("~")


def test_find_lists_every_expression():
    assert list(refs.find({"a": "${{ x.y }} and ${{z}}", "b": ["${{ w }}"], "c": 1})) == ["x.y", "z", "w"]


@pytest.mark.parametrize(
    ("expr", "problem"),
    [
        ("inputs.size", None),
        ("inputs.server.type", None),
        ("inputs.tags.anything", None),
        ("inputs.sise", "inputs.sise is not an input (known: server, size, tags)"),
        ("inputs.server.kind", "inputs.server.kind is not an input (known: type)"),
        ("env.aws.region", None),
        ("env.aws.zone", "env.aws has keypair, private_key, profile, region"),
        ("env.nope", "env has name, aws, network, tags, state"),
        ("secrets.token", None),
        ("secrets.other", "declare the secret under secrets: in app/component.yaml"),
        ("stages.first.outputs.ip", None),
        ("stages.second.outputs.ip", "app.second must list second in after"),
        ("stages.first.ip", "use stages.<stage>.outputs.<name>"),
        ("stages.nope.outputs.x", "no stage 'nope' in app"),
        ("components.base.outputs.vpc", None),
        ("components.other.outputs.x", "app must list other in depends_on"),
        ("catalog.images", None),
        ("catalog.other", "only catalog.images exists"),
        ("paths.work_dir", None),
        ("nope.x", "unknown namespace 'nope'"),
        ("inputs.size | default", "is not a property path"),
    ],
)
def test_check_expr(env, expr, problem):
    config = env.components["app"]
    found = refs.check_expr(env, config, expr, config.definition.stages["second"])
    if problem is None:
        assert found is None
    else:
        assert found is not None and problem in found


def test_a_stage_may_use_outputs_of_a_stage_it_waits_for_indirectly(workspace):
    workspace.component(
        script_component(
            "chain",
            {"a": script(), "b": {"after": ["a"], **script()}, "c": {"after": ["b"], **script(args=["${{ stages.a.outputs.x }}"])}},
        )
    )
    workspace.load(workspace.env({"chain": {"src": "chain"}}))


def test_check_static_reports_every_bad_reference_together(workspace):
    workspace.component(
        script_component(
            "bad",
            {"a": script(args=["${{ inputs.nope }}", "${{ stages.a.outputs.self }}"])},
            show={"X": "${{ secrets.nope }}"},
        )
    )
    with pytest.raises(ValidationError) as caught:
        workspace.load(workspace.env({"bad": {"src": "bad"}}))
    text = "\n".join(caught.value.problems)
    assert "bad.a: inputs.nope is not an input" in text
    assert "bad.a: 'stages.a.outputs.self': bad.a must list a in after" in text
    assert "bad.show.X:" in text
