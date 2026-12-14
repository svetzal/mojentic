"""Request bodies and response conversion for the Responses API, without I/O.

The exchanges in ``fixtures/openai_responses`` were captured from the live API. A
function here whose name starts with ``constructed_`` builds a response that was not
captured, from OpenAI's documentation.
"""

import copy
import json
from pathlib import Path

import pytest
from pydantic import BaseModel, ValidationError

from mojentic.llm.completion_config import CompletionConfig, ResponseFormat
from mojentic.llm.completion_errors import (
    IncompleteCompletionError,
    InvalidResponseError,
    LengthTerminationError,
    ProviderResponseError,
)
from mojentic.llm.gateways.models import (
    LLMMessage,
    LLMToolCall,
    MessageRole,
    NativeItems,
)
from mojentic.llm.gateways.openai_responses import (
    parse_response,
    parse_structured_response,
    request_body,
    warn_removed_reasoning,
)
from mojentic.llm.reasoning import ReasoningProfile
from mojentic.llm.tools.llm_tool import LLMTool

FIXTURES = Path(__file__).parent / "fixtures" / "openai_responses"
MODEL = "gpt-6.2-sol"
BALANCES = {1153: 48211, 857: 90017}


def fixture_text(name: str) -> str:
    return (FIXTURES / name).read_text()


def response(name: str) -> dict:
    return json.loads(fixture_text(f"{name}.json"))


def request(name: str) -> dict:
    return json.loads(fixture_text(f"{name}.request.json"))


def prompt() -> LLMMessage:
    """The user message that started the captured tool conversation."""
    return LLMMessage(content=request("tool_round_1")["input"][0]["content"])


def constructed_refusal() -> dict:
    """A refusal, from OpenAI's documentation."""
    message = {
        "type": "message",
        "id": "msg_constructed",
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "refusal", "refusal": "I cannot help with that."}],
    }
    return response("structured") | {"output": [message]}


def constructed_failure() -> dict:
    """A failed response, from OpenAI's documentation."""
    return response("truncated") | {
        "status": "failed",
        "incomplete_details": None,
        "output": [],
        "error": {"code": "server_error", "message": "The model failed to respond."},
    }


def constructed_incomplete_tool_call() -> dict:
    """The first captured tool round, stopped by the output limit."""
    return response("tool_round_1") | {
        "status": "incomplete",
        "incomplete_details": {"reason": "max_output_tokens"},
    }


class LookupBalance(LLMTool):
    """The tool of the captured conversation. It records each account it looks up."""

    def __init__(self) -> None:
        self.accounts = []

    def run(self, account: int, currency: str | None = None) -> int:
        self.accounts.append(account)
        return BALANCES[account]

    @property
    def descriptor(self) -> dict:
        return {
            "type": "function",
            "function": {
                "name": "lookup_balance",
                "description": "Return the balance in cents for an account number",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "account": {"type": "integer"},
                        "currency": {"type": "string"},
                    },
                    "required": ["account"],
                },
            },
        }


class StrictLookup(LookupBalance):
    @property
    def descriptor(self) -> dict:
        descriptor = super().descriptor
        descriptor["function"]["strict"] = True
        return descriptor


class City(BaseModel):
    city: str
    note: str | None = None


def body_for(*messages, config=None, **kwargs):
    return request_body(
        MODEL,
        list(messages) or [LLMMessage(content="hello")],
        config or CompletionConfig(),
        **kwargs,
    )


def assistant(items, api="openai_responses", **kwargs):
    return LLMMessage(
        role=MessageRole.Assistant,
        native_items=NativeItems(api=api, model=MODEL, items=items),
        **kwargs,
    )


