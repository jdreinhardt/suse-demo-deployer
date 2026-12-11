"""The wizard and the home screen, driven headless with Textual's Pilot.
Lookups are stubbed: offline unless a test says otherwise."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
import yaml
from builders import script_component
from textual.widgets import Button, DataTable, Input, Select, SelectionList

from suse_demo import lookups
from suse_demo.model import load_environment
from suse_demo.tui.app import DemoApp
from suse_demo.tui.fields import EntryTable, FieldInput, Form
from suse_demo.tui.modals import EntryEditor

REPO = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    for name in ("profiles", "regions", "state_buckets", "public_ip"):
        monkeypatch.setattr(lookups, name, lambda *a, **k: None)
    monkeypatch.setattr(lookups, "key_pairs", lambda *a, **k: None)


def wizard_app(**kwargs) -> DemoApp:
    return DemoApp(start="wizard", envs=Path("envs"), **kwargs)


async def fill(pilot, **values: str) -> None:
    for wid, value in values.items():
        pilot.app.screen.query_one(f"#{wid}", Input).value = value
    await pilot.pause()


async def press(pilot, button: str) -> None:
    """Presses a button on the current screen. (Two pilot clicks in a row on
    one spot would count as a double click, which a button ignores.)"""
    pilot.app.screen.query_one(f"#{button}", Button).press()
    await pilot.pause()


async def next_step(pilot, wait: float = 10) -> str:
    """Presses Next and waits for the wizard to settle: on the next step, or
    on this one with its problems shown. Leaving the components step awaits
    mounting each component's page, which a single pause does not cover on
    a slow machine."""
    wizard = pilot.app.screen
    before = wizard.step
    await press(pilot, "next")
    for _ in range(int(wait / 0.05)):
        if not wizard.moving and (wizard.step != before or problems(wizard)):
            break
        await pilot.pause(0.05)
    return wizard.steps[wizard.step]


async def to_review(pilot) -> None:
    wizard = pilot.app.screen
    while wizard.steps[wizard.step] != "review":
        before = wizard.step
        await next_step(pilot)
        assert wizard.step == before + 1, f"stuck on {wizard.steps[before]}: {problems(wizard)}"
    await pilot.app.workers.wait_for_complete()
    await pilot.pause()


def problems(screen) -> list[str]:
    return [str(label.render()) for label in screen.query(".error") if str(label.render())]


async def test_a_new_environment_from_bundled_components(workspace):
    app = wizard_app(new_name="fresh")
    async with app.run_test(size=(140, 60)) as pilot:
        wizard = app.screen
        await fill(pilot, keypair="demo-key", private_key="~/.ssh/demo-key.pem")
        assert await next_step(pilot) == "network"
        await fill(pilot, domain="fresh.internal", admin_cidrs="203.0.113.4/32")
        wizard.query_one("#backend", Select).value = "local"
        await pilot.pause()
        assert not wizard.query_one("#bucket-field").display  # no bucket for local state
        assert await next_step(pilot) == "components"
        listed = wizard.query_one(SelectionList)
        listed.deselect_all()
        listed.select("liz")  # needs rancher, which needs networking
        await pilot.pause()
        assert set(listed.selected) == {"liz", "rancher", "networking"}
        await next_step(pilot)
        assert wizard.steps[3:-2] == ["c-rancher", "c-liz"]  # networking asks for nothing without harvester
        await to_review(pilot)
        assert "check out" in str(wizard.query_one("#review-check").render())
        await press(pilot, "write")
    written = Path("envs/fresh.yaml")
    assert app.written == written
    text = written.read_text()
    assert text.startswith("# An environment")
    assert "# Rancher Prime server" in text  # each component's description as a comment
    env = load_environment(written, check=True)
    assert set(env.components) == {"networking", "rancher", "liz"}
    assert env.state["backend"] == "local"
    data = yaml.safe_load(text)
    assert data["secrets"] == {"bedrock_token": "env:BEDROCK_TOKEN"}  # liz's, as a reference
    assert data["components"]["rancher"] == {}  # defaults are left out


async def test_basics_are_checked_before_moving_on(workspace):
    Path("envs/taken.yaml").write_text("name: taken\n")
    app = wizard_app(new_name="taken")
    async with app.run_test(size=(140, 60)) as pilot:
        wizard = app.screen
        assert await next_step(pilot) == "basics"
        found = problems(wizard)
        assert any("already exists" in p for p in found) and any("key pair" in p for p in found)
        await fill(pilot, name="Bad_Name", keypair="k", private_key="k.pem")
        assert await next_step(pilot) == "basics"
        assert any("lowercase" in p for p in problems(wizard))
        await fill(pilot, name="ok")
        assert await next_step(pilot) == "network"
        await fill(pilot, domain="d.internal", admin_cidrs="203.0.113.4/32, 10.0.0.300")
        assert await next_step(pilot) == "network"
        assert any("10.0.0.300" in p for p in problems(wizard)) and any("bucket" in p for p in problems(wizard))


async def test_lookups_offer_key_files_and_this_address(workspace, monkeypatch):
    monkeypatch.setattr(lookups, "key_pairs", lambda profile, region: [("demo-key", "/home/me/.ssh/demo-key.pem"), ("other", None)])
    monkeypatch.setattr(lookups, "regions", lambda profile: ["eu-west-1", "us-east-2"])
    monkeypatch.setattr(lookups, "public_ip", lambda: "198.51.100.7")
    app = wizard_app(new_name="looked")
    async with app.run_test(size=(140, 60)) as pilot:
        wizard = app.screen
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert "demo-key, other" in str(wizard.query_one("#keypair-hint").render())
        await fill(pilot, keypair="demo-key")
        assert wizard.query_one("#private_key", Input).value == "/home/me/.ssh/demo-key.pem"
        assert await next_step(pilot) == "network"
        await press(pilot, "my-ip")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert wizard.query_one("#admin_cidrs", Input).value == "198.51.100.7/32"


async def test_a_map_entry_is_added_through_its_dialog(workspace):
    app = wizard_app(new_name="clusters")
    async with app.run_test(size=(160, 70)) as pilot:
        wizard = app.screen
        await fill(pilot, keypair="k", private_key="k.pem")
        await next_step(pilot)
        await fill(pilot, domain="c.internal", admin_cidrs="203.0.113.4/32", bucket="c-tf-state")
        await next_step(pilot)
        wizard.query_one(SelectionList).select("rancher")
        await pilot.pause()
        assert await next_step(pilot) == "c-rancher"
        table = wizard.query_one("#form-rancher").query_one(EntryTable)
        table.query_one(".add", Button).press()
        await pilot.pause()
        dialog = app.screen
        assert isinstance(dialog, EntryEditor)
        dialog.query_one("#entry-key", Input).value = "edge"
        inputs = {f.field.key: f for f in dialog.query(FieldInput)}
        inputs["distro"].query_one(Select).value = "k3s"
        inputs["node_count"].query_one(Input).value = "1"
        await pilot.pause()
        await press(pilot, "save")
        assert app.screen is wizard
        assert table.value == {
            "k3s-demo": {"distro": "k3s"},
            "rke2-demo": {"distro": "rke2"},
            "edge": {"distro": "k3s", "node_count": 1},
        }  # the defaults, and one more
        await to_review(pilot)
        await press(pilot, "write")
    data = yaml.safe_load(Path("envs/clusters.yaml").read_text())
    assert data["components"]["rancher"]["clusters"]["edge"] == {"distro": "k3s", "node_count": 1}


async def test_a_component_page_shows_problems_by_field(workspace):
    app = wizard_app(new_name="mlmprob")
    async with app.run_test(size=(160, 70)) as pilot:
        wizard = app.screen
        await fill(pilot, keypair="k", private_key="k.pem")
        await next_step(pilot)
        await fill(pilot, domain="c.internal", admin_cidrs="203.0.113.4/32", bucket="c-tf-state")
        await next_step(pilot)
        wizard.query_one(SelectionList).select("mlm")
        await pilot.pause()
        assert await next_step(pilot) == "c-mlm"
        form = wizard.query_one("#form-mlm", Form)
        disk = next(f for f in form.query(FieldInput) if f.field.path == ("server", "data_disk_size"))
        disk.query_one(Input).value = "lots"
        await pilot.pause()
        assert await next_step(pilot) == "c-mlm"
        assert str(disk.query_one(".error").render())  # shown under that field


async def test_editing_changes_only_what_changed(workspace):
    example = Path("envs/example.yaml")
    shutil.copy(REPO / "envs" / "example.yaml", example)
    before = example.read_text()
    app = wizard_app(env_name=str(example))
    async with app.run_test(size=(160, 70)) as pilot:
        wizard = app.screen
        assert wizard.query_one("#name", Input).disabled  # the name is the environment's identity
        await fill(pilot, region="eu-west-1")
        await to_review(pilot)
        review = str(wizard.query_one("#review-check").render())
        await press(pilot, "write")
    after = example.read_text()
    assert len(before.splitlines()) == len(after.splitlines()), review
    changed = [(a, b) for a, b in zip(before.splitlines(), after.splitlines(), strict=True) if a != b]
    assert changed == [("  region: us-east-2", "  region: eu-west-1")]


async def test_cancel_writes_nothing(workspace):
    app = wizard_app(new_name="gone")
    async with app.run_test(size=(140, 60)) as pilot:
        await pilot.press("escape")
        await pilot.pause()
    assert app.written is None and not Path("envs/gone.yaml").exists()


def shown_text(widget) -> str:
    """What a Static shows, as plain text, whatever renderable it holds."""
    import io

    from rich.console import Console

    console = Console(width=200, file=io.StringIO(), record=True)
    console.print(widget.content)
    return console.export_text()


async def test_home_lists_environments_and_their_problems(workspace):
    workspace.env({"networking": {}}, name="alpha")
    Path("envs/a-file.yaml").write_text(Path("envs/alpha.yaml").read_text().replace("name: alpha", "name: zulu"))
    Path("envs/broken.yaml").write_text("name: [oops\n")
    app = DemoApp(start="home", envs=Path("envs"))
    async with app.run_test(size=(140, 40)) as pilot:
        await app.workers.wait_for_complete()
        await pilot.pause()
        table = app.screen.query_one(DataTable)
        rows = [[str(c) for c in table.get_row_at(i)] for i in range(table.row_count)]
        buttons = {b: app.screen.query_one(f"#{b}", Button).disabled for b in ("open", "edit", "up", "down", "sweep", "new")}
        detail = shown_text(app.screen.query_one("#env-stages"))
        await pilot.press("down")
        await pilot.pause()
        broken_detail = shown_text(app.screen.query_one("#env-stages"))
        broken_buttons = {b: app.screen.query_one(f"#{b}", Button).disabled for b in ("open", "edit", "up", "down", "sweep", "new")}
        await press(pilot, "quit")
    assert [r[0] for r in rows] == ["alpha", "broken.yaml", "zulu"]  # by name, not by file
    assert rows[0][1] == "not deployed"
    assert buttons == {"open": False, "edit": False, "up": False, "down": True, "sweep": False, "new": False}  # nothing to take down
    assert "alpha" in detail and "vpc" in detail  # the highlighted one's stages
    assert rows[1][1]  # the problem, in the status column
    assert "does not load" in broken_detail
    assert broken_buttons == {"open": True, "edit": False, "up": True, "down": True, "sweep": True, "new": False}
    assert not app.is_running  # Quit


def test_the_commands(workspace):
    import subprocess
    import sys

    from driver import demo

    assert "No environment file envs/nope.yaml" in demo("edit", "-e", "nope", expect=1).output
    listed = demo("--help").output
    assert all(f"  {name} " in listed for name in ("ui", "new", "edit"))
    # The CLI starts without Textual; only ui, new and edit load it.
    code = "import sys, suse_demo.cli; sys.exit('textual' in sys.modules)"
    assert subprocess.run([sys.executable, "-c", code]).returncode == 0


async def test_coming_back_to_the_secrets_step_keeps_what_was_typed(workspace):
    app = wizard_app(new_name="again")
    async with app.run_test(size=(140, 60)) as pilot:
        wizard = app.screen
        await fill(pilot, keypair="k", private_key="k.pem")
        await next_step(pilot)
        await fill(pilot, domain="again.internal", admin_cidrs="203.0.113.4/32")
        wizard.query_one("#backend", Select).value = "local"
        await next_step(pilot)
        listed = wizard.query_one(SelectionList)
        listed.deselect_all()
        listed.select("mlm")
        await pilot.pause()
        while wizard.steps[wizard.step] != "secrets":
            await next_step(pilot)
        await fill(pilot, **{"secret-scc_username": "env:MY_SCC_USER"})
        await press(pilot, "back")
        assert await next_step(pilot) == "secrets"  # built again, without clashing ids
        assert wizard.query_one("#secret-scc_username", Input).value == "env:MY_SCC_USER"
        assert len(wizard.query("#secret-fields Input")) == 2


async def test_a_blank_optional_number_is_not_marked_invalid(workspace):
    from suse_demo import forms

    optional = forms.Field("db_disk_size", ("db_disk_size",), "int", optional=True)
    required = forms.Field("size", ("size",), "int")
    app = wizard_app(new_name="blank")
    async with app.run_test(size=(140, 60)) as pilot:
        form = Form([optional, required], {})
        await app.screen.mount(form)
        await pilot.pause()
        boxes = {i.field.key: i.query_one(Input) for i in form.query(FieldInput)}
        blank_ok = lambda box: (result := box.validate("")) is None or result.is_valid  # noqa: E731 - None: not checked
        assert blank_ok(boxes["db_disk_size"])
        assert not blank_ok(boxes["size"])


async def test_tags_are_key_and_value_boxes(workspace):
    from suse_demo.tui.fields import KeyValues

    app = wizard_app(new_name="tagged")
    async with app.run_test(size=(140, 60)) as pilot:
        wizard = app.screen
        await fill(pilot, keypair="k", private_key="k.pem")
        tags = wizard.query_one("#tags", KeyValues)
        row = tags.query(".pair").last()
        row.query_one(".pair-key", Input).value = "Owner"
        row.query_one(".pair-value", Input).value = "me"
        tags.query_one(".add-pair", Button).press()
        await pilot.pause()
        row = tags.query(".pair").last()
        row.query_one(".pair-value", Input).value = "no key"
        assert await next_step(pilot) == "basics"
        assert any("'no key' has no key" in p for p in problems(wizard))
        row.query_one(".remove-pair", Button).press()
        await pilot.pause()
        assert await next_step(pilot) == "network"
        assert wizard.raw["tags"] == {"Owner": "me"}


async def test_pages_follow_the_components_chosen(workspace):
    """networking's Harvester zone is asked for only with harvester; image
    lists offer what the component takes, by the catalog's names."""
    from suse_demo.tui.fields import ImageInput

    app = wizard_app(new_name="hv")
    async with app.run_test(size=(160, 70)) as pilot:
        wizard = app.screen
        await fill(pilot, keypair="k", private_key="k.pem")
        await next_step(pilot)
        await fill(pilot, domain="hv.internal", admin_cidrs="203.0.113.4/32", bucket="hv-tf-state")
        await next_step(pilot)
        listed = wizard.query_one(SelectionList)
        listed.select("harvester")
        await pilot.pause()
        await next_step(pilot)
        assert wizard.steps[3:-2] == ["c-networking", "c-rancher", "c-harvester"]
        assert [f.field.key for f in wizard.query_one("#form-networking").query(FieldInput)] == ["harvester_availability_zone"]
        image = wizard.query_one("#form-harvester").query_one(ImageInput)
        names = image.query_one(".image-name", Select)
        assert [str(prompt) for prompt, _ in names._options[1:]] == [
            "SUSE Virtualization (suse-virtualization)",
            "Harvester (upstream) (harvester)",
        ]
        await press(pilot, "back")
        listed.deselect("harvester")
        await pilot.pause()
        await next_step(pilot)
        assert wizard.steps[3:-2] == ["c-rancher"]
        assert not wizard.query("#step-c-networking") and not wizard.query("#step-c-harvester")


