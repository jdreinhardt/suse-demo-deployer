"""suse-demo completion: find the shell suse-demo was run from and set up Tab
completion in it.

The scripts come from click (_SUSE_DEMO_COMPLETE=<shell>_source). Each one
asks suse-demo what to offer on every Tab, so a script written once keeps
working after upgrades and new commands.

- fish loads ~/.config/fish/completions/suse-demo.fish on the first Tab.
- zsh and bash get the script in ~/.local/share/suse-demo/ and a line in
  their startup file that loads it. Loading a file, rather than eval-ing
  suse-demo's output there, keeps Python out of every shell start.
"""

from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

SHELLS = ("fish", "zsh", "bash")
MARK = "# suse-demo shell completion, added by 'suse-demo completion'"


def shell_name(command: str) -> str | None:
    """fish, zsh or bash from what ps shows for a process, such as
    /bin/zsh, -fish (a login shell) or /opt/homebrew/bin/bash."""
    name = Path(command.strip().lstrip("-")).name
    return name if name in SHELLS else None


def _parent(pid: int) -> tuple[int, str] | None:
    """The parent of pid and its command, from ps (macOS and Linux)."""
    try:
        out = subprocess.run(["ps", "-o", "ppid=,comm=", "-p", str(pid)], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    ppid, _, command = out.strip().partition(" ")
    return (int(ppid), command.strip()) if ppid.isdigit() else None


def detect(environ: dict[str, str] | None = None, pid: int | None = None, steps: int = 5) -> str | None:
    """The shell suse-demo was run from: the nearest shell among its
    ancestors (a launcher such as uv run may sit between), else $SHELL,
    the login shell."""
    environ = os.environ if environ is None else environ
    current = os.getppid() if pid is None else pid
    for _ in range(steps):
        if current <= 1:
            break
        found = _parent(current)
        if found is None:
            break
        # ps on the current process gives its own command and its parent.
        if name := shell_name(found[1]):
            return name
        current = found[0]
    return shell_name(environ.get("SHELL", ""))


@dataclass
class Setup:
    script: Path  # where the completion script goes
    rc: Path | None  # the startup file that loads it (None for fish)
    lines: list[str]  # what the startup file gets


def setup_for(shell: str, home: Path, environ: dict[str, str], platform: str = sys.platform) -> Setup:
    if shell == "fish":
        config = Path(environ.get("XDG_CONFIG_HOME") or home / ".config")
        return Setup(config / "fish" / "completions" / "suse-demo.fish", None, [])
    data = Path(environ.get("XDG_DATA_HOME") or home / ".local" / "share")
    script = data / "suse-demo" / f"completion.{shell}"
    # $HOME rather than the full path, so a startup file synced to another machine still works.
    shown = f"$HOME/{script.relative_to(home)}" if script.is_relative_to(home) else str(script)
    load = f'[ -f "{shown}" ] && source "{shown}"'
    if shell == "zsh":
        rc = Path(environ.get("ZDOTDIR") or home) / ".zshrc"
        # compdef, which the script calls, comes from compinit. Frameworks such
        # as Oh My Zsh run it; a plain .zshrc may not.
        return Setup(script, rc, [MARK, "(( $+functions[compdef] )) || { autoload -Uz compinit && compinit }", load])
    # macOS terminals start login shells, which read .bash_profile; Linux ones read .bashrc.
    rc = home / (".bash_profile" if platform == "darwin" else ".bashrc")
    return Setup(script, rc, [MARK, load])


def install(
    shell: str, source: str, home: Path | None = None, environ: dict[str, str] | None = None, platform: str = sys.platform
) -> list[str]:
    """Writes the script and, for zsh and bash, adds the lines that load it to
    the startup file unless it has them. Returns what it did, as sentences."""
    home = Path.home() if home is None else home
    setup = setup_for(shell, home, os.environ if environ is None else environ, platform)
    done = []
    setup.script.parent.mkdir(parents=True, exist_ok=True)
    setup.script.write_text(source if source.endswith("\n") else source + "\n")
    done.append(f"Wrote {setup.script}")
    if setup.rc is not None:
        text = setup.rc.read_text() if setup.rc.exists() else ""
        if setup.lines[-1] in text:
            done.append(f"{setup.rc} already loads it")
        else:
            gap = "" if not text or text.endswith("\n\n") else ("\n" if text.endswith("\n") else "\n\n")
            setup.rc.parent.mkdir(parents=True, exist_ok=True)
            with setup.rc.open("a") as handle:
                handle.write(gap + "\n".join(setup.lines) + "\n")
            done.append(f"Added {len(setup.lines) - 1} line{'s' if len(setup.lines) > 2 else ''} to {setup.rc} to load it")
    return done
