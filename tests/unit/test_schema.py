import json
from pathlib import Path

import jsonschema
import pytest
import yaml

from suse_demo import schema

REPO = Path(__file__).resolve().parents[2]


# --- The inputs type language ---------------------------------------------------


@pytest.mark.parametrize(
    ("spec", "expected"),
    [
        ({"type": "string"}, {"type": "string"}),
        ({"type": "int"}, {"type": "integer"}),
        ({"type": "number"}, {"type": "number"}),
        ({"type": "bool"}, {"type": "boolean"}),
        ({"type": "image"}, {"type": "string", "format": "demo-image"}),
        ({"type": "enum", "values": ["a", "b"]}, {"enum": ["a", "b"]}),
        ({"type": "list"}, {"type": "array"}),
        ({"type": "map"}, {"type": "object"}),
    ],
)
def test_field_schema_types(spec, expected):
    assert schema.field_schema(spec, "x") == expected


def test_field_schema_nests_items_and_values():
    spec = {"type": "map", "values": {"type": "list", "items": {"type": "int"}}}
    assert schema.field_schema(spec, "x") == {"type": "object", "additionalProperties": {"type": "array", "items": {"type": "integer"}}}


def test_min_max_mean_length_for_a_list_and_bounds_otherwise():
    assert schema.field_schema({"type": "list", "min": 1, "max": 3}, "x") == {"type": "array", "minItems": 1, "maxItems": 3}
    assert schema.field_schema({"type": "int", "min": 1, "max": 3}, "x") == {"type": "integer", "minimum": 1, "maximum": 3}


def test_optional_without_default_may_be_null():
    result = schema.field_schema({"type": "int", "optional": True, "description": "d"}, "x")
    assert result == {"anyOf": [{"type": "integer", "description": "d"}, {"type": "null"}], "description": "d"}


def test_optional_with_default_keeps_the_default():
    assert schema.field_schema({"type": "int", "optional": True, "default": 3}, "x") == {"type": "integer", "default": 3}


@pytest.mark.parametrize(
    ("spec", "message"),
    [
        ("string", "expected a mapping"),
        ({"type": "strng"}, "type must be one of"),
        ({"type": "string", "requried": True}, "unknown keys ['requried']"),
        ({"type": "enum"}, "non-empty 'values'"),
        ({"type": "enum", "values": []}, "non-empty 'values'"),
        ({"type": "list", "items": {"type": "nope"}}, "x.items: type must be"),
    ],
)
def test_field_schema_refuses_bad_definitions(spec, message):
    with pytest.raises(ValueError, match=message.replace("[", r"\[").replace("]", r"\]")):
        schema.field_schema(spec, "x")


def test_dotted_names_nest_and_required_follows_the_leaves():
    result = schema.object_schema(
        {
            "server.type": {"type": "string"},
            "server.size": {"type": "int", "default": 1},
            "extra.note": {"type": "string", "optional": True},
        },
        "c",
    )
    assert result["required"] == ["server"]
    assert result["properties"]["server"]["required"] == ["type"]
    # A group with nothing required may be left out, and defaults to {}.
    assert result["properties"]["extra"]["default"] == {}
    assert result["additionalProperties"] is False


def test_entry_schema_adds_the_reserved_keys():
    result = schema.component_entry_schema({"size": {"type": "int", "default": 1}}, "c")
    assert {"enabled", "source", "terraform_vars", "size"} <= set(result["properties"])
    assert result["properties"]["enabled"]["default"] is True


# --- Validation messages ---------------------------------------------------------


def _problems(instance, spec, catalog=("sles-16.0",)):
    return schema.validate(instance, spec, "where", set(catalog))


def test_unknown_key_lists_the_allowed_ones():
    spec = schema.object_schema({"a": {"type": "int"}, "b": {"type": "int", "default": 0}}, "c")
    assert _problems({"a": 1, "c": 2}, spec) == ["where: Additional properties are not allowed ('c' was unexpected) (allowed: a, b)"]


def test_type_errors_shorten_long_values():
    spec = {"type": "object", "properties": {"a": {"type": "integer"}}}
    [problem] = _problems({"a": "x" * 200}, spec)
    assert problem.startswith("where.a: 'xxx") and problem.endswith("… is not of type integer")
    assert len(problem) < 120


