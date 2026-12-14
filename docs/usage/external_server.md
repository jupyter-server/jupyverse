When Jupyverse is run using the `jupyverse` CLI, it internally launches a server. But it is also
possible to run Jupyverse through an external server. This allows to use any ASGI server you want,
and to use process replication if this server supports it.

## Exposing the FastAPI app

The following `main.py` will expose the FastAPI application in the `app` object, and use the ASGI
lifespan protocol to start and stop Jupyverse:

```py
from importlib.metadata import entry_points

from fastapi import FastAPI
from fps import get_root_module
from starlette.types import Receive, Scope, Send
from structlog import get_logger

log = get_logger()


class App:
    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            while True:
                message = await receive()
                if message["type"] == "lifespan.startup":
                    await self._start()
                    await send({"type": "lifespan.startup.complete"})
                elif message["type"] == "lifespan.shutdown":
                    await self._jupyverse_module.__aexit__(None, None, None)
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        await self._app(scope, receive, send)

    async def _start(self) -> None:
        jupyverse_modules = {
            name: {"type": name}
            for name in [ep.name for ep in entry_points(group="jupyverse.modules")]
        }
        config = {
            "jupyverse": {
                "type": "jupyverse",
                "modules": jupyverse_modules,
                "config": {"start_server": False},
            }
        }
        self._jupyverse_module = await get_root_module(config).__aenter__()
        self._app = await self._jupyverse_module.get(FastAPI)
        auth_token = self._jupyverse_module.modules["auth"].config.token
        log.info(f"Auth token: {auth_token}")


app = App()
```

You can then use `uvicorn` to run the server, for instance:

```bash
uvicorn main:app
```

## Multiple listeners with the built-in server

Repeat `--bind` to serve the same Jupyverse instance on multiple addresses.
For example, on Unix you can listen on TCP and a Unix-domain socket together.

```bash
jupyverse --bind 127.0.0.1:8000 --bind unix:jupyverse.sock
```

Relative socket paths resolve from the directory where you start Jupyverse.
For separate processes behind a reverse proxy, give each process its own
socket in a private directory. Run each command in a separate terminal.

```bash
jupyverse --bind unix:jupyverse-1.sock
jupyverse --bind unix:jupyverse-2.sock
```

Configure the proxy to forward HTTP and WebSocket requests to the appropriate
socket. Open the proxy URL in the browser, appending the query string from
the startup log when using token authentication.

On Unix, a parent process can pass an open TCP or Unix-domain listening
socket to Jupyverse. Use `fd://FD` with the file descriptor number that
Jupyverse inherits. For example, if the parent passes the socket on descriptor 3,
launch Jupyverse with the following command.

```bash
jupyverse --bind fd://3
```

You cannot combine `--bind` with `--host` or `--port`. The `--open-browser`
option uses the first explicit `HOST:PORT` address. It skips Unix socket
paths and inherited descriptors, even when a descriptor refers to a TCP socket.
Without binding options, Jupyverse listens on `127.0.0.1:8000`.
