"""The app: home first, or straight into the wizard (suse-demo new / suse-demo edit)."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from textual.app import App

from .environment import EnvironmentScreen
from .home import Home
from .wizard import Wizard


class DemoApp(App):
    CSS_PATH = "app.tcss"
    TITLE = "suse-demo"

    def __init__(self, start: str = "home", env_name: str | None = None, new_name: str | None = None, envs: Path = Path("envs")):
        super().__init__()
        self.start, self.env_name, self.new_name, self.envs = start, env_name, new_name, envs
        self.written: Path | None = None

    def on_mount(self) -> None:
        if self.start == "home":
            self.push_screen(Home(self.envs))
        elif self.start == "environment":
            self.push_screen(EnvironmentScreen(self.env_name), lambda _: self.exit())
        else:  # the wizard alone: leaving it leaves the app
            self.push_screen(Wizard(self.envs, self.env_name, self.new_name), self._wizard_alone)

    def _wizard_alone(self, written: Path | None) -> None:
        self.written = written
        self.exit(written)

    def open_wizard(self, env_name: str | None, after: Callable[[], None] | None = None) -> None:
        """The wizard over the current screen; a file it writes opens next (a new one) or refreshes (an edit)."""

        def done(written: Path | None) -> None:
            if written is None:
                return
            self.written = written
            self.notify(f"Wrote {written}")
            if after:
                after()
            elif env_name is None:
                self.push_screen(EnvironmentScreen(str(written)))
            if isinstance(self.screen, Home):
                self.screen.action_refresh()

        self.push_screen(Wizard(self.envs, env_name, None), done)
