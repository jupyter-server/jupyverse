`fps-lab` implements everything that is common to JupyterLab and Jupyter Notebook.

## Customize the rendered HTML

The `page_config` module provides `IndexHTML` alongside `PageConfig`.
Register an async hook during plugin preparation to transform the HTML that
JupyterLab and Notebook send to the browser. Each hook receives the rendered
HTML and the page configuration already embedded in it. Hooks run in
registration order, each receiving the HTML returned by the previous hook.

For example, a plugin that serves a script at `custom/fetch.js` can load it
before JupyterLab's startup scripts. The example leaves Notebook pages unchanged.

```python
from collections.abc import Mapping
from html import escape
from typing import Any

from fps import Module
from jupyverse_lab import IndexHTML


class CustomModule(Module):
    async def prepare(self) -> None:
        index_html = await self.get(IndexHTML)
        index_html.register(self.customize)

    async def customize(self, html: str, page_config: Mapping[str, Any]) -> str:
        if page_config["appNamespace"] != "lab":
            return html

        base_url = page_config["baseUrl"].rstrip("/")
        src = escape(f"{base_url}/custom/fetch.js", quote=True)
        return html.replace("<head>", f'<head><script src="{src}"></script>', 1)
```

Use a `PageConfig` hook for changes to the configuration itself. HTML hooks
receive a read-only view of its top-level keys and must leave nested values
unchanged. Only insert trusted scripts and escape dynamic values for their
HTML context.
