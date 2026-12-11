"""What a playbook stage's resume hash covers: the files and roles its
playbook uses, and the whole folder when that cannot be told."""

from pathlib import Path

import pytest
import yaml

from suse_demo.actions import paths_hash
from suse_demo.actions.playbook_deps import Unresolved, uses

COMPONENTS = Path(__file__).resolve().parents[2] / "components"


def write(root: Path, rel: str, content) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content if isinstance(content, str) else yaml.safe_dump(content))
    return path


def play(**fields) -> list[dict]:
    return [{"hosts": "all", **fields}]


def role(root: Path, name: str, tasks=None, meta=None) -> None:
    write(root, f"roles/{name}/tasks/main.yml", tasks or [{"ansible.builtin.debug": {"msg": name}}])
    if meta is not None:
        write(root, f"roles/{name}/meta/main.yml", meta)


def names(root: Path, playbook: str) -> list[str]:
    return [str(p.relative_to(root.resolve())) for p in uses(root / playbook)]


@pytest.fixture
def two(tmp_path):
    """Two playbooks side by side, each with its own role."""
    write(tmp_path, "a.yml", play(roles=["ra"]))
    write(tmp_path, "b.yml", play(roles=[{"role": "rb"}]))
    role(tmp_path, "ra")
    role(tmp_path, "rb")
    return tmp_path


def test_a_playbook_uses_its_own_roles_only(two):
    assert names(two, "a.yml") == ["a.yml", "roles/ra"]
    assert names(two, "b.yml") == ["b.yml", "roles/rb"]


def test_editing_another_playbooks_role_leaves_the_hash_alone(two):
    before = paths_hash(two, uses(two / "a.yml"))
    write(two, "roles/rb/tasks/main.yml", "- ansible.builtin.debug: {msg: edited}\n")
    write(two, "b.yml", play(roles=["rb"], tags=["edited"]))
    assert paths_hash(two, uses(two / "a.yml")) == before
    write(two, "roles/ra/templates/new.j2", "new")
    assert paths_hash(two, uses(two / "a.yml")) != before


def test_role_dependencies_and_included_roles_are_followed(tmp_path):
    write(tmp_path, "site.yml", play(roles=["top"]))
    role(tmp_path, "top", meta={"dependencies": [{"role": "base"}]}, tasks=[{"ansible.builtin.include_role": {"name": "extra"}}])
    role(tmp_path, "base", meta={"dependencies": ["deeper"]})
    role(tmp_path, "deeper")
    role(tmp_path, "extra", tasks=[{"block": [{"import_role": {"name": "nested"}}]}])
    role(tmp_path, "nested")
    role(tmp_path, "unused")
    assert names(tmp_path, "site.yml") == [
        "roles/base",
        "roles/deeper",
        "roles/extra",
        "roles/nested",
        "roles/top",
        "site.yml",
    ]


def test_imported_playbooks_and_task_files_are_followed(tmp_path):
    write(tmp_path, "site.yml", [{"ansible.builtin.import_playbook": "sub/inner.yml"}, *play(tasks=[{"import_tasks": "steps.yml"}])])
    write(tmp_path, "steps.yml", [{"include_role": {"name": "fromtasks"}}, {"include_tasks": {"file": "more.yml"}}])
    write(tmp_path, "more.yml", [{"debug": {"msg": "more"}}])
    write(tmp_path, "sub/inner.yml", play(roles=["local"]))
    write(tmp_path, "sub/roles/local/tasks/main.yml", [])
    role(tmp_path, "fromtasks")
    role(tmp_path, "local")  # the imported playbook's own roles/ comes first
    assert names(tmp_path, "site.yml") == ["more.yml", "roles/fromtasks", "site.yml", "steps.yml", "sub/inner.yml", "sub/roles/local"]


