# SPDX-License-Identifier: Apache-2.0
"""Unit tests for v1.3.0 zero-secret pure SwiftUI & .xcodeproj direct build engine."""

from __future__ import annotations

import io
import json
import os
import plistlib
import struct
import sys
import tarfile
import zlib
from pathlib import Path

import pytest

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from src import icns_gen, setup_tools, synthesize_ios_sdk as synth
from src import xcassets_compiler as xca
from src import xcodeproj_builder as xcb


def _make_png_bytes(w: int, h: int, rgb: bytes = b"\x20\x60\xd0") -> bytes:
    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    raw = (b"\x00" + (rgb * w)) * h
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


def test_rewrite_swiftinterface_macabi_and_macos_targets() -> None:
    macabi_iface = (
        "// swift-interface-format-version: 1.0\n"
        "// swift-module-flags: -target arm64e-apple-ios18.0-macabi -target-variant arm64e-apple-macos15.0 "
        "-target-arch-variant x1 -enable-experimental-feature AllowUnsafeAttribute "
        "-enable-experimental-feature VariadicGenerics -enable-experimental-feature NestedProtocols "
        "-enable-experimental-feature GlobalActorInferenceCutoff "
        "-enable-experimental-feature ModuleInterfaceExportAs "
        "-enable-experimental-feature NonEscapableTypes -O\n"
        "// swift-module-flags-ignorable: -enable-experimental-feature AllowUnsafeAttribute "
        "-I /System/Cryptexes/OS/System/iOSSupport/System/Library/Frameworks/WebKit.framework/Versions/A/Headers\n"
        "import Foundation\n"
    )
    out_ios = synth.rewrite_swiftinterface_for_ios(macabi_iface, out_arch="arm64", ios_version="18.2", simulator=False)
    assert "-target arm64-apple-ios18.0" in out_ios
    assert "-macabi" not in out_ios
    assert "-target-variant" not in out_ios
    assert "-target-arch-variant" not in out_ios
    assert "/System/Cryptexes/OS/" not in out_ios
    assert "/System/iOSSupport/" not in out_ios
    assert "/Versions/A/" not in out_ios
    assert "-enable-experimental-feature AllowUnsafeAttribute" in out_ios
    for unsupported in (
        "VariadicGenerics",
        "NestedProtocols",
        "GlobalActorInferenceCutoff",
        "ModuleInterfaceExportAs",
        "NonEscapableTypes",
    ):
        assert unsupported not in out_ios
    assert "-enable-experimental-feature NonescapableTypes" in out_ios
    assert "-Onone" in out_ios

    stdlib_iface = "// swift-module-flags: -target arm64-apple-ios27.3 -parse-stdlib -O\n"
    out_stdlib = synth.rewrite_swiftinterface_for_ios(stdlib_iface, out_arch="arm64", ios_version="27.3", simulator=False)
    assert "-O" in out_stdlib and "-Onone" not in out_stdlib

    out_sim = synth.rewrite_swiftinterface_for_ios(macabi_iface, out_arch="arm64", ios_version="18.2", simulator=True)
    assert "-target arm64-apple-ios18.0-simulator" in out_sim

    macos_iface = "// swift-module-flags: -target arm64e-apple-macos15.0 -O\nimport Swift\n"
    out_fallback = synth.rewrite_swiftinterface_for_ios(macos_iface, out_arch="arm64e", ios_version="18.2", simulator=False)
    assert "-target arm64e-apple-ios18.2" in out_fallback

    versionless_mac = "// swift-module-flags: -target arm64-apple-macos -O\nimport Swift\n"
    assert "-target arm64-apple-ios18.2" in synth.rewrite_swiftinterface_for_ios(
        versionless_mac, out_arch="arm64", ios_version="18.2", simulator=False
    )

    low_ios = "// swift-module-flags: -target arm64-apple-ios9.0 -O\nimport Swift\n"
    assert "-target arm64-apple-ios18.2" in synth.rewrite_swiftinterface_for_ios(
        low_ios, out_arch="arm64", ios_version="18.2", simulator=False
    )

    versionless_ios = "// swift-module-flags: -target arm64-apple-ios -O\nimport Swift\n"
    assert "-target arm64-apple-ios18.2" in synth.rewrite_swiftinterface_for_ios(
        versionless_ios, out_arch="arm64", ios_version="18.2", simulator=False
    )

    coreaudio_iface = (
        "// swift-module-flags: -target arm64-apple-ios27.3 -O\n"
        "@available(macOS 15.0, *)\n"
        "open class AudioHardwareObject : @unchecked Swift::Sendable {\n"
        "  @available(macOS 27.0, *)\n"
        "  open func latestProp() {}\n"
        "}\n"
        "@_inheritsConvenienceInitializers @available(macOS 15.0, *)\n"
        "open class AudioHardwareClock : AudioHardwareObject {\n}\n"
    )
    out_ca = synth.rewrite_swiftinterface_for_ios(
        coreaudio_iface,
        out_arch="arm64",
        ios_version="27.3",
        simulator=False,
    )
    assert "@available(macOS 15.0, iOS 18.0, *)\nopen class AudioHardwareObject" in out_ca
    assert "@available(macOS 27.0, iOS 27.0, *)\n  open func latestProp() {}" in out_ca
    assert "@_inheritsConvenienceInitializers @available(macOS 15.0, iOS 18.0, *)\nopen class AudioHardwareClock" in out_ca

    # (b) Attribute group containing @usableFromInline + @available(iOS, unavailable) and outer unavailable scope
    unavail_iface = (
        "// swift-module-flags: -target arm64e-apple-ios27.3-macabi -O\n"
        "@available(macCatalyst 16.2, *)\n"
        "@usableFromInline\n"
        "@available(iOS, unavailable)\n"
        "internal struct TraitKey {}\n"
        "@available(iOS, unavailable)\n"
        "public struct StepperStyle {\n"
        "  @available(macOS 14.0, *)\n"
        "  public func makeBody() {}\n"
        "}\n"
    )
    out_unavail = synth.rewrite_swiftinterface_for_ios(
        unavail_iface, out_arch="arm64", ios_version="27.3", simulator=False
    )
    assert "@available(macCatalyst 16.2, *)" in out_unavail
    assert "@available(macOS 14.0, *)" in out_unavail
    assert "iOS 16.2" not in out_unavail and "iOS 17.0" not in out_unavail

    # (c) Quoted message strings containing '#available(macOS 14.5, *)' must stay untouched
    msg_iface = (
        "// swift-module-flags: -target arm64e-apple-ios27.3-macabi -O\n"
        '@available(iOS 15.0, deprecated: 16.0, message: "Please specify \'#available(macOS 14.5, *)\'")\n'
        "public func oldApi() {}\n"
    )
    out_msg = synth.rewrite_swiftinterface_for_ios(
        msg_iface, out_arch="arm64", ios_version="27.3", simulator=False
    )
    assert "message: \"Please specify '#available(macOS 14.5, *)'\"" in out_msg

    # (d) Enclosing iOS 17.0 scope clamps inner macOS 13.0/14.0 members, and single-line {} does not leak
    scoped_iface = (
        "// swift-module-flags: -target arm64e-apple-ios27.3-macabi -O\n"
        "@available(iOS 17.0, macOS 13.0, *)\n"
        "public struct DialogSeverity {\n"
        "  extension Foo {}\n"
        "  @available(macOS 13.0, *)\n"
        "  public var low: Int { 0 }\n"
        "  @available(macOS 14.0, *)\n"
        "  public var high: Int { 1 }\n"
        "}\n"
    )
    out_scoped = synth.rewrite_swiftinterface_for_ios(
        scoped_iface, out_arch="arm64", ios_version="27.3", simulator=False
    )
    assert "@available(macOS 13.0, iOS 17.0, *)" in out_scoped
    assert "@available(macOS 14.0, iOS 17.0, *)" in out_scoped

    # (e) SwiftUIMacros property-wrapper macro overloads are stripped in BOTH iOS and macOS
    macro_iface = (
        "// swift-module-flags: -target arm64e-apple-ios27.3-macabi -O\n"
        "@propertyWrapper public struct State<Value> {}\n"
        "@attached(accessor, names: named(init), named(get), named(set))\n"
        '@attached(peer, names: prefixed(`_`))\n'
        'public macro State() = #externalMacro(module: "SwiftUIMacros", type: "StateMacro")\n'
        '@attached(accessor, names: named(init), named(get), named(set)) @attached(peer, names: prefixed(`_`), prefixed(__), prefixed(`$`)) public macro State<Value>(wrappedValue: Value) = #externalMacro(\n'
        '    module: "SwiftUIMacros", type: "StateMacro"\n'
        ')\n'
        "@attached(\n"
        "  accessor,\n"
        "  names: named(get)\n"
        ")\n"
        "public macro Binding() = #externalMacro(\n"
        '  module: "SwiftUIMacros",\n'
        '  type: "BindingMacro"\n'
        ")\n"
        "public macro Environment<T>()\n"
        '  = Swift.#externalMacro(module: "SwiftUIMacros", type: "EnvironmentMacro")\n'
        "public struct MacroSurvivor {}\n"
    )
    out_macro_ios = synth.rewrite_swiftinterface_for_ios(
        macro_iface, out_arch="arm64", ios_version="27.3", simulator=False
    )
    out_macro_mac = synth.rewrite_swiftinterface_for_macos(macro_iface, out_arch="arm64")
    for out_m in (out_macro_ios, out_macro_mac):
        assert "SwiftUIMacros" not in out_m
        assert "StateMacro" not in out_m
        assert "@attached(" not in out_m
        assert "names: named(get)" not in out_m
        assert "macro Binding" not in out_m
        assert "macro Environment" not in out_m
        assert "@propertyWrapper public struct State<Value> {}" in out_m
        assert "public struct MacroSurvivor {}" in out_m

    # macabi NSControl.ControlSize declarations (and preceding @available lines) must be dropped for pure iOS
    swiftui_nscontrol = (
        "// swift-module-flags: -target arm64e-apple-ios27.3-macabi -O\n"
        "extension ControlSize {\n"
        "  @available(macOS 26.0, *)\n"
        "  @available(visionOS, unavailable)\n"
        "  @available(watchOS, unavailable)\n"
        "  public init(_ nsControlSize: NSControl.ControlSize)\n"
        "}\n"
        "@available(macOS 26.0, *)\n"
        "@available(visionOS, unavailable)\n"
        "@available(watchOS, unavailable)\n"
        "extension NSControl.ControlSize {\n"
        "  public init?(_ controlSize: SwiftUICore.ControlSize)\n"
        "}\n"
        "public struct KeepMe {}\n"
    )
    out_sui = synth.rewrite_swiftinterface_for_ios(
        swiftui_nscontrol, out_arch="arm64", ios_version="27.3", simulator=False
    )
    assert "NSControl" not in out_sui
    assert "@available" not in out_sui
    assert "public struct KeepMe {}" in out_sui


