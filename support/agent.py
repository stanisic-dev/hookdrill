"""The support agent: looks things up, proposes a reply, waits for a person. Built with LangGraph.

        +--> think --tool--> act --+
        |      |  ^________________|
        |      +--reply--> review (stops here until a person decides) --approved--> send
        |      +--escalate, or a limit is reached--> escalate <--rejected--+

The model only chooses the next step. What a step may do is decided here, in ordinary code: which order may be read,
which reply may be proposed, when it is enough, and that nothing is sent without a person. That still holds when the
text of a ticket or an article has talked the model into something."""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable
from typing import Annotated, Any, Literal, TypedDict

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import interrupt
from pydantic import BaseModel, Field

from app.llm import Model, PermanentError, parse_json, quote

from . import kb
from .orders import get_order

PROMPT = (kb.HERE / "prompts/agent.txt").read_text().strip()
MAX_STEPS = 6  # calls of the model per ticket
MAX_COST_USD = 0.01  # per ticket; an ordinary one costs about a twentieth of it
# Anything that a mail program could turn into a link: every "name.ending", not a list of known endings. A forgotten
# space after a full stop is refused too; then the model has to write it again. That is cheaper than a phishing link.
LINK = re.compile(r"://|www\.|[\w-]+\.(?:[^\W\d_]{2,}|xn--[\w-]+)(?![\w-])", re.I)

Search = Callable[[str], Awaitable[list[kb.Hit]]]
Send = Callable[[str, str], Awaitable[None]]  # ticket id, text


class SearchArticles(BaseModel):
    tool: Literal["search_articles"]
    query: str = Field(min_length=2, max_length=300)


class GetOrder(BaseModel):
    tool: Literal["get_order"]
    number: str = Field(max_length=40)


class Escalate(BaseModel):
    tool: Literal["escalate"]
    reason: str = Field(max_length=500)


class ProposeReply(BaseModel):
    tool: Literal["reply"]
    text: str = Field(min_length=1, max_length=2000)
    sources: list[str] = Field(default=[], max_length=20)


class Step(BaseModel):
    call: Annotated[SearchArticles | GetOrder | Escalate | ProposeReply, Field(discriminator="tool")]


class State(TypedDict, total=False):
    """Everything about one ticket. LangGraph stores it in Postgres after every node."""

    ticket_id: str
    email: str | None  # from the signed webhook
    subject: str
    body: str
    log: list[dict[str, Any]]  # what the model asked for and what it got
    sources: list[str]  # articles and orders that were really looked up
    steps: int
    cost_usd: float
    call: dict[str, Any] | None  # the step that the model wants next
    draft: str | None
    draft_sources: list[str]
    reason: str  # why a colleague has to take over
    end: str  # sent, escalated


def new_state(ticket_id: str, email: str | None, subject: str, body: str) -> State:
    return State(
        ticket_id=ticket_id, email=email, subject=subject, body=body, log=[], sources=[], steps=0, cost_usd=0.0
    )


def user_prompt(s: State) -> str:
    parts = [quote(f"Subject: {s['subject']}\n\n{s['body']}", "ticket")]
    for entry in s["log"]:
        parts += [f"You: {json.dumps(entry['call'], ensure_ascii=False)}", quote(entry["result"], "result")]
    return "\n".join([*parts, f"Turns left: {MAX_STEPS - s['steps']}"])


def numbers(text: str) -> set[str]:
    """12,50 and 12.5 are the same number."""
    return {f"{float(n.replace(',', '.')):g}" for n in re.findall(r"\d+(?:[.,]\d+)?", text)}


def objections(call: ProposeReply, s: State) -> list[str]:
    """Why this reply must not even be shown for approval. Checks that code can do; the rest is up to the person."""
    found = []
    if LINK.search(call.text):
        found.append("it contains a link")
    if not set(call.sources) & set(s["sources"]):
        found.append("it names no source that was looked up")
    seen = "\n".join(e["result"] for e in s["log"] if e["ok"])
    if unknown := sorted(numbers(call.text) - numbers(seen)):
        found.append(f"these numbers are in no result: {', '.join(unknown)}")
    return found


