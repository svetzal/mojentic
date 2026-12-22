# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [4.0.1] - 2026-12-22

### Security

- `FilesystemGateway.read`, `write`, `find_lines_matching` and `edit_file_with_diff` refuse a
  file name that leaves the sandbox. Before, they checked only the directory. A file name with
  a folder that stays in the sandbox works as before.
- `FilesystemGateway` and the file tools refuse a path whose links lead outside the sandbox,
  also for new files and folders. Links that stay inside work.
- `find_files_by_glob` refuses a pattern that leads outside the sandbox, and a pattern with
  `..` after a wildcard. Other patterns keep their meaning. Its work no longer grows with
  repeated `**` or with links that form a cycle.
- `list_all_files`, `find_files_by_glob` and `find_files_containing` skip links that lead
  outside, lead nowhere or form a cycle. They follow links to directories in the sandbox and
  visit each directory once. `find_files_containing` reads regular files only.
- `find_files_containing` and `find_lines_matching` have a time limit for their regular
  expression. A search that passes it raises `TimeoutError`, which the tools return as an
  error. The default is 1 second. Set the new `match_timeout` argument of
  `FilesystemGateway` to change it. The matching runs in a helper process with the standard
  `re` module, so the pattern syntax is the same. It needs `sys.executable` to be a Python
  interpreter. A frozen application can pass its own `start_pattern_engine`.

## [4.0.0] - 2026-12-14

### Breaking changes and migration

1. **`OpenAIGateway` uses the OpenAI Responses API** (`/responses`). OpenAI's newer
   reasoning models accept function tools only there. **If `base_url` or
   `OPENAI_API_ENDPOINT` points to another OpenAI-compatible server, create the gateway
   with `OpenAIGateway(api="chat_completions")`.** That setting sends the same requests
   as 3.x, except for the reasoning changes below. The endpoint and the model name never
   select the API. For OpenAI itself, on the Responses API:
   - `usage` has `input_tokens` and `output_tokens` in place of `prompt_tokens` and
     `completion_tokens`.
   - `temperature`, `top_p` and `max_tokens` (as `max_output_tokens`) are sent for every
     model. Some models reject `temperature`, and the HTTP 400 is the error. Remove the
     setting for those models.
   - Each request sets `store: false`.
   - `LLMBroker.generate`, `generate_stream` and `generate_object`, and `ChatSession`,
     raise `IncompleteCompletionError` for a truncated or refused reply. `generate` and
     `generate_stream` returned the partial text before.
2. **Reasoning effort is sent as you set it, on both OpenAI APIs.** `Disabled` sends
   `none`, and `XHigh` sends `xhigh`. Both raised `ValueError` before. `Low`, `Medium` and
   `High` are sent for every model. 3.x dropped them with a warning for a model that it
   did not know as a reasoning model. Remove the setting for a model that does not support
   it. `Enabled` still raises `ValueError`.
3. **The OpenAI model registry does not guess from a model's name.**
   `OpenAIModelRegistry.register_pattern` is removed. On Chat Completions, an unregistered
   model gets `max_tokens`, also when its name contains `o1`, `o3`, `o4` or `gpt-5`. Use
   `register_model` for such a model.
4. **`AnthropicGateway` sends the reasoning effort.** `Disabled` and `Enabled` are sent as
   `thinking`, and the levels as `output_config.effort`, for every model. 3.x dropped them
   with a warning. Remove the setting for a model that does not support it.
   `retain_reasoning`, a reasoning profile and messages that carry `thinking` raise
   `ValueError` before the request.

### Added

- `OpenAIGateway(api=...)`, with the values `"responses"` (the default) and
  `"chat_completions"`.
- `native_items` on `LLMMessage` and `LLMGatewayResponse` (`NativeItems`): the provider's
  own record of an assistant turn, with its encrypted reasoning. The broker always sends
  it back inside a tool loop, because without it the model loses its reasoning and the API
  does not report that. If you edit an assistant message, set its `native_items` to `None`.
- `ChatSession` accepts `retain_reasoning=True` with the Responses API, and then keeps the
  native items of the whole turn for later user turns.
- `LLMBroker.generate_turn`, which runs the tool loop as `generate` does and returns the
  whole last `LLMGatewayResponse`.
- `IncompleteCompletionError`, `ProviderResponseError`, `InvalidResponseError` and
  `IncompleteStreamError` in `mojentic.llm`. `LengthTerminationError` is now an
  `IncompleteCompletionError`.
- Response metadata reports reasoning that the API did not use, under
  `input_transformations`, and the gateway logs a warning. Retained reasoning without
  `encrypted_content` raises `ValueError` before the request.
- Trace events for LLM calls and responses record the OpenAI API in `metadata`, under
  `api`. `LLMCallTracerEvent` has a new `metadata` field.