async def to_component(pilot, name: str, *also: str) -> None:
    wizard = pilot.app.screen
    await fill(pilot, keypair="k", private_key="k.pem")
    await next_step(pilot)
    await fill(pilot, domain="c.internal", admin_cidrs="203.0.113.4/32", bucket="c-tf-state")
    await next_step(pilot)
    for each in (name, *also):
        wizard.query_one(SelectionList).select(each)
    await pilot.pause()
    while wizard.steps[wizard.step] != f"c-{name}":
        await next_step(pilot)


async def test_several_clients_at_once_named_after_the_image(workspace):
    from suse_demo.tui.fields import ImageInput

    app = wizard_app(new_name="many")
    async with app.run_test(size=(160, 70)) as pilot:
        wizard = app.screen
        await to_component(pilot, "mlm")
        clients = next(f for f in wizard.query_one("#form-mlm").query(FieldInput) if f.field.key == "clients")
        table = clients.query_one(EntryTable)
        table.data = {"sles-16-0-1": {"image": "sles-16.0"}}

        async def add(name: str, count: str, image: str | None) -> EntryEditor:
            table.query_one(".add", Button).press()
            await pilot.pause()
            dialog = app.screen
            dialog.query_one("#entry-key", Input).value = name
            dialog.query_one("#entry-count", Input).value = count
            if image:
                dialog.query_one(ImageInput).query_one(".image-name", Select).value = image
            await pilot.pause()
            await press(pilot, "save")
            return dialog

        dialog = await add("", "2", None)  # nothing to name them after
        assert "a name is needed" in str(dialog.query_one("#entry-key-error").render())
        await press(pilot, "cancel")
        await add("", "2", "sles-16.0")
        await add("web", "2", "al2023")
        await add("db", "1", "ubuntu-24.04")
        assert list(table.value) == ["sles-16-0-1", "sles-16-0-2", "sles-16-0-3", "web-1", "web-2", "db"]
        assert table.value["web-2"] == {"image": "al2023"}


