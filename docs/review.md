# The independent review

After the last feature, two AI agents (the same model, Claude Opus 5.6) checked the whole repository at the same time. Each one worked alone in an empty folder and got only the task: which promises to check, and where the repository is. They saw neither the plan, nor the notes of the agents that wrote the code, nor each other's work. They had to prove what they claimed: run it, and show the output.

This is not an audit by a security company, and both reviewers are models from the family that wrote the code, so they may have the same blind spots.

## What they found

Three problems were urgent. **Both reviewers found all three, independently of each other**, after every test and all eleven failure drills had passed:

| | problem | what is different now |
|---|---|---|
| 1 | **70 open connections stopped everything.** A stranger who knew the name of a source could open 70 connections, announce 1 MiB each and send nothing. No signature needed. Hookdrill reserved the announced memory, had no time limit, and answered `503` to everybody else. | A body has to arrive within 10 seconds (`408`), and only bytes that have arrived are counted. |
| 2 | **With the event bus on, one strange text stopped deliveries.** A conversation id cut in the middle of an emoji cannot be stored in Postgres. The delivery was made, its result could not be written, and so it was made again, more often than the limit allows. It took neighbours in the same group with it. | Text that Postgres cannot store is cleaned first. If a result still cannot be written, that delivery becomes a dead letter that says so. |
| 3 | **Changing a secret could lose the old one.** `make connect` with a new secret could fail for up to 3 seconds because of a cache, and said "run it again". Running it again threw the old secret away, which the Stripe guide promises to keep. | The same secret twice changes nothing, the cache is emptied, and the command waits by itself. |

Of the others, these mattered most:

* **The receiver check said `PASSED` although it could not check everything**, also for a receiver that did the work twice. Now the whole run is `unverified`, with its own exit code. It also looked too early for work that is done after the answer.
* **One signed webhook with a broken id made its neighbours fail** with `500`, and three kinds of malformed requests caused a `500` without any signature. Now they get a `4xx`, alone.
* **After a crash or a reboot only the workers came back**, not the API and the databases.
* **The AI parts promised too much.** The agent's check for links knew only nine domain endings, and the MCP server gave out some text written by strangers without marking it as such.
* **The clean-up of old events could delete one whose replay had just been accepted.** It now waits for the replay.
* Smaller: unusual IPv6 forms that the SSRF check let through (no way to use them was found), a `Retry-After` header that broke a good answer, requests that were not counted in the limits of the receiver check, and sentences in the README that said more than the code did.

One more error turned up while repairing: a test written for problem 2 hung. The group commit could forget an item that was handed in at exactly the moment when the writer was finishing. It stayed there until the next one came. No measurement had shown it, because under load there is always a next one.

Every repair in the code has a test, except the restart settings, which were tried by hand.

## What they confirmed

They compared the published numbers with the raw results, killed a worker during 1,500 webhooks (nothing lost), tried to reach internal addresses through redirects and DNS tricks, tried a read-only key on everything that writes, and searched the code and its history for secrets. All of that held.

## What was not changed

* **The lists of ids of the million run are not in the repository**, only their count and a fingerprint. They are 1,091,705 lines each, three times. A reader can repeat the run, but cannot check the old one again.
* **A few numbers in explanations have no stored output**, for example what a profiler showed while looking for a cause. The README says so.
* **There is no limit of connections per address.** That is left to the [proxy in front](connect.md#let-the-sender-reach-hookdrill).
* The million was measured **before** these repairs (commit `5c5a209`). Afterwards the shorter runs were repeated, see [load-test.md](load-test.md).

There was no second round: the repairs were tested, but the two reviewers have not seen them.

Not checked by anybody: real accounts at GitHub, Stripe and Shopify, the CI on GitHub (it has not run yet), and a real cloud cluster.
