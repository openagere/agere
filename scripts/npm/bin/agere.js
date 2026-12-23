#!/usr/bin/env node
// `agere` entry point of the npm package: runs the bundled agere-tui, which
// starts the bundled frozen agere-app-server. User config lives in ~/.agere
// (or $AGERE_HOME), project config in .agere/.

import { spawn, spawnSync } from "node:child_process";
import { existsSync, readFileSync } from "node:fs";
import { homedir } from "node:os";
import path from "node:path";

import { exeName, platformKey, vendorDir } from "./platform.js";

import {
  UPDATE_COMMAND,
  dismissUpdate,
  pendingUpdate,
  promptUpdate,
  refreshLatest,
  runningFromInstall,
} from "./update.mjs";

const args = process.argv.slice(2);
const { version } = JSON.parse(readFileSync(new URL("../package.json", import.meta.url), "utf8"));
if (args.length === 1 && ["--version", "-V"].includes(args[0])) {
  console.log(`agere ${version}`);
  process.exit(0);
}
if (args.length === 1 && args[0] === "--tui-version") args[0] = "--version";

function fail(message) {
  console.error(`agere: ${message}`);
  process.exit(1);
}

const key = platformKey();
if (!key) {
  fail(`unsupported platform ${process.platform} (${process.arch}).`);
}

let tui = process.env.AGERE_TUI_BIN;
let vendor = null;
let appServer = null;
if (tui) {
  if (!existsSync(tui)) {
    fail(`AGERE_TUI_BIN points to a missing binary: ${tui}`);
  }
} else {
  vendor = vendorDir(key);
  if (!vendor) {
    fail(
      `the platform package @openagere/agere-${key} is missing. ` +
        "Reinstall with `npm install -g @openagere/agere` " +
        "(optional dependencies must not be omitted).",
    );
  }
  tui = path.join(vendor, exeName("agere-tui"));
  const bundled = path.join(
    vendor,
    "agere-app-server-dir",
    exeName("agere-app-server"),
  );
  if (existsSync(bundled)) {
    appServer = bundled;
  }
}

const env = { ...process.env };
// Resume hints and `agere --resume` suggestions name the command the user ran.
env.AGERE_INVOCATION_BIN ||= "agere";
// A hand-set override wins; otherwise point the TUI at the bundled server.
if (appServer && !env.AGERE_APP_SERVER_CMD && !env.AGERE_APP_SERVER_BIN) {
  env.AGERE_APP_SERVER_BIN = appServer;
}

const interactive =
  !args.length &&
  process.stdin.isTTY &&
  process.stderr.isTTY &&
  !env.CI &&
  !env.AGERE_NO_UPDATE_CHECK &&
  !env.AGERE_TUI_BIN;
if (interactive) {
  const home = env.AGERE_HOME || path.join(homedir(), ".agere");
  const latest = pendingUpdate(home, version);
  if (latest) {
    const choice = await promptUpdate(version, latest);
    if (choice === "quit") process.exit(130);
    if (choice === "dismiss") dismissUpdate(home, latest);
    if (choice === "update") {
      if (process.platform === "win32") {
        const busy = runningFromInstall(vendor);
        if (busy.length) {
          const pids = [...new Set(busy.map((p) => p.pid))].join(", ");
          fail(
            `${busy.length} Agere process(es) from this install are still running (PIDs ${pids}). ` +
              `Windows locks their files, so npm cannot replace them. Close every other Agere session, then run \`${UPDATE_COMMAND}\`.`,
          );
        }
      }
      console.error(`Updating Agere via \`${UPDATE_COMMAND}\`...`);
      const r = spawnSync(UPDATE_COMMAND, {
        stdio: "inherit",
        shell: true,
        cwd: homedir(),
        windowsHide: true,
      });
      if (r.status === 0) {
        console.error("🎉 Update ran successfully! Please restart agere.");
        process.exit(0);
      }
      const code = r.error ? r.error.message : (r.status ?? 0) | 0;
      const hint =
        process.platform === "win32"
          ? " If npm reported EBUSY, close every other Agere session and retry."
          : "";
      fail(`update failed (exit ${code}). Run \`${UPDATE_COMMAND}\` manually.${hint}`);
    }
  }
  void refreshLatest(home, version);
}

const child = spawn(tui, args, { stdio: "inherit", env });

// The terminal delivers Ctrl+C to the whole process group; the TUI handles it,
// so this wrapper must outlive it and only report its exit.
for (const signal of ["SIGINT", "SIGQUIT", "SIGTERM", "SIGHUP"]) {
  try {
    process.on(signal, () => {
      if (signal !== "SIGINT" && signal !== "SIGQUIT") {
        child.kill(signal);
      }
    });
  } catch {
    // Signal not supported on this platform.
  }
}

child.on("error", (error) => {
  fail(`could not start ${tui}: ${error.message}`);
});

child.on("exit", (code, signal) => {
  if (signal) {
    process.kill(process.pid, signal);
    return;
  }
  process.exit(code ?? 1);
});
