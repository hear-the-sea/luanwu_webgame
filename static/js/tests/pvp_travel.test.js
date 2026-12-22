const test = require("node:test");
const assert = require("node:assert/strict");

const pvpTravel = require("../pvp-travel.js");

test("agility uses unified 1% per 12 points with 60% cap at 720 agility and no low-agility penalty", () => {
  assert.equal(pvpTravel.calculateAgilityFactor(0), 1);
  assert.equal(pvpTravel.calculateAgilityFactor(120), 0.9);
  assert.equal(pvpTravel.calculateAgilityFactor(192), 0.84);
  assert.equal(pvpTravel.calculateAgilityFactor(720), 0.4);
  assert.equal(pvpTravel.calculateAgilityFactor(-9999), 1);
  assert.equal(pvpTravel.calculateAgilityFactor(9999), 0.4);
});

test("size modifier is continuous and treats every troop as one person", () => {
  assert.deepEqual(pvpTravel.calculateSizeFactor(1, 0), {
    sizeScore: 0,
    sizeFactor: 1,
  });

  const estimate = pvpTravel.calculateSizeFactor(2, 200);
  assert.equal(estimate.sizeScore, 2);
  assert.ok(Math.abs(estimate.sizeFactor - (1 + (0.5 * 2) / 22)) < 1e-12);
});

test("travel rounds game time up to a minute before scaling and has no final cap", () => {
  const rounded = pvpTravel.calculatePvpTravelTime({
    routeSeconds: 61,
    guestAgilities: [0],
    troopCounts: [],
    timeScale: 10,
  });
  assert.equal(rounded.gameSeconds, 120);
  assert.equal(rounded.scaledSeconds, 12);

  const exactMinute = pvpTravel.calculatePvpTravelTime({
    routeSeconds: 28800,
    guestAgilities: [540],
    troopCounts: [],
    timeScale: 1,
  });
  assert.equal(exactMinute.gameSeconds, 15840);

  const uncapped = pvpTravel.calculatePvpTravelTime({
    routeSeconds: 100000,
    guestAgilities: [0],
    troopCounts: [2000000],
  });
  assert.ok(uncapped.scaledSeconds > 8 * 60 * 60);
});

test("duration formatting supports long one-way and return estimates", () => {
  assert.equal(pvpTravel.formatDuration(29520), "8小时12分钟");
  assert.equal(pvpTravel.formatDuration(59040), "16小时24分钟");
});
