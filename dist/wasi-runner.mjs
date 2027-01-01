#!/usr/bin/env node
// SPDX-License-Identifier: Apache-2.0
// Zero-dependency Node.js (`node:wasi` V8 Liftoff/TurboFan +simd128) WASI runner & single-compile batch accelerator.
// Supports both positional (`wasi-runner.mjs <file.wasm> <subcmd> ...`) and flag-driven
// (`wasi-runner.mjs --wasm <file.wasm> --dir <dir> [--reuse-module --batch-json <spec>] [--stats-stderr] -- <subcmd> ...`).

import fs from "node:fs";
import module from "node:module";
try {
  module.enableCompileCache?.();
} catch {
  // Node < 22.8 fallback.
}
import path from "node:path";
import { performance } from "node:perf_hooks";
import { WASI } from "node:wasi";

function buildPreopens(extraDirs) {
  const preopens = { ".": process.cwd() };
  if (process.platform !== "win32") {
    preopens["/"] = "/";
    preopens["/tmp"] = "/tmp";
  }
  for (const raw of extraDirs) {
    const idx = raw.indexOf("::");
    if (idx > 0) {
      const hostDir = raw.slice(0, idx);
      const guestDir = raw.slice(idx + 2);
      preopens[guestDir] = hostDir;
    } else {
      preopens[raw] = raw;
    }
  }
  return preopens;
}

function runSingleInstance(compiledModule, argvList, extraDirs) {
  const wasi = new WASI({
    version: "preview1",
    args: ["apple-cross-core", ...argvList],
    env: process.env,
    preopens: buildPreopens(extraDirs),
    returnOnExit: true,
  });
  const instance = new WebAssembly.Instance(compiledModule, {
    wasi_snapshot_preview1: wasi.wasiImport,
  });
  return wasi.start(instance) ?? 0;
}

const rawArgs = process.argv.slice(2);
if (rawArgs.length === 0) {
  console.error("Usage: wasi-runner.mjs [--wasm <module.wasm>] [--dir <dir>] [--reuse-module] [--batch-json <spec>] [--stats-stderr] [--] <args...>");
  process.exit(2);
}

let wasmPath = "";
let reuseModule = false;
let batchSpec = "";
let statsStderr = process.env.APPLE_CROSS_WASI_METRICS === "1";
const extraDirs = [];
const positional = [];

for (let i = 0; i < rawArgs.length; i += 1) {
  const tok = rawArgs[i];
  if (tok === "--") {
    positional.push(...rawArgs.slice(i + 1));
    break;
  } else if (tok === "--wasm" && i + 1 < rawArgs.length) {
    wasmPath = path.resolve(rawArgs[i + 1]);
    i += 1;
  } else if (tok.startsWith("--wasm=")) {
    wasmPath = path.resolve(tok.slice("--wasm=".length));
  } else if ((tok === "--dir" || tok === "--preopen") && i + 1 < rawArgs.length) {
    extraDirs.push(rawArgs[i + 1]);
    i += 1;
  } else if (tok.startsWith("--dir=")) {
    extraDirs.push(tok.slice("--dir=".length));
  } else if (tok === "--reuse-module") {
    reuseModule = true;
  } else if ((tok === "--batch-json" || tok === "--spec") && i + 1 < rawArgs.length) {
    batchSpec = rawArgs[i + 1];
    reuseModule = true;
    i += 1;
  } else if (tok === "--stats-stderr" || tok === "--report-timings") {
    statsStderr = true;
  } else if (!wasmPath && !tok.startsWith("-")) {
    wasmPath = path.resolve(tok);
  } else {
    positional.push(...rawArgs.slice(i));
    break;
  }
}

if (!wasmPath) {
  console.error("wasi-runner.mjs: missing <module.wasm> path");
  process.exit(2);
}

const t0 = performance.now();
const wasmBytes = fs.readFileSync(wasmPath);
const compiledModule = new WebAssembly.Module(wasmBytes);
const compileMs = performance.now() - t0;

if (reuseModule) {
  const specArg = batchSpec || positional[0] || "";
  if (!specArg) {
    console.error("wasi-runner.mjs: --reuse-module requires <commands_json_or_path>");
    process.exit(2);
  }
  const rawJson = fs.existsSync(specArg) ? fs.readFileSync(specArg, "utf8") : specArg;
  const commandList = JSON.parse(rawJson);

  const stepTimes = [];
  let exitCode = 0;
  for (const cmdArgs of commandList) {
    const ts = performance.now();
    const rc = runSingleInstance(compiledModule, cmdArgs, extraDirs);
    stepTimes.push(Number((performance.now() - ts).toFixed(3)));
    if (rc !== 0 && exitCode === 0) {
      exitCode = rc;
    }
  }
  const execTotalMs = Number(stepTimes.reduce((a, b) => a + b, 0).toFixed(3));
  const totalMs = Number((performance.now() - t0).toFixed(3));
  if (statsStderr) {
    console.error(
      JSON.stringify({
        wasi_engine: "node-v8-simd128-reuse",
        node_version: process.versions.node,
        v8_version: process.versions.v8,
        wasm_bytes: wasmBytes.length,
        compile_ms: Number(compileMs.toFixed(3)),
        compile_once_ms: Number(compileMs.toFixed(3)),
        steps_executed: commandList.length,
        step_exec_ms: stepTimes,
        exec_total_ms: execTotalMs,
        exec_sum_ms: execTotalMs,
        total_ms: totalMs,
      })
    );
  }
  process.exit(exitCode);
} else {
  const ts = performance.now();
  const rc = runSingleInstance(compiledModule, positional, extraDirs);
  const execMs = Number((performance.now() - ts).toFixed(3));
  const totalMs = Number((performance.now() - t0).toFixed(3));
  if (statsStderr) {
    console.error(
      JSON.stringify({
        wasi_engine: "node-v8-simd128-single",
        node_version: process.versions.node,
        v8_version: process.versions.v8,
        wasm_bytes: wasmBytes.length,
        compile_ms: Number(compileMs.toFixed(3)),
        exec_total_ms: execMs,
        total_ms: totalMs,
      })
    );
  }
  process.exit(rc);
}
