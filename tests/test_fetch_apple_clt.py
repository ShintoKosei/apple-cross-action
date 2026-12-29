"""Unit tests for Apple CLT catalog parsing, XAR/PBZX/CPIO unpacking, and license gate."""

from __future__ import annotations

import datetime
import gzip
import hashlib
import io
import lzma
import os
import plistlib
import struct
import sys
import tarfile
import urllib.error
import zlib
from pathlib import Path
from unittest import mock

import pytest

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from src.common import APPLE_SDK_SLA_URL, enforce_apple_sdk_license, http_request_with_retry
from src.fetch_apple_clt import (
    CPIO_ODC_MAGIC,
    CPIO_TRAILER,
    PBZX_MAGIC,
    XAR_MAGIC,
    extract_executables_pkg,
    extract_sdk_pkg,
    parse_sucatalog,
    sanitize_archive_path,
    sanitize_sdk_tbd_files,
    sanitize_tbd_content,
    stage_sdk,
)


def _build_cpio_odc(entries: list[tuple[str, int, bytes]]) -> bytes:
    """Build a valid POSIX cpio ODC ('070707') byte stream."""
    out = bytearray()
    for ino, (name, mode, data) in enumerate(entries, start=1):
        name_bytes = name.encode("utf-8") + b"\x00"
        hdr = (
            f"070707"
            f"{0:06o}"
            f"{ino:06o}"
            f"{mode:06o}"
            f"{0:06o}"
            f"{0:06o}"
            f"{1:06o}"
            f"{0:06o}"
            f"{0:011o}"
            f"{len(name_bytes):06o}"
            f"{len(data):011o}"
        ).encode("ascii")
        assert len(hdr) == 76
        out.extend(hdr)
        out.extend(name_bytes)
        out.extend(data)

    trailer_name = CPIO_TRAILER.encode("ascii") + b"\x00"
    trailer_hdr = (
        f"070707{0:06o}{0:06o}{0:06o}{0:06o}{0:06o}{1:06o}{0:06o}{0:011o}"
        f"{len(trailer_name):06o}{0:011o}"
    ).encode("ascii")
    out.extend(trailer_hdr)
    out.extend(trailer_name)
    return bytes(out)


def _build_pbzx(cpio_bytes: bytes, split_raw_and_xz: bool = True) -> bytes:
    """Wrap cpio bytes into a pbzx stream containing both raw and XZ chunks."""
    out = bytearray(PBZX_MAGIC)
    out.extend(struct.pack(">Q", 0x01000000))
    if split_raw_and_xz and len(cpio_bytes) > 64:
        mid = len(cpio_bytes) // 2
        part_raw = cpio_bytes[:mid]
        part_xz_src = cpio_bytes[mid:]
        part_xz = lzma.compress(part_xz_src, format=lzma.FORMAT_XZ)
        # Chunk 1: raw uncompressed chunk (compressed_len == uncompressed_len)
        out.extend(struct.pack(">QQ", len(part_raw), len(part_raw)))
        out.extend(part_raw)
        # Chunk 2: XZ compressed chunk
        out.extend(struct.pack(">QQ", len(part_xz_src), len(part_xz)))
        out.extend(part_xz)
    else:
        comp = lzma.compress(cpio_bytes, format=lzma.FORMAT_XZ)
        out.extend(struct.pack(">QQ", len(cpio_bytes), len(comp)))
        out.extend(comp)
    return bytes(out)


