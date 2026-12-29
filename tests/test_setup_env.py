"""Unit tests for wrappers, CMake toolchains, Cargo/Go/Swift env vars, and rcodesign verification."""

from __future__ import annotations

import os

import hashlib
import io
import json
import sys
import tarfile
from pathlib import Path

import pytest

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from src.common import find_llvm_tool, get_host_arch, get_input
from src.export_env import export_toolchain_env
from src.fetch_apple_clt import SDKStageResult
from src.setup_tools import (
    LIBDMG_BRANCH,
    LIBDMG_COMMIT_SHA,
    RCODESIGN_SHA256,
    RCODESIGN_URLS,
    detect_sdk_swift_version,
    generate_swift_sdk_bundle,
    install_libdmg_hfsplus,
    install_rcodesign,
    install_swift_toolchain,
    resolve_swift_download_url,
)


def _make_fake_staged_sdk(tmp_path: Path) -> SDKStageResult:
    sdk_dir = tmp_path / "MacOSX.sdk"
    (sdk_dir / "System" / "Library" / "Frameworks").mkdir(parents=True)
    (sdk_dir / "usr" / "lib").mkdir(parents=True)
    (sdk_dir / "SDKSettings.json").write_text('{"Version":"15.2"}', encoding="utf-8")

    swift_dir = tmp_path / "clt-runtime" / "usr" / "lib" / "swift" / "macosx"
    swift_dir.mkdir(parents=True)

    cxx_dir = tmp_path / "clt-runtime" / "usr" / "include" / "c++" / "v1"
    cxx_dir.mkdir(parents=True)

    clang_rt = (
        tmp_path
        / "clt-runtime"
        / "usr"
        / "lib"
        / "clang"
        / "16"
        / "lib"
        / "darwin"
        / "libclang_rt.osx.a"
    )
    clang_rt.parent.mkdir(parents=True)
    clang_rt.write_bytes(b"!<arch>\n")

    ios_sdk = tmp_path / "iPhoneOS18.2.sdk"
    ios_sdk.mkdir()
    ios_sim_sdk = tmp_path / "iPhoneSimulator18.2.sdk"
    ios_sim_sdk.mkdir()

    return SDKStageResult(
        sdk_path=sdk_dir,
        sdk_version="15.2",
        clang_rt_path=clang_rt,
        swift_macosx_dir=swift_dir,
        cxx_include_dir=cxx_dir,
        iphoneos_sdk_path=ios_sdk,
        iphonesimulator_sdk_path=ios_sim_sdk,
    )


