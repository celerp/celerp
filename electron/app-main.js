// Copyright (c) 2026 Noah Severs
// SPDX-License-Identifier: BUSL-1.1
//
// Celerp Electron main process.
// Responsibilities:
//   1. Start bundled Postgres (embedded-postgres)
//   2. Run alembic upgrade head
//   3. Start FastAPI (celerp) on a dynamic port
//   4. Start FastHTML UI on a dynamic port
//   5. Open a BrowserWindow pointed at the UI
//   6. Watch for restart sentinel (written by /system/restart) and respawn servers
//   7. Shut everything down cleanly on quit

"use strict";

const { app, BrowserWindow, shell, dialog, ipcMain, Menu, powerSaveBlocker } = require("electron");
const { autoUpdater } = require("electron-updater");
const path = require("path");
const fs = require("fs");
const childProcess = require("child_process");
const os = require("os");
const { execFileSync } = childProcess;
const http = require("http");
const net = require("net");
const { parseHandoffUrl, handoffFromArgs, handoffRestorePath, handoffOpenScript } = require("./handoff-protocol");
const { parseShopifyLinkUrl, shopifyLinkFromArgs, shopifyLinkPath, shopifyLinkOpenScript } = require("./shopify-link-protocol");
const { setupRunning, UPDATED_ARG, INSTALL_FAILED_ARG } = require("./setup-guard");
let EmbeddedPostgres; // loaded via dynamic import() - embedded-postgres is ESM-only

// ── Asar path fix for embedded-postgres ─────────────────────────────────────
// embedded-postgres resolves binary paths via __dirname inside app.asar, then
// calls child_process.spawn() on those paths. This fails with ENOTDIR because
// the OS sees app.asar as a file, not a directory.
// Fix: rewrite .asar/ → .asar.unpacked/ before the spawn hits the OS, in the
// arguments too: through a launcher the binary is an argument, not the program.

function rewriteAsarPath(p) {
  if (typeof p === "string" && p.includes("app.asar") && !p.includes("app.asar.unpacked")) {
    return p.replace(/app\.asar([/\\])/g, "app.asar.unpacked$1");
  }
  return p;
}

// Patch child_process.spawn globally — embedded-postgres imports spawn directly
// from 'child_process', so a local wrapper would not affect it.
const _spawn = childProcess.spawn.bind(childProcess);
childProcess.spawn = function spawn(cmd, args, opts) {
  return _spawn(rewriteAsarPath(cmd), Array.isArray(args) ? args.map(rewriteAsarPath) : args, opts);
};
const spawn = childProcess.spawn;

// Suppress fs.promises.chmod for embedded-postgres binary paths.
// embedded-postgres calls chmod to ensure its binaries are executable, but:
//   1. The packaged binaries already carry +x (the boot smoke starts them on every build).
//   2. The path it passes is the virtual app.asar path (not app.asar.unpacked),
//      which the OS cannot chmod — it would throw ENOTDIR.
//   3. On a signed/notarized build the OS would throw EPERM anyway.
// Making chmod a no-op is safe: the binaries already have the right permissions.
const _fsPromises = fs.promises;
const _chmod = _fsPromises.chmod.bind(_fsPromises);
_fsPromises.chmod = async function chmod(p, mode) {
  if (typeof p === "string" && p.includes("@embedded-postgres")) return;
  return _chmod(p, mode);
};

// Patch async-exit-hook before embedded-postgres loads so gracefulShutdown(done)
// always receives a callable done. In some Electron exit paths async-exit-hook
// calls hooks without the done callback, causing "TypeError: done is not a function".
{
  const hookPath = require.resolve("async-exit-hook");
  const originalAdd = require(hookPath);
  const patchedAdd = function patchedAdd(hook) {
    return originalAdd(hook.length > 0
      ? function(done) { return hook(typeof done === "function" ? done : () => {}); }
      : hook);
  };
  Object.assign(patchedAdd, originalAdd);
  require.cache[hookPath].exports = patchedAdd;
}

// ── Constants ────────────────────────────────────────────────────────────────

const IS_DEV = !app.isPackaged;

// DEV_MODE: skip bundled Postgres + Python management entirely.
// Set CELERP_DEV_MODE=1 in your shell before running `pnpm start`.
// Expects an already-running FastAPI on DEV_API_PORT (default 8000)
// and FastHTML UI on DEV_UI_PORT (default 8001).
const DEV_MODE = IS_DEV && process.env.CELERP_DEV_MODE === "1";
const DEV_API_PORT = parseInt(process.env.DEV_API_PORT || "8000", 10);
const DEV_UI_PORT = parseInt(process.env.DEV_UI_PORT || "8001", 10);

const APP_DIR = IS_DEV
  ? path.resolve(__dirname, "..")
  : path.join(process.resourcesPath, "app");

const DATA_DIR = path.join(app.getPath("userData"), "celerp-data");
const PG_DATA_DIR = path.join(DATA_DIR, "postgres");
// Runs a program with the administrator rights removed; also reports the token state.
const RESTRICTED_LAUNCHER = path.join(APP_DIR, "celerp", "win_restricted_launch.py");
const LOG_DIR = path.join(DATA_DIR, "logs");
const MODULE_DIR = path.join(DATA_DIR, "modules");
const CONFIG_PATH = path.join(DATA_DIR, "celerp-config.json");
const PYTHON_CONFIG_PATH = path.join(DATA_DIR, "config.toml");
const PG_PASSWORD_PATH = path.join(DATA_DIR, "pg-password");
// The SQLSTATE of Postgres's "password authentication failed".
const WRONG_PASSWORD = "28P01";

/** Read the persisted per-install bundled-Postgres password, or null if absent. */
function _readStoredDbPassword() {
  try {
    const pw = fs.readFileSync(PG_PASSWORD_PATH, "utf8").trim();
    return pw || null;
  } catch {
    return null;
  }
}

/** Persist the per-install bundled-Postgres password. */
function _storeDbPassword(pw) {
  fs.mkdirSync(DATA_DIR, { recursive: true });
  fs.writeFileSync(PG_PASSWORD_PATH, pw, { mode: 0o600 });
}

/**
 * Effective password for the bundled Postgres cluster (loopback-only).
 * - Stored per-install secret if present (new installs).
 * - First boot with no cluster yet (no PG_VERSION): mint + persist a random
 *   password BEFORE initdb sets it. Called first while building the DATABASE_URL,
 *   so the URL, EmbeddedPostgres config, and initdb all agree.
 * - Existing clusters initialised before per-install passwords (PG_VERSION present,
 *   no stored file): keep the legacy "celerp" and are never migrated (zero risk;
 *   loopback-only either way).
 * - A cluster that refuses it (its password file was lost or replaced) gets a new one
 *   when it starts (resetBundledDbPassword).
 */
function getBundledDbPassword() {
  const stored = _readStoredDbPassword();
  if (stored) return stored;
  const firstBoot = !fs.existsSync(path.join(pgDataDir(), "PG_VERSION"));
  if (firstBoot) {
    const pw = require("crypto").randomBytes(24).toString("hex");
    _storeDbPassword(pw);
    return pw;
  }
  return "celerp";
}

// Default modules shipped with the binary (in app resources/default_modules/).
// Seeded into MODULE_DIR on first boot and refreshed from the bundle on upgrade.
const DEFAULT_MODULES_SRC = IS_DEV
  ? path.resolve(__dirname, "../default_modules")
  : path.join(process.resourcesPath, "app", "default_modules");

// ── Globals ──────────────────────────────────────────────────────────────────

let mainWindow = null;
let isQuitting = false; // set true in before-quit so the close handler doesn't intercept Cmd+Q

// C4: hold a power-save assertion (prevent idle system sleep) ONLY while the relay is actually
// serving, so an idle Mac can't drop the connection. The relay state is owned by the Python
// gateway client, which prints `CELERP_RELAY_STATE=<status>` on every transition; we read that
// off the API process stdout below. `prevent-app-suspension` keeps the SYSTEM awake (the display
// may still sleep) and is auto-released when the app exits. It does NOT override lid-close,
// explicit sleep, or low battery - C3's auto-reconnect remains the safety net for those.
let relaySleepBlockerId = null;
function applyRelaySleepState(active) {
  if (active && relaySleepBlockerId === null) {
    relaySleepBlockerId = powerSaveBlocker.start("prevent-app-suspension");
  } else if (!active && relaySleepBlockerId !== null) {
    powerSaveBlocker.stop(relaySleepBlockerId);
    relaySleepBlockerId = null;
  }
}
function consumeRelayStateFromLog(text) {
  // A chunk may carry several transitions; act on the last one only.
  const matches = [...text.matchAll(/CELERP_RELAY_STATE=(\w+)/g)];
  if (matches.length) applyRelaySleepState(matches[matches.length - 1][1] === "active");
}
let pgInstance = null;
let apiProcess = null;
let uiProcess = null;
let apiPort = null;
let uiPort = null;
// An application link waiting for its page: a company copy link (celerp://handoff/...) or a
// Shopify store link code (celerp://shopify-link/...). The later link replaces an earlier one.
// `page(pathname)` names the page it opens on (null holds it through sign-in), `script(origin)`
// fills that page; the link is dropped once the page shows it.
function handoffLink(link) {
  return link && { page: handoffRestorePath, script: (origin) => handoffOpenScript(origin, link) };
}
function shopifyLink(code) {
  return code && { page: shopifyLinkPath, script: (origin) => shopifyLinkOpenScript(origin, code) };
}
let pendingLink = handoffLink(handoffFromArgs(process.argv)) || shopifyLink(shopifyLinkFromArgs(process.argv));
let linkPageRequested = false;

function acceptLink(link) {
  if (!link) return;
  pendingLink = link;
  linkPageRequested = false;
  showPendingLink();
}

function acceptLinkUrl(value) {
  acceptLink(handoffLink(parseHandoffUrl(value)) || shopifyLink(parseShopifyLinkUrl(value)));
}

function acceptLinkArgs(argv) {
  acceptLink(handoffLink(handoffFromArgs(argv)) || shopifyLink(shopifyLinkFromArgs(argv)));
}

function showPendingLink() {
  if (!pendingLink || !mainWindow || !uiPort || mainWindow.isDestroyed()) return;
  const origin = "http://127.0.0.1:" + uiPort;
  let page;
  try { page = new URL(mainWindow.webContents.getURL()); } catch { return; }
  if (page.origin !== origin) return;
  const target = pendingLink.page(page.pathname);
  if (!target) {
    // Hold the link through login without sending its secret in a URL or log.
    linkPageRequested = false;
    return;
  }
  if (page.pathname !== target) {
    if (!linkPageRequested) {
      linkPageRequested = true;
      mainWindow.loadURL(origin + target);
    }
    return;
  }
  const link = pendingLink;
  mainWindow.webContents.executeJavaScript(link.script(origin)).then((shown) => {
    if (shown && pendingLink === link) pendingLink = null;
  }).catch(() => {});
}
// UI ports used earlier in this session. A restart re-allocates uiPort; navigations
// still pointing at an old port are stale self-references, not external links.
const formerUiPorts = new Set();

