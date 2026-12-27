# SPDX-License-Identifier: Apache-2.0
"""Unit tests for src/package_ios.py and iOS .ipa/.tipa verification."""

from __future__ import annotations

import io
import plistlib
import struct
import sys
import zipfile
import zlib
from pathlib import Path

import pytest
import yaml

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from src import package_ios
from src.icns_gen import generate_icns
from src.verify_artifacts import (
    CPU_TYPE_ARM64,
    CSMAGIC_CODEDIRECTORY,
    CSMAGIC_EMBEDDED_SIGNATURE,
    CSSLOT_CODEDIRECTORY,
    LC_BUILD_VERSION,
    LC_CODE_SIGNATURE,
    LC_LOAD_DYLIB,
    LC_RPATH,
    LC_SEGMENT_64,
    MH_EXECUTE,
    MH_MAGIC_64,
    PLATFORM_IOS,
    VerificationError,
    verify_artifact_path,
)


def _make_png(width: int, height: int) -> bytes:
    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw = b"".join(b"\x00" + (b"\x10\x40\x80" * width) for _ in range(height))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


def _build_signed_ios_macho(
    *,
    rpaths: list[str] | None = None,
    dylibs: list[str] | None = None,
) -> bytes:
    cmds: list[bytes] = []

    def add_str_cmd(cmd_id: int, text: str, is_dylib: bool = False) -> None:
        raw = text.encode("utf-8") + b"\x00"
        hdr_len = 24 if is_dylib else 12
        total = (hdr_len + len(raw) + 7) & ~7
        pad = b"\x00" * (total - hdr_len - len(raw))
        if is_dylib:
            cmds.append(struct.pack("<IIIIII", cmd_id, total, hdr_len, 2, 0x10000, 0x10000) + raw + pad)
        else:
            cmds.append(struct.pack("<III", cmd_id, total, hdr_len) + raw + pad)

    cmds.append(struct.pack("<IIIIII", LC_BUILD_VERSION, 24, PLATFORM_IOS, 0x100000, 0x120000, 0))
    for rp in rpaths or []:
        add_str_cmd(LC_RPATH, rp, is_dylib=False)
    for dl in dylibs or []:
        add_str_cmd(LC_LOAD_DYLIB, dl, is_dylib=True)

    # Placeholders for LC_SEGMENT_64(__LINKEDIT) and LC_CODE_SIGNATURE
    seg_idx = len(cmds)
    cmds.append(b"\x00" * 72)
    cs_idx = len(cmds)
    cmds.append(b"\x00" * 16)

    sizeofcmds = sum(len(c) for c in cmds)
    file_header_end = 32 + sizeofcmds
    cs_offset = (file_header_end + 15) & ~15
    cd_blob = struct.pack(">II", CSMAGIC_CODEDIRECTORY, 16) + (b"\x00" * 8)
    sb_header = struct.pack(">IIIII", CSMAGIC_EMBEDDED_SIGNATURE, 20 + len(cd_blob), 1, CSSLOT_CODEDIRECTORY, 20)
    superblob = sb_header + cd_blob
    cs_size = len(superblob)
    linkedit_size = (cs_offset + cs_size) - file_header_end

    cmds[seg_idx] = struct.pack(
        "<II16sQQQQIIII",
        LC_SEGMENT_64,
        72,
        b"__LINKEDIT",
        0x100000000,
        linkedit_size,
        file_header_end,
        linkedit_size,
        1,
        1,
        0,
        0,
    )
    cmds[cs_idx] = struct.pack("<IIII", LC_CODE_SIGNATURE, 16, cs_offset, cs_size)
    hdr = struct.pack(
        "<IIIIIIII",
        MH_MAGIC_64,
        CPU_TYPE_ARM64,
        0,
        MH_EXECUTE,
        len(cmds),
        sizeofcmds,
        0,
        0,
    )
    blob = hdr + b"".join(cmds)
    blob += b"\x00" * (cs_offset - len(blob))
    blob += superblob
    return blob


def test_extract_icon_png_from_icns_and_rejects_small(tmp_path: Path) -> None:
    src_png = tmp_path / "src.png"
    src_png.write_bytes(_make_png(256, 256))
    icns_file = tmp_path / "AppIcon.icns"
    generate_icns(src_png, icns_file)

    out_png = tmp_path / "AppIcon.png"
    w, h = package_ios.extract_icon_png(icns_file, out_png)
    assert (w, h) == (1024, 1024)
    assert out_png.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")

    tiny_png = tmp_path / "tiny.png"
    tiny_png.write_bytes(_make_png(64, 64))
    with pytest.raises(ValueError, match="120x120"):
        package_ios.extract_icon_png(tiny_png, tmp_path / "bad.png")


