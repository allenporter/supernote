"""CLI subcommands (`supernote cloud`) for interacting with a Supernote Cloud server.

This module implements the `supernote cloud` command group, including authentication (`login`,
`sms-login`, `register`), file operations (`ls`, `mkdir`, `upload`, `download`, `rm`, `mv`, `cp`,
`info`, `recycle`), server-side conversions (`png`, `pdf`), search and AI insights (`search`,
`transcript`, `summary`, `wiki`), schedule tasks (`schedule`), and real-time event streaming (`listen`,
`ping-socket`) via `supernote.client`. See `supernote.cli` and `supernote.guides.cli_reference`.
"""

import argparse
import asyncio
import getpass
import hashlib
import json
import logging
import os
import posixpath
import sys
import time
import traceback
from collections.abc import AsyncGenerator, Coroutine, Generator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path
from typing import Any

from supernote.client import Supernote, extended
from supernote.client.auth import ConstantAuth, FileCacheAuth
from supernote.client.exceptions import SmsVerificationRequired, SupernoteException
from supernote.client.schedule import ScheduleClient
from supernote.client.socket import SupernoteSocketClient
from supernote.client.wiki import WikiClient
from supernote.models.extended import WebSummaryListVO
from supernote.models.socket import (
    DigestMessageTemplate,
    ScheduleMessageTemplate,
    SocketHandshakeParams,
    SocketIoMessageTemplate,
)
from supernote.server.socket_auth import compute_handshake_signature

_server_url_override: ContextVar[str | None] = ContextVar(
    "supernote_server_url_override", default=None
)
_api_key_override: ContextVar[str | None] = ContextVar(
    "supernote_api_key_override", default=None
)


@contextmanager
def server_url_override(url: str | None) -> Generator[None]:
    """Use `url` instead of the cached server URL for sessions in this context.

    This lets a command-wide flag such as `supernote admin --url ...` apply to
    every session created while handling the command, without passing the URL
    through each helper. A `None` URL keeps the cached server URL.
    """
    token = _server_url_override.set(url)
    try:
        yield
    finally:
        _server_url_override.reset(token)


@contextmanager
def api_key_override(api_key: str | None) -> Generator[None]:
    """Use `api_key` instead of cached credentials for sessions in this context."""
    token = _api_key_override.set(api_key)
    try:
        yield
    finally:
        _api_key_override.reset(token)


def _run_cloud(args: argparse.Namespace, coro: Coroutine[Any, Any, None]) -> None:
    """Run a cloud coroutine, honoring `--url` and `--api-key` overrides."""
    with (
        server_url_override(getattr(args, "url", None)),
        api_key_override(getattr(args, "api_key", None)),
    ):
        asyncio.run(coro)


def load_cached_auth() -> tuple[ConstantAuth | FileCacheAuth, str]:
    """Load credentials from context overrides, environment variables, or disk cache.

    The server URL is taken from an active `server_url_override`, `SUPERNOTE_URL`,
    or the cached credentials. The API key is taken from an active
    `api_key_override` or `SUPERNOTE_API_KEY`.
    """
    url = _server_url_override.get() or os.environ.get("SUPERNOTE_URL")
    api_key = _api_key_override.get() or os.environ.get("SUPERNOTE_API_KEY")
    cache_path = os.path.expanduser("~/.cache/supernote.pkl")

    if api_key:
        if not url and os.path.exists(cache_path):
            url = FileCacheAuth(cache_path).get_host()
        if not url:
            print(
                "Error: Server URL required when using an API key "
                "(pass --url or set SUPERNOTE_URL)."
            )
            sys.exit(1)
        return ConstantAuth(api_key), url

    if not os.path.exists(cache_path) and not url:
        print(f"Error: No cached credentials found at {cache_path}")
        print(
            "Please run 'supernote cloud login --url <URL> <EMAIL>' "
            "or set SUPERNOTE_API_KEY and SUPERNOTE_URL."
        )
        sys.exit(1)

    auth = FileCacheAuth(cache_path)
    if not url:
        url = auth.get_host()
        if not url:
            print("Error: No server URL found in cached credentials.")
            print("Please run 'supernote cloud login --url <URL> <EMAIL>' first.")
            sys.exit(1)

    return auth, url


@asynccontextmanager
async def create_session() -> AsyncGenerator[Supernote]:
    """Initialize Supernote session with API key or cached credentials."""
    auth, url = load_cached_auth()
    async with Supernote.from_auth(auth, host=url) as sn:
        yield sn


def setup_logging(verbose: bool = False) -> None:
    """Setup logging configuration."""
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        stream=sys.stdout,
    )
    # Enable debug logging for cloud modules and aiohttp
    if verbose:
        logging.getLogger("supernote").setLevel(logging.DEBUG)
        logging.getLogger("aiohttp").setLevel(logging.DEBUG)


async def async_cloud_login(
    email: str, password: str, url: str, verbose: bool = False
) -> None:
    """Perform cloud login with detailed debugging output.

    Args:
        email: User email/account
        password: User password
        url: Server URL (e.g. http://localhost:8080)
        verbose: Enable verbose HTTP logging
    """
    setup_logging(verbose)

    print("=" * 80)
    print("Supernote Cloud Login Debugging Tool")
    print("=" * 80)
    print(f"Email: {email}")
    print(f"URL: {url}")
    print(
        f"Verbose Mode: {'ENABLED' if verbose else 'DISABLED (use -v or --verbose for detailed logs)'}"
    )
    print("=" * 80)
    print()

    try:
        # Step 1: Login
        print("Step 1: Starting login flow...")
        print("  - This will get CSRF token")
        print("  - Call token endpoint")
        print("  - Get random code")
        print("  - Encode password")
        print("  - Submit login request")
        print()

        try:
            sn = await Supernote.login(email, password, host=url)
        except SmsVerificationRequired as err:
            sn = await _handle_sms_verification(email, url, err)

        async with sn:
            access_token = sn.token
            if not access_token:
                raise SupernoteException(
                    "Login succeeded without returning an access token."
                )
            print("✓ Login successful!")
            print(
                f"Access Token: {access_token[:20]}..."
                if len(access_token) > 20
                else access_token
            )
            print()

            # Save token to cache
            cache_path = os.path.expanduser("~/.cache/supernote.pkl")
            print(f"Saving credentials to {cache_path}...")
            auth = FileCacheAuth(cache_path)
            auth.save_credentials(access_token, url)
            print("✓ Credentials saved!")
            print()

            await _run_login_sanity_tests(sn)

    except SupernoteException as err:
        print()
        print("=" * 80)
        print(f"✗ Error during login flow: {err}")
        print("=" * 80)
        if verbose:
            traceback.print_exc()
        sys.exit(1)
    except Exception as err:
        print()
        print("=" * 80)
        print(f"✗ Unexpected error: {err}")
        print("=" * 80)
        if verbose:
            traceback.print_exc()
        sys.exit(1)


