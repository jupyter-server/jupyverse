import tempfile
from pathlib import Path

import nbconvert
from anyio import to_process, to_thread
from fastapi.responses import FileResponse
from jupyverse_api import App
from jupyverse_auth import Auth, User
from jupyverse_nbconvert import Nbconvert
from nbconvert.exporters import PDFExporter


class _Nbconvert(Nbconvert):
    def __init__(
        self,
        app: App,
        auth: Auth,
    ) -> None:
        super().__init__(app, auth)

    async def get_nbconvert_formats(self):
        return await to_thread.run_sync(_get_formats)

    async def get_nbconvert_document(
        self,
        format: str,
        path: str,
        download: bool,
        user: User,
    ):
        exporter = await to_thread.run_sync(nbconvert.exporters.get_exporter, format)
        # The PDF exporter changes the working directory and Qt needs the main thread.
        if issubclass(exporter, PDFExporter) or format.lower() in {"qtpdf", "qtpng"}:
            tmp_path = await to_process.run_sync(_convert, exporter, str(Path(path).absolute()))
        else:
            tmp_path = await to_thread.run_sync(_convert, exporter, path)
        if download:
            media_type = "application/octet-stream"
        else:
            media_type = exporter.output_mimetype
        return FileResponse(tmp_path, media_type=media_type, filename=tmp_path.name)


def _get_formats():
    return {
        name: {"output_mimetype": nbconvert.exporters.get_exporter(name).output_mimetype}
        for name in nbconvert.exporters.get_export_names()
    }


def _convert(exporter, path: str) -> Path:
    converter = exporter()
    filename = Path(path).stem + converter.file_extension
    data = converter.from_filename(path)[0]
    tmp_path = Path(tempfile.mkdtemp()) / filename
    if isinstance(data, str):
        tmp_path.write_text(data, encoding="utf-8")
    else:
        tmp_path.write_bytes(data)
    return tmp_path
