import { expect, test } from "@playwright/test";
import type { Page } from "@playwright/test";
import { resetDb } from "./helpers";

test.beforeEach(async ({ request }) => { await resetDb(request); });

const GOOD = "SELECT c.name, o.total FROM customers c JOIN orders o ON o.customer_id = c.customer_id WHERE o.total > 300";
const OTHER = "SELECT name FROM customers WHERE country = 'India'";
const BAD = "SELECT * FROM no_such_table_xyz";

const editor = (page: Page) => page.getByLabel("SQL query editor");
const optimize = (page: Page) => page.getByRole("button", { name: /^Optimize$/ });

async function run(page: Page, sql: string) {
  await editor(page).fill(sql);
  await optimize(page).click();
}

test.describe("optimization result state", () => {
  test("a failed run never shows the previous result, and the next good run recovers", async ({ page }) => {
    await page.goto("/app");
    await expect(optimize(page)).toBeEnabled({ timeout: 90_000 });

    await run(page, GOOD);
    const result = page.getByTestId("result");
    await expect(result).toBeVisible({ timeout: 60_000 });
    await expect(result).toHaveAttribute("data-result-sql", GOOD);

    await run(page, BAD);
    await expect(page.getByTestId("result-error")).toBeVisible({ timeout: 60_000 });
    await expect(page.getByTestId("result")).toHaveCount(0);          // the old result is gone, not dimmed
    await expect(page.getByText("Why this plan won")).toHaveCount(0);

    await run(page, GOOD);
    await expect(page.getByTestId("result")).toBeVisible({ timeout: 60_000 });
    await expect(page.getByTestId("result-error")).toHaveCount(0);
  });

  test("starting a run clears the previous result immediately", async ({ page }) => {
    await page.goto("/app");
    await expect(optimize(page)).toBeEnabled({ timeout: 90_000 });
    await run(page, GOOD);
    await expect(page.getByTestId("result")).toBeVisible({ timeout: 60_000 });

    await page.route("**/api/optimize", async (route) => {           // hold the next response
      await new Promise((r) => setTimeout(r, 1500));
      await route.continue();
    });
    await run(page, OTHER);
    await expect(page.getByTestId("result-loading")).toBeVisible();
    await expect(page.getByTestId("result")).toHaveCount(0);
    await expect(page.getByTestId("result")).toHaveAttribute("data-result-sql", OTHER, { timeout: 60_000 });
  });

  test("a slow response to an older request cannot overwrite a newer result", async ({ page }) => {
    await page.goto("/app");
    await expect(optimize(page)).toBeEnabled({ timeout: 90_000 });

    let first = true;
    await page.route("**/api/optimize", async (route) => {
      if (first) { first = false; await new Promise((r) => setTimeout(r, 4000)); }   // request 1 answers last
      await route.continue();
    });
    await editor(page).fill(GOOD);
    await optimize(page).click();                                    // request 1 (slow)
    await page.waitForTimeout(200);
    await editor(page).fill(OTHER);
    await editor(page).press("Control+Enter");                       // request 2 (the button is disabled while loading)

    await expect(page.getByTestId("result")).toHaveAttribute("data-result-sql", OTHER, { timeout: 60_000 });
    await page.waitForTimeout(5000);                                 // request 1 has now returned
    await expect(page.getByTestId("result")).toHaveAttribute("data-result-sql", OTHER);
  });

  test("editing the query after a result marks it as belonging to the previous query", async ({ page }) => {
    await page.goto("/app");
    await expect(optimize(page)).toBeEnabled({ timeout: 90_000 });
    await run(page, GOOD);
    await expect(page.getByTestId("result")).toBeVisible({ timeout: 60_000 });
    await expect(page.getByTestId("stale-note")).toHaveCount(0);
    await editor(page).fill(GOOD + " AND o.total < 900");
    await expect(page.getByTestId("stale-note")).toBeVisible();
  });
});
