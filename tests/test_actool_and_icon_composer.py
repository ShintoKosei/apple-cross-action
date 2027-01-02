# SPDX-License-Identifier: Apache-2.0
"""Offline test suite for Xcode 26 `.icon` (Icon Composer) compilation, `xcrun actool` shim,
and Mode-2 `mygo.json` automatic pre-sign `Assets.car` injection without mutating pre-built Mach-O binaries.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import plistlib
import struct
import sys
import zlib

import pytest

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from src import actool_shim, icns_gen, package_macos, rust_core, verify_artifacts, xcassets_compiler, xcodebuild_shim
from tests.test_v211_issue2_gorca_prebuilt_macos import (
    APPLE_MACOS_ALLOWED_OMIT_RULES,
    _build_go_style_macos_macho64,
    _inspect_macho_symtab_and_sig,
    _presign_like_macos_codesign,
    signature_invariant_digest_hex,
)


def _make_rgba_png(w: int, h: int, pixel_fn) -> bytes:
    def _ck(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    rows = bytearray()
    for y in range(h):
        rows.append(0)
        for x in range(w):
            r, g, b, a = pixel_fn(x, y)
            rows.extend((r & 255, g & 255, b & 255, a & 255))
    return (
        b"\x89PNG\r\n\x1a\n"
        + _ck(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
        + _ck(b"IDAT", zlib.compress(bytes(rows), 6))
        + _ck(b"IEND", b"")
    )


def _stage_icon_composer_bundle(icon_dir: Path) -> Path:
    assets = icon_dir / "Assets"
    assets.mkdir(parents=True, exist_ok=True)
    # Visible centered white/gold badge (128x128 with transparent border and opaque center)
    fg_png = _make_rgba_png(
        128,
        128,
        lambda x, y: (250, 210, 40, 255) if (32 <= x < 96 and 32 <= y < 96) else (0, 0, 0, 0),
    )
    (assets / "fg_badge.png").write_bytes(fg_png)
    # Hidden pure-red layer that MUST NEVER appear in composited output
    hidden_png = _make_rgba_png(128, 128, lambda _x, _y: (255, 0, 0, 255))
    (assets / "hidden_red.png").write_bytes(hidden_png)

    doc = {
        "fill": {"solid": "display-p3:0.08,0.45,0.92,1.0"},
        "fill-specializations": [
            {"value": {"solid": "srgb:0.08,0.45,0.92,1.0"}},
            {"appearance": "dark", "value": {"solid": "#101828"}},
        ],
        "groups": [
            {
                "layers": [
                    {"image-name": "hidden_red.png", "hidden": True},
                    {
                        "image-name": "fg_badge.png",
                        "hidden": False,
                        "opacity": 1.0,
                        "position": {"scale": 4.0, "translation-in-points": [0, 0]},
                    },
                ]
            },
            {
                "hidden": True,
                "layers": [{"image-name": "hidden_red.png"}],
            },
        ],
    }
    (icon_dir / "icon.json").write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    return icon_dir


@pytest.mark.parametrize("disable_pillow", [False, True])
def test_icon_composer_bundle_compiles_macos_and_ios_with_and_without_pillow(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    disable_pillow: bool,
) -> None:
    if disable_pillow:
        monkeypatch.setitem(sys.modules, "PIL", None)
        monkeypatch.setitem(sys.modules, "PIL.Image", None)
        monkeypatch.setenv("APPLE_CROSS_DISABLE_RUST_CORE", "1")

    icon_bundle = _stage_icon_composer_bundle(tmp_path / "Composer.icon")

    # 1. macOS output: Assets.car (BOMStore) + AppIcon.icns + plist_keys
    mac_out = tmp_path / "out-macos"
    res_mac = xcassets_compiler.compile_icon_composer_bundle(
        icon_bundle,
        mac_out,
        platform="macos",
        app_icon_name="AppIcon",
    )
    if disable_pillow:
        assert res_mac["backend"] == "stdlib"
    assert res_mac["layers_composited"] == 1
    assert res_mac["plist_keys"] == {"CFBundleIconFile": "AppIcon", "CFBundleIconName": "AppIcon"}

    car_mac = Path(res_mac["assets_car_path"])
    assert car_mac.is_file()
    car_bytes = car_mac.read_bytes()
    assert car_bytes[:8] == b"BOMStore"
    for marker in (b"CARHEADER", b"FACETKEYS", b"RENDITIONS", b"UIAppearanceAny", b"UIAppearanceDark", b"AppIcon"):
        assert marker in car_bytes

    icns_p = Path(res_mac["icon_path"])
    assert icns_p.is_file() and icns_p.name == "AppIcon.icns"
    chunks = icns_gen.parse_icns_chunks(icns_p)
    assert b"ic10" in chunks

    # Decode the 1024x1024 PNG inside ic10 using pure stdlib decoder to verify hidden red layer was skipped!
    w10, h10, rgba10 = xcassets_compiler._stdlib_decode_png_rgba(chunks[b"ic10"])
    assert (w10, h10) == (1024, 1024)
    center_off = (512 * 1024 + 512) * 4
    corner_off = (16 * 1024 + 16) * 4
    center_px = tuple(rgba10[center_off : center_off + 4])
    corner_px = tuple(rgba10[corner_off : corner_off + 4])
    # Center has yellow/gold foreground badge (R > 230, G > 190, B < 80); corner has blue fill (B > 200, R < 40)
    assert center_px[0] > 230 and center_px[1] > 190 and center_px[2] < 80, f"Unexpected center pixel: {center_px}"
    assert corner_px[2] > 200 and corner_px[0] < 40, f"Hidden red layer leaked into background: {corner_px}"

    # 2. iOS output: Assets.car + resized AppIcon*.png variants
    ios_out = tmp_path / "out-ios"
    res_ios = xcassets_compiler.compile_icon_composer_bundle(
        icon_bundle,
        ios_out,
        platform="ios",
        app_icon_name="AppIcon",
    )
    assert Path(res_ios["assets_car_path"]).read_bytes()[:8] == b"BOMStore"
    assert res_ios["plist_keys"]["CFBundleIconName"] == "AppIcon"
    for fname, exp_px in (
        ("AppIcon.png", 1024),
        ("AppIcon60x60@2x.png", 120),
        ("AppIcon60x60@3x.png", 180),
        ("AppIcon76x76@2x~ipad.png", 152),
    ):
        assert xcassets_compiler._png_dimensions(ios_out / fname) == (exp_px, exp_px)


def test_xcrun_actool_mygo_macos_and_ios_dark_appearance_and_find(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # 1. `xcrun --find actool` / `xcrun --sdk macosx -f actool`
    rc_find = xcodebuild_shim.main_xcrun(["--sdk", "macosx", "--find", "actool"])
    assert rc_find == 0
    found_path = Path(capsys.readouterr().out.strip())
    assert found_path.is_file()

    # 2. `--version` in xml1 & human-readable-text
    assert actool_shim.main_actool(["--version", "--output-format", "xml1"]) == 0
    ver_plist = plistlib.loads(capsys.readouterr().out.encode("utf-8"))
    assert "com.apple.actool.version" in ver_plist

    # 3. `egoist/mygo` AppIcon-only `.xcassets` with Any + Dark appearances
    xca = tmp_path / "Assets.xcassets"
    aiset = xca / "AppIcon.appiconset"
    aiset.mkdir(parents=True)
    (aiset / "icon-light.png").write_bytes(_make_rgba_png(64, 64, lambda _x, _y: (240, 245, 255, 255)))
    (aiset / "icon-dark.png").write_bytes(_make_rgba_png(64, 64, lambda _x, _y: (20, 24, 36, 255)))
    (aiset / "Contents.json").write_text(
        json.dumps(
            {
                "images": [
                    {"filename": "icon-light.png", "idiom": "mac", "scale": "2x", "size": "512x512"},
                    {
                        "filename": "icon-dark.png",
                        "idiom": "mac",
                        "scale": "2x",
                        "size": "512x512",
                        "appearances": [{"appearance": "luminosity", "value": "dark"}],
                    },
                ],
                "info": {"author": "xcode", "version": 1},
            }
        ),
        encoding="utf-8",
    )

    mac_compile = tmp_path / "actool-mac"
    mac_partial = tmp_path / "mac-partial-info.plist"
    dep_info = tmp_path / "actool_dependency_info.dat"
    # Pass input BEFORE flags (egoist/mygo order)
    rc_mac = xcodebuild_shim.main_xcrun(
        [
            "actool",
            str(xca),
            "--compile",
            str(mac_compile),
            "--platform",
            "macosx",
            "--minimum-deployment-target",
            "13.0",
            "--app-icon",
            "AppIcon",
            "--output-partial-info-plist",
            str(mac_partial),
            "--export-dependency-info",
            str(dep_info),
            "--output-format",
            "xml1",
            "--notices",
            "--warnings",
            "--errors",
            "--compress-pngs",
            "--enable-on-demand-resources",
            "NO",
        ]
    )
    assert rc_mac == 0
    mac_stdout = capsys.readouterr().out.encode("utf-8")
    mac_rep = plistlib.loads(mac_stdout)
    out_files = mac_rep["com.apple.actool.compilation-results"]["output-files"]
    assert str(mac_compile / "Assets.car") in out_files
    assert str(mac_compile / "AppIcon.icns") in out_files
    assert str(mac_partial) in out_files
    assert dep_info.is_file()

    car_raw = (mac_compile / "Assets.car").read_bytes()
    assert car_raw[:8] == b"BOMStore" and b"AppIcon" in car_raw and b"UIAppearanceDark" in car_raw
    p_mac = plistlib.loads(mac_partial.read_bytes())
    assert p_mac["CFBundleIconName"] == "AppIcon"
    assert p_mac["CFBundleIconFile"] == "AppIcon"

    # 4. iOS `.icon` compilation via `xcrun actool` with input AT THE END + human-readable-text
    icon_doc = _stage_icon_composer_bundle(tmp_path / "MyGo.icon")
    ios_compile = tmp_path / "actool-ios"
    ios_partial = tmp_path / "ios-partial.plist"
    rc_ios = xcodebuild_shim.main_xcrun(
        [
            "--sdk",
            "iphoneos",
            "actool",
            "--compile",
            str(ios_compile),
            "--platform",
            "iphoneos",
            "--target-device",
            "iphone",
            "--target-device",
            "ipad",
            "--minimum-deployment-target",
            "16.0",
            "--app-icon",
            "AppIcon",
            "--include-all-app-icons",
            "--product-type",
            "com.apple.product-type.application",
            "--output-partial-info-plist",
            str(ios_partial),
            "--output-format",
            "human-readable-text",
            str(icon_doc),
        ]
    )
    assert rc_ios == 0
    hr_out = capsys.readouterr().out
    assert "com.apple.actool.compilation-results" in hr_out
    assert (ios_compile / "Assets.car").read_bytes()[:8] == b"BOMStore"
    p_ios = plistlib.loads(ios_partial.read_bytes())
    assert p_ios["CFBundleIconName"] == "AppIcon"
    assert p_ios["CFBundleIcons"]["CFBundlePrimaryIcon"]["CFBundleIconName"] == "AppIcon"


def test_mode2_gorca_mygo_json_injects_assets_car_before_signing_without_mutating_machos(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    core_bin = rust_core.get_rust_core_binary()
    if core_bin is None or not core_bin.is_file():
        pytest.skip("Rust core disabled or unavailable (e.g. APPLE_CROSS_DISABLE_RUST_CORE=1)")

    ws_root = tmp_path / "gorca-workspace"
    ws_root.mkdir(parents=True)
    _stage_icon_composer_bundle(ws_root / "assets" / "GOrca.icon")
    (ws_root / "mygo.json").write_text(
        json.dumps({"name": "GOrca", "macos": {"icon": "assets/GOrca.icon"}}, indent=2) + "\n",
        encoding="utf-8",
    )

    app_ent = tmp_path / "app-adhoc.plist"
    app_ent.write_bytes(
        plistlib.dumps(
            {
                "com.apple.security.network.client": True,
                "com.apple.security.device.audio-input": True,
            },
            fmt=plistlib.FMT_XML,
            sort_keys=True,
        )
    )
    helper_ent = tmp_path / "helper.plist"
    helper_ent.write_bytes(
        plistlib.dumps(
            {
                "com.apple.security.cs.allow-jit": True,
                "com.apple.security.cs.disable-library-validation": True,
            },
            fmt=plistlib.FMT_XML,
            sort_keys=True,
        )
    )

    # Pre-built GOrca.app nested 2 levels under workspace root (build/darwin/GOrca.app)
    src_app = ws_root / "build" / "darwin" / "GOrca.app"
    macos_dir = src_app / "Contents" / "MacOS"
    gorcad_dir = src_app / "Contents" / "Resources" / "gorcad"
    en_lproj = src_app / "Contents" / "Resources" / "en.lproj"
    for d in (macos_dir, gorcad_dir, en_lproj):
        d.mkdir(parents=True, exist_ok=True)

    (src_app / "Contents" / "PkgInfo").write_bytes(b"APPL????")
    (src_app / "Contents" / "Info.plist").write_bytes(
        plistlib.dumps(
            {
                "CFBundleExecutable": "GOrca",
                "CFBundleIdentifier": "com.dacsang97.gorca",
                "CFBundleName": "GOrca",
                "CFBundleIconFile": "CustomOrigIcon",
                "CFBundlePackageType": "APPL",
                "CFBundleShortVersionString": "0.2.0",
                "CFBundleVersion": "2",
                "LSMinimumSystemVersion": "13.0",
            },
            fmt=plistlib.FMT_XML,
            sort_keys=True,
        )
    )
    orig_icns_bytes = b"icns" + struct.pack(">I", 22) + b"GORCA_ORIG_ICN"
    (src_app / "Contents" / "Resources" / "AppIcon.icns").write_bytes(orig_icns_bytes)
    (en_lproj / "Localizable.strings").write_text('"ok" = "OK";\n', encoding="utf-8")
    (en_lproj / "locversion.plist").write_text("<plist><dict/></plist>\n", encoding="utf-8")

    main_bin = macos_dir / "GOrca"
    gorcad_bin = gorcad_dir / "gorcad"
    gorca_cli = gorcad_dir / "gorca"
    helper_dylib = gorcad_dir / "libonnx_helper.dylib"

    main_bin.write_bytes(_build_go_style_macos_macho64(filetype=0x2, platform=1, stroff_mod8=4, payload_tag=b"GOrca-GUI"))
    gorcad_bin.write_bytes(_build_go_style_macos_macho64(filetype=0x2, platform=1, stroff_mod8=4, payload_tag=b"gorcad-daemon"))
    gorca_cli.write_bytes(_build_go_style_macos_macho64(filetype=0x2, platform=1, stroff_mod8=4, payload_tag=b"gorca-cli"))
    helper_dylib.write_bytes(_build_go_style_macos_macho64(filetype=0x6, platform=1, stroff_mod8=4, payload_tag=b"helper-dylib"))

    for p in (main_bin, gorcad_bin, gorca_cli, helper_dylib):
        os.chmod(p, 0o755)

    _presign_like_macos_codesign(helper_dylib)
    _presign_like_macos_codesign(gorcad_bin, entitlements_file=helper_ent, hardened_runtime=True)
    _presign_like_macos_codesign(gorca_cli, entitlements_file=helper_ent, hardened_runtime=True)
    _presign_like_macos_codesign(src_app, entitlements_file=app_ent, hardened_runtime=True)

    pre_state: dict[str, tuple[int, str]] = {}
    for rel in (
        "Contents/MacOS/GOrca",
        "Contents/Resources/gorcad/gorcad",
        "Contents/Resources/gorcad/gorca",
        "Contents/Resources/gorcad/libonnx_helper.dylib",
    ):
        bp = src_app / rel
        meta = _inspect_macho_symtab_and_sig(bp)
        assert meta["stroff"] % 8 == 4
        pre_state[rel] = (meta["stroff"], signature_invariant_digest_hex(bp))

    out_dir = tmp_path / "out"
    outputs = package_macos.package_macos(
        app_name="GOrca",
        bundle_id="com.dacsang97.gorca",
        version="0.2.0",
        app_bundle=str(src_app),
        icon_path="",
        strip_symbols=False,
        build_dmg=True,
        output_dir=str(out_dir),
        signing_cfg=package_macos.SigningConfig(identity="adhoc"),
    )
    packaged_app = Path(outputs["app-path"])
    assert packaged_app.is_dir()
    assert Path(outputs["dmg-arm64-path"]).is_file()

    # 1. Verify Assets.car was auto-injected from mygo.json and AppIcon.icns was preserved byte-for-byte!
    injected_car = packaged_app / "Contents" / "Resources" / "Assets.car"
    assert injected_car.is_file()
    car_bytes = injected_car.read_bytes()
    assert car_bytes[:8] == b"BOMStore" and b"AppIcon" in car_bytes
    assert (packaged_app / "Contents" / "Resources" / "AppIcon.icns").read_bytes() == orig_icns_bytes

    info_after = plistlib.loads((packaged_app / "Contents" / "Info.plist").read_bytes())
    assert info_after["CFBundleIconName"] == "AppIcon"
    assert info_after["CFBundleIconFile"] == "CustomOrigIcon"

    # 2. Verify zero mutation of 4-byte LC_SYMTAB.stroff, SignatureInvariantDigestHex, CS_RUNTIME, and entitlements!
    for rel, (orig_stroff, orig_digest) in pre_state.items():
        pkg_bin = packaged_app / rel
        after_meta = _inspect_macho_symtab_and_sig(pkg_bin)
        assert after_meta["stroff"] == orig_stroff
        assert signature_invariant_digest_hex(pkg_bin) == orig_digest

    main_sig = _inspect_macho_symtab_and_sig(packaged_app / "Contents/MacOS/GOrca")
    assert main_sig["has_adhoc"] and main_sig["has_runtime"] and main_sig["has_der_entitlements"]
    assert main_sig["entitlements"] == {
        "com.apple.security.network.client": True,
        "com.apple.security.device.audio-input": True,
    }
    for helper_rel in ("Contents/Resources/gorcad/gorcad", "Contents/Resources/gorcad/gorca"):
        hsig = _inspect_macho_symtab_and_sig(packaged_app / helper_rel)
        assert hsig["has_adhoc"] and hsig["has_runtime"] and hsig["has_der_entitlements"]
        assert hsig["entitlements"] == {
            "com.apple.security.cs.allow-jit": True,
            "com.apple.security.cs.disable-library-validation": True,
        }

    # 3. Verify CodeResources seals the newly injected Resources/Assets.car and passes strict verification!
    cr = plistlib.loads((packaged_app / "Contents" / "_CodeSignature" / "CodeResources").read_bytes())
    omit_keys_v2 = {k for k, v in cr["rules2"].items() if isinstance(v, dict) and v.get("omit") is True}
    assert omit_keys_v2 <= APPLE_MACOS_ALLOWED_OMIT_RULES
    assert "Resources/Assets.car" in cr["files"]
    assert cr["files2"]["Resources/Assets.car"]["hash2"] == hashlib.sha256(car_bytes).digest()

    r_ver = rust_core.run_rust_macho_verify(
        paths=[packaged_app],
        platform="macos",
        require_codesign=True,
        strict_codesign=True,
        check_linkage=True,
        check_nested=True,
    )
    assert r_ver is not None and r_ver.get("ok") is True

    monkeypatch.setenv("APPLE_CROSS_DISABLE_RUST_CORE", "1")
    verify_artifacts.verify_bundle(
        packaged_app,
        expected_platform=verify_artifacts.PLATFORM_MACOS,
        require_signed=True,
        check_linkage=True,
        check_nested=True,
        strict_code_signature=True,
    )


def test_ld64_wrapper_and_shims_run_standalone_without_pythonpath(tmp_path: Path) -> None:
    import shutil
    import subprocess
    import sys

    repo_root = Path(__file__).resolve().parents[1]
    konan_bin = tmp_path / "konan-apple-linux-toolchain" / "bin"
    konan_bin.mkdir(parents=True)
    shutil.copy2(repo_root / "src" / "ld64_wrapper.py", konan_bin / "ld64_wrapper.py")
    shutil.copy2(repo_root / "src" / "xcframework_resolver.py", konan_bin / "xcframework_resolver.py")

    fake_llvm = tmp_path / "fake-llvm-bin"
    fake_llvm.mkdir(parents=True)
    if os.name == "nt":
        for name in ("ld64.lld-21.cmd", "ld64.lld.cmd"):
            p = fake_llvm / name
            p.write_text("@echo FAKE_STANDALONE_LD64_21_OK\r\n@exit /b 0\r\n", encoding="utf-8")
    else:
        for name in ("ld64.lld-21", "ld64.lld"):
            p = fake_llvm / name
            p.write_text("#!/bin/sh\necho 'FAKE_STANDALONE_LD64_21_OK'\nexit 0\n", encoding="utf-8")
            p.chmod(0o755)

    clean_env = dict(os.environ)
    clean_env.pop("PYTHONPATH", None)
    clean_env["PATH"] = f"{fake_llvm}{os.pathsep}{clean_env.get('PATH', '')}"

    proc = subprocess.run(
        [sys.executable, "-I", str(konan_bin / "ld64_wrapper.py"), "--version"],
        cwd=str(tmp_path),
        env=clean_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Out-of-tree ld64_wrapper.py failed: {proc.stderr}\n{proc.stdout}"
    assert "FAKE_STANDALONE_LD64_21_OK" in proc.stdout

    # Direct script execution of xcodebuild_shim.py and actool_shim.py without PYTHONPATH
    proc_xc = subprocess.run(
        [sys.executable, str(repo_root / "src" / "xcodebuild_shim.py"), "--xcrun-mode", "--sdk", "macosx", "--find", "actool"],
        cwd=str(tmp_path),
        env=clean_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_xc.returncode == 0, f"Direct xcodebuild_shim.py failed: {proc_xc.stderr}"
    assert "actool" in proc_xc.stdout.strip().lower()

    # swift-frontend spawns -load-plugin-executable with a completely sanitized environment
    # (no APPLE_CROSS_RUST_CORE_BIN, no PYTHONPATH, minimal/empty PATH).
    shutil.copy2(repo_root / "src" / "swift_macro_plugin_server.py", konan_bin / "swift_macro_plugin_server.py")
    stripped_env: dict[str, str] = {}
    if os.name == "nt":
        for win_k in ("SYSTEMROOT", "WINDIR"):
            if win_k in os.environ:
                stripped_env[win_k] = os.environ[win_k]
    req_body = json.dumps({"getCapability": {"capability": {"protocolVersion": 8}}}).encode("utf-8")
    req_frame = struct.pack("<Q", len(req_body)) + req_body
    proc_macro = subprocess.run(
        [sys.executable, "-I", str(konan_bin / "swift_macro_plugin_server.py")],
        cwd=str(tmp_path),
        env=stripped_env,
        input=req_frame,
        capture_output=True,
        check=False,
    )
    assert proc_macro.returncode == 0, f"Sanitized swift_macro_plugin_server.py failed: {proc_macro.stderr!r}"
    assert len(proc_macro.stdout) > 8
    resp_len = struct.unpack_from("<Q", proc_macro.stdout, 0)[0]
    resp_obj = json.loads(proc_macro.stdout[8 : 8 + resp_len].decode("utf-8"))
    assert "getCapabilityResult" in resp_obj

