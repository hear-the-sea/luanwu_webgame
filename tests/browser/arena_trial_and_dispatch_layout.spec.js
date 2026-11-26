const { expect, test } = require("@playwright/test");
const { execFileSync } = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");

const root = path.resolve(__dirname, "../..");
const trialFixture = path.join(__dirname, "fixtures/render_arena_trial_and_dispatch.py");
const tasksFixture = path.join(__dirname, "fixtures/render_tasks_quick_launch.py");

function renderFixture(scriptPath, arg) {
  return execFileSync("python", [scriptPath, arg], {
    cwd: root,
    env: { ...process.env, PYTHONPATH: root },
    encoding: "utf8",
  });
}

async function countFirstRowColumns(locator) {
  return locator.evaluate((grid) => {
    const items = Array.from(grid.querySelectorAll(".tw-raid-guest-option"));
    if (items.length === 0) return 0;
    const firstTop = items[0].getBoundingClientRect().top;
    return items.filter((item) => Math.abs(item.getBoundingClientRect().top - firstTop) < 5).length;
  });
}

for (const width of [320, 375, 390, 1280]) {
  test(`arena trial renders without overflow and lays out multi-column guests at ${width}px`, async ({ page }) => {
    const html = renderFixture(trialFixture, "trial");
    await page.setViewportSize({ width, height: 844 });
    await page.setContent(html);
    for (const css of ["style", "tailwind", "chat_widget", "arena-trial"]) {
      await page.addStyleTag({ path: path.join(root, "static/css", `${css}.css`) });
    }
    await page.addScriptTag({ path: path.join(root, "static/js/arena-trial.js") });

    const overflow = await page.evaluate(() => {
      const content = document.querySelector(".content-area");
      return {
        doc: document.documentElement.scrollWidth - window.innerWidth,
        content: content ? content.scrollWidth - content.clientWidth : 0,
      };
    });
    expect(overflow.doc).toBeLessThanOrEqual(1);
    expect(overflow.content).toBeLessThanOrEqual(1);

    const subtabMaxHeight = await page.locator(".tw-troop-subtab").evaluateAll((tabs) =>
      Math.max(...tabs.map((tab) => tab.getBoundingClientRect().height))
    );
    expect(subtabMaxHeight).toBeLessThanOrEqual(42);

    await expect(page.locator(".at-summary-bar")).toHaveCount(0);
    const leaderboardHeader = page.locator(".at-panel-header-row").first();
    await expect(leaderboardHeader).toContainText("本服双周竞速榜");
    await expect(leaderboardHeader).not.toContainText("Bot");
    await expect(leaderboardHeader.locator(".at-header-meta")).toContainText("截止");

    const selectFits = await page.evaluate(() => {
      const bar = document.querySelector(".at-toolbar").getBoundingClientRect();
      const select = document.querySelector("#trial-floor-select").getBoundingClientRect();
      return select.right <= bar.right + 1;
    });
    expect(selectFits).toBe(true);

    const firstGridCols = await countFirstRowColumns(page.locator(".tw-raid-guest-grid").first());
    if (width <= 640) {
      expect(firstGridCols).toBe(2);
      await expect(page.locator(".at-floors-table thead")).toBeHidden();
    } else {
      expect(firstGridCols).toBeGreaterThanOrEqual(5);
      await expect(page.locator(".at-floors-table thead")).toBeVisible();
    }

    await expect(page.locator(".at-split .at-floors-scroll .at-floors-table")).toHaveCount(1);
    await expect(page.locator(".at-floors-table thead th")).toHaveCount(4);
    await expect(page.locator(".at-floors-table thead")).not.toContainText("操作");
    await expect(page.locator(".at-floors-table .at-col-action")).toHaveCount(0);
    expect(await page.content()).not.toContain("最近挑战记录");
    const floorScrollStyle = await page.locator(".at-floors-scroll").evaluate((el) => {
      const style = window.getComputedStyle(el);
      return {
        overflowY: style.overflowY,
        maxHeight: style.maxHeight,
        scrollHeight: el.scrollHeight,
        clientHeight: el.clientHeight,
      };
    });
    expect(floorScrollStyle.overflowY).toBe("auto");
    expect(floorScrollStyle.maxHeight).not.toBe("none");
    expect(floorScrollStyle.scrollHeight).toBeGreaterThan(floorScrollStyle.clientHeight);
  });
}

