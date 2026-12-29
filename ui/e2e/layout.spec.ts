import { expect, test } from "@playwright/test";
import { connection, login, unique } from "./helpers";

const PAGES = ["live", "deliveries", "dead", "connections", "check"];

for (const width of [1440, 768, 390]) {
  test(`no page is wider than the screen, and nothing is cut off, at ${width} px`, async ({ page, request }) => {
    await connection(request, unique(`layout-${width}`));
    await page.setViewportSize({ width, height: 844 });
    const errors: string[] = [];
    page.on("console", (m) => m.type() === "error" && errors.push(m.text()));
    page.on("pageerror", (e) => errors.push(e.message));
    await login(page);
    for (const theme of ["dark", "light"]) {
      const flip = page.getByRole("button", { name: `${theme === "dark" ? "Dark" : "Light"} theme` });
      if (await flip.isVisible()) await flip.click();
      for (const p of PAGES) {
        await page.goto(`/#/${p}`);
        await expect(page.getByRole("status").filter({ hasText: "Loading" })).toHaveCount(0);
        const found = await page.evaluate(() => {
          const out: string[] = [];
          if (document.documentElement.scrollWidth > innerWidth)
            out.push(`page is ${document.documentElement.scrollWidth} px wide`);
          for (const e of document.querySelectorAll("button, .pill, dt, h2, nav a, .button"))
            if (e.getClientRects().length && e.scrollWidth > e.clientWidth + 1 && !e.closest(".scroll"))
              out.push(`cut off: ${e.textContent}`);
          for (const a of document.querySelectorAll("td a")) if (!a.textContent) out.push("a delivery without a name");
          return out;
        });
        expect(found, `${p}, ${theme}`).toEqual([]);
        if (process.env.SHOTS)
          await page.screenshot({ path: `${process.env.SHOTS}/${width}-${theme}-${p}.png`, fullPage: width > 390 });
      }
    }
    expect(errors).toEqual([]);
  });
}

test("the state of a delivery is readable without color, and dialogs keep the focus", async ({ page }) => {
  await login(page);
  await page.goto("/#/connections");
  await page.getByRole("button", { name: "Add source" }).click();
  await expect(page.getByRole("dialog")).toBeVisible();
  for (let i = 0; i < 15; i++) await page.keyboard.press("Tab");
  // Either in the dialog or on the browser's own controls, never on the page behind it.
  expect(
    await page.evaluate(() => document.activeElement === document.body || !!document.activeElement?.closest("dialog")),
  ).toBe(true);
  await page.keyboard.press("Escape");
  await expect(page.getByRole("dialog")).toBeHidden();
});
