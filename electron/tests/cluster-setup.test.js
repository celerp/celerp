// Copyright (c) 2026 Noah Severs
// SPDX-License-Identifier: BUSL-1.1
//
// The first database setup, on every OS, either completes or leaves nothing behind:
// initdb writes into a separate folder that is moved into place only when it
// succeeds, so a setup cut short is simply run again on the next start and a
// folder holding someone's data, or one Celerp did not make, is never deleted.
"use strict";

const fs = require("fs");
const os = require("os");
const path = require("path");
const { DataDirUnreadable, initialiseClusterOnce, postgresPaths } = require("../cluster-setup");

function dataDirIn(root = fs.mkdtempSync(path.join(os.tmpdir(), "celerp-pg-"))) {
  const dataDir = path.join(root, "pg");
  fs.mkdirSync(dataDir);
  return dataDir;
}

// A finished cluster: initdb writes the postgres database (OID 5) last.
function finishedCluster(target) {
  for (const oid of ["1", "4", "5"]) fs.mkdirSync(path.join(target, "base", oid), { recursive: true });
  fs.writeFileSync(path.join(target, "PG_VERSION"), "17\n");
}

// Stands in for initdb: fills the folder it is given like a finished cluster.
const goodInitdb = jest.fn(async (target) => finishedCluster(target));

// What a release that ran initdb straight into the data folder left when the
// setup was cut off: some of initdb's own files and no postgres database.
function cutOffInPlace(dataDir, { version = true } = {}) {
  fs.mkdirSync(path.join(dataDir, "base", "1"), { recursive: true });
  fs.mkdirSync(path.join(dataDir, "pg_wal"), { recursive: true });
  fs.mkdirSync(path.join(dataDir, "global"), { recursive: true });
  fs.writeFileSync(path.join(dataDir, "base", "1", "1259"), "partial");
  fs.writeFileSync(path.join(dataDir, "postgresql.conf"), "partial");
  fs.writeFileSync(path.join(dataDir, "pg_hba.conf"), "partial");
  if (version) fs.writeFileSync(path.join(dataDir, "PG_VERSION"), "17\n");
}

beforeEach(() => goodInitdb.mockClear());

test("a first start sets the cluster up and moves it into place", async () => {
  const dataDir = dataDirIn();
  await expect(initialiseClusterOnce({ dataDir, runInitdb: goodInitdb })).resolves.toBe(true);
  expect(goodInitdb).toHaveBeenCalledWith(`${dataDir}.init`);
  expect(fs.readFileSync(path.join(dataDir, "PG_VERSION"), "utf8")).toBe("17\n");
  expect(fs.existsSync(`${dataDir}.init`)).toBe(false);
});

test("the data folder not existing yet is fine", async () => {
  const dataDir = dataDirIn();
  fs.rmdirSync(dataDir);
  await initialiseClusterOnce({ dataDir, runInitdb: goodInitdb });
  expect(fs.existsSync(path.join(dataDir, "PG_VERSION"))).toBe(true);
});

test.each([
  ["a finished cluster", (dataDir) => finishedCluster(dataDir)],
  ["a cluster holding an app database", (dataDir) => {
    cutOffInPlace(dataDir);
    fs.mkdirSync(path.join(dataDir, "base", "16384"));
  }],
])("%s is left alone", async (_name, make) => {
  const dataDir = dataDirIn();
  make(dataDir);
  const before = fs.readdirSync(dataDir).sort();
  await expect(initialiseClusterOnce({ dataDir, runInitdb: goodInitdb })).resolves.toBe(false);
  expect(goodInitdb).not.toHaveBeenCalled();
  expect(fs.readdirSync(dataDir).sort()).toEqual(before);
});

test("a failed setup rejects, leaves the data folder as it was and cleans up after itself", async () => {
  const dataDir = dataDirIn();
  const failure = new Error("initdb exited with code 1");
  const badInitdb = async (target) => {
    fs.mkdirSync(target, { recursive: true });
    fs.writeFileSync(path.join(target, "half-written"), "");
    throw failure;
  };
  await expect(initialiseClusterOnce({ dataDir, runInitdb: badInitdb })).rejects.toBe(failure);
  expect(fs.readdirSync(dataDir)).toEqual([]);
  expect(fs.readdirSync(path.dirname(dataDir))).toEqual(["pg"]);
});

