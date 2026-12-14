"""Responses API journeys through the gateway, broker and session, over scripted HTTP."""

import copy
import json

import pytest
from openai import BadRequestError

from mojentic.llm.chat_session import ChatSession
from mojentic.llm.completion_config import CompletionConfig
from mojentic.llm.completion_errors import (
    IncompleteCompletionError,
    InvalidResponseError,
    LengthTerminationError,
    ProviderResponseError,
)
from mojentic.llm.gateways.models import LLMMessage, MessageRole
from mojentic.llm.gateways.ollama import OllamaGateway
from mojentic.llm.gateways.omlx import OMLXGateway
from mojentic.llm.gateways.openai import OpenAIGateway
from mojentic.llm.gateways.openai_responses_spec import (
    BALANCES,
    MODEL,
    City,
    LookupBalance,
    constructed_failure,
    constructed_incomplete_tool_call,
    constructed_refusal,
    fixture_text,
    prompt,
    request,
    response,
)
from mojentic.llm.gateways.openai_responses_stream_spec import (
    event,
    final_response,
    gateway_for,
    sse,
    terminal,
    text,
)
from mojentic.llm.gateways.stream_events import StreamErrorReason
from mojentic.llm.llm_broker import LLMBroker
from mojentic.llm.recovery import RecoveryError, RecoveryPolicy
from mojentic.tracer.tracer_events import LLMCallTracerEvent, LLMResponseTracerEvent
from mojentic.tracer.tracer_system import TracerSystem
from scripts.inprocess_http import (
    InProcessTokenizer,
    clock,
    scripted_http,
    virtual_sleep,
)

ROUNDS = ["tool_round_1", "tool_round_2", "tool_round_3"]
CONFIG = CompletionConfig(max_tokens=6000, reasoning_effort="high")


def http(reply: dict, status: int = 200) -> tuple:
    return (status, {}, json.dumps(reply).encode())


def stream_of(reply: dict) -> tuple:
    """A stream that delivers the reply's text, then its terminal event."""
    parts = [
        text(part["text"])
        for item in reply["output"]
        for part in item.get("content", [])
        if part["type"] == "output_text"
    ]
    return (200, {}, b"".join([*parts, terminal(reply)]))


def captured_request(name: str) -> dict:
    """A captured request, without the summary that this gateway does not request."""
    body = request(name)
    del body["reasoning"]["summary"]
    return body


def bodies(requests: list) -> list[dict]:
    return [json.loads(body) for _path, body, _headers in requests]


def broker_for(host: str, **kwargs) -> LLMBroker:
    tracer = kwargs.pop("tracer", None)
    return LLMBroker(
        model=MODEL,
        gateway=gateway_for(host, **kwargs),
        tokenizer=InProcessTokenizer(),
        tracer=tracer,
    )


def recovery(**kwargs) -> RecoveryPolicy:
    return RecoveryPolicy(
        monotonic=clock,
        wall=lambda: 0,
        jitter=lambda ceiling: ceiling / 2,
        sleeper=virtual_sleep,
        **kwargs,
    )


def run(broker: LLMBroker, mode: str, messages: list, **kwargs) -> str:
    if mode == "streaming":
        return "".join(broker.generate_stream(messages, **kwargs))
    return broker.generate(messages, **kwargs)


def replies_for(mode: str, names: list[str]) -> list[tuple]:
    reply = stream_of if mode == "streaming" else http
    return [reply(response(name)) for name in names]


MODES = pytest.mark.parametrize("mode", ["ordinary", "streaming"])
RECOVERY = pytest.mark.parametrize("recovers", [False, True])


