import io
import tarfile
import zipfile
from pathlib import Path

import pytest
import yaml
from builders import script_component

from suse_demo import sources
from suse_demo.errors import DemoError, ValidationError

SHA = "a" * 64


# --- Parsing source: ------------------------------------------------------------


def parse(raw, sha256=None, base=Path("/base")):
    return sources.parse("c", raw, sha256, base)


def test_no_source_is_bundled():
    assert parse(None).kind == "bundled"


def test_path_is_relative_to_the_environment_file(tmp_path):
    spec = parse("path:../comp", base=tmp_path / "envs")
    assert (spec.kind, spec.location) == ("path", str((tmp_path / "comp").resolve()))


def test_path_expands_home(isolated):
    assert parse("path:~/comp").location == str((isolated / "comp").resolve())


@pytest.mark.parametrize(
    ("raw", "location", "subdir", "ref"),
    [
        ("git::https://h/org/repo", "https://h/org/repo", "", None),
        ("git::https://h/org/repo//eks?ref=v1.2.0", "https://h/org/repo", "eks", "v1.2.0"),
        ("git::https://h/org/repo//a/b/?ref=main", "https://h/org/repo", "a/b", "main"),
        ("git::ssh://git@h/org/repo.git//x", "ssh://git@h/org/repo.git", "x", None),
        ("git::file:///srv/repo", "file:///srv/repo", "", None),
    ],
)
def test_git_sources(raw, location, subdir, ref):
    spec = parse(raw)
    assert (spec.kind, spec.location, spec.subdir, spec.ref) == ("git", location, subdir, ref)


def test_a_relative_file_git_url_is_made_absolute(tmp_path):
    assert parse("git::file://repo", base=tmp_path).location == f"file://{(tmp_path / 'repo').resolve()}"


@pytest.mark.parametrize(
    ("raw", "sha256", "message"),
    [
        ("git::https://h/r?branch=main", None, "only ?ref="),
        ("git::https://h/r?ref=", None, "only ?ref="),
        ("git::https://h/r//../x", None, "must stay inside the source"),
        ("https://h/c.tar.gz", None, "a remote archive needs sha256"),
        ("https://h/c.tar.bz2", SHA, "an archive must be"),
        ("file:c.rar", None, "an archive must be"),
        ("s3://bucket/c.tar.gz", None, "expected path:<folder>, git::<url>"),
        (None, SHA, "only an archive source takes a checksum"),
        ("file:c.zip", "ABC", "64 lowercase hex digits"),
        ("file:c.zip", 123, "quote it"),
    ],
)
def test_bad_sources(raw, sha256, message):
    with pytest.raises(DemoError, match=message.replace("?", r"\?").replace("+", r"\+")):
        parse(raw, sha256)


def test_archives(tmp_path):
    local = parse("file:dl/c-1.0.0.tgz//sub", base=tmp_path)
    assert (local.kind, local.location, local.subdir, local.remote_archive) == ("archive", str(tmp_path / "dl/c-1.0.0.tgz"), "sub", False)
    remote = parse("https://h/c.zip", SHA)
    assert (remote.location, remote.remote_archive, remote.sha256) == ("https://h/c.zip", True, SHA)


# --- Archives ------------------------------------------------------------------------


def make_tar(path: Path, members: list[tuple[str, bytes | None, str]]) -> Path:
    """members: (name, data or None for a folder, kind) with kind file, dir or symlink."""
    with tarfile.open(path, "w:gz") as tf:
        for name, data, kind in members:
            info = tarfile.TarInfo(name)
            if kind == "dir":
                info.type = tarfile.DIRTYPE
                tf.addfile(info)
            elif kind == "symlink":
                info.type, info.linkname = tarfile.SYMTYPE, "/etc/passwd"
                tf.addfile(info)
            else:
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
    return path


COMPONENT = yaml.safe_dump(script_component("c")).encode()


@pytest.mark.parametrize(
    ("members", "message"),
    [
        ([("../evil", b"x", "file")], "would land outside its folder"),
        ([("/abs", b"x", "file")], "would land outside its folder"),
        ([("c/link", None, "symlink")], "not a file or folder"),
    ],
)
def test_unsafe_tar_members_are_refused(tmp_path, members, message):
    archive = make_tar(tmp_path / "c.tar.gz", members)
    with pytest.raises(DemoError, match=message):
        sources.fetch_archive(sources.parse("c", f"file:{archive}", None, tmp_path), "where")


