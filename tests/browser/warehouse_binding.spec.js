const { expect, test } = require("@playwright/test");
const { execFileSync } = require("node:child_process");
const path = require("node:path");
const root = path.resolve(__dirname, "../..");
let html;

test.beforeAll(() => {
  html = execFileSync("python", [path.join(__dirname, "fixtures/render_warehouse_binding_page.py")], {
    cwd: root, env: { ...process.env, PYTHONPATH: root }, encoding: "utf8",
  });
});

async function prepare(page) {
  await page.setContent(html);
  for (const css of ["style", "tailwind"]) {
    await page.addStyleTag({ path: path.join(root, "static/css", `${css}.css`) });
  }
}

for (const width of [320, 375, 1280]) {
  test(`${width}px warehouse shows binding suffix and separate quantities`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    await prepare(page);
    const rows = page.locator(".tw-warehouse-table tbody tr");
    await expect(rows).toHaveCount(5);
    await expect(rows.nth(0).locator(".tw-item-name")).toHaveText("洗髓丹（绑定）");
    await expect(rows.nth(1).locator(".tw-item-name")).toHaveText("洗髓丹");
    await expect(rows.nth(0).locator("td").nth(2)).toHaveText("10");
    await expect(rows.nth(1).locator("td").nth(2)).toHaveText("3");
    await expect(rows.nth(0).getByRole("button", { name: "放入藏宝阁" })).toHaveCount(0);
    await expect(rows.nth(1).getByRole("button", { name: "放入藏宝阁" })).toBeEnabled();
    const cell = await rows.nth(0).locator(".tw-item-name").boundingBox();
    expect(cell.x + cell.width).toBeLessThanOrEqual(width + 1);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
  });
}

for (const mode of ["bound", "unbound"]) {
  test(`guest item modal submits the ${mode} group`, async ({ page }) => {
    await prepare(page);
    await page.evaluate(() => {
      window.captured = [];
      window.alert = () => {};
      window.gameDialog = { error: async () => {} };
      window.fetch = async (url, options) => {
        window.captured.push({ url, data: Object.fromEntries(options.body) });
        return { json: async () => ({ success: false, error: "浏览器测试拦截" }) };
      };
    });
    await page.addScriptTag({ path: path.join(root, "static/js/warehouse_page_core.js") });
    await page.addScriptTag({ path: path.join(root, "static/js/warehouse-page.js") });
    await page.evaluate(() => document.dispatchEvent(new Event("partial-nav:loaded")));
    await page.locator(`tr[data-binding-mode="${mode}"] .js-open-guest-select-modal`).click();
    await page.locator("#guest-list-xisuidan .tw-guest-option").click();
    await page.locator("#modal-confirm-btn").click();
    await expect.poll(() => page.evaluate(() => window.captured.length)).toBe(1);
    const result = await page.evaluate(() => window.captured[0]);
    expect(result.data).toMatchObject({ binding_mode: mode, guest_id: "201" });
  });
}

test("ordinary item forms carry each row's binding group", async ({ page }) => {
  await prepare(page);
  for (const mode of ["bound", "unbound"]) {
    const inputs = page.locator(`tr[data-binding-mode="${mode}"] form[action*="/use/"] input[name="binding_mode"]`);
    const count = await inputs.count();
    expect(count).toBeGreaterThan(0);
    for (let i = 0; i < count; i += 1) {
      await expect(inputs.nth(i)).toHaveValue(mode);
    }
  }
});

