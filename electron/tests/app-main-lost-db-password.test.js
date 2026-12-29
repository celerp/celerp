// Copyright (c) 2026 Noah Severs
// SPDX-License-Identifier: BUSL-1.1
//
// Windows: for an account name with letters outside ASCII the database is in the user's
// private folder under ProgramData and its password in the user's data folder. When the
// data folder is removed or replaced, Celerp gives the database a new password through
// Postgres's single-user mode and opens the books that are there.
"use strict";

const fs = require("fs");
const os = require("os");
const path = require("path");
const childProcessReal = require("child_process");
const { loadAppMain } = require("./app-main-loader.lib");

const LOST = "3f".repeat(24);

let root;
const programData = process.env.ProgramData;
beforeEach(() => {
  root = fs.mkdtempSync(path.join(os.tmpdir(), "celerp-lost-pw-"));
  process.env.ProgramData = root;
  for (const level of ["log", "error"]) jest.spyOn(console, level).mockImplementation(() => {});
});
afterEach(() => {
  jest.restoreAllMocks();
  if (programData === undefined) delete process.env.ProgramData;
  else process.env.ProgramData = programData;
  fs.rmSync(root, { recursive: true, force: true });
});

// A packaged Windows app whose private folder holds a used database that takes only
// `clusterPassword`. `stored` is the content of the password file, null when it is gone;
// `reset(input)` stands in for Postgres's single-user mode. `log` lists what ran.
function installed({ clusterPassword = LOST, stored = null, reset, app = {}, onCheck = () => {}, ...options } = {}) {
  const privateRoot = path.join(root, "Celerp-S-1-5-21-9");
  const cluster = path.join(privateRoot, "postgres");
  const passwordFile = path.join(root, "สมชาย", "celerp-data", "pg-password");
  fs.mkdirSync(cluster, { recursive: true });
  fs.writeFileSync(path.join(cluster, "PG_VERSION"), "17\n");
  fs.writeFileSync(path.join(cluster, "postmaster.opts"), "postgres\n");
  fs.writeFileSync(path.join(cluster, "books"), "the only books");
  if (stored !== null) {
    fs.mkdirSync(path.dirname(passwordFile), { recursive: true });
    fs.writeFileSync(passwordFile, stored);
  }
  const db = { password: clusterPassword };
  const log = [];
  const spawnSync = jest.fn((command, args, spawnOptions) => {
    if (args.includes("--private-dir")) return { status: 0, stdout: `${privateRoot}\n`, stderr: "" };
    if (args.includes("--single")) {
      log.push("reset");
      if (reset) return reset(spawnOptions.input);
      db.password = spawnOptions.input.match(/^ALTER ROLE celerp PASSWORD '([0-9a-f]{48})';\n$/)[1];
      return { status: 0, stdout: "", stderr: "" };
    }
    onCheck(args, spawnOptions);
    return { status: 1, stdout: "", stderr: "" };
  });
  const execFile = (command, args, _options, done) => { log.push(`pg_ctl ${args[0]}`); done(null); };
  class Embedded {
    constructor(given) { this.options = given; this.process = { exitCode: 0, signalCode: null }; }
    initialise() { log.push("initialise"); }
    async start() { log.push("start"); }
    getPgClient() {
      return {
        connect: async () => {
          if (this.options.password !== db.password) {
            throw Object.assign(new Error('password authentication failed for user "celerp"'), { code: "28P01" });
          }
          log.push("connected");
        },
        query: async () => {},
        end: async () => {},
      };
    }
  }
  const main = loadAppMain({
    platform: "win32", resourcesPath: root, ...options,
    app: { isPackaged: true, getPath: () => path.join(root, "สมชาย"), ...app },
    extraFakes: { child_process: { ...childProcessReal, spawnSync, execFile, execFileSync: () => "standard" } },
  });
  const books = () => fs.readFileSync(path.join(cluster, "books"), "utf8");
  return { main, start: () => main.startPostgres(Embedded, 5), Embedded, db, log, cluster, passwordFile, spawnSync, books };
}

