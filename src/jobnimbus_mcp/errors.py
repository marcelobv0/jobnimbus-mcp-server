"""Exception types.

Every message is written for the model that called the tool: it says what went wrong and what to try next.
No message includes the API key. API errors may quote up to 300 characters of JobNimbus's own error text.
"""

from __future__ import annotations


class JobNimbusMcpError(Exception):
    """Base class for every error this package raises on purpose."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class ConfigError(JobNimbusMcpError):
    """The server configuration is missing or invalid."""


class InputError(JobNimbusMcpError):
    """A tool argument is invalid, for example an unknown status name."""


class WritesDisabledError(InputError):
    """A write tool ran while `JOBNIMBUS_ALLOW_WRITES` is false."""


class JobNimbusApiError(JobNimbusMcpError):
    """The JobNimbus API returned an error or could not be reached."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class AuthenticationError(JobNimbusApiError):
    """JobNimbus rejected the API key (401) or the key lacks permission (403)."""


class NotFoundError(JobNimbusApiError):
    """The requested record does not exist or the key cannot see it (404)."""


class BadRequestError(JobNimbusApiError):
    """JobNimbus rejected the request parameters or body (400 or 422)."""


class RateLimitError(JobNimbusApiError):
    """JobNimbus kept answering 429 after the client retried."""


class ServerError(JobNimbusApiError):
    """JobNimbus kept answering 5xx after the client retried."""


class TransportError(JobNimbusApiError):
    """The request never got an HTTP response: timeout, DNS, or connection failure."""


class UnexpectedResponseError(JobNimbusApiError):
    """JobNimbus answered with a body this client cannot parse."""
