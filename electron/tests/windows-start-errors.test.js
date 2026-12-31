// Copyright (c) 2026 Noah Severs
// SPDX-License-Identifier: BUSL-1.1
//
// A start that fails for a known reason tells the user what to do about it.
"use strict";

const fs = require("fs");
const os = require("os");
const path = require("path");
const { startFailure, clusterStartFailure } = require("../windows-start-errors");

const VC_REDIST = "https://aka.ms/vs/17/release/vc_redist.x64.exe";

describe("startFailure", () => {
  test("a missing DLL (0xC0000135) points at the Visual C++ runtime, as Node reports it", () => {
    const message = startFailure({ exitCode: 3221225781 });
    expect(message).toContain("A Windows component Celerp needs is missing.");
    expect(message).toContain("Microsoft Visual C++ Redistributable (x64)");
    expect(message).toContain(VC_REDIST);
  });

  test("a missing DLL read as a signed exit code gives the same message", () => {
    expect(startFailure({ exitCode: -1073741515 })).toBe(startFailure({ exitCode: 3221225781 }));
  });

  test("Postgres refusing an administrator token asks for UAC or a standard account", () => {
    const output = "Execution of PostgreSQL by a user with administrative permissions is not\npermitted.\n";
    expect(startFailure({ exitCode: 1, output })).toBe(
      "Celerp cannot start from an administrator account with User Account Control turned off. " +
      "Turn on UAC, or sign in with a standard Windows account.");
  });

  test("the restricted launcher failing gives the same UAC message", () => {
    const output = "win_restricted_launch: CreateRestrictedToken failed (error 5)\n";
    expect(startFailure({ exitCode: 1, output })).toContain("Turn on UAC");
  });

  test("initdb failing to drop the administrator rights gives the same UAC message", () => {
    const output = "initdb: error: could not re-execute with restricted token: error code 5\n";
    expect(startFailure({ exitCode: 1, output })).toContain("Turn on UAC");
  });

  test.each([
    ["initdb", "initdb: error: could not write to file \"pg/pg_wal/000000010000000000000001\": No space left on device\ninitdb: removing contents of data directory"],
    ["the database", 'FATAL:  could not write lock file "postmaster.pid": No space left on device'],
    ["Python", "OSError: [Errno 28] No space left on device"],
    ["the app", "ENOSPC: no space left on device, write"],
    ["Windows", "OSError: [WinError 112] There is not enough space on the disk"],
    ["Windows in another language", "OSError: [WinError 112] Auf dem Datentr\u00e4ger ist nicht genug Speicherplatz verf\u00fcgbar"],
  ])("a full disk reported by %s names the folder, what to do and that nothing was removed", (_from, output) => {
    expect(startFailure({ exitCode: 1, output, folder: "/data/pg" })).toBe(
      "The disk is full, so Celerp cannot run. Free some space on the drive that holds /data/pg, " +
      "then start Celerp again and it will carry on from there. None of your data was removed.");
  });

  test("a full disk whose folder is not known is reported without naming a drive", () => {
    expect(startFailure({ output: "OSError: [Errno 28] No space left on device" })).toBe(
      "The disk is full, so Celerp cannot run. Free some space, " +
      "then start Celerp again and it will carry on from there. None of your data was removed.");
  });

  test("a system out of semaphores or shared memory is not called a full disk", () => {
    expect(startFailure({ exitCode: 1, output: "FATAL:  could not create semaphores: No space left on device" })).toBeNull();
    expect(startFailure({ exitCode: 1, output: "FATAL:  could not create shared memory segment: No space left on device" })).toBeNull();
  });

  test("any other failure keeps its original error", () => {
    expect(startFailure({ exitCode: 1, output: "FATAL: could not bind IPv4 address" })).toBeNull();
    expect(startFailure({ exitCode: null })).toBeNull();
  });

  test("no message carries an em dash", () => {
    expect(startFailure({ exitCode: 3221225781 })).not.toMatch(/\u2014/);
    expect(startFailure({ exitCode: 1, output: "administrative permissions" })).not.toMatch(/\u2014/);
  });
});

describe("clusterStartFailure", () => {
  // A database folder as it is left on disk: one that never finished setting up, or
  // one Postgres has run before (it writes postmaster.opts each time it starts).
  function dataDir({ hasStarted }) {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "celerp-pg-"));
    fs.writeFileSync(path.join(dir, "PG_VERSION"), "17\n");
    if (hasStarted) fs.writeFileSync(path.join(dir, "postmaster.opts"), "postgres -D pg\n");
    return dir;
  }

  test("a database that never finished setting up: names the folder and says to move it aside", () => {
    const dir = dataDir({ hasStarted: false });
    const message = clusterStartFailure(dir, "postgres exited before it was ready");
    expect(message).toContain(dir);
    expect(message).toMatch(/nothing in it was changed or removed/i);
    expect(message).toMatch(/move that folder somewhere else/i);
    expect(message).toContain("postgres exited before it was ready");
    expect(message).not.toMatch(/\u2014/);
  });

  test("a database that has run before is never called unfinished or sent to be moved aside", () => {
    const dir = dataDir({ hasStarted: true });
    const message = clusterStartFailure(dir, "postgres exited before it was ready");
    expect(message).toContain(dir);
    expect(message).toMatch(/nothing in it was changed or removed/i);
    expect(message).not.toMatch(/move that folder|never finished|set up a new database|backup/i);
    expect(message).toMatch(/restart/i);
    expect(message).toContain("postgres exited before it was ready");
    expect(message).not.toMatch(/\u2014/);
  });

  test("an error with no reason still gets the message", () => {
    const dir = dataDir({ hasStarted: false });
    expect(clusterStartFailure(dir, "")).toContain(dir);
  });
});
