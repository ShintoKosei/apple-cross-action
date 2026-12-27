# SPDX-License-Identifier: Apache-2.0
"""Unit tests for src/synthesize_ios_sdk.py and C++20 float.h resource-dir shim."""

from __future__ import annotations

import json
import sys
from pathlib import Path

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from src import export_env
from src.synthesize_ios_sdk import rewrite_tbd_for_ios, synthesize_ios_sdks


def test_rewrite_tbd_yaml_flattens_and_expands_ios_targets() -> None:
    raw = (
        "--- !tapi-tbd\n"
        "tbd-version:     4\n"
        "targets:         [ x86_64-macos, arm64-macos, arm64e-maccatalyst, arm64e.x1-maccatalyst ]\n"
        "install-name:    '/System/iOSSupport/System/Library/Frameworks/UIKit.framework/Versions/A/UIKit'\n"
        "exports:\n"
        "  - targets:     [ arm64e-maccatalyst, x86_64-maccatalyst ]\n"
        "    symbols:     [ _UIApplicationMain ]\n"
        "...\n"
    )
    out = rewrite_tbd_for_ios(raw)
    assert "/System/iOSSupport" not in out
    assert "/Versions/A/" not in out
    assert "'/System/Library/Frameworks/UIKit.framework/UIKit'" in out
    assert "arm64e.x1-maccatalyst" not in out
    assert "arm64-ios" in out
    assert "arm64e-ios" in out
    assert "arm64-ios-simulator" in out
    assert "x86_64-ios-simulator" in out


def test_rewrite_tbd_json_v5_flattens_and_expands_targets() -> None:
    doc = {
        "tapi_tbd_version": 5,
        "main_library": {
            "install_names": [
                {"name": "/System/iOSSupport/System/Library/Frameworks/WebKit.framework/Versions/A/WebKit"}
            ],
            "target_info": [
                {"target": "arm64-maccatalyst", "min_deployment": "15.0"},
                {"target": "x86_64-maccatalyst", "min_deployment": "15.0"},
            ],
        },
    }
    out = json.loads(rewrite_tbd_for_ios(json.dumps(doc)))
    assert out["main_library"]["install_names"][0]["name"] == "/System/Library/Frameworks/WebKit.framework/WebKit"
    targets = {e["target"] for e in out["main_library"]["target_info"]}
    assert {"arm64-ios", "arm64e-ios", "arm64-ios-simulator", "x86_64-ios-simulator"}.issubset(targets)


