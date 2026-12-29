# SPDX-License-Identifier: Apache-2.0
"""Zero-Mac Tauri v2 iOS (.ipa) & macOS (.dmg) direct cross-builder (M16).

Bypasses `cargo tauri ios build`'s `xcode-script` callback loop entirely:
  - Parses `src-tauri/tauri.conf.json` & `src-tauri/Cargo.toml` for metadata, frontend
    dist build command, and Rust staticlib target name.
  - Cross-compiles `src-tauri` directly to `aarch64-apple-ios` staticlib via Cargo.
  - Discovers & compiles `src-tauri/gen/apple` Swift/Objective-C host sources (or emits
    a thin ObjC host invoking Tauri's `start_app()` FFI symbol), links `WebKit`/`UIKit`/
    `Metal` + `F28` Scene bridge (`IOS_SCENE_BRIDGE_OBJC_SRC` / `BRIDGE_CLASS_NAME`),
    aligns 8B `LC_SYMTAB.stroff` (`F24`), sanitizes entitlements (`F27`), and signs `.ipa`.
  - Also supports Tauri v2 macOS Universal / arm64 / x86_64 `.dmg` packaging via `package_macos`.
"""

from __future__ import annotations

import argparse
import json
import os
import plistlib
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

from src.common import (
    ensure_executable,
    find_llvm_tool,
    get_bool_input,
    get_input,
    get_work_dir,
    log_error,
    log_info,
    run_cmd,
    set_github_output,
    which_linux_tool,
)
from src.ios_scene_bridge import BRIDGE_CLASS_NAME, IOS_SCENE_BRIDGE_OBJC_SRC
from src.macho_align import align_bundle_machos, align_macho64_linkedit_stroff_file
from src.package_ios import package_ios, sanitize_entitlements_for_signing
from src.package_macos import SigningConfig, package_macos

DEFAULT_TAURI_IOS_NEEDED_FRAMEWORKS: tuple[str, ...] = ("WebKit",)

DEFAULT_TAURI_IOS_FRAMEWORKS: tuple[str, ...] = (
    "WebKit",
    "UIKit",
    "Metal",
    "QuartzCore",
    "CoreGraphics",
    "Foundation",
    "Security",
    "MobileCoreServices",
    "SystemConfiguration",
    "UniformTypeIdentifiers",
    "AVFoundation",
    "AudioToolbox",
    "CoreText",
)

TAURI_IOS_FALLBACK_MAIN_M = r"""#import <Foundation/Foundation.h>
#import <UIKit/UIKit.h>

extern void start_app(void);

int main(int argc, char *argv[]) {
    (void)argc;
    (void)argv;
    @autoreleasepool {
        start_app();
    }
    return 0;
}
"""


class TauriAppleBuildError(RuntimeError):
    """Raised when Tauri v2 iOS or macOS direct cross-building fails."""


@dataclass(frozen=True)
class TauriProjectConfig:
    """Parsed Tauri v2 workspace metadata (`tauri.conf.json` + `Cargo.toml`)."""

    project_root: Path
    src_tauri_dir: Path
    cargo_toml: Path
    tauri_conf: Path
    app_name: str
    bundle_id: str
    version: str
    crate_name: str
    lib_name: str
    frontend_dist: Path | None
    before_build_command: str
    icon_path: Path | None


@dataclass
class TauriGenAppleLayout:
    """Discovered native sources & assets inside `src-tauri/gen/apple`."""

    gen_apple_dir: Path | None
    swift_sources: list[Path] = field(default_factory=list)
    objc_sources: list[Path] = field(default_factory=list)
    include_dirs: list[Path] = field(default_factory=list)
    bridging_header: Path | None = None
    info_plist: Path | None = None
    entitlements_path: Path | None = None
    xcassets_dir: Path | None = None
    storyboards: list[Path] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Tauri v2 Configuration & `gen/apple` Parsing
# ---------------------------------------------------------------------------


