import { expect, test } from "@playwright/test";
import { api, connection, docker, isLive, KEY, link, login, sendFrom, unique } from "./helpers";

test("a wrong key is refused, log out forgets the key", async ({ page }) => {
  await page.goto("/");
  await page.getByLabel("API key").fill("hkd_this-is-not-a-valid-key-at-all-0000");
  await page.getByRole("button", { name: "Open" }).click();
  await expect(page.getByRole("alert")).toHaveText("This key is not valid.");
  await login(page);
  await page.getByRole("button", { name: "Log out" }).click();
  await expect(page.getByLabel("API key")).toBeVisible();
  await page.reload();
  await expect(page.getByLabel("API key")).toBeVisible();
});

test("add a destination and a source, send a test webhook, start a fault and watch the recovery", async ({ page }) => {
  await login(page);
  const receiver = unique("shop-app");
  const shop = unique("shop");

  await page.getByRole("link", { name: "Connections" }).click();
  const { url, secret } = await page.evaluate(
    async (key) => (await (await fetch("/v1/lab", { headers: { authorization: `Bearer ${key}` } })).json()).receiver,
    KEY,
  );
  await page.getByRole("button", { name: "Add destination" }).click();
  await page.getByLabel("Name").fill(receiver);
  await page.getByRole("textbox", { name: "Address" }).fill(url);
  await page.getByLabel("Signing secret").fill(secret);
  await page.getByLabel("Time limit, seconds").fill("5");
  await page.getByRole("button", { name: "Add", exact: true }).click();
  await expect(page.getByRole("listitem").filter({ hasText: receiver })).toBeVisible();

  await page.getByRole("button", { name: "Add source" }).click();
  await page.getByLabel("Name").fill(shop);
  await page.getByText(receiver, { exact: true }).last().click();
  await page.getByRole("button", { name: "Add", exact: true }).click();
  await expect(page.getByRole("dialog")).toContainText("shown only once");
  await page.getByRole("button", { name: "Done" }).click();

  await page
    .getByRole("listitem")
    .filter({ hasText: `/webhooks/${shop}` })
    .getByRole("button", { name: "Send test webhook" })
    .click();
  await page.getByRole("button", { name: "Send", exact: true }).click();
  const drawer = page.getByRole("dialog", { name: "order.paid" });
  await expect(drawer.getByText("Delivered", { exact: true })).toBeVisible();
  await expect(drawer.getByText("Try 1")).toBeVisible();
  await expect(drawer.getByText(/HTTP 200/)).toBeVisible();
  await expect(drawer.getByText('"order": 1042')).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(drawer).toBeHidden();

  await page.getByRole("link", { name: "Live", exact: true }).click();
  await sendFrom(page, shop);
  await page.getByTitle("Start: Receiver is down").click();
  const run = page.getByTestId("run");
  await expect(run).toContainText(/Fault for \d+ s more/);
  await expect(page.getByRole("cell", { name: "Will retry" }).first()).toBeVisible();
  await expect(run).toHaveAttribute("data-phase", "finished", { timeout: 60_000 });
  await expect(run).toContainText("25 accepted. 25 delivered");
  await expect(run).toContainText("Recovered");

  // The history of one of them shows the failed tries, the waits between them, and the one that worked.
  await page.getByRole("row").filter({ hasText: shop }).getByRole("link").first().click();
  await expect(
    page
      .getByRole("dialog")
      .getByText(/HTTP 500/)
      .first(),
  ).toBeVisible();
  await expect(
    page
      .getByRole("dialog")
      .getByText(/^waited /)
      .first(),
  ).toBeVisible();
  await expect(page.getByRole("dialog").getByText(/HTTP 200/)).toBeVisible();
});

