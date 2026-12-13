"""Rate limiting module for HN Herald API endpoints.

This module provides rate limiting decorators to protect upstream API quotas
(particularly the Anthropic API) from excessive usage. The implementation
follows a privacy-first design consistent with ADR-003:

Privacy-First Rate Limiting:
    - Global limits applied across all requests (not per-IP or per-user)
    - No request logging, tracking, or storage of client identifiers
    - In-memory state that resets on application restart
    - No analytics or usage metrics collected

The rate limiter uses one module-level fixed-window counter from the
`ratelimit` library, shared by every decorated endpoint. When the window is
full the request fails fast with HTTP 429 instead of sleeping, so the event
loop is never blocked.

Limitations:
    - In-memory storage: Limits reset on application restart
    - Single-instance: For horizontal scaling, use Redis-backed rate limiting

Typical usage:
    from hn_herald.rate_limit import rate_limit

    @router.post("/digest")
    @rate_limit
    async def generate_digest(...):
        ...

References:
    - Design Doc: docs/design/07-rate-limiting.md
    - Privacy Architecture: docs/adr/003-privacy-first-architecture.md
"""

from __future__ import annotations

import asyncio
import logging
from functools import wraps
from typing import TYPE_CHECKING, Any, cast, overload

from fastapi import HTTPException, status
from ratelimit import RateLimitException, limits

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

logger = logging.getLogger(__name__)

# Rate limit configuration constants
# Exported for testing and configuration validation
CALLS: int = 30
"""Maximum number of calls allowed within the rate limit period."""

PERIOD: int = 60
"""Rate limit period in seconds."""

# One global bucket for the whole process (not per call or per function).
_limiter = limits(calls=CALLS, period=PERIOD)
_acquire = _limiter(lambda: None)


class RateLimitExceededError(HTTPException):
    """Raised when the global rate limit is exceeded.

    Subclasses HTTPException so FastAPI answers with HTTP 429 and a
    Retry-After header without a custom exception handler.

    Attributes:
        message: Human-readable error message.
        retry_after: Suggested wait time in seconds before retrying.
    """

    def __init__(self, message: str, retry_after: int = PERIOD) -> None:
        """Initialize rate limit exceeded error.

        Args:
            message: Error message describing the rate limit violation.
            retry_after: Suggested seconds to wait before retrying.
        """
        self.message = message
        self.retry_after = retry_after
        super().__init__(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=message,
            headers={"Retry-After": str(retry_after)},
        )


def _check_limit(name: str) -> None:
    """Consume one slot from the global bucket or raise RateLimitExceededError."""
    try:
        _acquire()
    except RateLimitException as e:
        logger.warning(
            "Rate limit exceeded for %s",
            name,
            extra={
                "event_type": "rate_limit_exceeded",
                "function": name,
                "calls_limit": CALLS,
                "period_seconds": PERIOD,
            },
        )
        raise RateLimitExceededError(
            f"Rate limit exceeded: {CALLS} calls per {PERIOD} seconds",
            retry_after=max(1, int(e.period_remaining)),
        ) from e


def reset_rate_limit() -> None:
    """Clear the global bucket (used by tests)."""
    with _limiter.lock:
        _limiter.num_calls = 0
        _limiter.last_reset = _limiter.clock()


@overload
def rate_limit[**P, R](func: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R]]: ...


@overload
def rate_limit[**P, R](func: Callable[P, R]) -> Callable[P, R]: ...


def rate_limit[**P, R](
    func: Callable[P, R] | Callable[P, Awaitable[Any]],
) -> Callable[P, R] | Callable[P, Awaitable[Any]]:
    """Rate limit decorator that fails fast with HTTP 429.

    All decorated functions share one global bucket of CALLS per PERIOD,
    consistent with the privacy-first architecture (no per-client tracking).

    Args:
        func: The function to rate limit. Can be sync or async.

    Returns:
        Rate-limited wrapper that preserves the original function signature.

    Raises:
        RateLimitExceededError: When the global limit is exceeded.
    """
    if asyncio.iscoroutinefunction(func):
        async_func = cast("Callable[P, Awaitable[Any]]", func)

        @wraps(async_func)
        async def async_wrapper(*args: P.args, **kwargs: P.kwargs) -> Any:
            _check_limit(async_func.__name__)
            return await async_func(*args, **kwargs)

        return async_wrapper

    sync_func = cast("Callable[P, R]", func)

    @wraps(sync_func)
    def sync_wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        _check_limit(sync_func.__name__)
        return sync_func(*args, **kwargs)

    return sync_wrapper


__all__ = [
    "CALLS",
    "PERIOD",
    "RateLimitExceededError",
    "rate_limit",
    "reset_rate_limit",
]