def parse_tauri_config(
    project_dir: str | Path,
    *,
    src_tauri_subdir: str = "src-tauri",
    app_name: str = "",
    bundle_id: str = "",
    version: str = "",
) -> TauriProjectConfig:
    """Parse Tauri v2 `src-tauri/tauri.conf.json` and `src-tauri/Cargo.toml`."""
    root = Path(os.path.abspath(str(project_dir)))
    src_tauri = (root / src_tauri_subdir) if (root / src_tauri_subdir).is_dir() else root
    tauri_conf = src_tauri / "tauri.conf.json"
    cargo_toml = src_tauri / "Cargo.toml"
    if not cargo_toml.is_file():
        raise FileNotFoundError(f"Tauri Cargo.toml not found: {cargo_toml}")

    conf_data: dict[str, Any] = {}
    if tauri_conf.is_file():
        conf_data = json.loads(tauri_conf.read_text(encoding="utf-8"))

    cargo_raw = cargo_toml.read_text(encoding="utf-8", errors="replace")
    pkg_m = re.search(r'(?ms)^\[package\].*?^name\s*=\s*"([^"]+)"', cargo_raw)
    lib_m = re.search(r'(?ms)^\[lib\].*?^name\s*=\s*"([^"]+)"', cargo_raw)
    ver_m = re.search(r'(?ms)^\[package\].*?^version\s*=\s*"([^"]+)"', cargo_raw)

    crate_name = pkg_m.group(1).strip() if pkg_m else src_tauri.name
    lib_name = (lib_m.group(1).strip() if lib_m else crate_name).replace("-", "_")
    cargo_ver = ver_m.group(1).strip() if ver_m else "1.0.0"

    prod_name = str(
        conf_data.get("productName")
        or (conf_data.get("package") or {}).get("productName")
        or crate_name
    ).strip()
    ident = str(
        conf_data.get("identifier")
        or (conf_data.get("tauri") or {}).get("bundle", {}).get("identifier")
        or f"com.tauri.{re.sub(r'[^A-Za-z0-9]+', '', prod_name.lower()) or 'app'}"
    ).strip()
    conf_ver = str(
        conf_data.get("version")
        or (conf_data.get("package") or {}).get("version")
        or cargo_ver
    ).strip()

    build_cfg = conf_data.get("build") or {}
    raw_dist = str(build_cfg.get("frontendDist") or build_cfg.get("distDir") or "").strip()
    frontend_dist = (src_tauri / raw_dist).resolve() if raw_dist else None
    before_build = str(build_cfg.get("beforeBuildCommand") or "").strip()

    icon_path: Path | None = None
    bundle_cfg = conf_data.get("bundle") or (conf_data.get("tauri") or {}).get("bundle") or {}
    for icon_rel in bundle_cfg.get("icon") or []:
        cand = (src_tauri / str(icon_rel)).resolve()
        if cand.is_file() and cand.suffix.lower() in (".png", ".icns", ".webp", ".jpg", ".jpeg"):
            icon_path = cand
            break
    if icon_path is None:
        # F43: Auto-discover default Tauri icon paths when bundle.icon is omitted.
        for fallback in (
            src_tauri / "icons" / "icon.png",
            src_tauri / "icons" / "128x128@2x.png",
            src_tauri / "icons" / "icon.icns",
        ):
            if fallback.is_file():
                icon_path = fallback.resolve()
                break
    if icon_path is None and (src_tauri / "gen" / "apple").is_dir():
        for appicon in sorted((src_tauri / "gen" / "apple").rglob("AppIcon.appiconset")):
            if appicon.is_dir() and any(
                p.is_file() and p.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp") for p in appicon.iterdir()
            ):
                icon_path = appicon.resolve()
                break

    return TauriProjectConfig(
        project_root=root,
        src_tauri_dir=src_tauri,
        cargo_toml=cargo_toml,
        tauri_conf=tauri_conf,
        app_name=app_name.strip() or prod_name,
        bundle_id=bundle_id.strip() or ident,
        version=version.strip() or conf_ver,
        crate_name=crate_name,
        lib_name=lib_name,
        frontend_dist=frontend_dist,
        before_build_command=before_build,
        icon_path=icon_path,
    )


