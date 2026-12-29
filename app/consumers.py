"""What can be at the other end of a delivery. The worker only sees one question: "handle this" -> Outcome.

- HttpConsumer:   POST to the user's application (the normal case).
- TriageConsumer: the built-in example of an application behind the gateway: an LLM reads a support ticket.
"""

from __future__ import annotations

import asyncio
import functools
import time
from dataclasses import dataclass
from typing import Any, Protocol

from pydantic import ValidationError

from . import metrics, signatures
from .crypto import SecretBox
from .egress import BlockedDestination, NoConnection, Sender
from .llm import PermanentError, Provider
from .models import TicketEvent


@dataclass(frozen=True)
class Outcome:
    ok: bool
    error: str | None = None
    retry: bool = True  # only read when ok is False
    retry_after_s: float | None = None
    status_code: int | None = None
    response_body: str | None = None
    result: dict[str, Any] | None = None


class Consumer(Protocol):
    async def handle(self, job: dict[str, Any]) -> Outcome: ...


# Original headers that are passed on, so code that already verifies GitHub/Stripe/Shopify keeps working.
FORWARD_PREFIXES = ("x-github-", "x-hub-", "x-shopify-", "stripe-")
FORWARD_EXACT = ("content-type", "user-agent", "x-timestamp", "x-signature")


def forwardable(headers: dict[str, str]) -> dict[str, str]:
    """Applied when a webhook arrives: everything else (cookies, authorization, proxy headers) is never stored."""
    return {
        k: v
        for k, v in headers.items()
        if (k in FORWARD_EXACT or k.startswith(FORWARD_PREFIXES)) and len(v) <= 4096 and "\x00" not in v
    }


class HttpConsumer:
    def __init__(self, sender: Sender, box: SecretBox) -> None:
        self.sender = sender
        self.secret = functools.lru_cache(maxsize=1000)(
            box.decrypt
        )  # decrypting for every request costs more CPU than signing

    async def handle(self, job: dict[str, Any]) -> Outcome:
        body = bytes(job["body"])
        # The same event always has the same webhook-id, also in retries and replays: that is the
        # receiver's idempotency key. The timestamp and signature are new for every try.
        msg_id, now = f"evt_{job['event_id'].hex}", int(time.time())
        headers = {
            **job["headers"],
            "webhook-id": msg_id,
            "webhook-timestamp": str(now),
            "webhook-signature": signatures.sign_standard(self.secret(job["secret"]), msg_id, now, body),
            "hookdrill-source": job["source"],
            "hookdrill-delivery-id": str(job["id"]),
            "hookdrill-attempt": str(job["attempts"]),
            "hookdrill-round": str(job["round"]),
        }
        try:
            res = await self.sender.post(job["url"], headers, body, float(job["timeout_s"]))
        except BlockedDestination as e:
            return Outcome(False, f"blocked: {e}", retry=False)
        except TimeoutError:
            # We do not know whether the receiver processed it. At-least-once means: send it again.
            return Outcome(False, f"no answer within {job['timeout_s']:g} s; the receiver may have processed it")
        except NoConnection as e:
            return Outcome(False, f"no connection: {e}")
        if 200 <= res.status < 300:
            return Outcome(True, status_code=res.status, response_body=res.body)
        # 410 Gone means "stop sending". Everything else is retried, 4xx too: a wrong path or an expired
        # token is usually fixed by a deploy, and losing events because of it would be worse than waiting.
        return Outcome(
            False,
            f"HTTP {res.status}",
            retry=res.status != 410,
            retry_after_s=res.retry_after_s,
            status_code=res.status,
            response_body=res.body,
        )


class TriageConsumer:
    def __init__(self, provider: Provider) -> None:
        self.provider = provider

    async def handle(self, job: dict[str, Any]) -> Outcome:
        try:
            ticket = TicketEvent.model_validate_json(bytes(job["body"])).data
        except ValidationError as e:
            return Outcome(False, f"not a support ticket: {e.error_count()} invalid fields", retry=False)
        try:
            async with asyncio.timeout(float(job["timeout_s"])):
                res = await self.provider.triage(ticket.subject, ticket.body)
        except PermanentError as e:
            return Outcome(False, f"PermanentError: {e}", retry=False)
        m = res.model
        metrics.llm_tokens.labels("in", m).inc(res.input_tokens)
        metrics.llm_tokens.labels("out", m).inc(res.output_tokens)
        metrics.llm_cost.labels(m).inc(res.cost_usd)
        metrics.llm_seconds.labels(m).observe(res.latency_ms / 1000)
        return Outcome(True, result=res.model_dump(mode="json"))
