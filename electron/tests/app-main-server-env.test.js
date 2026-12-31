// Copyright (c) 2026 Noah Severs
// SPDX-License-Identifier: BUSL-1.1
//
// The API and UI servers are separate processes that share files in the data folder
// (the outcome of a failed System Recovery, the notice after a restore, the module
// catalog cache). Both must be told where that folder is.

"use strict";

const fs = require("fs");
const os = require("os");
const path = require("path");
const { EventEmitter } = require("events");
const { loadAppMain } = require("./app-main-loader.lib");

test("the UI server is given the same data folder as the API server",
  async function test_the_ui_server_is_given_the_same_data_folder_as_the_api_server() {
    const userData = fs.mkdtempSync(path.join(os.tmpdir(), "celerp-env-"));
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
    await expect(startServer("ui", "postgresql://db", {})).rejects.toThrow("test boundary");

    const dataDir = path.join(userData, "celerp-data");
    expect(envs.api.CELERP_DATA_DIR).toBe(dataDir);
    expect(envs.ui.CELERP_DATA_DIR).toBe(dataDir);
    // No bundled PostgreSQL was started here: the database is one the user runs.
    expect(envs.api.CELERP_DB_BUNDLED).toBe("");
  });

test("both servers are told they run in the desktop app",
  async function test_both_servers_get_the_desktop_channel() {
    const userData = fs.mkdtempSync(path.join(os.tmpdir(), "celerp-env-"));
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
    await expect(startServer("ui", "postgresql://db", {})).rejects.toThrow("test boundary");

    expect(envs.api.CELERP_INSTALL_CHANNEL).toBe("electron");
    expect(envs.ui.CELERP_INSTALL_CHANNEL).toBe("electron");
  });

test("both servers are given the address the API listens on",
  async function test_both_servers_get_the_address_of_the_api() {
    const started = {};
    const childProcess = {
      execFileSync: () => "",
      spawn: (bin, args, opts) => {
        started[args.includes("ui.app:app") ? "ui" : "api"] = { args, env: opts.env };
        const server = Object.assign(new EventEmitter(), { stdout: new EventEmitter(), stderr: new EventEmitter() });
        setImmediate(() => server.emit("error", new Error("test boundary")));
        return server;
      },
    };
    const { startServer } = loadAppMain({
      app: { getPath: () => fs.mkdtempSync(path.join(os.tmpdir(), "celerp-env-")) },
      extraFakes: { child_process: childProcess },
    });

    await expect(startServer("api", "postgresql://db", {})).rejects.toThrow("test boundary");
    await expect(startServer("ui", "postgresql://db", {})).rejects.toThrow("test boundary");

    const port = started.api.args[started.api.args.indexOf("--port") + 1];
    expect(started.api.env.API_URL).toBe(`http://127.0.0.1:${port}`);
    expect(started.ui.env.API_URL).toBe(started.api.env.API_URL);
  });

// A server process that starts and keeps running, printing nothing.
function runningServer() {
  return Object.assign(new EventEmitter(), { stdout: new EventEmitter(), stderr: new EventEmitter(), exitCode: null });
}

// Stands in for Node's http: each request is answered with `statusAt()`, or refused when that is null.
function fakeHttp(statusAt, seen = []) {
  return {
    get: (url, opts, onResponse) => {
      seen.push(String(url));
      const req = Object.assign(new EventEmitter(), { destroy: () => {} });
      const status = statusAt();
      Promise.resolve().then(() => (status === null
        ? req.emit("error", new Error("refused"))
        : onResponse({ statusCode: status, resume: () => {} })));
      return req;
    },
  };
}