// Starts a setup whose initdb writes part of a cluster and then never finishes,
// as when the app is closed or the PC switched off during setup.
async function cutShortSetup(dataDir) {
  let reached;
  const started = new Promise((resolve) => { reached = resolve; });
  initialiseClusterOnce({
    dataDir,
    runInitdb: async (target) => {
      fs.mkdirSync(path.join(target, "base", "1"), { recursive: true });
      fs.writeFileSync(path.join(target, "postgresql.conf"), "partial");
      reached();
      await new Promise(() => {});
    },
  });
  await started;
}

test("a setup cut short (app closed or PC switched off) is run again cleanly on the next start", async () => {
  const dataDir = dataDirIn();
  await cutShortSetup(dataDir);
  // The process that was setting up is gone.
  await initialiseClusterOnce({ dataDir, runInitdb: goodInitdb, isRunning: () => false });
  expect(goodInitdb).toHaveBeenCalledTimes(1);
  expect(fs.existsSync(path.join(dataDir, "PG_VERSION"))).toBe(true);
  expect(fs.existsSync(path.join(dataDir, "postgresql.conf"))).toBe(false);
  expect(fs.readdirSync(path.dirname(dataDir))).toEqual(["pg"]);
});

test("initdb is given an empty setup folder made for it, and the owner and lock files go once it is done", async () => {
  const dataDir = dataDirIn();
  const seen = [];
  await initialiseClusterOnce({
    dataDir,
    runInitdb: async (target) => {
      seen.push(fs.readdirSync(target), fs.existsSync(`${target}.owner`), fs.existsSync(`${target}.lock`));
      await goodInitdb(target);
    },
  });
  expect(seen).toEqual([[], true, true]);
  expect(fs.readdirSync(path.dirname(dataDir))).toEqual(["pg"]);
});

test("a setup folder Celerp did not make is never deleted; the user is told what to do", async () => {
  const dataDir = dataDirIn();
  const staging = `${dataDir}.init`;
  fs.mkdirSync(staging);
  fs.writeFileSync(path.join(staging, "something-of-theirs"), "keep me");
  await expect(initialiseClusterOnce({ dataDir, runInitdb: goodInitdb }))
    .rejects.toThrow(new RegExp(`found ${staging.replace(/[\\.]/g, "\\$&")}, which it did not create\\. Move it`));
  expect(goodInitdb).not.toHaveBeenCalled();
  expect(fs.readFileSync(path.join(staging, "something-of-theirs"), "utf8")).toBe("keep me");
  expect(fs.existsSync(`${staging}.lock`)).toBe(false);
});

test("an owner file naming another folder does not make a setup folder deletable", async () => {
  // The setup folder was removed and something else put in its place later.
  const dataDir = dataDirIn();
  const staging = `${dataDir}.init`;
  await cutShortSetup(dataDir);
  fs.rmSync(staging, { recursive: true });
  fs.rmSync(`${staging}.lock`);
  fs.mkdirSync(staging);
  fs.writeFileSync(path.join(staging, "something-of-theirs"), "keep me");
  await expect(initialiseClusterOnce({ dataDir, runInitdb: goodInitdb })).rejects.toThrow(/did not create/);
  expect(fs.readFileSync(path.join(staging, "something-of-theirs"), "utf8")).toBe("keep me");
});

test("an empty setup folder left before its owner file was written is cleared", async () => {
  const dataDir = dataDirIn();
  fs.mkdirSync(`${dataDir}.init`);
  await expect(initialiseClusterOnce({ dataDir, runInitdb: goodInitdb })).resolves.toBe(true);
  expect(fs.existsSync(path.join(dataDir, "PG_VERSION"))).toBe(true);
});