class DescribeApiSelection:
    def should_use_responses_by_default_with_any_base_url(self):
        with scripted_http([http(response("tool_round_3"))]) as (host, requests):
            gateway_for(host).complete(model="gpt-4o", messages=[prompt()])

        assert requests[0][0] == "/v1/responses"
        assert requests[0][2]["authorization"] == "Bearer key"

    def should_use_the_endpoint_from_the_environment(self, monkeypatch):
        with scripted_http([http(response("tool_round_3"))]) as (host, requests):
            monkeypatch.setenv("OPENAI_API_KEY", "environment-key")
            monkeypatch.setenv("OPENAI_API_ENDPOINT", host + "/compatible")
            OpenAIGateway().complete(model=MODEL, messages=[prompt()])

        assert requests[0][0] == "/compatible/responses"
        assert requests[0][2]["authorization"] == "Bearer environment-key"

    def should_send_the_3x_body_to_the_legacy_api(self):
        reply = {"choices": [{"message": {"content": "hi"}, "finish_reason": "stop"}]}
        with scripted_http([http(reply)]) as (host, requests):
            result = gateway_for(host, api="chat_completions").complete(
                model="gpt-4o",
                messages=[LLMMessage(content="hello")],
                tools=[LookupBalance()],
                config=CompletionConfig(max_tokens=16),
            )

        assert requests[0][0] == "/v1/chat/completions"
        assert bodies(requests) == [
            {
                "model": "gpt-4o",
                "messages": [{"role": "user", "content": "hello"}],
                "tools": [LookupBalance().descriptor],
                "max_tokens": 16,
            }
        ]
        assert result.native_items is None

    @pytest.mark.parametrize("api", ["chat", "", None])
    def should_reject_an_unknown_api(self, api):
        with pytest.raises(ValueError, match="unknown OpenAI API"):
            OpenAIGateway(api_key="key", api=api)

    @MODES
    def should_not_send_a_rejected_request_to_the_other_api(self, mode):
        error = fixture_text("error_strict_schema.json").encode()
        with scripted_http([(400, {}, error)]) as (host, requests):
            with pytest.raises(BadRequestError):
                run(broker_for(host), mode, [prompt()])

        assert len(requests) == 1


class DescribeResponsesToolLoop:
    @MODES
    @RECOVERY
    def should_replay_the_captured_conversation(self, mode, recovers):
        tool, messages = LookupBalance(), [prompt()]
        with scripted_http(replies_for(mode, ROUNDS)) as (host, requests):
            broker = broker_for(host, recovery_policy=recovery() if recovers else None)
            answer = run(broker, mode, messages, tools=[tool], config=CONFIG)

        stream = {"stream": True} if mode == "streaming" else {}
        assert bodies(requests) == [captured_request(name) | stream for name in ROUNDS]
        assert tool.accounts == list(BALANCES)
        assert answer == response("tool_round_3")["output"][0]["content"][0]["text"]

    @pytest.mark.parametrize("loss", ["removed", "reordered", "changed"])
    def should_detect_a_loss_that_the_api_hides(self, loss):
        with scripted_http(replies_for("ordinary", ROUNDS)) as (host, requests):
            broker_for(host).generate(
                [prompt()], tools=[LookupBalance()], config=CONFIG
            )
        expected = captured_request("tool_round_2")
        items = expected["input"]
        if loss == "removed":
            del items[1]
        elif loss == "reordered":
            items[1], items[2] = items[2], items[1]
        else:
            items[1]["encrypted_content"] = "another"

        assert bodies(requests)[1] != expected

    def should_return_an_unknown_item_unchanged_in_the_next_request(self):
        unknown = {"type": "a_future_item", "id": "x", "nested": {"kept": [1, None]}}
        first = response("tool_round_1")
        first["output"].insert(0, unknown)
        with scripted_http([http(first), http(response("tool_round_3"))]) as (
            host,
            requests,
        ):
            broker_for(host).generate([prompt()], tools=[LookupBalance()])

        assert bodies(requests)[1]["input"][1:4] == first["output"]

    @MODES
    def should_continue_when_the_api_removed_reasoning(self, mode, caplog):
        names = ["reasoning_removed", "tool_round_3"]
        with scripted_http(replies_for(mode, names)) as (host, _requests):
            tracer = TracerSystem()
            run(
                broker_for(host, tracer=tracer),
                mode,
                [prompt()],
                tools=[LookupBalance()],
            )

        first = tracer.get_events(event_type=LLMResponseTracerEvent)[0]
        assert (
            first.metadata["input_transformations"]
            == response("reasoning_removed")["input_transformations"]
        )
        assert caplog.text.count("did not use some of the reasoning") == 1

    @MODES
    @RECOVERY
    @pytest.mark.parametrize(
        "reply, finish_reason",
        [
            (response("truncated"), "length"),
            (constructed_incomplete_tool_call(), "length"),
            (constructed_refusal(), "refusal"),
        ],
    )
    def should_run_no_tool_and_fail_for_an_unfinished_reply(
        self, mode, recovers, reply, finish_reason
    ):
        tool, messages = LookupBalance(), [prompt()]
        scripted = stream_of(reply) if mode == "streaming" else http(reply)
        with scripted_http([scripted]) as (host, requests):
            broker = broker_for(host, recovery_policy=recovery() if recovers else None)
            with pytest.raises((IncompleteCompletionError, RecoveryError)) as caught:
                run(broker, mode, messages, tools=[tool])

        cause = caught.value
        if isinstance(cause, RecoveryError):
            cause = cause.inspect_cause()
        assert isinstance(cause, IncompleteCompletionError)
        assert cause.finish_reason == finish_reason
        assert cause.evidence.usage == reply["usage"]
        assert (tool.accounts, len(messages), len(requests)) == ([], 1, 1)

    def should_return_the_whole_last_response_of_a_turn(self):
        with scripted_http(replies_for("ordinary", ROUNDS)) as (host, _requests):
            result = broker_for(host).generate_turn([prompt()], tools=[LookupBalance()])

        assert result.native_items.items == response("tool_round_3")["output"]
        assert result.finish_reason == "stop"


