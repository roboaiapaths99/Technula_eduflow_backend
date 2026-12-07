"""
Rate Limiter Middleware — Sliding window rate limiting for sensitive endpoints
(Login, OTP requests, Password Resets) to prevent brute-force attacks and abuse.
"""
import time
from collections import defaultdict
from typing import Dict, List
from fastapi import Request, Response
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse


class RateLimitRule:
    def __init__(self, prefix: str, max_requests: int, window_seconds: int):
        self.prefix = prefix
        self.max_requests = max_requests
        self.window_seconds = window_seconds


# Define sensitive endpoint rate limits
RATE_LIMIT_RULES = [
    RateLimitRule(prefix="/auth/login", max_requests=10, window_seconds=60),
    RateLimitRule(prefix="/auth/superadmin/send-otp", max_requests=5, window_seconds=60),
    RateLimitRule(prefix="/auth/parent/send-otp", max_requests=5, window_seconds=60),
    RateLimitRule(prefix="/auth/parent/onboarding/send-otp", max_requests=5, window_seconds=60),
    RateLimitRule(prefix="/auth/parent/onboarding/link-code", max_requests=10, window_seconds=60),
    RateLimitRule(prefix="/auth/parent/onboarding/request-access", max_requests=10, window_seconds=60),
    RateLimitRule(prefix="/auth/forgot-password", max_requests=5, window_seconds=60),
    RateLimitRule(prefix="/auth/verify-recovery-code", max_requests=10, window_seconds=60),
    RateLimitRule(prefix="/auth/reset-password", max_requests=10, window_seconds=60),
]


class RateLimitMiddleware(BaseHTTPMiddleware):
    def __init__(self, app):
        super().__init__(app)
        # Store timestamp history per (client_ip, prefix)
        self._history: Dict[str, List[float]] = defaultdict(list)

    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        # Match against sensitive endpoint rules
        rule = None
        for r in RATE_LIMIT_RULES:
            if path.startswith(r.prefix):
                rule = r
                break

        if rule and request.method in ["POST", "PUT"]:
            peer_ip = request.client.host if request.client else "unknown"
            # Only trust proxy headers when the direct peer is a local/private reverse proxy
            is_trusted_proxy = peer_ip in ("127.0.0.1", "::1") or peer_ip.startswith(("10.", "192.168.", "172.16.", "172.17.", "172.18.", "172.19.", "172.2", "172.30.", "172.31."))
            if is_trusted_proxy:
                xff = request.headers.get("X-Forwarded-For")
                client_ip = (request.headers.get("X-Real-IP") or (xff.split(",")[-1].strip() if xff else None) or peer_ip)
            else:
                client_ip = peer_ip
            key = f"{client_ip}:{rule.prefix}"
            now = time.time()
            cutoff = now - rule.window_seconds

            # Periodically prune stale buckets to prevent unbounded memory growth
            if len(self._history) > 5000:
                stale_keys = [k for k, ts in self._history.items() if not ts or ts[-1] <= cutoff]
                for sk in stale_keys:
                    del self._history[sk]

            # Clean expired timestamps
            timestamps = [t for t in self._history[key] if t > cutoff]
            if len(timestamps) >= rule.max_requests:
                retry_after = int(rule.window_seconds - (now - timestamps[0])) + 1
                return JSONResponse(
                    status_code=429,
                    content={
                        "detail": f"Too many requests. Please wait {retry_after} seconds before trying again.",
                        "retry_after": retry_after,
                    },
                    headers={"Retry-After": str(retry_after)},
                )

            timestamps.append(now)
            self._history[key] = timestamps

        response = await call_next(request)
        return response
