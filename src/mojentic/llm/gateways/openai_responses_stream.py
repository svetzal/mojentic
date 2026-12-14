"""
Turn a Responses API server-sent-event stream into the two public streaming forms.

Pure functions over the raw response bytes. The stream has no ``[DONE]`` marker: only
a terminal event ends it. Tool calls and native items come from the terminal event's
response, because earlier events can hold incomplete items.
"""

import json
from collections.abc import Iterable, Iterator
from types import SimpleNamespace

from mojentic.llm.completion_errors import (
    IncompleteStreamError,
    InvalidResponseError,
    ProviderResponseError,
    incomplete_completion,
)
from mojentic.llm.gateways.models import LLMGatewayResponse
from mojentic.llm.gateways.ollama import StreamingResponse
from mojentic.llm.gateways.openai_responses import (
    parse_response,
    warn_removed_reasoning,
)
from mojentic.llm.gateways.stream_events import (
    CompletionMetadata,
    StreamCompleted,
    StreamContent,
    StreamError,
    StreamErrorReason,
    StreamEvent,
    TerminalStreamEvent,
)
from mojentic.llm.stream_timing import observe_stream

TEXT_DELTA = "response.output_text.delta"
ARGUMENTS_DELTA = "response.function_call_arguments.delta"
ITEM_DONE = "response.output_item.done"
_TERMINAL = frozenset({"response.completed", "response.incomplete", "response.failed"})


def complete_lines(chunks: Iterable[bytes]) -> Iterator[bytes]:
    """
    Split response bytes into lines.

    An event is complete only when its line ends, so a rest without a line end is
    dropped when the stream ends.

    Parameters
    ----------
    chunks : Iterable[bytes]
        The response body, divided as the network delivered it.

    Yields
    ------
    bytes
        Each complete line, without its line end.
    """
    rest = b""
    for chunk in chunks:
        *lines, rest = (rest + chunk).split(b"\n")
        for line in lines:
            yield line.removesuffix(b"\r")


def decode_event(data: bytes) -> dict:
    """
    Decode the value of one ``data`` field.

    Parameters
    ----------
    data : bytes
        The field's value.

    Returns
    -------
    dict
        The event.

    Raises
    ------
    InvalidResponseError
        The value is not a JSON object with a type, as ``[DONE]`` is not.
    """
    try:
        event = json.loads(data)
    except ValueError:
        event = None
    if not isinstance(event, dict) or not isinstance(event.get("type"), str):
        raise InvalidResponseError("the stream has an invalid event")
    return event


def error_object(event: dict) -> dict:
    """Return the error that an ``error`` event reports in its own fields."""
    return {key: event[key] for key in ("code", "message", "param") if key in event}


def read_event(event: dict, model: str) -> str | LLMGatewayResponse | None:
    """
    Interpret one event.

    Parameters
    ----------
    event : dict
        The decoded event.
    model : str
        The model that the request named.

    Returns
    -------
    str | LLMGatewayResponse | None
        Text to deliver, the whole reply of a terminal event, or None for an event
        that has neither.

    Raises
    ------
    ProviderResponseError
        The provider reported an error.
    InvalidResponseError
        The event does not have the documented form.
    """
    kind = event["type"]
    if kind == TEXT_DELTA:
        if not isinstance(event.get("delta"), str):
            raise InvalidResponseError("the stream has an invalid text delta")
        return event["delta"] or None
    if kind == "error":
        raise ProviderResponseError(error_object(event))
    if kind in _TERMINAL:
        return parse_response(event.get("response"), model)
    return None


def stream_events(lines: Iterable[bytes], model: str) -> Iterator[StreamEvent]:
    """
    Yield the events of one turn that was sent without tools.

    Parameters
    ----------
    lines : Iterable[bytes]
        The complete lines of the response body.
    model : str
        The model that the request named.

    Yields
    ------
    StreamEvent
        Content events followed by exactly one terminal event.
    """
    try:
        for event in _events(lines):
            if event["type"] == ITEM_DONE and _holds_call(event.get("item")):
                yield StreamError(reason=StreamErrorReason.UNEXPECTED_TOOL_CALLS)
                return
            read = read_event(event, model)
            if isinstance(read, str):
                yield StreamContent(text=read)
            elif read is not None:
                yield _terminal_event(read)
                return
        yield StreamError(reason=StreamErrorReason.INCOMPLETE_STREAM)
    except ProviderResponseError as error:
        detail = error.error if isinstance(error.error, dict) else None
        yield StreamError(reason=StreamErrorReason.PROVIDER_ERROR, detail=detail)
    except InvalidResponseError as error:
        # The event can hold native items, so the detail does not repeat its text.
        yield StreamError(
            reason=StreamErrorReason.INVALID_STREAM_EVENT, detail=str(error)
        )


def stream_chunks(lines: Iterable[bytes], model: str) -> Iterator[StreamingResponse]:
    """
    Yield the content chunks of one turn, then one chunk that completes it.

    Parameters
    ----------
    lines : Iterable[bytes]
        The complete lines of the response body.
    model : str
        The model that the request named.

    Yields
    ------
    StreamingResponse
        Content, then a last chunk with the tool calls, native items and evidence.

    Raises
    ------
    IncompleteCompletionError
        The reply was refused or cut off.
    IncompleteStreamError
        The stream ended without a terminal event.
    ProviderResponseError
        The provider reported an error.
    InvalidResponseError
        An event does not have the documented form.
    """
    for event in _events(lines):
        read = read_event(event, model)
        if isinstance(read, str):
            yield StreamingResponse(content=read)
        elif read is not None:
            yield _last_chunk(read)
            return
    raise IncompleteStreamError("the stream ended before its terminal event")


def _events(lines: Iterable[bytes]) -> Iterator[dict]:
    for line in lines:
        if line.startswith(b"data:"):
            event = decode_event(line.removeprefix(b"data:"))
            observe_stream(event)
            yield event


def _holds_call(item: object) -> bool:
    return isinstance(item, dict) and item.get("type") == "function_call"


def _terminal_event(result: LLMGatewayResponse) -> TerminalStreamEvent:
    warn_removed_reasoning(result)
    if result.finish_reason == "tool_calls":
        return StreamError(reason=StreamErrorReason.UNEXPECTED_TOOL_CALLS)
    evidence = CompletionMetadata.of(result)
    if result.finish_reason != "stop":
        return StreamError(
            reason=StreamErrorReason.INCOMPLETE_COMPLETION, metadata=evidence
        )
    return StreamCompleted(metadata=evidence, native_items=result.native_items)


def _last_chunk(result: LLMGatewayResponse) -> StreamingResponse:
    warn_removed_reasoning(result)
    evidence = CompletionMetadata.of(result)
    if result.finish_reason not in ("stop", "tool_calls"):
        error = incomplete_completion(result.finish_reason, evidence)
        error.stream_metrics = evidence
        raise error
    return StreamingResponse(
        tool_calls=[
            SimpleNamespace(
                id=call.id,
                function=SimpleNamespace(name=call.name, arguments=call.arguments),
            )
            for call in result.tool_calls
        ]
        or None,
        completed=True,
        native_items=result.native_items,
        evidence=evidence,
    )
