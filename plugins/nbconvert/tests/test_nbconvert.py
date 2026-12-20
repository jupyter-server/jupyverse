import os
from threading import current_thread

import nbconvert
import pytest
from fastapi import FastAPI
from fps_nbconvert.routes import _Nbconvert
from fps_noauth.backends import _NoAuth
from httpx2 import ASGITransport, AsyncClient
from jupyverse_api import App

pytestmark = pytest.mark.anyio


@pytest.fixture
async def client(tmp_path, monkeypatch):
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    app = FastAPI()
    _Nbconvert(App(app), _NoAuth())
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client


async def test_export_formats(client, monkeypatch):
    loop_thread = current_thread()

    def get_export_names():
        assert current_thread() is not loop_thread
        return ["html"]

    monkeypatch.setattr(nbconvert.exporters, "get_export_names", get_export_names)
    response = await client.get("/api/nbconvert")
    assert response.status_code == 200
    assert response.json() == {"html": {"output_mimetype": "text/html"}}


async def test_export_document(client, monkeypatch):
    loop_thread = current_thread()

    class Exporter:
        file_extension = ".html"
        output_mimetype = "text/html"

        def from_filename(self, path):
            assert current_thread() is not loop_thread
            assert path == "example.ipynb"
            return "café", {}

    def get_exporter(name):
        assert name == "html"
        assert current_thread() is not loop_thread
        return Exporter

    monkeypatch.setattr(nbconvert.exporters, "get_exporter", get_exporter)
    response = await client.get("/nbconvert/html/example.ipynb", params={"download": False})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert 'filename="example.html"' in response.headers["content-disposition"]
    assert response.content == "café".encode()


class ProcessExporter:
    file_extension = ".pdf"

    def from_filename(self, filename, resources=None, **kw):
        return str(os.getpid()).encode(), {}


class PDFExporter(ProcessExporter, nbconvert.exporters.PDFExporter):
    pass


@pytest.mark.parametrize("name, exporter", [("pdf", PDFExporter), ("qtpdf", ProcessExporter)])
async def test_isolated_export(client, monkeypatch, name, exporter):
    monkeypatch.setattr(nbconvert.exporters, "get_exporter", lambda _: exporter)
    response = await client.get(f"/nbconvert/{name}/example.ipynb", params={"download": True})
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/octet-stream"
    assert 'filename="example.pdf"' in response.headers["content-disposition"]
    assert int(response.content) != os.getpid()
