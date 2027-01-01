import inspect
from abc import ABC, abstractmethod
from importlib.metadata import version

from anyio import Path
from anyioutils import ResourceLock
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from jupyverse_api import App, Router
from jupyverse_auth import Auth, User

from .models import Checkpoint, Content, SaveContent

__version__ = version(__package__)


class Contents(Router, ABC):
    file_lock: ResourceLock

    def __init__(self, app: App, auth: Auth):
        super().__init__(app=app)
        self.file_lock = ResourceLock()
        # implementations written before get_content took a format do not receive it
        get_content_takes_format = "format" in inspect.signature(self.get_content).parameters
        router = APIRouter()

        @router.post(
            "/api/contents/{path:path}/checkpoints",
            status_code=201,
        )
        async def create_checkpoint(
            path, user: User = Depends(auth.current_user(permissions={"contents": ["write"]}))
        ) -> Checkpoint:
            return await self.create_checkpoint(path, user)

        # before the route for creating files, which would match too
        @router.post(
            "/api/contents/{path:path}/checkpoints/{checkpoint_id}",
            status_code=204,
        )
        async def restore_checkpoint(
            path: str,
            checkpoint_id: str,
            user: User = Depends(auth.current_user(permissions={"contents": ["write"]})),
        ) -> Response:
            await self.restore_checkpoint(path, checkpoint_id, user)
            return Response(status_code=204)

        @router.post(
            "/api/contents{path:path}",
            status_code=201,
        )
        async def create_content(
            path: str | None,
            request: Request,
            user: User = Depends(auth.current_user(permissions={"contents": ["write"]})),
        ) -> Content:
            return await self.create_content(path, request, user)

        @router.get("/api/contents")
        async def get_root_content(
            content: int = 1,
            user: User = Depends(auth.current_user(permissions={"contents": ["read"]})),
        ) -> Content:
            return await self.get_root_content(content, user)

        @router.get("/api/contents/{path:path}/checkpoints")
        async def get_checkpoint(
            path, user: User = Depends(auth.current_user(permissions={"contents": ["read"]}))
        ) -> list[Checkpoint]:
            return await self.get_checkpoint(path, user)

        @router.get("/api/contents/{path:path}")
        async def get_content(
            path: str,
            content: int = 1,
            format: str | None = None,
            user: User = Depends(auth.current_user(permissions={"contents": ["read"]})),
        ) -> Content:
            # same validation as jupyter_server
            if format not in (None, "text", "base64"):
                raise HTTPException(status_code=400, detail=f"Format {format!r} is invalid")
            if get_content_takes_format:
                return await self.get_content(path, content, user, format=format)
            return await self.get_content(path, content, user)

        @router.get("/files/{path:path}")
        async def get_file(
            path: str,
            download: bool = False,
            user: User = Depends(auth.current_user(permissions={"contents": ["read"]})),
        ) -> Response:
            return await self.get_file(path, download, user)

        @router.put("/api/contents/{path:path}")
        async def save_content(
            path,
            request: Request,
            response: Response,
            user: User = Depends(auth.current_user(permissions={"contents": ["write"]})),
        ) -> Content:
            return await self.save_content(path, request, response, user)

        @router.delete(
            "/api/contents/{path:path}",
            status_code=204,
        )
        async def delete_content(
            path,
            user: User = Depends(auth.current_user(permissions={"contents": ["write"]})),
        ):
            return await self.delete_content(path, user)

        @router.patch("/api/contents/{path:path}")
        async def rename_content(
            path,
            request: Request,
            user: User = Depends(auth.current_user(permissions={"contents": ["write"]})),
        ) -> Content:
            return await self.rename_content(path, request, user)

        self.include_router(router)

    @abstractmethod
    async def read_content(
        self,
        path: str | Path,
        get_content: bool,
        file_format: str | None = None,
        untrust: bool = True,
    ) -> Content: ...

    @abstractmethod
    async def write_content(self, content: SaveContent | dict) -> None: ...

    @abstractmethod
    async def create_checkpoint(
        self,
        path,
        user: User,
    ) -> Checkpoint: ...

    # not abstract, for the implementations written before it was added
    async def restore_checkpoint(
        self,
        path: str,
        checkpoint_id: str,
        user: User,
    ) -> None:
        raise HTTPException(status_code=501, detail="Restoring checkpoints is not supported")

    @abstractmethod
    async def create_content(
        self,
        path: str | None,
        request: Request,
        user: User,
    ) -> Content: ...

    @abstractmethod
    async def get_root_content(
        self,
        content: int,
        user: User | None = None,
    ) -> Content:
        return await self.get_root_content(content, user)

    @abstractmethod
    async def get_checkpoint(
        self,
        path,
        user: User,
    ) -> list[Checkpoint]: ...

    @abstractmethod
    async def get_content(
        self,
        path: str,
        content: int,
        user: User | None = None,
        *,
        format: str | None = None,
    ) -> Content: ...

    # not abstract, for the implementations written before it was added
    async def get_file(
        self,
        path: str,
        download: bool,
        user: User,
    ) -> Response:
        raise HTTPException(status_code=501, detail="Downloading files is not supported")

    @abstractmethod
    async def save_content(
        self,
        path,
        request: Request,
        response: Response,
        user: User,
    ) -> Content: ...

    @abstractmethod
    async def delete_content(
        self,
        path,
        user: User,
    ): ...

    @abstractmethod
    async def rename_content(
        self,
        path,
        request: Request,
        user: User,
    ) -> Content: ...