def test_synthesize_ios_swiftinterfaces_and_shims_schema4(tmp_path: Path) -> None:
    mac_sdk = tmp_path / "MacOSX15.2.sdk"
    mac_sdk.mkdir(parents=True, exist_ok=True)
    (mac_sdk / "SDKSettings.json").write_text('{"Version":"15.2"}', encoding="utf-8")

    # Shared SwiftUI framework under iOSSupport with macabi swiftinterface
    su_mod = (
        mac_sdk
        / "System/iOSSupport/System/Library/Frameworks/SwiftUI.framework/Modules/SwiftUI.swiftmodule"
    )
    su_mod.mkdir(parents=True)
    (su_mod / "arm64e-apple-ios-macabi.swiftinterface").write_text(
        "// swift-module-flags: -target arm64e-apple-ios18.2-macabi -O\nimport Foundation\n",
        encoding="utf-8",
    )
    (su_mod / "arm64-apple-ios.private.swiftinterface").write_text(
        "// swift-module-flags: -target arm64-apple-ios18.2 -O\nimport Foundation\n",
        encoding="utf-8",
    )

    # macOS-only AppKit must NOT get synthesized into iOS
    ak_mod = mac_sdk / "System/Library/Frameworks/AppKit.framework/Modules/AppKit.swiftmodule"
    ak_mod.mkdir(parents=True)
    (ak_mod / "arm64e-apple-macos.swiftinterface").write_text(
        "// swift-module-flags: -target arm64e-apple-macos15.2 -O\n",
        encoding="utf-8",
    )

    # CLT runtime shims + usr/lib/swift/Swift.swiftmodule
    rt_swift = tmp_path / "clt-runtime/usr/lib/swift"
    (rt_swift / "shims").mkdir(parents=True)
    (rt_swift / "shims/SwiftStddef.h").write_text("// shim\n", encoding="utf-8")
    (rt_swift / "Swift.swiftmodule").mkdir(parents=True)
    (rt_swift / "Swift.swiftmodule/arm64e-apple-macos.swiftinterface").write_text(
        "// swift-module-flags: -target arm64e-apple-macos15.2 -O\n",
        encoding="utf-8",
    )
    (rt_swift / "CoreAudio.swiftmodule").mkdir(parents=True)
    (rt_swift / "CoreAudio.swiftmodule/arm64-apple-ios.swiftinterface").write_text(
        "// swift-module-flags: -target arm64-apple-ios9.0 -O\n",
        encoding="utf-8",
    )

    ios_sdk, sim_sdk = synth.synthesize_ios_sdks(
        mac_sdk,
        tmp_path / "synthesized",
        ios_deployment_target="17.0",
        runtime_swift_root=rt_swift,
    )
    assert (ios_sdk / "usr/lib/swift/shims/SwiftStddef.h").exists()
    su_mod_out = ios_sdk / "System/Library/Frameworks/SwiftUI.framework/Modules/SwiftUI.swiftmodule"
    su_arm64 = su_mod_out / "arm64-apple-ios.swiftinterface"
    assert su_arm64.is_file()
    assert "-target arm64-apple-ios18.2" in su_arm64.read_text(encoding="utf-8")
    assert not (su_mod_out / "arm64e-apple-ios-macabi.swiftinterface").exists()
    assert not (su_mod_out / "arm64-apple-ios.private.swiftinterface").exists()
    assert not (ios_sdk / "System/Library/Frameworks/AppKit.framework/Modules/AppKit.swiftmodule/arm64-apple-ios.swiftinterface").exists()
    assert (ios_sdk / "usr/lib/swift/Swift.swiftmodule/arm64-apple-ios.swiftinterface").is_file()
    assert not (ios_sdk / "usr/lib/swift/Swift.swiftmodule/arm64e-apple-macos.swiftinterface").exists()
    assert (sim_sdk / "usr/lib/swift/Swift.swiftmodule/arm64-apple-ios-simulator.swiftinterface").is_file()
    ca_iface = (ios_sdk / "usr/lib/swift/CoreAudio.swiftmodule/arm64-apple-ios.swiftinterface").read_text(encoding="utf-8")
    assert "-target arm64-apple-ios18.2" in ca_iface
    assert "ios9.0" not in ca_iface
    assert "schema=39" in (ios_sdk / synth._SYNTH_MARKER).read_text(encoding="utf-8")