describe("waiting for the UI server", () => {
  beforeEach(() => jest.useFakeTimers());
  afterEach(() => jest.useRealTimers());

  function startUi(statusAt, { api = null, ui = runningServer(), seen } = {}) {
    const loaded = loadAppMain({
      app: { getPath: () => fs.mkdtempSync(path.join(os.tmpdir(), "celerp-env-")) },
      extraFakes: {
        child_process: { execFileSync: () => "", spawn: () => ui },
        http: fakeHttp(statusAt, seen),
        // the copy that runs on this test's clock
        "./api-wait": require("../api-wait"),
      },
    });
    loaded.setServices(api, null, null);
    const result = { state: "waiting" };
    loaded.startServer("ui", "postgresql://db", {}).then(
      () => { result.state = "ready"; },
      (e) => { result.state = "rejected"; result.error = e.message; },
    );
    return result;
  }

  test("a live UI server that answers after 45 seconds is still waited for",
    async function test_a_slow_ui_server_is_waited_for() {
      const answersAt = Date.now() + 45 * 1000;
      const seen = [];
      const r = startUi(() => (Date.now() >= answersAt ? 200 : null), { seen });
      await jest.advanceTimersByTimeAsync(40 * 1000);
      expect(r.state).toBe("waiting");
      await jest.advanceTimersByTimeAsync(10 * 1000);
      expect(r.state).toBe("ready");
      expect(seen[0]).toBe("http://127.0.0.1:9/health");
    });

  test("a program that holds the port but does not give the UI's health answer is not the UI",
    async function test_another_listener_is_not_the_ui() {
      const ui = runningServer();
      const r = startUi(() => 404, { ui });
      await jest.advanceTimersByTimeAsync(5 * 1000);
      expect(r.state).toBe("waiting");
      ui.exitCode = 1;
      ui.emit("exit", 1);   // the UI could not take the port
      await jest.advanceTimersByTimeAsync(1000);
      expect(r.state).toBe("rejected");
      expect(r.error).toContain("ui.log");
    });

  test("a UI server that could not start stops the wait for it",
    async function test_a_ui_server_that_could_not_start_stops_the_wait() {
      const ui = runningServer();
      const seen = [];
      const r = startUi(() => null, { ui, seen });
      ui.emit("error", new Error("could not start"));
      await jest.advanceTimersByTimeAsync(1000);
      expect(r).toEqual({ state: "rejected", error: "could not start" });
      const afterFailure = seen.length;
      await jest.advanceTimersByTimeAsync(60 * 1000);
      expect(seen.length).toBe(afterFailure);
    });

  test("an API that stops while the UI server starts ends the wait and is named",
    async function test_an_api_that_stops_ends_the_wait_for_the_ui() {
      const api = runningServer();
      const r = startUi(() => 503, { api });
      await jest.advanceTimersByTimeAsync(5 * 1000);
      expect(r.state).toBe("waiting");
      api.exitCode = 1;
      await jest.advanceTimersByTimeAsync(1000);
      expect(r.state).toBe("rejected");
      expect(r.error).toContain("api.log");
    });
});

test("the UI server is never given the API server's port",
  async function test_the_two_ports_are_different() {
    const offered = [5001, 5001, 5002];
    const net = {
      ...require("net"),
      createServer: () => Object.assign(new EventEmitter(), {
        listen: (port, host, ready) => setImmediate(ready),
        address: () => ({ port: offered.shift() }),
        close: (done) => setImmediate(done),
      }),
    };
    const { getFreePort } = loadAppMain({ extraFakes: { net } });
    const api = await getFreePort();
    expect([api, await getFreePort(api)]).toEqual([5001, 5002]);
  });

// A full disk, or a session secret this account may not read, stops the server before
// its process exists. The failure must reach the caller, which shows it and quits.
test.each(["api", "ui"])("a session secret that cannot be read ends the start of the %s server",
  async function test_an_unreadable_secret_ends_the_start(which) {
    const userData = fs.mkdtempSync(path.join(os.tmpdir(), "celerp-env-"));
    // a folder in its place: unreadable as a file for every account, root included
    fs.mkdirSync(path.join(userData, "celerp-data", ".jwt_secret"), { recursive: true });
    const spawn = jest.fn();
    const { startServer } = loadAppMain({
      app: { getPath: () => userData }, extraFakes: { child_process: { execFileSync: () => "", spawn } },
    });
    await expect(startServer(which, "postgresql://db", {})).rejects.toThrow("EISDIR");
    expect(spawn).not.toHaveBeenCalled();
  });

test("a session secret a full disk left empty is made again",
  async function test_an_empty_secret_is_made_again() {
    const userData = fs.mkdtempSync(path.join(os.tmpdir(), "celerp-env-"));
    const secretFile = path.join(userData, "celerp-data", ".jwt_secret");
    fs.mkdirSync(path.dirname(secretFile), { recursive: true });
    fs.writeFileSync(secretFile, "");
    let secret;
    const spawn = (bin, args, opts) => {
      secret = opts.env.JWT_SECRET;
      const server = runningServer();
      setImmediate(() => server.emit("error", new Error("test boundary")));
      return server;
    };
    const { startServer } = loadAppMain({
      app: { getPath: () => userData }, extraFakes: { child_process: { execFileSync: () => "", spawn } },
    });
    await expect(startServer("api", "postgresql://db", {})).rejects.toThrow("test boundary");
    expect(secret).toMatch(/^[0-9a-f]{64}$/);
    expect(fs.readFileSync(secretFile, "utf8")).toBe(secret);
  });

test("a full disk that stops a server's log does not stop the app",
  async function test_a_failed_log_write_does_not_stop_the_app() {
    const log = Object.assign(new EventEmitter(), { write: () => {}, end: () => {} });
    const spawn = () => {
      const server = runningServer();
      setImmediate(() => server.emit("error", new Error("test boundary")));
      return server;
    };
    const { startServer } = loadAppMain({
      app: { getPath: () => fs.mkdtempSync(path.join(os.tmpdir(), "celerp-env-")) },
      extraFakes: { child_process: { execFileSync: () => "", spawn }, fs: { ...fs, createWriteStream: () => log } },
    });
    await expect(startServer("api", "postgresql://db", {})).rejects.toThrow("test boundary");
    expect(() => log.emit("error", new Error("ENOSPC: no space left on device, write"))).not.toThrow();
  });
