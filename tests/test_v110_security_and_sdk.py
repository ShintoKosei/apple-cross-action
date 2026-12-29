"""Tests for v1.1.0 security helpers, latest-universal CLT selection, sdk-v2 cache isolation, Zig args, and aarch64 host support."""

from __future__ import annotations

import os

import datetime
import hashlib
import io
import struct
import sys
import tarfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.common import (
    get_host_arch,
    mask_secret,
    redact_url,
    validate_https_url,
)
from src.export_env import export_toolchain_env
from src.fetch_apple_clt import (
    AR_MAGIC,
    CLTProduct,
    SDKStageResult,
    inspect_archive_arches,
    normalize_sdk_selector,
    resolve_sdk_cache_subdir,
    stage_sdk,
)
from src.setup_tools import (
    LIBDMG_COMMIT_SHA,
    RCODESIGN_SHA256,
    RCODESIGN_URLS,
    install_libdmg_hfsplus,
    install_nsh,
    install_rcodesign,
    resolve_swift_download_url,
)


def _make_macho64_obj(cputype: int) -> bytes:
    # Minimal 64-bit little-endian Mach-O header (32 bytes)
    return struct.pack("<IiiIIIII", 0xFEEDFACF, cputype, 0, 1, 0, 0, 0, 0)


def _make_ar_member(name: str, payload: bytes, *, bsd_extended: bool = False) -> bytes:
    if bsd_extended:
        name_bytes = name.encode("ascii") + b"\x00"
        pad = (4 - (len(name_bytes) % 4)) % 4
        name_padded = name_bytes + (b"\x00" * pad)
        body = name_padded + payload
        hdr_name = f"#1/{len(name_padded)}".ljust(16)
    else:
        body = payload
        hdr_name = name[:16].ljust(16)
    hdr = (
        f"{hdr_name}"
        f"{'0':<12}"
        f"{'0':<6}"
        f"{'0':<6}"
        f"{'100644':<8}"
        f"{str(len(body)):<10}"
        "`\n"
    ).encode("ascii")
    assert len(hdr) == 60
    trailing = b"\n" if (len(body) & 1) else b""
    return hdr + body + trailing


def _make_thin_ar(cputype: int, *, bsd_extended: bool = True) -> bytes:
    symdef = _make_ar_member("__.SYMDEF SORTED", b"\x00" * 16, bsd_extended=bsd_extended)
    obj = _make_ar_member("is_platform_version_at_least.o", _make_macho64_obj(cputype), bsd_extended=bsd_extended)
    return AR_MAGIC + symdef + obj


def _make_fat_archive(slices: list[tuple[int, bytes]], *, fat64: bool = False) -> bytes:
    magic = 0xCAFEBABF if fat64 else 0xCAFEBABE
    entry_fmt = ">IIQQII" if fat64 else ">IIIII"
    entry_size = struct.calcsize(entry_fmt)
    offset = 8 + len(slices) * entry_size
    headers = bytearray(struct.pack(">II", magic, len(slices)))
    body = bytearray()
    for cputype, data in slices:
        if fat64:
            headers.extend(struct.pack(entry_fmt, cputype, 0, offset, len(data), 3, 0))
        else:
            headers.extend(struct.pack(entry_fmt, cputype, 0, offset, len(data), 3))
        body.extend(data)
        offset += len(data)
    return bytes(headers) + bytes(body)


def test_mask_secret_emits_gha_masks_per_nonempty_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    mask_secret("line-one\n\nline-two\r\n")
    out = capsys.readouterr().out
    assert out == "::add-mask::line-one\n::add-mask::line-two\n"

    mask_secret(None)
    mask_secret("")
    assert capsys.readouterr().out == ""

    monkeypatch.setenv("GITHUB_ACTIONS", "false")
    mask_secret("should-not-print")
    assert capsys.readouterr().out == ""


def test_redact_url_strips_credentials_query_and_fragment() -> None:
    assert (
        redact_url("https://user:secret@s3.example.com:8443/bucket/sdk.tar.zst?X-Amz-Signature=deadbeef#top")
        == "https://s3.example.com:8443/bucket/sdk.tar.zst"
    )
    assert redact_url("https://example.com/path/file.tar.gz?token=abc") == "https://example.com/path/file.tar.gz"
    assert redact_url("https://[::1]:9000/a/b?k=v") == "https://[::1]:9000/a/b"
    assert redact_url("") == ""


