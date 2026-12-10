"""forms: component inputs as form fields, and back into an entry."""

from pathlib import Path

import pytest
import yaml

from suse_demo import forms, paths
from suse_demo.model import load_catalog, load_component

REPO = Path(__file__).resolve().parents[2]
BUNDLED = sorted(p.parent.name for p in paths.components_dir().glob("*/component.yaml"))
EXAMPLE = yaml.safe_load((REPO / "envs" / "example.yaml").read_text())


def definition(name: str):
    if name == "webserver":
        return load_component("webserver", REPO / "examples" / "components" / "webserver")
    return load_component(name)


@pytest.fixture(scope="module")
def catalog():
    return load_catalog()


@pytest.mark.parametrize("name", [*BUNDLED, "webserver"])
def test_every_component_is_a_form_that_defaults_to_nothing(name, catalog):
    component = definition(name)
    fields = forms.fields_for(component.inputs, catalog)
    assert {f.key for f in fields} == {k.split(".")[0] for k in component.inputs}
    values = forms.values_from_entry(fields, {})
    assert forms.entry_from_values(fields, values) == {}
    assert forms.problems({}, component.inputs, name, set(catalog)) == []


@pytest.mark.parametrize("name", [n for n, e in EXAMPLE["components"].items() if e])
def test_the_example_entries_round_trip(name, catalog):
    component = definition(name)
    fields = forms.fields_for(component.inputs, catalog)
    entry = EXAMPLE["components"][name]
    inputs = {k: v for k, v in entry.items() if k in {f.key for f in fields}}
    values = forms.values_from_entry(fields, inputs)
    assert forms.entry_from_values(fields, values, written=inputs) == inputs
    assert forms.merge_entry(entry, inputs, fields) == entry


def test_dotted_names_become_a_group(catalog):
    mlm = definition("mlm")
    server = next(f for f in forms.fields_for(mlm.inputs, catalog) if f.key == "server")
    assert server.group and server.kind == "object"
    assert [(c.key, c.path, c.kind, c.default) for c in server.children][:2] == [
        ("instance_type", ("server", "instance_type"), "string", "m6a.xlarge"),
        ("data_disk_size", ("server", "data_disk_size"), "int", 350),
    ]
    fields = forms.fields_for(mlm.inputs, catalog)
    values = forms.values_from_entry(fields, {})
    values["server"]["data_disk_size"] = 500
    assert forms.entry_from_values(fields, values) == {"server": {"data_disk_size": 500}}


def test_maps_of_objects_and_images(catalog):
    clients = next(f for f in forms.fields_for(definition("mlm").inputs, catalog) if f.key == "clients")
    assert clients.kind == "map" and clients.default == {}
    image = next(c for c in clients.value.children if c.key == "image")
    assert image.kind == "image" and image.required
    assert image.choices == ["sles-16.0", "sl-micro-6.1", "ubuntu-24.04", "al2023"]  # what the component allows
    assert image.arches["sles-16.0"] == ["x86_64", "arm64"] and image.names["sles-16.0"] == "SLES 16.0"
    assert [c.key for c in clients.value.children] == ["image", "instance_type", "ssh_user"]


def test_an_image_input_offers_every_catalog_image_unless_it_names_some(catalog):
    free = forms.fields_for({"os": {"type": "image"}}, catalog)[0]
    assert free.choices == sorted(catalog)
    harvester = next(f for f in forms.fields_for(definition("harvester").inputs, catalog) if f.key == "image")
    assert harvester.choices == ["suse-virtualization", "harvester"]


def test_an_input_only_with_a_component_is_asked_for_only_with_it(catalog):
    networking = forms.fields_for(definition("networking").inputs, catalog)
    assert [f.key for f in forms.visible(networking, ["networking", "rancher"])] == []
    assert [f.key for f in forms.visible(networking, ["networking", "harvester"])] == ["harvester_availability_zone"]
    grouped = forms.fields_for({"a.b": {"type": "string", "only_with": ["x"]}, "a.c": {"type": "string"}}, catalog)
    assert forms.shape(forms.visible(grouped, [])) == (("a", (("c", ()),)),)
    assert forms.visible(forms.fields_for({"a.b": {"type": "string", "only_with": ["x"]}}, catalog), []) == []


