import json
import os
import shutil
from pathlib import Path

import anyio
import pytest
from fps import get_root_module, merge_config
from fps_kernels.execution import source_hash
from httpx2 import AsyncClient
from jupyter_ydoc import ydocs
from jupyverse_yrooms import AsyncWebSocketClient
from pycrdt import Doc, Map, Text

os.environ["PYDEVD_DISABLE_FILE_VALIDATION"] = "1"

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
            "file_id": {
                "type": "file_id",
            },
            "file_watcher": {
                "type": "file_watcher",
            },
            "frontend": {
                "type": "frontend",
            },
            "page_config": {
                "type": "page_config",
            },
            "lab": {
                "type": "lab",
            },
            "jupyterlab": {
                "type": "jupyterlab",
            },
            "kernel_subprocess": {
                "type": "kernel_subprocess",
            },
            "kernels": {
                "type": "kernels",
            },
            "yjs": {
                "type": "yjs",
            },
            "yrooms": {
                "type": "yrooms",
            },
            "ystore_sqlite": {
                "type": "ystore_sqlite",
            },
        },
    }
}

HERE = Path(__file__).parent


@pytest.mark.anyio
@pytest.mark.parametrize("auth_mode", ("noauth",))
@pytest.mark.flaky(reruns=3)
async def test_execute(auth_mode, free_tcp_port, tmp_path):
    os.chdir(tmp_path)
    shutil.copytree(HERE / "data", "data")
    notebook_path = Path("data/notebook1.ipynb")
    notebook = json.loads(notebook_path.read_text())
    notebook["cells"][0]["source"] += (
        "\nfrom IPython.display import clear_output, display, update_display"
        "\nprint('discarded')"
        "\nclear_output(wait=True)"
        "\nprint('kept')"
        "\ndisplay('original', display_id='shared-display')"
    )
    notebook["cells"][1]["source"] = (
        "update_display('updated', display_id='shared-display')\n" + notebook["cells"][1]["source"]
    )
    notebook_path.write_text(json.dumps(notebook))
    url = f"http://127.0.0.1:{free_tcp_port}"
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
                    },
                    "kernels": {
                        "config": {
                            "require_yjs": True,
                            "execution_sequence_timeout": 0.1,
                        }
                    },
                },
            }
        },
    )
    root_module = get_root_module(config)
    root_module._global_start_timeout = 10
    async with root_module, AsyncClient() as http:
        ws_url = url.replace("http", "ws", 1)
        name = "notebook1.ipynb"
        path = (Path("data") / name).as_posix()
        # create a session to launch a kernel
        response = await http.post(
            f"{url}/api/sessions",
            json={
                "kernel": {"name": "python3"},
                "name": name,
                "path": path,
                "type": "notebook",
            },
        )
        response.raise_for_status()
        kernel_id = response.json()["kernel"]["id"]
        # get the room ID for the document
        response = await http.put(
            f"{url}/api/collaboration/session/{path}",
            json={
                "format": "json",
                "type": "notebook",
            },
            timeout=None,
        )
        file_id = response.json()["fileId"]
        document_id = f"json:notebook:{file_id}"
        ynb = ydocs["notebook"]()

        async with (
            ynb.ydoc.events(subdocs=True) as events,
            AsyncWebSocketClient(
                id=f"api/collaboration/room/{document_id}",
                doc=ynb.ydoc,
                url=ws_url,
            ),
        ):
            with anyio.fail_after(5):
                while len(ynb.ycells) < 3:
                    await anyio.sleep(0.01)

            endpoint = f"{url}/api/kernels/{kernel_id}/execute"
            cells = [
                {"cell_id": cell["id"], "source_hash": source_hash(str(cell["source"]))}
                for cell in ynb.ycells
            ]
            first_batch = {"document_id": document_id, "client_id": "test", "sequence": 0}

            response = await http.post(
                f"{url}/api/kernels/unused-path-kernel/execute",
                json={**first_batch, "cells": cells[:1]},
            )
            assert response.status_code == 400

            response = await http.post(
                endpoint,
                json={
                    **first_batch,
                    "cells": [cells[0], {**cells[1], "source_hash": "0"}],
                },
            )
            assert response.status_code == 409
            assert response.json() == {"error": "source_mismatch", "cell_id": cells[1]["cell_id"]}
            assert not ynb.ycells[0]["outputs"]

            with anyio.fail_after(3):
                response = await http.post(
                    endpoint,
                    json={**first_batch, "client_id": "waiting", "sequence": 1, "cells": cells[:1]},
                )
            assert response.status_code == 409
            assert response.json() == {"error": "session_reset", "reason": "timeout"}

            response = await http.post(
                endpoint, json={**first_batch, "sequence": 1, "cells": cells[:2]}
            )
            assert response.status_code == 200
            assert response.json() is None

            async for event in events:
                if event.added:
                    guid = event.added[0]
                    break

            outputs = json.loads(str(ynb.ycells[0]["outputs"]))
            assert outputs[0]["text"] == "kept\n"
            assert outputs[1]["data"]["text/plain"] == "'updated'"

            async with anyio.create_task_group() as tg:
                tg.start_soon(connect_ywidget, ws_url, guid)
                response = await http.post(
                    endpoint, json={**first_batch, "sequence": 2, "cells": cells[2:]}
                )
                assert response.status_code == 200


async def connect_ywidget(ws_url, guid):
    ywidget_doc = Doc()
    async with AsyncWebSocketClient(
        id=f"api/collaboration/room/ywidget:{guid}",
        doc=ywidget_doc,
        url=ws_url,
    ):
        attrs = ywidget_doc.get("_attrs", type=Map)
        model_name = ywidget_doc.get("_model_name", type=Text)
        with anyio.fail_after(5):
            while True:
                await anyio.sleep(0.1)
                if str(model_name) == "Switch" and str(attrs) == '{"value":true}':
                    break