async def _handle_sms_verification(
    email: str, url: str, err: SmsVerificationRequired
) -> Supernote:
    """Handle SMS verification flow."""
    async with Supernote(host=url) as temp_sn:
        print()
        print("!" * 80)
        print("SMS Verification Required")
        print("!" * 80)
        print(f"Message: {err}")
        print("The server has sent an SMS verification code to your phone.")
        print()

        print("Requesting SMS verification code...")
        await temp_sn.login_client.request_sms_code(email)
        print("SMS code requested successfully.")
        print()

        code = input("Enter verification code: ").strip()
        print()
        print("Submitting verification code...")

        access_token = await temp_sn.login_client.sms_login(email, code, err.timestamp)
        # Create authenticated session
        return temp_sn.with_auth(ConstantAuth(access_token))


async def _run_login_sanity_tests(sn: Supernote) -> None:
    """Run basic functionality tests after login."""
    print("Step 3: Testing basic functionality...")

    # Test 1: Query user
    print("  Test 1: Querying user information...")
    try:
        user_resp = await sn.web.query_user()
        print("  ✓ User query successful!")
        print(f"    - User Name: {user_resp.user_name}")
        print(f"    - Email: {user_resp.email}")
        print(f"    - Country Code: {user_resp.country_code}")
        if user_resp.file_server:
            print(f"    - File Server: {user_resp.file_server}")
    except SupernoteException as err:
        print(f"  ✗ User query failed: {err}")
    print()

    # Test 2: Listing files
    print("  Test 2: Listing files in root directory...")
    try:
        list_resp = await sn.device.list_folder("/")
        print("  ✓ File list successful!")
        files = list_resp.entries
        print(f"    - Files count: {len(files)}")

        if files:
            print("    - First few files:")
            for file in files[:5]:
                folder_marker = "📁" if file.tag == "folder" else "📄"
                print(f"      {folder_marker} {file.name} (ID: {file.id})")
        else:
            print("    - No files found")
    except SupernoteException as err:
        print(f"  ✗ File list failed: {err}")
    print()

    print("=" * 80)
    print("All tests completed successfully!")
    print("=" * 80)


def subcommand_cloud_login(args) -> None:
    """Handler for cloud-login subcommand."""
    password = args.password
    if not password:
        password = getpass.getpass(f"Password for {args.email}: ")

    asyncio.run(async_cloud_login(args.email, password, args.url, args.verbose))


async def async_cloud_ls(path: str, verbose: bool = False) -> None:
    """List files in Supernote Cloud using cached credentials."""
    setup_logging(verbose)

    try:
        async with create_session() as sn:
            print(f"Using server: {sn.client.host}")

            print(f"Listing files in {path}...")
            list_resp = await sn.device.list_folder(path)
            files = list_resp.entries

            print(f"Total files: {len(files)}")
            if files:
                for file in files:
                    folder_marker = "📁" if file.tag == "folder" else "📄"
                    print(f"{folder_marker} {file.name} (ID: {file.id})")

    except SupernoteException as err:
        print(f"Error: {err}")
        if verbose:
            traceback.print_exc()
        sys.exit(1)
    except Exception as err:
        print(f"Unexpected error: {err}")
        if verbose:
            traceback.print_exc()
        sys.exit(1)


def subcommand_cloud_ls(args: argparse.Namespace) -> None:
    """Handler for cloud-ls subcommand."""
    _run_cloud(args, async_cloud_ls(args.path, args.verbose))


async def async_cloud_upload(
    local_path: str, remote_path: str, verbose: bool = False
) -> None:
    """Upload a file to Supernote Cloud."""
    setup_logging(verbose)

    if not os.path.exists(local_path):
        print(f"Error: Local file not found: {local_path}")
        sys.exit(1)

    try:
        with open(local_path, "rb") as f:
            content = f.read()

        async with create_session() as sn:
            print(f"Uploading {local_path} to {remote_path}...")
            await sn.device.upload_content(remote_path, content)
            print("✓ Upload successful!")
    except SupernoteException as err:
        print(f"Error: {err}")
        sys.exit(1)


def _split_document_upload_target(
    remote_path: str | None, local_path: str, fmt: str
) -> tuple[str, str | None]:
    """Resolve `(directory_path, file_name)` for `POST /api/extended/files/upload`."""
    default_name = (
        os.path.basename(local_path) if fmt == "raw" and local_path != "-" else None
    )
    if not remote_path:
        return "/INBOX", default_name
    if remote_path.endswith("/"):
        return remote_path.rstrip("/") or "/", default_name
    parent, name = posixpath.split(remote_path)
    return parent or "/", name or default_name


def _read_utf8_input(local_path: str, *, binary_hint: bool = False) -> str:
    """Read UTF-8 text from a local file or stdin (`-`), exiting cleanly on I/O or decode errors."""
    try:
        if local_path == "-":
            return sys.stdin.read()
        if not os.path.isfile(local_path):
            print(f"Error: Local file not found: {local_path}")
            sys.exit(1)
        return Path(local_path).read_text(encoding="utf-8")
    except UnicodeDecodeError:
        source_label = "stdin" if local_path == "-" else local_path
        hint = " (omit --format for binary uploads)" if binary_hint else ""
        print(f"Error: {source_label} is not valid UTF-8 text{hint}.")
        sys.exit(1)
    except OSError as err:
        print(f"Error reading {local_path}: {err}")
        sys.exit(1)


async def async_cloud_upload_document(
    local_path: str,
    remote_path: str | None = None,
    *,
    format: str = "raw",
    title: str | None = None,
    author: str | None = None,
    overwrite: bool = False,
    verbose: bool = False,
) -> None:
    """Upload UTF-8 text or Markdown (verbatim or rendered to EPUB, PDF, or `.note`)."""
    setup_logging(verbose)
    content = _read_utf8_input(local_path, binary_hint=True)

    directory_path, file_name = _split_document_upload_target(
        remote_path, local_path, format
    )
    resolved_title = (
        title
        if title is not None
        else (
            Path(local_path).stem
            if format != "raw" and file_name is None and local_path != "-"
            else None
        )
    )

    try:
        async with create_session() as sn:
            extended_client = extended.ExtendedClient(sn.client)
            source_label = "stdin" if local_path == "-" else local_path
            print(f"Uploading {source_label} to {directory_path} (format={format})...")
            res = await extended_client.upload_document(
                content,
                directory_path=directory_path,
                file_name=file_name,
                format=format,
                title=resolved_title,
                author=author,
                overwrite=overwrite,
            )
            if res.file is not None:
                print(f"✓ Uploaded {res.file.path} ({res.file.size} bytes)")
            else:
                print("✓ Upload successful!")
    except SupernoteException as err:
        print(f"Error: {err}")
        sys.exit(1)