const { watchForRestart, classifyNavigation, restartUrl, fullRelaunch } = require("./restart");
const { createShutdown, stopOwnDatabase } = require("./shutdown");
const { waitForServer, rebuildProgress, lineSplitter, outputTail } = require("./api-wait");
const stopDatabase = () => stopOwnDatabase({
  instance: pgInstance,
  pgCtl: pgCtlPath,
  dataDir: pgDataDir,
  run: (bin, args) => new Promise((resolve, reject) => childProcess.execFile(
    bin, args, { timeout: 15000, windowsHide: true }, (err) => (err ? reject(err) : resolve()))),
});
// Stops the servers and then the database, once; every way the app exits waits for it.
const lifecycle = createShutdown({ children: () => [apiProcess, uiProcess], stopDatabase });
const {
  dbModeDecision,
  applyDbModePersist,
  storageModeDecision,
  applyStoragePersist,
  preflightGate,
  affectedResources,
  PREFLIGHT_RENEWED,
  PREFLIGHT_UNREACHABLE,
} = require("./db-mode");
const { migrateArgs } = require("./migrate_cmd");
const { compatibilityArgs, mayOpenData, updateOfferView } = require("./compatibility");
const { openData, reopenData } = require("./boot");
const { writeConfig: writeLockedConfig, readRaw: readRawConfig } = require("./config-writer");
const { serveUpdateState } = require("./update-state");
const { translator } = require("./locale");
const { startupDeelevation, relaunchThroughExplorer } = require("./deelevation");
const { startFailure, clusterStartFailure } = require("./windows-start-errors");
const { initialiseClusterOnce, postgresPaths } = require("./windows-initdb");

// ── Utilities ────────────────────────────────────────────────────────────────

/** Find a free TCP port other than `taken`, one already set aside for another server. */
function getFreePort(taken = null) {
  return new Promise((resolve, reject) => {
    const srv = net.createServer();
    srv.listen(0, "127.0.0.1", () => {
      const { port } = srv.address();
      srv.close(() => resolve(port === taken ? getFreePort(taken) : port));
    });
    srv.on("error", reject);
  });
}

/** Whether a local TCP port accepts a connection right now. */
function portOpen(port) {
  return new Promise((resolve) => {
    const sock = net.createConnection({ port, host: "127.0.0.1" });
    sock.once("connect", () => { sock.destroy(); resolve(true); });
    sock.once("error", () => { sock.destroy(); resolve(false); });
  });
}

/** Whether the UI server on this port gives its health answer, which it does once both
 *  it and the API can serve pages. */
function uiHealthy(port) {
  return new Promise((resolve) => {
    const req = http.get(`http://127.0.0.1:${port}/health`, { timeout: 5000 }, (res) => {
      res.resume();
      resolve(res.statusCode === 200);
    });
    req.once("timeout", () => req.destroy(new Error("timed out")));
    req.once("error", () => resolve(false));
  });
}

/** Poll until a TCP port accepts connections (max `attempts` × `intervalMs`). */
function waitForPort(port, { attempts, intervalMs = 500 }) {
  return new Promise((resolve, reject) => {
    let tries = 0;
    const check = async () => {
      if (await portOpen(port)) resolve();
      else if (++tries >= attempts) reject(new Error(`Port ${port} never opened`));
      else setTimeout(check, intervalMs);
    };
    check();
  });
}

/** Return the directory containing bundled pg_dump / pg_restore binaries.
 *  Dev and non-macOS return "" → the Python side falls back to system PATH.
 *  Packaged macOS ALWAYS returns the bundle path, even if the binary is absent:
 *  a packaged build that can't find its own bundled tools must fail loudly
 *  (Python raises a clear error), not silently dump with a system pg_dump of
 *  unknown version. */
function pgBinDir() {
  if (IS_DEV) return "";                                // dev: fall back to PATH
  if (process.platform === "darwin") {
    return path.join(process.resourcesPath, `pg-${process.arch}`, "bin");
  }
  if (process.platform === "win32") return windowsPgPaths().clientBinDir;
  if (process.platform === "linux") {
    return path.join(process.resourcesPath, "pg-linux", "bin");
  }
  return "";
}

/** Resolve the Python binary — packaged apps bundle a standalone Python. */
function pythonBin() {
  if (IS_DEV) {
    return path.join(APP_DIR, ".venv", "bin", "python3");
  }
  // Packaged: standalone Python bundled via python-build-standalone.
  // Universal Mac: each arch has its own Python dir (python-arm64 / python-x64)
  // to avoid mach-o merge conflicts. Pick based on process.arch at runtime.
  // Windows layout: resources/python-x64/python/python.exe
  // Linux layout:   resources/python-x64/python/bin/python3
  const archDir = `python-${process.arch}`;
  const base = path.join(process.resourcesPath, archDir, "python");
  return process.platform === "win32"
    ? path.join(base, "python.exe")
    : path.join(base, "bin", "python3");
}

// ── Startup sequence ─────────────────────────────────────────────────────────

/**
 * The user's private ASCII folder under ProgramData, made or checked by
 * win_restricted_launch.py --private-dir. Throws a message the user can act on
 * when that folder cannot be used.
 */
function windowsPrivateRoot() {
  const parent = process.env.ProgramData;
  if (!parent) throw new Error("Windows did not say where its ProgramData folder is, so Celerp cannot set up its database.");
  const r = childProcess.spawnSync(pythonBin(), ["-I", RESTRICTED_LAUNCHER, "--private-dir", parent, "Celerp-"],
    { encoding: "utf8", env: { ...process.env, PYTHONIOENCODING: "utf-8" }, timeout: 5 * 60 * 1000 });
  if (r.status === 0) return r.stdout.trim();
  // A slow disk on a first start, not a refusal: nothing is known to be wrong with the folder.
  if (r.error?.code === "ETIMEDOUT") throw new Error("Windows took too long to prepare Celerp's folder. Start Celerp again.");
  const reason = (r.stderr || r.error?.message || `exit code ${r.status}`).replace(/^win_restricted_launch:\s*/, "").trim();
  // Only a file in the folder's place (private_dir_problem) is sure to hold no database.
  let advice = "It may hold your database, so do not delete it. Start Celerp again. If this message comes " +
    "back, ask whoever manages this PC to make your account the owner of that folder and the only " +
    "account with access to it. If the folder is not yours, ask them to rename it instead.";
  if (reason.endsWith("can be opened by other accounts")) {
    advice = "It may hold your database, so do not delete it: ask whoever manages this PC to remove " +
      "every other account's access to it, then start Celerp again.";
  } else if (reason.endsWith("is not a folder")) {
    advice = "Ask whoever manages this PC to remove that file, then start Celerp again. Your data is not affected.";
  }
  throw new Error(
    `Celerp keeps its database in a folder under ${parent}, because your Windows account name has ` +
    `letters the database cannot read, and it cannot use that folder: ${reason}. ${advice}`);
}

let windowsPgPathsCache = null;

/** Windows: the folders Postgres runs from and keeps its data in (windows-initdb.js postgresPaths). */
function windowsPgPaths() {
  windowsPgPathsCache ??= postgresPaths({
    dataDir: PG_DATA_DIR,
    // The platform package's "exports" blocks require.resolve of its package.json, so
    // locate the binaries under the unpacked resources directly (asarUnpack keeps the
    // native bins outside app.asar).
    nativeDir: path.join(process.resourcesPath, "app.asar.unpacked", "node_modules",
      "@embedded-postgres", "windows-x64", "native"),
    clientBinDir: path.join(process.resourcesPath, "pg-win", "bin"),
    privateRoot: windowsPrivateRoot,
  });
  return windowsPgPathsCache;
}

/** The bundled pg_ctl, beside the postgres program the app runs (startPostgres). */
function pgCtlPath() {
  const nativeDir = process.platform === "win32" && !IS_DEV ? windowsPgPaths().nativeDir
    : rewriteAsarPath(path.join(__dirname, "node_modules", "@embedded-postgres", `${process.platform}-${process.arch}`, "native"));
  return path.join(nativeDir, "bin", process.platform === "win32" ? "pg_ctl.exe" : "pg_ctl");
}

/** The bundled cluster's data folder. */
function pgDataDir() {
  return process.platform === "win32" && !IS_DEV ? windowsPgPaths().dataDir : PG_DATA_DIR;
}

// Windows-only first-boot initdb that mirrors embedded-postgres's initialise()
// (same args/auth so the cluster is identical and .start() can connect), but reads all
// of initdb's output, so it cannot fill an unread pipe and deadlock. The output is kept
// in memory to explain a failure: on a full disk the log cannot hold it.
// initialiseClusterOnce runs it into a setup folder that is moved into place only
// on success, so a setup cut short is run again on the next start.
async function initialisePostgresWindows(password) {
  const logPath = path.join(LOG_DIR, "initdb-win.log");
  const trace = (m) => { try { fs.appendFileSync(logPath, m + "\n"); } catch { /* ignore */ } };
  const { nativeDir, dataDir } = windowsPgPaths();
  const initdbBin = path.join(nativeDir, "bin", "initdb.exe");
  trace(`initdb bin=${initdbBin} exists=${fs.existsSync(initdbBin)}`);
  const runInitdb = async (target) => {
    // Next to the target, so its path is one initdb can read too.
    const pwfile = path.join(path.dirname(target), `pg-pwfile-${process.pid}`);
    fs.writeFileSync(pwfile, `${password}\n`);
    const output = outputTail();
    try {
      await new Promise((resolve, reject) => {
        const proc = _spawn(initdbBin, [
          `--pgdata=${target}`,
          "--auth=password",
          "--username=celerp",
          `--pwfile=${pwfile}`,
          // Force a UTF-8 / C-locale cluster. Without this initdb adopts the Windows
          // system locale (e.g. WIN1252), and the app's UTF-8 data + migrations fail
          // against a WIN1252 database.
          "--encoding=UTF8",
          "--no-locale",
          "-L", path.join(nativeDir, "share"),
        ], { stdio: ["ignore", "pipe", "pipe"], env: { ...process.env } });
        const keep = (d) => { output.add(d.toString()); trace(d.toString().trimEnd()); };
        proc.stdout.on("data", keep);
        proc.stderr.on("data", keep);
        proc.on("error", (e) => { trace("initdb spawn error: " + e.message); reject(e); });
        proc.on("close", (code) => {
          trace("initdb exit code=" + code);
          if (code === 0) { resolve(); return; }
          const known = startFailure({ exitCode: code, output: output.text(), folder: dataDir });
          reject(new Error(known ?? `initdb exited with code ${code}`));
        });
      });
    } finally {
      try { fs.rmSync(pwfile, { force: true }); } catch { /* ignore */ }
    }
  };
  await initialiseClusterOnce({ dataDir, runInitdb });
}

