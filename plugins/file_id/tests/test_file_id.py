from contextlib import asynccontextmanager
from math import inf
from pathlib import Path

import pytest
from anyio import Event, create_memory_object_stream
from fps_file_id.file_id import _FileId
from jupyverse_file_watcher import FileWatcher

pytestmark = pytest.mark.anyio


class ManualFileWatcher(FileWatcher):
    def __init__(self):
        self._send, self._receive = create_memory_object_stream(inf)

    async def watch(self, path, stop_event=None):
        async for changes in self._receive:
            yield {(change, str(Path(path) / changed_path)) for change, changed_path in changes}

    def notify(self, *changes):
        self._send.send_nowait(changes)


@pytest.fixture
def file_watcher(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    return ManualFileWatcher()


@asynccontextmanager
async def serve_file_ids(file_watcher):
    stop_event = Event()
    async with _FileId(file_watcher, ".fileid.db", stop_event) as file_id:
        yield file_id
        stop_event.set()


async def test_files_are_not_listed_at_start(file_watcher):
    Path("a.txt").write_text("a")
    async with serve_file_ids(file_watcher) as file_id:
        assert await file_id.get_id("a.txt") is None
        assert await file_id.get_id(str(Path("a.txt").absolute())) is None
        idx = await file_id.index("a.txt")
        assert await file_id.get_id("a.txt") == idx
        assert await file_id.get_path(idx) == "a.txt"
        assert await file_id.index("missing.txt") is None
