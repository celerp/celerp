// Copyright (c) 2026 Noah Severs
// SPDX-License-Identifier: BUSL-1.1
//
// Windows: when the user's private database folder under ProgramData cannot be
// used, the message says what to do with it. Anything that may hold the user's
// database is never to be removed.
"use strict";

const childProcessReal = require("child_process");
const { loadAppMain } = require("./app-main-loader.lib");

const FOLDER = "C:\\ProgramData\\Celerp-S-1-5-21-9";

function refusedWith(reason) {
  return refusedBy(jest.fn(() => ({ status: 1, stdout: "", stderr: reason && `win_restricted_launch: ${reason}\n` })));
}

function refusedBy(spawnSync) {
  const { windowsPrivateRoot } = loadAppMain({
    platform: "win32",
    extraFakes: { child_process: { ...childProcessReal, spawnSync } },
  });
  const programData = process.env.ProgramData;
  process.env.ProgramData = "C:\\ProgramData";
  try {
    windowsPrivateRoot();
  } catch (e) {
    return e.message;
  } finally {
    if (programData === undefined) delete process.env.ProgramData;
    else process.env.ProgramData = programData;
  }
  throw new Error("the folder was not refused");
}

test("a folder of the user's own that other accounts can open is kept, never to be removed", () => {
  const message = refusedWith(`${FOLDER} can be opened by other accounts`);
  expect(message).toContain(`${FOLDER} can be opened by other accounts`);
  expect(message).toContain("do not delete it");
  expect(message).not.toContain("remove that folder");
  expect(message).not.toContain("Your data is not affected");
});

// Whose the folder is, or what is in it, is not known in any of these: the user's own
// folder shows another owner after an administrator takes it over, a link may lead to a
// database moved to another drive, and the check itself can fail.
test.each([
  `${FOLDER} belongs to another account (S-1-5-32-544)`,
  `${FOLDER} is a link to another place`,
  `${FOLDER} cannot be read`,
  `${FOLDER} has an access list Celerp cannot read ()`,
  "GetNamedSecurityInfoW failed (error 5)",
  "",
])("a folder that may hold the database is never to be removed: %s", (reason) => {
  const message = refusedWith(reason);
  expect(message).toContain("It may hold your database, so do not delete it");
  expect(message).toContain("Start Celerp again");
  expect(message).not.toMatch(/remove that|Your data is not affected/);
});

test("a file in the folder's place holds no database, so it is to be removed", () => {
  const message = refusedWith(`${FOLDER} is not a folder`);
  expect(message).toContain("remove that file");
  expect(message).toContain("Your data is not affected");
});

test("a slow PC gets five minutes, and running out of them says nothing about whose the folder is", () => {
  const spawnSync = jest.fn(() => ({ status: null, stdout: "", stderr: "",
    error: Object.assign(new Error("spawnSync python.exe ETIMEDOUT"), { code: "ETIMEDOUT" }) }));
  expect(refusedBy(spawnSync)).toBe("Windows took too long to prepare Celerp's folder. Start Celerp again.");
  expect(spawnSync.mock.calls[0][2].timeout).toBe(5 * 60 * 1000);
});
