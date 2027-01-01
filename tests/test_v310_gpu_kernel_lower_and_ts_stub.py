# SPDX-License-Identifier: Apache-2.0
"""End-to-end regression suite for `v3.1.0`:
1. Two-Tier GPU CFG Lowering (`NativeStructuredFastPath` vs `StateMachineCallStackFallback`) + Static Uniform-Barrier Verifier.
2. Zero-`unsafe` `#![no_std]` Rust `#[gpu_kernel]` Dual Addressing (`storage-buffer` & `psb64`) + `--emit-gpu-prelude`.
3. Non-Invasive Comment-Directive TypeScript GPU Kernel Compiler (`//@apple-cross kernel`) + Zero-GC static rejection.
4. Zero-Clang Linkerless `Universal2` Mach-O Stub + `ACJSIMG1` TS/JS Packager (`polyglot-build --lang ts-stub`).
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


def _find_core_bin() -> Path:
    env_bin = os.environ.get("APPLE_CROSS_CORE_BIN")
    if env_bin and Path(env_bin).is_file():
        return Path(env_bin)
    for cand in (
        Path("/tmp/v310_verified_target/release/apple-cross-core"),
        Path("/tmp/v300_verified_target/release/apple-cross-core"),
        REPO_ROOT / "crates/apple-cross-core/target/release/apple-cross-core",
        REPO_ROOT / "crates/apple-cross-core/target/release/apple-cross-core.exe",
    ):
        if cand.is_file():
            return cand
    pytest.skip("Compiled apple-cross-core binary not found")


def _run_core(args: list[str], expect_ok: bool = True) -> dict:
    core = _find_core_bin()
    res = subprocess.run([str(core), *args], capture_output=True, text=True)
    if expect_ok:
        assert res.returncode == 0, f"rc={res.returncode} stdout={res.stdout} stderr={res.stderr}"
    else:
        assert res.returncode != 0, f"Expected failure, got rc=0 stdout={res.stdout}"
    lines = [ln.strip() for ln in res.stdout.splitlines() if ln.strip().startswith("{")]
    assert lines, f"Expected JSON output, got stdout={res.stdout!r} stderr={res.stderr!r}"
    return json.loads(lines[-1])


def test_v310_rust_gpu_kernel_fast_path_and_psb64_dual_addressing(tmp_path: Path) -> None:
    prelude_dir = tmp_path / "apple-cross-gpu"
    pre_rep = _run_core(["rust-gpu-cc", "--emit-gpu-prelude", str(prelude_dir)])
    assert pre_rep["ok"] is True
    assert (prelude_dir / "Cargo.toml").is_file()
    lib_rs = (prelude_dir / "src/lib.rs").read_text(encoding="utf-8")
    assert "#![no_std]" in lib_rs and "#![forbid(unsafe_code)]" in lib_rs

    kern_rs = tmp_path / "reduce_sum.rs"
    kern_rs.write_text(
        """#![no_std]
#[gpu_shared]
static SDATA: Shared<i32, 64> = Shared::new();

#[gpu_kernel(workgroup = [64, 1, 1])]
pub fn reduce_sum(inp: Buffer<i32>, mut out: BufferMut<i32>) {
    let gid = gpu::global_id().x as usize;
    let lid = gpu::local_id().x as usize;
    let wid = gpu::workgroup_id().x as usize;
    SDATA.store(lid, inp.get(gid).unwrap_or(0));
    sync::workgroup();
    let mut stride: usize = 32;
    while stride > 0 {
        if lid < stride {
            let s = SDATA.load(lid) + SDATA.load(lid + stride);
            SDATA.store(lid, s);
        }
        sync::workgroup();
        stride >>= 1;
    }
    if lid == 0 {
        out.set(wid, SDATA.load(0));
    }
}
""",
        encoding="utf-8",
    )

    out_spv = tmp_path / "reduce_psb64.spv"
    rep_spv = _run_core(
        [
            "rust-gpu-cc",
            "--input",
            str(kern_rs),
            "--output",
            str(out_spv),
            "--target",
            "gpu",
            "--gpu-addressing",
            "psb64",
        ]
    )
    assert rep_spv["ok"] is True
    spv_bytes = out_spv.read_bytes()
    assert spv_bytes[:4] == b"\x03\x02\x23\x07"
    # SPIR-V 1.5 version word (`0x00010500` LE) for PhysicalStorageBuffer64
    assert int.from_bytes(spv_bytes[4:8], "little") == 0x00010500
    low = rep_spv["gpu_kernel_lowering"]
    assert low["addressing_mode"] == "psb64"
    assert low["lowering_tiers"]["reduce_sum"] == "native-structured-fast-path"
    assert low["uniform_barriers_verified"] is True
    assert low["zero_unsafe_verified"] is True

    out_ml = tmp_path / "reduce_sb.metallib"
    rep_ml = _run_core(
        [
            "rust-gpu-cc",
            "--input",
            str(kern_rs),
            "--output",
            str(out_ml),
            "--target",
            "gpu",
            "--gpu-addressing",
            "storage-buffer",
        ]
    )
    assert rep_ml["ok"] is True
    assert out_ml.read_bytes()[:4] == b"MTLB"


def test_v310_tier2_fallback_and_divergent_barrier_static_rejection(tmp_path: Path) -> None:
    rec_rs = tmp_path / "rec_kernel.rs"
    rec_rs.write_text(
        """#![no_std]
pub fn fib_dev(n: i32) -> i32 {
    if n <= 1 {
        return n;
    }
    return fib_dev(n - 1) + fib_dev(n - 2);
}

