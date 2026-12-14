"""
The OpenAI Responses API's wire format, without I/O.

Pure functions that build request bodies from messages and configuration, and gateway
responses from response objects.
"""

import json
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

import structlog
from pydantic import BaseModel

from mojentic.llm.completion_errors import (
    InvalidResponseError,
    ProviderResponseError,
    incomplete_completion,
)
from mojentic.llm.gateways.models import (
    LLMGatewayResponse,
    LLMMessage,
    LLMToolCall,
    MessageRole,
    NativeItems,
)
from mojentic.llm.gateways.openai_messages_adapter import image_urls
from mojentic.llm.gateways.stream_events import CompletionMetadata
from mojentic.llm.reasoning import openai_effort, validate_openai_reasoning

if TYPE_CHECKING:
    from mojentic.llm.completion_config import CompletionConfig, ResponseFormat
    from mojentic.llm.tools.llm_tool import LLMTool

logger = structlog.get_logger()

NATIVE_API = "openai_responses"
"""The ``api`` of the native items that this API returns and accepts."""

_REPORTED = ("id", "status", "incomplete_details", "input_transformations")


def request_body(
    model: str,
    messages: list[LLMMessage],
    config: "CompletionConfig",
    tools: "list[LLMTool] | None" = None,
    object_model: type[BaseModel] | None = None,
) -> dict[str, Any]:
    """
    Build the body of one request, and fail on what must not be sent.

    Every control that the caller set is sent. The provider decides what each model
    supports, so nothing here depends on the model name.

    Parameters
    ----------
    model : str
        The model to request.
    messages : list[LLMMessage]
        The conversation.
    config : CompletionConfig
        The request controls.
    tools : list[LLMTool] | None
        The tools to offer.
    object_model : type[BaseModel] | None
        The type of a structured reply. It has priority over ``config.response_format``.

    Returns
    -------
    dict[str, Any]
        The request body.

    Raises
    ------
    ValueError
        A reasoning control has no equivalent, or a retained reasoning item has lost
        its encrypted content.
    """
    validate_openai_reasoning(config, messages)
    _validate_retained_reasoning(messages)
    effort = openai_effort(config.reasoning_effort)
    text_format = (
        _schema_format(object_model.model_json_schema())
        if object_model is not None
        else _text_format(config.response_format)
    )
    controls = {
        "max_output_tokens": config.max_tokens,
        "temperature": config.temperature,
        "top_p": config.top_p,
        "reasoning": None if effort is None else {"effort": effort},
        "text": None if text_format is None else {"format": text_format},
        "tools": [_flat_tool(tool.descriptor) for tool in tools] if tools else None,
    }
    return {
        "model": model,
        "input": [item for message in messages for item in _input_items(message)],
        "store": False,
    } | {name: value for name, value in controls.items() if value is not None}


def _validate_retained_reasoning(messages: list[LLMMessage]) -> None:
    # The API ignores such an item without a report, so the loss would be silent.
    for message in messages:
        for item in _native_items(message) or []:
            if item.get("type") == "reasoning" and not item.get("encrypted_content"):
                raise ValueError(
                    "a retained native reasoning item has no encrypted content"
                )


def _native_items(message: LLMMessage) -> list[dict] | None:
    native = message.native_items
    if message.role != MessageRole.Assistant or native is None:
        return None
    return native.items if native.api == NATIVE_API else None


def _text_format(response_format: "ResponseFormat | None") -> dict | None:
    if response_format is None:
        return None
    if response_format.json_schema is not None:
        return _schema_format(response_format.json_schema)
    return {"type": response_format.type}


def _schema_format(schema: dict) -> dict:
    # Without `strict`, the API treats the schema as strict and rejects ordinary ones.
    return {
        "type": "json_schema",
        "name": "response",
        "schema": schema,
        "strict": False,
    }


def _flat_tool(descriptor: dict) -> dict:
    # Without `strict`, the API changes the schema: it makes optional parameters required.
    function = descriptor["function"]
    return function | {"type": "function", "strict": function.get("strict") or False}


def _input_items(message: LLMMessage) -> list[dict]:
    if message.role == MessageRole.Assistant:
        return _assistant_items(message)
    if message.role == MessageRole.Tool:
        return [
            {
                "type": "function_call_output",
                "call_id": message.tool_calls[0].id,
                "output": message.content or "",
            }
        ]
    content = message.content or ""
    if message.role == MessageRole.User and message.image_paths:
        content = [{"type": "input_text", "text": content}] if content else []
        content += [
            {"type": "input_image", "image_url": url}
            for url in image_urls(message.image_paths)
        ]
    return [{"role": message.role.value, "content": content}]


def _assistant_items(message: LLMMessage) -> list[dict]:
    native = _native_items(message)
    if native is not None:
        return native
    text = (
        [{"role": "assistant", "content": message.content}] if message.content else []
    )
    return text + [
        {
            "type": "function_call",
            "call_id": call.id,
            "name": call.name,
            "arguments": json.dumps(call.arguments),
        }
        for call in message.tool_calls or []
    ]


