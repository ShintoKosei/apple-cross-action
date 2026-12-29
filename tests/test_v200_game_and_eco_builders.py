# SPDX-License-Identifier: Apache-2.0
"""Comprehensive unit tests for Task 10 (M12 Unity, M13 Godot 4, M16 Tauri v2) Apple cross-builders."""

from __future__ import annotations

import io
import json
import os
import plistlib
import stat
import struct
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src import (
    godot_apple_builder,
    ios_scene_bridge,
    tauri_ios_builder,
    unity_apple_builder,
)


def _make_thin_arm64_macho(filetype: int = 0x6) -> bytes:
    return struct.pack(
        "<IIIIIIII",
        0xFEEDFACF,  # MH_MAGIC_64
        0x0100000C,  # CPU_TYPE_ARM64
        0,
        filetype,
        0,
        0,
        0,
        0,
    )


def _make_xcframework(root: Path, fw_name: str, *, static: bool = False) -> Path:
    xcfw = root / f"{fw_name}.xcframework"
    slice_dir = xcfw / "ios-arm64"
    fw_dir = slice_dir / f"{fw_name}.framework"
    fw_dir.mkdir(parents=True, exist_ok=True)
    (fw_dir / fw_name).write_bytes(b"!<arch>\n" if static else _make_thin_arm64_macho(0x6))
    plist = {
        "AvailableLibraries": [
            {
                "BinaryPath": f"{fw_name}.framework/{fw_name}",
                "LibraryIdentifier": "ios-arm64",
                "LibraryPath": f"{fw_name}.framework",
                "SupportedArchitectures": ["arm64"],
                "SupportedPlatform": "ios",
            }
        ],
        "CFBundlePackageType": "XFWK",
        "XCFrameworkFormatVersion": "1.0",
    }
    (xcfw / "Info.plist").write_bytes(plistlib.dumps(plist, fmt=plistlib.FMT_XML))
    return xcfw


# ---------------------------------------------------------------------------
# 1. M12 — Unity StandaloneOSX (.dmg) & Unity-iPhone IL2CPP (.ipa) Tests
# ---------------------------------------------------------------------------


def test_unity_standalone_osx_permissions_entitlements_and_macos_dmg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = tmp_path / "SpaceShooter.app"
    (app / "Contents" / "MacOS").mkdir(parents=True)
    (app / "Contents" / "Frameworks" / "MonoBleedingEdge").mkdir(parents=True)
    (app / "Contents" / "Plugins" / "AudioPlugin.bundle" / "Contents" / "MacOS").mkdir(parents=True)

    main_exe = app / "Contents" / "MacOS" / "SpaceShooter"
    unity_player = app / "Contents" / "Frameworks" / "UnityPlayer.dylib"
    game_asm = app / "Contents" / "Frameworks" / "GameAssembly.dylib"
    mono_lib = app / "Contents" / "Frameworks" / "MonoBleedingEdge" / "libmonobdwgc-2.0.dylib"
    plugin_bin = app / "Contents" / "Plugins" / "AudioPlugin.bundle" / "Contents" / "MacOS" / "AudioPlugin"

    for fp, ft in (
        (main_exe, 0x2),
        (unity_player, 0x6),
        (game_asm, 0x6),
        (mono_lib, 0x6),
        (plugin_bin, 0x8),
    ):
        fp.write_bytes(_make_thin_arm64_macho(ft))
        if os.name != "nt":
            fp.chmod(0o644)  # Simulate NTFS-lost executable bits

    (app / "Contents" / "Info.plist").write_bytes(
        plistlib.dumps(
            {
                "CFBundleExecutable": "SpaceShooter",
                "CFBundleIdentifier": "com.example.spaceshooter",
                "CFBundleName": "SpaceShooter",
                "CFBundleShortVersionString": "1.4.0",
            },
            fmt=plistlib.FMT_XML,
        )
    )

    restored = unity_apple_builder.restore_unity_macos_permissions(app)
    restored_names = {p.name for p in restored}
    assert {"SpaceShooter", "UnityPlayer.dylib", "GameAssembly.dylib", "libmonobdwgc-2.0.dylib", "AudioPlugin"} <= restored_names
    if os.name != "nt":
        assert bool(main_exe.stat().st_mode & stat.S_IXUSR)
        assert bool(mono_lib.stat().st_mode & stat.S_IXUSR)

    # Hardened Runtime entitlements synthesis
    base_ent = tmp_path / "base.entitlements"
    base_ent.write_bytes(plistlib.dumps({"com.apple.security.network.client": True}, fmt=plistlib.FMT_XML))
    ent_out = unity_apple_builder.build_unity_hardened_entitlements(
        tmp_path / "unity.entitlements", base_entitlements_path=base_ent
    )
    assert b"\r\n" not in ent_out.read_bytes()
    ent_dict = plistlib.loads(ent_out.read_bytes())
    assert ent_dict["com.apple.security.cs.allow-jit"] is True
    assert ent_dict["com.apple.security.cs.allow-unsigned-executable-memory"] is True
    assert ent_dict["com.apple.security.cs.disable-library-validation"] is True
    assert ent_dict["com.apple.security.network.client"] is True

    # End-to-end build_unity_macos delegates to package_macos with Unity Hardened Runtime entitlements
    captured_pkg: dict[str, Any] = {}

    def _fake_package_macos(**kwargs: Any) -> dict[str, str]:
        captured_pkg.update(kwargs)
        return {
            "app-path": str(tmp_path / "out" / "SpaceShooter.app"),
            "dmg-arm64-path": str(tmp_path / "out" / "SpaceShooter.dmg"),
        }

    monkeypatch.setattr(unity_apple_builder, "package_macos", _fake_package_macos)
    res = unity_apple_builder.build_unity_macos(
        unity_app_bundle=app,
        output_dir=str(tmp_path / "out"),
        work_dir=tmp_path / "work",
    )
    assert res["dmg-path"].endswith("SpaceShooter.dmg")
    assert set(res["core-dylibs"]) == {"UnityPlayer.dylib", "GameAssembly.dylib"}
    assert res["plugin-bundles"] == ["AudioPlugin.bundle"]
    signing_cfg = captured_pkg["signing_cfg"]
    applied_ent = plistlib.loads(Path(signing_cfg.entitlements_path).read_bytes())
    assert applied_ent["com.apple.security.cs.allow-jit"] is True


