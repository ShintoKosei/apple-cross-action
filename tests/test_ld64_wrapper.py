"""Unit tests for src.ld64_wrapper recursive path rewriting and runtime injection."""

from __future__ import annotations

import shlex
import sys
from pathlib import Path

import pytest

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from src import ld64_wrapper as ldw


def _make_fake_sdk_env(tmp_path: Path) -> dict[str, str]:
    sdk = tmp_path / "MacOSX15.2.sdk"
    (sdk / "usr" / "lib").mkdir(parents=True)
    (sdk / "System" / "Library" / "Frameworks").mkdir(parents=True)

    ios_sdk = tmp_path / "iPhoneOS18.2.sdk"
    (ios_sdk / "usr" / "lib").mkdir(parents=True)

    swift_dir = tmp_path / "clt" / "usr" / "lib" / "swift" / "macosx"
    swift_dir.mkdir(parents=True)

    clang_rt = tmp_path / "clt" / "usr" / "lib" / "clang" / "16" / "lib" / "darwin" / "libclang_rt.osx.a"
    clang_rt.parent.mkdir(parents=True)
    clang_rt.write_bytes(b"!<arch>\n")

    return {
        "MACOSX_SDKROOT": str(sdk),
        "IPHONEOS_SDKROOT": str(ios_sdk),
        "APPLE_SWIFT_LIB_DIR": str(swift_dir),
        "APPLE_CLANG_RT_OSX": str(clang_rt),
    }


def test_direct_argv_rewriting_and_injection(tmp_path: Path):
    env = _make_fake_sdk_env(tmp_path)
    raw_argv = [
        "-arch",
        "arm64",
        "-platform_version",
        "macos",
        "13.0.0",
        "15.2",
        "-syslibroot",
        "/Applications/Xcode_16.2.app/Contents/Developer/Platforms/MacOSX.platform/Developer/SDKs/MacOSX15.2.sdk",
        "-F/Library/Developer/CommandLineTools/SDKs/MacOSX15.sdk/System/Library/Frameworks",
        "-L/Applications/Xcode.app/Contents/Developer/Toolchains/XcodeDefault.xctoolchain/usr/lib/swift/macosx",
        "-rpath",
        "@executable_path/../Frameworks",
        "-o",
        str(tmp_path / "app"),
        str(tmp_path / "main.o"),
    ]

    rewritten, ctx = ldw.build_linker_args(raw_argv, env=env)
    try:
        assert env["MACOSX_SDKROOT"] in rewritten
        assert f"-F{env['MACOSX_SDKROOT']}/System/Library/Frameworks" in rewritten
        assert f"-L{env['MACOSX_SDKROOT']}/usr/lib" in rewritten
        assert f"-L{env['APPLE_SWIFT_LIB_DIR']}" in rewritten
        assert env["APPLE_CLANG_RT_OSX"] in rewritten
        # Ensure @executable_path is preserved verbatim (never treated as response file).
        assert "@executable_path/../Frameworks" in rewritten
        # Ensure zero unrewritten Xcode/CommandLineTools paths remain.
        assert not any("/Applications/Xcode" in a for a in rewritten)
        assert not any("/Library/Developer/CommandLineTools" in a for a in rewritten)
    finally:
        ctx.cleanup()