def parse_response(response: object, model: str) -> LLMGatewayResponse:
    """
    Convert a response object, whatever its finish reason.

    Tool calls are returned only with the finish reason ``tool_calls``, so a caller
    cannot run one from an unfinished response.

    Parameters
    ----------
    response : object
        The decoded response object.
    model : str
        The model that the request named.

    Returns
    -------
    LLMGatewayResponse
        The reply, with the provider's output as native items.

    Raises
    ------
    ProviderResponseError
        The provider reported that the response failed.
    InvalidResponseError
        The object does not have the documented form.
    """
    if not isinstance(response, dict):
        raise InvalidResponseError("the response is not an object")
    if response.get("status") == "failed":
        raise ProviderResponseError(response.get("error"))
    output = response.get("output")
    if not isinstance(output, list) or not all(isinstance(i, dict) for i in output):
        raise InvalidResponseError("the response has no list of output items")
    _validate_evidence(response)
    finish_reason = _finish_reason(response)
    return LLMGatewayResponse(
        content=_text(_messages(output)),
        tool_calls=(
            [read_tool_call(item) for item in output if _is_call(item)]
            if finish_reason == "tool_calls"
            else []
        ),
        usage=response.get("usage"),
        model=response.get("model"),
        finish_reason=finish_reason,
        metadata=_metadata(response, finish_reason),
        native_items=NativeItems(api=NATIVE_API, model=model, items=output),
    )


def parse_structured_response(
    response: object, model: str, object_model: type[BaseModel]
) -> LLMGatewayResponse:
    """
    Convert a response object, and validate the last message of a finished one.

    Parameters
    ----------
    response : object
        The decoded response object.
    model : str
        The model that the request named.
    object_model : type[BaseModel]
        The type of the structured reply.

    Returns
    -------
    LLMGatewayResponse
        The reply with its ``object``, or with the tool calls that the model requested.

    Raises
    ------
    IncompleteCompletionError
        The reply was refused or cut off.
    InvalidResponseError
        The finished reply has no message.
    ValidationError
        The message does not match ``object_model``.
    """
    result = parse_response(response, model)
    if result.finish_reason == "tool_calls":
        return result
    if result.finish_reason != "stop":
        raise incomplete_completion(result.finish_reason, CompletionMetadata.of(result))
    text = _text(_messages(result.native_items.items)[-1:])
    if text is None:
        raise InvalidResponseError("the structured reply has no message")
    result.object = object_model.model_validate_json(text)
    return result


def warn_removed_reasoning(result: LLMGatewayResponse) -> None:
    """Log that the API did not use some of the reasoning in the request."""
    removed = result.metadata.get("input_transformations")
    if removed:
        logger.warning(
            "OpenAI did not use some of the reasoning in this request. The response "
            "metadata gives the reasons under input_transformations",
            count=len(removed),
        )


def observed_output(response: dict) -> dict[str, object]:
    """Report the semantic output in a received response object, for recovery progress."""
    items = response.get("output")
    output = (
        [i for i in items if isinstance(i, dict)] if isinstance(items, list) else []
    )
    return {
        "observed_content": bool(_text(_messages(output))),
        "completed_tool_calls": sum(is_complete_tool_call(item) for item in output),
    }


def is_complete_tool_call(item: object) -> bool:
    """Whether an output item is a tool call that could be run."""
    if not isinstance(item, dict) or not _is_call(item):
        return False
    try:
        read_tool_call(item)
    except InvalidResponseError:
        return False
    return True


def read_tool_call(item: dict) -> LLMToolCall:
    """
    Convert a ``function_call`` item.

    Parameters
    ----------
    item : dict
        The output item.

    Returns
    -------
    LLMToolCall
        The call, with ``call_id`` as its ID.

    Raises
    ------
    InvalidResponseError
        The call has no ID or name, or its arguments are not a JSON object.
    """
    call_id, name, arguments = (
        item.get(key) for key in ("call_id", "name", "arguments")
    )
    if not all(isinstance(value, str) for value in (call_id, name, arguments)):
        raise InvalidResponseError("a function call has no ID, name or arguments")
    try:
        decoded = json.loads(arguments)
    except json.JSONDecodeError:
        decoded = None
    if not isinstance(decoded, dict):
        raise InvalidResponseError("function call arguments are not a JSON object")
    return LLMToolCall(id=call_id, name=name, arguments=decoded)


def _validate_evidence(response: dict) -> None:
    for key, expected in (("usage", dict), ("model", str)):
        value = response.get(key)
        if value is not None and not isinstance(value, expected):
            raise InvalidResponseError(f"the response has an invalid {key}")


def _finish_reason(response: dict) -> str:
    output = response["output"]
    if response.get("status") == "completed":
        if _refusals(output):
            return "refusal"
        return "tool_calls" if any(_is_call(item) for item in output) else "stop"
    details = response.get("incomplete_details")
    reason = details.get("reason") if isinstance(details, dict) else None
    if response.get("status") == "incomplete" and isinstance(reason, str):
        return "length" if reason == "max_output_tokens" else reason
    raise InvalidResponseError("the response has no usable status")


def _metadata(response: dict, finish_reason: str) -> dict[str, Any]:
    metadata = {key: response[key] for key in _REPORTED if response.get(key)}
    if finish_reason == "refusal":
        metadata["refusal"] = "".join(_refusals(response["output"]))
    return metadata


def _is_call(item: dict) -> bool:
    return item.get("type") == "function_call"


def _messages(output: list[dict]) -> list[dict]:
    return [item for item in output if item.get("type") == "message"]


def _text(messages: list[dict]) -> str | None:
    if not messages:
        return None
    return "".join(_part_texts(messages, "output_text", "text"))


def _refusals(output: list[dict]) -> list[str]:
    return list(_part_texts(_messages(output), "refusal", "refusal"))


def _part_texts(messages: list[dict], part_type: str, key: str) -> Iterable[str]:
    for message in messages:
        content = message.get("content")
        for part in content if isinstance(content, list) else []:
            if isinstance(part, dict) and part.get("type") == part_type:
                text = part.get(key)
                if isinstance(text, str):
                    yield text
