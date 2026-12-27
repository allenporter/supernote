"""CLI subcommands (`supernote cloud login`, `supernote cloud keys`) for authentication and API keys."""

import argparse
import asyncio
import getpass
import os
import sys
import traceback
from datetime import datetime
from typing import Any

from supernote.client import Supernote
from supernote.client.auth import DEFAULT_CACHE_PATH, ConstantAuth, FileCacheAuth
from supernote.client.exceptions import SmsVerificationRequired, SupernoteException

from .session import create_session, run_cloud, setup_logging

__all__ = [
    "async_cloud_keys_create",
    "async_cloud_keys_list",
    "async_cloud_keys_revoke",
    "async_cloud_login",
    "register_parsers",
    "subcommand_cloud_keys_create",
    "subcommand_cloud_keys_list",
    "subcommand_cloud_keys_revoke",
    "subcommand_cloud_login",
]


async def async_cloud_login(
    email: str, password: str, url: str, verbose: bool = False
) -> None:
    """Perform cloud login with detailed debugging output."""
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

            cache_path = os.path.expanduser(DEFAULT_CACHE_PATH)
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
        return temp_sn.with_auth(ConstantAuth(access_token))


async def _run_login_sanity_tests(sn: Supernote) -> None:
    """Run basic functionality tests after login."""
    print("Step 3: Testing basic functionality...")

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


def subcommand_cloud_login(args: argparse.Namespace) -> None:
    """Handler for cloud-login subcommand."""
    password = args.password
    if not password:
        password = getpass.getpass(f"Password for {args.email}: ")

    asyncio.run(async_cloud_login(args.email, password, args.url, args.verbose))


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
    run_cloud(args, async_cloud_keys_list(verbose=args.verbose))


def subcommand_cloud_keys_create(args: argparse.Namespace) -> None:
    """Handler for cloud keys create subcommand."""
    run_cloud(
        args,
        async_cloud_keys_create(
            args.name,
            expires_days=getattr(args, "expires_days", None),
            verbose=args.verbose,
        ),
    )


def subcommand_cloud_keys_revoke(args: argparse.Namespace) -> None:
    """Handler for cloud keys revoke subcommand."""
    run_cloud(args, async_cloud_keys_revoke(args.key_id, verbose=args.verbose))


def register_parsers(
    cloud_subparsers: Any, *, url_subparser: argparse.ArgumentParser
) -> None:
    """Register the `cloud login` and `cloud keys` subparsers."""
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
