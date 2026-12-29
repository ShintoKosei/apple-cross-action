# SPDX-License-Identifier: Apache-2.0
"""Zero-Mac Flutter iOS cross-builder (Release/Profile AOT & Debug JIT, SwiftPM/podspec/Cargokit).

Builds authentic Flutter iOS `.ipa` bundles on Linux, WSL2, Windows, and Android Termux
without macOS, Xcode, or CocoaPods:
  - Reads `<flutter_sdk>/bin/internal/engine.version` and caches `Flutter.xcframework`
    from official Flutter GCS artifacts (`ios-release`, `ios-profile`, `ios`) with `0755`
    permission repair and zero-symlink NTFS-safe extraction.
  - Invokes host Flutter SDK `frontend_server.dart.snapshot`, `font-subset`, and `impellerc`
    to produce `app.dill` and `flutter_assets` (including Impeller Metal shaders).
  - Supports Release/Profile AOT (`--ios-gen-snapshot`, dual-SHA256 verified fetch from
    `BSD-3-Clause` `ShintoKosei/dart-ios-gen-snapshot`, or ARM64 `ikernel` executing
    official `gen_snapshot_arm64` -> `snapshot_assembly.S` -> Clang cross-compile/link
    `App.framework` + 8-byte `LC_SYMTAB.stroff` alignment) and Debug JIT (`kernel_blob.bin`).
  - Parses and cross-compiles Flutter 3.44+ `FlutterGeneratedPluginSwiftPackage` (SwiftPM),
    legacy `.podspec` plugins, Cargokit Rust FFI crates (`rust_lib_*`),
    `GeneratedPluginRegistrant.m`, and upstream `ios/Runner/` -> packaged & signed `.ipa`.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import plistlib
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

from src.common import (
    download_file,
    ensure_executable,
    find_llvm_tool,
    get_bool_input,
    get_host_arch,
    get_input,
    get_work_dir,
    http_request_with_retry,
    log_error,
    log_info,
    log_warn,
    register_scrub_path,
    run_cmd,
    set_github_output,
    validate_https_url,
    verify_sha256,
    which_linux_tool,
)
from src.host_adapter import detect_host_environment, is_flat_sdk_requested
from src.macho_align import align_bundle_machos, align_macho64_linkedit_stroff_file
from src.package_ios import package_ios
from src.xcframework_resolver import resolve_xcframework_slice

DEFAULT_FLUTTER_STORAGE_BASE = "https://storage.googleapis.com"
DEFAULT_GEN_SNAPSHOT_REPO = "ShintoKosei/dart-ios-gen-snapshot"
_ENGINE_HASH_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")

_BUILD_MODE_BUCKETS: dict[str, str] = {
    "release": "ios-release",
    "profile": "ios-profile",
    "debug": "ios",
}


class FlutterIosBuildError(RuntimeError):
    """Raised when Flutter iOS cross-compilation or asset staging fails."""


@dataclass(frozen=True)
class FlutterHostTools:
    """Resolved host Flutter SDK executables and engine snapshots."""

    flutter_sdk: Path
    engine_version: str
    dart_bin: Path
    dartaotruntime_bin: Path | None
    frontend_server_snapshot: Path
    frontend_server_is_aot: bool
    patched_sdk_dir: Path
    font_subset_bin: Path | None
    impellerc_bin: Path | None
    host_artifact_dir: Path


@dataclass(frozen=True)
class GenSnapshotRunner:
    """Descriptor for invoking an iOS ARM64 Dart AOT `gen_snapshot` compiler."""

    strategy: str  # "explicit" | "companion-dual-sha256" | "ikernel"
    command_prefix: tuple[str, ...]
    binary_path: Path
    engine_version: str


@dataclass
class FlutterPluginInfo:
    """Parsed metadata for an iOS Flutter plugin (SwiftPM, podspec, or Cargokit)."""

    name: str
    root_dir: Path
    kind: str  # "swiftpm" | "podspec" | "cargokit"
    plugin_class: str = ""
    module_name: str = ""
    podspec_path: Path | None = None
    swift_package_path: Path | None = None
    cargokit_manifest: Path | None = None
    source_files: list[Path] = field(default_factory=list)
    public_headers: list[Path] = field(default_factory=list)
    include_dirs: list[Path] = field(default_factory=list)
    frameworks: list[str] = field(default_factory=list)
    weak_frameworks: list[str] = field(default_factory=list)
    libraries: list[str] = field(default_factory=list)
    vendored_frameworks: list[Path] = field(default_factory=list)
    resource_paths: list[Path] = field(default_factory=list)
    rust_crate_name: str = ""
    rust_lib_name: str = ""


# ---------------------------------------------------------------------------
# Safe Zero-Symlink Archive Extraction & Permission Repair
# ---------------------------------------------------------------------------


def _safe_extract_zip(
    zip_path: Path,
    dest_dir: Path,
    *,
    flatten_symlinks: bool | None = None,
    fix_exec_perms: bool = True,
) -> list[Path]:
    """Extract a ZIP archive safely with zip-slip checks, NTFS zero-symlink flattening, and 0755 perms."""
    dest = dest_dir.resolve()
    dest.mkdir(parents=True, exist_ok=True)
    should_flatten = (
        (os.name == "nt" or is_flat_sdk_requested())
        if flatten_symlinks is None
        else flatten_symlinks
    )
    deferred_links: list[tuple[Path, str]] = []
    extracted_paths: list[Path] = []

    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            rel_name = info.filename.replace("\\", "/")
            if not rel_name or rel_name.startswith("/") or ".." in Path(rel_name).parts:
                raise FlutterIosBuildError(f"Refusing unsafe archive member path: {info.filename!r}")
            target = (dest / rel_name).resolve()
            if dest not in target.parents and target != dest:
                raise FlutterIosBuildError(f"Zip-slip path escaped destination: {info.filename!r}")

            unix_mode = (info.external_attr >> 16) & 0xFFFF
            file_type = stat.S_IFMT(unix_mode)

            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                if fix_exec_perms and os.name != "nt":
                    try:
                        target.chmod(0o755)
                    except OSError:
                        pass
                continue

            if file_type == stat.S_IFLNK:
                link_target = zf.read(info).decode("utf-8", errors="replace").strip()
                deferred_links.append((target, link_target))
                continue

            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src_fh, open(target, "wb") as dst_fh:
                shutil.copyfileobj(src_fh, dst_fh, length=1024 * 1024)
            extracted_paths.append(target)

            if fix_exec_perms and os.name != "nt":
                is_exec = bool(unix_mode & 0o111) or _looks_like_binary_executable(target)
                try:
                    target.chmod(0o755 if is_exec else 0o644)
                except OSError:
                    pass

    # Materialize symlink entries safely (copy on Windows / flat mode to keep ReparsePoint == 0)
    for link_path, link_target in deferred_links:
        resolved_src = (link_path.parent / link_target).resolve()
        if dest not in resolved_src.parents and resolved_src != dest:
            log_warn(f"Skipping out-of-tree symlink in archive: {link_path.name} -> {link_target}")
            continue
        link_path.parent.mkdir(parents=True, exist_ok=True)
        if should_flatten:
            if resolved_src.is_dir():
                if link_path.exists():
                    shutil.rmtree(link_path)
                shutil.copytree(resolved_src, link_path, symlinks=False)
            elif resolved_src.is_file():
                shutil.copy2(resolved_src, link_path)
                extracted_paths.append(link_path)
                if fix_exec_perms and os.name != "nt":
                    try:
                        link_path.chmod(0o755 if _looks_like_binary_executable(link_path) else 0o644)
                    except OSError:
                        pass
        else:
            if link_path.exists() or link_path.is_symlink():
                link_path.unlink()
            os.symlink(link_target, link_path)

    if fix_exec_perms and os.name != "nt":
        for root_str, dirnames, filenames in os.walk(dest, followlinks=False):
            cur = Path(root_str)
            try:
                cur.chmod(0o755)
            except OSError:
                pass
            for fname in filenames:
                fp = cur / fname
                if not fp.is_symlink() and _looks_like_binary_executable(fp):
                    try:
                        fp.chmod(0o755)
                    except OSError:
                        pass

    return extracted_paths


def _looks_like_binary_executable(path: Path) -> bool:
    if not path.is_file():
        return False
    if path.suffix.lower() in (".dylib", ".so", ".sh", ".exe"):
        return True
    if path.name.startswith("gen_snapshot") or path.parent.name.endswith(".framework"):
        if path.name == path.parent.stem:
            return True
    try:
        with open(path, "rb") as fh:
            magic = fh.read(4)
        return magic in (
            b"\xcf\xfa\xed\xfe",
            b"\xfe\xed\xfa\xcf",
            b"\xca\xfe\xba\xbe",
            b"\xca\xfe\xba\xbf",
            b"\x7fELF",
            b"#!/",
        )
    except OSError:
        return False


# ---------------------------------------------------------------------------
# Flutter SDK Inspection & Engine Artifact Caching
# ---------------------------------------------------------------------------


def locate_flutter_sdk(explicit: str = "") -> Path:
    """Locate the host Flutter SDK root directory."""
    candidates: list[Path] = []
    if explicit.strip():
        candidates.append(Path(os.path.expanduser(explicit.strip())).resolve())
    env_root = os.environ.get("FLUTTER_ROOT", "").strip()
    if env_root:
        candidates.append(Path(os.path.expanduser(env_root)).resolve())
    flutter_exe = shutil.which("flutter") or which_linux_tool("flutter")
    if flutter_exe:
        candidates.append(Path(flutter_exe).resolve().parent.parent)

    for cand in candidates:
        if (cand / "bin" / "internal" / "engine.version").is_file():
            return cand

    raise FlutterIosBuildError(
        "Unable to locate host Flutter SDK (missing bin/internal/engine.version). "
        "Install Flutter on PATH or pass --flutter-sdk / FLUTTER_ROOT."
    )


def read_flutter_engine_version(flutter_sdk: str | Path) -> str:
    """Read and validate the Flutter engine commit hash from `bin/internal/engine.version`."""
    sdk = Path(flutter_sdk)
    ver_file = sdk / "bin" / "internal" / "engine.version"
    if not ver_file.is_file():
        raise FlutterIosBuildError(f"Flutter engine.version file not found: {ver_file}")
    raw = ver_file.read_text(encoding="utf-8").strip()
    if not raw or not _ENGINE_HASH_RE.fullmatch(raw):
        raise FlutterIosBuildError(
            f"Malformed Flutter engine hash in {ver_file}: {raw!r}"
        )
    return raw.lower()


def build_flutter_artifacts_url(
    engine_version: str,
    build_mode: str = "release",
    *,
    mirror_base: str = "",
) -> str:
    """Construct the official Flutter GCS URL for iOS engine `artifacts.zip`."""
    mode = (build_mode or "release").strip().lower()
    if mode not in _BUILD_MODE_BUCKETS:
        raise ValueError(
            f"Unsupported Flutter build-mode {build_mode!r}; expected one of: release, profile, debug."
        )
    eng = engine_version.strip().lower()
    if not _ENGINE_HASH_RE.fullmatch(eng):
        raise ValueError(f"Invalid Flutter engine version hash: {engine_version!r}")

    base = (
        mirror_base.strip()
        or os.environ.get("FLUTTER_STORAGE_BASE_URL", "").strip()
        or DEFAULT_FLUTTER_STORAGE_BASE
    ).rstrip("/")
    validate_https_url(base, "flutter-storage-base-url")
    bucket = _BUILD_MODE_BUCKETS[mode]
    return f"{base}/flutter_infra_release/flutter/{eng}/{bucket}/artifacts.zip"


def _resolve_tool_cache_dir(explicit: str | Path | None = None) -> Path:
    if explicit is not None and str(explicit).strip():
        p = Path(os.path.abspath(str(explicit).strip()))
        p.mkdir(parents=True, exist_ok=True)
        return p
    for env_key in ("APPLE_CROSS_TOOL_CACHE", "RUNNER_TOOL_CACHE"):
        val = os.environ.get(env_key, "").strip()
        if val:
            p = Path(os.path.abspath(val))
            p.mkdir(parents=True, exist_ok=True)
            return p
    p = Path.home() / ".cache" / "macos-cross" / "tools"
    p.mkdir(parents=True, exist_ok=True)
    return p


def fetch_flutter_xcframework(
    engine_version: str,
    *,
    build_mode: str = "release",
    cache_dir: str | Path | None = None,
    mirror_base: str = "",
    expected_sha256: str = "",
    force: bool = False,
) -> Path:
    """Download, extract (zero symlinks, 0755 perms), and cache `Flutter.xcframework`."""
    mode = (build_mode or "release").strip().lower()
    bucket = _BUILD_MODE_BUCKETS.get(mode)
    if not bucket:
        raise ValueError(f"Unsupported Flutter build-mode: {build_mode!r}")

    tc = _resolve_tool_cache_dir(cache_dir)
    engine_cache = tc / "flutter-engine" / engine_version.strip().lower() / bucket
    xcfw_dir = engine_cache / "Flutter.xcframework"
    if not force and (xcfw_dir / "Info.plist").is_file():
        log_info(f"Reusing cached Flutter.xcframework ({mode}): {xcfw_dir}")
        return xcfw_dir

    url = build_flutter_artifacts_url(engine_version, mode, mirror_base=mirror_base)
    engine_cache.mkdir(parents=True, exist_ok=True)
    archive_path = engine_cache / "artifacts.zip"
    log_info(f"Fetching Flutter iOS engine artifacts ({bucket}) for engine {engine_version[:12]}...")
    download_file(url, archive_path, expected_sha256=expected_sha256)

    try:
        _safe_extract_zip(archive_path, engine_cache, fix_exec_perms=True)
    finally:
        archive_path.unlink(missing_ok=True)

    # Locate Flutter.xcframework (may be at root or inside a nested subfolder)
    if not (xcfw_dir / "Info.plist").is_file():
        matches = list(engine_cache.rglob("Flutter.xcframework/Info.plist"))
        if not matches:
            raise FlutterIosBuildError(
                f"Extracted Flutter {bucket}/artifacts.zip did not contain Flutter.xcframework/Info.plist"
            )
        found = matches[0].parent
        if found != xcfw_dir:
            if xcfw_dir.exists():
                shutil.rmtree(xcfw_dir)
            shutil.move(str(found), str(xcfw_dir))

    # Ensure executable permissions on Flutter framework binaries
    for fw_bin in xcfw_dir.rglob("Flutter"):
        if fw_bin.is_file() and fw_bin.parent.name == "Flutter.framework":
            ensure_executable([fw_bin])
    return xcfw_dir


def locate_flutter_host_tools(
    flutter_sdk: str | Path,
    *,
    build_mode: str = "release",
) -> FlutterHostTools:
    """Resolve host Dart VM, frontend_server snapshot, patched SDK, font-subset, and impellerc."""
    sdk = Path(flutter_sdk).resolve()
    engine_version = read_flutter_engine_version(sdk)
    host = detect_host_environment()
    exe_suf = ".exe" if host.is_windows else ""

    dart_bin = sdk / "bin" / "cache" / "dart-sdk" / "bin" / f"dart{exe_suf}"
    if not dart_bin.is_file():
        alt_dart = shutil.which("dart")
        if alt_dart:
            dart_bin = Path(alt_dart)
        else:
            raise FlutterIosBuildError(f"Host Dart executable not found under Flutter SDK: {dart_bin}")

    dartaot = sdk / "bin" / "cache" / "dart-sdk" / "bin" / f"dartaotruntime{exe_suf}"
    dartaot_opt = dartaot if dartaot.is_file() else None

    snap_dir = sdk / "bin" / "cache" / "dart-sdk" / "bin" / "snapshots"
    aot_snap = snap_dir / "frontend_server_aot.dart.snapshot"
    jit_snap = snap_dir / "frontend_server.dart.snapshot"
    if aot_snap.is_file() and dartaot_opt is not None:
        fe_snap = aot_snap
        fe_is_aot = True
    elif jit_snap.is_file():
        fe_snap = jit_snap
        fe_is_aot = False
    else:
        raise FlutterIosBuildError(
            f"Flutter frontend_server.dart.snapshot not found in {snap_dir}. "
            "Run `flutter precache` on host first."
        )

    common_engine = sdk / "bin" / "cache" / "artifacts" / "engine" / "common"
    mode = (build_mode or "release").strip().lower()
    if mode in ("release", "profile") and (common_engine / "flutter_patched_sdk_product").is_dir():
        patched_sdk = common_engine / "flutter_patched_sdk_product"
    else:
        patched_sdk = common_engine / "flutter_patched_sdk"
    if not patched_sdk.is_dir():
        raise FlutterIosBuildError(f"Flutter patched SDK not found: {patched_sdk}")

    engine_dir = sdk / "bin" / "cache" / "artifacts" / "engine"
    host_candidates: list[str] = []
    if host.is_windows:
        host_candidates = ["windows-x64", "windows-arm64"]
    elif host.arch == "aarch64":
        host_candidates = ["linux-arm64", "linux-x64"]
    else:
        host_candidates = ["linux-x64", "linux-arm64"]

    host_art_dir = engine_dir / host_candidates[0]
    for cname in host_candidates:
        if (engine_dir / cname).is_dir():
            host_art_dir = engine_dir / cname
            break

    font_subset = host_art_dir / f"font-subset{exe_suf}"
    impellerc = host_art_dir / f"impellerc{exe_suf}"
    return FlutterHostTools(
        flutter_sdk=sdk,
        engine_version=engine_version,
        dart_bin=dart_bin,
        dartaotruntime_bin=dartaot_opt,
        frontend_server_snapshot=fe_snap,
        frontend_server_is_aot=fe_is_aot,
        patched_sdk_dir=patched_sdk,
        font_subset_bin=font_subset if font_subset.is_file() else None,
        impellerc_bin=impellerc if impellerc.is_file() else None,
        host_artifact_dir=host_art_dir,
    )


# ---------------------------------------------------------------------------
# Dart Kernel (`app.dill`) & Flutter Assets (`font-subset`, `impellerc`)
# ---------------------------------------------------------------------------


def build_frontend_server_command(
    tools: FlutterHostTools,
    *,
    project_dir: Path,
    entry_dart: Path,
    output_dill: Path,
    build_mode: str = "release",
    dart_defines: Sequence[str] = (),
) -> list[str]:
    """Construct the host `frontend_server.dart.snapshot` compilation command."""
    mode = (build_mode or "release").strip().lower()
    if tools.frontend_server_is_aot and tools.dartaotruntime_bin is not None:
        cmd = [str(tools.dartaotruntime_bin), str(tools.frontend_server_snapshot)]
    else:
        cmd = [str(tools.dart_bin), str(tools.frontend_server_snapshot)]

    cmd.extend(
        [
            "--sdk-root",
            str(tools.patched_sdk_dir) + os.sep,
            "--target=flutter",
            "--no-print-incremental-dependencies",
            "-DFLUTTER_WEB=false",
        ]
    )
    if mode == "release":
        cmd.extend(["-Ddart.vm.product=true", "--aot", "--tfa"])
    elif mode == "profile":
        cmd.extend(["-Ddart.vm.profile=true", "--aot", "--tfa"])
    else:
        cmd.append("--no-aot")

    for define in dart_defines:
        clean = define.strip()
        if clean:
            cmd.append(f"-D{clean}" if not clean.startswith("-D") else clean)

    pkg_config = project_dir / ".dart_tool" / "package_config.json"
    if pkg_config.is_file():
        cmd.extend(["--packages", str(pkg_config)])

    cmd.extend(["--output-dill", str(output_dill), str(entry_dart)])
    return cmd


def compile_kernel_dill(
    tools: FlutterHostTools,
    *,
    project_dir: Path,
    entry_dart: Path,
    output_dill: Path,
    build_mode: str = "release",
    dart_defines: Sequence[str] = (),
) -> Path:
    """Compile Dart sources into `app.dill` using host Flutter `frontend_server`."""
    output_dill.parent.mkdir(parents=True, exist_ok=True)
    cmd = build_frontend_server_command(
        tools,
        project_dir=project_dir,
        entry_dart=entry_dart,
        output_dill=output_dill,
        build_mode=build_mode,
        dart_defines=dart_defines,
    )
    log_info(f"Compiling Dart kernel ({build_mode}): {entry_dart.name} -> {output_dill.name}")
    run_cmd(cmd, cwd=project_dir)
    if not output_dill.is_file():
        raise FlutterIosBuildError(f"frontend_server did not emit output dill: {output_dill}")
    return output_dill


def _parse_pubspec(project_dir: Path) -> dict[str, Any]:
    pubspec_path = project_dir / "pubspec.yaml"
    if not pubspec_path.is_file():
        return {}
    raw = pubspec_path.read_text(encoding="utf-8", errors="replace")
    try:
        import yaml

        loaded = yaml.safe_load(raw)
        if isinstance(loaded, dict):
            return loaded
    except Exception:
        pass
    # Minimal stdlib fallback when PyYAML is unavailable
    meta: dict[str, Any] = {}
    name_m = re.search(r"(?m)^name:\s*([A-Za-z0-9_.\-]+)\s*$", raw)
    if name_m:
        meta["name"] = name_m.group(1)
    ver_m = re.search(r"(?m)^version:\s*([^\s#]+)", raw)
    if ver_m:
        meta["version"] = ver_m.group(1)
    return meta


def build_flutter_assets(
    project_dir: Path,
    output_assets_dir: Path,
    *,
    tools: FlutterHostTools,
    tree_shake_icons: bool = True,
    used_codepoints: Sequence[int] = (),
) -> dict[str, Any]:
    """Assemble `flutter_assets` with AssetManifest, FontManifest, `font-subset`, and `impellerc`."""
    output_assets_dir.mkdir(parents=True, exist_ok=True)
    pubspec = _parse_pubspec(project_dir)
    flutter_cfg = pubspec.get("flutter") if isinstance(pubspec.get("flutter"), dict) else {}

    asset_manifest: dict[str, list[str]] = {}
    font_manifest: list[dict[str, Any]] = []
    compiled_shaders: list[str] = []
    subset_fonts: list[str] = []

    # 1. Stage declared assets
    raw_assets = flutter_cfg.get("assets") or []
    for entry in raw_assets:
        rel_str = str(entry.get("path") if isinstance(entry, dict) else entry).strip()
        if not rel_str:
            continue
        src = (project_dir / rel_str).resolve()
        if src.is_dir():
            for fp in sorted(src.rglob("*")):
                if fp.is_file():
                    rel = fp.relative_to(project_dir).as_posix()
                    dst = output_assets_dir / rel
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(fp, dst)
                    asset_manifest.setdefault(rel, []).append(rel)
        elif src.is_file():
            rel = src.relative_to(project_dir).as_posix()
            dst = output_assets_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            asset_manifest.setdefault(rel, []).append(rel)

    # 2. Stage declared fonts (+ optional font-subset icon tree-shaking)
    raw_fonts = flutter_cfg.get("fonts") or []
    for fam_entry in raw_fonts:
        if not isinstance(fam_entry, dict):
            continue
        family = str(fam_entry.get("family") or "").strip()
        if not family:
            continue
        fam_fonts: list[dict[str, Any]] = []
        for font_item in fam_entry.get("fonts") or []:
            if not isinstance(font_item, dict):
                continue
            asset_rel = str(font_item.get("asset") or "").strip()
            if not asset_rel:
                continue
            src_font = (project_dir / asset_rel).resolve()
            if not src_font.is_file():
                continue
            dst_font = output_assets_dir / asset_rel
            dst_font.parent.mkdir(parents=True, exist_ok=True)
            did_subset = False
            if (
                tree_shake_icons
                and tools.font_subset_bin is not None
                and src_font.suffix.lower() == ".ttf"
                and used_codepoints
            ):
                cmd = [str(tools.font_subset_bin), str(dst_font), str(src_font)]
                cp_stdin = " ".join(str(cp) for cp in used_codepoints) + "\n"
                proc = subprocess.run(
                    cmd,
                    input=cp_stdin,
                    text=True,
                    capture_output=True,
                    check=False,
                )
                if proc.returncode == 0 and dst_font.is_file():
                    did_subset = True
                    subset_fonts.append(asset_rel)
            if not did_subset:
                shutil.copy2(src_font, dst_font)
            font_meta: dict[str, Any] = {"asset": asset_rel}
            for k in ("weight", "style"):
                if k in font_item:
                    font_meta[k] = font_item[k]
            fam_fonts.append(font_meta)
            asset_manifest.setdefault(asset_rel, []).append(asset_rel)
        if fam_fonts:
            font_manifest.append({"family": family, "fonts": fam_fonts})

    # 3. Compile Impeller Metal shaders with impellerc when declared
    raw_shaders = flutter_cfg.get("shaders") or []
    shader_lib_dir = tools.flutter_sdk / "packages" / "flutter_tools" / "lib" / "src" / "build_system" / "targets"
    with tempfile.TemporaryDirectory(prefix="flutter-impellerc-") as tmp_dir:
        for shader_entry in raw_shaders:
            rel_shader = str(shader_entry).strip()
            if not rel_shader:
                continue
            src_shader = (project_dir / rel_shader).resolve()
            if not src_shader.is_file():
                continue
            dst_shader = output_assets_dir / rel_shader
            dst_shader.parent.mkdir(parents=True, exist_ok=True)
            if tools.impellerc_bin is not None:
                spirv_tmp = Path(tmp_dir) / f"{src_shader.stem}.spirv"
                cmd = [
                    str(tools.impellerc_bin),
                    "--iplr",
                    "--metal-ios",
                    f"--sl={dst_shader}",
                    f"--spirv={spirv_tmp}",
                    f"--input={src_shader}",
                    "--input-type=frag",
                    f"--include={src_shader.parent}",
                ]
                if shader_lib_dir.is_dir():
                    cmd.append(f"--include={shader_lib_dir}")
                proc = run_cmd(cmd, check=False, capture_output=True)
                if proc.returncode == 0 and dst_shader.is_file():
                    compiled_shaders.append(rel_shader)
                else:
                    log_warn(
                        f"impellerc failed for {rel_shader} (rc={proc.returncode}); copying raw shader source."
                    )
                    shutil.copy2(src_shader, dst_shader)
            else:
                shutil.copy2(src_shader, dst_shader)
            asset_manifest.setdefault(rel_shader, []).append(rel_shader)

    (output_assets_dir / "AssetManifest.json").write_text(
        json.dumps(asset_manifest, sort_keys=True) + "\n", encoding="utf-8"
    )
    (output_assets_dir / "FontManifest.json").write_text(
        json.dumps(font_manifest, sort_keys=True) + "\n", encoding="utf-8"
    )
    return {
        "assets_dir": str(output_assets_dir),
        "asset_count": len(asset_manifest),
        "font_families": len(font_manifest),
        "subset_fonts": subset_fonts,
        "compiled_shaders": compiled_shaders,
    }


# ---------------------------------------------------------------------------
# Release/Profile AOT `gen_snapshot` Resolution & Dual-SHA256 Companion Fetch
# ---------------------------------------------------------------------------


def verify_dual_sha256(
    *,
    primary_path: Path,
    primary_expected_sha256: str,
    secondary_path: Path,
    secondary_expected_sha256: str,
) -> tuple[str, str]:
    """Perform dual-SHA256 verification across both manifest/archive and extracted binary."""
    h1 = verify_sha256(primary_path, primary_expected_sha256)
    h2 = verify_sha256(secondary_path, secondary_expected_sha256)
    return h1, h2


def _parse_sha256sums_text(text: str) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) >= 2 and len(parts[0]) == 64:
            fname = parts[1].lstrip("*")
            mapping[fname] = parts[0].lower()
    return mapping


def _host_gen_snapshot_asset_name() -> str:
    host = detect_host_environment()
    if host.is_windows:
        return f"gen_snapshot-windows-{host.arch}.exe"
    return f"gen_snapshot-linux-{host.arch}"


def resolve_ios_gen_snapshot(
    engine_version: str,
    *,
    explicit_path: str = "",
    gen_snapshot_url: str = "",
    gen_snapshot_sha256: str = "",
    companion_repo: str = DEFAULT_GEN_SNAPSHOT_REPO,
    tool_cache_dir: str | Path | None = None,
    flutter_engine_cache_dir: Path | None = None,
    ikernel_path: str = "",
) -> GenSnapshotRunner:
    """Resolve host-runnable iOS ARM64 Dart AOT `gen_snapshot` via 3-tier priority chain.

    1. Explicit `--ios-gen-snapshot` / `FLUTTER_IOS_GEN_SNAPSHOT` path.
    2. Dual-SHA256 verified fetch from `BSD-3-Clause` `ShintoKosei/dart-ios-gen-snapshot`
       (or explicit `gen_snapshot_url`) pinned by `<engine_hash>`.
    3. ARM64 `ikernel` running official Apple Darwin `gen_snapshot_arm64`.
    """
    eng = engine_version.strip().lower()

    # Tier 1: Explicit host gen_snapshot binary
    cand_explicit = explicit_path.strip() or os.environ.get("FLUTTER_IOS_GEN_SNAPSHOT", "").strip()
    if cand_explicit:
        p = Path(os.path.expanduser(cand_explicit)).resolve()
        if not p.is_file():
            raise FlutterIosBuildError(f"Explicit --ios-gen-snapshot path not found: {p}")
        ensure_executable([p])
        return GenSnapshotRunner(
            strategy="explicit",
            command_prefix=(str(p),),
            binary_path=p,
            engine_version=eng,
        )

    # Tier 2: Dual-SHA256 verified companion repo (`ShintoKosei/dart-ios-gen-snapshot`)
    tc = _resolve_tool_cache_dir(tool_cache_dir)
    asset_name = _host_gen_snapshot_asset_name()
    snap_cache_dir = tc / "dart-ios-gen-snapshot" / eng
    cached_bin = snap_cache_dir / asset_name
    cached_sha_file = snap_cache_dir / f"{asset_name}.sha256"

    if cached_bin.is_file() and cached_sha_file.is_file():
        saved_sha = cached_sha_file.read_text(encoding="utf-8").strip().lower()
        if len(saved_sha) == 64:
            if gen_snapshot_sha256.strip() and not hmac.compare_digest(
                saved_sha, gen_snapshot_sha256.strip().lower()
            ):
                log_warn("Cached gen_snapshot SHA-256 differs from pinned digest; re-fetching.")
            else:
                verify_sha256(cached_bin, saved_sha)
                ensure_executable([cached_bin])
                return GenSnapshotRunner(
                    strategy="companion-dual-sha256",
                    command_prefix=(str(cached_bin),),
                    binary_path=cached_bin,
                    engine_version=eng,
                )

    companion_error: str = ""
    repo_slug = companion_repo.strip() or DEFAULT_GEN_SNAPSHOT_REPO
    sums_url = f"https://github.com/{repo_slug}/releases/download/engine-{eng}/SHA256SUMS.txt"
    asset_url = (
        gen_snapshot_url.strip()
        or f"https://github.com/{repo_slug}/releases/download/engine-{eng}/{asset_name}"
    )
    try:
        validate_https_url(asset_url, "gen-snapshot-url")
        snap_cache_dir.mkdir(parents=True, exist_ok=True)
        manifest_sha = ""
        if not gen_snapshot_url.strip():
            validate_https_url(sums_url, "gen-snapshot-sums-url")
            with http_request_with_retry(sums_url, timeout=30.0, max_retries=2) as resp:
                sums_text = resp.read().decode("utf-8", errors="replace")
            sums_map = _parse_sha256sums_text(sums_text)
            manifest_sha = sums_map.get(asset_name, "")
            if not manifest_sha:
                raise FlutterIosBuildError(
                    f"Asset {asset_name!r} missing in {sums_url}"
                )

        pinned_sha = gen_snapshot_sha256.strip().lower()
        if pinned_sha and manifest_sha and not hmac.compare_digest(pinned_sha, manifest_sha):
            raise FlutterIosBuildError(
                f"Dual-SHA256 conflict for {asset_name}: pinned {pinned_sha} != manifest {manifest_sha}"
            )
        effective_sha = pinned_sha or manifest_sha
        if not effective_sha:
            raise FlutterIosBuildError(
                "Dual-SHA256 verification requires a SHA-256 digest from SHA256SUMS.txt or --gen-snapshot-sha256."
            )

        download_file(asset_url, cached_bin, expected_sha256=effective_sha)
        # Second independent verification pass against persisted digest
        actual_sha = hashlib.sha256(cached_bin.read_bytes()).hexdigest().lower()
        if not hmac.compare_digest(actual_sha, effective_sha):
            cached_bin.unlink(missing_ok=True)
            raise FlutterIosBuildError(f"Secondary SHA-256 check failed for {cached_bin}")
        cached_sha_file.write_text(actual_sha + "\n", encoding="utf-8")
        ensure_executable([cached_bin])
        return GenSnapshotRunner(
            strategy="companion-dual-sha256",
            command_prefix=(str(cached_bin),),
            binary_path=cached_bin,
            engine_version=eng,
        )
    except Exception as exc:
        companion_error = str(exc)
        log_warn(f"Companion gen_snapshot fetch unavailable ({companion_error}); checking ARM64 ikernel fallback.")

    # Tier 3: ARM64 ikernel executing official Apple Darwin gen_snapshot_arm64
    ikernel_bin = (
        ikernel_path.strip()
        or os.environ.get("IKERNEL_PATH", "").strip()
        or shutil.which("ikernel")
        or ""
    )
    darwin_snap: Path | None = None
    if flutter_engine_cache_dir is not None:
        for cand_name in ("gen_snapshot_arm64", "arm64/gen_snapshot_arm64"):
            cand = flutter_engine_cache_dir / cand_name
            if cand.is_file():
                darwin_snap = cand
                break
    if ikernel_bin and Path(ikernel_bin).is_file() and darwin_snap is not None and get_host_arch() == "aarch64":
        ensure_executable([Path(ikernel_bin), darwin_snap])
        return GenSnapshotRunner(
            strategy="ikernel",
            command_prefix=(str(Path(ikernel_bin).resolve()), str(darwin_snap.resolve())),
            binary_path=darwin_snap.resolve(),
            engine_version=eng,
        )

    raise FlutterIosBuildError(
        f"Unable to resolve iOS ARM64 gen_snapshot for engine {eng}. "
        f"Provide --ios-gen-snapshot, ensure {repo_slug} publishes engine-{eng} ({companion_error}), "
        f"or use --build-mode debug (JIT kernel_blob.bin) or ARM64 ikernel + gen_snapshot_arm64."
    )


def _write_app_framework_info_plist(
    app_fw_dir: Path,
    *,
    bundle_id: str,
    version: str = "1.0.0",
    min_ios_version: str = "16.0",
) -> Path:
    plist_path = app_fw_dir / "Info.plist"
    payload = {
        "CFBundleDevelopmentRegion": "en",
        "CFBundleExecutable": "App",
        "CFBundleIdentifier": f"{bundle_id}.AppFramework" if bundle_id else "io.flutter.flutter.app",
        "CFBundleInfoDictionaryVersion": "6.0",
        "CFBundleName": "App",
        "CFBundlePackageType": "FMWK",
        "CFBundleShortVersionString": version,
        "CFBundleSignature": "????",
        "CFBundleSupportedPlatforms": ["iPhoneOS"],
        "CFBundleVersion": version,
        "MinimumOSVersion": min_ios_version,
    }
    plist_path.write_bytes(plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=True))
    return plist_path


def _find_ios_clang(cxx: bool = False) -> str:
    names = ("ios-arm64-clang++", "clang++") if cxx else ("ios-arm64-clang", "clang")
    for name in names:
        hit = which_linux_tool(name) or shutil.which(name)
        if hit:
            return hit
    llvm = find_llvm_tool("clang++" if cxx else "clang")
    if llvm:
        return llvm
    raise FlutterIosBuildError(f"Required iOS cross-compiler not found on PATH: {names[0]}")


def _is_wrapped_ios_clang(bin_path: str) -> bool:
    stem = Path(bin_path).stem.lower()
    return stem.startswith("ios-arm64-clang")


def _ios_clang_base_flags(clang_bin: str, *, ios_sdk: Path | None, min_ios_version: str) -> list[str]:
    if _is_wrapped_ios_clang(clang_bin):
        return []
    flags = ["-target", f"arm64-apple-ios{min_ios_version}"]
    if ios_sdk is not None and ios_sdk.is_dir():
        flags.extend(["-isysroot", str(ios_sdk)])
    return flags


def compile_aot_app_framework(
    *,
    dill_path: Path,
    flutter_assets_dir: Path,
    output_dir: Path,
    gen_snapshot: GenSnapshotRunner,
    bundle_id: str,
    version: str = "1.0.0",
    min_ios_version: str = "16.0",
    ios_sdk: Path | None = None,
    extra_gen_snapshot_args: Sequence[str] = (),
) -> Path:
    """Compile `app.dill` -> `snapshot_assembly.S` -> `App.framework/App` (+ 8B stroff align)."""
    output_dir.mkdir(parents=True, exist_ok=True)
    asm_path = output_dir / "snapshot_assembly.S"
    obj_path = output_dir / "snapshot_assembly.o"

    snap_cmd = [
        *gen_snapshot.command_prefix,
        "--deterministic",
        "--snapshot_kind=app-aot-assembly",
        f"--assembly={asm_path}",
        *extra_gen_snapshot_args,
        str(dill_path),
    ]
    log_info(f"Running AOT gen_snapshot ({gen_snapshot.strategy}) -> {asm_path.name}")
    run_cmd(snap_cmd)
    if not asm_path.is_file():
        raise FlutterIosBuildError(f"gen_snapshot failed to emit {asm_path}")

    clang = _find_ios_clang(cxx=False)
    base_flags = _ios_clang_base_flags(clang, ios_sdk=ios_sdk, min_ios_version=min_ios_version)
    run_cmd([clang, *base_flags, "-c", str(asm_path), "-o", str(obj_path)])

    app_fw = output_dir / "App.framework"
    if app_fw.exists():
        shutil.rmtree(app_fw)
    app_fw.mkdir(parents=True, exist_ok=True)
    app_bin = app_fw / "App"

    link_cmd = [
        clang,
        *base_flags,
        "-dynamiclib",
        "-Wl,-install_name,@rpath/App.framework/App",
        "-Wl,-compatibility_version,1.0.0",
        "-Wl,-current_version,1.0.0",
        str(obj_path),
        "-o",
        str(app_bin),
    ]
    run_cmd(link_cmd)
    ensure_executable([app_bin])
    align_macho64_linkedit_stroff_file(app_bin)

    _write_app_framework_info_plist(
        app_fw, bundle_id=bundle_id, version=version, min_ios_version=min_ios_version
    )
    dst_assets = app_fw / "flutter_assets"
    if flutter_assets_dir.is_dir():
        shutil.copytree(flutter_assets_dir, dst_assets, symlinks=False, dirs_exist_ok=True)
    return app_fw


def build_debug_jit_app_framework(
    *,
    dill_path: Path,
    flutter_assets_dir: Path,
    output_dir: Path,
    bundle_id: str,
    version: str = "1.0.0",
    min_ios_version: str = "16.0",
    ios_sdk: Path | None = None,
    vm_snapshot_data: Path | None = None,
    isolate_snapshot_data: Path | None = None,
) -> Path:
    """Build Debug JIT `App.framework` embedding `flutter_assets/kernel_blob.bin`."""
    output_dir.mkdir(parents=True, exist_ok=True)
    app_fw = output_dir / "App.framework"
    if app_fw.exists():
        shutil.rmtree(app_fw)
    app_fw.mkdir(parents=True, exist_ok=True)

    stub_c = output_dir / "flutter_debug_app_fw.c"
    stub_c.write_text(
        '__attribute__((visibility("default"))) const char *const kFlutterAppFrameworkMode = "debug-jit";\n',
        encoding="utf-8",
    )
    app_bin = app_fw / "App"
    clang = _find_ios_clang(cxx=False)
    base_flags = _ios_clang_base_flags(clang, ios_sdk=ios_sdk, min_ios_version=min_ios_version)
    run_cmd(
        [
            clang,
            *base_flags,
            "-dynamiclib",
            "-Wl,-install_name,@rpath/App.framework/App",
            "-Wl,-compatibility_version,1.0.0",
            "-Wl,-current_version,1.0.0",
            str(stub_c),
            "-o",
            str(app_bin),
        ]
    )
    ensure_executable([app_bin])
    align_macho64_linkedit_stroff_file(app_bin)

    _write_app_framework_info_plist(
        app_fw, bundle_id=bundle_id, version=version, min_ios_version=min_ios_version
    )
    dst_assets = app_fw / "flutter_assets"
    dst_assets.mkdir(parents=True, exist_ok=True)
    if flutter_assets_dir.is_dir():
        shutil.copytree(flutter_assets_dir, dst_assets, symlinks=False, dirs_exist_ok=True)
    shutil.copy2(dill_path, dst_assets / "kernel_blob.bin")
    if vm_snapshot_data is not None and vm_snapshot_data.is_file():
        shutil.copy2(vm_snapshot_data, dst_assets / "vm_snapshot_data")
    if isolate_snapshot_data is not None and isolate_snapshot_data.is_file():
        shutil.copy2(isolate_snapshot_data, dst_assets / "isolate_snapshot_data")
    return app_fw


# ---------------------------------------------------------------------------
# Zero-CocoaPods Plugin Discovery (SwiftPM 3.44+, .podspec, Cargokit Rust FFI)
# ---------------------------------------------------------------------------


def _parse_ruby_string_list(podspec_text: str, attr_name: str) -> list[str]:
    values: list[str] = []
    # Array form: s.source_files = ['Classes/**/*', 'Other/*.m']
    arr_pat = re.compile(
        rf"\b[a-z_][a-z0-9_]*\.{re.escape(attr_name)}\s*=\s*\[([^\]]*)\]",
        re.DOTALL,
    )
    for m in arr_pat.finditer(podspec_text):
        for s_m in re.finditer(r"['\"]([^'\"]+)['\"]", m.group(1)):
            values.append(s_m.group(1).strip())
    # Single or comma-separated string form: s.frameworks = 'UIKit', 'AVFoundation'
    line_pat = re.compile(
        rf"(?m)^\s*[a-z_][a-z0-9_]*\.{re.escape(attr_name)}\s*=\s*([^#\n\[][^\n#]*)$"
    )
    for m in line_pat.finditer(podspec_text):
        for s_m in re.finditer(r"['\"]([^'\"]+)['\"]", m.group(1)):
            tok = s_m.group(1).strip()
            if tok not in values:
                values.append(tok)
    return values


def _expand_podspec_globs(base_dir: Path, patterns: Sequence[str]) -> list[Path]:
    found: list[Path] = []
    seen: set[Path] = set()
    for pat in patterns:
        # Handle brace expansion like *.{h,m,mm,swift}
        expanded_pats: list[str] = [pat]
        brace_m = re.search(r"\{([^}]+)\}", pat)
        if brace_m:
            alts = [a.strip() for a in brace_m.group(1).split(",") if a.strip()]
            prefix = pat[: brace_m.start()]
            suffix = pat[brace_m.end() :]
            expanded_pats = [f"{prefix}{alt}{suffix}" for alt in alts]
        for ep in expanded_pats:
            for cand in sorted(base_dir.glob(ep)):
                if cand.is_file():
                    rp = cand.resolve()
                    if rp not in seen:
                        seen.add(rp)
                        found.append(rp)
    return found


def parse_flutter_swiftpm_plugins(project_dir: Path) -> list[FlutterPluginInfo]:
    """Parse Flutter 3.44+ `FlutterGeneratedPluginSwiftPackage/Package.swift` local dependencies."""
    pkg_swift = (
        project_dir
        / "ios"
        / "Flutter"
        / "ephemeral"
        / "Packages"
        / "FlutterGeneratedPluginSwiftPackage"
        / "Package.swift"
    )
    if not pkg_swift.is_file():
        return []
    text = pkg_swift.read_text(encoding="utf-8", errors="replace")
    plugins: list[FlutterPluginInfo] = []
    # Match .package(name: "foo", path: "/path/to/foo/ios/foo")
    dep_re = re.compile(
        r'\.package\s*\(\s*name\s*:\s*"([^"]+)"\s*,\s*path\s*:\s*"([^"]+)"\s*\)'
    )
    for m in dep_re.finditer(text):
        pkg_name = m.group(1).strip()
        raw_path = m.group(2).strip()
        pkg_dir = (pkg_swift.parent / raw_path).resolve()
        if not pkg_dir.is_dir():
            continue
        inner_pkg = pkg_dir / "Package.swift"
        src_files: list[Path] = []
        hdr_files: list[Path] = []
        inc_dirs: list[Path] = []
        sources_root = pkg_dir / "Sources"
        if sources_root.is_dir():
            for fp in sorted(sources_root.rglob("*")):
                if not fp.is_file():
                    continue
                suf = fp.suffix.lower()
                if suf in (".swift", ".m", ".mm", ".c", ".cc", ".cpp"):
                    src_files.append(fp.resolve())
                elif suf in (".h", ".hpp"):
                    hdr_files.append(fp.resolve())
                    if fp.parent.resolve() not in inc_dirs:
                        inc_dirs.append(fp.parent.resolve())
        plugins.append(
            FlutterPluginInfo(
                name=pkg_name,
                root_dir=pkg_dir,
                kind="swiftpm",
                module_name=pkg_name.replace("-", "_"),
                swift_package_path=inner_pkg if inner_pkg.is_file() else None,
                source_files=src_files,
                public_headers=hdr_files,
                include_dirs=inc_dirs,
            )
        )
    return plugins


def parse_cargokit_crate(plugin_root: Path, podspec_text: str = "") -> tuple[Path | None, str, str]:
    """Detect a Cargokit Rust FFI crate (`rust_lib_*`) inside a Flutter plugin."""
    has_cargokit = (
        "cargokit" in podspec_text.lower()
        or (plugin_root / "cargokit").is_dir()
        or (plugin_root / "rust_builder").is_dir()
        or plugin_root.name.startswith("rust_lib_")
    )
    if not has_cargokit:
        return None, "", ""

    manifest_candidates = [
        plugin_root / "rust" / "Cargo.toml",
        plugin_root / "Cargo.toml",
        plugin_root.parent / "rust" / "Cargo.toml",
        plugin_root / ".." / "rust" / "Cargo.toml",
    ]
    # Also inspect cargokit/build_pod.sh invocation inside podspec for relative manifest path
    m_dir = re.search(r"build_pod\.sh[^\n]*?\s+(\S+)", podspec_text)
    if m_dir:
        hint = m_dir.group(1).strip("'\"")
        manifest_candidates.insert(0, (plugin_root / "ios" / hint / "Cargo.toml").resolve())
        manifest_candidates.insert(1, (plugin_root / hint / "Cargo.toml").resolve())

    for cand in manifest_candidates:
        if cand.is_file():
            raw = cand.read_text(encoding="utf-8", errors="replace")
            pkg_m = re.search(r'(?ms)^\[package\].*?^name\s*=\s*"([^"]+)"', raw)
            lib_m = re.search(r'(?ms)^\[lib\].*?^name\s*=\s*"([^"]+)"', raw)
            crate_name = pkg_m.group(1).strip() if pkg_m else plugin_root.name
            lib_name = (lib_m.group(1).strip() if lib_m else crate_name).replace("-", "_")
            return cand.resolve(), crate_name, lib_name

    return None, "", ""


def discover_flutter_plugins(project_dir: Path) -> list[FlutterPluginInfo]:
    """Discover all iOS Flutter plugins across SwiftPM (3.44+), `.podspec`, and Cargokit."""
    discovered: dict[str, FlutterPluginInfo] = {}

    # 1. Flutter 3.44+ SwiftPM generated package
    for spm_plugin in parse_flutter_swiftpm_plugins(project_dir):
        discovered[spm_plugin.name] = spm_plugin

    # 2. `.flutter-plugins-dependencies` JSON (standard Flutter >= 1.20)
    plugin_entries: list[tuple[str, Path, str]] = []
    deps_json = project_dir / ".flutter-plugins-dependencies"
    if deps_json.is_file():
        try:
            data = json.loads(deps_json.read_text(encoding="utf-8"))
            ios_list = (data.get("plugins") or {}).get("ios") or []
            for item in ios_list:
                if not isinstance(item, dict):
                    continue
                name = str(item.get("name") or "").strip()
                p_path = str(item.get("path") or "").strip()
                if name and p_path:
                    resolved = Path(p_path)
                    if not resolved.is_absolute():
                        resolved = (project_dir / resolved).resolve()
                    plugin_entries.append((name, resolved, ""))
        except (OSError, json.JSONDecodeError) as exc:
            log_warn(f"Failed to parse {deps_json}: {exc}")

    # 3. Legacy `.flutter-plugins` key=value fallback
    legacy_file = project_dir / ".flutter-plugins"
    if not plugin_entries and legacy_file.is_file():
        for raw_line in legacy_file.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            name, raw_p = line.split("=", 1)
            p = Path(raw_p.strip())
            if not p.is_absolute():
                p = (project_dir / p).resolve()
            plugin_entries.append((name.strip(), p, ""))

    for name, root_dir, _hint in plugin_entries:
        # Read plugin class from plugin's pubspec.yaml if available
        plugin_pub = _parse_pubspec(root_dir)
        plugin_class = ""
        try:
            platforms = plugin_pub.get("flutter", {}).get("plugin", {}).get("platforms", {})
            ios_plat = platforms.get("ios") or {}
            if isinstance(ios_plat, dict):
                plugin_class = str(ios_plat.get("pluginClass") or "").strip()
        except Exception:
            pass

        if name in discovered:
            if plugin_class and not discovered[name].plugin_class:
                discovered[name].plugin_class = plugin_class
            continue

        # Locate .podspec under ios/ or darwin/
        podspec_path: Path | None = None
        for sub in ("ios", "darwin", ""):
            search_dir = (root_dir / sub) if sub else root_dir
            if search_dir.is_dir():
                pods = sorted(search_dir.glob("*.podspec"))
                if pods:
                    podspec_path = pods[0]
                    break

        podspec_text = podspec_path.read_text(encoding="utf-8", errors="replace") if podspec_path else ""
        cargo_manifest, crate_name, lib_name = parse_cargokit_crate(root_dir, podspec_text)

        if cargo_manifest is not None:
            discovered[name] = FlutterPluginInfo(
                name=name,
                root_dir=root_dir,
                kind="cargokit",
                plugin_class=plugin_class,
                module_name=name.replace("-", "_"),
                podspec_path=podspec_path,
                cargokit_manifest=cargo_manifest,
                rust_crate_name=crate_name,
                rust_lib_name=lib_name,
            )
            continue

        if podspec_path is not None:
            pod_base = podspec_path.parent
            src_pats = _parse_ruby_string_list(podspec_text, "source_files") or [
                "Classes/**/*.{h,m,mm,c,cpp,swift}",
                "Sources/**/*.{h,m,mm,c,cpp,swift}",
            ]
            hdr_pats = _parse_ruby_string_list(podspec_text, "public_header_files")
            all_files = _expand_podspec_globs(pod_base, src_pats)
            src_files = [
                f for f in all_files if f.suffix.lower() in (".m", ".mm", ".c", ".cc", ".cpp", ".swift")
            ]
            hdr_files = _expand_podspec_globs(pod_base, hdr_pats) if hdr_pats else [
                f for f in all_files if f.suffix.lower() in (".h", ".hpp")
            ]
            inc_dirs = sorted({f.parent for f in hdr_files} | {f.parent for f in all_files})
            vendored = [
                (pod_base / vf).resolve()
                for vf in _parse_ruby_string_list(podspec_text, "vendored_frameworks")
                if (pod_base / vf).exists()
            ]
            discovered[name] = FlutterPluginInfo(
                name=name,
                root_dir=root_dir,
                kind="podspec",
                plugin_class=plugin_class,
                module_name=name.replace("-", "_"),
                podspec_path=podspec_path,
                source_files=src_files,
                public_headers=hdr_files,
                include_dirs=inc_dirs,
                frameworks=_parse_ruby_string_list(podspec_text, "frameworks"),
                weak_frameworks=_parse_ruby_string_list(podspec_text, "weak_frameworks"),
                libraries=_parse_ruby_string_list(podspec_text, "libraries"),
                vendored_frameworks=vendored,
            )

    return list(discovered.values())


def generate_plugin_registrant_m(
    plugins: Sequence[FlutterPluginInfo],
    output_dir: Path,
) -> tuple[Path, Path]:
    """Emit `GeneratedPluginRegistrant.h` and `GeneratedPluginRegistrant.m` for iOS plugins."""
    output_dir.mkdir(parents=True, exist_ok=True)
    header_path = output_dir / "GeneratedPluginRegistrant.h"
    impl_path = output_dir / "GeneratedPluginRegistrant.m"

    header_src = (
        "// Flutter plugin registrant header emitted automatically by apple-cross-action.\n"
        "#ifndef GeneratedPluginRegistrant_h\n"
        "#define GeneratedPluginRegistrant_h\n\n"
        "#import <Flutter/Flutter.h>\n\n"
        "NS_ASSUME_NONNULL_BEGIN\n\n"
        "@interface GeneratedPluginRegistrant : NSObject\n"
        "+ (void)registerWithRegistry:(NSObject<FlutterPluginRegistry>*)registry;\n"
        "@end\n\n"
        "NS_ASSUME_NONNULL_END\n"
        "#endif /* GeneratedPluginRegistrant_h */\n"
    )

    imports: list[str] = []
    registrations: list[str] = []
    for plugin in plugins:
        cls = plugin.plugin_class.strip()
        if not cls or cls == "none":
            continue
        mod = plugin.module_name or plugin.name.replace("-", "_")
        header_name = f"{cls}.h"
        imports.append(
            f"#if __has_include(<{mod}/{header_name}>)\n"
            f"#import <{mod}/{header_name}>\n"
            f"#elif __has_include(\"{header_name}\")\n"
            f"#import \"{header_name}\"\n"
            f"#else\n"
            f"@import {mod};\n"
            f"#endif\n"
        )
        registrations.append(
            f'  [{cls} registerWithRegistrar:[registry registrarForPlugin:@"{cls}"]];\n'
        )

    impl_src = (
        "// Flutter plugin registrant source emitted automatically by apple-cross-action.\n"
        '#import "GeneratedPluginRegistrant.h"\n\n'
        + "".join(imports)
        + "\n@implementation GeneratedPluginRegistrant\n\n"
        "+ (void)registerWithRegistry:(NSObject<FlutterPluginRegistry>*)registry {\n"
        + ("".join(registrations) if registrations else "  (void)registry;\n")
        + "}\n\n"
        "@end\n"
    )

    header_path.write_text(header_src, encoding="utf-8")
    impl_path.write_text(impl_src, encoding="utf-8")
    return header_path, impl_path


def compile_cargokit_rust_crate(
    plugin: FlutterPluginInfo,
    *,
    target_dir: Path,
    release: bool = True,
) -> Path:
    """Cross-compile a Cargokit Rust FFI plugin crate (`rust_lib_*`) for `aarch64-apple-ios`."""
    if plugin.cargokit_manifest is None or not plugin.cargokit_manifest.is_file():
        raise FlutterIosBuildError(f"Cargokit plugin {plugin.name} lacks Cargo.toml")
    cargo_bin = shutil.which("cargo") or which_linux_tool("cargo")
    if not cargo_bin:
        raise FlutterIosBuildError("Rust 'cargo' binary is required to build Cargokit FFI plugins")

    profile = "release" if release else "debug"
    cmd = [
        cargo_bin,
        "build",
        "--manifest-path",
        str(plugin.cargokit_manifest),
        "--target",
        "aarch64-apple-ios",
        "--target-dir",
        str(target_dir),
    ]
    if release:
        cmd.append("--release")

    log_info(f"Building Cargokit Rust FFI crate {plugin.rust_crate_name} for aarch64-apple-ios...")
    run_cmd(cmd, cwd=plugin.cargokit_manifest.parent)

    lib_name = plugin.rust_lib_name or plugin.rust_crate_name.replace("-", "_")
    static_lib = target_dir / "aarch64-apple-ios" / profile / f"lib{lib_name}.a"
    if not static_lib.is_file():
        candidates = list((target_dir / "aarch64-apple-ios" / profile).glob("lib*.a"))
        if candidates:
            static_lib = candidates[0]
        else:
            raise FlutterIosBuildError(
                f"Cargokit cargo build did not produce static archive {static_lib}"
            )
    return static_lib


# ---------------------------------------------------------------------------
# Upstream `ios/Runner/` Metadata & Cross-Compilation
# ---------------------------------------------------------------------------


def _expand_ios_plist_vars(
    plist_obj: Any,
    variables: Mapping[str, str],
) -> Any:
    if isinstance(plist_obj, str):
        def _repl(match: re.Match[str]) -> str:
            key = (match.group(1) or match.group(2) or "").strip()
            return variables.get(key, "")

        return re.sub(r"\$\(([^)]+)\)|\$\{([^}]+)\}", _repl, plist_obj)
    if isinstance(plist_obj, list):
        return [_expand_ios_plist_vars(v, variables) for v in plist_obj]
    if isinstance(plist_obj, dict):
        return {k: _expand_ios_plist_vars(v, variables) for k, v in plist_obj.items()}
    return plist_obj


def _infer_runner_metadata(
    project_dir: Path,
    *,
    app_name: str = "",
    bundle_id: str = "",
    version: str = "",
    short_version: str = "",
) -> dict[str, str]:
    pubspec = _parse_pubspec(project_dir)
    pub_name = str(pubspec.get("name") or "Runner").strip()
    pub_ver = str(pubspec.get("version") or "1.0.0+1").strip()
    if "+" in pub_ver:
        p_short, p_build = pub_ver.split("+", 1)
    else:
        p_short, p_build = pub_ver, "1"

    pbxproj = project_dir / "ios" / "Runner.xcodeproj" / "project.pbxproj"
    pbx_bid = ""
    if pbxproj.is_file():
        pbx_text = pbxproj.read_text(encoding="utf-8", errors="replace")
        m = re.search(r'PRODUCT_BUNDLE_IDENTIFIER\s*=\s*"?([A-Za-z0-9_.\-]+)"?\s*;', pbx_text)
        if m:
            pbx_bid = m.group(1).strip()

    eff_app = app_name.strip() or "Runner"
    eff_bid = bundle_id.strip() or pbx_bid or f"com.example.{re.sub(r'[^A-Za-z0-9]+', '', pub_name.lower()) or 'flutterapp'}"
    eff_short = short_version.strip() or p_short or "1.0.0"
    eff_build = version.strip() or p_build or "1"
    return {
        "app_name": eff_app,
        "display_name": app_name.strip() or pub_name,
        "bundle_id": eff_bid,
        "short_version": eff_short,
        "version": eff_build,
    }


def build_flutter_ios(
    *,
    project_dir: str | Path = ".",
    flutter_sdk: str = "",
    build_mode: str = "release",
    target: str = "lib/main.dart",
    app_name: str = "",
    bundle_id: str = "",
    version: str = "",
    short_version: str = "",
    min_ios_version: str = "16.0",
    ios_gen_snapshot: str = "",
    gen_snapshot_url: str = "",
    gen_snapshot_sha256: str = "",
    gen_snapshot_repo: str = DEFAULT_GEN_SNAPSHOT_REPO,
    flutter_storage_base_url: str = "",
    tool_cache_dir: str = "",
    dart_defines: Sequence[str] = (),
    tree_shake_icons: bool = True,
    strip_symbols: bool = True,
    codesign_identity: str = "adhoc",
    p12_file: str = "",
    p12_base64: str = "",
    p12_password: str = "",
    windows_cert_thumbprint: str = "",
    mobileprovision_file: str = "",
    mobileprovision_base64: str = "",
    entitlements_path: str = "",
    output_dir: str = "dist-flutter-ios",
    ipa_out: str = "",
    check_linkage: bool = True,
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """End-to-end zero-Mac Flutter iOS build producing a signed `.ipa`."""
    proj = Path(os.path.abspath(str(project_dir)))
    if not proj.is_dir():
        raise FileNotFoundError(f"Flutter project directory not found: {proj}")
    mode = (build_mode or "release").strip().lower()
    if mode not in _BUILD_MODE_BUCKETS:
        raise ValueError(f"Unsupported Flutter build-mode: {build_mode!r}")

    wd = work_dir or get_work_dir(prefix="flutter-ios-", register_scrub=True)
    sdk_root = locate_flutter_sdk(flutter_sdk)
    tools = locate_flutter_host_tools(sdk_root, build_mode=mode)
    meta = _infer_runner_metadata(
        proj,
        app_name=app_name,
        bundle_id=bundle_id,
        version=version,
        short_version=short_version,
    )

    ios_sdk_env = os.environ.get("IPHONEOS_SDKROOT", "").strip() or os.environ.get("SDKROOT", "").strip()
    ios_sdk = Path(ios_sdk_env) if ios_sdk_env and Path(ios_sdk_env).is_dir() else None

    # 1. Stage Flutter.xcframework from GCS
    flutter_xcfw = fetch_flutter_xcframework(
        tools.engine_version,
        build_mode=mode,
        cache_dir=tool_cache_dir or None,
        mirror_base=flutter_storage_base_url,
    )
    flutter_slice = resolve_xcframework_slice(flutter_xcfw, platform="ios", arch="arm64", simulator=False)

    # 2. Compile Dart kernel (app.dill) and Flutter assets
    entry_path = (proj / target).resolve()
    if not entry_path.is_file():
        raise FileNotFoundError(f"Flutter entry Dart target not found: {entry_path}")
    dill_path = wd / "app.dill"
    compile_kernel_dill(
        tools,
        project_dir=proj,
        entry_dart=entry_path,
        output_dill=dill_path,
        build_mode=mode,
        dart_defines=dart_defines,
    )
    assets_dir = wd / "flutter_assets"
    build_flutter_assets(proj, assets_dir, tools=tools, tree_shake_icons=tree_shake_icons)

    # 3. Build App.framework (Release/Profile AOT or Debug JIT)
    fw_stage = wd / "frameworks"
    fw_stage.mkdir(parents=True, exist_ok=True)
    if mode in ("release", "profile"):
        runner = resolve_ios_gen_snapshot(
            tools.engine_version,
            explicit_path=ios_gen_snapshot,
            gen_snapshot_url=gen_snapshot_url,
            gen_snapshot_sha256=gen_snapshot_sha256,
            companion_repo=gen_snapshot_repo,
            tool_cache_dir=tool_cache_dir or None,
            flutter_engine_cache_dir=flutter_xcfw.parent,
        )
        app_fw = compile_aot_app_framework(
            dill_path=dill_path,
            flutter_assets_dir=assets_dir,
            output_dir=fw_stage,
            gen_snapshot=runner,
            bundle_id=meta["bundle_id"],
            version=meta["short_version"],
            min_ios_version=min_ios_version,
            ios_sdk=ios_sdk,
        )
    else:
        vm_snap = flutter_xcfw.parent / "vm_snapshot_data"
        iso_snap = flutter_xcfw.parent / "isolate_snapshot_data"
        app_fw = build_debug_jit_app_framework(
            dill_path=dill_path,
            flutter_assets_dir=assets_dir,
            output_dir=fw_stage,
            bundle_id=meta["bundle_id"],
            version=meta["short_version"],
            min_ios_version=min_ios_version,
            ios_sdk=ios_sdk,
            vm_snapshot_data=vm_snap if vm_snap.is_file() else None,
            isolate_snapshot_data=iso_snap if iso_snap.is_file() else None,
        )

    # 4. Discover & compile native plugins (SwiftPM 3.44+, .podspec, Cargokit Rust FFI)
    plugins = discover_flutter_plugins(proj)
    gen_dir = wd / "generated"
    _reg_h, reg_m = generate_plugin_registrant_m(plugins, gen_dir)

    obj_dir = wd / "obj"
    obj_dir.mkdir(parents=True, exist_ok=True)
    clang = _find_ios_clang(cxx=False)
    clangxx = _find_ios_clang(cxx=True)
    base_flags = _ios_clang_base_flags(clang, ios_sdk=ios_sdk, min_ios_version=min_ios_version)

    compiled_objs: list[Path] = []
    force_load_libs: list[Path] = []
    plugin_frameworks: list[str] = ["UIKit", "Foundation", "CoreGraphics", "QuartzCore", "Metal"]
    plugin_weak_frameworks: list[str] = []
    plugin_libraries: list[str] = []
    extra_fw_dirs: list[Path] = [flutter_slice.slice_dir, fw_stage]
    extra_inc_dirs: list[Path] = [gen_dir]
    embed_fw_paths: list[Path] = [flutter_slice.library_path, app_fw]

    for plugin in plugins:
        if plugin.kind == "cargokit":
            static_a = compile_cargokit_rust_crate(
                plugin,
                target_dir=wd / "cargo-target" / plugin.name,
                release=(mode != "debug"),
            )
            force_load_libs.append(static_a)
            continue

        for fw in plugin.frameworks:
            if fw not in plugin_frameworks:
                plugin_frameworks.append(fw)
        for wfw in plugin.weak_frameworks:
            if wfw not in plugin_weak_frameworks:
                plugin_weak_frameworks.append(wfw)
        for lib in plugin.libraries:
            if lib not in plugin_libraries:
                plugin_libraries.append(lib)
        for inc in plugin.include_dirs:
            if inc not in extra_inc_dirs:
                extra_inc_dirs.append(inc)
        for vfw in plugin.vendored_frameworks:
            if vfw.suffix.lower() == ".xcframework":
                sl = resolve_xcframework_slice(vfw, platform="ios", arch="arm64", simulator=False)
                extra_fw_dirs.append(sl.slice_dir)
                embed_fw_paths.append(sl.library_path)
            elif vfw.suffix.lower() == ".framework":
                extra_fw_dirs.append(vfw.parent)
                embed_fw_paths.append(vfw)

        for idx, src in enumerate(plugin.source_files):
            if src.suffix.lower() == ".swift":
                continue
            compiler = clangxx if src.suffix.lower() in (".mm", ".cpp", ".cc", ".cxx") else clang
            out_o = obj_dir / f"plugin_{plugin.name}_{idx}_{src.stem}.o"
            c_cmd = [
                compiler,
                *base_flags,
                "-fobjc-arc",
                "-fmodules",
                f"-F{flutter_slice.slice_dir}",
                *[f"-I{d}" for d in plugin.include_dirs],
                "-c",
                str(src),
                "-o",
                str(out_o),
            ]
            run_cmd(c_cmd)
            compiled_objs.append(out_o)

    # Compile GeneratedPluginRegistrant.m
    reg_o = obj_dir / "GeneratedPluginRegistrant.o"
    run_cmd(
        [
            clang,
            *base_flags,
            "-fobjc-arc",
            "-fmodules",
            f"-F{flutter_slice.slice_dir}",
            *[f"-I{d}" for d in extra_inc_dirs],
            "-c",
            str(reg_m),
            "-o",
            str(reg_o),
        ]
    )
    compiled_objs.append(reg_o)

    # 5. Cross-compile upstream ios/Runner/ sources
    runner_dir = proj / "ios" / "Runner"
    if not runner_dir.is_dir():
        raise FlutterIosBuildError(f"Upstream Flutter ios/Runner directory not found: {runner_dir}")

    runner_c_sources = sorted(
        p for p in runner_dir.glob("*") if p.is_file() and p.suffix.lower() in (".m", ".mm", ".c", ".cpp")
    )
    runner_swift_sources = sorted(
        p for p in runner_dir.glob("*.swift") if p.is_file()
    )
    for idx, src in enumerate(runner_c_sources):
        compiler = clangxx if src.suffix.lower() in (".mm", ".cpp") else clang
        out_o = obj_dir / f"runner_{idx}_{src.stem}.o"
        run_cmd(
            [
                compiler,
                *base_flags,
                "-fobjc-arc",
                "-fmodules",
                f"-F{flutter_slice.slice_dir}",
                *[f"-I{d}" for d in extra_inc_dirs],
                f"-I{runner_dir}",
                "-c",
                str(src),
                "-o",
                str(out_o),
            ]
        )
        compiled_objs.append(out_o)

    if runner_swift_sources:
        swiftc = which_linux_tool("ios-arm64-swiftc") or shutil.which("ios-arm64-swiftc")
        if not swiftc:
            raise FlutterIosBuildError(
                "Runner uses Swift sources (AppDelegate.swift) but 'ios-arm64-swiftc' is not on PATH. "
                "Run actions/setup with enable-ios='true' and install-swift='true'."
            )
        swift_o = obj_dir / "runner_swift.o"
        bridging = runner_dir / "Runner-Bridging-Header.h"
        sw_cmd = [
            swiftc,
            "-parse-as-library",
            "-whole-module-optimization",
            "-module-name",
            meta["app_name"],
            f"-F{flutter_slice.slice_dir}",
            f"-I{gen_dir}",
            "-c",
            *[str(s) for s in runner_swift_sources],
            "-o",
            str(swift_o),
        ]
        if bridging.is_file():
            sw_cmd.extend(["-import-objc-header", str(bridging)])
        run_cmd(sw_cmd)
        compiled_objs.append(swift_o)

    # 6. Link Runner ARM64 Mach-O executable
    runner_bin = wd / meta["app_name"]
    link_cmd = [
        clang,
        *base_flags,
        "-fobjc-arc",
        "-Wl,-rpath,@executable_path/Frameworks",
        *[f"-F{d}" for d in dict.fromkeys(extra_fw_dirs)],
        *[str(o) for o in compiled_objs],
        *[arg for lib in force_load_libs for arg in ("-Wl,-force_load", str(lib))],
        "-framework",
        "Flutter",
        "-framework",
        "App",
        *[arg for fw in plugin_frameworks for arg in ("-framework", fw)],
        *[arg for wfw in plugin_weak_frameworks for arg in ("-weak_framework", wfw)],
        *[f"-l{lib}" for lib in plugin_libraries],
        "-o",
        str(runner_bin),
    ]
    run_cmd(link_cmd)
    ensure_executable([runner_bin])
    align_macho64_linkedit_stroff_file(runner_bin)

    # 7. Prepare expanded Info.plist and compiled resources
    res_stage = wd / "resources"
    res_stage.mkdir(parents=True, exist_ok=True)
    runner_plist_src = runner_dir / "Info.plist"
    expanded_plist_path = ""
    if runner_plist_src.is_file():
        plist_data = plistlib.loads(runner_plist_src.read_bytes())
        vars_map = {
            "PRODUCT_BUNDLE_IDENTIFIER": meta["bundle_id"],
            "PRODUCT_NAME": meta["app_name"],
            "EXECUTABLE_NAME": meta["app_name"],
            "FLUTTER_BUILD_NAME": meta["short_version"],
            "FLUTTER_BUILD_NUMBER": meta["version"],
            "DEVELOPMENT_LANGUAGE": "en",
        }
        expanded = _expand_ios_plist_vars(plist_data, vars_map)
        expanded["CFBundleExecutable"] = meta["app_name"]
        expanded["CFBundleIdentifier"] = meta["bundle_id"]
        expanded["CFBundleShortVersionString"] = meta["short_version"]
        expanded["CFBundleVersion"] = meta["version"]
        expanded["MinimumOSVersion"] = min_ios_version
        expanded.setdefault("UILaunchScreen", {})
        dst_plist = wd / "Info.plist"
        dst_plist.write_bytes(plistlib.dumps(expanded, fmt=plistlib.FMT_XML, sort_keys=True))
        expanded_plist_path = str(dst_plist)

    xcassets = runner_dir / "Assets.xcassets"
    if xcassets.is_dir():
        from src.xcassets_compiler import compile_xcassets

        compile_xcassets(xcassets, res_stage, platform="ios")

    for sb in sorted(runner_dir.rglob("*.storyboard")):
        from src.apple_asset_compilers import compile_ib_asset

        compile_ib_asset(sb, res_stage, module_name=meta["app_name"], platform="ios")

    # 8. Package and sign .ipa via package_ios
    fw_list_str = "\n".join(str(p) for p in embed_fw_paths)
    pkg_res = package_ios(
        app_name=meta["app_name"],
        bundle_id=meta["bundle_id"],
        display_name=meta["display_name"],
        version=meta["version"],
        short_version=meta["short_version"],
        min_ios_version=min_ios_version,
        arm64_binary=str(runner_bin),
        info_plist_path=expanded_plist_path,
        resources_dir=str(res_stage),
        frameworks_dir=fw_list_str,
        strip_symbols=strip_symbols,
        codesign_identity=codesign_identity,
        p12_file=p12_file,
        p12_base64=p12_base64,
        p12_password=p12_password,
        windows_cert_thumbprint=windows_cert_thumbprint,
        mobileprovision_file=mobileprovision_file,
        mobileprovision_base64=mobileprovision_base64,
        entitlements_path=entitlements_path,
        output_dir=output_dir,
        ipa_out=ipa_out,
        check_linkage=check_linkage,
        work_dir=wd,
    )
    app_path = Path(str(pkg_res["app-path"]))
    align_bundle_machos(app_path)

    return {
        "ipa-path": str(pkg_res.get("ipa-path", "")),
        "app-path": str(app_path),
        "engine-version": tools.engine_version,
        "build-mode": mode,
        "flutter-xcframework-path": str(flutter_xcfw),
        "app-framework-path": str(app_fw),
        "plugins-count": str(len(plugins)),
    }


def _parse_multi_defines(raw: str) -> list[str]:
    out: list[str] = []
    for line in raw.replace(",", "\n").splitlines():
        tok = line.strip()
        if tok:
            out.append(tok)
    return out


def run() -> dict[str, Any]:
    """GitHub Action & `src.cli` entrypoint for `build-flutter-ios`."""
    result = build_flutter_ios(
        project_dir=get_input("project-dir", "."),
        flutter_sdk=get_input("flutter-sdk", ""),
        build_mode=get_input("build-mode", "release"),
        target=get_input("target", "lib/main.dart"),
        app_name=get_input("app-name", ""),
        bundle_id=get_input("bundle-id", ""),
        version=get_input("version", ""),
        short_version=get_input("short-version", ""),
        min_ios_version=get_input("min-ios-version", "16.0"),
        ios_gen_snapshot=get_input("ios-gen-snapshot", ""),
        gen_snapshot_url=get_input("gen-snapshot-url", ""),
        gen_snapshot_sha256=get_input("gen-snapshot-sha256", ""),
        gen_snapshot_repo=get_input("gen-snapshot-repo", DEFAULT_GEN_SNAPSHOT_REPO),
        flutter_storage_base_url=get_input("flutter-storage-base-url", ""),
        tool_cache_dir=get_input("tool-cache-dir", ""),
        dart_defines=_parse_multi_defines(get_input("dart-defines", "")),
        tree_shake_icons=get_bool_input("tree-shake-icons", True),
        strip_symbols=get_bool_input("strip-symbols", True),
        codesign_identity=get_input("codesign-identity", "adhoc"),
        p12_file=get_input("p12-file", ""),
        p12_base64=get_input("p12-base64", ""),
        p12_password=get_input("p12-password", ""),
        windows_cert_thumbprint=get_input("windows-cert-thumbprint", ""),
        mobileprovision_file=get_input("mobileprovision-file", ""),
        mobileprovision_base64=get_input("mobileprovision-base64", ""),
        entitlements_path=get_input("entitlements-path", ""),
        output_dir=get_input("output-dir", "dist-flutter-ios"),
        ipa_out=get_input("ipa-out", ""),
        check_linkage=get_bool_input("check-linkage", True),
    )
    for key, val in result.items():
        set_github_output(key, str(val))
    log_info(f"Built Flutter iOS IPA ({result['build-mode']}): {result['ipa-path']}")
    return result


def main(argv: list[str] | None = None) -> int:
    """Standalone CLI entrypoint (`python -m src.flutter_ios_builder`)."""
    parser = argparse.ArgumentParser(
        description="Zero-Mac Flutter iOS AOT/JIT cross-builder and .ipa packager"
    )
    parser.add_argument("--project-dir", default=".")
    parser.add_argument("--flutter-sdk", default="")
    parser.add_argument("--build-mode", default="release", choices=["release", "profile", "debug"])
    parser.add_argument("--target", default="lib/main.dart")
    parser.add_argument("--app-name", default="")
    parser.add_argument("--bundle-id", default="")
    parser.add_argument("--version", default="")
    parser.add_argument("--short-version", default="")
    parser.add_argument("--min-ios-version", default="16.0")
    parser.add_argument("--ios-gen-snapshot", default="")
    parser.add_argument("--gen-snapshot-url", default="")
    parser.add_argument("--gen-snapshot-sha256", default="")
    parser.add_argument("--gen-snapshot-repo", default=DEFAULT_GEN_SNAPSHOT_REPO)
    parser.add_argument("--flutter-storage-base-url", default="")
    parser.add_argument("--tool-cache-dir", default="")
    parser.add_argument("--dart-define", action="append", default=[])
    parser.add_argument("--no-tree-shake-icons", action="store_true")
    parser.add_argument("--no-strip", action="store_true")
    parser.add_argument("--codesign-identity", default="adhoc")
    parser.add_argument("--p12-file", default="")
    parser.add_argument("--mobileprovision-file", default="")
    parser.add_argument("--entitlements-path", default="")
    parser.add_argument("--output-dir", default="dist-flutter-ios")
    parser.add_argument("--ipa-out", default="")
    parser.add_argument("--no-check-linkage", action="store_true")
    args = parser.parse_args(argv)

    try:
        res = build_flutter_ios(
            project_dir=args.project_dir,
            flutter_sdk=args.flutter_sdk,
            build_mode=args.build_mode,
            target=args.target,
            app_name=args.app_name,
            bundle_id=args.bundle_id,
            version=args.version,
            short_version=args.short_version,
            min_ios_version=args.min_ios_version,
            ios_gen_snapshot=args.ios_gen_snapshot,
            gen_snapshot_url=args.gen_snapshot_url,
            gen_snapshot_sha256=args.gen_snapshot_sha256,
            gen_snapshot_repo=args.gen_snapshot_repo,
            flutter_storage_base_url=args.flutter_storage_base_url,
            tool_cache_dir=args.tool_cache_dir,
            dart_defines=args.dart_define,
            tree_shake_icons=not args.no_tree_shake_icons,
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
