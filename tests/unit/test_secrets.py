import os

import pytest

from suse_demo.errors import DemoError
from suse_demo.secrets import Secret, SecretResolver, contains_secret, redact


def test_env_references(monkeypatch):
    monkeypatch.setenv("TOKEN", "s3cret")
    value = SecretResolver({"t": "env:TOKEN"}).get("t")
    assert value == "s3cret" and isinstance(value, Secret) and repr(value) == "Secret(***)"


def test_values_are_read_once(monkeypatch):
    monkeypatch.setenv("TOKEN", "one")
    resolver = SecretResolver({"t": "env:TOKEN"})
    resolver.get("t")
    monkeypatch.setenv("TOKEN", "two")
    assert resolver.get("t") == "one"


def test_file_references_need_mode_600(tmp_path):
    secret = tmp_path / "s"
    secret.write_text("value\n")
    secret.chmod(0o644)
    resolver = SecretResolver({"s": f"file:{secret}"})
    with pytest.raises(DemoError, match="readable by others; chmod 600"):
        resolver.get("s")
    assert resolver.problems() == [f"secret s: {secret} is readable by others; chmod 600 it"]
    secret.chmod(0o600)
    assert SecretResolver({"s": f"file:{secret}"}).get("s") == "value"


def test_op_references_use_the_cli(tmp_path, monkeypatch):
    fake = tmp_path / "bin" / "op"
    fake.parent.mkdir()
    fake.write_text(
        '#!/bin/sh\n[ "$1 $2 $3" = "read --no-newline op://v/i/f" ] && printf from-op && exit 0\necho "no such item" >&2\nexit 1\n'
    )
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake.parent}{os.pathsep}{os.environ['PATH']}")
    assert SecretResolver({"s": "op://v/i/f"}).get("s") == "from-op"
    with pytest.raises(DemoError, match="op read failed: no such item"):
        SecretResolver({"s": "op://v/i/other"}).get("s")


def test_op_that_never_answers_times_out(tmp_path, monkeypatch):
    import suse_demo.secrets as secrets

    fake = tmp_path / "bin" / "op"
    fake.parent.mkdir()
    fake.write_text("#!/bin/sh\nexec sleep 30\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake.parent}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(secrets, "OP_TIMEOUT", 0.5)
    with pytest.raises(DemoError, match="op read gave no answer in 0.5s; is 1Password unlocked"):
        SecretResolver({"s": "op://v/i/f"}).get("s")


def test_op_without_the_cli(monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path))
    resolver = SecretResolver({"s": "op://v/i/f"})
    assert resolver.problems() == ["secret s: needs the 1Password CLI (op)"]
    with pytest.raises(DemoError, match="needs the 1Password CLI"):
        resolver.get("s")


def test_problems_and_unknown_names(tmp_path):
    resolver = SecretResolver({"a": "env:SUSE_DEMO_TEST_UNSET", "b": f"file:{tmp_path}/missing"})
    assert resolver.problems() == [
        "secret a: environment variable SUSE_DEMO_TEST_UNSET is not set",
        f"secret b: {tmp_path}/missing does not exist",
    ]
    with pytest.raises(DemoError, match="'c' is not defined under secrets"):
        resolver.get("c")


def test_contains_and_redact():
    value = {"a": [1, Secret("x")], "b": "plain"}
    assert contains_secret(value) and not contains_secret({"a": ["x"]})
    assert redact(value) == {"a": [1, "***"], "b": "plain"}


def test_a_value_kept_in_a_file_is_the_owners_alone(tmp_path, monkeypatch):
    from suse_demo.secrets import store_in_file

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    existing = tmp_path / "suse-demo" / "secrets" / "e1" / "token"
    existing.parent.mkdir(parents=True)
    existing.write_text("old")
    existing.chmod(0o644)
    ref = store_in_file("e1", "token", "new value")
    assert ref.startswith("file:") and ref.endswith("suse-demo/secrets/e1/token")
    assert existing.read_text() == "new value" and existing.stat().st_mode & 0o777 == 0o600
    assert SecretResolver({"t": ref}).get("t") == "new value"
