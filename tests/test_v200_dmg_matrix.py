"""Unit tests for v2.0.0 macOS DMG packaging fixes (Mach-O headerpad reclamation, icon plist injection, Zig CC SDK args, UDZO invariants)."""

from __future__ import annotations

import plistlib
import struct
import zlib
from pathlib import Path

import pytest

from src.export_env import export_toolchain_env
from src.fetch_apple_clt import SDKStageResult
from src.package_macos import (
    FAT_MAGIC,
    LC_SEGMENT_64,
    MH_MAGIC_64,
    _LC_CODE_SIGNATURE,
    _LC_DATA_IN_CODE,
    _LC_FUNCTION_STARTS,
    _ensure_bundle_icon_plist_key,
    assemble_native_app_bundle,
    build_info_plist,
    ensure_macho64_codesig_headerpad,
    package_macos,
)
from src.udif_dmg_writer import create_udzo_dmg, verify_udzo_payload


def _make_minimal_png(path: Path, size: int = 32) -> Path:
    rows = bytearray()
    for _ in range(size):
        rows.append(0)
        rows.extend((30, 120, 220) * size)

    def _chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(rows), 6)
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b""))
    return path


def _build_synthetic_thin_macho64(
    *,
    cputype: int = 0x01000007,
    free_pad: int = 8,
    include_empty_func_starts: bool = True,
    func_starts_datasize: int = 0,
    include_codesig: bool = False,
) -> bytes:
    """Construct a minimal valid 64-bit Mach-O with controllable header padding and linkedit commands."""
    cmds = bytearray()
    ncmds = 0

    # Placeholder LC_SEGMENT_64 (__TEXT) with 1 section (__text)
    seg_cmdsize = 72 + 80
    sec_offset_placeholder_pos = 72 + 48
    seg_buf = bytearray(seg_cmdsize)
    struct.pack_into("<II", seg_buf, 0, LC_SEGMENT_64, seg_cmdsize)
    seg_buf[8:14] = b"__TEXT"
    struct.pack_into("<QQQQIIII", seg_buf, 24, 0x100000000, 0x1000, 0, 0x1000, 5, 5, 1, 0)
    seg_buf[72:78] = b"__text"
    seg_buf[88:94] = b"__TEXT"
    struct.pack_into("<QQIIIIIIII", seg_buf, 72 + 32, 0x100000000, 16, 0, 2, 0, 0, 0x80000400, 0, 0, 0)
    cmds.extend(seg_buf)
    ncmds += 1

    if include_empty_func_starts:
        cmds.extend(struct.pack("<IIII", _LC_FUNCTION_STARTS, 16, 0x200, func_starts_datasize))
        ncmds += 1

    if include_codesig:
        cmds.extend(struct.pack("<IIII", _LC_CODE_SIGNATURE, 16, 0x300, 64))
        ncmds += 1

    sizeofcmds = len(cmds)
    first_sec_off = 32 + sizeofcmds + free_pad
    struct.pack_into("<I", cmds, sec_offset_placeholder_pos, first_sec_off)
    struct.pack_into("<Q", cmds, 72 + 32, 0x100000000 + first_sec_off)

    header = struct.pack("<IIIIIIII", MH_MAGIC_64, cputype, 3, 2, ncmds, sizeofcmds, 0, 0)
    body = bytearray(0x1000)
    body[:32] = header
    body[32 : 32 + sizeofcmds] = cmds
    body[first_sec_off : first_sec_off + 16] = b"\x90" * 16
    return bytes(body)


def test_reclaim_macho64_headerpad_thin_zig_x64(tmp_path: Path) -> None:
    bin_p = tmp_path / "zls-x64"
    raw = _build_synthetic_thin_macho64(
        cputype=0x01000007,
        free_pad=8,
        include_empty_func_starts=True,
        func_starts_datasize=0,
        include_codesig=False,
    )
    bin_p.write_bytes(raw)
    orig_len = len(raw)

    assert ensure_macho64_codesig_headerpad(bin_p) is True
    updated = bin_p.read_bytes()
    assert len(updated) == orig_len
    _, _, _, _, ncmds, sizeofcmds, _, _ = struct.unpack_from("<IIIIIIII", updated, 0)
    assert ncmds == 1
    assert sizeofcmds == 152
    # Second invocation is an idempotent no-op because free pad is now 24 >= 16
    assert ensure_macho64_codesig_headerpad(bin_p) is False


