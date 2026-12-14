import asyncio
import json
import os
from collections.abc import AsyncIterator, Iterable, Iterator
from contextlib import closing
from itertools import islice
from typing import Literal, Optional, get_args

import httpx
import httpx2
import numpy as np
import structlog
from openai import (
    APIConnectionError,
    APIStatusError,
    BadRequestError,
    DefaultHttpxClient,
    OpenAI,
    pydantic_function_tool,
)
from pydantic import BaseModel, ValidationError

from mojentic.llm.completion_config import CompletionConfig, ResponseFormat
from mojentic.llm.completion_errors import InvalidResponseError
from mojentic.llm.gateways import cloud_recovery, openai_responses
from mojentic.llm.gateways.llm_gateway import LLMGateway
from mojentic.llm.gateways.models import LLMGatewayResponse, LLMMessage, LLMToolCall
from mojentic.llm.gateways.ollama import StreamingResponse
from mojentic.llm.gateways.openai_messages_adapter import adapt_messages_to_openai
from mojentic.llm.gateways.openai_model_registry import ModelType, get_model_registry
from mojentic.llm.gateways.openai_responses_stream import (
    complete_lines,
    stream_chunks,
    stream_events,
)
from mojentic.llm.gateways.openai_stream_events import parse_openai_stream
from mojentic.llm.gateways.recovery_capabilities import completion_capabilities
from mojentic.llm.gateways.stream_events import (
    StreamError,
    StreamErrorReason,
    StreamEvent,
)
from mojentic.llm.gateways.tokenizer_gateway import TokenizerGateway
from mojentic.llm.model_context_window import ModelContextWindow
from mojentic.llm.reasoning import openai_effort, validate_openai_chat_reasoning
from mojentic.llm.recovery import Capabilities, RecoveryCall, RecoveryPolicy
from mojentic.llm.recovery_stream import RecoveryStreamEvent
from mojentic.llm.stream_timing import dispatch_stream, observe_stream, timed_stream

logger = structlog.get_logger()

OpenAIApi = Literal["responses", "chat_completions"]
"""The OpenAI completion APIs. Responses is the default; Chat Completions is the legacy API."""


def openai_response_format(response_format: Optional[ResponseFormat]) -> dict | None:
    """
    Translate a configured response format into the OpenAI ``response_format`` request value.

    Parameters
    ----------
    response_format : Optional[ResponseFormat]
        The configured format, or None for the provider default.

    Returns
    -------
    Optional[dict]
        The request value, or None when the request must stay unchanged.
    """
    if response_format is None:
        return None
    if response_format.json_schema is not None:
        return {
            "type": "json_schema",
            "json_schema": {"name": "response", "schema": response_format.json_schema},
        }
    return {"type": response_format.type}


class OpenAIStreamTransport:
    """
    Sends one streaming completion request and yields the raw server-sent-event lines.

    A thin wrapper around the OpenAI client with retries and redirects disabled, so each call is exactly
    one HTTP request. Closing the generator closes the HTTP response, which cancels the
    request.
    """

    def __init__(self, client: OpenAI):
        self._client = client.with_options(max_retries=0)

    def response_lines(self, body: dict) -> Iterator[bytes]:
        """Send ``body`` to Responses and yield each complete response line."""
        return _response_lines(self._client, body)

    def stream_lines(self, body: dict) -> Iterator[str]:
        """Send ``body`` to Chat Completions and yield each response line."""
        response = self._client.post(
            "/chat/completions",
            cast_to=httpx.Response,
            body=body,
            options={"follow_redirects": False},
            stream=True,
        )
        try:
            yield from response.iter_lines()
        finally:
            response.close()


def _response_lines(client: OpenAI, body: dict) -> Iterator[bytes]:
    response = client.post(
        "/responses",
        cast_to=httpx.Response,
        body=body | {"stream": True},
        options={"follow_redirects": False},
        stream=True,
    )
    try:
        yield from complete_lines(response.iter_bytes())
    finally:
        response.close()