/**
 * Command words put before the postgres binary. Linux and macOS run it under
 * desktop_child.py so it stops with the app. Windows runs it directly (the app's
 * job object ends it), or, when the app is still elevated after de-elevation,
 * through the restricted launcher.
 */
function postgresLauncher() {
  if (process.platform !== "win32") return [pythonBin(), "-I", path.join(APP_DIR, "celerp", "desktop_child.py")];
  return restrictedLauncher();
}

/**
 * When the app is still elevated after de-elevation (Windows only), the words that
 * start a program through win_restricted_launch.py, which drops the administrator
 * rights Postgres refuses to run with and the servers have no need of. The launcher
 * ends the program when it is itself killed. Empty otherwise.
 */
function restrictedLauncher() {
  return deelevation === "boot-restricted" ? [pythonBin(), "-I", RESTRICTED_LAUNCHER] : [];
}

/** The command and arguments that start the server for `asgiApp` on `port`. */
function serverCommand(asgiApp, port) {
  const [command, ...prefix] = [...restrictedLauncher(), pythonBin()];
  return [command, [...prefix, ...serverArgs(asgiApp, port)]];
}

/**
 * Give the bundled cluster, which is stopped, a new password and keep it for the next
 * starts. Its files are the user's own, so Postgres's single-user mode opens it without
 * the lost password; it listens on no port, and the books are left as they are. The
 * password goes in on stdin, where no other program sees it, and is kept only once the
 * cluster has it: a reset cut short is done again by the next start.
 */
function resetBundledDbPassword(dataDir) {
  const password = require("crypto").randomBytes(24).toString("hex");
  const postgres = path.join(path.dirname(pgCtlPath()), process.platform === "win32" ? "postgres.exe" : "postgres");
  const [command, ...args] = [...restrictedLauncher(), postgres, "--single", "-D", dataDir, "postgres"];
  const r = childProcess.spawnSync(command, args, { input: `ALTER ROLE celerp PASSWORD '${password}';\n`,
    encoding: "utf8", windowsHide: true, timeout: 5 * 60 * 1000 });
  if (r.status !== 0) {
    const output = r.stderr || r.error?.message || `exit code ${r.status}`;
    throw new Error(startFailure({ exitCode: r.status, output, folder: dataDir }) ?? clusterStartFailure(dataDir, output));
  }
  _storeDbPassword(password);
}

async function startPostgres(dbPort, { passwordReset = false } = {}) {
  const dataDir = pgDataDir();
  fs.mkdirSync(dataDir, { recursive: true });
  fs.mkdirSync(LOG_DIR, { recursive: true });

  if (!EmbeddedPostgres) {
    EmbeddedPostgres = (await import("embedded-postgres")).default;
  }

  const dbPassword = getBundledDbPassword();
  const pgOutput = outputTail();
  pgInstance = new EmbeddedPostgres({
    databaseDir: dataDir,
    // Windows runs the server from a path it can read (windowsPgPaths).
    ...(process.platform === "win32" && !IS_DEV && { postgresBinary: path.join(windowsPgPaths().nativeDir, "bin", "postgres.exe") }),
    user: "celerp",
    password: dbPassword,
    port: dbPort,
    persistent: true,  // data survives across app restarts
    // Prevent locale-derived SQL_ASCII clusters on Linux/macOS first boot.
    // Windows uses initialisePostgresWindows(), which already passes UTF-8.
    initdbFlags: ["--encoding=UTF8"],
    launcher: postgresLauncher(),
    onLog: (message) => { pgOutput.add(message); console.log(message); },
  });

  // Only run initdb on first boot — PG_VERSION is written by initdb and
  // signals that the cluster is already initialised. Calling initialise()
  // on an existing data directory causes initdb to exit non-zero and crash.
  const pgVersionFile = path.join(dataDir, "PG_VERSION");
  if (!fs.existsSync(pgVersionFile)) {
    // First boot: create the cluster. On Windows we initialise it ourselves (see
    // initialisePostgresWindows) because embedded-postgres is ESM and imports the
    // builtin child_process.spawn — our spawn wrapper can't reach it — and its
    // initialise() cannot set the cluster up in a folder that is moved into place.
    // Both paths run only when PG_VERSION is absent.
    try {
      await (process.platform === "win32"
        ? initialisePostgresWindows(dbPassword)
        : pgInstance.initialise());
    } catch (e) {
      // An error with a code comes from a file initialise() writes itself, and does not say
      // which; initdb's own errors come without one. On Windows every file is beside dataDir.
      const folder = process.platform !== "win32" && e?.code ? undefined : dataDir;
      const known = startFailure({ output: `${pgOutput.text()}\n${e?.message ?? e}`, folder });
      throw known ? new Error(known) : e;
    }
  }
  try {
    await pgInstance.start();
  } catch (e) {
    // start() rejects without a reason when postgres exits before it is ready.
    const known = startFailure({ exitCode: pgInstance.process?.exitCode, output: pgOutput.text(), folder: dataDir });
    if (known) throw new Error(known);
    // Anything else on Windows: say where the database is and that it was left
    // alone, never remove it (the message tells an unfinished one from a used one).
    if (process.platform === "win32") throw new Error(clusterStartFailure(dataDir, e?.message || pgOutput.text()));
    throw e;
  }

  // Create database if it doesn't exist yet
  const client = pgInstance.getPgClient();
  try {
    await client.connect();
  } catch (e) {
    if (e.code !== WRONG_PASSWORD) throw e;
    if (passwordReset) throw new Error(clusterStartFailure(dataDir, e.message));
    // On Windows the cluster can be outside DATA_DIR (windowsPgPaths), so it outlives the
    // password when that folder is removed or replaced. It may be the user's only books.
    await stopDatabase();
    resetBundledDbPassword(dataDir);
    return startPostgres(dbPort, { passwordReset: true });
  }
  try {
    await client.query("CREATE DATABASE celerp;");
  } catch (e) {
    // "already exists" is fine
    if (!e.message.includes("already exists")) throw e;
  } finally {
    await client.end();
  }
}

/** Whether the database is the one this app runs, for celerp/db_url.py. */
function bundledDbEnv() {
  return { CELERP_DB_BUNDLED: pgInstance ? "1" : "" };
}

function databaseCommandEnv(dbUrl) {
  return {
    ...process.env,
    ...bundledDbEnv(),
    // Force UTF-8 file I/O — Windows defaults to cp1252, which crashes on the
    // app's UTF-8 data files (locales, config). Harmless on macOS/Linux.
    PYTHONUTF8: "1",
    DATABASE_URL: dbUrl,
    PYTHONPATH: APP_DIR,
    // The data dir holds the unfinished-recovery marker, which migrate must see.
    CELERP_DATA_DIR: DATA_DIR,
  };
}

function runMigrations(dbUrl) {
  execFileSync(pythonBin(), migrateArgs(dbUrl), {
    cwd: APP_DIR,
    env: databaseCommandEnv(dbUrl),
    stdio: "pipe",
  });
}

/**
 * Whether this copy may open the database (see compatibility.js). On a refusal the
 * bundled database is stopped and the user is told why: data a newer Celerp opened
 * gets the refusal screen, which updates Celerp in place; an unreadable version
 * record gets its dialog and the app quits.
 */
async function mayOpenDatabase(dbUrl) {
  return mayOpenData({
    check: () => childProcess.spawnSync(pythonBin(), compatibilityArgs(dbUrl), {
      cwd: APP_DIR,
      env: databaseCommandEnv(dbUrl),
      encoding: "utf8",
    }),
    t: translator(path.join(APP_DIR, "ui", "locales"), app.getLocale()),
    windows: process.platform === "win32",
    stop: () => lifecycle.shutdown(),
    offerUpdate: showRefusalScreen,
    dialog,
    shell,
    quit: () => app.exit(0),
  });
}

const LOADING_PAGE = path.join(__dirname, "assets", "loading.html");

// The refusal screen's words while this copy is refused (null until then). A refusal
// lasts until Celerp restarts, so it is never cleared.
let refusal = null;

// The refusal screen (assets/refusal.js) in the window, with the updater ready for
// the user's Update Celerp. On a cold start nothing has used the updater yet (the
// compatibility check runs before setupAutoUpdater), so the version rule is set first and
// only a release that opens the data is downloaded, offered or installed. When the running
// app's updater was used before the refusal (a restart that refused), that process checks
// nothing more and the screen offers Restart Now instead (update-state.js
// downloadOnlyFrom).
async function showRefusalScreen(view) {
  refusal = view;
  updateState.downloadOnlyFrom(view.recorded);
  if (mainWindow) await mainWindow.loadFile(LOADING_PAGE); // its did-finish-load draws the screen
  else createWindow();
  mainWindow.show();
  configureAutoUpdater();
}

// Whether a newer version is out, asked for a few seconds at most: a copy that is offline
// or cannot update itself goes on as if there were none.
async function newerVersionOut() {
  if (!app.isPackaged || refusal) return false;
  let timer;
  const tooLate = new Promise((resolve) => { timer = setTimeout(resolve, 5000, false); });
  try {
    configureAutoUpdater();
    return await Promise.race([updateState.find(), tooLate]);
  } catch (err) {
    console.error("[updater] could not look for a newer version:", err?.message ?? String(err));
    return false;
  } finally {
    clearTimeout(timer);
  }
}

function updateOffer(words) {
  const t = translator(path.join(APP_DIR, "ui", "locales"), app.getLocale());
  return updateOfferView(words(t), t, process.platform === "win32");
}

// While this copy is refused, every page the window loads ends on the refusal screen:
// loading.html draws it with the updater's current state (a reload, a force reload),
// and anything else that replaced it (a dropped file) goes back to loading.html.
function drawRefusal() {
  if (!refusal) return;
  mainWindow.webContents.executeJavaScript(
    `typeof window.showRefusal === "function" && (window.showRefusal(${JSON.stringify(refusal)}), true)`,
  ).then((drawn) => { if (!drawn) mainWindow.loadFile(LOADING_PAGE); })
    .catch((err) => console.error("[refusal] could not draw the refusal screen:", err?.message ?? String(err)));
}

/**
 * Spawn the pre-boot entitlement preflight one-shot and return its tri-state
 * exit code (RENEWED 0, EXPIRED 2, UNREACHABLE 3). It runs before the external
 * database is opened, refreshing the subscription from the relay. A crash,
 * timeout, or killed process maps to UNREACHABLE so a packaging bug asks rather
 * than silently forking data. The env carries the Python config path and data
 * dir the one-shot needs to read the token and write the refreshed config.
 */
