"""Structured HTTP request/response trace logging middleware and credential redaction.

`trace_middleware` writes single-line JSON Lines records of incoming HTTP requests and
outgoing responses to `ServerConfig.trace_log_file` when configured (disabled by default).
Trace files are created with `0o600` permissions and rotate automatically at 10 MiB
(keeping 3 backups). Unless `ServerConfig.trace_log_unsafe` is enabled, sensitive headers
(`x-access-token`, `authorization`, `cookie`), query parameters (`signature`, `token`,
`code`), and JSON credential/API-key/secret fields are automatically redacted (`***`).
See `supernote.guides.configuration`.
"""

import asyncio
import contextlib
import json
import logging
import os
import re
import stat
import threading
import time
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any

from aiohttp import web
from aiohttp.web_log import AccessLogger
from yarl import URL

from .config import ServerConfig
from .keys import CONFIG_KEY

__all__ = [
    "ACCESS_LOG_FORMAT",
    "SanitizedAccessLogger",
    "redact_url",
    "sanitize_body",
    "sanitize_headers",
    "trace_middleware",
]

logger = logging.getLogger(__name__)

ACCESS_LOG_FORMAT = '%a %t "%r" %s %b "%{Referer}i" "%{User-Agent}i" (%Tf)'

TRUNCATE_BODY_LOG = 10 * 1024
TRACE_LOG_MAX_BYTES = 10 * 1024 * 1024
TRACE_LOG_BACKUP_COUNT = 3
_TRACE_WRITE_LOCK = threading.Lock()

REDACTED_VALUE = "***"
REDACTED_HEADER_KEYS = frozenset(
    {"x-access-token", "authorization", "cookie", "set-cookie", "channel"}
)
URL_HEADER_KEYS = frozenset({"location", "referer"})
REDACTED_URL_QUERY_KEYS = frozenset(
    {
        "signature",
        "sign",
        "token",
        "access_token",
        "refresh_token",
        "client_secret",
        "code",
    }
)
REDACTED_BODY_KEYS = frozenset(
    {
        "password",
        "oldpassword",
        "newpassword",
        "token",
        "accesstoken",
        "access_token",
        "refreshtoken",
        "refresh_token",
        "client_secret",
        "authorization",
        "randomcode",
        "random_code",
        "validcode",
        "valid_code",
        "sign",
        "code",
        "code_verifier",
        "api_key",
        "apikey",
        "secret",
        "secret_key",
        "webhook_secret",
    }
)
_REDACTED_KEYS_PATTERN = "|".join(re.escape(k) for k in sorted(REDACTED_BODY_KEYS))
_JSON_STRING_SECRET_RE = re.compile(
    rf'(?i)("({_REDACTED_KEYS_PATTERN})"\s*:\s*)"(?:\\.|[^"\\])*(?:"|$)'
)
_FORM_SECRET_RE = re.compile(rf"(?i)((?:^|&)(?:{_REDACTED_KEYS_PATTERN})=)[^&]*")
_JWT_TOKEN_RE = re.compile(r"\beyJ[A-Za-z0-9_-]+\.eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*")
_SN_API_KEY_RE = re.compile(r"\bsn_[0-9a-fA-F]{32}\b")
_REDACTED_URL_KEYS_PATTERN = "|".join(
    re.escape(k) for k in sorted(REDACTED_URL_QUERY_KEYS)
)
_URL_QUERY_SECRET_RE = re.compile(
    rf"(?i)((?:[?&])(?:{_REDACTED_URL_KEYS_PATTERN})=)[^&#\s]*"
)


def _scrub_inline_tokens(text: str) -> str:
    """Scrub inline JWTs and sn_<32_hex> static API keys from freeform text."""
    scrubbed = _JWT_TOKEN_RE.sub(REDACTED_VALUE, text)
    return _SN_API_KEY_RE.sub(REDACTED_VALUE, scrubbed)


def _rotate_trace_file(trace_log_path: Path, backup_count: int) -> None:
    """Rotate trace log files in place (`.2` -> `.3`, `.1` -> `.2`, base -> `.1`)."""
    if backup_count <= 0:
        trace_log_path.unlink(missing_ok=True)
        return
    oldest = trace_log_path.with_name(f"{trace_log_path.name}.{backup_count}")
    oldest.unlink(missing_ok=True)
    for idx in range(backup_count - 1, 0, -1):
        src = trace_log_path.with_name(f"{trace_log_path.name}.{idx}")
        dst = trace_log_path.with_name(f"{trace_log_path.name}.{idx + 1}")
        with contextlib.suppress(FileNotFoundError):
            os.replace(src, dst)
    with contextlib.suppress(FileNotFoundError):
        os.replace(trace_log_path, trace_log_path.with_name(f"{trace_log_path.name}.1"))


