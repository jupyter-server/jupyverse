from types import SimpleNamespace

import pytest
from fps_notebook.routes import _Notebook
from jupyverse_lab import IndexHTML, PageConfig

pytestmark = pytest.mark.anyio


async def test_get_index_uses_template_entrypoint(tmp_path):
    notebook_dir = tmp_path / "notebook"
    static_dir = notebook_dir / "static"
    templates_dir = notebook_dir / "templates"
    static_dir.mkdir(parents=True)
    templates_dir.mkdir()
    (static_dir / "main.stale.js").touch()
    (static_dir / "main.current.js").touch()
    (templates_dir / "tree.html").write_text(
        '<script defer="defer" src="{{page_config.fullStaticUrl}}/'
        'main.current.js?v=current"></script>',
        encoding="utf-8",
    )
    notebook = object.__new__(_Notebook)
    notebook.page_config = PageConfig()
    notebook.index_html = IndexHTML()

    async def customize(html, config):
        assert config["appNamespace"] == "notebook"
        assert "/jupyter/user/alice/static/notebook/main.current.js?v=current" in html
        return html.replace("main.current.js?v=current", "main.custom.js?v=custom")

    notebook.index_html.register(customize)
    index = await notebook.get_index(
        SimpleNamespace(prefix_dir=tmp_path),
        notebook_dir,
        [],
        [],
        "Tree",
        "tree",
        False,
        "/jupyter/user/alice/",
    )

    assert "/jupyter/user/alice/static/notebook/main.custom.js?v=custom" in index
    assert "main.stale.js" not in index


async def test_get_index_isolates_extension_config(tmp_path, monkeypatch):
    monkeypatch.setattr("fps_notebook.routes._get_main_id", lambda *_: "test")
    notebook = object.__new__(_Notebook)
    notebook.page_config = PageConfig()
    federated = [{"name": "original"}]
    disabled = []

    async def customize(config):
        config["disabledExtensions"].append("disabled")
        config["federated_extensions"][0]["name"] = "custom"

    notebook.page_config.register(customize)
    await notebook.get_index(
        SimpleNamespace(prefix_dir=tmp_path), tmp_path, federated, disabled, "Tree", "tree", False
    )

    assert disabled == []
    assert federated == [{"name": "original"}]
