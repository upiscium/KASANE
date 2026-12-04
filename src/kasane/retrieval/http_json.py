"""Bounded JSON-over-HTTP transport shared by the provider adapters (#68, #82).

Standard library only.  Redirects are not followed, the response size is
bounded, the total time (not only each read) is bounded, the API key travels
only in the ``Authorization`` header and is never put into an exception, and
response bodies are never echoed into errors (they can repeat the request).
Failures map onto the exception types retrieval treats as provider failures:
``TimeoutError``, ``ConnectionError`` and ``RuntimeError``.
"""

from __future__ import annotations

import http.client
import ssl
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

MAX_RESPONSE_BYTES = 1_048_576


@dataclass(frozen=True)
class Endpoint:
    scheme: str
    host: str
    port: int | None
    base_path: str

    @property
    def authority(self) -> str:
        return self.host if self.port is None else f"{self.host}:{self.port}"


def parse_base_url(base_url: str) -> Endpoint:
    """Validate an http(s) base URL without credentials, query or fragment."""

    parts = urlsplit(base_url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("base_url must be an http(s) URL")
    if parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError("base_url must not carry credentials, a query or a fragment")
    return Endpoint(parts.scheme, parts.hostname, parts.port, parts.path.rstrip("/"))


def request(
    endpoint: Endpoint,
    method: str,
    path: str,
    body: bytes | None,
    *,
    api_key: str | None,
    timeout: float,
    label: str,
) -> bytes:
    """One bounded request; returns the response body of a 2xx answer."""

    connection: http.client.HTTPConnection
    if endpoint.scheme == "https":
        connection = http.client.HTTPSConnection(
            endpoint.host,
            endpoint.port,
            timeout=timeout,
            context=ssl.create_default_context(),
        )
    else:
        connection = http.client.HTTPConnection(
            endpoint.host, endpoint.port, timeout=timeout
        )
    headers = {"Accept": "application/json"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    try:
        connection.request(
            method, endpoint.base_path + path, body=body, headers=headers
        )
        response = connection.getresponse()
        data = _read_bounded(response, time.monotonic() + timeout, label)
        status = response.status
    except TimeoutError as error:
        raise TimeoutError(f"{label} timed out") from error
    except (OSError, http.client.HTTPException) as error:
        raise ConnectionError(f"{label} unreachable") from error
    finally:
        connection.close()
    if len(data) > MAX_RESPONSE_BYTES:
        raise RuntimeError(f"{label} response exceeds the size bound")
    if 300 <= status < 400:
        raise RuntimeError(f"{label} redirected (HTTP {status}); not followed")
    if status >= 400:
        # The body is not echoed: it may repeat the input or a credential.
        raise RuntimeError(f"{label} returned HTTP {status}")
    return data


def _read_bounded(
    response: http.client.HTTPResponse, deadline: float, label: str
) -> bytes:
    """Read the body with a size bound AND a total deadline.

    A socket timeout applies per read, so a server that trickles bytes could
    otherwise hold the call open far beyond the requested timeout.
    """

    chunks: list[bytes] = []
    size = 0
    while True:
        if time.monotonic() > deadline:
            raise TimeoutError(f"{label} timed out")
        chunk = response.read1(65536)
        if not chunk:
            return b"".join(chunks)
        size += len(chunk)
        if size > MAX_RESPONSE_BYTES:
            return b"x" * (MAX_RESPONSE_BYTES + 1)
        chunks.append(chunk)