def _build_xar_pkg(
    payload_bytes: bytes,
    *,
    checksum_style: str = "sha256",
    corrupt_toc_checksum: bool = False,
    corrupt_payload_checksum: bool = False,
) -> bytes:
    """Build a synthetic flat .pkg (XAR archive) containing a Payload entry."""
    alg_codes = {"sha1": 1, "md5": 2, "sha256": 3, "sha512": 4}
    alg_code = alg_codes[checksum_style]
    digest_size = hashlib.new(checksum_style).digest_size

    payload_digest = hashlib.new(checksum_style, payload_bytes).hexdigest()
    if corrupt_payload_checksum:
        payload_digest = ("0" if payload_digest[0] != "0" else "f") + payload_digest[1:]

    # Heap layout: [0 .. digest_size) = TOC checksum, [digest_size ..) = Payload
    toc_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<xar><toc>"
        f'<checksum style="{checksum_style}">'
        f"<offset>0</offset><size>{digest_size}</size>"
        "</checksum>"
        '<file id="1">'
        "<name>Payload</name>"
        "<type>file</type>"
        "<data>"
        f"<offset>{digest_size}</offset>"
        f"<length>{len(payload_bytes)}</length>"
        f"<size>{len(payload_bytes)}</size>"
        '<encoding style="application/octet-stream"/>'
        f'<archived-checksum style="{checksum_style}">{payload_digest}</archived-checksum>'
        f'<extracted-checksum style="{checksum_style}">{payload_digest}</extracted-checksum>'
        "</data>"
        "</file>"
        "</toc></xar>"
    ).encode("utf-8")

    toc_compressed = zlib.compress(toc_xml)
    toc_digest = bytearray(hashlib.new(checksum_style, toc_compressed).digest())
    if corrupt_toc_checksum:
        toc_digest[0] ^= 0xFF

    header = struct.pack(
        ">4sHHQQI",
        XAR_MAGIC,
        28,
        1,
        len(toc_compressed),
        len(toc_xml),
        alg_code,
    )
    return header + toc_compressed + bytes(toc_digest) + payload_bytes


def test_extract_sdk_pkg_raw_and_xz_chunks_with_symlinks(tmp_path: Path) -> None:
    entries = [
        ("./Library/Developer/CommandLineTools/SDKs/MacOSX15.2.sdk", 0o040755, b""),
        (
            "./Library/Developer/CommandLineTools/SDKs/MacOSX.sdk",
            0o120755,
            b"MacOSX15.2.sdk",
        ),
        (
            "./Library/Developer/CommandLineTools/SDKs/MacOSX15.2.sdk/SDKSettings.json",
            0o100644,
            b'{"Version": "15.2", "CanonicalName": "macosx15.2"}\n',
        ),
        (
            "./Library/Developer/CommandLineTools/SDKs/MacOSX15.2.sdk/usr/lib/libSystem.B.tbd",
            0o100644,
            b"--- !tapi-tbd\ntbd-version: 4\n...\n",
        ),
        (
            "./Library/Developer/CommandLineTools/SDKs/MacOSX15.2.sdk/usr/lib/libSystem.tbd",
            0o120755,
            b"libSystem.B.tbd",
        ),
        (
            "./Library/Developer/CommandLineTools/SDKs/MacOSX15.2.sdk/System/Library/Frameworks/Cocoa.framework/Headers/Cocoa.h",
            0o100644,
            b"#import <AppKit/AppKit.h>\n",
        ),
    ]
    cpio = _build_cpio_odc(entries)
    pbzx = _build_pbzx(cpio, split_raw_and_xz=True)
    pkg_bytes = _build_xar_pkg(pbzx, checksum_style="sha256")

    pkg_path = tmp_path / "CLTools_macOSNMOS_SDK.pkg"
    pkg_path.write_bytes(pkg_bytes)

    dest = tmp_path / "MacOSX.sdk"
    staged_dir, sdk_ver = extract_sdk_pkg(pkg_path, dest)

    assert staged_dir == dest
    assert sdk_ver == "15.2"
    assert (dest / "SDKSettings.json").is_file()
    assert (dest / "usr" / "lib" / "libSystem.B.tbd").is_file()
    assert (dest / "System" / "Library" / "Frameworks" / "Cocoa.framework" / "Headers" / "Cocoa.h").is_file()

    symlink_path = dest / "usr" / "lib" / "libSystem.tbd"
    if os.name == "nt":
        assert symlink_path.is_file() and not symlink_path.is_symlink()
    else:
        assert symlink_path.is_symlink()
        assert os.readlink(symlink_path) == "libSystem.B.tbd"


def test_xar_toc_checksum_tampering_rejected(tmp_path: Path) -> None:
    cpio = _build_cpio_odc(
        [
            (
                "./Library/Developer/CommandLineTools/SDKs/MacOSX15.2.sdk/SDKSettings.json",
                0o100644,
                b'{"Version":"15.2"}',
            )
        ]
    )
    pbzx = _build_pbzx(cpio, split_raw_and_xz=False)
    tampered_pkg = _build_xar_pkg(pbzx, checksum_style="sha1", corrupt_toc_checksum=True)
    pkg_path = tmp_path / "tampered_toc.pkg"
    pkg_path.write_bytes(tampered_pkg)

    with pytest.raises(ValueError, match="TOC checksum mismatch"):
        extract_sdk_pkg(pkg_path, tmp_path / "out")