def test_export_toolchain_env_wrappers_cmake_cargo_go(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    github_env = tmp_path / "github_env"
    github_path = tmp_path / "github_path"
    github_env.write_text("", encoding="utf-8")
    github_path.write_text("", encoding="utf-8")
    monkeypatch.setenv("GITHUB_ENV", str(github_env))
    monkeypatch.setenv("GITHUB_PATH", str(github_path))

    staged = _make_fake_staged_sdk(tmp_path)
    work_dir = tmp_path / "work"
    work_dir.mkdir()

    rcodesign_bin = tmp_path / "tools" / "rcodesign" / "bin" / "rcodesign"
    rcodesign_bin.parent.mkdir(parents=True)
    rcodesign_bin.write_text("#!/bin/sh\n", encoding="utf-8")

    dmg_bin = tmp_path / "tools" / "libdmg" / "bin" / "dmg"
    dmg_bin.parent.mkdir(parents=True)
    dmg_bin.write_text("#!/bin/sh\n", encoding="utf-8")

    exported = export_toolchain_env(
        work_dir=work_dir,
        staged=staged,
        deployment_target="13.0",
        rcodesign_path=rcodesign_bin,
        dmg_path=dmg_bin,
    )

    expected_wrappers = (
        "macos-arm64-clang",
        "macos-arm64-clang++",
        "macos-x64-clang",
        "macos-x64-clang++",
        "macos-ld64",
        "macos-go-arm64",
        "macos-go-x64",
    )
    for name in expected_wrappers:
        assert name in exported.wrappers
        assert exported.wrappers[name].is_file()

    arm64_clang_text = exported.wrappers["macos-arm64-clang"].with_suffix("").read_text(encoding="utf-8")
    assert "_mc_find_llvm clang" in arm64_clang_text
    assert "for _v in 21 20 19 18" in arm64_clang_text
    assert "-fuse-ld=lld" in arm64_clang_text
    assert "-isysroot" in arm64_clang_text
    assert "System/Library/Frameworks" in arm64_clang_text
    assert str(staged.swift_macosx_dir) in arm64_clang_text
    assert str(staged.clang_rt_path) in arm64_clang_text
    assert 'TAIL_ARGS+=("-x" "none" "$CLANG_RT")' in arm64_clang_text
    assert "--print-prog-name" in arm64_clang_text
    assert "_mc_find_llvm llvm-strip" in arm64_clang_text
    assert "_mc_find_llvm dsymutil" in arm64_clang_text

    assert exported.meson_cross_arm64 is not None and exported.meson_cross_arm64.is_file()
    assert exported.meson_cross_x64 is not None and exported.meson_cross_x64.is_file()
    meson_arm64_text = exported.meson_cross_arm64.read_text(encoding="utf-8")
    assert "[binaries]" in meson_arm64_text
    assert "system = 'darwin'" in meson_arm64_text
    assert "cpu_family = 'aarch64'" in meson_arm64_text
    assert "cpu = 'arm64'" in meson_arm64_text
    assert "endian = 'little'" in meson_arm64_text
    meson_x64_text = exported.meson_cross_x64.read_text(encoding="utf-8")
    assert "cpu_family = 'x86_64'" in meson_x64_text
    assert "cpu = 'x86_64'" in meson_x64_text

    go_bin_dir = work_dir / "go-bin"
    go_strip = go_bin_dir / "strip"
    assert go_strip.is_file()
    assert "llvm-strip" in go_strip.read_text(encoding="utf-8")

    go_arm64_text = exported.wrappers["macos-go-arm64"].read_text(encoding="utf-8")
    assert "GOOS=darwin" in go_arm64_text
    assert "GOARCH=arm64" in go_arm64_text
    assert "CGO_ENABLED=1" in go_arm64_text
    assert str(go_bin_dir) in go_arm64_text

    go_x64_text = exported.wrappers["macos-go-x64"].read_text(encoding="utf-8")
    assert "GOOS=darwin" in go_x64_text
    assert "GOARCH=amd64" in go_x64_text
    assert "CGO_ENABLED=1" in go_x64_text
    assert str(go_bin_dir) in go_x64_text

    cmake_rules = work_dir / "toolchains" / "macos-darwin-rules.cmake"
    assert cmake_rules.is_file()
    cmake_rules_text = cmake_rules.read_text(encoding="utf-8")
    assert 'set(CMAKE_SHARED_LIBRARY_RUNTIME_C_FLAG "-Wl,-rpath,")' in cmake_rules_text
    assert 'set(CMAKE_SHARED_LIBRARY_RUNTIME_C_FLAG_SEP "")' in cmake_rules_text
    assert 'set(CMAKE_SHARED_LIBRARY_RUNTIME_OBJC_FLAG "-Wl,-rpath,")' in cmake_rules_text
    assert "set(CMAKE_MACOSX_RPATH ON)" in cmake_rules_text
    rules_posix = str(cmake_rules).replace("\\", "/")

    cmake_arm64_text = exported.cmake_toolchain_arm64.read_text(encoding="utf-8")
    assert "set(CMAKE_SYSTEM_NAME Darwin)" in cmake_arm64_text
    assert "set(CMAKE_SYSTEM_VERSION 22.0.0)" in cmake_arm64_text
    assert "set(CMAKE_SYSTEM_PROCESSOR arm64)" in cmake_arm64_text
    assert f'set(CMAKE_USER_MAKE_RULES_OVERRIDE "{rules_posix}" CACHE FILEPATH "" FORCE)' in cmake_arm64_text
    assert f'set(CMAKE_USER_MAKE_RULES_OVERRIDE_C "{rules_posix}" CACHE FILEPATH "" FORCE)' in cmake_arm64_text
    assert f'set(CMAKE_USER_MAKE_RULES_OVERRIDE_OBJC "{rules_posix}" CACHE FILEPATH "" FORCE)' in cmake_arm64_text
    assert 'set(CMAKE_SHARED_LIBRARY_RUNTIME_C_FLAG "-Wl,-rpath," CACHE STRING "" FORCE)' in cmake_arm64_text
    assert 'set(CMAKE_SHARED_LIBRARY_RUNTIME_C_FLAG_SEP "" CACHE STRING "" FORCE)' in cmake_arm64_text
    assert 'set(CMAKE_SHARED_LIBRARY_RUNTIME_OBJC_FLAG "-Wl,-rpath," CACHE STRING "" FORCE)' in cmake_arm64_text
    assert 'set(CMAKE_C_COMPILER_TARGET "arm64-apple-darwin")' in cmake_arm64_text
    assert "CMAKE_OSX_SYSROOT" in cmake_arm64_text
    assert "macos-arm64-clang" in cmake_arm64_text

    cmake_x64_text = exported.cmake_toolchain_x64.read_text(encoding="utf-8")
    assert "set(CMAKE_SYSTEM_VERSION 22.0.0)" in cmake_x64_text
    assert "set(CMAKE_SYSTEM_PROCESSOR x86_64)" in cmake_x64_text
    assert f'set(CMAKE_USER_MAKE_RULES_OVERRIDE "{rules_posix}" CACHE FILEPATH "" FORCE)' in cmake_x64_text
    assert 'set(CMAKE_SHARED_LIBRARY_RUNTIME_C_FLAG "-Wl,-rpath," CACHE STRING "" FORCE)' in cmake_x64_text
    assert 'set(CMAKE_C_COMPILER_TARGET "x86_64-apple-darwin")' in cmake_x64_text
    assert "macos-x64-clang" in cmake_x64_text

    env_content = github_env.read_text(encoding="utf-8")
    required_env_keys = (
        "SDKROOT=",
        "MACOSX_SDKROOT=",
        "MACOSX_DEPLOYMENT_TARGET=13.0",
        "APPLE_CLANG_RT_OSX=",
        "APPLE_SWIFT_MACOSX_LIB=",
        "APPLE_SWIFT_LIB_DIR=",
        "APPLE_CXX_INCLUDE_DIR=",
        "IPHONEOS_SDKROOT=",
        "IPHONESIMULATOR_SDKROOT=",
        "CMAKE_TOOLCHAIN_MACOS_ARM64=",
        "CMAKE_TOOLCHAIN_MACOS_X86_64=",
        "MESON_CROSS_MACOS_ARM64=",
        "MESON_CROSS_MACOS_X86_64=",
        "_PYTHON_HOST_PLATFORM=macosx-13.0-arm64",
        "_PYTHON_HOST_PLATFORM_ARM64=macosx-13.0-arm64",
        "_PYTHON_HOST_PLATFORM_X86_64=macosx-13.0-x86_64",
        "CARGO_TARGET_AARCH64_APPLE_DARWIN_LINKER=",
        "CARGO_TARGET_X86_64_APPLE_DARWIN_LINKER=",
        "CARGO_TARGET_AARCH64_APPLE_DARWIN_RUSTFLAGS=",
        "CARGO_TARGET_X86_64_APPLE_DARWIN_RUSTFLAGS=",
        "CC_aarch64_apple_darwin=",
        "CXX_aarch64_apple_darwin=",
        "CC_x86_64_apple_darwin=",
        "CXX_x86_64_apple_darwin=",
        "CFLAGS_aarch64_apple_darwin=",
        "CFLAGS_x86_64_apple_darwin=",
        "OBJCFLAGS_aarch64_apple_darwin=",
        "OBJCFLAGS_x86_64_apple_darwin=",
        "BINDGEN_EXTRA_CLANG_ARGS_aarch64_apple_darwin=",
        "BINDGEN_EXTRA_CLANG_ARGS_x86_64_apple_darwin=",
    )
    for key in required_env_keys:
        assert key in env_content, f"Missing {key} in GITHUB_ENV"

    path_lines = github_path.read_text(encoding="utf-8").splitlines()
    assert str(exported.bin_dir) in path_lines
    assert str(rcodesign_bin.parent) in path_lines
    assert str(dmg_bin.parent) in path_lines
    assert str(go_bin_dir) not in path_lines


def test_rcodesign_pinned_hashes_and_verification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert (
        RCODESIGN_SHA256["x86_64"]
        == "dbe85cedd8ee4217b64e9a0e4c2aef92ab8bcaaa41f20bde99781ff02e600002"
    )
    assert (
        RCODESIGN_SHA256["aarch64"]
        == "4af92c87ddf52f5f2d1258a3b4e56c7dcb8f1b2468df744976c5f139e031961f"
    )
    assert "x86_64-unknown-linux-musl" in RCODESIGN_URLS["x86_64"]
    assert "aarch64-unknown-linux-musl" in RCODESIGN_URLS["aarch64"]

    # Build a synthetic rcodesign tarball
    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w:gz") as tf:
        payload = b"#!/bin/sh\necho rcodesign\n"
        ti = tarfile.TarInfo("apple-codesign-0.29.0/rcodesign")
        ti.size = len(payload)
        tf.addfile(ti, io.BytesIO(payload))
    tar_bytes = tar_buf.getvalue()
    tar_sha = hashlib.sha256(tar_bytes).hexdigest()

    def fake_download(url: str, dest: Path, *, expected_sha256: str = "", **kwargs: object) -> Path:
        dest.write_bytes(tar_bytes)
        if expected_sha256:
            from src.common import verify_sha256

            verify_sha256(dest, expected_sha256)
        return dest

    monkeypatch.setattr("src.setup_tools.download_file", fake_download)

    # Mismatched hash MUST fail closed
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        install_rcodesign(arch="x86_64", tool_cache_dir=tmp_path / "cache-bad", work_dir=tmp_path, windows=False)

    # Matching pinned hash extracts rcodesign cleanly
    monkeypatch.setitem(RCODESIGN_SHA256, "x86_64", tar_sha)
    installed = install_rcodesign(
        arch="x86_64", tool_cache_dir=tmp_path / "cache-ok", work_dir=tmp_path, windows=False
    )
    assert installed.is_file()
    assert installed.read_bytes() == b"#!/bin/sh\necho rcodesign\n"


def test_libdmg_constants_and_cache_hit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert LIBDMG_BRANCH == "only_what_core_needs"
    assert LIBDMG_COMMIT_SHA == "1cc791e4173da9cb0b0cc16c5a1aaa25d5eb5efa"

    cached_dmg = (
        tmp_path
        / "tool-cache"
        / "libdmg-hfsplus"
        / LIBDMG_COMMIT_SHA
        / "aarch64"
        / "bin"
        / ("dmg.exe" if os.name == "nt" else "dmg")
    )
    cached_dmg.parent.mkdir(parents=True)
    cached_dmg.write_text("#!/bin/sh\n", encoding="utf-8")

    found = install_libdmg_hfsplus(
        arch="aarch64", tool_cache_dir=tmp_path / "tool-cache", work_dir=tmp_path
    )
    assert found == cached_dmg

    # Verify fresh build uses CMake target `dmg-bin` (executable output `dmg/dmg`)
    recorded_cmds: list[list[str]] = []

    def fake_run_cmd(args, *, cwd=None, env=None, check=True, capture_output=False):
        cmd = list(args)
        recorded_cmds.append(cmd)
        if cmd[:2] == ["git", "rev-parse"]:
            return type("Res", (), {"stdout": LIBDMG_COMMIT_SHA + "\n", "returncode": 0})()
        if cmd[:2] == ["cmake", "--build"]:
            build_dir = Path(cmd[2])
            out_bin = build_dir / "dmg" / "dmg"
            out_bin.parent.mkdir(parents=True, exist_ok=True)
            out_bin.write_bytes(b"\x7fELF-dmg")
        return type("Res", (), {"stdout": "", "returncode": 0})()

    monkeypatch.setattr("src.setup_tools.run_cmd", fake_run_cmd)
    py_shim = install_libdmg_hfsplus(
        arch="x86_64", tool_cache_dir=tmp_path / "tool-cache-py", work_dir=tmp_path / "w-py"
    )
    assert py_shim.is_file()
    assert "udif_dmg_writer.py" in py_shim.with_suffix("").read_text(encoding="utf-8")

    built = install_libdmg_hfsplus(
        arch="x86_64",
        tool_cache_dir=tmp_path / "tool-cache-fresh",
        work_dir=tmp_path / "w",
        use_legacy_c_build=True,
    )
    assert built.is_file()
    assert built.read_bytes() == b"\x7fELF-dmg"
    build_cmds = [c for c in recorded_cmds if c[:2] == ["cmake", "--build"]]
    assert len(build_cmds) == 1
    assert "--target" in build_cmds[0]
    assert build_cmds[0][build_cmds[0].index("--target") + 1] == "dmg-bin"


def test_swift_version_detection_and_sdk_bundle(tmp_path: Path) -> None:
    sdk_dir = tmp_path / "MacOSX.sdk"
    iface = sdk_dir / "usr" / "lib" / "swift" / "Darwin.swiftmodule" / "arm64e-apple-macos.swiftinterface"
    iface.parent.mkdir(parents=True)
    iface.write_text(
        "// swift-compiler-version: Apple Swift version 6.0.3 (swiftlang-6.0.3)\n",
        encoding="utf-8",
    )

    assert detect_sdk_swift_version(sdk_dir) == "6.0.3"
    ver_x64, url_x64 = resolve_swift_download_url("6.0", "x86_64")
    assert ver_x64 == "6.0.3"
    assert "ubuntu2404" in url_x64 and "aarch64" not in url_x64
    ver_arm, url_arm = resolve_swift_download_url("6.0.3", "aarch64")
    assert ver_arm == "6.0.3"
    assert "ubuntu2404-aarch64" in url_arm

    bundle = generate_swift_sdk_bundle(
        work_dir=tmp_path / "work",
        sdk_path=sdk_dir,
        bin_dir=tmp_path / "work" / "bin",
        deployment_target="13.0",
    )
    assert bundle["arm64"] == "arm64-apple-macosx"
    assert bundle["x86_64"] == "x86_64-apple-macosx"
    sdk_json = json.loads(
        (Path(bundle["bundle_path"]) / "macos-cross-sdk" / "swift-sdk.json").read_text(
            encoding="utf-8"
        )
    )
    assert "arm64-apple-macosx" in sdk_json["targetTriples"]
    assert "x86_64-apple-macosx" in sdk_json["targetTriples"]


def test_install_swift_toolchain_strips_hardlink_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w:gz") as tf:
        swift_payload = b"#!/bin/sh\necho swift\n"
        f_info = tarfile.TarInfo("swift-6.0.3-RELEASE-ubuntu24.04/usr/bin/swift")
        f_info.mode = 0o755
        f_info.size = len(swift_payload)
        tf.addfile(f_info, io.BytesIO(swift_payload))

        hl_info = tarfile.TarInfo("swift-6.0.3-RELEASE-ubuntu24.04/usr/bin/swift-frontend")
        hl_info.type = tarfile.LNKTYPE
        hl_info.linkname = "swift-6.0.3-RELEASE-ubuntu24.04/usr/bin/swift"
        tf.addfile(hl_info)

    tar_bytes = tar_buf.getvalue()

    def fake_download(url: str, dest: Path, **kwargs: object) -> Path:
        dest.write_bytes(tar_bytes)
        return dest

    monkeypatch.setattr("src.setup_tools.download_file", fake_download)
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path / "runner-temp"))
    monkeypatch.setenv("GITHUB_ENV", str(tmp_path / "github_env"))
    monkeypatch.setenv("GITHUB_PATH", str(tmp_path / "github_path"))
    (tmp_path / "github_env").write_text("", encoding="utf-8")
    (tmp_path / "github_path").write_text("", encoding="utf-8")

    sdk_dir = tmp_path / "MacOSX.sdk"
    sdk_dir.mkdir()
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    tool_cache = tmp_path / "tool-cache"

    result = install_swift_toolchain(
        work_dir=work_dir,
        sdk_path=sdk_dir,
        bin_dir=work_dir / "bin",
        deployment_target="13.0",
        swift_version="6.0.3",
        arch="x86_64",
        tool_cache_dir=tool_cache,
    )
    installed_bin = tool_cache / "swift" / "6.0.3" / "x86_64" / "usr" / "bin"
    assert (installed_bin / "swift").is_file()
    assert (installed_bin / "swift-frontend").is_file()
    assert (installed_bin / "swift-frontend").read_bytes() == b"#!/bin/sh\necho swift\n"
    assert result["arm64"] == "arm64-apple-macosx"


