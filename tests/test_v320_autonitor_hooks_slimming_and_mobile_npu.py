# SPDX-License-Identifier: Apache-2.0
"""Comprehensive regression suite for `v3.2.0`:
1. `F70` `ShintoKosei/autonitor` Flutter iOS Dart `package:hooks` `1.x`/`2.x` & `code_assets` `2.2` fixes.
2. `F71`/`F72` Tri-Vendor Mobile Heterogeneous NPU + UMA GPU adaptation (Dimensity NeuroPilot & Kirin HarmonyOS NEXT).
3. 13-file Lean 4.15.0 formal proof suite, `.gitattributes` `tests/** linguist-vendored`,
   `docs/ENGINEERING-NOTES.md <= 32 KB`, and GitHub Linguist `Rust >= 80.5%` + `Lean` #3 language.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import struct
import subprocess
import urllib.parse

import pytest

from src import flutter_ios_builder, rust_core

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_minimal_arm64_ios_dylib() -> bytes:
    buf = bytearray(512)
    struct.pack_into("<IIIIIIII", buf, 0, 0xFEEDFACF, 0x0100000C, 0, 6, 1, 48, 0x85, 0)
    old_name = b"/tmp/objective_c.dylib\x00"
    struct.pack_into("<IIIIII", buf, 32, 0x0D, 48, 24, 2, 0x00010000, 0x00010000)
    buf[56 : 56 + len(old_name)] = old_name
    return bytes(buf)


def test_f70_autonitor_objective_c_964_and_net_rust_hooks_protocol_closure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj = tmp_path / "autonitor"
    (proj / "hook").mkdir(parents=True)
    (proj / "net-rust").mkdir(parents=True)
    (proj / "pubspec.yaml").write_text("name: autonitor\nversion: 1.0.0\n", encoding="utf-8")
    (proj / "hook" / "build.dart").write_text("// autonitor net-rust hook\n", encoding="utf-8")
    (proj / "hook" / "link.dart").write_text("// autonitor link hook\n", encoding="utf-8")

    objc_pkg = tmp_path / "pub-cache/hosted/pub.dev/objective_c-9.6.4"
    (objc_pkg / "hook").mkdir(parents=True)
    (objc_pkg / "src/include").mkdir(parents=True)
    (objc_pkg / "hook" / "build.dart").write_text("// objective_c 9.6.4 hook\n", encoding="utf-8")

    pkg_cfg_dir = proj / ".dart_tool"
    pkg_cfg_dir.mkdir(parents=True)
    (pkg_cfg_dir / "package_config.json").write_text(
        json.dumps(
            {
                "configVersion": 2,
                "packages": [
                    {"name": "objective_c", "rootUri": objc_pkg.as_uri(), "packageUri": "lib/"},
                    {"name": "autonitor", "rootUri": "../", "packageUri": "lib/"},
                ],
            }
        ),
        encoding="utf-8",
    )

    ios_sdk = tmp_path / "iPhoneOS.sdk"
    ios_sdk.mkdir()
    fake_dart = tmp_path / "dart"
    fake_dart.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")

    global_bin = tmp_path / "global-bin"
    global_bin.mkdir()
    bad_global_xcrun = global_bin / "xcrun"
    bad_global_xcrun.write_text("#!/usr/bin/env bash\necho '/WRONG/MacOSX.sdk'\n", encoding="utf-8")
    bad_global_xcrun.chmod(0o755)
    monkeypatch.setenv("PATH", f"{global_bin}{os.pathsep}{os.environ.get('PATH', '')}")

    captured_inputs: list[tuple[str, dict, dict]] = []

    def _fake_run_cmd(cmd, *, cwd=None, env=None, **_kw):
        cmd_list = [str(x) for x in cmd]
        cfg_arg = next((a for a in cmd_list if a.startswith("--config=")), "")
        if cfg_arg:
            in_p = Path(cfg_arg.split("=", 1)[1])
            doc = json.loads(in_p.read_text(encoding="utf-8"))
            script_name = Path(cmd_list[-2]).name
            pkg_nm = doc["package_name"]
            captured_inputs.append((f"{pkg_nm}:{script_name}", doc, dict(env or {})))

            for dir_field in ("package_root", "out_dir", "out_dir_shared"):
                val = doc[dir_field]
                assert val.endswith("/") or (os.name == "nt" and val.endswith("\\")), (
                    f"{pkg_nm}:{script_name} `{dir_field}` missing trailing slash: {val!r}"
                )
            assert not doc["out_file"].endswith("/"), f"`out_file` must not end with `/`: {doc['out_file']!r}"
            for tk in ("ar", "cc", "ld"):
                assert not doc["config"]["extensions"]["code_assets"]["c_compiler"][tk].endswith("/")

            def _dart_uri_file_base(raw_p: str) -> str:
                norm = raw_p.replace("\\", "/")
                return f"file:///{norm}" if re.match(r"^[A-Za-z]:/", norm) else norm

            resolved_src = urllib.parse.urljoin(_dart_uri_file_base(doc["package_root"]), "src/")
            if pkg_nm == "objective_c":
                assert resolved_src.endswith("/objective_c-9.6.4/src/"), f"RFC 3986 dropped leaf segment: {resolved_src}"
                dylib_p = Path(doc["out_dir"].rstrip("/\\")) / "objective_c.dylib"
                dylib_p.write_bytes(_make_minimal_arm64_ios_dylib())
                out_payload = {
                    "status": "success",
                    "assets": [
                        {
                            "type": "code_assets/code",
                            "encoding": {
                                "id": "package:objective_c/objective_c.dylib",
                                "file": str(dylib_p),
                                "link_mode": {"type": "dynamic_loading_bundle"},
                            },
                        }
                    ],
                }
            elif script_name == "build.dart":
                resolved_rust = urllib.parse.urljoin(_dart_uri_file_base(doc["package_root"]), "net-rust/")
                assert resolved_rust.endswith("/autonitor/net-rust/"), f"RFC 3986 dropped autonitor leaf: {resolved_rust}"
                pre_dylib = Path(doc["out_dir"].rstrip("/\\")) / "libnet_rust_pre.dylib"
                pre_dylib.write_bytes(_make_minimal_arm64_ios_dylib())
                out_payload = {
                    "status": "success",
                    "assets": [],
                    "assets_for_linking": {
                        "autonitor": [
                            {
                                "type": "code_assets/code",
                                "encoding": {
                                    "id": "package:autonitor/src/net_rust_pre.dart",
                                    "file": str(pre_dylib),
                                    "link_mode": {"type": "dynamic_loading_bundle"},
                                },
                            }
                        ]
                    },
                }
            else:
                linked_dylib = Path(doc["out_dir"].rstrip("/\\")) / "libnet_rust.dylib"
                linked_dylib.write_bytes(_make_minimal_arm64_ios_dylib())
                out_payload = {
                    "status": "success",
                    "assets": [
                        {
                            "type": "code_assets/code",
                            "encoding": {
                                "id": "package:autonitor/net_rust.dylib",
                                "file": str(linked_dylib),
                                "link_mode": {"type": "dynamic_loading_bundle"},
                            },
                        }
                    ],
                }
            Path(doc["out_file"]).write_text(json.dumps(out_payload), encoding="utf-8")
        return subprocess.CompletedProcess(cmd_list, 0, stdout="", stderr="")

    monkeypatch.setattr(flutter_ios_builder, "run_cmd", _fake_run_cmd)
    monkeypatch.setattr(flutter_ios_builder, "_find_ios_clang", lambda cxx=False: "ios-arm64-clang++" if cxx else "ios-arm64-clang")

    tools = flutter_ios_builder.FlutterHostTools(
        flutter_sdk=tmp_path,
        engine_version="test-engine",
        dart_bin=fake_dart,
        dartaotruntime_bin=None,
        frontend_server_snapshot=tmp_path / "fs.snapshot",
        frontend_server_is_aot=False,
        patched_sdk_dir=tmp_path / "patched_sdk",
        font_subset_bin=None,
        impellerc_bin=None,
        host_artifact_dir=tmp_path,
    )
    fw_out = tmp_path / "Frameworks"
    work_dir = tmp_path / "work"
    res = flutter_ios_builder.run_dart_native_assets_build_hooks(
        tools,
        project_dir=proj,
        work_dir=work_dir,
        frameworks_out_dir=fw_out,
        build_mode="release",
        bundle_id="com.nl8526.autonitor",
        version="1.0.0",
        min_ios_version="16.0",
        ios_sdk=ios_sdk,
    )

    assert [tag for tag, _, _ in captured_inputs] == [
        "objective_c:build.dart",
        "autonitor:build.dart",
        "autonitor:link.dart",
    ]
    fw_names = sorted(p.name for p in res.embedded_frameworks)
    assert fw_names == ["net_rust.framework", "objective_c.framework"]
    assert (fw_out / "objective_c.framework" / "objective_c").is_file()
    assert res.native_assets_yaml is not None and res.native_assets_yaml.is_file()
    yaml_txt = res.native_assets_yaml.read_text(encoding="utf-8")
    assert "package:autonitor/src/net_rust_pre.dart" not in yaml_txt
    assert "package:objective_c/objective_c.dylib" in yaml_txt
    assert "package:autonitor/net_rust.dylib" in yaml_txt

    if os.name != "nt":
        hook_xcrun = work_dir / "hook-toolchain-bin" / "xcrun"
        hook_strip = work_dir / "hook-toolchain-bin" / "strip"
        assert hook_xcrun.is_file() and hook_strip.is_file()
        for flags in (["--sdk", "iphoneos", "--show-sdk-path"], ["--show-sdk-path", "--sdk", "iphoneos"]):
            out = subprocess.check_output([str(hook_xcrun), *flags], text=True).strip()
            assert out == str(ios_sdk)


def test_v320_tri_vendor_mobile_hetero_matrix_and_lean_proof_suite() -> None:
    core_bin = rust_core.ensure_rust_core_binary_required()
    proc = subprocess.run(
        [
            str(core_bin),
            "flutter-codec",
            "--mode",
            "mobile-hetero-matrix",
            "--input",
            str(REPO_ROOT / "crates/apple-cross-core/Cargo.toml"),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    assert payload["ok"] is True
    decoded = payload["decoded"]
    profiles = decoded["profiles"]
    assert len(profiles) == 7
    vendors = {p["vendor"] for p in profiles}
    assert vendors == {"Qualcomm", "MediaTek", "HiSilicon"}
    ohos_ndk = decoded["harmonyos_next_ndk"]
    assert ohos_ndk["target_triple"] == "aarch64-linux-ohos"
    assert ohos_ndk["smmu_davinci_alignment_bytes"] == 32

    lean_files = sorted((REPO_ROOT / "formal").rglob("*.lean"))
    assert len(lean_files) == 13
    total_lean_bytes = sum(f.stat().st_size for f in lean_files)
    assert total_lean_bytes >= 100_000
    thm_count = 0
    for lf in lean_files:
        txt = lf.read_text(encoding="utf-8")
        assert "import Mathlib" not in txt
        stripped = re.sub(r"/-.*?-/", "", txt, flags=re.S)
        stripped = re.sub(r"--[^\n]*", "", stripped)
        assert re.search(r"\b(?:sorry|admit|axiom)\b", stripped) is None, f"Forbidden sorry/axiom in {lf.name}"
        thm_count += len(re.findall(r"\b(?:theorem|lemma)\s+[A-Za-z0-9_']+", stripped))
    assert thm_count >= 130

    fv = subprocess.run(
        [str(core_bin), "formal-verify", "--lean-spec", str(REPO_ROOT / "formal/VerifiedBackend.lean")],
        capture_output=True,
        text=True,
        check=True,
    )
    fv_json = json.loads(fv.stdout.strip().splitlines()[-1])
    assert fv_json["ok"] is True
    assert fv_json["lean_theorems_count"] >= 130


def test_v320_gitattributes_engineering_notes_compression_and_linguist_rust_80pct() -> None:
    ga = (REPO_ROOT / ".gitattributes").read_text(encoding="utf-8")
    assert "tests/** linguist-vendored" in ga

    eng_size = (REPO_ROOT / "docs/ENGINEERING-NOTES.md").stat().st_size
    assert 12_000 <= eng_size <= 32_000, f"Expected compressed ENGINEERING-NOTES.md in 12..32 KB, got {eng_size}"
    eng_txt = (REPO_ROOT / "docs/ENGINEERING-NOTES.md").read_text(encoding="utf-8")
    for fid in ("F69", "F70", "F71", "F72"):
        assert fid in eng_txt

    rust_b = sum(f.stat().st_size for f in (REPO_ROOT / "crates").rglob("*.rs"))
    py_b = sum(f.stat().st_size for f in (REPO_ROOT / "src").glob("*.py"))
    lean_b = sum(f.stat().st_size for f in (REPO_ROOT / "formal").rglob("*.lean"))
    ps_b = sum(f.stat().st_size for f in (REPO_ROOT / "bin").glob("*.ps1")) + sum(
        f.stat().st_size for f in (REPO_ROOT / "scripts").glob("*.ps1")
    )
    sh_b = (
        (REPO_ROOT / "bin/apple-cross").stat().st_size
        + (REPO_ROOT / "bin/macos-cross").stat().st_size
        + sum(f.stat().st_size for f in (REPO_ROOT / "scripts").glob("*.sh"))
    )
    c_b = sum(f.stat().st_size for f in (REPO_ROOT / "src").glob("*.h"))
    total = rust_b + py_b + lean_b + ps_b + sh_b + c_b
    rust_pct = 100.0 * rust_b / total
    assert rust_pct >= 80.5, f"Expected GitHub Linguist Rust >= 80.5%, got {rust_pct:.2f}% (Rust={rust_b}, Py={py_b})"
    assert lean_b > ps_b > sh_b > c_b, "Expected Lean to rank as #3 language ahead of PowerShell, Shell, and C"


def test_v321_mixed_swift_objc_plugin_header_order_remote_spm_and_storyboards(
    tmp_path: Path, monkeypatch
) -> None:
    from src import flutter_ios_builder as fib
    from src import swiftpm_dep_builder as spm

    proj = tmp_path / "autonitor_app"
    (proj / "lib").mkdir(parents=True)
    (proj / "lib" / "main.dart").write_text("void main() {}\n", encoding="utf-8")
    (proj / "pubspec.yaml").write_text(
        "name: autonitor_app\nversion: 1.0.0+1\nflutter:\n  uses-material-design: true\n",
        encoding="utf-8",
    )
    runner_dir = proj / "ios" / "Runner"
    runner_dir.mkdir(parents=True)
    (runner_dir / "AppDelegate.swift").write_text(
        "import Flutter\nimport UIKit\nimport flutter_foreground_task\n@main class AppDelegate {}\n",
        encoding="utf-8",
    )
    (runner_dir / "Runner-Bridging-Header.h").write_text(
        '#import "GeneratedPluginRegistrant.h"\n', encoding="utf-8"
    )
    ws_spm = proj / "ios" / "Runner.xcworkspace" / "xcshareddata" / "swiftpm"
    ws_spm.mkdir(parents=True)
    (ws_spm / "Package.resolved").write_text(
        json.dumps(
            {
                "pins": [
                    {
                        "identity": "swift-collections",
                        "kind": "remoteSourceControl",
                        "location": "https://github.com/apple/swift-collections.git",
                        "state": {"revision": "c423e344e9d88520855da70b8e51c38624895e8b", "version": "1.7.8"},
                    }
                ],
                "version": 2,
            }
        ),
        encoding="utf-8",
    )

    # Plugin 1: mixed Swift + ObjC (`flutter_foreground_task`)
    p_fg = tmp_path / "plugins" / "flutter_foreground_task"
    (p_fg / "ios" / "flutter_foreground_task" / "Classes").mkdir(parents=True)
    (p_fg / "ios" / "flutter_foreground_task" / "Sources" / "flutter_foreground_task").mkdir(parents=True)
    (p_fg / "pubspec.yaml").write_text(
        "name: flutter_foreground_task\nflutter:\n  plugin:\n    platforms:\n      ios:\n        pluginClass: FlutterForegroundTaskPlugin\n",
        encoding="utf-8",
    )
    (p_fg / "ios" / "flutter_foreground_task.podspec").write_text(
        "Pod::Spec.new do |s|\n"
        "  s.name = 'flutter_foreground_task'\n"
        "  s.source_files = 'flutter_foreground_task/Sources/flutter_foreground_task/**/*.swift', 'flutter_foreground_task/Classes/**/*.{h,m}'\n"
        "end\n",
        encoding="utf-8",
    )
    (p_fg / "ios" / "flutter_foreground_task" / "Classes" / "FlutterForegroundTaskPlugin.h").write_text(
        "#import <Flutter/Flutter.h>\n@interface FlutterForegroundTaskPlugin : NSObject\n@end\n",
        encoding="utf-8",
    )
    (p_fg / "ios" / "flutter_foreground_task" / "Classes" / "FlutterForegroundTaskPlugin.m").write_text(
        '#import "FlutterForegroundTaskPlugin.h"\n#import "flutter_foreground_task-Swift.h"\n',
        encoding="utf-8",
    )
    (
        p_fg
        / "ios"
        / "flutter_foreground_task"
        / "Sources"
        / "flutter_foreground_task"
        / "SwiftFlutterForegroundTaskPlugin.swift"
    ).write_text("public class SwiftFlutterForegroundTaskPlugin {}\n", encoding="utf-8")
    (p_fg / "ios" / "flutter_foreground_task" / "Package.swift").write_text(
        '// swift-tools-version: 5.9\nimport PackageDescription\nlet package = Package(name: "flutter_foreground_task")\n',
        encoding="utf-8",
    )

    # Plugin 2: Swift + remote SwiftPM `swift-collections` + `s.resources` storyboard (`flutter_inappwebview_ios`)
    p_wv = tmp_path / "plugins" / "flutter_inappwebview_ios"
    wv_res = p_wv / "ios" / "flutter_inappwebview_ios" / "Sources" / "flutter_inappwebview_ios" / "Resources"
    wv_res.mkdir(parents=True)
    (p_wv / "pubspec.yaml").write_text(
        "name: flutter_inappwebview_ios\nflutter:\n  plugin:\n    platforms:\n      ios:\n        pluginClass: InAppWebViewFlutterPlugin\n",
        encoding="utf-8",
    )
    (p_wv / "ios" / "flutter_inappwebview_ios.podspec").write_text(
        "Pod::Spec.new do |s|\n"
        "  s.name = 'flutter_inappwebview_ios'\n"
        "  s.source_files = 'flutter_inappwebview_ios/Sources/flutter_inappwebview_ios/**/*.swift'\n"
        "  s.resources = 'flutter_inappwebview_ios/Sources/flutter_inappwebview_ios/Resources/**/*.storyboard'\n"
        "end\n",
        encoding="utf-8",
    )
    (
        p_wv
        / "ios"
        / "flutter_inappwebview_ios"
        / "Sources"
        / "flutter_inappwebview_ios"
        / "InAppWebViewFlutterPlugin.swift"
    ).write_text("import Collections\npublic class InAppWebViewFlutterPlugin {}\n", encoding="utf-8")
    (wv_res / "WebView.storyboard").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<document type="com.apple.InterfaceBuilder3.CocoaTouch.Storyboard.XIB" version="3.0" initialViewController="vc1">'
        '<scenes><scene sceneID="s1"><objects><viewController id="vc1" storyboardIdentifier="viewController" sceneMemberID="viewController"/></objects></scene></scenes>'
        "</document>\n",
        encoding="utf-8",
    )
    wv_pkg = p_wv / "ios" / "flutter_inappwebview_ios" / "Package.swift"
    wv_pkg.write_text(
        "// swift-tools-version: 5.9\n"
        "import PackageDescription\n"
        'let package = Package(name: "flutter_inappwebview_ios", dependencies: [\n'
        '  .package(url: "https://github.com/apple/swift-collections.git", from: "1.2.1")\n'
        "], targets: [\n"
        '  .target(name: "flutter_inappwebview_ios", dependencies: [.product(name: "Collections", package: "swift-collections")])\n'
        "])\n",
        encoding="utf-8",
    )
    (wv_pkg.parent / "Package.resolved").write_text(
        json.dumps(
            {
                "pins": [
                    {
                        "identity": "swift-collections",
                        "location": "https://github.com/apple/swift-collections.git",
                        "state": {"revision": "7b847a3b7008b2dc2f47ca3110d8c782fb2e5c7e", "version": "1.3.0"},
                    }
                ],
                "version": 2,
            }
        ),
        encoding="utf-8",
    )

    (proj / ".flutter-plugins-dependencies").write_text(
        json.dumps(
            {
                "plugins": {
                    "ios": [
                        {"name": "flutter_foreground_task", "path": str(p_fg)},
                        {"name": "flutter_inappwebview_ios", "path": str(p_wv)},
                    ]
                }
            }
        ),
        encoding="utf-8",
    )

    # 1. Verify plugin discovery populates swift_package_path & resource_paths, and workspace pin wins
    plugins = fib.discover_flutter_plugins(proj)
    by_name = {p.name: p for p in plugins}
    assert by_name["flutter_foreground_task"].swift_package_path == (
        p_fg / "ios" / "flutter_foreground_task" / "Package.swift"
    ).resolve()
    assert spm.extract_remote_swiftpm_products_from_package_swift(
        by_name["flutter_foreground_task"].swift_package_path
    ) == []
    assert spm.extract_remote_swiftpm_products_from_package_swift(
        by_name["flutter_inappwebview_ios"].swift_package_path
    ) == [("https://github.com/apple/swift-collections.git", "Collections")]
    assert [rp.name for rp in by_name["flutter_inappwebview_ios"].resource_paths] == ["WebView.storyboard"]

    pins = spm._load_package_resolved_pins(
        proj / "ios" / "Runner.xcodeproj",
        proj,
        extra_resolved_files=[wv_pkg.parent / "Package.resolved"],
    )
    assert pins["swift-collections"]["rev"] == "c423e344e9d88520855da70b8e51c38624895e8b"

    # 2. Verify build_flutter_ios compile order & clang_mod_dir vs swift_mod_dir isolation
    sdk_dir = tmp_path / "flutter-sdk"
    (sdk_dir / "bin" / "cache" / "dart-sdk" / "bin").mkdir(parents=True)
    for exe in ("flutter", "flutter.bat"):
        (sdk_dir / "bin" / exe).write_text("echo ok\n", encoding="utf-8")
    for exe in ("dart", "dart.exe"):
        (sdk_dir / "bin" / "cache" / "dart-sdk" / "bin" / exe).write_text("echo ok\n", encoding="utf-8")
    (sdk_dir / "bin" / "internal").mkdir(parents=True)
    (sdk_dir / "bin" / "internal" / "engine.version").write_text("243fd893673d44defeb76ee3f6d310a5f386b419\n", encoding="utf-8")
    dill_stub = tmp_path / "platform_strong.dill"
    dill_stub.write_bytes(b"DILL")

    xcfw = tmp_path / "Flutter.xcframework"
    fw_slice = xcfw / "ios-arm64" / "Flutter.framework"
    fw_slice.mkdir(parents=True)
    (fw_slice / "Flutter").write_bytes(b"\xcf\xfa\xed\xfe")
    (xcfw / "Info.plist").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<plist version="1.0"><dict><key>AvailableLibraries</key><array><dict>'
        "<key>LibraryIdentifier</key><string>ios-arm64</string>"
        "<key>LibraryPath</key><string>Flutter.framework</string>"
        "<key>SupportedArchitectures</key><array><string>arm64</string></array>"
        "<key>SupportedPlatform</key><string>ios</string>"
        "</dict></array></dict></plist>\n",
        encoding="utf-8",
    )
    fake_spm_a = tmp_path / "libCollections.a"
    fake_spm_a.write_bytes(b"!<arch>\n")

    events: list[str] = []

    def fake_spm_build(*, plugins, project_root, deployment_target, build_mode, work_dir, module_dir):
        events.append("spm:Collections")
        (module_dir / "Collections.swiftmodule").write_bytes(b"SWIFTMOD")
        return spm.SpmBuildArtifacts(static_archives=[fake_spm_a])

    def fake_run_cmd(cmd, **_kw):
        args = [str(x) for x in cmd]
        joined = " ".join(args)
        if args[0].endswith("swiftc") and "-emit-objc-header-path" in args:
            mod = args[args.index("-module-name") + 1]
            hdr_p = Path(args[args.index("-emit-objc-header-path") + 1])
            mod_p = Path(args[args.index("-emit-module-path") + 1])
            out_p = Path(args[args.index("-o") + 1])
            assert not any("clang-modules" in a for a in args), "swiftc must never see clang-modules"
            hdr_p.parent.mkdir(parents=True, exist_ok=True)
            hdr_p.write_text(f"// {mod}-Swift.h\n", encoding="utf-8")
            mod_p.write_bytes(b"SWIFTMOD")
            out_p.write_bytes(b"OBJ")
            events.append(f"swift_plugin:{mod}")
        elif any(a.endswith("FlutterForegroundTaskPlugin.m") for a in args):
            out_p = Path(args[args.index("-o") + 1])
            wd_cur = out_p.parent.parent
            assert (wd_cur / "swift-modules" / "flutter_foreground_task-Swift.h").is_file()
            assert (
                wd_cur / "clang-modules" / "flutter_foreground_task" / "flutter_foreground_task-Swift.h"
            ).is_file()
            assert not (
                wd_cur / "clang-modules" / "flutter_foreground_task" / "module.modulemap"
            ).exists(), "modulemap must be staged AFTER plugin's own .m compiles to avoid self-cycle"
            assert not (
                wd_cur / "swift-modules" / "flutter_foreground_task" / "module.modulemap"
            ).exists(), "swift-modules must never contain a Clang module.modulemap"
            out_p.write_bytes(b"OBJ")
            events.append("objc_plugin:FlutterForegroundTaskPlugin.m")
        elif any(a.endswith("GeneratedPluginRegistrant.m") for a in args):
            out_p = Path(args[args.index("-o") + 1])
            wd_cur = out_p.parent.parent
            assert (wd_cur / "clang-modules" / "flutter_foreground_task" / "module.modulemap").is_file()
            assert (wd_cur / "clang-modules" / "flutter_inappwebview_ios" / "module.modulemap").is_file()
            out_p.write_bytes(b"OBJ")
            events.append("objc_registrant")
        elif args[0].endswith("swiftc") and any(a.endswith("AppDelegate.swift") for a in args):
            assert not any("clang-modules" in a for a in args), "Runner swiftc must never see clang-modules"
            Path(args[args.index("-o") + 1]).write_bytes(b"OBJ")
            events.append("swift_runner")
        elif "-framework" in args and "Flutter" in args:
            assert str(fake_spm_a) in args
            Path(args[args.index("-o") + 1]).write_bytes(b"\xcf\xfa\xed\xfe")
            events.append("link_runner")
        elif "-o" in args:
            Path(args[args.index("-o") + 1]).write_bytes(b"OBJ")
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(spm, "build_flutter_plugin_remote_swiftpm_dependencies", fake_spm_build)
    monkeypatch.setattr(fib, "locate_flutter_sdk", lambda *_a, **_k: sdk_dir)
    monkeypatch.setattr(
        fib,
        "locate_flutter_host_tools",
        lambda *_a, **_k: fib.FlutterHostTools(
            flutter_sdk=sdk_dir,
            engine_version="243fd893673d44defeb76ee3f6d310a5f386b419",
            dart_bin=sdk_dir / "bin" / "cache" / "dart-sdk" / "bin" / "dart",
            dartaotruntime_bin=None,
            frontend_server_snapshot=tmp_path / "fs.snapshot",
            frontend_server_is_aot=False,
            patched_sdk_dir=tmp_path,
            font_subset_bin=None,
            impellerc_bin=None,
            host_artifact_dir=tmp_path,
        ),
    )
    monkeypatch.setattr(fib, "fetch_flutter_xcframework", lambda *_a, **_k: xcfw)
    monkeypatch.setattr(
        fib,
        "prepare_dart_plugin_registrant",
        lambda *_a, **_k: fib.DartPluginRegistrantResult(
            plugins=(),
            registrant_path=None,
            effective_entry_dart=proj / "lib" / "main.dart",
            generated=False,
            preserved_existing=False,
            wrapped_entrypoint=False,
        ),
    )
    monkeypatch.setattr(
        fib, "compile_kernel_dill", lambda *_a, output_dill, **_k: output_dill.write_bytes(b"DILL")
    )
    monkeypatch.setattr(fib, "build_flutter_assets", lambda *_a, **_k: None)
    monkeypatch.setattr(
        fib,
        "resolve_ios_gen_snapshot",
        lambda *_a, **_k: fib.GenSnapshotRunner(
            strategy="stub", command_prefix=("gen_snapshot",), binary_path=dill_stub, engine_version="243fd"
        ),
    )
    monkeypatch.setattr(fib, "compile_aot_app_framework", lambda *_a, **_k: fw_slice)
    monkeypatch.setattr(fib, "_find_ios_clang", lambda cxx=False: "/usr/bin/clang++" if cxx else "/usr/bin/clang")
    monkeypatch.setattr(fib, "which_linux_tool", lambda name: "/usr/bin/ios-arm64-swiftc" if "swiftc" in name else None)
    monkeypatch.setattr(fib, "run_cmd", fake_run_cmd)
    monkeypatch.setattr(fib, "align_macho64_linkedit_stroff_file", lambda *_a, **_k: None)
    monkeypatch.setattr(fib, "align_bundle_machos", lambda *_a, **_k: None)

    captured_res_dir: list[Path] = []

    def fake_package_ios(**kwargs):
        captured_res_dir.append(Path(kwargs["resources_dir"]))
        app_d = tmp_path / "Out.app"
        app_d.mkdir(exist_ok=True)
        ipa_p = tmp_path / "Out.ipa"
        ipa_p.write_bytes(b"PK\x03\x04")
        return {"app-path": str(app_d), "ipa-path": str(ipa_p)}

    monkeypatch.setattr(fib, "package_ios", fake_package_ios)

    res = fib.build_flutter_ios(
        project_dir=str(proj),
        build_mode="release",
        enable_native_assets=False,
        work_dir=tmp_path / "wd",
    )
    assert Path(res["ipa-path"]).is_file()
    assert events == [
        "spm:Collections",
        "swift_plugin:flutter_foreground_task",
        "objc_plugin:FlutterForegroundTaskPlugin.m",
        "swift_plugin:flutter_inappwebview_ios",
        "objc_registrant",
        "swift_runner",
        "link_runner",
    ]
    assert captured_res_dir and (captured_res_dir[0] / "WebView.storyboardc" / "Info.plist").is_file()


def test_v321_sync_flutter_gen_snapshot_workflow_marks_engine_releases_prerelease_never_latest_or_draft() -> None:
    wf_path = REPO_ROOT / ".github" / "workflows" / "sync-flutter-gen-snapshot.yml"
    wf_txt = wf_path.read_text(encoding="utf-8")
    assert "--prerelease" in wf_txt
    assert "--latest=false" in wf_txt
    assert "--draft=false" in wf_txt
    assert re.search(r"--draft(?!\s*=\s*false\b)", wf_txt) is None


def test_v322_dedup_runner_plugin_registrant_and_ios15_swift_compat56_stub(
    tmp_path: Path, monkeypatch
) -> None:
    from src import flutter_ios_builder as fib

    proj = tmp_path / "app15"
    (proj / "lib").mkdir(parents=True)
    (proj / "lib" / "main.dart").write_text("void main() {}\n", encoding="utf-8")
    (proj / "pubspec.yaml").write_text("name: app15\nversion: 1.0.0+1\n", encoding="utf-8")
    runner_dir = proj / "ios" / "Runner"
    runner_dir.mkdir(parents=True)
    (runner_dir / "AppDelegate.swift").write_text("import UIKit\n@main class AppDelegate {}\n", encoding="utf-8")
    # Simulate `flutter pub get` pre-generating ios/Runner/GeneratedPluginRegistrant.{h,m} + pbxproj ref
    (runner_dir / "GeneratedPluginRegistrant.h").write_text("// pre-existing\n", encoding="utf-8")
    (runner_dir / "GeneratedPluginRegistrant.m").write_text("// pre-existing\n", encoding="utf-8")
    (proj / "ios" / "Runner.xcodeproj").mkdir(parents=True)
    (proj / "ios" / "Runner.xcodeproj" / "project.pbxproj").write_text(
        '/* Begin PBXFileReference */\n1A = {isa = PBXFileReference; path = "Runner/GeneratedPluginRegistrant.m"; };\n',
        encoding="utf-8",
    )

    c_srcs, sw_srcs, _incs = fib._discover_runner_sources_recursive(proj, runner_dir)
    assert [p.name for p in c_srcs] == []
    assert [p.name for p in sw_srcs] == ["AppDelegate.swift"]

    # Verify cli.py invokes _ensure_swift_compat_archives AFTER install_swift_toolchain
    cli_txt = (REPO_ROOT / "src" / "cli.py").read_text(encoding="utf-8")
    idx_inst = cli_txt.index("install_swift_toolchain(")
    idx_compat = cli_txt.index("_ensure_swift_compat_archives(", idx_inst)
    assert idx_compat > idx_inst

    # Verify min_ios_version="15.0" emits and links swift_compat_backdeploy.o with swiftCompatibility56
    sdk_dir = tmp_path / "fl-sdk"
    (sdk_dir / "bin" / "cache" / "dart-sdk" / "bin").mkdir(parents=True)
    dill_stub = tmp_path / "stub.dill"
    dill_stub.write_bytes(b"DILL")
    xcfw = tmp_path / "Flutter.xcframework"
    fw_slice = xcfw / "ios-arm64" / "Flutter.framework"
    fw_slice.mkdir(parents=True)
    (fw_slice / "Flutter").write_bytes(b"\xcf\xfa\xed\xfe")
    (xcfw / "Info.plist").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<plist version="1.0"><dict><key>AvailableLibraries</key><array><dict>'
        "<key>LibraryIdentifier</key><string>ios-arm64</string>"
        "<key>LibraryPath</key><string>Flutter.framework</string>"
        "<key>SupportedArchitectures</key><array><string>arm64</string></array>"
        "<key>SupportedPlatform</key><string>ios</string>"
        "</dict></array></dict></plist>\n",
        encoding="utf-8",
    )

    linked_args: list[str] = []

    def fake_run_cmd(cmd, **_kw):
        args = [str(x) for x in cmd]
        if "-framework" in args and "Flutter" in args:
            linked_args.extend(args)
            Path(args[args.index("-o") + 1]).write_bytes(b"\xcf\xfa\xed\xfe")
        elif "-o" in args:
            Path(args[args.index("-o") + 1]).write_bytes(b"OBJ")
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(fib, "locate_flutter_sdk", lambda *_a, **_k: sdk_dir)
    monkeypatch.setattr(
        fib,
        "locate_flutter_host_tools",
        lambda *_a, **_k: fib.FlutterHostTools(
            flutter_sdk=sdk_dir,
            engine_version="243fd",
            dart_bin=sdk_dir / "bin" / "dart",
            dartaotruntime_bin=None,
            frontend_server_snapshot=dill_stub,
            frontend_server_is_aot=False,
            patched_sdk_dir=tmp_path,
            font_subset_bin=None,
            impellerc_bin=None,
            host_artifact_dir=tmp_path,
        ),
    )
    monkeypatch.setattr(fib, "fetch_flutter_xcframework", lambda *_a, **_k: xcfw)
    monkeypatch.setattr(
        fib,
        "prepare_dart_plugin_registrant",
        lambda *_a, **_k: fib.DartPluginRegistrantResult(
            plugins=(),
            registrant_path=None,
            effective_entry_dart=proj / "lib" / "main.dart",
            generated=False,
            preserved_existing=False,
            wrapped_entrypoint=False,
        ),
    )
    monkeypatch.setattr(fib, "compile_kernel_dill", lambda *_a, output_dill, **_k: output_dill.write_bytes(b"DILL"))
    monkeypatch.setattr(fib, "build_flutter_assets", lambda *_a, **_k: None)
    monkeypatch.setattr(
        fib,
        "resolve_ios_gen_snapshot",
        lambda *_a, **_k: fib.GenSnapshotRunner("stub", ("gen_snapshot",), dill_stub, "243fd"),
    )
    monkeypatch.setattr(fib, "compile_aot_app_framework", lambda *_a, **_k: fw_slice)
    monkeypatch.setattr(fib, "_find_ios_clang", lambda cxx=False: "/usr/bin/clang++" if cxx else "/usr/bin/clang")
    monkeypatch.setattr(fib, "which_linux_tool", lambda name: "/usr/bin/ios-arm64-swiftc" if "swiftc" in name else None)
    monkeypatch.setattr(fib, "run_cmd", fake_run_cmd)
    monkeypatch.setattr(fib, "align_macho64_linkedit_stroff_file", lambda *_a, **_k: None)
    monkeypatch.setattr(fib, "align_bundle_machos", lambda *_a, **_k: None)
    monkeypatch.setattr(
        fib,
        "package_ios",
        lambda **_kw: {"app-path": str(tmp_path), "ipa-path": str(dill_stub)},
    )

    wd = tmp_path / "wd15"
    fib.build_flutter_ios(
        project_dir=str(proj),
        build_mode="release",
        min_ios_version="15.0",
        enable_native_assets=False,
        work_dir=wd,
    )
    assert any(a.endswith("swift_compat_backdeploy.o") for a in linked_args)
    assert not any("runner_0_GeneratedPluginRegistrant.o" in a for a in linked_args)
    compat_src = (wd / "generated" / "swift_compat_backdeploy.c").read_text(encoding="utf-8")
    assert "__swift_FORCE_LOAD_$_swiftCompatibility56" in compat_src
