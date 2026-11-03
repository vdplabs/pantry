from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from pantry.auth import (
    ApiKeyMiddleware,
    extract_api_key,
    is_public_path,
    key_matches,
)


def test_key_matches_constant_time():
    assert key_matches("secret", "secret")
    assert not key_matches("secret", "other")
    assert not key_matches(None, "secret")


def test_is_public_path():
    assert is_public_path("/")
    assert is_public_path("/v1/health")
    assert is_public_path("/dashboard")
    assert is_public_path("/dashboard/index.html")
    assert is_public_path("/fonts/Murecho.woff2")
    assert not is_public_path("/v1/models")
    assert not is_public_path("/v1/chat/completions")


def test_api_key_middleware_blocks_without_key():
    app = FastAPI()
    app.add_middleware(ApiKeyMiddleware, api_key="test-secret")

    @app.get("/v1/health")
    def health():
        return {"ok": True}

    @app.get("/v1/models")
    def models():
        return {"data": []}

    client = TestClient(app)
    assert client.get("/v1/health").status_code == 200
    denied = client.get("/v1/models")
    assert denied.status_code == 401
    assert denied.json()["error"]["type"] == "unauthorized"

    ok = client.get("/v1/models", headers={"Authorization": "Bearer test-secret"})
    assert ok.status_code == 200

    ok2 = client.get("/v1/models", headers={"X-API-Key": "test-secret"})
    assert ok2.status_code == 200


def test_extract_api_key_from_query(monkeypatch):
    app = FastAPI()
    app.add_middleware(ApiKeyMiddleware, api_key="q-secret")

    @app.get("/v1/models")
    def models(request: Request):
        return {"key": extract_api_key(request)}

    client = TestClient(app)
    denied = client.get("/v1/models")
    assert denied.status_code == 401
    ok = client.get("/v1/models?api_key=q-secret")
    assert ok.status_code == 200
