"""What a teardown away from this machine runs (snapshot.py): building it,
checking it against its hashes, and unpacking it."""

import io
import json
import os
import subprocess
import sys
import tarfile
import zipfile
from datetime import UTC, datetime

import pytest
from builders import script_component

from suse_demo import __version__, snapshot
from suse_demo.actions import tree_hash
from suse_demo.model import load_environment

AT = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)


@pytest.fixture
def env(workspace):
    workspace.component(script_component("app"), files={"run.sh": "#!/bin/sh\nexit 0\n", "notes/readme.md": "hello\n"})
    path = workspace.env({"app": {"src": "app"}})
    return load_environment(path, check=False, sources_mode="teardown")


@pytest.fixture
def built(env, tmp_path):
    folder = tmp_path / "snap"
    return folder, snapshot.build(env, folder, AT)


def wheel_name() -> str:
    return f"suse_demo_deployer-{__version__}-py3-none-any.whl"


def test_a_snapshot_holds_what_a_teardown_runs(env, built):
    folder, manifest = built
    assert set(manifest) == {wheel_name(), "constraints.txt", "env.yaml", "components/app.tar.gz", "snapshot.json"}
    info = snapshot.verify(folder, manifest)
    assert info["env"] == "t1" and info["tool"] == wheel_name() and info["version"] == __version__
    assert info["components"] == {"app": env.components["app"].source.content_hash}
    assert (folder / "env.yaml").read_text() == env.file.read_text()


def test_an_unchanged_environment_gives_the_same_hashes(env, built, tmp_path):
    _, first = built
    assert snapshot.build(env, tmp_path / "again", AT) == first


def test_a_snapshot_is_written_to_a_fresh_folder(env, built):
    folder, _ = built
    with pytest.raises(snapshot.SnapshotError, match="is not empty"):
        snapshot.build(env, folder, AT)


def test_a_component_unpacks_to_the_content_it_was_deployed_with(env, built):
    folder, manifest = built
    (unpacked,) = snapshot.unpack(folder, snapshot.verify(folder, manifest)).values()
    assert tree_hash(unpacked) == env.components["app"].source.content_hash
    assert os.access(unpacked / "run.sh", os.X_OK)


# --- What the check refuses ------------------------------------------------------


def test_a_changed_file_is_refused(built):
    folder, manifest = built
    (folder / "env.yaml").write_text("name: someone-else\n")
    with pytest.raises(snapshot.SnapshotError, match="env.yaml: its content is not what was approved"):
        snapshot.verify(folder, manifest)


def test_a_missing_file_is_refused(built):
    folder, manifest = built
    (folder / "components" / "app.tar.gz").unlink()
    with pytest.raises(snapshot.SnapshotError, match="components/app.tar.gz: missing"):
        snapshot.verify(folder, manifest)


@pytest.mark.parametrize("name", ["../outside", "/etc/passwd", "a\\b"])
def test_a_path_outside_the_snapshot_is_refused(built, name):
    folder, manifest = built
    with pytest.raises(snapshot.SnapshotError, match="not a path inside the snapshot"):
        snapshot.verify(folder, {**manifest, name: "0" * 64})


def test_a_manifest_must_name_everything_a_teardown_uses(built):
    folder, manifest = built
    for left_out, problem in (("env.yaml", "env.yaml: not in the manifest"), ("components/app.tar.gz", "named by snapshot.json")):
        with pytest.raises(snapshot.SnapshotError, match=problem):
            snapshot.verify(folder, {k: v for k, v in manifest.items() if k != left_out})
    with pytest.raises(snapshot.SnapshotError, match="empty"):
        snapshot.verify(folder, {})


def test_an_archive_that_escapes_its_folder_is_refused(built):
    folder, _ = built
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tf:
        entry = tarfile.TarInfo("../escaped")
        entry.size = 1
        tf.addfile(entry, io.BytesIO(b"x"))
    (folder / "components" / "app.tar.gz").write_bytes(buffer.getvalue())
    with pytest.raises(snapshot.SnapshotError, match="cannot be unpacked safely"):
        snapshot.unpack(folder, {"components": {"app": "0" * 64}})
    assert not (folder / "unpacked" / "escaped").exists() and not (folder / "escaped").exists()


def test_an_archive_with_other_content_is_refused(built):
    folder, manifest = built
    info = snapshot.verify(folder, manifest)
    with pytest.raises(snapshot.SnapshotError, match="does not unpack to the content app was deployed with"):
        snapshot.unpack(folder, {**info, "components": {"app": "0" * 64}})


# --- The tool ------------------------------------------------------------------------


def test_the_wheel_installs_the_tool_as_it_runs_here(built, tmp_path):
    folder, _ = built
    with zipfile.ZipFile(folder / wheel_name()) as zf:
        names = set(zf.namelist())
        info = f"suse_demo_deployer-{__version__}.dist-info"
        assert {"suse_demo/cli.py", "suse_demo/tui/app.tcss", f"{info}/METADATA", f"{info}/RECORD", f"{info}/entry_points.txt"} <= names
        assert "suse_demo/_data/catalog/images.tfvars.json" in names  # a .tfvars.json the content hash would skip
        assert "suse_demo/_data/components/networking/component.yaml" in names
        assert not any("__pycache__" in n or n.endswith((".pyc", ".tfstate", "/terraform.tfvars")) for n in names)
        assert "Name: suse-demo-deployer" in zf.read(f"{info}/METADATA").decode()
        zf.extractall(tmp_path / "installed")  # a pure-Python wheel installs by unpacking
    probe = (
        "import suse_demo, importlib.metadata as m; from suse_demo import paths; "
        "print(suse_demo.__file__); print(paths.home()); print(m.version('suse-demo-deployer'))"
    )
    found = subprocess.run(
        [sys.executable, "-c", probe],
        env={**os.environ, "PYTHONPATH": str(tmp_path / "installed")},
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    installed = str(tmp_path / "installed")
    assert found[0].startswith(installed) and found[1] == f"{installed}/suse_demo/_data" and found[2] == __version__


def test_the_wheel_records_its_own_files(built):
    folder, _ = built
    with zipfile.ZipFile(folder / wheel_name()) as zf:
        record = zf.read(f"suse_demo_deployer-{__version__}.dist-info/RECORD").decode().splitlines()
        listed = {line.split(",")[0] for line in record}
        assert listed == set(zf.namelist())


def test_the_dependencies_are_pinned_as_installed(built):
    folder, _ = built
    pins = dict(line.split("==") for line in (folder / "constraints.txt").read_text().splitlines())
    assert {"ansible-core", "boto3", "awscrt", "click", "packaging"} <= set(pins)  # awscrt comes with boto3[crt]
    assert "suse-demo-deployer" not in pins and "pytest" not in pins and "ruff" not in pins
    assert json.loads((folder / "snapshot.json").read_text())["python"] == f"{sys.version_info.major}.{sys.version_info.minor}"