def test_lists_of_objects_and_free_maps(catalog):
    products = next(f for f in forms.fields_for(definition("mlm").inputs, catalog) if f.key == "products")
    assert products.kind == "list" and products.item.kind == "object"
    assert [c.key for c in products.item.children] == ["name", "arch"]
    charts = next(f for f in forms.fields_for(definition("appco").inputs, catalog) if f.key == "charts")
    values = next(c for c in charts.value.children if c.key == "values")
    assert values.kind == "map" and values.value is None  # anything goes: edited as YAML


def test_enums_carry_their_choices():
    fields = forms.fields_for({"size": {"type": "enum", "values": ["s", "m", "l"], "default": "m"}})
    assert fields[0].choices == ["s", "m", "l"]
    assert forms.entry_from_values(fields, {"size": "m"}) == {}
    assert forms.entry_from_values(fields, {"size": "l"}) == {"size": "l"}


def test_required_values_are_always_written_and_empty_text_never():
    fields = forms.fields_for({"name": {"type": "string"}, "note": {"type": "string", "optional": True}})
    assert [f.required for f in fields] == [True, False]
    assert forms.entry_from_values(fields, {"name": "x", "note": ""}) == {"name": "x"}


def test_problems_point_at_the_field(catalog):
    mlm = definition("mlm")
    found = forms.problems({"server": {"data_disk_size": "big"}, "clients": {"a": {"image": "nope"}}}, mlm.inputs, "mlm", set(catalog))
    paths_ = [path for path, _ in found]
    assert ("clients", "a", "image") in paths_ and ("server", "data_disk_size") in paths_
    assert any("not in the image catalog" in message for _, message in found)


def test_image_values_split_and_join():
    assert forms.split_image("sles-16.0:aarch64@ami-0123456789abcdef0") == ("sles-16.0", "arm64", "ami-0123456789abcdef0")
    assert forms.split_image("al2023") == ("al2023", None, None)
    assert forms.join_image("al2023", "arm64") == "al2023:arm64"
    assert forms.join_image(None) is None


def test_numbers_from_text():
    assert forms.parse_number("12", "int") == 12
    assert forms.parse_number("1.5", "number") == 1.5
    assert forms.parse_number("x", "int") is None and forms.parse_number("", "int") is None


def test_a_default_written_out_stays_when_editing(catalog):
    fields = forms.fields_for(definition("mlm").inputs, catalog)
    written = {"server": {"instance_type": "m6a.xlarge"}}
    values = forms.values_from_entry(fields, written)
    assert forms.entry_from_values(fields, values) == {}  # a new file leaves defaults out
    assert forms.entry_from_values(fields, values, written=written) == written  # an edit keeps what was there


def test_suggestion_extras_are_labelled_and_totalled_as_declared(tmp_path):
    (tmp_path / "s.yaml").write_text(
        yaml.safe_dump(
            [
                {"name": "a", "size_gb": 10, "cost": 1.25, "note": "first", "requires": ["b"], "tier": "gold"},
                {"name": "b", "size_gb": 2.5, "cost": 0.5},
                {"name": "c"},
            ]
        )
    )
    inputs = {
        "picks": {
            "type": "list",
            "suggestions": "s.yaml",
            "suggestion_extras": {
                "size_gb": {"label": "~{value} GB", "total": "about {value} GB"},
                "cost": {"label": "", "total": "${value}/h"},
                "missing": {"total": "never {value}"},
            },
            "items": {"type": "object", "properties": {"name": {"type": "string"}}},
        }
    }
    [f] = forms.fields_for(inputs, folder=tmp_path)
    a, b, c = f.suggestions
    # Declared labels follow their text, a blank one hides; anything undeclared is "key value"; note and requires are not extras.
    assert forms.extra_labels(f, a) == [("~10 GB", True), ("tier gold", False)]
    assert forms.extra_labels(f, c) == []
    # A total per declared key some suggestion has a number for, over what is ticked.
    assert forms.extra_totals(f, f.suggestions, [a, b]) == ["about 12.5 GB", "$1.75/h"]
    assert forms.extra_totals(f, f.suggestions, []) == ["about 0 GB", "$0/h"]
    assert forms.extra_totals(f, [c], [c]) == []
    assert forms.suggestion_value(f.item, a) == {"name": "a"}  # extras stay out of the file