describe("two starts setting up at once", () => {
  const lockOf = (dataDir) => `${dataDir}.init.lock`;

  test("a second start while the first is setting up stops with a message and touches nothing", async () => {
    const dataDir = dataDirIn();
    fs.writeFileSync(lockOf(dataDir), "4242\n");
    await expect(initialiseClusterOnce({ dataDir, runInitdb: goodInitdb, isRunning: (pid) => pid === 4242 }))
      .rejects.toThrow(`Another Celerp start is setting up the database in ${dataDir}. Wait for it`);
    expect(goodInitdb).not.toHaveBeenCalled();
    expect(fs.readFileSync(lockOf(dataDir), "utf8")).toBe("4242\n");
    expect(fs.readdirSync(path.dirname(dataDir)).sort()).toEqual(["pg", "pg.init.lock"]);
  });

  test("a start whose setup is still running keeps its setup folder", async () => {
    const dataDir = dataDirIn();
    await cutShortSetup(dataDir);
    fs.writeFileSync(lockOf(dataDir), "4242\n");
    await expect(initialiseClusterOnce({ dataDir, runInitdb: goodInitdb, isRunning: () => true }))
      .rejects.toThrow(/Another Celerp start/);
    expect(fs.readFileSync(path.join(`${dataDir}.init`, "postgresql.conf"), "utf8")).toBe("partial");
  });

  test.each([
    ["a process that is no longer running", () => false, 0],
    ["a process ID in use for over ten minutes", () => true, 11 * 60 * 1000],
  ])("a lock left by %s is taken over", async (_label, isRunning, ageMs) => {
    const dataDir = dataDirIn();
    fs.writeFileSync(lockOf(dataDir), "4242\n");
    const now = () => Date.now() + ageMs;
    await expect(initialiseClusterOnce({ dataDir, runInitdb: goodInitdb, isRunning, now })).resolves.toBe(true);
    expect(fs.existsSync(lockOf(dataDir))).toBe(false);
  });

  test("two starts taking over the same ended lock never both hold it", async () => {
    // Both judge the lock of an ended start stale; the other takes it over before this one acts.
    const dataDir = dataDirIn();
    fs.writeFileSync(lockOf(dataDir), "4242\n");
    fs.utimesSync(lockOf(dataDir), new Date(Date.now() - 60000), new Date(Date.now() - 60000));
    let release;
    let other;
    let judged = false;
    const isRunning = (pid) => {
      if (pid === 4242 && !judged) { // this start has judged the lock; the other start now takes it
        judged = true;
        const ownPid = Object.getOwnPropertyDescriptor(process, "pid");
        Object.defineProperty(process, "pid", { ...ownPid, value: 9999 }); // the other start's process
        try {
          other = initialiseClusterOnce({
            dataDir, isRunning, runInitdb: (t) => new Promise((r) => { release = () => r(finishedCluster(t)); }) });
        } finally {
          Object.defineProperty(process, "pid", ownPid);
        }
      }
      return pid !== 4242;
    };
    await expect(initialiseClusterOnce({ dataDir, runInitdb: goodInitdb, isRunning }))
      .rejects.toThrow(/Another Celerp start/);
    expect(fs.readFileSync(lockOf(dataDir), "utf8")).toBe("9999\n");
    expect(goodInitdb).not.toHaveBeenCalled();
    release();
    await expect(other).resolves.toBe(true);
    expect(fs.readdirSync(path.dirname(dataDir)).sort()).toEqual(["pg"]);
  });

  test("a lock another start takes while this start looks at it is never held twice", async () => {
    // An ended start left the lock, and another start takes it while this one looks at it: before
    // each filesystem call this start makes on the lock, in turn (among them between reading what
    // the lock says and reading which file it is). Whichever call it lands before, the two never
    // both set up.
    const ENDED = 4242;
    const OTHER = 9999;
    const old = new Date(Date.now() - 11 * 60 * 1000);
    const isRunning = (pid) => pid !== ENDED;
    const ownPid = Object.getOwnPropertyDescriptor(process, "pid");
    const names = ["openSync", "readFileSync", "statSync", "fstatSync", "readSync", "closeSync", "rmSync"];
    let step = 0;
    for (;;) {
      step += 1;
      const dataDir = dataDirIn();
      const lock = lockOf(dataDir);
      fs.writeFileSync(lock, `${ENDED}\n`);
      fs.utimesSync(lock, old, old);
      let calls = 0;
      let inside = false;
      let other = null;
      let release = null;
      let mineSetUp = false;
      const real = Object.fromEntries(names.map((n) => [n, fs[n]]));
      const spies = names.map((n) => jest.spyOn(fs, n).mockImplementation((first, ...a) => {
        if (!inside && (typeof first === "number" || String(first).startsWith(lock)) && ++calls === step) {
          inside = true;
          Object.defineProperty(process, "pid", { ...ownPid, value: OTHER });
          try {
            other = initialiseClusterOnce({ dataDir, isRunning,
              runInitdb: (t) => new Promise((r) => { release = () => r(finishedCluster(t)); }) });
          } finally {
            Object.defineProperty(process, "pid", ownPid);
            inside = false;
          }
        }
        return real[n](first, ...a);
      }));
      let mine;
      try {
        mine = initialiseClusterOnce({ dataDir, isRunning,
          runInitdb: async (t) => { mineSetUp = true; finishedCluster(t); } });
      } finally {
        spies.forEach((spy) => spy.mockRestore());
      }
      await mine.catch((e) => expect(e.message).toMatch(/Another Celerp start/));
      if (release) release();
      if (other) await other.catch((e) => expect(e.message).toMatch(/Another Celerp start|holds files/));
      expect([step, mineSetUp && release !== null]).toEqual([step, false]);
      if (calls < step) break;
    }
    expect(step).toBeGreaterThan(2); // the other start ran before at least one call on the lock
  });

  test("a start stopped after any change of the lock takeover never stops later starts", async () => {
    // A start takes over the lock an ended start left and is stopped right after each change
    // it makes to the lock or a takeover mark, in turn, until a run makes every change. After
    // each stop the next start sets up (at once, or once a half-written file the stopped start
    // left has aged out, as a half-written lock does), and of two next starts, the second
    // running right after each change of the first, exactly one sets up.
    const ENDED = 4242;
    const OTHER = 9999;
    const old = new Date(Date.now() - 11 * 60 * 1000);
    const isRunning = (pid) => pid !== ENDED;
    const ownPid = Object.getOwnPropertyDescriptor(process, "pid");
    const asPid = (pid, fn) => {
      Object.defineProperty(process, "pid", { ...ownPid, value: pid });
      try {
        return fn();
      } finally {
        Object.defineProperty(process, "pid", ownPid);
      }
    };
    class Killed extends Error {}
    // Calls afterChange() after each create, write, flush or removal of a file starting with
    // `prefix`; once it throws Killed that start makes no further change, as an ended process.
    const countChanges = (prefix, afterChange, fn) => {
      const real = { openSync: fs.openSync, writeSync: fs.writeSync, fsyncSync: fs.fsyncSync, rmSync: fs.rmSync };
      const fds = new Set();
      let dead = false;
      const change = (doIt) => {
        if (dead) return undefined;
        const out = doIt();
        try {
          afterChange();
        } catch (e) {
          if (e instanceof Killed) dead = true;
          throw e;
        }
        return out;
      };
      const ours = (p) => String(p).startsWith(prefix);
      const spies = [
        jest.spyOn(fs, "openSync").mockImplementation((p, ...a) => {
          if (!ours(p) || !/[wxa]/.test(a[0] ?? "r")) return real.openSync(p, ...a); // a read changes nothing
          const fd = real.openSync(p, ...a);
          fds.add(fd);
          change(() => fd);
          return fd;
        }),
        jest.spyOn(fs, "writeSync").mockImplementation((fd, ...a) =>
          (fds.has(fd) ? change(() => real.writeSync(fd, ...a)) : real.writeSync(fd, ...a))),
        jest.spyOn(fs, "fsyncSync").mockImplementation((fd) =>
          (fds.has(fd) ? change(() => real.fsyncSync(fd)) : real.fsyncSync(fd))),
        jest.spyOn(fs, "rmSync").mockImplementation((p, ...a) =>
          (ours(p) ? change(() => real.rmSync(p, ...a)) : real.rmSync(p, ...a))),
      ];
      try {
        return fn();
      } finally {
        spies.forEach((spy) => spy.mockRestore());
      }
    };

    // Changes the stopped start made, changes the first next start made, starts that set up.
    const run = async (stopAt, otherAt) => {
      const dataDir = dataDirIn();
      const lock = lockOf(dataDir);
      fs.writeFileSync(lock, `${ENDED}\n`);
      fs.utimesSync(lock, new Date(Date.now() - 60000), new Date(Date.now() - 60000));
      const initdb = jest.fn(async (target) => finishedCluster(target));
      let stopped = 0;
      const stoppedStart = countChanges(lock, () => {
        if (++stopped === stopAt) throw new Killed();
      }, () => asPid(ENDED, () => initialiseClusterOnce({ dataDir, runInitdb: initdb, isRunning })));
      await stoppedStart.catch((e) => { if (!(e instanceof Killed)) throw e; });
      if (stopped < stopAt) return [stopped, 0, 0]; // it made every change and set up
      const dir = path.dirname(dataDir);
      const halfWritten = fs.readdirSync(dir).filter((n) => n.startsWith("pg.init.lock"))
        .map((n) => path.join(dir, n)).filter((f) => fs.readFileSync(f, "utf8") === "");
      if (otherAt < 0) { // the next start alone
        let setUp = await initialiseClusterOnce({ dataDir, runInitdb: initdb, isRunning }).catch(() => false);
        if (!setUp) {
          expect(halfWritten).not.toEqual([]); // refused with nothing half-written
          halfWritten.forEach((f) => fs.utimesSync(f, old, old));
          setUp = await initialiseClusterOnce({ dataDir, runInitdb: initdb, isRunning });
        }
        expect(setUp).toBe(true);
        return [stopped, 0, initdb.mock.calls.length];
      }
      halfWritten.forEach((f) => fs.utimesSync(f, old, old));
      let first = 0;
      let other;
      const firstStart = countChanges(lock, () => {
        if (++first === otherAt) {
          other = asPid(OTHER, () => initialiseClusterOnce({ dataDir, runInitdb: initdb, isRunning }));
        }
      }, () => initialiseClusterOnce({ dataDir, runInitdb: initdb, isRunning }));
      const results = await Promise.allSettled([firstStart, other].filter(Boolean));
      results.filter((r) => r.status === "rejected")
        .forEach((r) => expect(r.reason.message).toMatch(/Another Celerp start/));
      expect(fs.existsSync(path.join(dataDir, "base", "5"))).toBe(true);
      return [stopped, first, initdb.mock.calls.length];
    };

    let stopAt = 0;
    let made;
    do {
      stopAt += 1;
      for (let otherAt = -1; ; otherAt++) {
        const [stopMade, firstMade, setUps] = await run(stopAt, otherAt);
        made = stopMade;
        if (stopMade < stopAt || firstMade < otherAt) break;
        expect([stopAt, otherAt, setUps]).toEqual([stopAt, otherAt, 1]);
      }
    } while (made >= stopAt);
    expect(stopAt).toBeGreaterThan(8); // every change of the takeover was a stop point
  });

  test("a start that finds the setup finished while it waited leaves the cluster alone", async () => {
    const dataDir = dataDirIn();
    let calls = 0;
    const readdirSync = fs.readdirSync;
    const finishedMeanwhile = (p, ...rest) => {
      if (p === path.join(dataDir, "base") && calls++ === 1) finishedCluster(dataDir);
      return readdirSync(p, ...rest);
    };
    const spy = jest.spyOn(fs, "readdirSync").mockImplementation(finishedMeanwhile);
    try {
      await expect(initialiseClusterOnce({ dataDir, runInitdb: goodInitdb })).resolves.toBe(false);
    } finally {
      spy.mockRestore();
    }
    expect(goodInitdb).not.toHaveBeenCalled();
    expect(fs.existsSync(lockOf(dataDir))).toBe(false);
  });
});

