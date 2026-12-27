// Copyright (c) 2026 Noah Severs
// SPDX-License-Identifier: BUSL-1.1
//
// The page's bridge (preload.js) against the handlers app-main.js registers.

"use strict";

const fs = require("fs");
const path = require("path");
const { loadAppMain } = require("./app-main-loader.lib");

test("every channel the page can call is answered by the main process",
  function test_bridge_channels_are_registered() {
    const { handlers, listeners } = loadAppMain();
    const preload = fs.readFileSync(path.join(__dirname, "..", "preload.js"), "utf8");
    const called = (method) => [...preload.matchAll(new RegExp(`ipcRenderer\\.${method}\\("([^"]+)"`, "g"))].map((m) => m[1]);
    expect(called("invoke").length).toBeGreaterThan(0);
    expect(called("invoke").filter((channel) => !handlers[channel])).toEqual([]);
    expect(called("send").filter((channel) => !listeners[channel])).toEqual([]);
  });

test("open-external hands web addresses to the system browser and nothing else",
  async function test_open_external_web_addresses_only() {
    const opened = [];
    const { handlers } = loadAppMain({ shell: { openExternal: async (url) => { opened.push(url); } } });
    const google = "https://accounts.google.com/o/oauth2/v2/auth?client_id=x";
    await handlers["open-external"]({}, google);
    for (const url of ["file:///etc/passwd", "javascript:alert(1)", "smb://host/share", "not a url", undefined]) {
      await handlers["open-external"]({}, url);
    }
    expect(opened).toEqual([google]);
  });
