# SPDX-License-Identifier: Apache-2.0
"""Regression tests for v2.0.0 real open-source zero-stub closure (F47, F48, Bun __BUN, fat .a, miniapp)."""

from __future__ import annotations

import json
import os
import plistlib
import shutil
import struct
import zipfile
from pathlib import Path

import pytest

from src import ld64_wrapper, package_miniapp, rn_expo_ios_builder, rust_core


# ---------------------------------------------------------------------------
# F47: Expo / React Native Font Staging & UIAppFonts Registration
# ---------------------------------------------------------------------------


def test_stage_rn_expo_fonts_flattens_nested_metro_and_vector_icon_fonts(tmp_path: Path) -> None:
    """F47: stage_rn_expo_fonts flattens deep Metro/vector-icon TTFs into Fonts/ with zero symlinks."""
    proj = tmp_path / "expo-nav"
    res_stage = tmp_path / "resources"

    metro_font_dir = (
        res_stage
        / "assets"
        / "node_modules"
        / "@expo"
        / "vector-icons"
        / "build"
        / "vendor"
        / "react-native-vector-icons"
        / "Fonts"
    )
    metro_font_dir.mkdir(parents=True)
    (metro_font_dir / "MaterialIcons.ttf").write_bytes(b"\x00\x01\x00\x00MAT_FONT")
    (metro_font_dir / "Ionicons.ttf").write_bytes(b"\x00\x01\x00\x00ION_FONT")

    custom_font_dir = proj / "src" / "assets" / "fonts"
    custom_font_dir.mkdir(parents=True)
    (custom_font_dir / "SpaceMono-Regular.ttf").write_bytes(b"\x00\x01\x00\x00MONO_FONT")

    nm_font_dir = (
        proj
        / "node_modules"
        / "@expo"
        / "vector-icons"
        / "build"
        / "vendor"
        / "react-native-vector-icons"
        / "Fonts"
    )
    nm_font_dir.mkdir(parents=True)
    (nm_font_dir / "Feather.ttf").write_bytes(b"\x00\x01\x00\x00FEATHER")
    # Duplicate filename in node_modules should not overwrite the Metro-emitted copy
    (nm_font_dir / "MaterialIcons.ttf").write_bytes(b"\x00\x01\x00\x00DUP_MAT")

    ui_app_fonts = rn_expo_ios_builder.stage_rn_expo_fonts(proj, res_stage)

    assert ui_app_fonts == [
        "Fonts/Feather.ttf",
        "Fonts/Ionicons.ttf",
        "Fonts/MaterialIcons.ttf",
        "Fonts/SpaceMono-Regular.ttf",
    ]
    for rel in ui_app_fonts:
        fp = res_stage / rel
        assert fp.is_file()
        assert not fp.is_symlink()
    assert (res_stage / "Fonts" / "MaterialIcons.ttf").read_bytes() == b"\x00\x01\x00\x00MAT_FONT"


def test_stage_rn_expo_fonts_returns_empty_when_no_fonts(tmp_path: Path) -> None:
    proj = tmp_path / "empty-proj"
    res = tmp_path / "empty-res"
    proj.mkdir()
    res.mkdir()
    assert rn_expo_ios_builder.stage_rn_expo_fonts(proj, res) == []
    assert not (res / "Fonts").exists()


# ---------------------------------------------------------------------------
# F48: React Native Nested Sub-Podspec Exclusion & Expo Swift Pod Guard
# ---------------------------------------------------------------------------


def test_discover_rn_native_modules_skips_nested_react_native_subpodspecs(tmp_path: Path) -> None:
    """F48: Nested podspecs inside node_modules/react-native/ (e.g. React-RCTAppDelegate) must be skipped."""
    proj = tmp_path / "rn-app"
    rn_appdel = proj / "node_modules" / "react-native" / "Libraries" / "AppDelegate"
    rn_appdel.mkdir(parents=True)
    (rn_appdel / "React-RCTAppDelegate.podspec").write_text(
        "Pod::Spec.new { |s| s.dependency 'React-Core' }\n", encoding="utf-8"
    )
    (rn_appdel / "RCTAppDelegate.mm").write_text("// prebuilt inside React.xcframework\n", encoding="utf-8")

    third_party = proj / "node_modules" / "react-native-pure-objc"
    third_party.mkdir(parents=True)
    (third_party / "PureObjC.podspec").write_text(
        "Pod::Spec.new { |s| s.dependency 'React-Core' }\n", encoding="utf-8"
    )
    (third_party / "PureObjC.m").write_text("// pure objc module\n", encoding="utf-8")

    mods = rn_expo_ios_builder.discover_rn_native_modules(proj)
    names = [m.name for m in mods]
    assert "React-RCTAppDelegate" not in names
    assert "PureObjC" in names