function runEntitlementPreflight() {
  const env = {
    ...process.env,
    PYTHONUTF8: "1",
    PYTHONPATH: `${APP_DIR}${path.delimiter}${MODULE_DIR}`,
    CELERP_DATA_DIR: DATA_DIR,
    CELERP_CONFIG: PYTHON_CONFIG_PATH,
  };
  try {
    execFileSync(pythonBin(), ["-m", "celerp.entitlement_preflight"], {
      cwd: APP_DIR,
      env,
      stdio: "pipe",
      timeout: 20000,
    });
    return PREFLIGHT_RENEWED;
  } catch (err) {
    // A non-zero exit carries the tri-state code in err.status; a timeout or
    // signal leaves it null, which is treated as UNREACHABLE.
    return typeof err.status === "number" ? err.status : PREFLIGHT_UNREACHABLE;
  }
}

/**
 * Seed the bundled (first-party) default modules into DATA_DIR/modules/.
 *
 * The copies under MODULE_DIR are what actually run (they are on PYTHONPATH), so
 * they must be refreshed whenever a new app version ships - otherwise a release's
 * module fixes never reach users who upgrade in place. We record the app version
 * that last seeded the bundle in a marker file and re-copy the first-party
 * modules from the bundle whenever it changes.
 *
 * Only directories shipped in DEFAULT_MODULES_SRC are managed here. Modules a
 * user added themselves (names not present in the bundle) are never touched -
 * default modules are shipped code, not user data.
 */
function seedDefaultModules() {
  const srcDir = DEFAULT_MODULES_SRC;
  if (!fs.existsSync(srcDir)) return; // Dev mode, modules already on path

  fs.mkdirSync(MODULE_DIR, { recursive: true });

  // The app version that last seeded the bundle; it decides only whether to re-seed.
  const markerPath = path.join(MODULE_DIR, ".default-modules-version");
  const appVersion = app.getVersion();
  let seededVersion = "";
  try {
    seededVersion = fs.readFileSync(markerPath, "utf8").trim();
  } catch {
    // No marker yet (fresh install): treat as a version change so we seed.
  }
  const refresh = seededVersion !== appVersion;

  for (const modName of fs.readdirSync(srcDir)) {
    const src = path.join(srcDir, modName);
    const dst = path.join(MODULE_DIR, modName);
    if (!fs.statSync(src).isDirectory()) continue;
    const installed = fs.existsSync(dst);
    // Already present and the app version is unchanged: the bundled source can't
    // have changed either, so leave it as-is.
    if (installed && !refresh) continue;
    // Refresh from the bundle so shipped fixes (and removals) take effect. Only
    // first-party modules - those present in the bundle - ever reach this path.
    if (installed) fs.rmSync(dst, { recursive: true, force: true });
    _copyDirSync(src, dst);
    console.log(`[modules] ${installed ? "Refreshed" : "Seeded"} default module: ${modName}`);
  }

  if (refresh) {
    try {
      // Written whole (temp file + rename), never half.
      fs.writeFileSync(`${markerPath}.tmp`, appVersion);
      fs.renameSync(`${markerPath}.tmp`, markerPath);
    } catch (e) {
      console.warn("[modules] could not record seeded module version:", e.message);
    }
  }
}

function _copyDirSync(src, dst) {
  fs.mkdirSync(dst, { recursive: true });
  for (const entry of fs.readdirSync(src, { withFileTypes: true })) {
    const s = path.join(src, entry.name);
    const d = path.join(dst, entry.name);
    if (entry.isDirectory()) {
      _copyDirSync(s, d);
    } else {
      fs.copyFileSync(s, d);
    }
  }
}

// The environment both Python servers start with. They are separate processes that
// share the data folder (recovery and restore outcomes, caches), so every path and
// setting they have in common is set here, once.
function serverEnv(dbUrl, cfg) {
  return {
    ...process.env,
    // Scrub Python environment variables that the user's shell may have set
    // (pyenv, conda, Homebrew, virtualenv). If inherited, they redirect the
    // bundled standalone Python to the wrong stdlib and crash uvicorn before
    // it ever binds a port. This stopped the servers when
    // launching a notarized app from the terminal (Finder launch gets a clean
    // environment and never triggers this).
    PYTHONHOME: undefined,
    PYTHONSTARTUP: undefined,
    VIRTUAL_ENV: undefined,
    CONDA_PREFIX: undefined,
    CONDA_DEFAULT_ENV: undefined,
    PYTHONUTF8: "1",  // UTF-8 file I/O on Windows (cp1252 default crashes on UTF-8 data)
    DATABASE_URL: dbUrl,
    ...bundledDbEnv(),
    JWT_SECRET: getOrCreateJwtSecret(),
    PYTHONPATH: `${APP_DIR}${path.delimiter}${MODULE_DIR}`,
    MODULE_DIR: MODULE_DIR,
    // Tell the Python module loader that DEFAULT_MODULES_SRC is first-party trusted.
    // Seeded copies in MODULE_DIR inherit trust; without this the loader's BSL AST
    // scan rejects celerp-ai, celerp-connectors, celerp-backup, and celerp-admin.
    CELERP_TRUSTED_MODULE_DIRS: DEFAULT_MODULES_SRC,
    CELERP_DATA_DIR: DATA_DIR,
    CELERP_CONFIG: PYTHON_CONFIG_PATH,
    CELERP_MODE: "desktop",
    // The install channel: the API refuses a pip self-update in the desktop app, and the UI
    // server picks the desktop's update texts and Settings cards by it.
    CELERP_INSTALL_CHANNEL: "electron",
    CELERP_API_PORT: String(apiPort),
    // Where both reach the API: the UI for every page, the API for a module's own api_request.
    API_URL: `http://127.0.0.1:${apiPort}`,
    CELERP_UI_PORT: String(uiPort),
    CELERP_PG_BIN_DIR: pgBinDir(),
    ...resolveStorageEnv(cfg),
  };
}

// Publish the API port so external tooling (the CI boot smoke, local debugging) can
// find it without dictating it, which matters when the app de-elevated into a fresh
// process that did not inherit our env. It is written once the app has started and
// watches the API for a restart, at boot and after every restart (which moves the API
// to a new port): a restart requested earlier would stop the API with nothing to
// bring it back. Once that API stops, and as the next one starts, the file is taken
// away, so it never names a port nothing serves on.
function publishApiPort() {
  try { fs.writeFileSync(path.join(DATA_DIR, "api-port"), String(apiPort)); } catch { /* non-fatal */ }
}

function withdrawApiPort() {
  try { fs.rmSync(path.join(DATA_DIR, "api-port"), { force: true }); } catch { /* non-fatal */ }
}

// Shown when a server takes more than a moment to start.
const STILL_STARTING = "Still starting. The first start after installing or updating Celerp can take a few minutes.";

function startApi(dbUrl, cfg) {
  return new Promise((resolve, reject) => {
    // A port left by the API before this one (a previous session, or one that
    // stopped without the app seeing it) is not this API's: see publishApiPort.
    withdrawApiPort();
    // apiPort and uiPort are pre-allocated by the caller before startApi/startUi
    // are invoked, so both values are already set here.
    // Publish the database address too, for the password reset command run from a
    // terminal: the bundled database also moves port each start. It carries the
    // database password, so only this account may read it (chmod, because a mode
    // given to writeFileSync applies only when the file is created).
    try {
      const urlFile = path.join(DATA_DIR, "database-url");
      fs.writeFileSync(urlFile, dbUrl, { mode: 0o600 });
      fs.chmodSync(urlFile, 0o600);
    } catch { /* non-fatal: the command then says it cannot reach the database */ }
    const env = {
      ...serverEnv(dbUrl, cfg),
      // C2: make the desktop app version authoritative everywhere. The PC-browser/relay
      // path reads the version from /health (it has no window.celerp), so pass the Electron
      // app version through to the API; /health reports it instead of the Python package
      // version, keeping desktop and relay in agreement.
      CELERP_APP_VERSION: app.getVersion(),
    };
    const proc = spawn(...serverCommand("celerp.main:app", apiPort), { cwd: APP_DIR, env, stdio: "pipe" });
    apiProcess = proc;
    const apiLog = openProcessLog("api.log");
    const logFile = path.join(LOG_DIR, "api.log");
    const output = outputTail();
    let exited = false;
    let progressAt = 0;
    const showProgress = (line) => {
      const p = rebuildProgress(line);
      if (!p) return;
      progressAt = Date.now();
      setLoadingStatus(`Updating your data after the update: ${p.done.toLocaleString()} of ${p.total.toLocaleString()} entries`);
    };
    const stderrLines = lineSplitter(showProgress);
    const stdoutLines = lineSplitter(showProgress);
    proc.stderr.on("data", (d) => { const s = d.toString(); output.add(s); apiLog?.write(d); stderrLines(s); });
    proc.stdout.on("data", (d) => {
      const s = d.toString();
      output.add(s); apiLog?.write(d);
      stdoutLines(s);
      consumeRelayStateFromLog(s);  // C4: hold/release the sleep blocker on relay state changes
    });
    // a server that could not start has no exit to wait for; stop polling its port
    proc.on("error", (e) => { exited = true; reject(e); });
    proc.on("close", () => apiLog?.end());
    proc.on("exit", (code) => {
      exited = true;
      if (code !== 0 && code !== null) reject(new Error(`API process exited (code ${code}). Full log: ${logFile}\n${output.text()}`));
    });
    waitForServer({
      server: "The API",
      isReady: () => portOpen(apiPort),
      hasExited: () => exited,
      lastProgressAt: () => progressAt,
      onSlow: () => {
        if (!progressAt) setLoadingStatus(STILL_STARTING);
      },
    }).then(resolve).catch((e) =>
      reject(new Error(`${e.message} (port ${apiPort}). Full log: ${logFile}\n${output.text()}`))
    );
  });
}

// On Linux and macOS a server stops when the app's end of its stdin closes, which the
// system does when the app exits however it ends (celerp/desktop_child.py). On Windows
// the app's job object ends its children.
function serverArgs(asgiApp, port) {
  const uvicorn = ["uvicorn", asgiApp, "--host", "127.0.0.1", "--port", String(port), "--timeout-graceful-shutdown", "3"];
  return process.platform === "win32" ? ["-m", ...uvicorn] : ["-m", "celerp.desktop_child", ...uvicorn];
}

function startUi(dbUrl, cfg) {
  return new Promise((resolve, reject) => {
    // uiPort is pre-allocated by the caller; no need to allocate here.
    const env = serverEnv(dbUrl, cfg);
    uiProcess = spawn(...serverCommand("ui.app:app", uiPort), { cwd: APP_DIR, env, stdio: "pipe" });
    const uiLog = openProcessLog("ui.log");
    const logFile = path.join(LOG_DIR, "ui.log");
    const output = outputTail();
    uiProcess.stderr.on("data", (d) => { output.add(d.toString()); uiLog?.write(d); });
    uiProcess.stdout.on("data", (d) => { output.add(d.toString()); uiLog?.write(d); });
    let exited = false;
    // a server that could not start has no exit to wait for; stop polling its port
    uiProcess.on("error", (e) => { exited = true; reject(e); });
    uiProcess.on("close", () => uiLog?.end());
    uiProcess.on("exit", (code) => {
      exited = true;
      if (code !== 0 && code !== null) reject(new Error(`UI process exited (code ${code}). Full log: ${logFile}\n${output.text()}`));
    });
    // The UI cannot become ready once the API it reads from is gone.
    const api = apiProcess;
    const apiStopped = () => api?.exitCode != null || api?.signalCode != null;
    waitForServer({
      server: "The UI server",
      isReady: () => uiHealthy(uiPort),
      hasExited: () => exited || apiStopped(),
      onSlow: () => setLoadingStatus(STILL_STARTING),
    }).then(resolve).catch((e) =>
      reject(new Error(apiStopped()
        ? `The API stopped while the UI server was starting. Full log: ${path.join(LOG_DIR, "api.log")}`
        : `${e.message} (port ${uiPort}). Full log: ${logFile}\n${output.text()}`))
    );
  });
}

