const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");

const root = path.resolve(__dirname, "../../..");

function read(relPath) {
  return fs.readFileSync(path.join(root, relPath), "utf8");
}

test("global tw-modal rules enforce safe-area padding, dvh height, flex containment, and scroll lock", () => {
  const inputCss = read("src/input.css");
  const builtCss = read("static/css/tailwind.css");

  assert.match(
    inputCss,
    /\.tw-modal-overlay\s*\{[\s\S]*?env\(safe-area-inset-top[\s\S]*?overflow-y:\s*auto;[\s\S]*?overscroll-behavior:\s*contain;[\s\S]*?-webkit-overflow-scrolling:\s*touch;/,
  );
  assert.match(
    inputCss,
    /\.tw-modal-content\s*\{[\s\S]*?80dvh[\s\S]*?min-height:\s*0;[\s\S]*?margin:\s*auto;/,
  );
  assert.match(
    inputCss,
    /\.tw-modal-form\s*\{[\s\S]*?flex:\s*1 1 auto;[\s\S]*?min-height:\s*0;/,
  );
  assert.match(
    inputCss,
    /\.tw-modal-header\s*\{[\s\S]*?flex:\s*0 0 auto;/,
  );
  assert.match(
    inputCss,
    /\.tw-modal-footer\s*\{[\s\S]*?flex:\s*0 0 auto;/,
  );
  assert.match(
    inputCss,
    /\.tw-modal-body\s*\{[\s\S]*?flex:\s*1 1 auto;[\s\S]*?min-height:\s*0;[\s\S]*?overscroll-behavior:\s*contain;[\s\S]*?touch-action:\s*pan-y;[\s\S]*?-webkit-overflow-scrolling:\s*touch;/,
  );
  assert.match(
    inputCss,
    /body:has\(\.game-dialog-overlay\.visible\)[\s\S]*?\.tw-modal-overlay\[aria-hidden="false"\][\s\S]*?\.tw-modal-overlay\[style\*="display: flex"\][\s\S]*?\.tw-modal-overlay\[style\*="display:flex"\][\s\S]*?dialog\[open\][\s\S]*?\.modal-backdrop\.visible[\s\S]*?overflow-y:\s*hidden;/,
  );
  assert.match(
    builtCss,
    /game-dialog-overlay\.visible/,
  );
  assert.match(
    inputCss,
    /@media \(max-width: 899px\)\s*\{[\s\S]*?\.tw-modal-body \.tw-guest-list,[\s\S]*?\.tw-modal-body \.custom-avatar-grid\s*\{\s*max-height:\s*none;\s*overflow-y:\s*visible;/,
  );
  assert.match(
    inputCss,
    /@media \(max-width: 899px\)[\s\S]*?\.tw-modal-content :is\(input\[type="number"\],[\s\S]*?font-size:\s*16px;/,
  );
  assert.match(
    inputCss,
    /@media \(min-width: 900px\) and \(max-height: 520px\)[\s\S]*?\.tw-modal-body \.tw-guest-list,[\s\S]*?max-height:\s*none;\s*overflow-y:\s*visible;/,
  );
});

test("module dialogs and nested scroll containers contain touch scrolling without double-layer traps", () => {
  const styleCss = read("static/css/style.css");
  assert.match(
    styleCss,
    /\.modal-backdrop\s*\{[\s\S]*?env\(safe-area-inset-top[\s\S]*?overflow-y:\s*auto;[\s\S]*?overscroll-behavior:\s*contain;/,
  );
  assert.match(
    styleCss,
    /\.modal\s*\{[\s\S]*?display:\s*flex;[\s\S]*?flex-direction:\s*column;[\s\S]*?min-height:\s*0;[\s\S]*?88dvh/,
  );
  assert.match(
    styleCss,
    /\.game-dialog\s*\{[\s\S]*?display:\s*flex;[\s\S]*?flex-direction:\s*column;[\s\S]*?min-height:\s*0;[\s\S]*?85dvh/,
  );
  assert.match(
    styleCss,
    /\.game-dialog-body\s*\{[\s\S]*?flex:\s*1 1 auto;[\s\S]*?min-height:\s*0;[\s\S]*?overflow-y:\s*auto;[\s\S]*?overscroll-behavior:\s*contain;[\s\S]*?touch-action:\s*pan-y;/,
  );
  assert.match(
    styleCss,
    /\.task-detail-dialog > \.tw-modal-body\s*\{[\s\S]*?flex:\s*1 1 auto;[\s\S]*?min-height:\s*0;[\s\S]*?overscroll-behavior:\s*contain;[\s\S]*?touch-action:\s*pan-y;/,
  );
  assert.match(
    styleCss,
    /\.upgrade-speedup-dialog\s*\{[\s\S]*?overscroll-behavior:\s*contain;[\s\S]*?touch-action:\s*pan-y;/,
  );

  const arenaRingsCss = read("static/css/arena-rings.css");
  assert.match(
    arenaRingsCss,
    /@media \(max-width: 899px\), \(min-width: 900px\) and \(max-height: 520px\)[\s\S]*?\.ring-loadout-modal \.ring-guest-options\s*\{\s*max-height:\s*none;\s*overflow-y:\s*visible;/,
  );

  const gwbCss = read("static/css/guild-weekly-boss.css");
  assert.match(
    gwbCss,
    /@media \(max-width: 900px\)[\s\S]*?\.gwb-page \.gwb-scroll\s*\{\s*max-height:\s*none;\s*overflow-y:\s*visible;\s*scrollbar-gutter:\s*auto;/,
  );

  for (const [relPath, snippet] of [
    ["static/css/guild-hero-pool.css", ".ghp-guest-detail-modal-body"],
    ["static/css/guild.css", ".tw-tech-dialog"],
    ["static/css/technology.css", ".research-dialog"],
    ["static/css/custom-guest.css", ".custom-avatar-grid"],
    ["static/css/chat_widget.css", ".chat-messages"],
    ["static/css/arena-trial.css", ".at-guest-scroll"],
    ["static/css/arena-ladder.css", ".ladder-leaderboard-scroll"],
    ["static/css/trade-bank.css", ".troop-bank-list"],
    ["static/css/guide.css", ".guide-reader"],
    ["static/css/landing-page.css", ".landing-dashboard .events-table tbody"],
  ]) {
    const content = read(relPath);
    assert.ok(content.includes(snippet), `${relPath} should contain ${snippet}`);
    assert.match(content, /overscroll-behavior(?:-y)?:\s*contain;/, `${relPath} should contain overscroll-behavior`);
    assert.match(content, /-webkit-overflow-scrolling:\s*touch;/, `${relPath} should enable momentum touch scrolling`);
  }

  const chatCss = read("static/css/chat_widget.css");
  assert.match(chatCss, /@media \(max-width: 640px\)[\s\S]*?62dvh[\s\S]*?\.chat-input\s*\{\s*font-size:\s*16px;/);
});

test("trade modals reset body scrollTop after displaying the modal", () => {
  const tradeJs = read("static/js/trade.js");
  assert.match(tradeJs, /function resetModalScroll\(modal\)/);
  assert.equal((tradeJs.match(/modal\.style\.display = "flex";\r?\n\s*resetModalScroll\(modal\);/g) || []).length, 3);
});
