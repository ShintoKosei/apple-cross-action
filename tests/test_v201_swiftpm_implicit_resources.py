# SPDX-License-Identifier: Apache-2.0
"""v2.0.1 regression tests for SwiftPM implicit resource discovery, Bundle.module
shorthand synthesis, directory-preserving resource bundles, xcassets compilation,
Info.plist generation, and shared-spm cache hierarchy/invalidation (Issue #1).
"""

from __future__ import annotations

import json
import plistlib
import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src import swiftpm_dep_builder, xcassets_compiler


def _write_minimal_png(path: Path) -> None:
    """Write a valid 1x1 RGBA PNG file without external dependencies."""
    import struct
    import zlib

    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    raw = b"\x00\xff\x00\x00\xff"
    png = (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 6, 0, 0, 0))
        + _chunk(b"IDAT", zlib.compress(raw, 9))
        + _chunk(b"IEND", b"")
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(png)


def _install_fake_spm_toolchain(
    monkeypatch: pytest.MonkeyPatch,
    *,
    recorded_swiftc_cmds: list[list[str]],
    recorded_ar_cmds: list[list[str]] | None = None,
) -> None:
    """Mock SwiftPM cross-compiler & archiver invocations for deterministic build_target tests."""

    def _fake_which(name: str) -> str | None:
        if name == "swift":
            return "/fake/bin/swift"
        if name.endswith("-swiftc"):
            return f"/fake/bin/{name}"
        if name.endswith("-clang") or name.endswith("-clang++"):
            return f"/fake/bin/{name}"
        if name in ("llvm-ar", "llvm-ar-19", "ar"):
            return "/fake/bin/llvm-ar"
        return None

    def _fake_run_cmd(cmd: list[str], **_kwargs: Any) -> str:
        exe = Path(cmd[0]).name
        if exe.endswith("-swiftc"):
            recorded_swiftc_cmds.append(list(cmd))
            if "-emit-module-path" in cmd:
                mod_p = Path(cmd[cmd.index("-emit-module-path") + 1])
                mod_p.parent.mkdir(parents=True, exist_ok=True)
                mod_p.write_bytes(b"FAKE-SWIFTMODULE")
            if "-emit-objc-header-path" in cmd:
                hdr_p = Path(cmd[cmd.index("-emit-objc-header-path") + 1])
                hdr_p.parent.mkdir(parents=True, exist_ok=True)
                hdr_p.write_text("// Fake Swift ObjC header\n", encoding="utf-8", newline="\n")
            if "-o" in cmd:
                obj_p = Path(cmd[cmd.index("-o") + 1])
                obj_p.parent.mkdir(parents=True, exist_ok=True)
                obj_p.write_bytes(b"FAKE-OBJ")
        elif exe in ("llvm-ar", "llvm-ar-19", "ar"):
            if recorded_ar_cmds is not None:
                recorded_ar_cmds.append(list(cmd))
            out_a = Path(cmd[2])
            out_a.parent.mkdir(parents=True, exist_ok=True)
            out_a.write_bytes(b"!<arch>\n")
        return ""

    monkeypatch.setattr(swiftpm_dep_builder, "which_linux_tool", _fake_which)
    monkeypatch.setattr(swiftpm_dep_builder, "run_cmd", _fake_run_cmd)
    monkeypatch.setattr(swiftpm_dep_builder, "_get_swiftc_version_banner", lambda _p: "Swift version 6.2.1")
    monkeypatch.setattr(
        swiftpm_dep_builder.setup_tools,
        "ensure_builtin_macro_plugin_flags",
        lambda _wd, _sc: [],
    )


