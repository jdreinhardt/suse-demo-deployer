from pathlib import Path

import pytest
from builders import script_component

from suse_demo import __version__
from suse_demo.errors import DemoError, ValidationError
from suse_demo.model import load_component, parse_duration, resolve_env_path, version_satisfies

REPO = Path(__file__).resolve().parents[2]


# --- Durations and versions ----------------------------------------------------


@pytest.mark.parametrize(
    ("text", "seconds"),
    [("30s", 30), ("2m", 120), ("6h", 21600), ("1h30m", 5400), ("1h2m3s", 3723), (" 5m ", 300), ("2d", 172800), ("1d12h", 129600)],
)
def test_parse_duration(text, seconds):
    assert parse_duration(text) == seconds


@pytest.mark.parametrize("text", ["", "5", "5 m", "1w", "m", "30m1h", "1h2d"])
def test_parse_duration_refuses(text):
    with pytest.raises(ValueError, match="is not a duration"):
        parse_duration(text)


@pytest.mark.parametrize(
    ("version", "spec", "ok"),
    [
        ("1.2.0", ">=1.2", True),
        ("1.1.9", ">=1.2", False),
        ("1.2.0", "1.2", True),
        ("1.2.1", "== 1.2", False),
        ("1.2.1", "!=1.2.0", True),
        ("1.5.0", "~> 1.2", True),
        ("2.0.0", "~> 1.2", False),
        ("1.2.9", "~> 1.2.3", True),
        ("1.3.0", "~> 1.2.3", False),
        ("1.2.2", "~> 1.2.3", False),
        ("1.4.0", ">= 1.2, < 1.4", False),
        ("1.3.9", ">= 1.2, < 1.4", True),
        ("0.1.0", ">=0.1", True),
        ("1.2", "v1.2.0", True),
    ],
)
def test_version_satisfies(version, spec, ok):
    assert version_satisfies(version, spec) is ok


@pytest.mark.parametrize(
    ("spec", "message"), [("~> 1", "needs at least major.minor"), ("about 1.2", "cannot read"), ("=>1.2", "cannot read")]
)
def test_version_satisfies_refuses(spec, message):
    with pytest.raises(ValueError, match=message):
        version_satisfies("1.2.0", spec)


def test_resolve_env_path():
    assert resolve_env_path("demo") == Path("envs/demo.yaml")
    assert resolve_env_path("other/demo.yaml") == Path("other/demo.yaml")
    assert resolve_env_path("demo.yml") == Path("demo.yml")


# --- Components ------------------------------------------------------------------


@pytest.mark.parametrize("name", sorted(p.parent.name for p in (REPO / "components").glob("*/component.yaml")))
def test_bundled_components_load(name):
    definition = load_component(name)
    assert definition.name == name
    assert definition.ready in definition.stages
    assert all(":" in action for action in definition.permissions)


def test_the_example_component_loads():
    definition = load_component("webserver", REPO / "examples" / "components" / "webserver")
    assert list(definition.stages) == ["server", "configure", "reachable"]


def problems_for(workspace, spec, files=None):
    folder = workspace.component(spec, files)
    with pytest.raises(ValidationError) as caught:
        load_component(spec.get("name", ""), folder)
    return caught.value.problems


def test_unknown_bundled_component_lists_the_known_ones():
    with pytest.raises(ValidationError, match=r"no such bundled component \(known: appco, .*networking"):
        load_component("nope")


@pytest.mark.parametrize(
    ("spec", "files", "fragment"),
    [
        (script_component("c", {"a": {"after": ["b"], "action": {"script": {"run": "run.sh"}}}}), None, "after names unknown stage 'b'"),
        (
            script_component("c", {"a": {"after": ["c.a"], "action": {"script": {"run": "run.sh"}}}}),
            None,
            "a stage of this component is just 'a'",
        ),
        (script_component("c", {"a": {"after": ["x."], "action": {"script": {"run": "run.sh"}}}}), None, "<component>.<stage>"),
        (script_component("c", ready="nope"), None, "ready names unknown stage 'nope'"),
        (script_component("c", requires_tool=">=999"), None, f"needs tool version >=999; this is {__version__}"),
        (script_component("c", inputs={"source": {"type": "string"}}), None, "inputs may not be called source"),
        (script_component("c", inputs={"x": {"type": "string", "min": "a"}}), None, "min"),
        (script_component("c", destroy={"only": {"action": {"script": {"run": "run.sh"}}}}), None, "same name as a stage"),
        (
            script_component("c", destroy={"d": {"before": ["nope"], "action": {"script": {"run": "run.sh"}}}}),
            None,
            "before names unknown stage",
        ),
    ],
)
def test_component_problems(workspace, spec, files, fragment):
    assert any(fragment in p for p in problems_for(workspace, spec, files)), problems_for(workspace, spec, files)


