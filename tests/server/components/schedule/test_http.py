import asyncio

import pytest
from aiohttp.test_utils import TestClient

from supernote.client.auth import AbstractAuth
from supernote.client.client import Client
from supernote.client.exceptions import BadRequestException, NotFoundException
from supernote.client.schedule import ScheduleClient
from supernote.models.base import BooleanEnum
from supernote.models.schedule import (
    AddScheduleTaskGroupVO,
    AddScheduleTaskVO,
    ScheduleTaskGroupItem,
    ScheduleTaskLinkDTO,
    UpdateScheduleTaskDTO,
    UpdateScheduleTaskVO,
)
from supernote.models.user import UserRegisterDTO
from supernote.server.components.api_keys import API_KEY_SERVICE_KEY
from supernote.server.services.user import UserService


async def test_schedule_flow(authenticated_client: Client) -> None:
    schedule = ScheduleClient(authenticated_client)

    # Create Group
    group_vo = await schedule.create_group("My Projects")
    assert isinstance(group_vo, AddScheduleTaskGroupVO)
    assert group_vo.task_list_id is not None
    group_id = group_vo.task_list_id

    # List Groups
    groups = [g async for g in schedule.list_groups()]
    assert len(groups) == 1
    my_group = next((g for g in groups if g.task_list_id == group_id), None)
    assert my_group is not None
    assert my_group.title == "My Projects"
    assert isinstance(my_group, ScheduleTaskGroupItem)

    # Create Task
    task_vo = await schedule.create_task(
        group_id,
        "Finish Refactor",
        detail="Must use VFS",
        status="needsAction",
        importance="high",
    )
    assert isinstance(task_vo, AddScheduleTaskVO)
    assert task_vo.task_id is not None
    task_id = task_vo.task_id

    # List Tasks
    tasks = [t async for t in schedule.list_tasks(group_id)]
    assert len(tasks) == 1
    task = tasks[0]
    assert task.task_id == task_id
    assert task.task_list_id == group_id
    assert task.title == "Finish Refactor"
    assert task.is_reminder_on == BooleanEnum.NO

    # Update Task
    update_vo = await schedule.update_task(
        task_id, title="Finish Refactor", status="completed", is_reminder_on=True
    )
    assert isinstance(update_vo, UpdateScheduleTaskVO)
    assert update_vo.task_id == task_id

    # Verify update
    tasks_after = [t async for t in schedule.list_tasks(group_id)]
    updated_task = tasks_after[0]
    assert updated_task.status == "completed"
    assert updated_task.is_reminder_on == BooleanEnum.YES

    # Delete Task
    await schedule.delete_task(task_id)
    tasks_after_delete = [t async for t in schedule.list_tasks(group_id)]
    assert len(tasks_after_delete) == 0

    # Delete Group
    await schedule.delete_group(group_id)
    groups_after = [g async for g in schedule.list_groups()]
    assert len(groups_after) == 0


async def test_update_task_fields(authenticated_client: Client) -> None:
    schedule = ScheduleClient(authenticated_client)
    group_vo = await schedule.create_group("Update Test Group")
    assert group_vo.task_list_id is not None
    group_id = group_vo.task_list_id

    task_vo = await schedule.create_task(
        group_id, "Original Title", detail="Original Detail", due_time=1000
    )
    assert task_vo.task_id is not None
    task_id = task_vo.task_id

    await schedule.update_task(task_id, title="Updated Title")
    tasks = [t async for t in schedule.list_tasks(group_id)]
    assert tasks[0].title == "Updated Title"
    assert tasks[0].detail == "Original Detail"
    assert tasks[0].due_time == 1000

    await schedule.update_task(task_id, title="Updated Title", detail="Updated Detail")
    tasks = [t async for t in schedule.list_tasks(group_id)]
    assert tasks[0].title == "Updated Title"
    assert tasks[0].detail == "Updated Detail"

    await schedule.update_task(task_id, title="Updated Title", due_time=0)
    tasks = [t async for t in schedule.list_tasks(group_id)]
    assert tasks[0].due_time == 0

    await schedule.update_task(
        task_id,
        title="Final Title",
        detail="Final Detail",
        status="completed",
        importance="low",
        due_time=9999,
        is_reminder_on=True,
    )
    tasks = [t async for t in schedule.list_tasks(group_id)]
    t = tasks[0]
    assert t.title == "Final Title"
    assert t.detail == "Final Detail"
    assert t.status == "completed"
    assert t.importance == "low"
    assert t.due_time == 9999
    assert t.is_reminder_on == BooleanEnum.YES


async def test_update_task_partial_payload(authenticated_client: Client) -> None:
    schedule = ScheduleClient(authenticated_client)
    group_vo = await schedule.create_group("Partial Update Group")
    assert group_vo.task_list_id is not None
    group_id = group_vo.task_list_id

    task_vo = await schedule.create_task(group_id, "Original Title")
    assert task_vo.task_id is not None

    # Perform raw PUT request omitting lastModified and title
    resp = await authenticated_client.put(
        "/api/file/schedule/task",
        json={"taskId": task_vo.task_id, "status": "completed"},
    )
    assert resp.status == 200
    data = await resp.json()
    assert data["success"] is True

    tasks = [t async for t in schedule.list_tasks(group_id)]
    assert tasks[0].status == "completed"
    assert tasks[0].title == "Original Title"

    await schedule.delete_group(group_id)


