"""Driving the real CLI in this process, for the local, aws and live tiers."""

from __future__ import annotations

import json
import shutil
from dataclasses import dataclass
from pathlib import Path

import yaml
from botocore.exceptions import BotoCoreError, ClientError, NoCredentialsError
from click.testing import CliRunner

from suse_demo import aws, cli, proc
from suse_demo.actions import ansible as ansible_action
from suse_demo.actions import terraform as terraform_action
from suse_demo.errors import DemoError, ValidationError

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "components"
TOY_TOKEN = "token-value-1234"


def reset_module_state(monkeypatch) -> None:
    """What the tool keeps per process, cleared so each test starts as a new run;
    and a wide console, so lines are not wrapped."""
    terraform_action._initialized.clear()
    monkeypatch.setattr(ansible_action, "_collections_checked", False)
    proc.CANCEL.clear()
    for console in (cli.console, cli.err):
        monkeypatch.setattr(console, "_width", 200)
    monkeypatch.setenv("TOY_TOKEN", TOY_TOKEN)


@dataclass
class Result:
    exit_code: int
    output: str

    def ran(self) -> list[str]:
        """Stage ids the run started, in order."""
        return [line.split()[1] for line in self.output.splitlines() if line.startswith("▶ ")]


def demo(*args: str, expect: int | None = 0, stdin: str | None = None) -> Result:
    """Runs suse-demo ARGS. Errors are reported the way main() reports them."""
    result = CliRunner().invoke(cli.cli, list(args), input=stdin)
    found = Result(result.exit_code, result.output)
    error = result.exception
    if isinstance(error, ValidationError):
        found = Result(1, found.output + "".join(f"  ✖ {p}\n" for p in error.problems))
    elif isinstance(error, DemoError):
        found = Result(1, found.output + f"Error: {error}\n")
    elif isinstance(error, NoCredentialsError):
        found = Result(1, found.output + f"Error: {aws.NO_CREDENTIALS}\n")
    elif isinstance(error, (ClientError, BotoCoreError)):
        found = Result(1, found.output + f"AWS error: {error}\n")
    elif error is not None and not isinstance(error, SystemExit):
        raise error
    if expect is not None:
        assert found.exit_code == expect, found.output
    return found


class Project:
    """A workspace with the toy components and a CLI to drive it."""

    def __init__(self, workspace, tmp_path, monkeypatch):
        self.ws = workspace
        self.root = workspace.root
        self.record = tmp_path / "record.txt"
        self.fail_flag = tmp_path / "fail-now"
        monkeypatch.setenv("TOY_RECORD", str(self.record))
        monkeypatch.setenv("TOY_FAIL", str(self.fail_flag))
        for name in ("toy-net", "toy-app"):
            shutil.copytree(FIXTURES / name, self.root / "src" / name, symlinks=True)

    def env(self, components: dict | None = None, name: str = "t1", **overrides) -> Path:
        components = components if components is not None else {"toy-net": {"src": "toy-net"}, "toy-app": {"src": "toy-app"}}
        overrides.setdefault("secrets", {"token": "env:TOY_TOKEN"})
        return self.ws.env(components, name=name, **overrides)

    def demo(self, *args: str, expect: int | None = 0, stdin: str | None = None) -> Result:
        return demo(*args, expect=expect, stdin=stdin)

    def trusted_up(self, *args: str, env: str = "t1", expect: int | None = 0) -> Result:
        self.demo("trust", "-e", env, "-y")
        return self.demo("up", "-e", env, "--skip-checks", *args, expect=expect)

    def status(self, env: str = "t1") -> dict:
        path = self.root / ".build" / env / "status.json"
        return json.loads(path.read_text())["stages"] if path.exists() else {}

    def states(self, env: str = "t1") -> dict[str, str]:
        return {k: v["state"] for k, v in self.status(env).items()}

    def runs(self) -> list[str]:
        return self.record.read_text().splitlines() if self.record.exists() else []

    def build(self, env: str = "t1") -> Path:
        return self.root / ".build" / env

    def edit(self, rel: str, change) -> None:
        path = self.root / "src" / rel
        path.write_text(change(path.read_text()))

    def component_yaml(self, name: str) -> dict:
        return yaml.safe_load((self.root / "src" / name / "component.yaml").read_text())

    def write_component_yaml(self, name: str, data: dict) -> None:
        (self.root / "src" / name / "component.yaml").write_text(yaml.safe_dump(data, sort_keys=False))
