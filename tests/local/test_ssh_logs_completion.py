"""suse-demo ssh, suse-demo logs and shell completion, on a deployed toy
component whose script lists two hosts: one public, one reached through it."""

import json
import shlex

import pytest
from builders import script_component
from click.testing import CliRunner

from suse_demo import cli, logs

HOSTS = {
    "web": {"public_ip": "3.14.1.2", "private_ip": "10.0.1.5", "ssh_user": "ec2-user"},
    "db": {"private_ip": "10.0.1.9", "ssh_user": "ec2-user"},
}
LISTS_HOSTS = f"""#!/bin/sh
echo "configuring the hosts"
printf '%s' '{json.dumps({"hosts": HOSTS})}' > "$SUSE_DEMO_OUTPUTS"
"""


@pytest.fixture
def deployed(project):
    spec = script_component("app", hosts={"servers": "${{ stages.only.outputs.hosts }}"})
    project.ws.component(spec, files={"run.sh": LISTS_HOSTS})
    project.env({"app": {"src": "app"}})
    project.trusted_up()
    return project


def test_ssh_lists_the_hosts_without_a_name(deployed):
    out = deployed.demo("ssh", "-e", "t1").output
    assert "web" in out and "db" in out and "3.14.1.2" in out and "'suse-demo ssh -e t1 HOST'" in out


def test_ssh_goes_through_the_public_host_to_a_private_one(deployed):
    argv = shlex.split(deployed.demo("ssh", "-e", "t1", "db", "--print", "--", "uptime").output)
    known = str(deployed.build() / "known_hosts")
    assert argv[:2] == ["ssh", "-i"] and argv[2] == str(deployed.ws.key)
    assert f"UserKnownHostsFile={known}" in argv and argv[-2:] == ["ec2-user@10.0.1.9", "uptime"]
    proxy = next(a for a in argv if a.startswith("ProxyCommand="))
    assert proxy.endswith("-W %h:%p ec2-user@3.14.1.2")


def test_ssh_runs_ssh_in_its_place(deployed, monkeypatch):
    ran = []
    monkeypatch.setattr(cli.os, "execvp", lambda program, argv: ran.append((program, argv)))
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/usr/bin/ssh")
    deployed.demo("ssh", "-e", "t1", "we", "-l", "root")
    ((program, argv),) = ran
    assert program == "ssh" and argv[-1] == "root@3.14.1.2"


def test_a_full_down_forgets_the_host_keys(deployed):
    (deployed.build() / "known_hosts").write_text("3.14.1.2 ssh-ed25519 AAAA\n")
    deployed.demo("down", "-e", "t1", "-y")
    assert not (deployed.build() / "known_hosts").exists()


def test_logs_lists_and_shows_the_last_run(deployed):
    deployed.demo("up", "-e", "t1", "--skip-checks")  # current: nothing runs, so the log has one run
    listed = deployed.demo("logs", "-e", "t1").output
    assert "app.only" in listed and "tool" in listed
    shown = deployed.demo("logs", "-e", "t1", "app").output
    assert shown.startswith("===== ") and "up app.only" in shown and "configuring the hosts" in shown
    (deployed.build() / "logs" / "app.only.log").open("a").write("===== later up app.only\nagain\n")
    assert deployed.demo("logs", "-e", "t1", "app.only").output == "===== later up app.only\nagain\n"
    assert "configuring the hosts" in deployed.demo("logs", "-e", "t1", "app.only", "--all").output
    assert "no log 'nope'" in deployed.demo("logs", "-e", "t1", "nope", expect=1).output


def test_logs_follow_prints_the_last_run_then_what_is_added(deployed, monkeypatch):
    def follow(path, write, start=None, **kwargs):
        assert start == path.stat().st_size  # what was shown is not shown twice
        write("more\n")

    monkeypatch.setattr(logs, "follow", follow)
    out = deployed.demo("logs", "-e", "t1", "app.only", "-f").output
    assert "configuring the hosts" in out and out.endswith("more\n")


def complete(*words: str) -> list[str]:
    """What bash would offer after words; the last one is being typed."""
    environ = {"_SUSE_DEMO_COMPLETE": "bash_complete", "COMP_WORDS": " ".join(["suse-demo", *words]), "COMP_CWORD": str(len(words))}
    result = CliRunner().invoke(cli.cli, [], prog_name="suse-demo", env=environ)
    return [line.split(",", 1)[1] for line in result.output.splitlines() if line]


def test_completion_offers_environments_components_stages_and_logs(deployed):
    deployed.env({"app": {"src": "app"}}, name="t2")
    assert complete("up", "-e", "") == ["t1", "t2"]
    assert complete("up", "-e", "t1", "") == ["app"]
    assert complete("up", "-e", "t1", "app", "") == []  # given already
    assert complete("up", "-e", "t1", "--until", "a") == ["app.only"]
    assert complete("inputs", "-e", "t1", "a") == ["app"]
    assert complete("logs", "-e", "t1", "") == ["app.only", "tool"]
    assert complete("ttl", "show", "-e", "t") == ["t1", "t2"]
    assert complete("up", "-e", "nowhere", "") == []  # an unreadable file offers nothing, quietly


def complete_types(*words: str) -> list[str]:
    environ = {"_SUSE_DEMO_COMPLETE": "bash_complete", "COMP_WORDS": " ".join(["suse-demo", *words]), "COMP_CWORD": str(len(words))}
    return [line for line in CliRunner().invoke(cli.cli, [], prog_name="suse-demo", env=environ).output.splitlines() if line]


def test_without_envs_the_environment_completes_as_a_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert complete_types("up", "-e", "de") == ["file,de"]


def test_the_bash_script_loads_in_the_bash_macos_ships():
    """bash 3.2 has no compopt and no complete -o nosort, which click's own
    script uses; a script with either fails to load there."""
    result = CliRunner().invoke(cli.cli, [], prog_name="suse-demo", env={"_SUSE_DEMO_COMPLETE": "bash_source"})
    assert "complete -F __suse_demo_completion suse-demo" in result.output
    assert "compopt" not in result.output and "nosort" not in result.output
    assert "not supported" not in result.output


def test_completion_installs_for_the_shell_named(project, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("ZDOTDIR", raising=False)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    out = project.demo("completion", "zsh").output
    script = tmp_path / "home" / ".local" / "share" / "suse-demo" / "completion.zsh"
    assert "compdef _suse_demo_completion suse-demo" in script.read_text()
    assert "Open a new zsh" in out
    assert "_SUSE_DEMO_COMPLETE=zsh_complete" in project.demo("completion", "zsh", "--print").output


def test_completion_says_so_when_it_cannot_tell_the_shell(project, monkeypatch):
    monkeypatch.setattr(cli.completion_mod, "detect", lambda: None)
    assert "suse-demo completion zsh" in project.demo("completion", expect=1).output
