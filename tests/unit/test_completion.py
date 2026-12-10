"""suse-demo completion: which shell it is run from, and what it installs (completion.py)."""

import pytest

from suse_demo import completion

ZSH_SOURCE = "#compdef suse-demo\n_suse_demo_completion() { :; }\n"


@pytest.mark.parametrize(
    ("command", "shell"),
    [
        ("/bin/zsh", "zsh"),
        ("-fish", "fish"),
        ("/opt/homebrew/bin/bash", "bash"),
        ("-zsh", "zsh"),
        ("python3.11", None),
        ("uv", None),
        ("", None),
    ],
)
def test_a_shell_is_known_by_its_command(command, shell):
    assert completion.shell_name(command) == shell


def test_the_nearest_shell_among_the_ancestors_wins_over_the_login_shell(monkeypatch):
    # suse-demo (100) <- uv (90) <- zsh (80) <- fish (70), with fish the login shell.
    tree = {100: (90, "python3.11"), 90: (80, "uv"), 80: (70, "-zsh"), 70: (1, "-fish")}
    monkeypatch.setattr(completion, "_parent", tree.get)
    assert completion.detect({"SHELL": "/opt/homebrew/bin/fish"}, pid=100) == "zsh"


def test_without_a_shell_among_the_ancestors_the_login_shell_is_used(monkeypatch):
    monkeypatch.setattr(completion, "_parent", lambda pid: None)  # no ps, as on Windows
    assert completion.detect({"SHELL": "/bin/bash"}, pid=100) == "bash"
    assert completion.detect({}, pid=100) is None


def test_fish_gets_a_completions_file_and_no_startup_line(tmp_path):
    done = completion.install("fish", "complete -c suse-demo", home=tmp_path, environ={})
    path = tmp_path / ".config" / "fish" / "completions" / "suse-demo.fish"
    assert path.read_text() == "complete -c suse-demo\n"
    assert done == [f"Wrote {path}"]
    assert completion.install("fish", "x", home=tmp_path, environ={"XDG_CONFIG_HOME": str(tmp_path / "cfg")})
    assert (tmp_path / "cfg" / "fish" / "completions" / "suse-demo.fish").exists()


def test_zsh_gets_a_script_and_lines_that_load_it_once(tmp_path):
    rc = tmp_path / ".zshrc"
    rc.write_text("export EDITOR=vim")  # no newline at the end
    completion.install("zsh", ZSH_SOURCE, home=tmp_path, environ={})
    assert (tmp_path / ".local" / "share" / "suse-demo" / "completion.zsh").read_text() == ZSH_SOURCE
    assert rc.read_text() == (
        "export EDITOR=vim\n\n"
        f"{completion.MARK}\n"
        "(( $+functions[compdef] )) || { autoload -Uz compinit && compinit }\n"
        '[ -f "$HOME/.local/share/suse-demo/completion.zsh" ] && source "$HOME/.local/share/suse-demo/completion.zsh"\n'
    )
    before = rc.read_text()
    done = completion.install("zsh", ZSH_SOURCE + "# newer\n", home=tmp_path, environ={})
    assert rc.read_text() == before and done[-1] == f"{rc} already loads it"
    assert (tmp_path / ".local" / "share" / "suse-demo" / "completion.zsh").read_text().endswith("# newer\n")


def test_zsh_honours_zdotdir(tmp_path):
    completion.install("zsh", ZSH_SOURCE, home=tmp_path, environ={"ZDOTDIR": str(tmp_path / "zdot")})
    assert (tmp_path / "zdot" / ".zshrc").exists() and not (tmp_path / ".zshrc").exists()


@pytest.mark.parametrize(("platform", "rc"), [("darwin", ".bash_profile"), ("linux", ".bashrc")])
def test_bash_uses_the_startup_file_its_terminals_read(tmp_path, platform, rc):
    completion.install("bash", "complete -F f suse-demo", home=tmp_path, environ={}, platform=platform)
    text = (tmp_path / rc).read_text()
    assert text.startswith(completion.MARK) and 'source "$HOME/.local/share/suse-demo/completion.bash"' in text
    assert "compinit" not in text
