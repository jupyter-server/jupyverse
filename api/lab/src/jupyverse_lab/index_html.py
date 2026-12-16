from collections.abc import Awaitable, Callable, Mapping
from types import MappingProxyType
from typing import Any

IndexHTMLHook = Callable[[str, Mapping[str, Any]], Awaitable[str]]


class IndexHTML:
    """Transform rendered JupyterLab and Notebook pages before they are served."""

    def __init__(self) -> None:
        self._hooks: list[IndexHTMLHook] = []

    def register(self, hook: IndexHTMLHook) -> None:
        """Register an async hook that returns the HTML for the next hook."""
        self._hooks.append(hook)

    async def get(self, html: str, page_config: Mapping[str, Any]) -> str:
        """Run hooks in registration order with the configuration embedded in the page.

        The mapping is read-only. Hooks must also leave nested values unchanged.
        """
        config = MappingProxyType(page_config)
        for hook in self._hooks:
            html = await hook(html, config)
        return html
