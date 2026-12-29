from __future__ import annotations

import json
import plistlib
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src import (
    common,
    export_env,
    fetch_apple_clt,
    ld64_wrapper,
    package_ios,
    swift_macro_plugin_server,
    swiftpm_dep_builder,
    synthesize_ios_sdk,
    xcodebuild_shim,
    xcodeproj_builder,
)


def test_schema_version_is_40() -> None:
    assert synthesize_ios_sdk._SYNTHESIS_SCHEMA_VERSION == 40


def test_opengles_es1_es2_es3_headers_and_eagl_drawable_category(tmp_path: Path) -> None:
    sdk = tmp_path / "iPhoneOS27.2.sdk"
    synthesize_ios_sdk._inject_opengles_stub(sdk)
    hdrs = sdk / "System/Library/Frameworks/OpenGLES.framework/Headers"
    eagl_drawable = (hdrs / "EAGLDrawable.h").read_text(encoding="utf-8")
    assert "EAGLContext (EAGLContextDrawableAdditions)" in eagl_drawable
    assert "renderbufferStorage:(NSUInteger)target fromDrawable:" in eagl_drawable
    assert "presentRenderbuffer:(NSUInteger)target" in eagl_drawable

    gltypes = (hdrs / "gltypes.h").read_text(encoding="utf-8")
    assert "typedef int32_t GLclampx;" in gltypes
    assert "#define GL_APIENTRY" in gltypes

    es2_gl = (hdrs / "ES2/gl.h").read_text(encoding="utf-8")
    es2_glext = (hdrs / "ES2/glext.h").read_text(encoding="utf-8")
    es3_gl = (hdrs / "ES3/gl.h").read_text(encoding="utf-8")
    assert "#define GL_ES_VERSION_2_0 1" in es2_gl
    assert "GL_ES_VERSION_3_0" not in es2_gl
    assert "glBindVertexArray(" not in es2_gl
    assert "glBindVertexArrayOES" in es2_glext
    assert "#define GL_ES_VERSION_3_0 1" in es3_gl
    assert "glBindVertexArray(" in es3_gl


def test_glkit_ios_views_stub_restores_headers_and_tbd_classes(tmp_path: Path) -> None:
    sdk = tmp_path / "iPhoneOS27.2.sdk"
    fw = sdk / "System/Library/Frameworks/GLKit.framework"
    (fw / "Headers").mkdir(parents=True)
    (fw / "GLKit.tbd").write_text(
        "--- !tapi-tbd\ntbd-version: 4\ntargets: [ arm64-ios ]\n"
        "install-name: '/System/Library/Frameworks/GLKit.framework/GLKit'\n"
        "exports:\n  - targets: [ arm64-ios ]\n"
        "    objc-classes:    [ GLKBaseEffect, GLKTextureLoader ]\n...\n",
        encoding="utf-8",
    )
    synthesize_ios_sdk._inject_glkit_ios_views_stub(sdk, llvm_sys="ios")
    assert (fw / "Headers/GLKView.h").is_file()
    assert (fw / "Headers/GLKViewController.h").is_file()
    tbd_after = (fw / "GLKit.tbd").read_text(encoding="utf-8")
    assert "GLKView, GLKViewController, GLKBaseEffect" in tbd_after


def test_uikit_uidevice_imports_uigeometry(tmp_path: Path) -> None:
    sdk = tmp_path / "iPhoneOS27.2.sdk"
    hdrs = sdk / "System/Library/Frameworks/UIKit.framework/Headers"
    hdrs.mkdir(parents=True)
    uidevice = hdrs / "UIDevice.h"
    uidevice.write_text("#import <Foundation/Foundation.h>\n#import <UIKit/UIOrientation.h>\n", encoding="utf-8")
    synthesize_ios_sdk._patch_uikit_uidevice_geometry_import(sdk)
    assert "#import <UIKit/UIGeometry.h>" in uidevice.read_text(encoding="utf-8")


