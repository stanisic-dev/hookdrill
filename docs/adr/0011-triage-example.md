# 11. The AI step is an example behind the gateway

**Problem.** The project started as "AI triage of support tickets". The part that is useful to others is the delivery, not the triage.

**Choice.** Triage became one kind of destination, with the same retries, history and replay as an HTTP destination. The default is a mock; a real model needs the user's key.

**Rejected.** *Removing it*: it shows that a slow, unreliable model fits the same mechanism. *Keeping it in the centre*: nobody could use the project without support tickets.

**Cost.** A second kind of destination in the code. **When I would choose otherwise:** as soon as it needs its own features, it becomes a separate application that receives webhooks like any other.

**Later.** That moment came with the support agent: it needs a database of its own, an approval and other packages. So it is a separate application in [support/](../../support) that receives webhooks from Hookdrill like any other ([0028](0028-langgraph.md)).
