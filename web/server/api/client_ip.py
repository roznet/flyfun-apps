"""Trusted client IP for rate limiting.

The leftmost ``X-Forwarded-For`` entry is client-supplied and spoofable (Caddy
appends, it does not replace), so it must never key a rate limit. Prefer
``X-Real-IP`` (Caddy sets it to the real peer via ``header_up X-Real-IP
{remote_host}``), else the rightmost XFF hop (the one our proxy appended).
Same rule as flyfun-common's ``auth.magic_link._client_ip`` (private there).
"""

from __future__ import annotations

from fastapi import Request


def get_client_ip(request: Request) -> str:
    real_ip = request.headers.get("x-real-ip")
    if real_ip and real_ip.strip():
        return real_ip.strip()
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded and forwarded.split(",")[-1].strip():
        return forwarded.split(",")[-1].strip()
    return request.client.host if request.client else "unknown"
