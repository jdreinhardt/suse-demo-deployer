import json

from builders import script_component

from suse_demo import sources, trust


def test_bundled_components_need_no_approval(workspace):
    workspace.component(script_component("c"))
    env = workspace.load(workspace.env({"networking": {}, "c": {"src": "c"}}))
    assert [c.name for c in trust.untrusted(env)] == ["c"]


def test_a_path_source_is_approved_by_folder(workspace, isolated):
    folder = workspace.component(script_component("c"))
    env_file = workspace.env({"c": {"src": "c"}})
    trust.approve(workspace.load(env_file).components["c"])
    stored = json.loads(trust.store_path().read_text())
    assert list(stored) == [f"path:{folder.resolve()}"]
    assert trust.store_path().is_relative_to(isolated)
    (folder / "run.sh").write_text("#!/bin/sh\necho edited\n")
    assert trust.untrusted(workspace.load(env_file)) == []


def test_an_archive_is_approved_by_content(workspace):
    folder = workspace.component(script_component("c"))
    archive, digest, _, _ = sources.pack(folder, workspace.root / "out")
    env_file = workspace.env({"c": {"source": f"file:{archive}", "sha256": digest}})
    trust.approve(workspace.load(env_file).components["c"])
    assert trust.untrusted(workspace.load(env_file)) == []

    (folder / "run.sh").write_text("#!/bin/sh\necho new\n")
    archive, digest, _, _ = sources.pack(folder, workspace.root / "out2")
    env = workspace.load(workspace.env({"c": {"source": f"file:{archive}", "sha256": digest}}))
    assert [c.name for c in trust.untrusted(env)] == ["c"]


def test_disabled_components_are_not_asked_about(workspace):
    workspace.component(script_component("c"))
    env = workspace.load(workspace.env({"c": {"src": "c", "enabled": False}}))
    assert trust.untrusted(env) == []


def test_a_corrupt_store_means_nothing_is_trusted(workspace):
    workspace.component(script_component("c"))
    trust.store_path().parent.mkdir(parents=True)
    trust.store_path().write_text("{not json")
    assert len(trust.untrusted(workspace.load(workspace.env({"c": {"src": "c"}})))) == 1


def test_summary_shows_what_runs(workspace):
    workspace.component(
        script_component(
            "c",
            {"t": {"action": {"terraform": {"module": "tf"}}}, "p": {"action": {"ansible": {"playbook": "site.yml"}}}},
            description="Toy",
            destroy={"d": {"action": {"http": {"url": "http://x"}}}},
        ),
        {"requirements.yml": "collections: [{name: a.b, version: 1.0.0}, c.d]\n"},
    )
    lines = trust.summary(workspace.load(workspace.env({"c": {"src": "c"}})).components["c"])
    assert lines[0] == "c 1.0.0: Toy"
    assert "  stage t: terraform tf" in lines and "  stage p: ansible site.yml" in lines and "  destroy d: http" in lines
    assert lines[-1] == "  installs Ansible collections (requirements.yml): a.b 1.0.0, c.d (any version)"
