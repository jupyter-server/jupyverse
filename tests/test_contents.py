import base64
import json
import os
from pathlib import Path

import pytest
from fps import get_root_module, merge_config
from fps_contents.main import ContentsModule
from fps_contents.routes import _Contents
from httpx2 import AsyncClient
from jupyverse_api import App
from jupyverse_auth import Auth
from jupyverse_contents import Contents
from utils import clear_content_values, create_content, sort_content_by_name

CONFIG = {
    "jupyverse": {
        "type": "jupyverse",
        "modules": {
            "app": {
                "type": "app",
            },
            "auth": {
                "type": "auth",
                "config": {
                    "test": True,
                },
            },
            "contents": {
                "type": "contents",
            },
            "frontend": {
                "type": "frontend",
            },
        },
    }
}


@pytest.mark.anyio
@pytest.mark.parametrize("auth_mode", ("noauth",))
async def test_tree(auth_mode, tmp_path, free_tcp_port):
    prev_dir = os.getcwd()
    os.chdir(tmp_path)
    dname = Path(".")
    expected = []
    # write some files with different size
    for size in range(7, 13):
        fname = f"file_size_{size}"
        with (dname / fname).open("w") as f:
            f.write("-" * size)
        expected.append(
            create_content(
                content=None,
                type="file",
                size=size,
                mimetype="text/plain",
                name=fname,
                path=(dname / fname).as_posix(),
                format=None,
            )
        )
    # write some directories
    for i in range(3):
        sub_dname = f"directory_{i}"
        (dname / sub_dname).mkdir()
        expected.append(
            create_content(
                content=None,
                type="directory",
                size=None,
                mimetype=None,
                name=sub_dname,
                path=(dname / sub_dname).as_posix(),
                format="json",
            )
        )
    expected = create_content(
        content=expected,
        type="directory",
        size=None,
        mimetype=None,
        name="",
        path=dname.as_posix(),
        format="json",
    )

    config = merge_config(
        CONFIG,
        {
            "jupyverse": {
                "config": {"port": free_tcp_port},
                "modules": {
                    "auth": {
                        "config": {
                            "mode": auth_mode,
                        }
                    }
                },
            }
        },
    )
    root_module = get_root_module(config)
    root_module._global_start_timeout = 10
    async with root_module, AsyncClient() as http:
        response = await http.get(
            f"http://127.0.0.1:{free_tcp_port}/api/contents", params={"content": 1}
        )
        actual = response.json()
        # ignore modification and creation times
        clear_content_values(actual, keys=["created", "last_modified"])
        # ensure content names are ordered the same way
        sort_content_by_name(actual)
        sort_content_by_name(expected)
        assert actual == expected
        os.chdir(prev_dir)


@pytest.mark.anyio
@pytest.mark.parametrize("auth_mode", ("noauth",))
async def test_get_file_format(auth_mode, tmp_path, free_tcp_port):
    prev_dir = os.getcwd()
    os.chdir(tmp_path)
    png = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
    Path("image.png").write_bytes(png)
    Path("data.csv").write_bytes(b"a,b\n1,2\n")
    config = merge_config(
        CONFIG,
        {
            "jupyverse": {
                "config": {"port": free_tcp_port},
                "modules": {
                    "auth": {
                        "config": {
                            "mode": auth_mode,
                        }
                    }
                },
            }
        },
    )
    root_module = get_root_module(config)
    root_module._global_start_timeout = 10
    async with root_module, AsyncClient() as http:
        url = f"http://127.0.0.1:{free_tcp_port}/api/contents"
        # what JupyterLab requests to open an image
        response = await http.get(
            f"{url}/image.png", params={"type": "file", "format": "base64", "content": 1}
        )
        assert response.status_code == 200
        model = response.json()
        assert model["format"] == "base64"
        assert model["mimetype"] == "image/png"
        assert base64.b64decode(model["content"]) == png
        response = await http.get(
            f"{url}/data.csv", params={"type": "file", "format": "text", "content": 1}
        )
        model = response.json()
        assert model["format"] == "text"
        assert model["mimetype"] == "text/csv"
        assert model["content"] == "a,b\n1,2\n"
        # without a format, a file that is not UTF-8 is returned as base64
        response = await http.get(f"{url}/image.png", params={"content": 1})
        model = response.json()
        assert model["format"] == "base64"
        assert base64.b64decode(model["content"]) == png
    os.chdir(prev_dir)


class _ContentsWithoutFormat(_Contents):
    """A Contents implementation written before get_content accepted a format."""

    async def get_content(self, path, content, user=None):
        return await self.read_content(path, bool(content))


class _ContentsWithoutFormatModule(ContentsModule):
    async def prepare(self) -> None:
        app = await self.get(App)
        auth = await self.get(Auth)  # type: ignore[type-abstract]
        self.put(_ContentsWithoutFormat(app, auth), Contents)


def _config(port, contents_type="contents"):
    return merge_config(
        CONFIG,
        {
            "jupyverse": {
                "config": {"port": port},
                "modules": {
                    "auth": {"config": {"mode": "noauth"}},
                    "contents": {"type": contents_type},
                },
            }
        },
    )