def test_sanitize_macos_sdk_for_swift(tmp_path: Path) -> None:
    mac_sdk = tmp_path / "MacOSX27.3.sdk"
    sw_mod = mac_sdk / "System/Library/Frameworks/SwiftUI.framework/Modules/SwiftUI.swiftmodule"
    sw_mod.mkdir(parents=True)
    raw = (
        "// swift-module-flags: -target arm64e-apple-macos27.3 -target-arch-variant arm64e.x1 "
        "-target-variant arm64e-apple-ios27.3-macabi "
        "-enable-experimental-feature AllowUnsafeAttribute "
        "-enable-experimental-feature NonEscapableTypes -O\nimport Swift\n"
    )
    (sw_mod / "arm64e-apple-macos.swiftinterface").write_text(raw, encoding="utf-8")
    (sw_mod / "arm64e.x1-apple-macos.swiftinterface").write_text(raw, encoding="utf-8")
    (sw_mod / "x86_64-apple-macos.swiftinterface").write_text(
        "// swift-module-flags: -target x86_64-apple-macos -enable-experimental-feature VariadicGenerics -O\n",
        encoding="utf-8",
    )

    # System/iOSSupport must NOT be touched by macOS sanitizer
    ios_sup = mac_sdk / "System/iOSSupport/System/Library/Frameworks/UIKit.framework/Modules/UIKit.swiftmodule"
    ios_sup.mkdir(parents=True)
    sup_orig = "// swift-module-flags: -target arm64e-apple-ios27.3-macabi -enable-experimental-feature AllowUnsafeAttribute\n"
    (ios_sup / "arm64e-apple-ios-macabi.swiftinterface").write_text(sup_orig, encoding="utf-8")

    # Duplicate usr/lib/swift and PrivateFrameworks overlays
    (mac_sdk / "System/Library/Frameworks/DataDetection.framework/Modules/DataDetection.swiftmodule").mkdir(parents=True)
    (mac_sdk / "usr/lib/swift/DataDetection.swiftmodule").mkdir(parents=True)
    (mac_sdk / "System/Library/Frameworks/CoreGraphics.framework/Modules/CoreGraphics.swiftmodule").mkdir(parents=True)
    (mac_sdk / "System/Library/PrivateFrameworks/CoreGraphics.framework/Modules/CoreGraphics.swiftmodule").mkdir(parents=True)

    count = synth.sanitize_macos_sdk_for_swift(mac_sdk, min_macos_version="13.0")
    assert count == 3
    arm64_text = (sw_mod / "arm64-apple-macos.swiftinterface").read_text(encoding="utf-8")
    assert "-target arm64-apple-macos27.3" in arm64_text
    assert "-target-arch-variant" not in arm64_text
    assert "-target-variant" not in arm64_text
    assert "-enable-experimental-feature AllowUnsafeAttribute" in arm64_text
    assert "-enable-experimental-feature NonescapableTypes" in arm64_text
    assert "-Onone" in arm64_text
    x64_text = (sw_mod / "x86_64-apple-macos.swiftinterface").read_text(encoding="utf-8")
    assert "-target x86_64-apple-macos13.0" in x64_text
    assert "VariadicGenerics" not in x64_text
    assert "-Onone" in x64_text
    assert not (sw_mod / "arm64e.x1-apple-macos.swiftinterface").exists()
    assert (ios_sup / "arm64e-apple-ios-macabi.swiftinterface").read_text(encoding="utf-8") == sup_orig
    assert not (mac_sdk / "usr/lib/swift/DataDetection.swiftmodule").exists()
    assert not (mac_sdk / "System/Library/PrivateFrameworks/CoreGraphics.framework/Modules/CoreGraphics.swiftmodule").exists()
    assert "schema=5" in (mac_sdk / synth._MACOS_SWIFT_SANITIZE_MARKER).read_text(encoding="utf-8")
    # Second call is idempotent no-op
    assert synth.sanitize_macos_sdk_for_swift(mac_sdk, min_macos_version="13.0") == 0