class DescribeResponsesGateway:
    def should_return_the_finish_reason_of_a_truncated_reply(self):
        with scripted_http([http(response("truncated"))]) as (host, _requests):
            result = gateway_for(host).complete(model=MODEL, messages=[prompt()])

        assert (result.finish_reason, result.tool_calls) == ("length", [])

    @RECOVERY
    def should_return_a_structured_object(self, recovers):
        with scripted_http([http(response("structured"))]) as (host, requests):
            broker = broker_for(host, recovery_policy=recovery() if recovers else None)
            city = broker.generate_object([prompt()], object_model=City)

        assert city.city == "Ottawa"
        assert bodies(requests)[0]["text"]["format"]["strict"] is False

    @RECOVERY
    @pytest.mark.parametrize(
        "reply, kind",
        [
            (constructed_refusal(), IncompleteCompletionError),
            (response("truncated"), LengthTerminationError),
        ],
    )
    def should_not_return_an_object_for_an_unfinished_reply(
        self, recovers, reply, kind
    ):
        with scripted_http([http(reply)]) as (host, _requests):
            broker = broker_for(host, recovery_policy=recovery() if recovers else None)
            with pytest.raises((IncompleteCompletionError, RecoveryError)) as caught:
                broker.generate_object([prompt()], object_model=City)

        cause = caught.value.inspect_cause() if recovers else caught.value
        assert type(cause) is kind

    def should_report_a_failed_response(self):
        with scripted_http([http(constructed_failure())]) as (host, _requests):
            with pytest.raises(ProviderResponseError) as caught:
                gateway_for(host).complete(model=MODEL, messages=[prompt()])

        assert caught.value.code == "server_error"

    def should_reject_a_reply_that_is_not_json(self):
        with scripted_http([(200, {}, b"<html>")]) as (host, _requests):
            with pytest.raises(InvalidResponseError):
                gateway_for(host).complete(model=MODEL, messages=[prompt()])

    def should_use_the_individual_controls_without_a_config(self):
        with scripted_http([http(response("tool_round_3"))]) as (host, requests):
            gateway_for(host).complete(
                model=MODEL, messages=[prompt()], temperature=0.5, max_tokens=16
            )

        assert bodies(requests) == [
            {
                "model": MODEL,
                "input": [{"role": "user", "content": prompt().content}],
                "store": False,
                "temperature": 0.5,
                "max_output_tokens": 16,
            }
        ]

    @pytest.mark.parametrize("missing", ["model", "messages"])
    def should_require_a_model_and_messages(self, missing):
        arguments = {"model": MODEL, "messages": [prompt()]} | {missing: None}

        with pytest.raises(ValueError, match=missing):
            OpenAIGateway(api_key="key").complete(**arguments)

    @pytest.mark.parametrize("recovers", [False, True])
    @pytest.mark.parametrize("mode", ["ordinary", "streaming"])
    def should_not_dispatch_retained_reasoning_that_lost_its_content(
        self, mode, recovers
    ):
        first = response("tool_round_1")
        del first["output"][0]["encrypted_content"]
        scripted = stream_of(first) if mode == "streaming" else http(first)
        with scripted_http([scripted]) as (host, requests):
            broker = broker_for(host, recovery_policy=recovery() if recovers else None)
            with pytest.raises((ValueError, RecoveryError)):
                run(broker, mode, [prompt()], tools=[LookupBalance()])

        assert len(requests) == 1


