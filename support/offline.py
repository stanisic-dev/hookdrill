"""Stands in for a language model when there is no API key: looks up the order and the articles, then quotes the best
article. Not clever, but every other part of the agent runs exactly as with a real model."""

from __future__ import annotations

import json
import re

from app.llm import Reply


class OfflineModel:
    name = model = "offline"

    async def complete(self, system: str, user: str) -> Reply:
        ticket = user.split("</ticket>")[0]
        order = re.search(r"\bNP-\d+\b", ticket)
        articles = re.search(r"<result>\nid: (\S+)\n(.+)\n(.+)", user)
        if order and '"get_order"' not in user:
            step: dict[str, object] = {"tool": "get_order", "number": order.group()}
        elif '"search_articles"' not in user:
            step = {"tool": "search_articles", "query": ticket.removeprefix("<ticket>\nSubject: ")[:250]}
        elif articles and "refused" not in user:
            text = f"Thank you for your message. {articles[3]}\n\nKind regards, Northpeak"
            step = {"tool": "reply", "text": text, "sources": [articles[1]]}
        else:
            step = {"tool": "escalate", "reason": "The offline model found nothing that helps."}
        return Reply(json.dumps(step), self.model, len(user) // 4, 60, 0.0, 0.0)
