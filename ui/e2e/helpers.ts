import { execFileSync } from "node:child_process";
import { type APIRequestContext, expect, type Page } from "@playwright/test";

export const KEY = process.env.HOOKDRILL_KEY ?? "";

export async function login(page: Page) {
  await page.goto("/");
  await page.getByLabel("API key").fill(KEY);
  await page.getByRole("button", { name: "Open" }).click();
  await isLive(page);
}

export const link = (page: Page) => page.getByTestId("link");
export const isLive = (page: Page) => expect(link(page)).toHaveAttribute("data-state", "live", { timeout: 20_000 });

export async function api<T>(request: APIRequestContext, method: string, path: string, data?: unknown): Promise<T> {
  const r = await request.fetch(`/v1${path}`, { method, data, headers: { authorization: `Bearer ${KEY}` } });
  expect(r.ok(), `${method} ${path}: ${r.status()} ${await r.text()}`).toBe(true);
  return (r.status() === 204 ? undefined : await r.json()) as T;
}

/** A source and a destination with the built-in test receiver, made without the screen. */
export async function connection(request: APIRequestContext, name: string) {
  const { receiver } = await api<{ receiver: { url: string; secret: string } }>(request, "GET", "/lab");
  const all = await api<{ id: string; name: string }[]>(request, "GET", "/destinations");
  const destination =
    all.find((d) => d.name === "e2e-receiver") ??
    (await api<{ id: string }>(request, "POST", "/destinations", { name: "e2e-receiver", timeout_s: 5, ...receiver }));
  const source = await api<{ id: string; name: string }>(request, "POST", "/sources", {
    name,
    kind: "standard",
    destination_ids: [destination.id],
  });
  return { source, destination };
}

/** Names are unique per run, so the tests can run again on the same data. */
export const unique = (name: string) => `${name}-${Date.now().toString(36)}`;

export const docker = (...args: string[]) => execFileSync("docker", args, { encoding: "utf8" }).trim();

/** Chooses the source of the practice faults. With a single source there is nothing to choose, so first wait for the list. */
export async function sendFrom(page: Page, name: string) {
  await expect(page.getByTitle("Start: Traffic burst")).toBeVisible();
  const choice = page.getByLabel("Send from source");
  if (await choice.isVisible()) await choice.selectOption({ label: name });
}
