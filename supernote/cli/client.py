"""CLI entry point (`supernote cloud`) for interacting with a Supernote Cloud server.

Registers the `supernote cloud` subcommand group by delegating to the domain
submodules in `supernote.cli.cloud` (`auth`, `files`, `ai`, `socket`, `seed`),
and re-exports shared session helpers for `supernote.cli.admin`. See
`supernote.cli` and `supernote.guides.cli_reference`.
"""

import argparse
from typing import Any

from .cloud import ai as ai_cli
from .cloud import auth as auth_cli
from .cloud import files as files_cli
from .cloud import seed as seed_cli
from .cloud import socket as socket_cli
from .cloud.session import create_session, server_url_override

__all__ = [
    "add_parser",
    "create_session",
    "server_url_override",
]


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

    seed_cli.register_parsers(cloud_subparsers)
    auth_cli.register_parsers(cloud_subparsers, url_subparser=url_subparser)
    files_cli.register_parsers(cloud_subparsers, auth_subparser=auth_subparser)
    ai_cli.register_parsers(
        cloud_subparsers,
        url_subparser=url_subparser,
        auth_subparser=auth_subparser,
    )
    socket_cli.register_parsers(cloud_subparsers, auth_subparser=auth_subparser)
