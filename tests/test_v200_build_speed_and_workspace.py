# SPDX-License-Identifier: Apache-2.0
"""Regression tests for micro-workspace crate hashing, ld64.lld parallel flag probing/injection,
linker flag deduplication, and CARGO_PROFILE_DEV_SPLIT_DEBUGINFO defaults."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from src import export_env, ld64_wrapper, rust_core
from src.fetch_apple_clt import SDKStageResult


def _make_mock_micro_workspace(root: Path) -> Path:
    crate = root / "apple-cross-core"
    (crate / "src").mkdir(parents=True)
    (crate / "Cargo.toml").write_text(
        '[workspace]\nmembers = [".", "subcrates/core-macho", "subcrates/core-sdk"]\n',
        encoding="utf-8",
        newline="\n",
    )
    (crate / "Cargo.lock").write_text("# lock\n", encoding="utf-8", newline="\n")
    (crate / "src" / "main.rs").write_text("fn main() {}\n", encoding="utf-8", newline="\n")

    macho = crate / "subcrates" / "core-macho"
    (macho / "src").mkdir(parents=True)
    (macho / "Cargo.toml").write_text('[package]\nname = "core-macho"\nversion = "0.1.0"\n', encoding="utf-8", newline="\n")
    (macho / "src" / "macho.rs").write_text("pub fn align() {}\n", encoding="utf-8", newline="\n")

    sdk = crate / "subcrates" / "core-sdk"
    (sdk / "src").mkdir(parents=True)
    (sdk / "Cargo.toml").write_text('[package]\nname = "core-sdk"\nversion = "0.1.0"\n', encoding="utf-8", newline="\n")
    (sdk / "build.rs").write_text("fn main() {}\n", encoding="utf-8", newline="\n")
    (sdk / "src" / "driver.rs").write_text("pub fn run() {}\n", encoding="utf-8", newline="\n")
    return crate


def _make_fake_sdk_env(tmp_path: Path) -> dict[str, str]:
    sdk = tmp_path / "MacOSX15.2.sdk"
    (sdk / "usr" / "lib").mkdir(parents=True)
    (sdk / "System" / "Library" / "Frameworks").mkdir(parents=True)
    return {"MACOSX_SDKROOT": str(sdk)}


# ---------------------------------------------------------------------------
# 1. Micro-workspace source hash invalidation (src/rust_core.py)
# ---------------------------------------------------------------------------


def test_compute_crate_source_hash_tracks_subcrates_rs_toml_and_build_rs(tmp_path: Path) -> None:
    crate = _make_mock_micro_workspace(tmp_path)
    h0 = rust_core.compute_crate_source_hash(crate)
    assert len(h0) == 64

    # Modifying subcrates/core-macho/src/macho.rs MUST invalidate hash
    macho_rs = crate / "subcrates" / "core-macho" / "src" / "macho.rs"
    macho_rs.write_text("pub fn align() { /* touched */ }\n", encoding="utf-8", newline="\n")
    h1 = rust_core.compute_crate_source_hash(crate)
    assert h1 != h0

    # Modifying subcrates/core-macho/Cargo.toml MUST invalidate hash
    macho_toml = crate / "subcrates" / "core-macho" / "Cargo.toml"
    macho_toml.write_text('[package]\nname = "core-macho"\nversion = "0.2.0"\n', encoding="utf-8", newline="\n")
    h2 = rust_core.compute_crate_source_hash(crate)
    assert h2 != h1 and h2 != h0

    # Modifying subcrates/core-sdk/build.rs MUST invalidate hash
    sdk_build = crate / "subcrates" / "core-sdk" / "build.rs"
    sdk_build.write_text('fn main() { println!("cargo:rerun-if-changed=x"); }\n', encoding="utf-8", newline="\n")
    h3 = rust_core.compute_crate_source_hash(crate)
    assert h3 != h2

    # Build artifacts inside subcrates/*/target MUST be ignored
    target_junk = crate / "subcrates" / "core-macho" / "target" / "debug" / "gen.rs"
    target_junk.parent.mkdir(parents=True)
    target_junk.write_text("// ephemeral build output\n", encoding="utf-8", newline="\n")
    assert rust_core.compute_crate_source_hash(crate) == h3


# ---------------------------------------------------------------------------
# 2. ld64.lld parallel flag probe, injection, override guard & deduplication
# ---------------------------------------------------------------------------


def test_probe_ld64_lld_parallel_flags_supported_unsupported_and_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ld64_wrapper.clear_ld64_probe_cache()
    supported_bin = tmp_path / "ld64.lld-21"
    legacy_bin = tmp_path / "ld64.lld-legacy"
    slow_bin = tmp_path / "ld64.lld-slow"
    for p in (supported_bin, legacy_bin, slow_bin):
        p.write_text("#!/bin/sh\n", encoding="utf-8", newline="\n")

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        exe = cmd[0]
        if exe == str(supported_bin):
            return subprocess.CompletedProcess(
                cmd,
                0,
                "OVERVIEW: ld64.lld\n"
                "  --thinlto-jobs=<value>  Number of ThinLTO jobs\n"
                "  --threads=<value>       Number of threads\n",
                "",
            )
        if exe == str(legacy_bin):
            return subprocess.CompletedProcess(cmd, 0, "OVERVIEW: legacy ld64\n  -arch <arch>\n", "")
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=3.0)

    monkeypatch.setattr(ld64_wrapper.subprocess, "run", _fake_run)
    expected_n = ld64_wrapper.default_lld_thread_count()
    assert 1 <= expected_n <= 16

    p_sup = ld64_wrapper.probe_ld64_lld_parallel_flags(supported_bin)
    assert p_sup == {
        "supports_threads": True,
        "supports_thinlto_jobs": True,
        "threads": expected_n,
    }

    p_leg = ld64_wrapper.probe_ld64_lld_parallel_flags(legacy_bin)
    assert p_leg == {
        "supports_threads": False,
        "supports_thinlto_jobs": False,
        "threads": expected_n,
    }

    p_slow = ld64_wrapper.probe_ld64_lld_parallel_flags(slow_bin)
    assert p_slow["supports_threads"] is False
    assert p_slow["supports_thinlto_jobs"] is False

    # Empty / nonexistent binary silently falls back without raising
    p_empty = ld64_wrapper.probe_ld64_lld_parallel_flags("")
    assert p_empty["supports_threads"] is False
    assert p_empty["supports_thinlto_jobs"] is False


def test_ld64_parallel_injection_respects_explicit_flags_and_deduplicates(tmp_path: Path) -> None:
    env = _make_fake_sdk_env(tmp_path)
    probe_yes = {"supports_threads": True, "supports_thinlto_jobs": True, "threads": 8}
    probe_no = {"supports_threads": False, "supports_thinlto_jobs": False, "threads": 8}

    # 1. Injects both flags when supported and deduplicates repeated -framework / -L / -F preserving order
    raw = [
        "-arch", "arm64",
        "-L", "/opt/first",
        "-L/opt/second",
        "-L/opt/first/",
        "-F/fw/one",
        "-F", "/fw/one/",
        "-framework", "Foundation",
        "-framework", "CoreFoundation",
        "-framework", "Foundation",
        "main.o",
    ]
    args_yes, ctx1 = ld64_wrapper.build_linker_args(raw, env=env, lld_probe=probe_yes)
    try:
        assert "--threads=8" in args_yes
        assert "--thinlto-jobs=8" in args_yes
        assert args_yes.count("Foundation") == 1
        assert [i for i, t in enumerate(args_yes) if t in ("/opt/first", "-L/opt/first", "-L/opt/first/")] == [
            args_yes.index("/opt/first")
        ]
        assert args_yes.index("/opt/first") < args_yes.index("-L/opt/second")
        assert args_yes.count("-F/fw/one") == 1
        assert "/fw/one/" not in args_yes
    finally:
        ctx1.cleanup()

    # 2. Unsupported linker injects neither flag
    args_no, ctx2 = ld64_wrapper.build_linker_args(["-arch", "arm64", "main.o"], env=env, lld_probe=probe_no)
    try:
        assert not any(a.startswith("--threads") for a in args_no)
        assert not any(a.startswith("--thinlto-jobs") for a in args_no)
    finally:
        ctx2.cleanup()

    # 3. NEVER overrides user-explicit --threads= or --thinlto-jobs= (inline OR inside @rsp)
    rsp = tmp_path / "user.rsp"
    rsp.write_text("--thinlto-jobs=3\nmain.o\n", encoding="utf-8", newline="\n")
    args_exp, ctx3 = ld64_wrapper.build_linker_args(
        ["-arch", "arm64", "--threads=2", f"@{rsp}"],
        env=env,
        lld_probe=probe_yes,
    )
    try:
        assert "--threads=2" in args_exp
        assert "--threads=8" not in args_exp
        assert "--thinlto-jobs=8" not in args_exp
    finally:
        ctx3.cleanup()

    # 4. Relocatable prelink (-r) and probes (--version) never receive parallel flags
    args_r, ctx4 = ld64_wrapper.build_linker_args(["-r", "a.o", "b.o"], env=env, lld_probe=probe_yes)
    try:
        assert not any(a.startswith("--threads") for a in args_r)
        assert not any(a.startswith("--thinlto-jobs") for a in args_r)
    finally:
        ctx4.cleanup()


# ---------------------------------------------------------------------------
# 3. export_toolchain_env: DriverConfig wiring & CARGO_PROFILE_DEV_SPLIT_DEBUGINFO
# ---------------------------------------------------------------------------


def _make_minimal_staged_sdk(tmp_path: Path) -> SDKStageResult:
    sdk = tmp_path / "MacOSX15.2.sdk"
    (sdk / "usr" / "lib").mkdir(parents=True)
    (sdk / "System" / "Library" / "Frameworks").mkdir(parents=True)
    return SDKStageResult(sdk_path=sdk, sdk_version="15.2")


def test_ld64_wrapper_main_probes_and_injects_parallel_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ld64_wrapper.clear_ld64_probe_cache()
    env = _make_fake_sdk_env(tmp_path)
    fake_lld = tmp_path / "ld64.lld-21"
    fake_lld.write_text("#!/bin/sh\n", encoding="utf-8", newline="\n")
    monkeypatch.setenv("MACOSX_SDKROOT", env["MACOSX_SDKROOT"])
    monkeypatch.setenv("LD64_LLD_BIN", str(fake_lld))
    monkeypatch.delenv("APPLE_CROSS_LLD_SUPPORTS_THREADS", raising=False)
    monkeypatch.delenv("APPLE_CROSS_LLD_SUPPORTS_THINLTO_JOBS", raising=False)
    monkeypatch.delenv("APPLE_CROSS_DISABLE_LLD_THREADS", raising=False)

    seen_cmds: list[list[str]] = []

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen_cmds.append(list(cmd))
        if "--help" in cmd:
            return subprocess.CompletedProcess(
                cmd,
                0,
                "  --threads=<value>  Number of threads\n  --thinlto-jobs=<value>  ThinLTO jobs\n",
                "",
            )
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(ld64_wrapper.subprocess, "run", _fake_run)
    rc = ld64_wrapper.main(["-arch", "arm64", "-framework", "Foundation", "-framework", "Foundation", "a.o"])
    assert rc == 0
    assert len(seen_cmds) == 2
    assert seen_cmds[0] == [str(fake_lld), "--help"]
    link_cmd = seen_cmds[1]
    n_expected = ld64_wrapper.default_lld_thread_count()
    assert f"--threads={n_expected}" in link_cmd
    assert f"--thinlto-jobs={n_expected}" in link_cmd
    assert link_cmd.count("Foundation") == 1


def test_export_toolchain_env_wires_lld_probe_and_respects_preset_split_debuginfo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    staged = _make_minimal_staged_sdk(tmp_path)
    fake_probe = {"supports_threads": True, "supports_thinlto_jobs": True, "threads": 12}
    monkeypatch.setattr(export_env, "probe_ld64_lld_parallel_flags", lambda *_a, **_k: dict(fake_probe))
    monkeypatch.setattr(export_env, "find_llvm_tool", lambda name: f"/fake/bin/{name}")
    monkeypatch.setattr(export_env, "_create_llvm_tool_symlinks", lambda *_a, **_k: None)
    monkeypatch.setattr(rust_core, "get_rust_core_binary", lambda *_a, **_k: None)

    # Case A: Host did NOT preset CARGO_PROFILE_DEV_SPLIT_DEBUGINFO -> default "unpacked"
    monkeypatch.delenv("CARGO_PROFILE_DEV_SPLIT_DEBUGINFO", raising=False)
    monkeypatch.delenv("LD64_LLD_BIN", raising=False)
    res_default = export_env.export_toolchain_env(
        staged=staged,
        work_dir=tmp_path / "work-default",
        write_github_files=False,
    )
    assert res_default.env_vars["CARGO_PROFILE_DEV_SPLIT_DEBUGINFO"] == "unpacked"
    assert res_default.env_vars["APPLE_CROSS_LLD_SUPPORTS_THREADS"] == "1"
    assert res_default.env_vars["APPLE_CROSS_LLD_SUPPORTS_THINLTO_JOBS"] == "1"
    assert res_default.env_vars["APPLE_CROSS_LLD_THREADS"] == "12"

    drivers_json = json.loads((res_default.bin_dir / ".apple-cross-drivers.json").read_text(encoding="utf-8"))
    ld_cfg = drivers_json["drivers"]["macos-ld64"]
    assert ld_cfg["lld_supports_threads"] is True
    assert ld_cfg["lld_supports_thinlto_jobs"] is True
    assert ld_cfg["lld_threads"] == 12
    cc_cfg = drivers_json["drivers"]["macos-arm64-clang"]
    assert cc_cfg["lld_supports_threads"] is True
    assert cc_cfg["lld_threads"] == 12

    # Case B: Host explicitly preset CARGO_PROFILE_DEV_SPLIT_DEBUGINFO="off" -> MUST NOT overwrite!
    monkeypatch.setenv("CARGO_PROFILE_DEV_SPLIT_DEBUGINFO", "off")
    res_preset = export_env.export_toolchain_env(
        staged=staged,
        work_dir=tmp_path / "work-preset",
        write_github_files=False,
    )
    assert "CARGO_PROFILE_DEV_SPLIT_DEBUGINFO" not in res_preset.env_vars
    assert os.environ["CARGO_PROFILE_DEV_SPLIT_DEBUGINFO"] == "off"