async def test_products_are_picked_from_a_list_with_their_sizes(workspace):
    from suse_demo.tui.fields import PickList

    app = wizard_app(new_name="prods")
    async with app.run_test(size=(160, 70)) as pilot:
        wizard = app.screen
        await to_component(pilot, "mlm")
        products = wizard.query_one("#form-mlm").query_one(PickList)
        listed = products.query_one(SelectionList)
        names = [c["name"] for c in products.choices]
        assert "SUSE Linux Enterprise Server 15 SP7 x86_64" in names
        assert sorted(products.choices[i]["name"] for i in listed.selected) == sorted(names[:4])  # the default
        assert "about 309 GB" in str(products.query_one(".pick-total").render())
        assert "~43 GB" in str(products._label(names.index("SUSE Linux Enterprise Server 16.0 x86_64")))  # as mlm declares it
        listed.deselect(names.index("Amazon Linux 2023 x86_64"))
        await pilot.pause()
        assert "about 144 GB" in str(products.query_one(".pick-total").render())
        assert all(set(v) == {"name", "arch"} for v in products.value)  # sizes and notes stay out of the file
        await next_step(pilot)
        assert [p["name"] for p in wizard.raw["components"]["mlm"]["products"]] == [
            "SUSE Linux Micro 6.1 x86_64",
            "Ubuntu 24.04",
            "SUSE Linux Enterprise Server 16.0 x86_64",
        ]


