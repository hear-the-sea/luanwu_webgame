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
from gameplay.services.luanwu_shop import load_luanwu_shop_config

cfg = load_luanwu_shop_config()
products = []
for idx, item in enumerate(cfg.products):
    is_bp = item.is_random_device_blueprint
    products.append({
        "key": item.key,
        "category": "随机图纸" if is_bp else "商城道具",
        "is_random_device_blueprint": is_bp,
        "rarity": "purple" if is_bp else ("orange" if idx % 4 == 0 else "blue"),
        "template": None,
        "mark": (item.name or item.key)[:1],
        "name": item.name or f"测试道具{idx + 1}",
        "reward_quantity": item.reward_quantity,
        "description": item.description or item.shop_description or "可在仓库中使用，获取对应稀罕效果。",
        "price": item.price,
        "can_purchase": True,
        "max_quantity": 99,
        "unavailable_reason": "",
    })

manor = SimpleNamespace(display_name="长安府")
user = SimpleNamespace(id=1, is_authenticated=True, is_superuser=False, manor=manor)
request = SimpleNamespace(
    resolver_match=SimpleNamespace(url_name="luanwu_shop", view_name="gameplay:luanwu_shop"),
    path="/luanwu-shop/",
    META={},
)

print(render_to_string("gameplay/luanwu_shop.html", {
    "request": request,
    "csrf_token": "browser-fixture",
    "user": user,
    "manor": manor,
    "chunqiu_coin_quantity": 120,
    "chunqiu_coin_bound_quantity": 40,
    "chunqiu_coin_unbound_quantity": 80,
    "luanwu_shop_products": products,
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

async function openShopPage(page, width, height) {
  await page.setViewportSize({ width, height });
  await page.route("**/*", (route) => {
    const url = new URL(route.request().url());
    if (url.origin !== "http://shop.test") return route.abort();
    if (url.pathname === "/luanwu-shop/") return route.fulfill({ contentType: "text/html", body: markup });
    if (!url.pathname.startsWith("/static/")) return route.fulfill({ status: 404, body: "" });
    const source = path.resolve(root, "static", url.pathname.slice(8));
    if (!source.startsWith(path.join(root, "static") + path.sep) || !fs.existsSync(source)) {
      return route.fulfill({ status: 404, body: "" });
    }
    return route.fulfill({ path: source });
  });
  await page.goto("http://shop.test/luanwu-shop/");
  await expect(page.locator(".luanwu-product-grid")).toHaveAttribute("data-pagination-bound", "1");
}

for (const [width, height] of [[390, 844], [375, 667]]) {
  test(`乱舞商城在移动端 ${width}x${height} 下多商品流畅浏览且按钮完整不溢出`, async ({ page }) => {
    await openShopPage(page, width, height);

    const metrics = await page.evaluate(() => {
      const cards = Array.from(document.querySelectorAll(".luanwu-product-card"));
      const visibleCards = cards.filter((card) => !card.hidden);
      const firstCard = visibleCards[0];
      const firstButton = firstCard?.querySelector(".luanwu-buy-button");
      const contentArea = document.querySelector(".content-area");
      return {
        total: cards.length,
        visible: visibleCards.length,
        overflowX: document.documentElement.scrollWidth > window.innerWidth,
        scrollable: Boolean(contentArea && contentArea.scrollHeight > contentArea.clientHeight),
        firstCardRight: firstCard ? firstCard.getBoundingClientRect().right : 0,
        firstCardHeight: firstCard ? firstCard.getBoundingClientRect().height : 0,
        firstButtonRight: firstButton ? firstButton.getBoundingClientRect().right : 0,
        firstButtonWidth: firstButton ? firstButton.getBoundingClientRect().width : 0,
        secondCardTop: visibleCards[1] ? visibleCards[1].getBoundingClientRect().top : 9999,
      };
    });

    expect(metrics.total).toBe(15);
    expect(metrics.visible).toBe(15);
    expect(metrics.overflowX).toBe(false);
    expect(metrics.scrollable).toBe(true);
    expect(metrics.firstCardRight).toBeLessThanOrEqual(width + 1);
    expect(metrics.firstButtonRight).toBeLessThanOrEqual(width + 1);
    expect(metrics.firstButtonWidth).toBeGreaterThan(50);
    expect(metrics.firstCardHeight).toBeLessThan(170);
    expect(metrics.secondCardTop).toBeLessThan(height);
  });
}

test("乱舞商城在 1280x800 桌面端每页展示 2 行 8 个商品", async ({ page }) => {
  await openShopPage(page, 1280, 800);

  await expect(page.locator("[data-shop-page-info]")).toHaveText("1 / 2");
  const visibleCount = await page.evaluate(
    () => Array.from(document.querySelectorAll(".luanwu-product-card")).filter((card) => !card.hidden).length
  );
  expect(visibleCount).toBe(8);
});
