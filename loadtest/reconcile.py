"""Compares the ids on all three sides: promised to the sender (202), stored in Postgres, done by the receiver.
Exit code 1 when they differ. Totals would not be enough: one lost and one doubled webhook give the right total."""

import json
import pathlib
import sys

out = pathlib.Path(sys.argv[1])
lines = [
    line.strip()
    for f in out.glob("*-ids.log")
    if f.name.split("-")[0] not in ("postgres", "receiver")
    for line in f.open()
]
promised = [line for line in lines if line and not line.startswith("?")]
unknown = {line[1:] for line in lines if line.startswith("?")}
rows = [line.split() for line in (out / "postgres-ids.log").open()]
stored = {external: event for external, event, _ in rows}
delivered = {event for _, event, status in rows if status == "delivered"}
effects = json.loads((out / "receiver-ids.log").read_text())["effects"]
done = {k.removeprefix("evt_") for k in effects}

result = {
    "promised": len(promised),
    "stored": len(stored),
    "delivered": len(delivered),
    "done_by_receiver": len(done),
    "repeated_at_receiver": json.loads((out / "final-receiver.json").read_text())["repeated"],
    # All of these must be 0.
    "promised_twice": len(promised) - len(set(promised)),
    "promised_but_not_stored": len(set(promised) - set(stored)),
    "stored_but_refused": len(set(stored) - set(promised) - unknown),
    "stored_twice": len(rows) - len(stored),
    "stored_but_not_delivered": len(set(stored.values()) - delivered),
    "delivered_but_not_done": len(delivered - done),
    "done_but_not_delivered": len(done - delivered),
    "done_twice": sum(n > 1 for n in effects.values()),
}
result["ok"] = bool(promised) and not any(list(result.values())[5:])
print(json.dumps(result, indent=1))
sys.exit(0 if result["ok"] else 1)
