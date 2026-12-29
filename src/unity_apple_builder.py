# SPDX-License-Identifier: Apache-2.0
"""Zero-Mac Unity StandaloneOSX (.dmg) & Unity-iPhone IL2CPP (.ipa) cross-builder (M12).

Supports two zero-Mac workflows for Unity projects exported on Windows or Linux (`game-ci`):
  1. `StandaloneOSX` macOS mode (`build_unity_macos`):
     - Restores NTFS-lost `0o755` executable bits across `Contents/MacOS/*`,
       `MonoBleedingEdge/**`, `UnityPlayer.dylib`, `GameAssembly.dylib`, and plugins.
     - Synthesizes Unity Hardened Runtime entitlements (`allow-jit`,
       `allow-unsigned-executable-memory`, `disable-library-validation`) covering
       `UnityPlayer.dylib`, `GameAssembly.dylib`, `Contents/Plugins/*.bundle`, and `.app`.
     - Bottom-up signs via `package_macos` and packs a `UDZO` `.dmg`.
  2. `Unity-iPhone` IL2CPP iOS zero-Xcode direct mode (`build_unity_ios_il2cpp`):
     - Parses Windows/Linux Unity `-buildTarget iOS` export (`Unity-iPhone.xcodeproj`,
       `Classes/*.{m,mm}`, `Il2CppOutputProject/Source/il2cppOutput/*.cpp`,
       `Libraries/libiPhone-lib.a`, `baselib.a`, `Data/`).
     - Compiles Clang PCH precompiled headers + multi-core parallel compilation
       (`ThreadPoolExecutor`) of `Il2CppOutputProject` + `Classes`.
     - Links `UnityFramework.framework` + `Unity-iPhone.app`, aligns 8B `LC_SYMTAB.stroff`
       (`F24`), sanitizes entitlements (`F27`), and signs `.ipa`.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import plistlib
import re
import shutil
import struct
import sys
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
    log_warn,
    run_cmd,
    set_github_output,
    which_linux_tool,
)
from src.macho_align import align_bundle_machos, align_macho64_linkedit_stroff_file
from src.package_ios import package_ios, sanitize_entitlements_for_signing
from src.package_macos import SigningConfig, package_macos
from src.verify_artifacts import is_macho_file

UNITY_HARDENED_RUNTIME_ENTITLEMENTS: dict[str, bool] = {
    "com.apple.security.cs.allow-jit": True,
    "com.apple.security.cs.allow-unsigned-executable-memory": True,
    "com.apple.security.cs.disable-library-validation": True,
}

DEFAULT_UNITY_IOS_FRAMEWORKS: tuple[str, ...] = (
    "UIKit",
    "Foundation",
    "Metal",
    "MetalKit",
    "QuartzCore",
    "CoreGraphics",
    "AudioToolbox",
    "AVFoundation",
    "CoreMedia",
    "CoreMotion",
    "GameController",
    "CoreHaptics",
    "CoreText",
    "SystemConfiguration",
    "Security",
    "WebKit",
    "CFNetwork",
)

DEFAULT_UNITY_IOS_WEAK_FRAMEWORKS: tuple[str, ...] = (
    "CoreHaptics",
    "GameController",
    "StoreKit",
)


class UnityAppleBuildError(RuntimeError):
    """Raised when Unity StandaloneOSX or Unity-iPhone IL2CPP cross-building fails."""


@dataclass
class UnityIosExportLayout:
    """Parsed directory layout of a Unity `-buildTarget iOS` export."""

    export_root: Path
    xcodeproj_path: Path | None
    app_name: str
    bundle_id: str
    classes_dir: Path
    il2cpp_source_dir: Path | None
    il2cpp_root_dir: Path | None
    libraries_dir: Path
    data_dir: Path | None
    info_plist_path: Path | None
    entitlements_path: Path | None
    pch_path: Path | None
    main_source: Path | None
    classes_sources: list[Path] = field(default_factory=list)
    il2cpp_sources: list[Path] = field(default_factory=list)
    plugin_sources: list[Path] = field(default_factory=list)
    static_libs: list[Path] = field(default_factory=list)
    include_dirs: list[Path] = field(default_factory=list)


# ---------------------------------------------------------------------------
# StandaloneOSX macOS Mode (0o755 Restore + Hardened Runtime + UDZO .dmg)
# ---------------------------------------------------------------------------


def restore_unity_macos_permissions(app_bundle: str | Path) -> list[Path]:
    """Restore NTFS-lost `0o755` executable permissions on Unity StandaloneOSX binaries."""
    root = Path(app_bundle).resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"Unity StandaloneOSX .app bundle not found: {root}")

    restored: list[Path] = []
    contents = root / "Contents"

    # 1. Contents/MacOS/*
    macos_dir = contents / "MacOS"
    if macos_dir.is_dir():
        for entry in sorted(macos_dir.rglob("*")):
            if entry.is_file() and not entry.is_symlink():
                ensure_executable([entry])
                restored.append(entry)

    # 2. MonoBleedingEdge/** (both Contents/MonoBleedingEdge and Contents/Frameworks/MonoBleedingEdge)
    for mono_dir in (
        contents / "MonoBleedingEdge",
        contents / "Frameworks" / "MonoBleedingEdge",
    ):
        if mono_dir.is_dir():
            for entry in sorted(mono_dir.rglob("*")):
                if entry.is_file() and not entry.is_symlink():
                    if entry.suffix.lower() in (".dylib", ".so", "") or is_macho_file(entry):
                        ensure_executable([entry])
                        restored.append(entry)

    # 3. UnityPlayer.dylib, GameAssembly.dylib, and Contents/Plugins/*.bundle binaries
    seen_restored: set[str] = {str(p.resolve()).lower() if os.name == "nt" else str(p.resolve()) for p in restored}
    seen_subs: set[str] = set()
    for sub in (contents / "Frameworks", contents / "Plugins", contents / "PlugIns"):
        if not sub.is_dir():
            continue
        sub_key = str(sub.resolve()).lower() if os.name == "nt" else str(sub.resolve())
        if sub_key in seen_subs:
            continue
        seen_subs.add(sub_key)
        for entry in sorted(sub.rglob("*")):
            if not entry.is_file() or entry.is_symlink():
                continue
            if (
                entry.name in ("UnityPlayer.dylib", "GameAssembly.dylib")
                or entry.suffix.lower() in (".dylib", ".so")
                or entry.parent.name == "MacOS"
                or is_macho_file(entry)
            ):
                ek = str(entry.resolve()).lower() if os.name == "nt" else str(entry.resolve())
                if ek not in seen_restored:
                    ensure_executable([entry])
                    restored.append(entry)
                    seen_restored.add(ek)

    return restored


def build_unity_hardened_entitlements(
    output_path: str | Path,
    *,
    base_entitlements_path: str | Path | None = None,
    extra_entitlements: Mapping[str, Any] | None = None,
) -> Path:
    """Emit a pure-LF XML entitlements plist containing Unity Hardened Runtime keys."""
    merged: dict[str, Any] = {}
    if base_entitlements_path is not None and str(base_entitlements_path).strip():
        src = Path(base_entitlements_path)
        if not src.is_file():
            raise FileNotFoundError(f"Base entitlements plist not found: {src}")
        loaded = plistlib.loads(src.read_bytes())
        if isinstance(loaded, dict):
            merged.update(loaded)
    merged.update(UNITY_HARDENED_RUNTIME_ENTITLEMENTS)
    if extra_entitlements:
        merged.update(extra_entitlements)

    dst = Path(output_path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    xml_bytes = plistlib.dumps(merged, fmt=plistlib.FMT_XML, sort_keys=True).replace(b"\r\n", b"\n")
    dst.write_bytes(xml_bytes)
    return dst


_LC_LOAD_DYLIB_CMDS = frozenset({0x0C, 0x80000018, 0x18, 0x8000001F, 0x1F, 0x20, 0x80000023, 0x23})
_VERSIONED_DYLIB_RE = re.compile(r"^(@(?:rpath|loader_path|executable_path)/)(.+?)\.\d+(?:\.\d+)*\.dylib$")


def _rewrite_macho_slice_versioned_rpaths(
    buf: bytearray,
    slice_off: int,
    slice_size: int,
    sibling_dir: Path,
) -> list[tuple[str, str]]:
    """Rewrite unresolved versioned `@rpath/libX.1.2.3.dylib` -> `@rpath/libX.dylib` in-place when sibling exists."""
    if slice_off + 32 > len(buf) or slice_size < 32:
        return []
    magic = struct.unpack_from("<I", buf, slice_off)[0]
    if magic != 0xFEEDFACF:
        return []
    ncmds = struct.unpack_from("<I", buf, slice_off + 16)[0]
    off = slice_off + 32
    end = slice_off + slice_size
    rewrites: list[tuple[str, str]] = []
    for _ in range(ncmds):
        if off + 8 > end:
            break
        cmd, cmdsize = struct.unpack_from("<2I", buf, off)
        if cmdsize < 8 or off + cmdsize > end:
            break
        if cmd in _LC_LOAD_DYLIB_CMDS and cmdsize >= 24:
            name_off = struct.unpack_from("<I", buf, off + 8)[0]
            if 24 <= name_off < cmdsize:
                str_start = off + name_off
                raw_slice = bytes(buf[str_start : off + cmdsize])
                nul_idx = raw_slice.find(b"\x00")
                old_bytes = raw_slice[:nul_idx] if nul_idx >= 0 else raw_slice
                old_str = old_bytes.decode("utf-8", errors="replace")
                m = _VERSIONED_DYLIB_RE.match(old_str)
                if m:
                    prefix, stem = m.group(1), m.group(2)
                    old_basename = old_str[len(prefix) :]
                    unversioned_basename = f"{stem}.dylib"
                    new_str = f"{prefix}{unversioned_basename}"
                    new_bytes = new_str.encode("utf-8")
                    if (
                        not (sibling_dir / old_basename).exists()
                        and (sibling_dir / unversioned_basename).is_file()
                        and len(new_bytes) < (cmdsize - name_off)
                    ):
                        slot_len = cmdsize - name_off
                        buf[str_start : str_start + slot_len] = new_bytes + b"\x00" * (slot_len - len(new_bytes))
                        rewrites.append((old_str, new_str))
        off += cmdsize
    return rewrites


def normalize_unity_plugin_rpath_aliases(app_bundle: str | Path) -> list[tuple[Path, str, str]]:
    """Fix Unity PlugIns dylibs referencing unbundled versioned `@rpath/libfoo.X.Y.dylib` when `libfoo.dylib` exists."""
    root = Path(app_bundle).resolve()
    contents = root / "Contents"
    changes: list[tuple[Path, str, str]] = []
    seen_dirs: set[str] = set()
    for sub in (contents / "PlugIns", contents / "Plugins", contents / "Frameworks"):
        if not sub.is_dir():
            continue
        sk = str(sub.resolve()).lower() if os.name == "nt" else str(sub.resolve())
        if sk in seen_dirs:
            continue
        seen_dirs.add(sk)
        for entry in sorted(sub.rglob("*.dylib")):
            if not entry.is_file() or entry.is_symlink() or not is_macho_file(entry):
                continue
            raw = bytearray(entry.read_bytes())
            if len(raw) < 32:
                continue
            magic_be = struct.unpack_from(">I", raw, 0)[0]
            slices: list[tuple[int, int]] = []
            if magic_be == 0xCAFEBABE:
                nfat = struct.unpack_from(">I", raw, 4)[0]
                for i in range(nfat):
                    _ct, _cst, s_off, s_sz, _al = struct.unpack_from(">IIIII", raw, 8 + i * 20)
                    slices.append((s_off, s_sz))
            elif magic_be == 0xCAFEBABF:
                nfat = struct.unpack_from(">I", raw, 4)[0]
                for i in range(nfat):
                    _ct, _cst, s_off, s_sz, _al, _res = struct.unpack_from(">IIQQII", raw, 8 + i * 32)
                    slices.append((s_off, s_sz))
            else:
                slices.append((0, len(raw)))
            file_rewrites: list[tuple[str, str]] = []
            for s_off, s_sz in slices:
                file_rewrites.extend(_rewrite_macho_slice_versioned_rpaths(raw, s_off, s_sz, entry.parent))
            if file_rewrites:
                entry.write_bytes(bytes(raw))
                for old_s, new_s in file_rewrites:
                    log_info(f"Normalized Unity plugin dylib alias in {entry.name}: {old_s} -> {new_s}")
                    changes.append((entry, old_s, new_s))
    return changes


def collect_unity_macos_signing_components(app_bundle: str | Path) -> dict[str, list[Path]]:
    """Inspect Unity StandaloneOSX bundle for UnityPlayer.dylib, GameAssembly.dylib, plugins, and Mono."""
    root = Path(app_bundle).resolve()
    contents = root / "Contents"
    found: dict[str, list[Path]] = {
        "core_dylibs": [],
        "plugin_bundles": [],
        "mono_binaries": [],
    }
    for cand in sorted(contents.rglob("*.dylib")):
        if cand.name in ("UnityPlayer.dylib", "GameAssembly.dylib"):
            found["core_dylibs"].append(cand)
    seen_plug_dirs: set[str] = set()
    for plug_dir in (contents / "Plugins", contents / "PlugIns"):
        if not plug_dir.is_dir():
            continue
        pk = str(plug_dir.resolve()).lower() if os.name == "nt" else str(plug_dir.resolve())
        if pk in seen_plug_dirs:
            continue
        seen_plug_dirs.add(pk)
        for b in sorted(plug_dir.glob("*.bundle")):
            if b.is_dir():
                found["plugin_bundles"].append(b)
    for mono_dir in (contents / "MonoBleedingEdge", contents / "Frameworks" / "MonoBleedingEdge"):
        if mono_dir.is_dir():
            for f in sorted(mono_dir.rglob("*")):
                if f.is_file() and (f.suffix.lower() in (".dylib", ".so") or is_macho_file(f)):
                    found["mono_binaries"].append(f)
    return found


def build_unity_macos(
    *,
    unity_app_bundle: str | Path,
    app_name: str = "",
    bundle_id: str = "",
    version: str = "1.0.0",
    short_version: str = "",
    min_macos_version: str = "13.0",
    strip_symbols: bool = False,
    codesign_identity: str = "adhoc",
    p12_file: str = "",
    p12_base64: str = "",
    p12_password: str = "",
    windows_cert_thumbprint: str = "",
    entitlements_path: str = "",
    output_dir: str = "dist-unity-apple",
    dmg_out: str = "",
    check_linkage: bool = True,
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """Restore 0o755 perms, inject Unity Hardened Runtime entitlements, bottom-up sign, and pack UDZO .dmg."""
    src_app = Path(os.path.abspath(str(unity_app_bundle)))
    if not src_app.is_dir():
        raise FileNotFoundError(f"Unity StandaloneOSX .app bundle not found: {src_app}")

    wd = work_dir or get_work_dir(prefix="unity-macos-", register_scrub=True)
    staged_app = wd / src_app.name
    if staged_app.exists():
        shutil.rmtree(staged_app)
    shutil.copytree(src_app, staged_app, symlinks=False)

    # Infer app_name & bundle_id from Contents/Info.plist if omitted
    info_plist = staged_app / "Contents" / "Info.plist"
    plist_data: dict[str, Any] = {}
    if info_plist.is_file():
        try:
            loaded = plistlib.loads(info_plist.read_bytes())
            if isinstance(loaded, dict):
                plist_data = loaded
        except Exception:
            plist_data = {}

    eff_app = app_name.strip() or str(plist_data.get("CFBundleName") or staged_app.stem)
    eff_bid = bundle_id.strip() or str(plist_data.get("CFBundleIdentifier") or f"com.unity.{eff_app.lower()}")
    eff_ver = version.strip() or str(plist_data.get("CFBundleShortVersionString") or "1.0.0")

    restored = restore_unity_macos_permissions(staged_app)
    normalize_unity_plugin_rpath_aliases(staged_app)
    components = collect_unity_macos_signing_components(staged_app)
    align_bundle_machos(staged_app)

    unity_ent = build_unity_hardened_entitlements(
        wd / "UnityHardenedRuntime.entitlements.plist",
        base_entitlements_path=entitlements_path or None,
    )

    cfg = SigningConfig(
        identity=codesign_identity,
        p12_file=p12_file,
        p12_base64=p12_base64,
        p12_password=p12_password,
        windows_cert_thumbprint=windows_cert_thumbprint,
        entitlements_path=str(unity_ent),
    )
    pkg_res = package_macos(
        app_name=eff_app,
        bundle_id=eff_bid,
        version=eff_ver,
        short_version=short_version or eff_ver,
        min_macos_version=min_macos_version,
        app_bundle=str(staged_app),
        strip_symbols=strip_symbols,
        check_linkage=check_linkage,
        signing_cfg=cfg,
        output_dir=output_dir,
        dmg_out=dmg_out,
        build_dmg=True,
    )
    dmg_path = pkg_res.get("dmg-arm64-path") or pkg_res.get("dmg-universal-path") or pkg_res.get("dmg-x64-path") or ""
    return {
        "app-path": str(pkg_res.get("app-path", "")),
        "dmg-path": str(dmg_path),
        "ipa-path": "",
        "entitlements-path": str(unity_ent),
        "restored-exec-count": len(restored),
        "core-dylibs": [p.name for p in components["core_dylibs"]],
        "plugin-bundles": [p.name for p in components["plugin_bundles"]],
        "compiled-units": "0",
    }


# ---------------------------------------------------------------------------
# Unity-iPhone IL2CPP iOS Zero-Xcode Direct Mode (PCH + Parallel Compile)
# ---------------------------------------------------------------------------


def inspect_unity_ios_export(
    export_dir: str | Path,
    *,
    app_name: str = "",
    bundle_id: str = "",
) -> UnityIosExportLayout:
    """Parse a Windows/Linux Unity `-buildTarget iOS` export tree without Xcode."""
    root = Path(os.path.abspath(str(export_dir)))
    if not root.is_dir():
        raise FileNotFoundError(f"Unity iOS export directory not found: {root}")

    xcodeproj = root / "Unity-iPhone.xcodeproj"
    if not xcodeproj.is_dir():
        cands = sorted(root.glob("*.xcodeproj"))
        xcodeproj = cands[0] if cands else None

    pbx_bid = ""
    pbx_name = ""
    if xcodeproj is not None and (xcodeproj / "project.pbxproj").is_file():
        pbx_text = (xcodeproj / "project.pbxproj").read_text(encoding="utf-8", errors="replace")
        m_bid = re.search(r'PRODUCT_BUNDLE_IDENTIFIER\s*=\s*"?([A-Za-z0-9_.\-]+)"?\s*;', pbx_text)
        if m_bid:
            pbx_bid = m_bid.group(1).strip()
        m_name = re.search(r'PRODUCT_NAME\s*=\s*"?([A-Za-z0-9_.\- ]+)"?\s*;', pbx_text)
        if m_name and not m_name.group(1).startswith("$"):
            pbx_name = m_name.group(1).strip()

    info_plist = root / "Info.plist"
    plist_data: dict[str, Any] = {}
    if info_plist.is_file():
        try:
            loaded = plistlib.loads(info_plist.read_bytes())
            if isinstance(loaded, dict):
                plist_data = loaded
        except Exception:
            plist_data = {}

    eff_app = app_name.strip() or pbx_name or str(plist_data.get("CFBundleDisplayName") or "Unity-iPhone")
    eff_bid = bundle_id.strip() or pbx_bid or str(plist_data.get("CFBundleIdentifier") or "com.unity.iphoneapp")
    if "$(" in eff_bid or "${" in eff_bid:
        eff_bid = bundle_id.strip() or pbx_bid or "com.unity.iphoneapp"

    classes_dir = root / "Classes"
    if not classes_dir.is_dir():
        raise UnityAppleBuildError(f"Unity iOS export missing Classes/ directory: {classes_dir}")

    libraries_dir = root / "Libraries"
    if not libraries_dir.is_dir():
        raise UnityAppleBuildError(f"Unity iOS export missing Libraries/ directory: {libraries_dir}")

    data_dir = root / "Data"
    il2cpp_root = root / "Il2CppOutputProject"
    il2cpp_src_dir = il2cpp_root / "Source" / "il2cppOutput"

    main_src: Path | None = None
    for main_app_cand in (root / "MainApp" / "main.mm", root / "MainApp" / "main.m"):
        if main_app_cand.is_file():
            main_src = main_app_cand.resolve()
            break

    classes_sources: list[Path] = []
    for cand in sorted(classes_dir.rglob("*")):
        if not cand.is_file() or cand.suffix.lower() not in (".m", ".mm", ".c", ".cpp"):
            continue
        if cand.name in ("main.mm", "main.m") and cand.parent == classes_dir:
            try:
                cand_text = cand.read_text(encoding="utf-8", errors="replace")
            except OSError:
                cand_text = ""
            if main_src is not None or "@implementation UnityFramework" in cand_text:
                classes_sources.append(cand.resolve())
            else:
                main_src = cand.resolve()
        else:
            classes_sources.append(cand.resolve())

    il2cpp_sources: list[Path] = []
    if il2cpp_src_dir.is_dir():
        il2cpp_sources = sorted(
            p.resolve()
            for p in il2cpp_src_dir.rglob("*")
            if p.is_file() and p.suffix.lower() in (".cpp", ".c", ".mm")
        )

    plugin_sources: list[Path] = []
    static_libs: list[Path] = []
    for preferred_lib in ("libiPhone-lib.a", "baselib.a", "libil2cpp.a"):
        cand_lib = libraries_dir / preferred_lib
        if cand_lib.is_file():
            static_libs.append(cand_lib.resolve())
    for extra_lib in sorted(libraries_dir.rglob("*.a")):
        rp = extra_lib.resolve()
        if rp not in static_libs:
            static_libs.append(rp)
    for p_src in sorted(libraries_dir.rglob("*")):
        if p_src.is_file() and p_src.suffix.lower() in (".m", ".mm", ".c", ".cpp"):
            plugin_sources.append(p_src.resolve())

    # Collect header search dirs
    inc_dirs: list[Path] = []
    for d in (
        root,
        classes_dir,
        classes_dir / "Native",
        classes_dir / "Unity",
        root / "UnityFramework",
        libraries_dir,
        il2cpp_src_dir,
        il2cpp_root / "IL2CPP" / "libil2cpp",
        il2cpp_root / "IL2CPP" / "external" / "bdwgc" / "include",
        il2cpp_root / "IL2CPP" / "external" / "baselib" / "Include",
        il2cpp_root / "IL2CPP" / "external" / "baselib" / "Platforms" / "IOS" / "Include",
    ):
        if d.is_dir() and d.resolve() not in inc_dirs:
            inc_dirs.append(d.resolve())

    pch_cand = classes_dir / "Prefix.pch"
    ent_hits = sorted(root.glob("*.entitlements"))

    return UnityIosExportLayout(
        export_root=root,
        xcodeproj_path=xcodeproj,
        app_name=eff_app,
        bundle_id=eff_bid,
        classes_dir=classes_dir,
        il2cpp_source_dir=il2cpp_src_dir if il2cpp_src_dir.is_dir() else None,
        il2cpp_root_dir=il2cpp_root if il2cpp_root.is_dir() else None,
        libraries_dir=libraries_dir,
        data_dir=data_dir if data_dir.is_dir() else None,
        info_plist_path=info_plist if info_plist.is_file() else None,
        entitlements_path=ent_hits[0] if ent_hits else None,
        pch_path=pch_cand if pch_cand.is_file() else None,
        main_source=main_src,
        classes_sources=classes_sources,
        il2cpp_sources=il2cpp_sources,
        plugin_sources=plugin_sources,
        static_libs=static_libs,
        include_dirs=inc_dirs,
    )


def _find_ios_clang(cxx: bool = True) -> str:
    names = ("ios-arm64-clang++", "clang++") if cxx else ("ios-arm64-clang", "clang")
    for name in names:
        hit = which_linux_tool(name) or shutil.which(name)
        if hit:
            return hit
    llvm = find_llvm_tool("clang++" if cxx else "clang")
    if llvm:
        return llvm
    raise UnityAppleBuildError(f"Required iOS compiler not found on PATH: {names[0]}")


def _ios_base_flags(clang_bin: str, *, min_ios_version: str) -> list[str]:
    if Path(clang_bin).stem.lower().startswith("ios-arm64-clang"):
        return []
    flags = ["-target", f"arm64-apple-ios{min_ios_version}"]
    ios_sdk = os.environ.get("IPHONEOS_SDKROOT", "").strip() or os.environ.get("SDKROOT", "").strip()
    if ios_sdk and Path(ios_sdk).is_dir():
        flags.extend(["-isysroot", ios_sdk])
    return flags


def compile_unity_pch(
    *,
    clangxx: str,
    pch_source: Path,
    pch_output: Path,
    include_dirs: Sequence[Path],
    min_ios_version: str = "16.0",
    header_lang: str = "objective-c++-header",
    extra_flags: Sequence[str] = (),
) -> Path:
    """Precompile a Clang PCH header (`.pch`) for Unity Classes or IL2CPP translation units."""
    pch_output.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        clangxx,
        *_ios_base_flags(clangxx, min_ios_version=min_ios_version),
        "-x",
        header_lang,
        "-std=c++17",
        "-O2",
        "-DINIT_SCRIPTING_BACKEND=1",
        "-DBASELIB_INLINE_NAMESPACE=il2cpp_baselib",
        "-DIL2CPP_MONO_DEBUGGER_DISABLED",
        *[f"-I{d}" for d in include_dirs],
        *extra_flags,
        "-c",
        str(pch_source),
        "-o",
        str(pch_output),
    ]
    run_cmd(cmd)
    return pch_output


def compile_sources_parallel(
    sources: Sequence[Path],
    *,
    obj_dir: Path,
    clangxx: str,
    clang: str,
    include_dirs: Sequence[Path],
    min_ios_version: str = "16.0",
    cpp_pch: Path | None = None,
    objcpp_pch: Path | None = None,
    jobs: int = 0,
    tag_prefix: str = "tu",
) -> list[Path]:
    """Compile Unity IL2CPP & Classes translation units concurrently with `ThreadPoolExecutor`."""
    obj_dir.mkdir(parents=True, exist_ok=True)
    max_workers = jobs if jobs > 0 else max(1, min(os.cpu_count() or 4, 32))
    base_cxx = _ios_base_flags(clangxx, min_ios_version=min_ios_version)
    base_c = _ios_base_flags(clang, min_ios_version=min_ios_version)

    def _compile_one(idx: int, src: Path) -> tuple[int, Path]:
        suf = src.suffix.lower()
        out_o = obj_dir / f"{tag_prefix}_{idx:05d}_{src.stem}.o"
        is_cxx = suf in (".cpp", ".cc", ".cxx", ".mm")
        compiler = clangxx if is_cxx else clang
        cmd: list[str] = [
            compiler,
            *(base_cxx if is_cxx else base_c),
            "-O2",
            "-fvisibility=hidden",
            "-DINIT_SCRIPTING_BACKEND=1",
            "-DBASELIB_INLINE_NAMESPACE=il2cpp_baselib",
            "-DIL2CPP_MONO_DEBUGGER_DISABLED",
        ]
        if suf == ".mm":
            cmd.extend(["-ObjC++", "-fobjc-arc", "-std=c++17"])
            if objcpp_pch is not None:
                cmd.extend(["-include-pch", str(objcpp_pch)])
        elif suf == ".m":
            cmd.extend(["-ObjC", "-fobjc-arc", "-std=gnu11"])
        elif suf in (".cpp", ".cc", ".cxx"):
            cmd.extend(["-std=c++17", "-fno-rtti"])
            if cpp_pch is not None:
                cmd.extend(["-include-pch", str(cpp_pch)])
        else:
            cmd.append("-std=gnu11")

        cmd.extend([f"-I{d}" for d in include_dirs])
        cmd.extend(["-c", str(src), "-o", str(out_o)])
        run_cmd(cmd)
        return idx, out_o

    indexed_results: list[tuple[int, Path]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        futs = [pool.submit(_compile_one, i, s) for i, s in enumerate(sources)]
        for fut in concurrent.futures.as_completed(futs):
            indexed_results.append(fut.result())

    indexed_results.sort(key=lambda pair: pair[0])
    return [p for _, p in indexed_results]


def build_unity_ios_il2cpp(
    *,
    export_dir: str | Path,
    app_name: str = "",
    bundle_id: str = "",
    version: str = "1",
    short_version: str = "1.0.0",
    min_ios_version: str = "16.0",
    jobs: int = 0,
    use_pch: bool = True,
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
    output_dir: str = "dist-unity-apple",
    ipa_out: str = "",
    check_linkage: bool = True,
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """Cross-compile Unity `-buildTarget iOS` IL2CPP export directly to signed `.ipa` zero-Xcode."""
    layout = inspect_unity_ios_export(export_dir, app_name=app_name, bundle_id=bundle_id)
    wd = work_dir or get_work_dir(prefix="unity-ios-il2cpp-", register_scrub=True)

    clangxx = _find_ios_clang(cxx=True)
    clang = _find_ios_clang(cxx=False)

    # 1. Optional Clang PCH precompiled headers
    objcpp_pch: Path | None = None
    cpp_pch: Path | None = None
    if use_pch:
        pch_dir = wd / "pch"
        if layout.pch_path is not None and layout.pch_path.is_file():
            objcpp_pch = compile_unity_pch(
                clangxx=clangxx,
                pch_source=layout.pch_path,
                pch_output=pch_dir / "UnityObjCxx.pch",
                include_dirs=layout.include_dirs,
                min_ios_version=min_ios_version,
                header_lang="objective-c++-header",
                extra_flags=["-fobjc-arc"],
            )
        if layout.il2cpp_sources:
            il2cpp_hdr = pch_dir / "il2cpp_pch.hpp"
            il2cpp_hdr.parent.mkdir(parents=True, exist_ok=True)
            il2cpp_hdr.write_text(
                "#pragma once\n#include <cstdint>\n#include <cstddef>\n",
                encoding="utf-8",
            )
            cpp_pch = compile_unity_pch(
                clangxx=clangxx,
                pch_source=il2cpp_hdr,
                pch_output=pch_dir / "Il2Cpp.pch",
                include_dirs=layout.include_dirs,
                min_ios_version=min_ios_version,
                header_lang="c++-header",
                extra_flags=["-fno-rtti"],
            )

    # 2. Multi-core parallel compilation of Il2CppOutputProject + Classes + Plugins
    obj_dir = wd / "obj"
    fw_sources = [*layout.il2cpp_sources, *layout.classes_sources, *layout.plugin_sources]
    log_info(
        f"Compiling {len(fw_sources)} Unity IL2CPP/Classes translation unit(s) "
        f"(jobs={jobs or (os.cpu_count() or 4)}, pch={use_pch})..."
    )
    fw_objs = compile_sources_parallel(
        fw_sources,
        obj_dir=obj_dir,
        clangxx=clangxx,
        clang=clang,
        include_dirs=layout.include_dirs,
        min_ios_version=min_ios_version,
        cpp_pch=cpp_pch,
        objcpp_pch=objcpp_pch,
        jobs=jobs,
        tag_prefix="unityfw",
    )

    # 3. Link UnityFramework.framework
    fw_stage = wd / "frameworks"
    ufw_dir = fw_stage / "UnityFramework.framework"
    ufw_dir.mkdir(parents=True, exist_ok=True)
    ufw_bin = ufw_dir / "UnityFramework"

    base_cxx = _ios_base_flags(clangxx, min_ios_version=min_ios_version)
    ufw_link_cmd = [
        clangxx,
        *base_cxx,
        "-dynamiclib",
        "-ObjC",
        "-Wl,-install_name,@rpath/UnityFramework.framework/UnityFramework",
        "-Wl,-compatibility_version,1.0.0",
        "-Wl,-current_version,1.0.0",
        *[str(o) for o in fw_objs],
        *[str(lib) for lib in layout.static_libs],
        *[arg for fw in DEFAULT_UNITY_IOS_FRAMEWORKS for arg in ("-framework", fw)],
        *[arg for wfw in DEFAULT_UNITY_IOS_WEAK_FRAMEWORKS for arg in ("-weak_framework", wfw)],
        "-lc++",
        "-liconv",
        "-lz",
        "-o",
        str(ufw_bin),
    ]
    run_cmd(ufw_link_cmd)
    ensure_executable([ufw_bin])
    align_macho64_linkedit_stroff_file(ufw_bin)

    ufw_plist = {
        "CFBundleDevelopmentRegion": "en",
        "CFBundleExecutable": "UnityFramework",
        "CFBundleIdentifier": f"{layout.bundle_id}.UnityFramework",
        "CFBundleInfoDictionaryVersion": "6.0",
        "CFBundleName": "UnityFramework",
        "CFBundlePackageType": "FMWK",
        "CFBundleShortVersionString": short_version,
        "CFBundleSupportedPlatforms": ["iPhoneOS"],
        "CFBundleVersion": version,
        "MinimumOSVersion": min_ios_version,
        "NSPrincipalClass": "UnityFramework",
    }
    (ufw_dir / "Info.plist").write_bytes(plistlib.dumps(ufw_plist, fmt=plistlib.FMT_XML, sort_keys=True))

    # 4. Compile & link outer Unity-iPhone executable against UnityFramework
    main_src = layout.main_source
    if main_src is None:
        main_src = wd / "unity_main.mm"
        main_src.write_text(
            "#import <UIKit/UIKit.h>\n"
            "extern int UnityMain(int argc, char* argv[]);\n"
            "int main(int argc, char* argv[]) {\n"
            "  @autoreleasepool { return UnityMain(argc, argv); }\n"
            "}\n",
            encoding="utf-8",
        )
    main_objs = compile_sources_parallel(
        [main_src],
        obj_dir=obj_dir,
        clangxx=clangxx,
        clang=clang,
        include_dirs=layout.include_dirs,
        min_ios_version=min_ios_version,
        objcpp_pch=objcpp_pch,
        jobs=1,
        tag_prefix="main",
    )

    app_bin = wd / layout.app_name
    app_link_cmd = [
        clangxx,
        *base_cxx,
        "-fobjc-arc",
        "-Wl,-rpath,@executable_path/Frameworks",
        f"-F{fw_stage}",
        *[str(o) for o in main_objs],
        "-framework",
        "UnityFramework",
        "-framework",
        "UIKit",
        "-framework",
        "Foundation",
        "-o",
        str(app_bin),
    ]
    run_cmd(app_link_cmd)
    ensure_executable([app_bin])
    align_macho64_linkedit_stroff_file(app_bin)

    # 5. Stage Data/ resources + F27 entitlements sanitization
    res_stage = wd / "resources"
    res_stage.mkdir(parents=True, exist_ok=True)
    if layout.data_dir is not None and layout.data_dir.is_dir():
        shutil.copytree(layout.data_dir, res_stage / "Data", symlinks=False, dirs_exist_ok=True)

    raw_ent = entitlements_path.strip() or (str(layout.entitlements_path) if layout.entitlements_path else "")
    effective_ent = ""
    if raw_ent:
        sanitized_ent = wd / "sanitized.entitlements.plist"
        ent_mode = "profile" if mobileprovision_file.strip() else "adhoc"
        sanitize_entitlements_for_signing(
            raw_ent,
            sanitized_ent,
            mode=ent_mode,
            bundle_id=layout.bundle_id,
            profile_path=mobileprovision_file.strip() or None,
            preserve_raw=preserve_raw_entitlements,
        )
        effective_ent = str(sanitized_ent)

    pkg_res = package_ios(
        app_name=layout.app_name,
        bundle_id=layout.bundle_id,
        version=version,
        short_version=short_version,
        min_ios_version=min_ios_version,
        arm64_binary=str(app_bin),
        info_plist_path=str(layout.info_plist_path) if layout.info_plist_path else "",
        resources_dir=str(res_stage),
        frameworks_dir=str(ufw_dir),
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
        "dmg-path": "",
        "ipa-path": str(pkg_res.get("ipa-path", "")),
        "entitlements-path": effective_ent,
        "compiled-units": str(len(fw_sources) + len(main_objs)),
    }


def run() -> dict[str, Any]:
    """GitHub Action & `src.cli` entrypoint for `build-unity-apple`."""
    platform = get_input("platform", "ios").strip().lower()
    proj_dir = get_input("project-dir", "")
    if not proj_dir:
        raise ValueError("build-unity-apple requires input 'project-dir'.")

    if platform in ("macos", "osx", "standaloneosx", "darwin"):
        res = build_unity_macos(
            unity_app_bundle=proj_dir,
            app_name=get_input("app-name", ""),
            bundle_id=get_input("bundle-id", ""),
            version=get_input("version", "1.0.0"),
            short_version=get_input("short-version", ""),
            min_macos_version=get_input("min-macos-version", "13.0"),
            strip_symbols=get_bool_input("strip-symbols", False),
            codesign_identity=get_input("codesign-identity", "adhoc"),
            p12_file=get_input("p12-file", ""),
            p12_base64=get_input("p12-base64", ""),
            p12_password=get_input("p12-password", ""),
            windows_cert_thumbprint=get_input("windows-cert-thumbprint", ""),
            entitlements_path=get_input("entitlements-path", ""),
            output_dir=get_input("output-dir", "dist-unity-apple"),
            dmg_out=get_input("dmg-out", ""),
            check_linkage=get_bool_input("check-linkage", True),
        )
    elif platform in ("ios", "iphoneos", "unity-iphone"):
        raw_jobs = get_input("jobs", "0").strip()
        jobs = int(raw_jobs) if raw_jobs.isdigit() else 0
        res = build_unity_ios_il2cpp(
            export_dir=proj_dir,
            app_name=get_input("app-name", ""),
            bundle_id=get_input("bundle-id", ""),
            version=get_input("version", "1"),
            short_version=get_input("short-version", "1.0.0"),
            min_ios_version=get_input("min-ios-version", "16.0"),
            jobs=jobs,
            use_pch=get_bool_input("use-pch", True),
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
            output_dir=get_input("output-dir", "dist-unity-apple"),
            ipa_out=get_input("ipa-out", ""),
            check_linkage=get_bool_input("check-linkage", True),
        )
    else:
        raise ValueError(f"Unsupported Unity Apple platform {platform!r}; expected 'macos' or 'ios'.")

    for key in ("app-path", "dmg-path", "ipa-path", "entitlements-path", "compiled-units"):
        set_github_output(key, str(res.get(key, "")))
    return res


def main(argv: list[str] | None = None) -> int:
    """Standalone CLI entrypoint (`python -m src.unity_apple_builder`)."""
    parser = argparse.ArgumentParser(
        description="Zero-Mac Unity StandaloneOSX (.dmg) and Unity-iPhone IL2CPP (.ipa) builder"
    )
    parser.add_argument("--platform", default="ios", choices=["ios", "macos"])
    parser.add_argument("--project-dir", required=True)
    parser.add_argument("--app-name", default="")
    parser.add_argument("--bundle-id", default="")
    parser.add_argument("--version", default="1")
    parser.add_argument("--short-version", default="1.0.0")
    parser.add_argument("--min-macos-version", default="13.0")
    parser.add_argument("--min-ios-version", default="16.0")
    parser.add_argument("--jobs", type=int, default=0)
    parser.add_argument("--no-pch", action="store_true")
    parser.add_argument("--no-strip", action="store_true")
    parser.add_argument("--codesign-identity", default="adhoc")
    parser.add_argument("--p12-file", default="")
    parser.add_argument("--mobileprovision-file", default="")
    parser.add_argument("--entitlements-path", default="")
    parser.add_argument("--output-dir", default="dist-unity-apple")
    parser.add_argument("--dmg-out", default="")
    parser.add_argument("--ipa-out", default="")
    parser.add_argument("--no-check-linkage", action="store_true")
    args = parser.parse_args(argv)

    try:
        if args.platform == "macos":
            res = build_unity_macos(
                unity_app_bundle=args.project_dir,
                app_name=args.app_name,
                bundle_id=args.bundle_id,
                version=args.version,
                short_version=args.short_version,
                min_macos_version=args.min_macos_version,
                strip_symbols=not args.no_strip,
                codesign_identity=args.codesign_identity,
                p12_file=args.p12_file,
                entitlements_path=args.entitlements_path,
                output_dir=args.output_dir,
                dmg_out=args.dmg_out,
                check_linkage=not args.no_check_linkage,
            )
        else:
            res = build_unity_ios_il2cpp(
                export_dir=args.project_dir,
                app_name=args.app_name,
                bundle_id=args.bundle_id,
                version=args.version,
                short_version=args.short_version,
                min_ios_version=args.min_ios_version,
                jobs=args.jobs,
                use_pch=not args.no_pch,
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
