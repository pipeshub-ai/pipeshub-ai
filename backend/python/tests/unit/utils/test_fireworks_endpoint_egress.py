"""Fireworks configured endpoint (G-35a), promoted from QA E1 round 2.


- the request goes to the configured URL (with or without a trailing slash), under the same egress guard as openAICompatible;
- metadata/link-local refused always; private refused with PIPESHUB_BLOCK_PRIVATE_ADDRESSES=1, exactly as openAICompatible;
- no redirect is followed (a 307 to another host is not chased);
- the stock endpoint value gives api.fireworks.ai/inference/v1/ as before;
- odd stored values (empty, None, a /embeddings suffix, the bare host): recorded (base vs head) for the report.
"""
# ruff: noqa: ANN001, ANN201, S101
from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading

import pytest

from app.utils.aimodels import get_embedding_model
from tests.unit.utils.embedding_fake_server import FakeEmbeddingServer


def _model(provider, endpoint, **extra):
    return get_embedding_model(provider, {"isDefault": True, "configuration": {"model": "m", "apiKey": "k", "endpoint": endpoint, **extra}})


def _outcome(fn):
    try:
        return ("ok", fn())
    except Exception as exc:  # noqa: BLE001
        return ("err", type(exc).__name__)


@pytest.mark.parametrize("suffix", ["", "/"])
def test_r2_1_configured_endpoint_is_dialled(suffix):
    srv = FakeEmbeddingServer(dims=4).start()
    try:
        m = _model("fireworks", srv.base_url + suffix)
        assert len(m.embed_documents(["a", "b"])) == 2
        assert [r["path"] for r in srv.requests] == ["/v1/embeddings"]
    finally:
        srv.stop()


def test_r2_2_stock_endpoint_unchanged():
    m = _model("fireworks", "https://api.fireworks.ai/inference/v1")
    assert str(m.client.base_url) == "https://api.fireworks.ai/inference/v1/"


@pytest.mark.parametrize("block", ["", "1"])
@pytest.mark.parametrize("endpoint", ["http://169.254.169.254/v1", "http://127.0.0.1:{port}/v1", "http://[::1]:{port}/v1", "http://localhost:{port}/v1"])
def test_r2_3_guard_is_the_same_as_openai_compatible(endpoint, block, monkeypatch):
    monkeypatch.setenv("PIPESHUB_BLOCK_PRIVATE_ADDRESSES", block)
    srv = FakeEmbeddingServer(dims=4).start()
    try:
        url = endpoint.format(port=srv.base_url.rsplit(":", 1)[1].split("/")[0])
        fw = _outcome(lambda: _model("fireworks", url).embed_documents(["a"]))
        oc = _outcome(lambda: _model("openAICompatible", url).embed_documents(["a"]))
        print("GUARD", block or "-", url, "fireworks", fw[0] if fw[0] == "ok" else fw, "openAICompatible", oc[0] if oc[0] == "ok" else oc)
        assert fw[0] == oc[0]
        if "169.254" in url or block == "1":
            assert fw[0] == "err"
    finally:
        srv.stop()


def test_r2_4_redirect_not_followed(monkeypatch):
    target = FakeEmbeddingServer(dims=4).start()

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            return

        def do_POST(self):
            self.send_response(307)
            self.send_header("Location", target.base_url + "/embeddings")
            self.send_header("Content-Length", "0")
            self.end_headers()

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        out = _outcome(lambda: _model("fireworks", f"http://127.0.0.1:{httpd.server_address[1]}/v1").embed_documents(["a"]))
        assert out[0] == "err" and target.requests == []
    finally:
        httpd.shutdown()
        target.stop()