def discover_tauri_gen_apple_sources(src_tauri_dir: Path) -> TauriGenAppleLayout:
    """Scan `src-tauri/gen/apple` for Swift/ObjC host sources, bridging headers, Info.plist, and assets."""
    gen_dir = src_tauri_dir / "gen" / "apple"
    if not gen_dir.is_dir():
        return TauriGenAppleLayout(gen_apple_dir=None)

    swift_sources: list[Path] = []
    objc_sources: list[Path] = []
    inc_dirs: list[Path] = []
    bridging_hdr: Path | None = None
    info_plist: Path | None = None
    ent_path: Path | None = None
    xcassets_dir: Path | None = None
    storyboards: list[Path] = []

    sources_dir = gen_dir / "Sources"
    if sources_dir.is_dir():
        for fp in sorted(sources_dir.rglob("*")):
            if not fp.is_file():
                continue
            suf = fp.suffix.lower()
            if suf == ".swift":
                swift_sources.append(fp.resolve())
            elif suf in (".m", ".mm", ".c", ".cpp"):
                objc_sources.append(fp.resolve())
            elif suf in (".h", ".hpp"):
                if fp.parent.resolve() not in inc_dirs:
                    inc_dirs.append(fp.parent.resolve())
                if "bridging" in fp.name.lower() or fp.name == "bindings.h":
                    if bridging_hdr is None or "bridging" in fp.name.lower():
                        bridging_hdr = fp.resolve()

    for cand in sorted(gen_dir.rglob("Info.plist")):
        if ".xcodeproj" not in cand.as_posix():
            info_plist = cand.resolve()
            break
    for cand in sorted(gen_dir.rglob("*.entitlements")):
        ent_path = cand.resolve()
        break
    for cand in sorted(gen_dir.rglob("*.xcassets")):
        if cand.is_dir():
            xcassets_dir = cand.resolve()
            break
    storyboards = [p.resolve() for p in sorted(gen_dir.rglob("*.storyboard")) if p.is_file()]

    return TauriGenAppleLayout(
        gen_apple_dir=gen_dir.resolve(),
        swift_sources=swift_sources,
        objc_sources=objc_sources,
        include_dirs=inc_dirs,
        bridging_header=bridging_hdr,
        info_plist=info_plist,
        entitlements_path=ent_path,
        xcassets_dir=xcassets_dir,
        storyboards=storyboards,
    )


# ---------------------------------------------------------------------------
# Direct Cargo Staticlib Build (Zero `xcode-script` Callback Loop)
# ---------------------------------------------------------------------------


def build_tauri_ios_cargo_command(
    cfg: TauriProjectConfig,
    *,
    cargo_bin: str = "cargo",
    release: bool = True,
    target_dir: Path | None = None,
    features: Sequence[str] = (),
) -> list[str]:
    """Construct direct `cargo rustc --target aarch64-apple-ios --crate-type staticlib` command."""
    cmd = [
        cargo_bin,
        "rustc",
        "--manifest-path",
        str(cfg.cargo_toml),
        "--target",
        "aarch64-apple-ios",
        "--lib",
        "--crate-type",
        "staticlib",
    ]
    if release:
        cmd.append("--release")
    if target_dir is not None:
        cmd.extend(["--target-dir", str(target_dir)])
    if features:
        cmd.extend(["--features", ",".join(features)])
    return cmd


def compile_tauri_ios_rust_staticlib(
    cfg: TauriProjectConfig,
    *,
    release: bool = True,
    target_dir: Path | None = None,
    features: Sequence[str] = (),
) -> Path:
    """Cross-compile `src-tauri` directly to `aarch64-apple-ios` staticlib without `xcode-script`."""
    cargo_bin = shutil.which("cargo") or which_linux_tool("cargo")
    if not cargo_bin:
        raise TauriAppleBuildError("Rust 'cargo' binary is required on PATH to cross-compile Tauri.")

    cmd = build_tauri_ios_cargo_command(
        cfg,
        cargo_bin=cargo_bin,
        release=release,
        target_dir=target_dir,
        features=features,
    )
    log_info(f"Cross-compiling Tauri crate {cfg.crate_name} directly to aarch64-apple-ios staticlib...")
    run_cmd(cmd, cwd=cfg.src_tauri_dir)

    profile = "release" if release else "debug"
    tdir = target_dir if target_dir is not None else (cfg.src_tauri_dir / "target")
    out_dir = tdir / "aarch64-apple-ios" / profile
    expected = out_dir / f"lib{cfg.lib_name}.a"
    if expected.is_file():
        return expected.resolve()
    cands = sorted(out_dir.glob("lib*.a"))
    if cands:
        return cands[0].resolve()
    raise TauriAppleBuildError(f"Cargo staticlib build did not produce {expected}")


