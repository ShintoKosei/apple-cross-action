"""Comprehensive unit and integration tests for v1.4.0 HostAdapter (Windows Native & Android Termux),
PE32+ .exe shims, @response.rsp spilling, non-admin flattened SDKs, iDroid staging, and README hygiene.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.common import find_llvm_tool, resolve_local_cache_dir
from src.export_env import export_toolchain_env
from src.fetch_apple_clt import CpioEntry, SDKStageResult, _safe_write_entry
from src.host_adapter import (
    DeferredSymlinkQueue,
    build_win64_pe_shim_exe,
    can_create_symlinks,
    configure_host_tls,
    detect_host_environment,
    discover_host_swift_toolchain,
    discover_termux_tools,
    discover_windows_tools,
    execute_cross_driver,
    is_android_fuse_path,
    maybe_spill_response_file,
    parse_pe32plus_shim_metadata,
    posix_bash_shebang,
    stage_ipa_for_local_idroid,
    write_windows_native_wrapper_bundle,
)
from src.local_cli import build_local_build_env
from src.local_cli import main as local_cli_main
from src.local_cli import render_env_exports
from src.package_ios import sign_ios_app_bundle
from src.package_macos import SigningConfig, sign_app_bundle
from src.setup_tools import (
    RCODESIGN_WINDOWS_SHA256,
    RCODESIGN_WINDOWS_URLS,
    install_apt_packages,
    install_rcodesign,
    install_swift_toolchain,
)
from src.synthesize_ios_sdk import _SYNTH_MARKER, synthesize_ios_sdk
from src.xcodeproj_builder import _resolve_swift_module_cache


@pytest.fixture(autouse=True)
def _isolate_github_runner_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent unit tests from writing fake paths/env vars into live CI runner files."""
    for var in ("GITHUB_ENV", "GITHUB_PATH", "GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY"):
        monkeypatch.delenv(var, raising=False)


def test_detect_host_environment_four_hosts(tmp_path: Path) -> None:
    no_interop = tmp_path / "no-wsl-interop"
    no_proc = tmp_path / "no-proc-ver"

    linux_host = detect_host_environment(
        {},
        os_name="posix",
        sys_platform="linux",
        interop_path=no_interop,
        proc_version_path=no_proc,
    )
    assert linux_host.host_kind == "linux"
    assert not linux_host.is_windows and not linux_host.is_wsl and not linux_host.is_termux
    assert posix_bash_shebang(linux_host) == "#!/usr/bin/env bash"

    wsl_host = detect_host_environment(
        {"WSL_DISTRO_NAME": "Ubuntu-24.04"},
        os_name="posix",
        sys_platform="linux",
        interop_path=no_interop,
        proc_version_path=no_proc,
    )
    assert wsl_host.host_kind == "wsl2"
    assert wsl_host.is_wsl

    win_host = detect_host_environment(
        {},
        os_name="nt",
        sys_platform="win32",
        interop_path=no_interop,
        proc_version_path=no_proc,
    )
    assert win_host.host_kind == "windows"
    assert win_host.is_windows and win_host.exe_suffix == ".exe"

    termux_prefix = tmp_path / "data" / "data" / "com.termux" / "files" / "usr"
    (termux_prefix / "bin").mkdir(parents=True)
    (termux_prefix / "etc" / "tls").mkdir(parents=True)
    fake_bash = termux_prefix / "bin" / "bash"
    fake_bash.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_bash.chmod(0o755)
    cert_pem = termux_prefix / "etc" / "tls" / "cert.pem"
    cert_pem.write_text("-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n", encoding="utf-8")

    termux_env = {"TERMUX_VERSION": "0.119.1", "PREFIX": str(termux_prefix)}
    termux_host = detect_host_environment(
        termux_env,
        os_name="posix",
        sys_platform="linux",
        interop_path=no_interop,
        proc_version_path=no_proc,
    )
    assert termux_host.host_kind == "android-termux"
    assert termux_host.is_termux
    assert termux_host.tls_ca_bundle == cert_pem
    assert posix_bash_shebang(termux_host) == f"#!{fake_bash}"


