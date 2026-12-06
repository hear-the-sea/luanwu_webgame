const { expect, test } = require("@playwright/test");
const path = require("node:path");

const projectPath = (...parts) => path.resolve(__dirname, "../..", ...parts);

for (const viewport of [{ width: 1280, height: 720 }, { width: 375, height: 667 }]) {
  test(`mission tooltip supports keyboard and stays in the viewport at ${viewport.width}px`, async ({ page }) => {
    await page.setViewportSize(viewport);
    await page.setContent(`
      <div class="tw-mission-tabs"></div>
      <button type="button" class="tw-drop-entry tw-item-cell"
        style="position:fixed;right:4px;bottom:4px" aria-label="Mission reward">
        <span class="tw-drop-icon">R</span>
        <span class="tw-item-tooltip"><span class="tw-tooltip-header">Mission reward</span></span>
      </button>
    `);
    await page.addStyleTag({ path: projectPath("static/css/tailwind.css") });
    await page.addScriptTag({ path: projectPath("static/js/tooltip.js") });
    await page.addScriptTag({ path: projectPath("static/js/tasks-page.js") });
    await page.evaluate(() => document.dispatchEvent(new Event("partial-nav:loaded")));
    const trigger = page.getByRole("button", { name: "Mission reward" });
    const bubble = page.locator(".tw-item-tooltip");

    await trigger.focus();
    await page.keyboard.press("Enter");
    await expect(bubble).toBeVisible();
    await expect(bubble).toHaveCSS("position", "fixed");
    await expect.poll(async () => {
      const box = await bubble.boundingBox();
      return box && box.x >= 0 && box.y >= 0
        && box.x + box.width <= viewport.width && box.y + box.height <= viewport.height;
    }).toBeTruthy();
    await page.keyboard.press("Escape");
    await expect(bubble).toBeHidden();
  });
}

test("task enemy avatar shows the boss name on desktop hover", async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 720 });
  await page.setContent(`
    <div class="tw-mission-tabs"></div>
    <button type="button" class="tw-item-cell tw-enemy-avatar-trigger" aria-label="关卡首领">
      <span class="tw-enemy-avatar">首</span>
      <span class="tw-item-tooltip"><span class="tw-tooltip-header">关卡首领</span></span>
    </button>
  `);
  await page.addStyleTag({ path: projectPath("static/css/tailwind.css") });
  await page.addScriptTag({ path: projectPath("static/js/tooltip.js") });
  await page.addScriptTag({ path: projectPath("static/js/tasks-page.js") });
  await page.evaluate(() => document.dispatchEvent(new Event("partial-nav:loaded")));

  const trigger = page.getByRole("button", { name: "关卡首领" });
  const tooltip = trigger.locator(".tw-item-tooltip");
  await trigger.hover();
  await expect(tooltip).toBeVisible();
  await expect(tooltip).toContainText("关卡首领");
});

test("task enemy avatar shows the boss name after a mobile tap", async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 667 });
  await page.setContent(`
    <div class="tw-mission-tabs"></div>
    <button type="button" class="tw-item-cell tw-enemy-avatar-trigger" aria-label="关卡首领">
      <span class="tw-enemy-avatar">首</span>
      <span class="tw-item-tooltip"><span class="tw-tooltip-header">关卡首领</span></span>
    </button>
  `);
  await page.addStyleTag({ path: projectPath("static/css/tailwind.css") });
  await page.addScriptTag({ path: projectPath("static/js/tooltip.js") });
  await page.addScriptTag({ path: projectPath("static/js/tasks-page.js") });
  await page.evaluate(() => document.dispatchEvent(new Event("partial-nav:loaded")));

  const trigger = page.getByRole("button", { name: "关卡首领" });
  const tooltip = trigger.locator(".tw-item-tooltip");
  await trigger.click();
  await expect(trigger).toHaveClass(/is-tooltip-active/);
  await expect(tooltip).toBeVisible();
  await expect(tooltip).toContainText("关卡首领");
});

test("mission chest reward icon shows item name tooltip on desktop hover and mobile tap", async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 720 });
  await page.setContent(`
    <div class="tw-mission-tabs"></div>
    <details class="tw-chest-preview" open>
      <summary>景阳冈宝箱：奖励一览</summary>
      <div class="tw-chest-preview-body">
        <ul class="tw-chest-reward-list">
          <li>
            <button type="button" class="tw-drop-entry tw-item-cell" aria-label="虎皮靴">
              <span class="tw-drop-icon rarity-green">
                <span class="tw-drop-placeholder" aria-hidden="true">虎</span>
              </span>
              <span class="tw-item-tooltip">
                <span class="tw-tooltip-header rarity-green">虎皮靴</span>
              </span>
            </button>
          </li>
        </ul>
      </div>
    </details>
  `);
  await page.addStyleTag({ path: projectPath("static/css/tailwind.css") });
  await page.addScriptTag({ path: projectPath("static/js/tooltip.js") });
  await page.addScriptTag({ path: projectPath("static/js/tasks-page.js") });
  await page.evaluate(() => document.dispatchEvent(new Event("partial-nav:loaded")));

  const trigger = page.getByRole("button", { name: "虎皮靴" });
  const icon = trigger.locator(".tw-drop-icon");
  const tooltip = trigger.locator(".tw-item-tooltip");
  await expect(icon).toHaveCSS("width", "42px");
  await expect(icon).toHaveCSS("height", "42px");
  await expect(icon).toHaveCSS("border-top-style", "solid");
  await expect(icon).toHaveCSS("border-top-width", "1px");
  await expect(icon).toHaveCSS("border-top-color", "rgb(212, 165, 116)");
  await expect(tooltip).toBeHidden();
  await trigger.hover();
  await expect(tooltip).toBeVisible();
  await expect(tooltip).toHaveText("虎皮靴");
  await expect.poll(async () => {
    const box = await tooltip.boundingBox();
    return box && box.x >= 0 && box.y >= 0 && box.x + box.width <= 1280 && box.y + box.height <= 720;
  }).toBeTruthy();

  await page.mouse.move(0, 0);
  await expect(tooltip).toBeHidden();

  await page.setViewportSize({ width: 375, height: 667 });
  await trigger.click();
  await expect(trigger).toHaveClass(/is-tooltip-active/);
  await expect(tooltip).toBeVisible();
  await expect(tooltip).toHaveText("虎皮靴");
});

test("hybrid touch compatibility mouseover does not cancel the first tooltip click", async ({ page }) => {
  await page.setContent(`
    <label class="guest-equip-tooltip-trigger">
      <input type="checkbox"><span class="item-name">Equipment</span>
      <span class="guest-equip-tooltip-bubble">Equipment details</span>
    </label>
  `);
  await page.evaluate(() => {
    window.matchMedia = () => ({ matches: true });
  });
  await page.addScriptTag({ path: projectPath("static/js/tooltip.js") });
  await page.evaluate(() => window.initItemTooltip({
    key: "hybrid_equipment",
    cellSelector: ".guest-equip-tooltip-trigger",
    tooltipSelector: ".guest-equip-tooltip-bubble",
    trackPointer: false,
  }));
  const label = page.locator("label");
  const name = page.locator(".item-name");
  await name.dispatchEvent("mouseover");
  await name.dispatchEvent("click");
  await expect(label).toHaveClass(/is-tooltip-active/);
  await expect(page.getByRole("checkbox")).not.toBeChecked();
  await name.dispatchEvent("click");
  await expect(label).not.toHaveClass(/is-tooltip-active/);
  await page.getByRole("checkbox").check();
  await expect(page.getByRole("checkbox")).toBeChecked();
});