def test_unity_iphone_il2cpp_pch_parallel_compile_and_f27_sanitization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    export = tmp_path / "unity-ios-export"
    (export / "Unity-iPhone.xcodeproj").mkdir(parents=True)
    (export / "Unity-iPhone.xcodeproj" / "project.pbxproj").write_text(
        'PRODUCT_BUNDLE_IDENTIFIER = "com.example.unitygame";\nPRODUCT_NAME = "UnityGame";\n',
        encoding="utf-8",
    )
    (export / "Classes").mkdir()
    (export / "Classes" / "Prefix.pch").write_text("#ifdef __OBJC__\n#import <Foundation/Foundation.h>\n#endif\n", encoding="utf-8")
    (export / "Classes" / "main.mm").write_text("int main(int c, char** v) { return 0; }\n", encoding="utf-8")
    (export / "Classes" / "UnityAppController.mm").write_text("// controller\n", encoding="utf-8")

    il2cpp_src = export / "Il2CppOutputProject" / "Source" / "il2cppOutput"
    il2cpp_src.mkdir(parents=True)
    (il2cpp_src / "Bulk_Assembly-CSharp_0.cpp").write_text("void fn0() {}\n", encoding="utf-8")
    (il2cpp_src / "Bulk_Assembly-CSharp_1.cpp").write_text("void fn1() {}\n", encoding="utf-8")
    (export / "Il2CppOutputProject" / "IL2CPP" / "libil2cpp").mkdir(parents=True)

    (export / "Libraries").mkdir()
    (export / "Libraries" / "libiPhone-lib.a").write_bytes(b"!<arch>\n")
    (export / "Libraries" / "baselib.a").write_bytes(b"!<arch>\n")

    (export / "Data").mkdir()
    (export / "Data" / "boot.config").write_text("gfx-enable-gfx-jobs=1\n", encoding="utf-8")

    # Entitlements containing portal-only key + app-group to verify F27 sanitization
    (export / "Unity-iPhone.entitlements").write_bytes(
        plistlib.dumps(
            {
                "com.apple.security.application-groups": ["group.com.example.unitygame"],
                "keychain-access-groups": ["$(AppIdentifierPrefix)com.example.unitygame"],
                "aps-environment": "development",
            },
            fmt=plistlib.FMT_XML,
        )
    )

    layout = unity_apple_builder.inspect_unity_ios_export(export)
    assert layout.app_name == "UnityGame"
    assert layout.bundle_id == "com.example.unitygame"
    assert len(layout.il2cpp_sources) == 2
    assert len(layout.classes_sources) == 1
    assert layout.main_source is not None and layout.main_source.name == "main.mm"
    assert len(layout.static_libs) == 2

    cmds_run: list[list[str]] = []

    def _fake_run_cmd(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        cmds_run.append(list(args))
        if "-o" in args:
            out_p = Path(args[args.index("-o") + 1])
            out_p.parent.mkdir(parents=True, exist_ok=True)
            is_dylib = "-dynamiclib" in args
            out_p.write_bytes(_make_thin_arm64_macho(0x6 if is_dylib else 0x2))
        return subprocess.CompletedProcess(args, 0, "", "")

    pkg_kwargs: dict[str, Any] = {}

    def _fake_package_ios(**kwargs: Any) -> dict[str, Any]:
        pkg_kwargs.update(kwargs)
        app_p = tmp_path / "dist" / "UnityGame.app"
        app_p.mkdir(parents=True, exist_ok=True)
        return {"app-path": str(app_p), "ipa-path": str(tmp_path / "dist" / "UnityGame-arm64.ipa")}

    monkeypatch.setattr(unity_apple_builder, "run_cmd", _fake_run_cmd)
    monkeypatch.setattr(unity_apple_builder, "_find_ios_clang", lambda cxx=True: "ios-arm64-clang++" if cxx else "ios-arm64-clang")
    monkeypatch.setattr(unity_apple_builder, "package_ios", _fake_package_ios)

    res = unity_apple_builder.build_unity_ios_il2cpp(
        export_dir=export,
        jobs=2,
        use_pch=True,
        output_dir=str(tmp_path / "dist"),
        work_dir=tmp_path / "wd",
    )
    assert res["ipa-path"].endswith("UnityGame-arm64.ipa")
    assert res["compiled-units"] == "4"
    # Verify PCH headers were compiled and passed via -include-pch
    assert any("objective-c++-header" in c for c in cmds_run)
    assert any("c++-header" in c for c in cmds_run)
    assert any("-include-pch" in c for c in cmds_run)
    # Verify UnityFramework.framework linked libiPhone-lib.a & baselib.a
    ufw_links = [c for c in cmds_run if "-dynamiclib" in c]
    assert len(ufw_links) == 1
    assert any(tok.endswith("libiPhone-lib.a") for tok in ufw_links[0])
    assert any(tok.endswith("baselib.a") for tok in ufw_links[0])
    # Verify F27 entitlements sanitized (app-group retained, aps-environment stripped)
    sanitized = plistlib.loads(Path(pkg_kwargs["entitlements_path"]).read_bytes())
    assert sanitized["com.apple.security.application-groups"] == ["group.com.example.unitygame"]
    assert "aps-environment" not in sanitized
    # Verify Data/ copied into staged resources
    assert (Path(pkg_kwargs["resources_dir"]) / "Data" / "boot.config").is_file()


# ---------------------------------------------------------------------------
# 2. M13 — Godot 4 macOS Universal (.dmg) & iOS (.ipa) Tests
# ---------------------------------------------------------------------------


def test_godot_release_urls_caching_and_tpz_ios_extraction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    urls_lin = godot_apple_builder.build_godot_release_urls("4.4.1-stable", host_os="linux", host_arch="x86_64")
    assert urls_lin["cli_url"] == "https://github.com/godotengine/godot/releases/download/4.4.1-stable/Godot_v4.4.1-stable_linux.x86_64.zip"
    assert urls_lin["templates_url"] == "https://github.com/godotengine/godot/releases/download/4.4.1-stable/Godot_v4.4.1-stable_export_templates.tpz"

    urls_arm = godot_apple_builder.build_godot_release_urls("4.4.1-stable", host_os="linux", host_arch="aarch64")
    assert urls_arm["cli_asset"] == "Godot_v4.4.1-stable_linux.arm64.zip"

    # Synthesize fake Godot CLI zip and real export_templates.tpz containing ios.zip -> libgodot + MoltenVK.xcframework
    cli_buf = io.BytesIO()
    with zipfile.ZipFile(cli_buf, "w") as zf:
        zf.writestr("Godot_v4.4.1-stable_linux.x86_64", b"#!/bin/sh\n")
    cli_zip_bytes = cli_buf.getvalue()

    mvk_stage = tmp_path / "mvk-stage"
    mvk_xcfw = _make_xcframework(mvk_stage, "MoltenVK")
    ios_zip_buf = io.BytesIO()
    with zipfile.ZipFile(ios_zip_buf, "w") as zf:
        zf.writestr("libgodot.ios.template_release.arm64.a", b"!<arch>\nGODOT_RELEASE_ARM64")
        for fp in sorted(mvk_xcfw.rglob("*")):
            if fp.is_file():
                zf.writestr(fp.relative_to(mvk_stage).as_posix(), fp.read_bytes())
    tpz_buf = io.BytesIO()
    with zipfile.ZipFile(tpz_buf, "w") as zf:
        zf.writestr("templates/ios.zip", ios_zip_buf.getvalue())
    tpz_bytes = tpz_buf.getvalue()

    dl_calls: list[str] = []

    def _fake_download(url: str, dest: str | Path, **kwargs: Any) -> Path:
        dl_calls.append(url)
        Path(dest).parent.mkdir(parents=True, exist_ok=True)
        Path(dest).write_bytes(tpz_bytes if url.endswith(".tpz") else cli_zip_bytes)
        return Path(dest)

    monkeypatch.setattr(godot_apple_builder, "download_file", _fake_download)
    tc_dir = tmp_path / "tc"
    tc1 = godot_apple_builder.fetch_godot_toolchain("4.4.1-stable", cache_dir=tc_dir)
    assert tc1.cli_bin.is_file() and tc1.templates_tpz.is_file()
    assert len(dl_calls) == 2

    # Second fetch hits cache with 0 downloads
    tc2 = godot_apple_builder.fetch_godot_toolchain("4.4.1-stable", cache_dir=tc_dir)
    assert tc2.cli_bin == tc1.cli_bin
    assert len(dl_calls) == 2

    # Extract libgodot + MoltenVK.xcframework from export_templates.tpz
    extracted = godot_apple_builder.extract_ios_artifacts_from_tpz(tc1.templates_tpz, tmp_path / "ext-ios")
    assert extracted["godot_static_lib"].name == "libgodot.ios.template_release.arm64.a"
    assert (extracted["moltenvk_xcframework"] / "Info.plist").is_file()


def test_godot_macos_and_ios_end_to_end_builds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj = tmp_path / "godot-game"
    proj.mkdir()
    (proj / "project.godot").write_text('config/name="PixelQuest"\n', encoding="utf-8")

    # Build a valid tpz fixture
    mvk_stage = tmp_path / "mvk"
    mvk_xcfw = _make_xcframework(mvk_stage, "MoltenVK")
    ios_zip_buf = io.BytesIO()
    with zipfile.ZipFile(ios_zip_buf, "w") as zf:
        zf.writestr("libgodot.ios.template_release.arm64.a", b"!<arch>\nGODOT")
        for fp in sorted(mvk_xcfw.rglob("*")):
            if fp.is_file():
                zf.writestr(fp.relative_to(mvk_stage).as_posix(), fp.read_bytes())
    tpz_file = tmp_path / "export_templates.tpz"
    with zipfile.ZipFile(tpz_file, "w") as zf:
        zf.writestr("templates/ios.zip", ios_zip_buf.getvalue())
        zf.writestr("templates/macos.zip", b"PK\x05\x06" + b"\x00" * 18)

    fake_godot = tmp_path / "godot4"
    fake_godot.write_text("#!/bin/sh\n", encoding="utf-8")

    cmds: list[list[str]] = []

    def _fake_run_cmd(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        cmds.append(list(args))
        if "--export-release" in args:
            out_zip = Path(args[-1])
            with zipfile.ZipFile(out_zip, "w") as zf:
                zf.writestr("PixelQuest.app/Contents/MacOS/PixelQuest", _make_thin_arm64_macho(0x2))
                zf.writestr("PixelQuest.app/Contents/Info.plist", plistlib.dumps({"CFBundleExecutable": "PixelQuest"}))
        elif "--export-pack" in args:
            Path(args[-1]).write_bytes(b"GDPC_FAKE_PCK")
        elif "-o" in args:
            out_p = Path(args[args.index("-o") + 1])
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_bytes(_make_thin_arm64_macho(0x2))
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(godot_apple_builder, "run_cmd", _fake_run_cmd)
    monkeypatch.setattr(godot_apple_builder, "which_linux_tool", lambda n: "ios-arm64-clang++")
    monkeypatch.setattr(
        godot_apple_builder,
        "package_macos",
        lambda **kw: {"app-path": str(tmp_path / "out-mac/PixelQuest.app"), "dmg-universal-path": str(tmp_path / "out-mac/PixelQuest.dmg")},
    )
    monkeypatch.setattr(
        godot_apple_builder,
        "package_ios",
        lambda **kw: {"app-path": str(tmp_path / "out-ios/PixelQuest.app"), "ipa-path": str(tmp_path / "out-ios/PixelQuest-arm64.ipa")},
    )

    mac_res = godot_apple_builder.build_godot_macos(
        project_dir=proj,
        godot_bin=str(fake_godot),
        templates_tpz=str(tpz_file),
        work_dir=tmp_path / "wd-mac",
    )
    assert mac_res["dmg-path"].endswith("PixelQuest.dmg")
    assert any("--export-release" in c for c in cmds)

    ios_res = godot_apple_builder.build_godot_ios(
        project_dir=proj,
        godot_bin=str(fake_godot),
        templates_tpz=str(tpz_file),
        work_dir=tmp_path / "wd-ios",
    )
    assert ios_res["ipa-path"].endswith("PixelQuest-arm64.ipa")
    assert Path(ios_res["pck-path"]).read_bytes() == b"GDPC_FAKE_PCK"
    link_calls = [c for c in cmds if "Metal" in c and "AudioToolbox" in c and "GameController" in c and "QuartzCore" in c]
    assert len(link_calls) == 1
    assert any("libgodot.ios.template_release.arm64.a" in tok for tok in link_calls[0])


# ---------------------------------------------------------------------------
# 3. M16 — Tauri v2 iOS (.ipa) & macOS (.dmg) Direct Builder Tests
# ---------------------------------------------------------------------------


def test_tauri_ios_bypasses_xcode_script_links_scene_bridge_and_builds_macos_dmg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj = tmp_path / "tauri-app"
    src_tauri = proj / "src-tauri"
    (src_tauri / "gen" / "apple" / "Sources" / "MyTauriApp" / "bindings").mkdir(parents=True)
    (src_tauri / "tauri.conf.json").write_text(
        json.dumps(
            {
                "productName": "MyTauriApp",
                "version": "2.3.0",
                "identifier": "com.example.mytauri",
                "build": {"frontendDist": "../dist"},
            }
        ),
        encoding="utf-8",
    )
    (src_tauri / "Cargo.toml").write_text(
        '[package]\nname = "my-tauri-app"\nversion = "2.3.0"\n\n[lib]\nname = "my_tauri_app_lib"\ncrate-type = ["staticlib"]\n',
        encoding="utf-8",
    )
    (src_tauri / "gen" / "apple" / "Sources" / "MyTauriApp" / "bindings" / "bindings.h").write_text(
        "void start_app(void);\n", encoding="utf-8"
    )
    (src_tauri / "gen" / "apple" / "Sources" / "MyTauriApp" / "main.m").write_text(
        '#import "bindings.h"\nint main(void) { start_app(); return 0; }\n', encoding="utf-8"
    )
    (src_tauri / "gen" / "apple" / "MyTauriApp.entitlements").write_bytes(
        plistlib.dumps(
            {
                "com.apple.security.application-groups": ["group.com.example.mytauri"],
                "aps-environment": "production",
            },
            fmt=plistlib.FMT_XML,
        )
    )

    cfg = tauri_ios_builder.parse_tauri_config(proj)
    assert cfg.app_name == "MyTauriApp"
    assert cfg.bundle_id == "com.example.mytauri"
    assert cfg.lib_name == "my_tauri_app_lib"

    cargo_cmd = tauri_ios_builder.build_tauri_ios_cargo_command(cfg)
    assert "aarch64-apple-ios" in cargo_cmd
    assert "staticlib" in cargo_cmd
    assert "xcode-script" not in " ".join(cargo_cmd)

    cmds: list[list[str]] = []

    def _fake_run_cmd(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        cmds.append(list(args))
        if args[0].endswith("cargo") or Path(args[0]).stem == "cargo":
            tdir = Path(args[args.index("--target-dir") + 1])
            triple = args[args.index("--target") + 1]
            if "staticlib" in args:
                out_a = tdir / triple / "release" / "libmy_tauri_app_lib.a"
                out_a.parent.mkdir(parents=True, exist_ok=True)
                out_a.write_bytes(b"!<arch>\nTAURI_IOS_STATICLIB")
            else:
                out_b = tdir / triple / "release" / "my-tauri-app"
                out_b.parent.mkdir(parents=True, exist_ok=True)
                out_b.write_bytes(_make_thin_arm64_macho(0x2))
        elif "-o" in args:
            out_p = Path(args[args.index("-o") + 1])
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_bytes(_make_thin_arm64_macho(0x2))
        return subprocess.CompletedProcess(args, 0, "", "")

    ios_pkg_args: dict[str, Any] = {}
    mac_pkg_args: dict[str, Any] = {}

    def _fake_pkg_ios(**kw: Any) -> dict[str, Any]:
        ios_pkg_args.update(kw)
        p = tmp_path / "out-ios" / "MyTauriApp.app"
        p.mkdir(parents=True, exist_ok=True)
        return {"app-path": str(p), "ipa-path": str(tmp_path / "out-ios" / "MyTauriApp-arm64.ipa")}

    def _fake_pkg_mac(**kw: Any) -> dict[str, str]:
        mac_pkg_args.update(kw)
        return {"app-path": str(tmp_path / "out-mac/MyTauriApp.app"), "dmg-universal-path": str(tmp_path / "out-mac/MyTauriApp-universal.dmg")}

    monkeypatch.setattr(tauri_ios_builder, "run_cmd", _fake_run_cmd)
    monkeypatch.setattr(tauri_ios_builder, "_find_ios_clang", lambda cxx=False: "ios-arm64-clang")
    monkeypatch.setattr(tauri_ios_builder.shutil, "which", lambda n: f"/usr/bin/{n}")
    monkeypatch.setattr(tauri_ios_builder, "package_ios", _fake_pkg_ios)
    monkeypatch.setattr(tauri_ios_builder, "package_macos", _fake_pkg_mac)

    ios_res = tauri_ios_builder.build_tauri_ios(project_dir=proj, work_dir=tmp_path / "wd-ios")
    assert ios_res["ipa-path"].endswith("MyTauriApp-arm64.ipa")
    assert ios_res["scene-bridge-class"] == ios_scene_bridge.BRIDGE_CLASS_NAME
    assert ios_pkg_args["scene_delegate_class"] == ios_scene_bridge.BRIDGE_CLASS_NAME
    assert ios_pkg_args["allow_local_networking"] is True
    # Verify F35 -Wl,-needed_framework,WebKit + UIKit + Metal + -Wl,-force_load staticlib linked
    link_calls = [c for c in cmds if "-Wl,-needed_framework,WebKit" in c and "UIKit" in c and "Metal" in c]
    assert len(link_calls) == 1
    assert "-Wl,-force_load" in link_calls[0]
    assert "-Wl,-needed_framework,WebKit" in link_calls[0]
    assert not any(
        link_calls[0][i] == "-framework" and link_calls[0][i + 1] == "WebKit"
        for i in range(len(link_calls[0]) - 1)
    )
    # Verify F27 entitlement sanitization
    sanitized = plistlib.loads(Path(ios_pkg_args["entitlements_path"]).read_bytes())
    assert sanitized["com.apple.security.application-groups"] == ["group.com.example.mytauri"]
    assert "aps-environment" not in sanitized

    # Verify Tauri v2 macOS Universal .dmg mode
    mac_res = tauri_ios_builder.build_tauri_macos(
        project_dir=proj, arch="universal", work_dir=tmp_path / "wd-mac"
    )
    assert mac_res["dmg-path"].endswith("MyTauriApp-universal.dmg")
    assert mac_pkg_args["universal"] is True
    assert mac_pkg_args["arm64_binary"] and mac_pkg_args["x64_binary"]


def test_f33_unity_pch_compile_flag_and_godot_44_weak_plugins_and_metalfx(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Unity compile_unity_pch must pass `-c` so wrapper drivers don't inject Scene bridge .o
    recorded: list[list[str]] = []

    def _fake_unity_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        recorded.append(list(args))
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(unity_apple_builder, "run_cmd", _fake_unity_run)
    pch_src = tmp_path / "Prefix.pch"
    pch_src.write_text("#pragma once\n", encoding="utf-8")
    unity_apple_builder.compile_unity_pch(
        clangxx="ios-arm64-clang++",
        pch_source=pch_src,
        pch_output=tmp_path / "UnityObjCxx.pch",
        include_dirs=[tmp_path],
    )
    assert len(recorded) == 1
    assert "-c" in recorded[0]
    assert "-x" in recorded[0] and "objective-c++-header" in recorded[0]

    # 2. Godot 4.4+ bridge defines weak plugin hooks without duplicating libgodot.a's main()
    #    and link command weak-links MetalFX.
    assert "godot_ios_plugins_initialize" in godot_apple_builder.GODOT_IOS_BRIDGE_OBJCXX
    assert "godot_ios_plugins_deinitialize" in godot_apple_builder.GODOT_IOS_BRIDGE_OBJCXX
    assert "__attribute__((weak))" in godot_apple_builder.GODOT_IOS_BRIDGE_OBJCXX
    assert "int main(" not in godot_apple_builder.GODOT_IOS_BRIDGE_OBJCXX

    mvk_xcfw = tmp_path / "MoltenVK.xcframework"
    mvk_slice = mvk_xcfw / "ios-arm64" / "MoltenVK.framework"
    mvk_slice.mkdir(parents=True)
    (mvk_slice / "MoltenVK").write_bytes(_make_thin_arm64_macho(0x6))
    (mvk_xcfw / "Info.plist").write_bytes(
        plistlib.dumps(
            {
                "AvailableLibraries": [
                    {
                        "LibraryIdentifier": "ios-arm64",
                        "LibraryPath": "MoltenVK.framework",
                        "SupportedArchitectures": ["arm64"],
                        "SupportedPlatform": "ios",
                    }
                ],
                "CFBundlePackageType": "XFWK",
                "XCFrameworkFormatVersion": "1.0",
            },
            fmt=plistlib.FMT_XML,
        )
    )
    link_cmd, _ = godot_apple_builder.build_godot_ios_link_command(
        clangxx="ios-arm64-clang++",
        bridge_obj=tmp_path / "godot_ios_bridge.o",
        godot_static_lib=tmp_path / "libgodot.ios.template_release.arm64.a",
        moltenvk_xcframework=mvk_xcfw,
        output_binary=tmp_path / "GodotGame",
    )
    assert "-weak_framework" in link_cmd
    assert link_cmd[link_cmd.index("-weak_framework") + 1] == "MetalFX"



# ---------------------------------------------------------------------------
# 4. Action YAML Schema & Callable Entrypoints Validation
# ---------------------------------------------------------------------------


def test_task10_action_yaml_and_entrypoints() -> None:
    yml = REPO_ROOT / "actions" / "build-unity-apple" / "action.yml"
    assert yml.is_file()
    raw = yml.read_bytes()
    assert b"\r\n" not in raw
    data = yaml.safe_load(raw.decode("utf-8"))
    runs = data["runs"]
    assert runs["using"] == "node24"
    assert runs["main"] == "../../dist/build-unity-apple-main.mjs"
    assert runs["post"] == "../../dist/post.mjs"
    assert (yml.parent / runs["main"]).resolve().is_file()
    assert (yml.parent / runs["post"]).resolve().is_file()

    assert callable(unity_apple_builder.run) and callable(unity_apple_builder.main)
    assert callable(godot_apple_builder.run) and callable(godot_apple_builder.main)
    assert callable(tauri_ios_builder.run) and callable(tauri_ios_builder.main)


def test_unity_normalize_plugin_rpath_aliases_in_place_zero_symlinks(tmp_path: Path) -> None:
    app = tmp_path / "SampleGame.app"
    plug_dir = app / "Contents" / "PlugIns"
    plug_dir.mkdir(parents=True)

    dep_old = b"@rpath/libonnxruntime.1.24.4.dylib\x00"
    cmdsize = ((24 + len(dep_old) + 7) // 8) * 8
    load_cmd = (
        struct.pack("<IIIIII", 0x0C, cmdsize, 24, 2, 0x00010000, 0x00010000)
        + dep_old
        + b"\x00" * (cmdsize - 24 - len(dep_old))
    )
    hdr = struct.pack("<IIIIIIII", 0xFEEDFACF, 0x0100000C, 0, 0x6, 1, len(load_cmd), 0, 0)
    plugin_dylib = plug_dir / "libsherpa-onnx-c-api.dylib"
    plugin_dylib.write_bytes(hdr + load_cmd)
    sibling_dylib = plug_dir / "libonnxruntime.dylib"
    sibling_dylib.write_bytes(_make_thin_arm64_macho(0x6))

    changes = unity_apple_builder.normalize_unity_plugin_rpath_aliases(app)
    assert len(changes) == 1
    assert changes[0][0].name == "libsherpa-onnx-c-api.dylib"
    assert changes[0][1] == "@rpath/libonnxruntime.1.24.4.dylib"
    assert changes[0][2] == "@rpath/libonnxruntime.dylib"
    raw = plugin_dylib.read_bytes()
    assert b"@rpath/libonnxruntime.dylib\x00" in raw
    assert b"@rpath/libonnxruntime.1.24.4.dylib" not in raw
    assert not any(p.is_symlink() for p in app.rglob("*"))
    # Idempotent on second call
    assert unity_apple_builder.normalize_unity_plugin_rpath_aliases(app) == []


def test_ios_scene_bridge_recognizes_winit_and_cametallayer_root_view() -> None:
    src = ios_scene_bridge.IOS_SCENE_BRIDGE_OBJC_SRC
    assert "_acsbIsMetalOrGameView" in src
    assert '@"WinitUIView"' in src
    assert '@"WinitView"' in src
    assert '@"CAMetalLayer"' in src
    assert "if (_acsbIsMetalOrGameView(rootView))" in src
    assert "rootView.layer.frame = bounds;" in src
    # Guards against winit-0.30 self.window().unwrap() SIGABRT & internal system windows
    assert "_acsbIsInternalSystemWindow" in src
    assert "_acsbIsWinitManagedWindow" in src
    assert "_acsbIsWinitManagedView" in src
    assert "isViewLoaded" in src
    assert "view.window ==" in src
    assert "layerClass" in src
    assert "if (!rootView || !rootView.window)" in src


def test_unity_6000_uaal_main_app_and_unity_framework_principal_class(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Unity 2019.3+/6000 export layout: MainApp/main.mm is outer entry,
    #    Classes/main.mm defines @implementation UnityFramework and must stay in classes_sources.
    export6000 = tmp_path / "unity-6000-export"
    (export6000 / "MainApp").mkdir(parents=True)
    (export6000 / "Classes").mkdir()
    (export6000 / "UnityFramework").mkdir()
    (export6000 / "Libraries").mkdir()
    (export6000 / "MainApp" / "main.mm").write_text(
        "int main(int argc, char* argv[]) { return 0; }\n",
        encoding="utf-8",
    )
    (export6000 / "Classes" / "main.mm").write_text(
        "@implementation UnityFramework\n+ (UnityFramework*)getInstance { return nil; }\n@end\n",
        encoding="utf-8",
    )
    (export6000 / "Classes" / "UnityAppController.mm").write_text("// ctrl\n", encoding="utf-8")
    (export6000 / "Libraries" / "baselib.a").write_bytes(b"!<arch>\n")

    layout6000 = unity_apple_builder.inspect_unity_ios_export(export6000)
    assert layout6000.main_source == (export6000 / "MainApp" / "main.mm").resolve()
    class_names = {p.relative_to(export6000).as_posix() for p in layout6000.classes_sources}
    assert "Classes/main.mm" in class_names
    assert "Classes/UnityAppController.mm" in class_names
    assert (export6000 / "UnityFramework").resolve() in layout6000.include_dirs

    # 2. Legacy pre-2019.3 layout without MainApp/main.mm and without @implementation UnityFramework
    legacy = tmp_path / "unity-legacy-export"
    (legacy / "Classes").mkdir(parents=True)
    (legacy / "Libraries").mkdir()
    (legacy / "Classes" / "main.mm").write_text("int main(int argc, char* argv[]) { return 0; }\n", encoding="utf-8")
    (legacy / "Classes" / "UnityAppController.mm").write_text("// ctrl\n", encoding="utf-8")
    layout_legacy = unity_apple_builder.inspect_unity_ios_export(legacy)
    assert layout_legacy.main_source == (legacy / "Classes" / "main.mm").resolve()
    assert all(p.name != "main.mm" for p in layout_legacy.classes_sources)

    # 3. Verify UnityFramework.framework/Info.plist sets NSPrincipalClass = UnityFramework
    def _fake_run_cmd(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "-o" in args:
            out_p = Path(args[args.index("-o") + 1])
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_bytes(_make_thin_arm64_macho(0x6 if "-dynamiclib" in args else 0x2))
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(unity_apple_builder, "run_cmd", _fake_run_cmd)
    monkeypatch.setattr(unity_apple_builder, "_find_ios_clang", lambda cxx=True: "ios-arm64-clang++" if cxx else "ios-arm64-clang")
    monkeypatch.setattr(
        unity_apple_builder,
        "package_ios",
        lambda **kw: {"app-path": str(tmp_path / "out/Unity.app"), "ipa-path": str(tmp_path / "out/Unity.ipa")},
    )
    wd = tmp_path / "wd6000"
    unity_apple_builder.build_unity_ios_il2cpp(
        export_dir=export6000,
        jobs=1,
        use_pch=False,
        output_dir=str(tmp_path / "out"),
        work_dir=wd,
    )
    ufw_plist = plistlib.loads((wd / "frameworks" / "UnityFramework.framework" / "Info.plist").read_bytes())
    assert ufw_plist["NSPrincipalClass"] == "UnityFramework"
    assert ufw_plist["CFBundleDevelopmentRegion"] == "en"

