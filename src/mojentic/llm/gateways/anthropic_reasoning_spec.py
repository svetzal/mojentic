"""Native reasoning controls and thinking blocks on the Anthropic Messages API."""

import json

import pytest
from anthropic import BadRequestError

from mojentic.llm.completion_config import CompletionConfig
from mojentic.llm.gateways.anthropic import AnthropicGateway
from mojentic.llm.gateways.anthropic_structured_spec import (
    Answer,
    structured_response,
)
from mojentic.llm.gateways.models import LLMMessage, MessageRole
from mojentic.llm.reasoning import ReasoningEffort, ReasoningProfile
from mojentic.llm.recovery import RecoveryError, RecoveryPolicy
from scripts.inprocess_http import clock, scripted_http, virtual_sleep

RECOVERY = pytest.mark.parametrize("recovers", [False, True])


def gateway_for(host: str, recovers: bool) -> AnthropicGateway:
    policy = RecoveryPolicy(
        monotonic=clock,
        wall=lambda: 0,
        jitter=lambda ceiling: ceiling / 2,
        sleeper=virtual_sleep,
    )
    return AnthropicGateway(
        api_key="test", base_url=host, recovery_policy=policy if recovers else None
    )


def complete(gateway: AnthropicGateway, messages=None, **controls):
    return gateway.complete(
        model="an-unknown-model",
        messages=messages or [LLMMessage(content="hello")],
        config=CompletionConfig(max_tokens=17, **controls),
    )


def reply_with(*blocks: dict) -> tuple:
    frame = json.loads(structured_response())
    frame["content"] = list(blocks)
    return (200, {}, json.dumps(frame).encode())


class DescribeAnthropicReasoning:
    @RECOVERY
    @pytest.mark.parametrize(
        "effort, expected",
        [
            (None, {}),
            (ReasoningEffort.Disabled, {"thinking": {"type": "disabled"}}),
            (ReasoningEffort.Enabled, {"thinking": {"type": "adaptive"}}),
            (ReasoningEffort.Low, {"output_config": {"effort": "low"}}),
            (ReasoningEffort.Medium, {"output_config": {"effort": "medium"}}),
            (ReasoningEffort.High, {"output_config": {"effort": "high"}}),
            (ReasoningEffort.XHigh, {"output_config": {"effort": "xhigh"}}),
        ],
    )
    def should_send_each_effort_natively_for_any_model(
        self, recovers, effort, expected
    ):
        with scripted_http([(200, {}, structured_response())]) as (host, requests):
            complete(gateway_for(host, recovers), reasoning_effort=effort)

        body = json.loads(requests[0][1])
        sent = {key: body[key] for key in ("thinking", "output_config") if key in body}
        assert sent == expected

    async def should_send_the_effort_beside_a_structured_format(self):
        with scripted_http([(200, {}, structured_response())]) as (host, requests):
            await gateway_for(host, True).complete_with_recovery(
                model="claude-test",
                messages=[LLMMessage(content="hello")],
                object_model=Answer,
                config=CompletionConfig(reasoning_effort="high"),
            )

        output = json.loads(requests[0][1])["output_config"]
        assert output["effort"] == "high"
        assert output["format"]["type"] == "json_schema"

    def should_return_the_rejection_of_the_provider(self):
        with scripted_http([(400, {}, b"{}")]) as (host, requests):
            with pytest.raises(BadRequestError):
                complete(gateway_for(host, False), reasoning_effort="disabled")

        assert len(requests) == 1

    @RECOVERY
    @pytest.mark.parametrize(
        "controls, messages",
        [
            ({"retain_reasoning": True}, None),
            ({"reasoning_profile": ReasoningProfile.qwen3_8()}, None),
            ({}, [LLMMessage(role=MessageRole.Assistant, content="a", thinking="t")]),
        ],
    )
    def should_fail_before_dispatch_without_a_native_equivalent(
        self, recovers, controls, messages
    ):
        with scripted_http([]) as (host, requests):
            with pytest.raises((ValueError, RecoveryError)) as caught:
                complete(gateway_for(host, recovers), messages, **controls)

        cause = caught.value.inspect_cause() if recovers else caught.value
        assert isinstance(cause, ValueError)
        assert requests == []


class DescribeAnthropicThinkingBlocks:
    @RECOVERY
    @pytest.mark.parametrize("thinking, reported", [("Why", "Why"), ("", None)])
    def should_return_text_that_follows_a_thinking_block(
        self, recovers, thinking, reported
    ):
        reply = reply_with(
            {"type": "thinking", "thinking": thinking, "signature": "s"},
            {"type": "text", "text": "ans"},
            {"type": "text", "text": "wer"},
        )
        with scripted_http([reply]) as (host, _requests):
            response = complete(gateway_for(host, recovers))

        assert (response.content, response.thinking) == ("answer", reported)

    def should_report_a_reply_without_text(self):
        reply = reply_with({"type": "thinking", "thinking": "Why", "signature": "s"})
        with scripted_http([reply]) as (host, _requests):
            assert complete(gateway_for(host, False)).content is None

    def should_fail_recovery_for_a_reply_without_text(self):
        reply = reply_with({"type": "thinking", "thinking": "Why", "signature": "s"})
        with scripted_http([reply]) as (host, _requests):
            with pytest.raises(RecoveryError) as caught:
                complete(gateway_for(host, True))

        progress = caught.value.report.final_failure.progress
        assert (progress.observed_content, progress.observed_reasoning) == (False, True)
