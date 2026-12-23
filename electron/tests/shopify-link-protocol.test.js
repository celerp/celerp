// Copyright (c) 2026 Noah Severs
// SPDX-License-Identifier: BUSL-1.1
"use strict";
const { parseShopifyLinkUrl, shopifyLinkFromArgs, shopifyLinkPath, shopifyLinkOpenScript } = require("../shopify-link-protocol");

// A store link code: ten Crockford base32 characters, shown in groups of four, four and two (ABCD-EFGH-JK).
const code = "7KQ2-M9XZ-4H";

test("a canonical store link opens with its code", () => {
  expect(parseShopifyLinkUrl(`celerp://shopify-link/${code}`)).toBe(code);
  expect(parseShopifyLinkUrl("celerp://shopify-link/7KQ2M9XZ4H")).toBe("7KQ2M9XZ4H");
  expect(shopifyLinkFromArgs(["/Applications/Celerp", "--unrelated", `celerp://shopify-link/${code}`])).toBe(code);
  expect(shopifyLinkFromArgs(["/Applications/Celerp", "--unrelated"])).toBeNull();
  expect(shopifyLinkFromArgs("celerp://shopify-link/" + code)).toBeNull();
});

test.each([
  `https://relay.celerp.com/shopify-link/${code}`,
  `celerp://shopify-link/${code.toLowerCase()}`,
  `celerp://shopify-link/${code}/`,
  `celerp://shopify-link/${code}?shop=a.myshopify.com`,
  `celerp://shopify-link/${code}#x`,
  `celerp://shopify-link/${code}X`,
  "celerp://shopify-link/7KQ2-M9XZ-4",
  "celerp://shopify-link/7KQ2--M9XZ-4H",
  "celerp://shopify-link/IKQ2-M9XZ-4H",
  "celerp://shopify-link/OKQ2-M9XZ-4H",
  "celerp://shopify-link/UKQ2-M9XZ-4H",
  "celerp://shopify-link/LKQ2-M9XZ-4H",
  `celerp://shopify-link//${code}`,
  `celerp://handoff/${code}`,
  `celerp://shopify-link/%37KQ2-M9XZ-4H`,
  `celerp://shopify-link/${code}\n`,
  "",
  null,
  42,
])("refuses a malformed store link %p", (bad) => {
  expect(parseShopifyLinkUrl(bad)).toBeNull();
});

test.each([
  ["/login", null],
  ["/setup/new-company", null],
  ["/dashboard", "/settings/connectors/shopify"],
  ["/settings/connectors/shopify", "/settings/connectors/shopify"],
])("a store link waits through sign-in and setup, then opens the Shopify settings (%s)", (path, expected) => {
  expect(shopifyLinkPath(path)).toBe(expected);
});

function runOpenScript(page) {
  const origin = "http://127.0.0.1:8123";
  const submitted = [];
  const field = { value: "", focused: false, focus() { this.focused = true; }, dispatchEvent() {},
                  form: { requestSubmit: () => submitted.push(field.value) } };
  const document = { querySelector: (sel) => (page.linked || sel !== "#shopify-panel [name=code]" ? null : field) };
  const location = { origin: page.origin || origin };
  const shown = new Function("document", "location", "Event", `return ${shopifyLinkOpenScript(origin, code)};`)(
    document, location, function Event() {});
  return { shown, submitted, field };
}

test("a store link fills the code and leaves Link to the merchant", () => {
  const { shown, submitted, field } = runOpenScript({});
  expect(shown).toBe(true);
  expect(field.value).toBe(code);
  expect(field.focused).toBe(true);
  expect(submitted).toEqual([]);
});

test("a store link waits when the page has no code field or is not the app's", () => {
  for (const page of [{ linked: true }, { origin: "https://evil.example" }]) {
    const { shown, field } = runOpenScript(page);
    expect(shown).toBe(false);
    expect(field.value).toBe("");
  }
});
