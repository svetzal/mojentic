"""Endpoint documentation decisions, each with its inspection date.

These describe documented facilities, not whether closing a local HTTP task
works. Local cancellation is implemented by RecoveryCall, but the inspected
endpoint documentation does not establish that facility's semantics.
"""

from typing import Literal

from mojentic.llm.recovery import Capabilities, CapabilityEvidence, RecoveryProvider

_REFERENCE = "https://developers.openai.com/api/reference/resources/responses/methods"
_RESPONSES = {
    "local_cancellation": (
        "supported",
        "https://developers.openai.com/api/docs/guides/background",
        "The background guide says to close the connection to cancel a synchronous "
        "response, which is the only kind the gateway creates. It does not say when "
        "inference stops.",
    ),
    "remote_cancellation": (
        "unsupported",
        f"{_REFERENCE}/cancel",
        "The cancel operation accepts only responses created with background set to "
        "true. The gateway never sets it.",
    ),
    "request_status": (
        "unsupported",
        f"{_REFERENCE}/retrieve",
        "Retrieval needs the ID of a stored or background response. The gateway sends "
        "store: false without background, so a request with an unknown outcome has "
        "nothing to retrieve.",
    ),
    "idempotency": (
        "unsupported",
        f"{_REFERENCE}/create",
        "The create reference describes no idempotency key or other facility for "
        "replaying this POST.",
    ),
    "inference_termination": (
        "unknown",
        f"{_REFERENCE}/create",
        "The documentation does not prove termination of one exact wire attempt. "
        "Closing the connection is not that evidence.",
    ),
}


def _responses_capabilities() -> Capabilities:
    return Capabilities(
        streaming_recovery=True,
        **{name: support for name, (support, _, _) in _RESPONSES.items()},
        evidence={
            name: CapabilityEvidence(
                endpoint="POST /v1/responses",
                source=source,
                inspected_on="2026-12-14",
                basis=basis,
            )
            for name, (_, source, basis) in _RESPONSES.items()
        },
    )


def completion_capabilities(
    adapter: RecoveryProvider | Literal["openai_responses"],
) -> Capabilities:
    """Return cited facilities and unchanged operation support for an adapter.

    Parameters
    ----------
    adapter : RecoveryProvider | Literal["openai_responses"]
        Completion adapter whose endpoint documentation was inspected. ``openai`` is
        Chat Completions, and ``openai_responses`` is the Responses API.

    Returns
    -------
    Capabilities
        Documented facilities with a separate evidence record for each value.
    """
    if adapter == "openai_responses":
        return _responses_capabilities()
    endpoint, source, description = {
        "ollama": (
            "POST /api/chat",
            "https://docs.ollama.com/api/chat",
            "Chat documents generation, streaming and model keep_alive",
        ),
        "omlx": (
            "POST /v1/chat/completions",
            "https://github.com/jundot/omlx/blob/main/README.md#api-compatibility",
            "API Compatibility lists chat completions and model/admin endpoints",
        ),
        "openai": (
            "POST /v1/chat/completions",
            "https://developers.openai.com/api/reference/resources/chat",
            "Chat documents creation and stored completions; Responses and Batch are separate APIs",
        ),
        "anthropic": (
            "POST /v1/messages",
            "https://platform.claude.com/docs/en/api/messages/create",
            "Messages documents request creation and streaming",
        ),
    }[adapter]
    bases = {
        "local_cancellation": (
            f"{description}, but is silent on local HTTP cancellation. "
            "RecoveryCall cancels local work; that implementation does not establish "
            "a documented endpoint guarantee."
        ),
        "remote_cancellation": (
            f"{description}; no remote cancellation facility for an in-flight "
            "request is described on this endpoint. Closing HTTP is not remote cancellation."
        ),
        "request_status": (
            f"{description}; no status lookup for an in-flight request is described. "
            "Stored outputs and model activity are not request execution status."
        ),
        "idempotency": (
            f"{description}; no inference idempotency key or deduplication guarantee "
            "is described for this endpoint. Local correlation IDs do not deduplicate inference."
        ),
        "inference_termination": (
            f"{description}; no evidence establishes termination of this exact "
            "attempt. A disconnect, model unload or aggregate activity is insufficient."
        ),
    }
    return Capabilities(
        ordinary_recovery=True,
        structured_recovery=True,
        streaming_recovery=adapter != "anthropic",
        local_cancellation="unknown",
        remote_cancellation="unsupported",
        request_status="unsupported",
        idempotency="unsupported",
        inference_termination="unknown",
        evidence={
            name: CapabilityEvidence(
                endpoint=endpoint,
                source=source,
                inspected_on="2026-10-17",
                basis=basis,
            )
            for name, basis in bases.items()
        },
    )
