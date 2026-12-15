import os
import socket
from tempfile import TemporaryDirectory

import pytest
from fastapi import APIRouter
from fps import get_root_module
from httpx2 import AsyncClient, AsyncHTTPTransport
from jupyverse_api import App, Router
from jupyverse_api.main import Host


@pytest.mark.anyio
@pytest.mark.parametrize(
    "mount_path",
    (
        None,
        "/foo",
    ),
)
async def test_mount_path(mount_path, free_tcp_port):
    config = {
        "jupyverse": {
            "type": "jupyverse",
            "config": {
                "port": free_tcp_port,
            },
            "modules": {
                "app": {"type": "app", "config": {"mount_path": mount_path}},
            },
        }
    }

    root_module = get_root_module(config)
    root_module._global_start_timeout = 10
    async with AsyncClient() as http, root_module as jupyverse_module:
        host = await jupyverse_module.get(Host)
        assert host.url == f"http://127.0.0.1:{free_tcp_port}/"
        app = await jupyverse_module.get(App)
        router = APIRouter()

        @router.get("/")
        async def get():
            pass

        Router(app).include_router(router)

        response = await http.get(f"http://127.0.0.1:{free_tcp_port}")
        expected = 200 if mount_path is None else 404
        assert response.status_code == expected

        response = await http.get(f"http://127.0.0.1:{free_tcp_port}/bar")
        assert response.status_code == 404

        response = await http.get(f"http://127.0.0.1:{free_tcp_port}/foo")
        expected = 404 if mount_path is None else 200


@pytest.mark.anyio
@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="Requires Unix sockets")
async def test_unix_socket(monkeypatch):
    monkeypatch.setattr("webbrowser.open_new_tab", lambda url: pytest.fail(url))
    with TemporaryDirectory(dir="/tmp") as directory:
        path = f"{directory}/jupyverse.sock"
        config = {
            "jupyverse": {
                "type": "jupyverse",
                "config": {"bind": [f"unix:{path}"], "open_browser": True},
                "modules": {"app": {"type": "app"}},
            }
        }
        async with get_root_module(config) as module:
            host = await module.get(Host)
            assert host.url == f"unix:{path}"
            async with AsyncClient(transport=AsyncHTTPTransport(uds=path)) as client:
                response = await client.get("http://localhost/openapi.json")
                assert response.status_code == 200


@pytest.mark.anyio
@pytest.mark.skipif(os.name != "posix", reason="Requires Unix file descriptors")
async def test_socket_file_descriptor(monkeypatch):
    monkeypatch.setattr("webbrowser.open_new_tab", lambda url: pytest.fail(url))
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        host, port = listener.getsockname()
        # Anycorn takes ownership of the descriptor.
        address = f"fd://{listener.detach()}"

    config = {
        "jupyverse": {
            "type": "jupyverse",
            "config": {"bind": [address], "open_browser": True},
            "modules": {"app": {"type": "app"}},
        }
    }
    async with get_root_module(config) as module:
        assert (await module.get(Host)).url == address
        async with AsyncClient() as client:
            response = await client.get(f"http://{host}:{port}/openapi.json")
            assert response.status_code == 200


@pytest.mark.parametrize("option", [("--host", "127.0.0.1"), ("--port", "8000")])
def test_bind_rejects_host_and_port(option):
    from click.testing import CliRunner
    from jupyverse_api.cli import main

    result = CliRunner().invoke(main, ["--bind", "unix:jupyverse.sock", *option, "--help-all"])
    assert isinstance(result.exception, RuntimeError)
    assert "bind cannot be used with host or port" in str(result.exception)


@pytest.mark.anyio
async def test_external_server_does_not_publish_host():
    config = {
        "jupyverse": {
            "type": "jupyverse",
            "config": {"start_server": False},
            "modules": {"app": {"type": "app"}},
        }
    }
    async with get_root_module(config) as module:
        with pytest.raises(TimeoutError):
            await module.get(Host, timeout=0.1)


@pytest.mark.anyio
async def test_multiple_binds(monkeypatch, free_tcp_port):
    opened = []
    monkeypatch.setattr("webbrowser.open_new_tab", opened.append)
    address = f"127.0.0.1:{free_tcp_port}"
    config = {
        "jupyverse": {
            "type": "jupyverse",
            "config": {"bind": [address, "127.0.0.1:0"], "open_browser": True},
            "modules": {"app": {"type": "app"}},
        }
    }
    async with get_root_module(config) as module:
        host = await module.get(Host)
        assert host.url == f"http://{address}/"
    assert opened == [f"http://{address}"]