def test_xar_payload_checksum_tampering_rejected(tmp_path: Path) -> None:
    cpio = _build_cpio_odc(
        [
            (
                "./Library/Developer/CommandLineTools/SDKs/MacOSX15.2.sdk/SDKSettings.json",
                0o100644,
                b'{"Version":"15.2"}',
            )
        ]
    )
    pbzx = _build_pbzx(cpio, split_raw_and_xz=False)
    tampered_pkg = _build_xar_pkg(
        pbzx, checksum_style="sha256", corrupt_payload_checksum=True
    )
    pkg_path = tmp_path / "tampered_payload.pkg"
    pkg_path.write_bytes(tampered_pkg)

    with pytest.raises(ValueError, match="checksum mismatch"):
        extract_sdk_pkg(pkg_path, tmp_path / "out")


def test_cpio_path_traversal_rejected(tmp_path: Path) -> None:
    bad_cpio = _build_cpio_odc(
        [
            ("../../etc/passwd", 0o100644, b"evil"),
        ]
    )
    pkg_path = tmp_path / "traversal.pkg"
    pkg_path.write_bytes(_build_xar_pkg(_build_pbzx(bad_cpio, split_raw_and_xz=False)))

    with pytest.raises(ValueError, match="traversal"):
        extract_sdk_pkg(pkg_path, tmp_path / "out")


def test_sanitize_archive_path_allows_perl_colons_and_rejects_drive_prefix(
    tmp_path: Path,
) -> None:
    perl_man = (
        "./Library/Developer/CommandLineTools/SDKs/MacOSX27.3.sdk/"
        "usr/share/man/man3/B::COW.3pm"
    )
    assert sanitize_archive_path(perl_man) == (
        "Library/Developer/CommandLineTools/SDKs/MacOSX27.3.sdk/"
        "usr/share/man/man3/B::COW.3pm"
    )
    assert sanitize_archive_path("B::COW.3pm") == "B::COW.3pm"

    for bad in ("C:/evil", "C:evil.txt", "./D:/evil/file", "/etc/passwd", "../escape"):
        with pytest.raises(ValueError):
            sanitize_archive_path(bad)

    # Full SDK .pkg extraction handles Perl '::' manpage entries cleanly without raising
    entries = [
        ("./Library/Developer/CommandLineTools/SDKs/MacOSX27.3.sdk/SDKSettings.json", 0o100644, b'{"Version":"27.3"}'),
        (perl_man, 0o100644, b"manpage content"),
    ]
    pkg_path = tmp_path / "sdk_with_manpages.pkg"
    pkg_path.write_bytes(
        _build_xar_pkg(_build_pbzx(_build_cpio_odc(entries), split_raw_and_xz=False))
    )
    staged, ver = extract_sdk_pkg(pkg_path, tmp_path / "MacOSX.sdk")
    assert ver == "27.3"
    assert (staged / "SDKSettings.json").is_file()
    assert not (staged / "usr" / "share" / "man").exists()


