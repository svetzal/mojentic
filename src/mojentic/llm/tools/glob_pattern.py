"""Glob patterns that are matched one path name at a time."""

import fnmatch
import os
import re
from collections.abc import Iterable
from typing import NamedTuple

_WILDCARD = re.compile(r"[*?\[]")
_SEPARATORS = re.compile(r"[/\\]" if os.name == "nt" else "/")

GlobStates = frozenset[int]


class GlobStep(NamedTuple):
    """The result of matching one more name of a path."""

    matched: bool
    next_states: GlobStates


class GlobPattern:
    """
    A glob with the meaning of ``glob.glob(pattern, recursive=True)``.

    ``*``, ``?`` and ``[...]`` match inside one name, and ``**`` matches any number of
    folders. Wildcards do not match a name that starts with a dot.

    The part before the first wildcard is in ``prefix``, so that the caller can check it
    as a path. The rest is matched during a walk from there. A state is the index of the
    pattern part that the next name must match. This keeps the work for each name small,
    whatever the pattern.

    Raises
    ------
    ValueError
        If the pattern has a parent folder (``..``) after a wildcard.
    """

    def __init__(self, pattern: str):
        parts = _SEPARATORS.split(pattern)
        wild = [index for index, part in enumerate(parts) if _WILDCARD.search(part)]
        self.is_literal = not wild
        first = wild[0] if wild else len(parts)
        self.prefix = "/".join(parts[:first]) + ("/" if wild and first else "")

        self.dirs_only = parts[-1] in ("", ".")
        names = [part for part in parts[first:] if part not in ("", ".")]
        # A run of "**" means the same as one.
        self._parts = [
            part
            for part, previous in zip(names, [None, *names])
            if not part == previous == "**"
        ]
        if ".." in self._parts:
            raise ValueError(f"Pattern {pattern} has '..' after a wildcard")

    def start(self) -> GlobStates:
        """Give the states for the names in the directory that ``prefix`` leads to."""
        return self._with_optional_parts([0])

    def matches_start(self) -> bool:
        """Tell if the directory that ``prefix`` leads to is itself a match."""
        return self._ends_in(self.start())

    def step(self, states: GlobStates, name: str, is_dir: bool) -> GlobStep:
        """Match the next name of a path."""
        accepted = [index for index in states if self._accepts(index, name)]
        last = len(self._parts) - 1
        matched = last in accepted and (is_dir or not self.dirs_only)
        if not is_dir:
            return GlobStep(matched, frozenset())

        next_states = self._with_optional_parts(
            index if self._parts[index] == "**" else index + 1 for index in accepted
        )
        return GlobStep(matched or self._ends_in(next_states), next_states)

    def _accepts(self, index: int, name: str) -> bool:
        part = self._parts[index]
        if not _WILDCARD.search(part):
            return os.path.normcase(part) == os.path.normcase(name)
        if name.startswith(".") and not part.startswith("."):
            return False
        return part == "**" or fnmatch.fnmatch(name, part)

    def _with_optional_parts(self, indexes: Iterable[int]) -> GlobStates:
        """Add the parts after each ``**``, because it can also match no folder at all."""
        states = set()
        for index in indexes:
            while index < len(self._parts):
                states.add(index)
                if self._parts[index] != "**":
                    break
                index += 1
        return frozenset(states)

    def _ends_in(self, states: GlobStates) -> bool:
        last = len(self._parts) - 1
        return last in states and self._parts[last] == "**"