def test_swift_default_patch_versions_include_63_and_64() -> None:
    assert setup_tools.SWIFT_DEFAULT_PATCH_VERSIONS["6.3"] == "6.3.3"
    assert setup_tools.SWIFT_DEFAULT_PATCH_VERSIONS["6.4"] == "6.4.4"
    ver, url = setup_tools.resolve_swift_download_url("6.4", "x86_64")
    assert ver == "6.4.4"
    assert "swift-6.4.4-RELEASE" in url


def test_install_swift_toolchain_bridges_ios_resources_and_wrappers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w:gz") as tf:
        for rel, data, mode in (
            ("usr/bin/swift", b"#!/bin/sh\necho swift\n", 0o755),
            ("usr/bin/swiftc", b"#!/bin/sh\necho swiftc\n", 0o755),
            ("usr/lib/swift/shims/SwiftStddef.h", b"// shims\n", 0o644),
            ("usr/lib/swift/shims/module.modulemap", b'module SwiftShims {\n  header "SwiftStddef.h"\n}\n', 0o644),
            ("usr/lib/swift/host/libSwiftInProcPluginServer.so", b"so\n", 0o644),
            ("usr/lib/swift/bridging", b"// bridging\n", 0o644),
            ("usr/lib/swift/os/object.h", b"// linux libdispatch\n", 0o644),
            ("usr/lib/swift/dispatch/dispatch.h", b"// linux dispatch\n", 0o644),
            ("usr/lib/swift/Block/Block.h", b"// linux Block\n", 0o644),
            ("usr/lib/swift/linux/Swift.swiftmodule", b"linux\n", 0o644),
            ("usr/lib/clang/17/include/stddef.h", b"// c\n", 0o644),
        ):
            info = tarfile.TarInfo(f"swift-6.4.4-RELEASE-ubuntu24.04/{rel}")
            info.mode = mode
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    tar_bytes = tar_buf.getvalue()

    monkeypatch.setattr("src.setup_tools.download_file", lambda _u, dest, **_k: (dest.write_bytes(tar_bytes), dest)[1])
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path / "rt"))
    gh_env = tmp_path / "github_env"
    gh_path = tmp_path / "github_path"
    gh_env.write_text("", encoding="utf-8")
    gh_path.write_text("", encoding="utf-8")
    monkeypatch.setenv("GITHUB_ENV", str(gh_env))
    monkeypatch.setenv("GITHUB_PATH", str(gh_path))

    mac_sdk = tmp_path / "MacOSX.sdk"
    ios_sdk = tmp_path / "iPhoneOS.sdk"
    sim_sdk = tmp_path / "iPhoneSimulator.sdk"
    for s in (mac_sdk, ios_sdk, sim_sdk):
        s.mkdir(parents=True)
    rt_osx = tmp_path / "libclang_rt.osx.a"
    rt_ios = tmp_path / "libclang_rt.ios.a"
    rt_sim = tmp_path / "libclang_rt.iossim.a"
    for r in (rt_osx, rt_ios, rt_sim):
        r.write_bytes(b"!<arch>\n")

    work_dir = tmp_path / "work"
    work_dir.mkdir(parents=True, exist_ok=True)
    bin_dir = work_dir / "bin"
    tool_cache = tmp_path / "tool-cache"
    result = setup_tools.install_swift_toolchain(
        work_dir=work_dir,
        sdk_path=mac_sdk,
        bin_dir=bin_dir,
        deployment_target="14.0",
        swift_version="6.4.4",
        clang_rt_path=rt_osx,
        ios_sdk_path=ios_sdk,
        ios_sim_sdk_path=sim_sdk,
        ios_deployment_target="17.0",
        clang_rt_ios_path=rt_ios,
        clang_rt_iossim_path=rt_sim,
        arch="x86_64",
        tool_cache_dir=tool_cache,
    )
    inst = tool_cache / "swift/6.4.4/x86_64"
    assert (ios_sdk / "usr/lib/swift/shims/SwiftStddef.h").exists()
    assert (inst / "usr/lib/clang/17/lib/darwin/libclang_rt.ios.a").exists()
    assert (inst / "usr/lib/clang/17/lib/darwin/libclang_rt.osx.a").exists()
    assert (inst / "usr/lib/swift/iphoneos/libswiftCompatibility56.a").read_bytes() == b"!<arch>\n"
    assert (inst / "usr/lib/swift/iphonesimulator/libswiftCompatibilityConcurrency.a").read_bytes() == b"!<arch>\n"
    assert (work_dir / "swift-darwin-tools/ld").is_file()
    assert (bin_dir / "ios-arm64-swiftc").is_file()
    assert (bin_dir / "macos-arm64-swiftc").is_file()
    res_dir = work_dir / "swift-darwin-resource-dir"
    assert res_dir.is_dir()
    for required in ("shims", "clang", "host", "bridging", "iphoneos", "iphonesimulator"):
        assert (res_dir / required).exists(), f"Missing {required} in swift-darwin-resource-dir"
    for forbidden in ("os", "dispatch", "Block", "linux", "CoreFoundation"):
        assert not (res_dir / forbidden).exists(), f"Forbidden Linux entry {forbidden} in swift-darwin-resource-dir"

    ios_wrapper = (bin_dir / "ios-arm64-swiftc").read_text(encoding="utf-8")
    mac_wrapper = (bin_dir / "macos-arm64-swiftc").read_text(encoding="utf-8")
    assert f"-resource-dir {res_dir}" in ios_wrapper or str(res_dir) in ios_wrapper
    assert "-resource-dir" in ios_wrapper and str(res_dir) in mac_wrapper
    assert "-isystem" in ios_wrapper
    assert "shims" in ios_wrapper
    assert f"-I {ios_sdk / 'usr/lib/swift'}" not in ios_wrapper
    assert str(inst / "usr/bin/swiftc") in ios_wrapper
    for wrapper_text in (ios_wrapper, mac_wrapper):
        assert "-Xclang-linker" in wrapper_text
        assert "--ld-path=" in wrapper_text
        assert f"-B{work_dir / 'swift-darwin-tools'}" in wrapper_text
        assert 'export SDKROOT="$EFF_SDK"' in wrapper_text
        assert "-isysroot" in wrapper_text

    ios_toolset = json.loads(
        (work_dir / "swift-sdks/ios-cross.artifactbundle/ios-cross-sdk/toolset-ios-arm64.json").read_text(
            encoding="utf-8"
        )
    )
    mac_toolset = json.loads(
        (work_dir / "swift-sdks/macos-cross.artifactbundle/macos-cross-sdk/toolset-arm64.json").read_text(
            encoding="utf-8"
        )
    )
    expected_ld_flag = f"--ld-path={work_dir / 'swift-darwin-tools' / 'ld64.lld'}"
    assert "-resource-dir" in ios_toolset["swiftCompiler"]["extraCLIOptions"]
    assert str(res_dir) in ios_toolset["swiftCompiler"]["extraCLIOptions"]
    assert expected_ld_flag in ios_toolset["swiftCompiler"]["extraCLIOptions"]
    assert "-isysroot" in ios_toolset["swiftCompiler"]["extraCLIOptions"]
    assert "-resource-dir" in mac_toolset["swiftCompiler"]["extraCLIOptions"]
    assert str(res_dir) in mac_toolset["swiftCompiler"]["extraCLIOptions"]
    assert expected_ld_flag in mac_toolset["swiftCompiler"]["extraCLIOptions"]
    assert "-isysroot" in mac_toolset["swiftCompiler"]["extraCLIOptions"]
    tools_entries = sorted(p.name for p in (work_dir / "swift-darwin-tools").iterdir())
    expected_tools = [".ld-driver.py", ".ld64.lld-driver.py", "ld", "ld.cmd", "ld.exe", "ld64.lld", "ld64.lld.cmd", "ld64.lld.exe"] if os.name == "nt" else ["_apple_cross_libtool.py", "ld", "ld64.lld", "libtool"]
    assert tools_entries == expected_tools
    for tname in ("ld", "ld64.lld"):
        assert "ld64_wrapper.py" in (work_dir / "swift-darwin-tools" / tname).read_text(encoding="utf-8")
    assert result["ios_arm64"] == "arm64-apple-ios"
    assert Path(result["ios_bundle_path"]).is_dir()