/** Open a truncating write stream for a child-process log (api.log / ui.log),
 *  so the real Python traceback is always recoverable even if the error dialog
 *  fails to surface it. Returns null if the log can't be opened. */
function openProcessLog(name) {
  try {
    fs.mkdirSync(LOG_DIR, { recursive: true });
    const logPath = path.join(LOG_DIR, name);
    // Keep the previous process's log: a respawn (e.g. after a backup restore) used to
    // truncate it, destroying exactly the evidence needed to diagnose what that
    // process did last.
    try {
      if (fs.existsSync(logPath)) fs.renameSync(logPath, `${logPath}.prev`);
    } catch { /* non-fatal */ }
    const s = fs.createWriteStream(logPath, { flags: "w" });
    // a write that fails later (a full disk) costs the log, never the app
    s.on("error", (e) => console.warn(`Could not write log ${name}: ${e.message}`));
    s.write(`=== ${name} — ${new Date().toISOString()} ===\n`);
    return s;
  } catch (e) {
    console.warn(`Could not open log ${name}: ${e.message}`);
    return null;
  }
}

/** Read or generate a persistent JWT secret stored in userData. */
function getOrCreateJwtSecret() {
  const secretPath = path.join(DATA_DIR, ".jwt_secret");
  fs.mkdirSync(DATA_DIR, { recursive: true });
  if (fs.existsSync(secretPath)) {
    const saved = fs.readFileSync(secretPath, "utf8").trim();
    if (saved) return saved;   // a full disk can leave the file empty
  }
  const secret = require("crypto").randomBytes(32).toString("hex");
  fs.writeFileSync(secretPath, secret, { mode: 0o600 });
  return secret;
}

const DEFAULT_CONFIG = {
  db_mode: "local",
  external_db_url: "",
  storage_mode: "local",
  storage_s3_endpoint: "",
  storage_s3_bucket: "",
  storage_s3_access_key: "",
  storage_s3_secret_key: "",
  feature_flags: { external_db: false, external_storage: false, grace_period_ends: null },
};

/**
 * Read persisted config (external DB, storage, feature flags). Only a missing file is
 * a fresh install; a file that cannot be read throws, since it may name another database.
 */
function readConfig() {
  return { ...DEFAULT_CONFIG, ...readRawConfig(CONFIG_PATH) };
}

/**
 * readConfig at startup, asking the person what to do for as long as the file cannot be
 * read. Continuing with this computer's data keeps the file under another name, so its
 * choices can still be recovered. Returns null when they choose to quit.
 */
function readConfigOrAsk() {
  for (;;) {
    try {
      return readConfig();
    } catch (err) {
      const choice = dialog.showMessageBoxSync({
        type: "warning",
        title: "Settings Could Not Be Read",
        message: "Celerp could not read the settings that say where your data is kept.",
        detail:
          `${CONFIG_PATH}\n${err.message}\n\n` +
          "If your data is on this computer, as it is unless you connected Celerp to another database " +
          "or to online file storage, you can continue with it.\n\n" +
          "If you did connect one, try again. If that does not help, quit and contact support: " +
          "continuing would open the data on this computer instead. Nothing has been changed.",
        buttons: ["Try again", "Continue with the data on this computer", "Quit"],
        defaultId: 0,
        cancelId: 2,
      });
      if (choice === 2) return null;
      if (choice === 1) {
        try {
          fs.renameSync(CONFIG_PATH, `${CONFIG_PATH}.unreadable-${Date.now()}`);
        } catch (renameErr) {
          // The file stays where it is, and the next start asks again.
          console.error("[db-mode] could not set the config aside:", renameErr.message);
        }
        return { ...DEFAULT_CONFIG };
      }
    }
  }
}

/**
 * Persist config changes atomically. This runs on the boot-critical path that
 * decides which database opens, so a torn write must never leave a corrupt
 * config for the next startup read, and a Python writer (config_store) may be
 * saving the same file at the same moment. Both go through config-writer's
 * cross-process lock, which re-reads inside the lock, merges, fsyncs a unique
 * 0600 temp, and renames it in. On failure the error is rethrown after logging
 * only its message - never the config or patch, which hold external_db_url.
 */
function writeConfig(patch) {
  fs.mkdirSync(DATA_DIR, { recursive: true });
  try {
    writeLockedConfig(CONFIG_PATH, patch);
  } catch (err) {
    console.error("[db-mode] config persist failed:", err.message);
    throw err;
  }
}

/**
 * Determine the active DATABASE_URL from config + feature flags. The pure
 * decision lives in dbModeDecision; this maps it onto the boot shape
 * { url, useBundledPg, gracePeriod, persistLocal }. app-main.js alone builds the
 * bundled connection string (it owns dbPort and getBundledDbPassword), so the
 * Electron-free decision module never fabricates one.
 */
function resolveDatabaseConfig(dbPort, cfg) {
  const decision = dbModeDecision(cfg);

  if (decision.startExternal) {
    return {
      url: cfg.external_db_url,
      useBundledPg: false,
      gracePeriod: decision.gracePeriod,
      persistLocal: decision.persistLocal,
    };
  }
  return {
    url: `postgresql+asyncpg://celerp:${getBundledDbPassword()}@localhost:${dbPort}/celerp`,
    useBundledPg: true,
    gracePeriod: false,
    persistLocal: decision.persistLocal,
  };
}

/** Build storage-related env vars for API and UI processes. The storage-allowed
 * rule lives once in storageModeDecision (shared with applyStoragePersist), so
 * this only maps the decision onto the boot env. */
function resolveStorageEnv(cfg) {
  const decision = storageModeDecision(cfg);

  if (decision.startS3) {
    return {
      STORAGE_BACKEND: "s3",
      STORAGE_S3_ENDPOINT: cfg.storage_s3_endpoint || "",
      STORAGE_S3_BUCKET: cfg.storage_s3_bucket || "",
      STORAGE_S3_ACCESS_KEY: cfg.storage_s3_access_key || "",
      STORAGE_S3_SECRET_KEY: cfg.storage_s3_secret_key || "",
    };
  }
  return { STORAGE_BACKEND: "local" };
}




// ── Auto-updater ─────────────────────────────────────────────────────────────

/**
 * Auto-update via GitHub Releases (electron-updater).
 *
 * Guard: only active in packaged builds. Dev mode skips the updater so
 * a missing GitHub release file doesn't throw noise at the developer.
 *
 * State machine (update-state.js):
 *   idle -> downloading -> downloaded -> [admin clicks] -> install
 *   idle/downloading -> error on failure; downloaded is final until relaunch
 *
 * A failed download, or an installer that will not start, is told in a dialog
 * that offers the installer to download from the release page; a failed check
 * only shows on the update card.
 *
 * autoInstallOnAppQuit = false: Squirrel/NSIS never install on normal quit.
 * The ONLY install trigger is an explicit admin action (installUpdate IPC).
 * This eliminates background race conditions entirely.
 *
 * Periodic re-check: every 4 hours while the app is running, in case a new
 * version is released while the user has the app open.
 *
 * The updater state (update-state.js) lives here, not in the page, so a page
 * that loads or is restored later replays it via get-update-state.
 */
// get-update-state answers idle until the updater checks (dev builds never check);
// check-for-updates runs the check the user asks for.
// A failure after a check the user asked for is told in a dialog as well.
const updateState = serveUpdateState(ipcMain, () => mainWindow, autoUpdater, app.isPackaged,
  (state) => showUpdateFailure(state));

// Set once the servers have stopped for the installer, so an error then is the install failing.
let installingUpdate = false;

// Celerp restarts after an installer that did not start, with INSTALL_FAILED_ARG and
// the version, so the restarted app shows the failed install. Setup that started and
// then stopped reopens Celerp with UPDATED_ARG as well: the update stopped.
const installFailedArg = process.argv.find((arg) => arg.startsWith(INSTALL_FAILED_ARG));
if (installFailedArg) {
  updateState.installFailed(installFailedArg.slice(INSTALL_FAILED_ARG.length), "",
    process.argv.includes(UPDATED_ARG) ? "stopped" : "install");
}

// Tell the user an update failed, in a dialog they cannot miss, in plain words
// by what failed (state.failure). A download that failed its security check
// offers Check again, never the installer; every other failure offers that
// version's installer to download. Nothing opens or runs unless they choose it.
async function showUpdateFailure(state) {
  const t = translator(path.join(APP_DIR, "ui", "locales"), app.getLocale());
  const verify = state.failure === "verify";
  const advice = t(`shell.update_advice_${state.failure}`, { folder: LOG_DIR });
  const options = {
    type: "warning",
    buttons: [t(verify ? "btn.check_again" : "btn.download_installer"), t("btn.close")],
    defaultId: 0,
    cancelId: 1,
    title: t("shell.update_failed_title"),
    message: t(`shell.update_${state.failure}_failed`),
    detail: state.message ? `${advice}\n\n${t("shell.update_details", { detail: state.message })}` : advice,
  };
  try {
    const win = mainWindow && !mainWindow.isDestroyed() ? mainWindow : null;
    const { response } = await (win ? dialog.showMessageBox(win, options) : dialog.showMessageBox(options));
    if (response !== 0) return;
    if (verify) updateState.checkForUser();
    else await shell.openExternal(state.releaseUrl);
  } catch (err) {
    console.error("[updater] could not show the update failure:", err?.message ?? String(err));
  }
}

