# SPDX-License-Identifier: Apache-2.0
"""Unit tests for F25 three-layer non-macOS macOS-only framework guard."""

from __future__ import annotations

import json
import struct
import sys
from pathlib import Path

import pytest

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from src import ld64_wrapper, synthesize_ios_sdk, verify_artifacts


def _make_macho64_with_dylib(
    *,
    platform: int,
    dylib_path: str,
    load_cmd: int = verify_artifacts.LC_LOAD_DYLIB,
) -> bytes:
    """Build a minimal valid 64-bit Mach-O with LC_BUILD_VERSION and one dylib load command."""
    cmds: list[bytes] = []
    cmds.append(
        struct.pack(
            "<II16sQQQQIIII",
            verify_artifacts.LC_SEGMENT_64,
            72,
            b"__TEXT".ljust(16, b"\x00"),
            0x100000000,
            0x4000,
            0,
            0x1000,
            5,
            5,
            0,
            0,
        )
    )
    cmds.append(
        struct.pack(
            "<IIIIII",
            verify_artifacts.LC_BUILD_VERSION,
            24,
            platform,
            0x00100000,
            0x001B0300,
            0,
        )
    )
    nb = dylib_path.encode("utf-8") + b"\x00"
    csz = ((24 + len(nb) + 7) // 8) * 8
    cmds.append(
        struct.pack("<IIIIII", load_cmd, csz, 24, 2, 0x00010000, 0x00010000)
        + nb
        + (b"\x00" * (csz - 24 - len(nb)))
    )
    all_cmds = b"".join(cmds)
    hdr = struct.pack(
        "<IIIIIIII",
        verify_artifacts.MH_MAGIC_64,
        verify_artifacts.CPU_TYPE_ARM64,
        0,
        verify_artifacts.MH_EXECUTE,
        len(cmds),
        len(all_cmds),
        0,
        0,
    )
    buf = bytearray(0x1000)
    buf[0:32] = hdr
    buf[32 : 32 + len(all_cmds)] = all_cmds
    return bytes(buf)


def test_f25_layer1_synthesize_sdk_strips_macos_only_tbds_and_modules(tmp_path: Path) -> None:
    assert synthesize_ios_sdk._SYNTHESIS_SCHEMA_VERSION == 39
    assert "ApplicationServices" in synthesize_ios_sdk._MACOS_ONLY_FRAMEWORKS
    assert "Carbon" in synthesize_ios_sdk._MACOS_ONLY_FRAMEWORKS
    assert "AppKit" in synthesize_ios_sdk._MACOS_ONLY_FRAMEWORKS
    assert "Cocoa" in synthesize_ios_sdk._MACOS_ONLY_FRAMEWORKS
    assert len(synthesize_ios_sdk._MACOS_ONLY_FRAMEWORKS) >= 18

    mac_sdk = tmp_path / "MacOSX27.3.sdk"
    (mac_sdk / "usr" / "include").mkdir(parents=True)
    (mac_sdk / "SDKSettings.json").write_text(json.dumps({"Version": "27.3"}), encoding="utf-8")

    # Populate ApplicationServices (with Versions/A + subframework headers), Carbon, AppKit, and CoreServices
    for fw_name in ("ApplicationServices", "Carbon", "AppKit", "CoreServices"):
        fw = mac_sdk / "System" / "Library" / "Frameworks" / f"{fw_name}.framework"
        (fw / "Headers").mkdir(parents=True)
        (fw / "Headers" / f"{fw_name}.h").write_text(f"// {fw_name}\n", encoding="utf-8")
        (fw / "Modules").mkdir(parents=True)
        (fw / "Modules" / "module.modulemap").write_text(f'framework module {fw_name} {{}}\n', encoding="utf-8")
        (fw / "Versions" / "A" / "Modules").mkdir(parents=True)
        (fw / "Versions" / "A" / "Modules" / "module.modulemap").write_text(f'framework module {fw_name} {{}}\n', encoding="utf-8")
        tbd = (
            "--- !tapi-tbd\ntbd-version: 4\ntargets: [ arm64-macos ]\n"
            f"install-name: '/System/Library/Frameworks/{fw_name}.framework/Versions/A/{fw_name}'\n...\n"
        )
        (fw / f"{fw_name}.tbd").write_text(tbd, encoding="utf-8")
        (fw / "Versions" / "A" / f"{fw_name}.tbd").write_text(tbd, encoding="utf-8")

    # Populate CoreAudio & AVFoundation swiftinterfaces to verify CoreAudio re-export on synthesized iOS SDK
    ca_mod = mac_sdk / "usr/lib/swift/CoreAudio.swiftmodule"
    ca_mod.mkdir(parents=True)
    (ca_mod / "arm64e-apple-ios-macabi.swiftinterface").write_text(
        "// swift-module-flags: -target arm64e-apple-ios16.0-macabi -module-name CoreAudio\n"
        "import Swift\npublic struct UnsafeMutableAudioBufferListPointer {}\n",
        encoding="utf-8",
    )
    avf_mod = mac_sdk / "usr/lib/swift/AVFoundation.swiftmodule"
    avf_mod.mkdir(parents=True)
    (avf_mod / "arm64e-apple-ios-macabi.swiftinterface").write_text(
        "// swift-module-flags: -target arm64e-apple-ios16.0-macabi -module-name AVFoundation\n"
        "import Swift\n",
        encoding="utf-8",
    )

    # Add subframework headers under CoreServices and ApplicationServices to verify only CoreServices is bridged
    cs_sub = mac_sdk / "System/Library/Frameworks/CoreServices.framework/Frameworks/OSServices.framework/Headers"
    cs_sub.mkdir(parents=True)
    (cs_sub / "CSIdentityBase.h").write_text("// cs\n", encoding="utf-8")
    as_sub = mac_sdk / "System/Library/Frameworks/ApplicationServices.framework/Frameworks/ATS.framework/Headers"
    as_sub.mkdir(parents=True)
    (as_sub / "ATSTypes.h").write_text("// ats\n", encoding="utf-8")

    out_sdk = synthesize_ios_sdk.synthesize_ios_sdk(
        mac_sdk,
        tmp_path / "iPhoneOS.sdk",
        platform="iphoneos",
        ios_deployment_target="16.0",
    )

    # CoreServices stays intact and bridged
    assert (out_sdk / "System/Library/Frameworks/CoreServices.framework/CoreServices.tbd").is_file()
    assert (out_sdk / "System/Library/Frameworks/CoreServices.framework/Headers/CSIdentityBase.h").exists()

    # AVFoundation re-exports CoreAudio on iOS so UnsafeMutableAudioBufferListPointer stays in scope
    avf_out = (out_sdk / "usr/lib/swift/AVFoundation.swiftmodule/arm64-apple-ios.swiftinterface").read_text(encoding="utf-8")
    assert "@_exported import CoreAudio" in avf_out

    # ApplicationServices must NOT be bridged, and ALL .tbd & Modules must be stripped
    as_root = out_sdk / "System/Library/Frameworks/ApplicationServices.framework"
    assert not (as_root / "Headers/ATSTypes.h").exists()
    assert not list(as_root.rglob("*.tbd"))
    assert not (as_root / "Modules").exists()
    assert not (as_root / "Versions/A/Modules").exists()

    # Carbon & AppKit must have zero .tbd and zero Modules
    for forbidden in ("Carbon", "AppKit"):
        fw_out = out_sdk / f"System/Library/Frameworks/{forbidden}.framework"
        assert not list(fw_out.rglob("*.tbd")) if fw_out.exists() else True
        assert not (fw_out / "Modules").exists()


def test_f25_layer2_ld64_wrapper_remaps_applicationservices_and_adds_dead_strip_dylibs(tmp_path: Path) -> None:
    ios_sdk = tmp_path / "iPhoneOS.sdk"
    (ios_sdk / "usr/lib").mkdir(parents=True)
    (ios_sdk / "System/Library/Frameworks").mkdir(parents=True)
    mac_sdk = tmp_path / "MacOSX.sdk"
    (mac_sdk / "usr/lib").mkdir(parents=True)
    (mac_sdk / "System/Library/Frameworks").mkdir(parents=True)
    env = {"IPHONEOS_SDKROOT": str(ios_sdk), "MACOSX_SDKROOT": str(mac_sdk)}

    # 1. Direct argv on iOS: ApplicationServices -> CoreGraphics/CoreText/ImageIO, Carbon/AppKit stripped, -dead_strip_dylibs added
    rsp = tmp_path / "extra.rsp"
    rsp.write_text("-weak_framework ApplicationServices\n-framework Carbon\n", encoding="utf-8")
    args_ios, ctx_ios = ld64_wrapper.build_linker_args(
        [
            "-platform_version", "ios", "16.0", "27.3",
            "-framework", "UIKit",
            "-framework", "ApplicationServices",
            "-framework", "AppKit",
            f"@{rsp}",
            "main.o", "-o", "App",
        ],
        env=env,
    )
    try:
        flat = ld64_wrapper._collect_all_tokens_for_inspection(args_ios)
        assert "ApplicationServices" not in flat
        assert "AppKit" not in flat
        assert "Carbon" not in flat
        assert "CoreGraphics" in flat
        assert "CoreText" in flat
        assert "ImageIO" in flat
        assert "-dead_strip_dylibs" in args_ios
    finally:
        ctx_ios.cleanup()

    # 2. Respects -no_dead_strip_inits_and_terms and -r (does not inject -dead_strip_dylibs)
    for opt in ("-no_dead_strip_inits_and_terms", "-r"):
        args_no_ds, ctx_no_ds = ld64_wrapper.build_linker_args(
            ["-platform_version", "ios", "16.0", "27.3", opt, "main.o", "-o", "App"],
            env=env,
        )
        try:
            assert "-dead_strip_dylibs" not in args_no_ds
        finally:
            ctx_no_ds.cleanup()

    # 3. macOS target keeps ApplicationServices & AppKit intact and does not force -dead_strip_dylibs
    args_mac, ctx_mac = ld64_wrapper.build_linker_args(
        ["-platform_version", "macos", "13.0", "27.3", "-framework", "ApplicationServices", "-framework", "AppKit", "main.o", "-o", "MacApp"],
        env=env,
    )
    try:
        assert "ApplicationServices" in args_mac
        assert "AppKit" in args_mac
        assert "-dead_strip_dylibs" not in args_mac
    finally:
        ctx_mac.cleanup()


def test_f25_layer3_verify_macho_linkage_rejects_macos_only_frameworks_on_non_macos(tmp_path: Path) -> None:
    # 1. iOS Mach-O linking ApplicationServices via LC_LOAD_DYLIB -> MUST raise VerificationError
    bad_ios = tmp_path / "BadIOSApp"
    bad_ios.write_bytes(
        _make_macho64_with_dylib(
            platform=verify_artifacts.PLATFORM_IOS,
            dylib_path="/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices",
            load_cmd=verify_artifacts.LC_LOAD_DYLIB,
        )
    )
    with pytest.raises(verify_artifacts.VerificationError, match="ApplicationServices"):
        verify_artifacts.verify_macho_linkage(bad_ios)

    # 2. visionOS Mach-O reexporting Carbon via LC_REEXPORT_DYLIB -> MUST raise VerificationError
    bad_vis = tmp_path / "BadVisionApp"
    bad_vis.write_bytes(
        _make_macho64_with_dylib(
            platform=verify_artifacts.PLATFORM_XROS,
            dylib_path="/System/Library/Frameworks/Carbon.framework/Versions/A/Carbon",
            load_cmd=verify_artifacts.LC_REEXPORT_DYLIB,
        )
    )
    with pytest.raises(verify_artifacts.VerificationError, match="Carbon"):
        verify_artifacts.verify_macho_linkage(bad_vis)

    # 3. macOS Mach-O linking ApplicationServices -> ALLOWED
    good_mac = tmp_path / "GoodMacApp"
    good_mac.write_bytes(
        _make_macho64_with_dylib(
            platform=verify_artifacts.PLATFORM_MACOS,
            dylib_path="/System/Library/Frameworks/ApplicationServices.framework/Versions/A/ApplicationServices",
            load_cmd=verify_artifacts.LC_LOAD_DYLIB,
        )
    )
    verify_artifacts.verify_macho_linkage(good_mac)

    # 4. iOS Mach-O linking CoreGraphics / UIKit -> ALLOWED
    good_ios = tmp_path / "GoodIOSApp"
    good_ios.write_bytes(
        _make_macho64_with_dylib(
            platform=verify_artifacts.PLATFORM_IOS,
            dylib_path="/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics",
            load_cmd=verify_artifacts.LC_LOAD_DYLIB,
        )
    )
    verify_artifacts.verify_macho_linkage(good_ios)


def test_f25_detect_target_platform_expands_nested_rsp_and_guards_cycles(tmp_path: Path) -> None:
    inner_rsp = tmp_path / "inner.rsp"
    outer_rsp = tmp_path / "outer.rsp"
    inner_rsp.write_text("-platform_version ios 16.0 27.3\n-framework ApplicationServices\n", encoding="utf-8")
    outer_rsp.write_text(f"-rpath @executable_path/Frameworks\n@{inner_rsp}\n", encoding="utf-8")

    # Nested @rsp detection must infer 'ios' instead of falling back to 'macos'
    assert ld64_wrapper.detect_target_platform([f"@{outer_rsp}", "main.o"]) == "ios"

    # Non-response @rpath / -install_name arguments must NOT break platform detection
    assert ld64_wrapper.detect_target_platform(["-install_name", "@rpath/Foo.framework/Foo", "-rpath", "@loader_path/Frameworks"]) == "macos"

    # Cyclic @responsefiles must terminate safely without infinite recursion
    cyc_a = tmp_path / "cyc_a.rsp"
    cyc_b = tmp_path / "cyc_b.rsp"
    cyc_a.write_text(f"@{cyc_b}\n-ios_version_min 16.0\n", encoding="utf-8")
    cyc_b.write_text(f"@{cyc_a}\n", encoding="utf-8")
    assert ld64_wrapper.detect_target_platform([f"@{cyc_a}"]) == "ios"

    # Full build_linker_args with platform inside nested @rsp must trigger F25 remap + -dead_strip_dylibs
    ios_sdk = tmp_path / "iPhoneOS.sdk"
    (ios_sdk / "usr" / "lib").mkdir(parents=True)
    (ios_sdk / "System" / "Library" / "Frameworks").mkdir(parents=True)
    env = {"IPHONEOS_SDKROOT": str(ios_sdk), "MACOSX_SDKROOT": str(ios_sdk)}
    args_rsp, ctx_rsp = ld64_wrapper.build_linker_args([f"@{outer_rsp}", "main.o", "-o", "App"], env=env)
    try:
        assert ctx_rsp.platform == "ios"
        assert "-dead_strip_dylibs" in args_rsp
        flat = ld64_wrapper._collect_all_tokens_for_inspection(args_rsp)
        assert "ApplicationServices" not in flat
        assert "CoreGraphics" in flat and "CoreText" in flat and "ImageIO" in flat
    finally:
        ctx_rsp.cleanup()
