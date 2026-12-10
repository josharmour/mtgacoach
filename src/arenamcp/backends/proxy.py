"""Thin ProxyBackend shim bridging Shared Core imports to Open's LLMBackend."""

from __future__ import annotations

import os
from typing import Any

from arenamcp.llm_backend import (
    MTGACOACH_ONLINE_MODEL,
    MTGACOACH_ONLINE_URL,
    LLMBackend,
    create_backend,
)

ONLINE_BASE_URL = MTGACOACH_ONLINE_URL


def resolve_online_base_url(override: str | None = None) -> str:
    """Return the active online gateway URL (override -> env -> default)."""
    if override and str(override).strip():
        return str(override).strip().rstrip("/")
    env_url = os.environ.get("MTGACOACH_GATEWAY_URL", "").strip()
    if env_url:
        return env_url.rstrip("/")
    return ONLINE_BASE_URL


def background_lane_enabled() -> bool:
    """Open executes background strategic calls sequentially via its backend lock."""
    return True


class ProxyBackend(LLMBackend):
    """Compatibility wrapper presenting Open's LLMBackend as a ProxyBackend for Shared Core."""

    def __init__(
        self,
        base_url: str | None = None,
        model: str | None = None,
        api_key: str = "",
        provider_name: str = "Ollama",
        timeout: float = 90.0,
        prompt_profile: str | None = None,
        enable_thinking: bool = True,
        **_extra: Any,
    ) -> None:
        if base_url is None and model is None and not api_key:
            try:
                configured = create_backend()
                super().__init__(
                    base_url=configured.base_url,
                    model=configured.model,
                    api_key=configured.api_key,
                    provider_name=configured.provider_name,
                    timeout=configured.timeout,
                    prompt_profile=prompt_profile or configured.prompt_profile,
                    enable_thinking=enable_thinking,
                )
                return
            except Exception:
                pass
        resolved_base = (base_url or "http://localhost:11434/v1").strip()
        resolved_model = (model or "qwen3:8b").strip()
        is_online = "api.mtgacoach.com" in resolved_base.lower()
        resolved_profile = prompt_profile or ("hosted_full" if is_online else "local_compact")
        super().__init__(
            base_url=resolved_base,
            model=resolved_model,
            api_key=api_key,
            provider_name=provider_name,
            timeout=timeout,
            prompt_profile=resolved_profile,
            enable_thinking=enable_thinking,
        )

    @classmethod
    def create_online(
        cls,
        model: str | None = None,
        license_key: str = "",
        base_url: str | None = None,
        **kwargs: Any,
    ) -> ProxyBackend:
        """Create a Patreon hosted-gateway ProxyBackend."""
        return cls(
            base_url=resolve_online_base_url(base_url),
            model=model or MTGACOACH_ONLINE_MODEL,
            api_key=license_key,
            provider_name="MTGA Coach Custom Model",
            prompt_profile="hosted_full",
            **kwargs,
        )
