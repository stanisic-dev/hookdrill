# 5. Own code for incoming signatures, Standard Webhooks for outgoing ones

**Problem.** Every provider signs differently. The receiver should not need five implementations.

**Choice.** Five small checks in one file (`app/signatures.py`), written from the official documentation. The tests compare them with GitHub's published vector and with the official
Stripe and Standard Webhooks libraries. The raw bytes are checked and forwarded; parsing JSON and writing it again would change them. Outgoing requests are signed with the Standard Webhooks format, for which libraries in many languages exist.

**Rejected.** *Official SDKs in production*: one dependency per provider for ten lines of HMAC; they are used in the tests instead. *A format of our own for outgoing requests*: nobody has a library for it.

**Cost.** If a provider changes its scheme, we have to notice. There is no double signing yet when a destination secret is replaced.

**When I would choose otherwise.** With public-key signatures (PayPal, Discord): the official library.
