from contextlib import AsyncExitStack
from types import TracebackType
from typing import Self
from uuid import uuid4

import structlog
from anyio import Event, Lock, Path, create_task_group
from jupyverse_file_id import FileId
from jupyverse_file_watcher import Change, FileWatcher
from sqlite_anyio import connect

logger = structlog.get_logger()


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
        if await get_mtime(path) is None:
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
        mtime = await get_mtime(path)
        if mtime is None:
            return None

        async with self._lock, await self._db.cursor() as cursor:
            idx = await self._get_id(path)
            if idx is None:
                idx = uuid4().hex
                await cursor.execute("INSERT INTO fileids VALUES (?, ?, ?)", (idx, path, mtime))
            else:
                # the file is back after it was deleted
                await cursor.execute("UPDATE fileids SET mtime = ? WHERE path = ?", (mtime, path))
            await self._db.commit()
            return idx

    async def init_db(self):
        async with await self._db.cursor() as cursor:
            await cursor.execute("DROP TABLE IF EXISTS fileids")
            # a path is not unique: a file can be renamed to the path of another one
            await cursor.execute(
                "CREATE TABLE fileids "
                "(id TEXT PRIMARY KEY, path TEXT NOT NULL, mtime REAL NOT NULL)"
            )
            await self._db.commit()

    async def watch_files(self):
        here = await Path().absolute()
        async for changes in self.file_watcher.watch(here, stop_event=self.stop_event):
            async with await self._db.cursor() as cursor:
                deleted_paths = set()
                added_paths = set()
                for change, changed_path in changes:
                    # get relative path
                    changed_path = Path(changed_path).relative_to(here)
                    changed_path_str = str(changed_path)

                    if change == Change.deleted:
                        logger.debug("File was deleted", path=changed_path_str)
                        await cursor.execute(
                            "SELECT COUNT(*) FROM fileids WHERE path = ?", (changed_path_str,)
                        )
                        if not (await cursor.fetchone())[0]:
                            # path is not indexed, ignore
                            logger.debug(
                                "File is not indexed, ignoring",
                                path=changed_path_str,
                            )
                            continue
                        # path is indexed
                        await maybe_rename(
                            self._db, changed_path_str, deleted_paths, added_paths, False
                        )
                    elif change == Change.added:
                        logger.debug("File was added", path=changed_path_str)
                        await maybe_rename(
                            self._db, changed_path_str, added_paths, deleted_paths, True
                        )
                    elif change == Change.modified:
                        logger.debug("File was modified", path=changed_path_str)
                        if changed_path_str == self.db_path:
                            continue
                        await cursor.execute(
                            "SELECT COUNT(*) FROM fileids WHERE path = ?", (changed_path_str,)
                        )
                        if not (await cursor.fetchone())[0]:
                            # path is not indexed, ignore
                            logger.debug(
                                "File is not indexed, ignoring",
                                path=changed_path_str,
                            )
                            continue
                        mtime = await get_mtime(changed_path_str)
                        if mtime is None:
                            # the file was deleted since
                            continue
                        await cursor.execute(
                            "UPDATE fileids SET mtime = ? WHERE path = ?",
                            (mtime, changed_path_str),
                        )

                # a deleted file keeps its ID, because it can come back
                await self._db.commit()

                for change in changes:
                    changed_path = change[1]
                    # get relative path
                    relative_changed_path = str(
                        Path(changed_path).relative_to(await Path().absolute())
                    )
                    relative_change = (change[0], relative_changed_path)
                    for watcher in self.watchers.get(relative_changed_path, []):
                        watcher.notify(relative_change)

    def watch(self, path: str) -> Watcher:
        watcher = Watcher(path)
        self.watchers.setdefault(path, []).append(watcher)
        return watcher

    def unwatch(self, path: str, watcher: Watcher):
        self.watchers[path].remove(watcher)


async def get_mtime(path, db=None) -> float | None:
    if db:
        async with await db.cursor() as cursor:
            await cursor.execute("SELECT mtime FROM fileids WHERE path = ?", (path,))
            for (mtime,) in await cursor.fetchall():
                return mtime
            # deleted file is not in database
            return None
    try:
        mtime = (await Path(path).stat()).st_mtime
    except OSError:
        return None
    return mtime


async def maybe_rename(
    db, changed_path: str, changed_paths: set[str], other_paths: set[str], is_added_path: bool
) -> None:
    # check if the same file was added/deleted, this would be a rename
    db_or_fs1, db_or_fs2 = db, None
    if is_added_path:
        db_or_fs1, db_or_fs2 = db_or_fs2, db_or_fs1
    mtime1 = await get_mtime(changed_path, db_or_fs1)
    if mtime1 is None:
        return
    for other_path in other_paths:
        mtime2 = await get_mtime(other_path, db_or_fs2)
        if mtime1 == mtime2:
            # same files, according to modification times
            path1, path2 = changed_path, other_path
            if is_added_path:
                path1, path2 = path2, path1
            logger.debug("File was renamed", from_path=path1, to_path=path2)
            async with await db.cursor() as cursor:
                await cursor.execute("UPDATE fileids SET path = ? WHERE path = ?", (path2, path1))
                other_paths.remove(other_path)
                return
    changed_paths.add(changed_path)
