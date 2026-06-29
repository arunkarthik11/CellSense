"""AnthropicProvider: native Messages API with typed SSE events."""
from __future__ import annotations

import json
from typing import AsyncIterator

from cellsense.backend.models.base import BuiltPrompt
from cellsense.backend.providers.base import CompletionProvider
from cellsense.backend.providers.registry import ProviderRegistry


@ProviderRegistry.add_to_registry("anthropic")
class AnthropicProvider(CompletionProvider):
    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        if not self.base_url:
            self.base_url = "https://api.anthropic.com"

    def endpoint(self) -> str:
        return f"{self.base_url}/v1/messages"

    def headers(self) -> dict[str, str]:
        return {
            "Content-Type": "application/json",
            "x-api-key": self.api_key,
            "anthropic-version": "2023-06-01",
        }

    def build_request(self, prompt: BuiltPrompt) -> dict:
        return {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "stop_sequences": prompt.special_stop_words or [],
            "messages": [{"role": "user", "content": prompt.text}],
            "stream": True,
        }

    async def iter_completion_chunks(self, request: dict) -> AsyncIterator[str]:
        async with self.client.stream(
            "POST",
            self.endpoint(),
            headers=self.headers(),
            json=request,
        ) as resp:
            resp.raise_for_status()
            async for line in resp.aiter_lines():
                if not line or not line.startswith("data:"):
                    continue
                payload = line[5:].lstrip()
                if not payload:
                    continue
                try:
                    obj = json.loads(payload)
                except json.JSONDecodeError:
                    continue
                # Only content_block_delta carries text; message_start /
                # message_delta / message_stop / ping events are ignored.
                if obj.get("type") != "content_block_delta":
                    continue
                delta = obj.get("delta") or {}
                if delta.get("type") == "text_delta":
                    text = delta.get("text") or ""
                    if text:
                        yield text
