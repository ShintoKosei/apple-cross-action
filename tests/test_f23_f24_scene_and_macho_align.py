# SPDX-License-Identifier: Apache-2.0
"""Comprehensive unit tests for F23 (iOS UIKit scene bridge) and F24 (Mach-O stroff alignment & Info.plist expansion)."""

from __future__ import annotations

import os
import plistlib
import struct
import sys
from pathlib import Path

import pytest

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from src import (
    export_env,
    ios_scene_bridge,
    ld64_wrapper,
    macho_align,
    package_ios,
    package_macos,
    verify_artifacts,
    xcodeproj_builder,
)


def _build_synthetic_macho64(
    *,
    cputype: int = 0x0100000C,  # arm64
    filetype: int = 0x2,  # MH_EXECUTE
    stroff_misalign: int = 4,
    include_code_sig: bool = False,
    zero_gap_before_cs: int = 0,
    include_extra_tables: bool = True,
    linked_dylibs: tuple[str, ...] = (),
    objc_classnames: tuple[str, ...] = (),
    extra_sym_strings: tuple[str, ...] = (),
    header_pad: int = 512,
    big_endian: bool = False,
) -> bytes:
    """Build a realistic synthetic 64-bit Mach-O binary for alignment & scene-bridge testing."""
    endian = ">" if big_endian else "<"
    page_sz = 0x4000 if cputype == 0x0100000C else 0x1000

    # Prepare __TEXT content (with optional __objc_classname section)
    objc_blob = b"\x00".join(s.encode("ascii") for s in objc_classnames) + (b"\x00" if objc_classnames else b"")
    text_section_off = 0x1000
    text_section_sz = max(len(objc_blob), 16)
    linkedit_off = 0x2000

    # Construct __LINKEDIT sub-tables in order:
    # dyld_info / func_starts / dysymtab / symtab.sym / [optional misalign pad] / symtab.str / [gap] / codesig / note
    cur = linkedit_off
    cursor_blobs: list[tuple[int, bytes]] = []

    def _alloc(raw: bytes, align: int = 1) -> tuple[int, int]:
        nonlocal cur
        if align > 1:
            rem = cur % align
            if rem:
                cur += align - rem
        off = cur
        cursor_blobs.append((off, raw))
        cur += len(raw)
        return off, len(raw)

    rebase_off, rebase_sz = _alloc(b"\x01\x02\x03\x04", 4) if include_extra_tables else (0, 0)
    func_off, func_sz = _alloc(b"\x10\x20\x30\x40", 4) if include_extra_tables else (0, 0)
    ind_off, ind_sz = _alloc(b"\x00\x00\x00\x00", 4) if include_extra_tables else (0, 0)
    sym_off, sym_sz = _alloc(b"\x00" * 16, 8)  # 1 nlist_64 entry

    # Force specific stroff alignment (e.g. mod 8 == 4)
    desired_mod = stroff_misalign % 8
    while (cur % 8) != desired_mod:
        cur += 1

    str_entries = ["", "_main", *extra_sym_strings]
    str_blob = b"\x00".join(s.encode("ascii") for s in str_entries) + b"\x00"
    str_off, str_sz = _alloc(str_blob, 1)

    note_off = 0
    note_sz = 0
    cs_off = 0
    cs_sz = 0
    if include_code_sig:
        cur += zero_gap_before_cs
        if zero_gap_before_cs == 0:
            # 16-byte align code signature initially
            rem = cur % 16
            if rem:
                cur += 16 - rem
        # Minimal valid CS_SuperBlob with CodeDirectory slot
        cd_payload = struct.pack(">II", 0xFADE0C02, 44) + (b"\x00" * 36)
        sb_len = 12 + 8 + len(cd_payload)
        sb = struct.pack(">III", 0xFADE0CC0, sb_len, 1) + struct.pack(">II", 0, 20) + cd_payload
        cs_off, cs_sz = _alloc(sb, 1)
    elif include_extra_tables:
        note_off, note_sz = _alloc(b"NOTE_DATA_123456", 4)

    linkedit_filesz = cur - linkedit_off
    linkedit_vmsz = ((linkedit_filesz + page_sz - 1) // page_sz) * page_sz

    # Build load commands
    cmds: list[bytes] = []

    # 1. LC_SEGMENT_64 __TEXT (+ optional __objc_classname section)
    if objc_blob:
        sec_hdr = struct.pack(
            f"{endian}16s16sQQIIIIIIII",
            b"__objc_classname".ljust(16, b"\x00"),
            b"__TEXT".ljust(16, b"\x00"),
            0x100000000 + text_section_off,
            len(objc_blob),
            text_section_off,
            0,
            0,
            0,
            0,
            0,
            0,
            0,
        )
        text_cmd = (
            struct.pack(
                f"{endian}II16sQQQQIIII",
                0x19,
                72 + 80,
                b"__TEXT".ljust(16, b"\x00"),
                0x100000000,
                page_sz,
                0,
                linkedit_off,
                5,
                5,
                1,
                0,
            )
            + sec_hdr
        )
    else:
        text_cmd = struct.pack(
            f"{endian}II16sQQQQIIII",
            0x19,
            72,
            b"__TEXT".ljust(16, b"\x00"),
            0x100000000,
            page_sz,
            0,
            linkedit_off,
            5,
            5,
            0,
            0,
        )
    cmds.append(text_cmd)

    # 2. LC_SEGMENT_64 __LINKEDIT
    cmds.append(
        struct.pack(
            f"{endian}II16sQQQQIIII",
            0x19,
            72,
            b"__LINKEDIT".ljust(16, b"\x00"),
            0x100000000 + page_sz,
            linkedit_vmsz,
            linkedit_off,
            linkedit_filesz,
            1,
            1,
            0,
            0,
        )
    )

    # 3. LC_BUILD_VERSION (iOS 16.0)
    cmds.append(struct.pack(f"{endian}IIIIII", 0x32, 24, 2, 0x00100000, 0x001B0300, 0))

    # 4. LC_SYMTAB
    cmds.append(struct.pack(f"{endian}IIIIII", 0x02, 24, sym_off, 1, str_off, str_sz))

    if include_extra_tables:
        # LC_DYSYMTAB (80 bytes)
        cmds.append(
            struct.pack(
                f"{endian}IIIIIIIIIIIIIIIIIIII",
                0x0B,
                80,
                0,
                0,
                0,
                0,
                0,
                0,
                0,
                0,
                0,
                0,
                0,
                0,
                ind_off,
                1,
                0,
                0,
                0,
                0,
            )
        )
        # LC_DYLD_INFO_ONLY (48 bytes)
        cmds.append(
            struct.pack(
                f"{endian}IIIIIIIIIIII",
                0x80000022,
                48,
                rebase_off,
                rebase_sz,
                0,
                0,
                0,
                0,
                0,
                0,
                0,
                0,
            )
        )
        # LC_FUNCTION_STARTS (16 bytes)
        cmds.append(struct.pack(f"{endian}IIII", 0x26, 16, func_off, func_sz))
        if note_sz > 0:
            # LC_NOTE (40 bytes)
            cmds.append(
                struct.pack(
                    f"{endian}II16sQQ",
                    0x31,
                    40,
                    b"test-note".ljust(16, b"\x00"),
                    note_off,
                    note_sz,
                )
            )

    if include_code_sig:
        cmds.append(struct.pack(f"{endian}IIII", 0x1D, 16, cs_off, cs_sz))

    for dylib in linked_dylibs:
        nb = dylib.encode("utf-8") + b"\x00"
        csz = ((24 + len(nb) + 7) // 8) * 8
        cmds.append(
            struct.pack(f"{endian}IIIIII", 0x0C, csz, 24, 2, 0x00010000, 0x00010000)
            + nb
            + b"\x00" * (csz - 24 - len(nb))
        )

    all_cmds = b"".join(cmds)
    assert 32 + len(all_cmds) + header_pad <= text_section_off or header_pad == 0
    hdr = struct.pack(
        f"{endian}IIIIIIII",
        0xFEEDFACF,
        cputype,
        0,
        filetype,
        len(cmds),
        len(all_cmds),
        0,
        0,
    )

    buf = bytearray(cur)
    buf[0:32] = hdr
    buf[32 : 32 + len(all_cmds)] = all_cmds
    if objc_blob:
        buf[text_section_off : text_section_off + len(objc_blob)] = objc_blob
    for off, raw in cursor_blobs:
        buf[off : off + len(raw)] = raw
    return bytes(buf)


def _read_symtab_and_linkedit(data: bytes, endian: str = "<") -> dict[str, int]:
    ncmds = struct.unpack_from(f"{endian}I", data, 16)[0]
    pos = 32
    out: dict[str, int] = {}
    for _ in range(ncmds):
        cmd, cmdsize = struct.unpack_from(f"{endian}II", data, pos)
        if cmd == 0x02:
            out["symoff"], out["nsyms"], out["stroff"], out["strsize"] = struct.unpack_from(
                f"{endian}IIII", data, pos + 8
            )
        elif cmd == 0x19:
            seg = data[pos + 8 : pos + 24].split(b"\x00", 1)[0]
            if seg == b"__LINKEDIT":
                out["le_vmaddr"], out["le_vmsize"], out["le_fileoff"], out["le_filesize"] = struct.unpack_from(
                    f"{endian}QQQQ", data, pos + 24
                )
        elif cmd == 0x1D:
            out["cs_off"], out["cs_size"] = struct.unpack_from(f"{endian}II", data, pos + 8)
        elif cmd == 0x31:
            out["note_off"], out["note_size"] = struct.unpack_from(f"{endian}QQ", data, pos + 24)
        pos += cmdsize
    return out


# ---------------------------------------------------------------------------
# F24 Tests: 64-bit Mach-O LC_SYMTAB.stroff Alignment & verify_artifacts Gate
# ---------------------------------------------------------------------------


def test_align_thin_macho64_general_insertion_and_verify_gate(tmp_path: Path) -> None:
    raw = _build_synthetic_macho64(stroff_misalign=4, include_code_sig=True, zero_gap_before_cs=0, extra_sym_strings=("_ab",))
    before = _read_symtab_and_linkedit(raw)
    assert before["stroff"] % 8 == 4

    bad_path = tmp_path / "BadMachO"
    bad_path.write_bytes(raw)
    with pytest.raises(verify_artifacts.VerificationError, match="mis-aligned LINKEDIT string pool"):
        verify_artifacts.verify_macho(bad_path, expected_platform=2, require_code_signature=True)

    changed = macho_align.align_macho64_linkedit_stroff_file(bad_path)
    assert changed is True
    fixed = bad_path.read_bytes()
    after = _read_symtab_and_linkedit(fixed)
    assert after["stroff"] % 8 == 0
    assert after["stroff"] == before["stroff"] + 4
    assert after["cs_off"] % 16 == 0
    assert after["le_filesize"] > before["le_filesize"]
    assert after["le_vmsize"] % 0x4000 == 0
    assert fixed[after["stroff"] : after["stroff"] + after["strsize"]] == raw[before["stroff"] : before["stroff"] + before["strsize"]]

    # Idempotent on second call and passes strict verify_macho
    assert macho_align.align_macho64_linkedit_stroff_file(bad_path) is False
    res = verify_artifacts.verify_macho(bad_path, expected_platform=2, require_code_signature=True)
    assert res.archs == ("arm64",)


def test_align_thin_macho64_zero_growth_fast_path_and_lc_note() -> None:
    # Zero-growth fast path when >= pad zero bytes precede LC_CODE_SIGNATURE
    raw_zg = _build_synthetic_macho64(stroff_misalign=4, include_code_sig=True, zero_gap_before_cs=8)
    before_zg = _read_symtab_and_linkedit(raw_zg)
    out_zg, changed_zg = macho_align.align_thin_macho64_linkedit_stroff(raw_zg)
    assert changed_zg is True
    assert len(out_zg) == len(raw_zg)
    after_zg = _read_symtab_and_linkedit(out_zg)
    assert after_zg["stroff"] == before_zg["stroff"] + 4
    assert after_zg["cs_off"] == before_zg["cs_off"]
    assert out_zg[after_zg["stroff"] : after_zg["stroff"] + after_zg["strsize"]] == raw_zg[before_zg["stroff"] : before_zg["stroff"] + before_zg["strsize"]]

    # LC_NOTE 64-bit offset shifts cleanly when following strtab
    raw_note = _build_synthetic_macho64(stroff_misalign=4, include_code_sig=False, include_extra_tables=True)
    b_note = _read_symtab_and_linkedit(raw_note)
    out_note, ch_note = macho_align.align_thin_macho64_linkedit_stroff(raw_note)
    assert ch_note is True
    a_note = _read_symtab_and_linkedit(out_note)
    assert a_note["stroff"] % 8 == 0
    assert a_note["note_off"] == b_note["note_off"] + 4
    assert out_note[a_note["note_off"] : a_note["note_off"] + a_note["note_size"]] == b"NOTE_DATA_123456"


def test_align_universal_fat_macho_and_skip_fat_static_archive(tmp_path: Path) -> None:
    sl_arm = _build_synthetic_macho64(cputype=0x0100000C, stroff_misalign=4, include_code_sig=True)
    sl_x64 = _build_synthetic_macho64(cputype=0x01000007, stroff_misalign=4, include_code_sig=True)
    align_bits = 14
    page = 1 << align_bits
    off1 = page
    off2 = ((off1 + len(sl_arm) + page - 1) // page) * page
    fat = bytearray(off2 + len(sl_x64))
    struct.pack_into(">II", fat, 0, 0xCAFEBABE, 2)
    struct.pack_into(">IIIII", fat, 8, 0x0100000C, 0, off1, len(sl_arm), align_bits)
    struct.pack_into(">IIIII", fat, 28, 0x01000007, 0, off2, len(sl_x64), align_bits)
    fat[off1 : off1 + len(sl_arm)] = sl_arm
    fat[off2 : off2 + len(sl_x64)] = sl_x64

    fat_p = tmp_path / "UniversalBin"
    fat_p.write_bytes(bytes(fat))
    assert macho_align.align_macho64_linkedit_stroff_file(fat_p) is True
    res = verify_artifacts.verify_macho(fat_p, expected_archs=["arm64", "x86_64"], expected_platform=2, require_code_signature=True)
    assert set(res.archs) == {"arm64", "x86_64"}

    # Fat static archive (ar magic inside slice) must be skipped untouched
    ar_slice = b"!<arch>\n" + b"0" * 64
    fat_ar = bytearray(page + len(ar_slice))
    struct.pack_into(">II", fat_ar, 0, 0xCAFEBABE, 1)
    struct.pack_into(">IIIII", fat_ar, 8, 0x0100000C, 0, page, len(ar_slice), align_bits)
    fat_ar[page : page + len(ar_slice)] = ar_slice
    out_ar, ch_ar = macho_align.align_macho64_linkedit_stroff_bytes(bytes(fat_ar))
    assert ch_ar is False and out_ar == bytes(fat_ar)


def test_align_rejects_overlapping_table_or_segment() -> None:
    raw = bytearray(_build_synthetic_macho64(stroff_misalign=4, include_code_sig=False))
    # Corrupt LC_SYMTAB nsyms so symtab overlaps stroff
    ncmds = struct.unpack_from("<I", raw, 16)[0]
    pos = 32
    for _ in range(ncmds):
        cmd, cmdsize = struct.unpack_from("<II", raw, pos)
        if cmd == 0x02:
            struct.pack_into("<I", raw, pos + 12, 2)  # 2*16=32B <= EOF, crosses stroff
            break
        pos += cmdsize
    with pytest.raises(ValueError, match="crosses LC_SYMTAB.stroff"):
        macho_align.align_thin_macho64_linkedit_stroff(bytes(raw))
    struct.pack_into("<I", raw, pos + 12, 99)  # exceeds EOF
    with pytest.raises(ValueError, match="exceeds file size"):
        macho_align.align_thin_macho64_linkedit_stroff(bytes(raw))


def test_sign_ios_and_macos_align_nested_framework_and_appex_before_rcodesign(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = tmp_path / "Demo.app"
    fw = app / "Frameworks" / "Sub.framework"
    appex = app / "PlugIns" / "Ext.appex"
    fw.mkdir(parents=True)
    appex.mkdir(parents=True)
    bad = _build_synthetic_macho64(stroff_misalign=4, include_code_sig=False)
    (app / "Demo").write_bytes(bad)
    (fw / "Sub").write_bytes(bad)
    (fw / "Info.plist").write_bytes(plistlib.dumps({"CFBundleExecutable": "Sub", "CFBundleIdentifier": "com.ex.sub"}))
    (appex / "Ext").write_bytes(bad)
    (appex / "Info.plist").write_bytes(plistlib.dumps({"CFBundleExecutable": "Ext", "CFBundleIdentifier": "com.ex.ext"}))
    (app / "Info.plist").write_bytes(plistlib.dumps({"CFBundleExecutable": "Demo", "CFBundleIdentifier": "com.ex.demo"}))

    seen_stroff_mod8: list[tuple[str, int]] = []

    def fake_run_cmd(cmd: list[str], **_kw: object) -> None:
        for p in (app / "Demo", fw / "Sub", appex / "Ext"):
            info = _read_symtab_and_linkedit(p.read_bytes())
            seen_stroff_mod8.append((p.name, info["stroff"] % 8))

    monkeypatch.setattr(package_ios, "_find_tool", lambda *_a, **_k: "/fake/rcodesign")
    monkeypatch.setattr(package_ios, "run_cmd", fake_run_cmd)
    package_ios.sign_ios_app_bundle(app, work_dir=tmp_path / "work")
    assert seen_stroff_mod8
    assert all(mod == 0 for _name, mod in seen_stroff_mod8)


# ---------------------------------------------------------------------------
# F24 Tests: Xcodeproj Info.plist Cycle Guard & Placeholder Expansion
# ---------------------------------------------------------------------------


def test_xcodeproj_expand_cycle_guard_and_info_plist_placeholder_cleanup(tmp_path: Path) -> None:
    cyclic = {
        "MARKETING_VERSION": "$(MARKETING_VERSION)",
        "A": "$(B)",
        "B": "$(A)",
        "GOOD": "2.4.1",
        "DUP": "$(GOOD)-$(GOOD)",
    }
    assert xcodeproj_builder.expand_build_setting("$(MARKETING_VERSION)", cyclic) == ""
    assert xcodeproj_builder.expand_build_setting("$(A)", cyclic) == ""
    assert xcodeproj_builder.expand_build_setting("$(DUP)", cyclic) == "2.4.1-2.4.1"

    info_src = tmp_path / "Info.plist"
    info_src.write_bytes(
        plistlib.dumps(
            {
                "CFBundleShortVersionString": "$(MARKETING_VERSION)",
                "CFBundleVersion": "${CURRENT_PROJECT_VERSION}",
                "keychainAccessGroupIdentifier": "$(DEVELOPMENT_TEAM).io.element.elementx",
                "nested": {"deep": "$(UNDEFINED_VAR)value"},
            }
        )
    )
    settings = {
        "INFOPLIST_FILE": "Info.plist",
        "MARKETING_VERSION": "$(MARKETING_VERSION)",
        "CURRENT_PROJECT_VERSION": "${CURRENT_PROJECT_VERSION}",
        "INFOPLIST_KEY_CFBundleShortVersionString": "$(MARKETING_VERSION)",
        "INFOPLIST_KEY_CFBundleVersion": "$(CURRENT_PROJECT_VERSION)",
    }
    plist = xcodeproj_builder.synthesize_info_plist(
        settings=settings,
        platform="ios",
        app_name="ElementX",
        bundle_id="io.element.elementx",
        version="",
        short_version="",
        deployment_target="18.5",
        project_root=tmp_path,
    )
    assert plist["CFBundleShortVersionString"] == "1.0"
    assert plist["CFBundleVersion"] == "1"
    assert plist["keychainAccessGroupIdentifier"] == "io.element.elementx"
    assert plist["nested"]["deep"] == "value"
    serialized = plistlib.dumps(plist).decode("utf-8")
    assert "$(" not in serialized and "${" not in serialized


# ---------------------------------------------------------------------------
# F23 Tests: Pure UIKit Scene Bridge Inspector, LC_LOAD_DYLIB, ld64, package_ios
# ---------------------------------------------------------------------------


def test_inspect_ios_binary_scene_profile_distinguishes_uikit_swiftui_and_custom_delegates(tmp_path: Path) -> None:
    # 1. Pure UIKit binary with protocol names (UIWindowSceneDelegate) must NOT false-positive as custom delegate
    uikit_bin = tmp_path / "PureUIKit"
    uikit_bin.write_bytes(
        _build_synthetic_macho64(
            stroff_misalign=0,
            linked_dylibs=("/System/Library/Frameworks/UIKit.framework/UIKit",),
            objc_classnames=("AppDelegate", "UIWindowSceneDelegate", "_UISceneDelegate"),
            extra_sym_strings=("_OBJC_CLASS_$_AppDelegate",),
        )
    )
    prof_ui = ios_scene_bridge.inspect_ios_binary_scene_profile(uikit_bin)
    assert prof_ui["links_uikit"] is True
    assert prof_ui["links_swiftui"] is False
    assert prof_ui["has_bridge_class"] is False
    assert prof_ui["has_custom_scene_delegate"] is False

    # 2. SwiftUI binary
    sui_bin = tmp_path / "SwiftUIApp"
    sui_bin.write_bytes(
        _build_synthetic_macho64(
            stroff_misalign=0,
            linked_dylibs=(
                "/System/Library/Frameworks/UIKit.framework/UIKit",
                "/System/Library/Frameworks/SwiftUI.framework/SwiftUI",
            ),
        )
    )
    prof_sui = ios_scene_bridge.inspect_ios_binary_scene_profile(sui_bin)
    assert prof_sui["links_swiftui"] is True

    # 3. Custom SceneDelegate binary
    cust_bin = tmp_path / "CustomSceneApp"
    cust_bin.write_bytes(
        _build_synthetic_macho64(
            stroff_misalign=0,
            linked_dylibs=("/System/Library/Frameworks/UIKit.framework/UIKit",),
            objc_classnames=("MyCustomSceneDelegate",),
        )
    )
    prof_cust = ios_scene_bridge.inspect_ios_binary_scene_profile(cust_bin)
    assert prof_cust["has_custom_scene_delegate"] is True
    assert prof_cust["custom_scene_delegate_names"] == ["MyCustomSceneDelegate"]

    # 3b. Exact Xcode template class name "SceneDelegate" (zero prefix) must match
    exact_sd_bin = tmp_path / "ExactSceneDelegateApp"
    exact_sd_bin.write_bytes(
        _build_synthetic_macho64(
            stroff_misalign=0,
            linked_dylibs=("/System/Library/Frameworks/UIKit.framework/UIKit",),
            objc_classnames=(
                "SceneDelegate",
                "UISceneDelegate",
                "UIWindowSceneDelegate",
                "_UISceneDelegate",
                ios_scene_bridge.BRIDGE_CLASS_NAME,
            ),
        )
    )
    prof_exact = ios_scene_bridge.inspect_ios_binary_scene_profile(exact_sd_bin)
    assert prof_exact["has_custom_scene_delegate"] is True
    assert prof_exact["custom_scene_delegate_names"] == ["SceneDelegate"]

    # 4. Binary linked with __AppleCrossSceneBridgeDelegate
    bridged_bin = tmp_path / "BridgedApp"
    bridged_bin.write_bytes(
        _build_synthetic_macho64(
            stroff_misalign=0,
            linked_dylibs=("/System/Library/Frameworks/UIKit.framework/UIKit",),
            objc_classnames=(ios_scene_bridge.BRIDGE_CLASS_NAME,),
        )
    )
    prof_br = ios_scene_bridge.inspect_ios_binary_scene_profile(bridged_bin)
    assert prof_br["has_bridge_class"] is True
    assert prof_br["has_custom_scene_delegate"] is False


def test_inject_lc_load_dylib_and_preserve_stroff_alignment(tmp_path: Path) -> None:
    bin_p = tmp_path / "LegacyUIKit"
    bin_p.write_bytes(
        _build_synthetic_macho64(
            stroff_misalign=4,
            linked_dylibs=("/System/Library/Frameworks/UIKit.framework/UIKit",),
            header_pad=512,
        )
    )
    assert ios_scene_bridge.inject_lc_load_dylib(bin_p) is True
    # Idempotent second call
    assert ios_scene_bridge.inject_lc_load_dylib(bin_p) is False

    prof = ios_scene_bridge.inspect_ios_binary_scene_profile(bin_p)
    assert prof["has_bridge_class"] is True
    info = _read_symtab_and_linkedit(bin_p.read_bytes())
    assert info["stroff"] % 8 == 0


def test_ld64_wrapper_auto_links_scene_bridge_only_for_pure_uikit_ios_executables(tmp_path: Path) -> None:
    bridge_obj = tmp_path / "apple_cross_scene_bridge_ios.o"
    bridge_obj.write_bytes(b"fake-obj")
    ios_sdk = tmp_path / "iPhoneOS.sdk"
    (ios_sdk / "usr/lib").mkdir(parents=True)
    (ios_sdk / "System/Library/Frameworks").mkdir(parents=True)
    env = {
        "IPHONEOS_SDKROOT": str(ios_sdk),
        "APPLE_CROSS_IOS_SCENE_BRIDGE_OBJ": str(bridge_obj),
    }

    # Pure UIKit iOS executable -> auto-appends bridge .o + -u symbol
    args_ui, _ = ld64_wrapper.build_linker_args(
        ["-platform_version", "ios", "16.0", "27.3", "-framework", "UIKit", "main.o", "-o", "App"],
        env=env,
    )
    assert str(bridge_obj) in args_ui
    assert "-u" in args_ui
    assert ios_scene_bridge.BRIDGE_CLASS_SYMBOL in args_ui

    # SwiftUI executable -> skipped
    args_sui, _ = ld64_wrapper.build_linker_args(
        ["-platform_version", "ios", "16.0", "27.3", "-framework", "UIKit", "-framework", "SwiftUI", "main.o", "-o", "App"],
        env=env,
    )
    assert str(bridge_obj) not in args_sui

    # Dynamic library (-dylib) -> skipped
    args_dy, _ = ld64_wrapper.build_linker_args(
        ["-platform_version", "ios", "16.0", "27.3", "-dylib", "-framework", "UIKit", "lib.o", "-o", "libfoo.dylib"],
        env=env,
    )
    assert str(bridge_obj) not in args_dy


def test_package_ios_assemble_auto_configures_bridge_and_injects_dylib(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_dylib = tmp_path / "libAppleCrossSceneBridge_ios.dylib"
    fake_dylib.write_bytes(_build_synthetic_macho64(filetype=0x6, stroff_misalign=0))
    monkeypatch.setenv("APPLE_CROSS_IOS_SCENE_BRIDGE_DYLIB", str(fake_dylib))

    # Case 1: Pure UIKit binary without bridge -> injects dylib + sets UISceneDelegateClassName
    raw_uikit = tmp_path / "PrebuiltUIKit"
    raw_uikit.write_bytes(
        _build_synthetic_macho64(
            stroff_misalign=0,
            linked_dylibs=("/System/Library/Frameworks/UIKit.framework/UIKit",),
        )
    )
    ext_plist = tmp_path / "ExtInfo.plist"
    ext_plist.write_bytes(
        plistlib.dumps(
            {
                "CFBundleExecutable": "PrebuiltApp",
                "CFBundleIdentifier": "com.example.prebuilt",
                "UIApplicationSceneManifest": {
                    "UIApplicationSupportsMultipleScenes": False,
                    "UISceneConfigurations": {},
                },
            }
        )
    )
    app1 = package_ios.assemble_ios_app_bundle(
        app_bundle=tmp_path / "PrebuiltApp.app",
        app_name="PrebuiltApp",
        bundle_id="com.example.prebuilt",
        arm64_binary=str(raw_uikit),
        info_plist_path=str(ext_plist),
    )
    assert (app1 / "Frameworks" / ios_scene_bridge.BRIDGE_DYLIB_BASENAME).is_file()
    p1 = plistlib.loads((app1 / "Info.plist").read_bytes())
    roles = p1["UIApplicationSceneManifest"]["UISceneConfigurations"]["UIWindowSceneSessionRoleApplication"]
    assert roles[0]["UISceneDelegateClassName"] == ios_scene_bridge.BRIDGE_CLASS_NAME

    # Case 2: SwiftUI binary -> preserves empty UISceneConfigurations and does NOT inject dylib
    raw_sui = tmp_path / "SwiftUIBin"
    raw_sui.write_bytes(
        _build_synthetic_macho64(
            stroff_misalign=0,
            linked_dylibs=(
                "/System/Library/Frameworks/UIKit.framework/UIKit",
                "/System/Library/Frameworks/SwiftUI.framework/SwiftUI",
            ),
        )
    )
    app2 = package_ios.assemble_ios_app_bundle(
        app_bundle=tmp_path / "SwiftUIApp.app",
        app_name="SwiftUIApp",
        bundle_id="com.example.swiftui",
        arm64_binary=str(raw_sui),
    )
    assert not (app2 / "Frameworks" / ios_scene_bridge.BRIDGE_DYLIB_BASENAME).exists()
    p2 = plistlib.loads((app2 / "Info.plist").read_bytes())
    assert p2["UIApplicationSceneManifest"]["UISceneConfigurations"] == {}

    # Case 3: Explicit scene_delegate_class wins over automatic bridge
    app3 = package_ios.assemble_ios_app_bundle(
        app_bundle=tmp_path / "ExplicitApp.app",
        app_name="ExplicitApp",
        bundle_id="com.example.explicit",
        arm64_binary=str(raw_uikit),
        scene_delegate_class="CustomExplicitSceneDelegate",
    )
    p3 = plistlib.loads((app3 / "Info.plist").read_bytes())
    roles3 = p3["UIApplicationSceneManifest"]["UISceneConfigurations"]["UIWindowSceneSessionRoleApplication"]
    assert roles3[0]["UISceneDelegateClassName"] == "CustomExplicitSceneDelegate"


def test_f20_prune_flattened_framework_duplicate_apps(tmp_path: Path) -> None:
    app = tmp_path / "TogaDemo.app"
    fw = app / "Contents" / "Frameworks" / "Python.framework"
    (fw / "Versions" / "3.13" / "Resources" / "Python.app" / "Contents").mkdir(parents=True)
    (fw / "Versions" / "Current" / "Resources" / "Python.app" / "Contents").mkdir(parents=True)
    (fw / "Resources" / "Python.app" / "Contents").mkdir(parents=True)
    pruned = package_macos.prune_flattened_framework_duplicate_apps(app)
    assert len(pruned) == 1
    assert not (fw / "Resources" / "Python.app").exists()
    assert (fw / "Versions" / "Current" / "Resources" / "Python.app").is_dir()
def test_sanitize_bundle_info_plists_expands_nested_appex_framework_and_bundle(tmp_path: Path) -> None:
    root = tmp_path / "Demo.app"
    appex = root / "PlugIns" / "NSE.appex"
    fw = root / "Frameworks" / "MapLibreInterface.framework"
    res_b = root / "Mantis_Mantis.bundle"
    for d in (appex, fw, res_b):
        d.mkdir(parents=True)

    (appex / "Info.plist").write_bytes(
        plistlib.dumps(
            {
                "CFBundleExecutable": "NSE",
                "CFBundleIdentifier": "io.element.elementx.nse",
                "CFBundleShortVersionString": "$(MARKETING_VERSION)",
                "CFBundleVersion": "$(CURRENT_PROJECT_VERSION)",
                "keychainAccessGroupIdentifier": "$(DEVELOPMENT_TEAM).io.element.elementx",
            }
        )
    )
    (fw / "Info.plist").write_bytes(
        plistlib.dumps(
            {
                "CFBundleExecutable": "MapLibreInterface",
                "CFBundleIdentifier": "io.element.elementx.MapLibreInterface",
                "CFBundleShortVersionString": "$(MARKETING_VERSION)",
                "CFBundleVersion": "${CURRENT_PROJECT_VERSION}",
            }
        )
    )
    (res_b / "Info.plist").write_bytes(
        plistlib.dumps(
            {
                "CFBundleDevelopmentRegion": "$(DEVELOPMENT_LANGUAGE)",
                "CFBundleIdentifier": "$(PRODUCT_BUNDLE_IDENTIFIER)",
                "CFBundlePackageType": "$(PRODUCT_BUNDLE_PACKAGE_TYPE)",
                "CFBundleShortVersionString": "1.0",
                "CFBundleVersion": "1",
            }
        )
    )

    updated = xcodeproj_builder.sanitize_bundle_info_plists(
        root,
        {
            "DEVELOPMENT_LANGUAGE": "en",
            "DEVELOPMENT_TEAM": "",
            "MARKETING_VERSION": "1.0",
            "CURRENT_PROJECT_VERSION": "1",
            "PRODUCT_BUNDLE_IDENTIFIER": "io.element.elementx",
        },
        default_short_version="1.0",
        default_version="1",
        default_bundle_id="io.element.elementx",
    )
    assert len(updated) == 3

    p_appex = plistlib.loads((appex / "Info.plist").read_bytes())
    assert p_appex["CFBundleShortVersionString"] == "1.0"
    assert p_appex["CFBundleVersion"] == "1"
    assert p_appex["keychainAccessGroupIdentifier"] == "io.element.elementx"

    p_fw = plistlib.loads((fw / "Info.plist").read_bytes())
    assert p_fw["CFBundleShortVersionString"] == "1.0"
    assert p_fw["CFBundleVersion"] == "1"

    p_res = plistlib.loads((res_b / "Info.plist").read_bytes())
    assert p_res["CFBundleDevelopmentRegion"] == "en"
    assert p_res["CFBundleIdentifier"] == "io.element.elementx.Mantis-Mantis"
    assert p_res["CFBundlePackageType"] == "BNDL"

    for p in (appex / "Info.plist", fw / "Info.plist", res_b / "Info.plist"):
        raw_txt = p.read_text(encoding="utf-8")
        assert "$(" not in raw_txt and "${" not in raw_txt


def test_sign_macos_app_bundle_aligns_nested_framework_and_main_before_rcodesign(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = tmp_path / "MacDemo.app"
    macos_dir = app / "Contents" / "MacOS"
    fw_ver = app / "Contents" / "Frameworks" / "Sub.framework" / "Versions" / "A"
    fw_res = fw_ver / "Resources"
    macos_dir.mkdir(parents=True)
    fw_res.mkdir(parents=True)

    bad = _build_synthetic_macho64(stroff_misalign=4, include_code_sig=False)
    (macos_dir / "MacDemo").write_bytes(bad)
    (app / "Contents" / "Info.plist").write_bytes(
        plistlib.dumps({"CFBundleExecutable": "MacDemo", "CFBundleIdentifier": "com.example.macdemo"})
    )
    (fw_ver / "Sub").write_bytes(bad)
    (fw_res / "Info.plist").write_bytes(
        plistlib.dumps({"CFBundleExecutable": "Sub", "CFBundleIdentifier": "com.example.sub"})
    )

    seen_stroff_mod8: list[tuple[str, int]] = []

    def fake_run_cmd(cmd: list[str], **_kw: object) -> None:
        for p in (macos_dir / "MacDemo", fw_ver / "Sub"):
            info = _read_symtab_and_linkedit(p.read_bytes())
            seen_stroff_mod8.append((p.name, info["stroff"] % 8))

    monkeypatch.setattr(package_macos, "_find_tool", lambda *_a, **_k: "/fake/rcodesign")
    monkeypatch.setattr(package_macos, "run_cmd", fake_run_cmd)
    package_macos.sign_app_bundle(
        app,
        package_macos.SigningConfig(identity="adhoc"),
        tmp_path / "work",
    )
    assert seen_stroff_mod8
    assert all(mod == 0 for _name, mod in seen_stroff_mod8)
