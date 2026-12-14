# OpenAI

OpenAI has two APIs for completions. `OpenAIGateway` can use each of them.

| `api` | Endpoint | Use it for |
| ----- | -------- | ---------- |
| `"responses"` | `/responses` | OpenAI. This is the default. |
| `"chat_completions"` | `/chat/completions` | Another server that has only Chat Completions. This is the legacy API. |

OpenAI's newer reasoning models accept function tools only on the Responses API.

## Select the API

```python
from mojentic.llm import LLMBroker
from mojentic.llm.gateways import OpenAIGateway

openai = LLMBroker("gpt-6.2-sol", gateway=OpenAIGateway())

compatible = LLMBroker(
    "my-model",
    gateway=OpenAIGateway(
        api_key="key",
        base_url="https://my-server.example/v1",
        api="chat_completions",
    ),
)
```

Select `"chat_completions"` when `base_url` or `OPENAI_API_ENDPOINT` points to an
OpenAI-compatible server without `/responses`. The base URL does not change the API,
and neither does the model name. A request that fails is never sent to the other API.
For oMLX, use [`OMLXGateway`](broker.md#using-omlxgateway).

Both APIs use the same credentials, endpoint variables and timeouts. Embeddings, model
lists and context windows do not depend on the API.

## What each API receives

| Configuration | Responses | Chat Completions |
| ------------- | --------- | ---------------- |
| `max_tokens` | `max_output_tokens`, which includes reasoning tokens | `max_tokens`, or `max_completion_tokens` for a registered reasoning model |
| `temperature`, `top_p` | sent | sent. A registered model with a fixed temperature gets that value |
| `reasoning_effort` | `reasoning.effort` | `reasoning_effort` |
| `retain_reasoning` | accepted | rejected before the request |
| `response_format` | `text.format` | `response_format` |
| `top_k`, `num_ctx` | not sent | not sent |

On Responses, the gateway sends each control for every model, and does not use the
[model registry](openai_gateway_enhanced_infrastructure.md). A model can reject a
control. For example, `gpt-6.2-sol` rejects `temperature`. The provider's HTTP 400 is
then the error.

See [reasoning effort](reasoning_effort.md) for the value that each effort sends.

Requests to Responses always set `store: false`. Mojentic sends `strict: false` for
each tool that does not set `strict`, and for each response schema. The API changes or
rejects ordinary schemas when `strict` is absent.

## Reasoning between requests

A Responses answer contains the model's reasoning in encrypted form. The model can use
it in the next request only if that request repeats the answer's items, unchanged and
in order. If an item is missing, the API continues without the reasoning, and usually
does not report it.

Mojentic keeps the items in the `native_items` field of `LLMGatewayResponse` and
`LLMMessage`:

- `LLMBroker` always sends them back inside a tool loop. There is no setting.
- `ChatSession` keeps them across user turns with `retain_reasoning=True`. See
  [chat sessions](chat_sessions.md#openai-reasoning-across-turns).
- Every other gateway ignores them, and uses `content` and `tool_calls`. So does the
  Chat Completions API.

If you keep the history yourself, copy the field to the assistant message:

```python
response = broker.generate_response(messages, tools=tools)

assistant = LLMMessage(
    role=MessageRole.Assistant,
    content=response.content,
    tool_calls=response.tool_calls,
    native_items=response.native_items,
)
```

`generate_response` sends one request and runs no tools. To run the tool loop and get the
whole last response, use `broker.generate_turn(messages, tools=tools)`.

Native items take the place of `content` and `tool_calls` in the request. **If you edit
an assistant message, set its `native_items` to `None`.** Otherwise the API receives the
original text.

Reasoning is tied to everything before it. If you remove or change an earlier message,
or change the system prompt, the API discards the reasoning that follows. It also
discards reasoning from another model. The answer is still successful. When the API
reports the loss, the response metadata has the reasons under `input_transformations`,
and the gateway logs a warning.

A `reasoning` item that has no `encrypted_content` raises `ValueError` before the
request.

The items are private. The default text form of a message or a response, the logs, the
traces and the errors show none of their content. `model_dump()` includes them, so that
you can store a conversation. The opt-in `wire_observer` records complete requests and
responses, so it also contains them.

## Finish reasons

The Responses API has no finish reason. The gateway derives one:

| Response | `finish_reason` |
| -------- | --------------- |
| completed | `"stop"` |
| completed, with a function call | `"tool_calls"` |
| completed, with a refusal | `"refusal"`. The text is in the metadata under `refusal` |
| incomplete, output limit reached | `"length"` |
| incomplete, any other reason | that reason |

Tool calls are present only with `"tool_calls"`, so a truncated call never runs.

`metadata` also holds the response's `id` and `status` and, for an incomplete response,
`incomplete_details`. `usage` is the provider's own object, with `input_tokens` and
`output_tokens`.

## Errors

These errors are in `mojentic.llm`. All of them are `ValueError`s.

| Error | Cause |
| ----- | ----- |
| `IncompleteCompletionError` | The reply was refused or cut off. It has `finish_reason` and `evidence` |
| `LengthTerminationError` | The output limit was reached. It is an `IncompleteCompletionError` |
| `ProviderResponseError` | OpenAI reported that the response failed. It has `code` |
| `InvalidResponseError` | The reply does not have the documented form |
| `IncompleteStreamError` | The stream ended before its terminal event |

`LLMBroker.generate`, `generate_object` and `generate_stream` raise
`IncompleteCompletionError` for an unfinished reply. `generate_stream` raises it after
the text that arrived. `generate_response` and the gateway's `complete` return an
unfinished text reply with its `finish_reason`.

An HTTP error is the OpenAI SDK's own error, such as `BadRequestError`. With a
[recovery policy](transient_recovery.md), a failed request is a `RecoveryError`, and
`inspect_cause()` returns the original error. `generate` still raises
`IncompleteCompletionError` directly, because the request itself succeeded.

## Example

`src/_examples/openai_responses_tools.py` runs a tool call in two rounds, with an
ordinary call and with a stream. It uses tokens on your account.

```bash
uv run python src/_examples/openai_responses_tools.py gpt-6.2-sol
```
