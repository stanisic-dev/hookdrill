"""Language models behind one small interface, so that everything runs (and is tested) without an API key.

- `Model`: system prompt and text in, text out. AnthropicModel and OpenAIModel call the real HTTP APIs. 429, 5xx and
  timeouts are worth a retry; any other 4xx and an answer that does not fit the schema are not.
- `Provider`: what the triage step needs. LlmTriage asks a Model, MockProvider follows simple keyword rules. The same
  rules are the baseline in evals/: a model has to be clearly better than them to be worth its price.
"""

from __future__ import annotations

import asyncio
import json
import random
import re
import time
from dataclasses import dataclass
from importlib import resources
from typing import Any, Protocol

import httpx
from pydantic import BaseModel, ValidationError

from .models import Triage, TriageResult

# USD per million tokens (input, output), list prices. Kept in one table so cost per event is visible in metrics.
PRICES: dict[str, tuple[float, float]] = {
    "mock": (0.0, 0.0),
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-haiku-4-5": (1.0, 5.0),
    "claude-sonnet-5-6": (2.0, 10.0),
    "gpt-4o-mini": (0.15, 0.60),
}

# The prompt is a file: a change to it is a change of behavior and shows up as such in a diff and in the evals.
SYSTEM_PROMPT = resources.files("app").joinpath("prompts/triage.txt").read_text().strip()
# Newer models think before they answer, and that counts. The longest of 220 recorded answers had 931 tokens; with a
# limit of 600 every ninth would have been cut off in the middle and refused by the schema.
MAX_OUTPUT_TOKENS = 2000


class RetryableError(Exception):
    """Transient: rate limit, timeout, 5xx. The worker schedules a retry with backoff."""


class PermanentError(Exception):
    """Will not get better by retrying: bad request, invalid model output. Goes to the DLQ."""


@dataclass(frozen=True)
class Reply:
    text: str
    model: str
    input_tokens: int
    output_tokens: int
    cost_usd: float
    latency_ms: float


class Model(Protocol):
    name: str
    model: str

    async def complete(self, system: str, user: str) -> Reply: ...


class Provider(Protocol):
    name: str
    model: str

    async def triage(self, subject: str, body: str) -> TriageResult: ...


def cost(model: str, tin: int, tout: int) -> float:
    pin, pout = PRICES.get(model, (0.0, 0.0))
    return round(tin * pin / 1e6 + tout * pout / 1e6, 8)


# ------------------------------------------------------------------ prompt in, checked object out


def parse_json[T: BaseModel](text: str, schema: type[T]) -> T:
    """The model's answer is untrusted input like any other: it is used only after it fits the schema."""
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise PermanentError("model output has no JSON object")
    try:
        return schema.model_validate(json.loads(m.group(0)))
    except (json.JSONDecodeError, ValidationError) as e:
        raise PermanentError(f"model output failed validation: {type(e).__name__}") from e


def parse_triage(text: str) -> Triage:
    return parse_json(text, Triage)


def quote(text: str, tag: str) -> str:
    """Puts untrusted text between tags. It cannot close the tag itself: its own copies of the tag are defused."""
    safe = re.sub(rf"<(\s*/?\s*{tag})\b", r"&lt;\1", text, flags=re.I)
    return f"<{tag}>\n{safe}\n</{tag}>"


def user_prompt(subject: str, body: str) -> str:
    return quote(f"Subject: {subject}\n\n{body}", "ticket")


class LlmTriage:
    def __init__(self, model: Model, system: str = SYSTEM_PROMPT) -> None:
        self.llm, self.system = model, system
        self.name, self.model = model.name, model.model

    async def triage(self, subject: str, body: str) -> TriageResult:
        """Models are random: about one answer in fifty does not fit the schema, and the same question asked again
        usually works. So it is asked twice, and only then given up. Both answers are paid for and counted."""
        user = user_prompt(subject, body)
        replies = [await self.llm.complete(self.system, user)]
        try:
            triage = parse_triage(replies[0].text)
        except PermanentError:
            replies.append(await self.llm.complete(self.system, user))
            triage = parse_triage(replies[1].text)
        return TriageResult(
            triage=triage,
            provider=self.name,
            model=self.model,
            input_tokens=sum(r.input_tokens for r in replies),
            output_tokens=sum(r.output_tokens for r in replies),
            cost_usd=sum(r.cost_usd for r in replies),
            latency_ms=sum(r.latency_ms for r in replies),
        )


# ------------------------------------------------------------------ keyword rules: mock and baseline
_RULES = [
    ("billing", r"\b(charge[sd]?|refund|invoice|billing|payment|card|paid)\b"),
    ("shipping", r"\b(shipping|delivery|deliver(ed)?|tracking|courier|package|arrive[sd]?)\b"),
    ("returns", r"\b(return|exchange|wrong size|damaged|broken)\b"),
    ("account", r"\b(password|login|log in|account|2fa|email change)\b"),
    ("technical", r"\b(error|bug|crash|app|website|checkout fails?|500)\b"),
]


def keyword_rules(subject: str, body: str) -> Triage:
    low = f"{subject}\n{body}".lower()
    urgent = re.search(r"\b(urgent|asap|immediately|lawyer|chargeback|fraud)\b", low)
    negative = re.search(r"\b(angry|terrible|worst|unacceptable|still|again|never)\b", low)
    return Triage.model_validate(
        {
            "category": next((c for c, rx in _RULES if re.search(rx, low)), "other"),
            "priority": "urgent" if urgent else ("high" if negative else "normal"),
            "summary": (subject or body)[:200],
            "reply_draft": "Thanks for reaching out — we're looking into this and will get back to you shortly.",
        }
    )