def test_win64_pe32plus_shim_exe_structure_determinism_and_llvm_objdump(tmp_path: Path) -> None:
    py_path = r"C:\Program Files\Python312\python.exe"
    drv_path = r"C:\Work\dev\.cache\macos-cross\env\bin\.ios-arm64-clang-driver.py"

    exe_a = build_win64_pe_shim_exe(py_path, drv_path, extra_args=("--flag",))
    exe_b = build_win64_pe_shim_exe(py_path, drv_path, extra_args=("--flag",))
    assert exe_a == exe_b, "PE32+ shim generation must be 100% deterministic"
    assert len(exe_a) <= 4096

    meta = parse_pe32plus_shim_metadata(exe_a)
    assert meta["machine"] == 0x8664  # IMAGE_FILE_MACHINE_AMD64
    assert meta["magic"] == 0x020B  # PE32+
    assert meta["subsystem"] == 3  # IMAGE_SUBSYSTEM_WINDOWS_CUI
    assert (meta["dll_characteristics"] & 0x0140) == 0x0140  # DYNAMIC_BASE | NX_COMPAT
    assert meta["dll_name"] == "KERNEL32.dll"
    assert meta["imports"] == [
        "GetCommandLineW",
        "CreateProcessW",
        "WaitForSingleObject",
        "GetExitCodeProcess",
        "ExitProcess",
    ]
    assert f'"{py_path}" {drv_path} --flag ' == meta["embedded_prefix"]

    objdump = find_llvm_tool("llvm-objdump") or shutil.which("llvm-objdump")
    if objdump:
        exe_file = tmp_path / "ios-arm64-clang.exe"
        exe_file.write_bytes(exe_a)
        proc = subprocess.run(
            [objdump, "-h", "-p", "-d", str(exe_file)],
            capture_output=True,
            text=True,
            check=True,
        )
        assert "file format coff-x86-64" in proc.stdout
        assert "Magic                   020b" in proc.stdout
        assert "DLL Name: KERNEL32.dll" in proc.stdout
        assert "CreateProcessW" in proc.stdout
        assert "callq" in proc.stdout