def test_reclaim_macho64_headerpad_universal2_only_touches_tight_slice(tmp_path: Path) -> None:
    x64_slice = _build_synthetic_thin_macho64(
        cputype=0x01000007,
        free_pad=8,
        include_empty_func_starts=True,
        func_starts_datasize=0,
        include_codesig=False,
    )
    arm64_slice = _build_synthetic_thin_macho64(
        cputype=0x0100000C,
        free_pad=0,
        include_empty_func_starts=True,
        func_starts_datasize=0,
        include_codesig=True,
    )
    x64_off = 0x1000
    arm64_off = 0x2000
    fat = bytearray(arm64_off + len(arm64_slice))
    struct.pack_into(">II", fat, 0, FAT_MAGIC, 2)
    struct.pack_into(">IIIII", fat, 8, 0x01000007, 3, x64_off, len(x64_slice), 12)
    struct.pack_into(">IIIII", fat, 28, 0x0100000C, 0, arm64_off, len(arm64_slice), 12)
    fat[x64_off : x64_off + len(x64_slice)] = x64_slice
    fat[arm64_off : arm64_off + len(arm64_slice)] = arm64_slice

    uni_p = tmp_path / "zls-universal"
    uni_p.write_bytes(bytes(fat))

    assert ensure_macho64_codesig_headerpad(uni_p) is True
    after = uni_p.read_bytes()
    assert len(after) == len(fat)
    # x64 slice had empty LC_FUNCTION_STARTS reclaimed
    _, _, _, _, x64_ncmds, _, _, _ = struct.unpack_from("<IIIIIIII", after, x64_off)
    assert x64_ncmds == 1
    # arm64 slice already had LC_CODE_SIGNATURE and remained byte-for-byte identical
    assert after[arm64_off : arm64_off + len(arm64_slice)] == arm64_slice


def test_reclaim_macho64_headerpad_preserves_nonempty_commands_and_adequate_pad(tmp_path: Path) -> None:
    nonempty = tmp_path / "nonempty"
    nonempty.write_bytes(
        _build_synthetic_thin_macho64(
            free_pad=8,
            include_empty_func_starts=True,
            func_starts_datasize=64,
            include_codesig=False,
        )
    )
    assert ensure_macho64_codesig_headerpad(nonempty) is False

    ample_pad = tmp_path / "ample"
    ample_pad.write_bytes(
        _build_synthetic_thin_macho64(
            free_pad=32,
            include_empty_func_starts=True,
            func_starts_datasize=0,
            include_codesig=False,
        )
    )
    assert ensure_macho64_codesig_headerpad(ample_pad) is False


def test_icon_plist_injection_for_external_plist_and_mode2_bundle(tmp_path: Path) -> None:
    png = _make_minimal_png(tmp_path / "icon.png")
    dummy_bin = tmp_path / "MyAppBin"
    dummy_bin.write_bytes(
        _build_synthetic_thin_macho64(cputype=0x0100000C, free_pad=32, include_codesig=True)
    )

    # 1. Mode 1 with external Info.plist lacking CFBundleIconFile
    ext_plist = tmp_path / "ExternalInfo.plist"
    ext_plist.write_bytes(
        build_info_plist(app_name="MyApp", bundle_id="org.example.myapp", version="1.0", has_icon=False)
    )
    app1 = assemble_native_app_bundle(
        binary_path=dummy_bin,
        app_bundle=tmp_path / "MyApp.app",
        app_name="MyApp",
        bundle_id="org.example.myapp",
        version="1.0",
        icon_path=str(png),
        info_plist_path=str(ext_plist),
    )
    plist1 = plistlib.loads((app1 / "Contents" / "Info.plist").read_bytes())
    assert plist1["CFBundleIconFile"] == "AppIcon"
    assert (app1 / "Contents" / "Resources" / "AppIcon.icns").read_bytes()[:4] == b"icns"

    # 2. Existing custom CFBundleIconFile must not be overwritten
    plist1["CFBundleIconFile"] = "CustomIcon"
    (app1 / "Contents" / "Info.plist").write_bytes(plistlib.dumps(plist1, fmt=plistlib.FMT_XML))
    assert _ensure_bundle_icon_plist_key(app1) is False
    assert plistlib.loads((app1 / "Contents" / "Info.plist").read_bytes())["CFBundleIconFile"] == "CustomIcon"

    # 3. Empty string CFBundleIconFile (like Xcode template Info-macOS.plist) gets repaired
    plist1["CFBundleIconFile"] = ""
    (app1 / "Contents" / "Info.plist").write_bytes(plistlib.dumps(plist1, fmt=plistlib.FMT_XML))
    assert _ensure_bundle_icon_plist_key(app1) is True
    assert plistlib.loads((app1 / "Contents" / "Info.plist").read_bytes())["CFBundleIconFile"] == "AppIcon"


