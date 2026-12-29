from __future__ import annotations

import stat
import zipfile
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src import synthesize_ios_sdk, swiftpm_dep_builder


def test_schema_version_39() -> None:
    assert synthesize_ios_sdk._SYNTHESIS_SCHEMA_VERSION == 39


def test_originally_defined_in_pairs_explicit_os_availability() -> None:
    src = """@available(iOS 15.0, macOS 12.0, tvOS 15.0, watchOS 8.0, *)
@_originallyDefinedIn(module: "SwiftUI", iOS 18.0)
@_originallyDefinedIn(module: "SwiftUI", macOS 15.0)
public struct ValidMovedType {}

@available(iOS 15.0, macOS 12.0, *)
@_originallyDefinedIn(module: "SwiftUI", iOS 18.0)
@_originallyDefinedIn(module: "SwiftUI", macOS 15.0)
extension Text {}
"""
    tv_out = "\n".join(synthesize_ios_sdk._ensure_originally_defined_in_for_os(src.splitlines(), avail_os="tvOS"))
    assert '@_originallyDefinedIn(module: "SwiftUI", tvOS 18.0)' in tv_out
    xr_out = "\n".join(synthesize_ios_sdk._ensure_originally_defined_in_for_os(src.splitlines(), avail_os="visionOS"))
    assert "visionOS 1.0, *)" in xr_out
    assert '@_originallyDefinedIn(module: "SwiftUI", visionOS 2.0)' in xr_out


def test_avcapture_event_stripped_from_embedded_avkit_swiftui() -> None:
    sample = """// swift-interface-format-version: 1.0
import SwiftUICore
import AVKit
extension SwiftUICore::View {
  @available(iOS 17.2, *)
  @_Concurrency::MainActor public func onCameraCaptureEvent(isEnabled: Swift::Bool = true, action: @escaping (AVKit::AVCaptureEvent) -> Swift::Void) -> some SwiftUICore::View
}
"""
    out = synthesize_ios_sdk.rewrite_swiftinterface_for_ios(
        sample,
        out_arch="arm64",
        ios_version="27.2",
        simulator=False,
        min_ios_version="17.0",
        llvm_sys="tvos",
        avail_os="tvOS",
        fw_stem="_AVKit_SwiftUI",
    )
    assert "AVCaptureEvent" not in out


def test_zip_symlink_extraction_respects_flat_sdk_mode(tmp_path: Path, monkeypatch) -> None:
    zpath = tmp_path / "sample.xcframework.zip"
    with zipfile.ZipFile(zpath, "w") as zf:
        zf.writestr("Sample.xcframework/macos-arm64_x86_64/Sample.framework/Versions/A/Sample", b"MACH_O_STUB")
        zi = zipfile.ZipInfo("Sample.xcframework/macos-arm64_x86_64/Sample.framework/Versions/Current")
        zi.create_system = 3
        zi.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(zi, "A")
        zi2 = zipfile.ZipInfo("Sample.xcframework/macos-arm64_x86_64/Sample.framework/Sample")
        zi2.create_system = 3
        zi2.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(zi2, "Versions/Current/Sample")

    flat_out = tmp_path / "flat_extract"
    monkeypatch.setenv("APPLE_CROSS_FLAT_SDK", "1")
    swiftpm_dep_builder._extract_zip_preserving_symlinks(zpath, flat_out)
    symlinks = [p for p in flat_out.rglob("*") if p.is_symlink()]
    assert symlinks == []
    assert (flat_out / "Sample.xcframework/macos-arm64_x86_64/Sample.framework/Sample").read_bytes() == b"MACH_O_STUB"


def test_opengles_tbd_exports_es2_and_es3_symbols() -> None:
    tbd = synthesize_ios_sdk._render_clean_opengles_tbd()
    for sym in ("_glBindTexture", "_glCreateShader", "_glGenVertexArrays", "_glBindVertexArrayOES"):
        assert sym in tbd


def test_visionos_swiftui_spatial_overlay_is_frozen_and_complete() -> None:
    sample = "// swift-interface-format-version: 1.0\nimport SwiftUICore\nimport Spatial\n"
    out = synthesize_ios_sdk.rewrite_swiftinterface_for_ios(
        sample,
        out_arch="arm64",
        ios_version="27.3",
        simulator=False,
        min_ios_version="2.0",
        llvm_sys="xros",
        avail_os="visionOS",
        fw_stem="SwiftUI",
    )
    for required in (
        "@frozen public struct UnitPoint3D",
        "@frozen public struct PreviewWindowStyle",
        "@frozen public struct VolumetricWindowStyle",
        "@frozen public struct GlassBackgroundDisplayMode",
        "@frozen public struct RotateGesture3D",
        "@frozen public struct MagnifyGesture3D",
        "func rotation3DEffect(_ rotation: Spatial.Rotation3D",
        "func scaleEffect(x: CoreFoundation.CGFloat",
    ):
        assert required in out


def test_visionos_realitykit_swiftui_overlay_exposes_reality_view_content() -> None:
    sample = "// swift-interface-format-version: 1.0\npublic import RealityFoundation\npublic import SwiftUI\n"
    out = synthesize_ios_sdk.rewrite_swiftinterface_for_ios(
        sample,
        out_arch="arm64",
        ios_version="27.3",
        simulator=False,
        min_ios_version="2.0",
        llvm_sys="xros",
        avail_os="visionOS",
        fw_stem="_RealityKit_SwiftUI",
    )
    assert "public struct RealityViewContent" in out
    assert "RealityViewContent.Body<P>" in out
    assert len(synthesize_ios_sdk._VISIONOS_REALITYVIEW_TBD_SYMBOLS) >= 50
    assert len(synthesize_ios_sdk._VISIONOS_SWIFTUI_TBD_SYMBOLS) >= 50


def test_ensure_builtin_macro_plugin_flags_self_heals_missing_launcher(tmp_path: Path) -> None:
    from src import setup_tools

    fake_swift_root = tmp_path / "swift"
    (fake_swift_root / "usr/bin").mkdir(parents=True)
    real_swiftc = fake_swift_root / "usr/bin/swiftc"
    real_swiftc.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    real_swiftc.chmod(0o755)

    missing_plugin = tmp_path / "work/swift-macro-plugin/apple-cross-macro-plugin"
    wrapper = tmp_path / "visionos-arm64-swiftc"
    wrapper.write_text(
        f"#!/usr/bin/env bash\n"
        f"EXTRA=(-Xfrontend -load-resolved-plugin -Xfrontend '#{missing_plugin}#PreviewsMacros')\n"
        f"exec {real_swiftc} \"$@\"\n",
        encoding="utf-8",
    )
    wrapper.chmod(0o755)

    flags = setup_tools.ensure_builtin_macro_plugin_flags(tmp_path / "other_work", wrapper)
    assert flags == []
    assert missing_plugin.is_file()