class DescribeResponsesRequest:
    def should_send_only_the_model_input_and_store_without_controls(self):
        assert body_for() == {
            "model": MODEL,
            "input": [{"role": "user", "content": "hello"}],
            "store": False,
        }

    def should_send_each_control_that_the_caller_set(self):
        config = CompletionConfig(
            max_tokens=16, temperature=0.5, top_p=0.9, top_k=4, num_ctx=2048
        )

        body = body_for(config=config)

        assert {key: body[key] for key in body if key not in ("model", "input")} == {
            "store": False,
            "max_output_tokens": 16,
            "temperature": 0.5,
            "top_p": 0.9,
        }

    @pytest.mark.parametrize(
        "effort, sent",
        [
            ("disabled", "none"),
            ("low", "low"),
            ("medium", "medium"),
            ("high", "high"),
            ("xhigh", "xhigh"),
        ],
    )
    def should_send_the_native_reasoning_effort(self, effort, sent):
        config = CompletionConfig(reasoning_effort=effort)

        assert body_for(config=config)["reasoning"] == {"effort": sent}

    def should_send_the_same_controls_for_an_unknown_model(self):
        config = CompletionConfig(
            max_tokens=16, temperature=0.5, reasoning_effort="high"
        )
        messages = [LLMMessage(content="hello")]
        bodies = [
            request_body(model, messages, config, [LookupBalance()])
            for model in ("gpt-5-pro", "not-a-registered-model")
        ]

        assert [body.pop("model") for body in bodies] == [
            "gpt-5-pro",
            "not-a-registered-model",
        ]
        assert bodies[0] == bodies[1]

    @pytest.mark.parametrize(
        "response_format, sent",
        [
            (ResponseFormat(type="text"), {"type": "text"}),
            (ResponseFormat(type="json_object"), {"type": "json_object"}),
            (
                ResponseFormat(
                    type="json_object",
                    json_schema=request("structured")["text"]["format"]["schema"],
                ),
                request("structured")["text"]["format"],
            ),
        ],
    )
    def should_send_each_response_format(self, response_format, sent):
        config = CompletionConfig(response_format=response_format)

        assert body_for(config=config)["text"] == {"format": sent}

    def should_send_an_object_model_as_a_schema_that_is_not_strict(self):
        body = body_for(
            config=CompletionConfig(response_format=ResponseFormat(type="text")),
            object_model=City,
        )

        assert body["text"]["format"] == {
            "type": "json_schema",
            "name": "response",
            "schema": City.model_json_schema(),
            "strict": False,
        }

    def should_send_flat_tools_with_strict_always_present(self):
        body = body_for(tools=[LookupBalance(), StrictLookup()])

        captured = request("tool_round_1")["tools"][0]
        assert body["tools"] == [captured, captured | {"strict": True}]

    @pytest.mark.parametrize("tools", [None, []])
    def should_omit_tools_when_there_are_none(self, tools):
        assert "tools" not in body_for(tools=tools)

    @pytest.mark.parametrize(
        "config",
        [
            CompletionConfig(reasoning_effort="enabled"),
            CompletionConfig(reasoning_profile=ReasoningProfile.qwen3_8()),
        ],
    )
    def should_reject_a_control_without_a_native_equivalent(self, config):
        with pytest.raises(ValueError, match="native reasoning"):
            body_for(config=config)

    def should_accept_retained_reasoning(self):
        assert body_for(config=CompletionConfig(retain_reasoning=True)) == body_for()

    def should_reject_messages_that_carry_reasoning_text(self):
        message = LLMMessage(role=MessageRole.Assistant, content="a", thinking="b")

        with pytest.raises(ValueError, match="native reasoning history"):
            body_for(message)