async def test_appco_offers_the_clusters_the_other_pages_define(workspace):
    from suse_demo.tui.fields import PickList

    app = wizard_app(new_name="apps")
    async with app.run_test(size=(160, 70)) as pilot:
        wizard = app.screen
        await to_component(pilot, "rancher", "appco", "eks")
        assert wizard.steps[3:-2] == ["c-rancher", "c-eks", "c-appco"]  # appco after what it offers from
        clusters = next(f for f in wizard.query_one("#form-rancher").query(FieldInput) if f.field.key == "clusters")
        clusters.query_one(EntryTable).data = {"edge": {"distro": "k3s", "node_count": 1}}
        await next_step(pilot)
        name = next(f for f in wizard.query_one("#form-eks").query(FieldInput) if f.field.key == "rancher_name")
        name.query_one(Input).value = "big-eks"
        assert await next_step(pilot) == "c-appco"
        pick = next(f for f in wizard.query_one("#form-appco").query(FieldInput) if f.field.key == "clusters").query_one(PickList)
        assert pick.choices == ["edge", "big-eks"]
        assert pick.value is None  # none ticked: every downstream cluster
        pick.query_one(SelectionList).select(1)
        await next_step(pilot)
        assert wizard.raw["components"]["appco"]["clusters"] == ["big-eks"]


