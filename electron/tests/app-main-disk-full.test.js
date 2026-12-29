// Copyright (c) 2026 Noah Severs
// SPDX-License-Identifier: BUSL-1.1
//
// A start on a full disk says so and what to do, whichever step runs out of space.
"use strict";

const fs = require("fs");
const os = require("os");
const path = require("path");
const { EventEmitter } = require("events");
const { loadAppMain } = require("./app-main-loader.lib");

const NO_SPACE = "could not write to file: No space left on device\n";
const FULL = /^The disk is full, so Celerp cannot run\. Free some space on the drive that holds (.*), then start Celerp again/;
const FULL_SOMEWHERE = /^The disk is full, so Celerp cannot run\. Free some space, then start Celerp again/;

let root;
beforeEach(() => {
  root = fs.mkdtempSync(path.join(os.tmpdir(), "celerp-full-"));
  for (const level of ["log", "error"]) jest.spyOn(console, level).mockImplementation(() => {});
});
afterEach(() => {
  jest.restoreAllMocks();
  fs.rmSync(root, { recursive: true, force: true });
});

const load = (options = {}) => loadAppMain({ ...options, app: { getPath: () => root, ...options.app } });

// The database package, whose setup or start fails as `fail(options)` says.
function embedded({ initialise = async () => {}, start = async () => {} }) {
  return class {
    constructor(options) { this.options = options; this.process = { exitCode: 1 }; }
    initialise() { return initialise(this.options); }
    start() { return start(this.options); }
  };
}

const folderNamed = async (promise) => {
  const error = await promise.then(() => null, (e) => e);
  expect(error?.message).toMatch(FULL);
  return error.message.match(FULL)[1];
};

test("first setup on Linux and macOS: the reason comes from what initdb printed", async () => {
  let dataDir;
  const Embedded = embedded({ initialise: async (options) => {
    dataDir = options.databaseDir;
    options.onLog(`initdb: error: ${NO_SPACE}`);
    throw "Postgres init script exited with code 1.";
  } });
  expect(await folderNamed(load({ platform: "linux" }).startPostgres(Embedded, 1))).toBe(dataDir);
});

test("first setup on Linux and macOS: a file that could not be written names no drive", async () => {
  const Embedded = embedded({ initialise: async () => {
    throw Object.assign(new Error("ENOSPC: no space left on device, write"), { code: "ENOSPC" });
  } });
  await expect(load({ platform: "linux" }).startPostgres(Embedded, 1)).rejects.toThrow(FULL_SOMEWHERE);
});

test("first setup on Linux and macOS: any other failure keeps its own error", async () => {
  const Embedded = embedded({ initialise: async () => { throw "Postgres init script exited with code 1."; } });
  await expect(load({ platform: "linux" }).startPostgres(Embedded, 1)).rejects.toBe("Postgres init script exited with code 1.");
});

test("first setup on Windows: the reason is known although the log could not be written", async () => {
  const append = jest.spyOn(fs, "appendFileSync").mockImplementation(() => { throw new Error("ENOSPC"); });
  const spawn = () => {
    const proc = Object.assign(new EventEmitter(), { stdout: new EventEmitter(), stderr: new EventEmitter() });
    setImmediate(() => { proc.stderr.emit("data", Buffer.from(`initdb: error: ${NO_SPACE}`)); proc.emit("close", 1); });
    return proc;
  };
  const app = load({ platform: "win32", resourcesPath: root, app: { isPackaged: true },
                     extraFakes: { child_process: { ...require("child_process"), spawn } } });
  expect(await folderNamed(app.startPostgres(embedded({}), 1))).toContain(root);
  expect(append).toHaveBeenCalled();
});

test.each(["linux", "win32"])("a later start of an existing database on %s", async (platform) => {
  let dataDir;
  const initialise = jest.fn();
  class Existing extends embedded({ initialise, start: async (options) => {
    options.onLog(`FATAL:  could not write lock file "postmaster.pid": ${NO_SPACE}`);
    throw undefined;
  } }) {
    constructor(options) {
      super(options);
      dataDir = options.databaseDir;
      fs.writeFileSync(path.join(dataDir, "PG_VERSION"), "17\n");
    }
  }
  expect(await folderNamed(load({ platform }).startPostgres(Existing, 1))).toBe(dataDir);
  expect(initialise).not.toHaveBeenCalled();
});

describe("the other steps", () => {
  async function shown(message, { bundled = true } = {}) {
    const showErrorBox = jest.fn();
    const app = load({ dialog: { showErrorBox } });
    if (bundled) app.setServices(null, null, {});
    await app.failAndQuit("Celerp failed to start", new Error(message));
    return showErrorBox.mock.calls[0]?.[1];
  }

  test.each([
    ["module files", "ENOSPC: no space left on device, copyfile 'a' -> 'b'"],
    ["the API", "API process exited (code 1). Full log: api.log\nOSError: [Errno 28] No space left on device"],
  ])("%s: the drive is not known, so none is named", async (_step, message) => {
    expect(await shown(message)).toMatch(FULL_SOMEWHERE);
  });

  test("migration: the database ran out of space, so its folder is named", async () => {
    const message = "Command failed: python\npsycopg2.errors.DiskFull: could not extend file: No space left on device";
    expect((await shown(message)).match(FULL)?.[1]).toBe(path.join(root, "celerp-data", "postgres"));
  });

  test("a full disk on another database server is not called this computer's", async () => {
    const message = "psycopg2.errors.DiskFull: could not extend file: No space left on device";
    expect(await shown(message, { bundled: false })).toBe(message);
  });
});
