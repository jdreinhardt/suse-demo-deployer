"""The app: home first, or straight into the wizard (suse-demo new / suse-demo edit)."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from textual.app import App
from textual.binding import Binding
from textual.screen import ModalScreen

from .environment import EnvironmentScreen
from .home import Home
from .modals import Shortcuts, key_name
from .wizard import Wizard


class DemoApp(App):
    CSS_PATH = "app.tcss"
    TITLE = "suse-demo"
    BINDINGS = [Binding("question_mark", "keys", "Keys", show=False)]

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

    async def action_quit(self) -> None:
        """Ctrl+Q, refused during a run as Back is: the window would close
        while the run went on unseen, tofu with it, until it ended."""
        for screen in self.screen_stack:
            if isinstance(screen, EnvironmentScreen) and screen.running:
                asking = self.screen is not screen  # a dialog over it: the run's question
                self.notify(
                    f"{screen.running} is running; " + ("answer its question first" if asking else "Stop it first"), severity="warning"
                )
                return
        self.exit()

    def action_keys(self) -> None:
        """The shortcuts of the screen in front, from its bindings. Not over a
        dialog: its own buttons are all it has."""
        screen = self.screen
        if isinstance(screen, ModalScreen):
            return
        keys = [(key_name(b.key), b.description) for b in screen.BINDINGS if isinstance(b, Binding)]
        self.push_screen(Shortcuts(screen.title or self.title, keys))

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
