"""SSRF-hardened outbound HTTPS fetcher for `upload_from_url`.

Downloads a remote document (such as a research paper PDF from arXiv) from a
public `https://` URL directly into memory with bounded size and bounded
redirects, then infers a clean filename from `Content-Disposition`, the final
URL path, and `Content-Type` when the caller omits `file_name`.

Security invariants:
- Only `https://` URLs with no embedded credentials (`user:pass@`) are allowed.
- Every hop (initial URL and every 3xx `Location` target, up to `MAX_REDIRECTS`)
  is validated with `validate_public_host` (closing `aiohttp.TCPConnector`'s
  IP-literal resolver bypass) and fetched through `PublicAddressResolver` with
  `allow_redirects=False`, `trust_env=False`, and `DummyCookieJar()`.
- Response bodies are streamed in chunks and aborted as soon as the byte count
  exceeds `MAX_URL_UPLOAD_BYTES`.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass

import aiohttp
import yarl

from supernote.server.utils.ssrf import (
    PrivateAddressError,
    PublicAddressResolver,
    validate_public_host,
)

__all__ = [
    "MAX_REDIRECTS",
    "MAX_URL_UPLOAD_BYTES",
    "FetchedDocument",
    "InvalidFetchUrlError",
    "RemoteFetchError",
    "RemoteResourceTooLargeError",
    "fetch_public_url",
    "infer_file_name",
    "validate_fetch_url",
]

MAX_URL_UPLOAD_BYTES = 25 * 1024 * 1024  # 25 MiB
MAX_REDIRECTS = 5
_FETCH_TIMEOUT = aiohttp.ClientTimeout(total=30, connect=10, sock_read=15)
_CHUNK_SIZE = 64 * 1024
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_CONTROL_OR_WHITESPACE_RE = re.compile(r"[\x00-\x20\x7f]")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_USER_AGENT = "supernote-server/upload-from-url"

_CONTENT_TYPE_EXTENSIONS: dict[str, str] = {
    "application/pdf": ".pdf",
    "application/epub+zip": ".epub",
    "text/markdown": ".md",
    "text/plain": ".txt",
}
_KNOWN_DOC_EXTENSIONS = frozenset(
    {
        ".pdf",
        ".epub",
        ".md",
        ".txt",
        ".docx",
        ".doc",
        ".png",
        ".jpg",
        ".jpeg",
        ".webp",
        ".note",
    }
)


class _UrlFetchError(Exception):
    """Base error raised when fetching a remote document URL fails."""


class InvalidFetchUrlError(_UrlFetchError):
    """The URL is malformed, uses a forbidden scheme/host, or resolves to a private IP."""


class RemoteResourceTooLargeError(_UrlFetchError):
    """The remote document exceeds the server-side upload size limit."""


class RemoteFetchError(_UrlFetchError):
    """The remote server could not be reached, redirected too many times, or returned an error."""


@dataclass(frozen=True)
class FetchedDocument:
    """In-memory payload and metadata returned by `fetch_public_url`."""

    data: bytes
    """Downloaded raw file bytes."""

    final_url: str
    """Final resolved URL after following any redirects."""

    content_type: str | None = None
    """MIME type reported by the upstream response (without parameters)."""

    disposition_filename: str | None = None
    """Filename parsed from the upstream `Content-Disposition` header, if present."""


def validate_fetch_url(url: str) -> yarl.URL:
    """Validate an outbound fetch URL and return its normalized `yarl.URL` (fragment stripped)."""
    if not url or _CONTROL_OR_WHITESPACE_RE.search(url):
        raise InvalidFetchUrlError(
            "URL must be a non-empty HTTPS URL without whitespace or control characters."
        )
    try:
        parsed = yarl.URL(url)
    except ValueError as err:
        raise InvalidFetchUrlError(f"Invalid URL: {err}") from err

    if parsed.scheme != "https":
        raise InvalidFetchUrlError("Only https:// URLs are allowed.")
    if not parsed.host:
        raise InvalidFetchUrlError("URL must include a hostname.")
    if parsed.raw_user is not None or parsed.raw_password is not None:
        raise InvalidFetchUrlError("URLs with embedded credentials are not allowed.")

    try:
        validate_public_host(parsed.host)
    except PrivateAddressError as err:
        raise InvalidFetchUrlError(str(err)) from err

    return parsed.with_fragment(None)


async def _fetch_with_session(
    session: aiohttp.ClientSession,
    initial_url: yarl.URL,
    *,
    max_bytes: int = MAX_URL_UPLOAD_BYTES,
    validate_hop: Callable[[str], yarl.URL] = validate_fetch_url,
) -> FetchedDocument:
    """Download `initial_url` using `session` with bounded redirects and streaming size cap."""
    current_url = initial_url
    headers = {"User-Agent": _USER_AGENT}

    try:
        for _ in range(MAX_REDIRECTS + 1):
            async with session.get(
                current_url,
                allow_redirects=False,
                headers=headers,
            ) as response:
                if response.status in _REDIRECT_STATUSES:
                    location = response.headers.get("Location")
                    if not location:
                        raise RemoteFetchError(
                            f"Remote server returned HTTP {response.status} without a Location header."
                        )
                    try:
                        next_url = current_url.join(yarl.URL(location))
                    except ValueError as err:
                        raise InvalidFetchUrlError(
                            f"Invalid redirect Location: {err}"
                        ) from err
                    current_url = validate_hop(str(next_url))
                    continue

                if response.status != 200:
                    raise RemoteFetchError(
                        f"Remote server returned HTTP {response.status}."
                    )

                if (
                    response.content_length is not None
                    and response.content_length > max_bytes
                ):
                    raise RemoteResourceTooLargeError(
                        f"Remote document exceeds {max_bytes} bytes limit."
                    )

                chunks: list[bytes] = []
                total = 0
                async for chunk in response.content.iter_chunked(_CHUNK_SIZE):
                    total += len(chunk)
                    if total > max_bytes:
                        raise RemoteResourceTooLargeError(
                            f"Remote document exceeds {max_bytes} bytes limit."
                        )
                    chunks.append(chunk)

                disposition_filename = (
                    response.content_disposition.filename
                    if response.content_disposition is not None
                    else None
                )
                return FetchedDocument(
                    data=b"".join(chunks),
                    final_url=str(current_url),
                    content_type=response.content_type,
                    disposition_filename=disposition_filename,
                )

        raise RemoteFetchError(f"Too many redirects (maximum {MAX_REDIRECTS}).")
    except _UrlFetchError:
        raise
    except aiohttp.InvalidURL as err:
        raise InvalidFetchUrlError(f"Invalid URL: {err}") from err
    except aiohttp.ClientConnectorError as err:
        if isinstance(err.os_error, PrivateAddressError):
            raise InvalidFetchUrlError(str(err.os_error)) from err
        raise RemoteFetchError(f"Could not connect to remote host: {err}") from err
    except (aiohttp.ClientError, TimeoutError) as err:
        raise RemoteFetchError(f"Failed to fetch remote URL: {err}") from err


async def fetch_public_url(
    url: str,
    *,
    max_bytes: int = MAX_URL_UPLOAD_BYTES,
) -> FetchedDocument:
    """Fetch a public HTTPS resource with SSRF protection, bounded redirects, and bounded size."""
    initial_url = validate_fetch_url(url)
    connector = aiohttp.TCPConnector(resolver=PublicAddressResolver())
    async with aiohttp.ClientSession(
        connector=connector,
        timeout=_FETCH_TIMEOUT,
        cookie_jar=aiohttp.DummyCookieJar(),
        trust_env=False,
    ) as session:
        return await _fetch_with_session(session, initial_url, max_bytes=max_bytes)


def _sanitize_candidate_name(raw: str | None) -> str | None:
    """Extract a clean single-segment filename from a header or URL path segment."""
    if not raw:
        return None
    segment = raw.replace("\\", "/").rsplit("/", 1)[-1]
    segment = _CONTROL_CHARS_RE.sub("", segment).strip()
    if not segment or segment in (".", ".."):
        return None
    return segment


def infer_file_name(document: FetchedDocument) -> str:
    """Infer a safe target filename from `Content-Disposition`, final URL path, and `Content-Type`."""
    candidate = _sanitize_candidate_name(document.disposition_filename)
    if candidate is None:
        parts = [part for part in yarl.URL(document.final_url).parts if part != "/"]
        if parts:
            candidate = _sanitize_candidate_name(parts[-1])
    name = candidate or "document"

    content_type = (document.content_type or "").lower()
    expected_ext = _CONTENT_TYPE_EXTENSIONS.get(content_type)
    lower_name = name.lower()
    if expected_ext and not any(
        lower_name.endswith(ext) for ext in _KNOWN_DOC_EXTENSIONS
    ):
        name = f"{name}{expected_ext}"
    return name
