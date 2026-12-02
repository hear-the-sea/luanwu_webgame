const { test, expect } = require("@playwright/test");
const fs = require("node:fs");
const path = require("node:path");

const scripts = Object.fromEntries(["jail_page_core.js", "jail-page.js"].map((name) => [
  `/static/js/${name}`,
  fs.readFileSync(path.resolve(__dirname, "../../static/js", name), "utf8"),
]));
const jailUrl = "http://jail.test/jail/";

function markup(layout, released) {
  return `<!doctype html><html><head><meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <meta name="csrf-token" content="test-token">
    <style>
      body { margin:0; }
      ${layout === "content" ? "body { overflow:hidden; } .content-area { height:100vh; overflow:auto; }" : ""}
      button, select { margin:6px; min-height:40px; }
    </style></head><body><main class="content-area">
    <section class="dashboard jail-workspace" data-jail-root="1">
      <div style="height:1100px">监牢与上方囚徒</div>
      ${released ? "<p>俘虏已释放</p>" : `<article data-prisoner-id="7">
        <h2>测试囚徒</h2>
        <button type="button" data-jail-action="observe" data-action-url="/action/observe/">察言观色</button>
        <select data-speaker-select="reason" aria-label="说客"><option value="3" data-speaker-name="张三">张三</option></select>
        <button type="button" data-jail-action="interact" data-method="reason" data-action-url="/action/interact/">陈明大势</button>
        <button type="button" data-jail-action="recruit" data-mode="standard" data-action-url="/action/recruit/">归附</button>
        <form method="post" action="/release/" data-jail-release-form data-release-prisoner-name="测试囚徒">
          <input type="hidden" name="csrfmiddlewaretoken" value="test-token">
          <button type="submit">释放</button>
        </form>
      </article>`}
      <div style="height:${released ? 100 : 1600}px">其他监牢内容</div>
    </section></main>
    <script>
      window.acceptConfirmation = true;
      window.errors = [];
      window.successes = [];
      window.gameConfirm = async () => window.acceptConfirmation;
      window.gameDialog = {
        success: async (message) => {
          window.successes.push(message);
          document.querySelector('.content-area').scrollTop = 0;
          window.scrollTo(0, 0);
        },
        error: async (message) => { window.errors.push(message); }
      };
    </script>
    <script src="/static/js/jail_page_core.js"></script>
    <script src="/static/js/jail-page.js"></script>
    </body></html>`;
}

async function routeJail(page, layout) {
  const state = { documents: 0, actions: [], fail: false, released: false };
  await page.route("http://jail.test/**", async (route) => {
    const request = route.request();
    const pathname = new URL(request.url()).pathname;
    if (scripts[pathname]) {
      await route.fulfill({ contentType: "application/javascript", body: scripts[pathname] });
    } else if (pathname.startsWith("/action/")) {
      state.actions.push(JSON.parse(request.postData()));
      await route.fulfill({
        status: state.fail ? 400 : 200,
        json: state.fail ? { success: false, error: "今日次数已用完" } : {
          success: true,
          result: { text: "操作完成", heart_delta: -1, affinity_delta: 1 },
        },
      });
    } else if (pathname === "/release/") {
      state.released = true;
      // Playwright routes only the first request in an HTTP redirect chain.
      // A browser redirect keeps the form navigation local to this routed fixture.
      await route.fulfill({
        contentType: "text/html",
        body: '<script>window.location.replace("/jail/")</script>',
      });
    } else {
      state.documents += 1;
      await route.fulfill({ contentType: "text/html", body: markup(layout, state.released) });
    }
  });
  await page.goto(jailUrl);
  await expect(page.locator("[data-jail-root]")).toHaveAttribute("data-bound", "1");
  return state;
}

async function scrollPosition(page, layout) {
  return page.evaluate((mode) => mode === "content" ? document.querySelector(".content-area").scrollTop : window.scrollY, layout);
}

async function setPosition(page, layout, top = 900) {
  await page.evaluate(({ mode, value }) => {
    if (mode === "content") document.querySelector(".content-area").scrollTop = value;
    else window.scrollTo(0, value);
  }, { mode: layout, value: top });
  await expect.poll(() => scrollPosition(page, layout)).toBe(top);
}

