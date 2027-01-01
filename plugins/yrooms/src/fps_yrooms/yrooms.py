from collections.abc import Awaitable, Callable
from copy import deepcopy
from datetime import datetime
from typing import Any

import structlog
from anyio import (
    CancelScope,
    Lock,
    sleep,
)
from anyio.abc import TaskStatus
from jupyter_ydoc import ydocs as YDOCS
from jupyverse_contents import Contents
from jupyverse_file_id import FileId
from jupyverse_yrooms import AsyncChannel
from jupyverse_yrooms import YRoom as _YRoom
from jupyverse_ystore import YDocNotFound, YStoreFactory
from pycrdt import (
    Doc,
    YMessageType,
    YSyncMessageType,
    handle_sync_message,
)

from .config import YRoomsConfig

logger = structlog.get_logger()
YFILE = YDOCS["file"]


class YRoom(_YRoom):
    def __init__(
        self,
        contents: Contents,
        file_id: FileId,
        ystore_factory: YStoreFactory,
        config: YRoomsConfig,
        id: str,
        sync: bool = True,
        doc: Doc | None = None,
        permissions: dict[str, list[str]] | None = None,
    ) -> None:
        super().__init__(id, sync, doc=doc)
        self._contents = contents
        self._file_id = file_id
        self._ystore_factory = ystore_factory
        self._config = config
        self._close_room_cancel_scope: CancelScope | None = None
        self._write_to_file_cancel_scope: CancelScope | None = None
        self._id_of_file: str | None = None
        self._last_modified: datetime | None = None
        self._synced_content: Any = None
        self._sync_lock = Lock()
        self._can_write = permissions is None or "write" in permissions.get("yjs", [])

    async def serve(self, client: AsyncChannel) -> None:
        # cancel the closing of the room if it was scheduled:
        if self._close_room_cancel_scope is not None:
            self._close_room_cancel_scope.cancel()
            self._close_room_cancel_scope = None
        kwargs = {"id": self.id}
        if self._id_of_file is not None:
            file_path = await self._get_file_path(self._id_of_file)
            assert file_path is not None
            kwargs["file_path"] = file_path
        logger.info("Client connected", **kwargs)
        await super().serve(client)
        logger.info("Client disconnected", **kwargs)

    async def run(self, *, task_status: TaskStatus[None]) -> None:
        kwargs = {"id": self.id}
        if self.id.count(":") >= 2:
            # it is a stored document (e.g. a notebook)
            self._file_format, self._file_type, self._id_of_file = self.id.split(":", 2)
            self._jupyter_ydoc = YDOCS.get(self._file_type, YFILE)(self.doc)
            self._jupyter_ydoc.ystate["file_id"] = self._id_of_file
            file_path = await self._get_file_path(self._id_of_file)
            assert file_path is not None
            kwargs["file_path"] = file_path
            logger.info("Opening collaboration room", **kwargs)
            model = await self._contents.read_content(file_path, True, self._file_format)
            assert model.last_modified is not None
            self._last_modified = to_datetime(model.last_modified)
            updates_file_path = f".{self._file_type}:{self._id_of_file}.y"
            async with self._ystore_factory(path=updates_file_path) as self._ystore:
                # try to apply Y updates from the YStore for this document
                try:
                    await self._ystore.apply_updates(self.doc)
                    read_from_source = False
                except YDocNotFound:
                    # YDoc not found in the YStore, create the document from
                    # the source file (no change history)
                    read_from_source = True
                    logger.info("Document not found in YStore", file_path=file_path, id=self.id)
                if not read_from_source:
                    # if YStore updates and source file are out-of-sync, resync updates
                    # with source
                    if await self._jupyter_ydoc.aget() != model.content:
                        read_from_source = True
                        logger.info(
                            "Document in YStore differs from file content",
                            file_path=file_path,
                            id=self.id,
                        )
                await self.task_group.start(self._write_to_ystore)
                await self.task_group.start(self._write_to_file)
                await self.task_group.start(self._watch_file)
                if read_from_source:
                    await self._jupyter_ydoc.aset(model.content)
                    await self._ystore.encode_state_as_update(self.doc)
                    logger.info("Document read from file", file_path=file_path, id=self.id)
                else:
                    logger.info("Document read from YStore", file_path=file_path, id=self.id)

                self._synced_content = await self._jupyter_ydoc.aget()
                self._jupyter_ydoc.dirty = False
                await super().run(task_status=task_status)
        else:
            logger.info("Opening collaboration room", **kwargs)
            await super().run(task_status=task_status)

    async def _write_to_ystore(self, *, task_status: TaskStatus[None]) -> None:
        async with self.doc.events() as events:
            task_status.started()
            is_complete = True
            async for event in events:
                try:
                    if is_complete:
                        await self._ystore.write(event.update)
                    else:
                        # the next updates are useless without the missing one
                        await self._ystore.encode_state_as_update(self.doc)
                    is_complete = True
                except Exception as exception:
                    is_complete = False
                    logger.warning(
                        "Could not write document to YStore", id=self.id, error=repr(exception)
                    )

    async def _write_to_file(self, *, task_status: TaskStatus[None]) -> None:
        async with self.doc.events() as events:
            task_status.started()
            async for event in events:
                self._schedule_write_to_file()

    def _schedule_write_to_file(self) -> None:
        if self._write_to_file_cancel_scope is not None:
            self._write_to_file_cancel_scope.cancel()
            self._write_to_file_cancel_scope = None
        self.task_group.start_soon(self._write_to_file_later)

    async def _write_to_file_later(self) -> None:
        with CancelScope() as self._write_to_file_cancel_scope:
            await sleep(self._config.document_save_delay)
            await self._sync_with_file(self._write_file)

    async def _sync_with_file(self, sync: Callable[[str], Awaitable[None]]) -> None:
        assert self._id_of_file is not None
        async with self._sync_lock:
            file_path = await self._get_file_path(self._id_of_file)
            if file_path is None:
                return
            try:
                await sync(file_path)
            except Exception as exception:
                # the file may be deleted, read-only, half-written...
                # an error here would stop the server, the next change will try again
                self._last_modified = None
                logger.warning(
                    "Could not synchronize document with file",
                    file_path=file_path,
                    id=self.id,
                    error=repr(exception),
                )

    async def _write_file(self, file_path: str) -> None:
        jupyter_ydoc_source = await self._jupyter_ydoc.aget()
        if jupyter_ydoc_source == self._synced_content:
            # the document was not edited (e.g. only its dirty flag changed), or the edit was
            # undone: a difference with the file comes from a change of the file
            await self._read_file(file_path)
            return

        model = await self._contents.read_content(file_path, True, self._file_format, untrust=False)
        if model.content != jupyter_ydoc_source:
            # don't save if not needed
            # this also prevents the dirty flag from bouncing between windows of
            # the same document opened as different types (e.g. notebook/text editor)
            content = {
                # writing can change the content
                "content": deepcopy(jupyter_ydoc_source),
                "format": self._file_format,
                "path": file_path,
                "type": self._file_type,
            }
            with CancelScope(shield=True):
                logger.info("Saving document", file_path=file_path, id=self.id)
                # if writing fails, the file can be left in any state
                self._synced_content = None
                await self._contents.write_content(content)
                model = await self._contents.read_content(file_path, False)
                assert model.last_modified is not None
                self._last_modified = to_datetime(model.last_modified)
                # so that the file is recognized if it is renamed right now
                await self._file_id.index(file_path)
            self._jupyter_ydoc.dirty = False
        self._synced_content = jupyter_ydoc_source

    async def _watch_file(self, *, task_status: TaskStatus[None]) -> None:
        assert self._id_of_file is not None
        file_path = await self._get_file_path(self._id_of_file)
        assert file_path is not None
        logger.info("Watching file", path=file_path)
        watcher = self._file_id.watch(file_path)
        task_status.started()
        while True:
            await anext(watcher)
            new_file_path = await self._get_file_path(self._id_of_file)
            if new_file_path is None:
                continue
            if new_file_path != file_path:
                # file was renamed
                self._file_id.unwatch(file_path, watcher)
                watcher = self._file_id.watch(new_file_path)
                file_path = new_file_path
            await self._sync_with_file(self._read_file)

    async def _read_file(self, file_path: str) -> None:
        model = await self._contents.read_content(file_path, False)
        assert model.last_modified is not None
        last_modified = to_datetime(model.last_modified)
        if last_modified == self._last_modified:
            # the file was saved by us
            return

        model = await self._contents.read_content(file_path, True, self._file_format)
        # not aget/aset, an edit could be received between them and be lost
        if self._jupyter_ydoc.get() != self._synced_content:
            # the document was changed too, and it is what the users see
            self._schedule_write_to_file()
            return

        self._jupyter_ydoc.set(model.content)
        self._synced_content = self._jupyter_ydoc.get()
        self._jupyter_ydoc.dirty = False
        logger.info("Document read from file", file_path=file_path, id=self.id)
        await self._ystore.encode_state_as_update(self._doc)
        self._last_modified = last_modified

    async def _get_file_path(self, id_of_file: str) -> str | None:
        file_path = await self._file_id.get_path(id_of_file)
        if file_path is None:
            return None
        if file_path != self._jupyter_ydoc.path:
            self._jupyter_ydoc.path = file_path
        return file_path

    async def handle_message(self, message: bytes, client: AsyncChannel) -> None:
        match message[0]:
            case YMessageType.SYNC:
                _message = message[1:]
                if self._can_write or _message[0] not in {
                    YSyncMessageType.SYNC_UPDATE,
                    YSyncMessageType.SYNC_STEP2,
                }:
                    reply = handle_sync_message(_message, self._doc)
                    if reply is not None:
                        await client.send(reply)
            case YMessageType.AWARENESS:
                for client in self.clients:
                    await client.send(message)

    async def close(self) -> None:
        with CancelScope() as self._close_room_cancel_scope:
            kwargs = {"id": self.id}
            if self._id_of_file is not None:
                file_path = await self._get_file_path(self._id_of_file)
                assert file_path is not None
                kwargs["file_path"] = file_path
                await sleep(self._config.document_cleanup_delay)
            await super().close()
            logger.info("Closed collaboration room", **kwargs)


def to_datetime(iso_date: str) -> datetime:
    return datetime.fromisoformat(iso_date.rstrip("Z"))
