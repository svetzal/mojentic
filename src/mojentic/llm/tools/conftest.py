import pytest

from mojentic.llm.tools.pattern_worker import PatternWorker


class InProcessEngine:
    """Answers with the code of the real worker, without a process and without a limit."""

    def __init__(self):
        self._worker = PatternWorker()

    def ask(self, request, timeout):
        return self._worker.answer(request)

    def close(self):
        pass


@pytest.fixture
def in_process_engine():
    return InProcessEngine