def test_non_admin_windows_zero_symlink_sdk_extraction_and_ios_synthesis(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _deny_symlink(*_args: object, **_kwargs: object) -> None:
        raise OSError(1314, "A required privilege is not held by the client")

    monkeypatch.setattr("os.symlink", _deny_symlink)
    assert can_create_symlinks(tmp_path) is False

    sdk_root = tmp_path / "MacOSX27.3.sdk"
    sdk_root.mkdir(parents=True)
    (sdk_root / "SDKSettings.json").write_text('{"Version":"27.3"}\n', encoding="utf-8")

    # Simulate Apple CPIO stream where top-level framework symlinks appear BEFORE Versions/A payload!
    deferred = DeferredSymlinkQueue()
    entries = [
        # 1. Symlinks arrive BEFORE target files exist
        CpioEntry(
            name="System/Library/Frameworks/Foundation.framework/Headers",
            mode=0o120777,
            size=24,
            data=b"Versions/Current/Headers",
        ),
        CpioEntry(
            name="System/Library/Frameworks/Foundation.framework/Foundation.tbd",
            mode=0o120777,
            size=31,
            data=b"Versions/Current/Foundation.tbd",
        ),
        CpioEntry(
            name="System/Library/Frameworks/Foundation.framework/Versions/Current",
            mode=0o120777,
            size=1,
            data=b"A",
        ),
        # 2. Actual regular files arrive later in the CPIO archive
        CpioEntry(
            name="System/Library/Frameworks/Foundation.framework/Versions/A/Headers/Foundation.h",
            mode=0o100644,
            size=36,
            data=b"/* Clean-Room Foundation header */\n",
        ),
        CpioEntry(
            name="System/Library/Frameworks/Foundation.framework/Versions/A/Foundation.tbd",
            mode=0o100644,
            size=160,
            data=(
                b"--- !tapi-tbd\ntbd-version: 4\ntargets: [ arm64-macos, arm64-maccatalyst ]\n"
                b"install-name: '/System/Library/Frameworks/Foundation.framework/Versions/C/Foundation'\n...\n"
            ),
        ),
        CpioEntry(
            name="usr/lib/libSystem.B.tbd",
            mode=0o100644,
            size=120,
            data=(
                b"--- !tapi-tbd\ntbd-version: 4\ntargets: [ arm64-macos ]\n"
                b"install-name: '/usr/lib/libSystem.B.dylib'\n...\n"
            ),
        ),
        CpioEntry(
            name="usr/lib/libSystem.tbd",
            mode=0o120777,
            size=15,
            data=b"libSystem.B.tbd",
        ),
        CpioEntry(
            name="System/Library/Frameworks/CoreServices.framework/Versions/A/Frameworks/AE.framework/Versions/A/Headers/AE.h",
            mode=0o100644,
            size=16,
            data=b"// AE.h header\n",
        ),
        CpioEntry(
            name="System/Library/Frameworks/CoreServices.framework/Versions/A/Frameworks/AE.framework/Versions/Current",
            mode=0o120777,
            size=1,
            data=b"A",
        ),
        CpioEntry(
            name="System/Library/Frameworks/CoreServices.framework/Versions/A/Frameworks/AE.framework/Headers",
            mode=0o120777,
            size=24,
            data=b"Versions/Current/Headers",
        ),
        CpioEntry(
            name="System/Library/Frameworks/CoreServices.framework/Versions/Current",
            mode=0o120777,
            size=1,
            data=b"A",
        ),
        CpioEntry(
            name="System/Library/Frameworks/CoreServices.framework/Frameworks",
            mode=0o120777,
            size=27,
            data=b"Versions/Current/Frameworks",
        ),
    ]
    for ent in entries:
        _safe_write_entry(sdk_root, ent.name, ent, deferred_symlinks=deferred)

    mat_count = deferred.materialize_all(sdk_root)
    assert mat_count == 8

    # Every header and .tbd must exist as a real file/dir with ZERO symlinks in the tree
    assert (sdk_root / "System/Library/Frameworks/Foundation.framework/Headers/Foundation.h").is_file()
    assert (sdk_root / "System/Library/Frameworks/Foundation.framework/Foundation.tbd").is_file()
    assert (sdk_root / "System/Library/Frameworks/CoreServices.framework/Frameworks/AE.framework/Headers/AE.h").is_file()
    assert (sdk_root / "usr/lib/libSystem.tbd").is_file()
    for p in sdk_root.rglob("*"):
        assert not p.is_symlink(), f"Unexpected symlink in non-admin flattened SDK: {p}"

    # Synthesize iPhoneOS.sdk with os.symlink still raising WinError 1314
    ios_sdk = synthesize_ios_sdk(
        sdk_root,
        tmp_path / "iPhoneOS.sdk",
        platform="iphoneos",
        ios_deployment_target="17.0",
    )
    assert (ios_sdk / "SDKSettings.json").is_file()
    assert "flat=1" in (ios_sdk / _SYNTH_MARKER).read_text(encoding="utf-8")
    assert (ios_sdk / "System/Library/Frameworks/Foundation.framework/Headers/Foundation.h").is_file()
    ios_tbd = (ios_sdk / "System/Library/Frameworks/Foundation.framework/Foundation.tbd").read_text(encoding="utf-8")
    assert "arm64-ios" in ios_tbd
    for p in ios_sdk.rglob("*"):
        assert not p.is_symlink(), f"Unexpected symlink in synthesized flattened iOS SDK: {p}"


def test_windows_rcodesign_zip_install_and_cert_store_thumbprint_signing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert (
        RCODESIGN_WINDOWS_SHA256["x86_64"]
        == "54bb500e2da7a8de02fcae0f331d1cac6e6d7173b4281042ff9c528ba3159aaa"
    )
    assert RCODESIGN_WINDOWS_URLS["x86_64"].endswith("apple-codesign-0.29.0-x86_64-pc-windows-msvc.zip")

    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("apple-codesign-0.29.0-x86_64-pc-windows-msvc/rcodesign.exe", b"MZ-fake-rcodesign")
    zip_bytes = zip_buf.getvalue()
    zip_sha = hashlib.sha256(zip_bytes).hexdigest()
    monkeypatch.setitem(RCODESIGN_WINDOWS_SHA256, "x86_64", zip_sha)

    def _fake_dl(_url: str, dest: Path, *, expected_sha256: str = "", **_kw: object) -> Path:
        dest.write_bytes(zip_bytes)
        return dest

    monkeypatch.setattr("src.setup_tools.download_file", _fake_dl)
    installed_exe = install_rcodesign(
        tool_cache_dir=tmp_path / "cache",
        work_dir=tmp_path / "work",
        windows=True,
    )
    assert installed_exe.name == "rcodesign.exe"
    assert installed_exe.read_bytes() == b"MZ-fake-rcodesign"

    # Verify Windows Certificate Store SHA-1 thumbprint signing on both macOS and iOS signers
    thumb = "A1B2C3D4E5F60718293A4B5C6D7E8F9012345678"
    mac_app = tmp_path / "WinSigned.app"
    (mac_app / "Contents" / "MacOS").mkdir(parents=True)
    (mac_app / "Contents" / "Info.plist").write_bytes(
        plistlib.dumps({"CFBundleIdentifier": "com.example.win", "CFBundleExecutable": "WinSigned"})
    )
    (mac_app / "Contents" / "MacOS" / "WinSigned").write_bytes(b"\xcf\xfa\xed\xfe" + b"\x00" * 28)

    mac_cmds: list[list[str]] = []
    monkeypatch.setattr("src.package_macos._find_tool", lambda *_a, **_k: str(installed_exe))
    monkeypatch.setattr("src.package_macos.run_cmd", lambda cmd, **_k: mac_cmds.append(list(cmd)))
    cfg = SigningConfig(identity="Developer ID", windows_cert_thumbprint=thumb)
    assert cfg.is_adhoc is False
    sign_app_bundle(mac_app, cfg, tmp_path / "mac-work")
    assert len(mac_cmds) == 1
    assert "--windows-store-sha1-fingerprint" in mac_cmds[0]
    assert thumb in mac_cmds[0]
    assert "runtime" in mac_cmds[0]

    ios_app = tmp_path / "WinIos.app"
    ios_app.mkdir(parents=True)
    (ios_app / "Info.plist").write_bytes(
        plistlib.dumps({"CFBundleIdentifier": "com.example.winios", "CFBundleExecutable": "WinIos"})
    )
    (ios_app / "WinIos").write_bytes(b"\xcf\xfa\xed\xfe" + b"\x00" * 28)
    ios_cmds: list[list[str]] = []
    monkeypatch.setattr("src.package_ios._find_tool", lambda *_a, **_k: str(installed_exe))
    monkeypatch.setattr("src.package_ios.run_cmd", lambda cmd, **_k: ios_cmds.append(list(cmd)))
    sign_ios_app_bundle(ios_app, windows_cert_thumbprint=thumb, work_dir=tmp_path / "ios-work")
    assert len(ios_cmds) == 1
    assert "--windows-store-sha1-fingerprint" in ios_cmds[0]
    assert thumb in ios_cmds[0]


def test_response_file_spilling_and_windows_wrapper_bundle_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Response file spilling with spaces and backslashes
    long_args = ["clang.exe", "-target", "arm64-apple-ios17.0"] + [
        f'C:\\Build Dir\\Module {i}\\SourceFile_{i}.o' for i in range(40)
    ]
    spilled, rsp_file = maybe_spill_response_file(long_args, threshold_chars=200, rsp_dir=tmp_path)
    assert rsp_file is not None and rsp_file.is_file()
    assert spilled == ["clang.exe", f"@{rsp_file}"]
    raw_rsp = rsp_file.read_bytes()
    assert not raw_rsp.startswith(b"\xef\xbb\xbf"), ".rsp must not contain UTF-8 BOM"
    assert b"\r\n" not in raw_rsp
    rsp_text = raw_rsp.decode("utf-8")
    assert '"C:\\\\Build Dir\\\\Module 0\\\\SourceFile_0.o"' in rsp_text
    rsp_file.unlink()

    # 2. Emit a full Windows wrapper bundle (.exe + .cmd + -driver.py) and execute the driver
    fake_clang = tmp_path / "fake-clang.py"
    fake_clang.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "args = sys.argv[1:]\n"
        "if len(args) == 1 and args[0].startswith('@'):\n"
        "    rsp_lines = open(args[0][1:], encoding='utf-8').read().splitlines()\n"
        "    print(json.dumps({'via_rsp': True, 'count': len(rsp_lines), 'head': rsp_lines[:4]}))\n"
        "else:\n"
        "    print(json.dumps({'via_rsp': False, 'args': args}))\n",
        encoding="utf-8",
    )
    fake_clang.chmod(0o755)

    sdk = tmp_path / "iPhoneOS.sdk"
    (sdk / "System" / "Library" / "Frameworks").mkdir(parents=True)
    (sdk / "usr" / "lib").mkdir(parents=True)

    exe_p, cmd_p, py_p = write_windows_native_wrapper_bundle(
        bin_dir=tmp_path / "win-bin",
        stem="ios-arm64-clang",
        driver_config={
            "mode": "ios-clang",
            "arch": "arm64",
            "is_cxx": False,
            "is_sim": False,
            "sdk_path": str(sdk),
            "deployment_target": "17.0",
        },
        python_exe=sys.executable,
    )
    assert exe_p.is_file() and cmd_p.is_file() and py_p.is_file()
    assert parse_pe32plus_shim_metadata(exe_p.read_bytes())["machine"] == 0x8664

    env = dict(os.environ)
    if os.name == "nt":
        fake_clang_cmd = tmp_path / "fake-clang.cmd"
        fake_clang_cmd.write_text(
            f'@echo off\r\n"{sys.executable}" "{fake_clang}" %*\r\n',
            encoding="utf-8",
        )
        env["MACOS_CROSS_CLANG"] = str(fake_clang_cmd)
    else:
        env["MACOS_CROSS_CLANG"] = str(fake_clang)
    env["APPLE_CROSS_RSP_THRESHOLD"] = "120"
    res = subprocess.run(
        [sys.executable, str(py_p), "-c", "main.m", "-o", "main.o"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    payload = json.loads(res.stdout.strip())
    assert payload["via_rsp"] is True
    assert "-target" in payload["head"]
    assert "arm64-apple-ios17.0" in payload["head"]

    # 3. Verify multi-shell env rendering (posix, powershell, cmd)
    state = {
        "bin_dir": r"C:\Work\dev\.cache\macos-cross\env\bin",
        "rcodesign_path": r"C:\Work\dev\.cache\macos-cross\tools\rcodesign.exe",
        "dmg_path": r"C:\Work\dev\.cache\macos-cross\tools\dmg.exe",
        "env_vars": {"SDKROOT": r"C:\Work\dev\O'Brien\MacOSX.sdk"},
    }
    ps_lines = render_env_exports(state, shell="powershell", is_wsl=False, base_path=r"C:\Windows\System32")
    assert any(ln == r"$env:SDKROOT = 'C:\Work\dev\O''Brien\MacOSX.sdk'" for ln in ps_lines)
    cmd_lines = render_env_exports(state, shell="cmd", is_wsl=False, base_path=r"C:\Windows\System32")
    assert any(ln == 'set "SDKROOT=C:\\Work\\dev\\O\'Brien\\MacOSX.sdk"' for ln in cmd_lines)


def test_android_termux_tls_fuse_guard_host_swift_overlay_and_idroid_deploy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Build a simulated Android Termux rootfs ($PREFIX and $HOME)
    termux_root = tmp_path / "data" / "data" / "com.termux" / "files"
    prefix = termux_root / "usr"
    home = termux_root / "home"
    (prefix / "bin").mkdir(parents=True)
    (prefix / "lib" / "swift" / "shims").mkdir(parents=True)
    (prefix / "lib" / "clang" / "21" / "include").mkdir(parents=True)
    (prefix / "etc" / "tls").mkdir(parents=True)
    home.mkdir(parents=True)

    cert_file = prefix / "etc" / "tls" / "cert.pem"
    cert_file.write_text("-----BEGIN CERTIFICATE-----\nTERMUX\n-----END CERTIFICATE-----\n", encoding="utf-8")
    (prefix / "lib" / "swift" / "shims" / "module.modulemap").write_text(
        'module SwiftShims {\n  header "SwiftStddef.h"\n}\n', encoding="utf-8"
    )
    (prefix / "lib" / "swift" / "shims" / "SwiftStddef.h").write_text("// bionic shims\n", encoding="utf-8")
    (prefix / "lib" / "clang" / "21" / "include" / "stddef.h").write_text("// clang 21\n", encoding="utf-8")

    for tool_name in ("bash", "clang", "clang++", "ld64.lld", "llvm-ar", "llvm-lipo", "llvm-strip", "swift", "swiftc"):
        tp = prefix / "bin" / tool_name
        tp.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        tp.chmod(0o755)

    monkeypatch.setenv("TERMUX_VERSION", "0.119.1")
    monkeypatch.setenv("APPLE_CROSS_HOST_OVERRIDE", "android-termux")
    monkeypatch.setenv("PREFIX", str(prefix))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("PATH", os.environ.get("PATH", ""))
    monkeypatch.setenv("SSL_CERT_FILE", "placeholder")
    monkeypatch.setenv("CURL_CA_BUNDLE", "placeholder")
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("CURL_CA_BUNDLE", raising=False)

    # TLS auto-wiring
    wired_ca = configure_host_tls()
    assert wired_ca == str(cert_file)
    assert os.environ["SSL_CERT_FILE"] == str(cert_file)
    assert os.environ["CURL_CA_BUNDLE"] == str(cert_file)

    # FUSE /sdcard & /storage/emulated/0 guards
    assert is_android_fuse_path("/sdcard/Download/cache") is True
    assert is_android_fuse_path("/storage/emulated/0/Projects/MyApp") is True
    assert is_android_fuse_path(str(home / ".cache" / "macos-cross")) is False

    with pytest.raises(ValueError, match="Android FUSE"):
        resolve_local_cache_dir("/sdcard/bad-cache", strict_drvfs=True, home_dir=home)

    fallback_cache = resolve_local_cache_dir("/sdcard/bad-cache", strict_drvfs=False, home_dir=home)
    assert fallback_cache == home / ".cache" / "macos-cross"

    monkeypatch.setenv("APPLE_CROSS_SWIFT_MODULE_CACHE", "/storage/emulated/0/swift-cache")
    mod_cache = _resolve_swift_module_cache("ios")
    assert str(mod_cache).startswith(str(home))

    ws_env = build_local_build_env(
        cache_dir=fallback_cache,
        state={"bin_dir": str(fallback_cache / "env" / "bin"), "env_vars": {}},
        workspace_dir="/sdcard/Projects/RustIosApp",
        base_env={"PATH": f"{prefix / 'bin'}"},
    )
    assert str(ws_env["CARGO_TARGET_DIR"]).startswith(str(fallback_cache / "workspaces"))
    assert str(ws_env["GRADLE_USER_HOME"]).startswith(str(fallback_cache / "workspaces"))

    # Termux install_apt_packages skips Ubuntu apt-get & detects Bionic clang/ld64.lld in 0s
    install_apt_packages()

    # Termux host-native Swift overlay adoption (MUST NOT call download_file for Ubuntu glibc tarball!)
    monkeypatch.setattr(
        "src.setup_tools.download_file",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("Must not download glibc Swift on Termux!")),
    )
    mac_sdk = tmp_path / "MacOSX.sdk"
    ios_sdk = tmp_path / "iPhoneOS.sdk"
    (mac_sdk / "System" / "Library" / "Frameworks").mkdir(parents=True)
    (mac_sdk / "usr" / "lib").mkdir(parents=True)
    (ios_sdk / "System" / "Library" / "Frameworks").mkdir(parents=True)
    (ios_sdk / "usr" / "lib" / "swift").mkdir(parents=True)
    rt_osx = tmp_path / "libclang_rt.osx.a"
    rt_ios = tmp_path / "libclang_rt.ios.a"
    rt_osx.write_bytes(b"!<arch>\n")
    rt_ios.write_bytes(b"!<arch>\n")

    work_dir = tmp_path / "termux-work"
    work_dir.mkdir()
    bundle_info = install_swift_toolchain(
        work_dir=work_dir,
        sdk_path=mac_sdk,
        bin_dir=work_dir / "bin",
        deployment_target="14.0",
        swift_version="6.4.4",
        clang_rt_path=rt_osx,
        ios_sdk_path=ios_sdk,
        ios_deployment_target="17.0",
        clang_rt_ios_path=rt_ios,
        arch="aarch64",
        tool_cache_dir=tmp_path / "termux-tool-cache",
    )
    assert "swift-host-overlay" in bundle_info["swift_bin_dir"]
    ios_swiftc_wrapper = (work_dir / "bin" / "ios-arm64-swiftc").read_text(encoding="utf-8")
    assert ios_swiftc_wrapper.startswith(f"#!{prefix / 'bin' / 'bash'}\n")
    # System Termux $PREFIX/lib/swift was NOT polluted with iphoneos compat stubs
    assert not (prefix / "lib" / "swift" / "iphoneos").exists()

    # Verify `apple-cross doctor --json`
    rc_doc = local_cli_main(["doctor", "--cache-dir", str(fallback_cache), "--json"])
    assert rc_doc == 0

    # Verify `stage_ipa_for_local_idroid` unpacks & writes MCMAppContainer metadata
    sample_ipa = tmp_path / "TermuxBuilt.ipa"
    with zipfile.ZipFile(sample_ipa, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "Payload/TermuxBuilt.app/Info.plist",
            plistlib.dumps(
                {
                    "CFBundleIdentifier": "com.nl8526.termuxdemo",
                    "CFBundleExecutable": "TermuxBuilt",
                }
            ),
        )
        zf.writestr("Payload/TermuxBuilt.app/TermuxBuilt", b"\xcf\xfa\xed\xfe" + b"\x00" * 28)

    idroid_root = tmp_path / "idroid-rootfs"
    staged_idroid = stage_ipa_for_local_idroid(
        sample_ipa,
        idroid_root=idroid_root,
        app_uuid="11111111-2222-3333-4444-555555555555",
    )
    assert staged_idroid["bundle_id"] == "com.nl8526.termuxdemo"
    assert staged_idroid["idroid_identifier"] == "IDROIDAPPS.com.nl8526.termuxdemo"
    staged_app_dir = Path(staged_idroid["app_path"])
    assert (staged_app_dir / "TermuxBuilt").is_file()
    mcm_plist = staged_app_dir.parent / ".com.apple.mobile_container_manager.metadata.plist"
    assert mcm_plist.is_file()
    assert plistlib.loads(mcm_plist.read_bytes())["MCMMetadataIdentifier"] == "com.nl8526.termuxdemo"


def test_readme_bilingual_marketplace_url_details_and_clean_room_hygiene() -> None:
    locked_mp_url = "https://github.com/marketplace/actions/macos-cross-compile-dmg-packager-linux"
    bad_mp_slug = "marketplace/actions/apple-cross-compile"

    for readme_name in ("README.md", "README.zh-CN.md"):
        p = REPO_ROOT / readme_name
        raw = p.read_bytes()
        assert b"\r\n" not in raw, f"{readme_name} must use pure LF line endings"
        text = raw.decode("utf-8")
        assert locked_mp_url in text, f"{readme_name} must preserve locked HTTP 200 Marketplace URL"
        assert bad_mp_slug not in text, f"{readme_name} must never reference 404 Marketplace slug"

        lines = text.splitlines()
        open_details = 0
        for idx, line in enumerate(lines):
            if "<details><summary>" in line:
                open_details += 1
                assert line.endswith("</summary>"), f"{readme_name}:{idx + 1} malformed <summary>"
                assert idx + 1 < len(lines) and lines[idx + 1] == "", (
                    f"{readme_name}:{idx + 1} must have a blank line immediately after </summary>"
                )
            if line.strip() == "</details>":
                open_details -= 1
                assert idx > 0 and lines[idx - 1] == "", (
                    f"{readme_name}:{idx + 1} must have a blank line immediately before </details>"
                )
        assert open_details == 0, f"Unbalanced <details> tags in {readme_name}"

    root_action = yaml.safe_load((REPO_ROOT / "action.yml").read_text(encoding="utf-8"))
    assert root_action["name"] == "Apple Cross-Compile & DMG/IPA Packager (Linux)"
    assert root_action["author"] == "ShintoKosei"
    assert 1 <= len(root_action["description"]) <= 125

    # Strict duplicate-YAML-key guard across all action.yml manifests
    class _StrictSafeLoader(yaml.SafeLoader):
        pass

    def _no_duplicate_keys(loader: yaml.SafeLoader, node: yaml.MappingNode, deep: bool = False) -> dict[object, object]:
        mapping: dict[object, object] = {}
        for key_node, value_node in node.value:
            key = loader.construct_object(key_node, deep=deep)
            assert key not in mapping, (
                f"Duplicate YAML key {key!r} at line {key_node.start_mark.line + 1}"
            )
            mapping[key] = loader.construct_object(value_node, deep=deep)
        return mapping

    _StrictSafeLoader.add_constructor(
        yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
        _no_duplicate_keys,
    )
    for manifest in sorted(REPO_ROOT.glob("**/action.yml")):
        data = yaml.load(manifest.read_text(encoding="utf-8"), Loader=_StrictSafeLoader)
        for inp_name, inp_cfg in (data.get("inputs") or {}).items():
            if isinstance(inp_cfg, dict) and isinstance(inp_cfg.get("default"), str):
                assert inp_cfg["default"] != '\\"\\"', (
                    f"{manifest}: input {inp_name!r} has escaped empty-string default"
                )

    # Clean-Room token scan across tracked source, script, workflow, and doc files
    comp_1 = "osx" + "cross"
    comp_2 = "dar" + "ling"
    comp_3 = "xt" + "ool"
    comp_4 = "the" + "os"
    vendor_a = "anthro" + "pic"
    vendor_c = "cla" + "ude"
    vendor_g = "gem" + "ini"
    vendor_o = "open" + "ai"
    local_ws = "[A-Za-z]:\\\\" + "dev\\\\"
    forbidden_re = re.compile(
        rf"(?:\b{comp_1}\b|\b{comp_2}\b|\b{comp_3}\b|\b{comp_4}\b|\b{vendor_a}\b|\b{vendor_c}\b|\b{vendor_g}\b|\b{vendor_o}\b|{local_ws})",
        re.IGNORECASE,
    )
    scan_paths = [
        REPO_ROOT / "README.md",
        REPO_ROOT / "README.zh-CN.md",
        REPO_ROOT / "action.yml",
        *sorted((REPO_ROOT / "src").glob("*.py")),
        *sorted((REPO_ROOT / "bin").glob("*")),
        *sorted((REPO_ROOT / "actions").glob("*/action.yml")),
    ]
    for sp in scan_paths:
        if not sp.is_file():
            continue
        content = sp.read_text(encoding="utf-8", errors="ignore")
        hit = forbidden_re.search(content)
        assert hit is None, f"Forbidden token {hit.group(0)!r} found in {sp.relative_to(REPO_ROOT)}"
def test_ld64_wrapper_multicall_lld_fallback_and_recursion_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from src.host_adapter import collect_doctor_report
    from src.ld64_wrapper import LinkerContext, build_linker_args, find_ld64_lld_command, rewrite_path_token

    # 1. Wrapper shim directories (ios-ld-bin, swift-darwin-tools, .ld64.lld-driver.py) must be skipped,
    #    falling back cleanly to multi-call `lld -flavor darwin` when `ld64.lld` is absent.
    shim_dir_1 = tmp_path / "ios-ld-bin"
    shim_dir_2 = tmp_path / "custom-shims"
    real_llvm_dir = tmp_path / "llvm-win64" / "bin"
    shim_dir_1.mkdir(parents=True)
    shim_dir_2.mkdir(parents=True)
    real_llvm_dir.mkdir(parents=True)

    exe_ext = ".exe" if os.name == "nt" else ""
    for d in (shim_dir_1, shim_dir_2):
        fake_ld = d / f"ld64.lld{exe_ext}"
        if os.name == "nt":
            fake_ld.write_bytes(b"MZ")
        else:
            fake_ld.write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")
            fake_ld.chmod(0o755)
    (shim_dir_2 / ".ld64.lld-driver.py").write_text("# wrapper marker\n", encoding="utf-8")

    multicall_lld = real_llvm_dir / f"lld{exe_ext}"
    if os.name == "nt":
        multicall_lld.write_bytes(b"MZ")
    else:
        multicall_lld.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        multicall_lld.chmod(0o755)

    test_env = {
        "PATH": os.pathsep.join([str(shim_dir_1), str(shim_dir_2), str(real_llvm_dir)]),
    }
    cmd = find_ld64_lld_command(test_env, include_system_dirs=False)
    assert cmd[0].lower() == str(multicall_lld).lower()
    assert cmd[1:] == ["-flavor", "darwin"]

    # 2. Windows backslash trailing separator in SDK paths must normalize cleanly without double slashes
    ctx = LinkerContext(platform="macos", macosx_sdk="C:\\apple-cross\\MacOSX.sdk\\")
    rewritten_tok = rewrite_path_token(
        "/Library/Developer/CommandLineTools/SDKs/MacOSX15.2.sdk/usr/lib/libSystem.tbd",
        ctx,
    )
    assert rewritten_tok == "C:\\apple-cross\\MacOSX.sdk/usr/lib/libSystem.tbd"
    args, _ = build_linker_args(
        ["-arch", "arm64", "-platform_version", "macos", "14.0", "15.2", "main.o"],
        env={"MACOSX_SDKROOT": "C:\\apple-cross\\MacOSX.sdk\\"},
    )
    assert "-LC:\\apple-cross\\MacOSX.sdk/usr/lib" in args

    # 3. `collect_doctor_report` on Windows accepts multi-call `lld.exe` without missing-linker warnings
    win_llvm = tmp_path / "Program Files" / "LLVM" / "bin"
    win_llvm.mkdir(parents=True)
    (win_llvm / "clang.exe").write_bytes(b"MZ")
    (win_llvm / "lld.exe").write_bytes(b"MZ")
    (win_llvm / "llvm-objcopy.exe").write_bytes(b"MZ")
    report = collect_doctor_report(
        environ={
            "APPLE_CROSS_HOST_OVERRIDE": "windows",
            "APPLE_CROSS_HOST_LLVM_BIN": str(win_llvm),
            "PATH": str(win_llvm),
        }
    )
    assert report["host_kind"] == "windows"
    assert "lld" in report["discovered_tools"]
    assert "llvm-objcopy" in report["discovered_tools"]
    assert report["recommendations"] == []


def test_termux_static_et_exec_trampoline_and_idroid_beta_layout(tmp_path: Path) -> None:
    import plistlib
    import struct
    import zipfile
    from src.host_adapter import is_elf_static_et_exec, stage_ipa_for_local_idroid, wrap_termux_static_et_exec

    # 1. Synthetic ELF64 ET_EXEC with PT_LOAD only (no PT_INTERP) -> wrapped
    et_exec = tmp_path / "rcodesign"
    ph_load = struct.pack("<IIQQQQQQ", 1, 5, 0, 0x400000, 0x400000, 0x100, 0x100, 0x1000)
    hdr_exec = bytearray(64)
    hdr_exec[:16] = b"\x7fELF\x02\x01\x01" + b"\x00" * 9
    struct.pack_into("<HHIQQQIHHHHHH", hdr_exec, 16, 2, 183, 1, 0x400000, 64, 0, 0, 64, 56, 1, 0, 0, 0)
    et_exec.write_bytes(bytes(hdr_exec) + ph_load)
    assert is_elf_static_et_exec(et_exec) is True
    assert wrap_termux_static_et_exec(et_exec, force_termux=True) is True
    assert (tmp_path / "rcodesign.real").is_file()
    wrapper_txt = et_exec.read_text(encoding="utf-8")
    assert "LD_PRELOAD" in wrapper_txt and "TERMUX_EXEC__" in wrapper_txt and "/system/bin/sh" in wrapper_txt

    # 2. Synthetic ELF64 ET_DYN PIE -> untouched
    et_dyn = tmp_path / "pie_bin"
    hdr_dyn = bytearray(64)
    hdr_dyn[:16] = b"\x7fELF\x02\x01\x01" + b"\x00" * 9
    struct.pack_into("<HHIQQQIHHHHHH", hdr_dyn, 16, 3, 183, 1, 0, 64, 0, 0, 64, 56, 1, 0, 0, 0)
    et_dyn.write_bytes(bytes(hdr_dyn) + ph_load)
    assert is_elf_static_et_exec(et_dyn) is False
    assert wrap_termux_static_et_exec(et_dyn, force_termux=True) is False

    # 3. stage_ipa_for_local_idroid auto-detects real dev.idroid.panel container path
    ipa = tmp_path / "Demo.ipa"
    with zipfile.ZipFile(ipa, "w") as zf:
        zf.writestr("Payload/Demo.app/Info.plist", plistlib.dumps({"CFBundleIdentifier": "dev.example.demo", "CFBundleExecutable": "Demo"}))
        zf.writestr("Payload/Demo.app/Demo", b"\xcf\xfa\xed\xfe" + b"\x00" * 28)
    idroid_root = tmp_path / "idroid-root"
    (idroid_root / "private" / "var" / "containers").mkdir(parents=True)
    res = stage_ipa_for_local_idroid(ipa, idroid_root=idroid_root, app_uuid="11111111-2222-3333-4444-555555555555", dry_run=True)
    assert "private/var/containers/Bundle/Application/11111111-2222-3333-4444-555555555555/Demo.app" in res["app_path"].replace("\\", "/")
