"""One small client for every model Leadline can use.

Gemini, OpenAI, Ollama and llama.cpp all speak the OpenAI chat-completions
protocol, so a single HTTP client covers cloud and fully offline runs.
Every call records tokens, latency and cost, which the README and the
judges' "disclose cost and speed per run" requirement rely on.

Configure with environment variables:
    LEADLINE_PROVIDER   gemini | openai | ollama | llamacpp   (default: ollama)
    LEADLINE_MODEL      model name, e.g. gemini-3.5-flash-lite, gpt-4.1-mini, qwen2.5:7b
    GEMINI_API_KEY / OPENAI_API_KEY   for cloud providers
    LEADLINE_BASE_URL   override the endpoint (e.g. a llama.cpp server on another port)
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Protocol


@dataclass(frozen=True)
class Provider:
    name: str
    base_url: str
    default_model: str
    api_key_env: str | None
    local: bool
    # USD per million tokens (input, output). Local models cost nothing to call.
    # Cloud prices change; check the provider's pricing page and override with
    # LEADLINE_PRICE_IN / LEADLINE_PRICE_OUT.
    price_in: float = 0.0
    price_out: float = 0.0


PROVIDERS: dict[str, Provider] = {
    "gemini": Provider("gemini", "https://generativelanguage.googleapis.com/v1beta/openai",
                       "gemini-3.5-flash-lite", "GEMINI_API_KEY", local=False),
    "openai": Provider("openai", "https://api.openai.com/v1", "gpt-4.1-mini", "OPENAI_API_KEY", local=False),
    "ollama": Provider("ollama", "http://localhost:11434/v1", "qwen2.5:7b", None, local=True),
    "llamacpp": Provider("llamacpp", "http://localhost:8080/v1", "local", None, local=True),
}


# Known list prices, USD per million tokens (input, output), used when no price is set.
# gemini-3.5-flash-lite: Google Gemini API standard tier, checked 2026-12-06.
MODEL_PRICES: dict[str, tuple[float, float]] = {
    "gemini-3.5-flash-lite": (0.30, 2.50),
}


@dataclass
class Usage:
    model: str
    provider: str
    local: bool
    input_tokens: int = 0
    output_tokens: int = 0
    latency_s: float = 0.0
    cost_usd: float | None = 0.0  # None = cloud call with unknown price
    calls: int = 0

    def add(self, other: "Usage") -> None:
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens
        self.latency_s += other.latency_s
        self.calls += other.calls
        if self.cost_usd is None or other.cost_usd is None:
            self.cost_usd = None
        else:
            self.cost_usd += other.cost_usd


class LLM(Protocol):
    """Anything that can answer a prompt with a JSON object."""

    def complete_json(self, system: str, user: str) -> tuple[dict, Usage]: ...


class LLMError(RuntimeError):
    pass


@dataclass
class OpenAICompatibleLLM:
    provider: Provider
    model: str
    api_key: str | None = None
    base_url: str | None = None
    temperature: float = 0.0
    timeout_s: int = 180
    price_in: float | None = None
    price_out: float | None = None
    _session_usage: list[Usage] = field(default_factory=list, repr=False)

    def complete_json(self, system: str, user: str) -> tuple[dict, Usage]:
        url = (self.base_url or self.provider.base_url).rstrip("/") + "/chat/completions"
        body = {
            "model": self.model,
            "temperature": self.temperature,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "response_format": {"type": "json_object"},
        }
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        started = time.perf_counter()
        req = urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                payload = json.loads(resp.read())
        except urllib.error.HTTPError as err:
            raise LLMError(f"{self.provider.name} returned HTTP {err.code}: {err.read()[:500]!r}") from err
        except urllib.error.URLError as err:
            hint = " Is the local model server running?" if self.provider.local else ""
            raise LLMError(f"cannot reach {url}: {err.reason}.{hint}") from err
        latency = time.perf_counter() - started

        content = payload["choices"][0]["message"]["content"] or ""
        tokens = payload.get("usage") or {}
        usage = Usage(
            model=self.model, provider=self.provider.name, local=self.provider.local,
            input_tokens=int(tokens.get("prompt_tokens", 0)),
            output_tokens=int(tokens.get("completion_tokens", 0)),
            latency_s=latency, calls=1,
        )
        usage.cost_usd = self._cost(usage)
        return parse_json_object(content), usage

    def _cost(self, u: Usage) -> float | None:
        if self.provider.local:
            return 0.0
        p_in = self.price_in if self.price_in is not None else self.provider.price_in
        p_out = self.price_out if self.price_out is not None else self.provider.price_out
        if not (p_in or p_out) and self.model in MODEL_PRICES:
            p_in, p_out = MODEL_PRICES[self.model]
        if not (p_in or p_out):
            return None
        return (u.input_tokens * p_in + u.output_tokens * p_out) / 1_000_000


def parse_json_object(text: str) -> dict:
    """Parse a JSON object, tolerating ```json fences some local models add."""
    text = text.strip()
    fenced = re.match(r"^```(?:json)?\s*(.*?)\s*```$", text, re.S)
    if fenced:
        text = fenced.group(1)
    try:
        obj = json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start == -1 or end <= start:
            raise LLMError(f"model did not return JSON: {text[:200]!r}") from None
        obj = json.loads(text[start:end + 1])
    if not isinstance(obj, dict):
        raise LLMError("model returned JSON that is not an object")
    return obj


def from_env() -> OpenAICompatibleLLM:
    name = os.environ.get("LEADLINE_PROVIDER", "ollama").lower()
    if name not in PROVIDERS:
        raise LLMError(f"unknown LEADLINE_PROVIDER {name!r}; choose one of {', '.join(PROVIDERS)}")
    provider = PROVIDERS[name]
    api_key = os.environ.get(provider.api_key_env) if provider.api_key_env else None
    if provider.api_key_env and not api_key:
        raise LLMError(f"set {provider.api_key_env} to use {name}")

    def price(var: str) -> float | None:
        return float(os.environ[var]) if os.environ.get(var) else None

    return OpenAICompatibleLLM(
        provider=provider,
        model=os.environ.get("LEADLINE_MODEL", provider.default_model),
        api_key=api_key,
        base_url=os.environ.get("LEADLINE_BASE_URL"),
        price_in=price("LEADLINE_PRICE_IN"),
        price_out=price("LEADLINE_PRICE_OUT"),
    )
