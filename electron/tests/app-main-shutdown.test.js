// Copyright (c) 2026 Noah Severs
// SPDX-License-Identifier: BUSL-1.1
//
// Every way the app exits (quitting, a stop signal, installing an update, a full
// relaunch) stops the real servers and then the database, once, before the app exits.

"use strict";

const path = require("path");
const { EventEmitter } = require("events");
const { spawn } = require("child_process");
const { loadAppMain } = require("./app-main-loader.lib");

function server() {
  const child = spawn(process.execPath, ["-e", "console.log('ready'); setInterval(() => {}, 1000);"],
    { stdio: ["ignore", "pipe", "ignore"] });
  return new Promise((resolve) => child.stdout.once("data", () => resolve(child)));
}

function alive(child) {
  try { process.kill(child.pid, 0); return true; } catch { return false; }
}

async function until(condition) {
  const deadline = Date.now() + 10000;
  while (!condition()) {
    if (Date.now() > deadline) throw new Error("timed out");
    await new Promise((resolve) => setTimeout(resolve, 20));
  }
}

const started = [];
const signalListeners = { SIGTERM: process.listeners("SIGTERM"), SIGINT: process.listeners("SIGINT") };
afterEach(() => {
  for (const child of started.splice(0)) if (alive(child)) child.kill("SIGKILL");
  for (const [signal, before] of Object.entries(signalListeners)) {
    for (const fn of process.listeners(signal)) if (!before.includes(fn)) process.removeListener(signal, fn);
  }
});

// Loads app-main with a fake Electron app whose quit() emits before-quit as
// Electron does, and exits only when no handler holds it.
// `process` is the database process as the app last saw it (undefined: not known); every
// pg_ctl run is logged as "pg_ctl <command> <data folder name>".
async function running({ stopDatabase = async () => {}, process: dbProcess } = {}) {
  const events = {};
  const log = [];
  const child_process = { ...require("child_process"), execFile: jest.fn((bin, args, opts, done) => {
    log.push(`${path.basename(bin, ".exe")} ${args[0]} ${path.basename(args[args.indexOf("-D") + 1])}`);
    setImmediate(() => done(null, "", ""));
  }) };
  const app = {
    on: (event, fn) => { (events[event] ||= []).push(fn); },
    relaunch: jest.fn(() => log.push("relaunch")),
    quit: jest.fn(() => {
      let held = false;
      for (const fn of events["before-quit"] || []) fn({ preventDefault: () => { held = true; } });
      if (!held) log.push("exit");
    }),
  };
  const loaded = loadAppMain({ app, extraFakes: { child_process } });
  const [api, ui] = await Promise.all([server(), server()]);
  started.push(api, ui);
  const database = {
    process: dbProcess,
    stop: jest.fn(async () => {
      log.push(`database stop (servers alive: ${alive(api) || alive(ui)})`);
      await stopDatabase();
    }),
  };
  loaded.setServices(api, ui, database);
  return { ...loaded, app, api, ui, database, log, child_process };
}

test("quitting again while the app is stopping stops everything once, then exits",
  async function test_repeated_quits_stop_once_and_exit() {
    const { app, api, ui, database, log } = await running();
    app.quit();
    app.quit();
    expect(log).toEqual([]);
    await until(() => log.includes("exit"));
    app.quit();
    expect([alive(api), alive(ui)]).toEqual([false, false]);
    expect(database.stop).toHaveBeenCalledTimes(1);
    expect(log).toEqual(["pg_ctl stop postgres", "database stop (servers alive: false)", "exit", "exit"]);
  });

test("a stop signal, even repeated, runs the same shutdown before the app exits",
  async function test_stop_signals_shut_down_before_exit() {
    const { api, ui, database, log } = await running();
    process.emit("SIGTERM");
    process.emit("SIGINT");
    process.emit("SIGTERM");
    await until(() => log.includes("exit"));
    expect([alive(api), alive(ui)]).toEqual([false, false]);
    expect(database.stop).toHaveBeenCalledTimes(1);
    expect(log).toEqual(["pg_ctl stop postgres", "database stop (servers alive: false)", "exit"]);
  });

test("a database that fails to stop does not keep the app from exiting",
  async function test_failed_database_stop_still_exits() {
    const errors = jest.spyOn(console, "error").mockImplementation(() => {});
    try {
      const { app, api, log } = await running({ stopDatabase: async () => { throw new Error("pg stop failed"); } });
      app.quit();
      await until(() => log.includes("exit"));
      expect(alive(api)).toBe(false);
      expect(errors).toHaveBeenCalledWith("[shutdown] database stop failed: pg stop failed");
    } finally {
      errors.mockRestore();
    }
  });

