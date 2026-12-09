const { test, expect } = require("@playwright/test");
const { execFileSync } = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");

const root = path.resolve(__dirname, "../..");
let pages;

const renderScript = `
import json
import os
from datetime import timedelta
from types import SimpleNamespace

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django
import pytest  # noqa: F401 - 启用隔离测试设置，避免 DJANGO_DEBUG=0 时要求 staticfiles manifest。
django.setup()

from django.template.loader import render_to_string
from django.utils import timezone

now = timezone.now()
manor = SimpleNamespace(
    id=1,
    display_name="长安府",
    region="guanzhong",
    region_display="关中",
    coordinate_x=12,
    coordinate_y=34,
    silver=1258400,
    silver_capacity=2000000,
    grain_capacity=1500000,
    guest_capacity=30,
    retainer_count=120,
    retainer_capacity=200,
    prestige=4520,
    xiaoyao_capacity=5,
)
user = SimpleNamespace(id=1, is_authenticated=True, is_superuser=False, is_staff=False, manor=manor)
base_ctx = {
    "csrf_token": "browser-fixture",
    "user": user,
    "manor": manor,
    "online_user_count": 128,
    "total_user_count": 4632,
    "season_gameplay_enabled": True,
    "message_unread_count": 12,
    "header_protection_status": {
        "is_protected": True,
        "type_display": "新手保护",
        "remaining_display": "2天3小时",
    },
    "sidebar_official_title": "从六品·校尉",
    "sidebar_prestige": 4520,
    "sidebar_rank": 18,
    "sidebar_action_points_label": "85/100",
    "sidebar_grain_quantity": 842500,
    "sidebar_current_contribution_label": "2400",
}

def make_request(url_name, path_str, view_name=""):
    return SimpleNamespace(
        resolver_match=SimpleNamespace(url_name=url_name, view_name=view_name or url_name),
        path=path_str,
        META={},
    )

output = {}
output["home_13"] = render_to_string("landing.html", {
    **base_ctx,
    "request": make_request("home", "/"),
    "warehouse_grain_quantity": 842500,
    "guest_count": 24,
    "total_guest_salary": 98765,
    "bank_troop_silver_cost_per_day": 12340,
    "personnel_grain_cost": 4560,
    "building_income": [{"resource": "grain", "label": "粮食", "rate": 42600}],
    "guests": [],
    "player_troops": [],
})
output["home_12"] = render_to_string("landing.html", {
    **base_ctx,
    "season_gameplay_enabled": False,
    "header_protection_status": {"is_protected": False},
    "request": make_request("home", "/"),
    "warehouse_grain_quantity": 842500,
    "guest_count": 24,
    "total_guest_salary": 98765,
    "bank_troop_silver_cost_per_day": 12340,
    "personnel_grain_cost": 4560,
    "building_income": [{"resource": "grain", "label": "粮食", "rate": 42600}],
    "guests": [],
    "player_troops": [],
})
output["login"] = render_to_string("registration/login.html", {
    "csrf_token": "browser-fixture",
    "user": SimpleNamespace(is_authenticated=False),
    "request": make_request("login", "/accounts/login/"),
    "form": SimpleNamespace(non_field_errors=lambda: [], errors={}, username="", password=""),
})
output["guild"] = render_to_string("guilds/warehouse.html", {
    **base_ctx,
    "request": make_request("warehouse", "/guilds/warehouse/", "guilds:warehouse"),
    "guild": SimpleNamespace(id=1, name="凌云阁", level=5, current_member_count=28, member_capacity=40),
    "member": SimpleNamespace(can_manage=True, current_contribution=2400, get_position_display="帮主"),
    "troop_assets": {"rows": [], "kinds": 0, "total": 0, "stationed": 0, "deployed": 0, "redeemable": 0, "training": 0},
    "cavalry": {"stock": 20, "is_unlocked": True, "can_manage": True, "contribution_per_unit": 3, "training": None},
    "warehouse_items": [],
    "pagination": {"total_count": 0, "page": 1, "total_pages": 1},
    "reserved_contribution": 0,
    "available_contribution": 2400,
    "pending_exchange_request_count": 0,
    "my_pending_exchange_request_count": 0,
})
output["dashboard"] = render_to_string("gameplay/dashboard.html", {
    **base_ctx,
    "request": make_request("dashboard", "/manor/"),
    "categories": [
        ("resource", "资源建筑"),
        ("military", "军事建筑"),
        ("functional", "功能建筑"),
        ("defense", "城防建筑"),
    ],
    "current_category": "resource",
    "category_label": "资源建筑",
    "resource_labels": {"silver": "白银", "grain": "粮食"},
    "building_upgrade_action_point_cost": 5,
    "buildings": [
        SimpleNamespace(
            pk=1, level=10, max_level=30, is_max_level=False, is_city_defense=False,
            is_upgrading=False, can_upgrade=True, hourly_rate=9800, upgrade_duration=5400,
            next_level_cost_display={"silver": 18000, "grain": 9000},
            next_level_cost_reduction=False,
            building_type=SimpleNamespace(key="mint", name="钱庄作坊"),
        ),
    ],
})
output["work"] = render_to_string("gameplay/work.html", {
    **base_ctx,
    "request": make_request("work", "/manor/work/", "gameplay:work"),
    "current_tier": "low",
    "work_tiers": [
        {"key": "low", "name": "初级打工"},
        {"key": "mid", "name": "中级打工"},
        {"key": "high", "name": "高级打工"},
    ],
    "works": [
        SimpleNamespace(
            pk=1, key="woodcutting", name="伐木采薪", description="前往西山砍伐木柴换取银两。",
            requirements=[{"key": "level", "required": 5, "label": "等级"}],
            reward_silver=2500, action_point_cost=10, work_duration=3600,
            active_assignment=None, claimable_assignment=None, working_assignment=None,
            eligible_guest_options=[SimpleNamespace(id=1, display_name="赵云", level=15)],
            ineligible_guest_options=[],
        ),
    ],
})
output["messages"] = render_to_string("gameplay/messages.html", {
    **base_ctx,
    "request": make_request("messages", "/manor/messages/"),
    "unread_count": 12,
    "message_list": [
        SimpleNamespace(
            id=1, is_read=False, kind="battle", get_kind_display="战报",
            title="【出征胜捷】平定青云山寨大获全胜",
            has_attachments=True, is_claimed=False, has_expired_guest_return=False, created_at=now,
        ),
    ],
    "page_obj": SimpleNamespace(
        number=1, has_previous=False, has_next=False, paginator=SimpleNamespace(num_pages=1),
    ),
})
output["technology"] = render_to_string("gameplay/technology.html", {
    **base_ctx,
    "header_protection_status": {"is_protected": False},
    "request": make_request("technology", "/manor/technology/", "gameplay:technology"),
    "current_tab": "martial",
    "current_troop_class": "infantry",
    "categories": [
        {"key": "basic", "name": "基础"},
        {"key": "martial", "name": "武艺"},
        {"key": "production", "name": "生产"},
    ],
    "troop_classes": [
        {"key": "infantry", "name": "刀客"},
        {"key": "spearman", "name": "枪客"},
        {"key": "archer", "name": "弓手"},
        {"key": "cavalry", "name": "骑兵"},
    ],
    "martial_groups": [],
    "technologies": [],
})
print(json.dumps(output))
`;

