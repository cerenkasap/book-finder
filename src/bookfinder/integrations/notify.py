"""Phone pushes through ntfy (https://ntfy.sh). Best effort: never breaks a request."""

from __future__ import annotations

import logging

import httpx

from bookfinder.config import settings

logger = logging.getLogger("bookfinder.integrations.notify")


def push(title: str, message: str, *, click: str | None = None, tags: str = "books") -> None:
    if not settings.ntfy_topic:
        return
    # HTTP headers must be latin-1; the message body can be any UTF-8.
    headers = {"Title": title.encode("latin-1", "replace").decode("latin-1"), "Tags": tags}
    if click:
        headers["Click"] = click
    try:
        httpx.post(
            f"{settings.ntfy_server.rstrip('/')}/{settings.ntfy_topic}",
            content=message.encode(),
            headers=headers,
            timeout=10,
        )
    except httpx.HTTPError as exc:
        logger.warning("ntfy push failed: %s", exc)