for (const [width, expectedMinCols] of [
  [390, 2],
  [1280, 2],
]) {
  test(`task dispatch modal shows at least ${expectedMinCols} guests per row at ${width}px`, async ({ page }) => {
    const html = renderFixture(tasksFixture, "guests");
    await page.setViewportSize({ width, height: 844 });
    await page.setContent(html);
    for (const css of ["style", "tailwind"]) {
      await page.addStyleTag({ path: path.join(root, "static/css", `${css}.css`) });
    }

    const cols = await countFirstRowColumns(page.locator(".tw-raid-guest-grid").first());
    expect(cols).toBeGreaterThanOrEqual(expectedMinCols);
    const modalFits = await page.locator(".task-detail-dialog").evaluate((el) => el.scrollWidth <= el.clientWidth + 1);
    expect(modalFits).toBe(true);
  });
}

for (const [width, expectedMinCols] of [
  [390, 2],
  [1280, 3],
]) {
  test(`raid dispatch config shows at least ${expectedMinCols} guests per row at ${width}px`, async ({ page }) => {
    const html = renderFixture(trialFixture, "raid");
    await page.setViewportSize({ width, height: 844 });
    await page.setContent(html);
    for (const css of ["style", "tailwind", "chat_widget"]) {
      await page.addStyleTag({ path: path.join(root, "static/css", `${css}.css`) });
    }

    const cols = await countFirstRowColumns(page.locator(".tw-raid-guest-grid").first());
    expect(cols).toBeGreaterThanOrEqual(expectedMinCols);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 1)).toBe(true);
  });
}

function buildStyledHtml(rawHtml, cssNames) {
  const styles = cssNames
    .map((name) => `<style>${fs.readFileSync(path.join(root, "static/css", `${name}.css`), "utf8")}</style>`)
    .join("\n");
  return rawHtml.replace("</head>", `${styles}\n</head>`);
}

for (const width of [320, 375, 390, 780, 1280]) {
  test(`arena subtabs keep identical button layout across all 5 arena pages at ${width}px`, async ({ page }) => {
    const pages = [
      { fixture: "arena_registration", css: ["style", "tailwind", "chat_widget"] },
      { fixture: "arena_rings", css: ["style", "tailwind", "chat_widget", "arena-rings"] },
      { fixture: "trial", css: ["style", "tailwind", "chat_widget", "arena-trial"] },
      { fixture: "arena_events", css: ["style", "tailwind", "chat_widget"] },
      { fixture: "arena_exchange", css: ["style", "tailwind", "chat_widget"] },
    ];

    await page.setViewportSize({ width, height: 844 });
    const snapshots = [];
    for (const item of pages) {
      await page.setContent(buildStyledHtml(renderFixture(trialFixture, item.fixture), item.css));
      snapshots.push(
        await page.evaluate(() => {
          const nav = document.querySelector(".tw-troop-subtabs");
          const navStyle = window.getComputedStyle(nav);
          const tabs = Array.from(document.querySelectorAll(".tw-troop-subtab")).map((tab) => {
            const style = window.getComputedStyle(tab);
            const rect = tab.getBoundingClientRect();
            return {
              width: Math.round(rect.width),
              height: Math.round(rect.height),
              padding: style.padding,
              fontSize: style.fontSize,
              lineHeight: style.lineHeight,
              whiteSpace: style.whiteSpace,
              textAlign: style.textAlign,
            };
          });
          return {
            navHeight: Math.round(nav.getBoundingClientRect().height),
            navPadding: navStyle.padding,
            navGap: navStyle.gap,
            navMarginBottom: navStyle.marginBottom,
            overflowDoc: document.documentElement.scrollWidth - window.innerWidth,
            tabs,
          };
        })
      );
    }

    const baseline = snapshots[0];
    expect(baseline.overflowDoc).toBeLessThanOrEqual(1);
    expect(baseline.tabs).toHaveLength(5);
    for (const tab of baseline.tabs) {
      expect(tab.whiteSpace).toBe("nowrap");
      expect(tab.height).toBeLessThanOrEqual(42);
      if (width <= 780) {
        expect(tab.padding).toBe("9px 6px");
        expect(tab.fontSize).toBe("12px");
        expect(tab.textAlign).toBe("center");
      } else {
        expect(tab.padding).toBe("8px 16px");
        expect(tab.fontSize).toBe("14px");
      }
    }
    if (width >= 375 && width <= 780) {
      const widths = baseline.tabs.map((tab) => tab.width);
      expect(Math.max(...widths) - Math.min(...widths)).toBeLessThanOrEqual(1);
    }
    for (const snapshot of snapshots.slice(1)) {
      expect(snapshot.overflowDoc).toBeLessThanOrEqual(1);
      expect(snapshot).toEqual(baseline);
    }
  });
}