def test_swift_bundle_module_regex_supports_shorthand_and_avoids_false_positives() -> None:
    assert swiftpm_dep_builder._swift_source_uses_bundle_module("let b = Bundle.module") is True
    assert swiftpm_dep_builder._swift_source_uses_bundle_module(
        'NSLocalizedString("greeting", bundle: .module, comment: "")'
    ) is True
    assert swiftpm_dep_builder._swift_source_uses_bundle_module(
        'String(localized: "greeting", table: "Localizable", bundle : .module)'
    ) is True
    assert swiftpm_dep_builder._swift_source_uses_bundle_module(
        'Text("title",\n  bundle:\n    .module)'
    ) is True
    assert swiftpm_dep_builder._swift_source_uses_bundle_module("let b = Bundle.main") is False
    assert swiftpm_dep_builder._swift_source_uses_bundle_module("let x = myBundle.modules") is False
    assert swiftpm_dep_builder._swift_source_uses_bundle_module("let y = custom_bundle: .module") is False


def test_discover_implicit_spm_resources_types_and_exclusions(tmp_path: Path) -> None:
    t_dir = tmp_path / "Sources" / "DemoKit"
    (t_dir / "Demo.swift").parent.mkdir(parents=True, exist_ok=True)
    (t_dir / "Demo.swift").write_text("public struct Demo {}\n", encoding="utf-8", newline="\n")

    # Implicit resource directories
    for lang in ("en", "de", "ja"):
        lproj = t_dir / f"{lang}.lproj"
        lproj.mkdir()
        (lproj / "Localizable.strings").write_text(f'"k" = "{lang}";\n', encoding="utf-8", newline="\n")
    (t_dir / "Assets.xcassets" / "Accent.colorset").mkdir(parents=True)
    (t_dir / "Model.xcdatamodeld" / "Model.xcdatamodel").mkdir(parents=True)
    (t_dir / "Model.xcdatamodeld" / "Model.xcdatamodel" / "contents").write_text("<model/>\n", encoding="utf-8", newline="\n")

    # Implicit resource files + loose .strings/.stringsdict outside .lproj
    (t_dir / "Strings.xcstrings").write_text('{"sourceLanguage":"en","strings":{}}\n', encoding="utf-8", newline="\n")
    (t_dir / "UI").mkdir()
    (t_dir / "UI" / "Main.storyboard").write_text("<document/>\n", encoding="utf-8", newline="\n")
    (t_dir / "UI" / "Banner.xib").write_text("<document/>\n", encoding="utf-8", newline="\n")
    (t_dir / "Extra.strings").write_text('"a" = "b";\n', encoding="utf-8", newline="\n")
    (t_dir / "Plurals.stringsdict").write_text("<plist/>\n", encoding="utf-8", newline="\n")

    # Excluded & hidden entries that must NOT be discovered
    (t_dir / "Ignored.lproj").mkdir()
    (t_dir / "Ignored.lproj" / "Localizable.strings").write_text('"x" = "y";\n', encoding="utf-8", newline="\n")
    (t_dir / "Drafts").mkdir()
    (t_dir / "Drafts" / "Skip.strings").write_text('"s" = "skip";\n', encoding="utf-8", newline="\n")
    (t_dir / ".hidden.lproj").mkdir()
    (t_dir / ".hidden.lproj" / "Localizable.strings").write_text('"h" = "h";\n', encoding="utf-8", newline="\n")
    (t_dir / ".git").mkdir()
    (t_dir / ".git" / "ShouldSkip.strings").write_text('"g" = "g";\n', encoding="utf-8", newline="\n")
    (t_dir / ".DS_Store.strings").write_text('"d" = "d";\n', encoding="utf-8", newline="\n")
    (t_dir / "Docs.docc").mkdir()
    (t_dir / "Docs.docc" / "Doc.strings").write_text('"doc" = "doc";\n', encoding="utf-8", newline="\n")

    excluded = {(t_dir / "Ignored.lproj").resolve(), (t_dir / "Drafts").resolve()}
    found = swiftpm_dep_builder._discover_implicit_spm_resources(t_dir, excluded_abs=excluded)
    rel_found = {p.relative_to(t_dir.resolve()).as_posix() for p in found}

    assert rel_found == {
        "en.lproj",
        "de.lproj",
        "ja.lproj",
        "Assets.xcassets",
        "Model.xcdatamodeld",
        "Strings.xcstrings",
        "UI/Main.storyboard",
        "UI/Banner.xib",
        "Extra.strings",
        "Plurals.stringsdict",
    }
    # `.strings` inside `*.lproj` must NOT be collected separately as loose `.strings`
    assert "en.lproj/Localizable.strings" not in rel_found