class DescribeResponsesInput:
    def should_send_system_and_user_text(self):
        body = body_for(
            LLMMessage(role=MessageRole.System, content="Be brief."),
            LLMMessage(content="hello"),
        )

        assert body["input"] == [
            {"role": "system", "content": "Be brief."},
            {"role": "user", "content": "hello"},
        ]

    def should_send_an_image_as_the_captured_request_did(self):
        captured = request("image")["input"]
        text, image = captured[0]["content"]

        body = body_for(
            LLMMessage(content=text["text"], image_paths=[image["image_url"]])
        )

        assert body["input"] == captured

    def should_encode_a_local_image_without_text(self, mocker):
        adapter = "mojentic.llm.gateways.openai_messages_adapter"
        mocker.patch(f"{adapter}.read_file_as_binary", return_value=b"pixel")

        body = body_for(LLMMessage(image_paths=["photo.png"]))

        assert body["input"][0]["content"] == [
            {"type": "input_image", "image_url": "data:image/png;base64,cGl4ZWw="}
        ]

    def should_send_text_then_calls_without_native_items(self):
        call = LLMToolCall(id="call_1", name="lookup_balance", arguments={"account": 7})

        body = body_for(
            LLMMessage(
                role=MessageRole.Assistant, content="Looking.", tool_calls=[call]
            ),
            LLMMessage(role=MessageRole.Tool, content="48211", tool_calls=[call]),
        )

        assert body["input"] == [
            {"role": "assistant", "content": "Looking."},
            {
                "type": "function_call",
                "call_id": "call_1",
                "name": "lookup_balance",
                "arguments": '{"account": 7}',
            },
            {"type": "function_call_output", "call_id": "call_1", "output": "48211"},
        ]

    def should_send_a_call_without_text_as_the_call_alone(self):
        call = LLMToolCall(id="call_1", name="lookup_balance", arguments={})

        body = body_for(LLMMessage(role=MessageRole.Assistant, tool_calls=[call]))

        assert [item["type"] for item in body["input"]] == ["function_call"]

    def should_send_native_items_unchanged_and_nothing_else(self):
        items = response("tool_round_1")["output"] + [
            {"type": "a_future_item", "nested": {"kept": [1, None]}}
        ]
        message = assistant(
            copy.deepcopy(items),
            content="ignored",
            tool_calls=[LLMToolCall(id="x", name="ignored", arguments={})],
        )

        assert body_for(message)["input"] == items

    def should_ignore_native_items_of_another_api(self):
        message = assistant([{"type": "secret"}], api="another_api", content="answer")

        assert body_for(message)["input"] == [
            {"role": "assistant", "content": "answer"}
        ]

    @pytest.mark.parametrize("loss", ["absent", None, ""])
    def should_reject_retained_reasoning_without_its_encrypted_content(self, loss):
        items = response("tool_round_1")["output"]
        if loss == "absent":
            del items[0]["encrypted_content"]
        else:
            items[0]["encrypted_content"] = loss

        with pytest.raises(ValueError, match="no encrypted content"):
            body_for(assistant(items))


class DescribeResponsesParsing:
    def should_convert_a_tool_round(self):
        captured = response("tool_round_1")

        result = parse_response(captured, MODEL)

        assert result.content is None
        assert result.tool_calls == [
            LLMToolCall(
                id=captured["output"][1]["call_id"],
                name="lookup_balance",
                arguments={"account": 1153},
            )
        ]
        assert (result.finish_reason, result.model) == ("tool_calls", MODEL)
        assert result.usage == captured["usage"]
        assert result.metadata == {"id": captured["id"], "status": "completed"}
        assert result.native_items == NativeItems(
            api="openai_responses", model=MODEL, items=captured["output"]
        )
        assert result.thinking is None

    def should_name_the_requested_model_in_the_native_items(self):
        result = parse_response(response("tool_round_1"), "an-alias")

        assert (result.native_items.model, result.model) == ("an-alias", MODEL)

    def should_join_the_text_of_every_message(self):
        captured = response("tool_round_3")
        message = captured["output"][0]
        captured["output"] = [
            message | {"content": [{"type": "output_text", "text": "one "}] * 2},
            message | {"content": [{"type": "output_text", "text": "two"}]},
        ]

        result = parse_response(captured, MODEL)

        assert (result.content, result.finish_reason) == ("one one two", "stop")

    @pytest.mark.parametrize(
        "reason, finish_reason",
        [("max_output_tokens", "length"), ("content_filter", "content_filter")],
    )
    def should_name_why_a_response_is_incomplete(self, reason, finish_reason):
        captured = response("truncated") | {"incomplete_details": {"reason": reason}}

        result = parse_response(captured, MODEL)

        assert (result.content, result.finish_reason) == (None, finish_reason)
        assert result.metadata["incomplete_details"] == {"reason": reason}

    def should_not_return_the_calls_of_an_incomplete_response(self):
        result = parse_response(constructed_incomplete_tool_call(), MODEL)

        assert (result.finish_reason, result.tool_calls) == ("length", [])

    def should_give_a_refusal_priority_over_a_function_call(self):
        refusal = constructed_refusal()
        refusal["output"] += response("tool_round_1")["output"]

        result = parse_response(refusal, MODEL)

        assert (result.finish_reason, result.tool_calls) == ("refusal", [])
        assert result.content == ""
        assert result.metadata["refusal"] == "I cannot help with that."

    def should_report_a_failed_response_as_a_provider_error(self):
        with pytest.raises(ProviderResponseError) as caught:
            parse_response(constructed_failure(), MODEL)

        assert caught.value.code == "server_error"
        assert caught.value.error == constructed_failure()["error"]
        assert "failed to respond" not in str(caught.value)

    @pytest.mark.parametrize(
        "change",
        [
            {"status": "in_progress"},
            {"status": None},
            {"status": "incomplete", "incomplete_details": None},
            {"output": None},
            {"output": ["text"]},
            {"usage": [1]},
            {"model": 7},
        ],
    )
    def should_reject_an_undocumented_response(self, change):
        with pytest.raises(InvalidResponseError):
            parse_response(response("tool_round_1") | change, MODEL)

    @pytest.mark.parametrize("value", [None, [], "text"])
    def should_reject_a_response_that_is_not_an_object(self, value):
        with pytest.raises(InvalidResponseError):
            parse_response(value, MODEL)

    @pytest.mark.parametrize(
        "change",
        [
            {"arguments": "{"},
            {"arguments": "[1]"},
            {"arguments": {"account": 1}},
            {"call_id": None},
            {"name": None},
        ],
    )
    def should_reject_a_call_that_cannot_run(self, change):
        captured = response("tool_round_1")
        captured["output"][1] |= change

        with pytest.raises(InvalidResponseError):
            parse_response(captured, MODEL)

    def should_report_reasoning_that_the_api_removed(self, caplog):
        captured = response("reasoning_removed")

        result = parse_response(captured, MODEL)
        warn_removed_reasoning(result)

        assert (
            result.metadata["input_transformations"]
            == captured["input_transformations"]
        )
        assert result.finish_reason == "tool_calls"
        assert "did not use some of the reasoning" in caplog.text
        assert captured["input_transformations"][0]["id"] not in caplog.text

    def should_not_warn_when_nothing_was_removed(self, caplog):
        warn_removed_reasoning(parse_response(response("tool_round_1"), MODEL))

        assert "reasoning" not in caplog.text