test("dead letters are replayed from the screen and arrive", async ({ page, request }) => {
  const { source } = await connection(request, unique("dead"));
  await login(page);
  await sendFrom(page, source.name);
  await page.getByTitle("Start: Receiver rejects some").click();
  await expect(page.getByTestId("run")).toContainText("7 delivered, 3 dead", { timeout: 40_000 });
  await page.getByRole("link", { name: "Replay the dead letters" }).click();
  await expect(page.getByRole("heading", { name: "Dead letters" })).toBeVisible();
  await page.getByRole("combobox", { name: "From source", exact: true }).selectOption(source.name);
  await expect(page.getByRole("cell", { name: "Dead letter" })).toHaveCount(3);
  await page.getByRole("button", { name: "Replay these" }).click();
  await expect(page.getByRole("dialog")).toContainText("3 dead letters will be sent again");
  await page.getByRole("dialog").getByRole("button", { name: "Replay" }).click();
  await expect(page.getByText("3 sent again.")).toBeVisible();
  await expect(page.getByText("Nothing matches these filters")).toBeVisible();

  await page.getByRole("link", { name: "Deliveries", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Deliveries", exact: true })).toBeVisible(); // both pages have the filter
  await page.getByRole("combobox", { name: "From source", exact: true }).selectOption(source.name);
  await expect(page.getByRole("cell", { name: "Delivered" })).toHaveCount(10);
  await page.getByRole("row").filter({ hasText: "round 2" }).first().getByRole("link").click();
  await expect(page.getByRole("dialog").getByText("Replayed, round 2")).toBeVisible();
});

test("a worker dies: its deliveries are taken over by another one", async ({ page, request }) => {
  const { source } = await connection(request, unique("crash"));
  await login(page);
  await sendFrom(page, source.name);
  await page.getByTitle("Start: A worker crashes").click();
  await expect(page.getByTestId("run")).toContainText("A worker crashes"); // not the run before it
  // Not checked: "Silent for n s". Where containers start fast, the worker is back before the screen calls it silent.
  await expect(page.getByTestId("run")).toHaveAttribute("data-phase", "finished", { timeout: 60_000 });
  await expect(page.getByTestId("run")).toContainText("40 accepted. 40 delivered");
  await expect(page.getByTestId("run")).toContainText(/[1-9]\d* taken over from the dead worker/);
});

test("the API replica behind the live view dies: the browser moves to the other one and misses nothing", async ({
  page,
  request,
}) => {
  test.skip(!process.env.HOOKDRILL_PROJECT, "needs two API replicas (make e2e)");
  const { source } = await connection(request, unique("replica"));
  await login(page);
  const server = await link(page).getAttribute("data-server");
  expect(server).toMatch(/^[0-9a-f]{12}$/); // the container id
  const send = (type: string) => api(request, "POST", `/sources/${source.id}/test`, { type });
  const row = (type: string) => page.getByRole("row").filter({ hasText: source.name }).filter({ hasText: type });
  docker("kill", server as string);
  try {
    await send("sent.during.the.move"); // through the other replica, while the browser has no connection
    await expect(link(page)).not.toHaveAttribute("data-server", server as string, { timeout: 20_000 });
    await isLive(page);
    await send("sent.after.the.move");
    await expect(row("sent.during.the.move")).toContainText("Delivered");
    await expect(row("sent.after.the.move")).toContainText("Delivered");
  } finally {
    docker("start", server as string);
  }
});

test("without Redis webhooks are still accepted, and the screen says what is wrong", async ({ page, request }) => {
  test.skip(!process.env.HOOKDRILL_PROJECT, "stops a container (make e2e)");
  const { source } = await connection(request, unique("redis"));
  await login(page);
  const redis = docker(
    "ps",
    "-q",
    "--filter",
    `label=com.docker.compose.project=${process.env.HOOKDRILL_PROJECT}`,
    "--filter",
    "label=com.docker.compose.service=redis",
  );
  docker("stop", "-t", "1", redis);
  try {
    await expect(page.getByText("Redis does not answer")).toBeVisible({ timeout: 20_000 });
    const r = await api<{ status_code: number }>(request, "POST", `/sources/${source.id}/test`, { type: "no.redis" });
    expect(r.status_code).toBe(202);
  } finally {
    docker("start", redis);
  }
  await expect(page.getByText("Redis does not answer")).toBeHidden({ timeout: 30_000 });
  const row = page.getByRole("row").filter({ hasText: source.name });
  await expect(row).toContainText("Delivered", { timeout: 40_000 });
});
