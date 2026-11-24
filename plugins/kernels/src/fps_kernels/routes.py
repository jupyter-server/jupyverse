import json
import uuid
from functools import partial
from http import HTTPStatus
from pathlib import Path

import anyio
import structlog
from anyio import TASK_STATUS_IGNORED, Event, Lock, create_task_group, open_file, sleep
from anyio.abc import TaskStatus
from fastapi import HTTPException, Response
from fastapi.responses import FileResponse, JSONResponse
from jupyverse_api import App
from jupyverse_api.main import Lifespan
from jupyverse_auth import Auth, User
from jupyverse_file_watcher import Change, FileWatcher
from jupyverse_frontend import FrontendConfig
from jupyverse_kernel import DefaultKernelFactory, KernelFactory
from jupyverse_kernels import Kernels, KernelsConfig
from jupyverse_kernels.models import (
    CreateSession,
    Execution,
    ExecutionBatch,
    Kernel,
    KernelInfo,
    Notebook,
    Session,
)
from jupyverse_yjs import Yjs
from pycrdt import Map
from starlette.requests import Request

from .execution import ExecutionSequence, source_hash
from .kernel_driver.driver import KernelDriver
from .kernel_driver.kernelspec import find_kernelspec, kernelspec_dirs
from .kernel_driver.paths import jupyter_runtime_dir
from .kernel_server.server import (
    AcceptedWebSocket,
    KernelServer,
    kernels,
)

logger = structlog.get_logger()


