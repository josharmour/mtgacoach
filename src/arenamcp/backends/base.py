"""Base protocol for LLM backends."""

from __future__ import annotations

from typing import Protocol


class LLMBackend(Protocol):
    """Protocol for LLM backends that can provide coaching advice."""

    def complete(self, system_prompt: str, user_message: str) -> str:
        """Get a completion from the LLM."""
        ...