def _write_trace_line(trace_log_path: Path, line: str) -> None:
    """Append a single JSONL line under a lock with rotation and `0o600` file permissions."""
    encoded = (line + "\n").encode("utf-8")
    with _TRACE_WRITE_LOCK:
        trace_log_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            st = trace_log_path.lstat()
        except FileNotFoundError:
            st = None
        if st is not None:
            if stat.S_ISLNK(st.st_mode):
                raise OSError(
                    f"Refusing to write trace log through symlink: {trace_log_path}"
                )
            if (
                TRACE_LOG_MAX_BYTES > 0
                and st.st_size > 0
                and st.st_size + len(encoded) > TRACE_LOG_MAX_BYTES
            ):
                _rotate_trace_file(trace_log_path, TRACE_LOG_BACKUP_COUNT)
        # Open and close per write so deleted/recreated files recover cleanly and tests leak no FDs.
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(trace_log_path, flags, 0o600)
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
            file_obj = os.fdopen(fd, "wb")
        except Exception:
            os.close(fd)
            raise
        with file_obj:
            file_obj.write(encoded)


async def _write_trace_log(config: ServerConfig, log_entry: dict[str, Any]) -> None:
    """Write a compact JSONL trace log entry to the configured trace file."""
    if not config.trace_log_file:
        return

    trace_log_path = Path(config.trace_log_file)

    def write_op() -> None:
        try:
            _write_trace_line(trace_log_path, json.dumps(log_entry))
        except (OSError, TypeError, ValueError) as e:
            logger.error(f"Failed to write to trace log: {e}")

    await asyncio.to_thread(write_op)


def try_parse_json(body: str | None) -> Any:
    """Attempt to parse string as JSON, returning original if parsing fails."""
    if not isinstance(body, str):
        return body
    try:
        return json.loads(body)
    except (json.JSONDecodeError, ValueError, TypeError):
        return body


def is_binary_content_type(content_type: str) -> bool:
    """Check if content type is likely binary."""
    binary_types = [
        "application/octet-stream",
        "application/pdf",
        "application/zip",
        "image/",
        "audio/",
        "video/",
    ]
    return any(t in content_type for t in binary_types)


def redact_url(url: URL | str) -> str:
    """Redact sensitive query parameters and inline tokens from a URL."""
    url_str = str(url)
    try:
        u = url if isinstance(url, URL) else URL(url_str)
        if not u.query:
            return _scrub_inline_tokens(url_str)
        query = u.query.copy()
        redacted = False
        for key in list(query.keys()):
            if key.lower() in REDACTED_URL_QUERY_KEYS:
                query[key] = REDACTED_VALUE
                redacted = True
        rendered = str(u.with_query(query)) if redacted else url_str
        return _scrub_inline_tokens(rendered)
    except (ValueError, TypeError):
        fallback = _URL_QUERY_SECRET_RE.sub(rf"\1{REDACTED_VALUE}", url_str)
        return _scrub_inline_tokens(fallback)


def _sanitize_header_value(name: str, value: Any) -> Any:
    """Redact a single HTTP header value based on its header name and content."""
    key_lower = name.lower()
    if key_lower in REDACTED_HEADER_KEYS:
        return REDACTED_VALUE
    if key_lower in URL_HEADER_KEYS and isinstance(value, str):
        return redact_url(value)
    if isinstance(value, str):
        return _scrub_inline_tokens(value)
    return value


def sanitize_headers(headers: Mapping[str, Any]) -> dict[str, Any]:
    """Redact authentication, cookie, channel, and URL-bearing headers case-insensitively."""
    return {k: _sanitize_header_value(k, v) for k, v in headers.items()}


def sanitize_body(body: Any) -> Any:
    """Recursively redact sensitive credentials and tokens from parsed or raw bodies."""
    if isinstance(body, dict):
        return {
            k: (
                REDACTED_VALUE
                if isinstance(k, str)
                and k.lower() in REDACTED_BODY_KEYS
                and v is not None
                else sanitize_body(v)
            )
            for k, v in body.items()
        }
    if isinstance(body, list):
        return [sanitize_body(item) for item in body]
    if isinstance(body, str):
        if body.startswith(("http://", "https://", "/")):
            return redact_url(body)
        redacted = _JSON_STRING_SECRET_RE.sub(rf'\1"{REDACTED_VALUE}"', body)
        redacted = _FORM_SECRET_RE.sub(rf"\1{REDACTED_VALUE}", redacted)
        redacted = _URL_QUERY_SECRET_RE.sub(rf"\1{REDACTED_VALUE}", redacted)
        return _scrub_inline_tokens(redacted)
    return body


def _should_skip_trace_path(path: str, config: ServerConfig) -> bool:
    """Return True for static asset and Prometheus metrics paths excluded from trace logs."""
    return (
        path.startswith("/static/")
        or path == "/metrics"
        or (bool(config.metrics_path) and path == config.metrics_path)
    )