def test_the_folders_ansible_reads_by_itself_are_included(tmp_path):
    write(tmp_path, "site.yml", play(tasks=[{"template": {"src": "conf.j2", "dest": "/x"}}]))
    write(tmp_path, "templates/conf.j2", "x")
    write(tmp_path, "group_vars/all.yml", {"a": 1})
    write(tmp_path, "filter_plugins/f.py", "")
    write(tmp_path, "docs/notes.md", "not read by Ansible")
    assert names(tmp_path, "site.yml") == ["filter_plugins", "group_vars", "site.yml", "templates"]


def test_vars_files_lookups_and_sources_are_included(tmp_path):
    tasks = [
        {"copy": {"src": "payload.txt", "dest": "/x"}},
        {"copy": {"src": "/on/the/target", "dest": "/x", "remote_src": True}},
        {"include_vars": "extra.yml"},
        {"debug": {"msg": "{{ lookup('file', 'banner.txt') }}"}},
    ]
    write(tmp_path, "site.yml", play(vars_files=["vars/main.yml"], tasks=tasks))
    for rel in ("vars/main.yml", "payload.txt", "extra.yml", "banner.txt"):
        write(tmp_path, rel, "x: 1\n")
    assert names(tmp_path, "site.yml") == ["banner.txt", "extra.yml", "payload.txt", "site.yml", "vars/main.yml"]


def test_a_templated_path_inside_a_role_is_the_roles_own(tmp_path):
    write(tmp_path, "site.yml", play(roles=["r"]))
    role(tmp_path, "r", tasks=[{"include_tasks": "{{ ansible_os_family }}.yml"}, {"template": {"src": "{{ item }}.j2", "dest": "/x"}}])
    assert names(tmp_path, "site.yml") == ["roles/r", "site.yml"]


def test_a_collections_role_is_left_to_requirements(tmp_path):
    write(tmp_path, "site.yml", play(roles=["suse.demo.thing"]))
    assert names(tmp_path, "site.yml") == ["site.yml"]


@pytest.mark.parametrize(
    "content, says",
    [
        (play(roles=["{{ which }}"]), "templated role"),
        (play(tasks=[{"include_role": {"name": "{{ which }}"}}]), "templated role"),
        (play(tasks=[{"include_tasks": "{{ which }}.yml"}]), "templated path"),
        (play(roles=["missing"]), "role missing was not found"),
        (play(tasks=[{"import_tasks": "missing.yml"}]), "missing.yml was not found"),
        (play(roles=[{"tags": ["no name"]}]), "not understood"),
        ("- hosts: [unclosed\n", "could not be read"),
    ],
)
def test_what_cannot_be_told_falls_back(tmp_path, content, says):
    write(tmp_path, "site.yml", content)
    with pytest.raises(Unresolved, match=says):
        uses(tmp_path / "site.yml")


def test_a_templated_path_reaching_out_of_a_role_falls_back(tmp_path):
    write(tmp_path, "site.yml", play(roles=["r"]))
    role(tmp_path, "r", tasks=[{"include_tasks": "../../{{ which }}.yml"}])
    with pytest.raises(Unresolved, match="templated path"):
        uses(tmp_path / "site.yml")


def bundled_playbooks() -> list[Path]:
    found = []
    for definition in sorted(COMPONENTS.glob("*/component.yaml")):
        data = yaml.safe_load(definition.read_text())
        for section in ("stages", "destroy"):
            for stage in (data.get(section) or {}).values():
                if playbook := ((stage.get("action") or {}).get("ansible") or {}).get("playbook"):
                    found.append(definition.parent / playbook)
    return found


@pytest.mark.parametrize("playbook", bundled_playbooks(), ids=lambda p: str(p.relative_to(COMPONENTS)))
def test_every_bundled_playbook_is_hashed_by_what_it_uses(playbook):
    # Falling back to the whole folder is safe but loses the point; name roles
    # and task files literally so this keeps passing.
    assert uses(playbook)


def test_mlm_setup_does_not_hash_the_clients_role():
    mlm = COMPONENTS / "mlm" / "ansible"
    assert mlm.resolve() / "roles" / "mlm-clients" not in uses(mlm / "mlm-host.yml")
    assert mlm.resolve() / "roles" / "mlm-clients" in uses(mlm / "mlm-clients.yml")
