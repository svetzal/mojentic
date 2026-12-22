import math
import re

import pytest

from mojentic.llm.tools.time_limited_matcher import TimeLimitedMatcher


class ScriptedEngine:
    """Each answer takes a scripted time on a virtual clock, up to its time limit."""

    def __init__(self, durations):
        self.now = 100.0
        self.durations = list(durations)
        self.timeouts = []
        self.closed = False

    def ask(self, request, timeout):
        self.timeouts.append(timeout)
        duration = self.durations.pop(0)
        self.now += min(duration, timeout)
        if duration > timeout:
            raise TimeoutError
        return {"matches": [True] * len(request.get("texts", []))}

    def close(self):
        self.closed = True


def matcher_for(engine, limit=1.0, pattern="x"):
    return TimeLimitedMatcher(
        pattern, limit, start_engine=lambda: engine, now=lambda: engine.now
    )


class DescribeTimeLimitedMatcher:
    def should_match_texts(self, in_process_engine):
        with TimeLimitedMatcher(
            "b+", 1.0, start_engine=in_process_engine, now=lambda: 0.0
        ) as matcher:
            assert matcher.match(["abc", "ac"]) == [True, False]

    def should_raise_the_error_of_the_re_module_for_an_invalid_pattern(
        self, in_process_engine
    ):
        with pytest.raises(re.error) as caught:
            TimeLimitedMatcher("a(b", 1.0, start_engine=in_process_engine)

        assert str(caught.value) == "missing ), unterminated subpattern at position 1"
        assert caught.value.pattern == "a(b"

    def should_share_one_limit_between_compiling_and_all_matches(self):
        engine = ScriptedEngine([0.25, 0.25, 0.25])
        matcher = matcher_for(engine)

        matcher.match(["a"])
        engine.now += 60  # Time between the matches does not count
        matcher.match(["b"])

        assert engine.timeouts == [1.0, 0.75, 0.5]

    def should_stop_a_match_that_passes_the_limit(self):
        matcher = matcher_for(ScriptedEngine([0.5, math.inf]))

        with pytest.raises(
            TimeoutError, match=r"^Pattern matching took longer than 1\.0 seconds"
        ):
            matcher.match(["a"])

    def should_stop_a_pattern_that_takes_too_long_to_compile(self):
        engine = ScriptedEngine([math.inf])

        with pytest.raises(TimeoutError, match="1.0 seconds"):
            matcher_for(engine)

        assert engine.closed

    def should_not_start_a_match_when_no_time_is_left(self):
        engine = ScriptedEngine([0.5, 0.5])
        matcher = matcher_for(engine)
        matcher.match(["a"])

        with pytest.raises(TimeoutError):
            matcher.match(["b"])

        assert len(engine.timeouts) == 2

    def should_close_the_engine_after_use(self):
        engine = ScriptedEngine([0.0])

        with matcher_for(engine):
            assert not engine.closed

        assert engine.closed

    @pytest.mark.parametrize("limit", [0, -1, math.nan, math.inf])
    def should_refuse_a_limit_that_is_not_positive_and_finite(self, limit):
        with pytest.raises(ValueError, match="time limit"):
            matcher_for(ScriptedEngine([]), limit)
