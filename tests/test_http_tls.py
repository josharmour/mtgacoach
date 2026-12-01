"""Offline tests for ``arenamcp.http_tls`` and ``gateway_models`` TLS wiring."""

from __future__ import annotations

import io
import json
import shutil
import ssl
import sys
import urllib.request
from pathlib import Path

import certifi
import pytest

from arenamcp import gateway_models, http_tls


@pytest.fixture(autouse=True)
def _restore_opener(monkeypatch):
    """Restore global urllib opener and cached context after each test."""
    orig_opener = urllib.request._opener
    orig_ctx = http_tls._INSTALLED_CONTEXT
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    yield
    urllib.request.install_opener(orig_opener)
    http_tls._INSTALLED_CONTEXT = orig_ctx


def test_defaults_to_certifi_and_passes_cafile_explicitly(monkeypatch):
    calls: list[tuple[str | None, str | None]] = []
    real_create = ssl.create_default_context

    def spy_create(*, purpose=ssl.Purpose.SERVER_AUTH, cafile=None, capath=None, cadata=None):
        calls.append((cafile, capath))
        return real_create(purpose=purpose, cafile=cafile, capath=capath, cadata=cadata)

    monkeypatch.setattr(ssl, "create_default_context", spy_create)

    cafile, capath = http_tls.resolve_ca_locations()
    assert cafile == certifi.where()
    assert capath is None

    ctx = http_tls.build_ssl_context()
    assert calls == [(certifi.where(), None)]
    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.check_hostname is True


def test_honors_valid_ssl_cert_file_and_dir_overrides(monkeypatch, tmp_path):
    custom_pem = tmp_path / "custom.pem"
    shutil.copyfile(certifi.where(), custom_pem)
    custom_dir = tmp_path / "certs"
    custom_dir.mkdir()

    calls: list[tuple[str | None, str | None]] = []
    real_create = ssl.create_default_context

    def spy_create(*, purpose=ssl.Purpose.SERVER_AUTH, cafile=None, capath=None, cadata=None):
        calls.append((cafile, capath))
        return real_create(purpose=purpose, cafile=cafile, capath=capath, cadata=cadata)

    monkeypatch.setattr(ssl, "create_default_context", spy_create)

    monkeypatch.setenv("SSL_CERT_FILE", str(custom_pem))
    assert http_tls.resolve_ca_locations() == (str(custom_pem), None)
    http_tls.build_ssl_context()
    assert calls[-1] == (str(custom_pem), None)

    monkeypatch.delenv("SSL_CERT_FILE")
    monkeypatch.setenv("SSL_CERT_DIR", str(custom_dir))
    assert http_tls.resolve_ca_locations() == (None, str(custom_dir))
    http_tls.build_ssl_context()
    assert calls[-1] == (None, str(custom_dir))


def test_ignores_missing_ssl_cert_file_and_falls_back_to_certifi(monkeypatch, tmp_path):
    missing = Path(tmp_path) / "does-not-exist.pem"
    monkeypatch.setenv("SSL_CERT_FILE", str(missing))

    cafile, capath = http_tls.resolve_ca_locations()
    assert cafile == certifi.where()
    assert capath is None


def test_falls_back_to_default_context_when_certifi_unavailable(monkeypatch):
    monkeypatch.setitem(sys.modules, "certifi", None)

    assert http_tls.resolve_ca_locations() == (None, None)
    ctx = http_tls.build_ssl_context()
    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.check_hostname is True


def test_install_urllib_tls_preserves_default_and_proxy_handlers(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:8888")

    ctx = http_tls.install_urllib_tls(force=True)
    opener = urllib.request._opener
    assert opener is not None

    handler_types = [type(h) for h in opener.handlers]
    assert urllib.request.HTTPErrorProcessor in handler_types
    assert urllib.request.HTTPRedirectHandler in handler_types
    assert urllib.request.ProxyHandler in handler_types

    https_handlers = [h for h in opener.handlers if isinstance(h, urllib.request.HTTPSHandler)]
    assert len(https_handlers) == 1
    assert https_handlers[0]._context is ctx


def test_gateway_models_wires_no_redirect_and_https_handler(monkeypatch):
    gateway_models._cache.clear()
    gateway_models._test_cache.clear()
    seen_args: list[tuple[object, ...]] = []

    class FakeOpener:
        def open(self, req, timeout=0):
            return io.BytesIO(json.dumps({"data": [{"id": "current"}, {"id": "or-test"}]}).encode())

    def fake_build_opener(*handlers):
        seen_args.append(handlers)
        return FakeOpener()

    monkeypatch.setattr(gateway_models.urllib.request, "build_opener", fake_build_opener)

    assert gateway_models.current_models("https://api.mtgacoach.com/v1", "key", {}) == [
        ("Current hosted model", "current")
    ]
    assert gateway_models.developer_test_models("https://api.mtgacoach.com/v1", "key", {}) == [
        ("Test model or-test", "or-test")
    ]
    assert len(seen_args) == 2
    for handlers in seen_args:
        assert any(
            h is gateway_models._NoRedirect or isinstance(h, gateway_models._NoRedirect) for h in handlers
        )
        assert any(isinstance(h, urllib.request.HTTPSHandler) for h in handlers)