def test_validate_https_url_enforces_https_and_redacts_errors() -> None:
    ok = "https://cdn.example.com/sdk.tar.gz?token=supersecret"
    assert validate_https_url(f"  {ok}  ", "sdk-archive-url") == ok

    for bad in (
        "http://cdn.example.com/sdk.tar.gz?token=leakme",
        "file:///etc/passwd",
        "ftp://example.com/sdk.tar.gz",
        "https:///no-host",
        "",
    ):
        with pytest.raises(ValueError) as exc:
            validate_https_url(bad, "sdk-archive-url")
        assert "leakme" not in str(exc.value)


def test_inspect_archive_arches_fat_and_thin_archives(tmp_path: Path) -> None:
    arm64_ar = _make_thin_ar(0x0100000C, bsd_extended=True)
    x64_ar = _make_thin_ar(0x01000007, bsd_extended=False)

    p_arm = tmp_path / "arm64.a"
    p_arm.write_bytes(arm64_ar)
    assert inspect_archive_arches(p_arm) == {"arm64"}

    p_x64 = tmp_path / "x64.a"
    p_x64.write_bytes(x64_ar)
    assert inspect_archive_arches(p_x64) == {"x86_64"}

    p_fat32 = tmp_path / "universal32.a"
    p_fat32.write_bytes(_make_fat_archive([(0x0100000C, arm64_ar), (0x01000007, x64_ar)], fat64=False))
    assert inspect_archive_arches(p_fat32) == {"arm64", "x86_64"}

    p_fat64 = tmp_path / "universal64.a"
    p_fat64.write_bytes(_make_fat_archive([(0x0100000C, arm64_ar), (0x01000007, x64_ar)], fat64=True))
    assert inspect_archive_arches(p_fat64) == {"arm64", "x86_64"}