async def test_a_secret_typed_as_a_value_is_kept_in_a_file_on_write(workspace, tmp_path, monkeypatch):
    from suse_demo.secrets import SecretResolver
    from suse_demo.tui.wizard import is_value

    assert [is_value(t) for t in ("", "e", "env:X", "op:", "op://v/i/f", "file:~/x", "s3cr3t", "envy")] == [
        False,
        False,
        False,
        False,
        False,
        False,
        True,
        True,
    ]
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    app = wizard_app(new_name="keep")
    async with app.run_test(size=(160, 70)) as pilot:
        wizard = app.screen
        await to_component(pilot, "liz")
        while wizard.steps[wizard.step] != "secrets":
            await next_step(pilot)
        box = wizard.query_one("#secret-bedrock_token", Input)
        assert not box.password  # env:BEDROCK_TOKEN, a reference
        box.value = "s3cr3t-value"
        await pilot.pause()
        assert box.password  # the value itself: hidden
        assert "kept in" in str(wizard.query_one("#secret-status-bedrock_token").render())
        await to_review(pilot)
        assert "check out" in str(wizard.query_one("#review-check").render())  # the file is not there yet, and need not be
        shown = str(wizard.query_one("#review-text").render())
        assert "s3cr3t-value" not in shown and "s3cr3t-value" not in yaml.safe_dump(wizard.raw)
        stored = tmp_path / "config" / "suse-demo" / "secrets" / "keep" / "bedrock_token"
        assert not stored.exists()  # not until Write
        await press(pilot, "write")
    ref = yaml.safe_load(Path("envs/keep.yaml").read_text())["secrets"]["bedrock_token"]
    assert ref in (f"file:{stored}", f"file:~/{stored.relative_to(Path.home()) if stored.is_relative_to(Path.home()) else ''}")
    assert stored.read_text() == "s3cr3t-value"
    assert stored.stat().st_mode & 0o777 == 0o600 and stored.parent.stat().st_mode & 0o777 == 0o700
    assert "s3cr3t-value" not in Path("envs/keep.yaml").read_text()
    assert SecretResolver({"bedrock_token": ref}).get("bedrock_token") == "s3cr3t-value"


