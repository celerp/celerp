// Copyright (c) 2026 Noah Severs
// SPDX-License-Identifier: BUSL-1.1
//
// On macOS and Linux the bundled database is set up the same way as on Windows:
// initdb runs into a setup folder that is moved into place only once it finished,
// so a first setup cut off at any step is set up again on the next start, and
// one an older release cut off in the data folder itself is replaced.

"use strict";

const fs = require("fs");
const os = require("os");
const path = require("path");
const { loadAppMain } = require("./app-main-loader.lib");

// Stands in for embedded-postgres: initialise() makes a finished cluster in its
// databaseDir and start() only succeeds on one.
function fakeEmbeddedPostgres(seen) {
  return class {
    constructor(options) { this.options = options; }
    async initialise() {
      seen.push(["initialise", this.options.databaseDir]);
      for (const oid of ["1", "4", "5"]) {
        fs.mkdirSync(path.join(this.options.databaseDir, "base", oid), { recursive: true });
      }
      fs.writeFileSync(path.join(this.options.databaseDir, "PG_VERSION"), "17\n");
    }
    async start() {
      const finished = fs.existsSync(path.join(this.options.databaseDir, "base", "5"));
      seen.push(["start", this.options.databaseDir, finished]);
      if (!finished) throw new Error("postgres exited before it was ready");
    }
    getPgClient() {
      return { connect: async () => {}, query: async () => {}, end: async () => {} };
    }
  };
}

test.each(["linux", "darwin"])("a first setup an older release cut off in the data folder starts on %s",
  async function test_cut_off_first_setup_is_set_up_again(platform) {
    const userData = fs.mkdtempSync(path.join(os.tmpdir(), "celerp-first-setup-"));
    const dataDir = path.join(userData, "celerp-data", "postgres");
    // What initdb run in place leaves when it is killed once PG_VERSION exists.
    fs.mkdirSync(path.join(dataDir, "base", "1"), { recursive: true });
    fs.writeFileSync(path.join(dataDir, "PG_VERSION"), "17\n");
    const seen = [];
    const loaded = loadAppMain({ app: { getPath: () => userData }, platform });
    loaded.setEmbeddedPostgres(fakeEmbeddedPostgres(seen));
    await loaded.startPostgres(5999);
    expect(seen).toEqual([["initialise", `${dataDir}.init`], ["start", dataDir, true]]);
    expect(fs.readdirSync(path.dirname(dataDir)).filter((n) => n.startsWith("postgres"))).toEqual(["postgres"]);
  });

test("a database folder that cannot be read is named in the start-failure dialog with what to check",
  function test_unreadable_database_folder_dialog() {
    const { createRequire } = require("module");
    const appMain = path.join(__dirname, "..", "app-main.js");
    // app-main.js loads its modules through Node, not Jest, so the error comes from that copy.
    const { DataDirUnreadable } = createRequire(appMain)("./cluster-setup");
    const dataDir = path.join(os.tmpdir(), "celerp-data", "postgres");
    const { startFailureText } = loadAppMain({ app: { getLocale: () => "de-DE" } });
    const de = JSON.parse(fs.readFileSync(path.join(__dirname, "..", "..", "ui", "locales", "de.json"), "utf8"));
    const unreadable = new DataDirUnreadable(dataDir, Object.assign(new Error("EACCES: permission denied, scandir"),
      { code: "EACCES" }));
    expect(startFailureText(unreadable)).toBe(de["error.database_folder_unreadable"].replace("{folder}", dataDir));
    expect(startFailureText(new Error("postgres exited"))).toBe("postgres exited");
  });