test("a data folder holding files but no cluster is never deleted; the user is told what to do", async () => {
  const dataDir = dataDirIn();
  fs.writeFileSync(path.join(dataDir, "something-of-theirs"), "keep me");
  let message = "";
  await initialiseClusterOnce({ dataDir, runInitdb: goodInitdb }).catch((e) => { message = e.message; });
  expect(message).toContain(dataDir);
  expect(message).toMatch(/move/i);
  expect(message).not.toContain("\u2014");
  expect(goodInitdb).not.toHaveBeenCalled();
  expect(fs.readFileSync(path.join(dataDir, "something-of-theirs"), "utf8")).toBe("keep me");
});

test.each([
  ["after initdb wrote PG_VERSION", { version: true }],
  ["before initdb wrote PG_VERSION", { version: false }],
])("a first setup an older release cut off in the data folder %s is moved aside whole, never deleted, and the user told", async (_n, how) => {
  // Older releases ran initdb straight into the data folder. What a cut-off run left there holds
  // no database, but whether base/ or global/ hold something of value cannot be told, so the
  // folder is moved whole beside the data folder and a finished setup takes its place.
  const dataDir = dataDirIn();
  cutOffInPlace(dataDir, how);
  fs.writeFileSync(path.join(dataDir, "base", "1", "16385"), "rows of value");
  fs.writeFileSync(path.join(dataDir, "global", "pg_control"), "control of value");
  const found = filesIn(dataDir);
  const moved = [];
  await expect(initialiseClusterOnce({ dataDir, runInitdb: goodInitdb, onMoved: (m) => moved.push(m) })).resolves.toBe(true);
  expect(goodInitdb).toHaveBeenCalledWith(`${dataDir}.init`);
  expect(fs.readdirSync(path.join(dataDir, "base")).sort()).toEqual(["1", "4", "5"]);
  expect(fs.existsSync(path.join(dataDir, "postgresql.conf"))).toBe(false);
  expect(fs.readdirSync(path.dirname(dataDir)).sort()).toEqual(["pg", "pg.quarantine"]);
  const quarantine = path.join(path.dirname(dataDir), "pg.quarantine");
  expect(moved).toEqual([path.join(quarantine, fs.readdirSync(quarantine)[0])]);
  expect(filesIn(moved[0])).toEqual(found);
});

