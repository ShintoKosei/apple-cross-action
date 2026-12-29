import fs from "node:fs";
import os from "node:os";
import path from "node:path";

/**
 * Read a GitHub Actions input supporting both hyphenated and underscored env names.
 */
function readInput(name, env = process.env) {
  const upper = name.trim().toUpperCase();
  const candidates = [
    `INPUT_${upper}`,
    `INPUT_${upper.replace(/_/g, "-")}`,
    `INPUT_${upper.replace(/-/g, "_")}`,
  ];
  for (const key of candidates) {
    const val = env[key];
    if (typeof val === "string" && val.trim() !== "") {
      return val.trim();
    }
  }
  return "";
}

/**
 * Parse a JSON array, newline-delimited, or comma-delimited list of filesystem paths.
 */
function parsePathEntries(raw) {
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
      // Fall through to delimiter parsing.
    }
  }
  const results = [];
  for (const line of trimmed.split(/\r?\n/)) {
    for (const part of line.split(",")) {
      const token = part.trim();
      if (token) {
        results.push(token);
      }
    }
  }
  return results;
}

function resolveManifestPath(env = process.env) {
  const explicit =
    readInput("scrub-manifest-path", env) ||
    (env.MACOS_CROSS_SCRUB_MANIFEST && env.MACOS_CROSS_SCRUB_MANIFEST.trim());
  if (explicit) {
    return path.resolve(explicit);
  }
  const baseDir =
    env.RUNNER_TEMP && env.RUNNER_TEMP.trim() ? env.RUNNER_TEMP.trim() : os.tmpdir();
  return path.join(path.resolve(baseDir), ".macos-cross-scrub-paths");
}

function readExistingLines(filePath) {
  try {
    if (!fs.existsSync(filePath)) {
      return [];
    }
    return fs
      .readFileSync(filePath, "utf8")
      .split(/\r?\n/)
      .map((line) => line.trim())
      .filter(Boolean);
  } catch {
    return [];
  }
}

function appendGithubKv(filePath, key, value) {
  if (!filePath || !filePath.trim()) {
    return;
  }
  const strVal = String(value);
  let payload;
  if (strVal.includes("\n") || strVal.includes("\r")) {
    const delim = `__APPLE_CROSS_CLEANUP_${process.pid}_${Date.now()}_${Math.floor(Math.random() * 1e6)}__`;
    payload = `${key}<<${delim}\n${strVal}\n${delim}\n`;
  } else {
    payload = `${key}=${strVal}\n`;
  }
  try {
    fs.appendFileSync(filePath, payload, "utf8");
  } catch (err) {
    console.warn(
      `[apple-cross-cleanup] Non-fatal error writing ${key} to ${filePath}: ${err.message}`
    );
  }
}

function main(env = process.env) {
  const manifestPath = resolveManifestPath(env);
  const secretPaths = parsePathEntries(readInput("secret-paths", env)).map((p) =>
    path.resolve(p)
  );
  const transientDirs = parsePathEntries(readInput("transient-dirs", env)).map((p) =>
    path.resolve(p)
  );
  const rawPasses = Number.parseInt(readInput("shred-passes", env) || "1", 10);
  const shredPasses = Number.isFinite(rawPasses) && rawPasses >= 1 ? Math.min(rawPasses, 7) : 1;

  const combined = new Set(readExistingLines(manifestPath));
  for (const p of secretPaths) {
    combined.add(p);
  }
  for (const p of transientDirs) {
    combined.add(p);
  }

  const allPaths = Array.from(combined);
  try {
    fs.mkdirSync(path.dirname(manifestPath), { recursive: true });
    if (allPaths.length > 0) {
      fs.writeFileSync(manifestPath, `${allPaths.join("\n")}\n`, "utf8");
    } else if (!fs.existsSync(manifestPath)) {
      fs.writeFileSync(manifestPath, "", "utf8");
    }
  } catch (err) {
    console.warn(
      `[apple-cross-cleanup] Non-fatal error updating scrub manifest ${manifestPath}: ${err.message}`
    );
  }

  const stateFile = env.GITHUB_STATE || "";
  if (stateFile.trim()) {
    appendGithubKv(stateFile, "SCRUB_MANIFEST_PATH", manifestPath);
    appendGithubKv(stateFile, "CLEANUP_SHRED_PASSES", String(shredPasses));
    if (allPaths.length > 0) {
      appendGithubKv(stateFile, "SCRUB_PATHS", allPaths.join("\n"));
    }
    if (secretPaths.length > 0) {
      appendGithubKv(stateFile, "CLEANUP_SECRET_PATHS", JSON.stringify(secretPaths));
    }
    if (transientDirs.length > 0) {
      appendGithubKv(stateFile, "CLEANUP_TRANSIENT_DIRS", JSON.stringify(transientDirs));
    }
  }

  const outputFile = env.GITHUB_OUTPUT || "";
  if (outputFile.trim()) {
    appendGithubKv(outputFile, "manifest-path", manifestPath);
    appendGithubKv(outputFile, "registered-secret-count", String(secretPaths.length));
    appendGithubKv(outputFile, "registered-transient-count", String(transientDirs.length));
  }

  console.log(
    `[apple-cross-cleanup] Registered ${secretPaths.length} secret path(s) and ` +
      `${transientDirs.length} transient dir(s) in ${manifestPath}.`
  );
}

try {
  main(process.env);
} catch (err) {
  console.error(
    `[apple-cross-cleanup] Initialization error: ${err && err.message ? err.message : String(err)}`
  );
  process.exit(1);
}
