"""CLI subcommand (`supernote cloud seed`) for populating a development server."""

import argparse
import asyncio
import hashlib
import logging
from pathlib import Path
from typing import Any

import aiohttp

from supernote.client import Supernote
from supernote.client.admin import AdminClient
from supernote.client.client import Client
from supernote.client.exceptions import SupernoteException
from supernote.client.schedule import ScheduleClient

__all__ = [
    "async_cloud_seed",
    "register_parsers",
    "subcommand_cloud_seed",
]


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
    except SupernoteException:
        print(f"User {email} not found, attempting registration via AdminClient...")
        async with aiohttp.ClientSession() as session:
            admin_client = AdminClient(Client(session, host=url))
            password_md5 = hashlib.md5(password.encode("utf-8")).hexdigest()
            await admin_client.register(email, password_md5, "Debug User")
        sn = await Supernote.login(email, password, host=url)

    async with sn:
        print(f"✓ Logged in as {email}")

        schedule = ScheduleClient(sn.client)

        print("\n--- Creating Task Groups & Tasks ---")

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
            except SupernoteException:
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


def subcommand_cloud_seed(args: argparse.Namespace) -> None:
    """Handler for cloud-seed subcommand."""
    asyncio.run(
        async_cloud_seed(
            url=args.url,
            email=args.email,
            password=args.password,
            verbose=args.verbose,
        )
    )


def register_parsers(cloud_subparsers: Any) -> None:
    """Register the `cloud seed` subparser."""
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
