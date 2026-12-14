"""Both streaming APIs over the Responses event stream, with captured streams."""

import json

import httpx2
import pytest

from mojentic.llm.completion_config import CompletionConfig
from mojentic.llm.completion_errors import (
    IncompleteCompletionError,
    IncompleteStreamError,
    InvalidResponseError,
    LengthTerminationError,
    ProviderResponseError,
)
from mojentic.llm.gateways.models import LLMMessage
from mojentic.llm.gateways.openai import OpenAIGateway
from mojentic.llm.gateways.openai_responses_spec import (
    MODEL,
    LookupBalance,
    constructed_failure,
    constructed_incomplete_tool_call,
    constructed_refusal,
    fixture_text,
    prompt,
    request,
    response,
)
from mojentic.llm.gateways.openai_responses_stream import complete_lines
from mojentic.llm.gateways.stream_events import (
    StreamCompleted,
    StreamContent,
    StreamError,
    StreamErrorReason,
)
from scripts.inprocess_http import scripted_http


def sse(name: str) -> bytes:
    return fixture_text(f"{name}.sse").encode()


def event(kind: str, **fields) -> bytes:
    data = json.dumps({"type": kind} | fields)
    return f"event: {kind}\ndata: {data}\n\n".encode()


def terminal(reply: dict) -> bytes:
    """The terminal event that carries a response object."""
    return event(f"response.{reply['status']}", response=reply)


def final_response(stream: bytes) -> dict:
    """The response object in a captured stream's terminal event."""
    last = [line for line in stream.splitlines() if line.startswith(b"data:")][-1]
    return json.loads(last.removeprefix(b"data:"))["response"]


def text(delta: object = "Partial") -> bytes:
    return event("response.output_text.delta", delta=delta)


def gateway_for(host: str, **kwargs) -> OpenAIGateway:
    return OpenAIGateway(api_key="key", base_url=host + "/v1", **kwargs)


def events_of(*chunks) -> list:
    body = [(0, chunk) for chunk in chunks]
    with scripted_http([(200, {}, body)]) as (host, _requests):
        return list(
            gateway_for(host).complete_stream_events(
                MODEL, [prompt()], CompletionConfig()
            )
        )


def legacy_of(*chunks) -> tuple[list, Exception | None]:
    """The chunks of the legacy stream, and the error that ended it."""
    body = [(0, chunk) for chunk in chunks]
    received = []
    with scripted_http([(200, {}, body)]) as (host, _requests):
        gateway = gateway_for(host)
        try:
            for chunk in gateway.complete_stream(model=MODEL, messages=[prompt()]):
                received.append(chunk)
        except ValueError as error:
            return received, error
    return received, None


class DescribeCompleteLines:
    def should_join_lines_across_chunks_and_keep_other_separators(self):
        chunks = [b"data: a\xe2\x80", b"\xa8b\r\nda", b"ta: c\n"]

        assert list(complete_lines(chunks)) == [
            "data: a b".encode(),
            b"data: c",
        ]

    def should_drop_a_line_whose_end_never_arrives(self):
        assert list(complete_lines([b"one\ntwo"])) == [b"one"]


class DescribeStreamRequest:
    def should_send_the_captured_request(self):
        captured = request("stream_tool_call")
        del captured["reasoning"]["summary"]
        config = CompletionConfig(max_tokens=6000, reasoning_effort="high")

        with scripted_http([(200, {}, sse("stream_tool_call"))]) as (host, requests):
            list(
                gateway_for(host).complete_stream(
                    model=MODEL,
                    messages=[prompt()],
                    tools=[LookupBalance()],
                    config=config,
                )
            )

        assert requests[0][0] == "/v1/responses"
        assert json.loads(requests[0][1]) == captured

    def should_send_the_events_request_without_tools(self):
        with scripted_http([(200, {}, sse("stream_text"))]) as (host, requests):
            list(
                gateway_for(host).complete_stream_events(
                    "gpt-5-pro", [LLMMessage(content="hi")], CompletionConfig()
                )
            )

        assert json.loads(requests[0][1]) == {
            "model": "gpt-5-pro",
            "input": [{"role": "user", "content": "hi"}],
            "store": False,
            "stream": True,
        }

    @pytest.mark.parametrize("size", [1, 7, 4096])
    def should_not_depend_on_how_the_network_divides_the_stream(self, size):
        stream = sse("stream_text")
        chunks = [stream[start:][:size] for start in range(0, len(stream), size)]

        received = events_of(*chunks)

        final = final_response(stream)
        assert (
            "".join(event.text for event in received[:-1])
            == final["output"][0]["content"][0]["text"]
        )
        assert received[-1].metadata.usage == final["usage"]


