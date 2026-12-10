// Copyright (c) 2026 Noah Severs
// SPDX-License-Identifier: BUSL-1.1
//
// The first database setup, on every OS, either completes or leaves nothing behind.
// initdb writes into a separate setup folder next to the data folder, which is
// moved into place only when initdb succeeds. A setup cut short (the app closed,
// the PC switched off) leaves only the setup folder, which the next start clears
// and runs again. Only a setup folder this code made is ever deleted: its identity
// is recorded in an owner file before initdb writes anything into it, and a lock
// file keeps two starts from setting up at the same time. Older releases ran initdb
// straight into the data folder; what a cut-off run left there (initdb's own files,
// no database) is replaced by a finished setup. A setup folder without a matching
// owner file, or a data folder that holds other files but no cluster, stops the
// start with a message saying what to do.
"use strict";

const fs = require("fs");
const path = require("path");

// A lock older than this is not trusted even when its process ID is in use: the
// ID may belong to an unrelated process started since. A real setup takes seconds.
const LOCK_STALE_MS = 10 * 60 * 1000;
// How long a move into place waits for Windows to let go of the new folder.
const HELD_WAIT_MS = 60 * 1000;
const HELD = new Set(["EBUSY", "EPERM", "EACCES"]);

function processIsRunning(pid) {
  try {
    process.kill(pid, 0);
    return true;
  } catch (e) {
    return e.code === "EPERM";
  }
}

/** The identity of a folder: the same folder keeps it, a recreated one does not. */
function folderIdentity(dir) {
  const st = fs.statSync(dir, { bigint: true });
  return `${st.dev}:${st.ino}:${st.birthtimeNs}`;
}

/** Write `body` to `file` and flush it to disk before returning. */
function writeDurably(file, body, flag = "w") {
  const fd = fs.openSync(file, flag);
  try {
    fs.writeSync(fd, body);
    fs.fsyncSync(fd);
  } finally {
    fs.closeSync(fd);
  }
}

// The postgres database's fixed OID (PostgreSQL 15 on), which initdb creates last,
// and the first OID an app database gets. The same rule as embedded_pg._holds_cluster.
const POSTGRES_DB = "5";
const FIRST_USER_OID = 16384;

/**
 * The database folder cannot be read, so whether it holds data is unknown. The message keeps the
 * system's own error for startup-error.log; the start-failure dialog says it in the user's
 * language from `dataDir`.
 */
class DataDirUnreadable extends Error {
  constructor(dataDir, cause) {
    super(cause.message, { cause });
    this.name = "DataDirUnreadable";
    this.dataDir = dataDir;
  }
}

/**
 * `dataDir` holds a cluster initdb finished, or one with an app database in it. Only a base/
 * that does not exist means no cluster: any other error reading it, or a base/ link to a folder
 * that is missing (a disk not mounted), throws DataDirUnreadable, so a folder that may hold data is never deleted.
 */
function holdsCluster(dataDir) {
  const base = path.join(dataDir, "base");
  let names;
  try {
    names = fs.readdirSync(base);
  } catch (error) {
    if (error.code === "ENOENT" && !fs.lstatSync(base, { throwIfNoEntry: false })) return false;
    throw new DataDirUnreadable(dataDir, error);
  }
  return names.some((n) => n === POSTGRES_DB || (/^\d+$/.test(n) && Number(n) >= FIRST_USER_OID));
}

// Every name initdb writes at the top of a data folder.
const INITDB_ENTRY = /^(PG_VERSION|base|global|pg_[a-z_]+(\.conf)?|postgresql(\.auto)?\.conf|postmaster\.(opts|pid))$/;

/**
 * `dataDir` holds only names an initdb cut off inside it leaves: no database, no other file. What
 * those names hold cannot be told apart from data, so such a folder is moved aside whole
 * (moveAside), never deleted.
 */
function onlyCutOffSetup(dataDir) {
  return !holdsCluster(dataDir) && fs.readdirSync(dataDir).every((n) => INITDB_ENTRY.test(n));
}

function busy(dataDir) {
  return new Error(
    `Another Celerp start is setting up the database in ${dataDir}. Wait for it to ` +
    "finish, then start Celerp again.");
}

/**
 * What the lock says and which file it is, both read through one descriptor so they are always
 * of the same file, even when another start replaces the lock meanwhile; null when there is none.
 */
function observeLock(lockFile) {
  let fd;
  try {
    fd = fs.openSync(lockFile, "r");
  } catch (e) {
    if (e.code === "ENOENT") return null;
    throw e;
  }
  try {
    const seen = fs.fstatSync(fd, { bigint: true });
    const text = Buffer.alloc(32);
    const read = fs.readSync(fd, text, 0, text.length, 0);
    return { pid: parseInt(text.toString("utf8", 0, read), 10), seen };
  } finally {
    fs.closeSync(fd);
  }
}

