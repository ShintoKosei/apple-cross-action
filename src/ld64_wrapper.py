#!/usr/bin/env python3
"""Executable ld64 wrapper for Linux -> Apple cross-linking via ld64.lld-18.

Rewrites hardcoded macOS Xcode.app and CommandLineTools paths across direct
argv entries, nested @responsefiles, and -filelist manifests to point at the
runner's staged Apple SDK, Swift runtime libraries, and libclang_rt.osx.a,
then invokes ld64.lld-18 and cleans up all temporary response files.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import struct
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

# Match Xcode.app SDK paths (including versioned Xcode_16.2.app etc.).
_XCODE_SDK_RE = re.compile(
    r"/Applications/Xcode[^/\s\"']*\.app/Contents/Developer/Platforms/"
    r"(MacOSX|iPhoneOS|iPhoneSimulator|WatchOS|WatchSimulator|AppleTVOS|AppleTVSimulator|XROS|XRSimulator)"
    r"\.platform/Developer/SDKs/[^/\s\"']+\.sdk"
    r"(/[^\s\"']*)?"
)

# Match CommandLineTools SDK paths.
_CLT_SDK_RE = re.compile(
    r"/Library/Developer/CommandLineTools/SDKs/[^/\s\"']+\.sdk(/[^\s\"']*)?"
)

# Match Xcode or CommandLineTools Swift library directories.
_XCODE_SWIFT_RE = re.compile(
    r"(?:/Applications/Xcode[^/\s\"']*\.app/Contents/Developer/Toolchains/"
    r"XcodeDefault\.xctoolchain|/Library/Developer/CommandLineTools)"
    r"/usr/lib/swift/(macosx|iphoneos|iphonesimulator|watchos|watchsimulator|appletvos|appletvsimulator|xros|xrsimulator)(/[^\s\"']*)?"
)

# Match Xcode or CommandLineTools Darwin compiler-rt archives.
_XCODE_CLANG_RT_RE = re.compile(
    r"(?:/Applications/Xcode[^/\s\"']*\.app/Contents/Developer/Toolchains/"
    r"XcodeDefault\.xctoolchain|/Library/Developer/CommandLineTools)"
    r"/usr/lib/clang/[^/\s\"']+/lib/darwin/(libclang_rt\.[^\s\"']+)"
)

# Flags whose immediately following argument may start with '@' as a Darwin
# dynamic loader token (@executable_path, @loader_path, @rpath) rather than
# a response file.
_NON_RESPONSE_PREV_FLAGS = frozenset(
    {"-rpath", "-install_name", "-id", "-alias", "-reexported_symbols_list"}
)

# Apple ld64 driver selection flags not accepted by ld64.lld.
_DROPPED_FLAGS = frozenset({"-ld_classic", "-ld_new"})
_FRAMEWORK_LINK_FLAGS = frozenset(
    {"-framework", "-weak_framework", "-reexport_framework", "-upward_framework", "-needed_framework"}
)
# F35: Frameworks resolved dynamically via objc_getClass() (e.g. objc2-web-kit / wry / Dioxus / Tauri)
# have zero direct C symbol refs and get stripped by `-dead_strip_dylibs` unless promoted to `-needed_framework`.
_DEAD_STRIP_PROTECTED_FRAMEWORKS: frozenset[str] = frozenset({"WebKit"})
_MACOS_ONLY_FRAMEWORKS: frozenset[str] = frozenset({
    "AppKit",
    "AppleScriptKit",
    "AppleScriptObjC",
    "ApplicationServices",
    "Automator",
    "Carbon",
    "Cocoa",
    "Collaboration",
    "CoreWLAN",
    "DiscRecording",
    "DiscRecordingUI",
    "DiskArbitration",
    "DVDPlayback",
    "ExceptionHandling",
    "FinderSync",
    "GLUT",
    "InputMethodKit",
    "InstallerPlugins",
    "OpenDirectory",
    "OSAKit",
    "PreferencePanes",
    "Quartz",
    "ScreenSaver",
    "ScriptingBridge",
    "SecurityInterface",
    "SecurityUI",
    "ServiceManagement",
    "SyncServices",
    "Virtualization",
    "Tcl",
    "Tk",
    "TWAIN",
})
_MACOS_ONLY_FW_PATH_RE = re.compile(r"/Frameworks/([^/]+)\.framework/(?:Versions/[^/]+/)?\1(?:\.tbd)?$")
_PROBE_FLAGS = frozenset({"--version", "-v", "-V", "--help", "-h"})
_LLVM_PREFERRED_VERSIONS: tuple[str, ...] = ("21", "20", "19", "18")
_LLD_HELP_THREADS_RE = re.compile(r"(?:^|[\s,])--threads(?:=|\s|$)", re.MULTILINE)
_LLD_HELP_THINLTO_RE = re.compile(r"(?:^|[\s,])--thinlto-jobs(?:=|\s|$)", re.MULTILINE)
_LLD_PROBE_CACHE: dict[tuple[tuple[str, ...], int], dict[str, int | bool]] = {}


def default_lld_thread_count() -> int:
    """Return bounded default parallel thread count `min(cpu_count or 4, 16)` for ld64.lld."""
    return max(1, min(os.cpu_count() or 4, 16))


def clear_ld64_probe_cache() -> None:
    """Clear memoized `ld64.lld --help` capability probe cache (for unit tests)."""
    _LLD_PROBE_CACHE.clear()


def probe_ld64_lld_parallel_flags(
    ld64_bin: str | Path | Sequence[str] | None,
    *,
    env: Mapping[str, str] | None = None,
    timeout: float = 3.0,
) -> dict[str, int | bool]:
    """Probe `ld64.lld --help` (LLVM 18-23) for `--threads` and `--thinlto-jobs` support.

    Returns `{"supports_threads": bool, "supports_thinlto_jobs": bool, "threads": N}`
    where `N = min(os.cpu_count() or 4, 16)`. Silently falls back to False on timeout,
    missing binary, or unsupported legacy linkers.
    """
    n_threads = default_lld_thread_count()
    fallback: dict[str, int | bool] = {
        "supports_threads": False,
        "supports_thinlto_jobs": False,
        "threads": n_threads,
    }
    if not ld64_bin:
        return fallback
    if isinstance(ld64_bin, (str, Path)):
        cmd_str = str(ld64_bin).strip()
        if not cmd_str:
            return fallback
        cmd = [cmd_str]
    else:
        cmd = [str(x).strip() for x in ld64_bin if str(x).strip()]
        if not cmd:
            return fallback

    exe_path = Path(cmd[0])
    try:
        mtime_ns = exe_path.stat().st_mtime_ns if exe_path.is_file() else 0
    except OSError:
        mtime_ns = 0
    cache_key = (tuple(cmd), mtime_ns)
    cached = _LLD_PROBE_CACHE.get(cache_key)
    if cached is not None:
        return dict(cached)

    try:
        child_env = dict(os.environ if env is None else env)
        if "PATH" in child_env:
            child_env["PATH"] = sanitize_wsl_path(child_env["PATH"], environ=child_env)
        proc = subprocess.run(
            [*cmd, "--help"],
            env=child_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        help_txt = f"{proc.stdout or ''}\n{proc.stderr or ''}"
        result: dict[str, int | bool] = {
            "supports_threads": bool(_LLD_HELP_THREADS_RE.search(help_txt)),
            "supports_thinlto_jobs": bool(_LLD_HELP_THINLTO_RE.search(help_txt)),
            "threads": n_threads,
        }
    except (OSError, subprocess.SubprocessError):
        result = dict(fallback)

    _LLD_PROBE_CACHE[cache_key] = dict(result)
    return result


def deduplicate_linker_args(tokens: Sequence[str]) -> list[str]:
    """Safely deduplicate repeated `-framework <X>`, `-L <dir>`, and `-F <dir>` while preserving first-seen order."""
    out: list[str] = []
    seen_l: set[str] = set()
    seen_f: set[str] = set()
    seen_fw: set[str] = set()
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        if tok == "-L" and i + 1 < n:
            raw_dir = tokens[i + 1]
            key = raw_dir.rstrip("/\\") or raw_dir
            if key not in seen_l:
                seen_l.add(key)
                out.extend([tok, raw_dir])
            i += 2
            continue
        if tok.startswith("-L") and len(tok) > 2:
            raw_dir = tok[2:]
            key = raw_dir.rstrip("/\\") or raw_dir
            if key not in seen_l:
                seen_l.add(key)
                out.append(tok)
            i += 1
            continue
        if tok == "-F" and i + 1 < n:
            raw_dir = tokens[i + 1]
            key = raw_dir.rstrip("/\\") or raw_dir
            if key not in seen_f:
                seen_f.add(key)
                out.extend([tok, raw_dir])
            i += 2
            continue
        if tok.startswith("-F") and len(tok) > 2:
            raw_dir = tok[2:]
            key = raw_dir.rstrip("/\\") or raw_dir
            if key not in seen_f:
                seen_f.add(key)
                out.append(tok)
            i += 1
            continue
        if tok == "-framework" and i + 1 < n:
            fw_name = tokens[i + 1]
            if fw_name not in seen_fw:
                seen_fw.add(fw_name)
                out.extend([tok, fw_name])
            i += 2
            continue
        out.append(tok)
        i += 1
    return out


def _probe_from_env_hints(env: Mapping[str, str]) -> dict[str, int | bool] | None:
    st_raw = env.get("APPLE_CROSS_LLD_SUPPORTS_THREADS", "").strip().lower()
    tl_raw = env.get("APPLE_CROSS_LLD_SUPPORTS_THINLTO_JOBS", "").strip().lower()
    if not st_raw and not tl_raw:
        return None
    tr_raw = env.get("APPLE_CROSS_LLD_THREADS", "").strip()
    n_threads = int(tr_raw) if tr_raw.isdigit() and int(tr_raw) > 0 else default_lld_thread_count()
    return {
        "supports_threads": st_raw in ("1", "true", "yes", "on"),
        "supports_thinlto_jobs": tl_raw in ("1", "true", "yes", "on"),
        "threads": n_threads,
    }


def inject_ld64_parallel_flags(
    args: Sequence[str],
    *,
    probe: Mapping[str, Any] | None = None,
    ld64_cmd: Sequence[str] | str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> list[str]:
    """Inject `--threads=N` / `--thinlto-jobs=N` when supported without overriding user-explicit flags."""
    out = list(args)
    if not out or "-r" in out or _is_probe_invocation(out):
        return out
    environ = os.environ if env is None else env
    if environ.get("APPLE_CROSS_DISABLE_LLD_THREADS", "").strip().lower() in ("1", "true", "yes", "on"):
        return out

    eff_probe: Mapping[str, Any] | None = probe
    if eff_probe is None:
        eff_probe = _probe_from_env_hints(environ)
    if eff_probe is None and ld64_cmd:
        eff_probe = probe_ld64_lld_parallel_flags(ld64_cmd, env=environ)
    if not eff_probe:
        return out

    inspected = _collect_all_tokens_for_inspection(out)
    has_threads = any(t == "--threads" or t.startswith("--threads=") for t in inspected)
    has_thinlto = any(t == "--thinlto-jobs" or t.startswith("--thinlto-jobs=") for t in inspected)

    raw_n = eff_probe.get("threads")
    n_threads = int(raw_n) if isinstance(raw_n, int) and raw_n > 0 else default_lld_thread_count()

    extra: list[str] = []
    if eff_probe.get("supports_threads") and not has_threads:
        extra.append(f"--threads={n_threads}")
    if eff_probe.get("supports_thinlto_jobs") and not has_thinlto:
        extra.append(f"--thinlto-jobs={n_threads}")
    if not extra:
        return out
    return [*extra, *out]

_VERSION_MIN_TO_PLATFORM_META: dict[str, tuple[str, str]] = {
    "-macos_version_min": ("macos", "13.0"),
    "-macosx_version_min": ("macos", "13.0"),
    "-ios_version_min": ("ios", "15.0"),
    "-iphoneos_version_min": ("ios", "15.0"),
    "-ios_simulator_version_min": ("ios-simulator", "15.0"),
    "-iphonesimulator_version_min": ("ios-simulator", "15.0"),
    "-tvos_version_min": ("tvos", "15.0"),
    "-appletvos_version_min": ("tvos", "15.0"),
    "-tvos_simulator_version_min": ("tvos-simulator", "15.0"),
    "-appletvsimulator_version_min": ("tvos-simulator", "15.0"),
    "-watchos_version_min": ("watchos", "9.0"),
    "-watchos_simulator_version_min": ("watchos-simulator", "9.0"),
    "-watchsimulator_version_min": ("watchos-simulator", "9.0"),
    "-xros_version_min": ("xros", "1.0"),
    "-xros_simulator_version_min": ("xros-simulator", "1.0"),
}

# Windows DrvFS mount prefix under WSL (e.g. /mnt/c, /mnt/c/Program Files (x86)/...).
_WSL_DRVFS_PREFIX_RE = re.compile(r"^/mnt/[a-zA-Z](?:/|$)")
_WINDOWS_DRIVE_PREFIX_RE = re.compile(r"^[a-zA-Z]:[\\/]")
_WINDOWS_EXEC_EXTS = (".exe", ".bat", ".cmd", ".com")


def is_wsl_environment(
    environ: Mapping[str, str] | None = None,
    *,
    interop_path: str | Path = "/proc/sys/fs/binfmt_misc/WSLInterop",
    proc_version_path: str | Path = "/proc/version",
) -> bool:
    """Detect whether execution is inside Windows Subsystem for Linux (WSL).

    Self-contained so ld64_wrapper.py can execute standalone without src.common.
    """
    env = os.environ if environ is None else environ
    if env.get("WSL_DISTRO_NAME", "").strip() or env.get("WSL_INTEROP", "").strip():
        return True
    if os.name != "nt":
        try:
            if Path(interop_path).exists():
                return True
        except OSError:
            pass
        try:
            pv = Path(proc_version_path).read_text(encoding="utf-8", errors="ignore").lower()
            if "microsoft" in pv or "wsl" in pv:
                return True
        except OSError:
            pass
    return False


def _split_path_entries(raw_path: str) -> tuple[list[str], str]:
    """Split a PATH string preserving spaces, parentheses, and Windows/POSIX separators."""
    if not raw_path:
        return ([], os.pathsep)
    if os.name != "nt":
        return (raw_path.split(":"), ":")
    if ";" in raw_path:
        return (raw_path.split(";"), ";")
    # Support POSIX-style PATH strings in cross-platform unit tests on Windows hosts.
    if ":" in raw_path and not _WINDOWS_DRIVE_PREFIX_RE.match(raw_path):
        return (raw_path.split(":"), ":")
    return ([raw_path], os.pathsep)


def sanitize_wsl_path(
    raw_path: str,
    *,
    is_wsl: bool | None = None,
    environ: Mapping[str, str] | None = None,
) -> str:
    """Strip Windows DrvFS (/mnt/[a-zA-Z]/...) entries from PATH under WSL.

    Preserves spaces and '(x86)' parentheses safely without shell splitting.
    """
    wsl = is_wsl_environment(environ) if is_wsl is None else is_wsl
    if not wsl or not raw_path:
        return raw_path
    entries, sep = _split_path_entries(raw_path)
    filtered = [
        entry
        for entry in entries
        if entry and not _WSL_DRVFS_PREFIX_RE.match(entry.strip())
    ]
    return sep.join(filtered)


def which_linux_tool(
    name: str,
    *,
    path: str | None = None,
    is_wsl: bool | None = None,
    environ: Mapping[str, str] | None = None,
) -> str | None:
    """Locate a native Linux tool, skipping Windows /mnt/<drive> entries and .exe files on WSL."""
    env = os.environ if environ is None else environ
    wsl = is_wsl_environment(env) if is_wsl is None else is_wsl

    candidate_path = Path(name)
    if "/" in name or "\\" in name:
        if wsl and (
            _WSL_DRVFS_PREFIX_RE.match(name.strip())
            or name.lower().endswith(_WINDOWS_EXEC_EXTS)
        ):
            return None
        if candidate_path.is_file() and (os.name == "nt" or os.access(candidate_path, os.X_OK)):
            return str(candidate_path)
        return None

    raw_path = env.get("PATH", "") if path is None else path
    effective_path = sanitize_wsl_path(raw_path, is_wsl=wsl, environ=env)

    if wsl:
        entries, _ = _split_path_entries(effective_path)
        for directory in entries:
            if not directory:
                continue
            cand = Path(directory) / name
            if cand.name.lower().endswith(_WINDOWS_EXEC_EXTS):
                continue
            if cand.is_file() and (os.name == "nt" or os.access(cand, os.X_OK)):
                return str(cand)
        return None

    return shutil.which(name, path=effective_path)


@dataclass
class LinkerContext:
    """Resolved Apple SDK, Swift lib, and compiler-rt locations for rewriting."""

    platform: str
    macosx_sdk: str = ""
    iphoneos_sdk: str = ""
    iphonesimulator_sdk: str = ""
    watchos_sdk: str = ""
    watchsimulator_sdk: str = ""
    appletvos_sdk: str = ""
    appletvsimulator_sdk: str = ""
    xros_sdk: str = ""
    xrsimulator_sdk: str = ""
    swift_lib_dir: str = ""
    clang_rt_osx: str = ""
    clang_rt_ios: str = ""
    clang_rt_iossim: str = ""
    temp_files: list[Path] = field(default_factory=list)

    def sdk_for_platform(self, plat: str | None = None) -> str:
        target = (plat or self.platform).lower()
        if target in ("iphonesimulator", "ios-simulator", "ios_simulator"):
            return self.iphonesimulator_sdk or self.macosx_sdk
        if target in ("iphoneos", "ios"):
            return self.iphoneos_sdk or self.macosx_sdk
        if target in ("watchsimulator", "watchos-simulator", "watchos_simulator"):
            return self.watchsimulator_sdk or self.watchos_sdk or self.iphonesimulator_sdk or self.macosx_sdk
        if target == "watchos":
            return self.watchos_sdk or self.iphoneos_sdk or self.macosx_sdk
        if target in ("appletvsimulator", "tvos-simulator", "tvos_simulator"):
            return self.appletvsimulator_sdk or self.appletvos_sdk or self.iphonesimulator_sdk or self.macosx_sdk
        if target in ("appletvos", "tvos"):
            return self.appletvos_sdk or self.iphoneos_sdk or self.macosx_sdk
        if target in ("xrsimulator", "xros-simulator", "xros_simulator", "visionos-simulator"):
            return self.xrsimulator_sdk or self.xros_sdk or self.iphonesimulator_sdk or self.macosx_sdk
        if target in ("xros", "visionos"):
            return self.xros_sdk or self.iphoneos_sdk or self.macosx_sdk
        return self.macosx_sdk

    def swift_dir_for_platform(self, plat: str | None = None) -> str:
        target = (plat or self.platform).lower()
        if target in ("macos", "macosx"):
            if self.swift_lib_dir:
                return self.swift_lib_dir
        sdk = self.sdk_for_platform(target)
        if sdk:
            sdk_path = Path(sdk)
            plat_leaf = (
                "iphonesimulator"
                if target in ("iphonesimulator", "ios-simulator", "ios_simulator")
                else ("iphoneos" if target in ("iphoneos", "ios") else "macosx")
            )
            candidates = [
                sdk_path.parent / "usr" / "lib" / "swift" / plat_leaf,
                sdk_path.parent.parent / "usr" / "lib" / "swift" / plat_leaf,
                sdk_path / "usr" / "lib" / "swift",
            ]
            for cand in candidates:
                if cand.is_dir():
                    return str(cand)
        return self.swift_lib_dir

    def cleanup(self) -> None:
        for path in self.temp_files:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        self.temp_files.clear()


def _flatten_tokens_recursive(
    argv: Sequence[str],
    *,
    _seen: set[Path] | None = None,
    _depth: int = 0,
) -> list[str]:
    """Recursively expand @responsefiles with cycle protection, skipping @rpath/@loader_path/@executable_path."""
    seen = set() if _seen is None else _seen
    flat: list[str] = []
    prev: str | None = None
    for arg in argv:
        if _is_response_file_arg(arg, prev) and _depth < 16:
            rsp_path = Path(arg[1:])
            try:
                resolved = rsp_path.resolve()
            except OSError:
                resolved = rsp_path
            if resolved in seen:
                prev = arg
                continue
            seen.add(resolved)
            try:
                sub_tokens = _split_response_tokens(rsp_path.read_text(encoding="utf-8", errors="ignore"))
                flat.extend(_flatten_tokens_recursive(sub_tokens, _seen=seen, _depth=_depth + 1))
            except OSError:
                flat.append(arg)
            finally:
                seen.discard(resolved)
        else:
            flat.append(arg)
        prev = arg
    return flat


def detect_target_platform(argv: Sequence[str]) -> str:
    """Infer Apple linker platform ('macos', 'ios', 'watchos', 'tvos', 'xros', or '*-simulator') from argv or nested @rsp."""
    tokens = _flatten_tokens_recursive(argv)
    idx = 0
    while idx < len(tokens):
        arg = tokens[idx]
        if arg == "-platform_version" and idx + 1 < len(tokens):
            plat = tokens[idx + 1].strip().lower()
            if "watch" in plat and "sim" in plat:
                return "watchos-simulator"
            if "watch" in plat:
                return "watchos"
            if ("tvos" in plat or "appletv" in plat) and "sim" in plat:
                return "tvos-simulator"
            if "tvos" in plat or "appletv" in plat:
                return "tvos"
            if ("xros" in plat or "visionos" in plat) and "sim" in plat:
                return "xros-simulator"
            if "xros" in plat or "visionos" in plat:
                return "xros"
            if "ios-simulator" in plat or "iphonesimulator" in plat:
                return "ios-simulator"
            if plat == "ios" or "iphoneos" in plat:
                return "ios"
            return "macos"
        if arg in _VERSION_MIN_TO_PLATFORM_META:
            return _VERSION_MIN_TO_PLATFORM_META[arg][0]
        if "WatchSimulator" in arg:
            return "watchos-simulator"
        if "WatchOS.sdk" in arg:
            return "watchos"
        if "AppleTVSimulator" in arg:
            return "tvos-simulator"
        if "AppleTVOS.sdk" in arg:
            return "tvos"
        if "XRSimulator" in arg:
            return "xros-simulator"
        if "XROS.sdk" in arg:
            return "xros"
        if "iPhoneSimulator" in arg:
            return "ios-simulator"
        if "iPhoneOS" in arg:
            return "ios"
        idx += 1
    return "macos"


def build_context(
    argv: Sequence[str], env: Mapping[str, str] | None = None
) -> LinkerContext:
    """Construct a LinkerContext from process environment and argv hints."""
    environ = os.environ if env is None else env
    platform = detect_target_platform(argv)

    macosx_sdk = (
        environ.get("MACOSX_SDKROOT", "").strip()
        or environ.get("SDKROOT", "").strip()
    )
    iphoneos_sdk = environ.get("IPHONEOS_SDKROOT", "").strip()
    iphonesimulator_sdk = environ.get("IPHONESIMULATOR_SDKROOT", "").strip()
    clang_rt_osx = environ.get("APPLE_CLANG_RT_OSX", "").strip()
    clang_rt_ios = environ.get("APPLE_CLANG_RT_IOS", "").strip()
    clang_rt_iossim = environ.get("APPLE_CLANG_RT_IOSSIM", "").strip()
    if clang_rt_osx:
        rt_parent = Path(clang_rt_osx).parent
        if not clang_rt_ios and (rt_parent / "libclang_rt.ios.a").is_file():
            clang_rt_ios = str(rt_parent / "libclang_rt.ios.a")
        if not clang_rt_iossim and (rt_parent / "libclang_rt.iossim.a").is_file():
            clang_rt_iossim = str(rt_parent / "libclang_rt.iossim.a")

    swift_lib_dir = (
        environ.get("APPLE_SWIFT_LIB_DIR", "").strip()
        or environ.get("APPLE_SWIFT_MACOSX_LIB", "").strip()
    )
    if not swift_lib_dir:
        search_roots: list[Path] = []
        if clang_rt_osx:
            rt_path = Path(clang_rt_osx)
            # .../usr/lib/clang/<ver>/lib/darwin/libclang_rt.osx.a -> .../usr/lib/swift/macosx
            for ancestor in rt_path.parents:
                cand = ancestor / "swift" / "macosx"
                if cand.is_dir():
                    swift_lib_dir = str(cand)
                    break
        if not swift_lib_dir and macosx_sdk:
            sdk_path = Path(macosx_sdk)
            search_roots.extend([sdk_path.parent, sdk_path.parent.parent])
            for root in search_roots:
                for rel in (
                    Path("usr/lib/swift/macosx"),
                    Path("clt/usr/lib/swift/macosx"),
                    Path("swift/macosx"),
                ):
                    cand = root / rel
                    if cand.is_dir():
                        swift_lib_dir = str(cand)
                        break
                if swift_lib_dir:
                    break

    return LinkerContext(
        platform=platform,
        macosx_sdk=macosx_sdk,
        iphoneos_sdk=iphoneos_sdk,
        iphonesimulator_sdk=iphonesimulator_sdk,
        watchos_sdk=environ.get("WATCHOS_SDKROOT", "").strip(),
        watchsimulator_sdk=environ.get("WATCHSIMULATOR_SDKROOT", "").strip(),
        appletvos_sdk=environ.get("APPLETVOS_SDKROOT", "").strip(),
        appletvsimulator_sdk=environ.get("APPLETVSIMULATOR_SDKROOT", "").strip(),
        xros_sdk=environ.get("XROS_SDKROOT", "").strip(),
        xrsimulator_sdk=environ.get("XRSIMULATOR_SDKROOT", "").strip(),
        swift_lib_dir=swift_lib_dir,
        clang_rt_osx=clang_rt_osx,
        clang_rt_ios=clang_rt_ios,
        clang_rt_iossim=clang_rt_iossim,
    )


def rewrite_path_token(token: str, ctx: LinkerContext) -> str:
    """Rewrite any Xcode.app or CommandLineTools path inside a single argument token."""

    def _replace_xcode_sdk(match: re.Match[str]) -> str:
        plat = match.group(1)
        rest = match.group(2) or ""
        sdk = ctx.sdk_for_platform(plat)
        if not sdk:
            return match.group(0)
        sdk_clean = sdk.rstrip("/\\")
        return f"{sdk_clean}{rest}"

    def _replace_clt_sdk(match: re.Match[str]) -> str:
        rest = match.group(1) or ""
        sdk = ctx.sdk_for_platform("macos")
        if not sdk:
            return match.group(0)
        sdk_clean = sdk.rstrip("/\\")
        return f"{sdk_clean}{rest}"

    def _replace_swift(match: re.Match[str]) -> str:
        plat = match.group(1)
        rest = match.group(2) or ""
        swift_dir = ctx.swift_dir_for_platform(plat)
        if not swift_dir:
            return match.group(0)
        swift_clean = swift_dir.rstrip("/\\")
        return f"{swift_clean}{rest}"

    def _replace_clang_rt(match: re.Match[str]) -> str:
        lib_name = match.group(1)
        if lib_name == "libclang_rt.osx.a" and ctx.clang_rt_osx:
            return ctx.clang_rt_osx
        if lib_name == "libclang_rt.ios.a" and ctx.clang_rt_ios:
            return ctx.clang_rt_ios
        if lib_name == "libclang_rt.iossim.a" and ctx.clang_rt_iossim:
            return ctx.clang_rt_iossim
        if ctx.clang_rt_osx:
            sibling = Path(ctx.clang_rt_osx).parent / lib_name
            if sibling.exists():
                return str(sibling)
        return match.group(0)

    updated = _XCODE_SDK_RE.sub(_replace_xcode_sdk, token)
    updated = _CLT_SDK_RE.sub(_replace_clt_sdk, updated)
    updated = _XCODE_SWIFT_RE.sub(_replace_swift, updated)
    updated = _XCODE_CLANG_RT_RE.sub(_replace_clang_rt, updated)
    return updated


def _is_response_file_arg(arg: str, prev_arg: str | None) -> bool:
    """Return True if arg references an existing @responsefile rather than @rpath/@loader_path."""
    if not arg.startswith("@") or len(arg) <= 1:
        return False
    if prev_arg in _NON_RESPONSE_PREV_FLAGS:
        return False
    candidate = arg[1:]
    if candidate.startswith(("executable_path", "loader_path", "rpath")):
        return False
    return Path(candidate).is_file()


def _split_response_tokens(raw_text: str) -> list[str]:
    """Parse response-file tokens portably on both POSIX and Windows."""
    if os.name == "nt":
        tokens: list[str] = []
        for tok in shlex.split(raw_text, posix=False):
            if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ("'", '"'):
                quote = tok[0]
                tok = tok[1:-1]
                if quote == '"':
                    tok = tok.replace("\\\\", "\\").replace('\\"', '"')
            tokens.append(tok)
        return tokens
    return shlex.split(raw_text, posix=True)


def _format_response_token(token: str) -> str:
    """Quote a token safely for ld64.lld GNU-style @responsefile parsing (including Windows paths)."""
    if token == "":
        return '""'
    if any(ch.isspace() or ch in "\"'\\" for ch in token):
        escaped = token.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return token


def _rewrite_filelist_file(
    filelist_path: Path, ctx: LinkerContext
) -> Path:
    """Rewrite any Xcode/CLT paths in an ld64 -filelist manifest into a temp file."""
    lines = filelist_path.read_text(encoding="utf-8").splitlines()
    rewritten_lines = [rewrite_path_token(line, ctx) for line in lines]
    fd, tmp_name = tempfile.mkstemp(prefix="ld64-filelist-", suffix=".txt")
    os.close(fd)
    tmp_path = Path(tmp_name)
    tmp_path.write_text("\n".join(rewritten_lines) + "\n", encoding="utf-8")
    ctx.temp_files.append(tmp_path)
    return tmp_path


def _rewrite_response_file(
    resp_path: Path,
    ctx: LinkerContext,
    visited: set[Path],
) -> Path:
    """Recursively rewrite a @responsefile and any nested @responsefiles it contains."""
    resolved = resp_path.resolve()
    if resolved in visited:
        raise RuntimeError(f"Cyclic @responsefile reference detected: {resolved}")
    visited.add(resolved)
    try:
        raw_text = resp_path.read_text(encoding="utf-8")
        tokens = _split_response_tokens(raw_text)
        rewritten_tokens = rewrite_args_recursive(tokens, ctx, visited)
        fd, tmp_name = tempfile.mkstemp(prefix="ld64-rsp-", suffix=".rsp")
        os.close(fd)
        tmp_path = Path(tmp_name)
        tmp_path.write_text(
            "\n".join(_format_response_token(tok) for tok in rewritten_tokens) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        ctx.temp_files.append(tmp_path)
        return tmp_path
    finally:
        visited.discard(resolved)


def rewrite_args_recursive(
    argv: Sequence[str],
    ctx: LinkerContext,
    visited: set[Path] | None = None,
) -> list[str]:
    """Rewrite direct args, nested @responsefiles, and -filelist paths recursively."""
    seen = set() if visited is None else visited
    out: list[str] = []
    idx = 0
    prev: str | None = None

    while idx < len(argv):
        arg = argv[idx]
        if arg in _DROPPED_FLAGS:
            prev = arg
            idx += 1
            continue

        if arg == "-filelist" and idx + 1 < len(argv):
            fl_raw = rewrite_path_token(argv[idx + 1], ctx)
            fl_path = Path(fl_raw)
            if fl_path.is_file():
                rewritten_fl = _rewrite_filelist_file(fl_path, ctx)
                out.extend(["-filelist", str(rewritten_fl)])
            else:
                out.extend(["-filelist", fl_raw])
            prev = fl_raw
            idx += 2
            continue

        if _is_response_file_arg(arg, prev):
            rsp_path = Path(arg[1:])
            rewritten_rsp = _rewrite_response_file(rsp_path, ctx, seen)
            out.append(f"@{rewritten_rsp}")
            prev = arg
            idx += 1
            continue

        if ctx.platform != "macos" and arg in _FRAMEWORK_LINK_FLAGS and idx + 1 < len(argv):
            fw_name = argv[idx + 1]
            if fw_name == "ApplicationServices":
                out.extend(["-framework", "CoreGraphics", "-framework", "CoreText", "-framework", "ImageIO"])
                prev = "ImageIO"
                idx += 2
                continue
            if fw_name in _MACOS_ONLY_FRAMEWORKS:
                prev = fw_name
                idx += 2
                continue

        rewritten = rewrite_path_token(arg, ctx)
        if ctx.platform != "macos":
            m_fw = _MACOS_ONLY_FW_PATH_RE.search(rewritten.replace('\\', '/'))
            if m_fw and m_fw.group(1) in _MACOS_ONLY_FRAMEWORKS:
                if m_fw.group(1) == "ApplicationServices":
                    out.extend(["-framework", "CoreGraphics", "-framework", "CoreText", "-framework", "ImageIO"])
                prev = arg
                idx += 1
                continue
        out.append(rewritten)
        prev = arg
        idx += 1

    return out


def _collect_all_tokens_for_inspection(argv: Sequence[str]) -> list[str]:
    """Flatten top-level args and nested response files recursively for presence checks."""
    return _flatten_tokens_recursive(argv)


def _swift_bin_dir(env: Mapping[str, str] | None = None) -> Path | None:
    swift = which_linux_tool("swift", environ=env)
    if not swift:
        return None
    try:
        return Path(swift).resolve().parent
    except OSError:
        return Path(swift).parent


def _read_sdk_version_json(sdk_path: Path, fallback: str) -> str:
    settings = sdk_path / "SDKSettings.json"
    try:
        text = settings.read_text(encoding="utf-8")
    except OSError:
        return fallback
    match = re.search(r'"Version"\s*:\s*"([0-9]+(?:\.[0-9]+)*)"', text)
    return match.group(1) if match else fallback


def _is_probe_invocation(argv: Sequence[str]) -> bool:
    return not argv or any(tok in _PROBE_FLAGS for tok in argv)


def _infer_platform_version_from_legacy_flags(
    tokens: Sequence[str], sdk_path: str
) -> list[str] | None:
    """Infer `-platform_version <plat> <min> <sdk>` when legacy `*_version_min` is passed without it."""
    if "-platform_version" in tokens:
        return None
    for idx, tok in enumerate(tokens):
        if tok in _VERSION_MIN_TO_PLATFORM_META:
            plat, default_min = _VERSION_MIN_TO_PLATFORM_META[tok]
            min_ver = (
                tokens[idx + 1]
                if idx + 1 < len(tokens) and not tokens[idx + 1].startswith("-")
                else default_min
            )
            sdk_ver = (
                _read_sdk_version_json(Path(sdk_path), min_ver) if sdk_path else min_ver
            )
            return ["-platform_version", plat, min_ver, sdk_ver]
    return None


def _strip_legacy_version_min_flags(tokens: Sequence[str]) -> list[str]:
    """Remove legacy `*_version_min <ver>` flags so ld64.lld emits zero warnings."""
    cleaned: list[str] = []
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok in _VERSION_MIN_TO_PLATFORM_META:
            idx += 1
            if idx < len(tokens) and not tokens[idx].startswith("-"):
                idx += 1
            continue
        cleaned.append(tok)
        idx += 1
    return cleaned


def _load_xcfw_resolver():
    """Import xcframework_resolver cleanly whether invoked as package or standalone script."""
    try:
        from src import xcframework_resolver as mod
        return mod
    except ImportError:
        sibling_dir = str(Path(__file__).resolve().parent)
        if sibling_dir not in sys.path:
            sys.path.insert(0, sibling_dir)
        import xcframework_resolver as mod  # type: ignore[no-redef]
        return mod


def _detect_target_arch(tokens: Sequence[str]) -> str:
    for idx, tok in enumerate(tokens):
        if tok == "-arch" and idx + 1 < len(tokens):
            arch = tokens[idx + 1].strip().lower()
            if arch in ("arm64", "arm64e", "x86_64"):
                return "arm64" if arch.startswith("arm64") else "x86_64"
    return "arm64"


def _maybe_thin_static_archive(
    path: Path,
    target_arch: str,
    ctx: LinkerContext,
) -> Path | None:
    """If path is a fat universal static archive, extract a thin slice into ctx.temp_files."""
    if not path.is_file():
        return None
    mod = _load_xcfw_resolver()
    if not mod.is_fat_apple_binary(path):
        return None
    if mod.classify_apple_binary(path) != "static":
        return None
    fd, tmp_name = tempfile.mkstemp(prefix=f"ld64-thin-{target_arch}-", suffix=".a")
    os.close(fd)
    tmp_path = Path(tmp_name)
    mod.extract_thin_archive_slice(path, target_arch, tmp_path)
    ctx.temp_files.append(tmp_path)
    return tmp_path


def _resolve_xcframework_linker_args(
    xcfw_path: Path,
    ctx: LinkerContext,
    target_arch: str,
) -> list[str]:
    mod = _load_xcfw_resolver()
    is_sim = ctx.platform == "ios-simulator"
    plat = "ios" if ctx.platform in ("ios", "ios-simulator") else "macos"
    sl = mod.resolve_xcframework_slice(
        xcfw_path,
        platform=plat,
        arch=target_arch,
        simulator=is_sim,
    )
    if sl.binary_kind == "static":
        thinned = _maybe_thin_static_archive(sl.binary_path, target_arch, ctx)
        return [str(thinned if thinned is not None else sl.binary_path)]
    if sl.library_path.suffix.lower() == ".framework":
        return [f"-F{sl.slice_dir}", "-framework", sl.library_path.stem]
    return [str(sl.library_path)]



def _weaken_rust_runtime_dups_in_macho_obj(buf: bytearray) -> int:
    """Set Mach-O N_WEAK_DEF (0x0080) on duplicate Rust std/compiler_builtins runtime symbols in MH_OBJECT."""
    if len(buf) < 32:
        return 0
    magic = struct.unpack_from("<I", buf, 0)[0]
    if magic != 0xFEEDFACF:
        return 0
    _, _, _, filetype, ncmds, _, _, _ = struct.unpack_from("<8I", buf, 0)
    if filetype != 1:  # MH_OBJECT
        return 0
    off = 32
    symoff = nsyms = stroff = strsize = 0
    for _ in range(ncmds):
        if off + 8 > len(buf):
            return 0
        cmd, cmdsize = struct.unpack_from("<2I", buf, off)
        if cmdsize < 8:
            return 0
        if cmd == 0x2 and off + 24 <= len(buf):  # LC_SYMTAB
            _, _, symoff, nsyms, stroff, strsize = struct.unpack_from("<6I", buf, off)
            break
        off += cmdsize
    if not nsyms or symoff + nsyms * 16 > len(buf) or stroff + strsize > len(buf):
        return 0
    patched = 0
    for i in range(nsyms):
        noff = symoff + i * 16
        n_strx, n_type, _, n_desc, _ = struct.unpack_from("<IBBHQ", buf, noff)
        if (n_type & 0x0F) == 0x0F and n_strx < strsize:
            end = buf.find(b"\x00", stroff + n_strx, stroff + strsize)
            if end == -1:
                continue
            sname = bytes(buf[stroff + n_strx : end])
            if (
                sname == b"_rust_eh_personality"
                or b"std9panicking11EMPTY_PANIC" in sname
                or b"17compiler_builtins" in sname
                or sname.startswith(b"___rust_")
            ):
                if not (n_desc & 0x0080):
                    struct.pack_into("<H", buf, noff + 6, n_desc | 0x0080)
                    patched += 1
    return patched


def _weaken_rust_staticlib_archive(src: Path, ctx: LinkerContext) -> Path:
    """Create a temp .a archive with duplicate Rust std/compiler_builtins globals marked N_WEAK_DEF."""
    data = bytearray(src.read_bytes())
    if data[:8] != b"!<arch>\n":
        return src
    pos = 8
    total = 0
    n = len(data)
    while pos + 60 <= n:
        hdr = bytes(data[pos : pos + 60])
        if hdr[58:60] != b"`\n":
            break
        name_field = hdr[:16].decode("latin1").strip()
        try:
            size = int(hdr[48:58].decode("latin1").strip())
        except ValueError:
            break
        body_start = pos + 60
        body_end = body_start + size
        if body_end > n:
            break
        obj_start = body_start
        if name_field.startswith("#1/"):
            try:
                obj_start += int(name_field[3:])
            except ValueError:
                pass
        if obj_start + 32 <= body_end and data[obj_start : obj_start + 4] == b"\xcf\xfa\xed\xfe":
            sub = bytearray(data[obj_start:body_end])
            c = _weaken_rust_runtime_dups_in_macho_obj(sub)
            if c:
                data[obj_start:body_end] = sub
                total += c
        pos = body_end + (body_end & 1)
    if total == 0:
        return src
    fd, tmp_name = tempfile.mkstemp(prefix="ld64-rust-weak-", suffix=".a")
    os.close(fd)
    tmp_path = Path(tmp_name)
    tmp_path.write_bytes(data)
    ctx.temp_files.append(tmp_path)
    return tmp_path


def _coalesce_duplicate_rust_staticlibs(
    tokens: Sequence[str],
    ctx: LinkerContext,
) -> list[str]:
    """When >=2 Rust staticlib (.a) archives are linked together (in argv, @rsp, or -filelist),
    mark duplicate Rust std/compiler_builtins runtime globals N_WEAK_DEF."""
    rust_archives: list[Path] = []
    seen_paths: set[Path] = set()

    def _consider_candidate(cand: str) -> None:
        s = cand.strip()
        if not s or s.startswith("-") or not s.endswith(".a"):
            return
        p = Path(s)
        if not p.is_file():
            return
        rp = p.resolve()
        if rp in seen_paths:
            return
        seen_paths.add(rp)
        try:
            raw = rp.read_bytes()
        except OSError:
            return
        if raw[:8] == b"!<arch>\n" and b"_rust_eh_personality" in raw:
            rust_archives.append(rp)

    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "-filelist" and idx + 1 < len(tokens):
            fl_p = Path(tokens[idx + 1])
            if fl_p.is_file():
                try:
                    for fl_ln in fl_p.read_text(encoding="utf-8", errors="ignore").splitlines():
                        _consider_candidate(fl_ln)
                except OSError:
                    pass
            idx += 2
            continue
        _consider_candidate(tok)
        idx += 1

    if len(rust_archives) < 2:
        return list(tokens)

    weakened_map: dict[Path, str] = {}
    for ar_p in rust_archives:
        weakened_map[ar_p] = str(_weaken_rust_staticlib_archive(ar_p, ctx))

    out: list[str] = []
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "-filelist" and idx + 1 < len(tokens):
            fl_p = Path(tokens[idx + 1])
            if fl_p.is_file():
                try:
                    fl_lines = fl_p.read_text(encoding="utf-8", errors="ignore").splitlines()
                    changed_fl = False
                    new_fl_lines: list[str] = []
                    for fl_ln in fl_lines:
                        s = fl_ln.strip()
                        if s.endswith(".a") and Path(s).is_file():
                            repl = weakened_map.get(Path(s).resolve())
                            if repl is not None:
                                new_fl_lines.append(repl)
                                changed_fl = True
                                continue
                        new_fl_lines.append(fl_ln)
                    if changed_fl:
                        fd, tmp_fl = tempfile.mkstemp(prefix="ld64-fl-rust-", suffix=".txt")
                        os.close(fd)
                        tmp_fl_p = Path(tmp_fl)
                        tmp_fl_p.write_text("\n".join(new_fl_lines) + "\n", encoding="utf-8")
                        ctx.temp_files.append(tmp_fl_p)
                        out.extend(["-filelist", str(tmp_fl_p)])
                        idx += 2
                        continue
                except OSError:
                    pass
            out.extend([tok, tokens[idx + 1]])
            idx += 2
            continue
        if tok.endswith(".a") and not tok.startswith("-"):
            p = Path(tok)
            if p.is_file():
                repl = weakened_map.get(p.resolve())
                if repl is not None:
                    out.append(repl)
                    idx += 1
                    continue
        out.append(tok)
        idx += 1
    return out


def _expand_xcframeworks_and_thin_fat_archives(
    tokens: Sequence[str],
    ctx: LinkerContext,
) -> list[str]:
    inspected = _collect_all_tokens_for_inspection(tokens)
    target_arch = _detect_target_arch(inspected)
    framework_dirs: list[Path] = []
    idx = 0
    while idx < len(inspected):
        tok = inspected[idx]
        if tok == "-F" and idx + 1 < len(inspected):
            framework_dirs.append(Path(inspected[idx + 1]))
            idx += 2
            continue
        if tok.startswith("-F") and len(tok) > 2:
            framework_dirs.append(Path(tok[2:]))
        idx += 1

    def _rewrite_seq(seq: Sequence[str], depth: int = 0) -> tuple[list[str], bool]:
        out_local: list[str] = []
        changed = False
        i = 0
        while i < len(seq):
            tok = seq[i]
            if tok.startswith("@") and len(tok) > 1 and depth < 8:
                rsp_p = Path(tok[1:])
                if rsp_p.is_file():
                    try:
                        inner_toks = _split_response_tokens(rsp_p.read_text(encoding="utf-8", errors="surrogateescape"))
                        new_inner, inner_changed = _rewrite_seq(inner_toks, depth + 1)
                        if inner_changed:
                            fd, tmp_rsp = tempfile.mkstemp(prefix="ld64-xcfw-rsp-", suffix=".rsp")
                            os.close(fd)
                            tmp_rsp_p = Path(tmp_rsp)
                            tmp_rsp_p.write_text("\n".join(_format_response_token(x) for x in new_inner) + "\n", encoding="utf-8", newline="\n")
                            ctx.temp_files.append(tmp_rsp_p)
                            out_local.append(f"@{tmp_rsp_p}")
                            changed = True
                            i += 1
                            continue
                    except OSError:
                        pass
                out_local.append(tok)
                i += 1
                continue
            if tok == "-xcframework" and i + 1 < len(seq):
                xcfw = Path(seq[i + 1])
                if xcfw.is_dir():
                    out_local.extend(_resolve_xcframework_linker_args(xcfw, ctx, target_arch))
                    changed = True
                else:
                    out_local.extend([tok, seq[i + 1]])
                i += 2
                continue
            if tok.endswith(".xcframework") and not tok.startswith("-") and Path(tok).is_dir():
                out_local.extend(_resolve_xcframework_linker_args(Path(tok), ctx, target_arch))
                changed = True
                i += 1
                continue
            if tok == "-framework" and i + 1 < len(seq):
                fw_name = seq[i + 1]
                replaced = False
                for fdir in framework_dirs:
                    cand_bin = fdir / f"{fw_name}.framework" / fw_name
                    if cand_bin.is_file():
                        thinned = _maybe_thin_static_archive(cand_bin, target_arch, ctx)
                        if thinned is not None:
                            out_local.append(str(thinned))
                            replaced = True
                            changed = True
                        break
                if not replaced:
                    out_local.extend([tok, fw_name])
                i += 2
                continue
            if tok.endswith(".a") and not tok.startswith("-") and Path(tok).is_file():
                thinned = _maybe_thin_static_archive(Path(tok), target_arch, ctx)
                if thinned is not None and Path(thinned) != Path(tok):
                    out_local.append(str(thinned))
                    changed = True
                else:
                    out_local.append(tok)
                i += 1
                continue
            out_local.append(tok)
            i += 1
        return out_local, changed

    res_tokens, _ = _rewrite_seq(tokens, 0)
    return res_tokens


def _promote_needed_frameworks_for_dead_strip(
    tokens: Sequence[str],
    ctx: LinkerContext,
) -> list[str]:
    """Promote `-framework WebKit` -> `-needed_framework WebKit` (inline & inside @rsp) when `-dead_strip_dylibs` is active."""

    def _rewrite_seq(seq: Sequence[str], depth: int = 0) -> tuple[list[str], bool]:
        out_local: list[str] = []
        changed = False
        prev: str | None = None
        i = 0
        while i < len(seq):
            tok = seq[i]
            if _is_response_file_arg(tok, prev) and depth < 16:
                rsp_p = Path(tok[1:])
                try:
                    inner_toks = _split_response_tokens(
                        rsp_p.read_text(encoding="utf-8", errors="surrogateescape")
                    )
                    new_inner, inner_changed = _rewrite_seq(inner_toks, depth + 1)
                    if inner_changed:
                        fd, tmp_rsp = tempfile.mkstemp(prefix="ld64-neededfw-rsp-", suffix=".rsp")
                        os.close(fd)
                        tmp_rsp_p = Path(tmp_rsp)
                        tmp_rsp_p.write_text(
                            "\n".join(_format_response_token(x) for x in new_inner) + "\n",
                            encoding="utf-8",
                            newline="\n",
                        )
                        ctx.temp_files.append(tmp_rsp_p)
                        out_local.append(f"@{tmp_rsp_p}")
                        changed = True
                        prev = tok
                        i += 1
                        continue
                except OSError:
                    pass
                out_local.append(tok)
                prev = tok
                i += 1
                continue
            if tok == "-framework" and i + 1 < len(seq) and seq[i + 1] in _DEAD_STRIP_PROTECTED_FRAMEWORKS:
                out_local.extend(["-needed_framework", seq[i + 1]])
                changed = True
                prev = seq[i + 1]
                i += 2
                continue
            out_local.append(tok)
            prev = tok
            i += 1
        return out_local, changed

    res_tokens, _ = _rewrite_seq(tokens, 0)
    return res_tokens


def build_linker_args(
    argv: Sequence[str],
    env: Mapping[str, str] | None = None,
    *,
    lld_probe: Mapping[str, Any] | None = None,
    ld64_cmd: Sequence[str] | str | Path | None = None,
) -> tuple[list[str], LinkerContext]:
    """Rewrite argv and append SDK/toolchain Swift lib paths and libclang_rt.osx.a."""
    ctx = build_context(argv, env=env)
    rewritten = rewrite_args_recursive(argv, ctx)

    # Relocatable object pre-linking (`ld -r`) and version/help probes must not receive library flags.
    if "-r" in rewritten or _is_probe_invocation(rewritten):
        return rewritten, ctx

    rewritten = _expand_xcframeworks_and_thin_fat_archives(rewritten, ctx)
    rewritten = _coalesce_duplicate_rust_staticlibs(rewritten, ctx)

    inspected = _collect_all_tokens_for_inspection(rewritten)
    sdk = ctx.sdk_for_platform()
    if sdk:
        sdk_clean = sdk.rstrip("/\\")
        sdk_usr_lib = f"{sdk_clean}/usr/lib"
        lib_flag = f"-L{sdk_usr_lib}"
        if lib_flag not in inspected:
            rewritten.append(lib_flag)

        sdk_swift_lib = Path(sdk) / "usr" / "lib" / "swift"
        if sdk_swift_lib.is_dir():
            sdk_swift_flag = f"-L{sdk_swift_lib}"
            if sdk_swift_flag not in inspected:
                rewritten.append(sdk_swift_flag)

        sdk_frameworks = f"{sdk_clean}/System/Library/Frameworks"
        fw_flag = f"-F{sdk_frameworks}"
        if fw_flag not in inspected:
            rewritten.append(fw_flag)

    swift_dir = ctx.swift_dir_for_platform()
    if swift_dir:
        swift_clean = swift_dir.rstrip("/\\")
        swift_flag = f"-L{swift_clean}"
        if swift_flag not in inspected:
            rewritten.append(swift_flag)

    # Also check sibling <toolchain>/lib/swift/<platform> when run inside staged apple-linux-toolchain/bin/ld.
    plat_leaf = (
        "iphonesimulator"
        if ctx.platform == "ios-simulator"
        else ("iphoneos" if ctx.platform == "ios" else "macosx")
    )
    tc_env = (os.environ if env is None else env).get("KONAN_APPLE_TOOLCHAIN", "").strip()
    tc_roots = [Path(tc_env)] if tc_env else []
    tc_roots.append(Path(__file__).resolve().parent.parent)
    for tc_root in tc_roots:
        tc_swift = tc_root / "lib" / "swift" / plat_leaf
        if tc_swift.is_dir():
            tc_swift_flag = f"-L{tc_swift}"
            if tc_swift_flag not in inspected and tc_swift_flag not in rewritten:
                rewritten.append(tc_swift_flag)
            break

    if ctx.platform == "macos" and ctx.clang_rt_osx:
        has_rt = any("libclang_rt.osx.a" in tok for tok in inspected)
        if not has_rt:
            rewritten.append(ctx.clang_rt_osx)
    elif ctx.platform == "ios" and ctx.clang_rt_ios:
        has_rt = any("libclang_rt.ios.a" in tok for tok in inspected)
        if not has_rt:
            rewritten.append(ctx.clang_rt_ios)
        if sdk:
            _compat56 = Path(sdk) / "usr" / "lib" / "swift" / "libswiftCompatibility56.a"
            if _compat56.is_file() and str(_compat56) not in rewritten:
                rewritten.append(str(_compat56))
    elif ctx.platform == "ios-simulator" and ctx.clang_rt_iossim:
        has_rt = any("libclang_rt.iossim.a" in tok for tok in inspected)
        if not has_rt:
            rewritten.append(ctx.clang_rt_iossim)

    if ctx.platform in ("ios", "ios-simulator"):
        _eff_env = os.environ if env is None else env
        if _eff_env.get("APPLE_CROSS_SKIP_SCENE_BRIDGE", "").strip() != "1":
            _non_exec_flags = frozenset({"-dylib", "-dynamiclib", "-bundle", "-r", "-preload", "-static", "-kext", "-dylinker"})
            _is_exec = not any(tok in _non_exec_flags for tok in inspected)
            if _is_exec:
                _links_uikit = False
                _links_swiftui = False
                _fw_flags = frozenset({"-framework", "-weak_framework", "-reexport_framework", "-upward_framework", "-needed_framework"})
                for _i, _tok in enumerate(inspected):
                    if _tok in _fw_flags and _i + 1 < len(inspected):
                        _fn = inspected[_i + 1]
                        if _fn == "UIKit":
                            _links_uikit = True
                        elif _fn == "SwiftUI":
                            _links_swiftui = True
                    elif "UIKit.framework/" in _tok or _tok.endswith("/UIKit.tbd"):
                        _links_uikit = True
                    elif "SwiftUI.framework/" in _tok or _tok.endswith("/SwiftUI.tbd"):
                        _links_swiftui = True
                if _links_uikit and not _links_swiftui:
                    _is_sim = ctx.platform == "ios-simulator"
                    _ekey = "APPLE_CROSS_IOSSIM_SCENE_BRIDGE_OBJ" if _is_sim else "APPLE_CROSS_IOS_SCENE_BRIDGE_OBJ"
                    _br_obj = _eff_env.get(_ekey, "").strip()
                    if not _br_obj:
                        _mc_bin = _eff_env.get("MACOS_CROSS_BIN", "").strip()
                        if _mc_bin:
                            _cand = Path(_mc_bin).parent / "ios-scene-bridge" / f"apple_cross_scene_bridge_{'iossim' if _is_sim else 'ios'}.o"
                            if _cand.is_file():
                                _br_obj = str(_cand)
                    if _br_obj and Path(_br_obj).is_file() and not any("apple_cross_scene_bridge" in t for t in inspected):
                        rewritten.extend([_br_obj, "-u", "_OBJC_CLASS_$___AppleCrossSceneBridgeDelegate"])

    if ctx.platform != "macos":
        _no_ds_modes = frozenset({"-r", "-static", "-preload", "-kext", "-dylinker", "-v", "-version_details"})
        if (
            not any(tok in _no_ds_modes for tok in inspected)
            and "-no_dead_strip_inits_and_terms" not in inspected
            and "-dead_strip_dylibs" not in inspected
        ):
            rewritten.append("-dead_strip_dylibs")

    if "-dead_strip_dylibs" in inspected or "-dead_strip_dylibs" in rewritten:
        rewritten = _promote_needed_frameworks_for_dead_strip(rewritten, ctx)

    inferred_pv = _infer_platform_version_from_legacy_flags(inspected, sdk)
    if inferred_pv is not None:
        rewritten = [*inferred_pv, *_strip_legacy_version_min_flags(rewritten)]
    elif "-platform_version" in inspected:
        rewritten = _strip_legacy_version_min_flags(rewritten)

    rewritten = deduplicate_linker_args(rewritten)
    rewritten = inject_ld64_parallel_flags(
        rewritten,
        probe=lld_probe,
        ld64_cmd=ld64_cmd,
        env=env,
    )

    return rewritten, ctx


def find_ld64_lld(
    env: Mapping[str, str] | None = None,
    *,
    preferred_versions: Sequence[str] = _LLVM_PREFERRED_VERSIONS,
    include_system_dirs: bool = True,
) -> str:
    """Locate native Linux ld64.lld via descending LLVM probe (21 -> 20 -> 19 -> 18 -> unversioned).

    Checks WSL-sanitized PATH for versioned `ld64.lld-<ver>` first, then standard
    `/usr/lib/llvm-<ver>/bin/ld64.lld` directories, then unversioned `ld64.lld`,
    skipping Windows .exe on WSL and preferring real LLVM over Swift's bundled ld64.lld.
    """
    environ = os.environ if env is None else env
    explicit = environ.get("LD64_LLD_BIN", "").strip()
    if explicit:
        return explicit

    swift_dir = _swift_bin_dir(environ)
    fallback_swift_lld: str | None = None

    def _is_in_swift_dir(path_str: str) -> bool:
        if swift_dir is None:
            return False
        try:
            return Path(path_str).resolve().parent == swift_dir
        except OSError:
            return Path(path_str).parent == swift_dir

    self_script = Path(__file__).resolve()

    def _is_wrapper_shim(path_str: str) -> bool:
        p = Path(path_str)
        try:
            if p.resolve() == self_script:
                return True
        except OSError:
            pass
        parent = p.parent
        if parent.name in ("ios-ld-bin", "swift-darwin-tools"):
            return True
        if (parent / ".ld64.lld-driver.py").is_file() or (parent / ".ld-driver.py").is_file():
            return True
        return False

    def _probe(candidate: str) -> str | None:
        nonlocal fallback_swift_lld
        found = which_linux_tool(candidate, environ=environ)
        if not found or _is_wrapper_shim(found):
            return None
        if _is_in_swift_dir(found):
            if fallback_swift_lld is None:
                fallback_swift_lld = found
            return None
        return found

    # 1. Check WSL-sanitized PATH for versioned ld64.lld-<ver> descending 21 -> 18.
    for ver in preferred_versions:
        hit = _probe(f"ld64.lld-{ver}")
        if hit:
            return hit

    # 2. Check standard Linux LLVM system directories (and Windows tool dirs) descending 21 -> 18.
    if include_system_dirs:
        for ver in preferred_versions:
            for candidate in (
                f"/usr/lib/llvm-{ver}/bin/ld64.lld",
                f"/usr/bin/ld64.lld-{ver}",
            ):
                hit = _probe(candidate)
                if hit:
                    return hit
        if os.name == "nt":
            try:
                from src.host_adapter import discover_windows_tools
            except ImportError:
                sibling_dir = str(Path(__file__).resolve().parent)
                if sibling_dir not in sys.path:
                    sys.path.insert(0, sibling_dir)
                from host_adapter import discover_windows_tools  # type: ignore[no-redef]
            win_ld = discover_windows_tools(environ).get("ld64.lld", "")
            if win_ld and not _is_wrapper_shim(win_ld) and not _is_in_swift_dir(win_ld):
                return win_ld

    # 3. Unversioned ld64.lld fallback on WSL-sanitized PATH.
    hit_unversioned = _probe("ld64.lld")
    if hit_unversioned:
        return hit_unversioned

    if fallback_swift_lld is not None:
        return fallback_swift_lld

    raise FileNotFoundError(
        "Unable to locate ld64.lld (probed LLVM 21 -> 20 -> 19 -> 18 -> unversioned) in PATH. "
        "Ensure lld (e.g. lld-21 / lld-18) is installed."
    )


def find_ld64_lld_command(
    env: Mapping[str, str] | None = None,
    *,
    preferred_versions: Sequence[str] = _LLVM_PREFERRED_VERSIONS,
    include_system_dirs: bool = True,
) -> list[str]:
    """Locate Darwin Mach-O LLD command (`[ld64.lld]` or multi-call `[lld(.exe), '-flavor', 'darwin']`)."""
    environ = os.environ if env is None else env
    try:
        return [
            find_ld64_lld(
                environ,
                preferred_versions=preferred_versions,
                include_system_dirs=include_system_dirs,
            )
        ]
    except FileNotFoundError:
        pass

    # Multi-call `lld -flavor darwin` fallback (standard on Win64 LLVM NSIS installers).
    for ver in preferred_versions:
        hit_lld = which_linux_tool(f"lld-{ver}", environ=environ)
        if hit_lld:
            return [hit_lld, "-flavor", "darwin"]

    if include_system_dirs and os.name == "nt":
        try:
            from src.host_adapter import discover_windows_tools
        except ImportError:
            sibling_dir = str(Path(__file__).resolve().parent)
            if sibling_dir not in sys.path:
                sys.path.insert(0, sibling_dir)
            from host_adapter import discover_windows_tools  # type: ignore[no-redef]
        win_lld = discover_windows_tools(environ).get("lld", "")
        if win_lld:
            return [win_lld, "-flavor", "darwin"]

    hit_plain_lld = which_linux_tool("lld", environ=environ)
    if hit_plain_lld:
        return [hit_plain_lld, "-flavor", "darwin"]

    raise FileNotFoundError(
        "Unable to locate ld64.lld or multi-call lld (-flavor darwin) in PATH. "
        "Ensure LLVM lld (e.g. lld-21 / lld-18 or winget install LLVM.LLVM) is installed."
    )


def main(argv: Sequence[str] | None = None) -> int:
    raw_args = list(sys.argv[1:] if argv is None else argv)
    rewritten, ctx = build_linker_args(raw_args)
    try:
        lld_cmd = find_ld64_lld_command()
        child_env = dict(os.environ)
        if "PATH" in child_env:
            child_env["PATH"] = sanitize_wsl_path(child_env["PATH"], environ=child_env)
        rewritten = inject_ld64_parallel_flags(rewritten, ld64_cmd=lld_cmd, env=child_env)
        raw_thresh = child_env.get("APPLE_CROSS_RSP_THRESHOLD", "").strip()
        threshold = int(raw_thresh) if raw_thresh.isdigit() else 24000
        est_len = sum(len(tok) + 3 for tok in [*lld_cmd, *rewritten])
        if rewritten and est_len > threshold:
            fd, tmp_rsp = tempfile.mkstemp(prefix="ld64-cmd-", suffix=".rsp")
            os.close(fd)
            rsp_file = Path(tmp_rsp)
            rsp_file.write_text(
                "\n".join(_format_response_token(tok) for tok in rewritten) + "\n",
                encoding="utf-8",
                newline="\n",
            )
            ctx.temp_files.append(rsp_file)
            final_cmd = [*lld_cmd, f"@{rsp_file}"]
        else:
            final_cmd = [*lld_cmd, *rewritten]
        completed = subprocess.run(final_cmd, env=child_env, check=False)
        return completed.returncode
    finally:
        ctx.cleanup()


if __name__ == "__main__":
    raise SystemExit(main())