class DescribeStructuredResponses:
    def should_return_the_object(self):
        result = parse_structured_response(response("structured"), MODEL, City)

        assert result.object.city == "Ottawa"

    def should_use_the_last_message_only(self):
        captured = response("structured")
        commentary = copy.deepcopy(captured["output"][0])
        commentary["content"][0]["text"] = "I will answer in JSON."
        captured["output"].insert(0, commentary)

        result = parse_structured_response(captured, MODEL, City)

        assert result.object.city == "Ottawa"

    def should_return_tool_calls_without_an_object(self):
        result = parse_structured_response(response("tool_round_1"), MODEL, City)

        assert (result.object, len(result.tool_calls)) == (None, 1)

    def should_report_a_refusal_with_its_text(self):
        with pytest.raises(IncompleteCompletionError) as caught:
            parse_structured_response(constructed_refusal(), MODEL, City)

        assert caught.value.finish_reason == "refusal"
        assert caught.value.evidence.metadata["refusal"] == "I cannot help with that."

    def should_report_the_output_limit(self):
        with pytest.raises(LengthTerminationError) as caught:
            parse_structured_response(response("truncated"), MODEL, City)

        assert caught.value.finish_reason == "length"
        assert caught.value.evidence.usage == response("truncated")["usage"]

    def should_reject_a_finished_response_without_a_message(self):
        with pytest.raises(InvalidResponseError):
            parse_structured_response(
                response("structured") | {"output": []}, MODEL, City
            )

    def should_reject_text_that_does_not_match_the_type(self):
        with pytest.raises(ValidationError):
            parse_structured_response(response("tool_round_3"), MODEL, City)


class DescribeNativeItems:
    def should_stay_out_of_default_formatting(self):
        result = parse_response(response("tool_round_1"), MODEL)
        message = LLMMessage(
            role=MessageRole.Assistant, native_items=result.native_items
        )

        for value in (result.native_items, result, message):
            assert "encrypted-placeholder" not in repr(value) + str(value)

    def should_survive_explicit_serialization(self):
        message = assistant(response("tool_round_1")["output"])

        assert LLMMessage.model_validate_json(message.model_dump_json()) == message
