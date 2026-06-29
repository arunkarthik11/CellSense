"""Ollama provider.

Ollama's native ``/api/generate`` endpoint streams NDJSON (one JSON object per
line) rather than SSE, so we keep using that endpoint and override the line
parser. The OpenAI-compatible ``/v1/completions`` route exists but is a thin
shim with quirks around stop sequences; the native route is the canonical one.
"""
from __future__ import annotations

import json
from typing import AsyncIterator

import httpx

from cellsense.backend.models.base import BuiltPrompt
from cellsense.backend.providers.base import CompletionProvider
from cellsense.backend.providers.registry import ProviderRegistry


@ProviderRegistry.add_to_registry("ollama")
class OllamaProvider(CompletionProvider):
    requires_warmup = True

    def __init__(
        self,
        *,
        keep_alive_minutes: int = 30,
        **kwargs,
    ) -> None:
        super().__init__(**kwargs)
        self.keep_alive_minutes = keep_alive_minutes

    @classmethod
    def from_config(
        cls,
        *,
        base_url: str,
        api_key: str,
        model: str,
        max_tokens: int,
        client: httpx.AsyncClient,
        keep_alive_minutes: int = 30,
        **_ignored,
    ) -> "OllamaProvider":
        return cls(
            base_url=base_url,
            api_key=api_key,
            model=model,
            max_tokens=max_tokens,
            client=client,
            keep_alive_minutes=keep_alive_minutes,
        )

    def endpoint(self) -> str:
        return f"{self.base_url}/api/generate"

    def _keep_alive(self) -> str:
        return f"{self.keep_alive_minutes}m"

    def build_request(self, prompt: BuiltPrompt) -> dict:
        return {
            "model": self.model,
            "prompt": prompt.text,
            "raw": True,
            "stream": True,
            "stop": prompt.special_stop_words or None,
            "keep_alive": self._keep_alive(),
            "options": {
                "num_predict": self.max_tokens,
                "temperature": 0,
            },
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
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                chunk = obj.get("response") or ""
                if chunk:
                    yield chunk
                if obj.get("done"):
                    return

    async def warmup(self) -> None:
        """Drive Ollama through the model-load path before real completions.

        We send a single-token request with a placeholder prompt — the prompt
        contents are irrelevant because the response is discarded. The point
        is to force the runner to mmap weights and page them onto the GPU so
        that the next real completion doesn't time out against a cold model.

        No ``asyncio.wait_for`` deadline here: cold loads of multi-GB models
        routinely exceed 30 seconds and we deliberately wait them out. The
        underlying httpx client timeout still bounds the call in pathological
        cases (server hung, network dead).
        """
        request = {
            "model": self.model,
            "prompt": "\n",
            "raw": True,
            "stream": False,
            "keep_alive": self._keep_alive(),
            "options": {
                "num_predict": 1,
                "temperature": 0,
            },
        }
        resp = await self.client.post(
            self.endpoint(),
            headers=self.headers(),
            json=request,
            timeout=None,
        )
        resp.raise_for_status()