@pytest.mark.anyio
@pytest.mark.parametrize("wrapped", [False, True])
async def test_save_base64_file(tmp_path, free_tcp_port, monkeypatch, wrapped):
    monkeypatch.chdir(tmp_path)
    data = bytes(range(256))
    # jupyter_server also returns Base64 split across lines.
    encoded = base64.encodebytes(data) if wrapped else base64.b64encode(data)
    model = {"type": "file", "path": "data.bin", "format": "base64", "content": encoded.decode()}
    url = f"http://127.0.0.1:{free_tcp_port}/api/contents/data.bin"
    root_module = get_root_module(_config(free_tcp_port))
    root_module._global_start_timeout = 10
    async with root_module, AsyncClient() as http:
        response = await http.put(url, json=model)
        assert response.status_code == 200
        assert Path("data.bin").read_bytes() == data
        assert response.json()["size"] == len(data)

        response = await http.get(url, params={"format": "base64"})
        assert base64.b64decode(response.json()["content"]) == data


@pytest.mark.anyio
async def test_save_base64_chunks(tmp_path, free_tcp_port, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = Path("upload.bin")
    path.write_bytes(b"old content")
    url = f"http://127.0.0.1:{free_tcp_port}/api/contents/upload.bin"
    model = {"type": "file", "path": path.name, "format": "base64"}
    root_module = get_root_module(_config(free_tcp_port))
    root_module._global_start_timeout = 10
    async with root_module, AsyncClient() as http:
        expected = b""
        for chunk, data in [(1, b"\xff"), (2, b"\x00\x01"), (-1, b"end")]:
            encoded = base64.b64encode(data).decode()
            response = await http.put(url, json={**model, "chunk": chunk, "content": encoded})
            assert response.status_code == 200
            expected += data
            assert path.read_bytes() == expected
            assert response.json()["size"] == len(expected)

        for invalid_chunk in (0, -2, "invalid"):
            response = await http.put(
                url, json={**model, "chunk": invalid_chunk, "content": "YQ=="}
            )
            assert response.status_code == 400
            assert path.read_bytes() == expected

        # A subsequent ordinary save replaces the whole upload.
        response = await http.put(url, json={**model, "content": ""})
        assert response.status_code == 200
        assert path.read_bytes() == b""


@pytest.mark.anyio
async def test_invalid_base64_preserves_file(tmp_path, free_tcp_port, monkeypatch):
    monkeypatch.chdir(tmp_path)
    Path("data.bin").write_bytes(b"original")
    url = f"http://127.0.0.1:{free_tcp_port}/api/contents/data.bin"
    root_module = get_root_module(_config(free_tcp_port))
    root_module._global_start_timeout = 10
    async with root_module, AsyncClient() as http:
        for invalid in ("YQ", "YQ==!", "é", None):
            response = await http.put(
                url,
                json={"type": "file", "path": "data.bin", "format": "base64", "content": invalid},
            )
            assert response.status_code == 400
            assert Path("data.bin").read_bytes() == b"original"


@pytest.mark.anyio
async def test_get_content_rejects_unknown_format(tmp_path, free_tcp_port, monkeypatch):
    monkeypatch.chdir(tmp_path)
    Path("data.csv").write_bytes(b"a,b\n")
    root_module = get_root_module(_config(free_tcp_port))
    root_module._global_start_timeout = 10
    async with root_module, AsyncClient() as http:
        response = await http.get(
            f"http://127.0.0.1:{free_tcp_port}/api/contents/data.csv",
            params={"format": "bogus", "content": 1},
        )
        assert response.status_code == 400


@pytest.mark.anyio
async def test_get_json_file_as_base64(tmp_path, free_tcp_port, monkeypatch):
    monkeypatch.chdir(tmp_path)
    Path("data.json").write_bytes(b'{"a": 1}')
    root_module = get_root_module(_config(free_tcp_port))
    root_module._global_start_timeout = 10
    async with root_module, AsyncClient() as http:
        response = await http.get(
            f"http://127.0.0.1:{free_tcp_port}/api/contents/data.json",
            params={"format": "base64", "content": 1},
        )
        model = response.json()
        assert model["format"] == "base64"
        assert model["mimetype"] == "application/json"
        assert base64.b64decode(model["content"]) == b'{"a": 1}'


@pytest.mark.anyio
async def test_get_notebook_ignores_format(tmp_path, free_tcp_port, monkeypatch):
    # like jupyter_server, the format only applies to file models
    monkeypatch.chdir(tmp_path)
    nb = {"cells": [], "metadata": {}, "nbformat": 4, "nbformat_minor": 5}
    Path("nb.ipynb").write_bytes(json.dumps(nb).encode())
    root_module = get_root_module(_config(free_tcp_port))
    root_module._global_start_timeout = 10
    async with root_module, AsyncClient() as http:
        response = await http.get(
            f"http://127.0.0.1:{free_tcp_port}/api/contents/nb.ipynb",
            params={"format": "base64", "content": 1},
        )
        assert response.status_code == 200
        model = response.json()
        assert model["type"] == "notebook"
        assert json.loads(model["content"])["nbformat"] == 4


@pytest.mark.anyio
async def test_get_content_implementation_without_format(tmp_path, free_tcp_port, monkeypatch):
    monkeypatch.chdir(tmp_path)
    Path("data.csv").write_bytes(b"a,b\n")
    root_module = get_root_module(
        _config(free_tcp_port, "test_contents:_ContentsWithoutFormatModule")
    )
    root_module._global_start_timeout = 10
    async with root_module, AsyncClient() as http:
        response = await http.get(
            f"http://127.0.0.1:{free_tcp_port}/api/contents/data.csv",
            params={"format": "text", "content": 1},
        )
        assert response.status_code == 200
        assert response.json()["content"] == "a,b\n"
