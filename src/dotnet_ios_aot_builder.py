# SPDX-License-Identifier: Apache-2.0
"""Zero-Mac .NET 9/10/11 NativeAOT `ilc` iOS-arm64 builder & `.podspec` `:http` XCFramework fetcher.

Provides two zero-Mac iOS cross-compilation engines:
  1. `.NET 9/10/11` NativeAOT (`ilc`) for `ios-arm64`:
     - Compiles managed IL assemblies on Linux/Windows while bypassing `xcrun` and
       Paired Mac MSBuild validation checks.
     - Invokes the NativeAOT ILCompiler (`ilc`) targeting `--targetos:ios --targetarch:arm64`
       with pure-LF `@ilc.rsp` response files.
     - Links emitted native `.o` objects + NativeAOT `ios-arm64` runtime static archives
       using `ld64.lld` + `iPhoneOS.sdk` (+ 8-byte `LC_SYMTAB.stroff` alignment).
  2. Zero-CocoaPods `.podspec` `:http` prebuilt framework fetcher (`fetch_podspec_http_framework`):
     - Parses Ruby `.podspec` and `.podspec.json` (`:http`, `:sha256`, `#{s.version}`,
       `vendored_frameworks`, `frameworks`, `libraries`), supporting VideoLAN
       `MobileVLCKit.xcframework` and arbitrary prebuilt XCFrameworks without `pod install`.
     - Enforces strict HTTPS URL validation, SHA-256 digest verification, and zero-symlink
       extraction (`ReparsePoint == 0`) on Windows NTFS.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tarfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

from src.common import (
    download_file,
    ensure_executable,
    find_llvm_tool,
    get_work_dir,
    log_error,
    log_info,
    log_warn,
    run_cmd,
    tar_extractall_compat,
    validate_https_url,
    which_linux_tool,
)
from src.host_adapter import detect_host_environment, is_flat_sdk_requested
from src.macho_align import align_macho64_linkedit_stroff_file
from src.package_ios import package_ios
from src.xcframework_resolver import ResolvedXCFrameworkSlice, resolve_xcframework_slice

SUPPORTED_DOTNET_MAJORS: tuple[int, ...] = (9, 10, 11)

DEFAULT_DOTNET_IOS_FRAMEWORKS: tuple[str, ...] = (
    "Foundation",
    "UIKit",
    "CoreFoundation",
    "Security",
    "CFNetwork",
    "GSS",
    "SystemConfiguration",
    "CoreGraphics",
    "QuartzCore",
)


class DotNetIosAotError(RuntimeError):
    """Raised when .NET NativeAOT iOS compilation or `.podspec` `:http` staging fails."""


@dataclass(frozen=True)
class PodspecHttpSource:
    """Parsed `.podspec` / `.podspec.json` `:http` prebuilt framework descriptor."""

    name: str
    version: str
    http_url: str
    sha256: str = ""
    archive_type: str = ""
    vendored_frameworks: tuple[str, ...] = ()
    frameworks: tuple[str, ...] = ()
    weak_frameworks: tuple[str, ...] = ()
    libraries: tuple[str, ...] = ()
    ios_deployment_target: str = ""


@dataclass(frozen=True)
class FetchedPodspecFramework:
    """Result of fetching and staging a `.podspec` `:http` prebuilt XCFramework."""

    spec: PodspecHttpSource
    cache_dir: Path
    archive_sha256: str
    xcframework_paths: tuple[Path, ...]
    resolved_slices: tuple[ResolvedXCFrameworkSlice, ...]


# ---------------------------------------------------------------------------
# .NET 9/10/11 NativeAOT `ilc` + `ld64.lld` iOS-arm64 Cross-Compilation
# ---------------------------------------------------------------------------


def detect_dotnet_version(dotnet_bin: str = "dotnet") -> tuple[int, int, str]:
    """Query `dotnet --version` and validate `.NET 9/10/11+` SDK availability."""
    exe = shutil.which(dotnet_bin) or which_linux_tool(dotnet_bin) or dotnet_bin
    proc = run_cmd([exe, "--version"], capture_output=True)
    raw = (proc.stdout or proc.stderr or "").strip()
    m = re.match(r"^(\d+)\.(\d+)", raw)
    if not m:
        raise DotNetIosAotError(f"Unable to parse `dotnet --version` output: {raw!r}")
    major, minor = int(m.group(1)), int(m.group(2))
    if major < min(SUPPORTED_DOTNET_MAJORS):
        raise DotNetIosAotError(
            f".NET {major}.{minor} is unsupported for zero-Mac NativeAOT iOS; require .NET 9, 10, or 11."
        )
    return major, minor, raw


def build_msbuild_bypass_args(
    *,
    tfm: str = "net9.0-ios",
    rid: str = "ios-arm64",
    configuration: str = "Release",
    extra_properties: Mapping[str, str] | None = None,
) -> list[str]:
    """Build MSBuild `-p:` flags that compile managed IL while bypassing `xcrun` & Paired Mac checks."""
    props: dict[str, str] = {
        "Configuration": configuration,
        "TargetFramework": tfm,
        "RuntimeIdentifier": rid,
        "PublishAot": "true",
        "SelfContained": "true",
        "UseAppHost": "false",
        # Bypass Xamarin/Maui/iOS SDK Paired Mac & Xcode xcrun host checks on Linux/Windows
        "_CanOutputAppBundle": "false",
        "EnableCodeSigning": "false",
        "BuildSessionId": "",
        "ServerAddress": "",
        "SkipXcodeValidation": "true",
        "IsMacEnabled": "false",
        "MtouchNoSymbolStrip": "true",
        "RunAOTCompilation": "false",
        "IlcGenerateCompleteTypeMetadata": "true",
    }
    if extra_properties:
        props.update(extra_properties)
    return [f"-p:{k}={v}" for k, v in props.items()]


def _host_dotnet_rid() -> str:
    host = detect_host_environment()
    if host.is_windows:
        return "win-arm64" if host.arch == "aarch64" else "win-x64"
    return "linux-arm64" if host.arch == "aarch64" else "linux-x64"


def resolve_ilc_and_runtime_pack(
    *,
    nuget_packages_dir: str | Path | None = None,
    dotnet_root: str | Path | None = None,
    rid: str = "ios-arm64",
    host_rid: str = "",
) -> dict[str, Path]:
    """Locate NativeAOT `ilc` binary and `ios-arm64` runtime pack native static archives."""
    h_rid = (host_rid or _host_dotnet_rid()).strip().lower()
    exe_suf = ".exe" if h_rid.startswith("win-") else ""

    search_roots: list[Path] = []
    if nuget_packages_dir is not None and str(nuget_packages_dir).strip():
        search_roots.append(Path(nuget_packages_dir).resolve())
    env_nuget = os.environ.get("NUGET_PACKAGES", "").strip()
    if env_nuget:
        search_roots.append(Path(env_nuget).resolve())
    search_roots.append(Path.home() / ".nuget" / "packages")

    if dotnet_root is not None and str(dotnet_root).strip():
        search_roots.append(Path(dotnet_root).resolve() / "packs")
    env_dn = os.environ.get("DOTNET_ROOT", "").strip()
    if env_dn:
        search_roots.append(Path(env_dn).resolve() / "packs")

    ilc_path: Path | None = None
    runtime_native_dir: Path | None = None

    ilc_pkg_names = (
        f"runtime.{h_rid}.microsoft.dotnet.ilcompiler",
        f"runtime.{h_rid}.Microsoft.DotNet.ILCompiler",
    )
    rt_pkg_names = (
        f"runtime.{rid}.microsoft.dotnet.ilcompiler",
        f"runtime.{rid}.Microsoft.DotNet.ILCompiler",
        f"microsoft.netcore.app.runtime.nativeaot.{rid}",
        f"Microsoft.NETCore.App.Runtime.NativeAOT.{rid}",
    )

    for root in search_roots:
        if not root.is_dir():
            continue
        if ilc_path is None:
            for pname in ilc_pkg_names:
                pdir = root / pname
                if pdir.is_dir():
                    hits = sorted(pdir.glob(f"*/tools/ilc{exe_suf}"), reverse=True)
                    if hits:
                        ilc_path = hits[0].resolve()
                        break
        if runtime_native_dir is None:
            for pname in rt_pkg_names:
                pdir = root / pname
                if pdir.is_dir():
                    hits = sorted(
                        pdir.glob(f"*/runtimes/{rid}/native"), reverse=True
                    )
                    if not hits:
                        hits = sorted(pdir.glob("*/sdk"), reverse=True)
                    if hits:
                        runtime_native_dir = hits[0].resolve()
                        break

    if ilc_path is None:
        raise DotNetIosAotError(
            f"NativeAOT ILCompiler (`ilc`) for host {h_rid} not found under NuGet/DOTNET packs. "
            "Run `dotnet restore -r ios-arm64` with `<PublishAot>true</PublishAot>`."
        )
    if runtime_native_dir is None:
        raise DotNetIosAotError(
            f"NativeAOT runtime native archive directory for {rid} not found under NuGet/DOTNET packs."
        )
    return {
        "ilc_path": ilc_path,
        "runtime_native_dir": runtime_native_dir,
    }


def build_ilc_command(
    *,
    ilc_bin: str | Path,
    input_assembly: str | Path,
    output_obj: str | Path,
    reference_assemblies: Sequence[str | Path],
    runtime_native_dir: str | Path | None = None,
    root_assemblies: Sequence[str] = (),
    target_os: str = "ios",
    target_arch: str = "arm64",
    optimize: bool = True,
    native_lib: bool = False,
    response_file: str | Path | None = None,
    extra_args: Sequence[str] = (),
) -> list[str]:
    """Construct the `.NET 9/10/11` NativeAOT `ilc` command (with optional pure-LF `@ilc.rsp`)."""
    ilc_args: list[str] = [
        str(Path(input_assembly)),
        "-o",
        str(Path(output_obj)),
        f"--targetos:{target_os}",
        f"--targetarch:{target_arch}",
        "--stacktracedata",
        "--completeinternals",
        "--feature:System.Globalization.Invariant=false",
        "--feature:System.Diagnostics.Debugger.IsSupported=false",
    ]
    if optimize:
        ilc_args.append("-O")
    if native_lib:
        ilc_args.append("--nativelib")
    if runtime_native_dir is not None:
        sdk_dir = Path(runtime_native_dir).parent.parent / "sdk"
        if sdk_dir.is_dir():
            for core_dll in sorted(sdk_dir.glob("*.dll")):
                ilc_args.append(f"-r:{core_dll}")
    for ref in reference_assemblies:
        ilc_args.append(f"-r:{Path(ref)}")
    for root_asm in root_assemblies:
        if root_asm.strip():
            ilc_args.append(f"--initassembly:{root_asm.strip()}")
    ilc_args.extend(extra_args)

    if response_file is not None:
        rsp_path = Path(response_file)
        rsp_path.parent.mkdir(parents=True, exist_ok=True)
        # Pure LF response file with quote escaping for spaces
        lines = [
            f'"{a}"' if (" " in a or "\t" in a) and not a.startswith('"') else a
            for a in ilc_args
        ]
        rsp_path.write_bytes(("\n".join(lines) + "\n").encode("utf-8"))
        return [str(Path(ilc_bin)), f"@{rsp_path}"]

    return [str(Path(ilc_bin)), *ilc_args]


def _collect_dotnet_runtime_archives(runtime_native_dir: Path) -> list[Path]:
    """Collect NativeAOT `ios-arm64` bootstrapper objects and core static libraries in link order."""
    preferred_names = (
        "libbootstrapper.o",
        "libbootstrapperdll.o",
        "libRuntime.WorkstationGC.a",
        "libRuntime.ServerGC.a",
        "libeventpipe-disabled.a",
        "libstandalonegc-disabled.a",
        "libstdc++compat.a",
        "libSystem.Native.a",
        "libSystem.Globalization.Native.a",
        "libSystem.IO.Compression.Native.a",
        "libSystem.Security.Cryptography.Native.Apple.a",
    )
    selected: list[Path] = []
    seen: set[Path] = set()
    for name in preferred_names:
        cand = runtime_native_dir / name
        if cand.is_file():
            # Avoid linking both WorkstationGC and ServerGC simultaneously
            if name == "libRuntime.ServerGC.a" and any(p.name == "libRuntime.WorkstationGC.a" for p in selected):
                continue
            if name == "libbootstrapperdll.o" and any(p.name == "libbootstrapper.o" for p in selected):
                continue
            selected.append(cand.resolve())
            seen.add(cand.resolve())
    for extra in sorted(runtime_native_dir.glob("lib*.a")):
        rp = extra.resolve()
        if rp not in seen and "ServerGC" not in extra.name and "eventpipe-enabled" not in extra.name:
            selected.append(rp)
            seen.add(rp)
    return selected


def _read_sdk_version(ios_sdk_path: Path, fallback: str = "18.0") -> str:
    sdk_settings = ios_sdk_path / "SDKSettings.json"
    if sdk_settings.is_file():
        try:
            data = json.loads(sdk_settings.read_text(encoding="utf-8"))
            ver = str(data.get("Version") or "").strip()
            if ver:
                return ver
        except (OSError, json.JSONDecodeError):
            pass
    return fallback


def build_ld64_lld_link_command(
    *,
    linker_bin: str | Path,
    object_files: Sequence[str | Path],
    runtime_native_dir: str | Path,
    ios_sdk_path: str | Path,
    output_binary: str | Path,
    ios_deployment_target: str = "16.0",
    frameworks: Sequence[str] = DEFAULT_DOTNET_IOS_FRAMEWORKS,
    weak_frameworks: Sequence[str] = (),
    framework_search_dirs: Sequence[str | Path] = (),
    extra_libs: Sequence[str | Path] = (),
    clang_rt_ios: str | Path | None = None,
    dylib_install_name: str = "",
) -> list[str]:
    """Construct the direct `ld64.lld` link command for `.NET` NativeAOT `ios-arm64` Mach-O."""
    sdk = Path(ios_sdk_path)
    sdk_ver = _read_sdk_version(sdk, fallback=ios_deployment_target)
    rt_dir = Path(runtime_native_dir)
    rt_archives = _collect_dotnet_runtime_archives(rt_dir)

    cmd: list[str] = [
        str(linker_bin),
        "-arch",
        "arm64",
        "-platform_version",
        "ios",
        ios_deployment_target,
        sdk_ver,
        "-syslibroot",
        str(sdk),
        "-dead_strip",
        "-ObjC",
        "-rpath",
        "@executable_path/Frameworks",
    ]
    if dylib_install_name.strip():
        cmd.extend(["-dylib", "-install_name", dylib_install_name.strip()])
    else:
        cmd.append("-pie")

    for fw_dir in framework_search_dirs:
        cmd.append(f"-F{Path(fw_dir)}")
    cmd.append(f"-F{sdk / 'System' / 'Library' / 'Frameworks'}")
    cmd.append(f"-L{sdk / 'usr' / 'lib'}")

    for obj in object_files:
        cmd.append(str(Path(obj)))
    for rt_lib in rt_archives:
        cmd.append(str(rt_lib))
    for extra in extra_libs:
        cmd.append(str(Path(extra)))

    for fw in dict.fromkeys(frameworks):
        if fw.strip():
            cmd.extend(["-framework", fw.strip()])
    for wfw in dict.fromkeys(weak_frameworks):
        if wfw.strip():
            cmd.extend(["-weak_framework", wfw.strip()])

    cmd.extend(["-lc++", "-lz", "-liconv", "-lobjc", "-lSystem"])
    if clang_rt_ios is not None and Path(clang_rt_ios).is_file():
        cmd.append(str(Path(clang_rt_ios)))

    cmd.extend(["-o", str(Path(output_binary))])
    return cmd


def build_dotnet_ios_aot(
    *,
    project_path: str | Path,
    output_binary: str | Path,
    ios_sdk_path: str | Path,
    tfm: str = "net9.0-ios",
    rid: str = "ios-arm64",
    configuration: str = "Release",
    ios_deployment_target: str = "16.0",
    dotnet_bin: str = "dotnet",
    ilc_path: str | Path | None = None,
    runtime_native_dir: str | Path | None = None,
    linker_bin: str = "",
    clang_rt_ios: str | Path | None = None,
    podspec_files: Sequence[str | Path] = (),
    extra_frameworks: Sequence[str] = (),
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """End-to-end zero-Mac `.NET 9/10/11` NativeAOT `ios-arm64` build via `ilc` + `ld64.lld`."""
    proj = Path(os.path.abspath(str(project_path)))
    if not proj.exists():
        raise FileNotFoundError(f".NET project not found: {proj}")
    sdk = Path(os.path.abspath(str(ios_sdk_path)))
    if not sdk.is_dir():
        raise FileNotFoundError(f"iPhoneOS.sdk directory not found: {sdk}")

    major, minor, raw_ver = detect_dotnet_version(dotnet_bin)
    wd = work_dir or get_work_dir(prefix="dotnet-ios-aot-", register_scrub=True)

    # 1. Compile managed IL bypassing xcrun / Paired Mac MSBuild checks
    il_out_dir = wd / "il-out"
    il_out_dir.mkdir(parents=True, exist_ok=True)
    dn_exe = shutil.which(dotnet_bin) or which_linux_tool(dotnet_bin) or dotnet_bin
    msb_args = build_msbuild_bypass_args(
        tfm=tfm,
        rid=rid,
        configuration=configuration,
        extra_properties={"OutputPath": str(il_out_dir) + os.sep},
    )
    run_cmd([dn_exe, "build", str(proj), *msb_args])

    asm_name = proj.stem if proj.is_file() else proj.name
    main_dll = il_out_dir / f"{asm_name}.dll"
    if not main_dll.is_file():
        dlls = sorted(il_out_dir.glob("*.dll"))
        if not dlls:
            raise DotNetIosAotError(f"MSBuild IL build emitted no .dll assemblies in {il_out_dir}")
        main_dll = dlls[0]
    ref_dlls = sorted(p for p in il_out_dir.glob("*.dll") if p != main_dll)

    # 2. Resolve NativeAOT ilc and runtime native pack
    if ilc_path is not None and runtime_native_dir is not None:
        eff_ilc = Path(ilc_path).resolve()
        eff_rt = Path(runtime_native_dir).resolve()
    else:
        resolved = resolve_ilc_and_runtime_pack(rid=rid)
        eff_ilc = Path(ilc_path).resolve() if ilc_path else resolved["ilc_path"]
        eff_rt = Path(runtime_native_dir).resolve() if runtime_native_dir else resolved["runtime_native_dir"]

    # 3. Invoke NativeAOT ilc -> native ARM64 Mach-O object file
    aot_obj = wd / f"{main_dll.stem}.o"
    rsp_file = wd / "ilc.rsp"
    ilc_cmd = build_ilc_command(
        ilc_bin=eff_ilc,
        input_assembly=main_dll,
        output_obj=aot_obj,
        reference_assemblies=ref_dlls,
        runtime_native_dir=eff_rt,
        target_os="ios",
        target_arch="arm64",
        optimize=(configuration.lower() == "release"),
        response_file=rsp_file,
    )
    log_info(f"Running .NET {major}.{minor} NativeAOT ilc for ios-arm64 -> {aot_obj.name}")
    run_cmd(ilc_cmd)

    # 4. Stage any vendored .podspec :http frameworks (e.g. MobileVLCKit.xcframework)
    fw_dirs: list[Path] = []
    fws: list[str] = list(DEFAULT_DOTNET_IOS_FRAMEWORKS) + list(extra_frameworks)
    weak_fws: list[str] = []
    extra_libs: list[Path] = []
    fetched_pods: list[str] = []
    for pod in podspec_files:
        fetched = fetch_podspec_http_framework(pod, cache_dir=wd / "podspec-cache")
        fetched_pods.append(fetched.spec.name)
        fws.extend(fetched.spec.frameworks)
        weak_fws.extend(fetched.spec.weak_frameworks)
        for sl in fetched.resolved_slices:
            if sl.library_path.suffix.lower() == ".framework":
                fw_dirs.append(sl.slice_dir)
                fws.append(sl.library_path.stem)
            else:
                extra_libs.append(sl.library_path)

    # 5. Link with ld64.lld + iPhoneOS.sdk
    eff_linker = (
        linker_bin.strip()
        or find_llvm_tool("ld64.lld")
        or shutil.which("ld64.lld")
        or ""
    )
    if not eff_linker:
        raise DotNetIosAotError("LLVM `ld64.lld` linker not found on PATH.")

    out_bin = Path(os.path.abspath(str(output_binary)))
    out_bin.parent.mkdir(parents=True, exist_ok=True)
    link_cmd = build_ld64_lld_link_command(
        linker_bin=eff_linker,
        object_files=[aot_obj],
        runtime_native_dir=eff_rt,
        ios_sdk_path=sdk,
        output_binary=out_bin,
        ios_deployment_target=ios_deployment_target,
        frameworks=fws,
        weak_frameworks=weak_fws,
        framework_search_dirs=fw_dirs,
        extra_libs=extra_libs,
        clang_rt_ios=clang_rt_ios,
    )
    log_info(f"Linking .NET NativeAOT ios-arm64 Mach-O with ld64.lld -> {out_bin.name}")
    run_cmd(link_cmd)
    ensure_executable([out_bin])
    align_macho64_linkedit_stroff_file(out_bin)

    return {
        "binary_path": str(out_bin),
        "object_path": str(aot_obj),
        "dotnet_version": raw_ver,
        "ilc_path": str(eff_ilc),
        "fetched_pods": fetched_pods,
    }


# ---------------------------------------------------------------------------
# `.podspec` `:http` Prebuilt Framework Fetcher (e.g. VideoLAN MobileVLCKit)
# ---------------------------------------------------------------------------


def _extract_ruby_attr(text: str, attr: str) -> str:
    m = re.search(
        rf"(?m)^\s*[a-z_][a-z0-9_]*\.{re.escape(attr)}\s*=\s*['\"]([^'\"]+)['\"]",
        text,
    )
    return m.group(1).strip() if m else ""


def _extract_ruby_list_attr(text: str, attr: str) -> list[str]:
    out: list[str] = []
    arr_pat = re.compile(
        rf"\b[a-z_][a-z0-9_]*\.{re.escape(attr)}\s*=\s*\[([^\]]*)\]",
        re.DOTALL,
    )
    for m in arr_pat.finditer(text):
        for s_m in re.finditer(r"['\"]([^'\"]+)['\"]", m.group(1)):
            tok = s_m.group(1).strip()
            if tok not in out:
                out.append(tok)
    line_pat = re.compile(
        rf"(?m)^\s*[a-z_][a-z0-9_]*\.{re.escape(attr)}\s*=\s*([^#\n\[][^\n#]*)$"
    )
    for m in line_pat.finditer(text):
        for s_m in re.finditer(r"['\"]([^'\"]+)['\"]", m.group(1)):
            tok = s_m.group(1).strip()
            if tok not in out:
                out.append(tok)
    return out


def parse_podspec_http_source(podspec_path_or_text: str | Path) -> PodspecHttpSource:
    """Parse a Ruby `.podspec` or JSON `.podspec.json` extracting `:http`, `:sha256`, and frameworks."""
    raw_text: str
    is_json = False
    if isinstance(podspec_path_or_text, Path) or (
        isinstance(podspec_path_or_text, str)
        and "\n" not in podspec_path_or_text
        and Path(podspec_path_or_text).is_file()
    ):
        p = Path(podspec_path_or_text)
        raw_text = p.read_text(encoding="utf-8", errors="replace")
        is_json = p.suffix.lower() == ".json" or raw_text.lstrip().startswith("{")
    else:
        raw_text = str(podspec_path_or_text)
        is_json = raw_text.lstrip().startswith("{")

    if is_json:
        data = json.loads(raw_text)
        source = data.get("source") or {}
        http_url = str(source.get("http") or "").strip()
        if not http_url:
            raise DotNetIosAotError("Podspec JSON does not declare source.http")
        sha256 = str(source.get("sha256") or "").strip().lower()
        arch_type = str(source.get("type") or "").strip().lower()

        def _as_tuple(val: Any) -> tuple[str, ...]:
            if isinstance(val, str):
                return (val.strip(),) if val.strip() else ()
            if isinstance(val, list):
                return tuple(str(x).strip() for x in val if str(x).strip())
            return ()

        ios_plat = (data.get("platforms") or {}).get("ios") or ""
        return PodspecHttpSource(
            name=str(data.get("name") or "").strip(),
            version=str(data.get("version") or "").strip(),
            http_url=http_url,
            sha256=sha256,
            archive_type=arch_type,
            vendored_frameworks=_as_tuple(data.get("vendored_frameworks") or data.get("ios", {}).get("vendored_frameworks")),
            frameworks=_as_tuple(data.get("frameworks") or data.get("ios", {}).get("frameworks")),
            weak_frameworks=_as_tuple(data.get("weak_frameworks") or data.get("ios", {}).get("weak_frameworks")),
            libraries=_as_tuple(data.get("libraries") or data.get("ios", {}).get("libraries")),
            ios_deployment_target=str(ios_plat).strip(),
        )

    name = _extract_ruby_attr(raw_text, "name")
    version = _extract_ruby_attr(raw_text, "version")

    # Parse balanced `s.source = { ... }` handling nested Ruby string interpolation `#{s.version}`
    src_start = re.search(r"\b[a-z_][a-z0-9_]*\.source\s*=\s*\{", raw_text)
    if not src_start:
        raise DotNetIosAotError("Podspec does not declare `s.source = { :http => ... }`")
    depth = 1
    pos = src_start.end()
    while pos < len(raw_text) and depth > 0:
        ch = raw_text[pos]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
        pos += 1
    if depth != 0:
        raise DotNetIosAotError("Unterminated `s.source = { ... }` hash in podspec")
    src_block = raw_text[src_start.end() : pos - 1]

    http_m = re.search(r"(?::http\s*=>|http\s*:)\s*['\"]([^'\"]+)['\"]", src_block)
    if not http_m:
        raise DotNetIosAotError("Podspec `s.source` does not contain an `:http` URL")
    http_url = http_m.group(1).strip()
    if version:
        http_url = re.sub(r"#\{[a-z_][a-z0-9_]*\.version(?:\.to_s)?\}", version, http_url)

    sha_m = re.search(r"(?::sha256\s*=>|sha256\s*:)\s*['\"]([0-9a-fA-F]{64})['\"]", src_block)
    sha256 = sha_m.group(1).lower() if sha_m else ""

    type_m = re.search(r"(?::type\s*=>|type\s*:)\s*[:'\"]?([a-zA-Z0-9]+)['\"]?", src_block)
    archive_type = type_m.group(1).lower() if type_m else ""

    vendored = tuple(
        dict.fromkeys(
            _extract_ruby_list_attr(raw_text, "vendored_frameworks")
            + _extract_ruby_list_attr(raw_text, "ios.vendored_frameworks")
        )
    )
    fws = tuple(
        dict.fromkeys(
            _extract_ruby_list_attr(raw_text, "frameworks")
            + _extract_ruby_list_attr(raw_text, "ios.frameworks")
        )
    )
    weak_fws = tuple(
        dict.fromkeys(
            _extract_ruby_list_attr(raw_text, "weak_frameworks")
            + _extract_ruby_list_attr(raw_text, "ios.weak_frameworks")
        )
    )
    libs = tuple(
        dict.fromkeys(
            _extract_ruby_list_attr(raw_text, "libraries")
            + _extract_ruby_list_attr(raw_text, "ios.libraries")
        )
    )

    deploy = _extract_ruby_attr(raw_text, "ios.deployment_target")
    if not deploy:
        plat_m = re.search(r"\bplatform\s+:ios\s*,\s*['\"]([^'\"]+)['\"]", raw_text)
        if plat_m:
            deploy = plat_m.group(1).strip()

    return PodspecHttpSource(
        name=name,
        version=version,
        http_url=http_url,
        sha256=sha256,
        archive_type=archive_type,
        vendored_frameworks=vendored,
        frameworks=fws,
        weak_frameworks=weak_fws,
        libraries=libs,
        ios_deployment_target=deploy,
    )


def _extract_archive_ntfs_safe(
    archive_path: Path,
    dest_dir: Path,
    *,
    archive_type: str = "",
    flatten_symlinks: bool | None = None,
) -> None:
    """Extract `.zip`, `.tar.xz`, `.tar.gz`, `.tgz`, `.tar.bz2` with zero symlinks on Windows NTFS."""
    dest = dest_dir.resolve()
    dest.mkdir(parents=True, exist_ok=True)
    should_flatten = (
        (os.name == "nt" or is_flat_sdk_requested())
        if flatten_symlinks is None
        else flatten_symlinks
    )
    lower = archive_path.name.lower()
    is_zip = archive_type == "zip" or lower.endswith(".zip")

    if is_zip:
        deferred_links: list[tuple[Path, str]] = []
        with zipfile.ZipFile(archive_path, "r") as zf:
            for info in zf.infolist():
                rel = info.filename.replace("\\", "/")
                if not rel or rel.startswith("/") or ".." in Path(rel).parts:
                    raise DotNetIosAotError(f"Unsafe zip member path: {info.filename!r}")
                target = (dest / rel).resolve()
                if dest not in target.parents and target != dest:
                    raise DotNetIosAotError(f"Zip-slip path escaped destination: {info.filename!r}")
                unix_mode = (info.external_attr >> 16) & 0xFFFF
                if info.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                if stat.S_IFMT(unix_mode) == stat.S_IFLNK:
                    link_target = zf.read(info).decode("utf-8", errors="replace").strip()
                    deferred_links.append((target, link_target))
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, "r") as src_fh, open(target, "wb") as dst_fh:
                    shutil.copyfileobj(src_fh, dst_fh, length=1024 * 1024)
                if os.name != "nt" and (unix_mode & 0o111):
                    try:
                        target.chmod(0o755)
                    except OSError:
                        pass
    else:
        deferred_links = []
        with tarfile.open(archive_path, "r:*") as tf:
            safe_members: list[tarfile.TarInfo] = []
            for member in tf.getmembers():
                rel = member.name.replace("\\", "/").lstrip("./")
                if not rel or rel.startswith("/") or ".." in Path(rel).parts:
                    raise DotNetIosAotError(f"Unsafe tar member path: {member.name!r}")
                target = (dest / rel).resolve()
                if dest not in target.parents and target != dest:
                    raise DotNetIosAotError(f"Tar-slip path escaped destination: {member.name!r}")
                if member.issym() or member.islnk():
                    deferred_links.append((target, member.linkname))
                    continue
                safe_members.append(member)
            tar_extractall_compat(tf, dest, members=safe_members)

    # Materialize symlinks safely — flatten to real file/dir copies on Windows NTFS (ReparsePoint == 0)
    for link_path, link_target in deferred_links:
        src = (link_path.parent / link_target).resolve()
        if dest not in src.parents and src != dest:
            log_warn(f"Skipping out-of-tree symlink {link_path.name} -> {link_target}")
            continue
        if not src.exists():
            continue
        link_path.parent.mkdir(parents=True, exist_ok=True)
        if should_flatten:
            if src.is_dir():
                if link_path.exists():
                    shutil.rmtree(link_path)
                shutil.copytree(src, link_path, symlinks=False)
            elif src.is_file():
                shutil.copy2(src, link_path)
        else:
            if link_path.exists() or link_path.is_symlink():
                link_path.unlink()
            os.symlink(link_target, link_path)


def fetch_podspec_http_framework(
    podspec: str | Path,
    *,
    dest_dir: str | Path | None = None,
    cache_dir: str | Path | None = None,
    expected_sha256: str = "",
    platform: str = "ios",
    arch: str = "arm64",
    simulator: bool = False,
    flatten_symlinks: bool | None = None,
) -> FetchedPodspecFramework:
    """Fetch, SHA-256 verify, and zero-symlink extract a `.podspec` `:http` XCFramework without `pod install`."""
    spec = parse_podspec_http_source(podspec)
    url = validate_https_url(spec.http_url, f"podspec({spec.name or 'unknown'}) :http")

    eff_sha = expected_sha256.strip().lower() or spec.sha256
    if expected_sha256.strip() and spec.sha256 and expected_sha256.strip().lower() != spec.sha256:
        raise DotNetIosAotError(
            f"Podspec {spec.name} SHA-256 mismatch: caller pinned {expected_sha256.strip().lower()} "
            f"!= podspec :sha256 {spec.sha256}"
        )

    base_cache = (
        Path(os.path.abspath(str(dest_dir)))
        if dest_dir is not None and str(dest_dir).strip()
        else (
            Path(os.path.abspath(str(cache_dir)))
            if cache_dir is not None and str(cache_dir).strip()
            else Path.home() / ".cache" / "macos-cross" / "podspec-http"
        )
    )
    key_seed = f"{spec.name}-{spec.version}-{url}-{eff_sha}".encode("utf-8")
    cache_key = hashlib.sha256(key_seed).hexdigest()[:16]
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", f"{spec.name or 'pod'}-{spec.version or 'latest'}")
    stage_dir = base_cache / f"{slug}-{cache_key}"
    sha_marker = stage_dir / ".archive.sha256"

    if stage_dir.is_dir() and sha_marker.is_file():
        actual_sha = sha_marker.read_text(encoding="utf-8").strip().lower()
    else:
        stage_dir.mkdir(parents=True, exist_ok=True)
        url_tail = Path(url.split("?", 1)[0]).name or f"{slug}.tar.xz"
        archive_path = stage_dir / f".download-{url_tail}"
        log_info(f"Fetching .podspec :http prebuilt framework {spec.name} {spec.version}...")
        download_file(url, archive_path, expected_sha256=eff_sha)
        actual_sha = hashlib.sha256(archive_path.read_bytes()).hexdigest().lower()
        try:
            _extract_archive_ntfs_safe(
                archive_path,
                stage_dir,
                archive_type=spec.archive_type,
                flatten_symlinks=flatten_symlinks,
            )
        finally:
            archive_path.unlink(missing_ok=True)
        sha_marker.write_text(actual_sha + "\n", encoding="utf-8")

    # Locate extracted .xcframework bundles matching vendored_frameworks
    xcfws: list[Path] = []
    if spec.vendored_frameworks:
        for vf in spec.vendored_frameworks:
            vf_name = Path(vf).name
            hits = sorted(stage_dir.rglob(f"{vf_name}/Info.plist"))
            for h in hits:
                if h.parent not in xcfws:
                    xcfws.append(h.parent)
    if not xcfws:
        for h in sorted(stage_dir.rglob("*.xcframework/Info.plist")):
            if h.parent not in xcfws:
                xcfws.append(h.parent)

    if not xcfws:
        raise DotNetIosAotError(
            f"No .xcframework bundle found after extracting {spec.name} from {url}"
        )

    slices: list[ResolvedXCFrameworkSlice] = []
    for xcfw in xcfws:
        slices.append(
            resolve_xcframework_slice(
                xcfw, platform=platform, arch=arch, simulator=simulator
            )
        )

    return FetchedPodspecFramework(
        spec=spec,
        cache_dir=stage_dir,
        archive_sha256=actual_sha,
        xcframework_paths=tuple(xcfws),
        resolved_slices=tuple(slices),
    )


def main(argv: list[str] | None = None) -> int:
    """Standalone CLI entrypoint (`python -m src.dotnet_ios_aot_builder`)."""
    parser = argparse.ArgumentParser(
        description=".NET 9/10/11 NativeAOT ios-arm64 builder and .podspec :http XCFramework fetcher"
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_aot = sub.add_parser("build-aot", help="Build .NET NativeAOT ios-arm64 binary via ilc + ld64.lld")
    p_aot.add_argument("--project", required=True)
    p_aot.add_argument("--output", required=True)
    p_aot.add_argument("--ios-sdk", required=True)
    p_aot.add_argument("--tfm", default="net9.0-ios")
    p_aot.add_argument("--configuration", default="Release")
    p_aot.add_argument("--ios-deployment-target", default="16.0")
    p_aot.add_argument("--ilc-path", default="")
    p_aot.add_argument("--runtime-native-dir", default="")
    p_aot.add_argument("--linker", default="")
    p_aot.add_argument("--podspec", action="append", default=[])

    p_pod = sub.add_parser("fetch-podspec", help="Fetch and verify a .podspec :http prebuilt XCFramework")
    p_pod.add_argument("--podspec", required=True)
    p_pod.add_argument("--dest-dir", default="")
    p_pod.add_argument("--sha256", default="")
    p_pod.add_argument("--platform", default="ios")
    p_pod.add_argument("--arch", default="arm64")

    args = parser.parse_args(argv)
    try:
        if args.cmd == "build-aot":
            res = build_dotnet_ios_aot(
                project_path=args.project,
                output_binary=args.output,
                ios_sdk_path=args.ios_sdk,
                tfm=args.tfm,
                configuration=args.configuration,
                ios_deployment_target=args.ios_deployment_target,
                ilc_path=args.ilc_path or None,
                runtime_native_dir=args.runtime_native_dir or None,
                linker_bin=args.linker,
                podspec_files=args.podspec,
            )
            print(json.dumps(res, indent=2))
            return 0

        fetched = fetch_podspec_http_framework(
            args.podspec,
            dest_dir=args.dest_dir or None,
            expected_sha256=args.sha256,
            platform=args.platform,
            arch=args.arch,
        )
        print(
            json.dumps(
                {
                    "name": fetched.spec.name,
                    "version": fetched.spec.version,
                    "sha256": fetched.archive_sha256,
                    "xcframeworks": [str(p) for p in fetched.xcframework_paths],
                    "slices": [str(s.library_path) for s in fetched.resolved_slices],
                },
                indent=2,
            )
        )
        return 0
    except Exception as exc:
        log_error(str(exc))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
