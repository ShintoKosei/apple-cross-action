# SPDX-License-Identifier: Apache-2.0
"""Unit tests for F41 (@expo/vector-icons UIFont/UIFontDescriptor alias bridge) and F42 (full-bleed subview sync)."""

from __future__ import annotations

from src import ios_scene_bridge, rn_expo_ios_builder


def test_f41_expo_vector_icon_font_alias_objc_swizzles_and_mappings() -> None:
    """F41: EXPO_VECTOR_ICON_FONT_ALIAS_OBJC swizzles UIFont/UIFontDescriptor and maps all 19 vector icon sets."""
    src = rn_expo_ios_builder.EXPO_VECTOR_ICON_FONT_ALIAS_OBJC
    assert "#import <CoreText/CoreText.h>" in src
    assert "#import <objc/runtime.h>" in src
    assert "CTFontManagerRegisterFontsForURL" in src
    assert "method_exchangeImplementations" in src

    # All 4 swizzled class selectors
    for sel in (
        "@selector(fontWithName:size:)",
        "@selector(_acExpo_fontWithName:size:)",
        "@selector(fontNamesForFamilyName:)",
        "@selector(_acExpo_fontNamesForFamilyName:)",
        "@selector(fontDescriptorWithName:size:)",
        "@selector(_acExpo_fontDescriptorWithName:size:)",
        "@selector(fontDescriptorWithFontAttributes:)",
        "@selector(_acExpo_fontDescriptorWithFontAttributes:)",
    ):
        assert sel in src, f"Missing swizzled selector: {sel}"

    # Key alias mappings for @expo/vector-icons TTF families & PostScript names
    for token in (
        '@"material": @"MaterialIcons-Regular"',
        '@"material": @"Material Icons"',
        '@"material-community": @"MaterialDesignIcons"',
        '@"material-community": @"Material Design Icons"',
        '@"fontawesome5free-brand": @"FontAwesome5Brands-Regular"',
        '@"fontawesome5free-light": @"FontAwesome5Free-Regular"',
        '@"fontawesome5free-solid": @"FontAwesome5Free-Solid"',
        '@"fontawesome6free-light": @"FontAwesome6Free-Regular"',
        '@"ionicons": @"Ionicons"',
        '@"anticon": @"AntDesign"',
        '@"foundation": @"fontcustom"',
        '@"fontisto": @"fontisto"',
        '@"simple-line-icons": @"simple-line-icons"',
        '@"zocial": @"zocial"',
    ):
        assert token in src, f"Missing expected F41 alias token: {token}"


def test_f42_ios_scene_bridge_full_bleed_subview_sync_and_did_add_subview_swizzle() -> None:
    """F42: ios_scene_bridge fixes wry autoresizingMask==31 WKWebView shrinkage and aligns GDTView/GodotView."""
    src = ios_scene_bridge.IOS_SCENE_BRIDGE_OBJC_SRC
    assert "_acsbSyncFullBleedSubviews" in src
    assert "_acsbIsFullBleedCandidateView" in src
    assert "_acsbScheduleFullBleedSync" in src
    assert "@selector(didAddSubview:)" in src
    assert "@selector(_acsb_didAddSubview:)" in src
    assert "sub.autoresizingMask == (UIViewAutoresizing)31" in src
    assert "sub.autoresizingMask = (UIViewAutoresizingFlexibleWidth | UIViewAutoresizingFlexibleHeight);" in src
    assert "UIScrollViewContentInsetAdjustmentAutomatic" in src
    assert 'containsString:@"GDTView"' in src
    assert 'containsString:@"GodotView"' in src
    assert 'containsString:@"MetalView"' in src
    assert "sub.userInteractionEnabled = YES;" in src
    assert "sub.multipleTouchEnabled = YES;" in src
    assert "int64_t delaysMs[2] = {50, 250};" in src


def _make_test_rgba_png(width: int, height: int, rgba: tuple[int, int, int, int] = (30, 144, 255, 180)) -> bytes:
    import struct
    import zlib

    def _chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    row = b"\x00" + bytes(rgba) * width
    idat = zlib.compress(row * height, level=1)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def _png_meta(path) -> tuple[int, int, int]:
    import struct

    raw = path.read_bytes()
    assert raw[:8] == b"\x89PNG\r\n\x1a\n"
    w, h, _depth, color_type = struct.unpack_from(">IIBB", raw, 16)
    return int(w), int(h), int(color_type)