test("single-quantity chest/resource pack aligns batch input and open-1 button with multi-quantity rows", async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 900 });
  await prepare(page);
  const rows = page.locator(".tw-warehouse-table tbody tr");
  const multiBoxRow = rows.nth(3);
  const singlePackRow = rows.nth(4);

  await expect(singlePackRow.locator(".tw-use-quantity-input")).toHaveValue("1");
  await expect(singlePackRow.locator(".tw-use-quantity-input")).toHaveAttribute("max", "1");
  await expect(singlePackRow.locator(".js-batch-open-max")).toHaveText("开1个");
  await expect(singlePackRow.locator(".js-batch-open-max")).toHaveAttribute("data-batch-max", "1");

  const multiInputBox = await multiBoxRow.locator(".tw-use-quantity-input").boundingBox();
  const singleInputBox = await singlePackRow.locator(".tw-use-quantity-input").boundingBox();
  const multiUseBox = await multiBoxRow.locator('form[action*="/use/"] button[type="submit"]').boundingBox();
  const singleUseBox = await singlePackRow.locator('form[action*="/use/"] button[type="submit"]').boundingBox();
  const multiQuickBox = await multiBoxRow.locator(".js-batch-open-max").boundingBox();
  const singleQuickBox = await singlePackRow.locator(".js-batch-open-max").boundingBox();

  expect(Math.abs(multiInputBox.x - singleInputBox.x)).toBeLessThanOrEqual(1);
  expect(Math.abs(multiUseBox.x - singleUseBox.x)).toBeLessThanOrEqual(1);
  expect(Math.abs(multiQuickBox.x - singleQuickBox.x)).toBeLessThanOrEqual(1);
  expect(Math.abs(multiQuickBox.width - singleQuickBox.width)).toBeLessThanOrEqual(1);
});

test("loot box batch button submits requested quantity and updates row in place without reloading", async ({ page }) => {
  await prepare(page);
  await page.evaluate(() => {
    window.captured = [];
    window.dialogMessages = [];
    window.gameDialog = {
      success: async (msg) => {
        window.dialogMessages.push(msg);
      },
      error: async (msg) => {
        window.dialogMessages.push(`ERR:${msg}`);
      },
    };
    window.fetch = async (url, options) => {
      const payload = Object.fromEntries(options.body);
      window.captured.push({ url, data: payload });
      if (window.captured.length === 1) {
        return {
          status: 200,
          json: async () => ({
            success: true,
            in_place_update: true,
            message: "宝箱 使用成功：开启 4 个宝箱获得：银两+400",
            remaining_quantity: 1,
            max_batch_quantity: 1,
            sidebar: { grain_label: "120/5000", silver_label: "900/50000" },
          }),
        };
      }
      return {
        status: 200,
        json: async () => ({
          success: true,
          in_place_update: true,
          message: "宝箱 使用成功：打开宝箱获得：银两+100",
          remaining_quantity: 0,
          max_batch_quantity: 0,
          sidebar: { grain_label: "120/5000", silver_label: "1000/50000" },
        }),
      };
    };
  });
  await page.addScriptTag({ path: path.join(root, "static/js/warehouse_page_core.js") });
  await page.addScriptTag({ path: path.join(root, "static/js/warehouse-page.js") });
  await page.evaluate(() => document.dispatchEvent(new Event("partial-nav:loaded")));

  const unboundBoxRow = page.locator(".tw-warehouse-table tbody tr").nth(3);
  await expect(unboundBoxRow.locator(".js-batch-open-max")).toHaveText("开4个");
  await unboundBoxRow.locator(".js-batch-open-max").click();

  await expect.poll(() => page.evaluate(() => window.captured.length)).toBe(1);
  expect(await page.evaluate(() => window.captured[0].data)).toMatchObject({
    binding_mode: "unbound",
    quantity: "4",
  });
  await expect(unboundBoxRow.locator("[data-warehouse-quantity-cell]")).toHaveText("1");
  await expect(unboundBoxRow.locator(".js-batch-open-max")).toHaveText("开1个");
  await expect(unboundBoxRow.locator(".js-batch-open-max")).toHaveAttribute("data-batch-max", "1");
  await expect(unboundBoxRow.locator(".tw-use-quantity-input")).toHaveValue("1");
  await expect(unboundBoxRow.locator(".tw-use-quantity-input")).toHaveAttribute("max", "1");

  await unboundBoxRow.locator(".js-batch-open-max").click();
  await expect.poll(() => page.evaluate(() => window.captured.length)).toBe(2);
  expect(await page.evaluate(() => window.captured[1].data)).toMatchObject({
    binding_mode: "unbound",
    quantity: "1",
  });
  await expect(page.locator(".tw-warehouse-table tbody tr")).toHaveCount(4);
});
