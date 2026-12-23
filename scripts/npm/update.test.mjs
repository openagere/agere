import assert from "node:assert/strict";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { PassThrough } from "node:stream";
import test from "node:test";

import {
  UPDATE_COMMAND,
  dismissUpdate,
  pendingUpdate,
  promptUpdate,
  refreshLatest,
  runningFromInstall,
} from "./bin/update.mjs";

function setup(t) {
  const home = mkdtempSync(path.join(tmpdir(), "agere-npm-"));
  t.after(() => rmSync(home, { recursive: true, force: true }));
  const write = (name, value) =>
    writeFileSync(path.join(home, name), JSON.stringify(value));
  const read = (name) => JSON.parse(readFileSync(path.join(home, name), "utf8"));
  const startup = (enableUpdateChecks, cachedAt = Date.now() / 1000) =>
    write("ui_startup_config.json", { enableUpdateChecks, cachedAt });
  return { home, read, startup, write };
}

test("refreshes once within 20h and reports only a newer stable npm version", async (t) => {
  const { home, startup } = setup(t);
  startup(true);
  let calls = 0;
  const lookup = async () => {
    calls++;
    return "1.10.0";
  };

  assert.equal(pendingUpdate(home, "1.9.0"), null);
  await refreshLatest(home, "1.9.0", lookup);
  await refreshLatest(home, "1.9.0", lookup);
  assert.equal(calls, 1);

  assert.equal(pendingUpdate(home, "1.9.0"), "1.10.0");
  assert.equal(pendingUpdate(home, "1.10.0"), null);
  assert.equal(pendingUpdate(home, "2.0.0"), null);
});

test("missing, disabled or expired startup preferences suppress all checks", async (t) => {
  const { home, startup } = setup(t);
  let calls = 0;
  const lookup = async () => {
    calls++;
    return "2.0.0";
  };

  await refreshLatest(home, "1.0.0", lookup);
  assert.equal(pendingUpdate(home, "1.0.0"), null);

  startup(false);
  await refreshLatest(home, "1.0.0", lookup);
  assert.equal(pendingUpdate(home, "1.0.0"), null);

  startup(true, 0);
  await refreshLatest(home, "1.0.0", lookup);
  assert.equal(pendingUpdate(home, "1.0.0"), null);

  assert.equal(calls, 0);
});

test("keeps showing the cached version when refresh fails or returns invalid versions", async (t) => {
  const { home, startup, write } = setup(t);
  startup(true);
  write("npm-update.json", { latest: "3.0.0", checkedAt: Date.now() - 21 * 3600000 });
  assert.equal(pendingUpdate(home, "1.0.0"), "3.0.0");

  let staleRefreshCalls = 0;
  for (const result of [null, "2.0.0-win32-x64", "invalid", null]) {
    await refreshLatest(home, "1.0.0", async () => {
      staleRefreshCalls++;
      if (!result) throw new Error("offline");
      return result;
    });
    assert.equal(pendingUpdate(home, "1.0.0"), "3.0.0");
  }
  assert.equal(staleRefreshCalls, 4);

  // Confirm a single stale cache triggers lookup once.
  const freshCheck = setup(t);
  freshCheck.startup(true);
  freshCheck.write("npm-update.json", {
    latest: "3.0.0",
    checkedAt: Date.now() - 21 * 3600000,
  });
  let calls = 0;
  await refreshLatest(freshCheck.home, "1.0.0", async () => {
    calls++;
    return "3.1.0";
  });
  assert.equal(calls, 1);
  assert.equal(pendingUpdate(freshCheck.home, "1.0.0"), "3.1.0");
});

test("dismissUpdate hides only the dismissed version until a newer version arrives", async (t) => {
  const { home, read, startup, write } = setup(t);
  startup(true);
  write("npm-update.json", { latest: "1.10.0", checkedAt: Date.now() });

  assert.equal(pendingUpdate(home, "1.9.0"), "1.10.0");
  dismissUpdate(home, "1.10.0");
  assert.equal(pendingUpdate(home, "1.9.0"), null);
  assert.equal(read("npm-update.json").dismissed, "1.10.0");

  // Expire cache and refresh to a newer version; dismissed should be preserved.
  write("npm-update.json", {
    latest: "1.10.0",
    checkedAt: Date.now() - 21 * 3600000,
    dismissed: "1.10.0",
  });
  assert.equal(pendingUpdate(home, "1.9.0"), null);
  await refreshLatest(home, "1.9.0", async () => "1.11.0");
  assert.equal(read("npm-update.json").dismissed, "1.10.0");
  assert.equal(pendingUpdate(home, "1.9.0"), "1.11.0");
});

test("promptUpdate handles keyboard choices and renders update command", async () => {
  const run = async (events) => {
    const input = new PassThrough();
    input.isTTY = false;
    const output = new PassThrough();
    output.isTTY = false;
    let rendered = "";
    output.on("data", (chunk) => {
      rendered += chunk.toString("utf8");
    });

    const promise = promptUpdate("0.0.1", "0.0.8", input, output);
    for (const [str, key] of events) {
      input.emit("keypress", str, key);
    }
    const choice = await promise;
    return { choice, rendered };
  };

  const enterRes = await run([["\r", { name: "return" }]]);
  assert.equal(enterRes.choice, "update");
  assert.match(enterRes.rendered, /Update available!/);
  assert.ok(enterRes.rendered.includes(UPDATE_COMMAND));

  const downEnter = await run([
    ["", { name: "down" }],
    ["\r", { name: "return" }],
  ]);
  assert.equal(downEnter.choice, "skip");

  const key3 = await run([["3", { name: "3" }]]);
  assert.equal(key3.choice, "dismiss");

  const esc = await run([["\x1b", { name: "escape" }]]);
  assert.equal(esc.choice, "skip");

  const ctrlC = await run([["\x03", { ctrl: true, name: "c" }]]);
  assert.equal(ctrlC.choice, "quit");
});

test("runningFromInstall matches only other processes inside the vendor dir", () => {
  const vendor = path.join(tmpdir(), "Vendor");
  const fake = () => [
    { pid: 101, name: "agere-tui.exe", path: path.join(vendor.toUpperCase(), "agere-tui.exe") },
    { pid: 102, name: "agere-tui.exe", path: path.join(vendor + "-other", "x.exe") },
    { pid: 103, name: "agere-tui.exe", path: null },
    { pid: process.pid, name: "agere-tui.exe", path: path.join(vendor, "agere-tui.exe") },
  ];

  assert.deepEqual(
    runningFromInstall(vendor, fake).map((p) => p.pid),
    [101],
  );
  assert.deepEqual(runningFromInstall(null, fake), []);
  assert.deepEqual(
    runningFromInstall(vendor, () => {
      throw new Error("boom");
    }),
    [],
  );
});