test.beforeAll(() => {
  const raw = execFileSync("python3", ["-c", renderScript], {
    cwd: root,
    env: { ...process.env, PYTHONPATH: root },
    encoding: "utf8",
    maxBuffer: 20 * 1024 * 1024,
    timeout: 30_000,
  });
  pages = JSON.parse(raw);
});

async function openFixture(page, html, width, height = 844) {
  await page.setViewportSize({ width, height });
  await page.unrouteAll();
  await page.route("**/*", (route) => {
    const url = new URL(route.request().url());
    if (url.origin !== "http://mobile.test") return route.abort();
    if (url.pathname === "/") return route.fulfill({ contentType: "text/html", body: html });
    if (!url.pathname.startsWith("/static/")) return route.fulfill({ status: 404, body: "" });
    const source = path.resolve(root, "static", url.pathname.slice(8));
    if (!source.startsWith(path.join(root, "static") + path.sep) || !fs.existsSync(source)) {
      return route.fulfill({ status: 404, body: "" });
    }
    return route.fulfill({ path: source });
  });
  await page.goto("http://mobile.test/");
}

for (const [variant, expectedCount, expectedRowCounts] of [
  ["home_13", 13, [7, 6]],
  ["home_12", 12, [6, 6]],
]) {
  for (const width of [320, 375, 390, 768]) {
    test(`移动端 ${width}px 顶部导航（${expectedCount} 项）两排展示且无需左右滑动`, async ({ page }) => {
      await openFixture(page, pages[variant], width);

      const metrics = await page.evaluate(() => {
        const container = document.querySelector(".game-container");
        const nav = document.getElementById("main-nav");
        const tabs = Array.from(nav.querySelectorAll(".nav-tab"));
        const rows = [];
        for (const tab of tabs) {
          const rect = tab.getBoundingClientRect();
          let bucket = rows.find((row) => Math.abs(row.top - rect.top) <= 4);
          if (!bucket) {
            bucket = { top: rect.top, items: [] };
            rows.push(bucket);
          }
          bucket.items.push({
            text: tab.textContent.trim(),
            left: rect.left,
            right: rect.right,
            height: rect.height,
            overflowX: tab.scrollWidth > tab.clientWidth + 1,
          });
        }
        rows.sort((a, b) => a.top - b.top);
        const badge = document.querySelector("#nav-messages-link-top .nav-badge");
        const msgRect = document.getElementById("nav-messages-link-top").getBoundingClientRect();
        const badgeRect = badge ? badge.getBoundingClientRect() : null;
        return {
          docOverflowX: document.documentElement.scrollWidth > window.innerWidth + 1,
          containerWidth: Math.round(container.getBoundingClientRect().width),
          navOverflowX: nav.scrollWidth > nav.clientWidth + 1,
          rowCounts: rows.map((row) => row.items.length),
          anyTabOverflowX: rows.flatMap((row) => row.items).some((item) => item.overflowX),
          maxTabHeight: Math.max(...rows.flatMap((row) => row.items).map((item) => item.height)),
          rowRightDelta:
            rows.length === 2
              ? Math.abs(
                  rows[0].items[rows[0].items.length - 1].right -
                    rows[1].items[rows[1].items.length - 1].right,
                )
              : 999,
          badgeInsideMsgTab: Boolean(
            badgeRect &&
              badgeRect.width > 0 &&
              badgeRect.left >= msgRect.left - 1 &&
              badgeRect.right <= msgRect.right + 1,
          ),
        };
      });

      expect(metrics.docOverflowX).toBe(false);
      expect(metrics.containerWidth).toBe(width);
      expect(metrics.navOverflowX).toBe(false);
      expect(metrics.rowCounts).toEqual(expectedRowCounts);
      expect(metrics.anyTabOverflowX).toBe(false);
      expect(metrics.maxTabHeight).toBeLessThanOrEqual(42);
      expect(metrics.rowRightDelta).toBeLessThanOrEqual(2);
      expect(metrics.badgeInsideMsgTab).toBe(true);
    });
  }
}

