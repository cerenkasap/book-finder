"""Browser security headers on every response, so they hold in tests, locally and live.

The pages load only their own CSS and JS, and talk only to this server, so the policy can
be strict: no inline scripts, no third-party code, no framing. Covers come from other
sites over HTTPS, so images are the one thing allowed from elsewhere. HSTS is set by Caddy
instead, because it only makes sense over HTTPS.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from fastapi import Request, Response

CSP = "; ".join(
    [
        "default-src 'self'",
        "script-src 'self'",  # no inline <script>, so injected HTML can't run code
        "style-src 'self'",
        "img-src 'self' data: https:",  # book covers from Open Library and Hardcover
        "connect-src 'self'",
        "object-src 'none'",
        "base-uri 'none'",
        "form-action 'self'",
        "frame-ancestors 'none'",  # no one can embed the pages (clickjacking)
    ]
)

HEADERS = {
    "Content-Security-Policy": CSP,
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",  # older browsers' version of frame-ancestors
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
}

# FastAPI's API explorer loads its scripts from a CDN, so it gets the other headers only.
API_DOCS = ("/docs", "/redoc")


async def add_security_headers(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    response = await call_next(request)
    for name, value in HEADERS.items():
        if name == "Content-Security-Policy" and request.url.path.startswith(API_DOCS):
            continue
        response.headers.setdefault(name, value)
    return response
