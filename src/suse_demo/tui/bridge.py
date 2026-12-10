"""Between worker threads, where runs happen, and the screen.

A run calls operations.* on a worker thread with a Reporter whose console
writes into the screen's log, and whose confirm opens a modal and waits for
the answer. The app's own thread draws; these helpers hop onto it.
"""

from __future__ import annotations

import io
import threading
from collections.abc import Callable

from rich.console import Console
from textual.app import App
from textual.screen import ModalScreen, Screen

from ..operations import Reporter
from .modals import Confirm


class LineWriter(io.TextIOBase):
    """A file for a Rich console that hands on each finished line."""

    def __init__(self, sink: Callable[[str], None]):
        self.sink = sink
        self.pending = ""

    def writable(self) -> bool:
        return True

    def write(self, text: str) -> int:
        self.pending += text
        while "\n" in self.pending:
            line, self.pending = self.pending.split("\n", 1)
            self.sink(line)
        return len(text)

    def flush(self) -> None:
        if self.pending:
            self.sink(self.pending)
            self.pending = ""


def deliver(screen: Screen, callback: Callable[..., None], *args) -> None:
    """From a worker thread: calls callback(*args) on the app's thread while
    screen is still open. A read can finish after its screen was left (Escape
    while AWS is slow); its widgets are going or gone then, so it is dropped."""
    try:
        app = screen.app
    except RuntimeError:  # NoActiveAppError: the screen is gone already
        return
    if not app.is_running:  # quitting: nothing left to show it on
        return

    def call() -> None:
        if screen in app.screen_stack:  # leaving pops it at once; its widgets go later
            callback(*args)

    app.call_from_thread(call)


def wait_for(app: App, screen: ModalScreen):
    """From a worker thread: shows screen and waits for what it is dismissed
    with. None if the app closes first: Ctrl+Q is refused during a run, but a
    test that fails with the dialog open closes it too, and the thread must
    not wait for ever then."""
    answered = threading.Event()
    answer: list = []

    def done(value) -> None:
        answer.append(value)
        answered.set()

    if not app.is_running:
        return None
    app.call_from_thread(app.push_screen, screen, done)
    while not answered.wait(0.2):
        if not app.is_running:
            return None
    return answer[0]


def ask(app: App, question: str, yes: str = "Yes", danger: bool = False) -> bool:
    """From a worker thread: asks question and waits for the answer."""
    return bool(wait_for(app, Confirm(question, yes=yes, danger=danger)))


def reporter(app: App, sink: Callable[[str], None], width: int = 160) -> Reporter:
    """A Reporter for a worker thread: lines go to sink on the app's thread
    (as ANSI text, markup rendered), questions to a modal."""

    def on_line(line: str) -> None:
        if app.is_running:  # after the app closed, a run's last lines have nowhere to go
            app.call_from_thread(sink, line)

    console = Console(file=LineWriter(on_line), width=width, force_terminal=True, color_system="truecolor", highlight=False)

    def confirm(question: str) -> bool:
        verb = next((v for v in ("Destroy", "Delete") if question.startswith(v)), None)
        return ask(app, question, yes=verb or "Yes", danger=verb is not None)

    return Reporter(console, console, confirm)
