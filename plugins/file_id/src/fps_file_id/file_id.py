import os
from collections.abc import Iterable, Iterator
from contextlib import AsyncExitStack
from pathlib import PurePosixPath
from types import TracebackType
from typing import Self
from uuid import uuid4

import structlog
from anyio import Event, Lock, Path, create_task_group, to_thread
from jupyverse_file_id import FileId
from jupyverse_file_watcher import Change, FileChange, FileWatcher
from sqlite_anyio import connect

logger = structlog.get_logger()

FileState = tuple[str, int]


class Watcher:
    def __init__(self, path: str) -> None:
        self.path = path
        self._event = Event()

    def __aiter__(self):
        return self

    async def __anext__(self):
        await self._event.wait()
        self._event = Event()
        return self._change

    def notify(self, change):
        self._change = change
        self._event.set()


class _FileId(FileId):
    watchers: dict[str, list[Watcher]]

    def __init__(self, file_watcher: FileWatcher, db_path: str, stop_event: Event):
        self.file_watcher = file_watcher
        self.db_path = db_path
        self.watchers = {}
        self.stop_event = stop_event
        self._lock = Lock()

    async def __aenter__(self) -> Self:
        self._exit_stack = None
        async with AsyncExitStack() as exit_stack:
            self.task_group = await exit_stack.enter_async_context(create_task_group())
            self.task_group.start_soon(self._cancel_on_stop)
            self._db = await exit_stack.enter_async_context(await connect(self.db_path))
            await self.init_db()
            self.task_group.start_soon(self.watch_files)
            self._exit_stack = exit_stack.pop_all()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> bool | None:
        if self._exit_stack is None:
            return None
        return await self._exit_stack.__aexit__(exc_type, exc_val, exc_tb)

    async def _cancel_on_stop(self) -> None:
        await self.stop_event.wait()
        self.task_group.cancel_scope.cancel()

    async def get_id(self, path: str) -> str | None:
        if await to_thread.run_sync(get_file_state, path) is None:
            return None
        return await self._get_id(path)

    async def _get_id(self, path: str) -> str | None:
        async with await self._db.cursor() as cursor:
            await cursor.execute("SELECT id FROM fileids WHERE path = ?", (path,))
            for (idx,) in await cursor.fetchall():
                return idx
            return None

    async def get_path(self, idx: str) -> str | None:
        async with await self._db.cursor() as cursor:
            await cursor.execute("SELECT path FROM fileids WHERE id = ?", (idx,))
            for (path,) in await cursor.fetchall():
                return path
            return None

    async def index(self, path: str) -> str | None:
        async with self._lock, await self._db.cursor() as cursor:
            state = await to_thread.run_sync(get_file_state, path)
            if state is None:
                return None

            idx = await self._get_id(path)
            if idx is None:
                idx = uuid4().hex
                await cursor.execute("INSERT INTO fileids VALUES (?, ?, ?, ?)", (idx, path, *state))
            else:
                # the file is back after it was deleted, or was just saved
                await cursor.execute(
                    "UPDATE fileids SET inode = ?, mtime = ? WHERE path = ?", (*state, path)
                )
            await self._db.commit()
            return idx

    async def init_db(self):
        async with await self._db.cursor() as cursor:
            await cursor.execute("DROP TABLE IF EXISTS fileids")
            # a path is not unique: a file can be renamed to the path of another one
            await cursor.execute(
                "CREATE TABLE fileids "
                "(id TEXT PRIMARY KEY, path TEXT NOT NULL, "
                "inode TEXT NOT NULL, mtime INTEGER NOT NULL)"
            )
            await self._db.commit()

    async def watch_files(self):
        here = await Path().absolute()
        async for absolute_changes in self.file_watcher.watch(here, stop_event=self.stop_event):
            # like in JupyterLab, paths are relative and use "/" on all platforms
            changes = {
                (change, Path(path).relative_to(here).as_posix())
                for change, path in absolute_changes
            }
            renamed_paths = set()
            try:
                renamed_paths = await self._follow_files({path for _, path in changes})
            except Exception as exception:
                # e.g. the disk is full
                logger.warning("Could not update file IDs", error=repr(exception))
            self._notify(changes | {(Change.deleted, path) for path in renamed_paths})

    async def _follow_files(self, changed_paths: set[str]) -> set[str]:
        """Update the indexed files, and return the previous paths of those that were renamed."""
        async with self._lock, await self._db.cursor() as cursor:
            # updating the database changes its file
            await cursor.execute("SELECT * FROM fileids WHERE path != ?", (self.db_path,))
            files = await cursor.fetchall()
            changed_files = await to_thread.run_sync(find_changed_files, files, changed_paths)
            renamed_paths = set()
            for idx, path, new_path, state in changed_files:
                await cursor.execute(
                    "UPDATE fileids SET path = ?, inode = ?, mtime = ? WHERE id = ?",
                    (new_path, *state, idx),
                )
                if new_path != path:
                    logger.debug("File was renamed", from_path=path, to_path=new_path)
                    renamed_paths.add(path)
            await self._db.commit()
            return renamed_paths

    def _notify(self, changes: set[FileChange]) -> None:
        for path, watchers in self.watchers.items():
            # a change of a parent directory can concern the file
            paths = {path, *map(str, PurePosixPath(path).parents)}
            for change, changed_path in changes:
                if changed_path in paths:
                    for watcher in watchers:
                        watcher.notify((change, path))

    def watch(self, path: str) -> Watcher:
        watcher = Watcher(path)
        self.watchers.setdefault(path, []).append(watcher)
        return watcher

    def unwatch(self, path: str, watcher: Watcher):
        self.watchers[path].remove(watcher)


def get_file_state(path: str) -> FileState | None:
    """What a file keeps when it is renamed, or None if it doesn't exist.

    The inode is not enough: a new file can get the inode of a deleted one.
    """
    try:
        stat = os.stat(path)
    except (OSError, ValueError):
        return None
    # an inode can be too big for an SQLite integer
    return str(stat.st_ino), stat.st_mtime_ns


def find_changed_files(
    files: Iterable[tuple[str, str, str, int]], changed_paths: set[str]
) -> list[tuple[str, str, str, FileState]]:
    """Return the ID, previous path, current path and state of the files that changed.

    Only trust the file system: the kind and the order of the reported changes depend on the
    platform, and the two halves of a renaming can be reported separately.
    """
    changed_files = []
    for idx, path, *previous_state in files:
        state = get_file_state(path)
        if state is not None:
            if state != tuple(previous_state):
                changed_files.append((idx, path, path, state))
            continue
        for new_path in get_possible_paths(path, changed_paths):
            state = get_file_state(new_path)
            if state == tuple(previous_state):
                changed_files.append((idx, path, new_path, state))
                break
    return changed_files


def get_possible_paths(path: str, changed_paths: set[str]) -> Iterator[str]:
    """Return where a file could be after a renaming: at a changed path, or under it if it is a
    directory."""
    parts = PurePosixPath(path).parts
    for changed_path in changed_paths:
        yield changed_path
        for i in range(len(parts)):
            yield str(PurePosixPath(changed_path, *parts[i:]))
