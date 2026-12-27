# SPDX-License-Identifier: Apache-2.0
"""Unit test suite for `udif_dmg_writer.py` and `verify_udzo_payload()`.

Simulates Windows NTFS permission-stripped (`0o644`) Mach-O `.app` bundles,
virtual `/Applications` and nested `.framework` symlinks, ultra-long UTF-8/CJK
filenames triggering SUSP `CE` Continuation Area sectors, sparse `0x00000000`
UDZO zero-fill compression, deterministic SHA-256 builds, CRC-32 tamper traps,
and compatibility with `src.verify_artifacts.verify_dmg()`.
"""

from __future__ import annotations

import hashlib
import os
import plistlib
import stat
import struct
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.udif_dmg_writer import (  # noqa: E402
    KOLY_SIZE,
    UdzoFormatError,
    VirtualSymlink,
    _UdzoVirtualBlockReader,
    compress_raw_image_to_udzo,
    create_udzo_dmg,
    main as udif_cli_main,
    verify_udzo_payload,
)
from src.verify_artifacts import verify_dmg as repo_verify_dmg  # noqa: E402


def _make_synthetic_arm64_macho(payload_tag: bytes = b"OPUIX_ARM64_MACHO") -> bytes:
    """Construct a minimal 64-bit arm64 Mach-O header (`0xFEEDFACF` LE) + payload."""
    # mach_header_64: magic=0xFEEDFACF, cputype=0x0100000C (ARM64), cpusubtype=0,
    # filetype=2 (MH_EXECUTE), ncmds=0, sizeofcmds=0, flags=0x85, reserved=0
    hdr = struct.pack("<IIIIIIII", 0xFEEDFACF, 0x0100000C, 0, 2, 0, 0, 0x85, 0)
    return hdr + payload_tag + (b"\x90\x03\x5f\xd6" * 64)


