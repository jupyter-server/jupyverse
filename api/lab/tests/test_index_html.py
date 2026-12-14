import pytest
from anyio import Event, create_task_group
from fps import Module
from jupyverse_lab import IndexHTML, PageConfigModule

pytestmark = pytest.mark.anyio


async def test_index_html():
    root = Module("root")
    root.add_module(PageConfigModule, "page_config")
    async with root:
        index_html = await root.get(IndexHTML)
        assert await index_html.get("<html></html>", {}) == "<html></html>"

        async def hook(html, config):
            with pytest.raises(TypeError):
                config["baseUrl"] = "/other/"
            return html.replace("</html>", f"{config['baseUrl']}</html>")

        index_html.register(hook)
        assert await index_html.get("<html></html>", {"baseUrl": "/app/"}) == "<html>/app/</html>"


async def test_overlapping_index_html_hooks():
    index_html = IndexHTML()
    started = Event()
    resume = Event()
    results = {}

    async def first(html, config):
        if config["workspace"] == "a":
            started.set()
            await resume.wait()
        return html + config["workspace"]

    async def second(html, config):
        return f"<title>{html}</title>"

    async def render(workspace):
        results[workspace] = await index_html.get(f"Page {workspace}: ", {"workspace": workspace})

    index_html.register(first)
    index_html.register(second)
    async with create_task_group() as group:
        group.start_soon(render, "a")
        await started.wait()
        await render("b")
        resume.set()

    assert results == {"a": "<title>Page a: a</title>", "b": "<title>Page b: b</title>"}
