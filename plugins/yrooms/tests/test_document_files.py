import json
import os
from contextlib import asynccontextmanager
from functools import partial
from itertools import count
from math import inf
from pathlib import Path
from sqlite3 import OperationalError

import pytest
from anyio import Event, create_memory_object_stream, fail_after, move_on_after, sleep
from anyioutils import ResourceLock
from fps_contents.routes import _Contents
from fps_file_id.file_id import _FileId
from fps_file_watcher.file_watcher import _FileWatcher
from fps_yrooms.config import YRoomsConfig
from fps_yrooms.yrooms import YRoom
from fps_ystore_sqlite.main import YStoreSQLiteModule
from fps_ystore_sqlite.ystore import SQLiteYStore
from jupyverse_file_watcher import Change, FileWatcher
from jupyverse_yrooms import YRoomFactory, YRooms
from jupyverse_ystore import YStoreFactory
from pycrdt import Doc, Text

pytestmark = pytest.mark.anyio

SAVE_DELAY = 0.05
LONG_AFTER_A_SAVE = 10 * SAVE_DELAY


class ManualFileWatcher(FileWatcher):
    def __init__(self):
        self._send, self._receive = create_memory_object_stream(inf)

    async def watch(self, path, stop_event=None):
        async for changes in self._receive:
            yield {(change, str(Path(path) / changed_path)) for change, changed_path in changes}

    def notify(self, *changes):
        self._send.send_nowait(changes)


class Pause:
    def __init__(self):
        self.reached = Event()
        self.end = Event()


class FileContents(_Contents):
    """Contents without routes, in which a read or a write can be made to pause or fail."""

    def __init__(self):
        self.file_lock = ResourceLock()
        self.writes = 0
        self.write_error = None
        self.pause_after_write = None
        self.pause_in_load = None

    async def read_content(self, path, get_content, file_format=None, untrust=True):
        content = await super().read_content(path, get_content, file_format, untrust)
        if get_content and untrust:
            await self._pause("pause_in_load")
        return content

    async def write_content(self, content):
        if self.write_error is not None:
            raise self.write_error
        await super().write_content(content)
        self.writes += 1
        await self._pause("pause_after_write")

    async def _pause(self, name):
        pause = getattr(self, name)
        if pause is not None:
            setattr(self, name, None)
            pause.reached.set()
            with move_on_after(10):
                await pause.end.wait()


class OpenDocument:
    def __init__(self, room, contents, file_id):
        self.contents = contents
        self.file_id = file_id
        self._ydoc = room.jupyter_ydoc
        self._ystore = room._ystore

    @property
    def content(self):
        return self._ydoc.source

    @content.setter
    def content(self, value):
        self._ydoc.source = value
        # like JupyterLab
        self._ydoc.dirty = True

    async def read_stored_content(self):
        ydoc = Doc()
        await self._ystore.apply_updates(ydoc)
        return str(ydoc.get("source", type=Text))

    async def wait_saved(self):
        await wait_until(lambda: not self._ydoc.dirty)
        # a later change of the file must get another modification time
        await sleep(SAVE_DELAY / 2)


@pytest.fixture
def file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    return old_file(Path("a.txt"), "opened")


@pytest.fixture
def file_watcher():
    return ManualFileWatcher()


def old_file(path, content, mtime=1):
    path.write_text(content)
    os.utime(path, (mtime, mtime))
    return path


@asynccontextmanager
async def open_document(
    path, file_watcher, file_format="text", file_type="file", save_delay=SAVE_DELAY
):
    stop_event = Event()
    contents = FileContents()
    config = YRoomsConfig(document_save_delay=save_delay)
    async with (
        YStoreSQLiteModule("ystore_sqlite") as ystore_sqlite,
        _FileId(file_watcher, ".fileid.db", stop_event) as file_id,
    ):
        ystore_factory = await ystore_sqlite.get(YStoreFactory)
        room_factory = YRoomFactory(partial(YRoom, contents, file_id, ystore_factory, config))
        async with YRooms(room_factory, stop_event) as rooms:
            idx = await file_id.index(path.as_posix())
            room = await rooms.get_room(f"{file_format}:{file_type}:{idx}")
            yield OpenDocument(room, contents, file_id)
            stop_event.set()