test.each([
  ["removed", null],
  ["replaced by another one", "a1".repeat(24)],
])("the books open when the data folder with the password was %s", async (_name, stored) => {
  const pc = installed({ stored });
  await pc.start();

  expect(pc.log).toEqual(["start", "pg_ctl stop", "reset", "start", "connected"]);
  expect(pc.books()).toBe("the only books");
  expect(fs.readFileSync(pc.passwordFile, "utf8")).toBe(pc.db.password);
  expect(["celerp", LOST, stored]).not.toContain(pc.db.password);
  const [command, args] = pc.spawnSync.mock.calls.find((call) => call[1].includes("--single"));
  expect(path.basename(command)).toBe("postgres.exe");
  expect(args).toEqual(["--single", "-D", pc.cluster, "postgres"]);

  pc.log.length = 0;
  await pc.start();
  expect(pc.log).toEqual(["start", "connected"]);
});

test.each([
  ["with its own password", LOST, LOST],
  ["from before each installation had its own password", "celerp", null],
])("a database %s opens as it is", async (_name, clusterPassword, stored) => {
  const pc = installed({ clusterPassword, stored });
  await pc.start();
  expect(pc.log).toEqual(["start", "connected"]);
  expect(pc.db.password).toBe(clusterPassword);
  expect(fs.existsSync(pc.passwordFile)).toBe(stored !== null);
});

test("a reset that fails keeps the books, stores no password and says what to do", async () => {
  const pc = installed({ reset: () => ({ status: 1, stdout: "", stderr: "FATAL:  could not open file" }) });
  const error = await pc.start().catch((e) => e);
  expect(error.message).toContain(`Celerp's database in ${pc.cluster} could not start. Nothing in it was changed or removed.`);
  expect(error.message).toContain("keep that folder as it is");
  expect(error.message).toContain("could not open file");
  expect(pc.books()).toBe("the only books");
  expect(fs.existsSync(pc.passwordFile)).toBe(false);
});

test("a database that refuses the new password too is reset once, not over and over", async () => {
  const pc = installed({ reset: () => ({ status: 0, stdout: "", stderr: "" }) });
  await expect(pc.start()).rejects.toThrow(/keep that folder as it is.*password authentication failed/);
  expect(pc.log.filter((step) => step === "reset")).toHaveLength(1);
});

test("the rest of the start uses the new password", async () => {
  let boot;
  const checked = [];
  const window = () => new Proxy(function () {}, { get: (_t, key) => (key === "then" ? undefined : window()), apply: () => Promise.resolve() });
  const pc = installed({
    app: { whenReady: () => ({ then: (fn) => { boot = fn; return { catch: () => {} }; } }), getLocale: () => "en", exit: () => {} },
    BrowserWindow: function BrowserWindow() { return window(); },
    dialog: { showMessageBox: async () => ({ response: 0 }), showMessageBoxSync: () => 0, showErrorBox: () => {} },
    onCheck: (args, options) => checked.push(JSON.stringify([args, options])),
  });
  // Hands the app the database package; this start fails before it does anything.
  await expect(pc.main.startPostgres(class { constructor() { throw new Error("handed over"); } }, 5)).rejects.toThrow("handed over");
  await expect(pc.main.startPostgres(pc.Embedded, 5)).resolves.toBeUndefined();
  pc.db.password = LOST;
  fs.rmSync(path.dirname(pc.passwordFile), { recursive: true });

  await boot();

  expect(pc.db.password).not.toBe(LOST);
  const withAddress = checked.filter((call) => call.includes("postgresql+asyncpg://"));
  expect(withAddress).not.toHaveLength(0);
  for (const call of withAddress) expect(call).toContain(`celerp:${pc.db.password}@`);
});