class DescribeResponsesStreamEvents:
    def should_complete_with_evidence_and_native_items(self):
        final = final_response(sse("stream_text"))

        received = events_of(sse("stream_text"))

        assert [type(event) for event in received[:-1]] == [StreamContent] * 8
        completed = received[-1]
        assert isinstance(completed, StreamCompleted)
        assert completed.native_items.items == final["output"]
        assert (
            completed.metadata.finish_reason,
            completed.metadata.provider_model,
            completed.metadata.first_token_kind,
            completed.metadata.metadata,
        ) == ("stop", MODEL, "content", {"id": final["id"], "status": "completed"})

    @pytest.mark.parametrize("cut_before_the_terminal_event", [False, True])
    def should_end_at_a_function_call(self, cut_before_the_terminal_event):
        stream = sse("stream_tool_call")
        if cut_before_the_terminal_event:
            stream = stream[: stream.index(b"event: response.completed")]

        received = events_of(stream)

        assert [event.reason for event in received] == [
            StreamErrorReason.UNEXPECTED_TOOL_CALLS
        ]

    @pytest.mark.parametrize(
        "reply, finish_reason",
        [
            (response("truncated"), "length"),
            (constructed_refusal(), "refusal"),
            (constructed_incomplete_tool_call(), "length"),
        ],
    )
    def should_report_an_unfinished_reply_after_its_content(self, reply, finish_reason):
        received = events_of(text(), terminal(reply))

        assert received[0] == StreamContent(text="Partial")
        assert received[1].reason == StreamErrorReason.INCOMPLETE_COMPLETION
        assert received[1].metadata.finish_reason == finish_reason
        assert received[1].metadata.usage == reply["usage"]
        assert len(received) == 2

    def should_pass_on_the_usage_of_the_captured_truncated_stream(self):
        received = events_of(sse("stream_truncated"))

        assert (
            received[-1].metadata.usage
            == (final_response(sse("stream_truncated"))["usage"])
        )

    @pytest.mark.parametrize(
        "failure, detail",
        [
            (terminal(constructed_failure()), constructed_failure()["error"]),
            (
                event("error", code="server_error", message="Failed", param=None),
                {"code": "server_error", "message": "Failed", "param": None},
            ),
        ],
    )
    def should_report_a_provider_error(self, failure, detail):
        received = events_of(text(), failure)

        assert (received[-1].reason, received[-1].detail) == (
            StreamErrorReason.PROVIDER_ERROR,
            detail,
        )

    @pytest.mark.parametrize(
        "invalid",
        [
            b"data: [DONE]\n\n",
            b"data: {\n\n",
            b"data: \xff\n\n",
            b'data: {"no":"type"}\n\n',
            text(7),
            event("response.completed"),
        ],
    )
    def should_reject_an_invalid_event(self, invalid):
        received = events_of(text(), invalid, terminal(response("structured")))

        assert [event.reason for event in received[1:]] == [
            StreamErrorReason.INVALID_STREAM_EVENT
        ]

    def should_ignore_unknown_events_comments_and_empty_deltas(self):
        received = events_of(
            b": keep-alive\n\n",
            event("response.a_future_event", delta="ignored"),
            text(""),
            terminal(response("structured")),
        )

        assert [type(event) for event in received] == [StreamCompleted]

    def should_report_a_stream_without_its_terminal_event(self):
        stream = sse("stream_text")

        received = events_of(stream[: stream.index(b"event: response.completed")])

        assert received[-1].reason == StreamErrorReason.INCOMPLETE_STREAM

    def should_not_accept_a_terminal_event_whose_line_does_not_end(self):
        received = events_of(sse("stream_text").rstrip(b"\n"))

        assert received[-1].reason == StreamErrorReason.INCOMPLETE_STREAM

    def should_report_a_lost_connection(self):
        received = events_of(text(), httpx2.ReadError("connection reset"))

        assert received[-1].reason == StreamErrorReason.REQUEST_FAILED

    def should_report_an_http_error(self):
        error = fixture_text("error_orphan_tool_output.json").encode()
        with scripted_http([(400, {}, error)]) as (host, _requests):
            received = list(
                gateway_for(host).complete_stream_events(
                    MODEL, [prompt()], CompletionConfig()
                )
            )

        assert [type(event) for event in received] == [StreamError]
        assert (received[0].reason, received[0].detail["status_code"]) == (
            StreamErrorReason.PROVIDER_ERROR,
            400,
        )


