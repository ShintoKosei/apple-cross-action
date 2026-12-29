# SPDX-License-Identifier: Apache-2.0
"""v2.0.0 Lane 3 tests: F27-F29, Anti-Stub Gate, Signing/Notarization, Zero-SDK, Range Fetch, DX & Compliance."""

from __future__ import annotations

import hashlib
import http.server
import io
import json
import os
import plistlib
import re
import shutil
import socketserver
import struct
import subprocess
import sys
import threading
import zipfile
import zlib
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src import (
    cli,
    common,
    fetch_apple_clt,
    host_adapter,
    ios_scene_bridge,
    ld64_wrapper,
    package_ios,
    package_macos,
    rust_core,
    swiftpm_dep_builder,
    synthesize_ios_sdk,
    udif_dmg_writer,
    verify_artifacts,
    xcframework_builder,
    xcodeproj_builder,
)


def _make_minimal_arm64_ios_macho(
    *,
    extra_dylibs: tuple[str, ...] = ("/usr/lib/libSystem.B.dylib", "/System/Library/Frameworks/UIKit.framework/UIKit"),
    payload_marker: bytes = b"",
    pad_to_bytes: int = 0x4000,
) -> bytes:
    """Construct a valid minimal thin 64-bit arm64 iOS Mach-O executable."""
    cmds = bytearray()
    # LC_BUILD_VERSION (0x32), platform=2 (iOS), minos=16.0.0, sdk=18.0.0
    cmds.extend(struct.pack("<IIIIII", 0x32, 24, 2, 0x00100000, 0x00120000, 0))
    for dylib in extra_dylibs:
        raw_name = dylib.encode("utf-8") + b"\x00"
        cmd_len = ((24 + len(raw_name) + 7) // 8) * 8
        cmds.extend(struct.pack("<IIIIII", 0x0C, cmd_len, 24, 2, 0x00010000, 0x00010000))
        cmds.extend(raw_name)
        cmds.extend(b"\x00" * (cmd_len - 24 - len(raw_name)))
    ncmds = 1 + len(extra_dylibs)
    header = struct.pack(
        "<IIIIIIII",
        verify_artifacts.MH_MAGIC_64,
        verify_artifacts.CPU_TYPE_ARM64,
        0,
        verify_artifacts.MH_EXECUTE,
        ncmds,
        len(cmds),
        0,
        0,
    )
    total = max(pad_to_bytes, 32 + len(cmds) + len(payload_marker) + 64)
    buf = bytearray(total)
    buf[0:32] = header
    buf[32 : 32 + len(cmds)] = cmds
    if payload_marker:
        off = 32 + len(cmds) + 16
        buf[off : off + len(payload_marker)] = payload_marker
    return bytes(buf)


def _make_minimal_mobileprovision(
    *,
    team_id: str = "T9A8B7C6D5",
    bundle_id: str = "io.element.elementx",
    app_groups: list[str] | None = None,
    extra_entitlements: dict[str, Any] | None = None,
) -> bytes:
    ent: dict[str, Any] = {
        "application-identifier": f"{team_id}.{bundle_id}",
        "com.apple.developer.team-identifier": team_id,
        "get-task-allow": True,
        "keychain-access-groups": [f"{team_id}.*"],
    }
    if app_groups is not None:
        ent["com.apple.security.application-groups"] = list(app_groups)
    if extra_entitlements:
        ent.update(extra_entitlements)
    plist_bytes = plistlib.dumps(
        {
            "AppIDName": "TestProfile",
            "ApplicationIdentifierPrefix": [team_id],
            "TeamIdentifier": [team_id],
            "Entitlements": ent,
        },
        fmt=plistlib.FMT_XML,
        sort_keys=True,
    )
    # Wrap inside dummy CMS-like prefix/suffix bytes.
    return b"\x30\x82\x01\x00CMSHEADER" + plist_bytes + b"CMSTRAILER\x00\x00"


# ---------------------------------------------------------------------------
# Task 1: F27 (.xcconfig in PBXGroup subdirs + #include?/<...> + entitlements)
# ---------------------------------------------------------------------------


def test_f27_xcconfig_group_path_map_and_includes_and_expansion(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "Config" / "Shared"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "Common.xcconfig").write_text(
        "BASE_BUNDLE_IDENTIFIER = io.element.elementx\n"
        "APP_GROUP_IDENTIFIER = group.$(BASE_BUNDLE_IDENTIFIER)\n",
        encoding="utf-8",
    )
    (cfg_dir / "Release.xcconfig").write_text(
        '#include? "MissingOptional.xcconfig"\n'
        "#include <Common.xcconfig>\n"
        "PRODUCT_BUNDLE_IDENTIFIER = $(BASE_BUNDLE_IDENTIFIER)\n",
        encoding="utf-8",
    )

    objects = {
        "PROJ": {"isa": "PBXProject", "mainGroup": "GRP_MAIN"},
        "GRP_MAIN": {"isa": "PBXGroup", "children": ["GRP_CFG"], "sourceTree": "<group>"},
        "GRP_CFG": {
            "isa": "PBXGroup",
            "path": "Config/Shared",
            "children": ["FILE_REL"],
            "sourceTree": "<group>",
        },
        "FILE_REL": {
            "isa": "PBXFileReference",
            "path": "Release.xcconfig",
            "sourceTree": "<group>",
        },
        "CFG_REL": {
            "isa": "XCBuildConfiguration",
            "name": "Release",
            "baseConfigurationReference": "FILE_REL",
            "buildSettings": {
                "PRODUCT_NAME": "ElementX",
            },
        },
        "CFGLIST": {
            "isa": "XCConfigurationList",
            "buildConfigurations": ["CFG_REL"],
        },
    }

    resolved = xcodeproj_builder._resolve_build_config(
        objects,
        "CFGLIST",
        "Release",
        platform="ios",
        base_settings={"SRCROOT": str(tmp_path)},
    )
    assert resolved["BASE_BUNDLE_IDENTIFIER"] == "io.element.elementx"
    assert resolved["APP_GROUP_IDENTIFIER"] == "group.io.element.elementx"
    assert resolved["PRODUCT_BUNDLE_IDENTIFIER"] == "io.element.elementx"


def test_f27_entitlements_sanitize_adhoc_profile_and_preserve_raw(tmp_path: Path) -> None:
    raw_ent = tmp_path / "ElementX.entitlements"
    raw_ent.write_bytes(
        plistlib.dumps(
            {
                "aps-environment": "production",
                "com.apple.developer.associated-domains": ["applinks:element.io"],
                "com.apple.developer.usernotifications.filtering": True,
                "com.apple.developer.icloud-services": ["CloudKit"],
                "com.apple.security.application-groups": ["group.$(BASE_BUNDLE_IDENTIFIER)"],
                "keychain-access-groups": ["$(AppIdentifierPrefix)$(CFBundleIdentifier)"],
                "get-task-allow": True,
            },
            fmt=plistlib.FMT_XML,
            sort_keys=True,
        )
    )

    # 1. Ad-hoc mode strips cloud-portal keys but retains expanded app-groups & keychain-access-groups.
    out_adhoc = tmp_path / "adhoc.entitlements"
    res_adhoc = package_ios.sanitize_entitlements_for_signing(
        raw_ent,
        out_adhoc,
        mode="adhoc",
        bundle_id="io.element.elementx",
        extra_vars={"BASE_BUNDLE_IDENTIFIER": "io.element.elementx"},
    )
    assert res_adhoc["ok"] is True
    parsed_adhoc = plistlib.loads(out_adhoc.read_bytes())
    assert "aps-environment" not in parsed_adhoc
    assert "com.apple.developer.associated-domains" not in parsed_adhoc
    assert "com.apple.developer.usernotifications.filtering" not in parsed_adhoc
    assert "com.apple.developer.icloud-services" not in parsed_adhoc
    assert parsed_adhoc["com.apple.security.application-groups"] == ["group.io.element.elementx"]
    assert parsed_adhoc["keychain-access-groups"] == ["io.element.elementx"]

    # 2. preserve_raw=True keeps cloud-portal keys untouched.
    out_raw = tmp_path / "raw.entitlements"
    package_ios.sanitize_entitlements_for_signing(
        raw_ent,
        out_raw,
        mode="adhoc",
        bundle_id="io.element.elementx",
        preserve_raw=True,
        extra_vars={"BASE_BUNDLE_IDENTIFIER": "io.element.elementx"},
    )
    parsed_raw = plistlib.loads(out_raw.read_bytes())
    assert parsed_raw["aps-environment"] == "production"
    assert parsed_raw["com.apple.developer.associated-domains"] == ["applinks:element.io"]

    # 3. Profile mode extracts real <TEAM>. prefix and aligns to mobileprovision whitelist.
    mp_path = tmp_path / "embedded.mobileprovision"
    mp_path.write_bytes(
        _make_minimal_mobileprovision(
            team_id="TEAM123456",
            bundle_id="io.element.elementx",
            app_groups=["group.io.element.elementx"],
        )
    )
    out_prof = tmp_path / "profile.entitlements"
    res_prof = package_ios.sanitize_entitlements_for_signing(
        raw_ent,
        out_prof,
        mode="profile",
        bundle_id="io.element.elementx",
        profile_path=mp_path,
        extra_vars={"BASE_BUNDLE_IDENTIFIER": "io.element.elementx"},
    )
    assert res_prof["ok"] is True
    parsed_prof = plistlib.loads(out_prof.read_bytes())
    assert parsed_prof["keychain-access-groups"] == ["TEAM123456.io.element.elementx"]
    assert parsed_prof["com.apple.security.application-groups"] == ["group.io.element.elementx"]
    assert parsed_prof["application-identifier"] == "TEAM123456.io.element.elementx"
    assert "aps-environment" not in parsed_prof


# ---------------------------------------------------------------------------
# Task 1: F28 (SceneBridge window adoption + WebKit UILaunchScreen + ATS)
# ---------------------------------------------------------------------------


def test_f28_scene_bridge_source_adopts_existing_window_and_fallback_only_when_absent() -> None:
    src = ios_scene_bridge.IOS_SCENE_BRIDGE_OBJC_SRC
    assert "_acsbCreatedFallbackWindow" in src
    assert "_acsbEnsureFallbackWindowIfNeeded:" in src
    assert "windowScene.coordinateSpace.bounds" in src
    assert "win.windowScene = windowScene;" in src
    assert "[win makeKeyAndVisible];" in src
    assert "app.delegate" in src
    assert "app.windows" in src


def test_f28_webkit_auto_uilaunchscreen_and_allow_local_networking(tmp_path: Path) -> None:
    bin_path = tmp_path / "WebDemo"
    bin_path.write_bytes(
        _make_minimal_arm64_ios_macho(
            extra_dylibs=(
                "/usr/lib/libSystem.B.dylib",
                "/System/Library/Frameworks/UIKit.framework/UIKit",
                "/System/Library/Frameworks/WebKit.framework/WebKit",
            )
        )
    )
    profile = ios_scene_bridge.inspect_ios_binary_scene_profile(bin_path)
    assert profile["links_webkit"] is True

    # Supply a custom Info.plist lacking UILaunchScreen; assemble_ios_app_bundle should inject it
    # and apply allow_local_networking + info_plist_extra.
    custom_plist = tmp_path / "Info.plist"
    custom_plist.write_bytes(
        plistlib.dumps(
            {
                "CFBundleExecutable": "WebDemo",
                "CFBundleIdentifier": "org.example.webdemo",
                "CFBundleName": "WebDemo",
                "CFBundlePackageType": "APPL",
            },
            fmt=plistlib.FMT_XML,
        )
    )
    app_dir = tmp_path / "WebDemo.app"
    package_ios.assemble_ios_app_bundle(
        app_bundle=app_dir,
        app_name="WebDemo",
        bundle_id="org.example.webdemo",
        arm64_binary=str(bin_path),
        info_plist_path=str(custom_plist),
        allow_local_networking=True,
        info_plist_extra="ITSAppUsesNonExemptEncryption=false\nCustomBuildNum=42",
    )
    final_plist = plistlib.loads((app_dir / "Info.plist").read_bytes())
    assert final_plist["UILaunchScreen"] == {}
    assert final_plist["NSAppTransportSecurity"]["NSAllowsLocalNetworking"] is True
    assert final_plist["ITSAppUsesNonExemptEncryption"] is False
    assert final_plist["CustomBuildNum"] == 42


# ---------------------------------------------------------------------------
# Task 1: F29 (SwiftPM platforms upward eff_deploy = max(root, pkg))
# ---------------------------------------------------------------------------


def test_f29_swiftpm_manifest_platforms_upward_deployment_floor() -> None:
    manifest = {
        "name": "ModernPkg",
        "platforms": [
            {"platformName": "ios", "version": "18.0"},
            {"platformName": "macos", "version": "15.0"},
        ],
    }
    assert (
        swiftpm_dep_builder.resolve_manifest_platform_deployment_target(manifest, "ios", "16.0")
        == "18.0"
    )
    assert (
        swiftpm_dep_builder.resolve_manifest_platform_deployment_target(manifest, "ios", "18.4")
        == "18.4"
    )
    assert (
        swiftpm_dep_builder.resolve_manifest_platform_deployment_target(manifest, "macos", "13.0")
        == "15.0"
    )

    dst = swiftpm_dep_builder.SpmBuildArtifacts(min_deployment_targets={"ios": "16.0"})
    src = swiftpm_dep_builder.SpmBuildArtifacts(min_deployment_targets={"ios": "18.0"})
    swiftpm_dep_builder._merge_artifacts(dst, src)
    assert dst.min_deployment_targets["ios"] == "18.0"


# ---------------------------------------------------------------------------
# Task 3: Anti-Stub UI Authenticity Gate
# ---------------------------------------------------------------------------


def test_task3_anti_stub_gate_rejects_stubs_and_accepts_authentic_bundles(tmp_path: Path) -> None:
    # 1. Synthetic stub binary must be rejected.
    stub_app = tmp_path / "StubApp.app"
    stub_app.mkdir()
    (stub_app / "Info.plist").write_bytes(
        plistlib.dumps(
            {
                "CFBundleExecutable": "StubApp",
                "CFBundleIdentifier": "org.example.stub",
                "CFBundlePackageType": "APPL",
            },
            fmt=plistlib.FMT_XML,
        )
    )
    (stub_app / "StubApp").write_bytes(
        _make_minimal_arm64_ios_macho(payload_marker=b"__apple_cross_stub__")
    )
    with pytest.raises(verify_artifacts.VerificationError, match="synthetic stub marker"):
        verify_artifacts.verify_authentic_ui_bundle(stub_app, ui_stack="uikit")

    # 2. Flutter gate requires Flutter.framework + (App.framework or kernel_blob.bin) + FlutterView tree.
    fl_app = tmp_path / "FlutterApp.app"
    (fl_app / "Frameworks" / "Flutter.framework").mkdir(parents=True)
    (fl_app / "Info.plist").write_bytes(
        plistlib.dumps(
            {
                "CFBundleExecutable": "Runner",
                "CFBundleIdentifier": "org.example.flutter",
                "CFBundlePackageType": "APPL",
            },
            fmt=plistlib.FMT_XML,
        )
    )
    (fl_app / "Runner").write_bytes(_make_minimal_arm64_ios_macho())

    with pytest.raises(verify_artifacts.VerificationError, match="App.framework"):
        verify_artifacts.verify_authentic_ui_bundle(fl_app, ui_stack="flutter")

    (fl_app / "Frameworks" / "App.framework").mkdir(parents=True)
    tree_bad = tmp_path / "tree_bad.json"
    tree_bad.write_text(json.dumps({"class": "UIWindow", "children": [{"class": "UILabel"}]}), encoding="utf-8")
    with pytest.raises(verify_artifacts.VerificationError, match="FlutterView"):
        verify_artifacts.verify_authentic_ui_bundle(fl_app, ui_stack="flutter", ui_tree_path=tree_bad)

    tree_good = tmp_path / "tree_good.json"
    tree_good.write_text(json.dumps({"class": "UIWindow", "children": [{"class": "FlutterView"}]}), encoding="utf-8")
    ok_fl = verify_artifacts.verify_authentic_ui_bundle(fl_app, ui_stack="flutter", ui_tree_path=tree_good)
    assert ok_fl["authentic_ui"] is True
    assert ok_fl["authentic_ui_tree"] is True

    # 3. RN / Expo gate requires React linkage + >= 6 MiB payload + RCT* view in UI tree.
    rn_app = tmp_path / "RnApp.app"
    rn_app.mkdir()
    (rn_app / "Info.plist").write_bytes(
        plistlib.dumps(
            {
                "CFBundleExecutable": "RnApp",
                "CFBundleIdentifier": "org.example.rn",
                "CFBundlePackageType": "APPL",
            },
            fmt=plistlib.FMT_XML,
        )
    )
    (rn_app / "RnApp").write_bytes(_make_minimal_arm64_ios_macho(payload_marker=b"RCTBridge"))
    with pytest.raises(verify_artifacts.VerificationError, match="minimum required"):
        verify_artifacts.verify_authentic_ui_bundle(rn_app, ui_stack="rn")

    rn_tree = {"class": "UIWindow", "subviews": [{"class": "RCTRootView"}]}
    assert verify_artifacts.verify_authentic_ui_tree(rn_tree, ui_stack="rn")["authentic_ui_tree"] is True

    # 4. KMP gate enforces >= 4 MiB default minimum.
    with pytest.raises(verify_artifacts.VerificationError, match="4194304"):
        verify_artifacts.verify_authentic_ui_bundle(rn_app, ui_stack="kmp")


# ---------------------------------------------------------------------------
# Task 4: Multi-identity .p12 SHA-1 selection, DMG timestamp, resumable/.zip notary, dual-channel
# ---------------------------------------------------------------------------


def test_task4_notarize_resumable_and_zip_skips_staple(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[list[str]] = []

    def _fake_find_tool(candidates, env_var=""):
        return "/usr/bin/rcodesign"

    def _fake_run_cmd(cmd, **kwargs):
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(package_macos, "_find_tool", _fake_find_tool)
    monkeypatch.setattr(package_macos, "run_cmd", _fake_run_cmd)

    p12 = tmp_path / "dev.p12"
    p12.write_bytes(b"fake-p12")
    zip_art = tmp_path / "Tool.zip"
    zip_art.write_bytes(b"PK\x05\x06" + b"\x00" * 18)

    cfg_zip = package_macos.SigningConfig(
        identity="Developer ID Application: Test",
        p12_file=str(p12),
        notarize=True,
        asc_key_id="KEY123",
        asc_issuer_id="00000000-0000-0000-0000-000000000000",
        asc_private_key="-----BEGIN PRIVATE KEY-----\nAAAA\n-----END PRIVATE KEY-----",
    )
    res_zip = package_macos.notarize_artifact(zip_art, cfg_zip, tmp_path)
    assert res_zip["stapled"] == "false"
    submit_cmd = calls[-1]
    assert "notary-submit" in submit_cmd
    assert "--wait" in submit_cmd
    assert "--staple" not in submit_cmd

    # Resumable submission ID uses notary-wait + staple for .dmg (no re-upload).
    calls.clear()
    dmg_art = tmp_path / "App.dmg"
    dmg_art.write_bytes(b"dmg")
    cfg_resume = package_macos.SigningConfig(
        identity="Developer ID Application: Test",
        p12_file=str(p12),
        notarize=True,
        notary_submission_id="sub-uuid-1234",
        asc_key_id="KEY123",
        asc_issuer_id="00000000-0000-0000-0000-000000000000",
        asc_private_key="-----BEGIN PRIVATE KEY-----\nAAAA\n-----END PRIVATE KEY-----",
    )
    res_resume = package_macos.notarize_artifact(dmg_art, cfg_resume, tmp_path)
    assert res_resume["status"] == "resumed"
    assert res_resume["stapled"] == "true"
    assert any("notary-wait" in c and "sub-uuid-1234" in c for c in calls)
    assert any("staple" in c and str(dmg_art) in c for c in calls)


def test_task4_sign_dmg_with_timestamp_and_cert_sha1_validation(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="40 hexadecimal"):
        package_macos._normalize_cert_sha1("not-a-sha1")

    calls: list[list[str]] = []
    monkeypatch.setattr(package_macos, "_find_tool", lambda cands, env_var="": "/usr/bin/rcodesign")
    monkeypatch.setattr(
        package_macos,
        "run_cmd",
        lambda cmd, **kw: (calls.append(list(cmd)), subprocess.CompletedProcess(cmd, 0, "", ""))[1],
    )
    p12 = tmp_path / "dev.p12"
    p12.write_bytes(b"fake")
    dmg = tmp_path / "App.dmg"
    dmg.write_bytes(b"dmg")
    cfg = package_macos.SigningConfig(identity="Developer ID", p12_file=str(p12))
    assert package_macos.sign_dmg_artifact(dmg, cfg, tmp_path) is True
    assert "--timestamp-url" in calls[-1]
    assert package_macos.DEFAULT_APPLE_TIMESTAMP_URL in calls[-1]


# ---------------------------------------------------------------------------
# Task 5: Two-Tier Zero-SDK Fast Paths + Fail-Closed Apple CDN Gate
# ---------------------------------------------------------------------------


def test_task5_license_gate_exemptions_and_fail_closed_cdn() -> None:
    # skip-sdk=True with no Apple archive URL passes without SLA acceptance.
    common.enforce_apple_sdk_license("false", "", skip_sdk=True, sdk_mode="full")
    # sdk-mode=minimal-stubs with no Apple archive URL passes without SLA acceptance.
    common.enforce_apple_sdk_license("false", "", skip_sdk=False, sdk_mode="minimal-stubs")
    # Default full Apple CLT download MUST fail closed when accept-apple-sdk-license=false.
    with pytest.raises(SystemExit) as exc_info:
        common.enforce_apple_sdk_license("false", "", skip_sdk=False, sdk_mode="full")
    assert exc_info.value.code == 1
    # Providing an archive URL with minimal-stubs MUST still require license acceptance.
    with pytest.raises(SystemExit) as exc_info2:
        common.enforce_apple_sdk_license(
            "false",
            "",
            skip_sdk=False,
            sdk_mode="minimal-stubs",
            sdk_archive_url="https://example.com/MacOSX.sdk.tar.gz",
        )
    assert exc_info2.value.code == 1


def test_task5_minimal_stubs_sdk_and_skip_sdk_fast_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # Clean-Room minimal-stubs synthesis produces valid MacOSX.sdk + iPhoneOS.sdk with zero network & pure LF.
    staged = fetch_apple_clt.stage_sdk(
        tmp_path / "work",
        sdk_mode="minimal-stubs",
        deployment_target="14.0",
        enable_ios=True,
        ios_deployment_target="16.0",
    )
    assert (staged.sdk_path / "SDKSettings.json").is_file()
    assert (staged.sdk_path / "usr" / "lib" / "libSystem.B.tbd").is_file()
    assert (staged.sdk_path / "usr" / "include" / "stdio.h").is_file()
    assert staged.iphoneos_sdk_path is not None and (staged.iphoneos_sdk_path / "SDKSettings.json").is_file()
    assert b"\r" not in (staged.sdk_path / "usr" / "lib" / "libSystem.B.tbd").read_bytes()

    # cli.run_setup with skip-sdk=true returns immediately without calling stage_sdk.
    monkeypatch.setenv("INPUT_SKIP_SDK", "true")
    monkeypatch.setenv("INPUT_ACCEPT_APPLE_SDK_LICENSE", "false")
    monkeypatch.delenv("INPUT_SDK_ARCHIVE_URL", raising=False)
    monkeypatch.delenv("INPUT_LOCAL_SDK_PATH", raising=False)
    out = cli.run_setup()
    assert out["skip-sdk"] == "true"
    assert out["sdk-path"] == ""

    # resolve_bundle_format accepts bundle-type='binary'.
    assert package_macos.resolve_bundle_format("binary") == ("binary", "", "BIN ")


# ---------------------------------------------------------------------------
# Task 6: HTTP Range Partial Fetch + >24,000-char Pure-LF @args.rsp Spilling
# ---------------------------------------------------------------------------


class _RangeTestHandler(http.server.BaseHTTPRequestHandler):
    payload: bytes = b""
    support_range: bool = True

    def log_message(self, fmt: str, *args: object) -> None:
        pass

    def do_GET(self) -> None:  # noqa: N802
        rng = self.headers.get("Range", "")
        if self.support_range and rng.startswith("bytes="):
            start_s, end_s = rng[len("bytes=") :].split("-", 1)
            start = int(start_s)
            end = int(end_s) if end_s else len(self.payload) - 1
            chunk = self.payload[start : end + 1]
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(self.payload)}")
            self.send_header("Content-Length", str(len(chunk)))
            self.end_headers()
            self.wfile.write(chunk)
        else:
            self.send_response(200)
            self.send_header("Content-Length", str(len(self.payload)))
            self.end_headers()
            self.wfile.write(self.payload)


def test_task6_fetch_clt_range_206_and_200_fallback_and_sha256(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("APPLE_CROSS_DISABLE_RUST_CORE", "1")
    data = bytes(range(256)) * 64
    slice_expected = data[100:600]
    slice_sha = hashlib.sha256(slice_expected).hexdigest()
    full_sha = hashlib.sha256(data).hexdigest()

    class _Srv(socketserver.TCPServer):
        allow_reuse_address = True

    _RangeTestHandler.payload = data
    _RangeTestHandler.support_range = True
    with _Srv(("127.0.0.1", 0), _RangeTestHandler) as httpd:
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        try:
            out_range = tmp_path / "slice.bin"
            res = fetch_apple_clt.fetch_clt_range(
                f"http://127.0.0.1:{port}/test.pkg",
                out_range,
                range_start=100,
                range_end=599,
                expected_sha256=slice_sha,
            )
            assert res["ok"] is True
            assert res["mode"] == "range"
            assert res["status"] == 206
            assert out_range.read_bytes() == slice_expected

            # SHA-256 mismatch must fail strictly.
            with pytest.raises(ValueError, match="SHA-256 mismatch"):
                fetch_apple_clt.fetch_clt_range(
                    f"http://127.0.0.1:{port}/test.pkg",
                    tmp_path / "bad.bin",
                    range_start=100,
                    range_end=599,
                    expected_sha256="0" * 64,
                )

            # Non-Range server (200 OK) triggers automatic full fallback.
            _RangeTestHandler.support_range = False
            out_full = tmp_path / "full.bin"
            res_fb = fetch_apple_clt.fetch_clt_range(
                f"http://127.0.0.1:{port}/test.pkg",
                out_full,
                range_start=100,
                range_end=599,
                expected_sha256=full_sha,
                fallback_full=True,
            )
            assert res_fb["mode"] == "full-fallback"
            assert out_full.read_bytes() == data
        finally:
            httpd.shutdown()


def test_task6_over_24k_pure_lf_rsp_spilling(tmp_path: Path) -> None:
    assert host_adapter.DEFAULT_RSP_THRESHOLD_CHARS == 24000
    long_args = ["clang", *[f"-I/path/with spaces/dir_{i:04d}/include" for i in range(700)]]
    assert sum(len(x) + 3 for x in long_args) > 24000
    spilled, rsp_path = host_adapter.maybe_spill_response_file(long_args, rsp_dir=tmp_path)
    try:
        assert rsp_path is not None and rsp_path.is_file()
        assert len(spilled) == 2 and spilled[1] == f"@{rsp_path}"
        raw = rsp_path.read_bytes()
        assert b"\r" not in raw
        assert b"\xef\xbb\xbf" not in raw[:3]
    finally:
        if rsp_path is not None:
            rsp_path.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Task 8: PR Annotations, info-plist-extra, XCFramework ;modulemap=, Doctor, Schema 40
# ---------------------------------------------------------------------------


def test_task8_github_annotations_plist_extra_and_xcframework_per_slice_modulemap(tmp_path: Path) -> None:
    ann = common.emit_github_annotation(
        "error",
        "Missing entitlement\nCheck config",
        file="App/Info.plist",
        line=12,
        title="Preflight",
        emit=False,
    )
    assert ann == "::error file=App/Info.plist,line=12,title=Preflight::Missing entitlement%0ACheck config"

    parsed_kv = common.parse_info_plist_extra("UIStatusBarHidden=true\nBuildNumber=7\nCustomKey=hello")
    assert parsed_kv == {"UIStatusBarHidden": True, "BuildNumber": 7, "CustomKey": "hello"}
    parsed_json = common.parse_info_plist_extra('{"NSCameraUsageDescription": "Camera access"}')
    assert parsed_json == {"NSCameraUsageDescription": "Camera access"}

    # XCFramework per-slice ;modulemap=<path>
    lib_mac = tmp_path / "libdemo_mac.a"
    lib_ios = tmp_path / "libdemo_ios.a"
    lib_mac.write_bytes(b"!<arch>\n")
    lib_ios.write_bytes(b"!<arch>\n")
    mm_mac = tmp_path / "mac.modulemap"
    mm_ios = tmp_path / "ios.modulemap"
    mm_mac.write_text('module DemoMac { header "mac.h" }\n', encoding="utf-8")
    mm_ios.write_text('module DemoIOS { header "ios.h" }\n', encoding="utf-8")

    spec = f"macos-arm64={lib_mac};modulemap={mm_mac},ios-arm64={lib_ios};modulemap={mm_ios}"
    res = xcframework_builder.build_xcframework("DemoKit", spec, tmp_path / "out")
    xcf = Path(res["xcframework_dir"])
    assert "DemoMac" in (xcf / "macos-arm64" / "Modules" / "module.modulemap").read_text(encoding="utf-8")
    assert "DemoIOS" in (xcf / "ios-arm64" / "Modules" / "module.modulemap").read_text(encoding="utf-8")


def test_task8_doctor_and_schema_40_and_rust_bridge_parity(tmp_path: Path) -> None:
    assert synthesize_ios_sdk._SYNTHESIS_SCHEMA_VERSION == 40
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "App.entitlements").write_text("<plist><dict><key>aps-environment</key><string>development</string></dict></plist>\n", encoding="utf-8")
    report = cli.run_doctor(project_dir=proj, github_annotations=False)
    assert report["ok"] is True
    assert "host_kind" in report


def test_task4_dual_channel_export_and_binary_mode(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # Build a minimal valid arm64 macOS Mach-O binary.
    cmds = bytearray()
    cmds.extend(struct.pack("<IIIIII", 0x32, 24, 1, 0x000D0000, 0x000E0000, 0))
    raw_sys = b"/usr/lib/libSystem.B.dylib\x00"
    cmd_len = ((24 + len(raw_sys) + 7) // 8) * 8
    cmds.extend(struct.pack("<IIIIII", 0x0C, cmd_len, 24, 2, 0x00010000, 0x00010000))
    cmds.extend(raw_sys + b"\x00" * (cmd_len - 24 - len(raw_sys)))
    hdr = struct.pack(
        "<IIIIIIII",
        verify_artifacts.MH_MAGIC_64,
        verify_artifacts.CPU_TYPE_ARM64,
        0,
        verify_artifacts.MH_EXECUTE,
        2,
        len(cmds),
        0,
        0,
    )
    bin_bytes = bytearray(0x4000)
    bin_bytes[0:32] = hdr
    bin_bytes[32 : 32 + len(cmds)] = cmds
    src_bin = tmp_path / "mytool"
    src_bin.write_bytes(bytes(bin_bytes))

    signed_targets: list[str] = []
    monkeypatch.setattr(package_macos, "_find_tool", lambda cands, env_var="": "/usr/bin/rcodesign")
    monkeypatch.setattr(
        package_macos,
        "run_cmd",
        lambda cmd, **kw: (signed_targets.append(cmd[-1]), subprocess.CompletedProcess(cmd, 0, "", ""))[1],
    )
    monkeypatch.setattr(package_macos, "sign_app_bundle", lambda app_p, cfg, wd: [app_p])
    monkeypatch.setattr(
        package_macos,
        "verify_app_bundle",
        lambda app_p, **kw: [
            verify_artifacts.MachOVerificationResult(
                path=app_p / "Contents" / "MacOS" / "DualApp",
                is_universal=False,
                slices=(
                    verify_artifacts.MachOSliceInfo(
                        cputype=verify_artifacts.CPU_TYPE_ARM64,
                        arch="arm64",
                        cpusubtype=0,
                        filetype=verify_artifacts.MH_EXECUTE,
                        ncmds=2,
                        build_platform=1,
                        minos=(13, 0, 0),
                        sdk=(14, 0, 0),
                        has_code_signature=True,
                        code_signature_offset=0,
                        code_signature_size=64,
                    ),
                ),
            )
        ],
    )
    monkeypatch.setattr(
        package_macos,
        "create_dmg",
        lambda app_p, out_dmg, **kw: (out_dmg.parent.mkdir(parents=True, exist_ok=True), out_dmg.write_bytes(b"DMG"), out_dmg)[2],
    )

    # 1. Dual-channel export produces BOTH .dmg (developer-id) and .pkg (app-store) in a single build.
    dual_out = package_macos.package_macos(
        app_name="DualApp",
        bundle_id="org.example.dual",
        arm64_binary=str(src_bin),
        strip_symbols=False,
        check_linkage=False,
        channels="app-store,developer-id",
        output_dir=tmp_path / "dual-dist",
    )
    assert dual_out["dmg-paths"]
    assert dual_out["pkg-paths"]
    ch_map = json.loads(dual_out["channels-output"])
    assert len(ch_map["developer-id"]) == 1
    assert len(ch_map["app-store"]) == 1
    assert Path(ch_map["app-store"][0]).is_file()

    # 2. bundle-type='binary' signs standalone CLI binary directly without .app or .dmg.
    signed_targets.clear()
    bin_out = package_macos.package_macos(
        app_name="MyCliTool",
        bundle_id="org.example.cli",
        bundle_type="binary",
        arm64_binary=str(src_bin),
        strip_symbols=False,
        check_linkage=False,
        output_dir=tmp_path / "cli-dist",
    )
    assert bin_out["binary-path"]
    assert Path(bin_out["binary-path"]).is_file()
    assert not bin_out["binary-path"].endswith(".app")
    assert bin_out["dmg-paths"] == ""
    assert any(t.endswith("MyCliTool") for t in signed_targets)


def test_task4_multi_identity_p12_inspect_and_select(tmp_path: Path) -> None:
    openssl_bin = common.which_linux_tool("openssl") or (shutil.which("openssl.exe") if os.name == "nt" else None)
    if not openssl_bin:
        pytest.skip("openssl CLI not available on this host")

    # Generate 2 distinct self-signed certs and combine into a single multi-identity .p12.
    def _gen_cert(prefix: str, cn: str) -> tuple[Path, Path, str]:
        key_p = tmp_path / f"{prefix}.key"
        crt_p = tmp_path / f"{prefix}.crt"
        subprocess.run(
            [
                openssl_bin,
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-keyout",
                str(key_p),
                "-out",
                str(crt_p),
                "-days",
                "1",
                "-subj",
                f"/CN={cn}/OU=TEAM123456",
            ],
            check=True,
            capture_output=True,
        )
        der = subprocess.check_output([openssl_bin, "x509", "-in", str(crt_p), "-outform", "DER"])
        return key_p, crt_p, hashlib.sha1(der).hexdigest().lower()

    k1, c1, sha1_a = _gen_cert("id1", "Developer ID Application: Alpha")
    _k2, c2, sha1_b = _gen_cert("id2", "Developer ID Application: Beta")
    p12_path = tmp_path / "multi.p12"
    subprocess.run(
        [
            openssl_bin,
            "pkcs12",
            "-export",
            "-in",
            str(c1),
            "-inkey",
            str(k1),
            "-certfile",
            str(c2),
            "-out",
            str(p12_path),
            "-passout",
            "pass:testpass123",
        ],
        check=True,
        capture_output=True,
    )

    identities = package_macos.inspect_p12_identities(p12_path, p12_password="testpass123", work_dir=tmp_path)
    found_shas = {str(i["sha1"]).lower() for i in identities}
    assert sha1_a in found_shas
    matched_a = next(i for i in identities if str(i["sha1"]).lower() == sha1_a)
    assert matched_a["has_private_key"] is True
    assert matched_a["team_id"] == "TEAM123456"

    sel_p12, matched = package_macos.select_p12_identity(
        p12_path,
        cert_sha1=sha1_a,
        p12_password="testpass123",
        work_dir=tmp_path / "sel",
    )
    assert matched is not None and str(matched["sha1"]).lower() == sha1_a
    assert sel_p12.is_file()

    with pytest.raises(ValueError, match="not found"):
        package_macos.select_p12_identity(
            p12_path,
            cert_sha1="f" * 40,
            p12_password="testpass123",
            work_dir=tmp_path / "sel2",
        )
    # Also verify non-identity CA cert sha1_b is NOT selected as a signing identity.
    if sha1_b not in found_shas:
        with pytest.raises(ValueError, match="not found"):
            package_macos.select_p12_identity(
                p12_path,
                cert_sha1=sha1_b,
                p12_password="testpass123",
                work_dir=tmp_path / "sel3",
            )


def test_rust_core_v200_live_subcommands_bridge(tmp_path: Path) -> None:
    core_bin = rust_core.get_rust_core_binary()
    if core_bin is None:
        assert rust_core.run_rust_entitlements_sanitize(input_path=tmp_path / "a", output_path=tmp_path / "b") is None
        assert rust_core.run_rust_certs_inspect(p12_path=tmp_path / "a.p12") is None
        assert rust_core.run_rust_fetch_clt_range(url="http://127.0.0.1/x", output_path=tmp_path / "x") is None
        assert rust_core.run_rust_doctor(project_dir=tmp_path) is None
        return

    # 1. entitlements-sanitize via live Rust core
    raw_ent = tmp_path / "in.entitlements"
    raw_ent.write_bytes(
        plistlib.dumps(
            {
                "aps-environment": "development",
                "com.apple.security.application-groups": ["group.org.example.demo"],
                "keychain-access-groups": ["$(AppIdentifierPrefix)$(CFBundleIdentifier)"],
            },
            fmt=plistlib.FMT_XML,
        )
    )
    out_ent = tmp_path / "out.entitlements"
    san_res = rust_core.run_rust_entitlements_sanitize(
        input_path=raw_ent,
        output_path=out_ent,
        mode="adhoc",
        bundle_id="org.example.demo",
    )
    assert isinstance(san_res, dict) and san_res.get("ok") is True
    assert out_ent.is_file()
    out_plist = plistlib.loads(out_ent.read_bytes())
    assert "aps-environment" not in out_plist
    assert out_plist["com.apple.security.application-groups"] == ["group.org.example.demo"]

    # 2. fetch-clt-range via live Rust core against loopback HTTP 206 server
    payload = b"APPLE-CROSS-RANGE-TEST-PAYLOAD-" * 128
    expected_slice = payload[32:288]
    expected_sha = hashlib.sha256(expected_slice).hexdigest()

    class _Srv(socketserver.TCPServer):
        allow_reuse_address = True

    _RangeTestHandler.payload = payload
    _RangeTestHandler.support_range = True
    with _Srv(("127.0.0.1", 0), _RangeTestHandler) as httpd:
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        try:
            range_out = tmp_path / "rust-range.bin"
            r_res = rust_core.run_rust_fetch_clt_range(
                url=f"http://127.0.0.1:{port}/clt.pkg",
                output_path=range_out,
                sha256=expected_sha,
                range_start=32,
                range_end=287,
                fallback_full=True,
            )
            assert isinstance(r_res, dict) and r_res.get("ok") is True
            assert range_out.read_bytes() == expected_slice
        finally:
            httpd.shutdown()

    # 3. doctor via live Rust core
    doc_res = rust_core.run_rust_doctor(project_dir=tmp_path, github_annotations=True, json_output=True)
    assert isinstance(doc_res, dict) and doc_res.get("ok") is True


# ---------------------------------------------------------------------------
# Task 10 M15: Virtual Versioned Framework Symlinks (DMG + ZIP) & Electron 4-Helper Signing
# ---------------------------------------------------------------------------


def _make_minimal_arm64_macos_macho() -> bytes:
    cmds = bytearray()
    cmds.extend(struct.pack("<IIIIII", 0x32, 24, 1, 0x000D0000, 0x000E0000, 0))
    raw_sys = b"/usr/lib/libSystem.B.dylib\x00"
    cmd_len = ((24 + len(raw_sys) + 7) // 8) * 8
    cmds.extend(struct.pack("<IIIIII", 0x0C, cmd_len, 24, 2, 0x00010000, 0x00010000))
    cmds.extend(raw_sys + b"\x00" * (cmd_len - 24 - len(raw_sys)))
    hdr = struct.pack(
        "<IIIIIIII",
        verify_artifacts.MH_MAGIC_64,
        verify_artifacts.CPU_TYPE_ARM64,
        0,
        verify_artifacts.MH_EXECUTE,
        2,
        len(cmds),
        0,
        0,
    )
    buf = bytearray(0x4000)
    buf[0:32] = hdr
    buf[32 : 32 + len(cmds)] = cmds
    return bytes(buf)


def _build_flattened_electron_app_fixture(root: Path) -> Path:
    """Create a realistic flattened Windows-NTFS Electron .app bundle with ZERO on-disk symlinks."""
    macho = _make_minimal_arm64_macos_macho()
    app = root / "ElectronDemo.app"
    (app / "Contents" / "MacOS").mkdir(parents=True)
    (app / "Contents" / "Resources").mkdir(parents=True)
    (app / "Contents" / "Info.plist").write_bytes(
        package_macos.build_info_plist(
            app_name="ElectronDemo",
            bundle_id="org.example.electrondemo",
            version="1.0.0",
        )
    )
    (app / "Contents" / "MacOS" / "ElectronDemo").write_bytes(macho)

    fw = app / "Contents" / "Frameworks" / "Electron Framework.framework"
    ver_a = fw / "Versions" / "A"
    (ver_a / "Resources").mkdir(parents=True)
    (ver_a / "Libraries").mkdir(parents=True)
    (ver_a / "Helpers").mkdir(parents=True)
    (ver_a / "Electron Framework").write_bytes(macho)
    (ver_a / "Resources" / "Info.plist").write_bytes(
        package_macos.build_info_plist(
            app_name="Electron Framework",
            bundle_id="com.github.Electron.framework",
            version="35.0.0",
            package_type="FMWK",
        )
    )
    (ver_a / "Libraries" / "libffmpeg.dylib").write_bytes(macho)
    (ver_a / "Helpers" / "chrome_crashpad_handler").write_bytes(macho)

    # Flattened NTFS shallow copies (zero symlinks / ReparsePoint == 0 on disk!)
    (fw / "Electron Framework").write_bytes(macho)
    (fw / "Resources").mkdir(parents=True)
    (fw / "Resources" / "Info.plist").write_bytes((ver_a / "Resources" / "Info.plist").read_bytes())
    (fw / "Libraries").mkdir(parents=True)
    (fw / "Libraries" / "libffmpeg.dylib").write_bytes(macho)
    (fw / "Helpers").mkdir(parents=True)
    (fw / "Helpers" / "chrome_crashpad_handler").write_bytes(macho)
    (fw / "Versions" / "Current").mkdir(parents=True)
    (fw / "Versions" / "Current" / "Electron Framework").write_bytes(macho)

    # All 4 Electron Helper apps
    for helper_name in (
        "ElectronDemo Helper",
        "ElectronDemo Helper (GPU)",
        "ElectronDemo Helper (Renderer)",
        "ElectronDemo Helper (Plugin)",
    ):
        h_app = app / "Contents" / "Frameworks" / f"{helper_name}.app"
        (h_app / "Contents" / "MacOS").mkdir(parents=True)
        (h_app / "Contents" / "Info.plist").write_bytes(
            package_macos.build_info_plist(
                app_name=helper_name,
                bundle_id=f"org.example.electrondemo.{re.sub(r'[^a-z0-9]+', '', helper_name.lower())}",
                version="1.0.0",
            )
        )
        (h_app / "Contents" / "MacOS" / helper_name).write_bytes(macho)

    return app


def test_m15_virtual_framework_symlinks_in_dmg_and_zip_zero_reparse_points(tmp_path: Path) -> None:
    app = _build_flattened_electron_app_fixture(tmp_path)

    # 1. Virtual symlink plan identifies all 5 canonical symlinks & flattened duplicates.
    vlinks, suppressed = udif_dmg_writer.plan_versioned_framework_virtual_symlinks(app)
    vmap = {v.rel_path: v.target for v in vlinks}
    fw_rel = "Contents/Frameworks/Electron Framework.framework"
    assert vmap[f"{fw_rel}/Versions/Current"] == "A"
    assert vmap[f"{fw_rel}/Electron Framework"] == "Versions/Current/Electron Framework"
    assert vmap[f"{fw_rel}/Resources"] == "Versions/Current/Resources"
    assert vmap[f"{fw_rel}/Helpers"] == "Versions/Current/Helpers"
    assert vmap[f"{fw_rel}/Libraries"] == "Versions/Current/Libraries"
    assert f"{fw_rel}/Versions/Current" in suppressed
    assert f"{fw_rel}/Resources" in suppressed
    assert f"{fw_rel}/Libraries" in suppressed
    assert f"{fw_rel}/Helpers" in suppressed
    assert f"{fw_rel}/Electron Framework" in suppressed

    # 2. UDZO .dmg carries Rock Ridge SL + PX 0o120777 symlinks & 0o755 Mach-O bits (verified mount-free).
    out_dmg = tmp_path / "ElectronDemo.dmg"
    udif_dmg_writer.create_udzo_dmg(app, out_dmg, volume_name="ElectronDemo", deterministic=True)
    rep = udif_dmg_writer.verify_udzo_payload(
        out_dmg,
        expect_applications_symlink=True,
        expected_app_name="ElectronDemo.app",
        require_executable_macho=True,
    )
    for rel_sub, expected_tgt in (
        ("Versions/Current", "A"),
        ("Electron Framework", "Versions/Current/Electron Framework"),
        ("Resources", "Versions/Current/Resources"),
        ("Helpers", "Versions/Current/Helpers"),
        ("Libraries", "Versions/Current/Libraries"),
    ):
        entry = rep.entries.get(f"/ElectronDemo.app/{fw_rel}/{rel_sub}")
        assert entry is not None, f"Missing DMG virtual symlink: {rel_sub}"
        assert entry.is_symlink is True
        assert entry.mode == 0o120777
        assert entry.symlink_target == expected_tgt
    # Flattened duplicate children must not exist in DMG.
    assert f"/ElectronDemo.app/{fw_rel}/Libraries/libffmpeg.dylib" not in rep.entries
    assert f"/ElectronDemo.app/{fw_rel}/Versions/A/Libraries/libffmpeg.dylib" in rep.entries

    # 3. ZIP carries POSIX 0o120777 virtual symlinks + 0o100755 Mach-O bits.
    out_zip = tmp_path / "ElectronDemo.zip"
    zres = udif_dmg_writer.pack_macos_zip_with_virtual_symlinks(
        app,
        out_zip,
        restore_framework_symlinks=True,
        deterministic=True,
    )
    assert zres["ok"] is True
    assert out_zip.is_file()
    with zipfile.ZipFile(out_zip, "r") as zf:
        assert zf.testzip() is None
        infos = {zi.filename: zi for zi in zf.infolist()}
        for rel_sub, expected_tgt in (
            ("Versions/Current", "A"),
            ("Electron Framework", "Versions/Current/Electron Framework"),
            ("Resources", "Versions/Current/Resources"),
            ("Helpers", "Versions/Current/Helpers"),
            ("Libraries", "Versions/Current/Libraries"),
        ):
            arc = f"ElectronDemo.app/{fw_rel}/{rel_sub}"
            assert arc in infos, f"Missing ZIP virtual symlink: {arc}"
            zi = infos[arc]
            assert zi.create_system == 3
            assert (zi.external_attr >> 16) == 0o120777
            assert zf.read(arc).decode("utf-8") == expected_tgt

        for exec_arc in (
            "ElectronDemo.app/Contents/MacOS/ElectronDemo",
            f"ElectronDemo.app/{fw_rel}/Versions/A/Electron Framework",
            f"ElectronDemo.app/{fw_rel}/Versions/A/Libraries/libffmpeg.dylib",
            f"ElectronDemo.app/{fw_rel}/Versions/A/Helpers/chrome_crashpad_handler",
            "ElectronDemo.app/Contents/Frameworks/ElectronDemo Helper (GPU).app/Contents/MacOS/ElectronDemo Helper (GPU)",
        ):
            assert exec_arc in infos, f"Missing ZIP Mach-O executable: {exec_arc}"
            assert (infos[exec_arc].external_attr >> 16) == 0o100755

        # Flattened shallow copies must be suppressed from the ZIP.
        assert f"ElectronDemo.app/{fw_rel}/Libraries/libffmpeg.dylib" not in infos
        assert f"ElectronDemo.app/{fw_rel}/Versions/Current/Electron Framework" not in infos

    # 4. Zero on-disk symlinks anywhere under tmp_path (Windows NTFS ReparsePoint == 0 invariant).
    for item in tmp_path.rglob("*"):
        assert not item.is_symlink(), f"Unexpected on-disk symlink created: {item}"


def test_m15_electron_four_helpers_bottom_up_v8_jit_signing_order(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    app = _build_flattened_electron_app_fixture(tmp_path)
    assert package_macos.is_electron_app_bundle(app) is True
    helpers = package_macos.discover_electron_helpers(app)
    assert len(helpers) == 4

    targets = [t.resolve() for t in package_macos.collect_sign_targets(app)]
    fw = (app / "Contents" / "Frameworks" / "Electron Framework.framework").resolve()
    fw_ver_a = fw / "Versions" / "A"
    libffmpeg = (fw_ver_a / "Libraries" / "libffmpeg.dylib").resolve()
    crashpad = (fw_ver_a / "Helpers" / "chrome_crashpad_handler").resolve()
    fw_bin = (fw_ver_a / "Electron Framework").resolve()

    # Flattened shallow duplicates must NOT appear in sign targets.
    assert (fw / "Libraries" / "libffmpeg.dylib").resolve() not in targets
    assert (fw / "Helpers" / "chrome_crashpad_handler").resolve() not in targets
    assert (fw / "Electron Framework").resolve() not in targets

    # Strict bottom-up order: dylib & crashpad < framework binary < framework < 4 Helpers < outer .app
    assert targets.index(libffmpeg) < targets.index(fw_bin) < targets.index(fw)
    assert targets.index(crashpad) < targets.index(fw_bin) < targets.index(fw)
    for h in helpers:
        assert targets.index(fw) < targets.index(h.resolve()) < targets.index(app.resolve())
    assert targets[-1] == app.resolve()

    # sign_app_bundle auto-applies Electron V8 JIT entitlements to Helpers, crashpad, and outer .app.
    recorded: list[tuple[Path, dict[str, Any] | None]] = []

    def _fake_run_cmd(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        ent_dict: dict[str, Any] | None = None
        if "--entitlements-xml-file" in cmd:
            raw_ep = cmd[cmd.index("--entitlements-xml-file") + 1]
            if os.name == "nt":
                assert raw_ep.startswith("main:"), f"Windows path must carry main: scope prefix: {raw_ep}"
            ep = Path(raw_ep[len("main:"):] if raw_ep.startswith("main:") else raw_ep)
            ent_dict = plistlib.loads(ep.read_bytes())
        recorded.append((Path(cmd[-1]).resolve(), ent_dict))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(package_macos, "_find_tool", lambda cands, env_var="": "/usr/bin/rcodesign")
    monkeypatch.setattr(package_macos, "run_cmd", _fake_run_cmd)

    package_macos.sign_app_bundle(app, package_macos.SigningConfig(identity="adhoc"), tmp_path / "work")
    by_target = {p: ent for p, ent in recorded}

    for expected_ent_target in [crashpad, *(h.resolve() for h in helpers), app.resolve()]:
        ent = by_target[expected_ent_target]
        assert ent is not None, f"Missing Electron V8 JIT entitlements on {expected_ent_target}"
        assert ent["com.apple.security.cs.allow-jit"] is True
        assert ent["com.apple.security.cs.allow-unsigned-executable-memory"] is True
        assert ent["com.apple.security.cs.disable-library-validation"] is True

    # Dylibs & framework wrappers must not receive executable entitlements.
    assert by_target[libffmpeg] is None
    assert by_target[fw] is None


def test_task10_cli_lazy_dispatch_modes(monkeypatch: pytest.MonkeyPatch) -> None:
    called: list[str] = []

    class _DummyMod:
        def __init__(self, name: str) -> None:
            self._name = name

        def run(self) -> None:
            called.append(self._name)

    orig_import = cli.importlib.import_module

    def _fake_import(name: str, package: str | None = None):
        if name in ("src.unity_apple_builder", "src.godot_apple_builder", "src.tauri_ios_builder"):
            return _DummyMod(name)
        return orig_import(name, package)

    monkeypatch.setattr(cli.importlib, "import_module", _fake_import)
    assert cli.main(["build-unity-apple"]) == 0
    assert cli.main(["build-godot-apple"]) == 0
    assert cli.main(["build-tauri-ios"]) == 0
    assert called == [
        "src.unity_apple_builder",
        "src.godot_apple_builder",
        "src.tauri_ios_builder",
    ]


# ---------------------------------------------------------------------------
# Compliance & Marketplace Lock (SHA-256-Hash-Only Verification)
# ---------------------------------------------------------------------------

# Precomputed SHA-256 digests of forbidden single-token and bigram watermarks (never stored in plaintext).
_FORBIDDEN_TOKEN_SHA256: frozenset[str] = frozenset(
    {
        "ac0a3dfd6dddb20962cecff6ee5fe65e19d3923be20e52c5ab52ff877f7e4c32",
        "c857d09db23e6822e3600bc06ad8d58f92ed62bc8efd81c753f77048662cb97d",
        "c70eca6b0f88f44d81a41311647e50fda1ac454ec04ffd442b0eb4743a993131",
        "7d3194f79e645c42e4396dda38be04766810ec6a00d00aced3ffc2a0a1f1a9ef",
        "60965168ce762e949600281ba6d01fee136e5b6e8257b1f216f9025ed324474c",
        "5d72436256ada53828b51895a94bb8489e9f1ac4fe937a8024ef1594e7045ff6",
        "90642c3dd333bc0e602c9fa887ab0f0482886d0ed52ce8762a27a5f901528fcc",
        "3ea125d0bff386e6754b3782b300016fc79a9cf8f8669c0a5c3db64467ddb681",
        "7813670ff886c2f9397c151cf25b097663b3b1edda5c403ebf162982972b2c8e",
    }
)
_FORBIDDEN_BIGRAM_SHA256: frozenset[str] = frozenset(
    {
        "8316b399af66208937f9fe28d70a160fa0d26060ab53df53cb5ab55c10eb4cfe",
    }
)
_BANNED_BINARY_EXTS: tuple[str, ...] = (
    ".pkg",
    ".tbd",
    ".dylib",
    ".xip",
    ".ipsw",
    ".tar.zst",
    ".dmg",
    ".ipa",
    ".p12",
    ".p8",
    ".mobileprovision",
    ".jar",
    ".class",
)


def test_f30_format_rcodesign_entitlements_arg_windows_and_posix() -> None:
    # Windows drive-letter paths must be prefixed with main: so rcodesign does not parse "D:" as scope.
    assert common.format_rcodesign_entitlements_arg(r"D:\work\app.entitlements") == (
        r"main:D:\work\app.entitlements"
    )
    assert common.format_rcodesign_entitlements_arg("C:/tmp/electron-v8-jit.entitlements") == (
        "main:C:/tmp/electron-v8-jit.entitlements"
    )
    # Already-scoped arguments remain strictly idempotent.
    assert common.format_rcodesign_entitlements_arg(r"main:D:\work\app.entitlements") == (
        r"main:D:\work\app.entitlements"
    )
    assert common.format_rcodesign_entitlements_arg(r"@0:C:\tmp\ent.plist") == r"@0:C:\tmp\ent.plist"
    # POSIX paths and empty strings remain completely untouched.
    assert common.format_rcodesign_entitlements_arg("/tmp/signing-secrets/app.entitlements") == (
        "/tmp/signing-secrets/app.entitlements"
    )
    assert common.format_rcodesign_entitlements_arg("sign/app.entitlements") == "sign/app.entitlements"
    assert common.format_rcodesign_entitlements_arg("") == ""


def test_compliance_marketplace_lock_and_hash_only_hygiene() -> None:
    root_action = yaml.safe_load((REPO_ROOT / "action.yml").read_text(encoding="utf-8"))
    assert root_action["name"] == "Apple Cross-Compile & DMG/IPA Packager (Linux)"
    assert 1 <= len(root_action["description"]) <= 125
    assert root_action["inputs"]["accept-apple-sdk-license"]["default"] == "false"
    assert root_action["runs"]["using"] == "node24"

    # Audit all tracked repo files using SHA-256 digests only (zero plaintext banned strings).
    tracked = subprocess.check_output(
        ["git", "-C", str(REPO_ROOT), "ls-files"],
        text=True,
    ).splitlines()
    for rel in tracked:
        low = rel.lower()
        assert not any(low.endswith(ext) for ext in _BANNED_BINARY_EXTS), f"Banned binary tracked: {rel}"
        p = REPO_ROOT / rel
        if not p.is_file():
            continue
        raw = p.read_bytes()
        if rel.endswith((".py", ".yml", ".yaml", ".mjs", ".rs", ".toml")) or rel.startswith("bin/"):
            assert b"\r" not in raw, f"CRLF detected in {rel}"
        if rel == ".github/workflows/ci.yml":
            # ci.yml itself holds split-string regex patterns for the CI audit step.
            continue
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            continue
        words = [w.lower() for w in re.findall(r"[A-Za-z][A-Za-z0-9_-]{2,}", text)]
        for w in words:
            assert hashlib.sha256(w.encode("utf-8")).hexdigest() not in _FORBIDDEN_TOKEN_SHA256, (
                f"Forbidden token digest matched in {rel}"
            )
        if rel != "LICENSE" and not rel.endswith("Cargo.lock"):
            for i in range(len(words) - 1):
                bg = f"{words[i]} {words[i + 1]}"
                assert hashlib.sha256(bg.encode("utf-8")).hexdigest() not in _FORBIDDEN_BIGRAM_SHA256, (
                    f"Forbidden bigram digest matched in {rel}"
                )
