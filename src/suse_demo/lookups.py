"""What the wizard can offer to pick from, when AWS (or the network) answers.

Each lookup is read-only and returns None on any failure: no credentials, no
network, a refused call, a timeout. The wizard then shows a plain text field,
and `suse-demo validate` checks what was typed.
"""

from __future__ import annotations

import ipaddress
import urllib.request
from pathlib import Path

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from . import aws

QUICK = Config(connect_timeout=3, read_timeout=5, retries={"max_attempts": 1})
CHECKIP = "https://checkip.amazonaws.com"
STATE_HINTS = ("state", "tfstate", "tf-state")
_ERRORS = (BotoCoreError, ClientError, OSError, ValueError)


def _client(service: str, profile: str | None, region: str | None):
    return aws.boto_session(profile, region or "us-east-1", "wizard").client(service, config=QUICK)


def profiles() -> list[str] | None:
    """AWS profiles configured on this machine."""
    try:
        return sorted(boto3.Session().available_profiles) or None
    except _ERRORS:
        return None


def regions(profile: str | None) -> list[str] | None:
    """Regions the account has enabled."""
    try:
        found = _client("ec2", profile, None).describe_regions(AllRegions=False)["Regions"]
    except _ERRORS:
        return None
    return sorted(r["RegionName"] for r in found) or None


def key_pairs(profile: str | None, region: str) -> list[tuple[str, str | None]] | None:
    """EC2 key pairs in region, each with the private key file this machine
    probably holds for it (~/.ssh/<name>.pem, <name>.key or <name>), if any."""
    try:
        found = _client("ec2", profile, region).describe_key_pairs()["KeyPairs"]
    except _ERRORS:
        return None
    ssh = Path.home() / ".ssh"
    pairs = []
    for name in sorted(k["KeyName"] for k in found):
        guess = next((ssh / f for f in (f"{name}.pem", f"{name}.key", name) if (ssh / f).is_file()), None)
        pairs.append((name, str(guess) if guess else None))
    return pairs


def public_ip(timeout: float = 5) -> str | None:
    """This machine's public IPv4 address, as AWS sees it."""
    try:
        with urllib.request.urlopen(CHECKIP, timeout=timeout) as response:
            text = response.read(64).decode().strip()
        address = ipaddress.ip_address(text)
    except (*_ERRORS, UnicodeDecodeError):
        return None
    return str(address) if address.version == 4 else None


def state_buckets(profile: str | None) -> list[str] | None:
    """S3 buckets whose names suggest they hold state."""
    try:
        found = _client("s3", profile, None).list_buckets()["Buckets"]
    except _ERRORS:
        return None
    return sorted(b["Name"] for b in found if any(hint in b["Name"] for hint in STATE_HINTS))