class DescribeResponsesLegacyStream:
    def should_yield_one_complete_call_with_the_final_native_items(self):
        stream = sse("stream_tool_call")
        final = final_response(stream)

        received, error = legacy_of(stream)

        assert error is None
        (chunk,) = received
        (call,) = chunk.tool_calls
        assert (call.id, call.function.name) == (
            final["output"][1]["call_id"],
            "lookup_balance",
        )
        assert call.function.arguments == json.loads(final["output"][1]["arguments"])
        assert chunk.native_items.items == final["output"]
        added = next(
            json.loads(line.removeprefix(b"data:"))
            for line in stream.splitlines()
            if b'"type":"response.output_item.added"' in line
        )
        assert (
            added["item"]["encrypted_content"]
            != chunk.native_items.items[0]["encrypted_content"]
        )

    def should_end_with_evidence_that_the_gateway_keeps(self):
        with scripted_http([(200, {}, sse("stream_text"))]) as (host, _requests):
            gateway = gateway_for(host)
            received = list(gateway.complete_stream(model=MODEL, messages=[prompt()]))

        assert received[-1].evidence.finish_reason == "stop"
        assert received[-1].completed
        assert gateway.last_stream_metrics == received[-1].evidence
        assert gateway.last_stream_metrics.first_token_kind == "content"

    @pytest.mark.parametrize(
        "reply, finish_reason, kind",
        [
            (response("truncated"), "length", LengthTerminationError),
            (constructed_refusal(), "refusal", IncompleteCompletionError),
            (constructed_incomplete_tool_call(), "length", LengthTerminationError),
        ],
    )
    def should_raise_for_an_unfinished_reply_after_its_content(
        self, reply, finish_reason, kind
    ):
        received, error = legacy_of(text(), terminal(reply))

        assert [chunk.content for chunk in received] == ["Partial"]
        assert type(error) is kind
        assert error.finish_reason == finish_reason
        assert error.evidence.usage == reply["usage"]
        assert error.stream_metrics.usage == reply["usage"]

    @pytest.mark.parametrize(
        "ending, kind",
        [
            (b"", IncompleteStreamError),
            (b"data: [DONE]\n\n", InvalidResponseError),
            (terminal(constructed_failure()), ProviderResponseError),
            (event("error", code="server_error"), ProviderResponseError),
        ],
    )
    def should_raise_when_the_stream_fails(self, ending, kind):
        received, error = legacy_of(text(), ending)

        assert [chunk.content for chunk in received] == ["Partial"]
        assert type(error) is kind

    def should_reject_structured_streaming(self):
        gateway = OpenAIGateway(api_key="key")

        with pytest.raises(NotImplementedError):
            next(
                gateway.complete_stream(
                    model=MODEL, messages=[prompt()], object_model=LLMMessage
                )
            )


class DescribeFirstTokenTiming:
    @pytest.mark.parametrize(
        "delta, kind",
        [
            (text("H"), "content"),
            (
                event("response.function_call_arguments.delta", delta="{"),
                "tool_call",
            ),
        ],
    )
    def should_start_at_the_first_text_or_arguments_delta(self, delta, kind):
        body = [
            (1, event("response.output_item.added", item={"type": "reasoning"})),
            (1, event("response.reasoning_summary_text.delta", delta="thinking")),
            (1, text("")),
            (1, event("response.function_call_arguments.delta", delta="")),
            (1, delta),
            (1, terminal(response("structured"))),
        ]
        with scripted_http([(200, {}, body)]) as (host, _requests):
            gateway = gateway_for(host)
            list(gateway.complete_stream(model=MODEL, messages=[prompt()]))

        metrics = gateway.last_stream_metrics
        assert (
            metrics.time_to_first_token_ms,
            metrics.first_token_kind,
            metrics.request_duration_ms,
        ) == (5000, kind, 6000)
