"""Why a provider's reply is not a usable result. Messages never hold provider text."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from mojentic.llm.gateways.stream_events import CompletionMetadata


class IncompleteCompletionError(ValueError):
    """
    The provider ended the reply for a reason other than a normal finish.

    Attributes
    ----------
    finish_reason : str | None
        Why the reply ended, for example ``length``, ``content_filter`` or ``refusal``.
    evidence : CompletionMetadata | None
        The usage, model and metadata that the provider reported. The text of a
        refusal is in ``evidence.metadata["refusal"]``.
    """

    def __init__(
        self,
        message: str = "the provider did not finish the completion",
        finish_reason: str | None = None,
        evidence: "CompletionMetadata | None" = None,
    ) -> None:
        super().__init__(message)
        self.finish_reason = finish_reason
        self.evidence = evidence


class LengthTerminationError(IncompleteCompletionError):
    """The provider ended output at its length limit rather than a safe finish."""

    def __init__(
        self,
        message: str = "completion length limit reached",
        evidence: "CompletionMetadata | None" = None,
    ) -> None:
        super().__init__(message, finish_reason="length", evidence=evidence)


class ProviderResponseError(ValueError):
    """
    The provider accepted the request and then reported an error.

    Attributes
    ----------
    error : object
        The provider's error object. Its text is private, and is not in the message.
    """

    def __init__(self, error: object) -> None:
        super().__init__("the provider reported an error")
        self.error = error

    @property
    def code(self) -> str | None:
        """The provider's error code, when it gave one."""
        code = self.error.get("code") if isinstance(self.error, dict) else None
        return code if isinstance(code, str) else None


class InvalidResponseError(ValueError):
    """The provider's reply does not have the documented form."""


class IncompleteStreamError(ValueError):
    """The stream ended before the provider's terminal event."""


def incomplete_completion(
    finish_reason: str | None, evidence: "CompletionMetadata | None" = None
) -> IncompleteCompletionError:
    """
    Build the error for a reply that did not finish normally.

    Parameters
    ----------
    finish_reason : str | None
        Why the reply ended.
    evidence : CompletionMetadata | None
        What the provider reported about the reply.

    Returns
    -------
    IncompleteCompletionError
        A LengthTerminationError when the output limit ended the reply.
    """
    if finish_reason == "length":
        return LengthTerminationError(evidence=evidence)
    return IncompleteCompletionError(finish_reason=finish_reason, evidence=evidence)
