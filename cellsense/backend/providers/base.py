"""CompletionProvider abstract base — streaming transport contract.

Provider and ModelCompletor are independent axes, by deliberate design. The same
model (e.g. Codestral) can be served by Ollama, by Mistral's OpenAI-compatible
endpoint, by llama.cpp's server, etc. Conflating the two would cause a
combinatorial subclass explosion.

This module owns the streaming completion loop:

  * The HTTP request is opened with ``stream=True``.
  * Special stop words are forwarded to the model server as a best-effort
    hint (``stop`` parameter), but their correctness is enforced here.
  * Generic stop words (``\\n``, ``\\n\\n``) are *not* sent to the server —
    tokenizer fusion makes their enforcement unreliable across models — and
    are evaluated against a fixed-size rolling buffer as chunks arrive.
  * A deadline timer races the stream; if it fires first, whatever is in
    the accumulation buffer is returned as-is.

Disconnecting the HTTP connection (via cancelling the ``async with`` context)
propagates as a client disconnect to the model server, which terminates the
in-progress forward pass — freeing GPU compute immediately. This behaviour
is consistent across Ollama, vLLM, llama.cpp, and remote OpenAI-compatible
endpoints, and is relied upon — it is not just a nice-to-have.

The default ``build_request`` and ``iter_completion_chunks`` target the
OpenAI-compatible ``/v1/completions`` SSE shape because the majority of
providers (Ollama via /v1, llama.cpp, LM Studio, Mistral, Groq, Fireworks,
etc.) speak it. Subclasses override only when the wire protocol differs.
"""
from __future__ import annotations

import asyncio
import json
from abc import ABC
from typing import AsyncIterator

import httpx

from cellsense.backend.models.base import BuiltPrompt


# Rolling-buffer floor in characters. For ~5 decoded tokens,
# at the conservative ~4 chars/token estimate we need a ~20 char buffer, and we keep a
# comfortable margin so multi-character generic stop words ("\n\n", "\n\n\n")
# always fit fully inside the window even after the prior chunk fills it.
_ROLLING_BUFFER_FLOOR = 40


class CompletionProvider(ABC):
    # Hosted APIs (Anthropic, OpenAI-compatible) have no cold-load step worth
    # paying for — flipping this on for them would burn real tokens on every
    # session start. Local runtimes that page weights into GPU memory
    # (Ollama, llama.cpp) override to True so the UI can drive a one-shot
    # warmup before the first completion races a multi-second model load.
    requires_warmup: bool = False

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        max_tokens: int,
        client: httpx.AsyncClient,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.max_tokens = max_tokens
        self.client = client

    async def warmup(self) -> None:
        """Drive the provider through any cold-load path.

        Default no-op. Subclasses with ``requires_warmup = True`` override to
        issue a minimal request with no per-request deadline, so the first
        real completion doesn't race a model load.
        """
        return

    def endpoint(self) -> str:
        return f"{self.base_url}/v1/completions"

    def headers(self) -> dict[str, str]:
        h = {"Content-Type": "application/json"}
        if self.api_key:
            h["Authorization"] = f"Bearer {self.api_key}"
        return h

    def build_request(self, prompt: BuiltPrompt) -> dict:
        return {
            "model": self.model,
            "prompt": prompt.text,
            # Only special tokens are forwarded — generic boundaries like "\n"
            # are tokenizer-fused on most models and would be ignored anyway.
            "stop": prompt.special_stop_words or None,
            "max_tokens": self.max_tokens,
            "temperature": 0,
            "stream": True,
        }

    def extract_chunk_text(self, obj: dict) -> str:
        """Extract decoded text from a single streaming JSON event.

        Default targets the OpenAI ``/v1/completions`` legacy shape and the
        chat-style ``delta`` shape. Subclasses override for non-OpenAI wire
        formats (Ollama NDJSON, Anthropic typed events).
        """
        choices = obj.get("choices") or []
        if not choices:
            return ""
        choice = choices[0]
        if "text" in choice:
            return choice.get("text") or ""
        delta = choice.get("delta") or {}
        return delta.get("content") or ""

    async def iter_completion_chunks(self, request: dict) -> AsyncIterator[str]:
        """Open the stream and yield decoded text chunks.

        Default implementation: SSE-framed lines prefixed with ``data: ``,
        terminated by ``[DONE]``. Yields the decoded text of each chunk.
        """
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
                if line.startswith("data: "):
                    payload = line[6:]
                elif line.startswith("data:"):
                    payload = line[5:].lstrip()
                else:
                    # Some compat servers stream raw JSON objects without the
                    # SSE "data:" prefix. Try to parse anyway.
                    payload = line
                if payload == "[DONE]":
                    return
                try:
                    obj = json.loads(payload)
                except json.JSONDecodeError:
                    continue
                text = self.extract_chunk_text(obj)
                if text:
                    yield text

    async def stream_complete(
        self,
        prompt: BuiltPrompt,
        *,
        timeout_ms: int = 1500,
    ) -> str:
        """Run a streaming completion with stop-word and timeout termination.

        Returns the assembled completion string. Caller (handler) wraps it in
        the JSON response; the streaming itself is internal to this layer.
        """
        request = self.build_request(prompt)

        all_stop_words = prompt.special_stop_words + prompt.generic_stop_words
        longest_stop = max((len(w) for w in all_stop_words), default=1)
        rolling_max = max(_ROLLING_BUFFER_FLOOR, longest_stop * 4)

        accumulation: list[str] = []
        rolling = ""
        total_len = 0

        async def _consume() -> str:
            nonlocal rolling, total_len
            async for chunk in self.iter_completion_chunks(request):
                if not chunk:
                    continue
                accumulation.append(chunk)
                total_len += len(chunk)
                # Keep the rolling buffer constant-size so generic stop word
                # scans stay O(1) in completion length. The buffer is always
                # large enough to contain the longest stop word even when the
                # previous tail and current chunk straddle it.
                rolling = (rolling + chunk)[-rolling_max:]

                for word in all_stop_words:
                    pos = rolling.find(word)
                    if pos == -1:
                        continue
                    # Translate rolling-buffer offset into accumulation offset
                    # so we truncate at the first character of the stop word
                    # (exclusive of the stop word itself).
                    truncate_at = (total_len - len(rolling)) + pos
                    full = "".join(accumulation)
                    return full[:truncate_at]
            return "".join(accumulation)

        try:
            return await asyncio.wait_for(_consume(), timeout=timeout_ms / 1000.0)
        except (asyncio.TimeoutError, asyncio.CancelledError, httpx.TimeoutException):
            full = "".join(accumulation)
            last_nl = full.rfind("\n")
            if last_nl == -1:
                return full
            return full[: last_nl + 1]

    @classmethod
    def from_config(
        cls,
        *,
        base_url: str,
        api_key: str,
        model: str,
        max_tokens: int,
        client: httpx.AsyncClient,
        **_ignored,
    ) -> "CompletionProvider":
        """Construct a provider from a flat config dict.

        The base implementation passes the five standard fields through.
        Providers with non-standard config (e.g. AWS Bedrock) override this
        entirely, extracting their own fields from **_ignored and raising
        descriptively for any missing required fields.
        """
        return cls(
            base_url=base_url,
            api_key=api_key,
            model=model,
            max_tokens=max_tokens,
            client=client,
        )
