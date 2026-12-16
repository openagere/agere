#!/usr/bin/env node
// Post-install check: the platform package must be present and executable.

import { chmodSync, existsSync, statSync } from "node:fs";
import path from "node:path";

import { exeName, platformKey, vendorDir } from "./platform.js";

const key = platformKey();
if (!key) {
  console.error(
    `[agere] Unsupported platform ${process.platform} (${process.arch}); ` +
      "the agere command will not run here.",
  );
  process.exit(1);
}

const vendor = vendorDir(key);
if (!vendor) {
  console.error(
    `[agere] The platform package @openagere/agere-${key} was not installed. ` +
      "Reinstall without --omit=optional / --no-optional.",
  );
  process.exit(1);
}

// Some extractors drop the executable bit; restore it on the two entry points.
if (process.platform !== "win32") {
  for (const binary of [
    path.join(vendor, "agere-tui"),
    path.join(vendor, "agere-app-server-dir", "agere-app-server"),
  ]) {
    if (existsSync(binary)) {
      try {
        chmodSync(binary, statSync(binary).mode | 0o755);
      } catch {
        // A read-only install keeps the mode it shipped with.
      }
    }
  }
}

if (!existsSync(path.join(vendor, "agere-app-server-dir", exeName("agere-app-server")))) {
  console.error(`[agere] ${vendor} has no bundled agere-app-server.`);
  process.exit(1);
}
