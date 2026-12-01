from types import SimpleNamespace

import pytest
from anyio import CancelScope, Event, Lock, create_task_group, fail_after, wait_all_tasks_blocked
from fps_kernels.routes import Change, _Kernels
from jupyverse_kernels import KernelsConfig


@pytest.mark.anyio
async def test_cancelled_shutdown_clears_kernel_registry():
    stopping = Event()
    blocked = Event()

    class Server:
        async def stop(self):
            stopping.set()
            await blocked.wait()

    manager = object.__new__(_Kernels)
    manager._stop_lock = Lock()
    manager.stop_event = Event()
    manager.kernels = {"old-kernel": {"server": Server(), "driver": None}}
    manager.task_group = SimpleNamespace(cancel_scope=CancelScope())

    with fail_after(5):
        async with create_task_group() as tasks:
            tasks.start_soon(manager.stop)
            await stopping.wait()
            tasks.cancel_scope.cancel()

    assert manager.kernels == {}
    assert manager.stop_event.is_set()
    assert manager.task_group.cancel_scope.cancel_called
    # A second stop must not try to stop cancelled servers again.
    await manager.stop()


@pytest.mark.anyio
async def test_external_kernel_disconnect_resets_waiting_sequence():
    manager = object.__new__(_Kernels)
    manager._execution_driver_lock = Lock()
    manager._execution_sequences = {}
    manager.kernels_config = KernelsConfig()
    manager.kernels = {"external": {"server": None, "driver": None}}
    manager.kernel_id_to_connection_file = {"external": "kernel.json"}
    key = ("external", "json:notebook:file", "client")

    async def wait_for_predecessor():
        sequence = await manager._wait_for_sequence(key, 1)
        assert sequence.reset_reason == "reset"

    with fail_after(2):
        async with create_task_group() as tasks:
            tasks.start_soon(wait_for_predecessor)
            await wait_all_tasks_blocked()
            await manager.process_connection_files({(Change.deleted, "kernel.json")})

    assert not manager._execution_sequences
    assert not manager.kernels
    assert not manager.kernel_id_to_connection_file
