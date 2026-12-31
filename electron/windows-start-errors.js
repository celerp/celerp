// Copyright (c) 2026 Noah Severs
// SPDX-License-Identifier: BUSL-1.1
//
// Turns the known ways Celerp or its bundled database fails to start into a message
// the user can act on: a full disk on every system, and the ways Windows stops the
// database. Anything not recognised here keeps its original error.
"use strict";

const fs = require("fs");
const path = require("path");

// STATUS_DLL_NOT_FOUND (0xC0000135): Windows could not find a DLL the program
// needs. Node reports it unsigned; a signed 32-bit reader sees it negative.
const DLL_NOT_FOUND_CODES = new Set([0xC0000135, 0xC0000135 - 0x100000000]);

const MISSING_COMPONENT =
  "A Windows component Celerp needs is missing. Reinstall Celerp, or install the " +
  "Microsoft Visual C++ Redistributable (x64): https://aka.ms/vs/17/release/vc_redist.x64.exe";

const ADMIN_WITHOUT_UAC =
  "Celerp cannot start from an administrator account with User Account Control " +
  "turned off. Turn on UAC, or sign in with a standard Windows account.";

// Postgres's own refusal to run under an administrator token, initdb failing to
// drop those rights itself, and the failure prefix of
// celerp/win_restricted_launch.py (keep the two sides in step).
const ADMIN_REFUSAL = /administrative permissions|could not re-execute with restricted token|win_restricted_launch:/;

// A full disk as Postgres, Python and Node report it, and as Windows itself does (its
// error 112, whose text is in the language of the PC).
const DISK_FULL = /no space left on device|\bENOSPC\b|not enough space on the disk|\b(?:WinError|error code) 112\b/i;
// Postgres gives the same reason when the system is out of semaphores or shared memory.
const NOT_THE_DISK = /semaphore|shared memory/i;

/**
 * The user-facing message for a start failure, or null when it is not one we
 * recognise. `output` is what the failed step printed or its error. `folder` is given
 * only when that step is known to write there: a wrong one sends the user to free space
 * on a drive that is not full.
 */
function startFailure({ exitCode, output = "", folder }) {
  if (output.split("\n").some((line) => DISK_FULL.test(line) && !NOT_THE_DISK.test(line))) {
    return `The disk is full, so Celerp cannot run. Free some space${folder ? ` on the drive that holds ${folder}` : ""}, ` +
      "then start Celerp again and it will carry on from there. None of your data was removed.";
  }
  if (DLL_NOT_FOUND_CODES.has(exitCode)) return MISSING_COMPONENT;
  if (ADMIN_REFUSAL.test(output)) return ADMIN_WITHOUT_UAC;
  return null;
}

/**
 * The message for a database that would not start for a reason not recognised
 * above. The folder is named and left exactly as it was; `reason` is the original
 * error. Postgres writes postmaster.opts every time it starts, so a folder without
 * it never finished setting up and can be moved aside for a fresh one; a folder
 * with it holds data that has been used, and moving it would hide that data.
 */
function clusterStartFailure(dataDir, reason) {
  const hasStarted = fs.existsSync(path.join(dataDir, "postmaster.opts"));
  return `Celerp's database in ${dataDir} could not start. Nothing in it was changed or removed. ` +
    (hasStarted
      ? "Restart your PC and start Celerp again. If it still does not start, keep that folder as it is and report the problem at https://github.com/celerp/celerp/issues with the details below."
      : "It never finished setting up, so move that folder somewhere else (keep it) and start Celerp again to set up a new database.") +
    (reason ? ` Details: ${reason}` : "");
}

module.exports = { startFailure, clusterStartFailure };
