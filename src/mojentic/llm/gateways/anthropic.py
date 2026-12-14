import asyncio

from anthropic import Anthropic, transform_schema
from anthropic.types import Message

from mojentic.llm.completion_config import CompletionConfig
from mojentic.llm.gateways import cloud_recovery
from mojentic.llm.gateways.anthropic_messages_adapter import adapt_messages_to_anthropic
from mojentic.llm.gateways.anthropic_model_registry import max_output_tokens
from mojentic.llm.gateways.llm_gateway import LLMGateway
from mojentic.llm.gateways.models import (
    LLMGatewayResponse,
    LLMMessage,
    LLMToolCall,
    MessageRole,
)
from mojentic.llm.gateways.recovery_capabilities import completion_capabilities
from mojentic.llm.reasoning import ReasoningEffort
from mojentic.llm.recovery import (
    Capabilities,
    LengthTerminationError,
    RecoveryCall,
    RecoveryPolicy,
)

_ANTHROPIC_VERSION = "2023-06-01"


class AnthropicGateway(LLMGateway):
    """Anthropic completion with optional owned HTTP recovery.

    The reasoning effort is sent natively: Disabled and Enabled as ``thinking``, the
    levels as ``output_config.effort``. Anthropic decides what each model supports, and
    an HTTP 400 is the provider's error. A reasoning profile, ``retain_reasoning`` and
    messages that carry ``thinking`` raise ``ValueError`` before a request.

    Parameters
    ----------
    api_key : str
        Anthropic API key.
    base_url : str, optional
        Service root; defaults to the SDK's configured endpoint.
    recovery_policy : RecoveryPolicy, optional
        Opt in for ordinary and structured completion. Streaming and tools remain
        unsupported. Recovery bypasses SDK retries and redirects.
    recovery_call : RecoveryCall, optional
        Cancellation for a synchronous operation. Use a fresh call per operation.
    """

    def __init__(
        self,
        api_key: str,
        base_url: str | None = None,
        recovery_policy: RecoveryPolicy | None = None,
        recovery_call: RecoveryCall | None = None,
    ):
        self.client = Anthropic(
            api_key=api_key,
            default_headers={"anthropic-version": _ANTHROPIC_VERSION},
            **({"base_url": base_url} if base_url else {}),
        )
        self.recovery_policy = (
            RecoveryPolicy.model_validate(recovery_policy)
            if recovery_policy is not None
            else None
        )
        self.recovery_call = recovery_call

    _recovery_provider = "anthropic"

    @property
    def _recovery_url(self) -> str:
        return str(self.client.base_url).rstrip("/") + "/v1/messages"

    def _recovery_headers(self) -> dict[str, str]:
        return {
            "x-api-key": self.client.api_key,
            "anthropic-version": _ANTHROPIC_VERSION,
            "Content-Type": "application/json",
            "Accept-Encoding": "identity",
        }

    def recovery_capabilities(self) -> Capabilities:
        """Report ordinary and structured recovery; streaming and tools remain unsupported."""
        return completion_capabilities("anthropic")

    def _recovery_body(self, args: dict, streaming: bool) -> bytes:
        if streaming or args.get("tools"):
            raise NotImplementedError(
                "Anthropic recovery does not support streaming or tools"
            )
        config = args.get("config")
        if config and config.response_format and config.response_format.type != "text":
            raise NotImplementedError(
                "Anthropic recovery does not support JSON output formats"
            )
        messages = args["messages"]
        system = [m for m in messages if m.role == MessageRole.System]
        history = [
            m for m in messages if m.role in {MessageRole.User, MessageRole.Assistant}
        ]
        payload = {
            "model": args["model"],
            "system": " ".join(m.content for m in system) if system else None,
            "messages": adapt_messages_to_anthropic(history),
        }
        payload.update(_request_controls(args))
        if args.get("object_model") is not None:
            payload["output_config"] = payload.get("output_config", {}) | {
                "format": {
                    "type": "json_schema",
                    "schema": transform_schema(args["object_model"]),
                }
            }
        return cloud_recovery.freeze_request(payload)

    @staticmethod
    def _decode_recovery(frame: object, args: dict) -> LLMGatewayResponse:
        object_model = args.get("object_model")
        response = Message.model_validate(frame)
        if object_model is not None and response.stop_reason == "max_tokens":
            raise LengthTerminationError("completion length limit reached")
        text = _joined(response, "text")
        if text is None:
            raise ValueError("expected ordinary text completion")
        return LLMGatewayResponse(
            content=text,
            thinking=_joined(response, "thinking") or None,
            object=object_model.model_validate_json(text)
            if object_model is not None
            else None,
            usage=response.usage.model_dump(),
            model=response.model,
            finish_reason=response.stop_reason,
        )

    async def complete_with_recovery(
        self, call: RecoveryCall | None = None, **args
    ) -> LLMGatewayResponse:
        """Recover ordinary or Pydantic completion; reject streaming and tools before dispatch.

        Parameters
        ----------
        call : RecoveryCall, optional
            Cancellation for this operation, overriding the gateway call.
        **args
            Model, messages and controls accepted by ``complete``.

        Returns
        -------
        LLMGatewayResponse
            Provider text, validated object and telemetry with a typed recovery report.

        Raises
        ------
        RecoveryError
            Request failed or was cancelled; unsupported tool requests retain
            an original ``NotImplementedError`` through private cause inspection.
        ValueError
            No recovery policy is configured.
        """
        return await cloud_recovery.complete(self, call, args)

    def complete(self, **args) -> LLMGatewayResponse:

        if self.recovery_policy is not None:
            return asyncio.run(self.complete_with_recovery(**args))

        messages = args.get("messages")
        system_messages = [m for m in messages if m.role == MessageRole.System]
        history = [
            m for m in messages if m.role in {MessageRole.User, MessageRole.Assistant}
        ]

        anthropic_args = {
            "model": args["model"],
            "system": " ".join([m.content for m in system_messages])
            if system_messages
            else None,
            "messages": adapt_messages_to_anthropic(history),
        }

        controls = _request_controls(args)
        response = self.client.messages.create(
            **anthropic_args,
            # Sampling fields remain wire controls across SDK keyword changes.
            extra_body={
                key: value for key, value in controls.items() if key != "max_tokens"
            },
            max_tokens=controls["max_tokens"],
            # Keep the configured timeout; SDK token-count heuristics reject registry maxima.
            timeout=self.client.timeout,
        )

        object = None
        tool_calls: list[LLMToolCall] = []

        return LLMGatewayResponse(
            content=_joined(response, "text"),
            thinking=_joined(response, "thinking") or None,
            object=object,
            tool_calls=tool_calls,
            usage=response.usage.model_dump() if response.usage is not None else None,
            model=response.model,
            finish_reason=response.stop_reason,
        )

    def get_available_models(self) -> list[str]:
        return sorted([m.id for m in self.client.models.list()])

    def calculate_embeddings(
        self, text: str, model: str = "voyage-3-large"
    ) -> list[float]:
        raise NotImplementedError(
            "The Anthropic API does not support embedding generation."
        )


