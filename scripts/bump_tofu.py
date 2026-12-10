#!/usr/bin/env python3
"""Pin an OpenTofu release in src/suse_demo/tofu.py, from its signed checksums.

    scripts/bump_tofu.py [VERSION]      pin VERSION (default: the latest release)
    scripts/bump_tofu.py --check        verify the current pin, change nothing
    scripts/bump_tofu.py VERSION --dry-run

The tool checks a downloaded OpenTofu against the SHA256 sums in tofu.py, which
ship inside the package: a download is trusted no more than the tool itself.
So the signature that matters is checked here, once, when the pin changes,
rather than on every download. The release's SHA256SUMS file is checked with
every verifier installed, and at least one is required:

- gpg: against OpenTofu's signing key, fetched from get.opentofu.org and
  accepted only if its fingerprint is OPENTOFU_KEY below;
- cosign or sigstore: the keyless signature, whose certificate must have been
  issued to OpenTofu's release workflow on the release's branch (v1.13 for
  1.13.x) by GitHub Actions.

Only the standard library: runs with any python3, no virtualenv needed.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

TOFU_PY = Path(__file__).resolve().parent.parent / "src" / "suse_demo" / "tofu.py"
RELEASES = "https://api.github.com/repos/opentofu/opentofu/releases/latest"
ASSET = "https://github.com/opentofu/opentofu/releases/download/v{version}/tofu_{version}_{name}"
KEY_URL = "https://get.opentofu.org/opentofu.asc"
# OpenTofu's release signing key. Checked against the key get.opentofu.org
# serves, the issuer in the 1.13.11 signature, and OpenTofu's own install
# scripts (get.opentofu.org/install-opentofu.sh) and tofudl.
OPENTOFU_KEY = "E3E6E43D84CB852EADB0051D0C0AF313E5FD9F80"
OIDC_ISSUER = "https://token.actions.githubusercontent.com"
IDENTITY = "https://github.com/opentofu/opentofu/.github/workflows/release.yml@refs/heads/v{branch}"


def fail(message: str, code: int = 1) -> None:
    print(f"error: {message}", file=sys.stderr)
    sys.exit(code)


def fetch(url: str, dest: Path | None = None) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "suse-demo-bump-tofu"})
    with urllib.request.urlopen(request, timeout=60) as response:
        data = response.read()
    if dest:
        dest.write_bytes(data)
    return data


def current_pin() -> tuple[str, dict[str, str]]:
    text = TOFU_PY.read_text()
    pinned = re.search(r'^PINNED = "([^"]+)"', text, re.M)
    block = re.search(r"^CHECKSUMS = \{\n(.*?)^\}", text, re.M | re.S)
    if not pinned or not block:
        fail(f"cannot find PINNED and CHECKSUMS in {TOFU_PY}")
    sums = dict(re.findall(r'"([a-z0-9_]+)": "([0-9a-f]{64})"', block.group(1)))
    return pinned.group(1), sums


# --- Verifiers ----------------------------------------------------------------


def run(args: list[str], **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(args, capture_output=True, text=True, **kwargs)


def reason(checked: subprocess.CompletedProcess) -> str:
    """The last line a failed verifier printed: its reason, without a traceback."""
    lines = [line.strip() for line in (checked.stderr or checked.stdout).splitlines() if line.strip()]
    return lines[-1] if lines else f"exit {checked.returncode}"


def verify_gpg(folder: Path) -> str:
    home = Path(tempfile.mkdtemp(prefix="gnupg-"))
    os.chmod(home, 0o700)
    env = dict(os.environ, GNUPGHOME=str(home))
    try:
        fetch(KEY_URL, folder / "opentofu.asc")
        imported = run(["gpg", "--batch", "--import", str(folder / "opentofu.asc")], env=env)
        if imported.returncode != 0:
            raise RuntimeError(f"could not import {KEY_URL}: {imported.stderr.strip()}")
        listed = run(["gpg", "--batch", "--with-colons", "--fingerprint"], env=env).stdout
        primaries = [line.split(":")[9] for line in listed.splitlines() if line.startswith("fpr:")]
        if OPENTOFU_KEY not in primaries:
            raise RuntimeError(f"{KEY_URL} is not the pinned key {OPENTOFU_KEY} (it has {', '.join(primaries) or 'none'})")
        checked = run(
            ["gpg", "--batch", "--status-fd", "1", "--verify", str(folder / "SHA256SUMS.gpgsig"), str(folder / "SHA256SUMS")], env=env
        )
        valid = [line.split() for line in checked.stdout.splitlines() if line.startswith("[GNUPG:] VALIDSIG ")]
        # VALIDSIG <signing key fpr> ... <primary key fpr> is the last field.
        if checked.returncode != 0 or not valid or valid[0][-1] != OPENTOFU_KEY:
            raise RuntimeError(f"bad GPG signature: {reason(checked)}")
        return f"gpg: signed by {OPENTOFU_KEY}"
    finally:
        shutil.rmtree(home, ignore_errors=True)


def verify_cosign(folder: Path, branch: str) -> str:
    identity = IDENTITY.format(branch=branch)
    checked = run(
        [
            "cosign", "verify-blob",
            "--certificate", str(folder / "SHA256SUMS.pem"),
            "--signature", str(folder / "SHA256SUMS.sig"),
            "--certificate-identity", identity,
            "--certificate-oidc-issuer", OIDC_ISSUER,
            str(folder / "SHA256SUMS"),
        ]
    )  # fmt: skip
    if checked.returncode != 0:
        raise RuntimeError(f"bad cosign signature: {reason(checked)}")
    return f"cosign: certificate for {identity}"


def verify_sigstore(folder: Path, branch: str) -> str:
    identity = IDENTITY.format(branch=branch)
    # The release ships the certificate base64-encoded; sigstore wants the PEM.
    (folder / "cert.pem").write_bytes(base64.b64decode((folder / "SHA256SUMS.pem").read_bytes()))
    checked = run(
        [
            "sigstore", "verify", "identity",
            "--certificate", str(folder / "cert.pem"),
            "--signature", str(folder / "SHA256SUMS.sig"),
            "--cert-identity", identity,
            "--cert-oidc-issuer", OIDC_ISSUER,
            str(folder / "SHA256SUMS"),
        ]
    )  # fmt: skip
    if checked.returncode != 0:
        raise RuntimeError(f"bad sigstore signature: {reason(checked)}")
    return f"sigstore: certificate for {identity}"


def verify(folder: Path, version: str) -> list[str]:
    """Runs every installed verifier on SHA256SUMS; all must pass, and at least one must run."""
    branch = ".".join(version.split(".")[:2])
    verifiers = {
        "gpg": lambda: verify_gpg(folder),
        "cosign": lambda: verify_cosign(folder, branch),
        "sigstore": lambda: verify_sigstore(folder, branch),
    }
    available = [name for name in verifiers if shutil.which(name)]
    if not available:
        fail(
            "no signature verifier installed. Install one of: gpg (brew install gnupg), "
            "cosign (brew install cosign) or sigstore (uv tool install sigstore)",
            code=2,
        )
    results = []
    for name in available:
        try:
            results.append(verifiers[name]())
        except RuntimeError as exc:
            fail(f"tofu_{version}_SHA256SUMS: {exc}")
    return results


# --- The pin ------------------------------------------------------------------


def signed_sums(version: str, platforms: list[str]) -> tuple[dict[str, str], list[str]]:
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        for name in ("SHA256SUMS", "SHA256SUMS.gpgsig", "SHA256SUMS.sig", "SHA256SUMS.pem"):
            try:
                fetch(ASSET.format(version=version, name=name), folder / name)
            except OSError as exc:
                fail(f"could not download tofu_{version}_{name}: {exc}")
        checks = verify(folder, version)
        lines = (folder / "SHA256SUMS").read_text().splitlines()
    sums = {}
    for line in lines:
        digest, _, name = line.partition("  ")
        if found := re.fullmatch(rf"tofu_{re.escape(version)}_([a-z0-9_]+)\.zip", name.strip()):
            sums[found.group(1)] = digest
    missing = [p for p in platforms if p not in sums]
    if missing:
        fail(f"OpenTofu {version} has no zip for {', '.join(missing)}")
    return {p: sums[p] for p in platforms}, checks


def write_pin(version: str, sums: dict[str, str]) -> None:
    text = TOFU_PY.read_text()
    text = re.sub(r'^PINNED = "[^"]+"', f'PINNED = "{version}"', text, count=1, flags=re.M)
    block = "CHECKSUMS = {\n" + "".join(f'    "{p}": "{d}",\n' for p, d in sums.items()) + "}"
    text = re.sub(r"^CHECKSUMS = \{\n.*?^\}", block, text, count=1, flags=re.M | re.S)
    TOFU_PY.write_text(text)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("version", nargs="?", help="release to pin, e.g. 1.13.11 (default: the latest)")
    parser.add_argument("--check", action="store_true", help="verify the current pin; change nothing")
    parser.add_argument("--dry-run", action="store_true", help="show the new pin without writing it")
    args = parser.parse_args()

    pinned, current = current_pin()
    if args.check:
        if args.version and args.version != pinned:
            fail(f"--check verifies the current pin ({pinned}); leave out the version")
        version = pinned
    else:
        version = (args.version or json.loads(fetch(RELEASES))["tag_name"]).removeprefix("v")
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        fail(f"{version!r} is not a release version such as 1.13.11")

    sums, checks = signed_sums(version, list(current))
    for line in checks:
        print(f"verified {line}")

    if args.check:
        wrong = [p for p in current if current[p] != sums[p]]
        if wrong:
            fail(f"tofu.py pins {pinned} with checksums that are not in its signed SHA256SUMS: {', '.join(wrong)}")
        print(f"OpenTofu {pinned}: all {len(current)} pinned checksums match the signed SHA256SUMS")
        return
    if version == pinned and sums == current:
        print(f"OpenTofu {version} is already pinned, with these checksums")
        return
    print(f"OpenTofu {pinned} -> {version}")
    for platform, digest in sums.items():
        print(f"  {platform}: {digest}")
    if args.dry_run:
        print("(dry run: tofu.py unchanged)")
        return
    write_pin(version, sums)
    print(
        f"Wrote {TOFU_PY.relative_to(TOFU_PY.parent.parent.parent)}. Check SUPPORTED there still allows it, then test with 'suse-demo validate'."
    )


if __name__ == "__main__":
    main()