def test_extract_executables_pkg_selective_filter(tmp_path: Path) -> None:
    macho_dummy = b"\xcf\xfa\xed\xfe" + b"\x00" * 60
    fat_archive_dummy = b"\xca\xfe\xba\xbe" + b"\x00" * 60

    entries = [
        # Host Mach-O tools that MUST be skipped
        ("./Library/Developer/CommandLineTools/usr/bin/clang", 0o100755, macho_dummy),
        ("./Library/Developer/CommandLineTools/usr/bin/ld", 0o100755, macho_dummy),
        ("./Library/Developer/CommandLineTools/usr/lib/libclang.dylib", 0o100755, macho_dummy),
        ("./Library/Developer/CommandLineTools/usr/lib/swift/host/libSwiftCompiler.dylib", 0o100755, macho_dummy),
        # Target libraries and headers that MUST be kept
        (
            "./Library/Developer/CommandLineTools/usr/lib/swift/macosx/libswiftCore.tbd",
            0o100644,
            b"--- !tapi-tbd\n",
        ),
        (
            "./Library/Developer/CommandLineTools/usr/lib/swift/shims/SwiftStddef.h",
            0o100644,
            b"#pragma once\n",
        ),
        (
            "./Library/Developer/CommandLineTools/usr/include/c++/v1/vector",
            0o100644,
            b"// libc++ vector\n",
        ),
        (
            "./Library/Developer/CommandLineTools/usr/lib/clang/16/include/ptrauth.h",
            0o100644,
            b"// ptrauth\n",
        ),
        (
            "./Library/Developer/CommandLineTools/usr/lib/clang/16/lib/darwin/libclang_rt.osx.a",
            0o100644,
            fat_archive_dummy,
        ),
        (
            "./Library/Developer/CommandLineTools/usr/lib/clang/16/lib/darwin/libclang_rt.ios.a",
            0o100644,
            fat_archive_dummy,
        ),
        (
            "./Library/Developer/CommandLineTools/usr/lib/clang/16/lib/darwin/libclang_rt.iossim.a",
            0o100644,
            fat_archive_dummy,
        ),
    ]
    cpio = _build_cpio_odc(entries)
    pbzx = _build_pbzx(cpio, split_raw_and_xz=True)
    pkg_path = tmp_path / "CLTools_Executables.pkg"
    pkg_path.write_bytes(_build_xar_pkg(pbzx))

    runtime_dir = tmp_path / "runtime"
    info = extract_executables_pkg(pkg_path, runtime_dir)

    assert info["clang_rt_path"] == (
        runtime_dir / "usr" / "lib" / "clang" / "16" / "lib" / "darwin" / "libclang_rt.osx.a"
    )
    assert info["clang_rt_path"].is_file()
    assert info["clang_rt_ios_path"] == (
        runtime_dir / "usr" / "lib" / "clang" / "16" / "lib" / "darwin" / "libclang_rt.ios.a"
    )
    assert info["clang_rt_ios_path"].is_file()
    assert info["clang_rt_iossim_path"] == (
        runtime_dir / "usr" / "lib" / "clang" / "16" / "lib" / "darwin" / "libclang_rt.iossim.a"
    )
    assert info["clang_rt_iossim_path"].is_file()
    assert info["swift_macosx_dir"] == runtime_dir / "usr" / "lib" / "swift" / "macosx"
    assert (info["swift_macosx_dir"] / "libswiftCore.tbd").is_file()
    assert (runtime_dir / "usr" / "lib" / "swift" / "shims" / "SwiftStddef.h").is_file()
    assert info["cxx_include_dir"] == runtime_dir / "usr" / "include" / "c++" / "v1"
    assert (info["cxx_include_dir"] / "vector").is_file()
    assert info["clang_include_dir"] == runtime_dir / "usr" / "lib" / "clang" / "16" / "include"
    assert (info["clang_include_dir"] / "ptrauth.h").is_file()

    # Verify host Mach-O executables were skipped
    assert not (runtime_dir / "usr" / "bin" / "clang").exists()
    assert not (runtime_dir / "usr" / "bin" / "ld").exists()
    assert not (runtime_dir / "usr" / "lib" / "libclang.dylib").exists()
    assert not (runtime_dir / "usr" / "lib" / "swift" / "host" / "libSwiftCompiler.dylib").exists()


def test_parse_sucatalog_selects_newest_and_filters_major() -> None:
    catalog = {
        "Products": {
            "001-00001": {
                "PostDate": datetime.datetime(2024, 9, 10, 12, 0, 0),
                "Packages": [
                    {"URL": "https://example.invalid/001/CLTools_macOSNMOS_SDK.pkg"},
                    {"URL": "https://example.invalid/001/CLTools_Executables.pkg"},
                ],
                "Distributions": {"English": "https://example.invalid/001/001.dist"},
            },
            "002-00002": {
                "PostDate": datetime.datetime(2026, 6, 15, 18, 0, 0),
                "Packages": [
                    {"URL": "https://example.invalid/002/CLTools_macOSNMOS_SDK.pkg"},
                    {"URL": "https://example.invalid/002/CLTools_Executables_Universal.pkg"},
                ],
                "Distributions": {"English": "https://example.invalid/002/002.dist"},
            },
            "003-unrelated": {
                "PostDate": datetime.datetime(2026, 12, 1, 0, 0, 0),
                "Packages": [{"URL": "https://example.invalid/003/Safari.pkg"}],
            },
        }
    }
    gz_bytes = gzip.compress(plistlib.dumps(catalog))

    newest = parse_sucatalog(gz_bytes)
    assert newest.product_id == "002-00002"
    assert newest.executables_pkg_url.endswith("CLTools_Executables_Universal.pkg")

    fake_dists = {
        "https://example.invalid/002/002.dist": (
            '<pkg-ref id="com.apple.pkg.CLTools_SDK_macOS_NMOS" version="26.0.0.0.1"/>'
        ),
        "https://example.invalid/001/001.dist": (
            '<pkg-ref id="com.apple.pkg.CLTools_SDK_macOS_NMOS" version="16.2.0.0.1"/>'
        ),
    }

    # Requesting macOS SDK major 15 matches Xcode 16.2 via dist XML lookup
    matched_15 = parse_sucatalog(
        gz_bytes, sdk_major_version="15", dist_fetcher=lambda u: fake_dists[u]
    )
    assert matched_15.product_id == "001-00001"

    matched_26 = parse_sucatalog(
        gz_bytes, sdk_major_version="26", dist_fetcher=lambda u: fake_dists[u]
    )
    assert matched_26.product_id == "002-00002"

    with pytest.raises(ValueError, match="sdk-major-version"):
        parse_sucatalog(
            gz_bytes, sdk_major_version="99", dist_fetcher=lambda u: fake_dists[u]
        )