def test_missing_files_are_reported(workspace):
    spec = script_component(
        "c",
        {
            "t": {"action": {"terraform": {"module": "terraform"}}},
            "a": {"action": {"ansible": {"playbook": "site.yml"}}},
            "s": {"action": {"script": {"run": "go.sh"}}},
        },
    )
    folder = workspace.component(spec)
    for rel in ("terraform/main.tf", "site.yml", "go.sh"):
        (folder / rel).unlink()
    (folder / "terraform").rmdir()
    with pytest.raises(ValidationError) as caught:
        load_component("c", folder)
    text = "\n".join(caught.value.problems)
    assert "module 'terraform' is not a folder" in text
    assert "playbook 'site.yml' not found" in text
    assert "script 'go.sh' not found" in text


def test_folder_name_does_not_matter_for_an_external_component(workspace):
    folder = workspace.component(script_component("real"), folder="checkout-123")
    assert load_component("real", folder).name == "real"


def test_ready_defaults_to_the_last_stage(workspace):
    spec = script_component(
        "c", {"a": {"action": {"script": {"run": "run.sh"}}}, "b": {"after": ["a"], "action": {"script": {"run": "run.sh"}}}}
    )
    assert load_component("c", workspace.component(spec)).ready == "b"


def test_retry_and_teardown_fields(workspace):
    spec = script_component(
        "c",
        {"a": {"retry": {"timeout": "1h30m"}, "when": "${{ inputs.x }}", "action": {"script": {"run": "run.sh"}}}},
        inputs={"x": {"type": "bool", "default": True}},
        destroy={"d": {"before": ["a"], "best_effort": True, "action": {"script": {"run": "run.sh"}}}},
    )
    definition = load_component("c", workspace.component(spec))
    stage = definition.stages["a"]
    assert (stage.retry.timeout, stage.retry.interval) == (5400, 30)
    assert stage.when == "${{ inputs.x }}"
    teardown = definition.teardown["d"]
    assert teardown.teardown and teardown.best_effort and teardown.before == ["a"]


@pytest.mark.parametrize(
    ("requirements", "fragment"),
    [
        ("roles: [{name: x}]\n", "roles are not installed"),
        ("galaxy: 1\n", "unknown keys galaxy"),
        ("collections: [{version: 1}]\n", "collections[0] needs a name"),
        ("- a\n", "must be a mapping"),
        ("collections: [\n", "is not valid YAML"),
    ],
)
def test_requirements_problems(workspace, requirements, fragment):
    spec = script_component("c", {"p": {"action": {"ansible": {"playbook": "site.yml"}}}})
    assert any(fragment in p for p in problems_for(workspace, spec, {"requirements.yml": requirements}))


def test_requirements_without_a_playbook(workspace):
    problems = problems_for(workspace, script_component("c"), {"requirements.yml": "collections: [kubernetes.core]\n"})
    assert any("no stage runs a playbook" in p for p in problems)


def test_requirements_entries(workspace):
    spec = script_component("c", {"p": {"action": {"ansible": {"playbook": "site.yml"}}}})
    folder = workspace.component(spec, {"requirements.yml": "collections:\n  - kubernetes.core\n  - {name: a.b, version: 1.2.0}\n"})
    definition = load_component("c", folder)
    assert definition.collections == [{"name": "kubernetes.core"}, {"name": "a.b", "version": "1.2.0"}]
    assert definition.requirements == folder / "requirements.yml"


def test_permissions_are_flattened(workspace):
    spec = script_component("c", permissions={"ec2": ["RunInstances"], "iam": ["PassRole", "GetRole"]})
    assert load_component("c", workspace.component(spec)).permissions == ["ec2:RunInstances", "iam:PassRole", "iam:GetRole"]


# --- Environments --------------------------------------------------------------------


def test_inputs_get_defaults_and_terraform_vars_are_split_off(workspace):
    workspace.component(
        script_component("c", inputs={"size": {"type": "int", "default": 2}, "server.type": {"type": "string", "default": "t3"}})
    )
    env = workspace.load(workspace.env({"c": {"src": "c", "server": {}, "terraform_vars": {"x": 1}}}))
    config = env.components["c"]
    assert config.inputs == {"size": 2, "server": {"type": "t3"}}
    assert config.terraform_vars == {"x": 1}
    assert config.enabled