async def test_task_links_and_sort_fields_persistence(
    authenticated_client: Client,
) -> None:
    schedule = ScheduleClient(authenticated_client)
    group_vo = await schedule.create_group("Links Test Group")
    assert group_vo.task_list_id is not None
    group_id = group_vo.task_list_id

    link_dto = ScheduleTaskLinkDTO(
        app_name="Note",
        path="/Note/Planner.note",
        page=5,
    )
    sample_links = link_dto.to_b64()
    create_vo = await schedule.create_task(
        group_id,
        "Linked Notebook Event",
        links=sample_links,
        planer_sort=42,
    )
    assert create_vo.success is True
    assert create_vo.task_id is not None
    task_id = create_vo.task_id

    task_detail = await schedule.get_task(task_id)
    assert task_detail.success is True
    assert task_detail.links == sample_links
    assert task_detail.planer_sort == 42

    await schedule.delete_group(group_id)


async def test_task_notebook_links_encoding_and_decoding(
    authenticated_client: Client,
) -> None:
    """Dedicated test verifying Base64 JSON notebook links round-trip persistence."""
    schedule = ScheduleClient(authenticated_client)
    group_vo = await schedule.create_group("Notebook Links Group")
    assert group_vo.task_list_id is not None
    group_id = group_vo.task_list_id

    # Construct explicit Supernote notebook link using ScheduleTaskLinkDTO
    link_dto = ScheduleTaskLinkDTO(
        app_name="Note",
        file_id="739213260577833138",
        path="/Note/2026_Executive_Planner.note",
        page=24,
        page_id="p24_guid_9823749823",
    )
    encoded_links = link_dto.to_b64()

    # Create task with encoded notebook link
    create_vo = await schedule.create_task(
        group_id,
        "Quarterly Planning Meeting",
        detail="Action item created from page 24 of Executive Planner",
        importance="high",
        links=encoded_links,
    )
    assert create_vo.success is True
    assert create_vo.task_id is not None
    task_id = create_vo.task_id

    # Verify GET task returns exact links string and decodes using ScheduleTaskLinkDTO.from_b64
    task_detail = await schedule.get_task(task_id)
    assert task_detail.success is True
    assert task_detail.links == encoded_links

    assert task_detail.links is not None
    decoded_dto = ScheduleTaskLinkDTO.from_b64(task_detail.links)
    assert decoded_dto == link_dto
    assert decoded_dto.app_name == "Note"
    assert decoded_dto.path == "/Note/2026_Executive_Planner.note"
    assert decoded_dto.page == 24
    assert decoded_dto.file_id == "739213260577833138"
    assert decoded_dto.page_id == "p24_guid_9823749823"

    await schedule.delete_group(group_id)


async def test_schedule_group_and_task_routes(
    authenticated_client: Client,
) -> None:
    schedule = ScheduleClient(authenticated_client)

    # Create Group
    group_vo = await schedule.create_group("Group Alpha")
    assert group_vo.task_list_id is not None
    group_id = group_vo.task_list_id

    # Get Group Details
    group_detail = await schedule.get_group(group_id)
    assert group_detail.success is True
    assert group_detail.title == "Group Alpha"
    assert group_detail.task_list_id == group_id

    # Update Group Title
    up_res = await schedule.update_group(group_id, "Group Alpha Updated")
    assert up_res.success is True
    group_detail_up = await schedule.get_group(group_id)
    assert group_detail_up.title == "Group Alpha Updated"

    # Create Task & Get Task
    task_vo = await schedule.create_task(group_id, "Task Beta", detail="Beta detail")
    assert task_vo.task_id is not None
    task_id = task_vo.task_id

    task_detail = await schedule.get_task(task_id)
    assert task_detail.success is True
    assert task_detail.title == "Task Beta"
    assert task_detail.detail == "Beta detail"

    # Clear Group Tasks
    clear_res = await schedule.clear_group(group_id)
    assert clear_res.success is True

    tasks_after_clear = [t async for t in schedule.list_tasks(group_id)]
    assert len(tasks_after_clear) == 0

    await schedule.delete_group(group_id)


async def test_group_create_sync_metadata(
    authenticated_client: Client,
) -> None:
    """Verify group creation preserves client taskListId, createTime, and lastModified."""
    schedule = ScheduleClient(authenticated_client)

    client_group_id = "cf8123456789abcdef0123456789abcd"
    group_vo = await schedule.create_group(
        "Device Group",
        task_list_id=client_group_id,
        create_time_ms=1710000000000,
        last_modified_ms=1710000005000,
    )
    assert group_vo.task_list_id == client_group_id

    groups = [g async for g in schedule.list_groups()]
    matched_group = next(g for g in groups if g.task_list_id == client_group_id)
    assert matched_group.create_time == 1710000000000
    assert matched_group.last_modified == 1710000005000

    await schedule.delete_group(client_group_id)


async def test_group_update_sync_metadata(
    authenticated_client: Client,
) -> None:
    """Verify group update preserves client lastModified in list_groups and get_group."""
    schedule = ScheduleClient(authenticated_client)

    client_group_id = "cf8123456789abcdef0123456789abce"
    await schedule.create_group(
        "Device Group",
        task_list_id=client_group_id,
        create_time_ms=1710000000000,
        last_modified_ms=1710000005000,
    )

    up_vo = await schedule.update_group(
        client_group_id,
        "Device Group Renamed",
        last_modified_ms=1710000099000,
    )
    assert up_vo.success is True
    groups_after = [g async for g in schedule.list_groups()]
    renamed_group = next(g for g in groups_after if g.task_list_id == client_group_id)
    assert renamed_group.title == "Device Group Renamed"
    assert renamed_group.last_modified == 1710000099000

    group_detail = await schedule.get_group(client_group_id)
    assert group_detail.last_modified == 1710000099000

    await schedule.delete_group(client_group_id)