async def wait_until(condition):
    with fail_after(10):
        while not condition():
            await sleep(0.01)


def notebook(source, **metadata):
    cell = {"id": "0", "cell_type": "raw", "source": source, "metadata": {}}
    return {"cells": [cell], "metadata": metadata, "nbformat": 4, "nbformat_minor": 5}


async def test_deleted_file_comes_back(file, file_watcher):
    async with open_document(file, file_watcher) as document:
        file.unlink()
        file_watcher.notify((Change.deleted, "a.txt"))
        await sleep(LONG_AFTER_A_SAVE)
        assert document.content == "opened"
        file.write_text("back")
        file_watcher.notify((Change.added, "a.txt"))
        await wait_until(lambda: document.content == "back")


async def test_file_replaced_by_an_older_one_is_read(file, file_watcher):
    async with open_document(file, file_watcher) as document:
        old_file(Path("older.txt"), "older", mtime=0).replace(file)
        file_watcher.notify((Change.added, "a.txt"))
        await wait_until(lambda: document.content == "older")


async def test_failed_save_that_truncates_the_file_keeps_the_document(file, file_watcher):
    async with open_document(file, file_watcher) as document:
        document.contents.write_error = OSError("No space left on device")
        document.content = "edited"
        file.write_text("")
        file_watcher.notify((Change.modified, "a.txt"))
        await sleep(LONG_AFTER_A_SAVE)
        assert document.content == "edited"
        document.contents.write_error = None
        file_watcher.notify((Change.modified, "a.txt"))
        await wait_until(lambda: file.read_text() == "edited")


async def test_edit_while_the_file_is_gone_is_saved_when_it_comes_back(file, file_watcher):
    async with open_document(file, file_watcher) as document:
        file.rename("elsewhere.txt")
        document.content = "edited"
        await sleep(LONG_AFTER_A_SAVE)
        assert not file.exists()
        Path("elsewhere.txt").rename(file)
        file_watcher.notify((Change.added, "a.txt"))
        await wait_until(lambda: file.read_text() == "edited")
        assert document.content == "edited"


async def test_half_written_file_is_read_once_complete(file, file_watcher):
    path = old_file(Path("a.ipynb"), json.dumps(notebook("opened")))
    async with open_document(path, file_watcher, "json", "notebook") as document:
        changed = json.dumps(notebook("changed"))
        path.write_text(changed[:20])
        file_watcher.notify((Change.modified, "a.ipynb"))
        await sleep(LONG_AFTER_A_SAVE)
        assert document.content["cells"][0]["source"] == "opened"
        path.write_text(changed)
        file_watcher.notify((Change.modified, "a.ipynb"))
        await wait_until(lambda: document.content["cells"][0]["source"] == "changed")


async def test_failed_save_is_tried_again_after_the_next_edit(file, file_watcher):
    async with open_document(file, file_watcher) as document:
        document.contents.write_error = OSError("No space left on device")
        document.content = "edited"
        await sleep(LONG_AFTER_A_SAVE)
        assert file.read_text() == "opened"
        document.contents.write_error = None
        document.content = "edited again"
        await wait_until(lambda: file.read_text() == "edited again")


async def test_failed_write_to_the_ystore_is_made_up_for(file, file_watcher, monkeypatch):
    async def fail(self, data):
        raise OperationalError("database or disk is full")

    async with open_document(file, file_watcher) as document:
        with monkeypatch.context() as patch:
            patch.setattr(SQLiteYStore, "write", fail)
            document.content = "edited"
            await document.wait_saved()
        document.content = "edited again"
        with fail_after(10):
            while await document.read_stored_content() != "edited again":
                await sleep(0.01)


async def test_file_changed_after_a_save_is_not_overwritten(file, file_watcher):
    async with open_document(file, file_watcher) as document:
        document.content = "edited"
        await document.wait_saved()
        file.write_text("changed outside")
        # the file watcher has not reported the change yet
        await sleep(LONG_AFTER_A_SAVE)
        assert file.read_text() == "changed outside"
        file_watcher.notify((Change.modified, "a.txt"))
        await wait_until(lambda: document.content == "changed outside")
        await sleep(LONG_AFTER_A_SAVE)
        assert file.read_text() == "changed outside"


