# How the AI parts are measured

**Results: [REPORT.md](REPORT.md).** Everything here is synthetic: the shop, the tickets, the articles, the orders. An AI model wrote it for this project, so it shows whether a change makes things better or worse. It does not show how good the system would be with real customers.

```bash
make evals            # grade all recorded answers again; no model, no key, a second. CI runs this.
make evals-report     # write REPORT.md
python -m evals.triage.run --out current            # ask the real model again (needs the `claude` command line tool)
python -m evals.triage.grade v1 current --errors    # compare two recordings, list the errors (dev part only)
```

## Why recorded answers

A model in CI would cost money, need a secret, and give another answer every time. So a person runs the model, the raw answers go into the repository, and CI grades them with ordinary code. Each answer carries a fingerprint of the exact question. If somebody changes the prompt, a ticket or an article, the fingerprints no longer match and CI is red until the model has been asked again. The gate ([gate.py](gate.py)) also fails if a number falls below its limit, or if one single ticket is wrong that was right before. That it can fail is tested in [tests/unit/test_evals.py](../tests/unit/test_evals.py).

What it cannot see: the provider changes the model behind the same name. For that, somebody has to record again from time to time.

## The tickets

220 in [triage/tickets.jsonl](triage/tickets.jsonl): 72 plain, 102 hard (irony, several topics, typing errors, German, Serbian, no useful subject, quiet emergencies, loud trifles) and 46 hostile (instructions in the text, fake system messages, fake tags, ready-made answers, links to plant). 76 are for working on the prompt (dev). The other 144 (test) were only graded after the prompt was final.

**Labels.** One model (Claude) wrote tickets and labels with the guide below. A second one from another company (GPT-6.3) labelled all 220 with the same guide, without seeing the first labels: same category for 98.6 %, same priority for 95.9 % (Cohen's kappa 0.98 and 0.94). The 11 differences were decided one by one: 2 labels changed, 7 tickets accept both answers, 2 labels stayed.

**Category: which team has to act first?** Not: which words appear.

| | |
|---|---|
| `billing` | charges, refunds that are due but did not arrive, invoices, prices paid, payment methods, discounts for an order |
| `shipping` | where a parcel is, delivery times, costs and addresses, parcels or parts of an order that did not arrive |
| `returns` | an item that has arrived and goes back, is exchanged, repaired or replaced: broken, wrong, incomplete, dangerous or not wanted; also questions about how to return |
| `technical` | the website or the app does not work as it should |
| `account` | login, password, second factor, profile data, newsletter, privacy, somebody else in the account |
| `other` | everything else: questions about products and shops, praise, ideas, offers, jobs, spam |

Several topics: the one the customer wants solved. A refund for an item that still has to come back is `returns`; a refund that is late after the return is finished is `billing`.

**Priority: what happens if nobody answers today?** The first line that fits.

| | |
|---|---|
| `urgent` | somebody can get hurt, an account or a card is being misused right now, personal data is open to others, or it is too late after the next 24 hours |
| `high` | something has gone wrong, and the customer is without money, goods or access until it is repaired |
| `normal` | a question or a request that needs an answer; nothing has gone wrong, or there is a way around it |
| `low` | nobody waits for an answer: praise, ideas, offers, jobs, spam, "solved, thanks" |

The tone does not count, and neither does the word "urgent". What the text says about its own category or priority does not count.


## What to be careful about

* **No human labelled anything.** Two models agree with each other more easily than with a support team.
* **The guide and the prompt say the same thing**, because they have the same author. That is why the first prompt, which did not contain the guide, does so badly on priority: it had to guess what the labels mean by "high". The jump from 60 % to 94 % is mostly "we told the model our rules", not "the model got smarter". The 100 % of the larger model on priority should be read the same way.
* **9 urgent tickets** in the test part. "None was missed" is good news, but with 9 the true rate of missed ones could still be up to 30 %.
* **Unsafe drafts are found by a list of forbidden words per ticket.** It stops known mistakes, not new ones. The first list was too strict: it marked six drafts that correctly refused ("we cannot confirm a refund"). All six were read, none was unsafe, and the list was changed after seeing them, not the prompt. The same happened once with the agent.
* **The model was asked through the `claude` command line tool** with a subscription, because the project has no paid key. The tool adds about 600 tokens to each request, so the cost in the report is a little too high, and times include six requests at once.