def test_license_gate_fail_closed(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc_info:
        enforce_apple_sdk_license("false", "")
    assert exc_info.value.code != 0
    captured = capsys.readouterr()
    assert APPLE_SDK_SLA_URL in captured.err

    # Explicit acceptance passes
    enforce_apple_sdk_license("true", "")
    # Pre-staged local SDK bypasses Apple download SLA gate
    enforce_apple_sdk_license("false", "/opt/local/MacOSX15.2.sdk")


def test_stage_sdk_archive_url_detects_macos_and_ios_sdks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Build a synthetic multi-SDK .tar.gz archive
    archive_path = tmp_path / "sdks.tar.gz"
    with tarfile.open(archive_path, "w:gz") as tf:
        for rel, body in (
            ("sdks/MacOSX15.2.sdk/SDKSettings.json", b'{"Version":"15.2"}'),
            ("sdks/iPhoneOS18.2.sdk/SDKSettings.json", b'{"Version":"18.2"}'),
            ("sdks/iPhoneSimulator18.2.sdk/SDKSettings.json", b'{"Version":"18.2"}'),
        ):
            info = tarfile.TarInfo(name=rel)
            info.size = len(body)
            tf.addfile(info, io.BytesIO(body))

    expected_sha = hashlib.sha256(archive_path.read_bytes()).hexdigest()
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path / "runner-temp"))

    def fake_download(url: str, dest: Path, *, expected_sha256: str = "", **kwargs: object) -> Path:
        dest.write_bytes(archive_path.read_bytes())
        if expected_sha256:
            from src.common import verify_sha256

            verify_sha256(dest, expected_sha256)
        return dest

    monkeypatch.setattr("src.fetch_apple_clt.download_file", fake_download)

    work_dir = tmp_path / "work"
    work_dir.mkdir()
    staged = stage_sdk(
        work_dir,
        sdk_archive_url="https://example.invalid/sdks.tar.gz",
        sdk_archive_sha256=expected_sha,
    )

    assert staged.sdk_path.name == "MacOSX15.2.sdk"
    assert staged.sdk_version == "15.2"
    assert staged.iphoneos_sdk_path is not None
    assert staged.iphoneos_sdk_path.name == "iPhoneOS18.2.sdk"
    assert staged.iphonesimulator_sdk_path is not None
    assert staged.iphonesimulator_sdk_path.name == "iPhoneSimulator18.2.sdk"