class _Kernels(Kernels):
    def __init__(
        self,
        app: App,
        kernels_config: KernelsConfig,
        auth: Auth,
        frontend_config: FrontendConfig,
        yjs: Yjs | None,
        lifespan: Lifespan,
        default_kernel_factory: DefaultKernelFactory,
        file_watcher: FileWatcher,
    ) -> None:
        super().__init__(app=app, auth=auth)
        self.kernels_config = kernels_config
        self.frontend_config = frontend_config
        self.yjs = yjs
        self.lifespan = lifespan
        self.default_kernel_factory = default_kernel_factory
        self.file_watcher = file_watcher

        self.kernel_id_to_connection_file: dict[str, str] = {}
        self.sessions: dict[str, Session] = {}
        self.kernels = kernels
        self._app = app
        self.stop_event = Event()
        self._stop_lock = Lock()
        self._execution_driver_lock = Lock()
        self.execution_sequence_timeout = 10
        self._execution_sequences: dict[tuple[str, str, str], ExecutionSequence] = {}
        self.kernel_factories: dict[str, KernelFactory] = {}

    async def start(self, *, task_status: TaskStatus[None] = TASK_STATUS_IGNORED) -> None:
        async with create_task_group() as tg:
            self.task_group = tg
            if self.kernels_config.allow_external_kernels:
                external_connection_dir = self.kernels_config.external_connection_dir
                if external_connection_dir is None:
                    path = Path(jupyter_runtime_dir()) / "external_kernels"
                else:
                    path = Path(external_connection_dir)
                tg.start_soon(lambda: self.watch_connection_files(path))
            tg.start_soon(self.on_shutdown)
            task_status.started()
            await self.stop_event.wait()

    async def stop(self) -> None:
        async with self._stop_lock:
            if self.stop_event.is_set():
                return

            try:
                async with create_task_group() as tg:
                    for kernel_id, kernel in self.kernels.items():
                        logger.info("Stopping kernel", kernel_id=kernel_id)
                        tg.start_soon(kernel["server"].stop)
                        if kernel["driver"] is not None:
                            tg.start_soon(kernel["driver"].stop)
            finally:
                self.kernels.clear()
                self.stop_event.set()
                self.task_group.cancel_scope.cancel()

    async def on_shutdown(self):
        await self.lifespan.shutdown_request.wait()
        await self.stop()

    async def get_status(
        self,
        user: User,
    ):
        started = self._app.started_time.isoformat().replace("+00:00", "Z")
        last_activity = self._app.last_activity.isoformat().replace("+00:00", "Z")
        connections = sum(
            [kernel["server"].connections for kernel in kernels.values() if "server" in kernel]
        )
        return {
            "started": started,
            "last_activity": last_activity,
            "kernels": len(kernels),
            "connections": connections,
        }

    async def get_kernelspecs(
        self,
        user: User,
    ):
        kernelspecs: dict = {}
        for search_path in kernelspec_dirs():
            p0 = anyio.Path(search_path)
            if await p0.is_dir():
                async for p1 in p0.iterdir():
                    path = p1 / "kernel.json"
                    if await p1.is_dir() and await path.is_file():
                        async with await open_file(path, encoding="utf-8") as f:
                            data = await f.read()
                        spec = json.loads(data)
                        resources = {
                            p2.stem: f"{self.frontend_config.base_url}"
                            f"kernelspecs/{p1.name}/{p2.name}"
                            async for p2 in p1.iterdir()
                            if await p2.is_file() and p2.name != "kernel.json"
                        }
                        kernelspecs[p1.name] = {
                            "name": p1.name,
                            "spec": spec,
                            "resources": resources,
                        }
        return {"default": self.kernels_config.default_kernel, "kernelspecs": kernelspecs}

    async def get_kernelspec(
        self,
        kernel_name,
        file_name,
        user: User,
    ):
        for search_path in kernelspec_dirs():
            file_path = Path(search_path) / kernel_name / file_name
            if file_path.exists():
                return FileResponse(file_path)

        raise HTTPException(
            status_code=404, detail=f"Kernelspec {kernel_name}/{file_name} not found"
        )

    async def get_kernels(
        self,
        user: User,
    ):
        results = []
        for kernel_id, kernel in kernels.items():
            if kernel["server"]:
                connections = kernel["server"].connections
                last_activity = kernel["server"].last_activity["date"]
                execution_state = kernel["server"].last_activity["execution_state"]
            else:
                connections = 0
                last_activity = ""
                execution_state = "idle"
            results.append(
                {
                    "id": kernel_id,
                    "name": kernel["name"],
                    "connections": connections,
                    "last_activity": last_activity,
                    "execution_state": execution_state,
                }
            )
        return results

    async def delete_session(
        self,
        session_id: str,
        user: User,
    ):
        kernel_id = self.sessions[session_id].kernel.id
        await self._stop_kernel(kernel_id)
        if kernel_id in self.kernel_id_to_connection_file:
            del self.kernel_id_to_connection_file[kernel_id]
        del self.sessions[session_id]
        return Response(status_code=HTTPStatus.NO_CONTENT.value)

    async def rename_session(
        self,
        request: Request,
        user: User,
    ):
        body = await request.json()
        session_id = body.pop("id")
        session = self.sessions[session_id]
        # a kernel change must be handled separately: it requires starting a new
        # kernel (and stopping the old one), not a brute `setattr` of the raw dict
        kernel_change = body.pop("kernel", None)
        for key, value in body.items():
            setattr(session, key, value)
        if kernel_change is not None:
            old_kernel_id = session.kernel.id
            try:
                started = await self._start_kernel(KernelInfo(**kernel_change), session.path)
            except HTTPException:
                # propagate explicit HTTP errors (e.g. unknown kernel id) as-is
                raise
            except Exception as e:
                # mirror jupyter_server: report a kernel start failure as a 501
                kernel_name = kernel_change.get("name")
                raise HTTPException(
                    status_code=501,
                    detail=f"The '{kernel_name}' kernel could not be started: {e!r}",
                )
            if started is not None:
                kernel_id, kernel_name, kernel_server = started
                session.kernel = Kernel(
                    id=kernel_id,
                    name=kernel_name,
                    connections=kernel_server.connections,
                    last_activity=kernel_server.last_activity["date"],
                    execution_state=kernel_server.last_activity["execution_state"],
                )
                # stop the old kernel if no other session is still using it
                if old_kernel_id != kernel_id and old_kernel_id in kernels:
                    still_used = any(s.kernel.id == old_kernel_id for s in self.sessions.values())
                    if not still_used:
                        await self._stop_kernel(old_kernel_id)
                        if old_kernel_id in self.kernel_id_to_connection_file:
                            del self.kernel_id_to_connection_file[old_kernel_id]
        return session

    async def get_sessions(
        self,
        user: User,
    ):
        for session in self.sessions.values():
            kernel_id = session.kernel.id
            if kernel_id in kernels:
                kernel_server = kernels[kernel_id]["server"]
                session.kernel.last_activity = kernel_server.last_activity["date"]
                session.kernel.execution_state = kernel_server.last_activity["execution_state"]
        return list(self.sessions.values())

    async def _start_kernel(
        self,
        kernel_info: KernelInfo,
        path: str,
    ) -> tuple[str, str, KernelServer] | None:
        kernel_id = kernel_info.id
        kernel_name = kernel_info.name
        # a kernel id takes precedence over a kernel name: if both are provided,
        # reuse the existing kernel rather than starting a new one (this matches
        # jupyter_server's behavior)
        if kernel_id is not None:
            # external or already running kernel
            if kernel_id not in kernels:
                raise HTTPException(status_code=404, detail=f"Kernel ID not found: {kernel_id}")
            kernel_name = kernels[kernel_id]["name"]
            if kernels[kernel_id]["server"] is None:
                kernel_server = KernelServer(
                    connection_file=self.kernel_id_to_connection_file[kernel_id],
                    write_connection_file=False,
                    default_kernel_factory=self.default_kernel_factory,
                )
                kernels[kernel_id]["server"] = kernel_server
                await self.task_group.start(partial(kernel_server.start, launch_kernel=False))
            else:
                kernel_server = kernels[kernel_id]["server"]
        elif kernel_name is not None:
            # launch a new ("internal") kernel
            kernel_cwd = Path(path).parent
            while True:
                if kernel_cwd.is_dir():
                    break
                kernel_cwd = kernel_cwd.parent
            kernelspec_path = anyio.Path(find_kernelspec(kernel_name))
            if self.kernels_config.wait_for_kernelspec:
                while True:
                    if await kernelspec_path.is_file():
                        break
                    logger.info("Waiting for kernelspec", kernel_name=kernel_name)
                    await sleep(1)
                    kernelspec_path = anyio.Path(find_kernelspec(kernel_name))
            kernel_server = KernelServer(
                kernelspec_path=kernelspec_path.as_posix(),
                kernelenv_path=self.kernels_config.kernelenv_path,
                kernel_cwd=str(kernel_cwd),
                default_kernel_factory=self.default_kernel_factory,
            )
            kernel_id = str(uuid.uuid4())
            kernels[kernel_id] = {"name": kernel_name, "server": kernel_server, "driver": None}
            logger.info("Starting kernel", kernel_id=kernel_id, kernel_name=kernel_name)
            kernel_factory = self.kernel_factories.get(kernel_name)
            await self.task_group.start(partial(kernel_server.start, kernel_factory=kernel_factory))
        else:
            return None
        return kernel_id, kernel_name, kernel_server

    async def create_session(
        self,
        request: Request,
        user: User,
    ):
        create_session = CreateSession(**(await request.json()))
        started = await self._start_kernel(create_session.kernel, create_session.path)
        if started is None:
            return
        kernel_id, kernel_name, kernel_server = started

        session_id = str(uuid.uuid4())
        session = Session(
            id=session_id,
            path=create_session.path,
            name=create_session.name,
            type=create_session.type,
            kernel=Kernel(
                id=kernel_id,
                name=kernel_name,
                connections=kernel_server.connections,
                last_activity=kernel_server.last_activity["date"],
                execution_state=kernel_server.last_activity["execution_state"],
            ),
            notebook=Notebook(
                path=create_session.path,
                name=create_session.name,
            ),
        )
        self.sessions[session_id] = session
        return session

    async def interrupt_kernel(
        self,
        kernel_id,
        user: User,
    ):
        if kernel_id in kernels:
            kernel = kernels[kernel_id]
            await kernel["server"].interrupt()
            result = {
                "id": kernel_id,
                "name": kernel["name"],
                "connections": kernel["server"].connections,
                "last_activity": kernel["server"].last_activity["date"],
                "execution_state": kernel["server"].last_activity["execution_state"],
            }
            return result

    async def restart_kernel(
        self,
        kernel_id,
        user: User,
    ):
        async with self._execution_driver_lock:
            kernel = kernels.get(kernel_id)
            if kernel is None:
                logger.warning("Cannot restart unknown kernel", kernel_id=kernel_id)
                return
            logger.info("Restarting kernel", kernel_id=kernel_id)
            if kernel["driver"] is not None:
                driver = kernel["driver"]
                kernel["driver"] = None
                await driver.stop()
            await self.task_group.start(kernel["server"].restart)
            return {
                "id": kernel_id,
                "name": kernel["name"],
                "connections": kernel["server"].connections,
                "last_activity": kernel["server"].last_activity["date"],
                "execution_state": kernel["server"].last_activity["execution_state"],
            }

    async def execute_cell(
        self,
        request: Request,
        kernel_id,
        user: User,
    ):
        if self.yjs is None:
            raise HTTPException(400, "Notebook execution requires collaboration")

        execution: Execution | ExecutionBatch
        try:
            body = await request.json()
            if isinstance(body, dict) and "cell_id" in body and "cells" not in body:
                execution = Execution.model_validate(body)
            else:
                execution = ExecutionBatch.model_validate(body)
        except ValueError as exc:
            raise HTTPException(400, "Invalid execution request") from exc

        document_id = execution.document_id
        prefix = "json:notebook:"
        if not document_id.startswith(prefix) or document_id == prefix:
            raise HTTPException(400, "Invalid notebook document ID")
        try:
            room = await self.yjs.get_room(document_id)
        except (AssertionError, ExceptionGroup, LookupError, HTTPException, OSError) as exc:
            raise HTTPException(400, "Could not open notebook room") from exc

        notebook = room.jupyter_ydoc
        if not hasattr(notebook, "ycells"):
            raise HTTPException(400, "Document is not a notebook")
        if isinstance(execution, ExecutionBatch):
            if execution.sequence is not None and not execution.client_id:
                raise HTTPException(400, "sequence requires client_id")
            room_kernel_id = next(
                (
                    session.kernel.id
                    for session in self.sessions.values()
                    if session.path == notebook.path and session.kernel.id in kernels
                ),
                None,
            )
            if room_kernel_id is None:
                raise HTTPException(400, "Notebook room is not connected to a kernel")
            # Batch requests execute on the kernel attached to the notebook room.
            kernel_id = room_kernel_id

        sequence = None
        release = room.retain()
        enqueued = False
        try:
            await self._ensure_execution_driver(kernel_id)
            if isinstance(execution, ExecutionBatch) and execution.sequence is not None:
                assert execution.client_id is not None
                sequence = await self._wait_for_sequence(
                    (kernel_id, document_id, execution.client_id), execution.sequence
                )
                if sequence.reset_reason is not None:
                    return JSONResponse(
                        {"error": "session_reset", "reason": sequence.reset_reason},
                        status_code=409,
                    )
            driver = kernels.get(kernel_id, {}).get("driver")
            if driver is None:
                raise HTTPException(400, "Notebook kernel is unavailable")
            cells = {cell["id"]: cell for cell in notebook.ycells}
            batch: list[tuple[Map, str]] = []
            requests = (
                [(cell.cell_id, cell.source_hash) for cell in execution.cells]
                if isinstance(execution, ExecutionBatch)
                else [(execution.cell_id, None)]
            )
            for cell_id, expected in requests:
                cell = cells.get(cell_id)
                if cell is None or cell["cell_type"] != "code":
                    raise HTTPException(400, f"Unknown code cell: {cell_id}")
                source = str(cell["source"])
                if expected is not None and source_hash(source) != expected:
                    return JSONResponse(
                        {"error": "source_mismatch", "cell_id": cell_id}, status_code=409
                    )
                batch.append((cell, source))
            driver.enqueue(batch, release)
            enqueued = True
            if isinstance(execution, ExecutionBatch):
                logger.debug(
                    "Queued notebook execution",
                    document_id=document_id,
                    request_id=execution.request_id,
                    kernel_id=kernel_id,
                )
        finally:
            if not enqueued:
                release()
            if sequence is not None and sequence.reset_reason is None:
                sequence.advance()

    async def _ensure_execution_driver(self, kernel_id: str) -> None:
        async with self._execution_driver_lock:
            kernel = kernels.get(kernel_id)
            if kernel is None or kernel["server"] is None:
                raise HTTPException(400, "Notebook room is not connected to a kernel")
            if kernel["driver"] is None:
                try:
                    driver = KernelDriver(
                        default_kernel_factory=self.default_kernel_factory,
                        kernelspec_path=find_kernelspec(kernel["name"]),
                        write_connection_file=False,
                        connection_file=kernel["server"].kernel.connection_file,
                        yjs=self.yjs,
                    )
                    await self.task_group.start(driver.start, 10)
                except (AttributeError, ExceptionGroup, OSError, RuntimeError) as exc:
                    raise HTTPException(400, "Could not start notebook execution worker") from exc
                kernel["driver"] = driver

    async def _wait_for_sequence(self, key: tuple[str, str, str], number: int) -> ExecutionSequence:
        sequence = self._execution_sequences.setdefault(key, ExecutionSequence())
        if number == 0 and (sequence.next or sequence.reset_reason):
            if sequence.reset_reason is None:
                sequence.reset("reset")
            sequence = self._execution_sequences[key] = ExecutionSequence()

        with anyio.move_on_after(self.execution_sequence_timeout) as timeout:
            while number > sequence.next and sequence.reset_reason is None:
                await sequence.changed.wait()
        if timeout.cancel_called and sequence.reset_reason is None:
            sequence.reset("timeout")
        if sequence.reset_reason is not None:
            return sequence
        if number < sequence.next:
            raise HTTPException(400, "Sequence number already handled")
        return sequence

    async def _stop_kernel(self, kernel_id: str) -> None:
        async with self._execution_driver_lock:
            for key in [key for key in self._execution_sequences if key[0] == kernel_id]:
                self._execution_sequences.pop(key).reset("reset")
            kernel = kernels.pop(kernel_id, None)
            if kernel is not None:
                if kernel["driver"] is not None:
                    await kernel["driver"].stop()
                await kernel["server"].stop()

    async def get_kernel(
        self,
        kernel_id,
        user: User,
    ):
        if kernel_id in kernels:
            kernel = kernels[kernel_id]
            result = {
                "id": kernel_id,
                "name": kernel["name"],
                "connections": kernel["server"].connections,
                "last_activity": kernel["server"].last_activity["date"],
                "execution_state": kernel["server"].last_activity["execution_state"],
            }
            return result

    async def shutdown_kernel(
        self,
        kernel_id,
        user: User,
    ):
        logger.info("Stopping kernel", kernel_id=kernel_id)
        if kernel_id in kernels:
            await self._stop_kernel(kernel_id)
        for session_id in [k for k, v in self.sessions.items() if v.kernel.id == kernel_id]:
            del self.sessions[session_id]
        return Response(status_code=HTTPStatus.NO_CONTENT.value)

    async def kernel_channels(
        self,
        kernel_id,
        session_id,
        websocket_permissions,
    ):
        if websocket_permissions is None:
            return
        websocket, permissions = websocket_permissions
        subprotocol = (
            "v1.kernel.websocket.jupyter.org"
            if "v1.kernel.websocket.jupyter.org" in websocket["subprotocols"]
            else None
        )
        await websocket.accept(subprotocol=subprotocol)
        accepted_websocket = AcceptedWebSocket(websocket, subprotocol)
        if kernel_id in kernels:
            kernel_server = kernels[kernel_id]["server"]
            if kernel_server is None:
                # this is an external kernel
                # kernel is already launched, just start a kernel server
                kernel_server = KernelServer(
                    connection_file=self.kernel_id_to_connection_file[kernel_id],
                    write_connection_file=False,
                )
                await self.task_group.start(partial(kernel_server.start, launch_kernel=False))
                kernels[kernel_id]["server"] = kernel_server
            await kernel_server.serve(accepted_websocket, session_id, permissions)

    async def watch_connection_files(self, path: Path) -> None:
        # first time scan, treat everything as added files
        initial_changes = {(Change.added, str(p)) for p in path.iterdir()}
        await self.process_connection_files(initial_changes)
        # then, on every change
        async for changes in self.file_watcher.watch(path, stop_event=self.stop_event):  # type: ignore[attr-defined]
            await self.process_connection_files(changes)

    async def process_connection_files(self, changes: set[tuple[Change, str]]):
        # get rid of "simultaneously" added/deleted files
        file_changes: dict[str, list[Change]] = {}
        for c in changes:
            change, path = c
            if path not in file_changes:
                file_changes[path] = []
            file_changes[path].append(change)
        to_delete: list[str] = []
        for p, cs in file_changes.items():
            if Change.added in cs and Change.deleted in cs:
                cs.remove(Change.added)
                cs.remove(Change.deleted)
                if not cs:
                    to_delete.append(p)
        for p in to_delete:
            del file_changes[p]
        # process file changes
        for path, cs in file_changes.items():
            for change in cs:
                if change == Change.deleted:
                    if path in self.kernel_id_to_connection_file.values():
                        kernel_id = list(self.kernel_id_to_connection_file.keys())[
                            list(self.kernel_id_to_connection_file.values()).index(path)
                        ]
                        del self.kernel_id_to_connection_file[kernel_id]
                        del kernels[kernel_id]
                elif change == Change.added:
                    try:
                        data = json.loads(Path(path).read_text(encoding="utf-8"))
                    except Exception:
                        continue
                    if "kernel_name" not in data or "key" not in data:
                        continue
                    # looks like a kernel connection file
                    kernel_id = str(uuid.uuid4())
                    self.kernel_id_to_connection_file[kernel_id] = path
                    kernels[kernel_id] = {
                        "name": data["kernel_name"],
                        "server": None,
                        "driver": None,
                    }

    def register_kernel_factory(
        self,
        kernel_name: str,
        kernel_factory: KernelFactory,
    ) -> None:
        self.kernel_factories[kernel_name] = kernel_factory