for (const viewport of [{ width: 1280, height: 720 }, { width: 390, height: 844 }]) {
  for (const layout of ["content", "window"]) {
    test.describe(`jail scroll ${layout} ${viewport.width}px`, () => {
      test.use({ viewport });

      test("observation, negotiation and recruitment restore scroll after success and reload", async ({ page }) => {
        const state = await routeJail(page, layout);
        for (const label of ["察言观色", "陈明大势", "归附"]) {
          await setPosition(page, layout);
          const documents = state.documents;
          await Promise.all([
            page.waitForEvent("load"),
            page.getByRole("button", { name: label, exact: true }).click(),
          ]);
          await expect.poll(() => state.documents).toBe(documents + 1);
          await expect.poll(() => scrollPosition(page, layout)).toBe(900);
          expect(await page.evaluate(() => sessionStorage.getItem("jail:scroll:/jail/"))).toBeNull();
        }
        expect(state.actions).toEqual([{}, { method: "reason", speaker_id: 3 }, { mode: "standard" }]);
      });

      test("release form redirect restores the nearest reachable position on a shorter page", async ({ page }) => {
        await routeJail(page, layout);
        await setPosition(page, layout);
        await Promise.all([
          page.waitForEvent("load"),
          page.getByRole("button", { name: "释放", exact: true }).click(),
        ]);
        await expect(page.getByText("俘虏已释放", { exact: true })).toBeVisible();
        const reachable = await page.evaluate((mode) => {
          const content = document.querySelector(".content-area");
          return mode === "content" ? content.scrollHeight - content.clientHeight : document.documentElement.scrollHeight - innerHeight;
        }, layout);
        expect(reachable).toBeGreaterThan(0);
        expect(reachable).toBeLessThan(900);
        await expect.poll(() => scrollPosition(page, layout)).toBe(reachable);
        expect(await page.evaluate(() => sessionStorage.getItem("jail:scroll:/jail/"))).toBeNull();
      });

      test("cancelled confirmations and failed requests leave the page and scroll unchanged", async ({ page }) => {
        const state = await routeJail(page, layout);
        await setPosition(page, layout);
        await page.evaluate(() => { window.acceptConfirmation = false; });
        for (const label of ["归附", "释放"]) {
          await page.getByRole("button", { name: label, exact: true }).click();
          await expect(page.locator("[data-prisoner-id]")).not.toHaveAttribute("data-jail-action-pending", "1");
          await expect.poll(() => scrollPosition(page, layout)).toBe(900);
        }
        expect(state.actions).toHaveLength(0);
        state.fail = true;
        await page.getByRole("button", { name: "察言观色", exact: true }).click();
        await expect.poll(() => page.evaluate(() => window.errors.length)).toBe(1);
        await expect.poll(() => scrollPosition(page, layout)).toBe(900);
        expect(state.documents).toBe(1);
        expect(state.released).toBe(false);
        expect(page.url()).toBe(jailUrl);
        expect(await page.evaluate(() => sessionStorage.getItem("jail:scroll:/jail/"))).toBeNull();
      });
      test("dynamic prisoner card updates in place without reloading or losing scroll", async ({ page }) => {
        const state = { documents: 0, actions: [] };
        await page.route("http://jail.test/**", async (route) => {
          const request = route.request();
          const pathname = new URL(request.url()).pathname;
          if (scripts[pathname]) {
            await route.fulfill({ contentType: "application/javascript", body: scripts[pathname] });
          } else if (pathname === "/action/interact/") {
            state.actions.push(JSON.parse(request.postData()));
            await route.fulfill({
              status: 200,
              json: {
                success: true,
                used_speaker_id: 3,
                result: { text: "对方听罢微微颔首。", heart_delta: -6, affinity_delta: 12 },
                prisoner: {
                  id: 7,
                  heart: 44,
                  affinity: 36,
                  observed: true,
                  revealed_level: 2,
                  clues: [{ text: "线索一" }, { text: "线索二" }],
                  daily_limit: 2,
                  remaining_actions: 1,
                  can_interact: false,
                  recruitment_attempted_today: false,
                  pending_milestone: {
                    title: "沙盘问势",
                    threshold: 35,
                    prompt: "请说明下一步取舍。",
                    choices: [
                      { key: "aligned", label: "展开地图", hint: "缓图归心" },
                      { key: "alternative", label: "直断大势", hint: "急破心防" },
                    ],
                  },
                  methods: {
                    kindness: { label: "礼贤下士", cost_text: "80,000 银两", note_status: "untested", note_label: "尚未试探", streak: 0, diminishing_next: false, used_today: false },
                    bribe: { label: "许以重利", cost_text: "1 根金条", note_status: "untested", note_label: "尚未试探", streak: 0, diminishing_next: false, used_today: false },
                    reason: { label: "陈明大势", cost_text: "无额外消耗", note_status: "matched", note_label: "已验证·契合", streak: 1, diminishing_next: false, used_today: true },
                    might: { label: "以武慑服", cost_text: "无额外消耗", note_status: "untested", note_label: "尚未试探", streak: 0, diminishing_next: false, used_today: false },
                  },
                  speaker_options: {
                    reason: [{ id: 3, name: "张三", archetype_label: "文", assessment: "略占上风", used_today: true, available: false }],
                    might: [{ id: 3, name: "张三", archetype_label: "文", assessment: "难以奏效", used_today: true, available: false }],
                  },
                  recruitment_offers: {
                    standard: { mode: "standard", eligible: false, gold_cost: 1, initial_loyalty: 35, starting_level: 1, reward_summary: "标准随机", confidence_tier: "low", confidence_label: "勉强一试", heart_max: 30, affinity_min: 0 },
                    negotiated: { mode: "negotiated", eligible: false, gold_cost: 1, initial_loyalty: 50, starting_level: 3, reward_summary: "属性择优", confidence_tier: "medium", confidence_label: "五五之数", heart_max: 45, affinity_min: 60 },
                    heartfelt: { mode: "heartfelt", eligible: false, gold_cost: 2, initial_loyalty: 65, starting_level: 5, reward_summary: "属性择优 · 运势保底", confidence_tier: "high", confidence_label: "十拿九稳", heart_max: 100, affinity_min: 100 },
                  },
                  history: [
                    { method_label: "陈明大势", outcome: "matched", outcome_label: "投其所好", text: "对方听罢微微颔首。", heart_delta: -6, affinity_delta: 12, speaker_name: "张三", speaker_loyalty_delta: 0 },
                  ],
                },
              },
            });
          } else {
            state.documents += 1;
            await route.fulfill({
              contentType: "text/html",
              body: `<!doctype html><html><head><meta charset="utf-8"><meta name="csrf-token" content="test-token">
                <style>body{margin:0;}${layout === "content" ? "body{overflow:hidden;}.content-area{height:100vh;overflow:auto;}" : ""}</style>
              </head><body><main class="content-area">
                <section data-jail-root="1" data-jail-capacity="3">
                  <div style="height:1100px">上方内容</div>
                  <div data-jail-prisoner-list>
                    <article data-prisoner-id="7" data-jail-dynamic="1" data-milestone-url="/action/milestone/">
                      <strong data-jail-heart-value>50</strong>
                      <div data-jail-heart-track><span data-jail-heart-fill style="width:50%"></span></div>
                      <strong data-jail-affinity-value>24</strong>
                      <div data-jail-affinity-track><span data-jail-affinity-fill style="width:24%"></span></div>
                      <strong data-jail-remaining-actions>2 / 2</strong>
                      <section data-jail-dialogue-feed hidden><span data-jail-dialogue-count></span><div data-jail-dialogue-list></div></section>
                      <div data-jail-milestone-slot></div>
                      <span data-jail-clue-count>线索 1/3</span>
                      <div data-jail-observation-body></div>
                      <span data-jail-methods-remaining>剩余 2 次</span>
                      <div data-method-card="reason">
                        <span data-method-note>尚未试探</span>
                        <span data-method-cost>无额外消耗</span>
                        <span data-method-streak hidden></span>
                        <span data-method-used-today hidden></span>
                        <select data-speaker-select="reason"><option value="3" data-speaker-name="张三" selected>张三（文 · 略占上风）</option></select>
                        <button type="button" data-jail-action="interact" data-method="reason" data-action-url="/action/interact/">说服</button>
                      </div>
                      <span data-jail-recruitment-subtitle></span>
                      <div data-jail-history-data hidden></div>
                    </article>
                  </div>
                  <div style="height:1600px">下方内容</div>
                </section>
              </main>
              <script src="/static/js/jail_page_core.js"></script>
              <script src="/static/js/jail-page.js"></script>
              </body></html>`,
            });
          }
        });
        await page.goto(jailUrl);
        await expect(page.locator("[data-jail-root]")).toHaveAttribute("data-bound", "1");
        await setPosition(page, layout);

        await page.getByRole("button", { name: "说服", exact: true }).click();
        await expect(page.locator("[data-jail-heart-value]")).toHaveText("44");
        await expect(page.locator("[data-jail-affinity-value]")).toHaveText("36");
        await expect(page.locator("[data-jail-dialogue-feed]")).toBeVisible();
        await expect(page.locator("[data-jail-dialogue-list]")).toContainText("对方听罢微微颔首。");
        await expect(page.locator('[data-method-card="reason"] [data-method-note]')).toHaveText("已验证·契合");
        await expect(page.locator('[data-jail-milestone-slot] button[data-jail-action="milestone"]')).toHaveCount(2);
        expect(state.documents).toBe(1);
        expect(await scrollPosition(page, layout)).toBe(900);
      });
    });
  }
}
