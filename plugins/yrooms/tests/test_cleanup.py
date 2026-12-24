from unittest.mock import AsyncMock, Mock

import pytest
from anyio import Event, create_task_group, fail_after, wait_all_tasks_blocked
from fps_yrooms.config import YRoomsConfig
from fps_yrooms.yrooms import YRoom
from jupyverse_yrooms import AsyncChannel


class Client(AsyncChannel):
    id = "test"

    def __init__(self):
        self.connected = Event()
        self.disconnect = Event()

    async def send(self, message: bytes) -> None:
        self.connected.set()

    async def receive(self) -> bytes:
        await self.disconnect.wait()
        raise StopAsyncIteration


@pytest.mark.anyio
@pytest.mark.parametrize("stored", [False, True])
async def test_reconnect_before_cleanup_starts(stored):
    config = YRoomsConfig(document_cleanup_delay=0)
    room = YRoom(Mock(), Mock(), Mock(), config, "test", sync=False)
    if stored:
        room._id_of_file = "file-id"
        room._get_file_path = AsyncMock(return_value="file.txt")

    first = Client()
    first.disconnect.set()
    second = Client()
    lookup_started = Event()
    resume = Event()

    async def get_path(file_id):
        if not lookup_started.is_set():
            lookup_started.set()
            await resume.wait()
        return "file.txt"

    async def check_connection():
        if stored:
            await lookup_started.wait()
            await wait_all_tasks_blocked()
            resume.set()
        await second.connected.wait()
        await wait_all_tasks_blocked()
        assert not room._close_event.is_set()
        second.disconnect.set()

    with fail_after(5):
        async with room:
            await room.serve(first)
            if stored:
                room._get_file_path = get_path
            # No checkpoint between scheduling cleanup and serving the next client.
            async with create_task_group() as tg:
                tg.start_soon(check_connection)
                await room.serve(second)
            await room._close_event.wait()


@pytest.mark.anyio
async def test_failed_send_and_disconnect_schedule_one_cleanup():
    room = YRoom(Mock(), Mock(), Mock(), YRoomsConfig(), "test", sync=False)
    client = Client()
    close = AsyncMock(wraps=room.close)
    room.close = close
    with fail_after(5):
        async with room:
            room.clients.add(client)
            # Both the broadcast loop and the connection handler can remove the same client.
            await room._remove_client(client)
            await room._remove_client(client)
            await room._close_event.wait()
            await wait_all_tasks_blocked()
            close.assert_awaited_once()


@pytest.mark.anyio
async def test_reconnect_during_cleanup_delay(monkeypatch):
    started = Event()
    resume = Event()

    async def delay(seconds):
        started.set()
        await resume.wait()

    monkeypatch.setattr("fps_yrooms.yrooms.sleep", delay)
    room = YRoom(Mock(), Mock(), Mock(), YRoomsConfig(), "test", sync=False)
    room._id_of_file = "file-id"
    room._get_file_path = AsyncMock(return_value="file.txt")
    first = Client()
    first.disconnect.set()
    second = Client()
    with fail_after(5):
        async with room:
            await room.serve(first)
            await started.wait()
            async with create_task_group() as tg:
                tg.start_soon(room.serve, second)
                await second.connected.wait()
                resume.set()
                await wait_all_tasks_blocked()
                assert not room._close_event.is_set()
                second.disconnect.set()
            await room._close_event.wait()