class TestUdifDmgWriter(unittest.TestCase):
    def _stage_mock_app(self, root: Path) -> tuple[Path, bytes, str]:
        app_dir = root / "Opuix Gallery.app"
        macos_dir = app_dir / "Contents" / "MacOS"
        res_dir = app_dir / "Contents" / "Resources"
        fw_ver_dir = app_dir / "Contents" / "Frameworks" / "OpuixCore.framework" / "Versions" / "A"
        macos_dir.mkdir(parents=True)
        res_dir.mkdir(parents=True)
        fw_ver_dir.mkdir(parents=True)

        info_plist = {
            "CFBundleName": "Opuix Gallery",
            "CFBundleDisplayName": "Opuix Gallery",
            "CFBundleIdentifier": "com.nl8526.opuix.gallery",
            "CFBundleVersion": "6",
            "CFBundleShortVersionString": "0.1.5",
            "CFBundlePackageType": "APPL",
            "CFBundleExecutable": "OpuixGallery",
            "LSMinimumSystemVersion": "13.0",
        }
        (app_dir / "Contents" / "Info.plist").write_bytes(
            plistlib.dumps(info_plist, fmt=plistlib.FMT_XML)
        )

        # Write Mach-O executable and deliberately strip execute permissions (0o644)
        # to simulate a Windows NTFS host where POSIX +x bits do not exist!
        macho_bytes = _make_synthetic_arm64_macho(b"OPUIX_MAIN_EXECUTABLE_PAYLOAD_V015")
        main_exe = macos_dir / "OpuixGallery"
        main_exe.write_bytes(macho_bytes)
        os.chmod(main_exe, 0o644)

        # Nested framework Mach-O dylib also stripped to 0o644
        dylib_bytes = _make_synthetic_arm64_macho(b"OPUIX_CORE_FRAMEWORK_DYLIB")
        fw_bin = fw_ver_dir / "OpuixCore"
        fw_bin.write_bytes(dylib_bytes)
        os.chmod(fw_bin, 0o644)

        # Large sparse zero-padded resource (1.5 MiB of zeros) to exercise 0x00000000 UDZO sparse run
        (res_dir / "sparse-metal-cache.bin").write_bytes(b"\x00" * (1536 * 1024))

        # Ultra-long CJK + UTF-8 filename (> 130 UTF-8 bytes) to force multi-chunk NM + SUSP CE continuation
        long_name = (
            "Opuix_暖纸色主题字体配置与跨平台无密钥构建元数据_"
            "arm64e-apple-macos27.3-verification-manifest-2026.json"
        )
        (res_dir / long_name).write_text('{"theme":"#FAF8F5","ok":true}\n', encoding="utf-8")

        return app_dir, macho_bytes, long_name

    def test_end_to_end_ntfs_permission_recovery_symlinks_and_crc32(self) -> None:
        with tempfile.TemporaryDirectory(prefix="udzo-test-") as tmp:
            tmp_path = Path(tmp)
            app_dir, expected_macho, long_name = self._stage_mock_app(tmp_path)
            dmg_out = tmp_path / "Opuix-Gallery-arm64.dmg"

            # Inject nested framework symlinks purely in memory (simulating flattened Windows host)
            extra_links = [
                VirtualSymlink(
                    rel_path="Opuix Gallery.app/Contents/Frameworks/OpuixCore.framework/Versions/Current",
                    target="A",
                ),
                VirtualSymlink(
                    rel_path="Opuix Gallery.app/Contents/Frameworks/OpuixCore.framework/OpuixCore",
                    target="Versions/Current/OpuixCore",
                ),
            ]

            built = create_udzo_dmg(
                app_dir,
                dmg_out,
                volume_name="Opuix Gallery",
                extra_symlinks=extra_links,
                deterministic=True,
            )
            self.assertTrue(built.is_file())
            # 1.5 MiB uncompressed payload must compress down below 64 KiB thanks to 0x00000000 + zlib!
            self.assertLess(built.stat().st_size, 65536)

            # 1. Cross-validate with existing repo `src.verify_artifacts.verify_dmg`
            if repo_verify_dmg is not None:
                legacy_res = repo_verify_dmg(built)
                self.assertEqual(legacy_res.version, 4)
                self.assertEqual(legacy_res.header_size, KOLY_SIZE)
                self.assertGreater(legacy_res.sector_count, 0)

            # 2. Deep mount-free payload audit via `verify_udzo_payload`
            report = verify_udzo_payload(
                built,
                expect_applications_symlink=True,
                expected_app_name="Opuix Gallery.app",
                require_executable_macho=True,
            )
            self.assertGreaterEqual(report.zero_chunks, 1, "Expected >=1 sparse 0x00000000 UDZO chunk")
            self.assertGreaterEqual(report.zlib_chunks, 1, "Expected >=1 zlib 0x80000005 UDZO chunk")
            self.assertNotEqual(report.data_fork_crc32, 0)
            self.assertNotEqual(report.partition_crc32, 0)
            self.assertNotEqual(report.master_crc32, 0)

            # Verify /Applications drag-to-install symlink
            apps = report.entries["/Applications"]
            self.assertTrue(apps.is_symlink)
            self.assertEqual(apps.symlink_target, "/Applications")
            self.assertEqual(stat.S_IFMT(apps.mode), stat.S_IFLNK)

            # Verify NTFS 0o644 Mach-O binaries were promoted to 0o100755 inside DMG
            exe_info = report.entries["/Opuix Gallery.app/Contents/MacOS/OpuixGallery"]
            self.assertEqual(exe_info.mode & 0o777, 0o755)
            self.assertEqual(exe_info.size, len(expected_macho))

            fw_info = report.entries[
                "/Opuix Gallery.app/Contents/Frameworks/OpuixCore.framework/Versions/A/OpuixCore"
            ]
            self.assertEqual(fw_info.mode & 0o777, 0o755)

            # Verify in-memory nested framework symlinks
            fw_link = report.entries[
                "/Opuix Gallery.app/Contents/Frameworks/OpuixCore.framework/OpuixCore"
            ]
            self.assertTrue(fw_link.is_symlink)
            self.assertEqual(fw_link.symlink_target, "Versions/Current/OpuixCore")

            # Verify non-executable JSON/plist stayed 0o644 and long CJK filename survived CE continuation
            long_path = f"/Opuix Gallery.app/Contents/Resources/{long_name}"
            self.assertIn(long_path, report.entries)
            self.assertEqual(report.entries[long_path].mode & 0o777, 0o644)

            # Verify unique non-zero inode numbers across all entries
            inodes = [e.inode for e in report.entries.values()]
            self.assertTrue(all(i > 0 for i in inodes))
            self.assertEqual(len(inodes), len(set(inodes)))

    def test_deterministic_reproducible_sha256(self) -> None:
        with tempfile.TemporaryDirectory(prefix="udzo-det-") as tmp:
            tmp_path = Path(tmp)
            app_dir, _, _ = self._stage_mock_app(tmp_path)
            dmg_a = tmp_path / "a.dmg"
            dmg_b = tmp_path / "b.dmg"

            create_udzo_dmg(app_dir, dmg_a, volume_name="Opuix Gallery", deterministic=True)
            create_udzo_dmg(app_dir, dmg_b, volume_name="Opuix Gallery", deterministic=True)

            sha_a = hashlib.sha256(dmg_a.read_bytes()).hexdigest()
            sha_b = hashlib.sha256(dmg_b.read_bytes()).hexdigest()
            self.assertEqual(sha_a, sha_b)

    def test_tamper_detection_on_crc32_and_missing_applications_link(self) -> None:
        with tempfile.TemporaryDirectory(prefix="udzo-tamper-") as tmp:
            tmp_path = Path(tmp)
            app_dir, _, _ = self._stage_mock_app(tmp_path)

            # 1. Missing /Applications symlink must fail when expect_applications_symlink=True
            no_apps_dmg = tmp_path / "no-apps.dmg"
            create_udzo_dmg(
                app_dir,
                no_apps_dmg,
                include_applications_symlink=False,
                deterministic=True,
            )
            with self.assertRaisesRegex(UdzoFormatError, "/Applications symlink"):
                verify_udzo_payload(no_apps_dmg, expect_applications_symlink=True)

            # 2. Flipping 1 bit in Data Fork must trigger DataFork CRC-32 failure
            corrupted = bytearray(no_apps_dmg.read_bytes())
            corrupted[4] ^= 0xFF
            bad_dmg = tmp_path / "corrupted.dmg"
            bad_dmg.write_bytes(bytes(corrupted))
            with self.assertRaisesRegex(UdzoFormatError, "DataFork CRC-32 mismatch"):
                verify_udzo_payload(bad_dmg, expect_applications_symlink=False)


    def test_legacy_two_arg_raw_iso_cli_and_deep_verify_dmg(self) -> None:
        with tempfile.TemporaryDirectory(prefix="udzo-cli-") as tmp:
            tmp_path = Path(tmp)
            app_dir, _, _ = self._stage_mock_app(tmp_path)
            dmg_direct = tmp_path / "direct.dmg"
            rc1 = udif_cli_main([str(app_dir), str(dmg_direct)])
            self.assertEqual(rc1, 0)
            res = repo_verify_dmg(dmg_direct, deep_payload=True)
            self.assertEqual(res.version, 4)

            raw_img = tmp_path / "sample.raw.iso"
            raw_img.write_bytes((b"CD001_PAYLOAD" * 200) + (b"\x00" * 131072) + b"TAIL_BLOCK")
            dmg_from_raw = tmp_path / "from-raw.dmg"
            rc2 = udif_cli_main(["dmg", str(raw_img), str(dmg_from_raw)])
            self.assertEqual(rc2, 0)
            self.assertEqual(repo_verify_dmg(dmg_from_raw, deep_payload=False).version, 4)


if __name__ == "__main__":
    unittest.main(verbosity=2)