def test_export_env_emits_zig_cc_sdk_args_and_preserves_legacy_zig_sdk_args(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh_env = tmp_path / "gh_env"
    gh_path = tmp_path / "gh_path"
    gh_env.write_text("", encoding="utf-8")
    gh_path.write_text("", encoding="utf-8")
    monkeypatch.setenv("GITHUB_ENV", str(gh_env))
    monkeypatch.setenv("GITHUB_PATH", str(gh_path))

    sdk = tmp_path / "MacOSX.sdk"
    fw = sdk / "System" / "Library" / "Frameworks"
    ul = sdk / "usr" / "lib"
    ios_sdk = tmp_path / "iPhoneOS.sdk"
    ios_fw = ios_sdk / "System" / "Library" / "Frameworks"
    ios_ul = ios_sdk / "usr" / "lib"
    for d in (fw, ul, ios_fw, ios_ul):
        d.mkdir(parents=True)

    exported = export_toolchain_env(
        work_dir=tmp_path / "work",
        staged=SDKStageResult(sdk_path=sdk, iphoneos_sdk_path=ios_sdk),
        deployment_target="13.0",
    )
    # Legacy ZIG_MACOS_SDK_ARGS stays intact
    assert exported.env_vars["ZIG_MACOS_SDK_ARGS"] == f"-isysroot {sdk} -F{fw} -L{ul}"
    # New ZIG_CC_MACOS_SDK_ARGS / ZIG_CC_IOS_SDK_ARGS use space-separated -iframework / -F / -L for `zig cc`
    assert exported.env_vars["ZIG_CC_MACOS_SDK_ARGS"] == (
        f"-isysroot {sdk} -iframework {fw} -F {fw} -L {ul}"
    )
    assert exported.env_vars["ZIG_CC_IOS_SDK_ARGS"] == (
        f"-isysroot {ios_sdk} -iframework {ios_fw} -F {ios_fw} -L {ios_ul}"
    )


def test_udzo_dmg_preserves_applications_symlink_icns_and_0755_mode(tmp_path: Path) -> None:
    png = _make_minimal_png(tmp_path / "badge.png")
    bin_p = tmp_path / "DemoApp"
    bin_p.write_bytes(
        _build_synthetic_thin_macho64(cputype=0x0100000C, free_pad=32, include_codesig=True)
    )
    app_dir = assemble_native_app_bundle(
        binary_path=bin_p,
        app_bundle=tmp_path / "stage" / "DemoApp.app",
        app_name="DemoApp",
        bundle_id="org.example.demo",
        version="2.0.0",
        icon_path=str(png),
    )
    dmg_p = tmp_path / "DemoApp-macos-arm64.dmg"
    create_udzo_dmg(app_dir, dmg_p, volume_name="DemoApp")

    rep = verify_udzo_payload(dmg_p)
    apps_entry = rep.entries["/Applications"]
    assert apps_entry.is_symlink and apps_entry.symlink_target == "/Applications"
    exe_entry = rep.entries["/DemoApp.app/Contents/MacOS/DemoApp"]
    assert (exe_entry.mode & 0o777) == 0o755
    assert "/DemoApp.app/Contents/Resources/AppIcon.icns" in rep.entries