async def test_a_component_that_does_not_load_is_listed_with_why(workspace, monkeypatch):
    from suse_demo.errors import ValidationError
    from suse_demo.tui import wizard as wizard_mod

    real = wizard_mod.load_component

    def load(name, *args, **kwargs):
        if name == "mlm":
            raise ValidationError(["mlm/component.yaml: something is off"])
        return real(name, *args, **kwargs)

    monkeypatch.setattr(wizard_mod, "load_component", load)
    app = wizard_app(new_name="broke")
    async with app.run_test(size=(160, 60)) as pilot:
        wizard = app.screen
        listed = wizard.query_one(SelectionList)
        option = listed.get_option_at_index(wizard.order.index("mlm"))
        assert "does not load" in str(option.prompt) and "something is off" in str(option.prompt)
        assert wizard.broken == {"mlm": "mlm/component.yaml: something is off"}
        await pilot.pause()


def nav_steps(wizard) -> list[str]:
    from textual.widgets import OptionList

    nav = wizard.query_one("#step-nav", OptionList)
    return [nav.get_option_at_index(i).id for i in range(nav.option_count)]


async def nav_to(pilot, step: str) -> str:
    """Picks a step in the sidebar, as a click or Enter on it would."""
    from textual.widgets import OptionList

    wizard = pilot.app.screen
    nav = wizard.query_one("#step-nav", OptionList)
    nav.highlighted = nav.get_option_index(step)
    nav.action_select()
    for _ in range(5):
        await pilot.pause()
    return wizard.steps[wizard.step]


async def test_the_sidebar_jumps_to_any_step_checking_those_between(workspace):
    app = wizard_app(new_name="nav")
    async with app.run_test(size=(160, 60)) as pilot:
        wizard = app.screen
        assert nav_steps(wizard) == ["basics", "network", "components", "secrets", "review"]
        assert await nav_to(pilot, "review") == "basics"  # the key pair is missing: stopped here
        assert "key pair: needed" in " ".join(problems(wizard))

        await fill(pilot, keypair="k", private_key="k.pem")
        assert await nav_to(pilot, "components") == "network"  # basics passed; network has gaps
        await fill(pilot, domain="c.internal", admin_cidrs="203.0.113.4/32", bucket="c-tf-state")
        assert await nav_to(pilot, "components") == "components"

        wizard.query_one(SelectionList).select("rancher")
        await pilot.pause()
        assert "c-rancher" in nav_steps(wizard)  # what is ticked shows before Next
        assert "step 3 of 6" in str(wizard.query_one("#step-title").render())
        assert await nav_to(pilot, "c-rancher") == "c-rancher"
        assert {"basics", "network", "components"} <= wizard.passed

        assert await nav_to(pilot, "basics") == "basics"  # back: nothing checked
        assert await nav_to(pilot, "review") == "review"
        assert wizard.query_one("#write", Button).disabled is False