async def test_sort_endpoints_return_200(authenticated_client: Client) -> None:
    res_post = await authenticated_client.request(
        "post", "/api/file/schedule/sort", json={}
    )
    assert res_post.status == 200

    res_put = await authenticated_client.request(
        "put", "/api/file/schedule/sort", json={}
    )
    assert res_put.status == 200

    res_del = await authenticated_client.request(
        "delete", "/api/file/schedule/sort/123"
    )
    assert res_del.status == 200

    res_query = await authenticated_client.request(
        "post", "/api/file/query/schedule/sort", json={}
    )
    assert res_query.status == 200


async def test_batch_update_task_list_transactional_rollback(
    authenticated_client: Client,
) -> None:
    schedule = ScheduleClient(authenticated_client)

    group_vo = await schedule.create_group("Batch Test Group")
    assert group_vo.task_list_id is not None
    group_id = group_vo.task_list_id

    task1_vo = await schedule.create_task(group_id, "Task 1", detail="Detail 1")
    task2_vo = await schedule.create_task(group_id, "Task 2", detail="Detail 2")
    assert task1_vo.task_id is not None
    assert task2_vo.task_id is not None

    task1_id = task1_vo.task_id
    task2_id = task2_vo.task_id

    # Batch update where Task 1 is valid, but Task 2 exceeds MAX_TITLE_LENGTH
    invalid_title = "A" * 300
    batch_payload = {
        "taskListId": group_id,
        "updateScheduleTaskList": [
            {
                "taskId": task1_id,
                "title": "Task 1 Updated",
                "lastModified": 1000,
            },
            {
                "taskId": task2_id,
                "title": invalid_title,
                "lastModified": 1000,
            },
        ],
    }

    res = await authenticated_client.request(
        "put", "/api/file/schedule/task/list", json=batch_payload
    )
    assert res.status == 400

    # Verify Task 1 was NOT updated due to atomic rollback
    task1_detail = await schedule.get_task(task1_id)
    assert task1_detail.title == "Task 1"

    task2_detail = await schedule.get_task(task2_id)
    assert task2_detail.title == "Task 2"

    await schedule.delete_group(group_id)


async def test_list_tasks_filtering_by_group_id(
    authenticated_client: Client,
) -> None:
    schedule = ScheduleClient(authenticated_client)

    group_a_vo = await schedule.create_group("Group A")
    group_b_vo = await schedule.create_group("Group B")
    assert group_a_vo.task_list_id is not None
    assert group_b_vo.task_list_id is not None
    group_a_id = group_a_vo.task_list_id
    group_b_id = group_b_vo.task_list_id

    task_a_vo = await schedule.create_task(group_a_id, "Task in Group A")
    task_b_vo = await schedule.create_task(group_b_id, "Task in Group B")
    assert task_a_vo.task_id is not None
    assert task_b_vo.task_id is not None

    # Filter by Group A
    tasks_a = [t async for t in schedule.list_tasks(group_a_id)]
    assert len(tasks_a) == 1
    assert tasks_a[0].title == "Task in Group A"

    # Filter by Group B
    tasks_b = [t async for t in schedule.list_tasks(group_b_id)]
    assert len(tasks_b) == 1
    assert tasks_b[0].title == "Task in Group B"

    # List all without group filter
    all_tasks = [t async for t in schedule.list_tasks(group_id=None)]
    assert len(all_tasks) == 2
    titles = {t.title for t in all_tasks}
    assert titles == {"Task in Group A", "Task in Group B"}

    # Cleanup
    await schedule.delete_group(group_a_id)
    await schedule.delete_group(group_b_id)


async def test_delete_group_cascades_contained_tasks(
    authenticated_client: Client,
) -> None:
    schedule = ScheduleClient(authenticated_client)

    group_vo = await schedule.create_group("Cascade Route Group")
    assert group_vo.task_list_id is not None
    group_id = group_vo.task_list_id

    task1_vo = await schedule.create_task(group_id, "Subtask 1")
    task2_vo = await schedule.create_task(group_id, "Subtask 2")
    assert task1_vo.task_id is not None
    assert task2_vo.task_id is not None

    tasks_before = [t async for t in schedule.list_tasks(group_id)]
    assert len(tasks_before) == 2

    await schedule.delete_group(group_id)

    groups_after = [g async for g in schedule.list_groups()]
    assert not any(g.task_list_id == group_id for g in groups_after)

    tasks_after = [t async for t in schedule.list_tasks()]
    assert len(tasks_after) == 0


async def test_batch_update_task_list_sort_fields(
    authenticated_client: Client,
) -> None:
    schedule = ScheduleClient(authenticated_client)
    group_vo = await schedule.create_group("Sort Batch Group")
    assert group_vo.task_list_id is not None
    group_id = group_vo.task_list_id

    task1_vo = await schedule.create_task(group_id, "Task 101")
    task2_vo = await schedule.create_task(group_id, "Task 102")
    assert task1_vo.task_id is not None
    assert task2_vo.task_id is not None

    # Perform batch update of sort indexes (simulating device drag-and-drop reorder)
    resp = await authenticated_client.put(
        "/api/file/schedule/task/list",
        json={
            "updateScheduleTaskList": [
                {
                    "taskId": task1_vo.task_id,
                    "sort": 1,
                    "planerSort": 10,
                    "allSort": 100,
                },
                {
                    "taskId": task2_vo.task_id,
                    "sort": 2,
                    "planerSort": 20,
                    "allSort": 200,
                },
            ]
        },
    )
    assert resp.status == 200
    res_data = await resp.json()
    assert res_data["success"] is True

    # Verify task 1 sort fields
    t1_res = await authenticated_client.get(
        f"/api/file/schedule/task/{task1_vo.task_id}"
    )
    t1_data = await t1_res.json()
    assert t1_data["sort"] == 1
    assert t1_data["planerSort"] == 10
    assert t1_data["allSort"] == 100

    # Verify task 2 sort fields
    t2_res = await authenticated_client.get(
        f"/api/file/schedule/task/{task2_vo.task_id}"
    )
    t2_data = await t2_res.json()
    assert t2_data["sort"] == 2
    assert t2_data["planerSort"] == 20
    assert t2_data["allSort"] == 200

    await schedule.delete_group(group_id)


