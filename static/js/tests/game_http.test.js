const test = require("node:test");
const assert = require("node:assert/strict");

const GameHttp = require("../game_http.js");

test("getCSRFToken prefers meta tag over hidden input and cookie", () => {
  const doc = {
    querySelector(selector) {
      if (selector === 'meta[name="csrf-token"]') {
        return { getAttribute: () => "meta-token" };
      }
      if (selector === 'input[name="csrfmiddlewaretoken"]') {
        return { value: "input-token" };
      }
      return null;
    },
    cookie: "csrftoken=cookie-token",
  };

  assert.equal(GameHttp.getCSRFToken(doc), "meta-token");
});

test("getCSRFToken skips NOTPROVIDED meta tag and falls back to input then cookie", () => {
  const docWithInput = {
    querySelector(selector) {
      if (selector === 'meta[name="csrf-token"]') {
        return { getAttribute: () => "NOTPROVIDED" };
      }
      if (selector === 'input[name="csrfmiddlewaretoken"]') {
        return { value: "input-token" };
      }
      return null;
    },
    cookie: "csrftoken=cookie-token",
  };
  assert.equal(GameHttp.getCSRFToken(docWithInput), "input-token");

  const docWithCookieOnly = {
    querySelector: () => null,
    cookie: "other=1; csrftoken=encoded%20token",
  };
  assert.equal(GameHttp.getCSRFToken(docWithCookieOnly), "encoded token");
  assert.equal(GameHttp.getCSRFToken({ querySelector: () => null, cookie: "" }), "");
});
