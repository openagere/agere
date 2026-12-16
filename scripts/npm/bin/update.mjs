import { execFile } from "node:child_process";
import { readFileSync, renameSync, writeFileSync } from "node:fs";
import { homedir } from "node:os";
import path from "node:path";
import { promisify } from "node:util";

const stable = /^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$/;
const refreshInterval = 20 * 60 * 60 * 1000;

function readJson(file) {
  try {
    return JSON.parse(readFileSync(file, "utf8"));
  } catch {
    return null;
  }
}

async function latestVersion() {
  // Run outside the project so its .npmrc cannot redirect the lookup.
  const { stdout } = await promisify(execFile)(
    "npm",
    ["view", "@openagere/agere@latest", "version", "--fetch-retries=0", "--fetch-timeout=3000"],
    { cwd: homedir(), shell: process.platform === "win32", windowsHide: true, timeout: 5000 },
  );
  return stdout.trim();
}

export async function checkUpdate(home, current, lookup = latestVersion, notify = console.error) {
  if (!stable.test(current)) return;
  const startup = readJson(path.join(home, "ui_startup_config.json"));
  if (startup?.enableUpdateChecks !== true ||
      !Number.isFinite(startup.cachedAt) ||
      Math.abs(Date.now() / 1000 - startup.cachedAt) > 7 * 86400) return;

  const file = path.join(home, "npm-update.json");
  const cached = readJson(file);
  const age = Date.now() - cached?.checkedAt;
  if (age >= 0 && age < refreshInterval && typeof cached.latest === "string" &&
      stable.test(cached.latest)) {
    const installed = current.split(".").map(Number);
    const latest = cached.latest.split(".").map(Number);
    const index = latest.findIndex((part, i) => part !== installed[i]);
    if (index >= 0 && latest[index] > installed[index]) {
      notify(`Agere ${current} → ${cached.latest}  ·  npm install -g @openagere/agere@latest`);
    }
    return;
  }

  try {
    const latest = await lookup();
    if (!stable.test(latest)) return;
    const tmp = file + "." + process.pid;
    writeFileSync(tmp, JSON.stringify({ latest, checkedAt: Date.now() }), { flag: "wx" });
    renameSync(tmp, file);
  } catch {
    // Offline, missing npm or read-only home. Never interrupt the session.
  }
}