class DescribeResponsesChatSession:
    def session(self, host, retain, **kwargs):
        return ChatSession(
            broker_for(host),
            tools=[LookupBalance()],
            tokenizer_gateway=InProcessTokenizer(),
            config=CompletionConfig(retain_reasoning=retain),
            **kwargs,
        )

    def send(self, session, mode, query):
        if mode == "streaming":
            return "".join(session.send_stream(query))
        return session.send(query)

    @MODES
    def should_keep_the_whole_turn_when_it_retains_reasoning(self, mode):
        replies = replies_for(mode, ["tool_round_1", "tool_round_3", "tool_round_3"])
        with scripted_http(replies) as (host, requests):
            session = self.session(host, retain=True)
            self.send(session, mode, "first")
            self.send(session, mode, "second")

        call = response("tool_round_1")["output"][1]
        assert bodies(requests)[2]["input"] == [
            {"role": "system", "content": "You are a helpful assistant."},
            {"role": "user", "content": "first"},
            *response("tool_round_1")["output"],
            {
                "type": "function_call_output",
                "call_id": call["call_id"],
                "output": "48211",
            },
            *response("tool_round_3")["output"],
            {"role": "user", "content": "second"},
        ]

    @MODES
    def should_keep_no_native_items_across_turns_by_default(self, mode):
        replies = replies_for(mode, ["tool_round_1", "tool_round_3", "tool_round_3"])
        with scripted_http(replies) as (host, requests):
            session = self.session(host, retain=False)
            self.send(session, mode, "first")
            self.send(session, mode, "second")

        assert bodies(requests)[1]["input"][2:4] == response("tool_round_1")["output"]
        assert all(message.native_items is None for message in session.messages)
        later = bodies(requests)[2]["input"]
        assert [item.get("type", item.get("role")) for item in later] == [
            "system",
            "user",
            "function_call",
            "function_call_output",
            "assistant",
            "user",
        ]
        assert "encrypted-placeholder" not in json.dumps(later)

    @MODES
    def should_keep_no_call_that_no_tool_answered(self, mode):
        with scripted_http(replies_for(mode, ["tool_round_1"])) as (host, _requests):
            session = self.session(host, retain=True)
            session.tools = None
            self.send(session, mode, "first")

        assert session.messages[-1].native_items is None
        assert session.messages[-1].tool_calls is None

    def should_not_count_encrypted_reasoning(self):
        with scripted_http(replies_for("ordinary", ROUNDS)) as (host, _requests):
            session = self.session(host, retain=True)
            session.send("first")

        kept = [m for m in session.messages if m.native_items is not None]
        assert [message.token_length for message in kept[:2]] == [0, 0]

    def should_trim_a_tool_result_together_with_its_call(self):
        with scripted_http(replies_for("ordinary", ROUNDS)) as (host, _requests):
            session = self.session(host, retain=True, system_prompt="")
            session.send("first")
            answer = session.messages[-1]
            session.max_context = answer.token_length + len("48211")
            session.insert_message(LLMMessage(content=""))

        assert [message.role for message in session.messages] == [
            MessageRole.System,
            MessageRole.Assistant,
            MessageRole.Tool,
            MessageRole.Assistant,
            MessageRole.User,
        ]
        session.max_context = answer.token_length + 1
        session.insert_message(LLMMessage(content=""))
        assert [message.role for message in session.messages[1:]] == [
            MessageRole.Assistant,
            MessageRole.User,
            MessageRole.User,
        ]

    def should_drop_the_items_of_a_failed_turn_by_default(self):
        replies = [http(response("tool_round_1")), http(response("truncated"))]
        with scripted_http(replies) as (host, _requests):
            session = self.session(host, retain=False)
            with pytest.raises(IncompleteCompletionError):
                session.send("first")

        assert all(message.native_items is None for message in session.messages)


