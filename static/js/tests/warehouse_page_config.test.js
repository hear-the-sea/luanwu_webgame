const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");

function readScript(relativePath) {
  return fs.readFileSync(path.resolve(__dirname, "..", relativePath), "utf8");
}

test("xisuidan modal shows the current qualification hint", () => {
  const source = readScript("warehouse-page.js");

  assert.match(
    source,
    /xisuidan:\s*\{[\s\S]*hint:\s*"洗髓丹可重塑100级门客的成长点数，总成长保底不低于当前水准（未达上限有机会提升，已达上限仅重新分配四维方向）；普通门客最多可使用 10 次。"[\s\S]*\}/
  );
});

test("avatar disguise modal describes avatar choices without source filenames", () => {
  const source = readScript("warehouse-page.js");

  assert.match(
    source,
    /avatar_disguise:\s*\{[\s\S]*hint:\s*"选择任意门客，将其易容为选择的形象。"/
  );
  assert.doesNotMatch(source, /文件名以 monkey、pig、duck 开头/);
});

test("rarity upgrade modal filters by source_template_keys before falling back to rarity", () => {
  const source = readScript("warehouse-page.js");
  const template = fs.readFileSync(
    path.resolve(__dirname, "../../../gameplay/templates/gameplay/warehouse.html"),
    "utf8"
  );

  assert.match(template, /data-rarity-upgrade-source-keys=/);
  assert.match(template, /data-guest-template-key=/);
  assert.match(source, /rarityUpgradeSourceKeys/);
  assert.match(source, /guestTemplateKey/);
});