async def test_create_task_with_client_generated_id_and_server_fallback(
    authenticated_client: Client,
) -> None:
    """Test task creation with client-provided taskId and server autoincrement fallback."""
    schedule = ScheduleClient(authenticated_client)
    group_vo = await schedule.create_group("ID Test Group")
    assert group_vo.task_list_id is not None
    group_id = group_vo.task_list_id

    # Client-provided taskId (offline Supernote device sync)
    client_custom_id = "9876543210"
    create_vo = await schedule.create_task(
        group_id,
        "Offline Created Task",
        task_id=client_custom_id,
    )
    assert create_vo.success is True
    assert create_vo.task_id == client_custom_id

    # Verify task is stored under the exact client-generated taskId in DB
    task_vo = await schedule.get_task(client_custom_id)
    assert task_vo.success is True
    assert task_vo.task_id == client_custom_id
    assert task_vo.title == "Offline Created Task"

    # Server-generated taskId fallback (when taskId omitted)
    server_vo = await schedule.create_task(group_id, "Web UI Created Task")
    assert server_vo.success is True
    server_task_id = server_vo.task_id
    assert server_task_id is not None
    assert server_task_id != client_custom_id

    server_task = await schedule.get_task(server_task_id)
    assert server_task.success is True
    assert server_task.title == "Web UI Created Task"

    await schedule.delete_group(group_id)


async def test_schedule_delta_sync_flow(authenticated_client: Client) -> None:
    """Test delta sync flow using nextSyncToken via ScheduleClient."""
    schedule = ScheduleClient(authenticated_client)
    group_vo = await schedule.create_group("Delta Sync Group")
    assert group_vo.task_list_id is not None
    group_id = group_vo.task_list_id

    # Create initial tasks
    t1_vo = await schedule.create_task(group_id, "Task 1 Initial")
    t2_vo = await schedule.create_task(group_id, "Task 2 Initial")
    assert t1_vo.task_id is not None
    assert t2_vo.task_id is not None

    # Query with no sync token -> get both tasks back & nextSyncToken via ScheduleClient
    initial_vo = await schedule.get_tasks_all(group_id=group_id)
    assert initial_vo.success is True
    initial_tasks = initial_vo.schedule_task
    assert len(initial_tasks) == 2
    sync_token = initial_vo.next_sync_token
    assert sync_token is not None

    # Ensure timestamp progression
    await asyncio.sleep(0.02)

    # Update 1 task, add 1 task
    assert t1_vo.task_id is not None
    await schedule.update_task(t1_vo.task_id, title="Task 1 Updated")
    t3_vo = await schedule.create_task(group_id, "Task 3 New")
    assert t3_vo.task_id is not None

    # Query back with nextSyncToken -> get updated task & new task (2 tasks)
    delta_vo = await schedule.get_tasks_all(
        group_id=group_id, next_sync_token=sync_token
    )
    assert delta_vo.success is True
    delta_tasks = delta_vo.schedule_task
    sync_token2 = delta_vo.next_sync_token
    assert sync_token2 is not None
    assert sync_token2 >= sync_token

    delta_task_ids = {t.task_id for t in delta_tasks}
    assert t1_vo.task_id in delta_task_ids
    assert t3_vo.task_id in delta_task_ids
    assert t2_vo.task_id not in delta_task_ids

    updated_t1 = next(t for t in delta_tasks if t.task_id == t1_vo.task_id)
    assert updated_t1.title == "Task 1 Updated"

    # Query again with sync_token2 -> no new changes (0 tasks), nextSyncToken propagated back
    delta_vo2 = await schedule.get_tasks_all(
        group_id=group_id, next_sync_token=sync_token2
    )
    assert delta_vo2.success is True
    assert len(delta_vo2.schedule_task) == 0
    sync_token3 = delta_vo2.next_sync_token
    assert sync_token3 is not None
    assert sync_token3 >= sync_token2

    await schedule.delete_group(group_id)


async def test_ical_feed_unauthorized(client: TestClient) -> None:
    """Test GET /api/schedule/feed.ics without authentication returns 401."""
    resp = await client.get("/api/schedule/feed.ics")
    assert resp.status == 401


async def test_ical_feed_auth_via_header(
    client: TestClient,
    auth_headers: dict[str, str],
) -> None:
    """Test GET /api/schedule/feed.ics with header authentication."""
    resp = await client.get("/api/schedule/feed.ics", headers=auth_headers)
    assert resp.status == 200
    assert "text/calendar" in resp.headers["Content-Type"]
    assert "inline; filename=" in resp.headers.get("Content-Disposition", "")

    body = await resp.text()
    assert body.startswith("BEGIN:VCALENDAR")
    assert "END:VCALENDAR" in body


