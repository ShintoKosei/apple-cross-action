import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

const SECRET_EXTENSIONS = new Set([
  ".p12",
  ".p8",
  ".mobileprovision",
  ".provisionprofile",
  ".pass",
  ".key",
  ".pem",
  ".cer",
  ".pfx",
  ".jks",
  ".keystore",
]);

const CHUNK_SIZE = 65536;

/**
 * Parse a JSON array or newline/comma-delimited list of paths.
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
  const items = [];
  for (const line of trimmed.split(/\r?\n/)) {
    const clean = line.trim();
    if (clean) {
      items.push(clean);
    }
  }
  return items;
}

function normalizeForCompare(p) {
  const resolved = path.resolve(p);
  return process.platform === "win32" ? resolved.toLowerCase() : resolved;
}

function isSameOrAncestor(candidate, protectedTarget) {
  const c = normalizeForCompare(candidate);
  const t = normalizeForCompare(protectedTarget);
  if (c === t) {
    return true;
  }
  const sep = path.sep;
  const cWithSep = c.endsWith(sep) ? c : c + sep;
  return t.startsWith(cWithSep);
}

/**
 * Strictly guard against deleting filesystem roots, OS system directories,
 * user home, workspace, RUNNER_TEMP, tool cache, or any ancestor of them.
 */
function isSafeToScrub(targetPath, env = process.env) {
  if (!targetPath || !String(targetPath).trim()) {
    return false;
  }
  const resolved = path.resolve(String(targetPath).trim());
  const parsedRoot = path.parse(resolved).root;
  if (normalizeForCompare(resolved) === normalizeForCompare(parsedRoot)) {
    return false;
  }

  const protectedAnchors = [
    os.tmpdir(),
    os.homedir(),
    env.HOME,
    env.USERPROFILE,
    env.RUNNER_TEMP,
    env.GITHUB_WORKSPACE,
    env.RUNNER_TOOL_CACHE,
    env.HARMONYBREW_PREFIX,
    env.APPLE_CROSS_HARMONYBREW_ROOT,
    env.SystemRoot,
    env.WINDIR,
    env.ProgramFiles,
    env["ProgramFiles(x86)"],
  ].filter((entry) => entry && String(entry).trim());

  for (const anchor of protectedAnchors) {
    if (isSameOrAncestor(resolved, anchor)) {
      return false;
    }
  }

  if (process.platform !== "win32") {
    const posixSystemDirs = [
      "/bin",
      "/boot",
      "/dev",
      "/etc",
      "/home",
      "/lib",
      "/lib64",
      "/opt",
      "/proc",
      "/root",
      "/run",
      "/sbin",
      "/sys",
      "/tmp",
      "/usr",
      "/var",
      "/Users",
      "/System",
      "/Library",
      "/Applications",
      "/storage",
      "/storage/Users",
      "/storage/Users/currentUser",
      "/storage/Users/currentUser/.harmonybrew",
      "/system",
      "/data",
      "/vendor",
    ];
    const normResolved = normalizeForCompare(resolved);
    if (posixSystemDirs.includes(normResolved)) {
      return false;
    }
    if (process.platform === "openharmony") {
      if (isSameOrAncestor(resolved, "/storage/Users/currentUser/.harmonybrew")) {
        return false;
      }
    }
  }

  return true;
}

function hasSecretExtension(filePath) {
  const ext = path.extname(filePath).toLowerCase();
  return SECRET_EXTENSIONS.has(ext);
}

/**
 * Overwrite a regular file with cryptographic random bytes + zero pass + fsyncSync,
 * then truncate and unlink. Never follows symlinks.
 */
function shredFile(filePath, randomPasses = 1) {
  let stats;
  try {
    stats = fs.lstatSync(filePath);
  } catch (err) {
    if (err && err.code === "ENOENT") {
      return false;
    }
    throw err;
  }

  if (stats.isSymbolicLink()) {
    fs.unlinkSync(filePath);
    return true;
  }
  if (!stats.isFile()) {
    return false;
  }

  try {
    fs.chmodSync(filePath, 0o600);
  } catch {
    // Best-effort permission relaxation on read-only secret files.
  }

  const size = stats.size;
  let fd;
  try {
    fd = fs.openSync(filePath, "r+");
    if (size > 0) {
      const passes = Math.max(1, randomPasses);
      for (let pass = 0; pass < passes; pass += 1) {
        let offset = 0;
        while (offset < size) {
          const len = Math.min(CHUNK_SIZE, size - offset);
          const randBuf = crypto.randomBytes(len);
          fs.writeSync(fd, randBuf, 0, len, offset);
          offset += len;
        }
        fs.fsyncSync(fd);
      }

      const zeroChunk = Buffer.alloc(Math.min(CHUNK_SIZE, size), 0);
      let offset = 0;
      while (offset < size) {
        const len = Math.min(zeroChunk.length, size - offset);
        fs.writeSync(fd, zeroChunk, 0, len, offset);
        offset += len;
      }
      fs.fsyncSync(fd);
    }
    fs.ftruncateSync(fd, 0);
    fs.fsyncSync(fd);
  } finally {
    if (typeof fd === "number") {
      try {
        fs.closeSync(fd);
      } catch {
        // Ignore close error prior to unlink.
      }
    }
  }

  fs.unlinkSync(filePath);
  return true;
}

