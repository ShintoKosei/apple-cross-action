import fs from "node:fs";
import os from "node:os";
import path from "node:path";

/**
 * Parse a serialized path list from STATE_SCRUB_PATHS (JSON array or newline-delimited).
 */
function parsePathList(raw) {
  if (!raw || !raw.trim()) {
    return [];
  }
  const trimmed = raw.trim();
  if (trimmed.startsWith("[")) {
    try {
      const parsed = JSON.parse(trimmed);
      if (Array.isArray(parsed)) {
        return parsed.map((item) => String(item).trim()).filter(Boolean);
      }
    } catch {
      // Fall through to line-based parsing.
    }
  }
  return trimmed
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter(Boolean);
}

/**
 * Guard against accidentally deleting filesystem roots or runner root directories.
 */
function isSafeToScrub(resolvedPath, env) {
  if (!resolvedPath) {
    return false;
  }
  const normalized = path.resolve(resolvedPath);
  const root = path.parse(normalized).root;
  if (normalized === root) {
    return false;
  }

  const protectedDirs = [
    os.tmpdir(),
    os.homedir(),
    env.HOME,
    env.USERPROFILE,
    env.RUNNER_TEMP,
    env.GITHUB_WORKSPACE,
    env.RUNNER_TOOL_CACHE,
    env.HARMONYBREW_PREFIX,
    env.APPLE_CROSS_HARMONYBREW_ROOT,
  ]
    .filter((entry) => entry && String(entry).trim())
    .map((entry) => path.resolve(String(entry).trim()));

  if (process.platform !== "win32") {
    for (const harmonyDir of [
      "/storage",
      "/storage/Users",
      "/storage/Users/currentUser",
      "/storage/Users/currentUser/.harmonybrew",
      "/system",
      "/data",
    ]) {
      protectedDirs.push(path.resolve(harmonyDir));
    }
  }

  return !protectedDirs.includes(normalized);
}

function collectManifestPaths(env) {
  const candidates = new Set();
  if (env.STATE_SCRUB_MANIFEST_PATH && env.STATE_SCRUB_MANIFEST_PATH.trim()) {
    candidates.add(path.resolve(env.STATE_SCRUB_MANIFEST_PATH.trim()));
  }
  if (env.MACOS_CROSS_SCRUB_MANIFEST && env.MACOS_CROSS_SCRUB_MANIFEST.trim()) {
    candidates.add(path.resolve(env.MACOS_CROSS_SCRUB_MANIFEST.trim()));
  }
  const tempBase =
    env.RUNNER_TEMP && env.RUNNER_TEMP.trim() ? env.RUNNER_TEMP.trim() : os.tmpdir();
  candidates.add(path.join(path.resolve(tempBase), ".macos-cross-scrub-paths"));
  return Array.from(candidates);
}

function scrubAll(env = process.env) {
  const targets = new Set();

  for (const item of parsePathList(env.STATE_SCRUB_PATHS)) {
    targets.add(path.resolve(item));
  }
  for (const item of parsePathList(env.MACOS_CROSS_SCRUB_PATHS)) {
    targets.add(path.resolve(item));
  }

  const manifestPaths = collectManifestPaths(env);
  for (const manifestPath of manifestPaths) {
    try {
      if (fs.existsSync(manifestPath)) {
        const content = fs.readFileSync(manifestPath, "utf8");
        for (const item of parsePathList(content)) {
          targets.add(path.resolve(item));
        }
      }
    } catch {
      // Ignore unreadable or already-removed manifest files.
    }
  }

  for (const target of targets) {
    if (!isSafeToScrub(target, env)) {
      console.warn(`[macos-cross-action] Skipping protected path during scrub: ${target}`);
      continue;
    }
    try {
      fs.rmSync(target, { recursive: true, force: true });
    } catch (err) {
      if (err && err.code !== "ENOENT") {
        console.warn(
          `[macos-cross-action] Non-fatal error scrubbing ${target}: ${err.message}`
        );
      }
    }
  }

  for (const manifestPath of manifestPaths) {
    try {
      fs.rmSync(manifestPath, { force: true });
    } catch {
      // Ignore cleanup errors for manifest file.
    }
  }
}

try {
  scrubAll(process.env);
} catch (err) {
  console.warn(
    `[macos-cross-action] Post scrub encountered a non-fatal error: ${
      err && err.message ? err.message : String(err)
    }`
  );
}

process.exit(0);