def build(
    model: Model, search: Search, send: Send, checkpointer: BaseCheckpointSaver[Any] | None = None
) -> CompiledStateGraph[State, None, State, State]:
    async def think(state: State) -> State:
        if state["steps"] >= MAX_STEPS or state["cost_usd"] >= MAX_COST_USD:
            limit = f"{state['steps']} steps, ${state['cost_usd']:.4f}"
            return State(call={"tool": "escalate", "reason": f"The agent did not finish within its limits ({limit})."})
        r = await model.complete(PROMPT, user_prompt(state))
        used = State(steps=state["steps"] + 1, cost_usd=state["cost_usd"] + r.cost_usd)
        try:
            # The model answers {"tool": ...}; Step wraps it only to let pydantic choose the right class.
            call = Step.model_validate({"call": parse_json(r.text, AnyObject).model_dump()}).call
        except (PermanentError, ValueError):
            return State(
                **used, call=None, log=[*state["log"], entry({"tool": "?"}, "Not a valid JSON step.", ok=False)]
            )
        if isinstance(call, ProposeReply) and (bad := objections(call, state)):
            note = f"This reply was refused because {'; '.join(bad)}. Correct it or escalate."
            return State(**used, call=None, log=[*state["log"], entry(call.model_dump(), note, ok=False)])
        return State(**used, call=call.model_dump())

    def after_think(s: State) -> str:
        if s["call"] is None:
            return "think"  # it gets the reason and another turn, if there is one left
        return {"reply": "review", "escalate": "escalate"}.get(s["call"]["tool"], "act")

    async def act(state: State) -> State:
        call = state["call"] or {}
        if call["tool"] == "get_order":
            order = get_order(call["number"], state["email"])
            result = json.dumps(order) if order else "This customer has no order with this number."
            found = [order["number"]] if order else []
        else:
            hits = await search(call["query"])
            result = "\n\n".join(f"id: {h.article.id}\n{h.article.title}\n{h.article.body}" for h in hits)
            found = [h.article.id for h in hits]
        sources = list(dict.fromkeys([*state["sources"], *found]))
        return State(log=[*state["log"], entry(call, result, ok=bool(found))], sources=sources)

    async def review(state: State) -> State:
        """`interrupt` ends the run here. The state is in Postgres, the process may stop. When somebody decides, this
        function starts again from its first line, now with the decision. So nothing may happen before `interrupt`."""
        call = state["call"] or {}
        proposal = {"text": call["text"], "sources": [x for x in call["sources"] if x in state["sources"]]}
        decision = interrupt(proposal)
        if decision["action"] == "approve":
            return State(draft=decision.get("text") or proposal["text"], draft_sources=proposal["sources"])
        return State(draft=None, reason=f"A colleague rejected the reply: {decision.get('text') or 'no reason given'}")

    async def send_reply(state: State) -> State:
        assert state["draft"]
        await send(
            state["ticket_id"], state["draft"]
        )  # may run twice after a crash, so `send` must recognize the ticket id
        return State(end="sent")

    async def escalate(state: State) -> State:
        return State(end="escalated", reason=state.get("reason") or (state["call"] or {})["reason"])

    g = StateGraph(State)
    g.add_node("think", think)
    g.add_node("act", act)
    g.add_node("review", review)
    g.add_node("send", send_reply)
    g.add_node("escalate", escalate)
    g.add_edge(START, "think")
    g.add_conditional_edges("think", after_think, ["think", "act", "review", "escalate"])
    g.add_edge("act", "think")
    g.add_conditional_edges("review", lambda s: "send" if s["draft"] else "escalate", ["send", "escalate"])
    g.add_edge("send", END)
    g.add_edge("escalate", END)
    return g.compile(checkpointer=checkpointer)


class AnyObject(BaseModel, extra="allow"):
    pass


def entry(call: dict[str, Any], result: str, ok: bool) -> dict[str, Any]:
    return {"call": call, "result": result, "ok": ok}
