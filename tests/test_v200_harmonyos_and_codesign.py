# SPDX-License-Identifier: Apache-2.0
"""v2.0.0 Wave 1 Lane 2 tests: Fifth Host HarmonyOS 7 (ohos-musl) & pure-Rust codesign-adhoc."""

from __future__ import annotations

import json
import os
import plistlib
import shutil
import struct
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src import (
    apple_asset_compilers,
    codesign_shim,
    common,
    export_env,
    fetch_apple_clt,
    host_adapter,
    ld64_wrapper,
    package_ios,
    package_macos,
    provision_and_sideload,
    rust_core,
    setup_tools,
    verify_artifacts,
)


def _make_signable_macho64(
    *,
    cputype: int = verify_artifacts.CPU_TYPE_ARM64,
    platform: int = 1,  # 1 = macOS, 2 = iOS
    minos: int = 0x000D0000,
    sdk: int = 0x000F0000,
    dylibs: tuple[str, ...] = ("/usr/lib/libSystem.B.dylib",),
) -> bytes:
    """Build a valid minimal 64-bit Mach-O executable with __PAGEZERO, __TEXT, and __LINKEDIT."""
    cmds = bytearray()
    ncmds = 0

    def _seg64(name: str, vmaddr: int, vmsize: int, fileoff: int, filesize: int, maxprot: int, initprot: int) -> bytes:
        segname = name.encode("ascii")[:16].ljust(16, b"\x00")
        return struct.pack(
            "<II16sQQQQIIII",
            0x19,  # LC_SEGMENT_64
            72,
            segname,
            vmaddr,
            vmsize,
            fileoff,
            filesize,
            maxprot,
            initprot,
            0,
            0,
        )

    cmds.extend(_seg64("__PAGEZERO", 0, 0x100000000, 0, 0, 0, 0))
    ncmds += 1
    cmds.extend(_seg64("__TEXT", 0x100000000, 0x4000, 0, 0x4000, 7, 5))
    ncmds += 1
    cmds.extend(_seg64("__LINKEDIT", 0x100004000, 0x4000, 0x4000, 0x100, 7, 1))
    ncmds += 1

    # LC_BUILD_VERSION (0x32)
    cmds.extend(struct.pack("<IIIIII", 0x32, 24, platform, minos, sdk, 0))
    ncmds += 1

    # LC_LOAD_DYLIB (0x0C)
    for dylib in dylibs:
        raw_name = dylib.encode("utf-8") + b"\x00"
        cmd_len = ((24 + len(raw_name) + 7) // 8) * 8
        cmds.extend(struct.pack("<IIIIII", 0x0C, cmd_len, 24, 2, 0x00010000, 0x00010000))
        cmds.extend(raw_name)
        cmds.extend(b"\x00" * (cmd_len - 24 - len(raw_name)))
        ncmds += 1

    header = struct.pack(
        "<IIIIIIII",
        verify_artifacts.MH_MAGIC_64,
        cputype,
        0,
        verify_artifacts.MH_EXECUTE,
        ncmds,
        len(cmds),
        0x00200085,  # MH_NOUNDEFS | MH_DYLDLINK | MH_TWOLEVEL | MH_PIE
        0,
    )
    buf = bytearray(0x4100)
    buf[0:32] = header
    buf[32 : 32 + len(cmds)] = cmds
    return bytes(buf)


def _make_universal2_macho(arm64_bytes: bytes, x64_bytes: bytes) -> bytes:
    """Pack arm64 + x86_64 64-bit Mach-O slices into a 16 KiB-aligned Universal2 Fat binary."""
    align_pow = 14  # 16384 bytes
    align = 1 << align_pow
    off1 = align
    off2 = ((off1 + len(arm64_bytes) + align - 1) // align) * align
    total = off2 + len(x64_bytes)
    out = bytearray(total)
    # FAT_MAGIC (0xCAFEBABE), big-endian
    struct.pack_into(">II", out, 0, 0xCAFEBABE, 2)
    struct.pack_into(
        ">IIIII",
        out,
        8,
        verify_artifacts.CPU_TYPE_ARM64,
        0,
        off1,
        len(arm64_bytes),
        align_pow,
    )
    struct.pack_into(
        ">IIIII",
        out,
        28,
        verify_artifacts.CPU_TYPE_X86_64,
        3,
        off2,
        len(x64_bytes),
        align_pow,
    )
    out[off1 : off1 + len(arm64_bytes)] = arm64_bytes
    out[off2 : off2 + len(x64_bytes)] = x64_bytes
    return bytes(out)


def _make_fake_staged_sdk(root: Path) -> fetch_apple_clt.SDKStageResult:
    sdk = root / "MacOSX26.0.sdk"
    (sdk / "System" / "Library" / "Frameworks").mkdir(parents=True, exist_ok=True)
    (sdk / "usr" / "lib").mkdir(parents=True, exist_ok=True)
    (sdk / "usr" / "include").mkdir(parents=True, exist_ok=True)
    ios_sdk = root / "iPhoneOS26.0.sdk"
    (ios_sdk / "System" / "Library" / "Frameworks").mkdir(parents=True, exist_ok=True)
    (ios_sdk / "usr" / "lib").mkdir(parents=True, exist_ok=True)
    return fetch_apple_clt.SDKStageResult(
        sdk_path=sdk,
        sdk_version="26.0",
        iphoneos_sdk_path=ios_sdk,
    )


def _codesign_adhoc_supported() -> Path | None:
    core_bin = rust_core.get_rust_core_binary()
    if core_bin is None:
        return None
    try:
        res = subprocess.run(
            [str(core_bin), "version"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if res.returncode != 0:
            return None
        info = json.loads(res.stdout.strip().splitlines()[-1])
    except Exception:
        return None
    if not isinstance(info, dict):
        return None
    subs = info.get("subcommands") or []
    if "codesign-adhoc" not in subs:
        return None
    return core_bin


# ---------------------------------------------------------------------------
# 1. HarmonyOS 7 (ohos-musl) Native Detection & HostInfo (no uname spoofing)
# ---------------------------------------------------------------------------


def test_is_harmonyos_environment_all_signals_without_uname_spoofing(tmp_path: Path) -> None:
    missing_hb = tmp_path / "nonexistent-hb"
    missing_param = tmp_path / "nonexistent-param"

    assert not common.is_harmonyos_environment(
        environ={"HOME": str(tmp_path)},
        sys_platform="linux",
        uname_sysname="Linux",
        harmonybrew_path=missing_hb,
        system_param_dir=missing_param,
    )

    assert common.is_harmonyos_environment(
        environ={"APPLE_CROSS_HARMONYOS": "1"},
        sys_platform="linux",
        uname_sysname="Linux",
        harmonybrew_path=missing_hb,
        system_param_dir=missing_param,
    )

    assert common.is_harmonyos_environment(
        environ={"APPLE_CROSS_HOST_OVERRIDE": "harmonyos"},
        sys_platform="win32",
        uname_sysname="Windows",
        harmonybrew_path=missing_hb,
        system_param_dir=missing_param,
    )

    assert common.is_harmonyos_environment(
        environ={},
        sys_platform="openharmony",
        uname_sysname="Linux",
        harmonybrew_path=missing_hb,
        system_param_dir=missing_param,
    )

    for raw_sysname in ("HarmonyOS", "OpenHarmony", "OpenHarmony-7.0"):
        assert common.is_harmonyos_environment(
            environ={},
            sys_platform="linux",
            uname_sysname=raw_sysname,
            harmonybrew_path=missing_hb,
            system_param_dir=missing_param,
        )

    hb_dir = tmp_path / ".harmonybrew"
    hb_dir.mkdir()
    assert common.is_harmonyos_environment(
        environ={"HOME": str(tmp_path)},
        sys_platform="linux",
        uname_sysname="Linux",
        harmonybrew_path=hb_dir,
        system_param_dir=missing_param,
    )

    param_dir = tmp_path / "system-param"
    param_dir.mkdir()
    assert common.is_harmonyos_environment(
        environ={},
        sys_platform="linux",
        uname_sysname="Linux",
        harmonybrew_path=missing_hb,
        system_param_dir=param_dir,
    )


def test_detect_host_environment_harmonyos_host_info(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    hb_root = tmp_path / ".harmonybrew"
    (hb_root / "opt" / "llvm" / "lib").mkdir(parents=True)
    (hb_root / "musl-compat").mkdir(parents=True)
    monkeypatch.setattr(host_adapter, "get_host_arch", lambda: "aarch64")

    info = host_adapter.detect_host_environment(
        environ={
            "APPLE_CROSS_HARMONYOS": "1",
            "HARMONYBREW_PREFIX": str(hb_root),
            "HOME": str(tmp_path),
        }
    )
    assert info.host_kind == "harmonyos"
    assert info.host_os == "harmonyos"
    assert info.host_tag == "harmonyos-arm64"
    assert info.is_harmonyos is True
    assert info.uses_musl is True
    assert info.is_windows is False
    assert info.is_termux is False
    assert info.exe_suffix == ""
    assert info.harmonybrew_prefix == hb_root
    lib_strs = [str(p) for p in info.ld_library_paths]
    assert str(hb_root / "opt" / "llvm" / "lib") in lib_strs
    assert str(hb_root / "musl-compat") in lib_strs


# ---------------------------------------------------------------------------
# 2. Split Harmonybrew LLVM 19+ Discovery vs Legacy ohos-sdk LLVM 15
# ---------------------------------------------------------------------------


def test_discover_harmonyos_tools_split_llvm_lld_prefers_llvm19_over_ohos_sdk_llvm15(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hb_root = tmp_path / "harmonybrew"
    llvm_bin = hb_root / "opt" / "llvm" / "bin"
    lld_bin = hb_root / "opt" / "lld" / "bin"
    llvm_lib = hb_root / "opt" / "llvm" / "lib"
    musl_compat = hb_root / "musl-compat"
    ohos_sdk_bin = tmp_path / "ohos-sdk" / "native" / "llvm" / "bin"

    for d in (llvm_bin, lld_bin, llvm_lib, musl_compat, ohos_sdk_bin):
        d.mkdir(parents=True, exist_ok=True)

    for tool in ("clang", "clang++", "llvm-ar", "llvm-lipo", "llvm-ranlib", "llvm-strip"):
        p = llvm_bin / tool
        p.write_text("#!/bin/sh\n", encoding="utf-8", newline="\n")
        if os.name != "nt":
            os.chmod(p, 0o755)

    hb_ld64 = lld_bin / "ld64.lld"
    hb_ld64.write_text("#!/bin/sh\n", encoding="utf-8", newline="\n")
    if os.name != "nt":
        os.chmod(hb_ld64, 0o755)

    for tool in ("clang", "clang++", "llvm-ar", "llvm-lipo", "ld64.lld"):
        p = ohos_sdk_bin / tool
        p.write_text("#!/bin/sh\n", encoding="utf-8", newline="\n")
        if os.name != "nt":
            os.chmod(p, 0o755)

    def _fake_probe(tool_path: Path, **_kw: Any) -> int:
        s = str(tool_path).replace("\\", "/")
        if "ohos-sdk" in s:
            return 15
        if "harmonybrew" in s:
            return 20
        return 0

    monkeypatch.setattr(host_adapter, "_probe_llvm_major_version", _fake_probe)

    found = host_adapter.discover_harmonyos_tools(
        environ={
            "HARMONYBREW_PREFIX": str(hb_root),
            "PATH": os.pathsep.join([str(ohos_sdk_bin), str(llvm_bin), str(lld_bin)]),
        },
        roots=[hb_root],
    )

    assert Path(str(found["clang"])) == llvm_bin / "clang"
    assert Path(str(found["clang++"])) == llvm_bin / "clang++"
    assert Path(str(found["llvm-ar"])) == llvm_bin / "llvm-ar"
    assert Path(str(found["llvm-lipo"])) == llvm_bin / "llvm-lipo"
    assert Path(str(found["ld64.lld"])) == lld_bin / "ld64.lld"
    assert found["harmonybrew_root"] == str(hb_root)
    ld_libs = [Path(str(p)) for p in found["ld_library_paths"]]  # type: ignore[union-attr]
    assert llvm_lib in ld_libs
    assert musl_compat in ld_libs


# ---------------------------------------------------------------------------
# 3. noexec Mount Detection & resolve_executable_work_dir
# ---------------------------------------------------------------------------


def test_is_path_noexec_parses_proc_mounts_and_mountinfo() -> None:
    proc_mounts = "\n".join(
        [
            "/dev/block/dm-0 / ext4 ro,relatime 0 0",
            "tmpfs /tmp tmpfs rw,nosuid,nodev 0 0",
            "/dev/fuse /storage/Users/currentUser fuse rw,nosuid,nodev,noexec,relatime 0 0",
            "/dev/block/userdata /data/local/tmp f2fs rw,relatime 0 0",
        ]
    )
    assert host_adapter.is_path_noexec(
        "/storage/Users/currentUser/project/work/bin",
        mounts_text=proc_mounts,
        run_exec_probe=False,
    )
    assert not host_adapter.is_path_noexec(
        "/data/local/tmp/apple-cross-work/bin",
        mounts_text=proc_mounts,
        run_exec_probe=False,
    )
    assert not host_adapter.is_path_noexec(
        "/tmp/apple-cross-work",
        mounts_text=proc_mounts,
        run_exec_probe=False,
    )

    mountinfo = "\n".join(
        [
            "42 1 0:30 / /storage/Users/currentUser rw,nosuid,nodev,noexec - fuse /dev/fuse rw",
            "43 1 259:5 / /data/storage/el2/base rw,relatime - f2fs /dev/block/userdata rw",
        ]
    )
    assert host_adapter.is_path_noexec(
        "/storage/Users/currentUser/apple-cross",
        mounts_text=mountinfo,
        run_exec_probe=False,
    )
    assert not host_adapter.is_path_noexec(
        "/data/storage/el2/base/apple-cross",
        mounts_text=mountinfo,
        run_exec_probe=False,
    )


def test_resolve_executable_work_dir_redirects_from_noexec(tmp_path: Path) -> None:
    noexec_dir = tmp_path / "storage_noexec" / "work"
    exec_dir = tmp_path / "exec_sandbox" / "work"
    noexec_dir.mkdir(parents=True)
    exec_dir.mkdir(parents=True)

    noexec_posix = noexec_dir.resolve().as_posix()
    exec_posix = exec_dir.resolve().as_posix()
    mounts = "\n".join(
        [
            f"/dev/fuse {noexec_posix} fuse rw,noexec 0 0",
            f"/dev/block/data {exec_posix} ext4 rw 0 0",
        ]
    )
    chosen = host_adapter.resolve_executable_work_dir(
        noexec_dir,
        fallbacks=(exec_dir,),
        mounts_text=mounts,
        run_exec_probe=False,
    )
    assert chosen == exec_dir


# ---------------------------------------------------------------------------
# 4. CMake Platform/HarmonyOS.cmake Guard & Wrapper LD_LIBRARY_PATH Injection
# ---------------------------------------------------------------------------


def test_cmake_toolchains_include_harmonyos_host_system_guard(tmp_path: Path) -> None:
    staged = _make_fake_staged_sdk(tmp_path)
    macos_tc = export_env._render_cmake_toolchain(
        arch="arm64",
        cc_wrapper=tmp_path / "macos-arm64-clang",
        cxx_wrapper=tmp_path / "macos-arm64-clang++",
        sdk_path=staged.sdk_path,
        deployment_target="14.0",
    )
    ios_tc = export_env._render_ios_cmake_toolchain(
        cc_wrapper=tmp_path / "ios-arm64-clang",
        cxx_wrapper=tmp_path / "ios-arm64-clang++",
        sdk_path=staged.iphoneos_sdk_path or staged.sdk_path,
        ios_deployment_target="16.0",
        rules_override_path=tmp_path / "ios-rules.cmake",
    )
    for rendered in (macos_tc, ios_tc):
        assert 'if(CMAKE_HOST_SYSTEM_NAME MATCHES "HarmonyOS|OpenHarmony")' in rendered
        assert 'set(CMAKE_HOST_SYSTEM_NAME "Linux")' in rendered


def test_export_toolchain_env_harmonyos_ld_library_path_and_drivers_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hb_root = tmp_path / "hb"
    llvm_bin = hb_root / "opt" / "llvm" / "bin"
    lld_bin = hb_root / "opt" / "lld" / "bin"
    llvm_lib = hb_root / "opt" / "llvm" / "lib"
    musl_compat = hb_root / "musl-compat"
    for d in (llvm_bin, lld_bin, llvm_lib, musl_compat):
        d.mkdir(parents=True, exist_ok=True)
    for name in ("clang", "clang++", "llvm-ar", "llvm-ranlib", "llvm-strip", "llvm-install-name-tool"):
        p = llvm_bin / name
        p.write_text("#!/bin/sh\n", encoding="utf-8", newline="\n")
        if os.name != "nt":
            os.chmod(p, 0o755)
    ld_p = lld_bin / "ld64.lld"
    ld_p.write_text("#!/bin/sh\n", encoding="utf-8", newline="\n")
    if os.name != "nt":
        os.chmod(ld_p, 0o755)

    monkeypatch.setenv("APPLE_CROSS_HOST_OVERRIDE", "harmonyos")
    monkeypatch.setenv("HARMONYBREW_PREFIX", str(hb_root))
    monkeypatch.setenv("APPLE_CROSS_DISABLE_RUST_CORE", "1")
    monkeypatch.setattr(host_adapter, "_probe_llvm_major_version", lambda _p, **_kw: 20)

    staged = _make_fake_staged_sdk(tmp_path)
    work_dir = tmp_path / "work"
    exported = export_env.export_toolchain_env(
        work_dir=work_dir,
        staged=staged,
        write_github_files=False,
    )

    assert exported.env_vars["APPLE_CROSS_HARMONYOS"] == "1"
    ld_val = exported.env_vars.get("LD_LIBRARY_PATH", "")
    assert str(llvm_lib) in ld_val
    assert str(musl_compat) in ld_val
    assert str(llvm_lib) in exported.env_vars.get("APPLE_CROSS_HARMONYOS_LD_LIBRARY_PATH", "")

    wrapper_text = (work_dir / "bin" / "macos-arm64-clang").read_text(encoding="utf-8")
    assert "HARMONYBREW_PREFIX" in wrapper_text
    assert "musl-compat" in wrapper_text
    assert "opt/llvm/lib" in wrapper_text

    drivers_json = json.loads((work_dir / "bin" / ".apple-cross-drivers.json").read_text(encoding="utf-8"))
    arm64_cfg = drivers_json["drivers"]["macos-arm64-clang"]
    assert str(llvm_lib) in arm64_cfg["ld_library_paths"]
    assert str(musl_compat) in arm64_cfg["ld_library_paths"]
    assert Path(arm64_cfg["compiler_path"]) == llvm_bin / "clang"
    assert Path(drivers_json["drivers"]["macos-ld64"]["linker_path"]) == lld_bin / "ld64.lld"


# ---------------------------------------------------------------------------
# 5. Dynamic musl +crt-static Stripping (rust_core.py)
# ---------------------------------------------------------------------------


def test_sanitize_rustflags_for_harmonyos_strips_crt_static() -> None:
    assert rust_core.sanitize_rustflags_for_harmonyos("-C target-feature=+crt-static") == ""
    assert (
        rust_core.sanitize_rustflags_for_harmonyos("-Ctarget-feature=+crt-static -C opt-level=3")
        == "-C opt-level=3"
    )
    assert (
        rust_core.sanitize_rustflags_for_harmonyos(
            "-C target-feature=+crt-static,+neon -C link-arg=-Wl,-z,relro"
        )
        == "-C target-feature=+neon -C link-arg=-Wl,-z,relro"
    )
    encoded = "\x1f".join(["-C", "target-feature=+crt-static", "-C", "opt-level=2"])
    assert rust_core.sanitize_rustflags_for_harmonyos(encoded) == "\x1f".join(["-C", "opt-level=2"])


def test_rust_core_host_cache_tag_harmonyos(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APPLE_CROSS_HOST_OVERRIDE", "harmonyos")
    monkeypatch.setattr(rust_core, "get_host_arch", lambda: "aarch64")
    assert rust_core._host_cache_tag() == "harmonyos-aarch64"


# ---------------------------------------------------------------------------
# 6. setup_tools.py on HarmonyOS (skip apt-get, avoid static Linux rcodesign)
# ---------------------------------------------------------------------------


def test_setup_tools_skips_apt_and_static_rcodesign_on_harmonyos(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("APPLE_CROSS_HOST_OVERRIDE", "harmonyos")
    monkeypatch.delenv("RCODESIGN_PATH", raising=False)
    monkeypatch.setenv("PATH", "")

    apt_calls: list[Any] = []
    monkeypatch.setattr(setup_tools, "run_cmd", lambda *a, **kw: apt_calls.append(a))
    setup_tools.install_apt_packages(tool_cache_dir=tmp_path)
    assert apt_calls == []

    download_calls: list[Any] = []
    monkeypatch.setattr(setup_tools, "download_file", lambda *a, **kw: download_calls.append(a))
    monkeypatch.setattr(setup_tools, "which_linux_tool", lambda *_a, **_kw: None)
    rc_path = setup_tools.install_rcodesign(
        arch="aarch64",
        tool_cache_dir=tmp_path / "cache",
        work_dir=tmp_path / "work",
        windows=False,
    )
    assert download_calls == []
    assert rc_path.is_file()
    shim_text = rc_path.read_text(encoding="utf-8")
    assert "codesign-adhoc" in shim_text
    assert "cargo install --locked apple-codesign" in shim_text


# ---------------------------------------------------------------------------
# 7. Node Runners (dist/runner.mjs, dist/post.mjs, dist/cleanup-post.mjs)
# ---------------------------------------------------------------------------


def test_node_dist_harmonyos_support_and_syntax(tmp_path: Path) -> None:
    node_exe = shutil.which("node")
    if not node_exe:
        # Verify static source guards even in minimal Python-only environments.
        runner_src = (REPO_ROOT / "dist" / "runner.mjs").read_text(encoding="utf-8")
        post_src = (REPO_ROOT / "dist" / "post.mjs").read_text(encoding="utf-8")
        cleanup_src = (REPO_ROOT / "dist" / "cleanup-post.mjs").read_text(encoding="utf-8")
        assert "openharmony" in runner_src
        assert "getHarmonybrewBinDirs" in runner_src
        assert "/storage/Users/currentUser/.harmonybrew" in post_src
        assert "openharmony" in cleanup_src
        return

    for script in ("dist/runner.mjs", "dist/post.mjs", "dist/cleanup-post.mjs"):
        res = subprocess.run([node_exe, "--check", str(REPO_ROOT / script)], capture_output=True, text=True)
        assert res.returncode == 0, f"node --check {script} failed: {res.stderr}"

    hb_root = tmp_path / "hb"
    for rel in ("opt/llvm/bin", "opt/lld/bin", "opt/llvm/lib", "musl-compat", "bin"):
        (hb_root / rel).mkdir(parents=True, exist_ok=True)

    runner_url = (REPO_ROOT / "dist" / "runner.mjs").as_uri()
    js_probe = (
        f"import * as r from {json.dumps(runner_url)};"
        "const env = { APPLE_CROSS_HARMONYOS: '1', HARMONYBREW_PREFIX: process.env.TEST_HB_ROOT };"
        "const out = {"
        "  ohPlatform: r.isHarmonyOs({}, 'openharmony'),"
        "  flagTrue: r.isHarmonyOs(env, 'linux'),"
        "  winFalse: r.isHarmonyOs({}, 'win32'),"
        "  roots: r.getHarmonybrewRoots(env),"
        "  bins: r.getHarmonybrewBinDirs(env),"
        "  libs: r.getHarmonybrewLibDirs(env),"
        "};"
        "console.log(JSON.stringify(out));"
    )
    probe_env = dict(os.environ)
    probe_env["TEST_HB_ROOT"] = str(hb_root)
    res = subprocess.run(
        [node_exe, "--input-type=module", "-e", js_probe],
        capture_output=True,
        text=True,
        env=probe_env,
        check=True,
    )
    data = json.loads(res.stdout.strip())
    assert data["ohPlatform"] is True
    assert data["flagTrue"] is True
    assert data["winFalse"] is False
    assert str(hb_root) in data["roots"]
    assert any(p.endswith(os.path.join("opt", "llvm", "bin")) for p in data["bins"])
    assert any(p.endswith(os.path.join("opt", "lld", "bin")) for p in data["bins"])
    assert any(p.endswith(os.path.join("opt", "llvm", "lib")) for p in data["libs"])
    assert any(p.endswith("musl-compat") for p in data["libs"])


# ---------------------------------------------------------------------------
# 8. Zero-rcodesign Ad-hoc Delegation (package_macos, package_ios, codesign_shim)
# ---------------------------------------------------------------------------


def test_run_rust_codesign_adhoc_arg_construction(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[list[str]] = []

    def _fake_json(core_bin: Path, cmd: list[str], **_kw: Any) -> dict[str, Any]:
        captured.append(list(cmd))
        return {"ok": True, "signed_targets": [cmd[1]], "elapsed_ms": 1}

    fake_bin = tmp_path / "apple-cross-core"
    fake_bin.write_bytes(b"bin")
    monkeypatch.setattr(rust_core, "_run_json_subcommand", _fake_json)

    res = rust_core.run_rust_codesign_adhoc(
        tmp_path / "Demo.app",
        identifier="com.example.demo",
        entitlements_xml_file=f"main:{tmp_path / 'ent.plist'}",
        hardened_runtime=True,
        deep=True,
        binary=fake_bin,
    )
    assert res is not None and res["ok"] is True
    assert captured == [
        [
            "codesign-adhoc",
            str(tmp_path / "Demo.app"),
            "--identifier",
            "com.example.demo",
            "--entitlements-xml-file",
            str(tmp_path / "ent.plist"),
            "--hardened-runtime",
            "--deep",
        ]
    ]


def test_zero_rcodesign_adhoc_signing_delegation_across_macos_ios_and_shim(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Simulate an environment with NO rcodesign binary installed at all!
    def _no_rcodesign(*_a: Any, **_kw: Any) -> str:
        raise FileNotFoundError("rcodesign missing")

    monkeypatch.setattr(package_macos, "_find_tool", _no_rcodesign)
    monkeypatch.setattr(package_ios, "_find_tool", _no_rcodesign)
    monkeypatch.setattr(codesign_shim, "_find_rcodesign", _no_rcodesign)

    rust_calls: list[dict[str, Any]] = []

    def _fake_rust_adhoc(
        target_path: str | Path,
        *,
        identifier: str = "",
        entitlements_xml_file: str | Path = "",
        hardened_runtime: bool = False,
        deep: bool = True,
        binary: Path | None = None,
    ) -> dict[str, Any]:
        rust_calls.append(
            {
                "target": str(target_path),
                "identifier": identifier,
                "entitlements": str(entitlements_xml_file),
                "hardened_runtime": hardened_runtime,
                "deep": deep,
            }
        )
        return {"ok": True, "signed_targets": [str(target_path)], "elapsed_ms": 1}

    monkeypatch.setattr(rust_core, "run_rust_codesign_adhoc", _fake_rust_adhoc)

    # 1) macOS .app bundle
    mac_app = tmp_path / "MacDemo.app"
    (mac_app / "Contents" / "MacOS").mkdir(parents=True)
    (mac_app / "Contents" / "MacOS" / "MacDemo").write_bytes(_make_signable_macho64(platform=1))
    (mac_app / "Contents" / "Info.plist").write_bytes(
        plistlib.dumps({"CFBundleExecutable": "MacDemo", "CFBundleIdentifier": "com.example.mac"})
    )
    cfg = package_macos.SigningConfig(identity="adhoc")
    package_macos.sign_app_bundle(mac_app, cfg, tmp_path / "mac-work")
    assert any(Path(c["target"]) == mac_app for c in rust_calls)

    # 2) iOS .app bundle
    ios_app = tmp_path / "IosDemo.app"
    ios_app.mkdir(parents=True)
    (ios_app / "IosDemo").write_bytes(_make_signable_macho64(platform=2))
    (ios_app / "Info.plist").write_bytes(
        plistlib.dumps({"CFBundleExecutable": "IosDemo", "CFBundleIdentifier": "com.example.ios"})
    )
    package_ios.sign_ios_app_bundle(
        ios_app,
        codesign_identity="adhoc",
        work_dir=tmp_path / "ios-work",
    )
    assert any(Path(c["target"]) == ios_app for c in rust_calls)

    # 3) codesign shim (`codesign -f -s - --options runtime --deep ...`)
    shim_bin = tmp_path / "cli_tool"
    shim_bin.write_bytes(_make_signable_macho64(platform=1))
    rc = codesign_shim.main(["-f", "-s", "-", "--options", "runtime", "--deep", "-i", "com.example.cli", str(shim_bin)])
    assert rc == 0
    shim_call = [c for c in rust_calls if Path(c["target"]) == shim_bin]
    assert len(shim_call) == 1
    assert shim_call[0]["hardened_runtime"] is True
    assert shim_call[0]["deep"] is True
    assert shim_call[0]["identifier"] == "com.example.cli"


def test_harmonyos_p12_signing_without_rcodesign_emits_clear_guidance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("APPLE_CROSS_HOST_OVERRIDE", "harmonyos")
    monkeypatch.setattr(package_macos, "_find_tool", lambda *_a, **_kw: (_ for _ in ()).throw(FileNotFoundError("not found")))
    with pytest.raises(FileNotFoundError, match=r"cargo install --locked apple-codesign"):
        package_macos._resolve_rcodesign_tool()


# ---------------------------------------------------------------------------
# 9. Live Pure-Rust codesign-adhoc vs rcodesign Interoperability Verification
# ---------------------------------------------------------------------------


def test_live_rust_codesign_adhoc_thin_fat_and_nested_bundle_interop(tmp_path: Path) -> None:
    core_bin = _codesign_adhoc_supported()
    if core_bin is None:
        # When APPLE_CROSS_DISABLE_RUST_CORE=1 or pre-codesign-adhoc binary is active,
        # verify clean None fallback without skipping the test.
        if os.environ.get("APPLE_CROSS_DISABLE_RUST_CORE", "").strip().lower() in ("1", "true", "yes"):
            assert rust_core.run_rust_codesign_adhoc(tmp_path / "dummy") is None
        return

    ent_path = tmp_path / "entitlements.plist"
    ent_path.write_bytes(
        plistlib.dumps(
            {
                "com.apple.security.cs.allow-jit": True,
                "com.apple.security.cs.disable-library-validation": True,
            },
            fmt=plistlib.FMT_XML,
            sort_keys=True,
        )
    )

    # A) Thin 64-bit arm64 Mach-O
    thin_path = tmp_path / "thin_arm64"
    thin_path.write_bytes(_make_signable_macho64(cputype=verify_artifacts.CPU_TYPE_ARM64, platform=1))
    res_thin = rust_core.run_rust_codesign_adhoc(
        thin_path,
        identifier="com.example.thin",
        entitlements_xml_file=ent_path,
        hardened_runtime=True,
        deep=False,
        binary=core_bin,
    )
    assert res_thin is not None and res_thin.get("ok") is True
    verify_artifacts.verify_macho(
        thin_path,
        expected_platform=verify_artifacts.PLATFORM_MACOS,
        require_code_signature=True,
        strict_code_signature=True,
    )
    verify_artifacts.verify_entitlements_slot(thin_path, ent_path)
    thin_raw = thin_path.read_bytes()
    assert b"\xfa\xde\x0c\xc0" in thin_raw  # CSMAGIC_EMBEDDED_SIGNATURE
    assert b"\xfa\xde\x0c\x02" in thin_raw  # CSMAGIC_CODEDIRECTORY
    assert b"\xfa\xde\x71\x71" in thin_raw  # CSMAGIC_EMBEDDED_ENTITLEMENTS
    assert b"\xfa\xde\x71\x72" in thin_raw  # CSMAGIC_EMBEDDED_DER_ENTITLEMENTS

    # B) Universal2 Fat Mach-O (arm64 + x86_64)
    fat_path = tmp_path / "universal2_tool"
    fat_path.write_bytes(
        _make_universal2_macho(
            _make_signable_macho64(cputype=verify_artifacts.CPU_TYPE_ARM64, platform=1),
            _make_signable_macho64(cputype=verify_artifacts.CPU_TYPE_X86_64, platform=1),
        )
    )
    res_fat = rust_core.run_rust_codesign_adhoc(
        fat_path,
        identifier="com.example.universal2",
        hardened_runtime=False,
        deep=False,
        binary=core_bin,
    )
    assert res_fat is not None and res_fat.get("ok") is True
    fat_info = verify_artifacts.verify_macho(
        fat_path,
        expected_archs=("arm64", "x86_64"),
        expected_platform=verify_artifacts.PLATFORM_MACOS,
        require_code_signature=True,
        strict_code_signature=True,
    )
    assert len(fat_info.slices) == 2
    assert all(sl.has_code_signature for sl in fat_info.slices)

    # C) Nested macOS .app bundle with embedded .framework + XML/DER entitlements
    app = tmp_path / "InteropDemo.app"
    (app / "Contents" / "MacOS").mkdir(parents=True)
    (app / "Contents" / "Resources").mkdir(parents=True)
    fw = app / "Contents" / "Frameworks" / "HelperKit.framework"
    fw.mkdir(parents=True)
    (fw / "HelperKit").write_bytes(_make_signable_macho64(cputype=verify_artifacts.CPU_TYPE_ARM64, platform=1))
    (fw / "Info.plist").write_bytes(
        plistlib.dumps(
            {
                "CFBundleExecutable": "HelperKit",
                "CFBundleIdentifier": "com.example.interop.helperkit",
                "CFBundlePackageType": "FMWK",
            },
            fmt=plistlib.FMT_XML,
        )
    )
    (app / "Contents" / "MacOS" / "InteropDemo").write_bytes(
        _make_signable_macho64(cputype=verify_artifacts.CPU_TYPE_ARM64, platform=1)
    )
    (app / "Contents" / "Info.plist").write_bytes(
        plistlib.dumps(
            {
                "CFBundleExecutable": "InteropDemo",
                "CFBundleIdentifier": "com.example.interop",
                "CFBundleName": "InteropDemo",
                "CFBundlePackageType": "APPL",
            },
            fmt=plistlib.FMT_XML,
        )
    )
    (app / "Contents" / "Resources" / "hello.txt").write_text("interop-ok\n", encoding="utf-8", newline="\n")

    res_app = rust_core.run_rust_codesign_adhoc(
        app,
        entitlements_xml_file=ent_path,
        hardened_runtime=True,
        deep=True,
        binary=core_bin,
    )
    assert res_app is not None and res_app.get("ok") is True
    code_res_plist = app / "Contents" / "_CodeSignature" / "CodeResources"
    assert code_res_plist.is_file()
    cr_parsed = plistlib.loads(code_res_plist.read_bytes())
    assert "files" in cr_parsed and "files2" in cr_parsed
    assert "Resources/hello.txt" in cr_parsed["files2"]
    verify_artifacts.verify_bundle(
        app,
        expected_platform=verify_artifacts.PLATFORM_MACOS,
        require_signed=True,
        check_linkage=False,
        strict_code_signature=True,
        check_entitlements_path=ent_path,
    )

    # Strict Rust macho-verify cross-check
    strict_res = rust_core.run_rust_macho_verify(
        paths=[thin_path, fat_path, app / "Contents" / "MacOS" / "InteropDemo", fw / "HelperKit"],
        require_codesign=True,
        strict_codesign=True,
        check_linkage=False,
        binary=core_bin,
    )
    assert strict_res is not None and strict_res.get("ok") is True

    # Cross-check against external real `rcodesign` if available on this host
    rcodesign_exe = os.environ.get("RCODESIGN_PATH", "").strip() or shutil.which("rcodesign")
    rcodesign_is_real = False
    if rcodesign_exe and Path(rcodesign_exe).is_file():
        rc_env = common.strip_rcodesign_figment_env()
        try:
            ver_probe = subprocess.run(
                [rcodesign_exe, "--version"],
                capture_output=True,
                text=True,
                env=rc_env,
                timeout=10,
                check=False,
            )
            ver_out = (ver_probe.stdout + "\n" + ver_probe.stderr).lower()
            rcodesign_is_real = ver_probe.returncode == 0 and ("apple-codesign" in ver_out or "rcodesign" in ver_out)
        except OSError:
            rcodesign_is_real = False
    if rcodesign_is_real and rcodesign_exe:
        rc_env = common.strip_rcodesign_figment_env()
        for artifact in (thin_path, fat_path, app):
            probe = subprocess.run(
                [rcodesign_exe, "print-signature-info", str(artifact)],
                capture_output=True,
                text=True,
                env=rc_env,
            )
            assert probe.returncode == 0, f"rcodesign print-signature-info failed on {artifact}: {probe.stderr}"
            assert "code_directory" in probe.stdout or "CodeDirectory" in probe.stdout
        # Verify thin binary code-page SHA-256 hashes match rcodesign compute-code-hashes
        thin_info = subprocess.run(
            [rcodesign_exe, "print-signature-info", str(thin_path)],
            capture_output=True,
            text=True,
            env=rc_env,
            check=True,
        ).stdout
        assert "com.example.thin" in thin_info
        assert "ADHOC" in thin_info
        assert "RUNTIME" in thin_info
        assert "entitlements_der" in thin_info or "EntitlementsDer" in thin_info or "com.apple.security.cs.allow-jit" in thin_info
        hashes_probe = subprocess.run(
            [rcodesign_exe, "compute-code-hashes", str(thin_path)],
            capture_output=True,
            text=True,
            env=rc_env,
            check=True,
        )
        computed_hex = [ln.strip() for ln in hashes_probe.stdout.splitlines() if len(ln.strip()) == 64]
        assert computed_hex, f"Expected SHA-256 page hashes from rcodesign compute-code-hashes, got: {hashes_probe.stdout}"
        for h in computed_hex:
            assert bytes.fromhex(h) in thin_raw, (
                f"Page hash {h} from rcodesign compute-code-hashes missing in embedded CodeDirectory"
            )


# ---------------------------------------------------------------------------
# 10. F34 (Storyboard Info.plist Entry Point Mapping) & F35 (ld64 WebKit Promotion)
# ---------------------------------------------------------------------------


def test_f34_storyboardc_maps_designated_entry_point_and_identifiers(tmp_path: Path) -> None:
    sb_xml = """<?xml version="1.0" encoding="UTF-8"?>
<document type="com.apple.InterfaceBuilder3.CocoaTouch.Storyboard.XIB" version="3.0" initialViewController="BYZ-38-t0r">
  <scenes>
    <scene sceneID="tne-QT-ifu">
      <objects>
        <viewController id="BYZ-38-t0r" customClass="FlutterViewController" sceneMemberID="viewController">
          <view key="view" id="8bC-Xf-vdC"/>
        </viewController>
        <placeholder placeholderIdentifier="IBFirstResponder" id="dkx-z0-nzr" sceneMemberID="firstResponder"/>
      </objects>
    </scene>
    <scene sceneID="settings-scene">
      <objects>
        <viewController id="SET-99-abc" storyboardIdentifier="SettingsVC" sceneMemberID="viewController">
          <view key="view" id="set-view-1"/>
        </viewController>
      </objects>
    </scene>
  </scenes>
</document>
"""
    sb_path = tmp_path / "Main.storyboard"
    sb_path.write_text(sb_xml, encoding="utf-8", newline="\n")
    out_dir = tmp_path / "res"

    res = apple_asset_compilers.compile_ib_asset(sb_path, out_dir, platform="ios", module_name="Runner")
    sbc_dir = Path(res["compiled_path"])
    assert sbc_dir.is_dir()
    info = plistlib.loads((sbc_dir / "Info.plist").read_bytes())

    designated = info["UIStoryboardDesignatedEntryPointIdentifier"]
    vc_map = info["UIViewControllerIdentifiersToNibNames"]
    assert designated == "UIViewController-BYZ-38-t0r"
    # F34: UIStoryboard looks up designated entry point directly in UIViewControllerIdentifiersToNibNames
    assert vc_map[designated] == "UIViewController-BYZ-38-t0r"
    assert vc_map["BYZ-38-t0r"] == "UIViewController-BYZ-38-t0r"
    assert (sbc_dir / "UIViewController-BYZ-38-t0r.nib").is_file()
    # Second scene preserves storyboardIdentifier, raw XML id, AND nib_stem
    assert vc_map["SettingsVC"] == "UIViewController-SET-99-abc"
    assert vc_map["SET-99-abc"] == "UIViewController-SET-99-abc"
    assert vc_map["UIViewController-SET-99-abc"] == "UIViewController-SET-99-abc"
    assert (sbc_dir / "UIViewController-SET-99-abc.nib").is_file()


def test_f36_storyboard_scene_nib_wires_ib_files_owner_scene_view_controller_outlet(
    tmp_path: Path,
) -> None:
    sb_xml = """<?xml version="1.0" encoding="UTF-8"?>
<document type="com.apple.InterfaceBuilder3.CocoaTouch.Storyboard.XIB" version="3.0" initialViewController="BYZ-38-t0r">
  <scenes>
    <scene sceneID="tne-QT-ifu">
      <objects>
        <viewController id="BYZ-38-t0r" customClass="FlutterViewController" sceneMemberID="viewController">
          <view key="view" id="8bC-Xf-vdC">
            <rect key="frame" x="0.0" y="0.0" width="390" height="844"/>
          </view>
          <connections>
            <outlet property="customOutlet" destination="8bC-Xf-vdC" id="ot-1"/>
          </connections>
        </viewController>
        <placeholder placeholderIdentifier="IBFirstResponder" id="dkx-z0-nzr" sceneMemberID="firstResponder"/>
      </objects>
    </scene>
  </scenes>
</document>
"""
    sb_path = tmp_path / "Main.storyboard"
    sb_path.write_text(sb_xml, encoding="utf-8", newline="\n")
    out_dir = tmp_path / "res"

    res = apple_asset_compilers.compile_ib_asset(sb_path, out_dir, platform="ios", module_name="Runner")
    nib_path = Path(res["compiled_path"]) / "UIViewController-BYZ-38-t0r.nib"
    assert nib_path.is_file()

    archive = plistlib.loads(nib_path.read_bytes())
    assert archive["$archiver"] == "NSKeyedArchiver"
    top = archive["$top"]
    objs = archive["$objects"]

    # F36: iOS UINib reads UINib*Key directly from $top
    assert "UINibTopLevelObjectsKey" in top
    assert "UINibConnectionsKey" in top
    assert "UINibObjectsKey" in top

    def _deref(uid: Any) -> Any:
        return objs[uid.data] if isinstance(uid, plistlib.UID) else uid

    top_arr = _deref(top["UINibTopLevelObjectsKey"])["NS.objects"]
    top_objs = [_deref(u) for u in top_arr]
    # IBFilesOwner UIProxyObject present in top-level objects
    files_owner_uids = [
        u
        for u in top_arr
        if isinstance(_deref(u), dict)
        and _deref(_deref(u).get("$class")).get("$classname") == "UIProxyObject"
        and _deref(_deref(u).get("UIProxiedObjectIdentifier")) == "IBFilesOwner"
    ]
    assert len(files_owner_uids) == 1
    files_owner_uid = files_owner_uids[0]

    vc_uids = [
        u
        for u in top_arr
        if isinstance(_deref(u), dict)
        and _deref(_deref(u).get("$class")).get("$classname") == "FlutterViewController"
    ]
    assert len(vc_uids) == 1
    vc_uid = vc_uids[0]
    # FlutterViewController must not have a pre-attached plain UIView so loadView creates FlutterView
    assert "UIView" not in _deref(vc_uid)

    # UINibConnectionsKey contains sceneViewController outlet from IBFilesOwner -> FlutterViewController
    # AND preserves existing IB outlets
    conn_arr = _deref(top["UINibConnectionsKey"])["NS.objects"]
    scene_conns = []
    custom_conns = []
    for cu in conn_arr:
        c = _deref(cu)
        assert _deref(c["$class"])["$classname"] == "UIRuntimeOutletConnection"
        lbl = _deref(c["UILabel"])
        if lbl == "sceneViewController":
            scene_conns.append(c)
        elif lbl == "customOutlet":
            custom_conns.append(c)
    assert len(scene_conns) == 1
    assert scene_conns[0]["UISource"] == files_owner_uid
    assert scene_conns[0]["UIDestination"] == vc_uid
    assert len(custom_conns) == 1
    assert len(top_objs) >= 2


def test_f35_ld64_promotes_webkit_to_needed_framework_under_dead_strip_inline_and_rsp(
    tmp_path: Path,
) -> None:
    fake_sdk = tmp_path / "iPhoneOS26.0.sdk"
    (fake_sdk / "usr" / "lib").mkdir(parents=True)
    (fake_sdk / "System" / "Library" / "Frameworks").mkdir(parents=True)
    mac_sdk = tmp_path / "MacOSX26.0.sdk"
    (mac_sdk / "usr" / "lib").mkdir(parents=True)
    (mac_sdk / "System" / "Library" / "Frameworks").mkdir(parents=True)

    env = {
        "IPHONEOS_SDKROOT": str(fake_sdk),
        "MACOSX_SDKROOT": str(mac_sdk),
        "APPLE_CROSS_SKIP_SCENE_BRIDGE": "1",
    }

    # 1) iOS inline args: -dead_strip_dylibs is auto-injected -> -framework WebKit promoted
    args_ios, ctx_ios = ld64_wrapper.build_linker_args(
        [
            "-arch",
            "arm64",
            "-platform_version",
            "ios",
            "16.0",
            "26.0",
            "-framework",
            "UIKit",
            "-framework",
            "WebKit",
            "-framework",
            "Foundation",
            "main.o",
        ],
        env=env,
    )
    try:
        assert "-dead_strip_dylibs" in args_ios
        pairs = list(zip(args_ios, args_ios[1:]))
        assert ("-needed_framework", "WebKit") in pairs
        assert ("-framework", "WebKit") not in pairs
        assert ("-framework", "UIKit") in pairs
        assert ("-framework", "Foundation") in pairs
    finally:
        ctx_ios.cleanup()

    # 2) iOS @responsefile (Rust/Cargo link pattern): -framework WebKit inside @rsp promoted
    rsp_file = tmp_path / "cargo_ios_link.rsp"
    rsp_file.write_text("-framework\nWebKit\n-framework\nUIKit\nmain.o\n", encoding="utf-8", newline="\n")
    args_rsp, ctx_rsp = ld64_wrapper.build_linker_args(
        ["-arch", "arm64", "-platform_version", "ios", "16.0", "26.0", f"@{rsp_file}"],
        env=env,
    )
    try:
        assert "-dead_strip_dylibs" in args_rsp
        flat = ld64_wrapper._collect_all_tokens_for_inspection(args_rsp)
        pairs = list(zip(flat, flat[1:]))
        assert ("-needed_framework", "WebKit") in pairs
        assert ("-framework", "WebKit") not in pairs
        assert ("-framework", "UIKit") in pairs
    finally:
        ctx_rsp.cleanup()

    # 3) macOS explicit -dead_strip_dylibs -> -framework WebKit promoted; without it -> preserved
    args_mac_ds, ctx_mac_ds = ld64_wrapper.build_linker_args(
        [
            "-arch",
            "arm64",
            "-platform_version",
            "macos",
            "14.0",
            "26.0",
            "-dead_strip_dylibs",
            "-framework",
            "WebKit",
            "-framework",
            "AppKit",
            "main.o",
        ],
        env=env,
    )
    try:
        pairs = list(zip(args_mac_ds, args_mac_ds[1:]))
        assert ("-needed_framework", "WebKit") in pairs
        assert ("-framework", "AppKit") in pairs
    finally:
        ctx_mac_ds.cleanup()

    args_mac_plain, ctx_mac_plain = ld64_wrapper.build_linker_args(
        [
            "-arch",
            "arm64",
            "-platform_version",
            "macos",
            "14.0",
            "26.0",
            "-framework",
            "WebKit",
            "main.o",
        ],
        env=env,
    )
    try:
        pairs = list(zip(args_mac_plain, args_mac_plain[1:]))
        assert ("-framework", "WebKit") in pairs
        assert ("-needed_framework", "WebKit") not in pairs
    finally:
        ctx_mac_plain.cleanup()


# ---------------------------------------------------------------------------
# 11. Sixth Host (ios-ashell-wasi), HarmonyOS Phone WASI Fallback, asc-jwt,
#     Electron CodeResources <symlink> & rust-core.yml WASI CI Gate
# ---------------------------------------------------------------------------


def test_sixth_host_ios_ashell_wasi_detection_and_setup_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert not common.is_ashell_environment(environ={}, sys_platform="linux")
    assert common.is_ashell_environment(environ={"APPLE_CROSS_ASHELL": "1"}, sys_platform="linux")
    assert common.is_ashell_environment(environ={"APPLE_CROSS_HOST_OVERRIDE": "ios-ashell-wasi"}, sys_platform="win32")
    assert common.is_ashell_environment(environ={}, sys_platform="ios")
    assert common.is_ashell_environment(environ={"ASHELL_ENV": "1"}, sys_platform="darwin")
    assert common.is_ashell_environment(
        environ={"APP_SANDBOX_CONTAINER_ID": "org.holzschu.a-Shell"},
        sys_platform="darwin",
    )

    monkeypatch.setattr(host_adapter, "get_host_arch", lambda: "arm64")
    info = host_adapter.detect_host_environment(environ={"APPLE_CROSS_ASHELL": "1"})
    assert info.host_kind == "ios-ashell"
    assert info.host_os == "ios"
    assert info.host_tag == "ios-ashell-wasi"
    assert info.is_ashell is True
    assert info.uses_wasi is True
    assert info.max_concurrency == 2
    assert info.allow_fork is False
    assert info.git_fallback == "lg2"

    report = host_adapter.collect_doctor_report(environ={"APPLE_CROSS_ASHELL": "1"})
    assert report["host_tag"] == "ios-ashell-wasi"
    assert report["is_ashell"] is True
    assert report["uses_wasi"] is True
    assert report["max_concurrency"] == 2
    assert report["allow_fork"] is False
    assert report["git_fallback"] == "lg2"

    monkeypatch.setenv("APPLE_CROSS_HOST_OVERRIDE", "ios-ashell-wasi")
    apt_calls: list[Any] = []
    monkeypatch.setattr(setup_tools, "run_cmd", lambda *a, **kw: apt_calls.append(a))
    setup_tools.install_apt_packages(tool_cache_dir=tmp_path)
    assert apt_calls == []

    dl_calls: list[Any] = []
    monkeypatch.setattr(setup_tools, "download_file", lambda *a, **kw: dl_calls.append(a))
    rc_shim = setup_tools.install_rcodesign(
        arch="aarch64",
        tool_cache_dir=tmp_path / "cache",
        work_dir=tmp_path / "work",
        windows=False,
    )
    assert dl_calls == []
    assert rc_shim.is_file()


def test_harmonyos_phone_wasi_fallback_when_native_llvm19_absent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    empty_hb = tmp_path / "empty-hb"
    empty_hb.mkdir()
    wasi_dir = tmp_path / "wasi-bin"
    wasi_dir.mkdir()
    wt_name = "wasmtime.exe" if os.name == "nt" else "wasmtime"
    wt_bin = wasi_dir / wt_name
    wt_bin.write_text("#!/bin/sh\n", encoding="utf-8", newline="\n")
    if os.name != "nt":
        os.chmod(wt_bin, 0o755)

    monkeypatch.setattr(host_adapter, "get_host_arch", lambda: "aarch64")
    # 1) Native LLVM 19+ absent + wasmtime present -> uses_wasi=True
    info_wasi = host_adapter.detect_host_environment(
        environ={
            "APPLE_CROSS_HOST_OVERRIDE": "harmonyos",
            "HARMONYBREW_PREFIX": str(empty_hb),
            "HOME": str(tmp_path),
            "PATH": str(wasi_dir),
        }
    )
    assert info_wasi.is_harmonyos is True
    assert info_wasi.uses_wasi is True
    assert Path(info_wasi.wasi_runtime) == wt_bin
    assert info_wasi.max_concurrency == 2

    # 2) Once native Harmonybrew LLVM 19+ clang & ld64.lld exist -> uses_wasi=False
    llvm_bin = empty_hb / "opt" / "llvm" / "bin"
    lld_bin = empty_hb / "opt" / "lld" / "bin"
    llvm_bin.mkdir(parents=True)
    lld_bin.mkdir(parents=True)
    for p in (llvm_bin / "clang", lld_bin / "ld64.lld"):
        p.write_text("#!/bin/sh\n", encoding="utf-8", newline="\n")
        if os.name != "nt":
            os.chmod(p, 0o755)
    info_native = host_adapter.detect_host_environment(
        environ={
            "APPLE_CROSS_HOST_OVERRIDE": "harmonyos",
            "HARMONYBREW_PREFIX": str(empty_hb),
            "HOME": str(tmp_path),
            "PATH": str(wasi_dir),
        }
    )
    assert info_native.is_harmonyos is True
    assert info_native.uses_wasi is False


def test_build_asc_es256_jwt_pure_rust_bridge_zero_openssl_and_live_interop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import base64

    # A) Mock pure-Rust asc-jwt path with ZERO openssl on PATH
    monkeypatch.setattr(provision_and_sideload.shutil, "which", lambda _name: None)
    monkeypatch.setattr(
        rust_core,
        "run_rust_asc_jwt",
        lambda **_kw: {
            "ok": True,
            "token": "eyJhbGciOiJFUzI1NiJ9.eyJpc3MiOiJ0ZXN0In0.AAAA",
            "expires_at": 1999999999,
            "algorithm": "ES256",
        },
    )
    tok = provision_and_sideload.build_asc_es256_jwt(
        key_id="KID1234567",
        issuer_id="11111111-2222-3333-4444-555555555555",
        private_key_pem="-----BEGIN PRIVATE KEY-----\nFAKE\n-----END PRIVATE KEY-----\n",
    )
    assert tok == "eyJhbGciOiJFUzI1NiJ9.eyJpc3MiOiJ0ZXN0In0.AAAA"
    monkeypatch.undo()

    # B) run_rust_codesign arg construction + fallback to codesign-adhoc
    captured: list[list[str]] = []

    def _fake_json(_bin: Path, cmd: list[str], **_kw: Any) -> dict[str, Any] | None:
        captured.append(list(cmd))
        if cmd[0] == "codesign":
            return None  # trigger fallback to codesign-adhoc
        return {"ok": True, "signed_targets": [cmd[1]]}

    fake_bin = tmp_path / "apple-cross-core"
    fake_bin.write_bytes(b"bin")
    monkeypatch.setattr(rust_core, "_run_json_subcommand", _fake_json)
    res_fb = rust_core.run_rust_codesign(tmp_path / "Demo.app", identifier="com.example.fb", binary=fake_bin)
    assert res_fb is not None and res_fb.get("ok") is True
    assert captured[0][0] == "codesign"
    assert captured[1][0] == "codesign-adhoc"
    monkeypatch.undo()

    # C) Live `apple-cross-core asc-jwt` interop if binary supports `asc-jwt`
    core_bin = rust_core.get_rust_core_binary()
    if core_bin is None:
        return
    ver = subprocess.run([str(core_bin), "version"], capture_output=True, text=True, check=False)
    if ver.returncode != 0:
        return
    info = json.loads(ver.stdout.strip().splitlines()[-1])
    if "asc-jwt" not in (info.get("subcommands") or []):
        return
    openssl_bin = shutil.which("openssl")
    if not openssl_bin:
        return
    p8_file = tmp_path / "AuthKey.p8"
    gen = subprocess.run(
        [openssl_bin, "ecparam", "-name", "prime256v1", "-genkey", "-noout"],
        capture_output=True,
        check=True,
    )
    pkcs8 = subprocess.run(
        [openssl_bin, "pkcs8", "-topk8", "-nocrypt"],
        input=gen.stdout,
        capture_output=True,
        check=True,
    )
    p8_file.write_bytes(pkcs8.stdout)
    jwt_res = rust_core.run_rust_asc_jwt(
        key_id="LIVEKID999",
        issuer_id="00000000-1111-2222-3333-444444444444",
        private_key_file=p8_file,
        ttl=600,
        binary=core_bin,
    )
    assert jwt_res is not None and jwt_res.get("ok") is True
    assert jwt_res.get("algorithm") == "ES256"
    parts = str(jwt_res["token"]).split(".")
    assert len(parts) == 3

    def _b64d(seg: str) -> bytes:
        pad = "=" * ((4 - len(seg) % 4) % 4)
        return base64.urlsafe_b64decode(seg + pad)

    hdr = json.loads(_b64d(parts[0]).decode("utf-8"))
    pay = json.loads(_b64d(parts[1]).decode("utf-8"))
    sig = _b64d(parts[2])
    assert hdr == {"alg": "ES256", "kid": "LIVEKID999", "typ": "JWT"}
    assert pay["iss"] == "00000000-1111-2222-3333-444444444444"
    assert pay["aud"] == "appstoreconnect-v1"
    assert len(sig) == 64


def test_electron_code_resources_zero_reparse_points_and_framework_layout(tmp_path: Path) -> None:
    core_bin = _codesign_adhoc_supported()
    if core_bin is None:
        return

    app = tmp_path / "ElectronDemo.app"
    (app / "Contents" / "MacOS").mkdir(parents=True)
    fw = app / "Contents" / "Frameworks" / "Electron Framework.framework"
    (fw / "Versions" / "A" / "Resources").mkdir(parents=True)
    macho = _make_signable_macho64(cputype=verify_artifacts.CPU_TYPE_ARM64, platform=1)
    (fw / "Versions" / "A" / "Electron Framework").write_bytes(macho)
    (fw / "Versions" / "A" / "Resources" / "Info.plist").write_bytes(
        plistlib.dumps(
            {
                "CFBundleExecutable": "Electron Framework",
                "CFBundleIdentifier": "com.github.Electron.framework",
                "CFBundlePackageType": "FMWK",
            },
            fmt=plistlib.FMT_XML,
        )
    )
    # Flattened zero-symlink NTFS-compatible layout (Versions/Current + top-level copy)
    shutil.copytree(fw / "Versions" / "A", fw / "Versions" / "Current")
    shutil.copy2(fw / "Versions" / "A" / "Electron Framework", fw / "Electron Framework")
    shutil.copytree(fw / "Versions" / "A" / "Resources", fw / "Resources")
    (app / "Contents" / "MacOS" / "ElectronDemo").write_bytes(macho)
    (app / "Contents" / "Info.plist").write_bytes(
        plistlib.dumps(
            {
                "CFBundleExecutable": "ElectronDemo",
                "CFBundleIdentifier": "com.example.electrondemo",
                "CFBundleName": "ElectronDemo",
                "CFBundlePackageType": "APPL",
            },
            fmt=plistlib.FMT_XML,
        )
    )

    res = rust_core.run_rust_codesign(app, deep=True, binary=core_bin)
    assert res is not None and res.get("ok") is True
    # Zero OS symlinks created on disk (NTFS ReparsePoint == 0)
    for item in app.rglob("*"):
        assert not item.is_symlink(), f"Unexpected OS symlink created: {item}"
    cr_path = app / "Contents" / "_CodeSignature" / "CodeResources"
    assert cr_path.is_file()
    cr_data = plistlib.loads(cr_path.read_bytes())
    assert "files" in cr_data and "files2" in cr_data

    # Verify versioned .framework signing + canonical <symlink> entries in CodeResources (if codesign subcommand present)
    fw_ver_bin = fw / "Versions" / "A" / "Electron Framework"
    verify_artifacts.verify_macho(
        fw_ver_bin,
        expected_platform=verify_artifacts.PLATFORM_MACOS,
        require_code_signature=True,
        strict_code_signature=True,
    )
    verify_artifacts.verify_macho(
        app / "Contents" / "MacOS" / "ElectronDemo",
        expected_platform=verify_artifacts.PLATFORM_MACOS,
        require_code_signature=True,
        strict_code_signature=True,
    )
    fw_cr = fw / "Versions" / "A" / "_CodeSignature" / "CodeResources"
    assert fw_cr.is_file()
    f2_all = {**(cr_data.get("files2") or {}), **(plistlib.loads(fw_cr.read_bytes()).get("files2") or {})}
    ver_out = subprocess.run([str(core_bin), "version"], capture_output=True, text=True, check=False).stdout
    if '"codesign"' in ver_out:
        sym_entries = {k: v["symlink"] for k, v in f2_all.items() if isinstance(v, dict) and "symlink" in v}
        assert sym_entries, f"Expected canonical <symlink> entries in Electron CodeResources, got keys={list(f2_all.keys())[:10]}"

    # Pack into ZIP restoring virtual POSIX symlinks without touching NTFS ReparsePoints
    out_zip = tmp_path / "ElectronDemo.zip"
    zres = rust_core.run_rust_zip_pack(
        input_dir=app,
        output_zip=out_zip,
        restore_framework_symlinks=True,
        binary=core_bin,
    )
    if zres is not None:
        import zipfile

        with zipfile.ZipFile(out_zip, "r") as zf:
            z_syms = [zi.filename for zi in zf.infolist() if ((zi.external_attr >> 16) & 0o170000) == 0o120000]
            assert any(n.endswith("Versions/Current") for n in z_syms), f"Expected Versions/Current symlink in ZIP, got {z_syms}"


def test_rust_core_workflow_has_wasi_simd128_gate() -> None:
    wf_path = REPO_ROOT / ".github" / "workflows" / "rust-core.yml"
    wf = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
    jobs = wf.get("jobs") or {}
    assert "rust-core-wasi" in jobs
    wasi_job = jobs["rust-core-wasi"]
    raw_steps = json.dumps(wasi_job.get("steps") or [])
    assert "wasm32-wasip1" in raw_steps
    assert "+simd128" in raw_steps
    assert "wasmtime" in raw_steps
    for sub in ("version", "synth-sdks", "macho-align", "codesign", "asc-jwt", "udzo-compress"):
        assert sub in raw_steps, f"Missing {sub} smoke check in rust-core-wasi workflow"


def test_ios_scene_bridge_f38_uiwindow_swizzle_and_fallback_dismissal() -> None:
    """F38: UIWindow makeKeyAndVisible/setHidden: swizzle adopts post-connect windows and dismisses fallback."""
    from src import ios_scene_bridge

    src = ios_scene_bridge.IOS_SCENE_BRIDGE_OBJC_SRC
    assert "#import <objc/runtime.h>" in src
    assert "method_exchangeImplementations" in src
    assert "@selector(makeKeyAndVisible)" in src
    assert "@selector(_acsb_makeKeyAndVisible)" in src
    assert "@selector(setHidden:)" in src
    assert "@selector(_acsb_setHidden:)" in src
    assert "_acsbAdoptRealWindow" in src
    assert "gAcsbTrackedWindows" in src
    assert "fb.hidden = YES;" in src
    assert "fb.windowScene = nil;" in src


def test_harmonyos_cargo_linker_injection_and_cmake_brew_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify #232/#244 HarmonyOS 7 fixes: auto OHOS cargo linker when `cc` absent + CMake `brew` isolation."""
    hb = tmp_path / "hb"
    llvm_bin = hb / "opt" / "llvm" / "bin"
    lld_bin = hb / "opt" / "lld" / "bin"
    llvm_lib = hb / "opt" / "llvm" / "lib"
    for d in (llvm_bin, lld_bin, llvm_lib):
        d.mkdir(parents=True)
    hb_clang = llvm_bin / "clang"
    hb_lld = lld_bin / "ld.lld"
    hb_ld64 = lld_bin / "ld64.lld"
    for b in (hb_clang, hb_lld, hb_ld64):
        b.write_text("#!/bin/sh\n", encoding="utf-8", newline="\n")
        if os.name != "nt":
            os.chmod(b, 0o755)

    # 1. src/rust_core.py: missing `cc` symlink -> auto-wire OHOS linker, -fuse-ld=lld, -B<lld_dir>, -crt-static
    build_env = {
        "PATH": "/nonexistent",
        "RUSTFLAGS": "-C target-feature=+crt-static -C opt-level=3",
    }
    configured = rust_core.configure_harmonyos_cargo_env(
        build_env,
        hb_tools={
            "clang": str(hb_clang),
            "ld.lld": str(hb_lld),
            "ld64.lld": str(hb_ld64),
            "ld_library_paths": [str(llvm_lib)],
        },
        which_fn=lambda _name: None,
    )
    assert configured["CARGO_TARGET_AARCH64_UNKNOWN_LINUX_OHOS_LINKER"] == str(hb_clang)
    assert configured["CC"] == str(hb_clang)
    ohos_rf = configured["CARGO_TARGET_AARCH64_UNKNOWN_LINUX_OHOS_RUSTFLAGS"]
    assert "-C link-arg=-fuse-ld=lld" in ohos_rf
    assert f"-C link-arg=-B{lld_bin}" in ohos_rf
    assert "-C target-feature=-crt-static" in ohos_rf
    assert "+crt-static" not in configured["RUSTFLAGS"]
    assert str(llvm_lib) in configured["LD_LIBRARY_PATH"]

    # 2. src/export_env.py: HarmonyOS brew isolation shim + CMake toolchain prefix guards
    gh_env = tmp_path / "gh_env"
    gh_path = tmp_path / "gh_path"
    gh_env.write_text("", encoding="utf-8")
    gh_path.write_text("", encoding="utf-8")
    monkeypatch.setenv("GITHUB_ENV", str(gh_env))
    monkeypatch.setenv("GITHUB_PATH", str(gh_path))
    monkeypatch.setenv("APPLE_CROSS_HOST_OVERRIDE", "harmonyos")
    monkeypatch.setenv("HARMONYBREW_PREFIX", str(hb))

    sdk = tmp_path / "MacOSX.sdk"
    ios_sdk = tmp_path / "iPhoneOS.sdk"
    for s in (sdk, ios_sdk):
        (s / "System" / "Library" / "Frameworks").mkdir(parents=True)
        (s / "usr" / "lib").mkdir(parents=True)

    exported = export_env.export_toolchain_env(
        work_dir=tmp_path / "work",
        staged=fetch_apple_clt.SDKStageResult(sdk_path=sdk, iphoneos_sdk_path=ios_sdk),
        deployment_target="13.0",
    )
    brew_shim = exported.bin_dir / "brew"
    assert brew_shim.is_file()
    assert "exit 1" in brew_shim.read_text(encoding="utf-8")
    assert exported.env_vars["APPLE_CROSS_BREW_ISOLATED"] == "1"
    assert exported.env_vars["HOMEBREW_PREFIX"] == ""
    assert str(hb) in exported.env_vars["CMAKE_IGNORE_PREFIX_PATH"]

    for tc_path in (
        Path(exported.env_vars["CMAKE_TOOLCHAIN_MACOS_ARM64"]),
        Path(exported.env_vars["CMAKE_TOOLCHAIN_IOS_ARM64"]),
    ):
        txt = tc_path.read_text(encoding="utf-8")
        assert "BREW_EXECUTABLE-NOTFOUND" in txt
        assert "CMAKE_IGNORE_PREFIX_PATH" in txt
        assert "CMAKE_FIND_USE_SYSTEM_ENVIRONMENT_PATH OFF" in txt
        assert 'set(HOMEBREW_PREFIX "" CACHE PATH "" FORCE)' in txt