def test_stage_sdk_cache_dir_hit_recovers_runtime_without_cdn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache_dir = tmp_path / "sdk-cache"
    sdk_root = cache_dir / "sdk-v2" / "clt-latest-universal"
    macos_sdk = sdk_root / "MacOSX.sdk"
    (macos_sdk / "System" / "Library" / "Frameworks").mkdir(parents=True)
    (macos_sdk / "SDKSettings.json").write_text('{"Version":"27.3"}', encoding="utf-8")

    rt_file = (
        sdk_root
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

    swift_dir = sdk_root / "clt-runtime" / "usr" / "lib" / "swift" / "macosx"
    swift_dir.mkdir(parents=True)
    cxx_dir = sdk_root / "clt-runtime" / "usr" / "include" / "c++" / "v1"
    cxx_dir.mkdir(parents=True)
    clang_inc = sdk_root / "clt-runtime" / "usr" / "lib" / "clang" / "21" / "include"
    clang_inc.mkdir(parents=True)

    # Ensure Apple CDN catalog lookup is never invoked on a cache hit
    def fail_if_called(*args: object, **kwargs: object) -> object:
        raise AssertionError("resolve_latest_clt must not be called on sdk-cache-dir hit")

    monkeypatch.setattr("src.fetch_apple_clt.resolve_latest_clt", fail_if_called)

    work_dir = tmp_path / "work"
    work_dir.mkdir()
    staged = stage_sdk(work_dir, sdk_cache_dir=str(cache_dir))

    assert staged.sdk_path == macos_sdk.resolve()
    assert staged.sdk_version == "27.3"
    assert staged.clang_rt_path == rt_file.resolve()
    assert staged.swift_macosx_dir == swift_dir.resolve()
    assert staged.cxx_include_dir == cxx_dir.resolve()
    assert staged.clang_include_dir == clang_inc.resolve()


def test_sanitize_tbd_yaml_v4_multiline_uuids_and_multidoc(tmp_path: Path) -> None:
    import yaml

    sample_tbd = (
        "--- !tapi-tbd\n"
        "tbd-version:     4\n"
        "targets:         [ x86_64-macos, x86_64-maccatalyst, arm64-macos, arm64-maccatalyst,\n"
        "                   arm64e-macos, arm64e-maccatalyst, arm64e.x1-macos, arm64e.x1-maccatalyst ]\n"
        "uuids:\n"
        "  - target:          x86_64-macos\n"
        "    value:           11111111-1111-1111-1111-111111111111\n"
        "  - target:          arm64-macos\n"
        "    value:           22222222-2222-2222-2222-222222222222\n"
        "  - target:          arm64e.x1-macos\n"
        "    value:           33333333-3333-3333-3333-333333333333\n"
        "install-name:    '/usr/lib/libSystem.B.dylib'\n"
        "exports:\n"
        "  - targets:         [ arm64e.x1-macos, x86_64-macos, arm64-macos, arm64e-macos ]\n"
        "    symbols:         [ _printf, _malloc ]\n"
        "  - targets:         [ arm64e.x1-macos, arm64e.x1-maccatalyst ]\n"
        "    symbols:         [ _x1_only_a,\n"
        "                       _x1_only_b ]\n"
        "reexports:\n"
        "  - targets:         [ arm64e.x1-macos ]\n"
        "    libraries:       [ '/usr/lib/system/libx1_only.dylib' ]\n"
        "--- !tapi-tbd\n"
        "tbd-version:     4\n"
        "targets:         [ x86_64-macos, arm64e.x1-macos, arm64-macos ]\n"
        "install-name:    '/usr/lib/system/libsystem_c.dylib'\n"
        "...\n"
    )

    cleaned = sanitize_tbd_content(sample_tbd)
    assert "arm64e.x1" not in cleaned
    assert ", ," not in cleaned
    assert "[ ," not in cleaned
    assert ", ]" not in cleaned

    # Parse with PyYAML (ignoring !tapi-tbd tag) to verify 100% valid YAML syntax
    yaml_text = cleaned.replace("--- !tapi-tbd", "---")
    docs = list(yaml.safe_load_all(yaml_text))
    assert len(docs) == 2

    doc0 = docs[0]
    assert doc0["targets"] == [
        "x86_64-macos",
        "x86_64-maccatalyst",
        "arm64-macos",
        "arm64-maccatalyst",
        "arm64e-macos",
        "arm64e-maccatalyst",
    ]
    assert [u["target"] for u in doc0["uuids"]] == ["x86_64-macos", "arm64-macos"]
    assert len(doc0["exports"]) == 1
    assert doc0["exports"][0]["targets"] == ["x86_64-macos", "arm64-macos", "arm64e-macos"]
    assert doc0["exports"][0]["symbols"] == ["_printf", "_malloc"]
    assert "reexports" not in doc0

    doc1 = docs[1]
    assert doc1["targets"] == ["x86_64-macos", "arm64-macos"]

    # Directory-level sanitizer modifies regular .tbd files and preserves symlinks
    sdk_dir = tmp_path / "MacOSX.sdk" / "usr" / "lib"
    sdk_dir.mkdir(parents=True)
    real_tbd = sdk_dir / "libSystem.B.tbd"
    real_tbd.write_text(sample_tbd, encoding="utf-8")
    link_tbd = sdk_dir / "libSystem.tbd"
    created_symlink = False
    try:
        os.symlink("libSystem.B.tbd", link_tbd)
        created_symlink = True
    except OSError:
        pass

    count = sanitize_sdk_tbd_files(tmp_path / "MacOSX.sdk")
    assert count == 1
    if created_symlink:
        assert link_tbd.is_symlink()
        assert os.readlink(link_tbd) == "libSystem.B.tbd"
    assert "arm64e.x1" not in real_tbd.read_text(encoding="utf-8")
    # Second call hits marker in 0s
    assert sanitize_sdk_tbd_files(tmp_path / "MacOSX.sdk") == 0


def test_sanitize_tbd_v5_json() -> None:
    import json

    v5_doc = {
        "tapi_tbd_version": 5,
        "main_library": {
            "target_info": [
                {"min_deployment": "13.0", "target": "arm64-macos"},
                {"min_deployment": "27.0", "target": "arm64e.x1-macos"},
            ],
            "exported_symbols": [
                {
                    "targets": ["arm64-macos", "arm64e-macos", "arm64e.x1-macos"],
                    "data": {"global": ["_foo"]},
                },
                {
                    "targets": ["arm64e.x1-macos"],
                    "data": {"global": ["_x1_only"]},
                },
            ],
        },
    }
    cleaned = sanitize_tbd_content(json.dumps(v5_doc, indent=2))
    parsed = json.loads(cleaned)
    assert [t["target"] for t in parsed["main_library"]["target_info"]] == ["arm64-macos"]
    assert len(parsed["main_library"]["exported_symbols"]) == 1
    assert parsed["main_library"]["exported_symbols"][0]["targets"] == [
        "arm64-macos",
        "arm64e-macos",
    ]


def test_http_request_with_retry_handles_transient_503() -> None:
    calls = {"count": 0}

    class FakeResp:
        def read(self) -> bytes:
            return b"ok"

        def __enter__(self) -> "FakeResp":
            return self

        def __exit__(self, *args: object) -> None:
            return None

    def fake_urlopen(req: object, timeout: float = 60.0) -> FakeResp:
        calls["count"] += 1
        if calls["count"] < 3:
            raise urllib.error.HTTPError(
                "https://example.invalid", 503, "Service Unavailable", {}, None
            )
        return FakeResp()

    with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen), mock.patch(
        "time.sleep", return_value=None
    ) as sleep_mock:
        with http_request_with_retry(
            "https://example.invalid", max_retries=4, base_delay=0.01
        ) as resp:
            assert resp.read() == b"ok"
    assert calls["count"] == 3
    assert sleep_mock.call_count == 2


