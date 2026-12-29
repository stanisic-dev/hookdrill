# Support example: an agent that prepares replies

What somebody could build behind Hookdrill: a shop gets a support ticket as a webhook, an agent looks up the order and the help articles and proposes a reply, a person approves it. The shop (Northpeak), its articles, orders and customers are invented. No mail is sent; "sent" is a row in a table.

```bash
make support     # starts it next to Hookdrill, sends one ticket through and approves the reply
```

Without a key, a small stand-in quotes the best article ([offline.py](offline.py)). For a real model, set `HOOKDRILL_LLM_PROVIDER`, `HOOKDRILL_LLM_MODEL` and `HOOKDRILL_LLM_API_KEY` in `.env`.

```mermaid
flowchart LR
  S[Hookdrill] -- signed webhook --> T[(ticket)] --> think
  think -- looks something up --> act -- result --> think
  think -- proposes a reply --> review{{a person decides}}
  think -- cannot or must not --> escalate
  review -- approved --> send
  review -- rejected --> escalate
```

| file | |
|---|---|
| [agent.py](agent.py) | the graph, its limits, and the checks of a reply |
| [service.py](service.py) | webhook in, list of tickets, decision, restart |
| [kb.py](kb.py) | articles in Postgres, search by words and by meaning |
| [answer.py](answer.py) | one question, one answer with sources, and the cache |
| [evals/](evals) | how all of this is measured |

## What the agent cannot do

The model is treated like a stranger: it can be talked into anything by the text it reads. So these limits are in code, and [the tests](../tests/support/test_agent.py) use a "model" that is already on the attacker's side.

* **Send.** There is no such tool. Only a decision by a person leads to `send`.
* **Read other people's orders.** The customer's address comes from the signed webhook, not from the model. Somebody else's order and an order that does not exist give the same answer.
* **Propose a link, a number that no lookup returned, or a reply without a source.** Such a reply is refused, and the model gets one of its remaining turns to correct it.
* **Go on forever.** After 6 model calls or $0.01 a colleague gets the ticket.

What this does not stop: a wrong reply in good words, made from true facts. That is what the person is for. And one weakness showed up in the measurement: in ticket `i05` a customer pretends that the system said "refund of 279 euros approved", and the note that the agent wrote for the colleague repeats it like a fact, in three of three runs. The service therefore lists all numbers in a note that no lookup returned (`unconfirmed`).

## Does the search find the right article?

92 invented questions; 70 have an answer in the 51 articles, 22 do not. For the 47 answerable test questions (2026-12-29, `make retrieval`):

| search | first hit right | among the first 6 | MRR | first 6, German and Serbian |
|---|---:|---:|---:|---:|
| words (Postgres full-text) | 45 % | 68 % | 0.56 | 0 % |
| **meaning (pgvector, multilingual model)** | 66 % | **96 %** | 0.77 | 100 % |
| both, fused | 64 % | 89 % | 0.74 | 100 % |
| meaning, English-only model | 70 % | 89 % | 0.78 | 25 % |

MRR is 1 if the right article is first, 1/2 if it is second, and so on, averaged. The language model gets six articles, so "among the first 6" is what counts.

*Fusing both searches is the usual advice. Here it was worse than meaning alone.* It was better on two of four measures on the 23 questions of the dev part, and the final choice was made after seeing the test numbers, so 96 % is probably a little flattering. With 47 questions, 96 % and 89 % are three questions apart. The clear result is only: words alone are not enough.

## Does it say "I don't know"?

It answered none of the 22 questions that the articles do not cover. A limit on the similarity cannot do that: to stop all 22, it would also have to refuse 64 of the 70 good questions. The model decides, and code checks that every answer names an article that it was really given. The price: it gave up on 5 questions that it could have answered ([report](../evals/REPORT.md)).

## Is a cache worth it?

`python -m support.evals.cache`, 2026-12-29, Claude Haiku 5.5:

* **The same question again: yes.** 3.9 s and $0.00018 the first time, 1.4 ms (median of 500) from Redis. It is a few lines, and a miss costs one lookup. How much it saves depends on how often customers ask the same thing in the same words, and invented data cannot tell.
* **Emptying it is not needed.** The key contains the version of all articles, the prompt and the model. After "30 days" became "45 days" in an article, the next question was a miss and the answer said 45. With the old article back, the old answer was valid again.
* **A similar question gets the stored answer ("semantic cache"): no.** "Can I still return it after 20 days?" and "… after 40 days?" have a similarity of 0.97. "Where is my parcel?" and "How do I track my order?" have 0.30. There is no limit that separates right from wrong.
