"""Does the bus keep what it has confirmed? Writes with acks=all, kills Redpanda (SIGKILL), counts what is missing.

    python3 drills/bus_crash.py default     Redpanda's development mode: confirms events that are only in memory
    python3 drills/bus_crash.py durable     the settings of our docker-compose.yml

Needs Docker and `make dev`. Losses with "default" are a matter of luck: some rounds lose nothing."""

import asyncio
import contextlib
import logging
import subprocess
import sys
import time

from aiokafka import AIOKafkaConsumer, AIOKafkaProducer
from aiokafka.admin import AIOKafkaAdminClient, NewTopic

NAME, BUS = "hookdrill-bus-crash", "127.0.0.1:39194"
DURABLE = ["--unsafe-bypass-fsync=false", "--set", "redpanda.write_caching_default=false"]


def docker(*args: str) -> None:
    subprocess.run(["docker", *args], capture_output=True, check=False)  # noqa: S603, S607


async def topic(name: str | None = None) -> None:
    """Waits until the bus answers, and creates a topic."""
    for _ in range(60):
        with contextlib.suppress(Exception):
            admin = AIOKafkaAdminClient(bootstrap_servers=BUS)
            await admin.start()
            if name:
                await admin.create_topics([NewTopic(name, 1, 1)])
            await admin.close()
            return
        await asyncio.sleep(1)
    raise SystemExit("the bus does not answer")


async def one_round(name: str) -> tuple[int, int]:
    await topic(name)
    producer = AIOKafkaProducer(bootstrap_servers=BUS, acks="all", enable_idempotence=True, linger_ms=1)
    await producer.start()
    confirmed: set[bytes] = set()

    async def write(who: int) -> None:
        with contextlib.suppress(Exception):  # the first error is the crash
            for i in range(10**9):
                value = f"{who}-{i}".encode()
                await asyncio.wait_for(producer.send_and_wait(name, value), 3)
                confirmed.add(value)

    writers = [asyncio.create_task(write(w)) for w in range(20)]
    await asyncio.sleep(2)
    await asyncio.to_thread(docker, "kill", "-s", "KILL", NAME)
    await asyncio.sleep(0.5)
    for w in writers:
        w.cancel()
    with contextlib.suppress(Exception):
        await asyncio.wait_for(producer.stop(), 3)
    docker("start", NAME)
    await topic()
    await asyncio.sleep(2)
    consumer = AIOKafkaConsumer(name, bootstrap_servers=BUS, auto_offset_reset="earliest")
    await consumer.start()
    found: set[bytes] = set()
    while got := await consumer.getmany(timeout_ms=3000):
        found |= {m.value for part in got.values() for m in part}
    await consumer.stop()
    return len(confirmed), len(confirmed - found)


async def main() -> None:
    logging.disable()
    mode, rounds = sys.argv[1], int(sys.argv[2]) if len(sys.argv) > 2 else 4
    more = {"default": [], "durable": DURABLE}[mode]
    # fmt: off
    docker("run", "-d", "--name", NAME, "-p", f"{BUS}:9092", "redpandadata/redpanda:v26.2.2", "redpanda", "start",
           "--mode=dev-container", "--smp=1", "--memory=512M", *more,
           "--kafka-addr=PLAINTEXT://0.0.0.0:9092", f"--advertise-kafka-addr=PLAINTEXT://{BUS}")
    # fmt: on
    total = lost = 0
    try:
        for n in range(rounds):
            a, b = await one_round(f"t{int(time.time())}-{n}")
            print(f"{mode} round {n + 1}: {a} confirmed, {b} missing after the crash", flush=True)
            total, lost = total + a, lost + b
    finally:
        docker("rm", "-f", NAME)
    print(f"{mode}: {total} confirmed, {lost} lost")


if __name__ == "__main__":
    asyncio.run(main())