test("an empty data folder is replaced without moving anything aside", async () => {
  const dataDir = dataDirIn();
  const onMoved = jest.fn();
  await expect(initialiseClusterOnce({ dataDir, runInitdb: goodInitdb, onMoved })).resolves.toBe(true);
  expect(onMoved).not.toHaveBeenCalled();
  expect(fs.readdirSync(path.dirname(dataDir))).toEqual(["pg"]);
});

test("a cut-off setup that gains a database while the new one is made is kept", async () => {
  // Checked again just before the removal: only a folder holding no data is removed.
  const dataDir = dataDirIn();
  cutOffInPlace(dataDir);
  const runInitdb = async (target) => {
    finishedCluster(target);
    fs.mkdirSync(path.join(dataDir, "base", "16384"));
  };
  await expect(initialiseClusterOnce({ dataDir, runInitdb })).resolves.toBe(false);
  expect(fs.existsSync(path.join(dataDir, "base", "16384"))).toBe(true);
  expect(fs.readFileSync(path.join(dataDir, "postgresql.conf"), "utf8")).toBe("partial");
  expect(fs.readdirSync(path.dirname(dataDir))).toEqual(["pg"]);
});

test("a cut-off setup that also holds a file initdb never writes is kept; the user is told what to do", async () => {
  const dataDir = dataDirIn();
  cutOffInPlace(dataDir);
  fs.writeFileSync(path.join(dataDir, "something-of-theirs"), "keep me");
  await expect(initialiseClusterOnce({ dataDir, runInitdb: goodInitdb })).rejects.toThrow(/holds files but no database/);
  expect(goodInitdb).not.toHaveBeenCalled();
  expect(fs.readFileSync(path.join(dataDir, "something-of-theirs"), "utf8")).toBe("keep me");
});