def test_maybe_synthesize_ios_populates_all_families_with_worker_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from src.fetch_apple_clt import SDKStageResult, _maybe_synthesize_ios

    mac_sdk = tmp_path / "MacOSX.sdk"
    mac_sdk.mkdir()
    base = SDKStageResult(
        sdk_path=mac_sdk,
        sdk_version="27.3",
        runtime_swift_root=None,
    )
    seen: list[str] = []

    def fake_worker(args: tuple[str, str, str, str, str | None]) -> tuple[str, str, str]:
        fam = args[0]
        seen.append(fam)
        return fam, str(tmp_path / f"{fam}-dev.sdk"), str(tmp_path / f"{fam}-sim.sdk")

    monkeypatch.setenv("APPLE_CROSS_SYNTH_WORKERS", "1")
    monkeypatch.setattr("src.fetch_apple_clt._run_synth_pair_worker", fake_worker)

    out = _maybe_synthesize_ios(
        base,
        tmp_path / "synth",
        enable_ios=True,
        ios_deployment_target="16.0",
        should_scrub=False,
        enable_watchos=True,
        enable_tvos=True,
        enable_visionos=True,
    )
    assert seen == ["ios", "watchos", "tvos", "visionos"]
    assert out.iphoneos_sdk_path == tmp_path / "ios-dev.sdk"
    assert out.watchos_sdk_path == tmp_path / "watchos-dev.sdk"
    assert out.appletvos_sdk_path == tmp_path / "tvos-dev.sdk"
    assert out.xros_sdk_path == tmp_path / "visionos-dev.sdk"
