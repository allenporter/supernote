"""CLI subcommand (`supernote cloud socket`) for real-time Socket.IO event streaming."""

import argparse
import asyncio
import sys
import time
import traceback
from typing import Any

from supernote.client.exceptions import SupernoteException
from supernote.client.socket import SupernoteSocketClient
from supernote.models.socket import (
    DigestMessageTemplate,
    ScheduleMessageTemplate,
    SocketHandshakeParams,
    SocketIoMessageTemplate,
)
from supernote.server.socket_auth import compute_handshake_signature

from .session import load_cached_auth, run_cloud, setup_logging

__all__ = [
    "async_cloud_socket",
    "register_parsers",
    "subcommand_cloud_socket",
]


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

        print("\nTesting heartbeat ping (ratta_ping)...")
        try:
            await socket_client.ping(timeout=3.0)
            print("  Ping: \033[1;32mOK (Received response)\033[0m")
        except Exception as err:
            print(f"  Ping failed: {err}")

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
    run_cloud(
        args,
        async_cloud_socket(
            duration=args.duration,
            conn_type=args.type,
            verbose=args.verbose,
        ),
    )


def register_parsers(
    cloud_subparsers: Any, *, auth_subparser: argparse.ArgumentParser
) -> None:
    """Register the `cloud socket` subparser."""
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
