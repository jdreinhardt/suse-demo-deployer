"""The suse-demo TUI: environments, a wizard that writes them, and runs you can watch.

Textual is imported only here and below, so the CLI starts without it.
Everything the screens do to an environment goes through operations.py,
the same code the CLI runs.
"""

from __future__ import annotations

from pathlib import Path


def run(start: str = "home", env_name: str | None = None, new_name: str | None = None, envs: Path | None = None) -> Path | None:
    """Opens the app at home, the wizard for a new file, or the wizard on env_name.
    Returns the file the wizard wrote, if it wrote one."""
    from .app import DemoApp

    app = DemoApp(start=start, env_name=env_name, new_name=new_name, envs=envs or Path("envs"))
    app.run()
    return app.written