// The updater's settings and error handling, once: the refusal screen needs them
// without the checks setupAutoUpdater schedules.
let updaterConfigured = false;
function configureAutoUpdater() {
  if (!app.isPackaged || updaterConfigured) return;
  updaterConfigured = true;

  autoUpdater.autoDownload = true;
  // Setup reopens Celerp when it is done (quitAndInstall runs it with --force-run).
  autoUpdater.autoRunAppAfterInstall = true;
  autoUpdater.autoInstallOnAppQuit = false;
  autoUpdater.logger = updateLogger;
  autoUpdater.allowPrerelease = false;

  autoUpdater.on("error", (err) => {
    // The update card shows every failure and the console keeps it; a failed
    // download is also told in a dialog (serveUpdateState above).
    const message = err?.message ?? String(err);
    console.error("[updater] error:", message);
    // The installer did not start, so Celerp is still running (electron-updater
    // quits only once the installer has started). Its servers have stopped for
    // the installer, so Celerp restarts once the user has read this, showing the
    // failed install.
    if (installingUpdate) {
      installingUpdate = false;
      const { version } = updateState.getUpdateState();
      updateState.installFailed(version, message, "install");
      showUpdateFailure(updateState.getUpdateState()).finally(() => {
        fullRelaunch(app, process.argv, [INSTALL_FAILED_ARG + version]);
      });
    }
  });

  // An update that stopped is also told in a dialog: the user asked for it and saw
  // Celerp close, so the update card or the refusal screen alone could be missed.
  if (updateState.getUpdateState().failure === "stopped") showUpdateFailure(updateState.getUpdateState());
}

function setupAutoUpdater() {
  if (!app.isPackaged) return;
  configureAutoUpdater();

  // After a failed install the user decides when to check again, from the update card.
  if (installFailedArg) return startPeriodicChecks();

  // Delay initial check until the renderer has loaded and registered its IPC handlers.
  // Firing immediately at app-ready risks emitting update-available/log events before
  // the renderer's ipcRenderer.on(...) calls have run, silently dropping them.
  if (mainWindow) {
    mainWindow.webContents.once("did-finish-load", () => {
      updateState.check();
    });
  } else {
    // Fallback: mainWindow not yet created (shouldn't happen in normal flow)
    updateState.check();
  }

  startPeriodicChecks();
}

// electron-updater's own account of its checks, downloads and installs, in
// LOG_DIR/update.log. Opened on its first line; a log that cannot be written never
// stops the updater.
let updateLog;
const updateLogger = Object.fromEntries(["info", "warn", "error"].map((level) => [level, (message) => {
  if (updateLog === undefined) {
    updateLog = openProcessLog("update.log");
    updateLog?.on("error", () => {});
  }
  updateLog?.write(`${new Date().toISOString()} ${level} ${message}\n`);
}]));

// Periodic re-check every 4 hours in case a new release ships while app is open.
// The timer never keeps the process alive by itself.
function startPeriodicChecks() {
  setInterval(() => {
    updateState.check();
  }, 4 * 60 * 60 * 1000).unref();
}

function setLoadingStatus(msg) {
  if (mainWindow && !mainWindow.isDestroyed()) {
    mainWindow.webContents.executeJavaScript(
      `window.setLoadingStatus && window.setLoadingStatus(${JSON.stringify(msg)})`
    ).catch(() => {});
  }
}

// Restart the way the in-app "Restart" button does: drop the sentinel and let
// the API process exit so watchForRestart respawns API + UI, leaving the embedded
// Postgres running, which is quicker than a full relaunch that stops
// and starts everything. Falls back to a full relaunch only if the sentinel can't
// be written or no API process is running. A refused copy has no servers to
// recycle, so it relaunches, which checks the data again.
function requestServerRestart() {
  if (refusal) return fullRelaunch(app, process.argv);
  try {
    const sentinel = path.join(path.dirname(PYTHON_CONFIG_PATH), ".restart_requested");
    fs.writeFileSync(sentinel, "");
    if (apiProcess) {
      apiProcess.kill();   // its exit handler sees the sentinel and respawns servers
      return;
    }
    // No live API process to recycle - fall through to a full relaunch.
    try { fs.unlinkSync(sentinel); } catch { /* ignore */ }
  } catch (e) {
    console.error("[restart] sentinel write failed; falling back to full relaunch:", e);
  }
  fullRelaunch(app, process.argv);
}

function setupAppMenu() {
  // Cross-platform menu. The File menu carries the module workflow (import,
  // open folder, restart) so desktop users find it where they look first;
  // macOS additionally gets the app-name menu with the Uninstall items.
  const fileMenu = {
    label: "File",
    submenu: [
      {
        label: "Import Module…",
        click: () => {
          // The modules page opens its import dialog when ?import=1 is present. A refused
          // copy has no modules page, so its window stays on the refusal screen.
          if (mainWindow && uiPort && !refusal) mainWindow.loadURL(`http://127.0.0.1:${uiPort}/modules?import=1`);
        },
      },
      {
        label: "Open Modules Folder",
        click: () => { shell.openPath(MODULE_DIR); },
      },
      { type: "separator" },
      {
        label: "Restart Celerp",
        click: () => { requestServerRestart(); },
      },
      { type: "separator" },
      { role: "quit" },
    ],
  };

  const darwinAppMenu = {
    label: app.name,
    submenu: [
      { role: "about" },
      { type: "separator" },
      { role: "services" },
      { type: "separator" },
      { role: "hide" },
      { role: "hideOthers" },
      { role: "unhide" },
      { type: "separator" },
      {
        label: "Uninstall Celerp…",
        submenu: [
          {
            label: "Quit and Keep Data",
            click: () => ipcMain.emit("_uninstall-keep-data-menu"),
          },
          {
            label: "Quit and Delete All Data…",
            click: () => ipcMain.emit("_uninstall-delete-data-menu"),
          },
        ],
      },
      { type: "separator" },
      { role: "quit" },
    ],
  };

  const template = process.platform === "darwin"
    ? [darwinAppMenu, fileMenu, { role: "editMenu" }, { role: "viewMenu" }, { role: "windowMenu" }]
    : [fileMenu, { role: "editMenu" }, { role: "viewMenu" }, { role: "windowMenu" }];

  Menu.setApplicationMenu(Menu.buildFromTemplate(template));

  // Wire menu clicks to the same handlers as the IPC calls
  ipcMain.on("_uninstall-keep-data-menu", () => {
    _doUninstallKeepData();
  });
  ipcMain.on("_uninstall-delete-data-menu", () => {
    _doUninstallDeleteData();
  });
}

// Internal helpers called by both menu and IPC
async function _doUninstallKeepData() {
  const { response } = await dialog.showMessageBox(mainWindow, {
    type: "info",
    buttons: ["Cancel", "Quit Celerp"],
    defaultId: 1,
    cancelId: 0,
    title: "Uninstall Celerp",
    message: "Uninstall Celerp",
    detail:
      "To remove the app, drag Celerp from your Applications folder to the Trash.\n\n" +
      "Your data will be preserved at:\n" +
      `${app.getPath("userData")}\n\n` +
      "Click \"Quit Celerp\" to close the app first, then delete it from Applications.",
  });
  if (response === 1) { isQuitting = true; app.quit(); }
}

async function _doUninstallDeleteData() {
  // Delete only DATA_DIR (celerp-data subdirectory), not the full userData dir.
  // Electron holds open handles on Cache/Code Cache/Network/Persistent State inside
  // userData throughout the process lifetime; deleting userData itself leaves those
  // dirs behind on macOS. DATA_DIR is everything Celerp owns (postgres, modules,
  // config, JWT secret); the servers and the database hold files in it open, so
  // they stop first, and nothing is deleted unless they did. On Windows the
  // database may instead sit in the user's private folder under ProgramData
  // (windowsPgPaths), which goes too; when that folder cannot be used it may still
  // hold the database, so nothing is deleted and the user is told why.
  const dataPaths = [DATA_DIR];
  if (process.platform === "win32" && !IS_DEV) {
    let privateRoot;
    try {
      ({ privateRoot } = windowsPgPaths());
    } catch (err) {
      console.error("[uninstall] cannot use the private database folder:", err);
      await dialog.showMessageBox(mainWindow, {
        type: "error",
        title: "Uninstall and Delete All Data",
        message: "Nothing was deleted",
        detail: `${err.message}\n\nCelerp deleted none of your data, because your database may be in that folder.`,
      });
      return;
    }
    if (privateRoot) dataPaths.push(privateRoot);
  }
  const { response } = await dialog.showMessageBox(mainWindow, {
    type: "warning",
    buttons: ["Cancel", "Delete Data & Quit"],
    defaultId: 0,
    cancelId: 0,
    title: "Uninstall and Delete All Data",
    message: "Delete all Celerp data?",
    detail:
      "This will permanently delete:\n\n" +
      dataPaths.map((p) => `• ${p}\n`).join("") + "\n" +
      "This includes your database, configuration, modules, and all business data. " +
      "This cannot be undone.\n\n" +
      (process.platform === "win32"
        ? "After quitting, uninstall Celerp in Settings > Apps to complete removal."
        : "After quitting, drag Celerp from Applications to Trash to complete removal."),
  });
  if (response !== 1) return;
  isQuitting = true;
  if (!(await lifecycle.shutdown())) {
    await dialog.showMessageBox(mainWindow, {
      type: "error",
      title: "Uninstall and Delete All Data",
      message: "Nothing was deleted",
      detail:
        "Celerp could not stop its database, so it deleted none of your data. Restart your " +
        "computer, open Celerp and choose Delete All Data again.\n\n" +
        `Details are in the logs in:\n${LOG_DIR}`,
    });
    app.quit();
    return;
  }
  // A link in the private folder is removed as a link; the program folder it
  // points to is not followed. Windows can briefly hold a file a stopped process
  // had open, so each removal is retried for a moment.
  const failed = [];
  for (const p of dataPaths) {
    try { fs.rmSync(p, { recursive: true, force: true, maxRetries: 5, retryDelay: 200 }); }
    catch (err) {
      console.error("[uninstall] failed to delete data dir:", err);
      failed.push(`• ${p}: ${err.message}`);
    }
  }
  if (failed.length) {
    await dialog.showMessageBox(mainWindow, {
      type: "error",
      title: "Uninstall and Delete All Data",
      message: "Some Celerp data was not deleted",
      detail:
        "Celerp could not delete:\n\n" + failed.join("\n") + "\n\n" +
        "Close any program that is using these folders, then delete them yourself.",
    });
  }
  app.quit();
}

