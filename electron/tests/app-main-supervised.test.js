// Copyright (c) 2026 Noah Severs
// SPDX-License-Identifier: BUSL-1.1
//
// The desktop app brings the API back when it asks for a restart (the restart sentinel),
// so the API is told it runs under a supervisor; without that a restart the API asks for
// would be refused as one nobody can perform.

"use strict";

const fs = require("fs");
const os = require("os");
const path = require("path");
const { EventEmitter } = require("events");
const { loadAppMain } = require("./app-main-loader.lib");

test("the desktop app starts the API as supervised",
  async function test_desktop_launcher_sets_supervised() {
    const userData = fs.mkdtempSync(path.join(os.tmpdir(), "celerp-supervised-"));
    const envs = {};
    const childProcess = {
      execFileSync: () => "",
      spawn: (bin, args, opts) => {
        envs[args.some((a) => a === "ui.app:app") ? "ui" : "api"] = opts.env;
        const server = Object.assign(new EventEmitter(), { stdout: new EventEmitter(), stderr: new EventEmitter() });
        setImmediate(() => server.emit("error", new Error("test boundary")));
        return server;
      },
    };
    const { startServer } = loadAppMain({
      app: { getPath: () => userData },
      extraFakes: { child_process: childProcess },
    });

    await expect(startServer("api", "postgresql://db", {})).rejects.toThrow("test boundary");

    expect(envs.api.CELERP_SUPERVISED).toBe("1");
  });