async def test_schedule_string_uuid_support(authenticated_client: Client) -> None:
    """Verify schedule routes handle string UUIDs sent by Partner App and Android clients."""
    schedule = ScheduleClient(authenticated_client)

    string_group_id = "dcf35927c2c7279e3d204f592af6e9ed"
    string_task_id = "a1b2c3d4e5f678901234567890abcdef"

    group_resp = await schedule.create_group(
        "Partner App Group", task_list_id=string_group_id
    )
    assert group_resp.success is True
    assert group_resp.task_list_id == string_group_id

    # Create task with string UUIDs
    resp = await schedule.create_task(
        group_id=string_group_id,
        title="Partner App Sync Task",
        task_id=string_task_id,
    )
    assert resp.success is True
    assert resp.task_id == string_task_id

    # Retrieve all tasks and verify string UUID is preserved verbatim
    all_tasks_vo = await schedule.get_tasks_all(group_id=string_group_id)
    assert all_tasks_vo.success is True
    matching_task = next(
        (t for t in all_tasks_vo.schedule_task if t.task_id == string_task_id), None
    )
    assert matching_task is not None
    assert matching_task.task_list_id == string_group_id

    # Get single task
    task_vo = await schedule.get_task(string_task_id)
    assert task_vo.success is True
    assert task_vo.task_id == string_task_id

    # Delete task and group
    await schedule.delete_task(string_task_id)
    await schedule.delete_group(string_group_id)


async def test_clear_group_without_last_modified(
    authenticated_client: Client,
) -> None:
    """Verify /api/file/schedule/group/clear accepts requests omitting lastModified."""
    schedule = ScheduleClient(authenticated_client)

    group_vo = await schedule.create_group("Clear Test Group")
    assert group_vo.task_list_id is not None

    task_vo = await schedule.create_task(group_vo.task_list_id, "Task to Clear")
    assert task_vo.task_id is not None

    clear_vo = await schedule.clear_group(group_vo.task_list_id)
    assert clear_vo.success is True

    tasks_vo = await schedule.get_tasks_all(group_id=group_vo.task_list_id)
    assert tasks_vo.schedule_task == []

    await schedule.delete_group(group_vo.task_list_id)


async def test_task_create_preserves_recurrence_and_completed_time(
    authenticated_client: Client,
) -> None:
    """Verify creating a task preserves recurrence and completedTime."""
    schedule = ScheduleClient(authenticated_client)
    group_vo = await schedule.create_group("Task Fields Group")
    assert group_vo.task_list_id is not None

    task_vo = await schedule.create_task(
        group_vo.task_list_id,
        "Recurring Completed Task",
        status="completed",
        recurrence="FREQ=WEEKLY;INTERVAL=1",
        completed_time_ms=1710000000000,
    )
    assert task_vo.task_id is not None

    detail = await schedule.get_task(task_vo.task_id)
    assert detail.recurrence == "FREQ=WEEKLY;INTERVAL=1"
    assert detail.completed_time == 1710000000000

    await schedule.delete_group(group_vo.task_list_id)


async def test_task_create_defaults_sort_time_to_zero(
    authenticated_client: Client,
) -> None:
    """Verify listing tasks defaults omitted sortTime to 0 instead of server clock."""
    schedule = ScheduleClient(authenticated_client)
    group_vo = await schedule.create_group("Default Sort Time Group")
    assert group_vo.task_list_id is not None

    task_vo = await schedule.create_task(
        group_vo.task_list_id, "Task With Default Sort Time"
    )
    assert task_vo.task_id is not None

    all_vo = await schedule.get_tasks_all(group_id=group_vo.task_list_id)
    matching = next(t for t in all_vo.schedule_task if t.task_id == task_vo.task_id)
    assert matching.sort_time == 0

    await schedule.delete_group(group_vo.task_list_id)


async def test_inbox_tasks_return_null_task_list_id(
    authenticated_client: Client,
) -> None:
    """Verify Inbox tasks created with group_id=None return taskListId=None."""
    schedule = ScheduleClient(authenticated_client)

    inbox_vo = await schedule.create_task(None, "Inbox Item A")
    assert inbox_vo.success is True
    assert inbox_vo.task_id is not None

    all_vo = await schedule.get_tasks_all()
    inbox_task = next(t for t in all_vo.schedule_task if t.task_id == inbox_vo.task_id)
    assert inbox_task.task_list_id is None

    detail_vo = await schedule.get_task(inbox_vo.task_id)
    assert detail_vo.task_list_id is None

    await schedule.delete_task(inbox_vo.task_id)


async def test_batch_move_task_between_group_and_inbox(
    authenticated_client: Client,
) -> None:
    """Verify tasks can be moved to a group and back to Inbox via full sync payload."""
    schedule = ScheduleClient(authenticated_client)

    inbox_vo = await schedule.create_task(None, "Inbox Item B")
    assert inbox_vo.task_id is not None

    group_vo = await schedule.create_group("Custom Group")
    assert group_vo.task_list_id is not None

    await schedule.update_task(
        inbox_vo.task_id, title="Inbox Item B", task_list_id=group_vo.task_list_id
    )
    moved_detail = await schedule.get_task(inbox_vo.task_id)
    assert moved_detail.task_list_id == group_vo.task_list_id

    batch_res = await schedule.batch_update_tasks(
        [
            UpdateScheduleTaskDTO(
                task_id=inbox_vo.task_id,
                title="Inbox Item B Back in Inbox",
                status="needsAction",
                is_deleted=BooleanEnum.NO,
                last_modified=1710000200000,
            )
        ]
    )
    assert batch_res.success is True
    back_detail = await schedule.get_task(inbox_vo.task_id)
    assert back_detail.task_list_id is None
    assert back_detail.title == "Inbox Item B Back in Inbox"
    assert back_detail.last_modified == 1710000200000

    await schedule.delete_task(inbox_vo.task_id)
    await schedule.delete_group(group_vo.task_list_id)


