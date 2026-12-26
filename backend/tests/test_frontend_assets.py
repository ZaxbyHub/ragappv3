"""Exercise the same asset mount as the Docker image with real file responses."""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.frontend_assets import FrontendStaticFiles


@pytest.mark.parametrize("prefix", ["", "/meridian", "/team/meridian", "/assets/site"])
def test_proxy_stripped_assets(tmp_path, prefix):
    assets = tmp_path / "assets"
    (assets / "chunks").mkdir(parents=True)
    script = b"export const loaded = true;"
    (assets / "chunks" / "app.js").write_bytes(script)
    (assets / "main.css").write_text("body {}", encoding="utf-8")
    (tmp_path / "index.html").write_text("SPA", encoding="utf-8")

    app = FastAPI(root_path=prefix)
    app.mount("/assets", FrontendStaticFiles(directory=assets), name="assets")
    with TestClient(app) as client:
        # The proxy strips the deployment prefix on every request.
        response = client.get("/assets/chunks/app.js?v=123")
        assert response.status_code == 200
        assert response.content == script
        assert "javascript" in response.headers["content-type"]
        assert client.get("/assets/main.css").text == "body {}"
        head = client.head("/assets/chunks/app.js")
        assert head.status_code == 200
        assert int(head.headers["content-length"]) == len(script)
        assert head.content == b""
        assert client.get("/assets/missing.js").status_code == 404
        assert client.get("/assets/index.html").status_code == 404
        assert client.post("/assets/main.css").status_code == 405


def test_nested_asset_matching_external_prefix_is_not_stripped_twice(tmp_path):
    # /assets/site/assets/site/assets/main.css after the proxy strips /assets/site.
    nested = tmp_path / "site" / "assets"
    nested.mkdir(parents=True)
    (nested / "main.css").write_text("nested", encoding="utf-8")
    (tmp_path / "main.css").write_text("top", encoding="utf-8")
    app = FastAPI(root_path="/assets/site")
    app.mount("/assets", FrontendStaticFiles(directory=tmp_path))
    with TestClient(app) as client:
        assert client.get("/assets/site/assets/main.css").text == "nested"