def test_optional_input_reports_the_real_problem_not_null():
    spec = schema.component_entry_schema({"size": {"type": "int", "optional": True}}, "c")
    assert _problems({"size": "big"}, spec) == ["where.size: 'big' is not of type integer"]


def test_image_problems_use_the_checks_own_words():
    spec = schema.component_entry_schema({"a": {"type": "image"}, "b": {"type": "image", "optional": True}}, "c")
    problems = _problems({"a": "sles-9", "b": "Not An Image"}, spec)
    assert problems == [
        "where.a: 'sles-9' is not in the image catalog; known: sles-16.0",
        "where.b: 'Not An Image' is not <image>[:<arch>][@<ami id>] (arch: x86_64, amd64, amd, arm64, aarch64 or arm)",
    ]


def test_an_image_input_can_name_the_images_it_takes():
    spec = schema.component_entry_schema({"os": {"type": "image", "images": ["sles-16.0", "sl-micro-6.1"]}}, "c")
    keys = {"sles-16.0", "sl-micro-6.1", "al2023"}
    assert schema.validate({"os": "sl-micro-6.1:arm64@ami-0123456789abcdef0"}, spec, "where", keys) == []
    assert schema.validate({"os": "al2023"}, spec, "where", keys) == ["where.os: 'al2023': this input takes sles-16.0, sl-micro-6.1"]
    with pytest.raises(ValueError, match="images must be a non-empty list"):
        schema.field_schema({"type": "image", "images": "sles-16.0"}, "where")
    with pytest.raises(ValueError, match="images is for an image input"):
        schema.field_schema({"type": "string", "images": ["sles-16.0"]}, "where")


def test_suggestion_extras_are_for_a_list_with_suggestions():
    item = {"type": "object", "properties": {"name": {"type": "string"}}}
    good = {
        "type": "list",
        "items": item,
        "suggestions": "s.yaml",
        "suggestion_extras": {"size_gb": {"label": "~{value} GB", "total": "{value} GB"}},
    }
    assert schema.field_schema(good, "where")["type"] == "array"
    with pytest.raises(ValueError, match="for a list input with suggestions"):
        schema.field_schema({k: v for k, v in good.items() if k != "suggestions"}, "where")
    with pytest.raises(ValueError, match="for a list input with suggestions"):
        schema.field_schema({"type": "string", "suggestions": "s.yaml", "suggestion_extras": {}}, "where")
    with pytest.raises(ValueError, match="its label and total texts"):
        schema.field_schema({**good, "suggestion_extras": {"size_gb": {"unit": "GB"}}}, "where")
    with pytest.raises(ValueError, match=r"\['name', 'note'\] are not extras"):
        schema.field_schema({**good, "suggestion_extras": {"name": {}, "note": {}}}, "where")


@pytest.mark.parametrize("image", ["sles-16.0", "sles-16.0:arm64", "sles-16.0:x86_64@ami-0123456789abcdef0", "sles-16.0@ami-01234567"])
def test_image_forms_accepted(image):
    spec = schema.component_entry_schema({"a": {"type": "image"}}, "c")
    assert _problems({"a": image}, spec) == []


def test_pattern_problems_use_the_description():
    [problem] = _problems({"name": "Has Caps"}, {"type": "object", "properties": {"name": schema.ENV_SCHEMA["properties"]["name"]}})
    assert "lowercase letters, digits and hyphens" in problem


# --- Defaults ----------------------------------------------------------------------


def test_apply_defaults_fills_nested_values_without_touching_the_input():
    spec = schema.object_schema({"a.b": {"type": "int", "default": 2}, "m": {"type": "map", "default": {}}}, "c")
    instance = {}
    assert schema.apply_defaults(instance, spec) == {"a": {"b": 2}, "m": {}}
    assert instance == {}


def test_apply_defaults_leaves_an_unset_optional_as_none():
    spec = schema.object_schema({"o": {"type": "object", "optional": True, "properties": {"x": {"type": "int", "default": 1}}}}, "c")
    assert schema.apply_defaults({"o": None}, spec) == {"o": None}
    assert schema.apply_defaults({"o": {}}, spec) == {"o": {"x": 1}}


