// Copyright (c) 2026 Noah Severs
// SPDX-License-Identifier: BUSL-1.1
"use strict";
// celerp://shopify-link/<code>: the "Open in Celerp" link the Shopify app shows beside a
// store link code. Opening it only fills the code on the Shopify settings page; the
// merchant presses Link.

const { fieldFillScript } = require("./handoff-protocol");

// Ten Crockford base32 characters (no I, L, O or U), optionally grouped 4-4-2 by hyphens.
const LINK = /^celerp:\/\/shopify-link\/((?:[0-9A-HJKMNP-TV-Z]{4}-?){2}[0-9A-HJKMNP-TV-Z]{2})$/;
const SHOPIFY_PAGE = "/settings/connectors/shopify";

function parseShopifyLinkUrl(value) {
  if (typeof value !== "string" || value.length > 64) return null;
  const match = LINK.exec(value);
  return match ? match[1] : null;
}

function shopifyLinkFromArgs(args) {
  if (!Array.isArray(args)) return null;
  for (const arg of args) {
    const code = parseShopifyLinkUrl(arg);
    if (code) return code;
  }
  return null;
}

// The page a store link code is filled on, or null while the app still asks for sign-in or
// setup, so the code waits for the first page after it.
function shopifyLinkPath(pathname) {
  if (pathname === "/login" || pathname.startsWith("/login/")) return null;
  if (pathname === "/setup" || pathname.startsWith("/setup/")) return null;
  return SHOPIFY_PAGE;
}

function shopifyLinkOpenScript(origin, code) {
  return fieldFillScript(origin, "#shopify-panel [name=code]", code, false);
}

module.exports = { parseShopifyLinkUrl, shopifyLinkFromArgs, shopifyLinkPath, shopifyLinkOpenScript };
