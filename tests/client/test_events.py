"""HTTP round-trip tests for `supernote.client.events.EventsClient`."""

from __future__ import annotations

from aiohttp import web
from pytest_aiohttp import AiohttpClient

from supernote.client.auth import ConstantAuth
from supernote.client.client import Client
from supernote.client.events import EventsClient
from supernote.models.events import (
    DomainEntityType,
    DomainEventType,
    DomainEventVO,
    EventFeedListVO,
)


async def test_events_client_list_events_serializes_query_params(
    aiohttp_client: AiohttpClient,
) -> None:
    """Verify EventsClient sends expected query params and parses EventFeedListVO."""
    recorded_queries: list[dict[str, str]] = []
    expected_vo = EventFeedListVO(
        events=[
            DomainEventVO(
                seq="5",
                timestamp=1_700_000_000_000,
                event_type=DomainEventType.NOTE_PAGE_TRANSCRIBED,
                actor="system:processor",
                entity_type=DomainEntityType.NOTE_PAGE,
                entity_id="42:0",
                related_file_id=42,
                payload={"page_index": 0},
            )
        ],
        next_sync_token="djE6NQ",
        has_more=False,
    )

    async def handle_csrf(_request: web.Request) -> web.Response:
        return web.Response(text="ok", headers={"X-XSRF-TOKEN": "csrf-token"})

    async def handle_events(request: web.Request) -> web.Response:
        recorded_queries.append(dict(request.query))
        return web.json_response(expected_vo.to_dict())

    app = web.Application()
    app.router.add_get("/api/csrf", handle_csrf)
    app.router.add_get("/api/extended/events", handle_events)
    test_client = await aiohttp_client(app)

    client = Client(
        test_client.session,
        host=str(test_client.make_url("/")),
        auth=ConstantAuth("test-token"),
    )
    events_client = EventsClient(client)

    result = await events_client.list_events(
        sync_token="djE6MQ",
        event_types=["note.*", "schedule.task_updated"],
        file_id=42,
        exclude_actors=["self", "system:processor"],
        limit=50,
    )

    assert result == expected_vo
    assert recorded_queries == [
        {
            "syncToken": "djE6MQ",
            "eventTypes": "note.*,schedule.task_updated",
            "fileId": "42",
            "excludeActors": "self,system:processor",
            "limit": "50",
        }
    ]

    default_result = await events_client.list_events()
    assert default_result == expected_vo
    assert recorded_queries[-1] == {"limit": "200"}
