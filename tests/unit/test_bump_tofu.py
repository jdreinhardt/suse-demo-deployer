import importlib.util
import subprocess
from pathlib import Path

import pytest

from suse_demo import tofu

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "bump_tofu.py"


@pytest.fixture
def bump(tmp_path, monkeypatch):
    """The script, working on a copy of tofu.py, with downloads served from a dict."""
    spec = importlib.util.spec_from_file_location("bump_tofu", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    copy = tmp_path / "tofu.py"
    copy.write_text(Path(tofu.__file__).read_text())
    monkeypatch.setattr(module, "TOFU_PY", copy)
    module.served = {}

    def fetch(url, dest=None):
        data = module.served[url.rsplit("_", 1)[-1]]
        if dest:
            dest.write_bytes(data)
        return data

    monkeypatch.setattr(module, "fetch", fetch)
    return module


def sums_file(version, digests):
    return "".join(f"{d}  tofu_{version}_{p}.zip\n" for p, d in digests.items()).encode() + b"ffff  tofu_x_SHA256SUMS.sig\n"


def test_current_pin_matches_the_module(bump):
    assert bump.current_pin() == (tofu.PINNED, tofu.CHECKSUMS)


def test_write_pin_round_trips(bump):
    new = {p: str(i) * 64 for i, p in enumerate(tofu.CHECKSUMS)}
    bump.write_pin("1.14.0", new)
    assert bump.current_pin() == ("1.14.0", new)
    assert 'SUPPORTED = ">=1.10,<2"' in bump.TOFU_PY.read_text()


def test_reason_is_the_last_line(bump):
    failed = subprocess.CompletedProcess([], 1, stdout="", stderr="Traceback\n  ...\nVerificationError: bad\n\n")
    assert bump.reason(failed) == "VerificationError: bad"
    assert bump.reason(subprocess.CompletedProcess([], 3, stdout="", stderr="")) == "exit 3"


def verifiers(bump, monkeypatch, installed, failing=()):
    monkeypatch.setattr(bump.shutil, "which", lambda name: f"/bin/{name}" if name in installed else None)
    for name in ("gpg", "cosign", "sigstore"):

        def check(*_args, name=name):
            if name in failing:
                raise RuntimeError(f"bad {name} signature")
            return f"{name}: ok"

        monkeypatch.setattr(bump, f"verify_{name}", check)


def test_every_installed_verifier_must_pass(bump, monkeypatch, tmp_path):
    verifiers(bump, monkeypatch, {"gpg", "sigstore"})
    assert bump.verify(tmp_path, "1.13.11") == ["gpg: ok", "sigstore: ok"]
    verifiers(bump, monkeypatch, {"gpg", "sigstore"}, failing={"sigstore"})
    with pytest.raises(SystemExit) as caught:
        bump.verify(tmp_path, "1.13.11")
    assert caught.value.code == 1


def test_no_verifier_is_its_own_exit_code(bump, monkeypatch, tmp_path):
    verifiers(bump, monkeypatch, set())
    with pytest.raises(SystemExit) as caught:
        bump.verify(tmp_path, "1.13.11")
    assert caught.value.code == 2


def serve_release(bump, version, digests):
    bump.served.update({"SHA256SUMS": sums_file(version, digests), "SHA256SUMS.gpgsig": b"", "SHA256SUMS.sig": b"", "SHA256SUMS.pem": b""})


def test_signed_sums_takes_the_pinned_platforms(bump, monkeypatch):
    verifiers(bump, monkeypatch, {"gpg"})
    digests = {**{p: "1" * 64 for p in tofu.CHECKSUMS}, "windows_amd64": "2" * 64}
    serve_release(bump, "1.14.0", digests)
    sums, checks = bump.signed_sums("1.14.0", list(tofu.CHECKSUMS))
    assert sums == {p: "1" * 64 for p in tofu.CHECKSUMS} and checks == ["gpg: ok"]


def test_signed_sums_missing_a_platform(bump, monkeypatch):
    verifiers(bump, monkeypatch, {"gpg"})
    serve_release(bump, "1.14.0", {"linux_amd64": "1" * 64})
    with pytest.raises(SystemExit):
        bump.signed_sums("1.14.0", list(tofu.CHECKSUMS))


def run_main(bump, monkeypatch, *args):
    monkeypatch.setattr(bump.sys, "argv", ["bump_tofu.py", *args])
    bump.main()


def test_check_passes_for_the_current_pin(bump, monkeypatch, capsys):
    verifiers(bump, monkeypatch, {"cosign"})
    serve_release(bump, tofu.PINNED, tofu.CHECKSUMS)
    run_main(bump, monkeypatch, "--check")
    assert "all 4 pinned checksums match" in capsys.readouterr().out


def test_check_fails_when_a_checksum_differs(bump, monkeypatch):
    verifiers(bump, monkeypatch, {"cosign"})
    serve_release(bump, tofu.PINNED, {**tofu.CHECKSUMS, "linux_arm64": "0" * 64})
    with pytest.raises(SystemExit):
        run_main(bump, monkeypatch, "--check")


def test_dry_run_changes_nothing_and_a_bump_writes(bump, monkeypatch, capsys):
    verifiers(bump, monkeypatch, {"gpg"})
    new = {p: "3" * 64 for p in tofu.CHECKSUMS}
    serve_release(bump, "1.14.0", new)
    before = bump.TOFU_PY.read_text()
    run_main(bump, monkeypatch, "1.14.0", "--dry-run")
    assert bump.TOFU_PY.read_text() == before
    assert f"OpenTofu {tofu.PINNED} -> 1.14.0" in capsys.readouterr().out
    run_main(bump, monkeypatch, "1.14.0")
    assert bump.current_pin() == ("1.14.0", new)


def test_a_bad_version(bump, monkeypatch):
    with pytest.raises(SystemExit):
        run_main(bump, monkeypatch, "latest")