def test_latest_universal_skips_single_arch_newest_and_falls_back_gracefully(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert normalize_sdk_selector("") == "latest-universal"
    assert normalize_sdk_selector("latest-universal") == "latest-universal"
    assert normalize_sdk_selector("latest") == "latest"
    assert normalize_sdk_selector("26") == "26"

    newest = CLTProduct(
        product_id="clt-new-arm-only",
        sdk_pkg_url="https://swcdn.apple.com/new/CLTools_macOSNMOS_SDK.pkg",
        executables_pkg_url="https://swcdn.apple.com/new/CLTools_Executables.pkg",
        post_date=datetime.datetime(2026, 12, 1),
        version="27.3",
        sdk_major="27",
    )
    older_univ = CLTProduct(
        product_id="clt-old-universal",
        sdk_pkg_url="https://swcdn.apple.com/old/CLTools_macOSNMOS_SDK.pkg",
        executables_pkg_url="https://swcdn.apple.com/old/CLTools_Executables.pkg",
        post_date=datetime.datetime(2026, 6, 1),
        version="26.4",
        sdk_major="26",
    )

    monkeypatch.setattr(
        "src.fetch_apple_clt.resolve_clt_candidates",
        lambda **kwargs: [newest, older_univ],
    )

    arm_only_bytes = _make_thin_ar(0x0100000C)
    univ_bytes = _make_fat_archive([(0x0100000C, arm_only_bytes), (0x01000007, _make_thin_ar(0x01000007))])
    downloaded_sdk_urls: list[str] = []

    def fake_download(url: str, dest: Path, **kwargs: object) -> Path:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(url, encoding="utf-8")
        if url.endswith("CLTools_macOSNMOS_SDK.pkg"):
            downloaded_sdk_urls.append(url)
        return dest

    def fake_extract_exec(pkg_path: Path, dest_runtime_dir: Path) -> dict[str, Path | None]:
        src_url = pkg_path.read_text(encoding="utf-8")
        rt = dest_runtime_dir / "usr" / "lib" / "clang" / "21" / "lib" / "darwin" / "libclang_rt.osx.a"
        rt.parent.mkdir(parents=True, exist_ok=True)
        rt.write_bytes(arm_only_bytes if "/new/" in src_url else univ_bytes)
        return {
            "clang_rt_path": rt,
            "swift_macosx_dir": None,
            "cxx_include_dir": None,
            "clang_include_dir": None,
        }

    def fake_extract_sdk(pkg_path: Path, dest_sdk_dir: Path) -> tuple[Path, str]:
        src_url = pkg_path.read_text(encoding="utf-8")
        dest_sdk_dir.mkdir(parents=True, exist_ok=True)
        ver = "27.3" if "/new/" in src_url else "26.4"
        (dest_sdk_dir / "SDKSettings.json").write_text(f'{{"Version":"{ver}"}}', encoding="utf-8")
        return dest_sdk_dir, ver

    monkeypatch.setattr("src.fetch_apple_clt.download_file", fake_download)
    monkeypatch.setattr("src.fetch_apple_clt.extract_executables_pkg", fake_extract_exec)
    monkeypatch.setattr("src.fetch_apple_clt.extract_sdk_pkg", fake_extract_sdk)

    # 1. Default "" ("latest-universal") skips arm64-only newest and selects universal older CLT
    staged = stage_sdk(tmp_path / "work-univ")
    assert staged.sdk_version == "26.4"
    assert downloaded_sdk_urls == [older_univ.sdk_pkg_url]
    assert staged.clang_rt_path is not None
    assert inspect_archive_arches(staged.clang_rt_path) == {"arm64", "x86_64"}

    # 2. If catalog has ONLY single-arch candidates, falls back gracefully to newest
    downloaded_sdk_urls.clear()
    monkeypatch.setattr(
        "src.fetch_apple_clt.resolve_clt_candidates",
        lambda **kwargs: [newest],
    )
    staged_fb = stage_sdk(tmp_path / "work-fb", sdk_major_version="latest-universal")
    assert staged_fb.sdk_version == "27.3"
    assert downloaded_sdk_urls == [newest.sdk_pkg_url]


def test_sdk_cache_dir_v2_namespaces_and_ignores_legacy_flat_sdk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cache_dir = tmp_path / "cache"

    # Legacy flat `<sdk-cache-dir>/sdk` must be ignored
    legacy_sdk = cache_dir / "sdk" / "MacOSX.sdk"
    (legacy_sdk / "System" / "Library" / "Frameworks").mkdir(parents=True)
    (legacy_sdk / "SDKSettings.json").write_text('{"Version":"99.0"}', encoding="utf-8")

    # Verify deterministic namespace paths
    p_univ = resolve_sdk_cache_subdir(cache_dir)
    p_26 = resolve_sdk_cache_subdir(cache_dir, sdk_major_version="26")
    p_latest = resolve_sdk_cache_subdir(cache_dir, sdk_major_version="latest")
    p_url_a = resolve_sdk_cache_subdir(
        cache_dir, sdk_archive_url="https://r2.example.com/sdk.tar.gz?sig=tokenA"
    )
    p_url_b = resolve_sdk_cache_subdir(
        cache_dir, sdk_archive_url="https://r2.example.com/sdk.tar.gz?sig=tokenB"
    )

    assert p_univ == (cache_dir / "sdk-v2" / "clt-latest-universal").resolve()
    assert p_26 == (cache_dir / "sdk-v2" / "clt-26").resolve()
    assert p_latest == (cache_dir / "sdk-v2" / "clt-latest").resolve()
    expected_url_hash = hashlib.sha256(b"https://r2.example.com/sdk.tar.gz").hexdigest()[:16]
    assert p_url_a == (cache_dir / "sdk-v2" / f"url-{expected_url_hash}").resolve()
    assert p_url_a == p_url_b
    assert len({p_univ, p_26, p_latest, p_url_a}) == 4

    # Populate ONLY clt-26 namespace and verify clt-26 reuses it while legacy /sdk is ignored
    sdk26 = p_26 / "MacOSX.sdk"
    (sdk26 / "System" / "Library" / "Frameworks").mkdir(parents=True)
    (sdk26 / "SDKSettings.json").write_text('{"Version":"26.2"}', encoding="utf-8")

    staged26 = stage_sdk(tmp_path / "w26", sdk_cache_dir=str(cache_dir), sdk_major_version="26")
    assert staged26.sdk_path == sdk26.resolve()
    assert staged26.sdk_version == "26.2"

    # Reject non-HTTPS sdk-archive-url and verify presigned query tokens are never logged
    with pytest.raises(ValueError):
        stage_sdk(tmp_path / "w-http", sdk_archive_url="http://example.com/sdk.tar.gz?sig=secret123")

    archive_path = tmp_path / "custom.tar.gz"
    with tarfile.open(archive_path, "w:gz") as tf:
        body = b'{"Version":"15.4"}'
        ti = tarfile.TarInfo("MacOSX15.4.sdk/SDKSettings.json")
        ti.size = len(body)
        tf.addfile(ti, io.BytesIO(body))

    def fake_dl(url: str, dest: Path, **kwargs: object) -> Path:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(archive_path.read_bytes())
        return dest

    monkeypatch.setattr("src.fetch_apple_clt.download_file", fake_dl)
    staged_url = stage_sdk(
        tmp_path / "w-url",
        sdk_cache_dir=str(cache_dir),
        sdk_archive_url="https://r2.example.com/sdk.tar.gz?sig=superSecretToken999",
    )
    assert staged_url.sdk_version == "15.4"
    assert str(p_url_a) in str(staged_url.sdk_path)
    out = capsys.readouterr().out
    assert "superSecretToken999" not in out
    assert "https://r2.example.com/sdk.tar.gz" in out


def test_export_toolchain_env_exports_zig_macos_sdk_args(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh_env = tmp_path / "gh_env"
    gh_path = tmp_path / "gh_path"
    gh_env.write_text("", encoding="utf-8")
    gh_path.write_text("", encoding="utf-8")
    monkeypatch.setenv("GITHUB_ENV", str(gh_env))
    monkeypatch.setenv("GITHUB_PATH", str(gh_path))

    sdk = tmp_path / "MacOSX.sdk"
    (sdk / "System" / "Library" / "Frameworks").mkdir(parents=True)
    (sdk / "usr" / "lib").mkdir(parents=True)

    exported = export_toolchain_env(
        work_dir=tmp_path / "work",
        staged=SDKStageResult(sdk_path=sdk),
        deployment_target="13.0",
    )
    expected_prefix = (
        f"-isysroot {sdk} "
        f"-F{sdk / 'System' / 'Library' / 'Frameworks'} "
        f"-L{sdk / 'usr' / 'lib'}"
    )
    assert exported.env_vars["ZIG_MACOS_SDK_ARGS"] == expected_prefix
    assert f"ZIG_MACOS_SDK_ARGS={expected_prefix}" in gh_env.read_text(encoding="utf-8")


def test_aarch64_linux_host_support_in_setup_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("platform.machine", lambda: "aarch64")
    assert get_host_arch() == "aarch64"

    # 1. rcodesign downloads aarch64 tarball & verifies aarch64 pinned SHA-256
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        payload = b"#!/bin/sh\necho rcodesign-aarch64\n"
        ti = tarfile.TarInfo("apple-codesign-0.29.0/rcodesign")
        ti.size = len(payload)
        tf.addfile(ti, io.BytesIO(payload))
    tar_bytes = buf.getvalue()
    synth_sha = hashlib.sha256(tar_bytes).hexdigest()

    monkeypatch.setitem(RCODESIGN_SHA256, "aarch64", synth_sha)
    seen_urls: list[str] = []

    def fake_dl(url: str, dest: Path, *, expected_sha256: str = "", **kwargs: object) -> Path:
        seen_urls.append(url)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(tar_bytes)
        assert expected_sha256 == synth_sha
        return dest

    monkeypatch.setattr("src.setup_tools.download_file", fake_dl)
    rc_path = install_rcodesign(tool_cache_dir=tmp_path / "tc", work_dir=tmp_path / "w", windows=False)
    assert seen_urls == [RCODESIGN_URLS["aarch64"]]
    assert "aarch64" in str(rc_path)
    assert rc_path.is_file()

    # 2. libdmg-hfsplus caches under aarch64
    dmg_cached = tmp_path / "tc" / "libdmg-hfsplus" / LIBDMG_COMMIT_SHA / "aarch64" / "bin" / ("dmg.exe" if os.name == "nt" else "dmg")
    dmg_cached.parent.mkdir(parents=True)
    dmg_cached.write_text("#!/bin/sh\n", encoding="utf-8")
    assert install_libdmg_hfsplus(tool_cache_dir=tmp_path / "tc", work_dir=tmp_path / "w") == dmg_cached

    # 3. Swift toolchain resolves ubuntu2404-aarch64
    ver, swift_url = resolve_swift_download_url("6.0", "aarch64")
    assert ver == "6.0.3"
    assert "ubuntu2404-aarch64" in swift_url
    assert "ubuntu24.04-aarch64.tar.gz" in swift_url

    # 4. Native Shell (nsh) caches under aarch64
    nsh_cached = tmp_path / "tc" / "nsh" / "latest" / "aarch64" / "bin" / "nsh"
    nsh_cached.parent.mkdir(parents=True)
    nsh_cached.write_text("#!/bin/sh\n", encoding="utf-8")
    nsh_res = install_nsh(
        tool_cache_dir=tmp_path / "tc",
        work_dir=tmp_path / "w",
        write_github_files=False,
    )
    assert nsh_res["nsh_path"] == str(nsh_cached)