def test_nested_response_file_recursive_rewriting_and_cleanup(tmp_path: Path):
    env = _make_fake_sdk_env(tmp_path)

    inner_rsp = tmp_path / "inner.rsp"
    inner_rsp.write_text(
        "\n".join(
            [
                "-L/Library/Developer/CommandLineTools/SDKs/MacOSX.sdk/usr/lib",
                "/Applications/Xcode.app/Contents/Developer/Toolchains/XcodeDefault.xctoolchain/usr/lib/clang/16/lib/darwin/libclang_rt.osx.a",
                "-framework",
                "Foundation",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    outer_rsp = tmp_path / "outer.rsp"
    outer_rsp.write_text(
        f"-syslibroot\n"
        f"/Applications/Xcode.app/Contents/Developer/Platforms/MacOSX.platform/Developer/SDKs/MacOSX.sdk\n"
        f"@{inner_rsp}\n",
        encoding="utf-8",
    )

    rewritten, ctx = ldw.build_linker_args(["-arch", "arm64", f"@{outer_rsp}"], env=env)
    temp_paths = list(ctx.temp_files)
    assert len(temp_paths) == 2

    try:
        outer_arg = next(a for a in rewritten if a.startswith("@"))
        rewritten_outer = Path(outer_arg[1:])
        assert rewritten_outer.is_file()
        outer_tokens = ldw._split_response_tokens(rewritten_outer.read_text(encoding="utf-8"))
        assert env["MACOSX_SDKROOT"] in outer_tokens

        nested_arg = next(t for t in outer_tokens if t.startswith("@"))
        rewritten_inner = Path(nested_arg[1:])
        assert rewritten_inner.is_file()
        inner_tokens = ldw._split_response_tokens(rewritten_inner.read_text(encoding="utf-8"))
        assert f"-L{env['MACOSX_SDKROOT']}/usr/lib" in inner_tokens
        assert env["APPLE_CLANG_RT_OSX"] in inner_tokens
        assert not any("/Applications/Xcode" in t for t in inner_tokens)
        assert not any("/Library/Developer/CommandLineTools" in t for t in inner_tokens)
    finally:
        ctx.cleanup()

    for p in temp_paths:
        assert not p.exists()


def test_filelist_rewriting_and_ios_platform_detection(tmp_path: Path):
    env = _make_fake_sdk_env(tmp_path)
    fl = tmp_path / "libs.txt"
    fl.write_text(
        "/Applications/Xcode.app/Contents/Developer/Platforms/iPhoneOS.platform/Developer/SDKs/iPhoneOS18.2.sdk/usr/lib/libz.tbd\n",
        encoding="utf-8",
    )

    rewritten, ctx = ldw.build_linker_args(
        ["-platform_version", "ios", "15.0.0", "18.2", "-filelist", str(fl)],
        env=env,
    )
    try:
        fl_idx = rewritten.index("-filelist")
        rewritten_fl = Path(rewritten[fl_idx + 1])
        content = rewritten_fl.read_text(encoding="utf-8")
        assert f"{env['IPHONEOS_SDKROOT']}/usr/lib/libz.tbd" in content
        # macOS libclang_rt.osx.a must NOT be injected into an iOS link.
        assert env["APPLE_CLANG_RT_OSX"] not in rewritten
    finally:
        ctx.cleanup()


def test_relocatable_prelink_skips_library_injection(tmp_path: Path):
    env = _make_fake_sdk_env(tmp_path)
    rewritten, ctx = ldw.build_linker_args(
        ["-r", "-arch", "arm64", "-o", "merged.o", "a.o", "b.o"],
        env=env,
    )
    try:
        assert env["APPLE_CLANG_RT_OSX"] not in rewritten
        assert not any(a.startswith("-L") for a in rewritten)
    finally:
        ctx.cleanup()


def test_cyclic_response_file_raises(tmp_path: Path):
    env = _make_fake_sdk_env(tmp_path)
    rsp_a = tmp_path / "a.rsp"
    rsp_b = tmp_path / "b.rsp"
    rsp_a.write_text(f"@{rsp_b}\n", encoding="utf-8")
    rsp_b.write_text(f"@{rsp_a}\n", encoding="utf-8")

    with pytest.raises(RuntimeError, match="Cyclic @responsefile"):
        ldw.build_linker_args([f"@{rsp_a}"], env=env)


def test_apple_swift_macosx_lib_env_fallback(tmp_path: Path):
    env = _make_fake_sdk_env(tmp_path)
    swift_dir = env.pop("APPLE_SWIFT_LIB_DIR")
    env["APPLE_SWIFT_MACOSX_LIB"] = swift_dir

    rewritten, ctx = ldw.build_linker_args(["-arch", "arm64", "main.o"], env=env)
    try:
        assert f"-L{swift_dir}" in rewritten
    finally:
        ctx.cleanup()


def test_wsl_path_sanitization_and_skips_windows_lld_exe(tmp_path: Path):
    raw_path = (
        "/mnt/c/Program Files (x86)/LLVM/bin:"
        "/mnt/c/Windows/System32:"
        "/usr/local/bin:"
        "/opt/tools (x86)/bin:"
        "/usr/bin"
    )
    sanitized = ldw.sanitize_wsl_path(raw_path, is_wsl=True)
    assert "/mnt/c" not in sanitized
    assert "/usr/local/bin" in sanitized
    assert "/opt/tools (x86)/bin" in sanitized
    assert "/usr/bin" in sanitized

    # Place a Windows .exe earlier and a native Linux binary in a directory with spaces/(x86).
    win_shadow = tmp_path / "win_bin"
    win_shadow.mkdir()
    (win_shadow / "ld64.lld-18.exe").write_text("fake-win-exe", encoding="utf-8")

    linux_bin = tmp_path / "linux tools (x86)" / "bin"
    linux_bin.mkdir(parents=True)
    native_lld = linux_bin / "ld64.lld-18"
    native_lld.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    if ldw.os.name != "nt":
        native_lld.chmod(0o755)

    sep = ";" if ldw.os.name == "nt" else ":"
    env = {
        "WSL_DISTRO_NAME": "Ubuntu-24.04",
        "PATH": sep.join(
            [
                "/mnt/c/Program Files (x86)/LLVM/bin",
                str(win_shadow),
                str(linux_bin),
            ]
        ),
    }
    found = ldw.find_ld64_lld(env=env)
    assert Path(found) == native_lld
    assert not found.lower().endswith(".exe")


def test_ld64_descending_llvm_probe_avoids_swift_lld_and_adds_sdk_swift_lib(tmp_path: Path):
    swift_dir = tmp_path / "swift-usr-bin"
    swift_dir.mkdir()
    _ext = ".exe" if ldw.os.name == "nt" else ""
    for name in (f"swift{_ext}", f"ld64.lld{_ext}"):
        p = swift_dir / name
        p.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        if ldw.os.name != "nt":
            p.chmod(0o755)

    llvm_bin = tmp_path / "llvm-bin"
    llvm_bin.mkdir()
    for name in (f"ld64.lld-18{_ext}", f"ld64.lld-21{_ext}"):
        p = llvm_bin / name
        p.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        if ldw.os.name != "nt":
            p.chmod(0o755)

    sep = ";" if ldw.os.name == "nt" else ":"
    found = ldw.find_ld64_lld(env={"PATH": sep.join([str(swift_dir), str(llvm_bin)])})
    assert Path(found) == llvm_bin / f"ld64.lld-21{_ext}"

    # Probe invocation (--version) must not inject library search flags.
    env = _make_fake_sdk_env(tmp_path)
    (Path(env["MACOSX_SDKROOT"]) / "usr" / "lib" / "swift").mkdir(parents=True, exist_ok=True)
    probe_args, probe_ctx = ldw.build_linker_args(["--version"], env=env)
    try:
        assert probe_args == ["--version"]
    finally:
        probe_ctx.cleanup()

    # Normal link appends -L<sdkroot>/usr/lib/swift and infers -platform_version from legacy -macos_version_min.
    link_args, link_ctx = ldw.build_linker_args(
        ["-arch", "arm64", "-macos_version_min", "14.0", "main.o"], env=env
    )
    try:
        assert f"-L{Path(env['MACOSX_SDKROOT']) / 'usr' / 'lib' / 'swift'}" in link_args
        assert "-platform_version" in link_args
        assert "-macos_version_min" not in link_args
    finally:
        link_ctx.cleanup()


def test_ld64_strips_ios_version_min_and_injects_ios_clang_rt(tmp_path: Path):
    env = _make_fake_sdk_env(tmp_path)
    rt_dir = Path(env["APPLE_CLANG_RT_OSX"]).parent
    rt_ios = rt_dir / "libclang_rt.ios.a"
    rt_sim = rt_dir / "libclang_rt.iossim.a"
    rt_ios.write_bytes(b"!<arch>\n")
    rt_sim.write_bytes(b"!<arch>\n")

    ios_args, ios_ctx = ldw.build_linker_args(
        ["-arch", "arm64", "-ios_version_min", "16.0", "main.o"], env=env
    )
    try:
        assert "-ios_version_min" not in ios_args
        assert "16.0" in ios_args
        assert "-platform_version" in ios_args
        assert str(rt_ios) in ios_args
        assert env["APPLE_CLANG_RT_OSX"] not in ios_args
    finally:
        ios_ctx.cleanup()

    sim_args, sim_ctx = ldw.build_linker_args(
        ["-arch", "arm64", "-ios_simulator_version_min", "16.0", "main.o"], env=env
    )
    try:
        assert "-ios_simulator_version_min" not in sim_args
        assert str(rt_sim) in sim_args
    finally:
        sim_ctx.cleanup()


def test_format_response_token_escapes_windows_backslashes():
    raw = r"-LD:\a\_temp\iPhoneOS.sdk\usr\lib"
    formatted = ldw._format_response_token(raw)
    assert formatted == '"-LD:\\\\a\\\\_temp\\\\iPhoneOS.sdk\\\\usr\\\\lib"'
    assert ldw._split_response_tokens(formatted) == [raw]
