// Locate the platform package that carries agere-tui and the frozen app server.
//
// Each platform package is published as `@openagere/agere@<version>-<platform>`
// and installed under the alias `@openagere/agere-<platform>` (see the main
// package.json), with this layout:
//
//   vendor/agere-tui(.exe)
//   vendor/agere-app-server-dir/agere-app-server(.exe)  (+ _internal/)

import { existsSync } from "node:fs";
import { createRequire } from "node:module";
import path from "node:path";
import { fileURLToPath } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
const require = createRequire(import.meta.url);

const SUPPORTED = new Set([
  "linux-x64",
  "linux-arm64",
  "darwin-x64",
  "darwin-arm64",
  "win32-x64",
  "win32-arm64",
]);

export function platformKey() {
  const platform = process.platform === "android" ? "linux" : process.platform;
  const key = `${platform}-${process.arch}`;
  return SUPPORTED.has(key) ? key : null;
}

export function exeName(name) {
  return process.platform === "win32" ? `${name}.exe` : name;
}

/** The `vendor/` directory of the installed platform package, or null. */
export function vendorDir(key = platformKey()) {
  if (!key) {
    return null;
  }
  const candidates = [];
  try {
    candidates.push(
      path.dirname(require.resolve(`@openagere/agere-${key}/package.json`)),
    );
  } catch {
    // Not resolvable from here; fall back to the known install layouts.
  }
  const root = path.resolve(here, "..");
  candidates.push(
    // A local checkout or a platform package installed into this one.
    root,
    // npm, pnpm and yarn: node_modules/@openagere/agere/node_modules/@openagere/agere-<key>
    path.join(root, "node_modules", "@openagere", `agere-${key}`),
    // Hoisted: node_modules/@openagere/agere-<key> next to node_modules/@openagere/agere
    path.join(root, "..", `agere-${key}`),
  );
  for (const candidate of candidates) {
    const vendor = path.join(candidate, "vendor");
    if (existsSync(path.join(vendor, exeName("agere-tui")))) {
      return vendor;
    }
  }
  return null;
}
