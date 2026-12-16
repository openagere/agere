import assert from "node:assert/strict";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";

import { checkUpdate } from "./bin/update.mjs";

function setup(t) {
  const home = mkdtempSync(path.join(tmpdir(), "agere-npm-"));
  t.after(() => rmSync(home, { recursive: true, force: true }));
  const write = (name, value) =>
    writeFileSync(path.join(home, name), JSON.stringify(value));
  const startup = (enableUpdateChecks, cachedAt = Date.now() / 1000) =>
    write("ui_startup_config.json", { enableUpdateChecks, cachedAt });
  return { home, startup, write };
}

test("refreshes in the background and reports only a newer stable npm version", async (t) => {
  const { home, startup } = setup(t);
  startup(true);
  let calls = 0;
  const messages = [];
  const check = (version) => checkUpdate(home, version, async () => {
    calls++;
    return "1.10.0";
  }, message => messages.push(message));
  await check("1.9.0");
  assert.deepEqual(messages, []);
  await check("1.9.0");
  await check("1.10.0");
  await check("2.0.0");
  assert.equal(calls, 1);
  assert.equal(messages.length, 1);
  assert.match(messages[0], /1\.9\.0 → 1\.10\.0.*npm install -g @openagere\/agere@latest/);
});

test("missing, disabled or expired startup preferences suppress all checks", async (t) => {
  const { home, startup } = setup(t);
  let calls = 0;
  const check = () => checkUpdate(home, "1.0.0", async () => { calls++; });
  await check();
  startup(false);
  await check();
  startup(true, 0);
  await check();
  assert.equal(calls, 0);
});

test("ignores offline failures, platform versions and stale results", async (t) => {
  const { home, startup, write } = setup(t);
  startup(true);
  write("npm-update.json", { latest: "3.0.0", checkedAt: Date.now() - 21 * 3600000 });
  const messages = [];
  for (const result of [null, "2.0.0-win32-x64", "invalid", null]) {
    await checkUpdate(home, "1.0.0", async () => {
      if (!result) throw new Error("offline");
      return result;
    }, message => messages.push(message));
  }
  assert.deepEqual(messages, []);
});