def test_disabled_components_stay_listed_but_not_enabled(workspace):
    workspace.component(script_component("c"))
    env = workspace.load(workspace.env({"c": {"src": "c", "enabled": False}}))
    assert "c" in env.components and env.enabled() == {}


def test_every_problem_is_reported_together(workspace):
    workspace.component(script_component("c", inputs={"size": {"type": "int"}}, secrets={"s": None}))
    with pytest.raises(ValidationError) as caught:
        workspace.load(workspace.env({"c": {"src": "c"}, "missing": {"src": "missing"}}))
    text = "\n".join(caught.value.problems)
    assert "components.c: 'size' is a required property" in text
    assert "missing" in text


def test_a_missing_secret_reference_is_reported(workspace):
    workspace.component(script_component("c", secrets={"token": {"description": "t"}}))
    with pytest.raises(ValidationError, match="needs secret 'token'; add it under secrets:"):
        workspace.load(workspace.env({"c": {"src": "c"}}))


def test_a_version_constraint_is_checked(workspace):
    workspace.component(script_component("c"))
    with pytest.raises(ValidationError, match=r"version '>=2' is not met by 1.0.0"):
        workspace.load(workspace.env({"c": {"src": "c", "version": ">=2"}}))
    workspace.load(workspace.env({"c": {"src": "c", "version": "~> 1.0"}}))


def test_only_aws_components_are_accepted(workspace):
    workspace.component(script_component("c", providers=["azure"]))
    with pytest.raises(ValidationError, match="supports \\['azure'\\], not aws"):
        workspace.load(workspace.env({"c": {"src": "c"}}))


def test_the_key_must_be_the_components_name(workspace):
    workspace.component(script_component("real"))
    with pytest.raises(ValidationError, match="the source holds component 'real'"):
        workspace.load(workspace.env({"other": {"src": "real"}}))


def test_a_file_that_is_not_a_mapping(workspace):
    path = workspace.root / "envs" / "bad.yaml"
    path.write_text("- a\n")
    with pytest.raises(DemoError, match="must be a mapping"):
        workspace.load(path)


def test_bundled_example_environment_loads(workspace):
    copy = workspace.root / "envs" / "example.yaml"
    copy.write_text((REPO / "envs" / "example.yaml").read_text())
    env = workspace.load(copy)
    assert {"networking", "mlm", "rancher"} <= set(env.enabled())


def test_a_missing_suggestions_file_is_reported_but_the_component_still_loads(workspace):
    from suse_demo.model import suggestion_problems

    spec = script_component("c", {"s": {"action": {"script": {"run": "go.sh"}}}})
    spec["inputs"] = {"names": {"type": "list", "optional": True, "items": {"type": "string"}, "suggestions": "names.yaml"}}
    folder = workspace.component(spec)
    definition = load_component("c", folder)  # only the wizard reads it, and does without
    assert ["suggestions file 'names.yaml' not found" in p for p in suggestion_problems(definition)] == [True]
    (folder / "names.yaml").write_text("- one\n")
    assert suggestion_problems(definition) == []


def test_component_validate_names_a_missing_suggestions_file(workspace):
    import shutil

    from driver import demo

    REPO = Path(__file__).resolve().parents[2]
    assert "mlm" in demo("component", "validate", str(REPO / "components" / "mlm")).output
    copy = workspace.root / "mlm"
    shutil.copytree(REPO / "components" / "mlm", copy)
    (copy / "products.yaml").unlink()
    assert "suggestions file 'products.yaml' not found" in demo("component", "validate", str(copy), expect=1).output


def test_component_validate_says_when_a_playbook_is_hashed_by_its_folder(workspace):
    import shutil

    from driver import demo

    REPO = Path(__file__).resolve().parents[2]
    assert "resume hash" not in demo("component", "validate", str(REPO / "components" / "mlm")).output
    copy = workspace.root / "mlm"
    shutil.copytree(REPO / "components" / "mlm", copy)
    playbook = copy / "ansible" / "mlm-clients.yml"
    playbook.write_text(playbook.read_text().replace("role: mlm-clients", 'role: "{{ which }}"'))
    shown = " ".join(demo("component", "validate", str(copy)).output.split())
    assert "! register: mlm-clients.yml names a templated role" in shown, shown
    assert "covers all of ansible/" in shown
