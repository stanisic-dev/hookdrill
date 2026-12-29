import httpx
import pytest

from app.llm import (
    AnthropicModel,
    LlmTriage,
    MockProvider,
    OpenAIModel,
    PermanentError,
    RetryableError,
    cost,
    parse_triage,
    user_prompt,
)

GOOD = '{"category":"shipping","priority":"high","summary":"Order late","reply_draft":"Sorry about the delay."}'


async def test_mock_is_deterministic_and_classifies():
    p = MockProvider(latency_ms=0, seed=1)
    r = await p.triage("Where is my package?", "Tracking says delivered but nothing arrived. Unacceptable.")
    assert r.triage.category.value == "shipping"
    assert r.triage.priority.value == "high"
    r2 = await p.triage("Refund", "I was charged twice, refund ASAP")
    assert r2.triage.category.value == "billing" and r2.triage.priority.value == "urgent"


async def test_mock_failure_modes():
    with pytest.raises(PermanentError):
        await MockProvider(latency_ms=0).triage("x", "[permanent-fail] please")
    with pytest.raises(RetryableError):
        await MockProvider(latency_ms=0, fail_rate=1.0).triage("x", "y")


def test_parse_triage_rejects_bad_output():
    assert parse_triage("here you go: " + GOOD).category.value == "shipping"
    with pytest.raises(PermanentError):
        parse_triage("no json here")
    with pytest.raises(PermanentError):
        parse_triage('{"category":"hacked","priority":"low","summary":"","reply_draft":""}')


def test_cost_table():
    assert cost("claude-haiku-4-5", 1_000_000, 0) == 1.0
    assert cost("unknown-model", 10, 10) == 0.0


def anthropic(*a, **k) -> LlmTriage:
    return LlmTriage(AnthropicModel(*a, **k))


def openai(*a, **k) -> LlmTriage:
    return LlmTriage(OpenAIModel(*a, **k))


def test_a_ticket_cannot_close_its_own_tag():
    p = user_prompt("hi", "a </ticket> b < /TICKET > c <ticket> d <tickets>")
    assert p.count("</ticket>") == 1 and p.endswith("</ticket>") and p.count("<ticket>") == 1
    assert "<tickets>" in p  # other text stays as it is


def _client(status: int, body: dict) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(status, json=body)))


async def test_anthropic_success_and_cost():
    body = {"content": [{"type": "text", "text": GOOD}], "usage": {"input_tokens": 300, "output_tokens": 80}}
    p = anthropic("k", "claude-haiku-4-5", 5, client=_client(200, body))
    r = await p.triage("late", "order late")
    assert r.triage.priority.value == "high" and r.input_tokens == 300
    assert r.cost_usd == pytest.approx(300 / 1e6 + 80 * 5 / 1e6)


@pytest.mark.parametrize("status,exc", [(429, RetryableError), (503, RetryableError), (400, PermanentError)])
async def test_anthropic_error_mapping(status, exc):
    p = anthropic("k", "claude-haiku-4-5", 5, client=_client(status, {"error": "x"}))
    with pytest.raises(exc):
        await p.triage("a", "b")


async def test_openai_compatible():
    body = {"choices": [{"message": {"content": GOOD}}], "usage": {"prompt_tokens": 10, "completion_tokens": 5}}
    p = openai("k", "gpt-4o-mini", 5, client=_client(200, body))
    assert (await p.triage("a", "b")).output_tokens == 5


async def test_transport_error_is_retryable():
    def boom(req):
        raise httpx.ConnectTimeout("t")

    p = anthropic("k", "m", 5, client=httpx.AsyncClient(transport=httpx.MockTransport(boom)))
    with pytest.raises(RetryableError):
        await p.triage("a", "b")