async def test_notebook_is_only_written_when_edited(file, file_watcher):
    # saving removes orig_nbformat from the file, not from the document
    path = old_file(Path("a.ipynb"), json.dumps(notebook("opened", orig_nbformat=4)))
    async with open_document(path, file_watcher, "json", "notebook") as document:
        await sleep(LONG_AFTER_A_SAVE)
        assert document.contents.writes == 0
        document.content = notebook("edited", orig_nbformat=4)
        await wait_until(lambda: document.contents.writes == 1)
        await sleep(LONG_AFTER_A_SAVE)
        assert document.contents.writes == 1


async def test_text_typed_during_a_save_is_kept(file, file_watcher):
    async with open_document(file, file_watcher) as document:
        pause = document.contents.pause_after_write = Pause()
        document.content = "edited"
        with fail_after(10):
            await pause.reached.wait()
        document.content = "edited, and more"
        file_watcher.notify((Change.modified, "a.txt"))
        await sleep(LONG_AFTER_A_SAVE)
        assert document.content == "edited, and more"
        pause.end.set()
        await wait_until(lambda: file.read_text() == "edited, and more")
        assert document.content == "edited, and more"


async def test_text_typed_while_the_file_is_read_is_kept(file, file_watcher):
    async with open_document(file, file_watcher) as document:
        pause = document.contents.pause_in_load = Pause()
        file.write_text("changed outside")
        file_watcher.notify((Change.modified, "a.txt"))
        with fail_after(10):
            await pause.reached.wait()
        document.content = "typed"
        # leave time for a save, which must not overlap
        await sleep(LONG_AFTER_A_SAVE)
        pause.end.set()
        await sleep(LONG_AFTER_A_SAVE)
        await wait_until(lambda: file.read_text() == "typed")
        assert document.content == "typed"


async def test_changed_file_is_read_if_the_edit_is_undone(file, file_watcher):
    async with open_document(file, file_watcher, save_delay=1) as document:
        document.content = "typed"
        file.write_text("changed outside")
        file_watcher.notify((Change.modified, "a.txt"))
        # leave time to ignore the file, because the document was edited
        await sleep(0.3)
        document.content = "opened"
        await wait_until(lambda: document.content == "changed outside")
        assert file.read_text() == "changed outside"


@pytest.mark.parametrize("renamed", ["file", "folder"])
async def test_renamed_file_is_followed(file, file_watcher, renamed):
    Path("old").mkdir()
    path = old_file(Path("old/a.txt"), "opened")
    old, new = (Path("old"), Path("new")) if renamed == "folder" else (path, Path("old/b.txt"))
    new_path = new / "a.txt" if renamed == "folder" else new
    async with open_document(path, file_watcher) as document:
        document.content = "edited"
        await document.wait_saved()
        # the file watcher has not reported the save yet
        old.rename(new)
        file_watcher.notify((Change.deleted, old.as_posix()), (Change.added, new.as_posix()))
        await wait_until(lambda: document._ydoc.path == new_path.as_posix())
        document.content = "edited again"
        await document.wait_saved()
        assert new_path.read_text() == "edited again"
        assert not path.exists()
        new_path.write_text("changed outside")
        file_watcher.notify((Change.modified, new_path.as_posix()))
        await wait_until(lambda: document.content == "changed outside")


async def test_with_the_real_file_watcher(file):
    contents = (f"changed {i}" for i in count())

    async def change_until_read(path):
        # the first changes are lost if the watcher has not started yet
        for _ in range(20):
            content = next(contents)
            path.write_text(content)
            for _ in range(20):
                if document.content == content:
                    return
                await sleep(0.05)
        raise AssertionError("change not read")

    Path("folder").mkdir()
    path = old_file(Path("folder/a.txt"), "opened")
    async with open_document(path, _FileWatcher()) as document:
        await change_until_read(path)
        await sleep(0.5)
        renamed = path.rename("folder/b.txt")
        await wait_until(lambda: document._ydoc.path == "folder/b.txt")
        await change_until_read(renamed)
        renamed.unlink()
        await sleep(0.5)
        await change_until_read(renamed)