// Postgres on Windows reads its paths in the ANSI code page, so under an account
// named in Thai or Chinese it is run through an ASCII folder private to the user,
// with no reliance on short (8.3) names, which a PC may not make.
// The same case table as tests/test_embedded_pg_manager.py, so the two rules cannot drift apart.
const HOLDS_CLUSTER_CASES = JSON.parse(fs.readFileSync(
  path.join(__dirname, "..", "..", "tests", "fixtures", "holds_cluster_cases.json"), "utf8")).cases;

function filesIn(dir) {
  if (!fs.existsSync(dir)) return {};
  return Object.fromEntries(fs.readdirSync(dir, { recursive: true })
    .filter((n) => fs.lstatSync(path.join(dir, n)).isFile())
    .map((n) => [n, fs.readFileSync(path.join(dir, n), "utf8")]));
}

describe("a data folder holds a cluster by the rule the server shares", () => {
  afterEach(() => jest.restoreAllMocks());

  test.each(HOLDS_CLUSTER_CASES.map((c) => [c.name, c]))("%s", async (_name, c) => {
    const dataDir = path.join(fs.mkdtempSync(path.join(os.tmpdir(), "celerp-pg-")), "pg");
    if (c.folder) {
      fs.mkdirSync(dataDir);
      fs.writeFileSync(path.join(dataDir, "PG_VERSION"), "17\n");
      if (c.base === "file") fs.writeFileSync(path.join(dataDir, "base"), "");
      else if (c.base === "dangling") fs.symlinkSync(path.join(path.dirname(dataDir), "unmounted", "base"), path.join(dataDir, "base"));
      else for (const name of c.base || []) {
        fs.mkdirSync(path.join(dataDir, "base", name), { recursive: true });
        fs.writeFileSync(path.join(dataDir, "base", name, "PG_VERSION"), "17\n");
      }
    }
    const files = filesIn(dataDir);
    if (c.fault) {
      const readdir = fs.readdirSync;
      jest.spyOn(fs, "readdirSync").mockImplementation((dir, ...rest) => {
        if (dir === path.join(dataDir, "base")) throw Object.assign(new Error(`${c.fault}: ${dir}`), { code: c.fault });
        return readdir(dir, ...rest);
      });
    }
    const outcome = initialiseClusterOnce({ dataDir, runInitdb: goodInitdb });
    if (c.holds === "error") {
      await expect(outcome).rejects.toMatchObject({ name: "DataDirUnreadable", dataDir });
      await expect(outcome).rejects.toBeInstanceOf(DataDirUnreadable);
    } else {
      await expect(outcome).resolves.toBe(!c.holds);
    }
    jest.restoreAllMocks();
    if (c.holds === false) {
      expect(fs.readdirSync(path.join(dataDir, "base")).sort()).toEqual(["1", "4", "5"]);
    } else {
      expect(goodInitdb).not.toHaveBeenCalled();
      expect(filesIn(dataDir)).toEqual(files);
      expect(fs.readdirSync(path.dirname(dataDir))).toEqual(["pg"]);
    }
  });
});

