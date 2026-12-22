"""
The helper process that matches regular expressions for the file tools.

:class:`~mojentic.llm.tools.pattern_process.PatternProcess` runs this file as a script, in
an interpreter that can import only the standard library. It reads one JSON request on each
line and writes one JSON reply on each line.
"""

import json
import re
import signal
import sys
from collections.abc import Callable, Iterable
from typing import Any, TextIO


class PatternWorker:
    """Compiles one pattern and tests texts against it."""

    def answer(self, request: dict[str, Any]) -> dict[str, Any]:
        """Answer a request with a ``pattern`` to compile, or with ``texts`` to test."""
        if "pattern" in request:
            return self._compile(request["pattern"])
        search = self._regex.search
        return {"matches": [search(text) is not None for text in request["texts"]]}

    def _compile(self, pattern: str) -> dict[str, Any]:
        try:
            self._regex = re.compile(pattern)
        except re.error as error:
            return {"error": error.msg, "position": error.pos}
        except (OverflowError, RecursionError) as error:
            return {"error": str(error), "position": None}
        return {}


def serve(
    requests: Iterable[str],
    replies: TextIO,
    limit_time: Callable[[float | None], object],
) -> None:
    """Announce that the worker is ready, and then answer each request under its limit."""
    worker = PatternWorker()
    print("{}", file=replies, flush=True)
    for line in requests:
        request = json.loads(line)
        limit_time(request["limit"])
        reply = worker.answer(request)
        limit_time(None)
        print(json.dumps(reply), file=replies, flush=True)


def _end_process_after(limit: float | None) -> None:
    """
    End this process if a request passes its limit by a second.

    The caller ends it at the limit. This is for a caller that is itself gone. The default
    action of the signal is to end the process, also in the middle of a match.
    """
    if hasattr(signal, "setitimer"):
        signal.setitimer(signal.ITIMER_REAL, 0 if limit is None else limit + 1)


if __name__ == "__main__":
    serve(sys.stdin, sys.stdout, _end_process_after)