def _run_frontend_build_if_needed(
    cfg: TauriProjectConfig,
    *,
    build_frontend: bool,
    frontend_build_cmd: str = "",
) -> None:
    if not build_frontend:
        return
    eff_cmd = frontend_build_cmd.strip() or cfg.before_build_command
    if not eff_cmd:
        return
    log_info(f"Building Tauri frontend assets: {eff_cmd}")
    subprocess.run(eff_cmd, shell=True, cwd=str(cfg.project_root), check=True)


def _find_ios_clang(cxx: bool = False) -> str:
    names = ("ios-arm64-clang++", "clang++") if cxx else ("ios-arm64-clang", "clang")
    for name in names:
        hit = which_linux_tool(name) or shutil.which(name)
        if hit:
            return hit
    llvm = find_llvm_tool("clang++" if cxx else "clang")
    if llvm:
        return llvm
    raise TauriAppleBuildError(f"Required iOS compiler not found on PATH: {names[0]}")


def build_tauri_ios(
    *,
    project_dir: str | Path = ".",
    src_tauri_subdir: str = "src-tauri",
    app_name: str = "",
    bundle_id: str = "",
    version: str = "1",
    short_version: str = "",
    min_ios_version: str = "16.0",
    build_frontend: bool = False,
    frontend_build_cmd: str = "",
    release: bool = True,
    features: Sequence[str] = (),
    staticlib_path: str = "",
    allow_local_networking: bool = True,
    strip_symbols: bool = True,
    codesign_identity: str = "adhoc",
    p12_file: str = "",
    p12_base64: str = "",
    p12_password: str = "",
    windows_cert_thumbprint: str = "",
    mobileprovision_file: str = "",
    mobileprovision_base64: str = "",
    entitlements_path: str = "",
    preserve_raw_entitlements: bool = False,
    output_dir: str = "dist-tauri-ios",
    ipa_out: str = "",
    check_linkage: bool = True,
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """End-to-end zero-Mac Tauri v2 iOS direct cross-build bypassing `xcode-script` -> signed `.ipa`."""
    cfg = parse_tauri_config(
        project_dir,
        src_tauri_subdir=src_tauri_subdir,
        app_name=app_name,
        bundle_id=bundle_id,
        version=short_version,
    )
    wd = work_dir or get_work_dir(prefix="tauri-ios-", register_scrub=True)

    # 1. Optional frontend build
    _run_frontend_build_if_needed(
        cfg, build_frontend=build_frontend, frontend_build_cmd=frontend_build_cmd
    )

    # 2. Direct aarch64-apple-ios Rust staticlib compilation
    if staticlib_path.strip():
        rust_a = Path(os.path.abspath(staticlib_path.strip()))
        if not rust_a.is_file():
            raise FileNotFoundError(f"Explicit Tauri staticlib not found: {rust_a}")
    else:
        rust_a = compile_tauri_ios_rust_staticlib(
            cfg, release=release, target_dir=wd / "cargo-target", features=features
        )

    # 3. Parse gen/apple host sources + compile with F28 Scene bridge
    gen_layout = discover_tauri_gen_apple_sources(cfg.src_tauri_dir)
    clang = _find_ios_clang(cxx=False)
    is_wrapped = Path(clang).stem.lower().startswith("ios-arm64-clang")
    base_flags = [] if is_wrapped else ["-target", f"arm64-apple-ios{min_ios_version}"]
    ios_sdk = os.environ.get("IPHONEOS_SDKROOT", "").strip() or os.environ.get("SDKROOT", "").strip()
    if not is_wrapped and ios_sdk and Path(ios_sdk).is_dir():
        base_flags.extend(["-isysroot", ios_sdk])

    obj_dir = wd / "obj"
    obj_dir.mkdir(parents=True, exist_ok=True)
    compiled_objs: list[Path] = []

    # Compile F28 Scene bridge directly into executable so WKWebView UIWindow is losslessly adopted
    bridge_m = wd / "apple_cross_scene_bridge.m"
    bridge_m.write_text(IOS_SCENE_BRIDGE_OBJC_SRC, encoding="utf-8")
    bridge_o = obj_dir / "apple_cross_scene_bridge.o"
    run_cmd([clang, *base_flags, "-ObjC", "-fobjc-arc", "-O2", "-c", str(bridge_m), "-o", str(bridge_o)])
    compiled_objs.append(bridge_o)

    if gen_layout.objc_sources:
        for idx, src in enumerate(gen_layout.objc_sources):
            out_o = obj_dir / f"gen_{idx}_{src.stem}.o"
            run_cmd(
                [
                    clang,
                    *base_flags,
                    "-ObjC",
                    "-fobjc-arc",
                    "-O2",
                    *[f"-I{d}" for d in gen_layout.include_dirs],
                    "-c",
                    str(src),
                    "-o",
                    str(out_o),
                ]
            )
            compiled_objs.append(out_o)

    if gen_layout.swift_sources:
        swiftc = which_linux_tool("ios-arm64-swiftc") or shutil.which("ios-arm64-swiftc")
        if not swiftc:
            raise TauriAppleBuildError(
                "Tauri gen/apple contains Swift sources but 'ios-arm64-swiftc' is missing from PATH."
            )
        sw_o = obj_dir / "tauri_gen_swift.o"
        sw_cmd = [
            swiftc,
            "-parse-as-library",
            "-module-name",
            re.sub(r"[^A-Za-z0-9_]+", "_", cfg.app_name),
            *[f"-I{d}" for d in gen_layout.include_dirs],
            "-c",
            *[str(s) for s in gen_layout.swift_sources],
            "-o",
            str(sw_o),
        ]
        if gen_layout.bridging_header is not None:
            sw_cmd.extend(["-import-objc-header", str(gen_layout.bridging_header)])
        run_cmd(sw_cmd)
        compiled_objs.append(sw_o)

    if not gen_layout.objc_sources and not gen_layout.swift_sources:
        main_m = wd / "tauri_main.m"
        main_m.write_text(TAURI_IOS_FALLBACK_MAIN_M, encoding="utf-8")
        main_o = obj_dir / "tauri_main.o"
        run_cmd([clang, *base_flags, "-ObjC", "-fobjc-arc", "-O2", "-c", str(main_m), "-o", str(main_o)])
        compiled_objs.append(main_o)

    # 4. Link Tauri iOS Mach-O executable with WebKit + UIKit + Metal + Rust staticlib
    app_bin = wd / cfg.app_name
    link_cmd = [
        clang,
        *base_flags,
        "-ObjC",
        "-fobjc-arc",
        "-Wl,-rpath,@executable_path/Frameworks",
        *[str(o) for o in compiled_objs],
        "-Wl,-force_load",
        str(rust_a),
        *[f"-Wl,-needed_framework,{fw}" for fw in DEFAULT_TAURI_IOS_NEEDED_FRAMEWORKS],
        *[
            arg
            for fw in DEFAULT_TAURI_IOS_FRAMEWORKS
            if fw not in DEFAULT_TAURI_IOS_NEEDED_FRAMEWORKS
            for arg in ("-framework", fw)
        ],
        "-lc++",
        "-lz",
        "-liconv",
        "-o",
        str(app_bin),
    ]
    run_cmd(link_cmd)
    ensure_executable([app_bin])
    align_macho64_linkedit_stroff_file(app_bin)

    # 5. Stage resources, F27 entitlements, F28 Scene delegate + UILaunchScreen, and sign .ipa
    res_stage = wd / "resources"
    res_stage.mkdir(parents=True, exist_ok=True)
    if gen_layout.xcassets_dir is not None:
        from src.xcassets_compiler import compile_xcassets

        compile_xcassets(gen_layout.xcassets_dir, res_stage, platform="ios")
    for sb in gen_layout.storyboards:
        from src.apple_asset_compilers import compile_ib_asset

        compile_ib_asset(sb, res_stage, module_name=cfg.app_name, platform="ios")

    raw_ent = entitlements_path.strip() or (str(gen_layout.entitlements_path) if gen_layout.entitlements_path else "")
    effective_ent = ""
    if raw_ent:
        sanitized_ent = wd / "sanitized.entitlements.plist"
        ent_mode = "profile" if mobileprovision_file.strip() else "adhoc"
        sanitize_entitlements_for_signing(
            raw_ent,
            sanitized_ent,
            mode=ent_mode,
            bundle_id=cfg.bundle_id,
            profile_path=mobileprovision_file.strip() or None,
            preserve_raw=preserve_raw_entitlements,
        )
        effective_ent = str(sanitized_ent)

    pkg_res = package_ios(
        app_name=cfg.app_name,
        bundle_id=cfg.bundle_id,
        version=version,
        short_version=short_version or cfg.version,
        min_ios_version=min_ios_version,
        arm64_binary=str(app_bin),
        icon_path=str(cfg.icon_path) if cfg.icon_path else "",
        info_plist_path=str(gen_layout.info_plist) if gen_layout.info_plist else "",
        resources_dir=str(res_stage),
        scene_delegate_class=BRIDGE_CLASS_NAME,
        allow_local_networking=allow_local_networking,
        strip_symbols=strip_symbols,
        codesign_identity=codesign_identity,
        p12_file=p12_file,
        p12_base64=p12_base64,
        p12_password=p12_password,
        windows_cert_thumbprint=windows_cert_thumbprint,
        mobileprovision_file=mobileprovision_file,
        mobileprovision_base64=mobileprovision_base64,
        entitlements_path=effective_ent,
        preserve_raw_entitlements=preserve_raw_entitlements,
        output_dir=output_dir,
        ipa_out=ipa_out,
        check_linkage=check_linkage,
        work_dir=wd,
    )
    app_path = Path(str(pkg_res["app-path"]))
    align_bundle_machos(app_path)

    return {
        "app-path": str(app_path),
        "ipa-path": str(pkg_res.get("ipa-path", "")),
        "dmg-path": "",
        "staticlib-path": str(rust_a),
        "scene-bridge-class": BRIDGE_CLASS_NAME,
    }


def build_tauri_macos(
    *,
    project_dir: str | Path = ".",
    src_tauri_subdir: str = "src-tauri",
    app_name: str = "",
    bundle_id: str = "",
    version: str = "",
    min_macos_version: str = "13.0",
    arch: str = "arm64",
    build_frontend: bool = False,
    frontend_build_cmd: str = "",
    release: bool = True,
    features: Sequence[str] = (),
    strip_symbols: bool = True,
    codesign_identity: str = "adhoc",
    p12_file: str = "",
    p12_base64: str = "",
    p12_password: str = "",
    windows_cert_thumbprint: str = "",
    entitlements_path: str = "",
    output_dir: str = "dist-tauri-macos",
    dmg_out: str = "",
    check_linkage: bool = True,
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """Direct Tauri v2 macOS cross-build (`aarch64`/`x86_64`/`universal`) -> signed `UDZO` `.dmg`."""
    cfg = parse_tauri_config(
        project_dir,
        src_tauri_subdir=src_tauri_subdir,
        app_name=app_name,
        bundle_id=bundle_id,
        version=version,
    )
    wd = work_dir or get_work_dir(prefix="tauri-macos-", register_scrub=True)
    _run_frontend_build_if_needed(
        cfg, build_frontend=build_frontend, frontend_build_cmd=frontend_build_cmd
    )

    cargo_bin = shutil.which("cargo") or which_linux_tool("cargo")
    if not cargo_bin:
        raise TauriAppleBuildError("Rust 'cargo' binary is required on PATH to cross-compile Tauri macOS.")

    req_arch = (arch or "arm64").strip().lower()
    targets: list[tuple[str, str]] = []
    if req_arch in ("arm64", "aarch64"):
        targets.append(("arm64", "aarch64-apple-darwin"))
    elif req_arch in ("x86_64", "x64"):
        targets.append(("x64", "x86_64-apple-darwin"))
    elif req_arch == "universal":
        targets.extend([("arm64", "aarch64-apple-darwin"), ("x64", "x86_64-apple-darwin")])
    else:
        raise ValueError(f"Unsupported Tauri macOS arch {arch!r}; expected arm64, x86_64, or universal")

    profile = "release" if release else "debug"
    tdir = wd / "cargo-target"
    built_bins: dict[str, str] = {}
    for label, triple in targets:
        cmd = [
            cargo_bin,
            "build",
            "--manifest-path",
            str(cfg.cargo_toml),
            "--target",
            triple,
            "--target-dir",
            str(tdir),
        ]
        if release:
            cmd.append("--release")
        if features:
            cmd.extend(["--features", ",".join(features)])
        run_cmd(cmd, cwd=cfg.src_tauri_dir)
        bin_path = tdir / triple / profile / cfg.crate_name
        if not bin_path.is_file():
            raise TauriAppleBuildError(f"Cargo macOS build did not produce binary {bin_path}")
        align_macho64_linkedit_stroff_file(bin_path)
        built_bins[label] = str(bin_path)

    signing_cfg = SigningConfig(
        identity=codesign_identity,
        p12_file=p12_file,
        p12_base64=p12_base64,
        p12_password=p12_password,
        windows_cert_thumbprint=windows_cert_thumbprint,
        entitlements_path=entitlements_path,
    )
    pkg_res = package_macos(
        app_name=cfg.app_name,
        bundle_id=cfg.bundle_id,
        version=cfg.version,
        min_macos_version=min_macos_version,
        arm64_binary=built_bins.get("arm64", ""),
        x64_binary=built_bins.get("x64", ""),
        universal=(req_arch == "universal"),
        icon_path=str(cfg.icon_path) if cfg.icon_path else "",
        strip_symbols=strip_symbols,
        check_linkage=check_linkage,
        signing_cfg=signing_cfg,
        output_dir=output_dir,
        dmg_out=dmg_out,
        build_dmg=True,
    )
    dmg_path = pkg_res.get("dmg-universal-path") or pkg_res.get("dmg-arm64-path") or pkg_res.get("dmg-x64-path") or ""
    return {
        "app-path": str(pkg_res.get("app-path", "")),
        "ipa-path": "",
        "dmg-path": str(dmg_path),
    }


def run() -> dict[str, Any]:
    """GitHub Action & `src.cli` entrypoint for `build-tauri-ios` (supports `ios` and `macos`)."""
    platform = get_input("platform", "ios").strip().lower()
    raw_features = get_input("features", "")
    feats = [f.strip() for f in raw_features.replace(",", "\n").splitlines() if f.strip()]

    if platform in ("macos", "osx", "darwin"):
        res = build_tauri_macos(
            project_dir=get_input("project-dir", "."),
            src_tauri_subdir=get_input("src-tauri-subdir", "src-tauri"),
            app_name=get_input("app-name", ""),
            bundle_id=get_input("bundle-id", ""),
            version=get_input("version", ""),
            min_macos_version=get_input("min-macos-version", "13.0"),
            arch=get_input("arch", "arm64"),
            build_frontend=get_bool_input("build-frontend", False),
            frontend_build_cmd=get_input("frontend-build-cmd", ""),
            release=get_bool_input("release", True),
            features=feats,
            strip_symbols=get_bool_input("strip-symbols", True),
            codesign_identity=get_input("codesign-identity", "adhoc"),
            p12_file=get_input("p12-file", ""),
            p12_base64=get_input("p12-base64", ""),
            p12_password=get_input("p12-password", ""),
            windows_cert_thumbprint=get_input("windows-cert-thumbprint", ""),
            entitlements_path=get_input("entitlements-path", ""),
            output_dir=get_input("output-dir", "dist-tauri-macos"),
            dmg_out=get_input("dmg-out", ""),
            check_linkage=get_bool_input("check-linkage", True),
        )
    elif platform in ("ios", "iphoneos"):
        res = build_tauri_ios(
            project_dir=get_input("project-dir", "."),
            src_tauri_subdir=get_input("src-tauri-subdir", "src-tauri"),
            app_name=get_input("app-name", ""),
            bundle_id=get_input("bundle-id", ""),
            version=get_input("version", "1"),
            short_version=get_input("short-version", ""),
            min_ios_version=get_input("min-ios-version", "16.0"),
            build_frontend=get_bool_input("build-frontend", False),
            frontend_build_cmd=get_input("frontend-build-cmd", ""),
            release=get_bool_input("release", True),
            features=feats,
            staticlib_path=get_input("staticlib-path", ""),
            allow_local_networking=get_bool_input("allow-local-networking", True),
            strip_symbols=get_bool_input("strip-symbols", True),
            codesign_identity=get_input("codesign-identity", "adhoc"),
            p12_file=get_input("p12-file", ""),
            p12_base64=get_input("p12-base64", ""),
            p12_password=get_input("p12-password", ""),
            windows_cert_thumbprint=get_input("windows-cert-thumbprint", ""),
            mobileprovision_file=get_input("mobileprovision-file", ""),
            mobileprovision_base64=get_input("mobileprovision-base64", ""),
            entitlements_path=get_input("entitlements-path", ""),
            preserve_raw_entitlements=get_bool_input("preserve-raw-entitlements", False),
            output_dir=get_input("output-dir", "dist-tauri-ios"),
            ipa_out=get_input("ipa-out", ""),
            check_linkage=get_bool_input("check-linkage", True),
        )
    else:
        raise ValueError(f"Unsupported Tauri Apple platform {platform!r}; expected 'ios' or 'macos'.")

    for key, val in res.items():
        set_github_output(key, str(val))
    return res


def main(argv: list[str] | None = None) -> int:
    """Standalone CLI entrypoint (`python -m src.tauri_ios_builder`)."""
    parser = argparse.ArgumentParser(
        description="Zero-Mac Tauri v2 iOS (.ipa) and macOS (.dmg) direct cross-builder"
    )
    parser.add_argument("--platform", default="ios", choices=["ios", "macos"])
    parser.add_argument("--project-dir", default=".")
    parser.add_argument("--src-tauri-subdir", default="src-tauri")
    parser.add_argument("--app-name", default="")
    parser.add_argument("--bundle-id", default="")
    parser.add_argument("--version", default="1")
    parser.add_argument("--short-version", default="")
    parser.add_argument("--min-macos-version", default="13.0")
    parser.add_argument("--min-ios-version", default="16.0")
    parser.add_argument("--arch", default="arm64")
    parser.add_argument("--build-frontend", action="store_true")
    parser.add_argument("--frontend-build-cmd", default="")
    parser.add_argument("--debug", action="store_true")
    parser.add_argument("--feature", action="append", default=[])
    parser.add_argument("--staticlib-path", default="")
    parser.add_argument("--no-strip", action="store_true")
    parser.add_argument("--codesign-identity", default="adhoc")
    parser.add_argument("--p12-file", default="")
    parser.add_argument("--mobileprovision-file", default="")
    parser.add_argument("--entitlements-path", default="")
    parser.add_argument("--output-dir", default="dist-tauri-ios")
    parser.add_argument("--dmg-out", default="")
    parser.add_argument("--ipa-out", default="")
    parser.add_argument("--no-check-linkage", action="store_true")
    args = parser.parse_args(argv)

    try:
        if args.platform == "macos":
            res = build_tauri_macos(
                project_dir=args.project_dir,
                src_tauri_subdir=args.src_tauri_subdir,
                app_name=args.app_name,
                bundle_id=args.bundle_id,
                version=args.short_version or args.version,
                min_macos_version=args.min_macos_version,
                arch=args.arch,
                build_frontend=args.build_frontend,
                frontend_build_cmd=args.frontend_build_cmd,
                release=not args.debug,
                features=args.feature,
                strip_symbols=not args.no_strip,
                codesign_identity=args.codesign_identity,
                p12_file=args.p12_file,
                entitlements_path=args.entitlements_path,
                output_dir=args.output_dir,
                dmg_out=args.dmg_out,
                check_linkage=not args.no_check_linkage,
            )
        else:
            res = build_tauri_ios(
                project_dir=args.project_dir,
                src_tauri_subdir=args.src_tauri_subdir,
                app_name=args.app_name,
                bundle_id=args.bundle_id,
                version=args.version,
                short_version=args.short_version,
                min_ios_version=args.min_ios_version,
                build_frontend=args.build_frontend,
                frontend_build_cmd=args.frontend_build_cmd,
                release=not args.debug,
                features=args.feature,
                staticlib_path=args.staticlib_path,
                strip_symbols=not args.no_strip,
                codesign_identity=args.codesign_identity,
                p12_file=args.p12_file,
                mobileprovision_file=args.mobileprovision_file,
                entitlements_path=args.entitlements_path,
                output_dir=args.output_dir,
                ipa_out=args.ipa_out,
                check_linkage=not args.no_check_linkage,
            )
        print(json.dumps(res, indent=2))
        return 0
    except Exception as exc:
        log_error(str(exc))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
