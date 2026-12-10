import hashlib
import io
import os
import re
import zipfile

import pytest

from suse_demo import tofu
from suse_demo.errors import DemoError
from suse_demo.model import version_satisfies


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setattr(tofu, "_found", None)


def fake_tofu(folder, version, name="tofu"):
    folder.mkdir(parents=True, exist_ok=True)
    binary = folder / name
    binary.write_text(
        f'#!/bin/sh\n[ "$2" = "-json" ] && echo \'{{"terraform_version": "{version}"}}\' && exit 0\necho "OpenTofu v{version}"\n'
    )
    binary.chmod(0o755)
    return binary


def only_on_path(monkeypatch, folder):
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}/usr/bin{os.pathsep}/bin")


def test_the_pin_is_consistent():
    assert version_satisfies(tofu.PINNED, tofu.SUPPORTED)
    assert set(tofu.CHECKSUMS) == {"darwin_amd64", "darwin_arm64", "linux_amd64", "linux_arm64"}
    assert all(re.fullmatch(r"[0-9a-f]{64}", d) for d in tofu.CHECKSUMS.values())


def test_demo_tofu_wins(tmp_path, monkeypatch):
    forced = fake_tofu(tmp_path / "forced", "1.0.0")
    only_on_path(monkeypatch, fake_tofu(tmp_path / "bin", "1.13.0").parent)
    monkeypatch.setenv("SUSE_DEMO_TOFU", str(forced))
    assert tofu.locate() == tofu.Tofu(str(forced), "1.0.0", "SUSE_DEMO_TOFU")


def test_demo_tofu_must_be_executable(tmp_path, monkeypatch):
    monkeypatch.setenv("SUSE_DEMO_TOFU", str(tmp_path / "nope"))
    with pytest.raises(DemoError, match="is not an executable file"):
        tofu.locate()


def test_a_supported_tofu_on_path(tmp_path, monkeypatch):
    binary = fake_tofu(tmp_path / "bin", "1.12.3")
    only_on_path(monkeypatch, binary.parent)
    assert tofu.locate().source == "PATH"


def test_an_unsupported_tofu_on_path_falls_back_to_the_cache(tmp_path, monkeypatch):
    only_on_path(monkeypatch, fake_tofu(tmp_path / "bin", "1.9.0").parent)
    cached = fake_tofu(tofu.cached_path().parent, tofu.PINNED)
    found, skipped = tofu.find_local()
    assert found == tofu.Tofu(str(cached), tofu.PINNED, "cache")
    assert skipped == f"tofu on PATH is 1.9.0, outside {tofu.SUPPORTED}"


def test_version_from_plain_output(tmp_path):
    binary = tmp_path / "tofu"
    binary.write_text('#!/bin/sh\n[ "$2" = "-json" ] && exit 1\necho \'OpenTofu v1.11.2\non darwin_arm64\'\n')
    binary.chmod(0o755)
    assert tofu.version_of(str(binary)) == "1.11.2"


def zipped(members):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buffer.getvalue()


class Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def download(monkeypatch, tmp_path):
    """Nothing on PATH or in the cache; the 'release' is whatever the test serves."""
    only_on_path(monkeypatch, tmp_path / "empty")
    monkeypatch.setattr(tofu, "platform_key", lambda: "linux_amd64")
    served = {}

    def serve(data):
        served["data"] = data
        monkeypatch.setitem(tofu.CHECKSUMS, "linux_amd64", hashlib.sha256(data).hexdigest())

    monkeypatch.setattr(tofu.urllib.request, "urlopen", lambda url, timeout: Response(served["data"]))
    return serve


def test_download_takes_only_the_binary(download):
    download(zipped({"tofu": "#!/bin/sh\n", "LICENSE": "x", "../evil": "x"}))
    found = tofu.locate()
    assert found.source == "download" and found.path == str(tofu.cached_path())
    assert os.access(found.path, os.X_OK)
    assert sorted(p.name for p in tofu.cached_path().parent.iterdir()) == ["tofu"]


def test_download_with_the_wrong_checksum_is_refused(download, monkeypatch):
    download(zipped({"tofu": "x"}))
    monkeypatch.setitem(tofu.CHECKSUMS, "linux_amd64", "0" * 64)
    with pytest.raises(DemoError, match="does not match the checksum"):
        tofu.locate()
    assert list(tofu.cached_path().parent.iterdir()) == []


def test_download_without_a_binary(download):
    download(zipped({"README": "x"}))
    with pytest.raises(DemoError, match="has no tofu binary"):
        tofu.locate()


def test_an_unpinned_platform(download, monkeypatch):
    monkeypatch.setattr(tofu, "platform_key", lambda: "windows_amd64")
    with pytest.raises(DemoError, match="No OpenTofu build is pinned for this platform"):
        tofu.locate()
