"""lookups: the wizard's pick lists, and None whenever AWS does not answer."""

import io
import urllib.request

import boto3
import pytest

from suse_demo import lookups


def test_regions_and_key_pairs(isolated):
    ec2 = boto3.client("ec2", region_name="us-east-2")
    for name in ("demo-key", "other"):
        ec2.create_key_pair(KeyName=name)
    ssh = isolated / ".ssh"
    ssh.mkdir()
    (ssh / "demo-key.pem").write_text("key")
    assert "us-east-2" in lookups.regions(None)
    assert lookups.key_pairs(None, "us-east-2") == [("demo-key", str(ssh / "demo-key.pem")), ("other", None)]
    assert lookups.key_pairs(None, "eu-west-1") == []


def test_state_buckets_are_the_ones_that_look_like_state():
    s3 = boto3.client("s3", region_name="us-east-1")
    for name in ("team-tf-states-1234", "photos", "demo-tfstate"):
        s3.create_bucket(Bucket=name)
    assert lookups.state_buckets(None) == ["demo-tfstate", "team-tf-states-1234"]


def test_profiles_from_the_config_file(isolated, monkeypatch):
    config = isolated / "aws-config"
    config.write_text("[default]\nregion = us-east-2\n[profile demos]\nregion = us-east-2\n")
    monkeypatch.setenv("AWS_CONFIG_FILE", str(config))
    assert lookups.profiles() == ["default", "demos"]


def test_without_credentials_every_lookup_is_none(monkeypatch):
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
        monkeypatch.delenv(name)
    assert lookups.regions(None) is None
    assert lookups.key_pairs(None, "us-east-2") is None
    assert lookups.state_buckets(None) is None
    assert lookups.regions("no-such-profile") is None


@pytest.mark.parametrize(
    "answer, expected",
    [(b"198.51.100.7\n", "198.51.100.7"), (b"<html>captive portal</html>", None), (b"2001:db8::1\n", None), (OSError("offline"), None)],
)
def test_public_ip(monkeypatch, answer, expected):
    def urlopen(url, timeout):
        assert url == lookups.CHECKIP
        if isinstance(answer, Exception):
            raise answer
        return io.BytesIO(answer)

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    assert lookups.public_ip() == expected
