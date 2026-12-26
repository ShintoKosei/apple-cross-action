import { spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);

export const REPO_ROOT = path.resolve(__dirname, "..");

/**
 * Resolve the fallback manifest path for tracking temporary directories and
 * credential files that must be wiped unconditionally by dist/post.mjs.
 */
export function getScrubManifestPath(env = process.env) {
  if (env.MACOS_CROSS_SCRUB_MANIFEST && env.MACOS_CROSS_SCRUB_MANIFEST.trim()) {
    return path.resolve(env.MACOS_CROSS_SCRUB_MANIFEST.trim());
  }
  const baseDir =
    env.RUNNER_TEMP && env.RUNNER_TEMP.trim() ? env.RUNNER_TEMP.trim() : os.tmpdir();
  return path.join(baseDir, ".macos-cross-scrub-paths");
}

/**
 * Read all registered scrub paths from the fallback manifest file.
 */
export function readScrubManifest(manifestPath) {
  try {
    if (!fs.existsSync(manifestPath)) {
      return [];
    }
    const raw = fs.readFileSync(manifestPath, "utf8");
    return raw
      .split(/\r?\n/)
      .map((line) => line.trim())
      .filter(Boolean);
  } catch {
    return [];
  }
}

/**
 * Register a path for unconditional cleanup in both $GITHUB_STATE (SCRUB_PATHS)
 * and the fallback manifest file ($RUNNER_TEMP/.macos-cross-scrub-paths).
 */
export function registerScrubPath(targetPath, env = process.env) {
  if (!targetPath || !String(targetPath).trim()) {
    return;
  }
  const absTarget = path.resolve(String(targetPath).trim());
  const manifestPath = getScrubManifestPath(env);
  const existing = readScrubManifest(manifestPath);
  if (!existing.includes(absTarget)) {
    existing.push(absTarget);
  }

  try {
    fs.mkdirSync(path.dirname(manifestPath), { recursive: true });
    fs.writeFileSync(manifestPath, `${existing.join("\n")}\n`, "utf8");
  } catch {
    // Continue and still attempt GITHUB_STATE registration.
  }

  const stateFile = env.GITHUB_STATE;
  if (stateFile && stateFile.trim()) {
    const delimiter = `__MACOS_CROSS_SCRUB_${process.pid}_${Date.now()}__`;
    const payload =
      `SCRUB_MANIFEST_PATH=${manifestPath}\n` +
      `SCRUB_PATHS<<${delimiter}\n${existing.join("\n")}\n${delimiter}\n`;
    try {
      fs.appendFileSync(stateFile, payload, "utf8");
    } catch {
      // Fallback manifest already captured the path.
    }
  }
}

/**
 * Locate a working Python 3 interpreter, preferring python3 and falling back
 * to python (e.g. on Windows runners where python3 may be unavailable or a stub).
 */
export function findPythonExecutable(env = process.env) {
  const candidates = [];
  if (env.MACOS_CROSS_PYTHON && env.MACOS_CROSS_PYTHON.trim()) {
    candidates.push(env.MACOS_CROSS_PYTHON.trim());
  }
  candidates.push("python3", "python");

  for (const candidate of candidates) {
    try {
      const probe = spawnSync(candidate, ["--version"], {
        env,
        encoding: "utf8",
        stdio: "pipe",
        windowsHide: true,
      });
      if (probe.status === 0) {
        const versionOutput = `${probe.stdout || ""} ${probe.stderr || ""}`;
        if (/Python\s+3\./i.test(versionOutput)) {
          return candidate;
        }
      }
    } catch {
      // Try next candidate.
    }
  }
  return process.platform === "win32" ? "python" : "python3";
}

/**
 * Execute `python -m src.cli <mode>` with PYTHONPATH pointing at REPO_ROOT.
 */
export function runMode(mode, extraArgs = []) {
  const env = { ...process.env };
  const manifestPath = getScrubManifestPath(env);
  env.MACOS_CROSS_REPO_ROOT = REPO_ROOT;
  env.MACOS_CROSS_SCRUB_MANIFEST = manifestPath;

  const existingPythonPath = env.PYTHONPATH || "";
  env.PYTHONPATH = existingPythonPath
    ? `${REPO_ROOT}${path.delimiter}${existingPythonPath}`
    : REPO_ROOT;

  if (env.GITHUB_STATE && env.GITHUB_STATE.trim()) {
    try {
      fs.appendFileSync(
        env.GITHUB_STATE,
        `SCRUB_MANIFEST_PATH=${manifestPath}\n`,
        "utf8"
      );
    } catch {
      // Non-fatal; post.mjs also probes the default manifest path.
    }
  }

  const pythonExe = findPythonExecutable(env);
  const result = spawnSync(pythonExe, ["-m", "src.cli", mode, ...extraArgs], {
    cwd: process.cwd(),
    env,
    stdio: "inherit",
    windowsHide: true,
  });

  if (result.error) {
    console.error(
      `[macos-cross-action] Failed to invoke ${pythonExe}: ${result.error.message}`
    );
    process.exit(1);
  }

  process.exit(typeof result.status === "number" ? result.status : 1);
}
