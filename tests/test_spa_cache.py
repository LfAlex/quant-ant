"""SPA 静态资源的缓存头与 History 回退。

缺 Cache-Control 时浏览器会启发式缓存 index.html，导致「代码改了、服务重启了，
页面还是旧的」这类问题；这里把策略钉死：入口页必须回源校验，哈希资源可长缓存。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from quant.api.app import create_app


@pytest.fixture()
def client(tmp_path: Path) -> TestClient:
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<html>spa-entry</html>", encoding="utf-8")
    (dist / "assets" / "index-abc123.js").write_text("console.log(1)", encoding="utf-8")
    return TestClient(create_app(cast(Any, MagicMock()), static_dir=dist))


def test_index_html_must_revalidate(client: TestClient) -> None:
    response = client.get("/")
    assert response.status_code == 200
    assert "no-cache" in response.headers["cache-control"]


def test_hashed_assets_are_immutable(client: TestClient) -> None:
    response = client.get("/assets/index-abc123.js")
    assert response.status_code == 200
    assert "immutable" in response.headers["cache-control"]


def test_spa_route_falls_back_to_index_without_cache(client: TestClient) -> None:
    response = client.get("/signals")
    assert response.status_code == 200
    assert "spa-entry" in response.text
    assert "no-cache" in response.headers["cache-control"]


def test_missing_asset_does_not_fall_back_to_index(client: TestClient) -> None:
    """带扩展名的路径不是前端路由，缺文件就该 404，不能返回 index.html。"""
    response = client.get("/assets/missing-xyz.js")
    assert response.status_code == 404


def test_dotted_stock_deep_link_falls_back_to_index(client: TestClient) -> None:
    """个股路由带交易所后缀（/stocks/000001.SZ），刷新页面不能 404。"""
    response = client.get("/stocks/000001.SZ")
    assert response.status_code == 200
    assert "spa-entry" in response.text
    assert "no-cache" in response.headers["cache-control"]