def test_is_objc_autolinkable_rn_module_filters_expo_swift_bridges(tmp_path: Path) -> None:
    """F48: Mixed Swift+ObjC++ Expo bridge pods are skipped during prebuilt RCTAppDelegate ObjC links."""
    expo_root = tmp_path / "node_modules" / "expo"
    expo_mod = rn_expo_ios_builder.ReactNativeModuleInfo(
        name="Expo",
        root_dir=expo_root,
        source_files=[expo_root / "ios" / "EXAppDelegateWrapper.mm"],
    )
    swift_pod_root = tmp_path / "node_modules" / "expo-font"
    swift_mod = rn_expo_ios_builder.ReactNativeModuleInfo(
        name="ExpoFont",
        root_dir=swift_pod_root,
        source_files=[
            swift_pod_root / "ios" / "FontLoader.swift",
            swift_pod_root / "ios" / "FontBridge.mm",
        ],
    )
    objc_pod_root = tmp_path / "node_modules" / "rn-sample-objc"
    objc_mod = rn_expo_ios_builder.ReactNativeModuleInfo(
        name="RNSampleObjC",
        root_dir=objc_pod_root,
        source_files=[objc_pod_root / "ios" / "Sample.m", objc_pod_root / "ios" / "Helper.mm"],
    )

    assert rn_expo_ios_builder._is_objc_autolinkable_rn_module(expo_mod) is False
    assert rn_expo_ios_builder._is_objc_autolinkable_rn_module(swift_mod) is False
    assert rn_expo_ios_builder._is_objc_autolinkable_rn_module(objc_mod) is True


# ---------------------------------------------------------------------------
# Bun __BUN Segment Non-Truncation Under Pure-Rust Mach-O Re-Signing
# ---------------------------------------------------------------------------