def test_synthesize_ios_sdks_overlays_subframeworks_and_opengles(tmp_path: Path) -> None:
    mac_sdk = tmp_path / "MacOSX15.2.sdk"
    (mac_sdk / "usr" / "include").mkdir(parents=True)
    (mac_sdk / "usr" / "include" / "stdio.h").write_text("// stdio\n", encoding="utf-8")
    (mac_sdk / "SDKSettings.json").write_text(json.dumps({"Version": "15.2"}), encoding="utf-8")

    # Base Foundation framework
    mac_found = mac_sdk / "System" / "Library" / "Frameworks" / "Foundation.framework"
    (mac_found / "Headers").mkdir(parents=True)
    (mac_found / "Headers" / "Foundation.h").write_text("// mac\n", encoding="utf-8")
    (mac_found / "Foundation.tbd").write_text(
        "--- !tapi-tbd\ntbd-version: 4\ntargets: [ arm64-macos, x86_64-macos ]\n"
        "install-name: '/System/Library/Frameworks/Foundation.framework/Versions/C/Foundation'\n...\n",
        encoding="utf-8",
    )

    # iOSSupport UIKit + SubFrameworks/UIUtilities.framework
    sup_uikit = mac_sdk / "System" / "iOSSupport" / "System" / "Library" / "Frameworks" / "UIKit.framework"
    (sup_uikit / "Headers").mkdir(parents=True)
    (sup_uikit / "Headers" / "UIKit.h").write_text("// uikit\n", encoding="utf-8")
    (sup_uikit / "UIKit.tbd").write_text(
        "--- !tapi-tbd\ntbd-version: 4\ntargets: [ arm64-maccatalyst ]\n"
        "install-name: '/System/iOSSupport/System/Library/Frameworks/UIKit.framework/Versions/A/UIKit'\n...\n",
        encoding="utf-8",
    )
    sub_fw = (
        mac_sdk
        / "System"
        / "iOSSupport"
        / "System"
        / "Library"
        / "SubFrameworks"
        / "UIUtilities.framework"
        / "Headers"
    )
    sub_fw.mkdir(parents=True)
    (sub_fw / "UIDefines.h").write_text("// defines\n", encoding="utf-8")

    ios_sdk, sim_sdk = synthesize_ios_sdks(
        mac_sdk,
        tmp_path / "synthesized",
        ios_deployment_target="16.0",
    )
    assert ios_sdk.name == "iPhoneOS.sdk"
    assert sim_sdk.name == "iPhoneSimulator.sdk"
    assert (ios_sdk / "System/Library/Frameworks/UIKit.framework/Headers/UIKit.h").exists()
    assert (ios_sdk / "System/Library/Frameworks/UIUtilities.framework/Headers/UIDefines.h").exists()
    uikit_tbd = (ios_sdk / "System/Library/Frameworks/UIKit.framework/UIKit.tbd").read_text(encoding="utf-8")
    assert "/System/Library/Frameworks/UIKit.framework/UIKit" in uikit_tbd
    assert "arm64-ios" in uikit_tbd
    assert (ios_sdk / "System/Library/Frameworks/OpenGLES.framework/Headers/EAGL.h").is_file()
    assert (ios_sdk / "System/Library/Frameworks/OpenGLES.framework/Headers/EAGLDrawable.h").is_file()
    assert (ios_sdk / "System/Library/Frameworks/OpenGLES.framework/OpenGLES.tbd").is_file()

    ios_settings = json.loads((ios_sdk / "SDKSettings.json").read_text(encoding="utf-8"))
    assert ios_settings["DefaultProperties"]["PLATFORM_NAME"] == "iphoneos"
    assert ios_settings["DefaultProperties"]["IPHONEOS_DEPLOYMENT_TARGET"] == "16.0"
    assert ios_settings["Version"] == "18.2"
    assert ios_settings["MaximumDeploymentTarget"] == "18.2"
    assert ios_settings["SupportedTargets"]["iphoneos"]["MinimumDeploymentTarget"] == "15.0"

    sim_settings = json.loads((sim_sdk / "SDKSettings.json").read_text(encoding="utf-8"))
    assert sim_settings["DefaultProperties"]["PLATFORM_NAME"] == "iphonesimulator"
    assert sim_settings["MaximumDeploymentTarget"] == "18.2"


def test_detected_clang_major() -> None:
    from src.setup_tools import _detected_clang_major

    assert _detected_clang_major("/usr/bin/clang-18") == 18
    assert _detected_clang_major("/usr/bin/clang++-20") == 20
    assert _detected_clang_major(None) == 0


