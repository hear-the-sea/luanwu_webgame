const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");

function readScript(relativePath) {
  return fs.readFileSync(path.resolve(__dirname, "..", relativePath), "utf8");
}

test("warehouse page disables pointer tracking for item tooltips", () => {
  const source = readScript("warehouse-page.js");

  assert.match(
    source,
    /initItemTooltip\(\{\s*key:\s*"warehouse"[\s\S]*trackPointer:\s*false[\s\S]*\}\)/
  );
});

test("trade page disables pointer tracking for item tooltips", () => {
  const source = readScript("trade.js");

  assert.match(
    source,
    /initItemTooltip\(\{\s*key:\s*"trade_market"[\s\S]*trackPointer:\s*false[\s\S]*\}\)/
  );
});

test("mission drop icons provide reusable tooltip markup and load its controller", () => {
  const projectRoot = path.resolve(__dirname, "../../..");
  const dropTemplate = fs.readFileSync(
    path.join(projectRoot, "gameplay/templates/gameplay/includes/mission_drop_item.html"),
    "utf8"
  );
  const taskTemplate = fs.readFileSync(
    path.join(projectRoot, "gameplay/templates/gameplay/tasks.html"),
    "utf8"
  );

  assert.match(dropTemplate, /<button type="button" class="tw-drop-entry tw-item-cell"/);
  assert.match(dropTemplate, /<span class="tw-item-tooltip">/);
  assert.match(taskTemplate, /static 'js\/tooltip\.js'/);

  const css = fs.readFileSync(path.join(projectRoot, "static/css/tailwind.css"), "utf8");
  const dropEntryRule = css.match(/\.tw-drop-entry\s*\{([^}]*)\}/);
  assert.ok(dropEntryRule, "Missing styles for task drop buttons");
  assert.match(dropEntryRule[1], /appearance:\s*none(?:\s*;|$)/);
  assert.match(dropEntryRule[1], /border:\s*0(?:\s*;|$)/);
  assert.match(dropEntryRule[1], /padding:\s*0(?:\s*;|$)/);
  assert.match(dropEntryRule[1], /background:\s*transparent(?:\s*;|$)/);
  assert.match(dropEntryRule[1], /font:\s*inherit(?:\s*;|$)/);
});

test("mission chest reward preview renders icons via mission_drop_item with compact name tooltip", () => {
  const projectRoot = path.resolve(__dirname, "../../..");
  const chestTemplate = fs.readFileSync(
    path.join(projectRoot, "gameplay/templates/gameplay/includes/mission_chest_preview.html"),
    "utf8"
  );
  const css = fs.readFileSync(path.join(projectRoot, "static/css/tailwind.css"), "utf8");

  assert.match(chestTemplate, /include "gameplay\/includes\/mission_drop_item\.html" with drop=reward only/);
  const iconRule = css.match(/\.tw-chest-reward-list\s+\.tw-drop-entry\s+\.tw-drop-icon\s*\{([^}]*)\}/);
  assert.ok(iconRule, "Missing compact icon rule for chest reward list");
  assert.match(iconRule[1], /width:\s*2\.625rem(?:\s*;|$)/);
  assert.match(iconRule[1], /height:\s*2\.625rem(?:\s*;|$)/);
  assert.match(iconRule[1], /border-width:\s*1px(?:\s*;|$)/);
  assert.match(iconRule[1], /border-style:\s*solid(?:\s*;|$)/);
  assert.match(iconRule[1], /border-color:\s*var\(--border-light,\s*#D4A574\)(?:\s*;|$)/i);
  const tooltipRule = css.match(/\.tw-chest-reward-list\s+\.tw-item-tooltip\s*\{([^}]*)\}/);
  assert.ok(tooltipRule, "Missing compact tooltip rule for chest reward icons");
  assert.match(tooltipRule[1], /min-width:\s*0(?:\s*;|$)/);
  assert.match(tooltipRule[1], /width:\s*max-content(?:\s*;|$)/);
});