class MockProvider:
    """No model at all: the rules above, plus latency and failures on request."""

    name = "mock"
    model = "mock"

    def __init__(self, latency_ms: int = 40, fail_rate: float = 0.0, seed: int | None = None) -> None:
        self.latency_ms = latency_ms
        self.fail_rate = fail_rate
        self.rng = random.Random(seed)

    async def triage(self, subject: str, body: str) -> TriageResult:
        t0 = time.perf_counter()
        if "[permanent-fail]" in f"{subject}\n{body}".lower():
            raise PermanentError("mock: permanent failure requested by payload")
        if self.latency_ms:
            await asyncio.sleep(self.latency_ms / 1000 * self.rng.uniform(0.5, 1.5))
        if self.fail_rate and self.rng.random() < self.fail_rate:
            raise RetryableError("mock: simulated 429")
        return TriageResult(
            triage=keyword_rules(subject, body),
            provider=self.name,
            model=self.model,
            input_tokens=(len(subject) + len(body)) // 4 + 120,
            output_tokens=90,
            cost_usd=0.0,
            latency_ms=(time.perf_counter() - t0) * 1000,
        )


# ------------------------------------------------------------------ real models
def _classify_http(e: Exception) -> Exception:
    if isinstance(e, httpx.HTTPStatusError):
        code = e.response.status_code
        if code == 429 or code >= 500:
            return RetryableError(f"provider HTTP {code}")
        return PermanentError(f"provider HTTP {code}")
    if isinstance(e, httpx.TransportError):
        return RetryableError(f"provider transport: {type(e).__name__}")
    return e


async def _post(client: httpx.AsyncClient, url: str, headers: dict[str, str], payload: dict[str, Any]) -> Any:
    try:
        r = await client.post(url, headers=headers, json=payload)
        r.raise_for_status()
    except Exception as e:  # noqa: BLE001 - mapped to retryable or permanent
        raise _classify_http(e) from e
    try:
        return r.json()
    except ValueError as e:  # a proxy or gateway answered 200 with a non-JSON body
        raise RetryableError("provider returned a non-JSON body") from e


class AnthropicModel:
    name = "anthropic"

    def __init__(
        self, api_key: str, model: str, timeout_s: float, base_url: str = "", client: httpx.AsyncClient | None = None
    ) -> None:
        self.model = model
        self.url = (base_url or "https://api.anthropic.com") + "/v1/messages"
        self.headers = {"x-api-key": api_key, "anthropic-version": "2023-06-01", "content-type": "application/json"}
        self.client = client or httpx.AsyncClient(timeout=timeout_s)

    async def complete(self, system: str, user: str) -> Reply:
        t0 = time.perf_counter()
        payload = {
            "model": self.model,
            "max_tokens": MAX_OUTPUT_TOKENS,
            "system": system,
            "messages": [{"role": "user", "content": user}],
        }
        data = await _post(self.client, self.url, self.headers, payload)
        text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
        usage = data.get("usage", {})
        tin, tout = int(usage.get("input_tokens", 0)), int(usage.get("output_tokens", 0))
        return Reply(text, self.model, tin, tout, cost(self.model, tin, tout), (time.perf_counter() - t0) * 1000)


class OpenAIModel:
    """Any OpenAI-compatible /chat/completions endpoint."""

    name = "openai"

    def __init__(
        self, api_key: str, model: str, timeout_s: float, base_url: str = "", client: httpx.AsyncClient | None = None
    ) -> None:
        self.model = model
        self.url = (base_url or "https://api.openai.com/v1") + "/chat/completions"
        self.headers = {"authorization": f"Bearer {api_key}", "content-type": "application/json"}
        self.client = client or httpx.AsyncClient(timeout=timeout_s)

    async def complete(self, system: str, user: str) -> Reply:
        t0 = time.perf_counter()
        payload = {
            "model": self.model,
            "response_format": {"type": "json_object"},
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        }
        data = await _post(self.client, self.url, self.headers, payload)
        text = data["choices"][0]["message"]["content"] or ""
        usage = data.get("usage", {})
        tin, tout = int(usage.get("prompt_tokens", 0)), int(usage.get("completion_tokens", 0))
        return Reply(text, self.model, tin, tout, cost(self.model, tin, tout), (time.perf_counter() - t0) * 1000)


def make_model(kind: str, *, api_key: str, model: str, timeout_s: float, base_url: str = "") -> Model:
    if not api_key:
        raise RuntimeError(f"HOOKDRILL_LLM_API_KEY is required for provider {kind!r}")
    if kind == "anthropic":
        return AnthropicModel(api_key, model, timeout_s, base_url)
    if kind == "openai":
        return OpenAIModel(api_key, model, timeout_s, base_url)
    raise RuntimeError(f"unknown provider {kind!r}")


def make_provider(
    kind: str, *, api_key: str, model: str, timeout_s: float, base_url: str, mock_latency_ms: int, mock_fail_rate: float
) -> Provider:
    if kind == "mock":
        return MockProvider(latency_ms=mock_latency_ms, fail_rate=mock_fail_rate)
    return LlmTriage(make_model(kind, api_key=api_key, model=model, timeout_s=timeout_s, base_url=base_url))