class OpenAIGateway(LLMGateway):
    """
    This class is a gateway to the OpenAI LLM service.

    Parameters
    ----------
    api_key : str, optional
        The OpenAI API key to use. If not provided, defaults to the value of the
        OPENAI_API_KEY environment variable.
    base_url : str, optional
        The base URL for the OpenAI API. If not provided, defaults to the value of the
        OPENAI_API_ENDPOINT environment variable, or None if not set.
    stream_transport : OpenAIStreamTransport, optional
        The transport ``complete_stream_events`` uses. Defaults to one over this gateway's client.
    recovery_policy : RecoveryPolicy, optional
        Opt in for ordinary, structured and tool-capable streaming completion.
        Owned HTTP bypasses SDK retries and redirects and has no active read timeout.
    recovery_call : RecoveryCall, optional
        Cancellation for a synchronous operation. Use a fresh call per operation.
    api : OpenAIApi, optional
        ``"responses"`` (the default) or ``"chat_completions"``, the legacy API that
        many OpenAI-compatible servers offer alone. The gateway never selects the API
        from the model name or the base URL.

    Raises
    ------
    ValueError
        ``api`` is not one of the two names.
    """

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        stream_transport: OpenAIStreamTransport | None = None,
        recovery_policy: RecoveryPolicy | None = None,
        recovery_call: RecoveryCall | None = None,
        api: OpenAIApi = "responses",
    ):
        if api not in get_args(OpenAIApi):
            raise ValueError(
                f"unknown OpenAI API {api!r}; use one of {', '.join(get_args(OpenAIApi))}"
            )
        self.completion_api = api
        if api_key is None:
            api_key = os.getenv("OPENAI_API_KEY")
        if base_url is None:
            base_url = os.getenv("OPENAI_API_ENDPOINT")
        self.client = OpenAI(
            api_key=api_key,
            base_url=base_url,
            http_client=DefaultHttpxClient(event_hooks={"request": [dispatch_stream]}),
        )
        self.recovery_policy = (
            RecoveryPolicy.model_validate(recovery_policy)
            if recovery_policy is not None
            else None
        )
        self.recovery_call = recovery_call
        self._embedding_tokenizer: TokenizerGateway | None = None
        self.model_registry = get_model_registry()
        self.stream_transport = stream_transport or OpenAIStreamTransport(self.client)

    _recovery_provider = "openai"

    @property
    def _uses_responses(self) -> bool:
        return self.completion_api == "responses"

    @property
    def _recovery_url(self) -> str:
        path = "/responses" if self._uses_responses else "/chat/completions"
        return str(self.client.base_url).rstrip("/") + path

    def _recovery_headers(self) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self.client.api_key}",
            "Content-Type": "application/json",
            "Accept-Encoding": "identity",
        }
        if self.client.organization:
            headers["OpenAI-Organization"] = self.client.organization
        if self.client.project:
            headers["OpenAI-Project"] = self.client.project
        return headers

    def recovery_capabilities(self) -> Capabilities:
        """Report completion recovery; remote inference termination remains unknown."""
        return completion_capabilities(
            "openai_responses" if self._uses_responses else "openai"
        )

    def _validate_recovery_args(self, args: dict, streaming: bool) -> None:
        model = args["model"]
        if not model or not args.get("messages"):
            raise ValueError("model and messages are required")
        if streaming and args.get("object_model") is not None:
            raise NotImplementedError("structured streaming is unsupported")
        if streaming:
            capabilities = self.model_registry.get_model_capabilities(model)
            if not capabilities.supports_streaming:
                raise NotImplementedError("model does not support streaming")

    @staticmethod
    def _recovery_format(args: dict) -> dict | None:
        object_model = args.get("object_model")
        if object_model is not None:
            schema = pydantic_function_tool(object_model)["function"]["parameters"]
            return {
                "type": "json_schema",
                "json_schema": {
                    "name": object_model.__name__,
                    "strict": True,
                    "schema": schema,
                },
            }
        config = args.get("config")
        return openai_response_format(config.response_format if config else None)

    @staticmethod
    def _validate_structured_tools(tools: list[dict]) -> None:
        for descriptor in tools:
            if descriptor.get("type") != "function":
                raise ValueError("structured parsing requires function tools")
            function = descriptor.get("function")
            if not isinstance(function, dict):
                raise TypeError("invalid function tool")
            if function.get("strict") is not True:
                raise ValueError("structured parsing requires strict function tools")

    def _recovery_body(self, args: dict, streaming: bool) -> bytes:
        if self._uses_responses:
            body = self._responses_body(args, streaming)
            return cloud_recovery.freeze_request(
                body | {"stream": True} if streaming else body
            )
        self._validate_recovery_args(args, streaming)
        config = args.get("config")
        validate_openai_chat_reasoning(config, args["messages"])
        controls = {
            "model": args["model"],
            "tools": args.get("tools"),
            "temperature": config.temperature if config else args.get("temperature"),
            "max_tokens": config.max_tokens if config else args.get("max_tokens"),
            "reasoning_effort": openai_effort(config.reasoning_effort)
            if config
            else None,
            "top_p": config.top_p if config else args.get("top_p"),
        }
        adapted = self._adapt_parameters_for_model(args["model"], controls)
        self._validate_model_parameters(args["model"], adapted)
        payload = {
            "model": args["model"],
            "messages": adapt_messages_to_openai(args["messages"]),
        }
        payload |= {
            key: adapted[key]
            for key in (
                "temperature",
                "max_tokens",
                "max_completion_tokens",
                "top_p",
                "reasoning_effort",
            )
            if key in adapted and adapted[key] is not None
        }
        if (response_format := self._recovery_format(args)) is not None:
            payload["response_format"] = response_format
        if adapted.get("tools") is not None:
            payload["tools"] = [tool.descriptor for tool in adapted["tools"]]
        if args.get("object_model") is not None:
            self._validate_structured_tools(payload.get("tools", []))
        if streaming:
            payload |= {"stream": True, "stream_options": {"include_usage": True}}
        return cloud_recovery.freeze_request(payload)

    @staticmethod
    def _responses_body(args: dict, streaming: bool = False) -> dict:
        model, messages = args.get("model"), args.get("messages")
        if not model:
            raise ValueError("'model' parameter is required")
        if not messages:
            raise ValueError("'messages' parameter is required")
        if streaming and args.get("object_model") is not None:
            raise NotImplementedError(
                "Streaming with structured output (object_model) is not supported"
            )
        config = args.get("config") or CompletionConfig(
            temperature=args.get("temperature"),
            max_tokens=args.get("max_tokens"),
            top_p=args.get("top_p"),
        )
        return openai_responses.request_body(
            model, messages, config, args.get("tools"), args.get("object_model")
        )

    @staticmethod
    def _decode_response(response: object, args: dict) -> LLMGatewayResponse:
        object_model = args.get("object_model")
        result = (
            openai_responses.parse_response(response, args["model"])
            if object_model is None
            else openai_responses.parse_structured_response(
                response, args["model"], object_model
            )
        )
        openai_responses.warn_removed_reasoning(result)
        return result

    def _decode_recovery(self, frame: object, args: dict) -> LLMGatewayResponse:
        if self._uses_responses:
            return self._decode_response(frame, args)
        return self._decode_chat_recovery(frame, args.get("object_model"))

    @staticmethod
    def _decode_chat_recovery(
        frame: object, object_model: type[BaseModel] | None
    ) -> LLMGatewayResponse:
        from mojentic.llm.gateways.omlx_recovery import decode_completion

        if object_model is not None and isinstance(frame, dict):
            choices = frame.get("choices")
            choice = choices[0] if isinstance(choices, list) and choices else {}
            if isinstance(choice, dict) and choice.get("finish_reason") in {
                "length",
                "content_filter",
            }:
                if choice.get("finish_reason") == "length":
                    from mojentic.llm.recovery import LengthTerminationError

                    raise LengthTerminationError("completion length limit reached")
                raise ValueError("structured completion did not finish safely")
        result = decode_completion(frame)
        if object_model is not None and not (
            result.content is None
            and result.tool_calls
            and result.finish_reason == "tool_calls"
        ):
            result.object = object_model.model_validate_json(result.content)
        return result

    async def complete_with_recovery(
        self, call: RecoveryCall | None = None, **args
    ) -> LLMGatewayResponse:
        """Recover an ordinary or structured turn with private typed failure evidence.

        Parameters
        ----------
        call : RecoveryCall, optional
            Cancellation for this operation, overriding the gateway call.
        **args
            Model, messages, tools, schema and controls accepted by ``complete``.

        Returns
        -------
        LLMGatewayResponse
            Provider response with a recovery report; tools are returned for the broker.

        Raises
        ------
        RecoveryError
            Completion failed, recovery was refused, or cancellation was requested.
        ValueError
            No recovery policy is configured.
        """
        return await cloud_recovery.complete(self, call, args)

    async def complete_stream_with_recovery(
        self, call: RecoveryCall | None = None, **args
    ) -> AsyncIterator[RecoveryStreamEvent]:
        """Recover before semantic observation; closing cancels owned HTTP resources.

        Parameters
        ----------
        call : RecoveryCall, optional
            Cancellation for this operation, overriding the gateway call.
        **args
            Model, messages, tools and controls accepted by ``complete_stream``.
            Structured streaming is unsupported and produces a failed terminal event.

        Yields
        ------
        RecoveryStreamEvent
            Progress and provider telemetry followed by one completed or failed outcome.
            Private semantic fields require explicit inspection for serialization.

        Raises
        ------
        ValueError
            No recovery policy is configured.
        """
        events = cloud_recovery.stream(self, call, args)
        try:
            async for event in events:
                yield event
        finally:
            await events.aclose()

    def _is_reasoning_model(self, model: str) -> bool:
        """
        Determine if a model is a reasoning model that requires max_completion_tokens.

        Parameters
        ----------
        model : str
            The model name to classify.

        Returns
        -------
        bool
            True if the model is a reasoning model, False if it's a chat model.
        """
        return self.model_registry.is_reasoning_model(model)

    def _adapt_parameters_for_model(self, model: str, args: dict) -> dict:
        """
        Adapt parameters based on the model type and capabilities.

        Parameters
        ----------
        model : str
            The model name.
        args : dict
            The original arguments.

        Returns
        -------
        dict
            The adapted arguments with correct parameter names for the model type.
        """
        adapted_args = {
            key: value
            for key, value in args.items()
            if value is not None or key not in {"temperature", "max_tokens", "top_p"}
        }
        capabilities = self.model_registry.get_model_capabilities(model)

        logger.debug(
            "Adapting parameters for model",
            model=model,
            model_type=capabilities.model_type.value,
            supports_tools=capabilities.supports_tools,
            supports_streaming=capabilities.supports_streaming,
        )

        # Handle token limit parameter conversion
        if "max_tokens" in adapted_args:
            token_param = capabilities.get_token_limit_param()
            if token_param != "max_tokens":
                # Convert max_tokens to max_completion_tokens for reasoning models
                adapted_args[token_param] = adapted_args.pop("max_tokens")
                logger.info(
                    "Converted token limit parameter for model",
                    model=model,
                    from_param="max_tokens",
                    to_param=token_param,
                    value=adapted_args[token_param],
                )

        # Validate tool usage for models that don't support tools
        if (
            "tools" in adapted_args
            and adapted_args["tools"]
            and not capabilities.supports_tools
        ):
            logger.warning(
                "Model does not support tools, removing tool configuration",
                model=model,
                num_tools=len(adapted_args["tools"]),
            )
            adapted_args["tools"] = None  # Set to None instead of removing the key

        # Handle temperature restrictions for specific models
        if "temperature" in adapted_args:
            temperature = adapted_args["temperature"]

            # Check if model supports temperature parameter at all
            if capabilities.supported_temperatures == []:
                # Model doesn't support temperature parameter at all - remove it
                logger.warning(
                    "Model does not support temperature parameter at all",
                    model=model,
                    requested_temperature=temperature,
                )
                adapted_args.pop("temperature", None)
            elif not capabilities.supports_temperature(temperature):
                # Model supports temperature but not this specific value - use default
                default_temp = capabilities.supported_temperatures[0]
                logger.warning(
                    "Model does not support requested temperature, using default",
                    model=model,
                    requested_temperature=temperature,
                    default_temperature=default_temp,
                    supported_temperatures=capabilities.supported_temperatures,
                )
                adapted_args["temperature"] = default_temp

        return adapted_args

    def _validate_model_parameters(self, model: str, args: dict) -> None:
        """
        Validate that the parameters are compatible with the model.

        Parameters
        ----------
        model : str
            The model name.
        args : dict
            The arguments to validate.
        """
        capabilities = self.model_registry.get_model_capabilities(model)

        # Warning for tools on reasoning models that don't support them
        if (
            capabilities.model_type == ModelType.REASONING
            and not capabilities.supports_tools
            and "tools" in args
            and args["tools"]
        ):
            logger.warning(
                "Reasoning model may not support tools",
                model=model,
                num_tools=len(args["tools"]),
            )

        # Validate token limits (check both possible parameter names)
        token_value = args.get("max_tokens") or args.get("max_completion_tokens")
        if (
            token_value
            and capabilities.max_output_tokens
            and token_value > capabilities.max_output_tokens
        ):
            logger.warning(
                "Requested token limit exceeds model maximum",
                model=model,
                requested=token_value,
                max_allowed=capabilities.max_output_tokens,
            )

    def get_model_context_window(self, model: str) -> ModelContextWindow | None:
        """Return exact registry metadata without a network request or pattern fallback."""
        if model not in self.model_registry.get_registered_models():
            return None
        value = self.model_registry.get_model_capabilities(model).max_context_tokens
        return (
            ModelContextWindow(max_context_tokens=value, field="registry")
            if value is not None
            else None
        )

    def complete(self, **kwargs) -> LLMGatewayResponse:
        """
        Complete the LLM request by delegating to the OpenAI service.

        Keyword Arguments
        ----------------
        model : str
            The name of the model to use.
        messages : List[LLMMessage]
            A list of messages to send to the LLM.
        object_model : Optional[Type[BaseModel]]
            The model to use for validating the response.
        tools : Optional[List[LLMTool]]
            A list of tools to use with the LLM. If a tool call is requested, the tool will be called and the output
            will be included in the response.
        temperature : float, optional
            The temperature to use for the response. Unspecified by default.
        num_ctx : int, optional
            The number of context tokens to use. Unspecified by default.
        max_tokens : int, optional
            The maximum number of tokens to generate. Unspecified by default.

        Returns
        -------
        LLMGatewayResponse
            The response from the OpenAI service.
        """
        if not self._uses_responses:
            validate_openai_chat_reasoning(kwargs.get("config"), kwargs.get("messages"))
        if self.recovery_policy is not None:
            return asyncio.run(self.complete_with_recovery(**kwargs))
        if self._uses_responses:
            return self._complete_response(kwargs)
        # Extract parameters from kwargs with defaults
        model = kwargs.get("model")
        messages = kwargs.get("messages")
        object_model = kwargs.get("object_model", None)
        tools = kwargs.get("tools", None)
        config = kwargs.get("config", None)

        # Use config if provided, otherwise use individual kwargs
        if config:
            temperature = config.temperature
            num_ctx = config.num_ctx
            max_tokens = config.max_tokens
            reasoning_effort = openai_effort(config.reasoning_effort)
        else:
            temperature = kwargs.get("temperature")
            num_ctx = kwargs.get("num_ctx")
            max_tokens = kwargs.get("max_tokens")
            reasoning_effort = None

        if not model:
            raise ValueError("'model' parameter is required")
        if not messages:
            raise ValueError("'messages' parameter is required")

        # Convert parameters to dict for processing
        args = {
            "model": model,
            "messages": messages,
            "object_model": object_model,
            "tools": tools,
            "temperature": temperature,
            "num_ctx": num_ctx,
            "max_tokens": max_tokens,
            "reasoning_effort": reasoning_effort,
        }

        # Adapt parameters based on model type
        try:
            adapted_args = self._adapt_parameters_for_model(model, args)
        except ValidationError as e:
            logger.error(
                "Failed to adapt parameters for model", model=model, error=str(e)
            )
            raise

        # Validate parameters after adaptation
        self._validate_model_parameters(model, adapted_args)

        openai_args = {
            "model": adapted_args["model"],
            "messages": adapt_messages_to_openai(adapted_args["messages"]),
        }

        if config is not None and config.top_p is not None:
            openai_args["top_p"] = config.top_p

        # Add temperature if specified
        if "temperature" in adapted_args:
            openai_args["temperature"] = adapted_args["temperature"]

        completion = self.client.chat.completions.create

        if adapted_args["object_model"] is not None:
            completion = self.client.beta.chat.completions.parse
            openai_args["response_format"] = adapted_args["object_model"]
        elif (
            response_format := openai_response_format(
                config.response_format if config else None
            )
        ) is not None:
            openai_args["response_format"] = response_format

        if adapted_args.get("tools") is not None:
            openai_args["tools"] = [t.descriptor for t in adapted_args["tools"]]

        # Handle both max_tokens (for chat models) and max_completion_tokens (for reasoning models)
        if "max_tokens" in adapted_args:
            openai_args["max_tokens"] = adapted_args["max_tokens"]
        elif "max_completion_tokens" in adapted_args:
            openai_args["max_completion_tokens"] = adapted_args["max_completion_tokens"]

        # Add reasoning_effort if present in adapted args
        if (
            "reasoning_effort" in adapted_args
            and adapted_args["reasoning_effort"] is not None
        ):
            openai_args["reasoning_effort"] = adapted_args["reasoning_effort"]

        logger.debug(
            "Making OpenAI API call",
            model=openai_args["model"],
            has_tools="tools" in openai_args,
            has_object_model="response_format" in openai_args,
            has_reasoning_effort="reasoning_effort" in openai_args,
            token_param="max_completion_tokens"
            if "max_completion_tokens" in openai_args
            else "max_tokens",
        )

        try:
            response = completion(**openai_args)
        except BadRequestError as e:
            # Enhanced error handling for parameter issues
            if "max_tokens" in str(e) and "max_completion_tokens" in str(e):
                logger.error(
                    "Parameter error detected - model may require different token parameter",
                    model=model,
                    error=str(e),
                    suggestion="This model may be a reasoning model requiring max_completion_tokens",
                )
            raise
        except ValidationError as e:
            logger.error("OpenAI API call failed", model=model, error=str(e))
            raise

        object = None
        tool_calls: list[LLMToolCall] = []

        if adapted_args.get("object_model") is not None:
            try:
                response_content = response.choices[0].message.content
                if response_content is not None:
                    object = adapted_args["object_model"].model_validate_json(
                        response_content
                    )
                else:
                    logger.error(
                        "No response content available for object validation",
                        object_model=adapted_args["object_model"],
                    )
            except ValidationError as e:
                response_content = (
                    response.choices[0].message.content
                    if response.choices
                    else "No response content"
                )
                logger.error(
                    "Failed to validate model",
                    error=str(e),
                    response=response_content,
                    object_model=adapted_args["object_model"],
                )

        if response.choices[0].message.tool_calls is not None:
            for t in response.choices[0].message.tool_calls:
                arguments = json.loads(t.function.arguments)
                tool_call = LLMToolCall(
                    id=t.id, name=t.function.name, arguments=arguments
                )
                tool_calls.append(tool_call)

        return LLMGatewayResponse(
            content=response.choices[0].message.content,
            object=object,
            tool_calls=tool_calls,
            usage=response.usage.model_dump() if response.usage is not None else None,
            model=response.model,
            finish_reason=response.choices[0].finish_reason,
        )

    def _complete_response(self, args: dict) -> LLMGatewayResponse:
        body = self._responses_body(args)
        response = self.client.post("/responses", cast_to=httpx.Response, body=body)
        try:
            frame = json.loads(response.content)
        except ValueError:
            raise InvalidResponseError("the response is not JSON") from None
        return self._decode_response(frame, args)

    @timed_stream
    def complete_stream(self, **kwargs) -> Iterator[StreamingResponse]:
        """
        Stream the LLM response from OpenAI service.

        OpenAI streams tool call arguments incrementally, so we need to accumulate them
        and yield complete tool calls only when the stream finishes.

        Keyword Arguments
        ----------------
        model : str
            The name of the model to use.
        messages : List[LLMMessage]
            A list of messages to send to the LLM.
        tools : Optional[List[LLMTool]]
            A list of tools to use with the LLM. Tool calls will be accumulated and yielded when complete.
        temperature : float, optional
            The temperature to use for the response. Unspecified by default.
        num_ctx : int, optional
            The number of context tokens to use. Unspecified by default.
        max_tokens : int, optional
            The maximum number of tokens to generate. Unspecified by default.

        Returns
        -------
        Iterator[StreamingResponse]
            An iterator of StreamingResponse objects containing response chunks.
        """
        if not self._uses_responses:
            validate_openai_chat_reasoning(kwargs.get("config"), kwargs.get("messages"))
        if self.recovery_policy is not None:
            yield from cloud_recovery.legacy_chunks(self, kwargs)
            return
        if self._uses_responses:
            lines = _response_lines(self.client, self._responses_body(kwargs, True))
            with closing(lines):
                yield from stream_chunks(lines, kwargs["model"])
            return
        # Extract parameters from kwargs with defaults
        model = kwargs.get("model")
        messages = kwargs.get("messages")
        object_model = kwargs.get("object_model", None)
        tools = kwargs.get("tools", None)
        config = kwargs.get("config", None)

        # Use config if provided, otherwise use individual kwargs
        if config:
            temperature = config.temperature
            num_ctx = config.num_ctx
            max_tokens = config.max_tokens
            reasoning_effort = openai_effort(config.reasoning_effort)
        else:
            temperature = kwargs.get("temperature")
            num_ctx = kwargs.get("num_ctx")
            max_tokens = kwargs.get("max_tokens")
            reasoning_effort = None

        if not model:
            raise ValueError("'model' parameter is required")
        if not messages:
            raise ValueError("'messages' parameter is required")

        # Convert parameters to dict for processing
        args = {
            "model": model,
            "messages": messages,
            "object_model": object_model,
            "tools": tools,
            "temperature": temperature,
            "num_ctx": num_ctx,
            "max_tokens": max_tokens,
            "reasoning_effort": reasoning_effort,
        }

        # Adapt parameters based on model type
        try:
            adapted_args = self._adapt_parameters_for_model(model, args)
        except ValidationError as e:
            logger.error(
                "Failed to adapt parameters for model", model=model, error=str(e)
            )
            raise

        # Validate parameters after adaptation
        self._validate_model_parameters(model, adapted_args)

        # Check if model supports streaming
        capabilities = self.model_registry.get_model_capabilities(model)
        if not capabilities.supports_streaming:
            raise NotImplementedError(f"Model {model} does not support streaming")

        # Structured output doesn't work with streaming
        if adapted_args["object_model"] is not None:
            raise NotImplementedError(
                "Streaming with structured output (object_model) is not supported"
            )

        openai_args = self._stream_body(adapted_args, config)

        logger.debug(
            "Making OpenAI streaming API call",
            model=openai_args["model"],
            has_tools="tools" in openai_args,
            has_reasoning_effort="reasoning_effort" in openai_args,
            token_param="max_completion_tokens"
            if "max_completion_tokens" in openai_args
            else "max_tokens",
        )

        try:
            stream = self.client.chat.completions.create(**openai_args)
        except BadRequestError as e:
            if "max_tokens" in str(e) and "max_completion_tokens" in str(e):
                logger.error(
                    "Parameter error detected - model may require different token parameter",
                    model=model,
                    error=str(e),
                    suggestion="This model may be a reasoning model requiring max_completion_tokens",
                )
            raise
        except ValidationError as e:
            logger.error("OpenAI streaming API call failed", model=model, error=str(e))
            raise

        # Accumulate tool calls as they stream in
        # OpenAI streams tool arguments incrementally, indexed by tool call index
        tool_calls_accumulator: dict[int, dict] = {}

        for chunk in stream:
            observe_stream(chunk.model_dump(exclude_none=True))
            if not chunk.choices:
                continue

            delta = chunk.choices[0].delta
            finish_reason = chunk.choices[0].finish_reason

            # Yield content chunks as they arrive
            if delta.content:
                yield StreamingResponse(content=delta.content)

            # Accumulate tool call chunks
            if delta.tool_calls:
                for tool_call_delta in delta.tool_calls:
                    index = tool_call_delta.index

                    # Initialize accumulator for this tool call if needed
                    if index not in tool_calls_accumulator:
                        tool_calls_accumulator[index] = {
                            "id": None,
                            "name": None,
                            "arguments": "",
                        }

                    # First chunk has id and name
                    if tool_call_delta.id:
                        tool_calls_accumulator[index]["id"] = tool_call_delta.id

                    if tool_call_delta.function.name:
                        tool_calls_accumulator[index]["name"] = (
                            tool_call_delta.function.name
                        )

                    # All chunks may have argument fragments
                    if tool_call_delta.function.arguments:
                        tool_calls_accumulator[index]["arguments"] += (
                            tool_call_delta.function.arguments
                        )

            # When stream is complete, yield accumulated tool calls
            if finish_reason == "tool_calls" and tool_calls_accumulator:
                # Parse and yield complete tool calls
                complete_tool_calls = []
                for index in sorted(tool_calls_accumulator.keys()):
                    tc = tool_calls_accumulator[index]
                    try:
                        # Parse the accumulated JSON arguments
                        arguments = json.loads(tc["arguments"])

                        tool_call = LLMToolCall(
                            id=tc["id"], name=tc["name"], arguments=arguments
                        )
                        complete_tool_calls.append(tool_call)
                    except json.JSONDecodeError as e:
                        logger.error(
                            "Failed to parse tool call arguments",
                            tool_name=tc["name"],
                            arguments=tc["arguments"],
                            error=str(e),
                        )

                if complete_tool_calls:
                    # Convert to the format expected by ollama's tool calls for compatibility
                    # We need to create mock objects that match ollama's structure
                    from types import SimpleNamespace

                    ollama_format_calls = []
                    for tc in complete_tool_calls:
                        ollama_format_calls.append(
                            SimpleNamespace(
                                id=tc.id,  # Include ID for proper OpenAI message formatting
                                function=SimpleNamespace(
                                    name=tc.name, arguments=tc.arguments
                                ),
                            )
                        )
                    yield StreamingResponse(tool_calls=ollama_format_calls)

    def _stream_body(self, adapted_args: dict, config) -> dict:
        """Build the chat completions body shared by both streaming APIs."""
        openai_args = {
            "model": adapted_args["model"],
            "messages": adapt_messages_to_openai(adapted_args["messages"]),
            "stream": True,
        }

        response_format = openai_response_format(
            config.response_format if config else None
        )
        if response_format is not None:
            openai_args["response_format"] = response_format

        if config is not None and config.top_p is not None:
            openai_args["top_p"] = config.top_p

        # Add temperature if specified
        if "temperature" in adapted_args:
            openai_args["temperature"] = adapted_args["temperature"]

        if adapted_args.get("tools") is not None:
            openai_args["tools"] = [t.descriptor for t in adapted_args["tools"]]

        # Handle both max_tokens (for chat models) and max_completion_tokens (for reasoning models)
        if "max_tokens" in adapted_args:
            openai_args["max_tokens"] = adapted_args["max_tokens"]
        elif "max_completion_tokens" in adapted_args:
            openai_args["max_completion_tokens"] = adapted_args["max_completion_tokens"]

        # Add reasoning_effort if present in adapted args
        if (
            "reasoning_effort" in adapted_args
            and adapted_args["reasoning_effort"] is not None
        ):
            openai_args["reasoning_effort"] = adapted_args["reasoning_effort"]
        return openai_args

    @timed_stream
    def complete_stream_events(
        self, model: str, messages: list[LLMMessage], config: CompletionConfig
    ) -> Iterator[StreamEvent]:
        """
        Stream one turn as events, with terminal completion evidence.

        Sends one streaming request with no tools and no retries. On Responses, the turn
        completes only with a ``response.completed`` event whose reply finished normally.
        On Chat Completions, it completes only when the provider reports
        ``finish_reason: "stop"`` and then sends ``data: [DONE]``.
        Closing the generator closes the HTTP request.

        Parameters
        ----------
        model : str
            The name of the model to use.
        messages : List[LLMMessage]
            The messages to send.
        config : CompletionConfig
            Configuration for the request.

        Yields
        ------
        StreamEvent
            Content events followed by exactly one terminal event.
        """
        if self._uses_responses:
            body = openai_responses.request_body(model, messages, config)
            lines = self.stream_transport.response_lines(body)
            events = stream_events(lines, model)
        else:
            if not self.model_registry.get_model_capabilities(model).supports_streaming:
                yield StreamError(
                    reason=StreamErrorReason.STREAM_EVENTS_UNSUPPORTED,
                    detail=f"Model {model} does not support streaming",
                )
                return
            body = self._stream_body(
                self._adapted_stream_args(model, messages, config), config
            )
            body["stream_options"] = {"include_usage": True}
            lines = self.stream_transport.stream_lines(body)
            events = parse_openai_stream(lines)
        try:
            with closing(lines):
                yield from events
        except APIStatusError as e:
            yield StreamError(
                reason=StreamErrorReason.PROVIDER_ERROR,
                detail={"status_code": e.status_code, "error": e.body},
            )
        except (APIConnectionError, httpx.HTTPError, httpx2.HTTPError) as e:
            yield StreamError(reason=StreamErrorReason.REQUEST_FAILED, detail=str(e))

    def _adapted_stream_args(
        self, model: str, messages: list[LLMMessage], config: CompletionConfig
    ) -> dict:
        validate_openai_chat_reasoning(config, messages)
        args = {
            "model": model,
            "messages": messages,
            "object_model": None,
            "tools": None,
            "temperature": config.temperature,
            "num_ctx": config.num_ctx,
            "max_tokens": config.max_tokens,
            "reasoning_effort": openai_effort(config.reasoning_effort),
        }
        adapted_args = self._adapt_parameters_for_model(model, args)
        self._validate_model_parameters(model, adapted_args)
        return adapted_args

    def get_available_models(self) -> list[str]:
        """
        Get the list of available OpenAI models, sorted alphabetically.

        Returns
        -------
        list[str]
            The list of available models, sorted alphabetically.
        """
        return sorted([m.id for m in self.client.models.list()])

    def calculate_embeddings(
        self, text: str, model: str = "text-embedding-3-large"
    ) -> list[float]:
        """
        Calculate embeddings for the given text using the specified OpenAI model.

        Parameters
        ----------
        text : str
            The text to calculate embeddings for.
        model : str, optional
            The name of the OpenAI embeddings model to use. Defaults to "text-embedding-3-large".

        Returns
        -------
        list
            The mean of the part embeddings, weighted by each part's token count and normalized to length 1.
        """
        logger.debug("calculate_embeddings", text=text, model=model)

        chunks = list(self._chunked_tokens(text, 8191))
        embeddings = [
            self.client.embeddings.create(model=model, input=chunk).data[0].embedding
            for chunk in chunks
        ]
        lengths = [len(chunk) for chunk in chunks]

        average = np.average(embeddings, axis=0, weights=lengths)
        average = average / np.linalg.norm(average)
        average = average.tolist()

        return average

    def _batched(self, iterable: Iterable, n: int):
        """Batch data into tuples of length n. The last batch may be shorter."""
        # batched('ABCDEFG', 3) --> ABC DEF G
        if n < 1:
            raise ValueError("n must be at least one")
        it = iter(iterable)
        while batch := tuple(islice(it, n)):
            yield batch

    def _chunked_tokens(self, text, chunk_length):
        tokenizer = self._embedding_tokenizer or TokenizerGateway()
        tokens = tokenizer.encode(text)
        chunks_iterator = self._batched(tokens, chunk_length)
        yield from chunks_iterator
