# SPDX-License-Identifier: Apache-2.0
"""Unit tests for v1.5.0 Swift 100% macro server, 5-OS Apple SDK synthesis,
Storyboard/XIB LaunchScreen bridge, SwiftPM packaging, and pure-Python dyld/.tbd v4 extraction.
"""

from __future__ import annotations

import io
import json
import struct
from pathlib import Path

import pytest

from src import dyld_tbd_extractor as tbd_ext
from src import export_env, fetch_apple_clt, ld64_wrapper, setup_tools, verify_artifacts
from src import swift_macro_plugin_server as macro_srv
from src import synthesize_ios_sdk as synth
from src import xcassets_compiler, xcodeproj_builder


def test_macro_server_entry_environment_transaction_and_focused() -> None:
    peers, diags = macro_srv.expand_entry_macro(
        macro_role="peer",
        decl_source='@Entry public var accentTheme: String = "Cobalt"',
        parent_source="extension EnvironmentValues { @Entry public var accentTheme: String = \"Cobalt\" }",
    )
    assert not diags
    assert len(peers) == 1
    assert "__Key_accentTheme: SwiftUICore.EnvironmentKey" in peers[0]
    assert 'static var defaultValue: String { "Cobalt" }' in peers[0]

    accessors, diags2 = macro_srv.expand_entry_macro(
        macro_role="accessor",
        decl_source='@Entry public var accentTheme: String = "Cobalt"',
        parent_source="extension EnvironmentValues {}",
    )
    assert not diags2
    assert accessors == [
        "get { self[__Key_accentTheme.self] }",
        "set { self[__Key_accentTheme.self] = newValue }",
    ]

    tx_peers, _ = macro_srv.expand_entry_macro(
        macro_role="peer",
        decl_source="@Entry var customSpring: Bool = true",
        parent_source="extension Transaction {}",
    )
    assert "SwiftUICore.TransactionKey" in tx_peers[0]

    foc_peers, _ = macro_srv.expand_entry_macro(
        macro_role="peer",
        decl_source="@Entry var activeDocument: String?",
        parent_source="extension FocusedValues {}",
    )
    assert "SwiftUI.FocusedValueKey" in foc_peers[0]
    assert "typealias Value = String" in foc_peers[0]


def test_macro_server_animatable_zero_one_multi_and_ignored() -> None:
    src = """
    @Animatable
    public struct WaveView: View {
        var phase: Double
        var amplitude: CGFloat
        var frequency: Double
        @AnimatableIgnored var title: String = "wave"
        var body: some View { EmptyView() }
    }
    """
    ext_srcs, diags = macro_srv.expand_animatable_macro(
        macro_role="extension",
        decl_source=src,
        extended_type_source="WaveView",
    )
    assert not diags
    assert ext_srcs == ["extension WaveView: SwiftUICore.Animatable {}"]

    mem_srcs, diags2 = macro_srv.expand_animatable_macro(
        macro_role="member",
        decl_source=src,
    )
    assert not diags2
    assert len(mem_srcs) == 1
    member = mem_srcs[0]
    assert "public var animatableData: SwiftUICore.AnimatablePair<Double, SwiftUICore.AnimatablePair<CGFloat, Double>>" in member
    assert "phase = newValue.first" in member
    assert "amplitude = newValue.second.first" in member
    assert "frequency = newValue.second.second" in member
    assert "title" not in member


