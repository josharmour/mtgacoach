"""TLS CA bundle configuration for stdlib ``urllib.request`` clients.

On Windows, ``ssl.create_default_context()`` with no ``cafile``/``capath``
loads OpenSSL certificates from the Windows ``CA`` and ``ROOT`` stores. If
Windows has an expired cached intermediate or cross-sign (such as the
retired ``ISRG Root X2`` cross-sign), OpenSSL can fail verification with
``[SSL: CERTIFICATE_VERIFY_FAILED] certificate has expired`` even though
browsers (SChannel) and ``requests``/``httpx`` (``certifi``) succeed.

Configuring ``urllib.request`` with ``certifi.where()`` while honoring valid
``SSL_CERT_FILE`` / ``SSL_CERT_DIR`` overrides avoids loading stale Windows
store entries without disabling verification.
"""

from __future__ import annotations

import logging
import os
import ssl
import threading
import urllib.request
from pathlib import Path

logger = logging.getLogger(__name__)

_INSTALL_LOCK = threading.Lock()
_INSTALLED_CONTEXT: ssl.SSLContext | None = None


def resolve_ca_locations() -> tuple[str | None, str | None]:
    """Return ``(cafile, capath)`` from valid env overrides or bundled ``certifi``."""
    raw_file = (os.environ.get("SSL_CERT_FILE") or "").strip()
    raw_dir = (os.environ.get("SSL_CERT_DIR") or "").strip()

    cafile: str | None = None
    if raw_file:
        if Path(raw_file).is_file():
            cafile = raw_file
        else:
            logger.warning("Ignoring missing SSL_CERT_FILE path: %s", raw_file)

    capath: str | None = None
    if raw_dir:
        if Path(raw_dir).is_dir():
            capath = raw_dir
        else:
            logger.warning("Ignoring missing SSL_CERT_DIR path: %s", raw_dir)

    if cafile or capath:
        return cafile, capath

    try:
        import certifi

        bundled = certifi.where()
        if bundled and Path(bundled).is_file():
            return bundled, None
    except Exception as exc:
        logger.debug("certifi CA bundle unavailable: %s", exc)

    return None, None


def build_ssl_context() -> ssl.SSLContext:
    """Create a verifying ``SSLContext`` backed by explicit overrides or ``certifi``."""
    cafile, capath = resolve_ca_locations()
    if cafile or capath:
        # Passing cafile/capath prevents CPython on Windows from calling load_default_certs().
        return ssl.create_default_context(cafile=cafile, capath=capath)
    return ssl.create_default_context()


def https_handler(context: ssl.SSLContext | None = None) -> urllib.request.HTTPSHandler:
    """Return an ``HTTPSHandler`` configured with the Coach ``SSLContext``."""
    return urllib.request.HTTPSHandler(context=context or build_ssl_context())


def install_urllib_tls(force: bool = False) -> ssl.SSLContext:
    """Install a default ``urllib.request`` opener using ``build_ssl_context()``."""
    global _INSTALLED_CONTEXT

    with _INSTALL_LOCK:
        if _INSTALLED_CONTEXT is not None and not force:
            return _INSTALLED_CONTEXT
        context = build_ssl_context()
        opener = urllib.request.build_opener(https_handler(context))
        urllib.request.install_opener(opener)
        _INSTALLED_CONTEXT = context
        return context