def test_get_input_and_get_host_arch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("INPUT_ACCEPT-APPLE-SDK-LICENSE", raising=False)
    monkeypatch.delenv("INPUT_ACCEPT_APPLE_SDK_LICENSE", raising=False)
    assert get_input("accept-apple-sdk-license", "false") == "false"

    monkeypatch.setenv("INPUT_ACCEPT_APPLE_SDK_LICENSE", "true")
    assert get_input("accept-apple-sdk-license", "false") == "true"

    monkeypatch.delenv("INPUT_ACCEPT_APPLE_SDK_LICENSE", raising=False)
    monkeypatch.setenv("INPUT_ACCEPT-APPLE-SDK-LICENSE", "yes")
    assert get_input("accept-apple-sdk-license", "false") == "yes"

    monkeypatch.setattr("platform.machine", lambda: "AMD64")
    assert get_host_arch() == "x86_64"
    monkeypatch.setattr("platform.machine", lambda: "arm64")
    assert get_host_arch() == "aarch64"


def test_run_setup_sdk_cache_dir_enforces_license_and_reuses_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from src.cli import run_setup
    from src.common import APPLE_SDK_SLA_URL

    cache_dir = tmp_path / "sdk-cache"
    sdk_ns = cache_dir / "sdk-v2" / "clt-latest-universal"
    macos_sdk = sdk_ns / "MacOSX.sdk"
    (macos_sdk / "System" / "Library" / "Frameworks").mkdir(parents=True)
    (macos_sdk / "SDKSettings.json").write_text('{"Version":"27.3"}', encoding="utf-8")

    rt_file = (
        sdk_ns
        / "clt-runtime"
        / "usr"
        / "lib"
        / "clang"
        / "21"
        / "lib"
        / "darwin"
        / "libclang_rt.osx.a"
    )
    rt_file.parent.mkdir(parents=True)
    rt_file.write_bytes(b"!<arch>\n")

    swift_dir = sdk_ns / "clt-runtime" / "usr" / "lib" / "swift" / "macosx"
    swift_dir.mkdir(parents=True)

    arch = get_host_arch()
    _ext = ".exe" if os.name == "nt" else ""
    rcodesign_cached = cache_dir / ("tools/rcodesign/0.29.0/windows-" + arch + "/bin/rcodesign.exe" if os.name == "nt" else f"tools/rcodesign/0.29.0/{arch}/bin/rcodesign")
    rcodesign_cached.parent.mkdir(parents=True)
    rcodesign_cached.write_text("#!/bin/sh\n", encoding="utf-8")

    dmg_cached = (
        cache_dir / "tools" / "libdmg-hfsplus" / LIBDMG_COMMIT_SHA / arch / "bin" / f"dmg{_ext}"
    )
    dmg_cached.parent.mkdir(parents=True)
    dmg_cached.write_text("#!/bin/sh\n", encoding="utf-8")

    gh_env = tmp_path / "github_env"
    gh_path = tmp_path / "github_path"
    gh_out = tmp_path / "github_output"
    gh_state = tmp_path / "github_state"
    for f in (gh_env, gh_path, gh_out, gh_state):
        f.write_text("", encoding="utf-8")

    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_ENV", str(gh_env))
    monkeypatch.setenv("GITHUB_PATH", str(gh_path))
    monkeypatch.setenv("GITHUB_OUTPUT", str(gh_out))
    monkeypatch.setenv("GITHUB_STATE", str(gh_state))
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path / "runner-temp"))
    monkeypatch.delenv("MACOS_CROSS_SCRUB_MANIFEST", raising=False)
    monkeypatch.setenv("INPUT_SDK-CACHE-DIR", str(cache_dir))
    monkeypatch.delenv("INPUT_LOCAL-SDK-PATH", raising=False)
    monkeypatch.delenv("INPUT_LOCAL_SDK_PATH", raising=False)

    # 1. Even with populated sdk-cache-dir, accept-apple-sdk-license='false' MUST fail closed!
    monkeypatch.setenv("INPUT_ACCEPT-APPLE-SDK-LICENSE", "false")
    monkeypatch.delenv("INPUT_ACCEPT_APPLE_SDK_LICENSE", raising=False)
    with pytest.raises(SystemExit) as exc:
        run_setup()
    assert exc.value.code != 0
    assert APPLE_SDK_SLA_URL in capsys.readouterr().err

    # 2. With accept-apple-sdk-license='true', reuses SDK + runtime + rcodesign + dmg in 0s
    #    and does NOT register sdk-cache-dir for post.mjs scrubbing (only work_dir is scrubbed)
    monkeypatch.setenv("INPUT_ACCEPT-APPLE-SDK-LICENSE", "true")
    monkeypatch.setattr("src.cli.install_apt_packages", lambda *a, **kw: None)

    outputs = run_setup()
    assert Path(outputs["sdk-path"]) == macos_sdk.resolve()
    assert Path(outputs["clang-rt-path"]) == rt_file.resolve()
    assert Path(outputs["rcodesign-path"]) == rcodesign_cached
    assert Path(outputs["dmg-path"]) == dmg_cached

    scrub_manifest = (tmp_path / "runner-temp" / ".macos-cross-scrub-paths").read_text(
        encoding="utf-8"
    )
    assert str(cache_dir.resolve()) not in scrub_manifest
    assert str((cache_dir / "sdk").resolve()) not in scrub_manifest