describe("postgresPaths", () => {
  const thai = (root) => path.join(root, "\u0e17\u0e14\u0e2a\u0e2d\u0e1a \u6d4b\u8bd5");

  function setup() {
    const root = fs.mkdtempSync(path.join(os.tmpdir(), "celerp-paths-"));
    const user = thai(root);
    const nativeDir = path.join(user, "Programs", "Celerp", "native");
    const clientBinDir = path.join(user, "Programs", "Celerp", "pg-win", "bin");
    fs.mkdirSync(path.join(nativeDir, "bin"), { recursive: true });
    fs.mkdirSync(clientBinDir, { recursive: true });
    const privateDir = path.join(root, "ProgramData", "Celerp-S-1-5-21-1");
    const privateRoot = jest.fn(() => { fs.mkdirSync(privateDir, { recursive: true }); return privateDir; });
    return { root, user, nativeDir, clientBinDir, dataDir: path.join(user, "Roaming", "celerp", "postgres"), privateDir, privateRoot };
  }

  test("ASCII paths are used as they are and no private folder is made", () => {
    const privateRoot = jest.fn();
    const given = { dataDir: "C:\\Users\\celerp user\\pg", nativeDir: "C:\\Program Files\\Celerp\\native", clientBinDir: "C:\\Program Files\\Celerp\\bin" };
    expect(postgresPaths({ ...given, privateRoot })).toEqual({ ...given, privateRoot: null });
    expect(privateRoot).not.toHaveBeenCalled();
  });

  test("program folders outside ASCII are reached through links in the private folder, and a new database is set up there", () => {
    const s = setup();
    const paths = postgresPaths(s);
    expect(paths).toEqual({
      nativeDir: path.join(s.privateDir, "native"),
      clientBinDir: path.join(s.privateDir, "pg-bin"),
      dataDir: path.join(s.privateDir, "postgres"),
      privateRoot: s.privateDir,
    });
    expect(s.privateRoot).toHaveBeenCalledTimes(1);
    expect(fs.realpathSync(path.join(paths.nativeDir, "bin"))).toBe(fs.realpathSync(path.join(s.nativeDir, "bin")));
    expect(fs.realpathSync(paths.clientBinDir)).toBe(fs.realpathSync(s.clientBinDir));
  });

  test("a database that already exists where the app keeps its data stays there", () => {
    const s = setup();
    fs.mkdirSync(s.dataDir, { recursive: true });
    fs.writeFileSync(path.join(s.dataDir, "PG_VERSION"), "17\n");
    expect(postgresPaths(s).dataDir).toBe(s.dataDir);
  });

  test("a link left by an earlier install is pointed at the current one", () => {
    const s = setup();
    const old = path.join(s.root, "old-native");
    fs.mkdirSync(path.join(s.privateDir), { recursive: true });
    fs.mkdirSync(old);
    fs.symlinkSync(old, path.join(s.privateDir, "native"), "junction");
    postgresPaths(s);
    expect(fs.realpathSync(path.join(s.privateDir, "native"))).toBe(fs.realpathSync(s.nativeDir));
    expect(fs.existsSync(old)).toBe(true);
  });

  test("a real folder where a link belongs is left alone and stops the start", () => {
    const s = setup();
    fs.mkdirSync(path.join(s.privateDir, "native"), { recursive: true });
    fs.writeFileSync(path.join(s.privateDir, "native", "keep"), "keep me");
    const native = path.join(s.privateDir, "native");
    expect(() => postgresPaths(s)).toThrow(`Celerp found ${native}, which it did not create. Move it somewhere else`);
    expect(fs.readFileSync(path.join(s.privateDir, "native", "keep"), "utf8")).toBe("keep me");
  });

  test("a private folder whose path is outside ASCII stops the start with its path", () => {
    const s = setup();
    const bad = thai(path.join(s.root, "ProgramData"));
    expect(() => postgresPaths({ ...s, privateRoot: () => bad }))
      .toThrow(`The folder ${bad} for the database has letters outside ASCII.`);
  });
});