async def _capture_request_body(
    request: web.Request, fallback: str | None = None
) -> str | None:
    """Capture and truncate request body safely after handler execution."""
    if "/api/oss/upload" in request.path:
        return "<multipart upload skipped>"
    if not request.body_exists or request.content_type.startswith("multipart/"):
        return fallback
    content_length = request.content_length
    if content_length is not None and content_length > TRUNCATE_BODY_LOG:
        return f"<Binary or large body omitted: {content_length} bytes>"
    if is_binary_content_type(request.content_type):
        size_label = (
            f"{content_length} bytes" if content_length is not None else "unknown size"
        )
        return f"<Binary or large body omitted: {size_label}>"
    if content_length is None and request.can_read_body:
        return "<Binary or large body omitted: unknown size>"
    try:
        body_bytes = await request.read()
        req_body_str = body_bytes.decode("utf-8", errors="replace")
        if len(req_body_str) > TRUNCATE_BODY_LOG:
            req_body_str = req_body_str[:TRUNCATE_BODY_LOG] + "... (truncated)"
        return req_body_str
    except Exception:
        return fallback or "<error reading body>"


@web.middleware
async def trace_middleware(
    request: web.Request,
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
) -> web.StreamResponse:
    """Middleware that writes HTTP request and response traces to disk."""
    config = request.app[CONFIG_KEY]
    if not config.trace_log_file or _should_skip_trace_path(request.path, config):
        return await handler(request)
    unsafe = config.trace_log_unsafe

    try:
        response = await handler(request)
        req_body_str = await _capture_request_body(request)

        res_body_str = None
        if isinstance(response, web.Response) and response.body:
            if is_binary_content_type(response.content_type):
                res_body_str = "<binary data>"
            else:
                try:
                    if isinstance(response.body, bytes):
                        res_body_str = response.body.decode("utf-8", errors="replace")
                        if len(res_body_str) > TRUNCATE_BODY_LOG:
                            res_body_str = (
                                res_body_str[:TRUNCATE_BODY_LOG] + "... (truncated)"
                            )
                except Exception:
                    res_body_str = "<error reading response>"

        parsed_req_body = try_parse_json(req_body_str)
        parsed_res_body = try_parse_json(res_body_str)
        log_entry = {
            "timestamp": time.time(),
            "request": {
                "method": request.method,
                "url": str(request.url) if unsafe else redact_url(request.url),
                "headers": (
                    dict(request.headers)
                    if unsafe
                    else sanitize_headers(dict(request.headers))
                ),
                "body": parsed_req_body if unsafe else sanitize_body(parsed_req_body),
            },
            "response": {
                "status": response.status,
                "headers": (
                    dict(response.headers)
                    if unsafe
                    else sanitize_headers(dict(response.headers))
                ),
                "body": parsed_res_body if unsafe else sanitize_body(parsed_res_body),
            },
        }
        await _write_trace_log(config, log_entry)
        return response

    except Exception as e:
        logger.exception(f"Error handling request: {e}")
        req_body_str = await _capture_request_body(request, fallback="<unknown>")
        parsed_req_body = try_parse_json(req_body_str)

        log_entry = {
            "timestamp": time.time(),
            "request": {
                "method": request.method,
                "url": str(request.url) if unsafe else redact_url(request.url),
                "headers": (
                    dict(request.headers)
                    if unsafe
                    else sanitize_headers(dict(request.headers))
                ),
                "body": parsed_req_body if unsafe else sanitize_body(parsed_req_body),
            },
            "error": str(e) if unsafe else sanitize_body(str(e)),
            "status": 500,
        }
        await _write_trace_log(config, log_entry)
        raise


class SanitizedAccessLogger(AccessLogger):
    """Aiohttp access logger that redacts sensitive URL query parameters and headers.

    When `ServerConfig.trace_log_unsafe` is `True` on `request.app[CONFIG_KEY]`,
    access log entries are emitted unredacted for debugging.
    """

    def _format_line(
        self,
        request: web.BaseRequest,
        response: web.StreamResponse,
        time: float,
    ) -> list[tuple[str | tuple[str, str], Any]]:
        entries = list(super()._format_line(request, response, time))
        if (
            isinstance(request, web.Request)
            and (config := request.app.get(CONFIG_KEY)) is not None
            and config.trace_log_unsafe
        ):
            return entries

        sanitized: list[tuple[str | tuple[str, str], Any]] = []
        for key, value in entries:
            if key == "first_request_line" and request is not None:
                redacted_path = redact_url(request.path_qs)
                value = (
                    f"{request.method} {redacted_path} "
                    f"HTTP/{request.version.major}.{request.version.minor}"
                )
            elif (
                isinstance(key, tuple)
                and len(key) == 2
                and isinstance(value, str)
                and value != "-"
            ):
                category, header_name = key
                if category in ("request_header", "response_header"):
                    value = _sanitize_header_value(header_name, value)
            sanitized.append((key, value))
        return sanitized
