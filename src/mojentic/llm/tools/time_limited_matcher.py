"""Regular expression matching with one time limit for all of its work."""

import re
import threading
import time
from collections.abc import Callable, Sequence
from typing import Any, Protocol

from mojentic.llm.tools.pattern_process import PatternProcess


class PatternEngine(Protocol):
    """Answers the requests that ``PatternWorker`` describes, each within a time limit."""

    def ask(self, request: dict[str, Any], timeout: float) -> dict[str, Any]:
        """Answer a request, or raise ``TimeoutError`` after ``timeout`` seconds."""
        ...

    def close(self) -> None:
        """Release what the engine holds."""
        ...


class TimeLimitedMatcher:
    """
    Tests texts against a regular expression, with one time limit for all of its work.

    Some patterns take a time that grows exponentially with the text. The limit counts the
    time to compile the pattern and to match, not the time between the calls. Use the
    matcher as a context manager, so that its engine is closed.

    Parameters
    ----------
    pattern : str
        The regular expression, in the syntax of the ``re`` module.
    limit : float
        The limit in seconds.
    start_engine : Callable[[], PatternEngine]
        Starts what does the matching.
    now : Callable[[], float]
        A clock in seconds.

    Raises
    ------
    re.error
        If the pattern is not valid.
    TimeoutError
        If the limit passes.
    """

    def __init__(
        self,
        pattern: str,
        limit: float,
        *,
        start_engine: Callable[[], PatternEngine] = PatternProcess,
        now: Callable[[], float] = time.monotonic,
    ):
        check_time_limit(limit)
        self._limit = limit
        self._remaining = limit
        self._now = now
        self._engine = start_engine()
        try:
            reply = self._ask({"pattern": pattern})
            if "error" in reply:
                raise re.error(reply["error"], pattern, reply["position"])
        except BaseException:
            self._engine.close()
            raise

    def __enter__(self) -> "TimeLimitedMatcher":
        return self

    def __exit__(self, *_exception: object) -> None:
        self._engine.close()

    def match(self, texts: Sequence[str]) -> list[bool]:
        """Tell for each text if the pattern matches a part of it."""
        return self._ask({"texts": texts})["matches"]

    def _ask(self, request: dict[str, Any]) -> dict[str, Any]:
        if self._remaining <= 0:
            raise self._timeout_error()
        start = self._now()
        try:
            return self._engine.ask(request, self._remaining)
        except TimeoutError as error:
            raise self._timeout_error() from error
        finally:
            self._remaining -= self._now() - start

    def _timeout_error(self) -> TimeoutError:
        return TimeoutError(
            f"Pattern matching took longer than {self._limit} seconds and was stopped. "
            "Use a simpler pattern."
        )


def check_time_limit(limit: float) -> None:
    """Raise ``ValueError`` if a limit is not a positive number that a timer accepts."""
    if not 0 < limit <= threading.TIMEOUT_MAX:
        raise ValueError(
            f"The time limit must be a positive number of seconds, not {limit}"
        )