def test_visionos_header_availability_and_uikit_classes(tmp_path: Path) -> None:
    sdk = tmp_path / "XROS27.3.sdk"
    cm_hdr = sdk / "System/Library/Frameworks/CoreMotion.framework/Headers"
    cm_hdr.mkdir(parents=True)
    cm_file = cm_hdr / "CMMovementDisorderManager.h"
    cm_file.write_text(
        "typedef void (^CMMovementDisorderHandler)(NSArray *results) API_UNAVAILABLE(ios, macos, tvos);\n",
        encoding="utf-8",
    )
    uikit_fw = sdk / "System/Library/Frameworks/UIKit.framework"
    uikit_fw.mkdir(parents=True)
    uikit_tbd = uikit_fw / "UIKit.tbd"
    uikit_tbd.write_text(
        "--- !tapi-tbd\ntbd-version: 4\ntargets: [ arm64-xros ]\n"
        "exports:\n  - targets: [ arm64-xros ]\n"
        "    objc-classes:    [ UIView, UIViewController ]\n...\n",
        encoding="utf-8",
    )
    synthesize_ios_sdk._fix_visionos_header_availability_mismatches(sdk, llvm_sys="xros")
    assert "API_UNAVAILABLE(ios, macos, tvos, visionos)" in cm_file.read_text(encoding="utf-8")
    assert "UIWindowSceneGeometryPreferencesVision" in uikit_tbd.read_text(encoding="utf-8")


def test_export_toolchain_clears_bash_env_and_termux_ld_preload(tmp_path: Path) -> None:
    fake_sdk = tmp_path / "MacOSX15.2.sdk"
    (fake_sdk / "System/Library/Frameworks").mkdir(parents=True)
    (fake_sdk / "usr/lib").mkdir(parents=True)
    (fake_sdk / "usr/include").mkdir(parents=True)
    (fake_sdk / "usr/lib/libSystem.tbd").write_text("--- !tapi-tbd\ntbd-version: 4\n...\n", encoding="utf-8")
    (fake_sdk / "SDKSettings.json").write_text('{"Version":"15.2"}', encoding="utf-8")
    staged = fetch_apple_clt.stage_sdk(tmp_path / "work", local_sdk_path=str(fake_sdk))
    exported = export_env.export_toolchain_env(
        work_dir=tmp_path / "work",
        staged=staged,
        write_github_files=False,
    )
    assert exported.env_vars.get("BASH_ENV") == ""
    w_p = exported.wrappers["macos-arm64-clang"]
    w_sh = w_p.with_suffix("") if w_p.suffix.lower() == ".exe" else w_p
    assert "*libtermux-exec*) unset LD_PRELOAD" in w_sh.read_text(encoding="utf-8")

    res = common.run_cmd(
        [sys.executable, "-c", "import os; print(os.environ.get('LD_PRELOAD', 'CLEAN'))"],
        env={**dict(__import__("os").environ), "LD_PRELOAD": "/data/data/com.termux/files/usr/lib/libtermux-exec.so"},
        capture_output=True,
    )
    assert res.stdout.strip() == "CLEAN"


def test_package_ios_default_scene_manifest_prevents_ios27_brk() -> None:
    plist_bytes = package_ios.build_ios_info_plist(
        app_name="ExpoApp",
        bundle_id="dev.expo.app",
        display_name="ExpoApp",
        version="1",
        short_version="1.0.0",
        min_ios_version="18.0",
    )
    plist_dict = plistlib.loads(plist_bytes)
    assert plist_dict.get("UIApplicationSceneManifest") == {
        "UIApplicationSupportsMultipleScenes": False,
        "UISceneConfigurations": {},
    }


def test_swift_macro_entry_type_inference() -> None:
    parsed = swift_macro_plugin_server.parse_entry_var_decl("@Entry var isCompact = true")
    assert parsed is not None
    _, var_name, type_name, default_expr = parsed
    assert var_name == "isCompact"
    assert type_name == ""
    assert default_expr == "true"

    peers, diags = swift_macro_plugin_server.expand_entry_macro(
        macro_role="peer",
        decl_source="@Entry var isCompact = true",
        parent_source="extension EnvironmentValues {}",
    )
    assert not diags
    assert len(peers) == 1 and "__Key_isCompact" in peers[0] and "defaultValue = true" in peers[0]
    accessors, diags2 = swift_macro_plugin_server.expand_entry_macro(
        macro_role="accessor",
        decl_source="@Entry var isCompact = true",
        parent_source="extension EnvironmentValues {}",
    )
    assert not diags2 and len(accessors) == 2