test("桌面端 1280px 顶部导航保持单排，未登录移动端保持单排", async ({ page }) => {
  await openFixture(page, pages.home_13, 1280, 900);
  const desktopRows = await page.evaluate(() => {
    const tabs = Array.from(document.querySelectorAll("#main-nav .nav-tab"));
    const tops = [];
    for (const tab of tabs) {
      const top = tab.getBoundingClientRect().top;
      if (!tops.some((t) => Math.abs(t - top) <= 4)) tops.push(top);
    }
    return tops.length;
  });
  expect(desktopRows).toBe(1);

  await openFixture(page, pages.login, 390, 844);
  const guestMetrics = await page.evaluate(() => {
    const nav = document.getElementById("main-nav");
    const tabs = Array.from(nav.querySelectorAll(".nav-tab"));
    const tops = [];
    for (const tab of tabs) {
      const top = tab.getBoundingClientRect().top;
      if (!tops.some((t) => Math.abs(t - top) <= 4)) tops.push(top);
    }
    return {
      tabCount: tabs.length,
      rowCount: tops.length,
      navOverflowX: nav.scrollWidth > nav.clientWidth + 1,
    };
  });
  expect(guestMetrics).toEqual({ tabCount: 2, rowCount: 1, navOverflowX: false });
});

for (const width of [320, 390, 768]) {
  test(`移动端 ${width}px 帮会子导航两排展示且无需左右滑动`, async ({ page }) => {
    await openFixture(page, pages.guild, width);
    const metrics = await page.evaluate(() => {
      const subnav = document.querySelector(".tw-guild-subnav");
      const links = Array.from(subnav.querySelectorAll(".tw-guild-subnav-link"));
      const rows = [];
      for (const link of links) {
        const top = link.getBoundingClientRect().top;
        let bucket = rows.find((r) => Math.abs(r.top - top) <= 4);
        if (!bucket) {
          bucket = { top, count: 0 };
          rows.push(bucket);
        }
        bucket.count += 1;
      }
      return {
        docOverflowX: document.documentElement.scrollWidth > window.innerWidth + 1,
        subnavOverflowX: subnav.scrollWidth > subnav.clientWidth + 1,
        rowCounts: rows.sort((a, b) => a.top - b.top).map((r) => r.count),
      };
    });

    expect(metrics.docOverflowX).toBe(false);
    expect(metrics.subnavOverflowX).toBe(false);
    expect(metrics.rowCounts).toEqual([5, 5]);
  });
}

