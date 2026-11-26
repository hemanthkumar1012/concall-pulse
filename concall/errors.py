"""Errors the pipeline uses to decide between retrying later and giving up."""

from __future__ import annotations


class PipelineError(Exception):
    """Base class."""


class TransientError(PipelineError):
    """Worth retrying later: network trouble, rate limits, 5xx, exchange bot-blocks."""

    def __init__(self, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


class PermanentError(PipelineError):
    """Retrying will not help: 404, corrupt file, not a transcript."""


class HttpError(PipelineError):
    def __init__(
        self,
        message: str,
        status: int | None = None,
        url: str | None = None,
        retryable: bool = False,
        retry_after: float | None = None,
    ):
        super().__init__(message)
        self.status = status
        self.url = url
        self.retryable = retryable
        self.retry_after = retry_after

    def as_pipeline_error(self) -> PipelineError:
        if self.retryable:
            return TransientError(str(self), retry_after=self.retry_after)
        return PermanentError(str(self))