def subcommand_cloud_upload(args: argparse.Namespace) -> None:
    """Handler for cloud-upload subcommand."""
    if args.format is not None or args.local_path == "-":
        _run_cloud(
            args,
            async_cloud_upload_document(
                args.local_path,
                args.remote_path,
                format=args.format or "raw",
                title=args.title,
                author=args.author,
                overwrite=args.overwrite,
                verbose=args.verbose,
            ),
        )
        return

    if args.title is not None or args.author is not None or args.overwrite:
        print(
            "Error: --title, --author, and --overwrite require --format "
            "(or '-' for stdin)."
        )
        sys.exit(2)

    # If remote_path is not provided, use the same filename in the root directory
    remote_path = args.remote_path
    if not remote_path:
        remote_path = "/" + os.path.basename(args.local_path)
    # If remote_path is a directory (ends with /), append the local filename
    elif remote_path.endswith("/"):
        remote_path += os.path.basename(args.local_path)

    _run_cloud(args, async_cloud_upload(args.local_path, remote_path, args.verbose))


async def async_cloud_append(
    remote_path: str,
    local_path: str,
    *,
    verbose: bool = False,
) -> None:
    """Append Markdown page(s) from a local file or stdin (`-`) onto an existing cloud `.note`."""
    setup_logging(verbose)
    content = _read_utf8_input(local_path)

    try:
        async with create_session() as sn:
            info = await sn.device.query_by_path(remote_path, equipment_no="CLI")
            if not info.entries_vo:
                print(f"Error: File not found: {remote_path}")
                sys.exit(1)

            file_id = int(info.entries_vo.id)
            extended_client = extended.ExtendedClient(sn.client)
            source_label = "stdin" if local_path == "-" else local_path
            print(f"Appending {source_label} to {remote_path}...")
            res = await extended_client.append_notebook_pages(file_id, content)
            dest = res.file.path if res.file is not None else remote_path
            page_word = "page" if res.pages_added == 1 else "pages"
            print(
                f"✓ Appended {res.pages_added} {page_word} to {dest} "
                f"(total: {res.total_pages} pages)"
            )
    except SupernoteException as err:
        print(f"Error: {err}")
        sys.exit(1)


def subcommand_cloud_append(args: argparse.Namespace) -> None:
    """Handler for cloud-append subcommand."""
    _run_cloud(
        args,
        async_cloud_append(args.remote_path, args.local_path, verbose=args.verbose),
    )


async def async_cloud_download(
    remote_path: str, local_path: str, verbose: bool = False
) -> None:
    """Download a file from Supernote Cloud."""
    setup_logging(verbose)

    try:
        async with create_session() as sn:
            print(f"Downloading {remote_path} to {local_path}...")
            content = await sn.device.download_content(path=remote_path)

            with open(local_path, "wb") as f:
                f.write(content)
            print(f"✓ Downloaded to {local_path}")
    except SupernoteException as err:
        print(f"Error: {err}")
        sys.exit(1)


def subcommand_cloud_download(args: argparse.Namespace) -> None:
    """Handler for cloud-download subcommand."""
    local_path = args.local_path
    if not local_path:
        local_path = os.path.basename(args.remote_path)
    elif os.path.isdir(local_path):
        local_path = os.path.join(local_path, os.path.basename(args.remote_path))

    _run_cloud(args, async_cloud_download(args.remote_path, local_path, args.verbose))


async def async_cloud_mkdir(path: str, verbose: bool = False) -> None:
    """Create a folder in Supernote Cloud."""
    setup_logging(verbose)

    try:
        async with create_session() as sn:
            print(f"Creating folder: {path}...")
            await sn.device.create_folder(path, equipment_no="WEB")
            print("✓ Folder created successfully!")
    except SupernoteException as err:
        print(f"Error: {err}")
        sys.exit(1)


def subcommand_cloud_mkdir(args: argparse.Namespace) -> None:
    """Handler for cloud-mkdir subcommand."""
    _run_cloud(args, async_cloud_mkdir(args.path, args.verbose))


async def async_cloud_rm(path: str, verbose: bool = False) -> None:
    """Remove a file or folder from Supernote Cloud."""
    setup_logging(verbose)

    try:
        async with create_session() as sn:
            print(f"Removing {path}...")
            await sn.device.delete_by_path(path)
            print("✓ Removed successfully!")
    except SupernoteException as err:
        print(f"Error: {err}")
        sys.exit(1)


async def async_cloud_insights(path: str, verbose: bool = False) -> None:
    """Show AI insights for a file in Supernote Cloud."""
    setup_logging(verbose)

    try:
        async with create_session() as sn:
            print(f"Resolving path: {path}...")
            # Query by path to get ID
            info = await sn.device.query_by_path(path, equipment_no="CLI")
            if not info.entries_vo:
                print(f"Error: File not found: {path}")
                sys.exit(1)

            file_id = int(info.entries_vo.id)
            print(f"Fetching insights for {info.entries_vo.name} (ID: {file_id})...")

            # Using the extended client to list summaries
            extended_client = extended.ExtendedClient(sn.client)
            summaries_vo: WebSummaryListVO = await extended_client.list_summaries(
                file_id
            )
            summaries = summaries_vo.summary_do_list

            if not summaries:
                print(
                    "No insights found. The note might still be processing or Gemini is not configured."
                )
                return

            print("\n" + "=" * 40)
            print(" AI INSIGHTS & SYNCHRONIZED SYNTHESIS")
            print("=" * 40 + "\n")

            # Sort by creation time desc
            sorted_summaries = sorted(
                summaries, key=lambda x: x.creation_time or 0, reverse=True
            )

            for item in sorted_summaries:
                source = item.data_source or "AI Synthesis"
                date_str = ""
                if item.creation_time:
                    date_str = f" ({datetime.fromtimestamp(item.creation_time / 1000).strftime('%Y-%m-%d %H:%M')})"

                # Use blue color for header if in TTY
                header = f"[{source.upper()}]{date_str}"
                if sys.stdout.isatty():
                    print(f"\033[1;34m{header}\033[0m")
                else:
                    print(header)

                print("-" * len(header))
                print(item.content)
                print("\n")

    except SupernoteException as err:
        print(f"Error: {err}")
        sys.exit(1)
    except Exception as err:
        print(f"Unexpected error: {err}")
        if verbose:
            traceback.print_exc()
        sys.exit(1)


def subcommand_cloud_rm(args: argparse.Namespace) -> None:
    """Handler for cloud-rm subcommand."""
    _run_cloud(args, async_cloud_rm(args.path, args.verbose))


def subcommand_cloud_insights(args: argparse.Namespace) -> None:
    """Handler for cloud-insights subcommand."""
    _run_cloud(args, async_cloud_insights(args.path, args.verbose))


