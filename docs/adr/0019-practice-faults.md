# 19. Practice faults have buttons, but only for the test receiver

**Problem.** Nobody believes "retries work" without seeing it, and an incident is a bad moment to look at the dashboard for the first time. But buttons that break things do not belong in a system with real webhooks.

**Choice.** Six scenarios on the Live page. They send really signed webhooks through the same function that handles requests from outside, and break the built-in test receiver, or one worker, for a few seconds. Limits:

* off unless `HOOKDRILL_LAB=true` (`docker-compose.yml` sets it, because that file is for trying Hookdrill out);
* only with a key that has the permission `admin`;
* only from a source whose destinations are *all* the test receiver, so no real application ever gets invented orders;
* one at a time, and each one ends by itself, also when the API that started it dies.

The state of a run is in Redis, so every browser on every API process sees the same.

**Rejected.** *Fake data in the browser*: would look the same and prove nothing. *Only scripts* (`make drill-all`): they stay, they are stricter, but they are no good for showing somebody what happens.

**Cost.** Code that can kill a worker ships with the product. It is one function, behind the setting, and it is the first thing to turn off for real traffic.

**When I would choose otherwise.** In a hosted product: a separate practice installation, and nothing of this in the real one.