class DescribeOtherGateways:
    @pytest.mark.parametrize("target", ["ollama", "omlx", "chat_completions"])
    def should_continue_the_conversation_without_native_items(self, target):
        messages = [prompt()]
        with scripted_http(replies_for("ordinary", ROUNDS)) as (host, _requests):
            broker_for(host).generate(messages, tools=[LookupBalance()])
        if target == "ollama":
            reply = {"message": {"role": "assistant", "content": "ok"}, "done": True}
        else:
            reply = {"choices": [{"message": {"content": "ok"}}]}

        with scripted_http([http(reply)]) as (host, requests):
            gateway = {
                "ollama": lambda: OllamaGateway(host=host),
                "omlx": lambda: OMLXGateway(host=host),
                "chat_completions": lambda: gateway_for(host, api="chat_completions"),
            }[target]()
            result = gateway.complete(
                model="gpt-4o", messages=messages, config=CompletionConfig()
            )

        assert result.content == "ok"
        sent = requests[0][1].decode()
        assert "encrypted-placeholder" not in sent
        assert "native_items" not in sent
        assert len(json.loads(sent)["messages"]) == 5


class DescribeResponsesTracing:
    @pytest.mark.parametrize("api", ["responses", "chat_completions"])
    @pytest.mark.parametrize("mode", ["ordinary", "streaming", "events", "object"])
    def should_name_the_api_in_each_trace_event(self, api, mode):
        answer = '{"city":"Ottawa"}'
        if api == "responses" and mode in ("streaming", "events"):
            reply = stream_of(response("structured"))
        elif api == "responses":
            reply = http(response("structured"))
        elif mode in ("streaming", "events"):
            frame = {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
            reply = (
                200,
                {},
                f"data: {json.dumps(frame)}\n\ndata: [DONE]\n\n".encode(),
            )
        else:
            message = {"role": "assistant", "content": answer}
            reply = http({"choices": [{"message": message, "finish_reason": "stop"}]})

        tracer = TracerSystem()
        with scripted_http([reply]) as (host, _requests):
            broker = broker_for(host, api=api, tracer=tracer)
            if mode == "events":
                list(broker.generate_stream_events([prompt()]))
            elif mode == "object":
                broker.generate_object([prompt()], object_model=City)
            else:
                run(broker, mode, [prompt()])

        recorded = tracer.get_events()
        assert [type(event) for event in recorded] == [
            LLMCallTracerEvent,
            LLMResponseTracerEvent,
        ]
        assert [event.metadata["api"] for event in recorded] == [api, api]

    def should_record_no_api_for_a_gateway_that_has_one_only(self):
        reply = {"message": {"role": "assistant", "content": "ok"}, "done": True}
        tracer = TracerSystem()
        with scripted_http([http(reply)]) as (host, _requests):
            LLMBroker(
                model="m",
                gateway=OllamaGateway(host=host),
                tokenizer=InProcessTokenizer(),
                tracer=tracer,
            ).generate([prompt()])

        assert tracer.get_events(event_type=LLMCallTracerEvent)[0].metadata is None

    def should_record_the_evidence_of_a_stream(self):
        tracer = TracerSystem()
        with scripted_http([stream_of(response("structured"))]) as (host, _requests):
            run(broker_for(host, tracer=tracer), "streaming", [prompt()])

        recorded = tracer.get_events(event_type=LLMResponseTracerEvent)[0]
        assert recorded.usage == response("structured")["usage"]
        assert (recorded.finish_reason, recorded.provider_model) == ("stop", MODEL)


class DescribeNativeItemPrivacy:
    @MODES
    @RECOVERY
    def should_keep_the_items_out_of_traces_logs_and_errors(
        self, mode, recovers, caplog
    ):
        caplog.set_level("DEBUG")
        tracer = TracerSystem()
        failing = constructed_incomplete_tool_call()
        replies = replies_for(mode, ["tool_round_1"]) + [
            stream_of(failing) if mode == "streaming" else http(failing)
        ]
        with scripted_http(replies) as (host, _requests):
            broker = broker_for(
                host, tracer=tracer, recovery_policy=recovery() if recovers else None
            )
            with pytest.raises((IncompleteCompletionError, RecoveryError)) as caught:
                run(broker, mode, [prompt()], tools=[LookupBalance()])

        traced = [str(event.model_dump()) for event in tracer.get_events()]
        for shown in [*traced, caplog.text, str(caught.value), repr(caught.value)]:
            assert "encrypted-placeholder" not in shown

    def should_not_repeat_an_invalid_terminal_event(self):
        invalid = response("tool_round_1") | {"status": "unknown"}
        stream = event("response.completed", response=invalid)
        with scripted_http([(200, {}, stream)]) as (host, _requests):
            (error,) = gateway_for(host).complete_stream_events(
                MODEL, [prompt()], CompletionConfig()
            )

        assert error.reason == StreamErrorReason.INVALID_STREAM_EVENT
        assert "encrypted-placeholder" not in repr(error)


class DescribeResponsesRecovery:
    @MODES
    def should_send_an_identical_body_on_every_attempt(self, mode):
        messages = [prompt()]
        reply = stream_of if mode == "streaming" else http
        replies = [
            reply(response("tool_round_1")),
            (503, {}, b"{}"),
            reply(response("tool_round_3")),
        ]
        with scripted_http(replies) as (host, requests):
            broker = broker_for(host, recovery_policy=recovery(max_attempts=2))
            run(broker, mode, messages, tools=[LookupBalance()])

        sent = [body for _path, body, _headers in requests]
        assert [path for path, _body, _headers in requests] == ["/v1/responses"] * 3
        assert sent[1] == sent[2]
        assert b"encrypted-placeholder-01" in sent[1]

    async def collect(self, stream_body, **kwargs):
        with scripted_http([(200, {}, stream_body)]) as (host, _requests):
            gateway = gateway_for(host, recovery_policy=recovery(**kwargs))
            return [
                event
                async for event in gateway.complete_stream_with_recovery(
                    model=MODEL, messages=[prompt()], tools=[LookupBalance()]
                )
            ]

    async def should_deliver_a_captured_tool_call(self):
        received = await self.collect(sse("stream_tool_call"))

        completed = received[-1]
        assert completed.kind == "completed"
        assert completed.response.tool_calls[0].arguments == {"account": 1153}
        kinds = [item["type"] for item in completed.response.native_items.items]
        assert kinds == [
            item["type"] for item in final_response(sse("stream_tool_call"))["output"]
        ]
        fragments = [event for event in received if event.kind == "tool_fragment"]
        assert completed.progress.observed_tool_fragments == len(fragments) > 0
        assert completed.progress.completed_tool_calls == 1
        assert completed.metrics.first_token_kind == "tool_call"
        assert completed.metrics.usage == completed.response.usage
        assert not completed.progress.observed_reasoning

    async def should_count_delivered_text_as_semantic_progress(self):
        received = await self.collect(
            event("response.a_future_event") + text("Partial")
        )

        failure = received[-1].report.final_failure
        assert [e.text for e in received if e.kind == "content"] == ["Partial"]
        assert failure.progress.observed_content
        assert failure.progress.delivered_content == len("Partial")
        assert not failure.eligible

    async def should_retry_a_stream_that_sent_only_raw_progress(self):
        unfinished = event("response.created") + event(
            "response.output_item.added", item={"type": "reasoning"}
        )
        replies = [
            (200, {}, unfinished),
            (200, {}, sse("stream_text")),
        ]
        with scripted_http(replies) as (host, requests):
            gateway = gateway_for(host, recovery_policy=recovery(max_attempts=2))
            received = [
                event
                async for event in gateway.complete_stream_with_recovery(
                    model=MODEL, messages=[prompt()]
                )
            ]

        assert received[-1].kind == "completed"
        assert len(requests) == 2

    @pytest.mark.parametrize(
        "failure",
        [
            terminal(constructed_failure()),
            event("error", code="server_error", message="private"),
        ],
    )
    async def should_classify_a_failure_event(self, failure):
        received = await self.collect(failure)

        final = received[-1].report.final_failure
        assert (final.provider, final.category, final.reason, final.provider_code) == (
            "openai",
            "provider_response",
            "provider_error",
            "server_error",
        )
        assert isinstance(received[-1].error.inspect_cause(), ProviderResponseError)
        assert "private" not in repr(received[-1])

    @pytest.mark.parametrize("invalid", [b"data: [DONE]\n\n", b"data: {}\n\n"])
    async def should_reject_an_invalid_event(self, invalid):
        received = await self.collect(invalid)

        final = received[-1].report.final_failure
        assert (final.category, final.reason) == ("protocol", "invalid_response")

    async def should_not_accept_a_terminal_event_whose_line_does_not_end(self):
        received = await self.collect(terminal(response("structured")).rstrip(b"\n"))

        assert received[-1].kind == "failed"
        assert received[-1].report.final_failure.reason == "invalid_response"

    async def should_classify_an_ordinary_failed_response(self):
        with scripted_http([http(constructed_failure())]) as (host, _requests):
            gateway = gateway_for(host, recovery_policy=recovery())
            with pytest.raises(RecoveryError) as caught:
                await gateway.complete_with_recovery(model=MODEL, messages=[prompt()])

        final = caught.value.report.final_failure
        assert (final.category, final.provider_code) == (
            "provider_response",
            "server_error",
        )

    async def should_observe_the_output_of_an_ordinary_response(self):
        reply = copy.deepcopy(response("tool_round_1"))
        reply["status"] = "unknown"
        with scripted_http([http(reply)]) as (host, _requests):
            gateway = gateway_for(host, recovery_policy=recovery())
            with pytest.raises(RecoveryError) as caught:
                await gateway.complete_with_recovery(model=MODEL, messages=[prompt()])

        progress = caught.value.report.final_failure.progress
        assert (progress.completed_tool_calls, progress.observed_content) == (1, False)

    async def should_reject_structured_streaming_before_dispatch(self):
        with scripted_http([]) as (host, requests):
            gateway = gateway_for(host, recovery_policy=recovery())
            received = [
                event
                async for event in gateway.complete_stream_with_recovery(
                    model=MODEL, messages=[prompt()], object_model=City
                )
            ]

        assert [event.kind for event in received] == ["failed"]
        assert requests == []

    @pytest.mark.parametrize(
        "name, support, page",
        [
            ("local_cancellation", "supported", "guides/background"),
            ("remote_cancellation", "unsupported", "responses/methods/cancel"),
            ("request_status", "unsupported", "responses/methods/retrieve"),
            ("idempotency", "unsupported", "responses/methods/create"),
            ("inference_termination", "unknown", "responses/methods/create"),
        ],
    )
    def should_cite_the_responses_documentation(self, name, support, page):
        capabilities = OpenAIGateway(api_key="key").recovery_capabilities()

        assert getattr(capabilities, name) == support
        evidence = capabilities.evidence[name]
        assert evidence.endpoint == "POST /v1/responses"
        assert evidence.source.endswith(page)
        assert evidence.inspected_on == "2026-12-14"

    def should_support_recovery_for_every_operation(self):
        capabilities = OpenAIGateway(api_key="key").recovery_capabilities()

        assert capabilities.ordinary_recovery
        assert capabilities.structured_recovery
        assert capabilities.streaming_recovery