async def async_cloud_search(
    query: str,
    top_n: int = 5,
    name_filter: str | None = None,
    after: str | None = None,
    before: str | None = None,
    verbose: bool = False,
) -> None:
    """Perform semantic search."""
    setup_logging(verbose)
    try:
        async with create_session() as sn:
            extended_client = extended.ExtendedClient(sn.client)
            resp = await extended_client.search(
                query=query,
                top_n=top_n,
                name_filter=name_filter,
                date_after=after,
                date_before=before,
            )
            if not resp.results:
                print("No results found.")
                return

            print(f"\nSemantic Search Results for: '{query}'")
            print("=" * 60)
            for i, res in enumerate(resp.results, 1):
                score_pct = f"{res.score * 100:.1f}%"
                date_str = f" [{res.date}]" if res.date else ""
                print(
                    f"\n{i}. \033[1;36m{res.file_name}\033[0m (Page {res.page_index + 1}){date_str}"
                )
                print(f"   Relevance: \033[1;32m{score_pct}\033[0m")
                print("   ---")
                # Indent the text preview
                preview = res.text_preview.replace("\n", "\n   ")
                print(f"   {preview}")
            print("\n" + "=" * 60)
    except SupernoteException as err:
        print(f"Error: {err}")
        sys.exit(1)
    except Exception as err:
        print(f"Unexpected error: {err}")
        if verbose:
            traceback.print_exc()
        sys.exit(1)


def subcommand_cloud_search(args: argparse.Namespace) -> None:
    """Handler for cloud-search subcommand."""
    _run_cloud(
        args,
        async_cloud_search(
            args.query,
            args.top_n,
            args.name_filter,
            args.after,
            args.before,
            args.verbose,
        ),
    )


def _format_socket_event_item(
    item: SocketIoMessageTemplate | ScheduleMessageTemplate | DigestMessageTemplate,
) -> list[str]:
    """Format a Socket.IO push notification payload item for CLI display."""
    lines = [f"  - Action: {item.message_type or 'UNKNOWN'}"]
    if item.equipment_no:
        lines.append(f"    Equipment: {item.equipment_no}")
    if isinstance(item, SocketIoMessageTemplate):
        if item.id is not None:
            lines.append(f"    Item ID: {item.id}")
        if item.file_type:
            lines.append(f"    File Type: {item.file_type}")
        name = item.new_name or item.original_name
        if name:
            lines.append(f"    File Name: {name}")
        path = item.new_path or item.original_path
        if path:
            lines.append(f"    File Path: {path}")
    elif isinstance(item, ScheduleMessageTemplate):
        if item.task_list_id:
            lines.append(f"    Task List ID: {item.task_list_id}")
        if item.task_id:
            lines.append(f"    Task ID: {item.task_id}")
    elif isinstance(item, DigestMessageTemplate):
        if item.data_type:
            lines.append(f"    Data Type: {item.data_type}")
        if item.id is not None:
            lines.append(f"    Item ID: {item.id}")
        if item.summary_group_id:
            lines.append(f"    Summary Group ID: {item.summary_group_id}")
        if item.summary_id:
            lines.append(f"    Summary ID: {item.summary_id}")
        if item.file_id is not None:
            lines.append(f"    File ID: {item.file_id}")
    return lines


async def async_cloud_socket(
    duration: float = 10.0,
    conn_type: str = "ANDROID",
    verbose: bool = False,
) -> None:
    """Connect to Socket.IO real-time server, verify heartbeat, and listen for events."""
    setup_logging(verbose)
    try:
        auth_data, base_url = load_cached_auth()
        token = await auth_data.async_get_access_token()

        random_val = str(int(time.time() * 1000))
        sign = compute_handshake_signature(token, conn_type, random_val)

        params = SocketHandshakeParams(
            token=token,
            type=conn_type,
            random=random_val,
            sign=sign,
        )

        print(f"Connecting to Socket.IO server at {base_url}...")
        print(
            f"  Handshake parameters: type='{conn_type}', random='{random_val}', sign='{sign[:8]}...'"
        )

        socket_client = SupernoteSocketClient(base_url)
        await socket_client.connect(params)
        print("\033[1;32m[SUCCESS] Connected to Socket.IO real-time server!\033[0m")

        # Test heartbeat ping
        print("\nTesting heartbeat ping (ratta_ping)...")
        try:
            await socket_client.ping(timeout=3.0)
            print("  Ping: \033[1;32mOK (Received response)\033[0m")
        except Exception as err:
            print(f"  Ping failed: {err}")

        # Test status check
        print("Testing status check (ClientMessage status)...")
        try:
            await socket_client.check_status(timeout=3.0)
            print("  Status check: \033[1;32mOK (Received status confirmation)\033[0m")
        except Exception as err:
            print(f"  Status check failed: {err}")

        if duration > 0:
            print(
                f"\nListening for Socket.IO push events for {duration} seconds (Press Ctrl+C to stop)..."
            )
        else:
            print(
                "\nListening for Socket.IO push events indefinitely (Press Ctrl+C to stop)..."
            )
        print("=" * 60)

        async def _listen_loop() -> None:
            async for msg in socket_client.messages():
                print(
                    f"\n\033[1;34m[SOCKET EVENT]\033[0m Code: {msg.code}, Type: {msg.msg_type}, Msg: {msg.msg}"
                )
                if msg.data:
                    for item in msg.data:
                        for line in _format_socket_event_item(item):
                            print(line)

        try:
            if duration > 0:
                await asyncio.wait_for(_listen_loop(), timeout=duration)
            else:
                await _listen_loop()
        except asyncio.TimeoutError:
            print(f"\nCompleted listening duration of {duration} seconds.")
        except KeyboardInterrupt:
            print("\nListening stopped by user.")
        finally:
            await socket_client.disconnect()
            print("Disconnected cleanly from Socket.IO server.")

    except SupernoteException as err:
        print(f"Error: {err}")
        sys.exit(1)
    except Exception as err:
        print(f"Unexpected error: {err}")
        if verbose:
            traceback.print_exc()
        sys.exit(1)


def subcommand_cloud_socket(args: argparse.Namespace) -> None:
    """Handler for cloud-socket subcommand."""
    _run_cloud(
        args,
        async_cloud_socket(
            duration=args.duration,
            conn_type=args.type,
            verbose=args.verbose,
        ),
    )


async def async_cloud_keys_list(verbose: bool = False) -> None:
    """List active static Bearer API keys for the logged-in user."""
    setup_logging(verbose)
    try:
        async with create_session() as sn:
            resp = await sn.extended.list_api_keys()
            if not resp.keys:
                print("No active API keys.")
                return
            print(
                f"{'ID':<18} {'Name':<24} {'Prefix':<18} "
                f"{'Created':<18} {'Last Used':<18} {'Expires':<18}"
            )
            print("-" * 116)
            for key in resp.keys:
                created_str = datetime.fromtimestamp(key.created_at).strftime(
                    "%Y-%m-%d %H:%M"
                )
                last_used_str = (
                    datetime.fromtimestamp(key.last_used_at).strftime("%Y-%m-%d %H:%M")
                    if key.last_used_at
                    else "Never"
                )
                expires_str = (
                    datetime.fromtimestamp(key.expires_at).strftime("%Y-%m-%d %H:%M")
                    if key.expires_at
                    else "Never"
                )
                print(
                    f"{key.id:<18} {key.name:<24} {key.key_prefix:<18} "
                    f"{created_str:<18} {last_used_str:<18} {expires_str:<18}"
                )
    except SupernoteException as err:
        print(f"Error: {err}")
        sys.exit(1)


