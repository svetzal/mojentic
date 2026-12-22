import io
import json

import pytest

from mojentic.llm.tools.pattern_worker import PatternWorker, serve


class DescribePatternWorker:
    def should_tell_for_each_text_if_the_pattern_matches_a_part_of_it(self):
        worker = PatternWorker()

        assert worker.answer({"pattern": r"^b\d"}) == {}
        assert worker.answer({"texts": ["b1", "ab1", ""]}) == {
            "matches": [True, False, False]
        }

    def should_report_an_invalid_pattern_with_its_position(self):
        reply = PatternWorker().answer({"pattern": "a(b"})

        assert reply == {
            "error": "missing ), unterminated subpattern",
            "position": 1,
        }

    @pytest.mark.parametrize("pattern", ["(" * 100_000, "a{99999999999999999999}"])
    def should_report_a_pattern_that_is_too_large(self, pattern):
        reply = PatternWorker().answer({"pattern": pattern})

        assert reply["error"]
        assert reply["position"] is None


class DescribeServe:
    def should_announce_itself_and_answer_each_line_under_its_limit(self):
        requests = [
            {"pattern": "é", "limit": 2.0},
            {"texts": ["é\n", "\udc80"], "limit": 1.5},
        ]
        replies = io.StringIO()
        limits = []

        serve(map(json.dumps, requests), replies, limits.append)

        assert [json.loads(line) for line in replies.getvalue().splitlines()] == [
            {},
            {},
            {"matches": [True, False]},
        ]
        assert limits == [2.0, None, 1.5, None]