#[gpu_kernel(workgroup = [32, 1, 1])]
pub fn run_fib(mut out: BufferMut<i32>) {
    let gid = gpu::global_id().x as usize;
    let v = fib_dev(6);
    out.set(gid, v);
}
""",
        encoding="utf-8",
    )
    out_msl = tmp_path / "rec.metal"
    rep = _run_core(["rust-gpu-cc", "--input", str(rec_rs), "--output", str(out_msl), "--target", "gpu"])
    assert rep["ok"] is True
    assert rep["gpu_kernel_lowering"]["lowering_tiers"]["run_fib"] == "state-machine-callstack-fallback"
    assert "_call_stack[" in out_msl.read_text(encoding="utf-8")

    bad_rs = tmp_path / "divergent_barrier.rs"
    bad_rs.write_text(
        """#![no_std]
#[gpu_kernel(workgroup = [64, 1, 1])]
pub fn deadlock(mut out: BufferMut<i32>) {
    let lid = gpu::local_id().x;
    if lid < 8 {
        sync::workgroup();
        out.set(0, 1);
    }
}
""",
        encoding="utf-8",
    )
    err_rep = _run_core(
        ["rust-gpu-cc", "--input", str(bad_rs), "--output", str(tmp_path / "bad.spv"), "--target", "gpu"],
        expect_ok=False,
    )
    assert err_rep["ok"] is False
    assert "Uniformity violation" in err_rep["error"]


def test_v310_typescript_comment_directive_gpu_kernel_and_gc_rejection(tmp_path: Path) -> None:
    ts_kern = tmp_path / "saxpy.ts"
    ts_kern.write_text(
        """//@apple-cross shared
const TILE = gpu.shared<f32>(64);

//@apple-cross kernel [workgroup(64, 1, 1)]
export function saxpy_tile(a: Buffer<f32>, b: Buffer<f32>, out: BufferMut<f32>, alpha: f32): void {
    const gid = gpu.globalId().x;
    const lid = gpu.localId().x;
    const wid = gpu.workgroupId().x;
    TILE.store(lid, alpha * a.get(gid) + b.get(gid));
    sync.workgroup();
    if (lid == 0) {
        out.set(wid, TILE.load(0));
    }
}
""",
        encoding="utf-8",
    )
    out_ml = tmp_path / "saxpy.metallib"
    rep = _run_core(
        [
            "shader-compile",
            "--chain",
            "ts-to-metallib",
            "--input",
            str(ts_kern),
            "--output",
            str(out_ml),
            "--gpu-addressing",
            "psb64",
            "--builtin-only",
        ]
    )
    assert rep["ok"] is True
    assert out_ml.read_bytes()[:4] == b"MTLB"

    bad_ts = tmp_path / "bad_gc.ts"
    bad_ts.write_text(
        """//@apple-cross kernel [workgroup(64, 1, 1)]
export function bad_alloc(out: BufferMut<f32>): void {
    const heapArr = new Float32Array(16);
    out.set(0, 1.0);
}
""",
        encoding="utf-8",
    )
    bad_rep = _run_core(
        [
            "shader-compile",
            "--chain",
            "ts-to-spirv",
            "--input",
            str(bad_ts),
            "--output",
            str(tmp_path / "bad.spv"),
        ],
        expect_ok=False,
    )
    assert bad_rep["ok"] is False
    assert "GC" in bad_rep["error"]


def test_v310_ts_stub_linkerless_universal2_dmg_and_ios_ipa(tmp_path: Path) -> None:
    proj = tmp_path / "ts_app"
    proj.mkdir()
    (proj / "index.ts").write_text(
        """export interface AppOptions {
    multiplier: number;
}

//@apple-cross shared
const ACC = gpu.shared<f32>(32);

//@apple-cross kernel [workgroup(32, 1, 1)]
export function vec_scale(inp: Buffer<f32>, out: BufferMut<f32>, factor: f32): void {
    const gid = gpu.globalId().x;
    const lid = gpu.localId().x;
    ACC.store(lid, inp.get(gid) * factor);
    sync.workgroup();
    out.set(gid, ACC.load(lid));
}

export function launchHost(opts: AppOptions): number {
    const hostTyped = new Float32Array(8);
    return opts.multiplier + hostTyped.length;
}
""",
        encoding="utf-8",
    )

    out_dmg_dir = tmp_path / "dist_dmg"
    dmg_rep = _run_core(
        [
            "polyglot-build",
            "--lang",
            "ts-stub",
            "--project-dir",
            str(proj),
            "--output-dir",
            str(out_dmg_dir),
            "--app-name",
            "TsGpuDesktop",
            "--bundle-id",
            "org.applecross.tsgpu.desktop",
            "--platform",
            "macos",
            "--arch",
            "universal",
            "--output-format",
            "dmg",
            "--strict-real-project",
        ]
    )
    assert dmg_rep["ok"] is True
    assert dmg_rep["zero_lld_direct_linked"] is True
    assert dmg_rep["verified_gates_passed"] == 8
    assert dmg_rep["staged_payload_files"] >= 2
    assert dmg_rep["artifact_bytes"] < 256 * 1024

    out_ipa_dir = tmp_path / "dist_ipa"
    ipa_rep = _run_core(
        [
            "polyglot-build",
            "--lang",
            "typescript",
            "--project-dir",
            str(proj),
            "--output-dir",
            str(out_ipa_dir),
            "--app-name",
            "TsGpuMobile",
            "--bundle-id",
            "org.applecross.tsgpu.mobile",
            "--platform",
            "ios",
            "--arch",
            "arm64",
            "--output-format",
            "ipa",
            "--strict-real-project",
        ]
    )
    assert ipa_rep["ok"] is True
    assert ipa_rep["verified_gates_passed"] == 5