async def async_cloud_keys_create(
    name: str,
    expires_days: int | None = None,
    verbose: bool = False,
) -> None:
    """Create a new static Bearer API key for the logged-in user."""
    setup_logging(verbose)
    try:
        async with create_session() as sn:
            created = await sn.extended.create_api_key(
                name, expires_in_days=expires_days
            )
            print(f"✓ Created API key '{created.name}' (ID: {created.id})")
            print(f"API Key: {created.key}")
            if created.expires_at:
                expires_str = datetime.fromtimestamp(created.expires_at).strftime(
                    "%Y-%m-%d %H:%M"
                )
                print(f"Expires: {expires_str}")
            print("Save this key now — it will not be shown again.")
    except SupernoteException as err:
        print(f"Error: {err}")
        sys.exit(1)


async def async_cloud_keys_revoke(key_id: str, verbose: bool = False) -> None:
    """Revoke an existing static Bearer API key by ID."""
    setup_logging(verbose)
    try:
        async with create_session() as sn:
            await sn.extended.delete_api_key(key_id)
            print(f"✓ Revoked API key {key_id}")
    except SupernoteException as err:
        print(f"Error: {err}")
        sys.exit(1)


def subcommand_cloud_keys_list(args: argparse.Namespace) -> None:
    """Handler for cloud keys list subcommand."""
    _run_cloud(args, async_cloud_keys_list(verbose=args.verbose))


def subcommand_cloud_keys_create(args: argparse.Namespace) -> None:
    """Handler for cloud keys create subcommand."""
    _run_cloud(
        args,
        async_cloud_keys_create(
            args.name,
            expires_days=getattr(args, "expires_days", None),
            verbose=args.verbose,
        ),
    )


def subcommand_cloud_keys_revoke(args: argparse.Namespace) -> None:
    """Handler for cloud keys revoke subcommand."""
    _run_cloud(args, async_cloud_keys_revoke(args.key_id, verbose=args.verbose))


async def async_cloud_wiki_diagnostics(
    as_json: bool = False, verbose: bool = False
) -> None:
    """Show per-notebook OCR vs. wiki citation coverage."""
    setup_logging(verbose)
    try:
        async with create_session() as sn:
            notebooks = await WikiClient(sn.client).get_diagnostics()
            if as_json:
                print(json.dumps([nb.to_dict() for nb in notebooks], indent=2))
                return
            if not notebooks:
                print("No transcribed notebooks found.")
                return
            print(
                f"{'File ID':<10}  {'Cited/OCR':>9}  {'Pct':>4}  {'Avg Chars':>9}  {'Notebook':<30}  Cited Wiki Pages"
            )
            print("-" * 92)
            for nb in notebooks:
                pct = round((nb.cited_pages / max(1, nb.ocr_pages)) * 100)
                ratio = f"{nb.cited_pages}/{nb.ocr_pages}"
                slugs = ", ".join(nb.cited_slugs[:5])
                if len(nb.cited_slugs) > 5:
                    slugs += f" (+{len(nb.cited_slugs) - 5} more)"
                print(
                    f"{nb.file_id:<10}  {ratio:>9}  {pct:>3}%  {nb.avg_chars_per_page:>9}  {nb.file_name:<30}  {slugs or '-'}"
                )
    except SupernoteException as err:
        print(f"Error: {err}")
        sys.exit(1)


async def async_cloud_wiki_dry_run(
    file_id: int | None = None,
    start_date: str | None = None,
    offset_pages: int = 0,
    max_pages: int = 8,
    as_json: bool = False,
    verbose: bool = False,
) -> None:
    """Run the production wiki compile pipeline read-only on a page slice."""
    setup_logging(verbose)
    try:
        async with create_session() as sn:
            report = await WikiClient(sn.client).dry_run_compile(
                file_id=file_id,
                start_date=start_date,
                offset_pages=offset_pages,
                max_pages=max_pages,
            )
            if as_json:
                print(json.dumps(report.to_dict(), indent=2))
                return
            print(
                f"Dry-run compile: {len(report.pages_sent)} page(s) sent, "
                f"{len(report.candidate_slugs)} candidate wiki page(s), "
                f"{len(report.ops)} op(s), "
                f"{report.lint_proposals_count} lint proposal(s) "
                f"({report.elapsed_ms} ms)"
            )
            if report.pages_sent:
                print("\nPages sent:")
                for page in report.pages_sent:
                    snippet = " ".join(page.snippet.split())
                    print(
                        f"  [{page.source_id or '?'}] {page.page_date or 'undated':<10} "
                        f"{page.file_path} p.{page.page_index} ({page.chars} chars) — {snippet}"
                    )
            else:
                print("\nNo matching OCR pages found for the selected slice.")
            if report.candidate_slugs:
                print(f"\nCandidate wiki pages: {', '.join(report.candidate_slugs)}")
            if report.ops:
                print("\nPlanned ops:")
                for op in report.ops:
                    status = f"DROP:{op.drop_reason}" if op.drop_reason else "KEEP"
                    print(
                        f"  [{status}] {op.slug} ({op.page_kind}) — {op.title} ({op.body_chars} chars)"
                    )
                    if op.summary:
                        print(f"      summary: {op.summary}")
                    if op.resolved_source_keys:
                        print(
                            f"      resolved refs: {', '.join(op.resolved_source_keys)}"
                        )
                    if op.dropped_source_keys:
                        print(
                            f"      dropped refs:  {', '.join(op.dropped_source_keys)}"
                        )
            elif report.pages_sent:
                print("\nPlanned ops: (none — LLM returned 0 page_ops)")
    except SupernoteException as err:
        print(f"Error: {err}")
        sys.exit(1)


def subcommand_cloud_wiki_diagnostics(args: argparse.Namespace) -> None:
    """Handler for cloud wiki diagnostics subcommand."""
    _run_cloud(
        args,
        async_cloud_wiki_diagnostics(as_json=args.json, verbose=args.verbose),
    )


def subcommand_cloud_wiki_dry_run(args: argparse.Namespace) -> None:
    """Handler for cloud wiki dry-run subcommand."""
    _run_cloud(
        args,
        async_cloud_wiki_dry_run(
            file_id=args.file_id,
            start_date=args.start_date,
            offset_pages=args.offset,
            max_pages=args.max_pages,
            as_json=args.json,
            verbose=args.verbose,
        ),
    )