def test_swiftpm_assembly_exts_and_objc_bundle_accessor() -> None:
    assert ".s" in swiftpm_dep_builder._C_EXTS
    assert ".S" in swiftpm_dep_builder._C_EXTS
    assert ".s" in xcodeproj_builder._C_EXTS
    assert ".S" in xcodeproj_builder._C_EXTS

    hdr, impl = swiftpm_dep_builder._synthesize_objc_bundle_accessor("DTCoreText", "DTCoreText")
    assert "DTCoreText_DTCoreText_SWIFTPM_MODULE_BUNDLE" in hdr
    assert 'NSString *bundleName = @"DTCoreText_DTCoreText";' in impl


def test_xcproj_jsonc_parser_and_xcodebuild_list(tmp_path: Path, capsys) -> None:
    proj_dir = tmp_path / "Demo.xcodeproj"
    proj_dir.mkdir(parents=True)
    xcproj_content = """// JSONC Xcode 26+ manifest
    {
      "configurations": ["Debug", "Release"],
      "targets": [
        {
          "name": "DemoApp",
          "product-type": "application", /* trailing comment */
        },
      ],
    }
    """
    (proj_dir / "project.xcproj").write_text(xcproj_content, encoding="utf-8")
    rc = xcodebuild_shim.main_xcodebuild(["-project", str(proj_dir), "-list", "-json"])
    assert rc == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed["project"]["name"] == "Demo"
    assert "DemoApp" in listed["project"]["targets"]


def test_ld64_wrapper_coalesces_multiple_rust_staticlibs_in_filelist(tmp_path: Path) -> None:
    clang_bin = common.find_llvm_tool("clang") or "/usr/bin/clang-21"
    ar_bin = common.find_llvm_tool("llvm-ar") or "/usr/bin/llvm-ar-21"
    nm_bin = common.find_llvm_tool("llvm-nm") or "/usr/bin/llvm-nm-21"
    if not Path(clang_bin).is_file() and not common.which_linux_tool(clang_bin):
        return

    c1 = tmp_path / "rust_a.c"
    c2 = tmp_path / "rust_b.c"
    c1.write_text("int rust_eh_personality(void) { return 1; }\nint crate_a_api(void) { return 10; }\n", encoding="utf-8")
    c2.write_text("int rust_eh_personality(void) { return 1; }\nint crate_b_api(void) { return 20; }\n", encoding="utf-8")
    o1, o2 = tmp_path / "a.o", tmp_path / "b.o"
    a1, a2 = tmp_path / "libffi_a.a", tmp_path / "libffi_b.a"
    subprocess.run([clang_bin, "-target", "arm64-apple-ios18.0", "-c", str(c1), "-o", str(o1)], check=True)
    subprocess.run([clang_bin, "-target", "arm64-apple-ios18.0", "-c", str(c2), "-o", str(o2)], check=True)
    subprocess.run([ar_bin, "rcs", str(a1), str(o1)], check=True)
    subprocess.run([ar_bin, "rcs", str(a2), str(o2)], check=True)

    flist = tmp_path / "Link.LinkFileList"
    flist.write_text(f"{a1}\n{a2}\n", encoding="utf-8")

    ctx = ld64_wrapper.LinkerContext(platform="ios")
    try:
        rewritten = ld64_wrapper._coalesce_duplicate_rust_staticlibs(["-filelist", str(flist)], ctx)
        assert rewritten[0] == "-filelist"
        new_entries = [Path(p) for p in Path(rewritten[1]).read_text(encoding="utf-8").splitlines() if p.strip()]
        assert len(new_entries) == 2
        nm_out = subprocess.check_output([nm_bin, "-m", str(new_entries[1])], text=True)
        assert "weak external _rust_eh_personality" in nm_out
    finally:
        ctx.cleanup()
