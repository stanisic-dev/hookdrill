"""A real model without an API key: the `claude` command line tool, logged in with a subscription.

Only for evals on a developer's machine. System prompt and text are the ones the product sends through the API, but the
tool adds about 600 tokens of its own that cannot be turned off: the date, the working directory, and the e-mail address
of the account. So the measured cost is a little higher than with the API. `--setting-sources ""` and the empty
directory keep out the developer's instruction files (235,000 tokens in our first try). The address must not end up in a
recording: a model did mention it once.

Cost is what the same tokens cost at the API's list price without caching, not what the subscription costs."""

from __future__ import annotations

import asyncio
import json
import re
import tempfile

from app.llm import PermanentError, Reply, RetryableError, cost

EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


class ClaudeCli:
    name = "claude-cli"

    def __init__(self, model: str, parallel: int = 6, timeout_s: float = 90) -> None:
        self.model, self.timeout_s = model, timeout_s
        self.slots = asyncio.Semaphore(parallel)
        self.cwd = tempfile.mkdtemp(prefix="evals-")

    async def complete(self, system: str, user: str) -> Reply:
        args = ["claude", "-p", "--model", self.model, "--system-prompt", system, "--output-format", "json"]
        args += ["--tools", "", "--setting-sources", "", "--strict-mcp-config", "--no-session-persistence"]
        pipe = asyncio.subprocess.PIPE
        async with self.slots:
            p = await asyncio.create_subprocess_exec(*args, stdin=pipe, stdout=pipe, stderr=pipe, cwd=self.cwd)
            try:
                out, err = await asyncio.wait_for(p.communicate(user.encode()), self.timeout_s)
            except TimeoutError as e:
                p.kill()
                await p.wait()
                raise RetryableError("no answer in time") from e
        try:
            d = json.loads(out)
        except ValueError as e:
            raise RetryableError(f"claude: {err.decode()[:200] or out.decode()[:200]}") from e
        if d.get("is_error"):
            raise RetryableError(f"claude: {str(d.get('result'))[:200]}")
        if set(d["modelUsage"]) != {self.model}:
            raise PermanentError(f"another model answered: {list(d['modelUsage'])}")
        u = d["usage"]
        tin = u["input_tokens"] + u["cache_creation_input_tokens"] + u["cache_read_input_tokens"]
        tout = u["output_tokens"]
        # Addresses that were not in the question come from what the tool added.
        text = EMAIL.sub(lambda m: m[0] if m[0] in system + user else "[address removed]", d["result"])
        return Reply(text, self.model, tin, tout, cost(self.model, tin, tout), float(d["duration_api_ms"]))


async def patient(model: ClaudeCli, system: str, user: str, tries: int = 4) -> Reply:
    for n in range(tries):
        try:
            return await model.complete(system, user)
        except RetryableError:
            if n == tries - 1:
                raise
            await asyncio.sleep(5 * (n + 1))
    raise AssertionError("unreachable")