- Recovery capabilities for the Responses API.
- Anthropic thinking text in `LLMGatewayResponse.thinking`.
- An [OpenAI guide](docs/openai.md), and the live example
  `src/_examples/openai_responses_tools.py`.

### Fixed

- A connection that drops in `OpenAIGateway.complete_stream_events` is a `StreamError`
  again. The current OpenAI SDK raises `httpx2` errors, which the gateway did not catch.
  `httpx2` is now a direct dependency.
- A traced broker accepts a tool call reply that has no text, and a streamed tool call in
  the provider's own form. Both raised a `ValidationError`.
- `ChatSession` no longer starts a trimmed history with a tool result whose call was
  removed. Providers reject such a history.
- With recovery enabled, a successful reply that contains `"error": null` is no longer
  reported as a provider error.
- `AnthropicGateway` reads the text of a reply that starts with a thinking block, and
  joins several text blocks.

- `SimpleRecursiveAgent` now builds its chat session with its broker's tokenizer
  instead of loading a second default tiktoken encoding, so a broker configured
  with a custom tokenizer is honoured throughout the agent.
- The library suite no longer depends on a warm tiktoken cache: specs inject the
  in-process tokenizer and the autouse offline guard points tiktoken at an empty
  cache, matching CI.

## [3.0.0] - 2026-10-18

### Added

- Opt-in transient completion recovery for Ollama, oMLX and OpenAI ordinary,
  structured and supported tool streams, and Anthropic ordinary and structured
  completions. Recovery freezes each request, bounds attempts, preserves typed
  causes and validated metadata, supports admission/cancellation and never replays
  delivered semantic output or executes a tool twice. Anthropic streaming, tools
  and JSON-mode recovery remain unsupported and fail before dispatch.
- Client-measured `time_to_first_token_ms`, `first_token_kind` and
  `request_duration_ms` on supported stream terminal evidence. Legacy gateway,
  broker and session text streams expose `last_stream_metrics` without adding
  text chunks. Timing starts at actual HTTP dispatch after request capture,
  excludes lazy construction, includes admitted retries, and resets on tool
  continuations. Provider metrics remain separate and unchanged.
- `py-stream-first-token-v1` public API loopback verification and a fresh-wheel
  consumer check under the October 17 library self-validation policy. Older
  external/counterpart checks of this unreleased library are superseded;
  coordinated publication remains held until all ports are ready and the owner
  authorizes release.

- Provider context discovery: `get_model_context_window(model)` returns advertised
  metadata from configured oMLX/Ollama HTTP endpoints or exact OpenAI registry
  entries, with distinct transport, HTTP and malformed-response errors. Unsupported
  gateways return `None`. The pure `effective_context_window` helper applies caller
  precedence and advertised-window clamping without changing completion requests.
- Reuse `context-window-v1` for real HTTP semantic/request verification and
  contract-derived doubles, including same-model completion request comparisons.
  Verified locally under the library self-validation policy; publication stays on hold.

### Fixed

- Anthropic ordinary completions preserve ordered user and assistant history,
  including empty assistant content, through SDK and recovery routes. Two-turn
  sessions include the prior assistant answer; recovery resends identical bytes.
- Send Anthropic temperature through SDK `extra_body`, preserving the explicit
  caller value with the locked SDK.
- Malformed OpenAI/oMLX `choices` retain the parser's typed stream failure
  instead of raising from timing observation. Closing a recovery-backed gateway,
  broker or session stream after content retains measured timing and available
  provider metadata immediately; the synchronous bridge finishes async cleanup.
- Ollama recovery rejects HTTP 200 responses without `done: true`, even when
  `done_reason` is `stop`. Incomplete native reasoning and tool calls cannot
  enter broker history or a tool continuation. Real-HTTP broker regressions
  verify the public recovery error and inspectable cause, unchanged caller
  messages, zero tool executions and a single request; a completed-response
  control verifies retained reasoning and exactly one tool execution.
  Library self-validation applies; publication stays on hold.

### Changed

- Readiness validation now covers HTTP 500/502 and caller-selected eligibility,
  public broker/session interruption of all semantic channels, byte-identical
  completion bodies across metadata lookup, and a fresh wheel consumer across
  recovery, reasoning, metadata, request fidelity and streaming timing.
  Deterministic injected-clock tests supplement real HTTP timing checks.
- Refresh dependency locks, modernize type annotations and normalize Python
  formatting across the library and examples.
- Extend unchanged `request-fidelity-v1` loopback HTTP verification to every
  shared case through `ChatSession.send_stream` and `LLMBroker.generate_stream_events`
  with real Ollama, OpenAI and oMLX gateways. Regression assertions check exact
  outbound controls and returned content, one successful terminal event, and
  ordered session history after consumption. Runtime behavior is unchanged;
  the coordinated publication hold remains in place.

### Breaking changes and migration

