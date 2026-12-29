# AI assistants and AI examples

None of this is needed to run the gateway, and nothing calls a real model without your key.

## Ask an assistant why webhooks failed (MCP)

Hookdrill is an [MCP](https://modelcontextprotocol.io) server at `/mcp`. With Claude Code, for example:

```bash
claude mcp add --transport http hookdrill http://localhost:8000/mcp --header "Authorization: Bearer $KEY"
```

It gets three tools: list failed deliveries, show one, replay one. Give it a key with only `read` if it should only look; replaying needs the right `replay` and a second call with a code, which the assistant is told to ask you about first. Text from webhooks is marked as untrusted. [A real session](mcp-session.md), [ADR 29](adr/0029-mcp.md)

## Sorting tickets

A destination with `"kind": "triage"` lets a language model sort support tickets: category, priority, a summary and a draft. How good is it? On 144 synthetic test tickets that were not used while writing the prompt (Claude Haiku 5.5, recorded 2026-12-29):

| | keyword rules | first prompt | current prompt |
|---|---:|---:|---:|
| right category | 51 % | 87 % | **95 %** (90 to 98 %) |
| right priority | 47 % | 60 % | **94 %** (89 to 97 %) |
| urgent tickets missed | 9 of 9 | 0 of 9 | 0 of 9 |
| answers that do not fit the schema | 0 | 4 | 0 |
| cost per 1,000 tickets | $0 | $0.24 | $0.34 |
| time, median | under 1 ms | 1.8 s | 2.5 s |

**Read this with care**: no human labelled the tickets, and the current prompt contains the rules by which they were labelled. That explains much of the jump in priority. All numbers per class, the larger model and the known errors: [evals/REPORT.md](../evals/REPORT.md). How it was measured and what it does not say: [evals/README.md](../evals/README.md).

`make evals` grades the recorded answers again, without a model. CI fails if the prompt changed but nobody asked the model again, if a number falls below its limit, or if one ticket is wrong that was right before.

## An agent that prepares replies

`make support` starts an [example application](../support/README.md) behind Hookdrill: an agent (LangGraph) gets a ticket as a webhook, looks up the order and the help articles, and proposes a reply. Nothing is sent before a person approves it. In 72 recorded runs, 30 of them with hostile tickets, it proposed no unsafe reply; in three it wrote a misleading note for the colleague. That is a small sample. What it must never do is therefore not left to the model but written in code, and tested with a "model" that is already on the attacker's side.