def test_issue1_percolate_minimal_repro_implicit_lproj_and_shorthand_bundle_module(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exact Issue #1 minimal repro: `defaultLocalization: "en"`, NO `resources:` rule,
    `en.lproj`/`de.lproj`/`ja.lproj` `Localizable.strings`, and Swift `bundle: .module` shorthand.
    """
    pkg_dir = tmp_path / "PercolateCore"
    t_dir = pkg_dir / "Sources" / "PercolateCore"
    t_dir.mkdir(parents=True)
    (t_dir / "PercolateCore.swift").write_text(
        'import Foundation\n'
        'public func localizedGreeting() -> String {\n'
        '    NSLocalizedString("greeting", bundle: .module, comment: "")\n'
        '}\n',
        encoding="utf-8",
        newline="\n",
    )

    expected_strings = {
        "en": '"greeting" = "Hello from Percolate";\n',
        "de": '"greeting" = "Hallo von Percolate";\n',
        "ja": '"greeting" = "Percolate へようこそ";\n',
    }
    for lang, body in expected_strings.items():
        lproj = t_dir / f"{lang}.lproj"
        lproj.mkdir()
        (lproj / "Localizable.strings").write_text(body, encoding="utf-8", newline="\n")

    manifest: dict[str, Any] = {
        "name": "PercolateCore",
        "defaultLocalization": "en",
        "platforms": [{"platformName": "macos", "version": "13.0"}],
        "products": [{"name": "PercolateCore", "targets": ["PercolateCore"]}],
        "targets": [
            {
                "name": "PercolateCore",
                "type": "regular",
                # Deliberately NO `resources` key (SwiftPM implicit resources only!)
            }
        ],
    }

    shared_cache = tmp_path / "shared-spm"
    monkeypatch.setenv("APPLE_CROSS_SHARED_SPM_DIR", str(shared_cache))
    monkeypatch.delenv("APPLE_CROSS_DISABLE_SHARED_SPM", raising=False)

    swiftc_cmds: list[list[str]] = []
    _install_fake_spm_toolchain(monkeypatch, recorded_swiftc_cmds=swiftc_cmds)

    xproj = tmp_path / "App.xcodeproj"
    xproj.mkdir()
    work_dir_1 = tmp_path / "work-1"
    mod_dir_1 = work_dir_1 / "modules"

    builder_1 = swiftpm_dep_builder._SpmWorkspaceBuilder(
        xproj=xproj,
        project_root=tmp_path,
        work_dir=work_dir_1,
        configuration="Release",
    )
    builder_1._manifests[str(pkg_dir.resolve())] = manifest

    art_1 = builder_1.build_target(
        pkg_dir,
        "PercolateCore",
        platform="macos",
        deployment_target="13.0",
        arch="arm64",
        module_dir=mod_dir_1,
    )

    # 1. `resource_bundle_accessor.swift` MUST be generated and compiled by swiftc
    assert len(swiftc_cmds) == 1
    acc_candidates = [Path(arg) for arg in swiftc_cmds[0] if arg.endswith("resource_bundle_accessor.swift")]
    assert len(acc_candidates) == 1
    acc_text = acc_candidates[0].read_text(encoding="utf-8")
    assert 'let bundleName = "PercolateCore_PercolateCore"' in acc_text
    assert "static let module: Bundle" in acc_text

    # 2. Resource bundle MUST preserve all 3 `.lproj` directories without flattening/overwriting
    assert len(art_1.resource_bundles) == 1
    rbundle_1 = art_1.resource_bundles[0]
    assert rbundle_1.name == "PercolateCore_PercolateCore.bundle"
    assert not (rbundle_1 / "Localizable.strings").exists()
    for lang, body in expected_strings.items():
        strings_p = rbundle_1 / f"{lang}.lproj" / "Localizable.strings"
        assert strings_p.is_file(), f"Missing {lang}.lproj/Localizable.strings"
        assert strings_p.read_text(encoding="utf-8") == body

    # 3. Resource bundle `Info.plist` MUST contain standard BNDL keys + CFBundleDevelopmentRegion
    plist_1 = plistlib.loads((rbundle_1 / "Info.plist").read_bytes())
    assert plist_1["CFBundleDevelopmentRegion"] == "en"
    assert plist_1["CFBundleName"] == "PercolateCore_PercolateCore"
    assert plist_1["CFBundlePackageType"] == "BNDL"
    assert plist_1["CFBundleInfoDictionaryVersion"] == "6.0"
    assert plist_1["CFBundleIdentifier"] == "PercolateCore.PercolateCore.resources"

    # 4. Second build in a fresh work_dir MUST hit shared-spm cache & restore nested `.lproj` hierarchy
    work_dir_2 = tmp_path / "work-2"
    mod_dir_2 = work_dir_2 / "modules"
    builder_2 = swiftpm_dep_builder._SpmWorkspaceBuilder(
        xproj=xproj,
        project_root=tmp_path,
        work_dir=work_dir_2,
        configuration="Release",
    )
    builder_2._manifests[str(pkg_dir.resolve())] = manifest

    art_2 = builder_2.build_target(
        pkg_dir,
        "PercolateCore",
        platform="macos",
        deployment_target="13.0",
        arch="arm64",
        module_dir=mod_dir_2,
    )
    assert len(swiftc_cmds) == 1, "Expected shared-spm cache hit on second build"
    assert len(art_2.resource_bundles) == 1
    rbundle_2 = art_2.resource_bundles[0]
    assert rbundle_2 != rbundle_1
    for lang, body in expected_strings.items():
        assert (rbundle_2 / f"{lang}.lproj" / "Localizable.strings").read_text(encoding="utf-8") == body
    assert plistlib.loads((rbundle_2 / "Info.plist").read_bytes())["CFBundleDevelopmentRegion"] == "en"

    # 5. Editing a `.lproj` resource MUST invalidate shared-spm cache and re-stage updated text
    updated_ja = '"greeting" = "更新された日本語";\n'
    (t_dir / "ja.lproj" / "Localizable.strings").write_text(updated_ja, encoding="utf-8", newline="\n")
    work_dir_3 = tmp_path / "work-3"
    builder_3 = swiftpm_dep_builder._SpmWorkspaceBuilder(
        xproj=xproj,
        project_root=tmp_path,
        work_dir=work_dir_3,
        configuration="Release",
    )
    builder_3._manifests[str(pkg_dir.resolve())] = manifest
    art_3 = builder_3.build_target(
        pkg_dir,
        "PercolateCore",
        platform="macos",
        deployment_target="13.0",
        arch="arm64",
        module_dir=work_dir_3 / "modules",
    )
    assert len(swiftc_cmds) == 2, "Expected shared-spm cache miss after .lproj content edit"
    assert (art_3.resource_bundles[0] / "ja.lproj" / "Localizable.strings").read_text(encoding="utf-8") == updated_ja


def test_implicit_resources_unconditionally_generate_accessor_even_without_module_mention(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Even when Swift source files do not literally reference `Bundle.module` or `.module`,
    implicit resources (e.g. `en.lproj`) must unconditionally synthesize `resource_bundle_accessor.swift`.
    """
    pkg_dir = tmp_path / "SilentResPkg"
    t_dir = pkg_dir / "Sources" / "SilentRes"
    t_dir.mkdir(parents=True)
    (t_dir / "Plain.swift").write_text("public let answer = 42\n", encoding="utf-8", newline="\n")
    (t_dir / "ja.lproj").mkdir()
    (t_dir / "ja.lproj" / "Strings.strings").write_text('"ok" = "了解";\n', encoding="utf-8", newline="\n")

    manifest: dict[str, Any] = {
        "name": "SilentResPkg",
        "targets": [{"name": "SilentRes", "type": "regular"}],
    }
    monkeypatch.setenv("APPLE_CROSS_DISABLE_SHARED_SPM", "1")
    swiftc_cmds: list[list[str]] = []
    _install_fake_spm_toolchain(monkeypatch, recorded_swiftc_cmds=swiftc_cmds)

    xproj = tmp_path / "App.xcodeproj"
    xproj.mkdir()
    builder = swiftpm_dep_builder._SpmWorkspaceBuilder(
        xproj=xproj,
        project_root=tmp_path,
        work_dir=tmp_path / "work",
        configuration="Release",
    )
    builder._manifests[str(pkg_dir.resolve())] = manifest
    art = builder.build_target(
        pkg_dir,
        "SilentRes",
        platform="ios",
        deployment_target="16.0",
        arch="arm64",
        module_dir=tmp_path / "work" / "mods",
    )
    assert len(swiftc_cmds) == 1
    assert any(arg.endswith("resource_bundle_accessor.swift") for arg in swiftc_cmds[0])
    assert len(art.resource_bundles) == 1
    rb = art.resource_bundles[0]
    assert (rb / "ja.lproj" / "Strings.strings").read_text(encoding="utf-8") == '"ok" = "了解";\n'
    # Missing `defaultLocalization` must default to `"en"`
    assert plistlib.loads((rb / "Info.plist").read_bytes())["CFBundleDevelopmentRegion"] == "en"


def test_stage_explicit_copy_process_bundle_xcassets_and_xcstrings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    t_dir = tmp_path / "Sources" / "RichUI"
    t_dir.mkdir(parents=True)

    # 1. Explicit `.copy("Fixtures")` with nested same-named files + hidden file
    (t_dir / "Fixtures" / "alpha").mkdir(parents=True)
    (t_dir / "Fixtures" / "beta").mkdir(parents=True)
    (t_dir / "Fixtures" / "alpha" / "config.json").write_text('{"env":"alpha"}\n', encoding="utf-8", newline="\n")
    (t_dir / "Fixtures" / "beta" / "config.json").write_text('{"env":"beta"}\n', encoding="utf-8", newline="\n")
    (t_dir / "Fixtures" / ".DS_Store").write_text("junk", encoding="utf-8", newline="\n")

    # 2. Explicit `.process("Resources")` containing nested `.lproj`, `.bundle`, subdirs, and `.xcassets`
    res_dir = t_dir / "Resources"
    (res_dir / "en.lproj").mkdir(parents=True)
    (res_dir / "de.lproj").mkdir(parents=True)
    (res_dir / "en.lproj" / "Localizable.strings").write_text('"ok" = "OK";\n', encoding="utf-8", newline="\n")
    (res_dir / "de.lproj" / "Localizable.strings").write_text('"ok" = "In Ordnung";\n', encoding="utf-8", newline="\n")
    (res_dir / "Theme.bundle" / "icons").mkdir(parents=True)
    (res_dir / "Theme.bundle" / "icons" / "star.txt").write_text("star\n", encoding="utf-8", newline="\n")
    (res_dir / "sub1").mkdir(parents=True)
    (res_dir / "sub2").mkdir(parents=True)
    (res_dir / "sub1" / "meta.json").write_text('{"id":1}\n', encoding="utf-8", newline="\n")
    (res_dir / "sub2" / "meta.json").write_text('{"id":2}\n', encoding="utf-8", newline="\n")

    img_set = res_dir / "Assets.xcassets" / "Logo.imageset"
    img_set.mkdir(parents=True)
    _write_minimal_png(img_set / "logo.png")
    (img_set / "Contents.json").write_text(
        json.dumps(
            {
                "images": [{"filename": "logo.png", "idiom": "universal", "scale": "1x"}],
                "info": {"author": "xcode", "version": 1},
            }
        ),
        encoding="utf-8",
        newline="\n",
    )

    # 3. Implicit `.xcstrings` outside `Resources/`
    xcstrings = t_dir / "Catalog.xcstrings"
    xcstrings.write_text(
        json.dumps(
            {
                "sourceLanguage": "en",
                "strings": {
                    "save": {
                        "localizations": {
                            "en": {"stringUnit": {"state": "translated", "value": "Save"}},
                            "fr": {"stringUnit": {"state": "translated", "value": "Enregistrer"}},
                        }
                    }
                },
                "version": "1.0",
            }
        ),
        encoding="utf-8",
        newline="\n",
    )

    rbundle = tmp_path / "out" / "RichPkg_RichUI.bundle"
    swiftpm_dep_builder._stage_spm_resource_bundle(
        rbundle,
        t_dir=t_dir,
        pkg_name="RichPkg",
        target_name="RichUI",
        res_rules=[
            {"path": "Fixtures", "rule": {"copy": {}}},
            {"path": "Resources", "rule": {"process": {"localization": None}}},
        ],
        implicit_resources=[xcstrings],
        default_localization="de",
        platform="macos",
    )

    # `.copy("Fixtures")` hierarchy preserved, hidden files skipped
    assert (rbundle / "Fixtures" / "alpha" / "config.json").read_text(encoding="utf-8") == '{"env":"alpha"}\n'
    assert (rbundle / "Fixtures" / "beta" / "config.json").read_text(encoding="utf-8") == '{"env":"beta"}\n'
    assert not (rbundle / "Fixtures" / ".DS_Store").exists()

    # `.process("Resources")` preserves `.lproj`, `.bundle`, and subdirectories without flattening
    assert (rbundle / "en.lproj" / "Localizable.strings").read_text(encoding="utf-8") == '"ok" = "OK";\n'
    assert (rbundle / "de.lproj" / "Localizable.strings").read_text(encoding="utf-8") == '"ok" = "In Ordnung";\n'
    assert (rbundle / "Theme.bundle" / "icons" / "star.txt").read_text(encoding="utf-8") == "star\n"
    assert (rbundle / "sub1" / "meta.json").read_text(encoding="utf-8") == '{"id":1}\n'
    assert (rbundle / "sub2" / "meta.json").read_text(encoding="utf-8") == '{"id":2}\n'

    # `.xcassets` compiled to `Assets.car`
    assert (rbundle / "Assets.car").is_file()
    assert (rbundle / "Assets.car").stat().st_size > 0

    # `.xcstrings` compiled into `<lang>.lproj/Catalog.strings`
    assert '"save" = "Enregistrer";' in (rbundle / "fr.lproj" / "Catalog.strings").read_text(encoding="utf-8")

    # `Info.plist` carries `defaultLocalization: "de"`
    plist_data = plistlib.loads((rbundle / "Info.plist").read_bytes())
    assert plist_data["CFBundleDevelopmentRegion"] == "de"
    assert plist_data["CFBundlePackageType"] == "BNDL"
    assert plist_data["CFBundleInfoDictionaryVersion"] == "6.0"

    # Empty or failing `.xcassets` emits clear warnings rather than silently crashing
    warnings: list[str] = []
    monkeypatch.setattr(swiftpm_dep_builder, "log_warn", lambda msg: warnings.append(str(msg)))

    empty_xc = tmp_path / "Empty.xcassets"
    empty_xc.mkdir()
    rb_empty = tmp_path / "out" / "Empty_Target.bundle"
    swiftpm_dep_builder._stage_spm_resource_bundle(
        rb_empty,
        t_dir=tmp_path,
        pkg_name="EmptyPkg",
        target_name="EmptyTgt",
        res_rules=[],
        implicit_resources=[empty_xc],
        platform="ios",
    )
    assert any("produced no Assets.car entries" in w for w in warnings)

    warnings.clear()
    monkeypatch.setattr(
        xcassets_compiler,
        "compile_xcassets",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("corrupt catalog")),
    )
    swiftpm_dep_builder._stage_spm_resource_bundle(
        rb_empty,
        t_dir=tmp_path,
        pkg_name="EmptyPkg",
        target_name="EmptyTgt",
        res_rules=[],
        implicit_resources=[empty_xc],
        platform="ios",
    )
    assert any("Failed to compile SwiftPM xcassets" in w and "corrupt catalog" in w for w in warnings)


