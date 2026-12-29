# 15. The simulator may only test what you control

**Problem.** A program that sends bursts, broken requests and forged signatures to any URL is an attack tool.

**Choice.** Three groups of targets. *Local*: this machine, and hosts the operator put in `HOOKDRILL_EGRESS_ALLOW`; up to 500 requests per second. *Public*: only after the host itself serves a token under `/.well-known/hookdrill-challenge`. The token is an HMAC of the
host with a private key, it is checked before every run, and even then the limit is 20 requests per second and 1,000 in total. *Everything else* (other private addresses, cloud metadata): never. The address is fixed after the check, so DNS cannot
point somewhere else in the middle of a run, and redirects are not followed.

**Rejected.** *A checkbox "I am allowed to do this"*: proves nothing. *A DNS record as proof*: also good, but slow to set up, and it proves control of the name, not of the server.
*Only local targets*: safest, but a receiver often behaves differently behind its real proxy.

**Cost.** Testing a public receiver needs a small change there first. Whoever can write files on a host can also have it tested.

**When I would choose otherwise.** In a hosted version for many customers: also one limit per customer and a log of who tested what.