def test_clang_wrapper_print_prog_name_maps_to_llvm_macho_tools(tmp_path: Path) -> None:
    import os
    import shutil
    import subprocess

    staged = _make_fake_staged_sdk(tmp_path)
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    exported = export_toolchain_env(
        work_dir=work_dir,
        staged=staged,
        deployment_target="13.0",
        write_github_files=False,
    )
    wrapper = exported.wrappers["macos-arm64-clang"].with_suffix("")
    fake_bin = tmp_path / "fake-llvm-bin"
    fake_bin.mkdir()
    for tool in ("llvm-strip-21", "dsymutil-21"):
        p = fake_bin / tool
        p.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8", newline="\n")
        if os.name != "nt":
            p.chmod(0o755)

    bash_exe = shutil.which("bash")
    if bash_exe is None:
        return

    env = dict(os.environ)
    env["PATH"] = f"{fake_bin}{os.pathsep}{env.get('PATH', '')}"

    res_strip = subprocess.run(
        [bash_exe, str(wrapper), "-arch", "arm64", "--print-prog-name", "strip"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert res_strip.stdout.strip().endswith("llvm-strip-21")

    res_dsym = subprocess.run(
        [bash_exe, str(wrapper), "--print-prog-name=dsymutil"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert res_dsym.stdout.strip().endswith("dsymutil-21")


def test_go_wrapper_injects_ldflags_w_preserving_user_flags(tmp_path: Path) -> None:
    import os
    import shutil
    import subprocess

    staged = _make_fake_staged_sdk(tmp_path)
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    exported = export_toolchain_env(
        work_dir=work_dir,
        staged=staged,
        deployment_target="13.0",
        write_github_files=False,
    )
    go_wrapper = exported.wrappers["macos-go-arm64"]

    bash_exe = shutil.which("bash")
    if bash_exe is None:
        return

    fake_bin = tmp_path / "fake-go-bin"
    fake_bin.mkdir()
    fake_go = fake_bin / "go"
    fake_go.write_text(
        '#!/usr/bin/env bash\nfor a in "$@"; do printf "<%s>\\n" "$a"; done\n',
        encoding="utf-8",
        newline="\n",
    )
    if os.name != "nt":
        fake_go.chmod(0o755)

    env = dict(os.environ)
    env["PATH"] = f"{fake_bin}{os.pathsep}{env.get('PATH', '')}"

    def _run_go(*args: str) -> list[str]:
        res = subprocess.run(
            [bash_exe, str(go_wrapper), *args],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        return [ln.strip("<>") for ln in res.stdout.splitlines() if ln]

    win_b = " -B none" if os.name == "nt" else ""
    # 1. Plain `go build` gets `-ldflags=-w` (plus `-B none` on Windows per F19)
    assert _run_go("build", "-o", "out", ".") == ["build", f"-ldflags=-w{win_b}", "-o", "out", "."]
    # 2. Existing `-ldflags=...` preserves user flags and appends `-w` (plus `-B none` on Windows)
    assert _run_go("build", "-ldflags=-s -X main.v=1", "-o", "out", ".") == [
        "build",
        f"-ldflags=-s -X main.v=1 -w{win_b}",
        "-o",
        "out",
        ".",
    ]
    # 3. Existing `-ldflags "-s -w"` does not duplicate `-w` (and appends `-B none` on Windows)
    assert _run_go("build", "-ldflags", "-s -w", ".") == [
        "build",
        "-ldflags",
        f"-s -w{win_b}",
        ".",
    ]
    # 3b. Existing `-ldflags "-s -w -B none"` does not duplicate `-w` or `-B none`
    assert _run_go("build", "-ldflags", "-s -w -B none", ".") == [
        "build",
        "-ldflags",
        "-s -w -B none",
        ".",
    ]
    # 4. Non-build subcommand (`version`) passes through untouched
    assert _run_go("version") == ["version"]


def test_find_llvm_tool_descending_21_to_18_and_skips_swift_bundled_lld(tmp_path: Path) -> None:
    import os

    swift_bin = tmp_path / "swift-6.0.3" / "usr" / "bin"
    llvm_bin = tmp_path / "usr_bin"
    swift_bin.mkdir(parents=True)
    llvm_bin.mkdir(parents=True)

    # Swift bundled unversioned ld64.lld at front of PATH must NOT win over real LLVM ld64.lld
    swift_lld = swift_bin / "ld64.lld"
    real_lld_18 = llvm_bin / "ld64.lld-18"
    real_lld_21 = llvm_bin / "ld64.lld-21"
    for p in (swift_lld, real_lld_18, real_lld_21):
        p.write_text("#!/bin/sh\n", encoding="utf-8")
        if os.name != "nt":
            p.chmod(0o755)

    combined_path = os.pathsep.join([str(swift_bin), str(llvm_bin)])
    # Prefers 21 over 18 and over Swift's bundled unversioned ld64.lld
    assert (
        find_llvm_tool(
            "ld64.lld",
            path=combined_path,
            is_wsl=False,
            include_system_dirs=False,
        )
        == str(real_lld_21)
    )

    real_lld_21.unlink()
    assert (
        find_llvm_tool(
            "ld64.lld",
            path=combined_path,
            is_wsl=False,
            include_system_dirs=False,
        )
        == str(real_lld_18)
    )

    # Even unversioned non-Swift ld64.lld beats Swift-bundled ld64.lld
    real_lld_18.unlink()
    real_lld_unver = llvm_bin / "ld64.lld"
    real_lld_unver.write_text("#!/bin/sh\n", encoding="utf-8")
    if os.name != "nt":
        real_lld_unver.chmod(0o755)
    assert (
        find_llvm_tool(
            "ld64.lld",
            path=combined_path,
            is_wsl=False,
            include_system_dirs=False,
        )
        == str(real_lld_unver)
    )

    # Falls back to Swift-bundled tool only when no real LLVM exists
    real_lld_unver.unlink()
    assert (
        find_llvm_tool(
            "ld64.lld",
            path=combined_path,
            is_wsl=False,
            include_system_dirs=False,
        )
        == str(swift_lld)
    )