def test_cryptex_symlinks_and_webkitlegacy_bridge(tmp_path: Path) -> None:
    import os
    from src import synthesize_ios_sdk as synth

    mac_sdk = tmp_path / "MacOSX27.3.sdk"
    mac_sdk.mkdir(parents=True, exist_ok=True)
    (mac_sdk / "SDKSettings.json").write_text('{"Version":"27.3"}', encoding="utf-8")
    cryptex_wk = (
        mac_sdk
        / "System"
        / "Cryptexes"
        / "OS"
        / "System"
        / "iOSSupport"
        / "System"
        / "Library"
        / "Frameworks"
        / "WebKit.framework"
    )
    (cryptex_wk / "Versions" / "A" / "Frameworks" / "WebKitLegacy.framework" / "Versions" / "A").mkdir(
        parents=True
    )
    (cryptex_wk / "Versions" / "A" / "WebKit.tbd").write_text(
        "---\ntargets: [ arm64-maccatalyst ]\n"
        "install-name: '/System/Cryptexes/OS/System/iOSSupport/System/Library/Frameworks/WebKit.framework/Versions/A/WebKit'\n...\n",
        encoding="utf-8",
    )
    legacy_tbd = (
        cryptex_wk
        / "Versions"
        / "A"
        / "Frameworks"
        / "WebKitLegacy.framework"
        / "Versions"
        / "A"
        / "WebKitLegacy.tbd"
    )
    legacy_tbd.write_text(
        "---\ntargets: [ arm64-maccatalyst ]\n"
        "install-name: '/System/Cryptexes/OS/System/Library/Frameworks/WebKit.framework/Versions/A/Frameworks/WebKitLegacy.framework/Versions/A/WebKitLegacy'\n...\n",
        encoding="utf-8",
    )
    (cryptex_wk / "WebKit.tbd").write_text(
        "---\ntargets: [ arm64-maccatalyst ]\n"
        "install-name: '/System/Cryptexes/OS/System/Library/Frameworks/WebKit.framework/Versions/A/WebKit'\n...\n",
        encoding="utf-8",
    )
    # Create cross-tree symlink under System/iOSSupport/System/Library/Frameworks/WebKit.framework
    sup_fw = mac_sdk / "System" / "iOSSupport" / "System" / "Library" / "Frameworks"
    sup_fw.mkdir(parents=True)
    wk_link = sup_fw / "WebKit.framework"
    try:
        os.symlink(
            os.path.relpath(cryptex_wk, sup_fw),
            wk_link,
        )
    except OSError:
        # Windows without symlink privilege: copy directly to test nested bridge & TBD rewrite
        import shutil
        shutil.copytree(cryptex_wk, wk_link)

    out_sdk = synth.synthesize_ios_sdk(
        mac_sdk, tmp_path / "iPhoneOS.sdk", platform="iphoneos", ios_deployment_target="16.0"
    )
    wk_tbd = (out_sdk / "System/Library/Frameworks/WebKit.framework/WebKit.tbd").read_text(
        encoding="utf-8"
    )
    assert "/System/Library/Frameworks/WebKit.framework/WebKit" in wk_tbd
    assert "arm64-ios" in wk_tbd
    assert "Cryptexes" not in wk_tbd

    legacy_out = out_sdk / "System/Library/PrivateFrameworks/WebKitLegacy.framework/WebKitLegacy.tbd"
    assert legacy_out.is_file()
    legacy_text = legacy_out.read_text(encoding="utf-8")
    assert "/System/Library/PrivateFrameworks/WebKitLegacy.framework/WebKitLegacy" in legacy_text
    assert "arm64-ios" in legacy_text
    marker_text = (out_sdk / synth._SYNTH_MARKER).read_text(encoding="utf-8")
    assert "schema=16" in marker_text


def test_prepare_clang_resource_dir_float_h_shim(tmp_path: Path, monkeypatch) -> None:
    fake_res = tmp_path / "sys-res"
    (fake_res / "include").mkdir(parents=True)
    (fake_res / "include" / "float.h").write_text("#define FLT_MAX 3.4e38f\n", encoding="utf-8")
    (fake_res / "include" / "stddef.h").write_text("// stddef\n", encoding="utf-8")
    rt_osx = tmp_path / "libclang_rt.osx.a"
    rt_ios = tmp_path / "libclang_rt.ios.a"
    rt_sim = tmp_path / "libclang_rt.iossim.a"
    for p in (rt_osx, rt_ios, rt_sim):
        p.write_bytes(b"!<arch>\n")

    class FakeProc:
        stdout = str(fake_res) + "\n"

    monkeypatch.setattr(export_env, "find_llvm_tool", lambda _stem: "/usr/bin/clang")
    monkeypatch.setattr(export_env, "run_cmd", lambda *_a, **_k: FakeProc())

    res_dir = export_env._prepare_clang_resource_dir(
        tmp_path / "work",
        rt_osx,
        clang_rt_ios_path=rt_ios,
        clang_rt_iossim_path=rt_sim,
    )
    assert res_dir is not None
    assert (res_dir / "include").is_dir() and not (res_dir / "include").is_symlink()
    float_text = (res_dir / "include" / "float.h").read_text(encoding="utf-8")
    assert "__need_infinity_nan" in float_text
    assert "__builtin_huge_valf" in float_text
    assert "__builtin_nanf" in float_text
    assert (res_dir / "lib" / "darwin" / "libclang_rt.ios.a").exists()
    assert (res_dir / "lib" / "darwin" / "libclang_rt.iossim.a").exists()
