# 25. AI is tested with recorded answers, and CI grades them

**Problem.** A changed prompt can make some answers better and others worse, and nobody notices by reading three examples. Ordinary tests do not help: the same question gets another answer the next time.

**Choice.** 220 labelled tickets, 92 questions and 24 tickets for the agent, all synthetic. A person asks the real model and commits the raw answers. CI grades them without a model and fails if an answer is out of date (the prompt, ticket or article changed), if a number is below its limit, or if something is newly wrong. A simple baseline (keyword rules) is graded the same way: without it, "87 % right" means nothing. [How it works](../../evals/README.md).

**Rejected.** *A model in CI*: costs money, needs a secret, and is red by chance. *A second model as the judge*: it can grade free text, but then somebody has to test the judge; here the answers can be checked by code. *An eval service* (LangSmith, Braintrust): good screens for comparing many runs, but an account and data outside; one table in Markdown is enough for this size.

**Cost.** Whoever changes the prompt has to record again (some minutes). Because models are random, that can turn one or two tickets red without a reason, and a person has to look at them.

**When I would choose otherwise.** With real tickets: samples from production, labelled by the support team, every week. With free text that no code can check: a judge model, itself measured against people.