def test_apply_defaults_reaches_list_items_and_map_values():
    spec = schema.object_schema(
        {
            "l": {"type": "list", "items": {"type": "object", "properties": {"x": {"type": "int", "default": 1}}}},
            "m": {"type": "map", "values": {"type": "object", "properties": {"y": {"type": "int", "default": 2}}}},
        },
        "c",
    )
    assert schema.apply_defaults({"l": [{}], "m": {"k": {}}}, spec) == {"l": [{"x": 1}], "m": {"k": {"y": 2}}}


# --- The environment file -----------------------------------------------------------


@pytest.mark.parametrize("name", ["a", "demo", "a1-b2", "abcdefghijk"])
def test_env_names_accepted(name):
    assert not _problems(name, schema.ENV_SCHEMA["properties"]["name"])


@pytest.mark.parametrize("name", ["", "1a", "a-", "A", "abcdefghijkl", "a_b"])
def test_env_names_refused(name):
    assert _problems(name, schema.ENV_SCHEMA["properties"]["name"])


@pytest.mark.parametrize(
    ("ref", "ok"), [("env:X_1", True), ("op://v/i/f", True), ("file:~/s", True), ("plaintext", False), ("env:1X", False)]
)
def test_secret_references(ref, ok):
    assert (not _problems({"s": ref}, schema.ENV_SCHEMA["properties"]["secrets"])) is ok


def test_example_environment_is_valid():
    raw = yaml.safe_load((REPO / "envs" / "example.yaml").read_text())
    assert schema.validate(raw, schema.ENV_SCHEMA, "example.yaml") == []


# --- component.yaml -------------------------------------------------------------------


def test_component_schema_is_valid_json_schema():
    jsonschema.Draft202012Validator.check_schema(schema.COMPONENT_SCHEMA)


def test_published_schema_matches_the_one_the_tool_uses():
    published = json.loads((REPO / "docs" / "component.schema.json").read_text())
    assert published == schema.COMPONENT_SCHEMA, "run: suse-demo component schema -o docs/component.schema.json"


@pytest.fixture
def minimal():
    return {"name": "c", "version": "1", "stages": {"s": {"action": {"script": {"run": "x"}}}}}


def test_minimal_component_is_valid(minimal):
    assert _problems(minimal, schema.COMPONENT_SCHEMA) == []


@pytest.mark.parametrize(
    ("change", "fragment"),
    [
        (
            lambda c: c["stages"]["s"]["action"].update(http={"url": "u"}),
            "Exactly one of terraform, ansible, script or http; found script, http",
        ),
        (lambda c: c["stages"]["s"].update(action={}), "found none"),
        (lambda c: c["stages"].update({"Bad": {"action": {"script": {"run": "x"}}}}), "a stage name is lowercase"),
        (lambda c: c["stages"]["s"].update(retry={"timeout": "6 hours"}), "a duration such as 30s"),
        (lambda c: c.update(secrets={"s": {"optional": True}}), "('optional' was unexpected) (allowed: description)"),
        (lambda c: c.update(quotas={"eip": 1}), "'eip' is not one of ['eips', 'vpcs']"),
        (lambda c: c.update(show={"X": {"path": "p"}}), "('path' was unexpected) (allowed: file)"),
        (lambda c: c.update(inputs={"x": {"type": "enum"}}), "'values' is a required property"),
        (lambda c: c.update(inputs={"x": {"type": "map", "values": ["a"]}}), "['a'] is not of type object"),
        (lambda c: c.update(inputs={"Bad": {"type": "int"}}), "does not match"),
        (lambda c: c.update(permissions={"ec2": ["ec2:RunInstances"]}), "does not match"),
    ],
)
def test_component_problems(minimal, change, fragment):
    change(minimal)
    problems = _problems(minimal, schema.COMPONENT_SCHEMA)
    assert len(problems) == 1, problems
    assert fragment in problems[0]


def test_a_misspelt_type_is_not_also_taken_for_an_enum(minimal):
    minimal["inputs"] = {"x": {"type": "list", "items": {"tpye": "int"}}}
    assert _problems(minimal, schema.COMPONENT_SCHEMA) == [
        "where.inputs.x.items: Additional properties are not allowed ('tpye' was unexpected) "
        "(allowed: default, description, images, items, max, min, only_with, optional, properties, suggest_from, suggestion_extras, suggestions, type, values)",
        "where.inputs.x.items: 'type' is a required property",
    ]