test("移动端 390px 建筑、打工、消息与技术研究布局齐整不折字", async ({ page }) => {
  await openFixture(page, pages.dashboard, 390);
  const dashboardMetrics = await page.evaluate(() => {
    const tabs = Array.from(document.querySelectorAll(".manor-buildings-page .tw-tab-item"));
    const tabTops = new Set(tabs.map((el) => Math.round(el.getBoundingClientRect().top)));
    const titleRect = document.querySelector(".tw-building-headline h3").getBoundingClientRect();
    return {
      tabRows: tabTops.size,
      titleHeight: titleRect.height,
      overflowX: document.documentElement.scrollWidth > window.innerWidth + 1,
    };
  });
  expect(dashboardMetrics.overflowX).toBe(false);
  expect(dashboardMetrics.tabRows).toBe(1);
  expect(dashboardMetrics.titleHeight).toBeLessThan(32);

  await openFixture(page, pages.work, 390);
  const workMetrics = await page.evaluate(() => {
    const statCells = Array.from(document.querySelectorAll(".tw-work-card dl > div > div"));
    const statTops = new Set(statCells.map((el) => Math.round(el.getBoundingClientRect().top)));
    return {
      statRows: statTops.size,
      overflowX: document.documentElement.scrollWidth > window.innerWidth + 1,
    };
  });
  expect(workMetrics.overflowX).toBe(false);
  expect(workMetrics.statRows).toBe(1);

  await openFixture(page, pages.messages, 390);
  const messageMetrics = await page.evaluate(() => {
    const headerCell = document.querySelector(".msg-table th.msg-selection-column");
    const timeEl = document.querySelector(".msg-time");
    return {
      headerHeight: headerCell.getBoundingClientRect().height,
      timeVisible: Boolean(timeEl && timeEl.getBoundingClientRect().height > 0),
      overflowX: document.documentElement.scrollWidth > window.innerWidth + 1,
    };
  });
  expect(messageMetrics.overflowX).toBe(false);
  expect(messageMetrics.headerHeight).toBeLessThan(44);
  expect(messageMetrics.timeVisible).toBe(true);

  await openFixture(page, pages.technology, 390);
  const techMetrics = await page.evaluate(() => {
    const subtabs = Array.from(document.querySelectorAll(".research-subtab"));
    const tops = new Set(subtabs.map((el) => Math.round(el.getBoundingClientRect().top)));
    return {
      subtabRows: tops.size,
      overflowX: document.documentElement.scrollWidth > window.innerWidth + 1,
    };
  });
  expect(techMetrics.overflowX).toBe(false);
  expect(techMetrics.subtabRows).toBe(1);
});

test("PC 端 1080p 笔记本短屏自动压缩顶栏且窄桌面不挤断侧边栏标签", async ({ page }) => {
  await openFixture(page, pages.home_13, 1536, 740);
  const shortDesktop = await page.evaluate(() => {
    const header = document.querySelector(".game-header");
    const logoutBtn = document.querySelector(".btn-menu--logout");
    return {
      overflowX: document.documentElement.scrollWidth > window.innerWidth + 1,
      headerHeight: Math.round(header.getBoundingClientRect().height),
      logoutVisibleInFold: logoutBtn.getBoundingClientRect().bottom <= window.innerHeight + 1,
    };
  });
  expect(shortDesktop.overflowX).toBe(false);
  expect(shortDesktop.headerHeight).toBeLessThanOrEqual(90);
  expect(shortDesktop.logoutVisibleInFold).toBe(true);

  await openFixture(page, pages.home_13, 1220, 700);
  const narrowDesktop = await page.evaluate(() => {
    const labels = Array.from(document.querySelectorAll(".user-info-list label"));
    return {
      overflowX: document.documentElement.scrollWidth > window.innerWidth + 1,
      maxLabelHeight: Math.max(...labels.map((el) => el.getBoundingClientRect().height)),
    };
  });
  expect(narrowDesktop.overflowX).toBe(false);
  expect(narrowDesktop.maxLabelHeight).toBeLessThan(28);
});
