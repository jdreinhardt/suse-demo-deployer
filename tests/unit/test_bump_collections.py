"""scripts/bump_collections.py against a stand-in Galaxy and a copy of requirements.yml."""

import importlib.util
import io
import json
import sys
import tarfile
from pathlib import Path

import pytest
import yaml

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "bump_collections.py"


def load(monkeypatch):
    """The script as a module. It is registered in sys.modules while it runs:
    on Python 3.11, @dataclass looks its module up there and fails without."""
    spec = importlib.util.spec_from_file_location("bump_collections", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module


def tarball(changelog: dict | None) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tf:
        if changelog is not None:
            data = yaml.safe_dump({"releases": changelog}).encode()
            info = tarfile.TarInfo("changelogs/changelog.yaml")
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


@pytest.fixture
def bump(tmp_path, monkeypatch):
    """The script on a copy of requirements.yml and pyproject.toml, with one
    playbook using ansible.posix.firewalld, and Galaxy served from galaxy."""
    module = load(monkeypatch)
    requirements = tmp_path / "requirements.yml"
    requirements.write_text(
        "# kept\ncollections:\n  - name: ansible.posix\n    version: 1.6.2  \n  - name: community.general\n    version: 14.1.0\n"
    )
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text('dependencies = [\n    "ansible-core>=2.19",\n]\n')
    playbooks = tmp_path / "components"
    (playbooks / "web" / "ansible").mkdir(parents=True)
    (playbooks / "web" / "ansible" / "site.yml").write_text("- ansible.posix.firewalld:\n    port: 80/tcp\n")
    monkeypatch.setattr(module, "REQUIREMENTS", requirements)
    monkeypatch.setattr(module, "PYPROJECT", pyproject)
    monkeypatch.setattr(module, "PLAYBOOK_ROOTS", [playbooks])

    galaxy = {
        "ansible.posix": {
            "highest": "2.0.0",
            "requires": ">=2.16.0",
            "changelog": {
                "1.6.2": {"changes": {"breaking_changes": ["firewalld - before the pin"]}},
                "2.0.0": {
                    "changes": {
                        "breaking_changes": ["firewalld - Changed forward from str to bool"],
                        "removed_features": ["skippy - the callback plugin is gone", "The collection no longer supports ansible-core 2.15"],
                        "bugfixes": ["firewalld - not a risk"],
                    }
                },
            },
        },
        "community.general": {"highest": "14.1.0", "requires": ">=2.19.0", "changelog": {}},
    }

    def fetch_json(url):
        parts = url.rstrip("/").split("/")
        if parts[-2] == "versions":
            name = f"{parts[-4]}.{parts[-3]}"
            entry = galaxy[name]
            return {
                "download_url": f"tar:{name}",
                "requires_ansible": entry["requires"],
                "metadata": {"repository": f"https://example.com/{name}"},
            }
        name = f"{parts[-2]}.{parts[-1]}"
        return {"highest_version": {"version": galaxy[name]["highest"]}, "versions_url": f"/index/{parts[-2]}/{parts[-1]}/versions/"}

    monkeypatch.setattr(module, "fetch_json", fetch_json)
    monkeypatch.setattr(module, "fetch", lambda url: tarball(galaxy[url.removeprefix("tar:")]["changelog"]))
    module.galaxy = galaxy
    return module


def run(bump, monkeypatch, *args):
    monkeypatch.setattr(sys, "argv", ["bump_collections.py", *args])
    bump.main()


def test_the_bundled_requirements_are_read(monkeypatch):
    module = load(monkeypatch)
    assert set(module.read_pins()) == {"ansible.posix", "community.general"}
    assert module.ansible_core_floor() is not None


def test_a_bump_rewrites_only_the_version_and_reports_what_could_break(bump, monkeypatch, capsys):
    run(bump, monkeypatch)
    out = capsys.readouterr().out
    assert bump.REQUIREMENTS.read_text().startswith("# kept\n")
    assert bump.read_pins() == {"ansible.posix": "2.0.0", "community.general": "14.1.0"}
    assert "ansible.posix 1.6.2 -> 2.0.0" in out
    assert "  ! 2.0.0 breaking changes: firewalld - Changed forward from str to bool" in out
    assert "before the pin" not in out and "not a risk" not in out  # outside the range; not a risky section
    assert "2.0.0 removed features: The collection no longer supports ansible-core 2.15" in out  # about the whole collection
    assert "skippy" not in out and "and 1 about modules and plugins the playbooks do not use" in out
    assert "modules the playbooks use: firewalld (web)" in out
    assert "these components use: web" in out
    assert "community.general 14.1.0 is the latest release" in out


def test_all_lists_the_changes_to_other_modules(bump, monkeypatch, capsys):
    run(bump, monkeypatch, "--dry-run", "--all")
    out = capsys.readouterr().out
    assert "2.0.0 removed features: skippy - the callback plugin is gone" in out
    assert "(dry run: requirements.yml unchanged)" in out
    assert bump.read_pins()["ansible.posix"] == "1.6.2"


def test_check_exits_1_when_something_is_newer(bump, monkeypatch):
    with pytest.raises(SystemExit) as stopped:
        run(bump, monkeypatch, "--check")
    assert stopped.value.code == 1
    assert bump.read_pins()["ansible.posix"] == "1.6.2"
    bump.galaxy["ansible.posix"]["highest"] = "1.6.2"
    run(bump, monkeypatch, "--check")  # nothing newer: returns, exit 0


def test_a_release_needing_a_newer_ansible_core_says_so(bump, monkeypatch, capsys):
    bump.galaxy["ansible.posix"]["requires"] = ">=2.20.0"
    run(bump, monkeypatch, "--dry-run", "ansible.posix")
    assert "needs ansible-core >=2.20.0; pyproject.toml allows 2.19" in capsys.readouterr().out


def test_a_changelog_that_starts_later_than_the_pin_says_so(bump, monkeypatch, capsys):
    bump.REQUIREMENTS.write_text("collections:\n  - name: community.general\n    version: 12.0.0\n")
    bump.galaxy["community.general"]["changelog"] = {"14.0.0": {"changes": {}}, "14.1.0": {"changes": {}}}
    run(bump, monkeypatch, "--dry-run")
    assert "its changelog starts at 14.0.0; read the releases between 12.0.0 and 14.0.0" in capsys.readouterr().out


def test_a_named_version_and_unknown_names(bump, monkeypatch, capsys):
    run(bump, monkeypatch, "ansible.posix=2.0.0")
    assert bump.read_pins()["ansible.posix"] == "2.0.0"
    with pytest.raises(SystemExit):
        run(bump, monkeypatch, "community.nope")
    assert "community.nope is not in requirements.yml" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        run(bump, monkeypatch, "ansible.posix=latest")


@pytest.mark.parametrize(
    ("version", "spec", "ok"),
    [
        ("2.19", ">=2.19.0", True),
        ("2.18", ">=2.19.0", False),
        ("2.19.1", ">=2.15,<2.20", True),
        ("2.20", ">=2.15,<2.20", False),
        ("2.19", "", True),
    ],
)
def test_satisfies(bump, version, spec, ok):
    assert bump.satisfies(version, spec) is ok


def test_subject_is_the_module_an_entry_is_about(bump):
    assert bump.subject("firewalld - changed") == "firewalld"
    assert bump.subject("pfexec become plugin - the default changed") == "pfexec"
    assert bump.subject("community.general.zypper - gone") == "zypper"
    assert bump.subject("The collection no longer supports ansible-core 2.18") is None
    assert json.dumps(bump.RISKY)  # the sections are plain names