/** Take the setup lock, or throw when another live start holds it. */
function takeLock(lockFile, dataDir, isRunning, now) {
  for (let attempt = 0; attempt < 2; attempt++) {
    try {
      writeDurably(lockFile, `${process.pid}\n`, "wx");
      return;
    } catch (e) {
      if (e.code !== "EEXIST") throw e;
    }
    const observed = observeLock(lockFile);
    if (!observed) continue; // released a moment ago
    const { pid, seen } = observed;
    // A half-written lock (no number yet) is treated as held until it ages out.
    const ageMs = now() - Number(seen.mtimeMs);
    const held = ageMs < LOCK_STALE_MS && (Number.isNaN(pid) || (pid !== process.pid && isRunning(pid)));
    if (held) throw busy(dataDir);
    // Only the start that holds the takeover mark of this very lock removes it, and only
    // while the lock is still that one: another start that judged it stale too waits, and a
    // lock taken over meanwhile is never removed. The mark is itself a lock taken by this
    // same rule, so a mark left by a start that was stopped inside the takeover is taken
    // over in turn once its own start has ended or it has aged out.
    const mark = `${lockFile}.${seen.ino}-${seen.mtimeNs}`;
    takeLock(mark, dataDir, isRunning, now);
    try {
      const current = fs.statSync(lockFile, { bigint: true, throwIfNoEntry: false });
      if (current && current.ino === seen.ino && current.mtimeNs === seen.mtimeNs) fs.rmSync(lockFile, { force: true });
    } finally {
      fs.rmSync(mark, { force: true });
    }
  }
  throw busy(dataDir);
}

/**
 * Remove a setup folder left by an earlier start, but only when it is the folder
 * this code made (its identity matches the owner file) or it is empty. Anything
 * else is someone's folder and stops the start.
 */
function clearOwnStaging(staging, ownerFile) {
  if (!fs.existsSync(staging)) return;
  let recorded = "";
  try {
    recorded = fs.readFileSync(ownerFile, "utf8").trim();
  } catch (e) {
    if (e.code !== "ENOENT") throw e;
  }
  if (recorded && recorded === folderIdentity(staging)) {
    fs.rmSync(staging, { recursive: true, force: true });
    return;
  }
  if (fs.statSync(staging).isDirectory() && fs.readdirSync(staging).length === 0) {
    fs.rmdirSync(staging);
    return;
  }
  throw new Error(
    `Celerp found ${staging}, which it did not create. Move it somewhere else (keep ` +
    "it if it may hold data), then start Celerp again.");
}

/**
 * Windows keeps a new folder busy for a moment after the process that wrote it exits
 * (its last child, an antivirus scan), so the move is retried while the folder is held,
 * up to HELD_WAIT_MS. Any other failure is thrown at once.
 */
async function renameWhenReleased(from, to, now, sleep) {
  const deadline = now() + HELD_WAIT_MS;
  for (;;) {
    try {
      fs.renameSync(from, to);
      return;
    } catch (error) {
      if (!HELD.has(error.code) || now() >= deadline) throw error;
      await sleep(500);
    }
  }
}

// Where a cut-off data folder is moved aside: `<dataDir>.quarantine`. Twin of _QUARANTINE_SUFFIX in
// celerp/embedded_pg.py; both sides use one name, so an install never holds two such folders.
const QUARANTINE_SUFFIX = ".quarantine";

/**
 * Clear `dataDir` for the new cluster without deleting anything in it: an empty folder is removed,
 * any other is moved whole into a new folder under `<dataDir>.quarantine` beside it, whose path is
 * returned (null when nothing was moved).
 */
async function moveAside(dataDir, now, sleep) {
  if (fs.readdirSync(dataDir).length === 0) {
    fs.rmdirSync(dataDir);
    return null;
  }
  const root = `${dataDir}${QUARANTINE_SUFFIX}`;
  fs.mkdirSync(root, { recursive: true });
  const stamp = new Date(now()).toISOString().replace(/[-:]/g, "").replace("T", "-").slice(0, 15);
  let moved = path.join(root, stamp);
  for (let n = 2; fs.lstatSync(moved, { throwIfNoEntry: false }); n++) moved = path.join(root, `${stamp}-${n}`);
  await renameWhenReleased(dataDir, moved, now, sleep);
  return moved;
}