// Windows keeps a folder busy for a moment after initdb exits (its last child process,
// an antivirus scan of the new files), and the move into place fails with EPERM.
function heldError(code) {
  return Object.assign(new Error(`${code}: operation not permitted, rename`), { code });
}

test("a folder still held when initdb exits is moved once Windows lets go", async () => {
  const dataDir = dataDirIn();
  const rename = fs.renameSync;
  let refusals = 0;
  const spy = jest.spyOn(fs, "renameSync").mockImplementation((from, to) => {
    if (refusals < 2) { refusals += 1; throw heldError("EPERM"); }
    return rename(from, to);
  });
  try {
    await expect(initialiseClusterOnce({ dataDir, runInitdb: goodInitdb, sleep: async () => {} })).resolves.toBe(true);
  } finally {
    spy.mockRestore();
  }
  expect(refusals).toBe(2);
  expect(fs.readFileSync(path.join(dataDir, "PG_VERSION"), "utf8")).toBe("17\n");
  expect(fs.existsSync(`${dataDir}.init`)).toBe(false);
});

test("a folder held past the wait fails the setup and leaves nothing behind", async () => {
  const dataDir = dataDirIn();
  let clock = 0;
  const spy = jest.spyOn(fs, "renameSync").mockImplementation(() => { throw heldError("EBUSY"); });
  try {
    await expect(initialiseClusterOnce({
      dataDir, runInitdb: goodInitdb, now: () => clock, sleep: async (ms) => { clock += ms; },
    })).rejects.toThrow(/EBUSY/);
  } finally {
    spy.mockRestore();
  }
  expect(clock).toBeGreaterThanOrEqual(60000);
  expect(fs.existsSync(`${dataDir}.init`)).toBe(false);
});

test("a move that fails for another reason is not retried", async () => {
  const dataDir = dataDirIn();
  const sleep = jest.fn(async () => {});
  const spy = jest.spyOn(fs, "renameSync").mockImplementation(() => {
    throw Object.assign(new Error("EXDEV: cross-device link not permitted, rename"), { code: "EXDEV" });
  });
  try {
    await expect(initialiseClusterOnce({ dataDir, runInitdb: goodInitdb, sleep })).rejects.toThrow(/EXDEV/);
  } finally {
    spy.mockRestore();
  }
  expect(sleep).not.toHaveBeenCalled();
});
