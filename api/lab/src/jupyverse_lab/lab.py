import json
import sys
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

import anyio
from fastapi import APIRouter, Depends, Request, Response
from fastapi.staticfiles import StaticFiles
from jupyverse_api import App, Router
from jupyverse_auth import Auth, User
from jupyverse_jupyterlab import JupyterLabConfig

from .page_config import PageConfig


class Lab(Router, ABC):
    prefix_dir: Path
    jlab_dir: Path
    labextensions_dir: Path
    extensions_dir: Path
    redirect_after_root: str

    def __init__(
        self,
        app: App,
        auth: Auth,
        jupyterlab_config: JupyterLabConfig | None,
        page_config: PageConfig,
    ):
        super().__init__(app)

        self.prefix_dir = Path(sys.prefix)
        page_config.register(self.get_page_config)
        self.extensions_dir = self.prefix_dir / "share" / "jupyter" / "labextensions"
        self.extra_labextensions_path = (
            jupyterlab_config.extra_labextensions_path if jupyterlab_config else []
        )
        self.extension_dirs: dict[str, Path] = {}
        self.federated_extensions, self.disabled_extensions = self.get_federated_extensions(
            self.extensions_dir
        )

        jlab_dev_mode = False if jupyterlab_config is None else jupyterlab_config.dev_mode
        if jlab_dev_mode:
            import jupyterlab as jupyterlab_module  # type: ignore

            self.jlab_dir = Path(jupyterlab_module.__file__).parents[1] / "dev_mode"
        else:
            self.jlab_dir = self.prefix_dir / "share" / "jupyter" / "lab"
        self.labextensions_dir = self.extensions_dir
        for ext in self.federated_extensions:
            name = ext["name"]
            self.mount(
                f"/lab/extensions/{name}/static",
                StaticFiles(
                    directory=self.extension_dirs.get(name, self.extensions_dir / name) / "static"
                ),
                name=name,
            )

        self.mount(
            "/lab/api/themes",
            StaticFiles(directory=self.jlab_dir / "themes"),
            name="themes",
        )

        router = APIRouter()

        @router.get("/", name="root")
        async def get_root(
            response: Response,
            redirect: str | None = None,
            user: User = Depends(auth.current_user()),
        ):
            return await self.get_root(response, redirect, user)

        @router.get("/favicon.ico")
        async def get_favicon():
            return await self.get_favicon()

        @router.get("/static/notebook/components/MathJax/{rest_of_path:path}")
        async def get_mathjax(rest_of_path):
            return await self.get_mathjax(rest_of_path)

        @router.get("/lab/api/listings/@jupyterlab/extensionmanager-extension/listings.json")
        async def get_listings(user: User = Depends(auth.current_user())):
            return await self.get_listings(user)

        @router.get("/lab/api/extensions")
        async def get_extensions(user: User = Depends(auth.current_user())):
            return await self.get_extensions(user)

        @router.get("/lab/api/translations/")
        async def get_translations_(
            user: User = Depends(auth.current_user()),
        ):
            return await self.get_translations_(user)

        @router.get("/lab/api/translations")
        async def get_translations(user: User = Depends(auth.current_user())):
            return await self.get_translations(user)

        @router.get("/lab/api/translations/{language}")
        async def get_translation(
            language,
            user: User = Depends(auth.current_user()),
        ):
            return await self.get_translation(language, user)

        @router.get("/lab/api/settings/{name0}:{name1}")
        async def get_setting_flat(
            name0,
            name1,
            user: User = Depends(auth.current_user()),
        ):
            return await self.get_setting(name0, name1, user)

        @router.get("/lab/api/settings/{name0}/{name1}:{name2}")
        async def get_setting(
            name0,
            name1,
            name2,
            user: User = Depends(auth.current_user()),
        ):
            return await self.get_setting(f"{name0}/{name1}", name2, user)

        @router.put(
            "/lab/api/settings/@jupyterlab/{name0}:{name1}",
            status_code=204,
        )
        async def change_setting(
            request: Request,
            name0,
            name1,
            user: User = Depends(auth.current_user()),
            user_update=Depends(auth.update_user),
        ):
            return await self.change_setting(request, name0, name1, user, user_update)

        @router.get("/lab/api/settings")
        async def get_settings(user: User = Depends(auth.current_user())):
            return await self.get_settings(user)

        @router.post("/api/shutdown", status_code=200)
        async def shutdown(user: User = Depends(auth.current_user())):
            return await self.shutdown(user)

        self.include_router(router)

    async def get_page_config(self, config: dict[str, Any]) -> None:
        if self.extra_labextensions_path:
            config["extraLabextensionsPath"] = self.extra_labextensions_path.copy()
        page_config_path = anyio.Path(
            self.prefix_dir / "etc" / "jupyter" / "labconfig" / "page_config.json"
        )
        if await page_config_path.is_file():
            page_config = json.loads(await page_config_path.read_text(encoding="utf-8"))
            config.update(page_config)

    @abstractmethod
    def get_federated_extensions(self, extensions_dir: Path) -> tuple[list, list]: ...

    @abstractmethod
    async def get_root(
        self,
        response: Response,
        redirect: str | None,
        user: User,
    ): ...

    @abstractmethod
    async def get_favicon(self): ...

    @abstractmethod
    async def get_mathjax(self, rest_of_path): ...

    @abstractmethod
    async def get_listings(self, user: User): ...

    @abstractmethod
    async def get_extensions(self, user: User): ...

    @abstractmethod
    async def get_translations_(
        self,
        user: User,
    ): ...

    @abstractmethod
    async def get_translations(self, user: User): ...

    @abstractmethod
    async def get_translation(
        self,
        language,
        user: User,
    ): ...

    @abstractmethod
    async def get_setting(
        self,
        extension_name: str,
        setting_name: str,
        user: User,
    ): ...

    @abstractmethod
    async def change_setting(
        self,
        request: Request,
        name0,
        name1,
        user: User,
        user_update,
    ): ...

    @abstractmethod
    async def get_settings(self, user: User): ...

    @abstractmethod
    async def shutdown(self, user: User): ...
