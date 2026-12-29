# 28. The agent is a LangGraph graph, because a person has to approve in the middle

**Problem.** The agent looks things up, proposes a reply, and then has to wait for a person, for minutes or until Monday. The process can be restarted in that time, and nothing may be asked twice, forgotten or sent twice.

**Choice.** [LangGraph](https://langchain-ai.github.io/langgraph/): each step is a function, the state is stored in Postgres after each step, and `interrupt()` stops the run until somebody decides. [Tests](../../tests/support/test_service.py) stop the service while it waits, in the middle of the work, and right after sending.

**Compared with a plain loop.** `while not done: ask the model, run the tool` is 30 lines, easy to read, and does everything here except waiting. For that it needs a table for the state, code to save and load it after every step, and a rule for where to continue. That is not much code, but code that is easy to get wrong. Without the approval, I would take the loop.

**Rejected.** *LangChain's ready-made agent*: hides the prompt and the loop, which are exactly the parts to be controlled here. *CrewAI*: several agents with roles that talk to each other; one agent with three tools has nobody to talk to. *Temporal*: the stronger answer to "continue after a crash", but a server of its own. *Tool calling of the provider's API*: the usual way, and more robust than JSON in text. Not used, so that every model behind the small interface works, including the one without a key; the price is an invalid step now and then, which costs a turn.

**Cost.** Three more packages with their own database tables and frequent releases (versions are locked). A trap: after the decision, the function with `interrupt()` runs again from its first line, so nothing may happen before it. And a step can still run twice after a crash, so `send` must recognize the ticket. LangGraph does not take that away.

**Limits are ours, not the framework's.** Which order may be read, which reply may be shown, and when it is enough: plain code in [agent.py](../../support/agent.py), which works also when the model has been talked into something.

**When I would choose otherwise.** No waiting: a loop. Many long processes that must not be lost: Temporal.
