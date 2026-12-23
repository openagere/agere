import { execFile, spawnSync } from "node:child_process";
import { readFileSync, renameSync, writeFileSync } from "node:fs";
import { homedir } from "node:os";
import path from "node:path";
import readline from "node:readline";
import { promisify } from "node:util";

export const UPDATE_COMMAND = "npm install -g @openagere/agere@latest";

const stable = /^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$/;
const refreshInterval = 20 * 60 * 60 * 1000;
const cacheFileName = "npm-update.json";

const OPTIONS = [
  { action: "update", label: `1. Update now (runs \`${UPDATE_COMMAND}\`)` },
  { action: "skip", label: "2. Skip" },
  { action: "dismiss", label: "3. Skip until next version" },
];

function readJson(file) {
  try {
    return JSON.parse(readFileSync(file, "utf8"));
  } catch {
    return null;
  }
}

function writeJsonAtomic(file, value) {
  const tmp = file + "." + process.pid;
  writeFileSync(tmp, JSON.stringify(value), { flag: "wx" });
  renameSync(tmp, file);
}

function enabled(home) {
  const startup = readJson(path.join(home, "ui_startup_config.json"));
  return (
    startup?.enableUpdateChecks === true &&
    Number.isFinite(startup.cachedAt) &&
    Math.abs(Date.now() / 1000 - startup.cachedAt) <= 7 * 86400
  );
}

function isNewer(latest, current) {
  const installed = current.split(".").map(Number);
  const candidate = latest.split(".").map(Number);
  const index = candidate.findIndex((part, i) => part !== installed[i]);
  return index >= 0 && candidate[index] > installed[index];
}

function isFresh(cached) {
  const age = Date.now() - cached?.checkedAt;
  return (
    age >= 0 &&
    age < refreshInterval &&
    typeof cached.latest === "string" &&
    stable.test(cached.latest)
  );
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

export function pendingUpdate(home, current) {
  if (!stable.test(current) || !enabled(home)) return null;
  const cached = readJson(path.join(home, cacheFileName));
  if (typeof cached?.latest !== "string" || !stable.test(cached.latest)) return null;
  if (!isNewer(cached.latest, current)) return null;
  if (cached.dismissed === cached.latest) return null;
  return cached.latest;
}

export async function refreshLatest(home, current, lookup = latestVersion) {
  if (!stable.test(current) || !enabled(home)) return;
  const file = path.join(home, cacheFileName);
  const cached = readJson(file);
  if (isFresh(cached)) return;

  try {
    const latest = await lookup();
    if (!stable.test(latest)) return;
    writeJsonAtomic(file, {
      latest,
      checkedAt: Date.now(),
      dismissed: cached?.dismissed,
    });
  } catch {
    // Offline, missing npm or read-only home. Never interrupt the session.
  }
}

export function dismissUpdate(home, version) {
  const file = path.join(home, cacheFileName);
  try {
    const cached = readJson(file);
    writeJsonAtomic(file, { ...cached, dismissed: version });
  } catch {
    // Read-only home or transient write error. Never interrupt the session.
  }
}

function listWindowsProcesses() {
  const r = spawnSync(
    "powershell.exe",
    [
      "-NoProfile",
      "-NonInteractive",
      "-Command",
      "Get-CimInstance Win32_Process -Filter \"Name='agere-tui.exe' OR Name='agere-app-server.exe'\" | Select-Object ProcessId,Name,ExecutablePath | ConvertTo-Json -Compress",
    ],
    { encoding: "utf8", windowsHide: true, timeout: 10000 },
  );
  if (r.error || r.status !== 0 || !r.stdout?.trim()) return [];
  try {
    const parsed = JSON.parse(r.stdout.trim());
    const items = Array.isArray(parsed) ? parsed : [parsed];
    return items.map((item) => ({
      pid: item.ProcessId,
      name: item.Name,
      path: item.ExecutablePath,
    }));
  } catch {
    return [];
  }
}

export function runningFromInstall(vendor, list = listWindowsProcesses) {
  if (!vendor) return [];
  try {
    const prefix = path.resolve(vendor).toLowerCase() + path.sep;
    return list().filter(
      (p) =>
        p &&
        p.pid !== process.pid &&
        typeof p.path === "string" &&
        path.resolve(p.path).toLowerCase().startsWith(prefix),
    );
  } catch {
    return [];
  }
}

export function promptUpdate(current, latest, input = process.stdin, output = process.stderr) {
  return new Promise((resolve) => {
    let selected = 0;
    let settled = false;
    const isTTY = Boolean(output.isTTY);

    const buildLines = () => [
      `✨ Update available! ${current} → ${latest}`,
      "",
      ...OPTIONS.map((opt, idx) => {
        if (idx === selected) {
          const text = `› ${opt.label}`;
          return isTTY ? `\x1b[36;1m${text}\x1b[0m` : text;
        }
        return `  ${opt.label}`;
      }),
      "",
      "Press enter to continue",
    ];

    const render = (redraw) => {
      const lines = buildLines();
      const prefix = redraw && isTTY ? `\x1b[${lines.length}A\x1b[J` : "";
      output.write(`${prefix}${lines.join("\n")}\n`);
    };

    const finish = (choice) => {
      if (settled) return;
      settled = true;
      input.removeListener("keypress", onKeypress);
      if (typeof input.setRawMode === "function") {
        input.setRawMode(false);
      }
      if (typeof input.pause === "function") {
        input.pause();
      }
      output.write("\n");
      resolve(choice);
    };

    const onKeypress = (str, key) => {
      if (key?.ctrl && key.name === "c") {
        finish("quit");
        return;
      }
      if (key?.name === "escape") {
        finish("skip");
        return;
      }
      if (key?.name === "up" || key?.name === "k" || str === "k") {
        selected = (selected + OPTIONS.length - 1) % OPTIONS.length;
        render(true);
        return;
      }
      if (key?.name === "down" || key?.name === "j" || str === "j") {
        selected = (selected + 1) % OPTIONS.length;
        render(true);
        return;
      }
      if (str === "1") {
        finish("update");
        return;
      }
      if (str === "2") {
        finish("skip");
        return;
      }
      if (str === "3") {
        finish("dismiss");
        return;
      }
      if (key?.name === "return" || key?.name === "enter" || str === "\r" || str === "\n") {
        finish(OPTIONS[selected].action);
      }
    };

    readline.emitKeypressEvents(input);
    if (typeof input.setRawMode === "function") {
      input.setRawMode(true);
    }
    if (typeof input.resume === "function") {
      input.resume();
    }
    input.on("keypress", onKeypress);
    render(false);
  });
}