def test_macro_server_stdio_wire_framing_and_darwin_foundation_rewrite(monkeypatch: pytest.MonkeyPatch) -> None:
    assert (
        macro_srv.rewrite_foundation_essentials_for_darwin(
            "FoundationEssentials.Predicate<T>({ PredicateExpressions.FoundationEssentials::build_Equal(a, b) })"
        )
        == "Foundation.Predicate<T>({ PredicateExpressions.Foundation::build_Equal(a, b) })"
    )

    messages = [
        {"getCapability": {"capability": {"protocolVersion": 8}}},
        {
            "expandFreestandingMacro": {
                "macro": {"moduleName": "PreviewsMacros", "typeName": "SwiftUIView", "name": "Preview"},
                "macroRole": "declaration",
                "discriminator": "$s_test",
                "syntax": {"kind": "declaration", "source": '#Preview { Text("Hi") }', "location": {}},
            }
        },
        {
            "expandAttachedMacro": {
                "macro": {"moduleName": "PreviewsMacros", "typeName": "Previewable", "name": "Previewable"},
                "macroRole": "peer",
                "discriminator": "$s_prev",
                "customAttributeSyntax": {"kind": "attribute", "source": "@Previewable", "location": {}},
                "declSyntax": {"kind": "declaration", "source": "@State var count = 0", "location": {}},
            }
        },
    ]
    in_buf = io.BytesIO()
    for m in messages:
        raw = json.dumps(m).encode("utf-8")
        in_buf.write(struct.pack("<Q", len(raw)) + raw)
    in_buf.seek(0)
    out_buf = io.BytesIO()

    class _FakeStdStream:
        def __init__(self, bio: io.BytesIO) -> None:
            self.buffer = bio

    monkeypatch.setattr(macro_srv.sys, "stdin", _FakeStdStream(in_buf))
    monkeypatch.setattr(macro_srv.sys, "stdout", _FakeStdStream(out_buf))
    assert macro_srv.serve_stdio({}) == 0

    out_buf.seek(0)
    decoded: list[dict[str, object]] = []
    while True:
        hdr = out_buf.read(8)
        if not hdr:
            break
        ln = struct.unpack("<Q", hdr)[0]
        decoded.append(json.loads(out_buf.read(ln).decode("utf-8")))

    assert len(decoded) == 3
    assert decoded[0] == {"getCapabilityResult": {"capability": {"protocolVersion": 8}}}
    assert decoded[1] == {"expandMacroResult": {"expandedSource": "", "diagnostics": []}}
    assert decoded[2] == {"expandAttachedMacroResult": {"expandedSources": [], "diagnostics": []}}


def test_multi_os_sdk_synthesis_watchos_tvos_visionos(tmp_path: Path) -> None:
    mac_sdk = tmp_path / "MacOSX27.3.sdk"
    (mac_sdk / "System/Library/Frameworks/Foundation.framework/Modules/Foundation.swiftmodule").mkdir(parents=True)
    (mac_sdk / "usr/include").mkdir(parents=True)
    (mac_sdk / "usr/lib").mkdir(parents=True)
    (mac_sdk / "SDKSettings.json").write_text('{"Version":"27.3"}', encoding="utf-8")
    (mac_sdk / "usr/lib/libSystem.B.tbd").write_text(
        "--- !tapi-tbd\ntbd-version: 4\ntargets: [ arm64-macos, x86_64-macos ]\n"
        "install-name: '/usr/lib/libSystem.B.dylib'\n...\n",
        encoding="utf-8",
    )
    (
        mac_sdk
        / "System/Library/Frameworks/Foundation.framework/Modules/Foundation.swiftmodule/arm64e-apple-macos.swiftinterface"
    ).write_text(
        "// swift-module-flags: -target arm64e-apple-macos27.3 -O\n"
        "@available(macOS 14.0, *)\n"
        "public struct DemoType {}\n",
        encoding="utf-8",
    )

    staged = fetch_apple_clt.stage_sdk(
        tmp_path / "work",
        local_sdk_path=str(mac_sdk),
        enable_all_apple_sdks=True,
    )
    assert staged.iphoneos_sdk_path and staged.iphoneos_sdk_path.is_dir()
    assert staged.watchos_sdk_path and staged.watchos_sdk_path.name == "WatchOS.sdk"
    assert staged.appletvos_sdk_path and staged.appletvos_sdk_path.name == "AppleTVOS.sdk"
    assert staged.xros_sdk_path and staged.xros_sdk_path.name == "XROS.sdk"

    watch_settings = json.loads((staged.watchos_sdk_path / "SDKSettings.json").read_text(encoding="utf-8"))
    assert watch_settings["SupportedTargets"]["watchos"]["LLVMTargetTripleSys"] == "watchos"
    watch_tbd = (staged.watchos_sdk_path / "usr/lib/libSystem.B.tbd").read_text(encoding="utf-8")
    assert "arm64-watchos" in watch_tbd
    assert "arm64-tvos" in watch_tbd
    assert "arm64-xros" in watch_tbd

    xr_iface = (
        staged.xros_sdk_path
        / "System/Library/Frameworks/Foundation.framework/Modules/Foundation.swiftmodule/arm64-apple-xros.swiftinterface"
    ).read_text(encoding="utf-8")
    assert "-target arm64-apple-xros27.3" in xr_iface
    assert "visionOS 1.0" in xr_iface

    exported = export_env.export_toolchain_env(
        work_dir=tmp_path / "env",
        staged=staged,
        write_github_files=False,
    )
    for wrapper_name in (
        "watchos-arm64-clang",
        "watchos-sim-arm64-clang",
        "tvos-arm64-clang",
        "visionos-arm64-clang",
    ):
        assert wrapper_name in exported.wrappers
        assert exported.wrappers[wrapper_name].is_file()

    assert ld64_wrapper.detect_target_platform(["-watchos_version_min", "10.0"]) == "watchos"
    assert ld64_wrapper.detect_target_platform(["-tvos_version_min", "17.0"]) == "tvos"
    assert ld64_wrapper.detect_target_platform(["-xros_version_min", "2.0"]) == "xros"