/** What an error says to the user: without Alembic's INFO/DEBUG lines, and never blank. */
function errorText(rawMessage) {
  let raw = rawMessage == null ? "" : String(rawMessage);
  if (raw.trim() === "") {
    raw = `Celerp could not start and no error detail was captured.\n\nCheck the logs in:\n${LOG_DIR}`;
  }
  // Strip alembic INFO/DEBUG lines — keep WARNING/ERROR and anything after them.
  const filtered = raw.split("\n").filter((l) => !/^\s*(INFO|DEBUG)\s+\[/.test(l));
  // If filtering left nothing meaningful, fall back to raw (avoid blank dialog).
  return filtered.join("\n").trim() || raw;
}

/**
 * Show an error (errorText) to the user. Uses a scrollable BrowserWindow instead of
 * the native showErrorBox (which clips on macOS with no scroll). Resolves once
 * the user has closed it, so a caller that quits next never closes it unseen.
 */
function showError(title, message) {
  // Short messages: native box is fine (no clipping risk).
  if (message.length < 400 && !message.includes("\n")) {
    dialog.showErrorBox(title, message);
    return Promise.resolve();
  }

  // Long messages: scrollable BrowserWindow.
  const errWin = new BrowserWindow({
    width: 720,
    height: 480,
    minWidth: 480,
    minHeight: 280,
    resizable: true,
    title,
    alwaysOnTop: true,
    webPreferences: { nodeIntegration: false, contextIsolation: true },
  });
  const escaped = message
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
  const html = `<!DOCTYPE html><html><head><meta charset="utf-8">
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body { font-family: -apple-system, sans-serif; background: #1e1e1e; color: #f0f0f0;
         display: flex; flex-direction: column; height: 100vh; }
  h2 { padding: 14px 16px 10px; font-size: 15px; background: #c0392b;
       color: #fff; flex-shrink: 0; }
  pre { flex: 1; overflow: auto; padding: 14px 16px; font-size: 12px;
        font-family: "SF Mono", Menlo, Consolas, monospace; white-space: pre-wrap;
        word-break: break-word; }
  footer { padding: 10px 16px; background: #2a2a2a; flex-shrink: 0; text-align: right; }
  button { padding: 6px 20px; background: #c0392b; color: #fff; border: none;
           border-radius: 4px; font-size: 13px; cursor: pointer; }
  button:hover { background: #a93226; }
</style></head><body>
<h2>${title.replace(/</g, "&lt;")}</h2>
<pre>${escaped}</pre>
<footer><button onclick="window.close()">Close</button></footer>
</body></html>`;
  const closed = new Promise((resolve) => errWin.once("closed", resolve));
  errWin.loadURL("data:text/html;charset=utf-8," + encodeURIComponent(html));
  return closed;
}

/** What a failed start says to the user: the known reason when there is one, else the error itself. */
function startErrorText(err) {
  const error = errorText(err?.message ?? String(err));
  const fromDatabase = /DiskFull/.test(error);
  // A database on another server reports the disk of that server, not one here.
  if (fromDatabase && !pgInstance) return error;
  return startFailure({ output: error, folder: fromDatabase ? pgDataDir() : undefined }) ?? error;
}

/**
 * Shows an error, then quits once the user has closed it. When a newer version is out, the
 * error comes with Update Celerp: the fault may already be repaired, and a Celerp that cannot
 * start has no other place to say so.
 */
async function failAndQuit(title, err) {
  const error = startErrorText(err);
  try {
    if (!lifecycle.stopping && await newerVersionOut()) {
      await lifecycle.shutdown();
      await showRefusalScreen(updateOffer((t) => ({
        message: `${title}\n\n${error}`, detail: t("shell.update_newer_available"), quit: t("btn.close") })));
      return;
    }
  } catch (offerErr) {
    console.error("[updater] could not offer an update:", offerErr?.message ?? String(offerErr));
  }
  await showError(title, error);
  app.quit();
}

function createWindow() {
  mainWindow = new BrowserWindow({
    width: 1280,
    height: 820,
    minWidth: 900,
    minHeight: 600,
    title: "Celerp",
    icon: path.join(__dirname, "assets", "icon.png"),
    webPreferences: {
      preload: path.join(__dirname, "preload.js"),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,   // preload only uses contextBridge/ipcRenderer, so this is safe
    },
    show: false,
  });

  // Show loading page immediately so there is never a white frame.
  // Main process calls setLoadingStatus() to update the status line
  // while services boot. Once ready, loadURL() switches to the real UI.
  mainWindow.loadFile(LOADING_PAGE);
  mainWindow.once("ready-to-show", () => mainWindow.show());

  mainWindow.webContents.on("did-finish-load", () => {
    showPendingLink();
    drawRefusal();
  });

  // Open external links in the default browser, not in the app. Validate the scheme
  // first so a hostile link can never hand file:/javascript: to the OS via openExternal.
  // Stale self-references (a former uiPort from before a restart) are dropped, not sent
  // to the OS browser: their server is gone and the restart flow reloads the window.
  mainWindow.webContents.setWindowOpenHandler(({ url }) => {
    const verdict = classifyNavigation(url, uiPort, formerUiPorts);
    if (verdict === "allow") return { action: "allow" };
    if (verdict === "external") shell.openExternal(url);
    return { action: "deny" };
  });

  // The app frame only ever loads the local UI (or the bundled loading file). Any
  // attempt to navigate the top frame elsewhere is blocked; real external links go
  // out to the OS browser (validated scheme), never inside the app.
  mainWindow.webContents.on("will-navigate", (event, url) => {
    if (url.startsWith("file://")) return;
    const verdict = classifyNavigation(url, uiPort, formerUiPorts);
    if (verdict === "allow") return;
    event.preventDefault();
    if (verdict === "external") shell.openExternal(url);
  });

  // On macOS, hide the window instead of destroying it when the user clicks
  // the red X. This matches Telegram's behaviour: app stays alive in the
  // background and re-opens instantly when the user clicks the dock icon.
  // The `before-quit` handler (Cmd+Q) still kills all processes and fully exits.
  mainWindow.on("close", (event) => {
    if (process.platform === "darwin" && !isQuitting) {
      event.preventDefault();
      mainWindow.hide();
    }
  });

  mainWindow.on("closed", () => { mainWindow = null; });
}

// ── IPC handlers ─────────────────────────────────────────────────────────────

// install-update: renderer triggers quit-and-install via window.celerp.installUpdate()
// ShipIt (Squirrel.Mac) aborts if ANY instance of the app is running when it tries to
// replace the bundle, so the servers and the database have exited before the
// installer is handed over; its app.quit() then finds nothing left to stop. Only a
// downloaded update that can open the data is handed over (update-state.js installing),
// once: a repeated click while installing is ignored.
ipcMain.on("install-update", async () => {
  if (!updateState.installing()) return;
  isQuitting = true;  // prevent the macOS hide-on-close handler from blocking quit
  await lifecycle.shutdown();
  installingUpdate = true;
  // Not silent: setup shows its progress window, and reopens Celerp when it is done.
  autoUpdater.quitAndInstall(false);
});

// restart-app: renderer triggers a full relaunch via window.celerp.restartApp()
// to apply a saved infrastructure change (DB/storage mode), or from the refusal
// screen's Restart Now. A cold start re-runs
// resolveDatabaseConfig(readConfig()) against the newly-saved celerp-config.json,
// which is the only path that opens the new database - the sentinel-recycle path
// reuses the boot-bound dbUrl and would not apply it.
ipcMain.on("restart-app", () => fullRelaunch(app, process.argv));

// quit-app: the refusal screen's Quit. Closing the window would only hide it on macOS.
ipcMain.on("quit-app", () => app.quit());

// open-external: window.celerp.openExternal() opens a web address in the system
// browser (Google sign-in refuses to run inside an app window). Same rule as the
// window's own links: an email link opens the mail app and any other scheme is dropped.
ipcMain.handle("open-external", (_event, url) => {
  if (classifyNavigation(url, uiPort, formerUiPorts) === "external") return shell.openExternal(url);
});

// get-version: renderer fetches the current app version
ipcMain.handle("get-version", () => app.getVersion());

// Modules page bridge: open the modules folder in the OS file manager, and a
// native folder picker for Import Module (the picked path goes to the local
// API, which validates and installs it - same code path as the zip upload).
ipcMain.handle("open-modules-folder", () => shell.openPath(MODULE_DIR));
ipcMain.handle("pick-module-folder", async () => {
  const r = await dialog.showOpenDialog(mainWindow, { properties: ["openDirectory"] });
  return (r.canceled || !r.filePaths.length) ? null : r.filePaths[0];
});

// ── Uninstall IPC handlers ───────────────────────────────────────────────────

// uninstall-keep-data: quit without touching user data.
ipcMain.handle("uninstall-keep-data", () => _doUninstallKeepData());

// uninstall-delete-data: delete all user data then quit.
ipcMain.handle("uninstall-delete-data", () => _doUninstallDeleteData());

// ── Windows: a start by hand while setup runs ───────────────────────────────
// Setup is replacing the app folder, so this copy says Celerp is being updated and
// quits before it runs anything; setup opens Celerp when it is done.
if (setupRunning({ platform: process.platform, argv: process.argv, tempDir: os.tmpdir(),
                   spawnSync: childProcess.spawnSync, log: console.warn })) {
  app.whenReady().then(() => {
    const t = translator(path.join(APP_DIR, "ui", "locales"), app.getLocale());
    return dialog.showMessageBox({ type: "info", title: "Celerp", message: t("shell.update_setup_running"),
                                   buttons: [t("btn.close")] });
  }).catch((err) => console.error("[startup] could not say that setup runs:", err?.message ?? String(err)))
    .finally(() => app.quit());
  return;  // CommonJS module: top-level return is valid
}

// ── Windows: de-elevate before doing anything else ──────────────────────────
// The bundled Postgres refuses to run under a Windows administrator token. The
// token state is read from the app's own access token (deelevation.js): an
// elevated start with UAC on relaunches through Explorer, which starts the copy
// with the user's standard token; an administrator with UAC off boots here and
// starts Postgres with the administrator rights removed. This must run BEFORE the
// single-instance lock so the relaunched copy can acquire it.
function windowsTokenState() {
  try {
    return childProcess.execFileSync(pythonBin(), ["-I", RESTRICTED_LAUNCHER, "--token-state"], {
      encoding: "utf8", timeout: 15000, windowsHide: true,
    }).trim();
  } catch (e) {
    console.error("[startup] could not read the Windows token state; starting Postgres restricted:", e);
    return null;
  }
}

const deelevationMarker = path.join(app.getPath("userData"), "deelevate-attempt");
let deelevation = process.platform === "win32"
  ? startupDeelevation({ token: windowsTokenState(), markerPath: deelevationMarker, now: Date.now() })
  : "boot";

if (deelevation === "relaunch") {
  if (relaunchThroughExplorer({
    spawnSync: childProcess.spawnSync, systemRoot: process.env.SystemRoot, exePath: process.execPath,
    markerPath: deelevationMarker,
  })) {
    console.log("[startup] elevated launch detected; the copy relaunched through Explorer has started (Postgres cannot run as admin)");
    app.quit();
    return;  // stop the elevated instance (CommonJS module: top-level return is valid)
  }
  console.error("[startup] booting here with Postgres restricted instead");
  deelevation = "boot-restricted";
}

// ── Single-instance lock ─────────────────────────────────────────────────────

const gotLock = app.requestSingleInstanceLock();
if (!gotLock) {
  app.quit();
} else {
  app.on("second-instance", (_event, argv) => {
    acceptLinkArgs(argv);
    if (mainWindow) {
      if (mainWindow.isMinimized()) mainWindow.restore();
      mainWindow.show();
      mainWindow.focus();
    }
  });
}

// macOS passes application links through open-url, including before ready.
app.on("open-url", (event, url) => {
  event.preventDefault();
  acceptLinkUrl(url);
});

// ── App lifecycle ────────────────────────────────────────────────────────────

app.whenReady().then(async () => {
  if (app.isPackaged && typeof app.setAsDefaultProtocolClient === "function") {
    app.setAsDefaultProtocolClient("celerp");
  }
  // ── macOS DMG guard ───────────────────────────────────────────────────────
  // Detect if the user launched Celerp directly from a mounted disk image
  // instead of installing it to /Applications first. The app bundle will be
  // under /Volumes/* which is always read-only; alembic and embedded-postgres
  // will immediately fail with EROFS. Block early with a clear message.
  if (process.platform === "darwin" && app.isPackaged) {
    const appPath = app.getAppPath();
    if (appPath.startsWith("/Volumes/")) {
      dialog.showMessageBoxSync({
        type: "warning",
        title: "Install Celerp First",
        message: "Celerp is running from a disk image and cannot save data.",
        detail:
          "To install Celerp:\n\n" +
          "1. Open Finder and locate the Celerp disk image.\n" +
          "2. Drag Celerp into the Applications folder.\n" +
          "3. Open Celerp from your Applications folder (or Launchpad).\n\n" +
          "You can then eject the disk image.",
        buttons: ["Quit"],
        defaultId: 0,
      });
      app.exit(0);
      return;
    }
  }

  setupAppMenu();
  try {
    if (DEV_MODE) {
      // Skip Postgres/Python management — connect to already-running local services.
      // Usage: CELERP_DEV_MODE=1 pnpm start
      console.log(`[DEV_MODE] Connecting to existing services — API :${DEV_API_PORT}, UI :${DEV_UI_PORT}`);
      apiPort = DEV_API_PORT;
      uiPort = DEV_UI_PORT;
      await waitForPort(apiPort, { attempts: 5 }).catch(() => {
        throw new Error(`DEV_MODE: FastAPI not found on port ${apiPort}. Start it first with:\n  uvicorn celerp.main:app --port ${apiPort}`);
      });
      await waitForPort(uiPort, { attempts: 5 }).catch(() => {
        throw new Error(`DEV_MODE: UI not found on port ${uiPort}. Start it first with:\n  uvicorn ui.app:app --port ${uiPort}`);
      });
      createWindow();
      mainWindow.loadURL(`http://127.0.0.1:${uiPort}`);
      return;
    }

    const dbPort = await getFreePort();
    let cfg = readConfigOrAsk();
    if (!cfg) {
      app.exit(0);
      return;
    }
    let dbConfig = resolveDatabaseConfig(dbPort, cfg);
    let storageDecision = storageModeDecision(cfg);

    // Entitlement preflight: only when the cached decision for EITHER external
    // resource would fall back to local yet a configured target is still on file
    // - a previously active external database or S3 store whose grace has
    // lapsed. Refresh the subscription from the relay before choosing either
    // resource, so a renewal keeps them external and a relay we cannot reach
    // asks rather than silently forking data between an external and a local
    // store.
    const dbLapsed = dbConfig.persistLocal && cfg.external_db_url;
    const storageLapsed = storageDecision.persistLocal && cfg.storage_s3_endpoint;
    if (dbLapsed || storageLapsed) {
      for (let resolved = false; !resolved; ) {
        const gate = preflightGate(cfg, dbConfig, storageDecision, runEntitlementPreflight());
        if (gate.action === "external") {
          // The refreshed flags were written to disk by the one Python writer;
          // re-read and recompute both decisions so the external resources open
          // with the renewed entitlement and nothing is persisted as local.
          cfg = readConfigOrAsk();
          if (!cfg) {
            app.exit(0);
            return;
          }
          dbConfig = resolveDatabaseConfig(dbPort, cfg);
          storageDecision = storageModeDecision(cfg);
          resolved = true;
        } else if (gate.action === "fallback") {
          resolved = true; // Falls through to the local-fallback persists below.
        } else {
          // UNREACHABLE: never switch a resource silently. Ask, with no timer
          // default and exactly three choices. The detail names every affected
          // resource so the user cannot miss what will diverge.
          const affectedText = affectedResources(dbLapsed, storageLapsed);
          const choice = dialog.showMessageBoxSync({
            type: "warning",
            title: "Subscription Check Failed",
            message: "Celerp could not confirm your subscription.",
            detail:
              `Your ${affectedText} was in use, but the subscription could not be verified right now.\n\n` +
              `Retry the check, continue with local data (your local and ${affectedText} data will diverge until you reconnect), or quit.`,
            buttons: ["Retry", "Continue with local data", "Quit"],
            defaultId: 0,
            cancelId: 2,
          });
          if (choice === 0) {
            continue; // Loop back and re-run the preflight.
          } else if (choice === 1) {
            resolved = true; // Proceed to the local-fallback persists below.
          } else {
            app.exit(0);
            return;
          }
        }
      }
    }

    // Create the main window immediately so user sees the loading page (no white frame).
    createWindow();

    // Show grace period warning if applicable
    if (dbConfig.gracePeriod) {
      setLoadingStatus("Your Celerp Team subscription has lapsed. External database remains active for up to 15 days. Please renew at celerp.com/subscribe.");
    }

    const opened = await openData({
      startPostgres: dbConfig.useBundledPg && (async () => {
        setLoadingStatus("Starting database…");
        await startPostgres(dbPort);
        dbConfig.url = resolveDatabaseConfig(dbPort, cfg).url; // the start may have set a new password
      }),
      // An older copy (an old installer or download run again) must not open data a
      // newer Celerp has used: its migrations and module seeding would rewind it.
      mayOpenData: () => {
        setLoadingStatus("Checking your data…");
        return mayOpenDatabase(dbConfig.url);
      },
      // When grace has expired (external was selected but neither entitlement nor
      // grace remains) persist db_mode=local before the API and gateway start, so
      // the next boot opens the local database and this write cannot race the
      // gateway feature-flag persister. external_db_url is preserved untouched.
      applyDbModePersist: () => applyDbModePersist(cfg, dbConfig, writeConfig),
      // Same fallback for external storage, off the SAME re-read decision the gate
      // resolved against (not a fresh recompute of a stale cfg): when grace has
      // expired, persist storage_mode=local so the next boot uses local storage.
      // The storage_s3_* settings are preserved so the customer can reselect S3
      // after renewing.
      applyStoragePersist: () => applyStoragePersist(cfg, storageDecision, writeConfig),
      seedDefaultModules: () => {
        setLoadingStatus("Loading modules…");
        seedDefaultModules();
      },
      runMigrations: () => {
        setLoadingStatus("Running migrations…");
        runMigrations(dbConfig.url);
      },
      startApi: async () => {
        // Pre-allocate both ports so each process env carries both values.
        // GatewayClient runs inside the API process and needs to know the UI port
        // for its reverse-proxy routing; allocating upfront avoids a null race.
        // CELERP_API_PORT lets the CI boot-smoke (and debugging / firewalled installs)
        // pin the API port; unset -> a free port, i.e. unchanged behavior for users.
        const _pinApi = parseInt(process.env.CELERP_API_PORT || "", 10);
        apiPort = Number.isInteger(_pinApi) && _pinApi > 0 ? _pinApi : await getFreePort();
        uiPort = await getFreePort(apiPort);
        setLoadingStatus("Starting API server…");
        await startApi(dbConfig.url, cfg);
      },
      startUi: async () => {
        setLoadingStatus("Starting UI server…");
        await startUi(dbConfig.url, cfg);
      },
    });
    if (!opened) return;

    // A restart picks up saved changes; while the file cannot be read, the servers come
    // back with the choices they were running with.
    const latestConfig = () => {
      try {
        cfg = readConfig();
      } catch (err) {
        console.error("[db-mode] config unreadable, keeping the last one:", err.message);
      }
      return cfg;
    };
    watchForRestart(dbConfig.url, {
      getApiProcess: () => apiProcess,
      getUiProcess: () => uiProcess,
      setUiProcess: (p) => { uiProcess = p; },
      startApi: async (url) => {
        if (uiPort) formerUiPorts.add(uiPort);  // remember the dying port: see classifyNavigation
        // A restart can follow a backup restore that replaced the database wholesale
        // (possibly with an older schema). Check and reconcile it before the servers
        // come back, exactly like a cold boot; skipping this leaves the code querying
        // columns the restored schema does not have. A refusal has already stopped
        // the servers and told the user; returning it keeps the UI from starting.
        return reopenData({
          mayOpenData: () => mayOpenDatabase(url),
          runMigrations: () => runMigrations(url),
          startApi: async () => {
            apiPort = await getFreePort();
            uiPort = await getFreePort(apiPort);
            await startApi(url, latestConfig());
          },
        });
      },
      startUi: (url) => startUi(url, latestConfig()),
      // Sentinel must live next to PYTHON_CONFIG_PATH so Python's config_path().parent
      // resolves to the same directory that Electron watches.
      sentinelPath: path.join(path.dirname(PYTHON_CONFIG_PATH), ".restart_requested"),
      onWatching: publishApiPort,
      onStopped: withdrawApiPort,
      isStopping: () => lifecycle.stopping,
      trackRestart: lifecycle.trackRestart,
      onCrash: (err) => {
        failAndQuit("Celerp crashed", err);
      },
      onRestart: () => {
        // After respawn, API and UI are on new ports. Reload the page the window
        // was showing on the new uiPort, so it is no longer pointed at the dead
        // old port and the user stays where they were.
        if (mainWindow) {
          mainWindow.loadURL(restartUrl(mainWindow.webContents.getURL(), uiPort, formerUiPorts));
        }
      },
    });

    // Switch from loading page to the real UI
    mainWindow.loadURL(`http://127.0.0.1:${uiPort}`);

    if (!IS_DEV) {
      setupAutoUpdater();
    }
  } catch (err) {
    // Record why startup failed so it is recoverable from the data dir after the
    // error dialog is dismissed.
    try { fs.appendFileSync(path.join(LOG_DIR, "startup-error.log"), `${new Date().toISOString()} ${err?.stack ?? err}\n`); } catch { /* ignore */ }
    await failAndQuit("Celerp failed to start", err);
  }
});

app.on("window-all-closed", () => {
  if (process.platform !== "darwin") app.quit();
});

app.on("activate", () => {
  // Dock icon clicked: show the hidden window (Mac hide-on-close) or create
  // a new one if it was genuinely destroyed (shouldn't normally happen).
  if (mainWindow) mainWindow.show();
  else if (uiPort) createWindow();
});

// Electron does not wait for an async before-quit, so the first quit is held until
// the servers and the database have stopped, and then the app quits again.
app.on("before-quit", (event) => {
  isQuitting = true;
  if (lifecycle.stopped) return;
  event.preventDefault();
  if (lifecycle.stopping) return;
  applyRelaySleepState(false);  // C4: release the power-save assertion (also auto-released on exit)
  lifecycle.shutdown().then(() => app.quit());
});

for (const s of ["SIGTERM", "SIGINT"]) process.on(s, () => app.quit());