async def async_cloud_ai_status(
    as_json: bool = False,
    verbose: bool = False,
) -> None:
    """Show active AI role models configured on the server."""
    setup_logging(verbose)
    try:
        async with create_session() as sn:
            status = await sn.extended.get_ai_status()
            if as_json:
                print(json.dumps(status.to_dict(), indent=2))
                return
            for label, enabled, model in (
                ("OCR", status.ocr_enabled, status.ocr_model),
                ("Summary", status.summary_enabled, status.summary_model),
                ("Embedding", status.vector_search_enabled, status.embedding_model),
                ("Text", status.text_enabled, status.text_model),
            ):
                state = model if enabled and model else "(disabled)"
                print(f"{label:<10} {state}")
    except SupernoteException as err:
        print(f"Error: {err}")
        sys.exit(1)


async def async_cloud_ai_models(
    as_json: bool = False,
    verbose: bool = False,
) -> None:
    """Discover available AI models across configured providers (admin-only)."""
    setup_logging(verbose)
    try:
        async with create_session() as sn:
            resp = await sn.extended.get_ai_models()
            if as_json:
                print(json.dumps(resp.to_dict(), indent=2))
                return
            if not resp.providers:
                print("No configured AI providers found.")
                return
            for provider in resp.providers:
                caps = ", ".join(provider.capabilities) or "none"
                print(f"{provider.name} ({provider.provider_type}) [{caps}]")
                if provider.error:
                    print(f"  error: {provider.error}")
                elif not provider.models:
                    print("  (no models returned)")
                else:
                    for model_id in provider.models:
                        print(f"  - {model_id}")
    except SupernoteException as err:
        print(f"Error: {err}")
        sys.exit(1)


def subcommand_cloud_ai_status(args: argparse.Namespace) -> None:
    """Handler for cloud ai status subcommand."""
    _run_cloud(
        args,
        async_cloud_ai_status(as_json=args.json, verbose=args.verbose),
    )


def subcommand_cloud_ai_models(args: argparse.Namespace) -> None:
    """Handler for cloud ai models subcommand."""
    _run_cloud(
        args,
        async_cloud_ai_models(as_json=args.json, verbose=args.verbose),
    )


async def async_cloud_seed(
    url: str = "http://127.0.0.1:8080",
    email: str = "debug@example.com",
    password: str = "password",
    verbose: bool = False,
) -> None:
    """Populate development server with sample notes and schedule tasks."""

    if verbose:
        logging.basicConfig(level=logging.DEBUG)

    print(f"==> Connecting to server at {url}...")
    try:
        sn = await Supernote.login(email, password, host=url)
    except Exception:
        print(f"User {email} not found, attempting registration via AdminClient...")
        import aiohttp  # noqa: PLC0415

        from supernote.client.admin import AdminClient  # noqa: PLC0415
        from supernote.client.client import Client  # noqa: PLC0415

        async with aiohttp.ClientSession() as session:
            admin_client = AdminClient(Client(session, host=url))
            password_md5 = hashlib.md5(password.encode("utf-8")).hexdigest()
            await admin_client.register(email, password_md5, "Debug User")
        sn = await Supernote.login(email, password, host=url)

    async with sn:
        print(f"✓ Logged in as {email}")

        schedule = ScheduleClient(sn.client)

        print("\n--- Creating Task Groups & Tasks ---")

        # Group 0: Inbox
        print("Created Inbox Tasks (group_id=None)")
        await schedule.create_task(
            None,
            "Review handwritten meeting notes",
            detail="Check OCR transcripts and summarize key takeaways",
            status="needsAction",
            importance="high",
        )
        await schedule.create_task(
            None,
            "Organize Supernote inbox folder",
            detail="Sort recent .note files into projects and document categories",
            status="needsAction",
            importance="normal",
        )

        # Group 1: Work & Projects
        g1 = await schedule.create_group("Work & Projects")
        assert g1.task_list_id is not None
        g1_id = g1.task_list_id
        print(f"Created Group: Work & Projects (id={g1_id})")

        await schedule.create_task(
            g1_id,
            "Finalize Q3 Supernote Architecture Proposal",
            detail="Review VFS layer and MCP server integration.",
            status="needsAction",
            importance="high",
        )
        await schedule.create_task(
            g1_id,
            "Deploy Partner App Integration",
            detail="Verify OAuth & API sync flows against server",
            status="needsAction",
            importance="high",
        )
        await schedule.create_task(
            g1_id,
            "Setup CI/CD Pipeline for Supernote",
            detail="Automate ruff, mypy and pytest runs on PR",
            status="completed",
            importance="normal",
        )

        # Group 2: Personal & Notes
        g2 = await schedule.create_group("Personal & Notes")
        assert g2.task_list_id is not None
        g2_id = g2.task_list_id
        print(f"Created Group: Personal & Notes (id={g2_id})")

        await schedule.create_task(
            g2_id,
            "Buy Stylus Replacement Nibs",
            detail="Check Supernote store for FeelWrite 2 nibs",
            status="needsAction",
            importance="normal",
        )
        await schedule.create_task(
            g2_id,
            "Weekly Journal Review",
            detail="Review handwritten notes from last week",
            status="needsAction",
            importance="high",
        )

        print("\n--- Creating Cloud Directories & Uploading Files ---")
        folders = [
            "/NOTE",
            "/NOTE/Note",
            "/NOTE/MyStyle",
            "/DOCUMENT",
            "/DOCUMENT/Document",
            "/EXPORT",
            "/SCREENSHOT",
            "/INBOX",
        ]
        for folder in folders:
            try:
                await sn.device.create_folder(folder, equipment_no="WEB")
                print(f"Created folder: {folder}")
            except Exception:
                pass

        test_notes = [
            ("tests/testdata/20251207_221454.note", "/NOTE/Note/20251207_221454.note"),
            ("tests/testdata/philips/test.note", "/NOTE/Note/Meeting_Notes.note"),
            ("tests/testdata/philips/manta.note", "/NOTE/Note/Project_Ideas.note"),
            (
                "tests/testdata/dsummersl/sn2md_20260618.note",
                "/NOTE/Note/Weekly_Journal.note",
            ),
            (
                "tests/testdata/mmujynya/stroller.note",
                "/DOCUMENT/Document/Stroller_Specs.note",
            ),
            (
                "tests/testdata/philips/horizontal_1090.note",
                "/DOCUMENT/Document/Horizontal_Diagram.note",
            ),
        ]

        for local_file, remote_path in test_notes:
            path_obj = Path(local_file)
            if path_obj.exists():
                content = path_obj.read_bytes()
                print(
                    f"Uploading {local_file} -> {remote_path} ({len(content)} bytes)..."
                )
                await sn.device.upload_content(remote_path, content, equipment_no="WEB")
                print(f"  ✓ Uploaded {remote_path}")

        print("\n=== Server Seed Completed Successfully! ===")


