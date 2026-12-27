# SPDX-License-Identifier: Apache-2.0
"""Unit tests for v1.2.5: xcframework resolver, fat .a thinning, package-miniapp, AltStore JSON, Range resume, CN mirrors, and dual CLI."""

from __future__ import annotations

import http.client
import io
import json
import plistlib
import struct
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

import pytest

from src import (
    brew_deps,
    common,
    dist_generators,
    ld64_wrapper as ldw,
    package_ios,
    package_miniapp,
    setup_kotlin_native,
    setup_tools,
    xcframework_resolver as xcfw,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _make_thin_macho(filetype: int = 6, cputype: int = 0x0100000C) -> bytes:
    """Minimal valid 64-bit LE Mach-O header."""
    return struct.pack(
        "<IIIIIIII",
        0xFEEDFACF,
        cputype,
        0,
        filetype,
        0,
        0,
        0,
        0,
    )


def _make_fat_binary(slices: list[tuple[int, int, bytes]]) -> bytes:
    """Build a 32-bit big-endian Mach-O universal/fat file (0xcafebabe)."""
    nfat = len(slices)
    offset = 8 + 20 * nfat
    header = bytearray(struct.pack(">II", 0xCAFEBABE, nfat))
    payload = bytearray()
    for cputype, cpusubtype, data in slices:
        header.extend(struct.pack(">IIIII", cputype, cpusubtype, offset, len(data), 0))
        payload.extend(data)
        offset += len(data)
    return bytes(header + payload)


def _make_xcframework(root: Path, name: str, *, is_static: bool = False) -> Path:
    fw_root = root / f"{name}.xcframework"
    arm_bin = b"!<arch>\narm64-static" if is_static else _make_thin_macho(filetype=6)
    sim_bin = b"!<arch>\nsim-static" if is_static else _make_thin_macho(filetype=6)
    arm_fw = fw_root / "ios-arm64" / f"{name}.framework"
    sim_fw = fw_root / "ios-arm64_x86_64-simulator" / f"{name}.framework"
    for fw_dir, blob in ((arm_fw, arm_bin), (sim_fw, sim_bin)):
        (fw_dir / "Headers").mkdir(parents=True, exist_ok=True)
        (fw_dir / "Headers" / f"{name}.h").write_text("// hdr\n", encoding="utf-8")
        (fw_dir / name).write_bytes(blob)
        (fw_dir / f"{name}.bundle").mkdir(parents=True, exist_ok=True)
        (fw_dir / f"{name}.bundle" / "res.txt").write_text("ok\n", encoding="utf-8")
    plist = {
        "CFBundlePackageType": "XFWK",
        "XCFrameworkFormatVersion": "1.0",
        "AvailableLibraries": [
            {
                "LibraryIdentifier": "ios-arm64",
                "LibraryPath": f"{name}.framework",
                "SupportedArchitectures": ["arm64"],
                "SupportedPlatform": "ios",
            },
            {
                "LibraryIdentifier": "ios-arm64_x86_64-simulator",
                "LibraryPath": f"{name}.framework",
                "SupportedArchitectures": ["arm64", "x86_64"],
                "SupportedPlatform": "ios",
                "SupportedPlatformVariant": "simulator",
            },
        ],
    }
    (fw_root / "Info.plist").write_bytes(plistlib.dumps(plist))
    return fw_root


def test_classify_extract_and_resolve_xcframework(tmp_path: Path) -> None:
    thin_ar = tmp_path / "liba.a"
    thin_ar.write_bytes(b"!<arch>\nfake-ar")
    assert xcfw.classify_apple_binary(thin_ar) == "static"

    thin_dylib = tmp_path / "libd.dylib"
    thin_dylib.write_bytes(_make_thin_macho(filetype=6))
    assert xcfw.classify_apple_binary(thin_dylib) == "dylib"

    arm_ar_bytes = b"!<arch>\nARM64_DATA"
    x64_ar_bytes = b"!<arch>\nX86_64_DATA"
    fat_ar = tmp_path / "libFatWeChat.a"
    fat_ar.write_bytes(
        _make_fat_binary([(0x0100000C, 0, arm_ar_bytes), (0x01000007, 3, x64_ar_bytes)])
    )
    assert xcfw.is_fat_apple_binary(fat_ar) is True
    assert xcfw.classify_apple_binary(fat_ar) == "static"
    thinned = xcfw.extract_thin_archive_slice(fat_ar, "arm64", tmp_path / "thin.a")
    assert thinned.read_bytes() == arm_ar_bytes

    dyn_xcfw = _make_xcframework(tmp_path, "DynKit", is_static=False)
    sl_dev = xcfw.resolve_xcframework_slice(dyn_xcfw, platform="ios", arch="arm64", simulator=False)
    assert sl_dev.library_id == "ios-arm64"
    assert sl_dev.binary_kind == "dylib"
    sl_sim = xcfw.resolve_xcframework_slice(dyn_xcfw, platform="ios", arch="arm64", simulator=True)
    assert sl_sim.library_id == "ios-arm64_x86_64-simulator"


def test_ld64_wrapper_xcframework_and_fat_static_thinning(tmp_path: Path) -> None:
    dyn_xcfw = _make_xcframework(tmp_path, "MiniDynKit", is_static=False)
    fat_ar = tmp_path / "libFatStatic.a"
    arm_data = b"!<arch>\nARM64_SLICE"
    fat_ar.write_bytes(
        _make_fat_binary([(0x0100000C, 0, arm_data), (0x01000007, 3, b"!<arch>\nX64")])
    )
    fw_parent = tmp_path / "fws"
    st_fw = fw_parent / "FatStatic.framework"
    st_fw.mkdir(parents=True)
    (st_fw / "FatStatic").write_bytes(fat_ar.read_bytes())

    args, ctx = ldw.build_linker_args(
        [
            "-platform_version", "ios", "16.0", "27.3",
            "-arch", "arm64",
            "-ObjC",
            "-xcframework", str(dyn_xcfw),
            "-F", str(fw_parent),
            "-framework", "FatStatic",
            str(fat_ar),
        ],
        env={"IPHONEOS_SDKROOT": str(tmp_path / "sdk")},
    )
    try:
        assert "-xcframework" not in args
        assert "MiniDynKit" in args
        assert f"-F{dyn_xcfw / 'ios-arm64'}" in args
        # Both -framework FatStatic and libFatStatic.a were thinned to temp .a files
        thinned_args = [a for a in args if a.endswith(".a") and Path(a).is_file()]
        assert len(thinned_args) == 2
        assert Path(thinned_args[0]).read_bytes() == arm_data
        assert Path(thinned_args[1]).read_bytes() == arm_data
    finally:
        ctx.cleanup()


def test_package_ios_static_vs_dynamic_scene_manifest_and_altstore(tmp_path: Path) -> None:
    dyn_xcfw = _make_xcframework(tmp_path, "DynKit", is_static=False)
    static_fw = tmp_path / "StaticPlugin.framework"
    static_fw.mkdir()
    (static_fw / "StaticPlugin").write_bytes(b"!<arch>\nSTATIC")
    (static_fw / "StaticPlugin.bundle").mkdir()
    (static_fw / "StaticPlugin.bundle" / "strings.json").write_text("{}", encoding="utf-8")

    app_bundle = tmp_path / "Demo.app"
    fake_bin = tmp_path / "Demo"
    fake_bin.write_bytes(_make_thin_macho(filetype=2))
    package_ios.assemble_ios_app_bundle(
        app_bundle=app_bundle,
        app_name="Demo",
        bundle_id="org.example.demo",
        arm64_binary=str(fake_bin),
        frameworks_dir=f"{dyn_xcfw},{static_fw}",
        scene_delegate_class="AppleCrossSceneDelegate",
    )
    # Dynamic xcframework embedded with Headers stripped & inner bundle kept
    assert (app_bundle / "Frameworks" / "DynKit.framework" / "DynKit").is_file()
    assert not (app_bundle / "Frameworks" / "DynKit.framework" / "Headers").exists()
    assert (app_bundle / "Frameworks" / "DynKit.framework" / "DynKit.bundle" / "res.txt").is_file()
    # Static framework NOT in Frameworks/, inner bundle extracted to .app root
    assert not (app_bundle / "Frameworks" / "StaticPlugin.framework").exists()
    assert (app_bundle / "StaticPlugin.bundle" / "strings.json").is_file()
    # iOS 27 UIApplicationSceneManifest injected
    info = plistlib.loads((app_bundle / "Info.plist").read_bytes())
    scenes = info["UIApplicationSceneManifest"]["UISceneConfigurations"]["UIWindowSceneSessionRoleApplication"]
    assert scenes[0]["UISceneDelegateClassName"] == "AppleCrossSceneDelegate"

    # AltStore / SideStore JSON generator
    ipa = tmp_path / "Demo.ipa"
    ipa.write_bytes(b"PK\x03\x04fake-ipa-payload")
    feed_path = dist_generators.generate_altstore_source(
        ipa_path=ipa,
        app_name="Demo",
        bundle_id="org.example.demo",
        version="1.2.5",
        download_url="https://example.com/Demo.ipa",
        output_path=tmp_path / "altstore-source.json",
    )
    feed = json.loads(feed_path.read_text(encoding="utf-8"))
    assert feed["apps"][0]["bundleIdentifier"] == "org.example.demo"
    assert feed["apps"][0]["size"] == ipa.stat().st_size
    assert len(feed["apps"][0]["sha256"]) == 64


def test_package_miniapp_templates_and_uniapp_staging(tmp_path: Path) -> None:
    ios_src = package_miniapp.render_webview_ios_main_m()
    assert "AppleCrossSceneDelegate" in ios_src
    assert "UIWindowSceneDelegate" in ios_src
    assert "window.AppleCross" in ios_src
    assert "app://localhost/index.html" in ios_src
    assert "AppleCrossSceneDelegate" in package_miniapp.render_finclip_main_m(
        sdk_key="k", sdk_secret="s", api_server="https://api.finclip.com",
        applet_id="app1", crypt_type="SM", has_offline_zip=True,
    )
    assert "AppleCrossSceneDelegate" in package_miniapp.render_uniapp_main_m()
    assert 'objc_getClass("PDRCore")' in package_miniapp.render_uniapp_main_m()

    www = tmp_path / "www"
    www.mkdir()
    (www / "manifest.json").write_text(json.dumps({"id": "__UNI__ABC123"}), encoding="utf-8")
    (www / "index.html").write_text("<h1>Hi</h1>", encoding="utf-8")
    sdk = tmp_path / "App-iOS-SDK"
    (sdk / "Libs").mkdir(parents=True)
    (sdk / "Bundles" / "PandoraApi.bundle").mkdir(parents=True)
    (sdk / "Libs" / "libCore.a").write_bytes(b"!<arch>\n")
    res = tmp_path / "staged"
    appid = package_miniapp._detect_uni_appid(www, "")
    assert appid == "__UNI__ABC123"
    fws, bundles = package_miniapp._stage_uniapp_resources(
        www_dir=www, uni_appid=appid, short_version="1.2.5", uni_sdk_dir=sdk, res_dir=res
    )
    assert (res / "Pandora" / "apps" / "__UNI__ABC123" / "www" / "index.html").is_file()
    assert 'appid="__UNI__ABC123"' in (res / "control.xml").read_text(encoding="utf-8")
    assert len(fws) == 1 and len(bundles) == 1


def test_http_range_resume_and_cross_origin_auth_strip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Cross-origin redirect strips Authorization header
    handler = common._SafeAuthRedirectHandler()
    orig_req = urllib.request.Request(
        "https://api.github.com/repos/foo/bar",
        headers={"Authorization": "Bearer secret-tok"},
    )
    new_req = handler.redirect_request(
        orig_req, None, 302, "Found", {}, "https://objects.githubusercontent.com/blob"
    )
    assert new_req is not None
    assert not new_req.has_header("Authorization")

    # 2. HTTP Range 206 resume across IncompleteRead
    full_data = b"0123456789ABCDEF" * 4
    calls: list[dict[str, str]] = []

    class FakeResp:
        def __init__(self, status: int, chunks: list[bytes], fail_after: bool = False) -> None:
            self.status = status
            self._chunks = list(chunks)
            self._fail_after = fail_after

        def __enter__(self) -> FakeResp:
            return self

        def __exit__(self, *a) -> None:
            return None

        def read(self, n: int = -1) -> bytes:
            if self._chunks:
                return self._chunks.pop(0)
            if self._fail_after:
                raise http.client.IncompleteRead(b"")
            return b""

    def fake_request(url, *, headers=None, **kwargs):
        hdrs = dict(headers or {})
        calls.append(hdrs)
        if "Range" not in hdrs:
            return FakeResp(200, [full_data[:20]], fail_after=True)
        assert hdrs["Range"] == "bytes=20-"
        return FakeResp(206, [full_data[20:]])

    monkeypatch.setattr(common, "http_request_with_retry", fake_request)
    dst = tmp_path / "resumed.bin"
    common.download_file("https://example.com/file.bin", dst, base_delay=0.0)
    assert dst.read_bytes() == full_data
    assert len(calls) == 2


def test_cn_mirrors_and_dual_cli_pure_lf() -> None:
    cn_maven = setup_kotlin_native.get_maven_central_mirrors(mirror_profile="cn")
    assert setup_kotlin_native.ALIYUN_MAVEN_CENTRAL_MIRROR in cn_maven[:2]
    brew_cands = brew_deps._bottle_candidate_urls(
        "https://ghcr.io/v2/homebrew/core/zstd/blobs/sha256:abc",
        "zstd",
        "arm64_sequoia",
        mirror_profile="cn",
    )
    assert "mirrors.tuna.tsinghua.edu.cn" in brew_cands[0][0]
    assert brew_cands[0][1] is False

    for rel in ("bin/apple-cross", "bin/macos-cross", "scripts/install.sh"):
        raw = (REPO_ROOT / rel).read_bytes()
        assert b"\r\n" not in raw, f"{rel} must use pure LF"
        assert raw.startswith(b"#!/usr/bin/env bash\n")
        assert b"while [ -L" in raw or rel == "scripts/install.sh"
