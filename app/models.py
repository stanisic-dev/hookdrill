"""Data formats of the triage example. Ticket text is untrusted user content; nothing in it is ever followed."""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, Field


class TicketData(BaseModel):
    subject: str = Field(default="", max_length=500)
    body: str = Field(max_length=20_000)
    customer_email: str | None = Field(default=None, max_length=320)
    channel: str | None = Field(default=None, max_length=50)


class TicketEvent(BaseModel):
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
