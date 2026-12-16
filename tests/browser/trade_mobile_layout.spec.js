const { expect, test } = require("@playwright/test");
const { execFileSync } = require("node:child_process");
const path = require("node:path");

const root = path.resolve(__dirname, "../..");
const fixture = path.join(__dirname, "fixtures/render_trade_mobile_page.py");

for (const [view, section, labels] of [
  ["sell", "#market-sell-section", ["拥有数量", "参考价"]],
  ["my_listings", "#market-my-section", ["数量", "单价", "总价", "状态", "上架时间", "剩余时间"]],
  ["my_bids", "#auction-my-bids-section", ["中标名额", "最低中标价", "我的出价", "状态", "轮次", "出价金额", "出价时间"]],
  ["history", "#auction-history-section", ["档次", "中标人数", "统一结算价", "出价次数", "结果"]],
]) {
  for (const width of [320, 375, 768, 1280]) {
    test(`${view} remains usable at ${width}px`, async ({ page }) => {
      const html = execFileSync("python", [fixture, view], { cwd: root, env: { ...process.env, PYTHONPATH: root }, encoding: "utf8" });
      await page.setViewportSize({ width, height: 700 });
      await page.setContent(html);
      for (const css of ["style", "tailwind", "chat_widget"]) {
        await page.addStyleTag({ path: path.join(root, "static/css", `${css}.css`) });
      }
      const area = page.locator(section);
      expect(await area.evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
      if (view === "sell" || view === "my_listings") {
        const silverBar = page.locator(".tw-trade-silver-bar");
        await expect(silverBar).toBeVisible();
        await expect(silverBar.locator("[data-trade-silver-current]")).toHaveText("1234567890");
        await expect(silverBar.locator("[data-trade-silver-capacity]")).toHaveText("2000000000");
        const barBox = await silverBar.boundingBox();
        expect(barBox.x).toBeGreaterThanOrEqual(0);
        expect(barBox.x + barBox.width).toBeLessThanOrEqual(width + 1);
        expect(await silverBar.evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
      }
      if (width <= 768) {
        for (const label of labels) {
          const cell = area.locator(`td[data-label="${label}"]`).first();
          await expect(cell).toBeVisible();
          expect(await cell.evaluate(el => getComputedStyle(el, "::before").content)).toBe(`"${label}"`);
        }
        expect(await area.locator(".tw-shop-table-wrapper").first().evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
      } else {
        await expect(area.locator("thead").first()).toBeVisible();
      }
      if (view === "sell") {
        await page.addScriptTag({ path: path.join(root, "static/js/trade_core.js") });
        await page.addScriptTag({ path: path.join(root, "static/js/trade.js") });
        await area.getByRole("button", { name: "上架", exact: true }).click();
        const dialog = page.getByRole("dialog", { name: "上架物品" });
        await expect(dialog).toBeVisible();
        expect(await dialog.evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
        await expect(dialog.getByLabel("上架数量")).toBeVisible();
        await expect(dialog.getByRole("button", { name: "确认上架" })).toBeVisible();
      }
    });
  }
}

for (const width of [320, 375, 768, 1280]) {
  test(`auction browse card grid remains usable at ${width}px`, async ({ page }) => {
    const html = execFileSync("python", [fixture, "browse"], { cwd: root, env: { ...process.env, PYTHONPATH: root }, encoding: "utf8" });
    await page.setViewportSize({ width, height: 700 });
    await page.setContent(html);
    for (const css of ["style", "tailwind", "chat_widget"]) {
      await page.addStyleTag({ path: path.join(root, "static/css", `${css}.css`) });
    }
    const area = page.locator("#auction-browse-section");
    expect(await area.evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
    const headlineCard = area.locator(".tw-auction-card--headline");
    await expect(headlineCard).toBeVisible();
    for (const label of ["中标名额", "最低中标价", "出价人数", "我的出价"]) {
      await expect(headlineCard.locator(".tw-auction-card-kpis dt", { hasText: label })).toBeVisible();
    }
    await expect(headlineCard.locator(".tw-auction-status-caption")).toHaveText("状态");
  });
}

for (const width of [320, 375, 768, 1280]) {
  test(`shop silver status bar stays visible and within viewport at ${width}px`, async ({ page }) => {
    const html = execFileSync("python", [fixture, "shop"], { cwd: root, env: { ...process.env, PYTHONPATH: root }, encoding: "utf8" });
    await page.setViewportSize({ width, height: 700 });
    await page.setContent(html);
    for (const css of ["style", "tailwind", "chat_widget"]) {
      await page.addStyleTag({ path: path.join(root, "static/css", `${css}.css`) });
    }
    await page.addScriptTag({ path: path.join(root, "static/js/trade_core.js") });
    await page.addScriptTag({ path: path.join(root, "static/js/trade.js") });

    const silverBar = page.locator(".tw-trade-silver-bar");
    await expect(silverBar).toBeVisible();
    await expect(silverBar.locator("[data-trade-silver-current]")).toHaveText("1234567890");
    await expect(silverBar.locator("[data-trade-silver-capacity]")).toHaveText("2000000000");
    const barBox = await silverBar.boundingBox();
    expect(barBox.x).toBeGreaterThanOrEqual(0);
    expect(barBox.x + barBox.width).toBeLessThanOrEqual(width + 1);
    expect(await silverBar.evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true);

    // 切换至卖出道具后，银两状态栏仍保持可见。
    await page.getByRole("button", { name: "卖出道具", exact: true }).click();
    await expect(page.locator("#shop-sell-section")).toBeVisible();
    await expect(silverBar).toBeVisible();
  });
}