async def test_task_update_preserves_last_modified_and_clears_nullable_fields(
    authenticated_client: Client,
) -> None:
    """Verify PUT /api/file/schedule/task and /task/list preserve lastModified and clear nullable fields."""
    schedule = ScheduleClient(authenticated_client)

    group_vo = await schedule.create_group("Nullable Fields Group")
    assert group_vo.task_list_id is not None
    group_id = group_vo.task_list_id

    link_b64 = ScheduleTaskLinkDTO(
        app_name="Note", path="/Note/Test.note", page=1
    ).to_b64()
    task_vo = await schedule.create_task(
        group_id,
        "Task With All Optional Fields",
        detail="Some notes",
        importance="high",
        recurrence="FREQ=WEEKLY;INTERVAL=1",
        links=link_b64,
    )
    assert task_vo.task_id is not None
    task_id = task_vo.task_id

    # 1. Full device snapshot via batch_update_tasks clears omitted nullable fields and preserves lastModified
    res = await schedule.batch_update_tasks(
        [
            UpdateScheduleTaskDTO(
                task_id=task_id,
                title="Task Cleared via Snapshot",
                status="needsAction",
                is_reminder_on=BooleanEnum.NO,
                is_deleted=BooleanEnum.NO,
                last_modified=1710000500000,
                sort=2,
                sort_time=1710000500000,
            )
        ]
    )
    assert res.success is True

    detail = await schedule.get_task(task_id)
    assert detail.title == "Task Cleared via Snapshot"
    assert detail.last_modified == 1710000500000
    assert detail.task_list_id is None
    assert detail.detail is None
    assert detail.importance is None
    assert detail.recurrence is None
    assert detail.links is None

    # 2. Repopulate via single update_task and verify client lastModified is preserved
    await schedule.update_task(
        task_id,
        title="Task Repopulated",
        detail="New detail",
        importance="low",
        recurrence="FREQ=DAILY;INTERVAL=1",
        links=link_b64,
        task_list_id=group_id,
        last_modified_ms=1710000600000,
    )
    repopulated = await schedule.get_task(task_id)
    assert repopulated.last_modified == 1710000600000
    assert repopulated.task_list_id == group_id
    assert repopulated.detail == "New detail"
    assert repopulated.importance == "low"
    assert repopulated.recurrence == "FREQ=DAILY;INTERVAL=1"
    assert repopulated.links == link_b64

    # 3. Partial single update with explicit None values clears those nullable fields
    await schedule.update_task(
        task_id,
        links=None,
        recurrence=None,
        task_list_id=None,
        last_modified_ms=1710000700000,
    )
    after_partial_clear = await schedule.get_task(task_id)
    assert after_partial_clear.last_modified == 1710000700000
    assert after_partial_clear.links is None
    assert after_partial_clear.recurrence is None
    assert after_partial_clear.task_list_id is None
    assert after_partial_clear.detail == "New detail"
    assert after_partial_clear.importance == "low"

    await schedule.delete_task(task_id)
    await schedule.delete_group(group_id)


async def test_schedule_13_digit_millisecond_timestamp_precision(
    authenticated_client: Client,
) -> None:
    """Verify 13-digit millisecond timestamps precision for dueTime and lastModified."""
    schedule = ScheduleClient(authenticated_client)

    create_due_time = 1775649600000
    update_due_time = 1775617843699
    update_last_modified = 1775617843699

    create_resp = await authenticated_client.post(
        "/api/file/schedule/task",
        json={
            "taskListId": None,
            "title": "Millisecond Timestamp Precision Task",
            "dueTime": create_due_time,
        },
    )
    assert create_resp.status == 200
    create_data = await create_resp.json()
    assert create_data["success"] is True
    task_id = str(create_data["taskId"])

    get_res = await authenticated_client.get(f"/api/file/schedule/task/{task_id}")
    assert get_res.status == 200
    task_data = await get_res.json()
    assert task_data["dueTime"] == create_due_time

    list_res = await authenticated_client.post(
        "/api/file/schedule/task/all",
        json={},
    )
    assert list_res.status == 200
    list_data = await list_res.json()
    task_item = next(
        t for t in list_data["scheduleTask"] if str(t["taskId"]) == task_id
    )
    assert task_item["dueTime"] == create_due_time

    update_resp = await authenticated_client.put(
        "/api/file/schedule/task",
        json={
            "taskId": task_id,
            "dueTime": update_due_time,
            "lastModified": update_last_modified,
        },
    )
    assert update_resp.status == 200

    updated_get = await authenticated_client.get(f"/api/file/schedule/task/{task_id}")
    assert updated_get.status == 200
    updated_data = await updated_get.json()
    assert updated_data["dueTime"] == update_due_time
    assert updated_data["lastModified"] >= 1_000_000_000_000

    await schedule.delete_task(task_id)


@pytest.mark.parametrize("invalid_group_id", ["0", "", "nonexistent-group-id"])
async def test_create_task_rejects_nonexistent_task_list_id(
    authenticated_client: Client,
    invalid_group_id: str,
) -> None:
    """Verify creating a task with a non-existent taskListId is rejected with 400 (E0328)."""
    with pytest.raises(BadRequestException, match="E0328"):
        await authenticated_client.post(
            "/api/file/schedule/task",
            json={
                "taskListId": invalid_group_id,
                "title": "Invalid Group Task",
            },
        )


@pytest.mark.parametrize("invalid_group_id", ["0", "", "nonexistent-group-id"])
async def test_update_task_rejects_nonexistent_task_list_id(
    authenticated_client: Client,
    invalid_group_id: str,
) -> None:
    """Verify updating a task with a non-existent taskListId is rejected with 400 (E0328)."""
    schedule = ScheduleClient(authenticated_client)
    inbox_vo = await schedule.create_task(None, "Valid Inbox Task")
    assert inbox_vo.task_id is not None
    task_id = inbox_vo.task_id

    try:
        with pytest.raises(BadRequestException, match="E0328"):
            await authenticated_client.put(
                "/api/file/schedule/task",
                json={
                    "taskId": task_id,
                    "taskListId": invalid_group_id,
                    "title": "Attempt Invalid Group Move",
                },
            )

        detail = await schedule.get_task(task_id)
        assert detail.task_list_id is None
        assert detail.title == "Valid Inbox Task"
    finally:
        await schedule.delete_task(task_id)


