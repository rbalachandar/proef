"""The one place Proef opens a URL.

`urllib` will open `file:`, `ftp:` and any registered custom scheme as readily as `https:`. Every URL Proef opens is built
from configuration or from a model's tool arguments, so a `file:///etc/passwd` must never reach `urlopen`. `open_url` refuses
everything but http(s): plain `http` stays allowed because lab devices (an Opentrons robot, a SiLA server) are on a trusted
LAN and speak it.
"""
from __future__ import annotations

import urllib.request
from typing import Any
from urllib.parse import urlparse

ALLOWED_SCHEMES = ("http", "https")


def check_url(url: str) -> str:
    """The URL, or ValueError when it is not an http(s) URL with a host."""
    parts = urlparse(url)
    if parts.scheme.lower() not in ALLOWED_SCHEMES or not parts.netloc:
        raise ValueError(f"refusing to open {url!r}: only http(s) URLs with a host are allowed")
    return url


def make_request(url: str, *args: Any, **kwargs: Any) -> urllib.request.Request:
    """`urllib.request.Request`, for http(s) URLs only."""
    check_url(url)
    return urllib.request.Request(url, *args, **kwargs)  # noqa: S310  (the scheme was checked just above)


def open_url(req: str | urllib.request.Request, *, timeout: float) -> Any:
    """`urllib.request.urlopen`, for http(s) URLs only. A timeout is required: nothing here may wait forever."""
    check_url(req if isinstance(req, str) else req.full_url)
    return urllib.request.urlopen(req, timeout=timeout)  # noqa: S310  (the scheme was checked just above)


def download(url: str, path: Any, *, timeout: float = 120.0) -> None:
    """Fetch an http(s) URL into a file."""
    with open_url(url, timeout=timeout) as resp, open(path, "wb") as out:
        while chunk := resp.read(1 << 16):
            out.write(chunk)
