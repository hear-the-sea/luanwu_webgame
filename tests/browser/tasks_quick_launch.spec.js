const { test, expect } = require("@playwright/test");
const { execFileSync } = require("node:child_process");
const path = require("node:path");

const root = path.resolve(__dirname, "../..");
const pages = {};
test.beforeAll(() => {
  for (const scenario of ["guests", "troops", "defense", "exhausted", "unaffordable", "no_guests"]) {
    pages[scenario] = execFileSync("python", [path.join(__dirname, "fixtures/render_tasks_quick_launch.py"), scenario], {
      cwd: root, env: { ...process.env, PYTHONPATH: root }, encoding: "utf8",
    });
  }
});

async function setup(page, scenario) {
  await page.setContent(pages[scenario]);
  for (const css of ["style", "tailwind"]) {
    await page.addStyleTag({ path: path.join(root, "static/css", `${css}.css`) });
  }
  await page.evaluate(() => {
    window.loadoutSubmissions = [];
    window.loadoutAlerts = [];
    window.gameAlert = (message) => {
      window.loadoutAlerts.push(message);
    };
    document.addEventListener("submit", (event) => {
      event.preventDefault();
      window.loadoutSubmissions.push({
        fields: Array.from(new FormData(event.target).entries()),
        method: event.target.method,
        action: event.target.getAttribute("action"),
      });
    });
  });
  await page.addScriptTag({ path: path.join(root, "static/js/tasks_page_core.js") });
  await page.addScriptTag({ path: path.join(root, "static/js/tasks-page.js") });
  await page.evaluate(() => document.dispatchEvent(new Event("partial-nav:loaded")));
}

test("closing task details updates the URL without reloading the task board", async ({ page }) => {
  const origin = "http://task-detail.test";
  await page.route(`${origin}/**`, (route) => route.fulfill({
    contentType: "text/html",
    body: pages.guests,
  }));
  await page.goto(`${origin}/gameplay/tasks/?mission=quick_launch_fixture`);
  for (const css of ["style", "tailwind"]) {
    await page.addStyleTag({ path: path.join(root, "static/css", `${css}.css`) });
  }
  await page.addScriptTag({ path: path.join(root, "static/js/tasks_page_core.js") });
  await page.addScriptTag({ path: path.join(root, "static/js/tasks-page.js") });
  await page.evaluate(() => document.dispatchEvent(new Event("partial-nav:loaded")));

  const originalTimeOrigin = await page.evaluate(() => performance.timeOrigin);
  await page.locator("[data-task-detail-overlay] [data-task-modal-close]").first().click();

  await expect(page.locator("[data-task-detail-overlay]")).toHaveCount(0);
  await expect(page).toHaveURL(`${origin}/gameplay/tasks/`);
  expect(await page.evaluate(() => performance.timeOrigin)).toBe(originalTimeOrigin);
});

for (const scenario of ["guests", "troops", "defense", "exhausted", "unaffordable", "no_guests"]) {
  test(`${scenario} task dispatch does not render removed quick launch button`, async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 900 });
    await setup(page, scenario);
    await expect(page.locator("[data-task-quick-launch]")).toHaveCount(0);
    await expect(page.getByRole("button", { name: "快速出征" })).toHaveCount(0);
  });
}

for (const width of [320, 390, 1280]) {
  test(`${width}px troops section places one-each button left of clear-all and sets available troops to 1`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    await setup(page, "troops");

    const heading = page.locator(".tw-task-troops-section .tw-task-loadout-heading");
    const oneEachBtn = heading.locator("[data-task-one-each-troops]");
    const clearBtn = heading.locator("[data-task-clear-troops]");
    await expect(oneEachBtn).toBeVisible();
    await expect(oneEachBtn).toHaveText("一键全1");
    await expect(clearBtn).toBeVisible();
    await expect(clearBtn).toHaveText("全部清零");

    const [oneEachBox, clearBox] = await Promise.all([oneEachBtn.boundingBox(), clearBtn.boundingBox()]);
    expect(Math.abs(oneEachBox.y - clearBox.y)).toBeLessThanOrEqual(2);
    expect(oneEachBox.x + oneEachBox.width).toBeLessThanOrEqual(clearBox.x + 1);
    expect(await heading.evaluate((el) => el.scrollWidth <= el.clientWidth + 1)).toBe(true);

    const swordInput = page.locator('[data-task-troop][data-troop-key="sword"]');
    const bowInput = page.locator('[data-task-troop][data-troop-key="bow"]');
    const emptyInput = page.locator('[data-task-troop][data-troop-key="empty"]');
    const capacityStatus = page.locator("[data-task-capacity-status]");
    await expect(capacityStatus).toBeHidden();

    await oneEachBtn.click();
    await expect(swordInput).toHaveValue("0");
    await expect(bowInput).toHaveValue("0");
    expect(await page.evaluate(() => window.loadoutAlerts)).toEqual(["请先选择门客"]);

    // Selecting a single guest (capacity 10) clamps typing and fill to 10 instead of 20.
    await page.locator(".tw-raid-guest-option").first().click();
    await expect(capacityStatus).toBeHidden();
    await swordInput.fill("25");
    await expect(swordInput).toHaveValue("10");
    await expect(page.locator("[data-task-troop-total]")).toHaveText("10");

    await page.locator("[data-task-select-all]").click();
    await expect(capacityStatus).toBeHidden();
    await swordInput.fill("99");
    await expect(swordInput).toHaveValue("20");
    await oneEachBtn.click();

    await expect(swordInput).toHaveValue("1");
    await expect(bowInput).toHaveValue("1");
    await expect(emptyInput).toHaveValue("0");
    await expect(page.locator("[data-task-troop-total]")).toHaveText("2");
    await expect(capacityStatus).toBeHidden();
    await expect(page.locator("[data-task-submit]")).toBeEnabled();
    await page.locator("[data-task-submit]").click();

    const submissions = await page.evaluate(() => window.loadoutSubmissions);
    expect(submissions).toHaveLength(1);
    const fields = new URLSearchParams(submissions[0].fields);
    expect(fields.get("troop_sword")).toBe("1");
    expect(fields.get("troop_bow")).toBe("1");
    expect(fields.get("troop_empty")).toBe("0");

    await clearBtn.click();
    await expect(swordInput).toHaveValue("0");
    await expect(bowInput).toHaveValue("0");
    await expect(page.locator("[data-task-troop-total]")).toHaveText("0");
  });
}

for (const scenario of ["guests", "defense"]) {
  test(`${scenario} scenario omits one-each troops button`, async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 900 });
    await setup(page, scenario);
    await expect(page.locator("[data-task-one-each-troops]")).toHaveCount(0);
  });
}

test("persisted pageshow recomputes loadout counters from restored controls", async ({ page }) => {
  await setup(page, "troops");
  await page.locator("[data-task-select-all]").click();
  await page.locator('[data-task-troop][data-troop-key="sword"]').evaluate((input) => {
    input.value = "12";
  });

  await page.evaluate(() => window.dispatchEvent(new PageTransitionEvent("pageshow", { persisted: true })));

  await expect(page.locator("[data-task-troop-total]")).toHaveText("12");
  await expect(page.locator("[data-task-submit]")).toBeEnabled();
});