/**
 * Walk a directory tree (without following symlinks) and shred matching secret files
 * before recursive deletion.
 */
function shredDirectorySecrets(dirPath, forceShredAllFiles, randomPasses) {
  let entries;
  try {
    entries = fs.readdirSync(dirPath, { withFileTypes: true });
  } catch {
    return;
  }
  for (const entry of entries) {
    const child = path.join(dirPath, entry.name);
    try {
      const st = fs.lstatSync(child);
      if (st.isSymbolicLink()) {
        fs.unlinkSync(child);
      } else if (st.isDirectory()) {
        shredDirectorySecrets(child, forceShredAllFiles, randomPasses);
      } else if (st.isFile() && (forceShredAllFiles || hasSecretExtension(child))) {
        shredFile(child, randomPasses);
      }
    } catch (err) {
      if (!err || err.code !== "ENOENT") {
        console.warn(
          `[apple-cross-cleanup] Non-fatal error shredding ${child}: ${
            err && err.message ? err.message : String(err)
          }`
        );
      }
    }
  }
}

function collectManifestPaths(env = process.env) {
  const candidates = new Set();
  for (const raw of [env.STATE_SCRUB_MANIFEST_PATH, env.MACOS_CROSS_SCRUB_MANIFEST]) {
    if (raw && raw.trim()) {
      candidates.add(path.resolve(raw.trim()));
    }
  }
  const tempBase =
    env.RUNNER_TEMP && env.RUNNER_TEMP.trim() ? env.RUNNER_TEMP.trim() : os.tmpdir();
  candidates.add(path.join(path.resolve(tempBase), ".macos-cross-scrub-paths"));
  return Array.from(candidates);
}

function cleanupAll(env = process.env) {
  const rawPasses = Number.parseInt(env.STATE_CLEANUP_SHRED_PASSES || "1", 10);
  const randomPasses =
    Number.isFinite(rawPasses) && rawPasses >= 1 ? Math.min(rawPasses, 7) : 1;

  const explicitSecrets = new Set(
    parsePathList(env.STATE_CLEANUP_SECRET_PATHS).map((p) => normalizeForCompare(p))
  );
  const allTargets = new Set();

  for (const source of [
    env.STATE_CLEANUP_SECRET_PATHS,
    env.STATE_CLEANUP_TRANSIENT_DIRS,
    env.STATE_SCRUB_PATHS,
    env.MACOS_CROSS_SCRUB_PATHS,
  ]) {
    for (const item of parsePathList(source)) {
      allTargets.add(path.resolve(item));
    }
  }

  const manifestPaths = collectManifestPaths(env);
  for (const manifestPath of manifestPaths) {
    try {
      if (fs.existsSync(manifestPath)) {
        const content = fs.readFileSync(manifestPath, "utf8");
        for (const item of parsePathList(content)) {
          allTargets.add(path.resolve(item));
        }
      }
    } catch {
      // Ignore unreadable or already-removed manifest files.
    }
  }

  let shreddedCount = 0;
  let removedDirs = 0;

  for (const target of allTargets) {
    if (!isSafeToScrub(target, env)) {
      console.warn(`[apple-cross-cleanup] Skipping protected path: ${target}`);
      continue;
    }

    let st;
    try {
      st = fs.lstatSync(target);
    } catch (err) {
      if (err && err.code === "ENOENT") {
        continue;
      }
      console.warn(
        `[apple-cross-cleanup] Non-fatal stat error on ${target}: ${err.message}`
      );
      continue;
    }

    const isExplicitSecret = explicitSecrets.has(normalizeForCompare(target));
    try {
      if (st.isSymbolicLink()) {
        fs.unlinkSync(target);
      } else if (st.isFile()) {
        if (isExplicitSecret || hasSecretExtension(target)) {
          if (shredFile(target, randomPasses)) {
            shreddedCount += 1;
          }
        } else {
          fs.rmSync(target, { force: true });
        }
      } else if (st.isDirectory()) {
        shredDirectorySecrets(target, isExplicitSecret, randomPasses);
        fs.rmSync(target, { recursive: true, force: true });
        removedDirs += 1;
      }
    } catch (err) {
      if (!err || err.code !== "ENOENT") {
        console.warn(
          `[apple-cross-cleanup] Non-fatal error cleaning ${target}: ${
            err && err.message ? err.message : String(err)
          }`
        );
      }
    }
  }

  for (const manifestPath of manifestPaths) {
    if (!isSafeToScrub(manifestPath, env)) {
      continue;
    }
    try {
      fs.rmSync(manifestPath, { force: true });
    } catch {
      // Non-fatal manifest removal error.
    }
  }

  console.log(
    `[apple-cross-cleanup] Completed post cleanup: shredded ${shreddedCount} secret file(s), removed ${removedDirs} transient dir(s).`
  );
}

try {
  cleanupAll(process.env);
} catch (err) {
  console.warn(
    `[apple-cross-cleanup] Unconditional cleanup encountered a non-fatal error: ${
      err && err.message ? err.message : String(err)
    }`
  );
}

process.exit(0);
