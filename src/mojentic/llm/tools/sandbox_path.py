"""Paths and walks that stay inside a sandbox directory, also through links."""

import os
from collections import deque
from collections.abc import Callable, Iterator
from typing import NamedTuple

WalkStates = frozenset[int]


class SandboxEntry(NamedTuple):
    """A file or directory that a walk found, with the location that it leads to."""

    path: str
    real_path: str
    is_dir: bool
    is_link: bool

    @property
    def name(self) -> str:
        return os.path.basename(self.path)


def is_within(directory: str, target: str) -> bool:
    """Tell if an absolute, normalized path is a directory or something below it."""
    try:
        return os.path.commonpath([directory, target]) == directory
    except ValueError:  # Paths on different drives
        return False


def resolve_real_path(path: str) -> str:
    """
    Follow every link in a path and give the location that it leads to.

    The location does not have to exist. For a new file, or for a link whose target is
    missing, the result is the place that a write would create.

    Raises
    ------
    OSError
        If the location cannot be found, for example because the links form a cycle.
    """
    try:
        return os.path.realpath(path, strict=True)
    except (FileNotFoundError, NotADirectoryError):
        return os.path.realpath(path)


def walk_sandbox(
    base_path: str,
    start: str,
    states: WalkStates,
    step: Callable[[WalkStates, SandboxEntry], tuple[bool, WalkStates]],
) -> Iterator[SandboxEntry]:
    """
    Walk down from a directory and give the entries that ``step`` selects.

    The walk skips links that lead outside, lead nowhere or form a cycle, and directories
    that it cannot read. It visits each directory once for each state. Linked directories
    come last, so that a file that is also reached without a link has its own path.

    Parameters
    ----------
    base_path : str
        The absolute path of the sandbox.
    start : str
        The absolute path of a directory in it, already checked.
    states : WalkStates
        What ``step`` gets for the entries of the start directory.
    step : Callable
        Tells if an entry is selected, and with which states to walk into it if it is a
        directory. No states means that the walk does not go there.
    """
    real_base = os.path.realpath(base_path)
    visited: dict[str, WalkStates] = {}
    directories = deque([(start, os.path.realpath(start), states)])

    while directories:
        path, real_path, states = directories.popleft()
        seen = visited.get(real_path, frozenset())
        new_states = states - seen
        if not new_states:
            continue
        visited[real_path] = seen | new_states

        children = []
        for entry in _scan(real_base, path, real_path):
            selected, next_states = step(new_states, entry)
            if selected:
                yield entry
            if entry.is_dir:
                child = (entry.path, entry.real_path, next_states)
                (directories if entry.is_link else children).append(child)
        directories.extendleft(reversed(children))


def _scan(real_base: str, path: str, real_path: str) -> list[SandboxEntry]:
    try:
        with os.scandir(path) as found:
            entries = [_inspect(real_base, real_path, entry) for entry in found]
    except OSError:
        return []
    return [entry for entry in entries if entry is not None]


def _inspect(
    real_base: str, real_parent: str, entry: os.DirEntry[str]
) -> SandboxEntry | None:
    """Follow an entry, and give nothing if it is a link that leads outside or nowhere."""
    direct_path = os.path.join(real_parent, entry.name)
    # A Windows junction is not a symbolic link, so there every entry is followed.
    if not entry.is_symlink() and os.name != "nt":
        is_dir = entry.is_dir(follow_symlinks=False)
        return SandboxEntry(entry.path, direct_path, is_dir, is_link=False)

    try:
        real_path = os.path.realpath(entry.path, strict=True)
    except OSError:
        return None
    if not is_within(real_base, real_path):
        return None
    return SandboxEntry(
        entry.path, real_path, os.path.isdir(real_path), real_path != direct_path
    )