def _joined(response: Message, kind: str) -> str | None:
    """Join the blocks of one kind. A reply can start with a thinking block."""
    blocks = [block for block in response.content if block.type == kind]
    return "".join(getattr(block, kind) for block in blocks) if blocks else None


def _reasoning_controls(config: CompletionConfig, messages: list[LLMMessage]) -> dict:
    """Translate the effort, and reject what this gateway cannot send to Anthropic."""
    if (
        config.reasoning_profile is not None
        or config.retain_reasoning
        or any(message.thinking is not None for message in messages)
    ):
        raise ValueError(
            "Anthropic gateway does not support reasoning profiles "
            "or native reasoning history"
        )
    if config.reasoning_effort is None:
        return {}
    if config.reasoning_effort == ReasoningEffort.Disabled:
        return {"thinking": {"type": "disabled"}}
    if config.reasoning_effort == ReasoningEffort.Enabled:
        return {"thinking": {"type": "adaptive"}}
    return {"output_config": {"effort": config.reasoning_effort.value}}


def _request_controls(args: dict) -> dict:
    config = args.get("config") or CompletionConfig(
        **{
            field: args[field]
            for field in ("temperature", "max_tokens", "top_p", "top_k")
            if field in args
        }
    )
    controls = {
        field: value
        for field in ("temperature", "max_tokens", "top_p", "top_k")
        if (value := getattr(config, field)) is not None
    }
    if config.max_tokens is None:
        controls["max_tokens"] = max_output_tokens(args["model"])
    return controls | _reasoning_controls(config, args["messages"])
