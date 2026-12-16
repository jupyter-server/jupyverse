from collections.abc import Awaitable, Callable
from typing import Any

from fps import Module

from .index_html import IndexHTML


class PageConfig:
    def __init__(self) -> None:
        self._hooks: list[Callable[[dict[str, Any]], Awaitable[None]]] = []

    def register(self, hook: Callable[[dict[str, Any]], Awaitable[None]]):
        self._hooks.append(hook)

    async def get(self, **config: Any) -> dict[str, Any]:
        """Run registered hooks in order and return the resulting page configuration.

        Hooks may mutate nested values in place. Callers must copy any mutable
        values shared across requests, including nested mutable objects.
        """
        for hook in self._hooks:
            await hook(config)

        return config


class PageConfigModule(Module):
    async def prepare(self):
        self.put(PageConfig())
        self.put(IndexHTML())