def subcommand_cloud_seed(args) -> None:
    """Handler for cloud-seed subcommand."""
    asyncio.run(
        async_cloud_seed(
            url=args.url,
            email=args.email,
            password=args.password,
            verbose=args.verbose,
        )
    )


def add_parser(subparsers: Any) -> None:
    """Add the cloud subparser to the main subparsers."""
    # Allow `--url` and `--api-key` on session-backed cloud subcommands without
    # overwriting an earlier `supernote cloud --url ...` flag with a child default.
    url_subparser = argparse.ArgumentParser(add_help=False)
    url_subparser.add_argument(
        "--url",
        type=str,
        default=argparse.SUPPRESS,
        help="Server URL override (or set SUPERNOTE_URL)",
    )

    auth_subparser = argparse.ArgumentParser(add_help=False, parents=[url_subparser])
    auth_subparser.add_argument(
        "--api-key",
        type=str,
        default=argparse.SUPPRESS,
        help="Static Bearer API key override (or set SUPERNOTE_API_KEY)",
    )

    cloud_parser = subparsers.add_parser("cloud", help="Interact with Supernote Cloud")
    cloud_parser.add_argument(
        "--url",
        type=str,
        default=None,
        help="Server URL override (or set SUPERNOTE_URL)",
    )
    cloud_parser.add_argument(
        "--api-key",
        type=str,
        default=None,
        help="Static Bearer API key override (or set SUPERNOTE_API_KEY)",
    )
    cloud_subparsers = cloud_parser.add_subparsers(dest="cloud_command", required=True)

    # 'cloud seed' subcommand
    parser_seed = cloud_subparsers.add_parser(
        "seed", help="Seed development server with sample notes and schedule tasks"
    )
    parser_seed.add_argument(
        "--url", type=str, default="http://127.0.0.1:8080", help="Server URL"
    )
    parser_seed.add_argument(
        "--email", type=str, default="debug@example.com", help="User email"
    )
    parser_seed.add_argument(
        "--password", type=str, default="password", help="User password"
    )
    parser_seed.add_argument(
        "-v", "--verbose", action="store_true", help="Enable verbose logging"
    )
    parser_seed.set_defaults(func=subcommand_cloud_seed)

    # 'cloud login' subcommand
    parser_login = cloud_subparsers.add_parser(
        "login", help="Authenticate with Supernote Cloud"
    )
    parser_login.add_argument("email", type=str, help="user email/account")
    parser_login.add_argument(
        "--password", type=str, help="user password (prompt if omitted)"
    )
    parser_login.add_argument(
        "--url", type=str, required=True, help="Server URL (e.g. http://localhost:8080)"
    )
    parser_login.add_argument(
        "-v", "--verbose", action="store_true", help="Enable verbose logging"
    )
    parser_login.set_defaults(func=subcommand_cloud_login)

    # 'cloud keys' subcommand group
    parser_keys = cloud_subparsers.add_parser(
        "keys",
        help="Manage static Bearer API keys for headless clients and MCP",
        parents=[url_subparser],
    )
    keys_subparsers = parser_keys.add_subparsers(dest="keys_command", required=True)

    parser_keys_list = keys_subparsers.add_parser(
        "list",
        help="List active static Bearer API keys",
        parents=[url_subparser],
    )
    parser_keys_list.add_argument(
        "-v", "--verbose", action="store_true", help="Enable verbose logging"
    )
    parser_keys_list.set_defaults(func=subcommand_cloud_keys_list)

    parser_keys_create = keys_subparsers.add_parser(
        "create",
        help="Create a new static Bearer API key",
        parents=[url_subparser],
    )
    parser_keys_create.add_argument("name", type=str, help="Descriptive key name")
    parser_keys_create.add_argument(
        "--expires-days",
        type=int,
        default=None,
        help="Optional key expiration in days (1-3650; default: never)",
    )
    parser_keys_create.add_argument(
        "-v", "--verbose", action="store_true", help="Enable verbose logging"
    )
    parser_keys_create.set_defaults(func=subcommand_cloud_keys_create)

    parser_keys_revoke = keys_subparsers.add_parser(
        "revoke",
        help="Revoke an existing static Bearer API key",
        parents=[url_subparser],
    )
    parser_keys_revoke.add_argument("key_id", type=str, help="Key ID to revoke")
    parser_keys_revoke.add_argument(
        "-v", "--verbose", action="store_true", help="Enable verbose logging"
    )
    parser_keys_revoke.set_defaults(func=subcommand_cloud_keys_revoke)

    # 'cloud ls' subcommand
    parser_ls = cloud_subparsers.add_parser(
        "ls",
        help="List files in Supernote Cloud",
        parents=[auth_subparser],
    )
    parser_ls.add_argument(
        "path", type=str, nargs="?", default="/", help="Path to list"
    )
    parser_ls.add_argument(
        "-v", "--verbose", action="store_true", help="Enable verbose logging"
    )
    parser_ls.set_defaults(func=subcommand_cloud_ls)

    # 'cloud upload' subcommand
    parser_upload = cloud_subparsers.add_parser(
        "upload",
        help="Upload a file or render Markdown to EPUB/PDF/note in Supernote Cloud",
        parents=[auth_subparser],
    )
    parser_upload.add_argument(
        "local_path",
        type=str,
        help="Local file path (or '-' to read UTF-8 text from stdin)",
    )
    parser_upload.add_argument(
        "remote_path",
        type=str,
        nargs="?",
        help="Cloud destination path or folder ending in '/' (optional; defaults to '/INBOX/' with --format)",
    )
    parser_upload.add_argument(
        "--format",
        choices=("raw", "epub", "pdf", "note"),
        default=None,
        help="Render Markdown on the server to 'epub', 'pdf', or 'note' (or upload UTF-8 verbatim with 'raw')",
    )
    parser_upload.add_argument(
        "--title",
        type=str,
        default=None,
        help="Document title for --format epub/pdf/note (defaults to the local file stem)",
    )
    parser_upload.add_argument(
        "--author",
        type=str,
        default=None,
        help="Optional author metadata for --format epub/pdf",
    )
    parser_upload.add_argument(
        "--overwrite",
        action="store_true",
        help="Replace an existing file with the same name (requires --format or stdin)",
    )
    parser_upload.add_argument(
        "-v", "--verbose", action="store_true", help="Enable verbose logging"
    )
    parser_upload.set_defaults(func=subcommand_cloud_upload)

    # 'cloud append' subcommand
    parser_append = cloud_subparsers.add_parser(
        "append",
        help="Append Markdown page(s) to an existing cloud .note notebook",
        parents=[auth_subparser],
    )
    parser_append.add_argument(
        "remote_path",
        type=str,
        help="Cloud .note file path (e.g. /NOTE/Daily.note)",
    )
    parser_append.add_argument(
        "local_path",
        type=str,
        help="Local Markdown file path (or '-' to read UTF-8 Markdown from stdin)",
    )
    parser_append.add_argument(
        "-v", "--verbose", action="store_true", help="Enable verbose logging"
    )
    parser_append.set_defaults(func=subcommand_cloud_append)

    # 'cloud download' subcommand
    parser_download = cloud_subparsers.add_parser(
        "download",
        help="Download a file from Supernote Cloud",
        parents=[auth_subparser],
    )
    parser_download.add_argument("remote_path", type=str, help="Cloud file path")
    parser_download.add_argument(
        "local_path", type=str, nargs="?", help="Local destination path (optional)"
    )
    parser_download.add_argument(
        "-v", "--verbose", action="store_true", help="Enable verbose logging"
    )
    parser_download.set_defaults(func=subcommand_cloud_download)

    # 'cloud mkdir' subcommand
    parser_mkdir = cloud_subparsers.add_parser(
        "mkdir",
        help="Create a folder in Supernote Cloud",
        parents=[auth_subparser],
    )
    parser_mkdir.add_argument("path", type=str, help="Cloud folder path")
    parser_mkdir.add_argument(
        "-v", "--verbose", action="store_true", help="Enable verbose logging"
    )
    parser_mkdir.set_defaults(func=subcommand_cloud_mkdir)

    # 'cloud rm' subcommand
    parser_rm = cloud_subparsers.add_parser(
        "rm",
        help="Remove a file or folder from Supernote Cloud",
        parents=[auth_subparser],
    )
    parser_rm.add_argument("path", type=str, help="Cloud file or folder path")
    parser_rm.add_argument(
        "-v", "--verbose", action="store_true", help="Enable verbose logging"
    )
    parser_rm.set_defaults(func=subcommand_cloud_rm)

    # 'cloud insights' subcommand
    parser_insights = cloud_subparsers.add_parser(
        "insights",
        help="Show AI insights and synthesis for a notebook",
        parents=[auth_subparser],
    )
    parser_insights.add_argument("path", type=str, help="Cloud file path (.note)")
    parser_insights.add_argument(
        "-v", "--verbose", action="store_true", help="Enable verbose logging"
    )
    parser_insights.set_defaults(func=subcommand_cloud_insights)

    # 'cloud search' subcommand
    parser_search = cloud_subparsers.add_parser(
        "search",
        help="Perform semantic search across all your notebooks",
        parents=[auth_subparser],
    )
    parser_search.add_argument("query", type=str, help="Search query")
    parser_search.add_argument(
        "--top-n", type=int, default=5, help="Number of results to return"
    )
    parser_search.add_argument(
        "--name-filter", type=str, help="Filter by notebook name"
    )
    parser_search.add_argument(
        "--after", type=str, help="Filter by date after (YYYY-MM-DD)"
    )
    parser_search.add_argument(
        "--before", type=str, help="Filter by date before (YYYY-MM-DD)"
    )
    parser_search.add_argument(
        "-v", "--verbose", action="store_true", help="Enable verbose logging"
    )
    parser_search.set_defaults(func=subcommand_cloud_search)

    # 'cloud socket' subcommand
    parser_socket = cloud_subparsers.add_parser(
        "socket",
        help="Connect to Socket.IO real-time server and listen for push events",
        parents=[auth_subparser],
    )
    parser_socket.add_argument(
        "--duration",
        type=float,
        default=10.0,
        help="Duration in seconds to listen for events (0 for indefinite)",
    )
    parser_socket.add_argument(
        "--type",
        type=str,
        default="ANDROID",
        help="Handshake connection type parameter (default: ANDROID)",
    )
    parser_socket.add_argument(
        "-v", "--verbose", action="store_true", help="Enable verbose logging"
    )
    parser_socket.set_defaults(func=subcommand_cloud_socket)

    # 'cloud wiki' subcommand group
    parser_wiki = cloud_subparsers.add_parser(
        "wiki",
        help="Inspect LLM wiki coverage and dry-run compile slices",
        parents=[auth_subparser],
    )
    wiki_subparsers = parser_wiki.add_subparsers(dest="wiki_command", required=True)

    parser_wiki_diag = wiki_subparsers.add_parser(
        "diagnostics",
        help="Show per-notebook OCR vs. wiki citation coverage",
        parents=[auth_subparser],
    )
    parser_wiki_diag.add_argument(
        "--json", action="store_true", help="Output raw JSON payload"
    )
    parser_wiki_diag.add_argument(
        "-v", "--verbose", action="store_true", help="Enable verbose logging"
    )
    parser_wiki_diag.set_defaults(func=subcommand_cloud_wiki_diagnostics)

    parser_wiki_dry_run = wiki_subparsers.add_parser(
        "dry-run",
        help="Run the production wiki compile pipeline read-only on a page slice",
        parents=[url_subparser],
    )
    parser_wiki_dry_run.add_argument(
        "--file-id",
        type=int,
        default=None,
        help="Filter to a single notebook file ID (from 'wiki diagnostics')",
    )
    parser_wiki_dry_run.add_argument(
        "--start-date",
        type=str,
        default=None,
        help="Start from pages on or after YYYY-MM-DD",
    )
    parser_wiki_dry_run.add_argument(
        "--offset",
        type=int,
        default=0,
        help="Number of matching pages to skip (default: 0)",
    )
    parser_wiki_dry_run.add_argument(
        "--max-pages",
        type=int,
        default=8,
        help="Maximum pages to include in the slice (1-20, default: 8)",
    )
    parser_wiki_dry_run.add_argument(
        "--json", action="store_true", help="Output raw JSON payload"
    )
    parser_wiki_dry_run.add_argument(
        "-v", "--verbose", action="store_true", help="Enable verbose logging"
    )
    parser_wiki_dry_run.set_defaults(func=subcommand_cloud_wiki_dry_run)

    # 'cloud ai' subcommand group
    parser_ai = cloud_subparsers.add_parser(
        "ai",
        help="Inspect AI role status and discover available provider models",
        parents=[auth_subparser],
    )
    ai_subparsers = parser_ai.add_subparsers(dest="ai_command", required=True)

    parser_ai_status = ai_subparsers.add_parser(
        "status",
        help="Show active AI models assigned to each pipeline role",
        parents=[auth_subparser],
    )
    parser_ai_status.add_argument(
        "--json", action="store_true", help="Output raw JSON payload"
    )
    parser_ai_status.add_argument(
        "-v", "--verbose", action="store_true", help="Enable verbose logging"
    )
    parser_ai_status.set_defaults(func=subcommand_cloud_ai_status)

    parser_ai_models = ai_subparsers.add_parser(
        "models",
        help="Discover available models across configured AI providers (admin-only)",
        parents=[url_subparser],
    )
    parser_ai_models.add_argument(
        "--json", action="store_true", help="Output raw JSON payload"
    )
    parser_ai_models.add_argument(
        "-v", "--verbose", action="store_true", help="Enable verbose logging"
    )
    parser_ai_models.set_defaults(func=subcommand_cloud_ai_models)