/**
 * Create the cluster in `dataDir` unless it already has one. `runInitdb(target)`
 * runs initdb into `target` (an existing empty folder) and rejects on failure.
 * Resolves true when a cluster was created, false when one was already there.
 * A data folder holding only what a cut-off setup left is moved aside, and `onMoved(folder)` is
 * told where so the user can be. `isRunning(pid)`, `now()` and `sleep(ms)` are injectable for tests.
 */
async function initialiseClusterOnce({ dataDir, runInitdb, onMoved = () => {}, isRunning = processIsRunning,
  now = Date.now, sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms)) }) {
  if (holdsCluster(dataDir)) return false;
  const staging = `${dataDir}.init`;
  const ownerFile = `${staging}.owner`;
  const lockFile = `${staging}.lock`;
  fs.mkdirSync(path.dirname(dataDir), { recursive: true });
  takeLock(lockFile, dataDir, isRunning, now);
  try {
    // Another start may have finished the setup while this one waited for the lock.
    if (holdsCluster(dataDir)) return false;
    if (fs.existsSync(dataDir) && !onlyCutOffSetup(dataDir)) {
      throw new Error(
        `The database folder ${dataDir} holds files but no database. Move that folder ` +
        "somewhere else (keep it if it may hold data), then start Celerp again.");
    }
    clearOwnStaging(staging, ownerFile);
    // The folder is created here and its identity recorded before initdb writes
    // into it, so a folder found later is deleted only if it is this one.
    fs.mkdirSync(staging);
    let created = false;
    try {
      writeDurably(ownerFile, `${folderIdentity(staging)}\n`);
      await runInitdb(staging);
      // No OS renames onto a folder that holds files, so what a cut-off setup left is
      // moved aside first, checked again here: a folder that gained a database is kept.
      if (fs.existsSync(dataDir)) {
        if (!onlyCutOffSetup(dataDir)) return false;
        const moved = await moveAside(dataDir, now, sleep);
        if (moved) onMoved(moved);
      }
      await renameWhenReleased(staging, dataDir, now, sleep);
      created = true;
    } finally {
      if (!created) fs.rmSync(staging, { recursive: true, force: true });
      fs.rmSync(ownerFile, { force: true });
    }
    return true;
  } finally {
    fs.rmSync(lockFile, { force: true });
  }
}

// Postgres on Windows reads its own path, its data folder and the paths it is
// given in the ANSI code page, so letters outside it (an account named in Thai or
// Chinese, whose user folder holds a per-user install and every data folder) turn
// into "?" and setup or start fails. A path with letters outside ASCII is replaced
// by one in an ASCII folder private to the user: the program folders by links to
// them, a new database by a folder there. A database that already exists stays
// where it is.
const ASCII_PATH = /^[\x20-\x7e]+$/;

/** Point the link at `linkPath` to `target`, creating or repointing it. */
function linkTo(linkPath, target) {
  let found = null;
  try {
    found = fs.lstatSync(linkPath);
  } catch (e) {
    if (e.code !== "ENOENT") throw e;
  }
  // Anything at the path other than a link is not this code's to replace.
  if (found && !found.isSymbolicLink()) {
    throw new Error(
      `Celerp found ${linkPath}, which it did not create. Move it somewhere else (keep ` +
      "it if it may hold data), then start Celerp again.");
  }
  if (found) {
    if (path.resolve(fs.readlinkSync(linkPath)) === path.resolve(target)) return linkPath;
    fs.unlinkSync(linkPath);
  }
  fs.symlinkSync(target, linkPath, "junction");
  return linkPath;
}

/**
 * The folders Postgres is run with: `nativeDir` (the server programs and their
 * input files), `clientBinDir` (the backup tools) and `dataDir`, each as given
 * when Postgres can read it, plus `privateRoot`: the user's private ASCII folder
 * when one is used, else null. `privateRoot()` returns that folder, creating it;
 * it is called only when a path needs replacing.
 */
function postgresPaths({ dataDir, nativeDir, clientBinDir, privateRoot }) {
  let root = null;
  const inRoot = (name) => {
    if (root === null) {
      root = privateRoot();
      if (!ASCII_PATH.test(root)) throw new Error(`The folder ${root} for the database has letters outside ASCII.`);
    }
    return path.join(root, name);
  };
  const usable = (p) => ASCII_PATH.test(p);
  const paths = {
    nativeDir: usable(nativeDir) ? nativeDir : linkTo(inRoot("native"), nativeDir),
    clientBinDir: usable(clientBinDir) ? clientBinDir : linkTo(inRoot("pg-bin"), clientBinDir),
    dataDir: usable(dataDir) || fs.existsSync(path.join(dataDir, "PG_VERSION")) ? dataDir : inRoot("postgres"),
  };
  return { ...paths, privateRoot: root };
}

module.exports = { DataDirUnreadable, initialiseClusterOnce, postgresPaths };
