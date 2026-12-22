"""The gateway to the helper process that matches regular expressions."""

import contextlib
import json
import subprocess  # nosec B404
import sys
import threading
from typing import Any

from mojentic.llm.tools import pattern_worker

# Not a part of the limit of a search. It only stops a start that hangs.
_START_SECONDS = 30.0


class PatternProcess:
    """
    A helper process that a search can end in the middle of a match.

    Python cannot interrupt a match, or the compilation of a pattern, in its own process.
    The timer works in every thread and on every platform. The caller waits without the
    interpreter lock, so other threads continue to run.

    Raises
    ------
    ChildProcessError
        If the process does not start. It needs ``sys.executable`` to be a Python
        interpreter, which it is not in a frozen application.
    """

    def __init__(self) -> None:
        if getattr(sys, "frozen", False) or not sys.executable:
            raise ChildProcessError("Pattern matching needs a Python interpreter")
        self._expired = threading.Event()
        try:
            # Runs only this interpreter with a file of this package, without a shell.
            self._process = subprocess.Popen(  # nosec B603
                [sys.executable, "-I", "-S", pattern_worker.__file__],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                encoding="ascii",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError as error:
            raise ChildProcessError(
                f"The pattern matching process did not start: {error}"
            ) from error
        try:
            self._exchange("", _START_SECONDS)
        except BaseException:
            self.close()
            raise

    def ask(self, request: dict[str, Any], timeout: float) -> dict[str, Any]:
        """
        Send a request to the worker and wait for its reply.

        Raises
        ------
        TimeoutError
            If the reply takes longer than ``timeout`` seconds. The process is then gone.
        ChildProcessError
            If the process ended without a reply.
        """
        return self._exchange(json.dumps({**request, "limit": timeout}) + "\n", timeout)

    def _exchange(self, line: str, timeout: float) -> dict[str, Any]:
        timer = threading.Timer(timeout, self._expire)
        timer.daemon = True
        timer.start()
        reply = ""
        try:
            # The end of the process breaks the pipes, which ends a blocked write or read.
            with contextlib.suppress(OSError):
                self._process.stdin.write(line)
                self._process.stdin.flush()
                reply = self._process.stdout.readline()
        finally:
            timer.cancel()

        if self._expired.is_set():
            raise TimeoutError("The pattern matching process passed its time limit")
        if not reply.endswith("\n"):
            raise ChildProcessError("The pattern matching process ended unexpectedly")
        return json.loads(reply)

    def _expire(self) -> None:
        self._expired.set()
        self._process.kill()

    def close(self) -> None:
        """End the process and release its pipes."""
        self._process.kill()
        self._process.communicate()