def test_storyboard_launchscreen_bridge(tmp_path: Path) -> None:
    sb = tmp_path / "LaunchScreen.storyboard"
    sb.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
<document type="com.apple.InterfaceBuilder3.CocoaTouch.Storyboard.XIB" version="3.0" launchScreen="YES">
  <scenes>
    <scene sceneID="s1">
      <objects>
        <viewController id="vc1">
          <view key="view" id="v1">
            <subviews>
              <imageView image="BrandSplash" id="img1"/>
              <navigationBar id="nav1"/>
            </subviews>
            <viewLayoutGuide key="safeArea" id="sa1"/>
            <color key="backgroundColor" red="0.10" green="0.20" blue="0.40" alpha="1"/>
          </view>
        </viewController>
      </objects>
    </scene>
  </scenes>
</document>
""",
        encoding="utf-8",
    )
    res_out = tmp_path / "res"
    info = xcassets_compiler.compile_storyboard_or_xib(sb, res_out)
    assert info["is_launch_screen"] is True
    ui_ls = info["ui_launch_screen"]
    assert ui_ls["UIImageName"] == "BrandSplash"
    assert ui_ls["UIImageRespectsSafeAreaInsets"] is True
    assert "UINavigationBar" in ui_ls
    assert (res_out / "__AppleCrossLaunchBG_LaunchScreen.png").is_file()

    plist = xcodeproj_builder.synthesize_info_plist(
        settings={"INFOPLIST_KEY_UILaunchStoryboardName": "LaunchScreen"},
        platform="ios",
        app_name="Demo",
        bundle_id="com.example.demo",
        version="1",
        short_version="1.0",
        deployment_target="17.0",
        project_root=tmp_path,
        launch_screen_dict=ui_ls,
    )
    assert plist["UILaunchScreen"]["UIImageName"] == "BrandSplash"
    assert "UILaunchStoryboardName" not in plist


def test_dyld_shared_cache_and_macho_tbd_v4_extractor(tmp_path: Path) -> None:
    # Build a synthetic minimal dyld_v1 arm64e shared cache containing one embedded Mach-O dylib with export trie
    # Export trie encoding: root -> "_ARSessionRun" (flags=0x00, addr=0x100)
    # Root terminal size=0, child_count=1, edge="_ARSessionRun\0", child_off=17 -> node at 17: term_size=2, flags=0, off=0x10, child_count=0
    edge = b"_ARSessionRun\x00"
    child_off = 1 + 1 + len(edge) + 1
    trie = bytes([0, 1]) + edge + bytes([child_off, 2, 0x00, 0x10, 0])

    # Build minimal thin 64-bit Mach-O dylib header at cache file offset 0x200, trie at 0x300
    install_str = b"/System/Library/Frameworks/ARKit.framework/ARKit\x00"
    id_cmd_sz = (24 + len(install_str) + 7) & ~7
    id_cmd = struct.pack("<IIIIII", tbd_ext.LC_ID_DYLIB, id_cmd_sz, 24, 0, 0x00020000, 0x00010000) + install_str.ljust(id_cmd_sz - 24, b"\x00")
    bv_cmd = struct.pack("<IIIIII", tbd_ext.LC_BUILD_VERSION, 24, 2, 0x00110000, 0x00110000, 0)
    trie_cmd = struct.pack("<IIII", tbd_ext.LC_DYLD_EXPORTS_TRIE, 16, 0x300, len(trie))
    cmds = id_cmd + bv_cmd + trie_cmd
    macho_hdr = struct.pack(
        "<IIIIIIII",
        tbd_ext.MH_MAGIC_64,
        tbd_ext.CPU_TYPE_ARM64,
        tbd_ext.CPU_SUBTYPE_ARM64E,
        6,  # MH_DYLIB
        3,
        len(cmds),
        0,
        0,
    ) + cmds

    cache_blob = bytearray(0x400)
    cache_blob[0:16] = b"dyld_v1  arm64e\x00"
    # mappingOffset=0x40, mappingCount=1, imagesOffsetOld=0x80, imagesCountOld=1
    struct.pack_into("<IIII", cache_blob, 16, 0x40, 1, 0x80, 1)
    base_vm = 0x180000000
    struct.pack_into("<QQQII", cache_blob, 0x40, base_vm, 0x400, 0, 7, 5)
    path_off = 0xC0
    cache_blob[path_off : path_off + len(install_str)] = install_str
    struct.pack_into("<QQQII", cache_blob, 0x80, base_vm + 0x200, 0, 0, path_off, 0)
    cache_blob[0x200 : 0x200 + len(macho_hdr)] = macho_hdr
    cache_blob[0x300 : 0x300 + len(trie)] = trie

    cache_file = tmp_path / "dyld_shared_cache_arm64e"
    cache_file.write_bytes(bytes(cache_blob))

    out_sdk = tmp_path / "sdk_out"
    written = tbd_ext.extract_tbds_from_dyld_shared_cache(
        cache_file,
        out_sdk,
        frameworks=["ARKit"],
        extra_targets=["arm64-ios-simulator"],
    )
    tbd_path = out_sdk / "System/Library/Frameworks/ARKit.framework/ARKit.tbd"
    assert written["/System/Library/Frameworks/ARKit.framework/ARKit"] == tbd_path
    tbd_txt = tbd_path.read_text(encoding="utf-8")
    assert "tbd-version:     4" in tbd_txt
    assert "arm64-ios" in tbd_txt
    assert "arm64e-ios" in tbd_txt
    assert "arm64-ios-simulator" in tbd_txt
    assert "_ARSessionRun" in tbd_txt

    # Verify retag_macho_or_ar_platform updates LC_BUILD_VERSION to watchOS (4) & visionOS (11)
    retagged_watch = tbd_ext.retag_macho_or_ar_platform(
        bytes(macho_hdr), target_platform="watchos", minos_version="10.0", sdk_version="27.3"
    )
    res_watch = verify_artifacts.verify_macho(
        _write_bytes(tmp_path / "watch.dylib", retagged_watch),
        expected_platform=verify_artifacts.PLATFORM_WATCHOS,
        require_code_signature=False,
    )
    assert res_watch.slices[0].build_platform == verify_artifacts.PLATFORM_WATCHOS
    assert res_watch.slices[0].minos == (10, 0, 0)

    retagged_xr = tbd_ext.retag_macho_or_ar_platform(
        bytes(macho_hdr), target_platform="xros", minos_version="2.0", sdk_version="27.3"
    )
    res_xr = verify_artifacts.verify_macho(
        _write_bytes(tmp_path / "xr.dylib", retagged_xr),
        expected_platform=verify_artifacts.PLATFORM_XROS,
        require_code_signature=False,
    )
    assert res_xr.slices[0].build_platform == verify_artifacts.PLATFORM_XROS


def _write_bytes(p: Path, b: bytes) -> Path:
    p.write_bytes(b)
    return p
