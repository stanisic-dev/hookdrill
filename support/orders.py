"""The orders of the invented shop. A real one would ask the shop's own system."""

from __future__ import annotations

import json
from typing import Any

from .kb import HERE


def get_order(number: str, email: str | None) -> dict[str, Any] | None:
    """Only an order of this customer. `email` comes from the signed webhook, never from the model or the text of the
    ticket: whoever writes "I am victim@example.com" is still not that person. An order of somebody else and an order
    that does not exist give the same answer, so nobody can find out which numbers exist."""
    for o in json.loads((HERE / "orders.json").read_text()):
        if email and o["number"] == number.strip().upper() and o["email"] == email.strip().lower():
            return {k: v for k, v in o.items() if k != "email"}
    return None
