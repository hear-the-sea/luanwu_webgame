const { test, expect } = require("@playwright/test");
const { execFileSync } = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");

const root = path.resolve(__dirname, "../..");
let markup;

const renderScript = `
import os
from types import SimpleNamespace

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django
import pytest  # noqa: F401 - 启用隔离测试设置，避免 DJANGO_DEBUG=0 时要求 staticfiles manifest。
django.setup()

from django.template.loader import render_to_string

manor = SimpleNamespace(
    display_name="长安府",
    region_display="关中",
    coordinate_x=12,
    coordinate_y=34,
    silver=1258400,
    silver_capacity=2000000,
    grain_capacity=1500000,
    guest_capacity=30,
    retainer_count=120,
    retainer_capacity=200,
)
user = SimpleNamespace(id=1, is_authenticated=True, is_superuser=False, manor=manor)
request = SimpleNamespace(resolver_match=SimpleNamespace(url_name="home"), META={})

print(render_to_string("landing.html", {
    "request": request,
    "csrf_token": "browser-fixture",
    "user": user,
    "manor": manor,
    "sidebar_grain_quantity": 842500,
    "sidebar_action_points_label": "100/100",
    "sidebar_current_contribution_label": "2400",
    "warehouse_grain_quantity": 842500,
    "guest_count": 24,
    "total_guest_salary": 987654321,
    "bank_troop_silver_cost_per_day": 876543210,
    "personnel_grain_cost": 12345678,
    "building_income": [
        {"resource": "grain", "label": "粮食", "rate": 42600000},
        {"resource": "silver", "label": "银两", "rate": 38900000},
    ],
    "guests": [],
    "player_troops": [],
}))
`;

test.beforeAll(() => {
  markup = execFileSync("python3", ["-c", renderScript], {
    cwd: root,
    env: { ...process.env, PYTHONPATH: root },
    encoding: "utf8",
    timeout: 30_000,
  });
});

for (const width of [1280, 1024, 800, 390]) {
  test(`首页收支状况在 ${width}px 下自动分行且数值完整不截断`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    await page.route("**/*", (route) => {
      const url = new URL(route.request().url());
      if (url.origin !== "http://home.test") return route.abort();
      if (url.pathname === "/") return route.fulfill({ contentType: "text/html", body: markup });
      if (!url.pathname.startsWith("/static/")) return route.fulfill({ status: 404, body: "" });
      const source = path.resolve(root, "static", url.pathname.slice(8));
      if (!source.startsWith(path.join(root, "static") + path.sep) || !fs.existsSync(source)) {
        return route.fulfill({ status: 404, body: "" });
      }
      return route.fulfill({ path: source });
    });

    await page.goto("http://home.test/");
    if (width <= 768) {
      await page.locator('[data-target="income-content"]').click();
      await expect(page.locator("#income-content")).not.toHaveClass(/collapsed/);
    }

    const metrics = await page.evaluate(() => {
      const incomeCell = document.getElementById("income-content");
      const cellRect = incomeCell.getBoundingClientRect();
      const readItems = (selector) =>
        Array.from(incomeCell.querySelectorAll(selector)).map((el) => {
          const rect = el.getBoundingClientRect();
          const val = el.querySelector(".value");
          const valRect = val.getBoundingClientRect();
          return {
            top: rect.top,
            bottom: rect.bottom,
            left: rect.left,
            right: rect.right,
            height: rect.height,
            valHeight: valRect.height,
            valTruncated: val.scrollWidth > val.clientWidth + 1,
          };
        });
      const resourceItemStyle = getComputedStyle(
        document.querySelector("#resource-content .status-item"),
      );
      const incomeItemStyle = getComputedStyle(
        incomeCell.querySelector(".status-item"),
      );
      return {
        overflowX: document.documentElement.scrollWidth > window.innerWidth,
        cellLeft: cellRect.left,
        cellRight: cellRect.right,
        tagCount: incomeCell.querySelectorAll(".income-group-tag").length,
        text: incomeCell.textContent || "",
        resourceBg: resourceItemStyle.backgroundColor,
        incomeBg: incomeItemStyle.backgroundColor,
        incomeBorderTopWidth: incomeItemStyle.borderTopWidth,
        expenses: readItems(".income-status-group--expense .status-item"),
        revenues: readItems(".income-status-group--revenue .status-item"),
      };
    });

    expect(metrics.overflowX).toBe(false);
    expect(metrics.tagCount).toBe(0);
    expect(metrics.text).not.toContain("支出");
    expect(metrics.text).not.toContain("产出");
    expect(metrics.incomeBg).toBe(metrics.resourceBg);
    expect(metrics.incomeBorderTopWidth).toBe("0px");
    expect(metrics.expenses).toHaveLength(3);
    expect(metrics.revenues).toHaveLength(2);

    const allItems = [...metrics.expenses, ...metrics.revenues];
    for (const item of allItems) {
      expect(item.valTruncated).toBe(false);
      expect(item.valHeight).toBeLessThan(30);
      expect(item.height).toBeLessThan(40);
      expect(item.left).toBeGreaterThanOrEqual(metrics.cellLeft - 1);
      expect(item.right).toBeLessThanOrEqual(metrics.cellRight + 1);
    }

    // 产出组始终位于支出组下方独立分行，且同列严格左对齐
    const maxExpenseBottom = Math.max(...metrics.expenses.map((item) => item.bottom));
    const minRevenueTop = Math.min(...metrics.revenues.map((item) => item.top));
    expect(minRevenueTop).toBeGreaterThan(maxExpenseBottom);
    expect(Math.abs(metrics.revenues[0].left - metrics.expenses[0].left)).toBeLessThanOrEqual(1);
    if (width >= 1024) {
      expect(Math.abs(metrics.revenues[1].left - metrics.expenses[1].left)).toBeLessThanOrEqual(1);
    } else {
      expect(Math.abs(metrics.revenues[1].left - metrics.revenues[0].left)).toBeLessThanOrEqual(1);
    }

    // 1024px 及以下空间收紧时支出组自动折为多行
    if (width <= 1024) {
      const expenseRows = new Set(metrics.expenses.map((item) => Math.round(item.top)));
      expect(expenseRows.size).toBeGreaterThanOrEqual(2);
    }
  });
}