def test_f43_stage_ios_app_icons_png_pure_python_icns_webp_and_appiconset(tmp_path) -> None:
    """F43: stage_ios_app_icons outputs opaque RGB PNGs for PNG, pure-Python fallback, ICNS, WEBP, and .appiconset."""
    import json
    import struct
    from src import package_ios

    # 1. RGBA PNG -> opaque RGB (color_type == 2) across all 4 standard sizes + AppIcon.png (pure-Python fallback)
    src_png = tmp_path / "src_alpha.png"
    src_png.write_bytes(_make_test_rgba_png(256, 256, (15, 118, 110, 128)))
    bundle_py = tmp_path / "PurePy.app"
    res_py = package_ios.stage_ios_app_icons(src_png, bundle_py, force_pure_python=True)
    assert res_py["backend"] == "pure-python"
    assert res_py["source_size"] == (256, 256)
    for fname, exp_px in (
        ("AppIcon60x60@2x.png", 120),
        ("AppIcon60x60@3x.png", 180),
        ("AppIcon76x76@2x~ipad.png", 152),
        ("AppIcon83.5x83.5@2x~ipad.png", 167),
        ("AppIcon.png", 180),
    ):
        p = bundle_py / fname
        assert p.is_file(), f"Missing {fname}"
        w, h, ctype = _png_meta(p)
        assert (w, h) == (exp_px, exp_px), f"{fname} size {(w, h)} != {(exp_px, exp_px)}"
        assert ctype == 2, f"{fname} must be opaque RGB (color_type=2), got {ctype}"

    # 2. .icns container (ic08 chunk)
    icns_path = tmp_path / "App.icns"
    payload = _make_test_rgba_png(256, 256, (56, 189, 248, 255))
    chunk = b"ic08" + struct.pack(">I", 8 + len(payload)) + payload
    icns_path.write_bytes(b"icns" + struct.pack(">I", 8 + len(chunk)) + chunk)
    bundle_icns = tmp_path / "FromIcns.app"
    res_icns = package_ios.stage_ios_app_icons(icns_path, bundle_icns, force_pure_python=True)
    assert res_icns["source_size"] == (256, 256)
    assert _png_meta(bundle_icns / "AppIcon60x60@3x.png") == (180, 180, 2)

    # 3. .appiconset directory picks largest PNG automatically
    iconset = tmp_path / "AppIcon.appiconset"
    iconset.mkdir()
    (iconset / "Contents.json").write_text(json.dumps({"images": []}), encoding="utf-8", newline="\n")
    (iconset / "Icon-120.png").write_bytes(_make_test_rgba_png(120, 120, (200, 50, 50, 255)))
    (iconset / "Icon-512.png").write_bytes(_make_test_rgba_png(512, 512, (20, 200, 100, 255)))
    bundle_set = tmp_path / "FromSet.app"
    res_set = package_ios.stage_ios_app_icons(iconset, bundle_set, force_pure_python=True)
    assert res_set["source_size"] == (512, 512)
    assert _png_meta(bundle_set / "AppIcon60x60@2x.png") == (120, 120, 2)

    # 4. .webp input (when Pillow is available in host environment)
    try:
        from PIL import Image

        webp_path = tmp_path / "icon.webp"
        Image.new("RGBA", (256, 256), (99, 102, 241, 200)).save(webp_path, format="WEBP")
        bundle_webp = tmp_path / "FromWebp.app"
        res_webp = package_ios.stage_ios_app_icons(webp_path, bundle_webp)
        assert res_webp["source_size"] == (256, 256)
        assert _png_meta(bundle_webp / "AppIcon60x60@3x.png") == (180, 180, 2)
    except ImportError:
        pass