async def test_an_edit_shows_its_component_pages_in_the_sidebar_from_the_start(workspace):
    shutil.copy(REPO / "envs" / "example.yaml", "envs/ex.yaml")
    app = wizard_app(env_name="envs/ex.yaml")
    async with app.run_test(size=(160, 60)) as pilot:
        steps = nav_steps(app.screen)
        assert steps[:3] == ["basics", "network", "components"] and steps[-2:] == ["secrets", "review"]
        assert "c-mlm" in steps and "c-rancher" in steps and "c-liz" not in steps  # liz is switched off
        assert await nav_to(pilot, "c-mlm") == "c-mlm"


async def test_check_with_aws_runs_validates_checks_on_the_unwritten_file(workspace, tmp_path, monkeypatch):
    """The review's Check with AWS: suse-demo validate's checks on the text as it
    would be written, AWS stubbed here. A pasted secret is not there to check
    yet, so it is left out rather than reported missing."""
    from suse_demo import backend, checks
    from suse_demo.checks import Finding

    seen = []

    def remote(env, only=None, principal=None):
        seen.append((env.name, env.file.name))
        return [Finding("ok", "AWS account 123456789012 as tester"), Finding("error", "key pair demo-key not found in us-east-2")]

    monkeypatch.setattr(checks, "remote", remote)
    monkeypatch.setattr(backend, "shared_lock", lambda raw: None)  # env.lock in the bucket: no bucket here
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    app = wizard_app(new_name="probe")
    async with app.run_test(size=(160, 70)) as pilot:
        wizard = app.screen
        await to_component(pilot, "liz")
        while wizard.steps[wizard.step] != "secrets":
            await next_step(pilot)
        wizard.query_one("#secret-bedrock_token", Input).value = "s3cr3t-value"
        await pilot.pause()
        await to_review(pilot)
        await press(pilot, "check-aws")
        await app.workers.wait_for_complete()
        await pilot.pause()
        shown = shown_text(wizard.query_one("#review-aws"))
        assert not wizard.query_one("#check-aws", Button).disabled
    assert seen == [("probe", ".probe.wizard-check.yaml")], shown
    assert not list(Path("envs").glob(".*wizard-check*"))  # the probe is gone
    assert "problem" in shown and "to fix before up" in shown
    assert "AWS account 123456789012 as tester" in shown and "key pair demo-key not found" in shown
    assert "bedrock_token" not in shown.split("Pasted secrets")[0]  # not reported missing
    assert "Pasted secrets (bedrock_token) are kept when you Write" in shown
    assert not Path("envs/probe.yaml").exists()  # checking writes nothing


async def test_an_external_component_is_added_by_its_source(workspace):
    """Its name comes from its component.yaml, what it needs is ticked with
    it, it gets a page from its inputs, and the file names its source."""
    workspace.component(
        script_component(
            "extra",
            description="An extra, from elsewhere",
            depends_on=["networking"],
            inputs={"size": {"type": "int", "default": 1, "description": "how many"}},
        )
    )
    app = wizard_app(new_name="ext")
    async with app.run_test(size=(160, 70)) as pilot:
        wizard = app.screen
        await fill(pilot, keypair="k", private_key=str(workspace.key))
        await next_step(pilot)
        await fill(pilot, domain="e.internal", admin_cidrs="203.0.113.4/32")
        wizard.query_one("#backend", Select).value = "local"
        await next_step(pilot)
        listed = wizard.query_one(SelectionList)
        listed.deselect_all()
        await pilot.pause()
        assert not wizard.query_one("#ext-sha256").display
        await fill(pilot, **{"ext-source": "https://example.com/x.tar.gz"})
        assert wizard.query_one("#ext-sha256").display  # a remote archive needs its checksum
        await press(pilot, "ext-add")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert "needs sha256" in shown_text(wizard.query_one("#ext-status"))
        await fill(pilot, **{"ext-source": "path:../src/nowhere"})
        await press(pilot, "ext-add")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert "no component.yaml" in shown_text(wizard.query_one("#ext-status"))
        await fill(pilot, **{"ext-source": "path:../src/extra"})
        await press(pilot, "ext-add")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert "Added extra 1.0.0" in shown_text(wizard.query_one("#ext-status"))
        assert set(listed.selected) == {"extra", "networking"}
        assert await next_step(pilot) == "c-extra"
        (size,) = [f for f in wizard.query_one("#form-extra").query(FieldInput) if f.field.key == "size"]
        size.query_one(Input).value = "3"
        await pilot.pause()
        await to_review(pilot)
        assert "check out" in str(wizard.query_one("#review-check").render())
        await press(pilot, "write")
    data = yaml.safe_load(Path("envs/ext.yaml").read_text())
    assert data["components"]["extra"] == {"source": "path:../src/extra", "size": 3}
    env = load_environment(Path("envs/ext.yaml"), check=True)
    assert env.components["extra"].definition.description == "An extra, from elsewhere"