@pytest.mark.parametrize("invalid_group_id", ["0", "", "nonexistent-group-id"])
async def test_batch_update_tasks_rejects_nonexistent_task_list_id(
    authenticated_client: Client,
    invalid_group_id: str,
) -> None:
    """Verify batch-updating tasks with a non-existent taskListId is rejected with 400 (E0328)."""
    schedule = ScheduleClient(authenticated_client)
    inbox_vo = await schedule.create_task(None, "Valid Inbox Task")
    assert inbox_vo.task_id is not None
    task_id = inbox_vo.task_id

    try:
        with pytest.raises(BadRequestException, match="E0328"):
            await authenticated_client.put(
                "/api/file/schedule/task/list",
                json={
                    "updateScheduleTaskList": [
                        {
                            "taskId": task_id,
                            "taskListId": invalid_group_id,
                        }
                    ]
                },
            )

        detail = await schedule.get_task(task_id)
        assert detail.task_list_id is None
    finally:
        await schedule.delete_task(task_id)


async def test_group_names_are_not_unique(authenticated_client: Client) -> None:
    """Verify multiple schedule groups may share the same title with distinct IDs."""
    schedule = ScheduleClient(authenticated_client)

    group1 = await schedule.create_group("Work")
    group2 = await schedule.create_group("Work")
    assert group1.task_list_id is not None
    assert group2.task_list_id is not None
    assert group1.task_list_id != group2.task_list_id

    groups = [g async for g in schedule.list_groups()]
    assert [g.title for g in groups] == ["Work", "Work"]

    await schedule.delete_group(group1.task_list_id)
    remaining = [g async for g in schedule.list_groups()]
    assert [g.task_list_id for g in remaining] == [group2.task_list_id]


async def _other_schedule_client(
    client: TestClient,
    user_service: UserService,
    email: str,
) -> ScheduleClient:
    other_user = await user_service.register(
        UserRegisterDTO(email=email, password="a" * 32)
    )
    assert client.app is not None
    other_key, _ = await client.app[API_KEY_SERVICE_KEY].create_key(
        other_user.id, "Other Schedule"
    )

    class OtherAuth(AbstractAuth):
        async def async_get_access_token(self) -> str:
            return other_key

    return ScheduleClient(
        Client(client.session, auth=OtherAuth(), host=str(client.make_url("")))
    )


async def test_schedule_user_isolation(
    client: TestClient,
    auth_headers: dict[str, str],
    schedule_client: ScheduleClient,
    user_service: UserService,
) -> None:
    """Verify users cannot see or delete another user's schedule groups."""
    schedule2 = await _other_schedule_client(
        client, user_service, "other_isolation@example.com"
    )

    g1 = await schedule_client.create_group("U1 Group")
    g2 = await schedule2.create_group("U2 Group")
    assert g1.task_list_id is not None
    assert g2.task_list_id is not None

    u1_groups = [g async for g in schedule_client.list_groups()]
    assert [g.task_list_id for g in u1_groups] == [g1.task_list_id]

    delete_resp = await client.delete(
        f"/api/file/schedule/group/{g2.task_list_id}", headers=auth_headers
    )
    assert delete_resp.status == 404
    u2_groups = [g async for g in schedule2.list_groups()]
    assert [g.task_list_id for g in u2_groups] == [g2.task_list_id]


async def test_shared_client_ids_across_users(
    client: TestClient,
    schedule_client: ScheduleClient,
    user_service: UserService,
) -> None:
    """Verify different users can use identical client-supplied group and task IDs."""
    schedule2 = await _other_schedule_client(
        client, user_service, "other_shared_ids@example.com"
    )

    shared_g1 = await schedule_client.create_group(
        "U1 Shared ID", task_list_id="shared-group-id"
    )
    shared_g2 = await schedule2.create_group(
        "U2 Shared ID", task_list_id="shared-group-id"
    )
    assert shared_g1.task_list_id == shared_g2.task_list_id == "shared-group-id"

    shared_t1 = await schedule_client.create_task(
        "shared-group-id", "U1 Task", task_id="shared-task-id"
    )
    shared_t2 = await schedule2.create_task(
        "shared-group-id", "U2 Task", task_id="shared-task-id"
    )
    assert shared_t1.task_id == shared_t2.task_id == "shared-task-id"


async def test_sort_only_batch_update_preserves_last_modified_and_matches_since(
    client: TestClient,
    auth_headers: dict[str, str],
    schedule_client: ScheduleClient,
) -> None:
    """Verify sort-only batch update preserves explicit older lastModified while matching since via sortTime."""
    group = await schedule_client.create_group("Sort Sync Group")
    assert group.task_list_id is not None

    create_resp = await client.post(
        "/api/file/schedule/task",
        json={
            "taskListId": group.task_list_id,
            "title": "Pinned task",
            "lastModified": 1710000001000,
        },
        headers=auth_headers,
    )
    assert create_resp.status == 200
    task_id = str((await create_resp.json())["taskId"])

    created_detail = await schedule_client.get_task(task_id)
    assert created_detail.last_modified == 1710000001000

    await schedule_client.batch_update_tasks(
        [
            UpdateScheduleTaskDTO(
                task_id=task_id,
                sort=3,
                sort_time=1710000005000,
                last_modified=1710000001000,
            )
        ]
    )

    reordered = await schedule_client.get_task(task_id)
    assert reordered.sort == 3
    assert reordered.sort_time == 1710000005000
    assert reordered.last_modified == 1710000001000

    delta = await schedule_client.get_tasks_all(next_sync_token=1710000002000)
    assert [t.task_id for t in delta.schedule_task] == [task_id]