def test_unsafe_zip_members_are_refused(tmp_path):
    archive = tmp_path / "c.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        link = zipfile.ZipInfo("c/link")
        link.external_attr = (0o120777) << 16
        zf.writestr(link, "/etc/passwd")
    with pytest.raises(DemoError, match="symlinks are refused"):
        sources.fetch_archive(sources.parse("c", f"file:{archive}", None, tmp_path), "where")
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("C:/windows", "x")
    with pytest.raises(DemoError, match="outside its folder"):
        sources.fetch_archive(sources.parse("c", f"file:{archive}", None, tmp_path), "where")


def test_a_corrupt_archive(tmp_path):
    archive = tmp_path / "c.tar.gz"
    archive.write_bytes(b"not gzip")
    with pytest.raises(DemoError, match="cannot unpack the archive"):
        sources.fetch_archive(sources.parse("c", f"file:{archive}", None, tmp_path), "where")


def test_a_local_archive_is_unpacked_into_the_cache_once(tmp_path):
    archive = make_tar(tmp_path / "c.tar.gz", [("c-1/component.yaml", COMPONENT, "file")])
    spec = sources.parse("c", f"file:{archive}", None, tmp_path)
    folder, digest = sources.fetch_archive(spec, "where")
    assert digest == sources.file_sha256(archive)
    assert folder == sources.cache_root() / f"archive-{digest}"
    assert (folder / "c-1" / "component.yaml").read_bytes() == COMPONENT
    assert sources.fetch_archive(spec, "where") == (folder, digest)


def test_a_local_archive_with_the_wrong_checksum(tmp_path):
    archive = make_tar(tmp_path / "c.tar.gz", [("component.yaml", COMPONENT, "file")])
    with pytest.raises(DemoError, match="has sha256 .*, not the a+ the environment file expects"):
        sources.fetch_archive(sources.parse("c", f"file:{archive}", SHA, tmp_path), "where")


@pytest.mark.parametrize(
    ("layout", "subdir", "found"),
    [
        (["component.yaml"], "", "."),
        (["top/component.yaml"], "", "top"),
        (["a/component.yaml", "b/component.yaml"], "b", "b"),
    ],
)
def test_component_root(tmp_path, layout, subdir, found):
    for rel in layout:
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("x")
    assert sources._component_root(tmp_path, subdir, "w") == tmp_path / found


@pytest.mark.parametrize(("layout", "subdir"), [(["a/component.yaml", "b/component.yaml"], ""), (["a/x"], ""), (["a/component.yaml"], "b")])
def test_component_root_not_found(tmp_path, layout, subdir):
    for rel in layout:
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("x")
    with pytest.raises(DemoError, match="no component.yaml"):
        sources._component_root(tmp_path, subdir, "w")


# --- pack ----------------------------------------------------------------------------


def test_pack_is_reproducible_and_leaves_out_local_files(workspace):
    folder = workspace.component(
        script_component("c"),
        {
            "terraform/main.tf": "",
            "terraform/terraform.tfvars": "secret",
            "terraform/x.tfstate": "{}",
            ".build/x": "",
            "run.sh": "#!/bin/sh\n",
        },
    )
    first, digest, name, version = sources.pack(folder, workspace.root / "out1")
    (folder / "run.sh").touch()  # a new mtime changes nothing
    second, again, _, _ = sources.pack(folder, workspace.root / "out2")
    assert (name, version, first.name) == ("c", "1.0.0", "c-1.0.0.tar.gz")
    assert digest == again and first.read_bytes() == second.read_bytes()
    with tarfile.open(first) as tf:
        members = {m.name: m for m in tf.getmembers()}
    assert set(members) == {"c-1.0.0", "c-1.0.0/terraform", "c-1.0.0/component.yaml", "c-1.0.0/run.sh", "c-1.0.0/terraform/main.tf"}
    assert members["c-1.0.0/run.sh"].mode == 0o755