async def edit_ttl(file: Path, ttl: str, teardown: str | None = None, backend: str | None = None) -> tuple[DemoApp, list[str]]:
    """Opens the wizard on file, sets the network step's TTL fields, and writes
    if every step passes. Returns the app and the network step's problems."""
    app = wizard_app(env_name=str(file))
    async with app.run_test(size=(160, 70)) as pilot:
        wizard = app.screen
        assert await next_step(pilot) == "network"
        if backend:
            wizard.query_one("#backend", Select).value = backend
            await pilot.pause()
        await fill(pilot, ttl=ttl)
        if teardown:
            wizard.query_one("#ttl-teardown", Select).value = teardown
            await pilot.pause()
        if await next_step(pilot) == "network":
            return app, problems(wizard)
        await to_review(pilot)
        await press(pilot, "write")
    return app, []


def example(tmp: str = "envs/example.yaml", ttl: str | None = None) -> Path:
    path = Path(tmp)
    text = (REPO / "envs" / "example.yaml").read_text()
    if ttl:
        text = text.replace("# ttl: 8h ", f"ttl: {ttl}  #", 1)
    path.write_text(text)
    return path


async def test_a_ttl_is_written_in_its_short_form_with_the_default_teardown(workspace):
    file = example()
    await edit_ttl(file, "8h")
    assert yaml.safe_load(file.read_text())["ttl"] == "8h"
    assert load_environment(file, check=False).ttl.teardown == "aws"
    await edit_ttl(file, "2d", teardown="local")
    assert yaml.safe_load(file.read_text())["ttl"] == {"after": "2d", "teardown": "local"}
    await edit_ttl(file, "")
    assert "ttl" not in yaml.safe_load(file.read_text())


async def test_local_state_takes_a_local_teardown(workspace):
    file = example()
    await edit_ttl(file, "8h", backend="local")  # the teardown follows the backend
    data = yaml.safe_load(file.read_text())
    assert data["ttl"] == "8h" and data["state"] == {"backend": "local"}
    assert load_environment(file, check=False).ttl.teardown == "local"


async def test_a_ttl_is_checked_as_validate_checks_it(workspace):
    file = example()
    before = file.read_text()
    _, found = await edit_ttl(file, "8 hours")
    assert any("'8 hours' is not a duration" in p for p in found)
    _, found = await edit_ttl(file, "8h", teardown="aws", backend="local")
    assert any("aws needs the s3 state backend" in p for p in found)
    assert file.read_text() == before


async def test_a_changed_ttl_keeps_its_warning_and_webhook(workspace):
    file = example(ttl="{ after: 8h, warn: 30m, notify: 'env:DEMO_HOOK' }")
    await edit_ttl(file, "2d")
    assert yaml.safe_load(file.read_text())["ttl"] == {"after": "2d", "warn": "30m", "notify": "env:DEMO_HOOK"}
    await edit_ttl(file, "1d", teardown="local")  # which notify cannot work with: refused, the file unchanged
    assert yaml.safe_load(file.read_text())["ttl"]["after"] == "2d"


async def test_an_unchanged_ttl_is_left_as_written(workspace):
    file = example(ttl="{ after: 8h, teardown: aws }")  # says what 8h alone would
    before = file.read_text()
    app = wizard_app(env_name=str(file))
    async with app.run_test(size=(160, 70)) as pilot:
        wizard = app.screen
        assert wizard.query_one("#ttl", Input).value == "8h"
        assert wizard.query_one("#ttl-teardown", Select).value == "aws"
        assert wizard.query_one("#ttl-teardown-field").display
        await to_review(pilot)
        await press(pilot, "write")
    assert file.read_text() == before


async def test_the_teardown_choice_shows_only_with_a_ttl(workspace):
    app = wizard_app(new_name="fresh")
    async with app.run_test(size=(160, 70)) as pilot:
        wizard = app.screen
        assert not wizard.query_one("#ttl-teardown-field").display
        await fill(pilot, ttl="4h")
        assert wizard.query_one("#ttl-teardown-field").display