async def test_batch_update_tasks_updates_timestamp_for_since_filter(
    authenticated_client: Client,
) -> None:
    """Verify batch_update_tasks advances update_time so incremental sync returns updated tasks."""
    schedule = ScheduleClient(authenticated_client)
    group = await schedule.create_group("Reorder Group")
    assert group.task_list_id is not None

    t1 = await schedule.create_task(group.task_list_id, "Task 1", sort=1)
    t2 = await schedule.create_task(group.task_list_id, "Task 2", sort=2)
    assert t1.task_id is not None and t2.task_id is not None

    initial = await schedule.get_tasks_all()
    assert initial.next_sync_token is not None
    sync_token = initial.next_sync_token

    empty_delta = await schedule.get_tasks_all(next_sync_token=sync_token + 1)
    assert empty_delta.schedule_task == []

    await asyncio.sleep(0.005)
    await schedule.batch_update_tasks(
        [
            UpdateScheduleTaskDTO(
                task_id=t1.task_id,
                sort=2,
                sort_time=sync_token + 100,
            )
        ]
    )

    detail = await schedule.get_task(t1.task_id)
    assert detail.sort == 2
    assert detail.last_modified is not None and detail.last_modified > sync_token

    delta = await schedule.get_tasks_all(next_sync_token=sync_token + 1)
    assert [t.task_id for t in delta.schedule_task] == [t1.task_id]


async def test_list_tasks_since_includes_tasks_at_cursor(
    client: TestClient,
    auth_headers: dict[str, str],
    authenticated_client: Client,
) -> None:
    """Tasks modified or sorted exactly at the since cursor are included in the incremental delta."""
    schedule = ScheduleClient(authenticated_client)
    group = await schedule.create_group("Cursor Group")
    assert group.task_list_id is not None
    cursor = 1710000001000

    async def _post_task(payload: dict[str, object]) -> str:
        resp = await client.post(
            "/api/file/schedule/task",
            json={"taskListId": group.task_list_id, **payload},
            headers=auth_headers,
        )
        assert resp.status == 200
        data = await resp.json()
        return str(data["taskId"])

    at_update_id = await _post_task(
        {"title": "Updated at cursor", "lastModified": cursor}
    )
    at_sort_id = await _post_task(
        {
            "title": "Sorted at cursor",
            "lastModified": cursor - 1000,
            "sortTime": cursor,
        }
    )
    at_planer_sort_id = await _post_task(
        {
            "title": "Planer-sorted at cursor",
            "lastModified": cursor - 1000,
            "planerSortTime": cursor,
        }
    )
    before_id = await _post_task(
        {"title": "Modified before cursor", "lastModified": cursor - 1000}
    )

    delta = await schedule.get_tasks_all(next_sync_token=cursor)
    returned_ids = {t.task_id for t in delta.schedule_task}
    assert returned_ids == {at_update_id, at_sort_id, at_planer_sort_id}
    assert before_id not in returned_ids


async def test_delete_missing_group_raises_not_found(
    authenticated_client: Client,
) -> None:
    """Verify delete_group maps HTTP 404 to NotFoundException."""
    schedule = ScheduleClient(authenticated_client)
    with pytest.raises(NotFoundException):
        await schedule.delete_group("nonexistent-group")


async def test_delete_missing_task_raises_not_found(
    authenticated_client: Client,
) -> None:
    """Verify delete_task maps HTTP 404 to NotFoundException."""
    schedule = ScheduleClient(authenticated_client)
    with pytest.raises(NotFoundException):
        await schedule.delete_task("nonexistent-task")


class _StaleOnceAuth(AbstractAuth):
    """Auth provider that serves an invalid token until reactive refresh runs."""

    def __init__(self, valid_token: str) -> None:
        self._token = "stale-token"
        self._valid_token = valid_token
        self.refresh_calls: list[str] = []

    async def async_get_access_token(self) -> str:
        return self._token

    async def async_refresh_access_token(self, failed_token: str) -> bool:
        self.refresh_calls.append(failed_token)
        self._token = self._valid_token
        return True


@pytest.mark.parametrize("operation", ["delete_group", "delete_task", "get_ical_feed"])
async def test_delete_and_ical_refresh_and_retry_on_401(
    authenticated_client: Client,
    operation: str,
) -> None:
    """Verify delete_group, delete_task, and get_ical_feed refresh and retry on 401."""
    setup_schedule = ScheduleClient(authenticated_client)
    group = await setup_schedule.create_group("Retry Group")
    assert group.task_list_id is not None
    task = await setup_schedule.create_task(group.task_list_id, "Retry Task")
    assert task.task_id is not None

    base_auth = authenticated_client.get_auth()
    assert base_auth is not None
    valid_token = await base_auth.async_get_access_token()
    stale_auth = _StaleOnceAuth(valid_token)
    schedule = ScheduleClient(authenticated_client.with_auth(stale_auth))

    if operation == "delete_group":
        await schedule.delete_group(group.task_list_id)
        assert [g async for g in setup_schedule.list_groups()] == []
    elif operation == "delete_task":
        await schedule.delete_task(task.task_id)
        assert [t async for t in setup_schedule.list_tasks(group.task_list_id)] == []
    else:
        ics = await schedule.get_ical_feed(group_id=group.task_list_id)
        assert "BEGIN:VCALENDAR" in ics
        assert "Retry Task" in ics

    assert stale_auth.refresh_calls == ["stale-token"]
