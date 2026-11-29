"""Exception types shared across layers, so every module can catch the real class instead of matching names."""

from __future__ import annotations

from spec2driver.config import PREFLIGHT_MAX_INPUT_TOKENS


class BudgetExceededError(RuntimeError):
    """Raised before any API call that could push cumulative spend to or past the hard cap."""


class ContextBudgetError(RuntimeError):
    """Pre-flight count exceeded 195,000 tokens. Callers must split the page batch and retry."""

    def __init__(self, input_tokens: int, limit: int = PREFLIGHT_MAX_INPUT_TOKENS):
        super().__init__(f"pre-flight input_tokens={input_tokens} exceeds limit {limit}; split the batch")
        self.input_tokens = int(input_tokens)
        self.limit = limit


class EmberAPIError(RuntimeError):
    """Non-retryable (or retries exhausted) failure talking to the Meta Model API."""

    def __init__(self, message: str, *, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


class MissingAPIKeyError(EmberAPIError):
    """A live call was attempted without MODEL_API_KEY configured."""


RECOVERABLE_REPAIR_ERRORS: tuple[type[Exception], ...] = (EmberAPIError, ContextBudgetError)
"""Client failures that count as one failed repair attempt instead of aborting the chip."""