def test_package_ios_and_verify_ipa_positive_and_negative(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Fake rcodesign that leaves our valid signed Mach-O untouched and records argv.
    recorded_cmds: list[list[str]] = []
    monkeypatch.setattr(package_ios, "_find_tool", lambda *_a, **_k: "/usr/bin/rcodesign")
    monkeypatch.setattr(package_ios, "run_cmd", lambda cmd, **_k: recorded_cmds.append(list(cmd)))

    exe_bin = tmp_path / "DemoApp"
    exe_bin.write_bytes(
        _build_signed_ios_macho(
            rpaths=["@executable_path/Frameworks"],
            dylibs=["/System/Library/Frameworks/UIKit.framework/UIKit", "@rpath/SmokeKit.framework/SmokeKit"],
        )
    )
    fw_dir = tmp_path / "SmokeKit.framework"
    fw_dir.mkdir()
    (fw_dir / "SmokeKit").write_bytes(_build_signed_ios_macho())

    res_dir = tmp_path / "resources"
    (res_dir / "font").mkdir(parents=True)
    (res_dir / "font" / "ui.ttf").write_bytes(b"ttf")

    icon_png = tmp_path / "icon.png"
    icon_png.write_bytes(_make_png(256, 256))

    out_dir = tmp_path / "dist-ios"
    result = package_ios.package_ios(
        app_name="DemoApp",
        bundle_id="org.example.demo",
        version="2",
        short_version="1.2.0",
        min_ios_version="16.0",
        arm64_binary=str(exe_bin),
        icon_path=str(icon_png),
        resources_dir=str(res_dir),
        frameworks_dir=str(fw_dir),
        strip_symbols=False,
        codesign_identity="adhoc",
        package_format="both",
        output_dir=str(out_dir),
        check_linkage=True,
        work_dir=tmp_path / "work",
    )

    ipa = Path(str(result["ipa-path"]))
    tipa = Path(str(result["tipa-path"]))
    assert ipa.is_file() and tipa.is_file()
    # Bottom-up signing: SmokeKit.framework before DemoApp.app
    assert recorded_cmds[0][-1].endswith("SmokeKit.framework")
    assert recorded_cmds[-1][-1].endswith("DemoApp.app")

    # Verify POSIX modes inside ZIP
    with zipfile.ZipFile(ipa, "r") as zf:
        exec_info = zf.getinfo("Payload/DemoApp.app/DemoApp")
        plist_info = zf.getinfo("Payload/DemoApp.app/Info.plist")
        assert (exec_info.external_attr >> 16) == 0o100755
        assert (plist_info.external_attr >> 16) == 0o100644
        assert "Payload/DemoApp.app/font/ui.ttf" in zf.namelist()
        assert "Payload/DemoApp.app/PrivacyInfo.xcprivacy" in zf.namelist()
        info = plistlib.loads(zf.read("Payload/DemoApp.app/Info.plist"))
        assert info["LSRequiresIPhoneOS"] is True
        assert info["MinimumOSVersion"] == "16.0"

    verified = verify_artifact_path(ipa, expected_arches=["arm64"], require_signed=True, check_linkage=True)
    assert verified["format"] == "ipa"
    assert verified["verified_macho_count"] == 2

    # Negative control 1: missing PrivacyInfo.xcprivacy must fail verification
    no_priv_ipa = tmp_path / "no-priv.ipa"
    with zipfile.ZipFile(ipa, "r") as src, zipfile.ZipFile(no_priv_ipa, "w") as dst:
        for item in src.infolist():
            if item.filename.endswith("PrivacyInfo.xcprivacy"):
                continue
            dst.writestr(item, src.read(item.filename))
    with pytest.raises(VerificationError, match="PrivacyInfo.xcprivacy"):
        verify_artifact_path(no_priv_ipa, expected_arches=["arm64"], require_signed=True)

    # Negative control 2: broken @rpath dylib must fail linkage verification
    broken_bin = tmp_path / "BrokenApp"
    broken_bin.write_bytes(
        _build_signed_ios_macho(
            rpaths=["@executable_path/Frameworks"],
            dylibs=["@rpath/Missing.framework/Missing"],
        )
    )
    with pytest.raises(VerificationError, match="Missing.framework"):
        package_ios.package_ios(
            app_name="BrokenApp",
            bundle_id="org.example.broken",
            arm64_binary=str(broken_bin),
            strip_symbols=False,
            output_dir=str(tmp_path / "broken-out"),
            check_linkage=True,
            work_dir=tmp_path / "work2",
        )


def test_package_ipa_action_manifest() -> None:
    data = yaml.safe_load((Path(_REPO_ROOT) / "actions" / "package-ipa" / "action.yml").read_text(encoding="utf-8"))
    assert data["author"] == "ShintoKosei"
    assert 1 <= len(data["description"]) <= 125
    assert data["runs"]["using"] == "node24"
    assert data["runs"]["main"] == "../../dist/package-ipa-main.mjs"
    assert data["runs"]["post"] == "../../dist/post.mjs"
    assert (Path(_REPO_ROOT) / "dist" / "package-ipa-main.mjs").is_file()
