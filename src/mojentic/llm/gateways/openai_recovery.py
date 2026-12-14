"""OpenAI event streams over the shared owned HTTP recovery lifecycle.

Chat Completions uses the OpenAI-compatible decoder without oMLX identity. Responses
has its own decoder, because only a terminal event ends its stream.
"""

import asyncio

from mojentic.llm.completion_errors import (
    IncompleteCompletionError,
    ProviderResponseError,
    incomplete_completion,
)
from mojentic.llm.gateways.models import LLMGatewayResponse
from mojentic.llm.gateways.omlx_recovery import OMLXStreamRecovery, _OMLXDecoder
from mojentic.llm.gateways.openai_responses import is_complete_tool_call
from mojentic.llm.gateways.openai_responses_stream import (
    ARGUMENTS_DELTA,
    ITEM_DONE,
    TEXT_DELTA,
    decode_event,
    error_object,
    read_event,
)
from mojentic.llm.gateways.stream_events import CompletionMetadata
from mojentic.llm.recovery import RecoveryCall, RecoveryPolicy, _Attempt
from mojentic.llm.recovery_stream import (
    RecoveryStreamEvent,
    StreamFrameProgress,
    StreamMetrics,
    _Decoder,
)


class _OpenAIDecoder(_OMLXDecoder):
    provider = "openai"


class OpenAIStreamRecovery(OMLXStreamRecovery):
    """Retain actual model, usage and finish evidence without inferred counters."""

    provider = "openai"

    def decoder(self) -> _OpenAIDecoder:
        return _OpenAIDecoder()


class _ResponsesDecoder(_Decoder):
    def __init__(self, model: str) -> None:
        super().__init__()
        self.model = model
        self.frame: dict = {}
        self.result: LLMGatewayResponse | None = None

    def observe(self, frame: dict, attempt: _Attempt) -> None:
        seen = attempt.progress
        delta = frame.get("delta")
        has_text = isinstance(delta, str) and bool(delta)
        attempt.progress = seen.model_copy(
            update={
                "observed_content": seen.observed_content
                or (frame["type"] == TEXT_DELTA and has_text),
                "observed_tool_fragments": seen.observed_tool_fragments
                + (frame["type"] == ARGUMENTS_DELTA and has_text),
                "completed_tool_calls": seen.completed_tool_calls
                + (
                    frame["type"] == ITEM_DONE
                    and is_complete_tool_call(frame.get("item"))
                ),
            }
        )

    def events(
        self, frame: dict, attempt: _Attempt
    ) -> tuple[list[RecoveryStreamEvent], bool]:
        if frame.get("error") is not None:
            raise ProviderResponseError(frame["error"])
        self.index += 1
        read = read_event(frame, self.model)
        text = read if isinstance(read, str) else ""
        fragment = frame["type"] == ARGUMENTS_DELTA and bool(frame.get("delta"))
        common = {
            "identity": attempt.identity,
            "progress": attempt.progress,
            "frame_index": self.index,
        }
        output = [
            RecoveryStreamEvent(
                kind="progress",
                frame_progress=StreamFrameProgress(
                    provider="openai",
                    done=isinstance(read, LLMGatewayResponse),
                    content_bytes=len(text.encode()),
                    reasoning_bytes=0,
                    tool_call_count=int(fragment),
                    accumulated_tool_call_count=0,
                ),
                **common,
            )
        ]
        if text:
            output.append(RecoveryStreamEvent(kind="content", text=text, **common))
        if fragment:
            output.append(
                RecoveryStreamEvent(kind="tool_fragment", tools=(frame,), **common)
            )
        if isinstance(read, LLMGatewayResponse):
            output.append(
                RecoveryStreamEvent(
                    kind="metrics", metrics=self._metrics(read), **common
                )
            )
            return output, self._finish(frame, read)
        return output, True

    def _finish(self, frame: dict, result: LLMGatewayResponse) -> bool:
        self.frame, self.result = frame, result
        self.terminal = result.finish_reason in ("stop", "tool_calls")
        self.tools = result.tool_calls
        return self.terminal

    def incomplete_cause(self) -> IncompleteCompletionError:
        return incomplete_completion(
            self.result.finish_reason, CompletionMetadata.of(self.result)
        )

    @staticmethod
    def _metrics(result: LLMGatewayResponse) -> StreamMetrics:
        return StreamMetrics(
            provider="openai",
            provider_model=result.model,
            finish_reason=result.finish_reason,
            usage=result.usage,
        )


class ResponsesStreamRecovery(OMLXStreamRecovery):
    """Deliver a Responses stream, which only a terminal event completes."""

    provider = "openai"

    def __init__(
        self,
        model: str,
        policy: RecoveryPolicy,
        call: RecoveryCall,
        queue: asyncio.Queue,
    ) -> None:
        super().__init__(policy, call, queue)
        self.model = model

    def decoder(self) -> _ResponsesDecoder:
        return _ResponsesDecoder(self.model)

    @staticmethod
    def frame(data: bytes) -> dict:
        """Decode an event, and put a reported failure where the engine reads it."""
        event = decode_event(data)
        if event["type"] == "error":
            return event | {"error": error_object(event)}
        if event["type"] == "response.failed":
            response = event.get("response")
            error = response.get("error") if isinstance(response, dict) else None
            return event | {"error": error or {}}
        return event

    @staticmethod
    def response_frame(decoder: _ResponsesDecoder) -> dict:
        return decoder.frame["response"]
