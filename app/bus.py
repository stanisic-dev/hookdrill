"""What the event bus carries, and the few things its writer (relay.py) and its readers (bus_consumers.py) share.

One topic, one kind of event: a delivery is finished, 'delivered' or 'dead'. The body of the webhook is not in it:
it can be large and private, and whoever needs it asks the API with the delivery id."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from aiokafka.admin import AIOKafkaAdminClient, NewTopic
from aiokafka.errors import TopicAlreadyExistsError, for_code
from pydantic import BaseModel

from . import metrics
from .config import Settings
from .db import Pool
from .signatures import storable
from .telemetry import log


class Finished(BaseModel):
    """Version 1. A new field needs a default, because old events stay in the topic for days. A field that changes its
    meaning needs a new version. Unknown fields are ignored, so consumers can be older than the relay."""

    v: Literal[1]
    id: UUID
    delivery_id: UUID
    source: str
    destination: str
    webhook_id: str
    webhook_type: str
    conversation: str
    status: Literal["delivered", "dead"]
    round: int
    attempts: int
    last_status: int | None = None
    error: str | None = None
    received_at: datetime
    finished_at: datetime


def conversation(body: bytes, fallback: str) -> str:
    """The key on the bus. Events with the same key are read in the order in which they were written. Webhooks that
    belong together say so with "conversation_id" (top level or in "data"); any other webhook stands alone."""
    try:
        data: Any = json.loads(body)
    except (ValueError, RecursionError):
        return fallback
    for part in (data, data.get("data")) if isinstance(data, dict) else ():
        if isinstance(part, dict) and isinstance(found := part.get("conversation_id"), str | int):
            return storable(str(found))[:200] or fallback
    return fallback


async def ensure_topic(s: Settings) -> None:
    """The number of partitions is the largest number of consumers in one group that can work at the same time. Adding
    some later moves keys to other partitions, so there are more than needed today."""
    admin = AIOKafkaAdminClient(bootstrap_servers=s.bus_brokers)
    await admin.start()
    try:
        topic = NewTopic(
            s.bus_topic,
            num_partitions=s.bus_partitions,
            replication_factor=s.bus_replicas,
            topic_configs={"retention.ms": str(s.bus_retention_days * 86_400_000)},
        )
        answer: Any = await admin.create_topics([topic])
        for name, code, *_ in answer.topic_errors:
            error = for_code(code)
            if code and error is not TopicAlreadyExistsError:
                raise error(name)
            if not code:
                log.info("bus.topic_created", topic=name, partitions=s.bus_partitions)
    except TopicAlreadyExistsError:
        pass
    finally:
        await admin.close()


async def measure_outbox(pool: Pool) -> tuple[int, float]:
    """Relay and API both do this: when the relay is gone, somebody still has to notice."""
    async with pool.connection() as c:
        cur = await c.execute(
            "SELECT count(*) AS n, COALESCE(EXTRACT(EPOCH FROM now() - min(created_at)), 0)::float AS age FROM outbox"
        )
        row = await cur.fetchone()
    n, age = (int(row["n"]), float(row["age"])) if row else (0, 0.0)
    metrics.outbox_waiting.set(n)
    metrics.outbox_age.set(age)
    return n, age