def test_f43_assemble_ios_bundle_post_resources_icon_and_plist_merge_and_dangling_cleanup(tmp_path) -> None:
    """F43: assemble_ios_app_bundle detects resources_dir icons, merges CFBundleIcons into external plist, strips dangling CFBundleIconName."""
    import plistlib
    from src import package_ios

    dummy_bin = tmp_path / "DemoApp"
    dummy_bin.write_bytes(b"\x00" * 64)

    res_dir = tmp_path / "resources"
    res_dir.mkdir()
    (res_dir / "AppIcon.png").write_bytes(_make_test_rgba_png(256, 256, (10, 20, 30, 255)))
    # Placeholder Assets.car without compiled AppIcon renditions
    (res_dir / "Assets.car").write_bytes(b"BOMStore\x00\x00\x00\x00dummy-no-icon")

    ext_plist = tmp_path / "Info.plist"
    ext_plist.write_bytes(
        plistlib.dumps(
            {
                "CFBundleExecutable": "DemoApp",
                "CFBundleIdentifier": "org.example.demo",
                "CFBundleName": "DemoApp",
                "CFBundleIconName": "AppIcon",
            },
            fmt=plistlib.FMT_XML,
        )
    )

    app_dir = tmp_path / "out" / "DemoApp.app"
    package_ios.assemble_ios_app_bundle(
        app_bundle=app_dir,
        app_name="DemoApp",
        bundle_id="org.example.demo",
        arm64_binary=str(dummy_bin),
        info_plist_path=str(ext_plist),
        resources_dir=str(res_dir),
    )

    # Full size set auto-completed from resources_dir/AppIcon.png
    for fname, exp_px in (
        ("AppIcon60x60@2x.png", 120),
        ("AppIcon60x60@3x.png", 180),
        ("AppIcon76x76@2x~ipad.png", 152),
        ("AppIcon83.5x83.5@2x~ipad.png", 167),
    ):
        assert _png_meta(app_dir / fname) == (exp_px, exp_px, 2)

    info = plistlib.loads((app_dir / "Info.plist").read_bytes())
    assert info["CFBundleIcons"] == {
        "CFBundlePrimaryIcon": {
            "CFBundleIconFiles": ["AppIcon60x60"],
            "UIPrerenderedIcon": True,
        }
    }
    assert info["CFBundleIcons~ipad"] == {
        "CFBundlePrimaryIcon": {
            "CFBundleIconFiles": ["AppIcon60x60", "AppIcon76x76"],
            "UIPrerenderedIcon": True,
        }
    }
    assert info["CFBundleIconFiles"] == ["AppIcon60x60", "AppIcon.png"]
    assert "CFBundleIconName" not in info
    assert "CFBundleIconName" not in info["CFBundleIcons"]["CFBundlePrimaryIcon"]


def test_f43_builder_auto_icon_discovery_helpers(tmp_path) -> None:
    """F43: Flutter, Godot, Expo/RN, and Tauri builders auto-discover project icons when icon_path is omitted."""
    import json
    from src import flutter_ios_builder, godot_apple_builder, tauri_ios_builder

    # Flutter AppIcon.appiconset
    fl_proj = tmp_path / "fl_app"
    fl_set = fl_proj / "ios" / "Runner" / "Assets.xcassets" / "AppIcon.appiconset"
    fl_set.mkdir(parents=True)
    (fl_set / "Icon-1024.png").write_bytes(_make_test_rgba_png(128, 128))
    assert flutter_ios_builder.discover_flutter_ios_icon(fl_proj) == fl_set

    # Godot project.godot config/icon="res://icon.webp"
    gd_proj = tmp_path / "gd_app"
    gd_proj.mkdir()
    (gd_proj / "icon.webp").write_bytes(b"RIFFxxxxWEBP")
    (gd_proj / "project.godot").write_text('[application]\nconfig/icon="res://icon.webp"\n', encoding="utf-8", newline="\n")
    assert godot_apple_builder.discover_godot_ios_icon(gd_proj) == (gd_proj / "icon.webp").resolve()

    # Expo app.json expo.icon
    ex_proj = tmp_path / "ex_app"
    (ex_proj / "assets").mkdir(parents=True)
    (ex_proj / "assets" / "icon.png").write_bytes(_make_test_rgba_png(128, 128))
    (ex_proj / "app.json").write_text(json.dumps({"expo": {"icon": "./assets/icon.png"}}), encoding="utf-8", newline="\n")
    assert rn_expo_ios_builder.discover_rn_expo_ios_icon(ex_proj) == (ex_proj / "assets" / "icon.png").resolve()

    # Tauri fallback src-tauri/icons/icon.png
    ta_proj = tmp_path / "ta_app"
    (ta_proj / "src-tauri" / "icons").mkdir(parents=True)
    (ta_proj / "src-tauri" / "Cargo.toml").write_text('[package]\nname = "demo"\nversion = "1.0.0"\n', encoding="utf-8", newline="\n")
    (ta_proj / "src-tauri" / "icons" / "icon.png").write_bytes(_make_test_rgba_png(128, 128))
    cfg = tauri_ios_builder.parse_tauri_config(ta_proj)
    assert cfg.icon_path == (ta_proj / "src-tauri" / "icons" / "icon.png").resolve()