- Request fidelity (MODEL-METADATA section 3): `CompletionConfig.temperature`,
  `num_ctx` and `max_tokens` now default to `None`; omitted/null controls stay off
  the wire. `num_predict` and its -1 sentinel are removed as public controls;
  use `max_tokens` (mapped only on Ollama's wire to `options.num_predict`).
  To reproduce supported former config defaults, explicitly pass
  `CompletionConfig(temperature=1.0, num_ctx=32768, max_tokens=16384)`.
  Gateway and deprecated broker keywords no longer invent defaults. ChatSession
  keeps its local `max_context` trimming budget without forwarding it as `num_ctx`.
  Ollama may therefore use a smaller server context or unlimited output; OpenAI
  may generate longer responses with higher cost. Temperature zero is preserved.
  `top_p` is supported by all four gateways; `top_k` by Ollama, oMLX and Anthropic.
  Fixed OpenAI temperatures adapt only when requested; dropped unsupported effort
  still warns. Anthropic's required output limit uses its registered maximum or
  4096 for unknown models; explicit limits win. oMLX omits unset output limits.
  See [request fidelity migration](docs/broker.md#request-fidelity-in-30).
  Shared-contract loopback verification does not establish external provider
  compatibility. Library self-validation applies; the publication hold remains.

- Native reasoning now exposes `ReasoningEffort.Disabled`, `Enabled`, `Low`,
  `Medium`, `High` and `XHigh` (the corresponding lowercase strings remain valid).
  Ollama sends exact booleans or level strings; low/medium/high no longer all
  become `think: true`. Use `Enabled` to request the former boolean behavior.
  Omitted effort remains unspecified. Select `ReasoningProfile.qwen3_8()`
  explicitly to validate disabled/low/medium/xhigh and native history support;
  model names never select profiles. OpenAI rejects the new efforts, profiles
  and native history while retaining its existing low/medium/high behavior.
- `LLMMessage.thinking` carries native assistant history separately from content.
  Set `CompletionConfig(retain_reasoning=True)` to retain completed broker tool
  responses in ordinary and streamed continuations. Retention defaults to off;
  cancellation, failed, incomplete and capped responses never supply retained
  reasoning. oMLX sends `chat_template_kwargs.preserve_thinking: true` when enabled;
  server overrides remain possible. Structured output uses the same controls.
  Ollama history preserves all tool calls in order and ordinary tool arguments
  retain JSON types rather than being converted to strings. See
  [migration and controls](docs/reasoning_effort.md). Shared-contract local
  verification does not establish live-provider or external-consumer compatibility;
  the coordinated 3.0.0 publication hold remains.

- Anthropic recovery now accepts Pydantic `object_model` requests through
  `complete_with_recovery` and `LLMBroker.generate_object` when a recovery policy
  is configured. It freezes native `output_config.format` JSON schema, ordered
  history and controls for eligible resends and validates the original model.
  `structured_recovery` changes from false to true; older capability records
  remain readable. Use `RecoveryPolicy()` for one attempt. Malformed or invalid
  JSON, capture failure and `max_tokens` termination are terminal; inspect
  `ValidationError`, `CaptureError` or `LengthTerminationError` through
  `RecoveryError.inspect_cause()`. Ordinary SDK behavior is preserved; tools and
  streaming remain separate work. `anthropic-structured-v1` verifies real HTTP
  gateway and in-repository broker roles under library self-validation;
  the coordinated publication hold remains.
- Invalid `RecoveryPolicy` construction and validation now raise
  `RecoveryPolicyError` with input-free formatting instead of Pydantic's
  `ValidationError`. Gateways validate supplied policies at construction;
  explicit recovery entrypoints without a policy raise the same type.
  Recovery capture failures now expose `CaptureError` through
  `RecoveryError.inspect_cause()` and `Failure.inspect_cause()`; call the
  capture cause's own `inspect_cause()` to inspect the exact original callback
  exception. Recovery stream length failures and OpenAI structured length
  failures retain `LengthTerminationError` (a `ValueError` subtype) through
  gateway, broker and session consumers. Ordinary successful length metadata,
  refusal of unsupported operations and retry admission remain unchanged.
  Import these types from `mojentic.llm` or `mojentic.llm.recovery`.
  Local `python-typed-errors-v1` verification does not establish paired
  downstream compatibility; the coordinated publication hold remains.
- Completion `recovery_capabilities()` now includes `local_cancellation` and
  endpoint-specific `evidence` (source, inspection date and basis) for all five
  recovery facilities across Ollama, oMLX, OpenAI and Anthropic. Update strict
  serialized-dictionary consumers or project out the two new fields for older
  readers. Existing fields and operation support retain their values. Local
  cancellation is `unknown` under the documentation rule despite implemented
  local cancellation; exact-attempt termination remains `unknown`. See the
  recovery guide for the inspected endpoint table and migration example.
  Local `recovery-capabilities-v1` verification does not establish paired
  consumer compatibility; the coordinated publication hold remains.
- Recovery hooks that finish without `"allow"` or `"reject"` now stop with
  `admission_undecided`, rather than `admission_rejected`. Handle the new
  `StreamOutcome.ADMISSION_UNDECIDED` in exhaustive stream handlers and
  the matching ordinary report outcome/lifecycle transition. Return `"reject"`
  explicitly when the caller intends to deny permission; return `"allow"` only
  when a resend is authorized. Pending hooks still wait until a decision,
  cancellation, or budget/deadline expiration.
- Eligible Ollama/oMLX connection-establishment failures now report acceptance
  `no` only with transport connection trace evidence and can retry without a
  hook. Caller validation and capture-hook connection-shaped exceptions after
  HTTP 200 retain acceptance `unknown`, status, progress and the inspectable
  cause, without resending. Install an admission hook to retain caller
  control over those retries. Ambiguous local failures still require admission;
  eligible OpenAI/Anthropic no-hook retry behavior is preserved. Request payloads
  and eligibility rules are unchanged.

### Security

- Fixed FileManager sandbox containment to reject sibling directories whose names share the sandbox path prefix. Base and candidate paths are normalized before component-wise comparison.

## [2.1.0] - 2026-09-30

### Added

- Add a single-response broker API for caller-owned context and native tool requests.
- Support explicit unlimited tool rounds while retaining finite defaults.
- Unknown tools now reach the runner and produce error receipts. The optional broker `tool_context` forwards cancellation and callbacks.
- `CompletionConfig.response_format` takes a `ResponseFormat` (`text`, `json_object`, or `json_object` with a `json_schema`). The OpenAI and Ollama gateways forward it in streaming and non-streaming requests. It records the request; callers still validate content.
- `LLMResponseTracerEvent` gains `usage`, `provider_model`, `finish_reason` and `metadata`, filled unchanged from the gateway response for ordinary and structured responses. `model` stays the configured request model, and usage is never estimated. The Ollama and Anthropic gateways now report usage, provider model and finish reason (Ollama also reports its durations as metadata). The existing `generate_stream` API is unchanged.
- `LLMBroker.generate_stream_events(messages, config=None, correlation_id=None)` streams one turn as typed events (`StreamContent`, `StreamCompleted`, `StreamError`) and ends every stream with exactly one terminal event. Success requires the provider's `stop` finish reason and its terminal marker (`[DONE]` for OpenAI, `done: true` for Ollama). A `length` or other finish reason, a missing marker, a provider error, a tool call or a malformed frame is a `StreamError` that carries the reported finish reason, usage, provider model and metadata. One HTTP request, no tools, no retry; closing the generator closes the request. Supported by `OpenAIGateway` and `OllamaGateway`; other gateways yield `STREAM_EVENTS_UNSUPPORTED` before any request. `httpx` is now a direct dependency. An `INCOMPLETE_STREAM` error carries the evidence that arrived before the stream ended, or `None` when none did. An Ollama final frame without `done_reason` is an `INCOMPLETE_COMPLETION`. Stopping early is not an error: the call is traced and no response is.
- `OMLXGateway` connects to an [oMLX](https://github.com/jundot/omlx) server. It is configured by `host`, `api_key` and `timeout` (seconds), falling back to `OMLX_HOST` (default `http://localhost:8000`; the gateway adds `/v1`), `OMLX_API_KEY` (a bearer header only when set) and `OMLX_TIMEOUT` (milliseconds, default 600000), one timeout for every request. Requests are built with no per-model adaptation: `max_tokens` is always sent, `reasoning_effort` is forwarded unchanged, and `num_ctx`/`num_predict` are not sent. `reasoning_content` becomes `thinking` (and thinking chunks in `complete_stream`), usage is kept exactly as reported, and a `Warning` header on a structured output request is recorded as `metadata["response_format_warning"]` and logged. Keep-alive frames are dropped in both streaming APIs, and `generate_stream_events` supports the gateway. New `load_model(model)` and `unload_model(model)`; `calculate_embeddings` requires a model and sends one request. Non-2xx responses raise `httpx.HTTPStatusError` carrying the status and body.

### Fixed

- Successful non-stream recovery tool responses now report the validated tool-call count in `completed_tool_calls`, including the recovery result and success lifecycle event, for OpenAI, Ollama and oMLX. Completed tools continue to execute exactly once.
- Explicit empty oMLX API keys now override environment keys, and blank model ids are rejected before load, unload or embedding requests.
- Ollama event streams retain provider evidence across frames and on incomplete streams. Malformed provider evidence and non-boolean `done` values are invalid stream events; success still requires `done_reason: "stop"` on the final frame.
- OpenAI image messages now preserve HTTP(S) URLs and data URIs supplied in `image_paths`. Previously, the adapter treated them as file paths and silently dropped the images.
- OpenAI embeddings for long text now weight each part by its token count before normalization. Previously, equal vector dimensions gave a short trailing part the same weight as a full part.
- `LLMBroker` methods called without a `correlation_id` failed with a validation error when given a real `TracerSystem`. Each broker method (`generate`, `generate_response`, `generate_object`, `generate_stream`, `generate_stream_events`) now generates a UUID when none is supplied, as the TypeScript and Rust brokers do, so every trace event from one call shares an ID.
- `from mojentic.tracer import TracerSystem, EventStore`, used throughout the docs, `AGENTS.md` and `_examples`, raised `ImportError`. The `mojentic.tracer` package now exports both.
- `LLMBroker.generate_stream` dropped the id of tool calls streamed by `OpenAIGateway`, so the follow-up request sent tool results with no `tool_call_id`. The broker now reads the id from the tool call itself rather than from its `function`.

### Changed

- Routine dependency maintenance: locked `openai` to 2.51.0 and `markdown` to 3.10.3 (transitive, via `mkdocstrings`). No source changes required; lint, tests, `bandit`, and `pip-audit` all remain clean.
- Routine dependency maintenance: refreshed `uv.lock` to the latest compatible releases, notably `openai` 3.19.2, `anthropic` 1.8.0, `filelock` 4.0.3, `pymdown-extensions` 12.1, `urllib3` 2.8.0, `numpy` 2.5.3 and `flake8` 7.4.1. No source changes required; lint, tests, `bandit`, and `pip-audit` all remain clean.

## [1.5.0] - 2026-05-21

### Added

- **Realtime Voice subsystem** (`mojentic.realtime`): `RealtimeVoiceBroker` and `RealtimeSession`, siblings to `mojentic.llm`, for duplex audio/tool sessions against a realtime-capable provider. Includes `OpenAIRealtimeGateway` over a WebSocket transport (`WebSocketTransport`), a vendor-neutral `RealtimeEvent` model, server and semantic VAD plus push-to-talk turn detection (`ServerVadConfig` / `SemanticVadConfig` / `TurnDetectionMode`), and barge-in interruption with a configurable `InterruptOutputPolicy`. Six runnable examples under `_examples/realtime/`.
- **`ToolRunner` abstraction** (`mojentic.llm.tools.runner`): pluggable execution strategies for batches of tool calls — `SerialToolRunner` (one-at-a-time, default for `LlmBroker`) and `AsyncParallelToolRunner` (bounded concurrent fan-out). `ToolRunContext` carries start/complete hooks and cancellation; `ToolCallExecution` / `ToolCallOutcome` model each call.
- Registered the OpenAI GPT-5.4 and GPT-5.5 reasoning model families in `OpenAIModelRegistry` (`gpt-5.4`, `gpt-5.4-mini`, `gpt-5.4-nano`, `gpt-5.5`, `gpt-5.5-pro`, plus dated snapshots). Each carries its real context window (1.05M or 400K) and 128K output cap, rather than falling through to substring pattern matching that inferred wrong token limits. Added `gpt-5.5`/`gpt-5.4`/`gpt-5.3` pattern mappings, checked before the bare `gpt-5` pattern, so future variants resolve to reasoning models.

## [1.4.0] - 2026-05-11

### Added

- `max_tool_iterations` field on `CompletionConfig` (default `10`) — bounds recursive tool-calling in both `generate` and `generate_stream`; raises `MaxToolIterationsExceededError` when the limit is reached. Previously tool-call recursion was unbounded on both paths.
- Integration test exercising the OpenAI tool-calling round-trip (assistant tool-call → tool result → final response), backed by a shared fixture set used across all four mojentic ports.

### Fixed

- `SimpleRecursiveAgent` completion detection used substring matching for `DONE`/`FAIL`; it now requires a strict whole-string match (case-insensitive, trimmed), so prose containing those words no longer triggers premature completion.
- `AsyncDispatcher.wait_for_empty_queue` could return while agent handlers were still in flight; it now waits for both the queue to drain and all in-flight handlers to complete.
- Asynchronous event-handler errors in `SimpleRecursiveAgent` were swallowed, leaving `solve()` to hang until its timeout; handler errors now surface via a `HandlerErrorEvent`.
- `SharedWorkingMemory.get_working_memory()` returned the live internal dict, so caller mutations corrupted the shared store; it now returns a deep copy.

## [1.3.0] - 2026-04-11

### Security

- Updated `openai` (2.29.0→2.31.0) and `anthropic` (0.86.0→0.93.0) to latest compatible versions for security patches
- Updated 3 transitive dependencies to latest compatible versions

## [1.2.2] - 2026-03-25

### Security

- Updated 24 dependencies including `anthropic` (0.83.0→0.86.0) and `openai` (2.21.0→2.29.0) to latest compatible versions for security patches
- `pygments 2.19.2` has a known vulnerability (CVE-2026-4539) with no upstream fix available at release time; will be addressed in a future release once a patched version is published

## [1.2.1] - 2026-02-20

### Security

- Bumped `openai>=2.21.0`, `anthropic>=0.83.0`, `filelock>=3.24.3`, and `urllib3>=2.6.3` to latest compatible versions to patch known CVEs (CVE-2026-22701 in filelock, CVE-2026-21441 in urllib3)

## [1.2.0] - 2026-02-05

### Added

- `CompletionConfig` model for unified LLM configuration (temperature, num_ctx, max_tokens, num_predict, reasoning_effort)
- Reasoning effort control via `CompletionConfig(reasoning_effort="low"|"medium"|"high")`
  - Ollama gateway: maps to `think: true` parameter for extended thinking
  - OpenAI gateway: maps to `reasoning_effort` API parameter for reasoning models
- `thinking` field on `LLMGatewayResponse` for model reasoning traces (populated by Ollama)
- `CompletionConfig` support in `ChatSession`

### Deprecated

- Individual kwargs (`temperature`, `num_ctx`, `max_tokens`, `num_predict`) on `LLMBroker.generate()`, `generate_object()`, and `generate_stream()` — use `config=CompletionConfig(...)` instead

## [1.1.1] - 2026-02-05

### Security

- Added minimum version constraints for `filelock>=3.20.1` and `urllib3>=2.6.0` to address known CVEs (CVE-2025-68146, CVE-2026-22701 in filelock; CVE-2025-66418, CVE-2025-66471, CVE-2026-21441 in urllib3)

## [1.1.0] - 2026-02-05

### Added

- API endpoint support flags on `ModelCapabilities`: `supports_chat_api`, `supports_completions_api`, `supports_responses_api`
  - Indicates which OpenAI API endpoints each model supports (Chat, Completions, Responses)
  - Populated for all registered models based on endpoint audit data
- New models: `babbage-002`, `davinci-002`, `gpt-5.1-codex-mini`, `codex-mini-latest`

### Fixed

- `gpt-3.5-turbo-instruct` models now correctly flagged as completions-only (not chat-capable)

## [1.0.1] - 2026-02-01

### Added

- `ChatSession.send_stream()` method for streaming responses with automatic conversation history management
  - Yields content chunks in real-time as they arrive from the LLM
  - Automatically records user message and assembled assistant response in conversation history
  - Supports tool calling through broker's recursive streaming
  - Respects context window limits

## [1.0.0] - 2025-11-27

### 🎉 First Stable Release

This release marks the first stable version of Mojentic, released simultaneously across all four language implementations (Python, Elixir, Rust, and TypeScript) with full feature parity.

### Highlights

- **Complete LLM Integration Layer**: Broker, OpenAI + Ollama gateways, structured output, tool calling, streaming with recursive tool execution, image analysis, tokenizer, embeddings
- **Full Tracer System**: Event recording, correlation tracking, event filtering, broker/tool integration
- **Complete Agent System**: Base agents, async agents, event system, dispatcher, router, aggregators, iterative solver, recursive agent, ReAct pattern, shared working memory
- **Comprehensive Tool Suite**: DateResolver, File tools (8 tools), Task manager, Tell user, Ask user, Web search, Current datetime, Tool wrapper (broker as tool)
- **24 Examples**: Full example suite demonstrating all major features

### Changed

- Renamed `AgentBroker` to `AgentEventAdapter` for clarity (avoids confusion with `LLMBroker`)
- Version synchronized with Elixir, Rust, and TypeScript implementations

## [0.9.0] - 2025-11-13

### Added

- Added `LLMBroker.generate_stream()` method for streaming responses with full tool calling support
- Added `OpenAIGateway.complete_stream()` with intelligent tool argument accumulation and parsing
- Added streaming support for both Ollama and OpenAI gateways with recursive tool execution
- Added comprehensive streaming documentation at `docs/streaming.md`
- Added streaming example in main documentation (`docs/index.md`)
- Added security scanning with bandit (>=1.7.0) and pip-audit (>=2.0.0) to CI/CD pipeline
- Added JSON artifact generation for security scan results (bandit-report.json, pip-audit-report.json)

### Changed

- Enhanced `OllamaGateway.complete_stream()` to enable tool support (previously disabled)
- Updated `StreamingResponse` model to support both content chunks and tool calls
- Improved tool call ID preservation for proper message formatting in recursive calls
- Updated PARITY.md with comprehensive streaming capability documentation
- Enhanced CI/CD pipeline documentation with security scanning details

### Fixed

- Fixed streaming to properly yield content before tool calls (when LLM generates it)
- Fixed tool call ID propagation in streaming mode for OpenAI compatibility
- Fixed incremental tool argument streaming for OpenAI (arguments arrive in chunks)

## [0.8.4] - 2025-11-05

### Changed

- Adjusted OpenAIGateway to draw in OPENAI_API_KEY and OPENAI_API_ENDPOINT environment variables when no key or endpoint explicitly provided

## [0.8.3] - 2025-10-11

### Changed

- Enhanced API documentation with improved structure and new mermaid diagrams
- Added Layer 1 architecture diagram showing relationships between key classes
- Restructured Level 2 documentation to separate Simple Agents and Event-Driven Agents
- Improved async capabilities documentation with detailed sections on computation units and event-driven architecture
- Updated index documentation with practical code examples and sequence diagrams for common usage patterns
- Added mermaid diagrams illustrating simple one-shot completion, chat sessions, and asynchronous multi-agent systems

## [0.8.2] - 2025-01-25

### Fixed

- Changed ChatSession default temperature from 0.7 to 1.0 to ensure consistent behavior with OpenAI reasoning models that require temperature of 1.0

## [0.8.1] - 2025-09-28

### Fixed

- Fixed temperature parameter restrictions for OpenAI reasoning models that only support specific temperature values
- Fixed GPT-5 series models to automatically adjust unsupported temperature values (e.g., 0.1) to default (1.0) with warning
- Fixed o1 and o4 series models to automatically adjust unsupported temperature values to default (1.0) with warning
- Fixed o3 series models to automatically remove temperature parameter entirely (not supported) with warning
- Enhanced OpenAI model registry with comprehensive temperature restriction support for all reasoning model series
- Added automatic parameter adaptation that prevents BadRequestError exceptions for temperature restrictions
- Added comprehensive test coverage for temperature handling across all OpenAI reasoning models

## [0.8.0] - 2025-09-28

### Added

- Added comprehensive OpenAI model registry system with automatic model categorization and capabilities detection
- Added support for GPT-5 model series (gpt-5, gpt-5-mini, gpt-5-nano, etc.) as reasoning models
- Added support for GPT-4.1 model series as chat models
- Added automatic parameter adaptation system that converts `max_tokens` to `max_completion_tokens` for reasoning models
- Added enhanced logging for parameter conversions and model validation
- Added fetch_openai_models.py utility script for retrieving and categorizing current OpenAI models
- Added comprehensive test coverage for all GPT-5 model variants

### Changed

- Enhanced OpenAI gateway with registry-based parameter adaptation for backward compatibility
- Improved model categorization logic to distinguish between reasoning models (o1, o3, o4, gpt-5 series) and chat models (gpt-4, gpt-4.1, gpt-3.5 series)
- Updated model registry with 74+ current OpenAI models including latest GPT-5 and GPT-4.1 variants

### Fixed

- Fixed "Unsupported parameter: 'max_tokens' is not supported with this model" errors for all current OpenAI reasoning models
- Fixed parameter compatibility issues between different OpenAI model types
- Ensured proper handling of tools removal for models that don't support function calling

## [0.7.4] - 2024-12-20

### Added

- Added model characterization functionality to OpenAI gateway to distinguish between reasoning models (o1-mini, o1-preview, etc.) and chat models (gpt-4o, gpt-4o-mini, etc.)
- Added automatic parameter adaptation for reasoning models, converting `max_tokens` to `max_completion_tokens` as required by OpenAI's reasoning models

### Fixed

- Fixed parameter compatibility issues with OpenAI reasoning models by automatically adapting token limit parameters based on model type

## [0.7.3] - 2025-06-25

### Added

- Added max_tokens parameter to LLM gateways and LLMBroker for controlling the maximum number of tokens generated in responses

## [0.7.2] - 2025-06-22

### Added

- Added extensive tests for `FilesystemGateway`, `FileManager`, and tools in `file_manager_spec.py`
- Introduced `IterativeProblemSolverTool` example to illustrate multi-level problem solving

### Changed

- Merged CI/CD pipeline to a single multistage workflow
- Refactored: Renamed `TestEvent` and `TestResponseEvent` to `SampleEvent` and `SampleResponseEvent`
- Replaced deprecated `dict()` with `model_dump()` in tracer-related methods for better compatibility
- Updated pytest configuration to streamline test discovery

### Fixed

- Fixed test failures by preventing module-level Ollama connection
- Removed circular import issues
- Removed unnecessary backward compatibility imports from tools **init**.py
- Maintained backward compatibility for bundled tools

## [0.7.1] - 2025-05-21

### Fixed

- Fixed image type handling in OpenAI adapter to ensure 'jpg' is properly converted to 'jpeg' when sending to OpenAI API

## [0.7.0] - 2025-05-20

### Added

- Added asynchronous capabilities with AsyncDispatcher for event processing
- Added BaseAsyncAgent class for creating asynchronous agents
- Added AsyncAggregatorAgent for combining events from multiple sources asynchronously
- Added BaseAsyncLLMAgent and BaseAsyncLLMAgentWithMemory for asynchronous LLM interactions
- Added async_dispatcher_example.py and async_llm_example.py to demonstrate async functionality
- Added documentation for async capabilities

### Changed

- Updated API documentation to include async functionality
- Improved event handling with correlation_id tracking across async operations

## [0.6.2] - 2025-05-17

### Added

- Added optional base_url parameter to OpenAIGateway to support custom API endpoints

## [0.6.1] - 2025-05-16

### Added

- Added correlation_id to tracer events for tracking cause and effect
- Added printable_summary method to tracer events for better object-oriented formatting
- Made the tracer event store observable

### Changed

- Renamed terminology from "Problem" to "Goal" to make things feel more universal
- Renamed instance properties to 'tracer' and removed setter methods
- Updated tracer_demo.py to use real ChatSession instead of synthetic events
- Implemented NullTracer pattern and improved tracer_demo example

## [0.6.0] - 2025-05-14

### Added

- Added observability via the TracerSystem, which provides a recorded trace of chat, llm, and tool interactions
  throughout a session.

## [0.5.7] - 2025-05-13

### Fixed

- Serialization bug in tool call results

## [0.5.6] - 2025-05-13

### Added

- Added comprehensive unit tests for task management tools
- New function to wrap tool .run() function, for MCP compatibility

## [0.5.5] - 2025-05-12

### Added

- Added EphemeralTaskList and accompanying LLM tools
- Added TellUserTool for displaying messages to the user without expecting a response

## [0.5.4] - 2025-04-30

### Fixed

- Added chunking functionality to OllamaGateway's calculate_embeddings method to handle oversized text inputs

### Added

- ability to set system prompt in the SimpleRecursiveAgent and IterativeProblemSolver
- added numpy to the dependency list, used by vector averaging function for chunking embeddings

## [0.5.3] - 2025-04-25

### Fixed

- Bug in MessageBuilder where initial prompt content was not being added to the message

## [0.5.2] - 2025-04-18

### Added

- Added ability to use a file reference as a template value in MessageBuilder
- Added documentation example for using file references as template values in MessageBuilder

## [0.5.1] - 2025-04-16

### Added

- Added load_content method to MessageBuilder to load content directly from a file
- Added template substitution functionality to load_content method in MessageBuilder

### Fixed

- Strip leading and trailing whitespace from file content in message composers

## [0.5.0] - 2025-04-14

### Added

- Added MessageBuilder class for constructing LLM messages with text content, images, and files
- Added FileTypeSensor for detecting file types added to LLMMessages

### Changed

- Minor version update for improved stability and performance

### Fixed

- Refactored docstrings to use consistent 'Parameters' and 'Returns' sections in file_gateway and message_composers

## [0.4.2] - 2025-03-27

### Changed

- Modified OllamaGateway and OpenAIGateway to return alphabetically sorted lists of available models

### Fixed

- Added missing docstring for OpenAIGateway's get_available_models method

## [0.4.1] - 2025-03-25

### Added

- Added stubbed calculate_embeddings method to LLMGateway base class for standardized interface
- Added return type annotations to calculate_embeddings methods in OllamaGateway and OpenAIGateway

### Fixed

- Added missing documentation for embeddings functionality in API Layer 1 guide

## [0.4.0] - 2025-03-23

### Added

- Added experimental model metadata classes for enhanced model registration and discovery
- Added embeddings functionality to OllamaGateway and OpenAIGateway
- Added support for image analysis in LLM gateways
- Added example demonstrating the use of embeddings functionality

### Deprecated

- Deprecated standalone EmbeddingsGateway class in favor of gateway-specific implementations

## [0.3.0] - 2025-03-17

### Added

- Added SimpleRecursiveAgent for enhanced problem-solving capabilities
- Added image analysis support in LLM gateways
- Added "Getting Started with Mojentic API Layer 1" guide
- Added support for image file paths in OllamaGateway's complete and complete_stream methods

### Changed

- Refactored IterativeProblemSolver to remove user_request parameter for improved clarity
- Refactored IterativeProblemSolver and SimpleRecursiveAgent for improved flexibility
- Updated navigation in documentation

### Fixed

- Fixed structured output for OpenAI
- Fixed documentation links

## [0.2.6] - 2025-03-09

### Added

- Development guidelines documentation
- Release process documentation
- Project structure documentation

### Changed

- Enhanced documentation with best practices
- Improved testing guidelines

## [0.2.5] - 2025-02-17

### Added

- Enhanced agent capabilities
- Improved documentation

## [0.2.4] - 2025-02-16

### Added

- Additional LLM tools
- Extended examples

## [0.2.3] - 2025-02-13

### Fixed

- Bug fixes and stability improvements

## [0.2.2] - 2025-02-05

### Added

- New agent features
- Additional documentation

## [0.2.1] - 2025-02-05

### Fixed

- Minor bug fixes
- Documentation updates

## [0.2.0] - 2025-02-04

### Added

- Advanced LLM integration features
- Enhanced context management
- Improved agent framework

## [0.1.0] - 2025-01-26

### Added

- Initial project structure
- Basic LLM integration with support for ollama/openai
- Agent framework foundation
- Context and shared memory implementation
- Development guidelines and documentation