def _build_synthetic_bun_macho64(bun_payload: bytes) -> bytes:
    """Build a minimal valid 64-bit arm64 Mach-O with __TEXT, __BUN (before __LINKEDIT), and __LINKEDIT."""
    page = 0x4000  # 16 KiB arm64 page size
    # Layout:
    #   [0x0000 .. 0x4000): __TEXT (header + load commands + code)
    #   [0x4000 .. 0x8000): __BUN  (Bun single-file JS bundle + `---- Bun! ----` trailer)
    #   [0x8000 .. 0xC000): __LINKEDIT (re-signed in place by pure-Rust codesign)
    assert len(bun_payload) <= page

    def seg64(name: bytes, vmaddr: int, vmsize: int, fileoff: int, filesize: int, maxprot: int, initprot: int) -> bytes:
        segname = name.ljust(16, b"\x00")[:16]
        # LC_SEGMENT_64 (0x19), cmdsize = 72 (no sections)
        return struct.pack(
            "<II16sQQQQIIII",
            0x19,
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

    lc_pagezero = seg64(b"__PAGEZERO", 0, 0x100000000, 0, 0, 0, 0)
    lc_text = seg64(b"__TEXT", 0x100000000, page, 0, page, 5, 5)
    lc_bun = seg64(b"__BUN", 0x100004000, page, page, page, 3, 3)
    lc_linkedit = seg64(b"__LINKEDIT", 0x100008000, page, 2 * page, page, 1, 1)
    # LC_BUILD_VERSION (0x32): platform=MACOS(1), minos=13.0.0, sdk=14.0.0, ntools=0
    lc_build_ver = struct.pack("<IIIIII", 0x32, 24, 1, 0x000D0000, 0x000E0000, 0)
    cmds = lc_pagezero + lc_text + lc_bun + lc_linkedit + lc_build_ver

    # mach_header_64: magic, cputype=ARM64, cpusubtype=0, filetype=MH_EXECUTE(2), ncmds=5, sizeofcmds, flags, reserved
    hdr = struct.pack("<IIIIIIII", 0xFEEDFACF, 0x0100000C, 0, 2, 5, len(cmds), 0x00200085, 0)
    text_seg = (hdr + cmds).ljust(page, b"\x00")
    bun_seg = bun_payload.ljust(page, b"\x00")
    linkedit_seg = b"\x00" * page
    return text_seg + bun_seg + linkedit_seg


def test_pure_rust_codesign_preserves_bun_segment_byte_exact(tmp_path: Path) -> None:
    """Pure-Rust codesign must rewrite only __LINKEDIT and keep __BUN segment + trailer byte-exact."""
    rust_bin = rust_core.get_rust_core_binary(auto_build=False)
    if rust_bin is None:
        pytest.skip("apple-cross-core native binary not available in test environment")

    bun_trailer = b"console.log('marked');\n" + b"X" * 2048 + b"\n---- Bun! ----\x00"
    macho_path = tmp_path / "bun-marked-arm64"
    macho_path.write_bytes(_build_synthetic_bun_macho64(bun_trailer))

    raw_before = macho_path.read_bytes()
    bun_slice_before = raw_before[0x4000:0x8000]
    assert b"---- Bun! ----" in bun_slice_before

    res = rust_core.run_rust_codesign_adhoc(macho_path, identifier="org.markedjs.bun.test")
    assert res is not None and res.get("ok") is True

    raw_after = macho_path.read_bytes()
    assert raw_after[0x4000:0x8000] == bun_slice_before
    assert b"---- Bun! ----" in raw_after[0x4000:0x8000]

    verify_res = rust_core.run_rust_macho_verify([macho_path], strict_codesign=True)
    assert verify_res is not None and verify_res.get("ok") is True


# ---------------------------------------------------------------------------
# Multi-Arch 0xCAFEBABE Fat Static Archive (.a) Auto-Thinning
# ---------------------------------------------------------------------------


def _pack_fat_static_archive(slices: list[tuple[int, int, bytes]]) -> bytes:
    """Build a valid 0xCAFEBABE Mach-O Universal fat container wrapping static `!<arch>\\n` payloads."""
    nfat = len(slices)
    align_bits = 3
    align = 1 << align_bits
    offset = (8 + nfat * 20 + align - 1) & ~(align - 1)
    headers = bytearray(struct.pack(">II", 0xCAFEBABE, nfat))
    body = bytearray()
    cur = offset
    for cputype, cpusubtype, blob in slices:
        headers.extend(struct.pack(">IIIII", cputype, cpusubtype, cur, len(blob), align_bits))
        body.extend(b"\x00" * (cur - (len(headers) + (nfat * 20 - (len(headers) - 8)) + len(body))) if False else b"")
        cur = (cur + len(blob) + align - 1) & ~(align - 1)

    out = bytearray(headers)
    cur_off = offset
    for _cputype, _cpusubtype, blob in slices:
        out.extend(b"\x00" * (cur_off - len(out)))
        out.extend(blob)
        cur_off = (cur_off + len(blob) + align - 1) & ~(align - 1)
    return bytes(out)


def test_ld64_wrapper_auto_thins_0xcafebabe_fat_static_archive(tmp_path: Path) -> None:
    """Verify 0xCAFEBABE multi-arch fat .a auto-thins cleanly to arm64 and x86_64 thin archives."""
    arm64_ar = b"!<arch>\n" + b"arm64_zlib_slice_payload".ljust(64, b"\n")
    x64_ar = b"!<arch>\n" + b"x86_64_zlib_slice_payload".ljust(64, b"\n")
    fat_bytes = _pack_fat_static_archive([
        (0x0100000C, 0, arm64_ar),
        (0x01000007, 3, x64_ar),
    ])
    fat_path = tmp_path / "libz_fat.a"
    fat_path.write_bytes(fat_bytes)
    assert fat_path.read_bytes()[:4] == b"\xca\xfe\xba\xbe"

    ctx = ld64_wrapper.LinkerContext(platform="macos", macosx_sdk=str(tmp_path))
    try:
        thin_arm = ld64_wrapper._maybe_thin_static_archive(fat_path, "arm64", ctx)
        thin_x64 = ld64_wrapper._maybe_thin_static_archive(fat_path, "x86_64", ctx)
        assert thin_arm is not None and thin_arm.read_bytes() == arm64_ar
        assert thin_x64 is not None and thin_x64.read_bytes() == x64_ar
    finally:
        for tf in ctx.temp_files:
            tf.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# package-miniapp Web Bundle Staging & AltStore Feed Validation
# ---------------------------------------------------------------------------


def test_package_miniapp_dual_platform_webview_templates_for_2048() -> None:
    """Verify package_miniapp renders authentic WKWebView + SceneDelegate templates for iOS & macOS."""
    ios_m = package_miniapp.render_webview_ios_main_m(respect_safe_area=True)
    assert "WKWebView" in ios_m
    assert "UIWindowSceneDelegate" in ios_m
    assert "UIApplicationMain" in ios_m
    assert "index.html" in ios_m

    mac_m = package_miniapp.render_webview_macos_main_m(title="2048")
    assert "WKWebView" in mac_m
    assert "NSApplication" in mac_m
    assert "2048" in mac_m
    assert "index.html" in mac_m
