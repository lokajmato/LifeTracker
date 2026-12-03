"""Constant-time per-device Bearer token authentication and rate limiting."""

import hmac
import time
from collections import deque

from fastapi import Header, HTTPException, Request, status

from app.config import Settings


class InMemoryRateLimiter:
    """Sliding-window in-memory rate limiter keyed by device ID."""

    def __init__(self, max_requests: int = 60, window_seconds: float = 60.0) -> None:
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._buckets: dict[str, deque[float]] = {}

    def check(self, key: str) -> None:
        """Record a request for key or raise HTTP 429 if limit is exceeded."""
        now = time.monotonic()
        cutoff = now - self.window_seconds
        bucket = self._buckets.setdefault(key, deque())

        while bucket and bucket[0] <= cutoff:
            bucket.popleft()

        if len(bucket) >= self.max_requests:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too Many Requests",
            )

        bucket.append(now)


def _extract_bearer_token(authorization: str | None) -> str | None:
    """Extract the Bearer token from an Authorization header if well-formed."""
    if not authorization:
        return None
    parts = authorization.split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1].strip()
    return token if token else None


def verify_device_token(
    authorization: str | None,
    settings: Settings,
    allowed_devices: tuple[str, ...],
) -> str:
    """Verify Bearer token in constant time and return the bound device_id.

    Iterates through all configured tokens without short-circuiting so response
    timing does not reveal which device matched or exists.
    """
    token = _extract_bearer_token(authorization)
    if token is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Unauthorized",
        )

    device_tokens = settings.get_device_tokens()
    matched_device: str | None = None

    for device_id, expected_token in device_tokens.items():
        if hmac.compare_digest(token, expected_token):
            matched_device = device_id

    if matched_device is None or matched_device not in allowed_devices:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Unauthorized",
        )

    return matched_device


def require_gps_device(
    request: Request,
    authorization: str | None = Header(default=None),
) -> str:
    """FastAPI dependency authorizing GPS ingest exclusively for iphone."""
    settings: Settings = request.app.state.settings
    device_id = verify_device_token(
        authorization=authorization,
        settings=settings,
        allowed_devices=("iphone",),
    )
    request.app.state.rate_limiter.check(device_id)
    return device_id


def require_pc_device(
    request: Request,
    authorization: str | None = Header(default=None),
) -> str:
    """FastAPI dependency authorizing PC ingest for pc-home or laptop-field."""
    settings: Settings = request.app.state.settings
    device_id = verify_device_token(
        authorization=authorization,
        settings=settings,
        allowed_devices=("pc-home", "laptop-field"),
    )
    request.app.state.rate_limiter.check(device_id)
    return device_id
