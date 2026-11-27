"""Minimal Ollama client using only the Python standard library."""

import json
import urllib.error
import urllib.request
from typing import Any

from autoreel.config import Settings, get_settings


class LLMError(Exception):
    """Ollama is not reachable or returned something unusable."""


def model_matches(wanted: str, available: str) -> bool:
    """'nomic-embed-text' matches 'nomic-embed-text:latest'."""
    return available == wanted or available == f"{wanted}:latest"


class OllamaClient:
    def __init__(self, settings: Settings | None = None) -> None:
        s = settings or get_settings()
        self.url = s.ollama_url.rstrip("/")
        self.model = s.ollama_model
        self.timeout = s.llm_timeout_seconds

    def _request(self, path: str, payload: dict | None = None, timeout: float | None = None):
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        request = urllib.request.Request(
            self.url + path,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST" if data is not None else "GET",
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout or self.timeout) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")[:300]
            raise LLMError(f"Ollama error {exc.code}: {body}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise LLMError(f"Cannot reach Ollama at {self.url}: {exc}") from exc
        except json.JSONDecodeError as exc:
            raise LLMError("Ollama returned invalid JSON") from exc

    def list_models(self) -> list[str]:
        data = self._request("/api/tags", timeout=5)
        return [m.get("name", "") for m in data.get("models", [])]

    def has_model(self, name: str) -> bool:
        try:
            return any(model_matches(name, m) for m in self.list_models())
        except LLMError:
            return False

    def chat_json(self, system: str, user: str, schema: dict[str, Any]) -> dict[str, Any]:
        """Ask the model for JSON that follows `schema`."""
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "format": schema,  # Ollama structured output
            "stream": False,
            "think": False,  # skip long hidden reasoning: much faster on CPU
            "options": {"temperature": 0.2, "num_ctx": 4096},
        }
        try:
            data = self._request("/api/chat", payload)
        except LLMError as exc:
            if "think" not in str(exc).lower():
                raise
            payload.pop("think")  # older Ollama or model without thinking support
            data = self._request("/api/chat", payload)

        content = (data.get("message") or {}).get("content", "").strip()
        if content.startswith("```"):
            content = content.strip("`").removeprefix("json").strip()
        try:
            result = json.loads(content)
        except json.JSONDecodeError as exc:
            raise LLMError(f"Model did not return JSON: {content[:200]}") from exc
        if not isinstance(result, dict):
            raise LLMError("Model returned JSON that is not an object")
        return result

    def embed(self, texts: list[str], model: str) -> list[list[float]]:
        data = self._request("/api/embed", {"model": model, "input": texts})
        embeddings = data.get("embeddings")
        if not embeddings or len(embeddings) != len(texts):
            raise LLMError("Ollama returned the wrong number of embeddings")
        return embeddings
