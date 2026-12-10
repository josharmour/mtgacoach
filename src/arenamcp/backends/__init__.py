"""LLM backend shims for MTGA Coach Open."""

from arenamcp.backends.base import LLMBackend
from arenamcp.backends.proxy import (
    ONLINE_BASE_URL,
    ProxyBackend,
    background_lane_enabled,
    resolve_online_base_url,
)

__all__ = [
    "LLMBackend",
    "ONLINE_BASE_URL",
    "ProxyBackend",
    "background_lane_enabled",
    "resolve_online_base_url",
]