def test_pack_round_trips_through_an_archive_source(workspace):
    folder = workspace.component(script_component("c"))
    archive, digest, _, _ = sources.pack(folder, workspace.root / "out")
    env = workspace.load(workspace.env({"c": {"source": f"file:{archive}", "sha256": digest}}))
    assert env.components["c"].source.revision == digest
    assert env.components["c"].definition.stages["only"].kind == "script"


def test_pack_refuses_links(workspace):
    folder = workspace.component(script_component("c"))
    (folder / "link").symlink_to("/etc/passwd")
    with pytest.raises(DemoError, match="is a symlink"):
        sources.pack(folder, workspace.root / "out")


# --- env.lock ---------------------------------------------------------------------


class FakeShared:
    where = "s3://bucket/t1/_demo/env.lock"

    def __init__(self, text=None):
        self.text = text
        self.writes = []

    def read(self):
        return self.text

    def write(self, text):
        self.writes.append(text)
        self.text = text


def lock_text(**resolved):
    return yaml.safe_dump({"resolved": resolved, "deployed": {}})


def test_lock_round_trip(tmp_path):
    lock = sources.Lock.load(tmp_path / "env.lock")
    lock.set_resolved("c", {"source": "git::x", "revision": "1"})
    lock.save(remote=False)
    again = sources.Lock.load(tmp_path / "env.lock")
    assert again.resolved == {"c": {"source": "git::x", "revision": "1"}}
    assert (tmp_path / "env.lock").read_text().startswith("# Written by suse-demo.")


def test_an_empty_lock_is_not_written(tmp_path):
    sources.Lock.load(tmp_path / "env.lock").save()
    assert not (tmp_path / "env.lock").exists()


def test_the_backends_copy_wins_and_differences_are_noted(tmp_path):
    path = tmp_path / "env.lock"
    path.write_text(lock_text(c={"revision": "old"}))
    shared, notes = FakeShared(lock_text(c={"revision": "new"})), []
    lock = sources.Lock.load(path, shared, notes)
    assert lock.resolved == {"c": {"revision": "new"}}
    assert path.read_text() == shared.text  # the cache is refreshed
    assert notes and "differs from this machine's for c" in notes[0]


def test_a_lock_missing_from_the_backend_is_uploaded_on_save(tmp_path):
    path = tmp_path / "env.lock"
    path.write_text(lock_text(c={"revision": "1"}))
    shared = FakeShared(None)
    lock = sources.Lock.load(path, shared)
    lock.save(remote=False)
    assert shared.writes == []
    lock.save(remote=True)
    assert shared.writes == [path.read_text()]


def test_a_change_reaches_the_backend_only_when_asked(tmp_path):
    shared = FakeShared(lock_text(c={"revision": "1"}))
    lock = sources.Lock.load(tmp_path / "env.lock", shared)
    lock.set_deployed("c", {"revision": "1"})
    lock.save(remote=False)
    assert shared.writes == []
    lock.save()
    assert len(shared.writes) == 1 and "deployed" in shared.text


def test_a_corrupt_lock_says_how_to_recover(tmp_path):
    (tmp_path / "env.lock").write_text("resolved: [\n")
    with pytest.raises(DemoError, match="delete it to resolve every source afresh"):
        sources.Lock.load(tmp_path / "env.lock")


def test_differing_only_counts_entries_in_both():
    assert sources._differing({"resolved": {"a": 1, "b": 1}}, {"resolved": {"a": 2, "c": 1}, "deployed": {"b": 1}}) == ["a"]


# --- Teardown with a path: source ---------------------------------------------------------


def test_teardown_needs_the_deployed_path_folder(workspace):
    folder = workspace.component(script_component("c"))
    env_file = workspace.env({"c": {"src": "c"}})
    env = workspace.load(env_file)
    env.lock.set_deployed("c", env.components["c"].source.lock_entry("1.0.0"))
    env.lock.save(remote=False)

    (folder / "run.sh").write_text("#!/bin/sh\necho changed\n")
    notes = workspace.load(env_file, sources_mode="teardown").notes
    assert any("is not the code that deployed it" in n for n in notes)

    (folder / "component.yaml").unlink()
    with pytest.raises(ValidationError, match="which is not on this machine"):
        workspace.load(env_file, sources_mode="teardown")
