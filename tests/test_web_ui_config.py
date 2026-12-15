"""Web UI hardening invariants: same-origin by default, explicit CORS opt-in."""

import sys
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import pytest  # noqa: E402

# web_client imports the optional LLM SDKs (llm-sdks dependency group);
# skip cleanly in environments that only installed the test group.
web_client = pytest.importorskip("web_client")
from fastapi.middleware.cors import CORSMiddleware  # noqa: E402


def _has_cors_middleware(app) -> bool:
    return any(m.cls is CORSMiddleware for m in app.user_middleware)


def test_parse_cors_origins():
    assert web_client._parse_cors_origins("") == []
    assert web_client._parse_cors_origins(None) == []
    assert web_client._parse_cors_origins("https://a.example") == ["https://a.example"]
    assert web_client._parse_cors_origins(" https://a.example , https://b.example ,") == [
        "https://a.example",
        "https://b.example",
    ]


def test_app_has_no_cors_middleware_by_default(monkeypatch):
    """WEB_UI_CORS_ORIGINS unset -> the UI is same-origin only. This guards
    against reintroducing the wildcard allow_origins + allow_credentials
    combination that security reviews reject."""
    assert not _has_cors_middleware(web_client.app)


def _save(monkeypatch, payload):
    from fastapi.testclient import TestClient

    written, removed = {}, []
    monkeypatch.setattr(web_client, "mcp_env_updater", lambda k, v: written.update({k: v}))
    monkeypatch.setattr(web_client, "mcp_env_remover", lambda k: removed.append(k))
    monkeypatch.setattr(web_client, "mcp_env_loader", lambda: None)
    resp = TestClient(web_client.app).post("/api/save-settings", json=payload)
    return resp, written, removed


def test_save_rejects_partly_configured_product(monkeypatch):
    resp, written, _ = _save(monkeypatch, {"CATALOG_URL": "https://c", "CATALOG_TOKEN": ""})
    assert resp.status_code == 400
    assert "fill in Access token" in resp.json()["error"]
    assert written == {}


def test_save_clears_emptied_product_from_env_and_process(monkeypatch):
    monkeypatch.setenv("UNS_URL", "https://old")
    monkeypatch.setenv("UNS_VALIDATE_CERTIFICATE", "false")
    payload = {
        "UNS_URL": "",
        "UNS_USERNAME": "",
        "UNS_PASSWORD": "",
        "UNS_VALIDATE_CERTIFICATE": "false",
        "CATALOG_URL": "https://c",
        "CATALOG_TOKEN": "pat",
    }
    resp, written, removed = _save(monkeypatch, payload)
    assert resp.json() == {"ok": True}
    assert written == {"CATALOG_URL": "https://c", "CATALOG_TOKEN": "pat"}
    assert {"UNS_URL", "UNS_VALIDATE_CERTIFICATE"} <= set(removed)
    assert "UNS_URL" not in web_client.os.environ


def test_client_config_and_stdio_include_product_credentials(monkeypatch):
    from fastapi.testclient import TestClient

    from server import StdioRequestContext

    monkeypatch.setattr(web_client, "mcp_env_loader", lambda: None)
    for key in web_client.PRODUCT_SETTINGS_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("CATALOG_URL", "https://c")
    monkeypatch.setenv("CATALOG_TOKEN", "pat")
    cfg = TestClient(web_client.app).get("/api/mcp-client-config").json()
    assert cfg["product_headers"] == {"CATALOG_TOKEN": "pat", "CATALOG_URL": "https://c"}
    assert StdioRequestContext().headers.get("CATALOG_TOKEN") == "pat"


def test_probe_errors_are_short_and_actionable():
    raw = 'Error: litmus: request POST https://x/api/graphql failed: dial tcp: lookup x: no such host'
    assert web_client._friendly_error(raw) == "Host not found. Check the URL."
    assert web_client._friendly_error("Error: Error: odd failure") == "odd failure"