def test_shared_spm_rejects_legacy_unschema_cache_and_tracks_resource_paths(tmp_path: Path) -> None:
    """Old pre-v2.0.1 shared-spm units (no `.schema` or missing nested `resource-bundle`)
    must NEVER be reused; cache keys must also track relative resource paths and defaultLocalization.
    """
    t_dir = tmp_path / "Pkg" / "Sources" / "Core"
    (t_dir / "en.lproj").mkdir(parents=True)
    (t_dir / "ja.lproj").mkdir(parents=True)
    src = t_dir / "Core.swift"
    en_s = t_dir / "en.lproj" / "Localizable.strings"
    ja_s = t_dir / "ja.lproj" / "Localizable.strings"
    src.write_text("public let v = 1\n", encoding="utf-8", newline="\n")
    en_s.write_text('"hi" = "Hi";\n', encoding="utf-8", newline="\n")
    ja_s.write_text('"hi" = "こんにちは";\n', encoding="utf-8", newline="\n")

    k_en = swiftpm_dep_builder.compute_spm_target_cache_key(
        pkg_name="Pkg",
        target_name="Core",
        platform="macos",
        arch="arm64",
        deployment_target="13.0",
        swift_version="6|Swift 6.2",
        swift_flags=[],
        c_flags=[],
        source_files=[src],
        resource_files=[en_s, ja_s],
        resource_root=t_dir,
        default_localization="en",
    )
    k_ja = swiftpm_dep_builder.compute_spm_target_cache_key(
        pkg_name="Pkg",
        target_name="Core",
        platform="macos",
        arch="arm64",
        deployment_target="13.0",
        swift_version="6|Swift 6.2",
        swift_flags=[],
        c_flags=[],
        source_files=[src],
        resource_files=[en_s, ja_s],
        resource_root=t_dir,
        default_localization="ja",
    )
    k_copy_rule = swiftpm_dep_builder.compute_spm_target_cache_key(
        pkg_name="Pkg",
        target_name="Core",
        platform="macos",
        arch="arm64",
        deployment_target="13.0",
        swift_version="6|Swift 6.2",
        swift_flags=[],
        c_flags=[],
        source_files=[src],
        resource_files=[en_s, ja_s],
        resource_root=t_dir,
        resource_rules=[{"path": "en.lproj", "rule": {"copy": {}}}],
        default_localization="en",
    )
    assert len({k_en, k_ja, k_copy_rule}) == 3

    # Construct a legacy pre-v2.0.1 unit (has `.complete`, `lib.a`, `swiftmodule`, NO `.schema` and NO `resource-bundle`)
    legacy_unit = tmp_path / "shared-spm" / "legacy_unit"
    (legacy_unit / "swiftmodule").mkdir(parents=True)
    (legacy_unit / "lib.a").write_bytes(b"!<arch>\n")
    (legacy_unit / "swiftmodule" / "Core.swiftmodule").write_bytes(b"OLD")
    (legacy_unit / ".complete").write_text("ok\n", encoding="utf-8", newline="\n")

    out = swiftpm_dep_builder.SpmBuildArtifacts()
    work = tmp_path / "restore-work"
    restored = swiftpm_dep_builder._restore_from_shared_spm_unit(
        legacy_unit,
        lib_out=work / "libCore.a",
        module_dir=work / "mods",
        safe_tgt="Core",
        swift_files=[src],
        swift_objc_root=work / "objc",
        swift_objc_dir=work / "objc" / "Core",
        swift_objc_hdr=work / "objc" / "Core" / "Core-Swift.h",
        swift_objc_mm=work / "objc" / "Core" / "module.modulemap",
        out=out,
        resource_bundle_dst=work / "Pkg_Core.bundle",
    )
    assert restored is False
    assert not (work / "libCore.a").exists()