def test_xcassets_and_xcstrings_compiler(tmp_path: Path) -> None:
    assets = tmp_path / "Assets.xcassets"
    icon_dir = assets / "AppIcon.appiconset"
    img_dir = assets / "Hero.imageset"
    data_dir = assets / "Config.dataset"
    icon_dir.mkdir(parents=True)
    img_dir.mkdir(parents=True)
    data_dir.mkdir(parents=True)

    (icon_dir / "Icon.png").write_bytes(_make_png_bytes(1024, 1024))
    (icon_dir / "Contents.json").write_text(
        json.dumps({"images": [{"filename": "Icon.png", "size": "1024x1024"}]}), encoding="utf-8"
    )
    (img_dir / "Hero@2x.png").write_bytes(_make_png_bytes(64, 64))
    (img_dir / "Contents.json").write_text(
        json.dumps({"images": [{"filename": "Hero@2x.png", "scale": "2x"}]}), encoding="utf-8"
    )
    (data_dir / "blob.json").write_text('{"ok":true}\n', encoding="utf-8")
    (data_dir / "Contents.json").write_text(
        json.dumps({"data": [{"filename": "blob.json"}]}), encoding="utf-8"
    )

    out_ios = tmp_path / "out-ios"
    res = xca.compile_xcassets(assets, out_ios, platform="ios")
    assert Path(res["icon_path"]).name == "AppIcon.png"
    assert (out_ios / "AppIcon60x60@2x.png").is_file()
    assert (out_ios / "Hero@2x.png").is_file()
    assert (out_ios / "Hero.png").is_file()
    assert (out_ios / "blob.json").is_file()

    # macOS icns output
    out_mac = tmp_path / "out-mac"
    res_mac = xca.compile_xcassets(assets, out_mac, platform="macos")
    icns_file = Path(res_mac["icon_path"])
    assert icns_file.is_file() and icns_file.suffix == ".icns"
    chunks = icns_gen.parse_icns_chunks(icns_file)
    assert b"ic10" in chunks

    # .xcstrings
    cat = tmp_path / "Localizable.xcstrings"
    cat.write_text(
        json.dumps(
            {
                "sourceLanguage": "en",
                "strings": {
                    "greeting": {
                        "localizations": {
                            "en": {"stringUnit": {"value": "Hello \"World\""}},
                            "zh-Hans": {"stringUnit": {"value": "你好，世界"}},
                        }
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    written = xca.compile_xcstrings(cat, out_ios)
    assert len(written) == 2
    zh = (out_ios / "zh-Hans.lproj/Localizable.strings").read_text(encoding="utf-8")
    assert '"greeting" = "你好，世界";' in zh
    en = (out_ios / "en.lproj/Localizable.strings").read_text(encoding="utf-8")
    assert r'"greeting" = "Hello \"World\"";' in en


def test_pbxproj_parser_info_plist_and_proprietary_signpost(tmp_path: Path) -> None:
    fixture_pbx = Path(_REPO_ROOT) / "tests/fixtures/swiftui-xcodeproj-app/SwiftUISmoke.xcodeproj/project.pbxproj"
    parsed = xcb.parse_pbxproj(fixture_pbx.read_bytes())
    assert parsed["archiveVersion"] == "1"
    assert parsed["rootObject"] in parsed["objects"]

    # Variable expansion & Info.plist synthesis
    settings = {
        "TARGET_NAME": "MyApp",
        "PRODUCT_NAME": "$(TARGET_NAME)",
        "INFOPLIST_KEY_UIApplicationSceneManifest_Generation": "YES",
        "INFOPLIST_KEY_UILaunchScreen_Generation": "YES",
        "INFOPLIST_KEY_NSCameraUsageDescription": "Scan QR codes",
    }
    assert xcb.expand_build_setting("$(PRODUCT_NAME)", settings) == "MyApp"
    plist = xcb.synthesize_info_plist(
        settings=settings,
        platform="ios",
        app_name="MyApp",
        bundle_id="org.example.myapp",
        version="2",
        short_version="1.3.0",
        deployment_target="17.0",
        project_root=tmp_path,
    )
    assert plist["NSCameraUsageDescription"] == "Scan QR codes"
    assert plist["UILaunchScreen"] == {}
    assert plist["UIApplicationSceneManifest"] == {
        "UIApplicationSupportsMultipleScenes": False,
        "UISceneConfigurations": {},
    }

    # Storyboard, XIB, CoreData, Metal, and CoreML are now natively compiled; only Reality Composer .rcproject signposts
    native_ok = xcb._check_proprietary_assets(
        [tmp_path / "Main.storyboard", tmp_path / "Model.xcdatamodeld", tmp_path / "Shaders.metal", tmp_path / "Classifier.mlmodel"]
    )
    assert len(native_ok) == 4
    with pytest.raises(xcb.XcodeprojBuildError, match="xcode-linux-arm-action"):
        xcb._check_proprietary_assets([tmp_path / "Scene.rcproject"])
    kept = xcb._check_proprietary_assets([tmp_path / "Scene.rcproject", tmp_path / "ok.png"], allow_skip=True)
    assert [p.name for p in kept] == ["ok.png"]


def test_compile_mixed_and_swift_uses_wmo_and_cached_modcache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "App.swift"
    src.write_text("import SwiftUI\n", encoding="utf-8")
    mod_cache_root = tmp_path / "modcache"
    monkeypatch.setenv("APPLE_CROSS_SWIFT_MODULE_CACHE", str(mod_cache_root))
    monkeypatch.setattr(xcb, "which_linux_tool", lambda name: f"/usr/bin/{name}")

    captured: dict[str, list[str]] = {}

    class FakeProc:
        def __init__(self, cmd: list[str], **_kwargs: object) -> None:
            captured["cmd"] = cmd
            self.stdout = io.StringIO("rebuilding module Swift\n")

        def wait(self, timeout: int | None = None) -> int:
            return 0

    monkeypatch.setattr(xcb.subprocess, "Popen", FakeProc)
    out_bin = tmp_path / "out" / "App"
    xcb._compile_mixed_and_swift(
        sources=[src],
        frameworks=[],
        module_name="App",
        output_bin=out_bin,
        platform="ios",
        deployment_target="17.0",
        settings={},
        project_root=tmp_path,
        work_dir=tmp_path / "work",
    )
    cmd = captured["cmd"]
    assert "-whole-module-optimization" in cmd
    assert "-explicit-module-build" in cmd
    assert "-Xfrontend" in cmd
    assert "-Rmodule-interface-rebuild" in cmd
    assert "-diagnostic-style=llvm" in cmd
    assert "-disable-interface-lock" not in cmd
    j_idx = cmd.index("-j")
    assert cmd[j_idx + 1] == str(min(os.cpu_count() or 4, 4))
    mc_idx = cmd.index("-module-cache-path")
    assert cmd[mc_idx + 1] == str(mod_cache_root / "ios")

    # Verify TimeoutExpired emits log_error summary
    logged_errors: list[str] = []
    monkeypatch.setattr(xcb, "log_error", lambda msg: logged_errors.append(msg))

    class TimeoutProc:
        def __init__(self, _cmd: list[str], **_kwargs: object) -> None:
            self.stdout = io.StringIO("rebuilding module SwiftUI\n")

        def wait(self, timeout: int | None = None) -> int:
            raise xcb.subprocess.TimeoutExpired(_cmd := ["swiftc"], timeout or 1)

        def kill(self) -> None:
            return None

    monkeypatch.setattr(xcb.subprocess, "Popen", TimeoutProc)
    with pytest.raises(xcb.XcodeprojBuildError, match="timed out"):
        xcb._compile_mixed_and_swift(
            sources=[src],
            frameworks=[],
            module_name="App",
            output_bin=out_bin,
            platform="ios",
            deployment_target="17.0",
            settings={},
            project_root=tmp_path,
            work_dir=tmp_path / "work",
        )
    assert logged_errors and "timed out" in logged_errors[0]


def test_prune_duplicate_usr_swiftmodules_and_drvfs_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sdk = tmp_path / "iPhoneOS.sdk"
    for name in ("DataDetection", "Contacts", "NearbyInteraction", "Vision"):
        (sdk / f"System/Library/Frameworks/{name}.framework/Modules/{name}.swiftmodule").mkdir(parents=True)
        (sdk / f"usr/lib/swift/{name}.swiftmodule").mkdir(parents=True)
    (sdk / "usr/lib/swift/Swift.swiftmodule").mkdir(parents=True)
    (sdk / "System/Library/Frameworks/CoreGraphics.framework/Modules/CoreGraphics.swiftmodule").mkdir(parents=True)
    (sdk / "System/Library/PrivateFrameworks/CoreGraphics.framework/Versions/A/Modules/CoreGraphics.swiftmodule").mkdir(parents=True)
    (sdk / "System/Library/Frameworks/ImageIO.framework/Versions/A/Modules/ImageIO.swiftmodule").mkdir(parents=True)
    (sdk / "System/Library/PrivateFrameworks/GraphicsAppSupport.framework/Versions/A/Frameworks/ImageIO.framework/Versions/A/Modules/ImageIO.swiftmodule").mkdir(parents=True)
    (sdk / "System/Library/PrivateFrameworks/PrivateOnly.framework/Modules/PrivateOnly.swiftmodule").mkdir(parents=True)

    pruned = synth._prune_duplicate_usr_swiftmodules(sdk)
    assert pruned == ["Contacts", "CoreGraphics", "DataDetection", "ImageIO", "NearbyInteraction", "Vision"]
    for name in ("Contacts", "DataDetection", "NearbyInteraction", "Vision"):
        assert not (sdk / f"usr/lib/swift/{name}.swiftmodule").exists()
        assert (sdk / f"System/Library/Frameworks/{name}.framework/Modules/{name}.swiftmodule").is_dir()
    assert not (sdk / "System/Library/PrivateFrameworks/CoreGraphics.framework/Versions/A/Modules/CoreGraphics.swiftmodule").exists()
    assert (sdk / "System/Library/Frameworks/CoreGraphics.framework/Modules/CoreGraphics.swiftmodule").is_dir()
    assert not (sdk / "System/Library/PrivateFrameworks/GraphicsAppSupport.framework/Versions/A/Frameworks/ImageIO.framework/Versions/A/Modules/ImageIO.swiftmodule").exists()
    assert (sdk / "System/Library/Frameworks/ImageIO.framework/Versions/A/Modules/ImageIO.swiftmodule").is_dir()
    assert (sdk / "System/Library/PrivateFrameworks/PrivateOnly.framework/Modules/PrivateOnly.swiftmodule").is_dir()
    assert (sdk / "usr/lib/swift/Swift.swiftmodule").is_dir()

    # DrvFS /mnt/* path guard + stale .lock* cleanup
    fake_home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", lambda: fake_home)
    monkeypatch.setenv("APPLE_CROSS_SWIFT_MODULE_CACHE", "/mnt/c/temp/modcache")
    resolved = xcb._resolve_swift_module_cache("ios")
    assert resolved == fake_home / ".cache" / "apple-cross" / "swift-module-cache" / "ios"

    stale = resolved / "DataDetection-ABC.swiftmodule.lock"
    stale_sub = resolved / "Sub"
    stale_sub.mkdir(parents=True)
    stale_pid = stale_sub / "SwiftUI-XYZ.swiftmodule.lock-1234"
    stale.write_text("", encoding="utf-8")
    stale_pid.write_text("", encoding="utf-8")
    xcb._resolve_swift_module_cache("ios")
    assert not stale.exists()
    assert not stale_pid.exists()
