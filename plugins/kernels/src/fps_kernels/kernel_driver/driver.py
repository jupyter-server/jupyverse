import time
import uuid
from collections import Counter, deque
from collections.abc import Callable
from typing import Any

import structlog
from anyio import (
    TASK_STATUS_IGNORED,
    Event,
    create_memory_object_stream,
    create_task_group,
    fail_after,
    move_on_after,
)
from anyio.abc import TaskGroup, TaskStatus
from anyio.streams.stapled import StapledObjectStream
from jupyverse_kernel import DefaultKernelFactory, Kernel
from jupyverse_yjs import Yjs
from packaging.version import Version
from pycrdt import Array, Map, Text

from .kernelspec import find_kernelspec
from .message import create_message, deserialize_message, feed_identities, serialize_message

logger = structlog.get_logger()

CellKey = tuple[str, str]
QueuedCell = tuple[Map, str, CellKey]


def deadline_to_timeout(deadline: float) -> float:
    return max(0, deadline - time.time())


class KernelDriver:
    task_group: TaskGroup

    def __init__(
        self,
        default_kernel_factory: DefaultKernelFactory,
        kernel_name: str = "",
        kernelspec_path: str = "",
        kernel_cwd: str = "",
        connection_file: str = "",
        write_connection_file: bool = True,
        capture_kernel_output: bool = True,
        yjs: Yjs | None = None,
    ) -> None:
        kernelspec_path = kernelspec_path or find_kernelspec(kernel_name)
        self.yjs = yjs
        self.write_connection_file = write_connection_file
        if not kernelspec_path:
            raise RuntimeError("Could not find a kernel, maybe you forgot to install one?")
        self.kernel = default_kernel_factory(
            write_connection_file,
            kernelspec_path,
            connection_file,
            kernel_cwd,
            capture_kernel_output,
        )
        self.session_id = uuid.uuid4().hex
        self.msg_cnt = 0
        self.execute_requests: dict[str, dict[str, StapledObjectStream]] = {}
        self.comm_messages: StapledObjectStream = StapledObjectStream(
            *create_memory_object_stream[dict](max_buffer_size=1024)
        )
        self.stopped_event = Event()
        self._batches: deque[tuple[list[QueuedCell], Callable[[], None]]] = deque()
        self._queued = Event()
        self._pending: Counter[CellKey] = Counter()
        self._display_outputs: dict[str, list[tuple[CellKey, Array, int, dict[str, Any]]]] = {}

    async def restart(self, startup_timeout: float = float("inf")) -> None:
        self.task_group.cancel_scope.cancel()
        await self.stopped_event.wait()
        self.stopped_event = Event()
        async with create_task_group() as tg:
            self.task_group = tg
            msg = create_message("shutdown_request", content={"restart": True})
            msg_ser = serialize_message(msg, self.kernel.key, change_date_to_str=True)
            await self.kernel.control_stream.send(msg_ser)
            while True:
                msg_ser = await self.kernel.control_stream.receive()
                idents, msg_list = feed_identities(msg_ser)
                msg = deserialize_message(msg_list, change_str_to_date=True)
                if msg["msg_type"] == "shutdown_reply" and msg["content"]["restart"]:
                    break
            await self._wait_for_ready(startup_timeout)
            self.listen_channels()
            tg.start_soon(self._handle_comms)
            tg.start_soon(self._execute_batches)
        self.stopped_event.set()

    async def start(
        self,
        startup_timeout: float = float("inf"),
        *,
        task_status: TaskStatus[None] = TASK_STATUS_IGNORED,
    ) -> None:
        async with create_task_group() as tg:
            self.task_group = tg
            start_kernel = (
                self.kernel.start if self.write_connection_file else self.kernel.start_client
            )
            await tg.start(start_kernel)
            await self._wait_for_ready(startup_timeout)
            self.listen_channels()
            self.task_group.start_soon(self._handle_comms)
            self.task_group.start_soon(self._execute_batches)
            task_status.started()
        self.stopped_event.set()

    def listen_channels(self):
        self.task_group.start_soon(self.listen_iopub)
        self.task_group.start_soon(self.listen_shell)

    async def stop(self) -> None:
        await self.kernel.stop()
        self.task_group.cancel_scope.cancel()
        await self.stopped_event.wait()

    async def listen_iopub(self):
        while True:
            msg_ser = await self.kernel.iopub_stream.receive()
            idents, msg_list = feed_identities(msg_ser)
            msg = deserialize_message(msg_list, change_str_to_date=True)
            parent_id = msg["parent_header"].get("msg_id")
            if msg["msg_type"] in ("comm_open", "comm_msg"):
                await self.comm_messages.send(msg)
            elif parent_id in self.execute_requests.keys():
                await self.execute_requests[parent_id]["iopub_msg"].send(msg)

    async def listen_shell(self):
        while True:
            msg_ser = await self.kernel.shell_stream.receive()
            idents, msg_list = feed_identities(msg_ser)
            msg = deserialize_message(msg_list, change_str_to_date=True)
            msg_id = msg["parent_header"].get("msg_id")
            if msg_id in self.execute_requests.keys():
                await self.execute_requests[msg_id]["shell_msg"].send(msg)

    def enqueue(self, batch: list[tuple[Map, str]], release: Callable[[], None]) -> None:
        queued = [(cell, source, self._cell_key(cell)) for cell, source in batch]
        with batch[0][0].doc.transaction():
            for cell, _, key in queued:
                self._pending[key] += 1
                self._clear_outputs(cell)
                cell["execution_state"] = "running"
        self._batches.append((queued, release))
        self._queued.set()

    async def _execute_batches(self) -> None:
        try:
            while True:
                await self._queued.wait()
                while self._batches:
                    cells, release = self._batches.popleft()
                    batch = deque(cells)
                    try:
                        while batch:
                            cell, source, key = batch.popleft()
                            try:
                                if "id" in cell:
                                    await self._execute(cell, source, key)
                            except Exception:
                                logger.exception("Notebook cell execution failed")
                            finally:
                                self._finish_cell(cell, key)
                    finally:
                        for cell, _, key in batch:
                            self._finish_cell(cell, key)
                        release()
                self._queued = Event()
        finally:
            for cells, release in self._batches:
                for cell, _, key in cells:
                    self._finish_cell(cell, key)
                release()
            self._batches.clear()

    @staticmethod
    def _cell_key(cell: Map) -> tuple[str, str]:
        return cell.doc.guid, cell["id"]

    def _finish_cell(self, cell: Map, key: CellKey) -> None:
        self._pending[key] -= 1
        if self._pending[key] == 0:
            del self._pending[key]
            if "id" in cell and cell["execution_state"] != "idle":
                cell["execution_state"] = "idle"

    async def _execute(self, cell: Map, source: str, key: CellKey) -> None:
        # An earlier request for this cell may have emitted more output since enqueue.
        if cell["outputs"]:
            self._clear_outputs(cell)
        content = {"code": source, "silent": False, "allow_stdin": False}
        msg = create_message(
            "execute_request", content, session_id=self.session_id, msg_id=str(self.msg_cnt)
        )
        msg_id = msg["header"]["msg_id"]
        self.msg_cnt += 1
        msg_ser = serialize_message(msg, self.kernel.key, change_date_to_str=True)
        streams = self.execute_requests[msg_id] = {
            "iopub_msg": StapledObjectStream(
                *create_memory_object_stream[dict](max_buffer_size=1024)
            ),
            "shell_msg": StapledObjectStream(
                *create_memory_object_stream[dict](max_buffer_size=1024)
            ),
        }
        clear_pending = False
        try:
            await self.kernel.shell_stream.send(msg_ser)
            while True:
                msg = await streams["iopub_msg"].receive()
                msg_type = msg["header"]["msg_type"]
                if msg_type == "status" and msg["content"]["execution_state"] == "idle":
                    break
                if "id" not in cell:
                    continue
                outputs = cell["outputs"]
                if msg_type == "clear_output":
                    clear_pending = msg["content"].get("wait", False)
                    if not clear_pending:
                        self._clear_outputs(cell)
                elif msg_type in ("stream", "display_data", "execute_result", "error"):
                    with outputs.doc.transaction():
                        if clear_pending:
                            self._clear_outputs(cell)
                            clear_pending = False
                await self._handle_outputs(cell, msg)
            msg = await streams["shell_msg"].receive()
            if "id" in cell:
                with cell.doc.transaction():
                    if "execution_count" in msg["content"]:
                        cell["execution_count"] = msg["content"]["execution_count"]
                    if self._pending[key] == 1:
                        cell["execution_state"] = "idle"
        finally:
            del self.execute_requests[msg_id]

    async def _handle_comms(self) -> None:
        if self.yjs is None or self.yjs.widgets is None:  # type: ignore
            return

        while True:
            msg = await self.comm_messages.receive()
            msg_type = msg["header"]["msg_type"]
            if msg_type == "comm_open":
                comm_id = msg["content"]["comm_id"]
                comm = Comm(comm_id, self.session_id, self.kernel, self.task_group)
                self.yjs.widgets.comm_open(msg, comm)  # type: ignore
            elif msg_type == "comm_msg":
                self.yjs.widgets.comm_msg(msg)  # type: ignore

    async def _wait_for_ready(self, timeout):
        deadline = time.time() + timeout
        new_timeout = timeout
        while True:
            msg = create_message(
                "kernel_info_request", session_id=self.session_id, msg_id=str(self.msg_cnt)
            )
            self.msg_cnt += 1
            msg_ser = serialize_message(msg, self.kernel.key, change_date_to_str=True)
            await self.kernel.shell_stream.send(msg_ser)
            try:
                with fail_after(new_timeout):
                    msg_ser = await self.kernel.shell_stream.receive()
                    idents, msg_list = feed_identities(msg_ser)
                    msg = deserialize_message(msg_list, change_str_to_date=True)
            except TimeoutError:
                error_message = f"Kernel didn't respond in {timeout} seconds"
                raise RuntimeError(error_message)
            if msg["msg_type"] == "kernel_info_reply":
                protocol_version = msg["content"].get("protocol_version")
                if protocol_version is not None and Version(protocol_version) >= Version("5.4"):
                    # kernel implements XPUB, wait for IOPub welcome message
                    while True:
                        msg_ser = await self.kernel.iopub_stream.receive()
                        idents, msg_list = feed_identities(msg_ser)
                        msg = deserialize_message(msg_list)
                        if msg["msg_type"] == "iopub_welcome":
                            return
                with move_on_after(0.2):
                    msg_ser = await self.kernel.iopub_stream.receive()
                    return
            new_timeout = deadline_to_timeout(deadline)

    def _clear_outputs(self, cell: Map) -> None:
        key = self._cell_key(cell)
        for display_id, targets in list(self._display_outputs.items()):
            remaining = [target for target in targets if target[0] != key]
            if remaining:
                self._display_outputs[display_id] = remaining
            else:
                del self._display_outputs[display_id]
        del cell["outputs"][:]

    async def _handle_outputs(self, cell: Map, msg: dict[str, Any]):
        outputs: Array = cell["outputs"]
        msg_type = msg["header"]["msg_type"]
        content = msg["content"]
        if msg_type == "stream":
            with outputs.doc.transaction():
                if (
                    not outputs
                    or outputs[-1]["output_type"] != "stream"
                    or outputs[-1]["name"] != content["name"]
                ):
                    outputs.append(
                        Map(
                            {
                                "name": content["name"],
                                "output_type": msg_type,
                                "text": Text(content["text"]),
                            }
                        )
                    )
                else:
                    text = outputs[-1]["text"]
                    text += content["text"]  # type: ignore
        elif msg_type in ("display_data", "execute_result"):
            if "application/vnd.jupyter.ywidget-view+json" in content["data"]:
                # this is a collaborative widget
                model_id = content["data"]["application/vnd.jupyter.ywidget-view+json"]["model_id"]
                if self.yjs is not None and self.yjs.widgets is not None:  # type: ignore
                    if model_id in self.yjs.widgets.widgets:  # type: ignore
                        doc = self.yjs.widgets.widgets[model_id]["model"].ydoc  # type: ignore
                        path = f"ywidget:{doc.guid}"
                        await self.yjs.get_room(path, doc=doc)
                        outputs.append(doc)
            else:
                output = {
                    "data": content["data"],
                    "metadata": content.get("metadata", {}),
                    "output_type": msg_type,
                }
                if msg_type == "execute_result":
                    output["execution_count"] = content["execution_count"]
                index = len(outputs)
                outputs.append(output)
                display_id = content.get("transient", {}).get("display_id")
                if display_id is not None:
                    self._display_outputs.setdefault(display_id, []).append(
                        (self._cell_key(cell), outputs, index, output)
                    )
        elif msg_type == "update_display_data":
            display_id = content.get("transient", {}).get("display_id")
            targets = self._display_outputs.get(display_id, [])
            updated = []
            for key, array, index, previous in targets:
                if index < len(array) and array[index] == previous:
                    output = {
                        **previous,
                        "data": content["data"],
                        "metadata": content.get("metadata", {}),
                    }
                    array[index] = output
                    updated.append((key, array, index, output))
            if targets:
                self._display_outputs[display_id] = updated
        elif msg_type == "error":
            outputs.append(
                {
                    "ename": content["ename"],
                    "evalue": content["evalue"],
                    "output_type": "error",
                    "traceback": content["traceback"],
                }
            )


class Comm:
    def __init__(self, comm_id: str, session_id: str, kernel: Kernel, task_group: TaskGroup):
        self.comm_id = comm_id
        self.session_id = session_id
        self.kernel = kernel
        self.task_group = task_group
        self.msg_cnt = 0

    def send(self, buffers):
        msg = create_message(
            "comm_msg",
            content={"comm_id": self.comm_id},
            session_id=self.session_id,
            msg_id=self.msg_cnt,
            buffers=buffers,
        )
        self.msg_cnt += 1

        self.task_group.start_soon(self.send_message, msg)

    async def send_message(self, msg):
        msg_ser = serialize_message(msg, self.kernel.key, change_date_to_str=True)
        await self.kernel.shell_stream.send(msg_ser)
