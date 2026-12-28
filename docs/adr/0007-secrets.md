# 7. API keys are hashed, webhook secrets are encrypted

**Problem.** A stolen database dump should not give anyone access.

**Choice.** API keys: SHA-256 only, because we just compare them. A slow hash (bcrypt) protects short human passwords; a key with 256 random bits cannot be guessed. Webhook secrets: we need the original to calculate the HMAC, so they are encrypted (Fernet)
with a key from the environment. The key can be rotated; secrets are shown once, when they are created.

**Rejected.** *Plain text*. *Vault or a cloud KMS*: right for a company, too much for `make demo`.

**Cost.** Whoever has both the dump and the environment has everything. Losing the key makes the stored secrets unreadable.

**When I would choose otherwise.** Where a KMS already exists: keep the encryption key there.
