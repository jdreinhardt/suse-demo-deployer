"""suse-demo logs: the stage logs runs on this machine wrote, in .build/<env>/logs/.

Each stage appends to <component>.<stage>.log, and each run starts its part
with a line "===== <time> <command> <stage>". plan writes
<component>.<stage>.plan.log, and the tool its own _tool.log, shown as tool.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable
from pathlib import Path

from .errors import DemoError

HEADER = "===== "
TOOL = "tool"
POLL = 0.5


def name_of(path: Path) -> str:
    return TOOL if path.name == "_tool.log" else path.name.removesuffix(".log")


def path_of(folder: Path, name: str) -> Path:
    return folder / ("_tool.log" if name == TOOL else f"{name}.log")


def available(folder: Path) -> list[Path]:
    """The logs in folder, stages in order of name and the tool's last."""
    found = sorted(folder.glob("*.log")) if folder.is_dir() else []
    return sorted(found, key=lambda path: (path.name == "_tool.log", path.name))


def find(folder: Path, wanted: str, stage_ids: Iterable[str] = ()) -> Path:
    """The log wanted names: a stage (component.stage), its plan
    (component.stage.plan), tool, or a component whose one stage has a log.
    A stage that has not written its log yet is found too, for --follow."""
    names = [name_of(path) for path in available(folder)]
    if wanted in names or wanted in stage_ids:
        return path_of(folder, wanted)
    of_component = [n for n in names if n.startswith(f"{wanted}.") and not n.endswith(".plan")]
    if len(of_component) == 1:
        return path_of(folder, of_component[0])
    if of_component:
        raise DemoError(f"{wanted} has logs for {', '.join(of_component)}: name one")
    if not names:
        raise DemoError(f"no logs in {folder}: nothing has run on this machine")
    raise DemoError(f"no log {wanted!r}; there are {', '.join(names)}")


def last_run(text: str) -> str:
    """The part of a log the last run that did something wrote: from its
    ===== line. An up that found the stage done writes only that line, so a
    part with nothing after it is passed over."""
    lines = text.splitlines(keepends=True)
    end = len(lines)
    for index in range(len(lines) - 1, -1, -1):
        if lines[index].startswith(HEADER):
            if any(line.strip() for line in lines[index + 1 : end]):
                return "".join(lines[index:end])
            end = index
    return text


def follow(
    path: Path,
    write: Callable[[str], None],
    keep_going: Callable[[], bool] = lambda: True,
    sleep: Callable[[float], None] = time.sleep,
    start: int | None = None,
) -> None:
    """Writes what is added to path from start (default: its end) until
    keep_going says to stop; waits for a log not written yet, and starts
    again at the top of one that was replaced or cut short."""
    position = start if start is not None else (path.stat().st_size if path.exists() else 0)
    while keep_going():
        size = path.stat().st_size if path.exists() else 0
        if size < position:
            position = 0
        if size > position:
            with path.open("rb") as handle:
                handle.seek(position)
                chunk = handle.read(size - position)
            position = size
            write(chunk.decode(errors="replace"))
        else:
            sleep(POLL)
