// Copyright (c) 2026 Noah Severs
// SPDX-License-Identifier: BUSL-1.1
"use strict";
const { parseShopifyLinkUrl, shopifyLinkFromArgs } = require("../shopify-link-protocol");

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
