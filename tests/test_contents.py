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


@pytest.fixture
async def contents_api(tmp_path, free_tcp_port, monkeypatch):
    monkeypatch.chdir(tmp_path)
    root_module = get_root_module(_config(free_tcp_port))
    root_module._global_start_timeout = 10
    async with (
        root_module,
        AsyncClient(base_url=f"http://127.0.0.1:{free_tcp_port}") as http,
    ):
        yield http


@pytest.mark.anyio
async def test_download_file(contents_api):
    Path("dir").mkdir()
    Path("dir/é.png").write_bytes(b"\x89PNG\x00")
    response = await contents_api.get("/files/dir/é.png")
    assert response.status_code == 200
    assert response.content == b"\x89PNG\x00"
    assert response.headers["content-type"] == "image/png"
    # shown in the page, e.g. an image in a Markdown cell
    assert response.headers["content-disposition"].startswith("inline")
    # a page opened from there must not act as the user
    assert response.headers["content-security-policy"] == "sandbox allow-scripts"

    response = await contents_api.get("/files/dir/é.png?download=1")
    assert response.headers["content-disposition"].startswith("attachment")


@pytest.mark.anyio
@pytest.mark.parametrize("path", ["missing.txt", "dir"])
async def test_download_what_is_not_a_file(contents_api, path):
    Path("dir").mkdir()
    assert (await contents_api.get(f"/files/{path}")).status_code == 404


@pytest.mark.anyio
async def test_copy_file(contents_api):
    Path("dir").mkdir()
    Path("a.bin").write_bytes(b"\x00\xff")

    async def copy(source, directory):
        response = await contents_api.post(f"/api/contents/{directory}", json={"copy_from": source})
        assert response.status_code == 201
        path = response.json()["path"]
        assert Path(path).read_bytes() == b"\x00\xff"
        return path

    # same names as in Jupyter Server
    assert await copy("a.bin", "dir") == "dir/a.bin"
    assert await copy("a.bin", "") == "a-Copy1.bin"
    assert await copy("a.bin", "") == "a-Copy2.bin"
    assert await copy("a-Copy1.bin", "") == "a-Copy3.bin"
    assert await copy("/a.bin", "dir") == "dir/a-Copy1.bin"


@pytest.mark.anyio
async def test_copy_directory(contents_api):
    Path("a/b").mkdir(parents=True)
    Path("a/b/c.txt").write_bytes(b"c")
    response = await contents_api.post("/api/contents/", json={"copy_from": "a"})
    assert response.status_code == 201
    assert response.json()["path"] == "a-Copy1"
    assert response.json()["type"] == "directory"
    assert Path("a-Copy1/b/c.txt").read_bytes() == b"c"


@pytest.mark.anyio
async def test_copy_errors(contents_api):
    Path("a/b").mkdir(parents=True)
    missing = await contents_api.post("/api/contents/", json={"copy_from": "missing"})
    assert missing.status_code == 404
    # would copy the copy, and so on
    into_itself = await contents_api.post("/api/contents/a/b", json={"copy_from": "a"})
    assert into_itself.status_code == 400
    assert list(Path("a/b").iterdir()) == []


@pytest.mark.anyio
async def test_rename_does_not_replace(contents_api):
    Path("a.txt").write_bytes(b"a")
    Path("b.txt").write_bytes(b"b")
    response = await contents_api.patch("/api/contents/a.txt", json={"path": "b.txt"})
    # JupyterLab then asks whether to overwrite
    assert response.status_code == 409
    assert Path("a.txt").read_bytes() == b"a"
    assert Path("b.txt").read_bytes() == b"b"

    for new_path in ("c.txt", "C.txt"):  # the same file on macOS and Windows
        old_path = "a.txt" if new_path == "c.txt" else "c.txt"
        response = await contents_api.patch(f"/api/contents/{old_path}", json={"path": new_path})
        assert response.status_code == 200
        assert response.json()["path"] == new_path
    assert sorted(path.name for path in Path().iterdir() if path.suffix == ".txt") == [
        "C.txt",
        "b.txt",
    ]


@pytest.mark.anyio
async def test_restore_checkpoint(contents_api):
    Path("a.txt").write_bytes(b"saved")
    url = "/api/contents/a.txt/checkpoints"
    assert (await contents_api.post(f"{url}/checkpoint")).status_code == 404
    checkpoint = (await contents_api.post(url)).json()
    Path("a.txt").write_bytes(b"changed")
    assert (await contents_api.post(f"{url}/other")).status_code == 404
    assert Path("a.txt").read_bytes() == b"changed"
    response = await contents_api.post(f"{url}/{checkpoint['id']}")
    assert response.status_code == 204
    assert Path("a.txt").read_bytes() == b"saved"
