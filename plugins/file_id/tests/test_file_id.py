import os
from contextlib import asynccontextmanager
from math import inf
from pathlib import Path
from sqlite3 import OperationalError
from types import SimpleNamespace

import pytest
from anyio import Event, create_memory_object_stream, fail_after, sleep
from fps_file_id.file_id import _FileId
from jupyverse_file_watcher import Change, FileWatcher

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


async def wait_for_path(file_id, idx, path):
    with fail_after(10):
        while await file_id.get_path(idx) != path:
            await sleep(0.01)


async def next_change(watcher):
    with fail_after(10):
        return await anext(watcher)


async def test_files_are_not_listed_at_start(file_watcher):
    Path("a.txt").write_text("a")
    async with serve_file_ids(file_watcher) as file_id:
        assert await file_id.get_id("a.txt") is None
        assert await file_id.get_id(str(Path("a.txt").absolute())) is None
        idx = await file_id.index("a.txt")
        assert await file_id.get_id("a.txt") == idx
        assert await file_id.get_path(idx) == "a.txt"
        assert await file_id.index("missing.txt") is None


@pytest.mark.parametrize("change", list(Change))
async def test_id_survives_the_disappearance_of_its_file(file_watcher, change):
    file = Path("a.txt")
    file.write_text("a")
    async with serve_file_ids(file_watcher) as file_id:
        idx = await file_id.index("a.txt")
        watcher = file_id.watch("a.txt")
        file.unlink()
        # the reported change can be outdated
        file_watcher.notify((change, "a.txt"))
        await next_change(watcher)
        assert await file_id.get_id("a.txt") is None
        assert await file_id.index("a.txt") is None
        assert await file_id.get_path(idx) == "a.txt"

        file.write_text("b")
        file_watcher.notify((Change.added, "a.txt"))
        assert await next_change(watcher) == (Change.added, "a.txt")
        assert await file_id.get_id("a.txt") == idx
        assert await file_id.index("a.txt") == idx


async def test_rename_to_the_path_of_a_deleted_file(file_watcher):
    old, new = Path("old.txt"), Path("new.txt")
    old.write_text("old")
    new.write_text("new")
    async with serve_file_ids(file_watcher) as file_id:
        old_idx = await file_id.index("old.txt")
        new_idx = await file_id.index("new.txt")
        new.unlink()
        file_watcher.notify((Change.deleted, "new.txt"))
        old.rename(new)
        file_watcher.notify((Change.deleted, "old.txt"), (Change.added, "new.txt"))
        await wait_for_path(file_id, old_idx, "new.txt")
        assert await file_id.get_path(new_idx) == "new.txt"


@pytest.mark.parametrize(
    "batches",
    [
        pytest.param([[(Change.deleted, "old"), (Change.added, "new")]], id="together"),
        pytest.param([[(Change.deleted, "old")], [(Change.added, "new")]], id="deleted-first"),
        pytest.param([[(Change.added, "new")], [(Change.deleted, "old")]], id="added-first"),
        # macOS can merge the creation and the deletion of a path
        pytest.param([[(Change.added, "old"), (Change.added, "new")]], id="merged-events"),
    ],
)
@pytest.mark.parametrize("renamed", ["file", "folder"])
async def test_rename_is_followed(file_watcher, batches, renamed):
    Path("old").mkdir()
    Path("old/a.txt").write_text("a")
    old, new = ("old", "new") if renamed == "folder" else ("old/a.txt", "old/b.txt")
    new_path = "new/a.txt" if renamed == "folder" else new
    async with serve_file_ids(file_watcher) as file_id:
        idx = await file_id.index("old/a.txt")
        watcher = file_id.watch("old/a.txt")
        Path(old).rename(new)
        for batch in batches:
            file_watcher.notify(*((change, {"old": old, "new": new}[p]) for change, p in batch))
        await wait_for_path(file_id, idx, new_path)
        await next_change(watcher)
        assert await file_id.get_id(new_path) == idx
        assert await file_id.get_id("old/a.txt") is None

        watcher = file_id.watch(new_path)
        Path(new_path).write_text("changed")
        file_watcher.notify((Change.modified, new_path))
        assert await next_change(watcher) == (Change.modified, new_path)


async def test_rename_right_after_a_save_is_followed(file_watcher):
    file = Path("a.txt")
    file.write_text("a")
    os.utime(file, (1, 1))
    async with serve_file_ids(file_watcher) as file_id:
        idx = await file_id.index("a.txt")
        file.write_text("saved")
        assert await file_id.index("a.txt") == idx
        file.rename("b.txt")
        file_watcher.notify((Change.deleted, "a.txt"), (Change.added, "b.txt"))
        await wait_for_path(file_id, idx, "b.txt")


@pytest.mark.parametrize("same", ["inode", "mtime"])
async def test_another_file_is_not_taken_for_a_renamed_one(file_watcher, same):
    file, other = Path("a.txt"), Path("b.txt")
    file.write_text("a")
    os.utime(file, (1, 1))
    async with serve_file_ids(file_watcher) as file_id:
        idx = await file_id.index("a.txt")
        watcher = file_id.watch("a.txt")
        if same == "inode":
            # a new file often gets the inode of a deleted one
            file.rename(other)
            os.utime(other, (2, 2))
        else:
            other.write_text("b")
            os.utime(other, (1, 1))
            file.unlink()
        file_watcher.notify((Change.deleted, "a.txt"), (Change.added, "b.txt"))
        await next_change(watcher)
        assert await file_id.get_path(idx) == "a.txt"


async def test_big_inode(file_watcher, monkeypatch):
    # Windows and some file systems use all the 64 bits, or more
    state = SimpleNamespace(st_ino=2**128 - 1, st_mtime_ns=1)
    Path("a.txt").write_text("a")
    async with serve_file_ids(file_watcher) as file_id:
        with monkeypatch.context() as patch:
            patch.setattr("os.stat", lambda *args, **kwargs: state)
            idx = await file_id.index("a.txt")
        assert await file_id.get_id("a.txt") == idx


async def test_failed_write_to_the_database(file_watcher, monkeypatch):
    async def fail():
        raise OperationalError("database or disk is full")

    file = Path("a.txt")
    file.write_text("a")
    os.utime(file, (1, 1))
    async with serve_file_ids(file_watcher) as file_id:
        idx = await file_id.index("a.txt")
        watcher = file_id.watch("a.txt")
        with monkeypatch.context() as patch:
            patch.setattr(file_id._db, "commit", fail)
            file.write_text("changed")
            file_watcher.notify((Change.modified, "a.txt"))
            assert await next_change(watcher) == (Change.modified, "a.txt")
        file.rename("b.txt")
        file_watcher.notify((Change.deleted, "a.txt"), (Change.added, "b.txt"))
        await wait_for_path(file_id, idx, "b.txt")