test("installing an update hands over to the installer only after everything has stopped",
  async function test_install_update_waits_for_shutdown() {
    const { app, listeners, updater, api, ui, database, log } = await running();
    updater.quitAndInstall = jest.fn(() => { log.push("install"); app.quit(); });
    // Restart to install hands over only a downloaded update.
    updater.emit("update-downloaded", { version: "2.8.1" });
    listeners["install-update"]();
    await until(() => log.includes("exit"));
    expect([alive(api), alive(ui)]).toEqual([false, false]);
    expect(database.stop).toHaveBeenCalledTimes(1);
    expect(updater.quitAndInstall).toHaveBeenCalledWith(false);
    expect(log).toEqual(["pg_ctl stop postgres", "database stop (servers alive: false)", "install", "exit"]);
  });

test("a full relaunch stops everything before the app exits and starts again",
  async function test_full_relaunch_waits_for_shutdown() {
    const { listeners, api, ui, database, log } = await running();
    listeners["restart-app"]();
    await until(() => log.includes("exit"));
    expect([alive(api), alive(ui)]).toEqual([false, false]);
    expect(database.stop).toHaveBeenCalledTimes(1);
    expect(log).toEqual(["relaunch", "pg_ctl stop postgres", "database stop (servers alive: false)", "exit"]);
  });

test("a database whose start failed is still stopped on its own data folder before the app exits",
  async function test_failed_start_database_stopped_by_pg_ctl() {
    // The process the app started has exited, but the cluster it started may not have.
    const { app, database, log } = await running({ process: { exitCode: 1, signalCode: null } });
    app.quit();
    await until(() => log.includes("exit"));
    expect(log).toEqual(["pg_ctl stop postgres", "exit"]);
    expect(database.stop).not.toHaveBeenCalled();
  });

test("a database pg_ctl could not stop is ended through the process the app started",
  async function test_pg_ctl_failure_falls_back_to_the_process() {
    const errors = jest.spyOn(console, "error").mockImplementation(() => {});
    try {
      const { app, database, log, child_process } = await running({ process: { exitCode: null, signalCode: null } });
      child_process.execFile.mockImplementation((bin, args, opts, done) => {
        log.push("pg_ctl failed");
        setImmediate(() => done(new Error("pg_ctl: could not send stop signal")));
      });
      app.quit();
      await until(() => log.includes("exit"));
      expect(log).toEqual(["pg_ctl failed", "database stop (servers alive: false)", "exit"]);
      expect(database.stop).toHaveBeenCalledTimes(1);
      expect(errors).toHaveBeenCalledWith("[shutdown] pg_ctl stop failed: pg_ctl: could not send stop signal");
    } finally {
      errors.mockRestore();
    }
  });

test("a failed start keeps its error window open: the app quits only once the user closes it",
  async function test_failed_start_quits_after_the_error_window_closes() {
    const net = require("net");
    const closedPort = await new Promise((resolve) => {
      const srv = net.createServer().listen(0, "127.0.0.1", () => { const { port } = srv.address(); srv.close(() => resolve(port)); });
    });
    const env = { CELERP_DEV_MODE: process.env.CELERP_DEV_MODE, DEV_API_PORT: process.env.DEV_API_PORT };
    Object.assign(process.env, { CELERP_DEV_MODE: "1", DEV_API_PORT: String(closedPort) });
    const windows = [];
    const quit = jest.fn();
    try {
      loadAppMain({
        app: { whenReady: () => Promise.resolve(), quit },
        dialog: { showErrorBox: jest.fn() },
        BrowserWindow: function BrowserWindow(opts) {
          const win = Object.assign(new EventEmitter(), { title: opts.title, loadURL: () => {} });
          windows.push(win);
          return win;
        },
        extraFakes: { child_process: { ...require("child_process"), execFile: jest.fn() } },
      });
      await until(() => windows.some((w) => w.title === "Celerp failed to start"));
      await new Promise((resolve) => setTimeout(resolve, 50));
      expect(quit).not.toHaveBeenCalled();
      windows.find((w) => w.title === "Celerp failed to start").emit("closed");
      await until(() => quit.mock.calls.length > 0);
    } finally {
      for (const [k, v] of Object.entries(env)) { if (v === undefined) delete process.env[k]; else process.env[k] = v; }
    }
  });
