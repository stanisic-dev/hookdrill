"""Wire formats. Incoming ticket text is untrusted user content; nothing in it is ever executed or followed."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, Field


class TicketData(BaseModel):
    subject: str = Field(default="", max_length=500)
    body: str = Field(max_length=20_000)
    customer_email: str | None = Field(default=None, max_length=320)
    channel: str | None = Field(default=None, max_length=50)


class WebhookEvent(BaseModel):
    id: str = Field(min_length=1, max_length=200, description="Sender's event id; used as the idempotency key")
    type: str = Field(default="ticket.created", max_length=100)
    created_at: datetime | None = None
    data: TicketData


class Category(StrEnum):
    billing = "billing"
    shipping = "shipping"
    returns = "returns"
    technical = "technical"
    account = "account"
    other = "other"


class Priority(StrEnum):
    low = "low"
    normal = "normal"
    high = "high"
    urgent = "urgent"


class Sentiment(StrEnum):
    negative = "negative"
    neutral = "neutral"
    positive = "positive"


class Triage(BaseModel):
    """What the model must return. Anything that does not validate is treated as a permanent failure."""

    category: Category
    priority: Priority
    sentiment: Sentiment
    summary: str = Field(max_length=400)
    reply_draft: str = Field(max_length=2_000)


class TriageResult(BaseModel):
    triage: Triage
    provider: str
    model: str
    input_tokens: int
    output_tokens: int
    cost_usd: float
    latency_ms: float
