from __future__ import annotations

import json
import plistlib
from pathlib import Path

from src import swiftpm_dep_builder, synthesize_ios_sdk, xcframework_resolver, xcodeproj_builder


def _write_dummy_archive(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Minimal `!<arch>\n` header recognized by classify_apple_binary as "static"
    path.write_bytes(b"!<arch>\n")


def test_xcframework_resolver_skips_maccatalyst_when_targeting_ios(tmp_path: Path) -> None:
    xcfw = tmp_path / "libdatachannel.xcframework"
    _write_dummy_archive(xcfw / "ios-arm64_x86_64-maccatalyst" / "libdatachannel.a")
    _write_dummy_archive(xcfw / "ios-arm64" / "libdatachannel.a")
    _write_dummy_archive(xcfw / "ios-arm64_x86_64-simulator" / "libdatachannel.a")

    info = {
        "CFBundlePackageType": "XFWK",
        "XCFrameworkFormatVersion": "1.0",
        "AvailableLibraries": [
            {
                "LibraryIdentifier": "ios-arm64_x86_64-maccatalyst",
                "LibraryPath": "libdatachannel.a",
                "HeadersPath": "Headers",
                "SupportedArchitectures": ["arm64", "x86_64"],
                "SupportedPlatform": "ios",
                "SupportedPlatformVariant": "maccatalyst",
            },
            {
                "LibraryIdentifier": "ios-arm64",
                "LibraryPath": "libdatachannel.a",
                "HeadersPath": "Headers",
                "SupportedArchitectures": ["arm64"],
                "SupportedPlatform": "ios",
            },
            {
                "LibraryIdentifier": "ios-arm64_x86_64-simulator",
                "LibraryPath": "libdatachannel.a",
                "HeadersPath": "Headers",
                "SupportedArchitectures": ["arm64", "x86_64"],
                "SupportedPlatform": "ios",
                "SupportedPlatformVariant": "simulator",
            },
        ],
    }
    (xcfw / "Info.plist").write_bytes(plistlib.dumps(info))

    ios_slice = xcframework_resolver.resolve_xcframework_slice(xcfw, platform="ios", arch="arm64", simulator=False)
    assert ios_slice.library_id == "ios-arm64"
    assert ios_slice.supported_variant == ""

    cat_slice = xcframework_resolver.resolve_xcframework_slice(xcfw, platform="maccatalyst", arch="arm64", simulator=False)
    assert cat_slice.library_id == "ios-arm64_x86_64-maccatalyst"
    assert cat_slice.supported_variant == "maccatalyst"

    sim_slice = xcframework_resolver.resolve_xcframework_slice(xcfw, platform="ios", arch="arm64", simulator=True)
    assert sim_slice.library_id == "ios-arm64_x86_64-simulator"


def test_xcodeproj_synchronized_root_groups_and_xcconfig_includes(tmp_path: Path) -> None:
    src_dir = tmp_path / "App"
    (src_dir / "Views").mkdir(parents=True)
    (src_dir / "AppMain.swift").write_text("import SwiftUI\n", encoding="utf-8")
    (src_dir / "Views" / "HomeView.swift").write_text("import SwiftUI\n", encoding="utf-8")
    (src_dir / "Views" / "ExcludedOnlyWatch.swift").write_text("import SwiftUI\n", encoding="utf-8")
    (src_dir / "Info.plist").write_text("<plist/>", encoding="utf-8")
    (src_dir / "App.entitlements").write_text("<plist/>", encoding="utf-8")

    objects = {
        "GRP1": {
            "isa": "PBXFileSystemSynchronizedRootGroup",
            "path": "App",
            "exceptions": ["EXC1"],
        },
        "EXC1": {
            "isa": "PBXFileSystemSynchronizedBuildFileExceptionSet",
            "target": "TGT1",
            "membershipExceptions": ["Views/ExcludedOnlyWatch.swift"],
        },
    }
    target_obj = {
        "isa": "PBXNativeTarget",
        "fileSystemSynchronizedGroups": ["GRP1"],
    }
    objects["TGT1"] = target_obj
    collected = xcodeproj_builder._collect_synchronized_files(objects, target_obj, tmp_path)
    rel_names = sorted(p.relative_to(tmp_path).as_posix() for p in collected)
    assert "App/AppMain.swift" in rel_names
    assert "App/Views/HomeView.swift" in rel_names
    assert "App/Views/ExcludedOnlyWatch.swift" not in rel_names

    cfg_dir = tmp_path / "Config"
    cfg_dir.mkdir()
    (cfg_dir / "Base.xcconfig").write_text(
        "BASE_BUNDLE_ID = org.example.stream\nMARKETING_VERSION = 41.3.0\n",
        encoding="utf-8",
    )
    app_cfg = cfg_dir / "App.xcconfig"
    app_cfg.write_text(
        '#include "Base.xcconfig"\n'
        '#include? "OptionalMissing.xcconfig"\n'
        "PRODUCT_BUNDLE_IDENTIFIER = $(BASE_BUNDLE_ID).app\n"
        "OTHER_LDFLAGS[sdk=iphoneos*] = -ObjC\n"
        "OTHER_LDFLAGS[sdk=macosx*] = -framework Cocoa\n",
        encoding="utf-8",
    )
    parsed = xcodeproj_builder.parse_xcconfig(app_cfg, platform="ios", configuration="Release", project_root=tmp_path)
    assert parsed["MARKETING_VERSION"] == "41.3.0"
    assert xcodeproj_builder.expand_build_setting(parsed["PRODUCT_BUNDLE_IDENTIFIER"], parsed) == "org.example.stream.app"
    assert parsed["OTHER_LDFLAGS"] == "-ObjC"


def test_swiftpm_dep_builder_pins_and_bundle_module_accessor(tmp_path: Path) -> None:
    xproj = tmp_path / "Demo.xcodeproj"
    pins_dir = xproj / "project.xcworkspace" / "xcshareddata" / "swiftpm"
    pins_dir.mkdir(parents=True)
    (pins_dir / "Package.resolved").write_text(
        json.dumps(
            {
                "version": 3,
                "pins": [
                    {
                        "identity": "swift-collections",
                        "kind": "remoteSourceControl",
                        "location": "https://github.com/apple/swift-collections.git",
                        "state": {"revision": "9bf03ff58ce34478e66aaee630e491823326fd06", "version": "1.1.4"},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    pins = swiftpm_dep_builder._load_package_resolved_pins(xproj, tmp_path)
    assert "swift-collections" in pins
    assert pins["swift-collections"]["rev"] == "9bf03ff58ce34478e66aaee630e491823326fd06"

    accessor = swiftpm_dep_builder._synthesize_bundle_module_swift("MetalPetal", "MetalPetal")
    assert 'let bundleName = "MetalPetal_MetalPetal"' in accessor
    assert "static let module: Bundle" in accessor


def test_clean_room_devicediscoveryui_watchkit_and_watchos_overlays(tmp_path: Path) -> None:
    ios_sdk = tmp_path / "iPhoneOS.sdk"
    synthesize_ios_sdk._inject_devicediscoveryui_stub(ios_sdk, llvm_sys="ios", ios_version="26.0", is_sim=False)
    ddui_iface = (
        ios_sdk
        / "System/Library/Frameworks/DeviceDiscoveryUI.framework/Modules/DeviceDiscoveryUI.swiftmodule/arm64-apple-ios.swiftinterface"
    )
    assert ddui_iface.is_file()
    ddui_txt = ddui_iface.read_text(encoding="utf-8")
    assert "public struct DevicePicker" in ddui_txt
    assert "public struct DevicePairingView" in ddui_txt

    watch_sdk = tmp_path / "WatchOS.sdk"
    (watch_sdk / "usr/include").mkdir(parents=True)
    (watch_sdk / "usr/include/AvailabilityInternal.h").write_text("/* watchos,unavailable */\n", encoding="utf-8")
    wcs_dir = watch_sdk / "System/Library/Frameworks/WatchConnectivity.framework/Headers"
    wcs_dir.mkdir(parents=True)
    (wcs_dir / "WCSession.h").write_text(
        "@protocol WCSessionDelegate <NSObject>\n"
        "- (void)sessionDidBecomeInactive:(WCSession *)session __IOS_AVAILABLE(9.3) __WATCHOS_UNAVAILABLE;\n"
        "- (void)sessionDidDeactivate:(WCSession *)session __IOS_AVAILABLE(9.3) __WATCHOS_UNAVAILABLE;\n"
        "@end\n",
        encoding="utf-8",
    )
    avkit_ci = watch_sdk / "System/Library/Frameworks/AVKit.framework/Versions/A/Modules/AVKit.swiftcrossimport"
    avkit_ci.mkdir(parents=True)
    (avkit_ci / "SwiftUI.swiftoverlay").write_text("%YAML 1.2\n", encoding="utf-8")

    synthesize_ios_sdk._inject_watchkit_stub(watch_sdk, llvm_sys="watchos")
    synthesize_ios_sdk._relax_watchos_c_unavailability(watch_sdk)
    synthesize_ios_sdk._prune_macos_only_frameworks(watch_sdk, llvm_sys="watchos")

    assert (watch_sdk / "System/Library/Frameworks/WatchKit.framework/Headers/WatchKit.h").is_file()
    assert "WKInterfaceDevice" in (
        watch_sdk / "System/Library/Frameworks/WatchKit.framework/Headers/WatchKit.h"
    ).read_text(encoding="utf-8")
    assert "@optional\n- (void)sessionDidBecomeInactive:" in (wcs_dir / "WCSession.h").read_text(encoding="utf-8")
    assert not avkit_ci.exists()

    sui_watch = synthesize_ios_sdk.rewrite_swiftinterface_for_ios(
        "// swift-interface-format-version: 1.0\n"
        "// swift-module-flags: -target arm64-apple-ios26.0-macabi -module-name SwiftUI\n"
        "import Swift\n"
        "public struct ToolbarItemPlacement {\n"
        "  public static var topBarLeading: ToolbarItemPlacement { get { .navigationBarLeading } }\n"
        "}\n",
        out_arch="arm64",
        ios_version="11.0",
        llvm_sys="watchos",
        avail_os="watchOS",
        fw_stem="SwiftUI",
    )
    assert "@_exported import WatchKit" in sui_watch
    assert ".navigationBarLeading" not in sui_watch

    mk_sui_watch = synthesize_ios_sdk.rewrite_swiftinterface_for_ios(
        "// swift-interface-format-version: 1.0\n"
        "// swift-module-flags: -target arm64-apple-ios26.0-macabi -module-name _MapKit_SwiftUI\n"
        "import Swift\n"
        "@available(iOS 17.0, *)\n"
        "@available(watchOS, unavailable)\n"
        "public struct LookAroundPreview {\n"
        "  public init(badge: MKLookAroundBadgePosition)\n"
        "}\n"
        "public struct MapFeature {}\n",
        out_arch="arm64",
        ios_version="11.0",
        llvm_sys="watchos",
        avail_os="watchOS",
        fw_stem="_MapKit_SwiftUI",
    )
    assert "LookAroundPreview" not in mk_sui_watch
    assert "public struct MapFeature" in mk_sui_watch
