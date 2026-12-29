# SPDX-License-Identifier: Apache-2.0
"""Sixth Host: iOS/iPadOS `a-Shell` & HarmonyOS Phone WASI Cross-Compilation Driver.

Provides a zero-fork, zero-shell-shebang WebAssembly (WASI Preview 1) toolchain
orchestrator consuming streamlined LLVM/Clang/LLD `.wasm` binaries from
`ShintoKosei/llvm-apple-wasi` plus pure-Rust `apple-cross-core.wasm`:

- Environment detection (`is_ashell_environment()`, `detect_wasi_runtime()`).
- SHA-256-verified tool staging into `~/Library/bin/` (for iOS/iPadOS `a-Shell`
  local `WKWebView` Wasm JIT on port `8443`) or a configurable cache directory
  (for HarmonyOS phone `wasmtime` / `iwasm` fallback and POSIX/Windows WASI hosts).
- `ios_system`-safe scheduler (`AshellScheduler`): zero `#!/bin/sh`, zero
  `os.fork`, zero `ProcessPoolExecutor`, `lg2` git fallback, `os.path.realpath()`
  `/private/var/...` pure-LF `@args.rsp`, and hard `<= 2` concurrency cap for
  iOS Jetsam protection.
- Automatic **2-Step Compile/Link Split** (`split_compile_and_link_args()`,
  `compile_and_link_apple_wasi()`): splits mixed compile+link invocations into
  independent single-process WASI calls (`clang-apple.wasm -c` -> `.o`, then
  `ld64-lld.wasm` -> Mach-O) across all 5 Apple OS families (`macos`, `ios`,
  `tvos`, `watchos`, `xros`) plus Godot `.pck` / staticlib linking and F35
  `-needed_framework WebKit` preservation under `-dead_strip_dylibs`.
- `AShellRelayClient`: HTTPS port `8765` + `X-Token` remote automation client
  for live iPhone/iPad `a-Shell` workflows.
- Concise `python3 -m src.ashell_wasi_driver` CLI (8-SDK synth, C/C++/ObjC
  2-step build, bundle packing, pure-Rust `codesign`, pure-HTTPS TestFlight
  upload, and remote `a-Shell` relay).
"""

from __future__ import annotations

import argparse
import concurrent.futures
import dataclasses
import hashlib
import http.client
import json
import os
import posixpath
import re
import secrets
import shlex
import shutil
import ssl
import string
import subprocess
import sys
import tarfile
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

_ORIG_URLOPEN = urllib.request.urlopen

from src.common import (
    DEFAULT_USER_AGENT,
    download_file,
    get_work_dir,
    log_error,
    log_info,
    log_warn,
    mask_secret,
    redact_url,
    run_cmd,
    tar_extractall_compat,
    validate_https_url,
)

_ORIG_RUN_CMD = run_cmd

DEFAULT_WASI_TOOL_REPO = "ShintoKosei/llvm-apple-wasi"
DEFAULT_WASI_RELEASE_TAG = "latest"
ASHELL_DEFAULT_WASM_JIT_PORT = 8443
ASHELL_WASM_JIT_TIMEOUT_SECONDS = 30
ASHELL_DEFAULT_RELAY_PORT = 8765
ASHELL_DEFAULT_RELAY_BIND = "127.0.0.1"
ASHELL_RELAY_SNI_HOST = "relay.local"
ASHELL_RELAY_MAX_BODY_BYTES = 8 * 1024 * 1024
ASHELL_RELAY_DEFAULT_TOKEN_LEN = 48
_ASHELL_RELAY_TOKEN_ALPHABET = string.ascii_letters + string.digits + "-_"
ASHELL_WASM_ENGINES: tuple[str, ...] = ("auto", "wasm", "wasmkit")
ASHELL_MAX_CONCURRENCY = 2
WASI_RSP_THRESHOLD_CHARS = 6000
WASM_MAGIC = b"\x00asm"

_ASHELL_WASMKIT_FALLBACK_LOCK = threading.Lock()
_ASHELL_WASMKIT_FALLBACK_ACTIVE = False
_WEBKIT_JIT_ERROR_MARKERS: tuple[str, ...] = (
    "jit",
    "webcontent",
    "wkwebview",
    "sandbox",
    "operation not permitted",
    "port 8443",
    "not found",
    "no such file",
    "cannot execute",
    "failed to load wasm",
    "wasm unavailable",
    "unsupported",
    "timed out",
    "timeout",
)

WASI_TOOL_ARTIFACTS: tuple[str, ...] = (
    "clang-apple.wasm",
    "ld64-lld.wasm",
    "llvm-ar.wasm",
    "llvm-lipo.wasm",
    "llvm-strip.wasm",
    "clang-resource-headers.tar.gz",
)
OPTIONAL_CORE_WASM_ARTIFACT = "apple-cross-core.wasm"
SHA256SUMS_FILENAME = "SHA256SUMS.txt"

_SOURCE_EXTENSIONS: frozenset[str] = frozenset(
    {".c", ".cc", ".cpp", ".cxx", ".m", ".mm", ".s", ".asm"}
)
_OBJ_OR_LIB_EXTENSIONS: frozenset[str] = frozenset(
    {".o", ".obj", ".a", ".tbd", ".dylib"}
)
_DEAD_STRIP_PROTECTED_FRAMEWORKS: frozenset[str] = frozenset({"WebKit"})

# All 5 Apple OS families + simulator variants -> (target_os_prefix, lld_platform, default_arch, default_min_ver)
APPLE_OS_FAMILY_SPECS: dict[str, tuple[str, str, str, str]] = {
    "macos": ("macosx", "macos", "arm64", "13.0"),
    "macosx": ("macosx", "macos", "arm64", "13.0"),
    "darwin": ("macosx", "macos", "arm64", "13.0"),
    "ios": ("ios", "ios", "arm64", "16.0"),
    "iphoneos": ("ios", "ios", "arm64", "16.0"),
    "ios-simulator": ("ios-simulator", "ios-simulator", "arm64", "16.0"),
    "iphonesimulator": ("ios-simulator", "ios-simulator", "arm64", "16.0"),
    "tvos": ("tvos", "tvos", "arm64", "16.0"),
    "appletvos": ("tvos", "tvos", "arm64", "16.0"),
    "tvos-simulator": ("tvos-simulator", "tvos-simulator", "arm64", "16.0"),
    "watchos": ("watchos", "watchos", "arm64_32", "9.0"),
    "watchos-simulator": ("watchos-simulator", "watchos-simulator", "arm64", "9.0"),
    "xros": ("xros", "xros", "arm64", "2.0"),
    "visionos": ("xros", "xros", "arm64", "2.0"),
    "xros-simulator": ("xros-simulator", "xros-simulator", "arm64", "2.0"),
}

_TWO_TOKEN_COMPILE_FLAGS: frozenset[str] = frozenset(
    {
        "-I",
        "-F",
        "-isystem",
        "-iquote",
        "-idirafter",
        "-isysroot",
        "-include",
        "-include-pch",
        "-D",
        "-U",
        "-x",
        "-target",
        "-arch",
        "-resource-dir",
        "-mcpu",
        "-mtune",
        "-iframework",
    }
)
_TWO_TOKEN_LINK_FLAGS: frozenset[str] = frozenset(
    {
        "-L",
        "-l",
        "-F",
        "-framework",
        "-weak_framework",
        "-needed_framework",
        "-reexport_framework",
        "-rpath",
        "-install_name",
        "-e",
        "-entry",
        "-syslibroot",
        "-force_load",
        "-exported_symbols_list",
        "-unexported_symbols_list",
        "-filelist",
        "-entitlements",
        "-segalign",
        "-sectcreate",
    }
)


class AshellWasiError(RuntimeError):
    """Raised when `a-Shell` / WASI tool staging, compilation, linking, or relay fails."""


@dataclasses.dataclass(frozen=True)
class WasiRuntimeInfo:
    """Detected WASI execution runtime and host constraints."""

    is_ashell: bool
    runtime_kind: str  # "ashell-webview" | "ashell-wasmkit" | "wasmtime" | "iwasm" | "none"
    runtime_bin: Path | None
    tools_dir: Path
    max_concurrency: int
    git_command: str
    wasm_jit_port: int = ASHELL_DEFAULT_WASM_JIT_PORT
    relay_port: int = ASHELL_DEFAULT_RELAY_PORT
    ashell_wasm_engine: str = "auto"


@dataclasses.dataclass(frozen=True)
class WasiToolchainPaths:
    """Staged and SHA-256-verified `.wasm` toolchain artifacts."""

    tools_dir: Path
    clang_wasm: Path
    ld64_lld_wasm: Path
    llvm_ar_wasm: Path
    llvm_lipo_wasm: Path
    llvm_strip_wasm: Path
    clang_resource_dir: Path
    apple_cross_core_wasm: Path | None = None
    sha256sums: Mapping[str, str] = dataclasses.field(default_factory=dict)


@dataclasses.dataclass(frozen=True)
class WasiCompileJob:
    """Single-process `clang-apple.wasm -c` compilation unit."""

    source_file: Path
    output_obj: Path
    args: tuple[str, ...]
    language: str = ""


@dataclasses.dataclass(frozen=True)
class WasiLinkJob:
    """Single-process `ld64-lld.wasm` Mach-O link step."""

    output_binary: Path
    args: tuple[str, ...]
    platform: str
    arch: str
    min_os_version: str
    sdk_version: str


@dataclasses.dataclass(frozen=True)
class TwoStepBuildPlan:
    """Fork-free 2-step compile/link split plan for WASI Preview 1."""

    compile_jobs: tuple[WasiCompileJob, ...]
    link_job: WasiLinkJob | None
    target_os: str
    arch: str
    min_os_version: str
    sdk_root: Path | None


# ---------------------------------------------------------------------------
# Environment Detection (`a-Shell` iOS/iPadOS + `wasmtime` / `iwasm`)
# ---------------------------------------------------------------------------


def is_ashell_environment(
    environ: Mapping[str, str] | None = None,
    *,
    platform_override: str | None = None,
    home_dir: str | Path | None = None,
) -> bool:
    """Return True when running inside iOS/iPadOS `a-Shell` (`ios_system`)."""
    env = os.environ if environ is None else environ
    override = env.get("APPLE_CROSS_HOST_OVERRIDE", "").strip().lower()
    if override:
        return override in ("ios-ashell", "ios-ashell-wasi", "ashell", "ios")

    if env.get("APPLE_CROSS_ASHELL", "").strip().lower() in ("1", "true", "yes", "on"):
        return True

    plat = (sys.platform if platform_override is None else platform_override).strip().lower()
    if plat == "ios":
        return True

    if env.get("ASHELL_ENV", "").strip() or env.get("ASHELL_VERSION", "").strip():
        return True

    if "wasm32-wasip1" in env.get("CCC_OVERRIDE_OPTIONS", ""):
        return True

    for path_key in ("HOME", "PWD", "TMPDIR"):
        if "/Containers/Data/Application/" in env.get(path_key, ""):
            return True

    if env.get("APP_SANDBOX_CONTAINER_ID", "").strip():
        # iOS app sandbox container (`a-Shell` sets APP_SANDBOX_CONTAINER_ID + Library/bin or IOS_SYSTEM)
        if env.get("IOS_SYSTEM", "").strip() or env.get("PYTHONHOME", "").find("a-Shell") >= 0:
            return True
        home = Path(home_dir) if home_dir is not None else Path.home()
        if (home / "Library" / "bin").is_dir() and plat in ("darwin", "ios"):
            return True

    return False


def sanitize_ashell_wasi_env(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return a clean subprocess env with `CCC_OVERRIDE_OPTIONS` stripped (ASHELL-ENV-03).

    `a-Shell 2.4.2` injects `CCC_OVERRIDE_OPTIONS=#^--target=wasm32-wasip1 ...` by default,
    which overrides target triples and breaks `clang-apple.wasm` Apple cross-compilation.
    """
    clean = dict(os.environ if environ is None else environ)
    clean.pop("CCC_OVERRIDE_OPTIONS", None)
    return clean


def resolve_git_command(
    environ: Mapping[str, str] | None = None,
    *,
    is_ashell: bool | None = None,
    which_fn: Callable[[str], str | None] | None = None,
) -> str:
    """Return `lg2` (a-Shell built-in libgit2) on `a-Shell` or when `git` is absent."""
    finder = shutil.which if which_fn is None else which_fn
    ashell = is_ashell_environment(environ) if is_ashell is None else is_ashell
    if ashell:
        if finder("lg2"):
            return "lg2"
        if finder("git"):
            return "git"
        return "lg2"
    if finder("git"):
        return "git"
    if finder("lg2"):
        return "lg2"
    return "git"


def default_ashell_library_bin(home_dir: str | Path | None = None) -> Path:
    """Return `~/Library/bin` used by `a-Shell` `WKWebView` Wasm JIT."""
    base = Path(home_dir) if home_dir is not None else Path.home()
    return base / "Library" / "bin"


def reset_ashell_engine_cache() -> None:
    """Reset process-wide `wasm` -> `wasmkit` fallback state (primarily for unit tests)."""
    global _ASHELL_WASMKIT_FALLBACK_ACTIVE
    with _ASHELL_WASMKIT_FALLBACK_LOCK:
        _ASHELL_WASMKIT_FALLBACK_ACTIVE = False


def resolve_ashell_wasm_engine(
    environ: Mapping[str, str] | None = None,
    *,
    which_fn: Callable[[str], str | None] | None = None,
    probe_runner: Callable[[Sequence[str]], subprocess.CompletedProcess[str]] | None = None,
) -> str:
    """Resolve `a-Shell` Wasm engine preference (`wasm` WebKit JIT vs built-in `wasmkit`).

    Honors explicit `ASHELL_WASI_ENGINE` (`wasm` | `wasmkit` | `auto`). Under `auto`,
    prefers WebKit JIT (`wasm`) and seamlessly switches to `wasmkit` (`WasmKitCommand`)
    when a prior fallback occurred, WebKit JIT is unavailable/unsupported, or `probe_runner`
    reports a WebContent JIT failure.
    """
    global _ASHELL_WASMKIT_FALLBACK_ACTIVE
    env = os.environ if environ is None else environ
    raw = env.get("ASHELL_WASI_ENGINE", "").strip().lower()
    if raw in ("wasmkit", "wasmkitcommand", "native-wasmkit"):
        return "wasmkit"
    if raw in ("wasm", "webkit", "webview", "jit"):
        return "wasm"

    with _ASHELL_WASMKIT_FALLBACK_LOCK:
        if _ASHELL_WASMKIT_FALLBACK_ACTIVE:
            return "wasmkit"

    finder = shutil.which if which_fn is None else which_fn
    if probe_runner is not None:
        try:
            proc = probe_runner(["wasm", "--version"])
            combined = f"{proc.stdout or ''}\n{proc.stderr or ''}".lower()
            if proc.returncode != 0 or any(m in combined for m in _WEBKIT_JIT_ERROR_MARKERS):
                with _ASHELL_WASMKIT_FALLBACK_LOCK:
                    _ASHELL_WASMKIT_FALLBACK_ACTIVE = True
                return "wasmkit"
            return "wasm"
        except subprocess.TimeoutExpired:
            with _ASHELL_WASMKIT_FALLBACK_LOCK:
                _ASHELL_WASMKIT_FALLBACK_ACTIVE = True
            return "wasmkit"
        except Exception:
            with _ASHELL_WASMKIT_FALLBACK_LOCK:
                _ASHELL_WASMKIT_FALLBACK_ACTIVE = True
            return "wasmkit"

    has_wasm = bool(finder("wasm"))
    has_wasmkit = bool(finder("wasmkit"))
    if not has_wasm and has_wasmkit:
        return "wasmkit"
    return "auto"


def detect_wasi_runtime(
    environ: Mapping[str, str] | None = None,
    *,
    platform_override: str | None = None,
    home_dir: str | Path | None = None,
    cache_dir: str | Path | None = None,
    which_fn: Callable[[str], str | None] | None = None,
    probe_runner: Callable[[Sequence[str]], subprocess.CompletedProcess[str]] | None = None,
) -> WasiRuntimeInfo:
    """Detect the active WASI execution runtime (`a-Shell` WebKit/`wasmkit`, `wasmtime`, or `iwasm`)."""
    env = os.environ if environ is None else environ
    finder = shutil.which if which_fn is None else which_fn
    ashell = is_ashell_environment(env, platform_override=platform_override, home_dir=home_dir)
    git_cmd = resolve_git_command(env, is_ashell=ashell, which_fn=finder)

    if ashell:
        tools_dir = (
            Path(cache_dir)
            if cache_dir is not None and str(cache_dir).strip()
            else default_ashell_library_bin(home_dir)
        )
        engine = resolve_ashell_wasm_engine(env, which_fn=finder, probe_runner=probe_runner)
        rt_kind = "ashell-wasmkit" if engine == "wasmkit" else "ashell-webview"
        return WasiRuntimeInfo(
            is_ashell=True,
            runtime_kind=rt_kind,
            runtime_bin=None,
            tools_dir=tools_dir,
            max_concurrency=ASHELL_MAX_CONCURRENCY,
            git_command=git_cmd,
            wasm_jit_port=int(env.get("ASHELL_WASM_PORT", str(ASHELL_DEFAULT_WASM_JIT_PORT))),
            relay_port=int(env.get("ASHELL_RELAY_PORT", str(ASHELL_DEFAULT_RELAY_PORT))),
            ashell_wasm_engine=engine,
        )

    # Check explicit overrides first, then PATH (`wasmtime` preferred over `iwasm`)
    explicit_rt = env.get("APPLE_CROSS_WASI_RUNTIME", "").strip()
    runtime_kind = "none"
    runtime_bin: Path | None = None
    if explicit_rt:
        p = Path(explicit_rt)
        name_l = p.stem.lower()
        runtime_bin = p
        runtime_kind = "iwasm" if "iwasm" in name_l else "wasmtime"
    else:
        for cand_name in ("wasmtime", "iwasm"):
            hit = finder(cand_name)
            if hit:
                runtime_kind = cand_name
                runtime_bin = Path(hit)
                break

    if cache_dir is not None and str(cache_dir).strip():
        tools_dir = Path(cache_dir)
    else:
        home = Path(home_dir) if home_dir is not None else Path.home()
        tools_dir = home / ".cache" / "apple-cross" / "llvm-apple-wasi"

    return WasiRuntimeInfo(
        is_ashell=False,
        runtime_kind=runtime_kind,
        runtime_bin=runtime_bin,
        tools_dir=tools_dir,
        max_concurrency=ASHELL_MAX_CONCURRENCY,
        git_command=git_cmd,
    )


# ---------------------------------------------------------------------------
# Path Normalization, Pure-LF `@args.rsp`, and Zero-Fork Scheduler (`ios_system`)
# ---------------------------------------------------------------------------


def normalize_ashell_path(path: str | Path, *, force_posix: bool = False) -> str:
    """Resolve symlinks via `os.path.realpath()` (mapping `/var/...` -> `/private/var/...` on iOS)."""
    raw = str(path)
    if not raw:
        return ""
    if os.name == "nt" and not force_posix:
        return str(Path(os.path.realpath(raw)))
    # On POSIX/iOS, os.path.realpath() canonicalizes /var -> /private/var; preserve
    # explicit /private/var prefix when running simulated iOS paths on Linux tests.
    resolved = os.path.realpath(raw) if os.path.exists(raw) else raw
    resolved = resolved.replace("\\", "/")
    if resolved.startswith("/var/mobile/") or resolved.startswith("/var/containers/"):
        resolved = "/private" + resolved
    return resolved


def write_pure_lf_rsp(args: Sequence[str], rsp_path: str | Path) -> Path:
    """Write a pure-LF (`\\n`) `@args.rsp` response file safe for `ios_system` and `ld64.lld`."""
    dest = Path(rsp_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    for tok in args:
        s = str(tok)
        if not s or any(ch.isspace() or ch in ('"', "'", "\\") for ch in s):
            escaped = s.replace("\\", "\\\\").replace('"', '\\"')
            lines.append(f'"{escaped}"')
        else:
            lines.append(s)
    payload = ("\n".join(lines) + ("\n" if lines else "")).encode("utf-8")
    dest.write_bytes(payload)
    return dest


class AshellScheduler:
    """Thread-only (`ios_system`-safe) task scheduler with strict `<= 2` Jetsam concurrency cap.

    Never uses `os.fork`, `ProcessPoolExecutor`, or `#!/bin/sh` wrapper scripts.
    """

    def __init__(self, *, max_workers: int = ASHELL_MAX_CONCURRENCY, is_ashell: bool = True) -> None:
        cap = ASHELL_MAX_CONCURRENCY if is_ashell else max(1, min(max_workers, ASHELL_MAX_CONCURRENCY))
        eff = max(1, min(int(max_workers), cap))
        self.max_workers = eff
        self._sem = threading.Semaphore(eff)
        self._active = 0
        self.peak_active = 0
        self._lock = threading.Lock()

    def map_ordered(self, fn: Callable[[Any], Any], items: Sequence[Any]) -> list[Any]:
        """Run `fn(item)` across `items` preserving input order without ever exceeding `max_workers`."""
        seq = list(items)
        if not seq:
            return []
        if self.max_workers == 1 or len(seq) == 1:
            results = []
            for item in seq:
                with self._sem:
                    with self._lock:
                        self._active += 1
                        if self._active > self.peak_active:
                            self.peak_active = self._active
                    try:
                        results.append(fn(item))
                    finally:
                        with self._lock:
                            self._active -= 1
            return results

        def _guarded(idx: int, val: Any) -> tuple[int, Any]:
            with self._sem:
                with self._lock:
                    self._active += 1
                    if self._active > self.peak_active:
                        self.peak_active = self._active
                try:
                    return idx, fn(val)
                finally:
                    with self._lock:
                        self._active -= 1

        indexed: list[tuple[int, Any]] = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=self.max_workers) as pool:
            futs = [pool.submit(_guarded, i, v) for i, v in enumerate(seq)]
            for fut in concurrent.futures.as_completed(futs):
                indexed.append(fut.result())
        indexed.sort(key=lambda pair: pair[0])
        return [res for _, res in indexed]


# ---------------------------------------------------------------------------
# Tool Fetcher (`ShintoKosei/llvm-apple-wasi` Releases + SHA-256 Verification)
# ---------------------------------------------------------------------------


def verify_file_sha256(path: str | Path, expected_sha256: str) -> str:
    """Compute SHA-256 of `path` and raise `AshellWasiError` if it mismatches `expected_sha256`."""
    fp = Path(path)
    if not fp.is_file():
        raise AshellWasiError(f"File missing for SHA-256 verification: {fp}")
    h = hashlib.sha256()
    with open(fp, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    actual = h.hexdigest().lower()
    expected = expected_sha256.strip().lower()
    if expected and actual != expected:
        raise AshellWasiError(
            f"SHA-256 mismatch for {fp.name}: expected {expected}, got {actual}"
        )
    return actual


def parse_sha256sums(text: str) -> dict[str, str]:
    """Parse standard `SHA256SUMS.txt` lines (`<64-hex>  <filename>`) into `{filename: sha256}`."""
    mapping: dict[str, str] = {}
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        m = re.match(r"^([0-9a-fA-F]{64})\s+\*?(.+)$", s)
        if m:
            fname = Path(m.group(2).strip()).name
            mapping[fname] = m.group(1).lower()
    return mapping


def build_wasi_release_urls(
    *,
    repo: str = DEFAULT_WASI_TOOL_REPO,
    release_tag: str = DEFAULT_WASI_RELEASE_TAG,
    include_core: bool = True,
) -> dict[str, str]:
    """Construct strict HTTPS GitHub Release download URLs for `llvm-apple-wasi` artifacts."""
    clean_repo = repo.strip().strip("/")
    if "/" not in clean_repo:
        raise ValueError(f"Invalid GitHub repository slug: {repo!r}")
    tag = release_tag.strip() or DEFAULT_WASI_RELEASE_TAG
    if tag.lower() == "latest":
        base = f"https://github.com/{clean_repo}/releases/latest/download"
    else:
        base = f"https://github.com/{clean_repo}/releases/download/{tag}"

    names: list[str] = [SHA256SUMS_FILENAME, *WASI_TOOL_ARTIFACTS]
    if include_core:
        names.append(OPTIONAL_CORE_WASM_ARTIFACT)

    urls: dict[str, str] = {}
    for name in names:
        url = f"{base}/{name}"
        validate_https_url(url, f"wasi-artifact-{name}")
        urls[name] = url
    return urls


def _extract_tar_zero_symlink(archive_path: Path, dest_dir: Path) -> None:
    """Safely extract `.tar.gz` resource headers without path traversal or NTFS symlinks."""
    dest = dest_dir.resolve()
    dest.mkdir(parents=True, exist_ok=True)
    deferred_links: list[tuple[Path, str]] = []
    with tarfile.open(archive_path, "r:*") as tf:
        safe_members: list[tarfile.TarInfo] = []
        for member in tf.getmembers():
            raw_name = member.name.replace("\\", "/")
            if raw_name in (".", "./"):
                continue
            if raw_name.startswith("/") or ".." in Path(raw_name).parts:
                raise AshellWasiError(f"Unsafe tar member path in {archive_path.name}: {member.name!r}")
            rel = raw_name
            while rel.startswith("./"):
                rel = rel[2:]
            if not rel:
                continue
            target = (dest / rel).resolve()
            if dest not in target.parents and target != dest:
                raise AshellWasiError(f"Tar member escaped destination: {member.name!r}")
            if member.issym() or member.islnk():
                deferred_links.append((target, member.linkname))
                continue
            safe_members.append(member)
        tar_extractall_compat(tf, dest, members=safe_members)

    for link_path, link_target in deferred_links:
        src = (link_path.parent / link_target).resolve()
        if dest not in src.parents and src != dest:
            continue
        link_path.parent.mkdir(parents=True, exist_ok=True)
        if src.is_dir():
            shutil.copytree(src, link_path, symlinks=False, dirs_exist_ok=True)
        elif src.is_file():
            shutil.copy2(src, link_path)


def _validate_wasm_magic(path: Path) -> None:
    head = path.read_bytes()[:4]
    if head != WASM_MAGIC:
        raise AshellWasiError(f"Invalid WebAssembly magic in {path} (got {head!r}, expected {WASM_MAGIC!r})")


def fetch_llvm_apple_wasi_tools(
    *,
    dest_dir: str | Path | None = None,
    repo: str = DEFAULT_WASI_TOOL_REPO,
    release_tag: str = DEFAULT_WASI_RELEASE_TAG,
    expected_sha256s: Mapping[str, str] | None = None,
    local_dist_dir: str | Path | None = None,
    local_core_wasm: str | Path | None = None,
    require_core_wasm: bool = False,
    home_dir: str | Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> WasiToolchainPaths:
    """Download, SHA-256 verify, and stage `llvm-apple-wasi` + `apple-cross-core.wasm`.

    Defaults to `~/Library/bin` when running in iOS/iPadOS `a-Shell` so `a-Shell`
    exposes each `.wasm` directly to its `WKWebView` Wasm JIT.
    """
    runtime = detect_wasi_runtime(environ, home_dir=home_dir, cache_dir=dest_dir)
    tools_dir = Path(os.path.abspath(str(dest_dir))) if dest_dir else runtime.tools_dir
    tools_dir.mkdir(parents=True, exist_ok=True)

    local_dir = Path(os.path.abspath(str(local_dist_dir))) if local_dist_dir else None
    urls = build_wasi_release_urls(repo=repo, release_tag=release_tag, include_core=True)

    sha_map: dict[str, str] = {}
    if expected_sha256s:
        sha_map.update({k: v.strip().lower() for k, v in expected_sha256s.items() if v.strip()})

    # Load SHA256SUMS.txt from local dist or Release if not completely supplied
    sums_dest = tools_dir / SHA256SUMS_FILENAME
    if local_dir is not None and (local_dir / SHA256SUMS_FILENAME).is_file():
        shutil.copy2(local_dir / SHA256SUMS_FILENAME, sums_dest)
        for k, v in parse_sha256sums(sums_dest.read_text(encoding="utf-8")).items():
            sha_map.setdefault(k, v)
    elif not sha_map:
        try:
            download_file(urls[SHA256SUMS_FILENAME], sums_dest)
            for k, v in parse_sha256sums(sums_dest.read_text(encoding="utf-8")).items():
                sha_map.setdefault(k, v)
        except Exception as exc:
            if local_dir is None:
                raise AshellWasiError(
                    f"Failed to download {SHA256SUMS_FILENAME} from {redact_url(urls[SHA256SUMS_FILENAME])}: {exc}"
                ) from exc

    def _stage_one(name: str, *, required: bool) -> Path | None:
        dest = tools_dir / name
        exp_sha = sha_map.get(name, "")
        if dest.is_file():
            if not exp_sha:
                if name.endswith(".wasm"):
                    _validate_wasm_magic(dest)
                return dest
            try:
                verify_file_sha256(dest, exp_sha)
                if name.endswith(".wasm"):
                    _validate_wasm_magic(dest)
                return dest
            except AshellWasiError:
                dest.unlink(missing_ok=True)

        if local_dir is not None:
            local_cand = local_dir / name
            if local_cand.is_file():
                if exp_sha:
                    verify_file_sha256(local_cand, exp_sha)
                shutil.copy2(local_cand, dest)
                if name.endswith(".wasm"):
                    _validate_wasm_magic(dest)
                return dest
            if not required:
                return None
            raise AshellWasiError(f"Required WASI artifact missing in local_dist_dir: {local_cand}")

        try:
            log_info(f"Downloading {name} -> {dest}")
            download_file(urls[name], dest, expected_sha256=exp_sha)
            if exp_sha:
                verify_file_sha256(dest, exp_sha)
            if name.endswith(".wasm"):
                _validate_wasm_magic(dest)
            return dest
        except Exception as exc:
            dest.unlink(missing_ok=True)
            if not required:
                log_warn(f"Optional WASI artifact {name} unavailable: {exc}")
                return None
            raise AshellWasiError(f"Failed to stage {name}: {exc}") from exc

    clang_wasm = _stage_one("clang-apple.wasm", required=True)
    ld64_lld_wasm = _stage_one("ld64-lld.wasm", required=True)
    llvm_ar_wasm = _stage_one("llvm-ar.wasm", required=True)
    llvm_lipo_wasm = _stage_one("llvm-lipo.wasm", required=True)
    llvm_strip_wasm = _stage_one("llvm-strip.wasm", required=True)
    headers_tar = _stage_one("clang-resource-headers.tar.gz", required=True)
    assert clang_wasm and ld64_lld_wasm and llvm_ar_wasm and llvm_lipo_wasm and llvm_strip_wasm and headers_tar

    # Unpack Clang builtin resource headers with zero symlinks
    res_dir = tools_dir / "clang-resource"
    marker = res_dir / ".extracted.sha256"
    tar_sha = verify_file_sha256(headers_tar, sha_map.get("clang-resource-headers.tar.gz", ""))
    if not (marker.is_file() and marker.read_text(encoding="utf-8").strip() == tar_sha and (res_dir / "include").is_dir()):
        if res_dir.exists():
            shutil.rmtree(res_dir)
        _extract_tar_zero_symlink(headers_tar, res_dir)
        marker.write_text(tar_sha + "\n", encoding="utf-8")

    # Stage optional/required apple-cross-core.wasm
    core_wasm: Path | None = None
    if local_core_wasm and str(local_core_wasm).strip():
        src_core = Path(os.path.abspath(str(local_core_wasm)))
        if not src_core.is_file():
            raise AshellWasiError(f"Explicit apple-cross-core.wasm not found: {src_core}")
        _validate_wasm_magic(src_core)
        dest_core = tools_dir / OPTIONAL_CORE_WASM_ARTIFACT
        if src_core.resolve() != dest_core.resolve():
            shutil.copy2(src_core, dest_core)
        core_wasm = dest_core
    else:
        core_wasm = _stage_one(OPTIONAL_CORE_WASM_ARTIFACT, required=require_core_wasm)

    return WasiToolchainPaths(
        tools_dir=tools_dir,
        clang_wasm=clang_wasm,
        ld64_lld_wasm=ld64_lld_wasm,
        llvm_ar_wasm=llvm_ar_wasm,
        llvm_lipo_wasm=llvm_lipo_wasm,
        llvm_strip_wasm=llvm_strip_wasm,
        clang_resource_dir=res_dir,
        apple_cross_core_wasm=core_wasm,
        sha256sums=sha_map,
    )


# ---------------------------------------------------------------------------
# WASI Runtime Invocation Builder (`a-Shell` / `wasmtime` / `iwasm`)
# ---------------------------------------------------------------------------


def _to_wasi_guest_path(host_path: str) -> str:
    """Convert a Windows drive path (`C:\\a\\b`) to a WASI POSIX guest path (`/c/a/b`); leave POSIX unchanged."""
    if len(host_path) >= 2 and host_path[1] == ":" and host_path[0].isalpha():
        drive = host_path[0].lower()
        rest = host_path[2:].replace("\\", "/").lstrip("/")
        return f"/{drive}/{rest}" if rest else f"/{drive}"
    return host_path.replace("\\", "/") if "\\" in host_path else host_path


def _rewrite_arg_for_wasi_guest(arg: str, mapped_prefixes: Sequence[tuple[str, str]]) -> str:
    """Rewrite host paths in `arg` (including `@rsp` or `-I/-F/-L/-o` prefixes) to WASI guest POSIX paths."""
    if not mapped_prefixes:
        return arg
    for flag_prefix in ("@", "-I", "-F", "-L", "-o", "--target=", "--input=", "--output="):
        if arg.startswith(flag_prefix) and len(arg) > len(flag_prefix):
            tail = arg[len(flag_prefix) :]
            rewritten = _rewrite_arg_for_wasi_guest(tail, mapped_prefixes)
            if rewritten != tail:
                return flag_prefix + rewritten
    norm_arg = arg.replace("\\", "/")
    norm_cmp = norm_arg.lower() if os.name == "nt" else norm_arg
    for host_norm, guest_root in mapped_prefixes:
        host_cmp = host_norm.lower() if os.name == "nt" else host_norm
        if norm_cmp == host_cmp:
            return guest_root
        prefix_slash = host_cmp.rstrip("/") + "/"
        if norm_cmp.startswith(prefix_slash):
            suffix = norm_arg[len(prefix_slash) :]
            return guest_root.rstrip("/") + "/" + suffix
    return arg


def build_wasi_invocation(
    wasm_path: str | Path,
    tool_args: Sequence[str],
    *,
    runtime: WasiRuntimeInfo,
    map_dirs: Sequence[str | Path] = (),
    argv0: str = "",
    rsp_dir: Path | None = None,
    rsp_threshold: int = WASI_RSP_THRESHOLD_CHARS,
) -> list[str]:
    """Build a direct, zero-shell-shebang WASI CLI invocation with optional pure-LF `@args.rsp`."""
    wasm_p = Path(wasm_path)
    effective_args = [str(a) for a in tool_args]

    # Build deduplicated host->guest directory mappings (converting Windows C:\... -> /c/...)
    dir_pairs: list[tuple[str, str]] = []
    rewrite_prefixes: list[tuple[str, str]] = []
    seen_dirs: set[str] = set()
    all_map_dirs = list(map_dirs)
    if rsp_dir is not None:
        all_map_dirs.append(rsp_dir)
    for d in all_map_dirs:
        norm = normalize_ashell_path(d)
        if not norm:
            continue
        guest = _to_wasi_guest_path(norm)
        key = norm.lower() if os.name == "nt" else norm
        if key not in seen_dirs:
            seen_dirs.add(key)
            dir_pairs.append((norm, guest))
            if guest != norm:
                rewrite_prefixes.append((norm.replace("\\", "/"), guest))
    # Sort longest host prefix first so nested directories rewrite accurately
    rewrite_prefixes.sort(key=lambda pair: len(pair[0]), reverse=True)

    if runtime.runtime_kind in ("wasmtime", "iwasm") and rewrite_prefixes:
        effective_args = [_rewrite_arg_for_wasi_guest(a, rewrite_prefixes) for a in effective_args]

    # Spill oversized arg lists into pure-LF @args.rsp (critical for ios_system argv limits)
    total_chars = sum(len(a) + 1 for a in effective_args)
    if rsp_dir is not None and total_chars > rsp_threshold and effective_args:
        rsp_file = rsp_dir / f"wasi_{hashlib.sha256(' '.join(effective_args).encode()).hexdigest()[:12]}.rsp"
        write_pure_lf_rsp(effective_args, rsp_file)
        rsp_norm = normalize_ashell_path(rsp_file)
        if runtime.runtime_kind in ("wasmtime", "iwasm") and rewrite_prefixes:
            rsp_norm = _rewrite_arg_for_wasi_guest(rsp_norm, rewrite_prefixes)
        effective_args = [f"@{rsp_norm}"]

    if runtime.runtime_kind == "ashell-wasmkit":
        # Native `a-Shell` WasmKitCommand interpreter/AOT fallback (works without WebContent JIT)
        if argv0 == "ld64.lld" and "-flavor" not in effective_args:
            effective_args = ["-flavor", "darwin", *effective_args]
        return ["wasmkit", str(wasm_p), *effective_args]

    if runtime.runtime_kind == "ashell-webview":
        # `a-Shell` registers executables in ~/Library/bin directly on `ios_system`
        # without any #!/bin/sh wrapper; pass -flavor darwin for multi-call lld.
        prefix = [wasm_p.name]
        if argv0 == "ld64.lld" and "-flavor" not in effective_args:
            effective_args = ["-flavor", "darwin", *effective_args]
        return [*prefix, *effective_args]

    if runtime.runtime_kind == "wasmtime":
        if runtime.runtime_bin is None:
            raise AshellWasiError("wasmtime runtime selected but runtime_bin is None")
        cmd: list[str] = [str(runtime.runtime_bin)]
        if dir_pairs:
            for host_d, guest_d in dir_pairs:
                cmd.extend(["--dir", f"{host_d}::{guest_d}"])
        else:
            cmd.extend(["--dir", "."])
        if argv0:
            cmd.extend(["--argv0", argv0])
        cmd.append(str(wasm_p))
        cmd.extend(effective_args)
        return cmd

    if runtime.runtime_kind == "iwasm":
        if runtime.runtime_bin is None:
            raise AshellWasiError("iwasm runtime selected but runtime_bin is None")
        cmd = [str(runtime.runtime_bin)]
        if dir_pairs:
            for host_d, guest_d in dir_pairs:
                cmd.append(f"--map-dir={guest_d}::{host_d}" if guest_d != host_d else f"--dir={host_d}")
        else:
            cmd.append("--dir=.")
        cmd.append(str(wasm_p))
        if argv0 == "ld64.lld" and "-flavor" not in effective_args:
            cmd.extend(["-flavor", "darwin"])
        cmd.extend(effective_args)
        return cmd

    raise AshellWasiError(
        "No WASI runtime detected (`a-Shell`, `wasmtime`, or `iwasm`). "
        "Install `wasmtime`/`iwasm` or run inside iOS/iPadOS `a-Shell`."
    )


# ---------------------------------------------------------------------------
# Automatic 2-Step Compile / Link Split (Zero `fork`/`posix_spawn`)
# ---------------------------------------------------------------------------


def resolve_apple_target_spec(
    target_os: str = "ios",
    *,
    arch: str = "",
    min_os_version: str = "",
) -> tuple[str, str, str, str]:
    """Resolve `(clang_triple, lld_platform, arch, min_os_version)` across all 5 Apple OS families."""
    key = target_os.strip().lower().replace("_", "-")
    if key not in APPLE_OS_FAMILY_SPECS:
        raise AshellWasiError(
            f"Unsupported Apple target_os {target_os!r}; expected one of {sorted(APPLE_OS_FAMILY_SPECS)}"
        )
    triple_os, lld_plat, def_arch, def_ver = APPLE_OS_FAMILY_SPECS[key]
    eff_arch = arch.strip() or def_arch
    eff_ver = min_os_version.strip() or def_ver
    if triple_os.endswith("-simulator"):
        base_os = triple_os[: -len("-simulator")]
        triple = f"{eff_arch}-apple-{base_os}{eff_ver}-simulator"
    else:
        triple = f"{eff_arch}-apple-{triple_os}{eff_ver}"
    return triple, lld_plat, eff_arch, eff_ver


def _detect_sdk_version(sdk_root: Path | None, fallback: str) -> str:
    if sdk_root is None:
        return fallback
    settings = sdk_root / "SDKSettings.json"
    if settings.is_file():
        try:
            data = json.loads(settings.read_text(encoding="utf-8"))
            ver = str(data.get("Version") or "").strip()
            if ver:
                return ver
        except Exception:
            pass
    return fallback


def _unwrap_wl_arg(token: str) -> list[str]:
    if not token.startswith("-Wl,"):
        return [token]
    return [part for part in token[4:].split(",") if part]


def _apply_f35_webkit_needed(link_args: list[str], *, dead_strip_active: bool) -> list[str]:
    """Preserve `WebKit` via `-needed_framework WebKit` whenever `-dead_strip_dylibs` is active (F35)."""
    if not dead_strip_active:
        return link_args
    out: list[str] = []
    i = 0
    while i < len(link_args):
        tok = link_args[i]
        if tok == "-framework" and i + 1 < len(link_args) and link_args[i + 1] in _DEAD_STRIP_PROTECTED_FRAMEWORKS:
            out.extend(["-needed_framework", link_args[i + 1]])
            i += 2
            continue
        out.append(tok)
        i += 1
    return out


def split_compile_and_link_args(
    raw_args: Sequence[str],
    *,
    target_os: str = "ios",
    arch: str = "",
    min_os_version: str = "",
    sdk_root: str | Path | None = None,
    clang_resource_dir: str | Path | None = None,
    work_dir: str | Path | None = None,
    cxx_mode: bool = False,
    dead_strip_dylibs: bool = True,
) -> TwoStepBuildPlan:
    """Split a mixed C/C++/ObjC driver command into fork-free Step 1 compile + Step 2 link jobs."""
    triple, lld_plat, eff_arch, eff_min_ver = resolve_apple_target_spec(
        target_os, arch=arch, min_os_version=min_os_version
    )
    sdk_p = Path(normalize_ashell_path(sdk_root)) if sdk_root and str(sdk_root).strip() else None
    wd = Path(work_dir) if work_dir is not None else Path(tempfile.gettempdir()) / "ashell-wasi-build"
    obj_dir = wd / "obj"

    compile_only = False
    explicit_output = ""
    explicit_lang = ""
    has_target_flag = False
    has_isysroot_flag = False
    has_resource_dir = False
    explicit_dead_strip = False
    is_dynamiclib = False
    is_bundle = False

    sources: list[tuple[Path, str]] = []
    pre_existing_inputs: list[str] = []
    compile_flags: list[str] = []
    link_flags: list[str] = []

    tokens = [str(t) for t in raw_args]
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        nxt = tokens[i + 1] if i + 1 < len(tokens) else None

        if tok in ("-c", "-S", "-E"):
            compile_only = True
            compile_flags.append(tok)
            i += 1
            continue

        if tok == "-o" and nxt is not None:
            explicit_output = nxt
            i += 2
            continue
        if tok.startswith("-o") and len(tok) > 2:
            explicit_output = tok[2:]
            i += 1
            continue

        if tok == "-x" and nxt is not None:
            explicit_lang = nxt
            compile_flags.extend([tok, nxt])
            i += 2
            continue

        if tok == "-target" and nxt is not None:
            has_target_flag = True
            compile_flags.extend([tok, nxt])
            i += 2
            continue
        if tok.startswith("--target="):
            has_target_flag = True
            compile_flags.append(tok)
            i += 1
            continue

        if tok == "-isysroot" and nxt is not None:
            has_isysroot_flag = True
            sdk_p = Path(normalize_ashell_path(nxt))
            compile_flags.extend(["-isysroot", str(sdk_p)])
            i += 2
            continue

        if tok == "-resource-dir" and nxt is not None:
            has_resource_dir = True
            compile_flags.extend([tok, nxt])
            i += 2
            continue

        if tok == "-dynamiclib":
            is_dynamiclib = True
            link_flags.append("-dylib")
            i += 1
            continue
        if tok == "-bundle":
            is_bundle = True
            link_flags.append("-bundle")
            i += 1
            continue
        if tok == "-dead_strip_dylibs":
            explicit_dead_strip = True
            link_flags.append(tok)
            i += 1
            continue

        if tok.startswith("-Wl,"):
            unwrapped = _unwrap_wl_arg(tok)
            if "-dead_strip_dylibs" in unwrapped:
                explicit_dead_strip = True
            link_flags.extend(unwrapped)
            i += 1
            continue

        if tok == "-F" and nxt is not None:
            compile_flags.extend(["-F", nxt])
            link_flags.extend(["-F", nxt])
            i += 2
            continue
        if tok.startswith("-F") and len(tok) > 2:
            compile_flags.append(tok)
            link_flags.extend(["-F", tok[2:]])
            i += 1
            continue

        if tok in _TWO_TOKEN_LINK_FLAGS and nxt is not None:
            if tok == "-force_load":
                link_flags.extend(["-force_load", nxt])
            else:
                link_flags.extend([tok, nxt])
            i += 2
            continue

        if tok.startswith("-L") and len(tok) > 2:
            link_flags.extend(["-L", tok[2:]])
            i += 1
            continue
        if tok.startswith("-l") and len(tok) > 2:
            link_flags.append(tok)
            i += 1
            continue

        if tok in _TWO_TOKEN_COMPILE_FLAGS and nxt is not None:
            compile_flags.extend([tok, nxt])
            i += 2
            continue

        if tok.startswith("-"):
            # Compiler flags (-O*, -g*, -f*, -W*, -std=*, -D*, -I*, -m*, etc.)
            compile_flags.append(tok)
            i += 1
            continue

        # Positional input file
        ext = Path(tok).suffix.lower()
        if ext in _SOURCE_EXTENSIONS or (explicit_lang and ext not in _OBJ_OR_LIB_EXTENSIONS):
            sources.append((Path(tok), explicit_lang))
        else:
            pre_existing_inputs.append(tok)
        i += 1

    # Assemble Step 1 single-process `clang-apple.wasm -c` jobs
    base_compile: list[str] = []
    if not has_target_flag:
        base_compile.extend(["-target", triple])
    if not has_isysroot_flag and sdk_p is not None:
        base_compile.extend(["-isysroot", str(sdk_p)])
    if not has_resource_dir and clang_resource_dir is not None and str(clang_resource_dir).strip():
        base_compile.extend(["-resource-dir", normalize_ashell_path(clang_resource_dir)])

    compile_jobs: list[WasiCompileJob] = []
    produced_objs: list[str] = []

    if compile_only:
        if len(sources) == 1 and explicit_output:
            src_p, lang = sources[0]
            cmd = [*base_compile, *compile_flags]
            if "-c" not in cmd and "-S" not in cmd and "-E" not in cmd:
                cmd.append("-c")
            cmd.extend([str(src_p), "-o", explicit_output])
            compile_jobs.append(
                WasiCompileJob(
                    source_file=src_p,
                    output_obj=Path(explicit_output),
                    args=tuple(cmd),
                    language=lang,
                )
            )
        else:
            for idx, (src_p, lang) in enumerate(sources):
                out_o = obj_dir / f"tu_{idx:04d}_{src_p.stem}.o"
                cmd = [*base_compile, *compile_flags]
                if "-c" not in cmd and "-S" not in cmd and "-E" not in cmd:
                    cmd.append("-c")
                cmd.extend([str(src_p), "-o", str(out_o)])
                compile_jobs.append(
                    WasiCompileJob(source_file=src_p, output_obj=out_o, args=tuple(cmd), language=lang)
                )
        return TwoStepBuildPlan(
            compile_jobs=tuple(compile_jobs),
            link_job=None,
            target_os=lld_plat,
            arch=eff_arch,
            min_os_version=eff_min_ver,
            sdk_root=sdk_p,
        )

    for idx, (src_p, lang) in enumerate(sources):
        out_o = obj_dir / f"tu_{idx:04d}_{src_p.stem}.o"
        per_src_flags = list(compile_flags)
        suf = src_p.suffix.lower()
        if not lang and suf in (".cc", ".cpp", ".cxx") and not any(f.startswith("-x") for f in per_src_flags):
            per_src_flags = ["-x", "c++", *per_src_flags]
        elif not lang and suf == ".mm" and not any(f.startswith("-x") for f in per_src_flags):
            per_src_flags = ["-x", "objective-c++", *per_src_flags]
        elif not lang and suf == ".m" and not any(f.startswith("-x") for f in per_src_flags):
            per_src_flags = ["-x", "objective-c", *per_src_flags]

        cmd = [*base_compile, *per_src_flags, "-c", str(src_p), "-o", str(out_o)]
        compile_jobs.append(
            WasiCompileJob(source_file=src_p, output_obj=out_o, args=tuple(cmd), language=lang)
        )
        produced_objs.append(str(out_o))

    # Assemble Step 2 single-process `ld64-lld.wasm` Mach-O link job
    out_bin = Path(explicit_output) if explicit_output else (wd / "a.out")
    sdk_ver = _detect_sdk_version(sdk_p, eff_min_ver)
    lld_args: list[str] = [
        "-arch",
        eff_arch,
        "-platform_version",
        lld_plat,
        eff_min_ver,
        sdk_ver,
    ]
    if sdk_p is not None:
        lld_args.extend(["-syslibroot", str(sdk_p)])
        fw_dir = sdk_p / "System" / "Library" / "Frameworks"
        lib_dir = sdk_p / "usr" / "lib"
        if fw_dir.is_dir():
            lld_args.extend(["-F", str(fw_dir)])
        if lib_dir.is_dir():
            lld_args.extend(["-L", str(lib_dir)])

    effective_dead_strip = dead_strip_dylibs or explicit_dead_strip
    if effective_dead_strip and "-dead_strip_dylibs" not in link_flags:
        lld_args.append("-dead_strip_dylibs")

    cleaned_link_flags = _apply_f35_webkit_needed(link_flags, dead_strip_active=effective_dead_strip)
    lld_args.extend(cleaned_link_flags)
    lld_args.extend(produced_objs)
    lld_args.extend(pre_existing_inputs)

    # Ensure standard Darwin system libraries are linked unless caller explicitly passed -nostdlib
    if "-nostdlib" not in compile_flags:
        if not any(t in ("-lSystem", "-lSystem.B") for t in lld_args):
            lld_args.append("-lSystem")
        if cxx_mode or any(src.suffix.lower() in (".cc", ".cpp", ".cxx", ".mm") for src, _ in sources):
            if "-lc++" not in lld_args:
                lld_args.append("-lc++")
        if any(src.suffix.lower() in (".m", ".mm") for src, _ in sources) or "-fobjc-arc" in compile_flags:
            if "-lobjc" not in lld_args:
                lld_args.append("-lobjc")

    if not is_dynamiclib and not is_bundle and "-e" not in lld_args and "-entry" not in lld_args:
        lld_args.extend(["-e", "_main"])

    lld_args.extend(["-o", str(out_bin)])

    link_job = WasiLinkJob(
        output_binary=out_bin,
        args=tuple(lld_args),
        platform=lld_plat,
        arch=eff_arch,
        min_os_version=eff_min_ver,
        sdk_version=sdk_ver,
    )
    return TwoStepBuildPlan(
        compile_jobs=tuple(compile_jobs),
        link_job=link_job,
        target_os=lld_plat,
        arch=eff_arch,
        min_os_version=eff_min_ver,
        sdk_root=sdk_p,
    )


def _collect_map_dirs(paths: Sequence[str | Path | None]) -> list[str]:
    dirs: list[str] = []
    seen: set[str] = set()
    for p in paths:
        if not p:
            continue
        pp = Path(p)
        cand = pp if pp.is_dir() else pp.parent
        norm = normalize_ashell_path(cand)
        if norm and norm not in seen:
            seen.add(norm)
            dirs.append(norm)
    return dirs


def _should_fallback_to_wasmkit(exc: BaseException) -> bool:
    if isinstance(exc, (subprocess.TimeoutExpired, FileNotFoundError, PermissionError, OSError)):
        return True
    if isinstance(exc, subprocess.CalledProcessError):
        msg = f"{exc}\n{exc.stdout or ''}\n{exc.stderr or ''}".lower()
        return any(m in msg for m in _WEBKIT_JIT_ERROR_MARKERS) or exc.returncode in (126, 127, -9, -11, 137, 139)
    msg = str(exc).lower()
    return any(m in msg for m in _WEBKIT_JIT_ERROR_MARKERS)


def _resolve_ashell_wasm_timeout(
    timeout: int | float | None, environ: Mapping[str, str]
) -> float:
    if timeout is not None:
        return float(timeout)
    raw = environ.get("ASHELL_WASM_TIMEOUT", "").strip()
    if raw:
        try:
            return max(1.0, float(raw))
        except ValueError:
            pass
    return float(ASHELL_WASM_JIT_TIMEOUT_SECONDS)


def run_wasi_tool(
    wasm_path: str | Path,
    tool_args: Sequence[str],
    *,
    runtime: WasiRuntimeInfo | None = None,
    map_dirs: Sequence[str | Path] = (),
    preopen_dirs: Sequence[str | Path] = (),
    argv0: str = "",
    rsp_dir: Path | None = None,
    capture_output: bool = False,
    timeout: int | float | None = None,
    environ: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Execute a `.wasm` tool with `CCC_OVERRIDE_OPTIONS` cleared and `wasm` -> `wasmkit` fallback."""
    global _ASHELL_WASMKIT_FALLBACK_ACTIVE
    env = os.environ if environ is None else environ
    clean_env = sanitize_ashell_wasi_env(env)
    rt = runtime or detect_wasi_runtime(env)
    effective_dirs: list[str | Path] = list(map_dirs) + list(preopen_dirs)

    # Honor explicit ASHELL_WASI_ENGINE=wasmkit or prior process-wide fallback on a-Shell
    engine_pref = env.get("ASHELL_WASI_ENGINE", "").strip().lower() or rt.ashell_wasm_engine
    if rt.is_ashell and rt.runtime_kind == "ashell-webview":
        with _ASHELL_WASMKIT_FALLBACK_LOCK:
            cached_fb = _ASHELL_WASMKIT_FALLBACK_ACTIVE
        if engine_pref in ("wasmkit", "wasmkitcommand", "native-wasmkit") or cached_fb:
            rt = dataclasses.replace(rt, runtime_kind="ashell-wasmkit", ashell_wasm_engine="wasmkit")

    cmd = build_wasi_invocation(
        wasm_path,
        tool_args,
        runtime=rt,
        map_dirs=effective_dirs,
        argv0=argv0,
        rsp_dir=rsp_dir,
    )
    run_kwargs: dict[str, Any] = {"env": clean_env}
    if capture_output:
        run_kwargs["capture_output"] = True
    allow_fallback = (
        rt.is_ashell
        and rt.runtime_kind == "ashell-webview"
        and engine_pref not in ("wasm", "webkit", "webview", "jit")
    )

    def _exec(exec_cmd: list[str], *, apply_jit_timeout: bool) -> subprocess.CompletedProcess[str]:
        if apply_jit_timeout and run_cmd is _ORIG_RUN_CMD:
            eff_to = _resolve_ashell_wasm_timeout(timeout, env)
            return subprocess.run(
                exec_cmd,
                env=clean_env,
                check=True,
                capture_output=capture_output,
                text=True,
                timeout=eff_to,
            )
        return run_cmd(exec_cmd, **run_kwargs)

    try:
        return _exec(cmd, apply_jit_timeout=(rt.is_ashell and rt.runtime_kind == "ashell-webview"))
    except Exception as exc:
        if not allow_fallback or not _should_fallback_to_wasmkit(exc):
            raise
        reason = (
            f"timed out after {getattr(exc, 'timeout', ASHELL_WASM_JIT_TIMEOUT_SECONDS)}s"
            if isinstance(exc, subprocess.TimeoutExpired)
            else str(exc)
        )
        log_warn(
            f"a-Shell WebKit JIT (`wasm`) unavailable ({reason}); "
            "automatically switching to built-in native `wasmkit` (`WasmKitCommand`)."
        )
        with _ASHELL_WASMKIT_FALLBACK_LOCK:
            _ASHELL_WASMKIT_FALLBACK_ACTIVE = True
        fb_rt = dataclasses.replace(rt, runtime_kind="ashell-wasmkit", ashell_wasm_engine="wasmkit")
        fb_cmd = build_wasi_invocation(
            wasm_path,
            tool_args,
            runtime=fb_rt,
            map_dirs=effective_dirs,
            argv0=argv0,
            rsp_dir=rsp_dir,
        )
        return _exec(fb_cmd, apply_jit_timeout=False)


def compile_and_link_apple_wasi(
    raw_args: Sequence[str],
    *,
    toolchain: WasiToolchainPaths,
    runtime: WasiRuntimeInfo | None = None,
    target_os: str = "ios",
    arch: str = "",
    min_os_version: str = "",
    sdk_root: str | Path | None = None,
    work_dir: str | Path | None = None,
    cxx_mode: bool = False,
    dead_strip_dylibs: bool = True,
    align_stroff: bool = True,
    max_concurrency: int | None = None,
) -> dict[str, Any]:
    """Execute fork-free 2-step `clang-apple.wasm -c` + `ld64-lld.wasm` link in WASI."""
    rt = runtime or detect_wasi_runtime()
    wd = Path(work_dir) if work_dir is not None else get_work_dir(prefix="ashell-wasi-", register_scrub=True)
    wd.mkdir(parents=True, exist_ok=True)
    (wd / "obj").mkdir(parents=True, exist_ok=True)
    rsp_dir = wd / "rsp"
    rsp_dir.mkdir(parents=True, exist_ok=True)

    plan = split_compile_and_link_args(
        raw_args,
        target_os=target_os,
        arch=arch,
        min_os_version=min_os_version,
        sdk_root=sdk_root,
        clang_resource_dir=toolchain.clang_resource_dir,
        work_dir=wd,
        cxx_mode=cxx_mode,
        dead_strip_dylibs=dead_strip_dylibs,
    )

    eff_workers = min(
        max_concurrency if max_concurrency is not None else rt.max_concurrency,
        ASHELL_MAX_CONCURRENCY,
    )
    scheduler = AshellScheduler(max_workers=eff_workers, is_ashell=rt.is_ashell)

    common_dirs = _collect_map_dirs(
        [
            wd,
            toolchain.tools_dir,
            toolchain.clang_resource_dir,
            plan.sdk_root,
            Path.cwd(),
            *(j.source_file.parent for j in plan.compile_jobs),
            *(j.output_obj.parent for j in plan.compile_jobs),
            plan.link_job.output_binary.parent if plan.link_job else None,
        ]
    )

    def _run_compile(job: WasiCompileJob) -> Path:
        job.output_obj.parent.mkdir(parents=True, exist_ok=True)
        run_wasi_tool(
            toolchain.clang_wasm,
            job.args,
            runtime=rt,
            map_dirs=common_dirs,
            rsp_dir=rsp_dir,
        )
        return job.output_obj

    objs = scheduler.map_ordered(_run_compile, plan.compile_jobs)

    output_bin: Path | None = None
    if plan.link_job is not None:
        plan.link_job.output_binary.parent.mkdir(parents=True, exist_ok=True)
        run_wasi_tool(
            toolchain.ld64_lld_wasm,
            plan.link_job.args,
            runtime=rt,
            map_dirs=common_dirs,
            argv0="ld64.lld",
            rsp_dir=rsp_dir,
        )
        output_bin = plan.link_job.output_binary

        if align_stroff and toolchain.apple_cross_core_wasm is not None and output_bin.is_file():
            run_wasi_tool(
                toolchain.apple_cross_core_wasm,
                ["macho-align", str(output_bin)],
                runtime=rt,
                map_dirs=common_dirs,
            )

    return {
        "objects": [str(o) for o in objs],
        "output": str(output_bin) if output_bin is not None else "",
        "target_os": plan.target_os,
        "arch": plan.arch,
        "min_os_version": plan.min_os_version,
        "peak_concurrency": scheduler.peak_active,
    }


def run_core_wasm_command(
    subcommand_args: Sequence[str],
    *,
    core_wasm: str | Path,
    runtime: WasiRuntimeInfo | None = None,
    map_dirs: Sequence[str | Path] = (),
) -> subprocess.CompletedProcess[str]:
    """Execute `apple-cross-core.wasm <subcommand_args...>` via the active WASI runtime."""
    return run_wasi_tool(
        Path(core_wasm),
        subcommand_args,
        runtime=runtime,
        map_dirs=map_dirs or [Path.cwd()],
        capture_output=True,
    )


# ---------------------------------------------------------------------------
# `a-Shell` Relay Config Initializer & `AShellRelayClient` (HTTPS 8765 + SNI)
# ---------------------------------------------------------------------------


def generate_ashell_relay_token(length: int = ASHELL_RELAY_DEFAULT_TOKEN_LEN) -> str:
    """Generate a cryptographically random whitespace-free ASCII token (default 48 chars)."""
    n = int(length)
    if n < 16:
        raise ValueError(f"Relay token length must be >= 16 (got {n})")
    return "".join(secrets.choice(_ASHELL_RELAY_TOKEN_ALPHABET) for _ in range(n))


def init_ashell_relay_config(
    *,
    output_path: str | Path | None = None,
    home_dir: str | Path | None = None,
    bind: str = "",
    port: int | None = None,
    mutual_tls: bool = False,
    token: str = "",
    token_length: int = ASHELL_RELAY_DEFAULT_TOKEN_LEN,
    force: bool = False,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Initialize `~/Documents/.relay.json` (`0o600`) with all 5 required `a-Shell` relay fields."""
    env = os.environ if environ is None else environ
    if output_path is not None and str(output_path).strip():
        cfg_path = Path(os.path.abspath(str(output_path)))
    else:
        base_home = Path(home_dir) if home_dir is not None else Path.home()
        cfg_path = base_home / "Documents" / ".relay.json"

    eff_bind = (bind or env.get("ASHELL_RELAY_BIND", "") or ASHELL_DEFAULT_RELAY_BIND).strip()
    if not eff_bind:
        raise ValueError("Relay bind address must be non-empty")

    if port is not None:
        eff_port = int(port)
    elif env.get("ASHELL_RELAY_PORT", "").strip():
        eff_port = int(env["ASHELL_RELAY_PORT"].strip())
    else:
        eff_port = ASHELL_DEFAULT_RELAY_PORT
    if not (1 <= eff_port <= 65535):
        raise ValueError(f"Relay port must be in 1..65535 (got {eff_port})")

    if token:
        eff_token = token
        if any(ch.isspace() for ch in eff_token) or not eff_token.isascii():
            raise ValueError("Relay token must be whitespace-free ASCII")
    else:
        eff_token = generate_ashell_relay_token(token_length)

    if cfg_path.is_file() and not force:
        try:
            existing = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(existing, dict) and all(
                k in existing for k in ("enabled", "bind", "port", "mutualTLS", "token")
            ):
                if os.name != "nt":
                    try:
                        os.chmod(cfg_path, 0o600)
                    except OSError:
                        pass
                return {"path": str(cfg_path), "created": False, "config": existing}
        except Exception:
            pass

    config: dict[str, Any] = {
        "enabled": True,
        "bind": eff_bind,
        "port": eff_port,
        "mutualTLS": bool(mutual_tls),
        "token": eff_token,
    }
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    payload = (json.dumps(config, indent=2) + "\n").encode("utf-8")
    cfg_path.write_bytes(payload)
    if os.name != "nt":
        try:
            os.chmod(cfg_path, 0o600)
        except OSError:
            pass
    mask_secret(eff_token)
    return {"path": str(cfg_path), "created": True, "config": config}


class _RelaySniHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection overriding TLS SNI `server_hostname` (e.g. `relay.local` over 127.0.0.1)."""

    def __init__(
        self,
        host: str,
        port: int | None = None,
        *,
        context: ssl.SSLContext | None = None,
        sni_hostname: str = ASHELL_RELAY_SNI_HOST,
        **kwargs: Any,
    ) -> None:
        super().__init__(host, port=port, context=context, **kwargs)
        self._sni_hostname = sni_hostname.strip()

    def connect(self) -> None:
        sock = self._create_connection(
            (self.host, self.port), self.timeout, self.source_address
        )
        if self._tunnel_host:
            self.sock = sock
            self._tunnel()
        sni = self._sni_hostname or self.host
        self.sock = self._context.wrap_socket(sock, server_hostname=sni)


class _RelaySniHTTPSHandler(urllib.request.HTTPSHandler):
    """HTTPSHandler wiring `_RelaySniHTTPSConnection` with explicit SNI and SSLContext."""

    def __init__(
        self,
        *,
        context: ssl.SSLContext,
        sni_hostname: str = ASHELL_RELAY_SNI_HOST,
    ) -> None:
        super().__init__(context=context)
        self.sni_hostname = sni_hostname.strip()

    def https_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        sni = self.sni_hostname

        def _factory(host: str, **kwargs: Any) -> _RelaySniHTTPSConnection:
            return _RelaySniHTTPSConnection(host, sni_hostname=sni, **kwargs)

        return self.do_open(_factory, req, context=self._context)


def wrap_command_for_relay_spill(command: str, remote_output_file: str) -> str:
    """Wrap a shell command so stdout/stderr write to a remote file, avoiding 8 MiB HTTP 413."""
    quoted = shlex.quote(remote_output_file)
    return f"({command}) > {quoted} 2>&1"


class AShellRelayClient:
    """HTTPS (`8765`) + `X-Token` + `X-Cwd` remote automation client for iPhone/iPad `a-Shell`.

    Features:
    - Forces `urllib.request.ProxyHandler({})` to bypass local HTTP/HTTPS/SOCKS proxies.
    - Supports strict TLS SNI `relay.local` + `.relay-cert.pem` pinning.
    - Sends `X-Token` and `X-Cwd` headers and prevents `8 MiB` `HTTP 413` via file spill.
    """

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        ca_file: str | Path | None = None,
        allow_self_signed: bool = False,
        sni_hostname: str = ASHELL_RELAY_SNI_HOST,
        timeout: int = 120,
        max_body_bytes: int = ASHELL_RELAY_MAX_BODY_BYTES,
    ) -> None:
        cleaned = validate_https_url(base_url, "ashell-relay-url").rstrip("/")
        if not token or not token.strip():
            raise ValueError("AShellRelayClient requires a non-empty X-Token")
        mask_secret(token)
        self.base_url = cleaned
        self._token = token.strip()
        self.timeout = int(timeout)
        self.max_body_bytes = int(max_body_bytes)
        self.sni_hostname = (sni_hostname or ASHELL_RELAY_SNI_HOST).strip()

        resolved_ca = self._resolve_ca_file(ca_file, allow_self_signed=allow_self_signed)
        self.ca_file: Path | None = resolved_ca
        self._ssl_ctx = self._build_ssl_context(
            ca_file=resolved_ca,
            allow_self_signed=allow_self_signed,
        )
        self._proxy_handler = urllib.request.ProxyHandler({})
        self._https_handler = _RelaySniHTTPSHandler(
            context=self._ssl_ctx,
            sni_hostname=self.sni_hostname,
        )
        self._opener = urllib.request.build_opener(self._proxy_handler, self._https_handler)

    @staticmethod
    def _resolve_ca_file(
        ca_file: str | Path | None, *, allow_self_signed: bool
    ) -> Path | None:
        if ca_file is not None and str(ca_file).strip():
            p = Path(ca_file)
            if not p.is_file():
                raise FileNotFoundError(f"a-Shell relay CA certificate not found: {p}")
            return p
        if allow_self_signed:
            return None
        env_ca = os.environ.get("ASHELL_RELAY_CERT", "").strip()
        if env_ca and Path(env_ca).is_file():
            return Path(env_ca)
        default_ca = Path.home() / "Documents" / ".relay-cert.pem"
        if default_ca.is_file():
            return default_ca
        return None

    @staticmethod
    def _build_ssl_context(
        *, ca_file: str | Path | None = None, allow_self_signed: bool = False
    ) -> ssl.SSLContext:
        if ca_file:
            ctx = ssl.create_default_context(cafile=str(ca_file))
            ctx.check_hostname = True
            ctx.verify_mode = ssl.CERT_REQUIRED
            return ctx
        ctx = ssl.create_default_context()
        if allow_self_signed:
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        return ctx

    def _open(self, req: urllib.request.Request, *, timeout: int) -> Any:
        # Preserve test monkeypatching of urllib.request.urlopen while using proxy-free SNI opener in production.
        if urllib.request.urlopen is not _ORIG_URLOPEN:
            return urllib.request.urlopen(req, timeout=timeout, context=self._ssl_ctx)
        return self._opener.open(req, timeout=timeout)

    def _post_run(
        self,
        command: str,
        *,
        cwd: str = "",
        timeout: int | None = None,
    ) -> dict[str, Any]:
        """Execute a raw command string via real `a-Shell 2.4.2` `POST /run` (`text/plain`)."""
        url = f"{self.base_url}/run"
        body_bytes = command.encode("utf-8")
        headers = {
            "User-Agent": DEFAULT_USER_AGENT,
            "X-Token": self._token,
            "Content-Type": "text/plain; charset=utf-8",
            "Content-Length": str(len(body_bytes)),
            "Accept": "application/json",
        }
        if cwd:
            headers["X-Cwd"] = cwd
        req = urllib.request.Request(url, data=body_bytes, headers=headers, method="POST")
        try:
            with self._open(req, timeout=timeout or self.timeout) as resp:
                raw_text = resp.read().decode("utf-8", errors="replace").strip()
                if not raw_text:
                    return {"ok": True, "status": 0, "returncode": 0, "stdout": "", "stderr": ""}
                parsed = json.loads(raw_text)
                if isinstance(parsed, dict):
                    st = parsed.get("status", parsed.get("returncode", 0))
                    if isinstance(st, int):
                        parsed.setdefault("status", st)
                        parsed.setdefault("returncode", st)
                        parsed.setdefault("ok", st == 0)
                    return parsed
                return {"ok": True, "status": 0, "returncode": 0, "stdout": raw_text, "stderr": ""}
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")[:400]
            raise AshellWasiError(
                f"a-Shell relay HTTP {exc.code} at {redact_url(url)}: {err_body}"
            ) from exc
        except Exception as exc:
            raise AshellWasiError(f"a-Shell relay error at {redact_url(url)}: {exc}") from exc

    def health(self) -> dict[str, Any]:
        """Verify live `a-Shell 2.4.2` relay reachability via `POST /run` (`pwd`)."""
        return self.run_command("pwd", timeout=15)

    def run_command(
        self,
        command: str,
        *,
        cwd: str = "",
        timeout: int | None = None,
        output_file: str = "",
        spill_long_output: bool = False,
        auto_spill_on_413: bool = True,
    ) -> dict[str, Any]:
        """Execute a command via `POST /run` (`text/plain` + `X-Token` + `X-Cwd`) with 8 MiB HTTP 413 spill."""
        if output_file or spill_long_output:
            target_file = output_file or (
                f"Documents/.relay-out-{hashlib.sha256(command.encode('utf-8')).hexdigest()[:12]}.log"
            )
            wrapped = wrap_command_for_relay_spill(command, target_file)
            res = self._post_run(wrapped, cwd=cwd, timeout=timeout)
            res.setdefault("output_file", target_file)
            res.setdefault("spilled_to_file", True)
            return res

        try:
            return self._post_run(command, cwd=cwd, timeout=timeout)
        except AshellWasiError as exc:
            if not auto_spill_on_413 or "HTTP 413" not in str(exc):
                raise
            log_warn("a-Shell relay returned HTTP 413 (>8 MiB body); retrying with remote file output spill.")
            spill_path = f"Documents/.relay-out-{hashlib.sha256(command.encode('utf-8')).hexdigest()[:12]}.log"
            wrapped = wrap_command_for_relay_spill(command, spill_path)
            res = self._post_run(wrapped, cwd=cwd, timeout=timeout)
            res["output_file"] = spill_path
            res["spilled_to_file"] = True
            return res

    def exec_command(
        self,
        command: str,
        *,
        cwd: str = "",
        timeout: int | None = None,
        output_file: str = "",
        spill_long_output: bool = False,
        auto_spill_on_413: bool = True,
    ) -> dict[str, Any]:
        """Backwards-compatible alias delegating to `run_command()` (`POST /run`)."""
        return self.run_command(
            command,
            cwd=cwd,
            timeout=timeout,
            output_file=output_file,
            spill_long_output=spill_long_output,
            auto_spill_on_413=auto_spill_on_413,
        )

    def exec_command_to_file(
        self,
        command: str,
        local_output_path: str | Path,
        *,
        cwd: str = "",
        remote_output_file: str = "",
        timeout: int | None = None,
    ) -> dict[str, Any]:
        """Run a long-output command redirecting to a remote file, then download it locally."""
        remote_out = remote_output_file or (
            f"Documents/.relay-out-{hashlib.sha256(command.encode('utf-8')).hexdigest()[:12]}.log"
        )
        res = self.run_command(
            command,
            cwd=cwd,
            timeout=timeout,
            output_file=remote_out,
            spill_long_output=True,
        )
        downloaded = self.download_file(remote_out, local_output_path)
        res["local_output_path"] = str(downloaded)
        res["bytes"] = downloaded.stat().st_size
        return res

    def upload_file(self, local_path: str | Path, remote_path: str) -> dict[str, Any]:
        """Upload a binary or text file to `PUT /file?path=<remote_path>`."""
        src = Path(local_path)
        if not src.is_file():
            raise FileNotFoundError(f"Local file not found for upload: {src}")
        payload = src.read_bytes()
        q = urllib.parse.urlencode({"path": remote_path})
        url = f"{self.base_url}/file?{q}"
        req = urllib.request.Request(
            url,
            data=payload,
            headers={
                "User-Agent": DEFAULT_USER_AGENT,
                "X-Token": self._token,
                "Content-Type": "application/octet-stream",
                "Content-Length": str(len(payload)),
            },
            method="PUT",
        )
        with self._open(req, timeout=self.timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace").strip()
            return json.loads(body) if body else {"ok": True, "bytes": len(payload)}

    def download_file(self, remote_path: str, local_path: str | Path) -> Path:
        """Download a remote file via `GET /file?path=<remote_path>`."""
        q = urllib.parse.urlencode({"path": remote_path})
        url = f"{self.base_url}/file?{q}"
        req = urllib.request.Request(
            url,
            headers={"User-Agent": DEFAULT_USER_AGENT, "X-Token": self._token},
            method="GET",
        )
        dest = Path(local_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        with self._open(req, timeout=self.timeout) as resp:
            dest.write_bytes(resp.read())
        return dest


# ---------------------------------------------------------------------------
# Concise CLI (`python3 -m src.ashell_wasi_driver`)
# ---------------------------------------------------------------------------


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m src.ashell_wasi_driver",
        description="Sixth Host: iOS/iPadOS a-Shell & HarmonyOS WASI Apple cross-compiler driver",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("detect", help="Print detected WASI runtime and a-Shell environment info as JSON")

    p_fetch = sub.add_parser("fetch", help="Download & SHA-256 verify llvm-apple-wasi + apple-cross-core.wasm")
    p_fetch.add_argument("--dest-dir", default="", help="Target directory (defaults to ~/Library/bin on a-Shell)")
    p_fetch.add_argument("--repo", default=DEFAULT_WASI_TOOL_REPO)
    p_fetch.add_argument("--release-tag", default=DEFAULT_WASI_RELEASE_TAG)
    p_fetch.add_argument("--local-dist-dir", default="")
    p_fetch.add_argument("--local-core-wasm", default="")
    p_fetch.add_argument("--require-core-wasm", action="store_true")

    p_synth = sub.add_parser("synth-sdks", help="Run 8-SDK synthesis via apple-cross-core.wasm")
    p_synth.add_argument("--core-wasm", required=True)
    p_synth.add_argument("--macos-sdk", required=True)
    p_synth.add_argument("--output-dir", required=True)
    p_synth.add_argument("--flat", action="store_true")

    p_build = sub.add_parser("build", help="Run fork-free 2-step WASI C/C++/ObjC compile + ld64.lld link")
    p_build.add_argument("--tools-dir", default="")
    p_build.add_argument("--target-os", default="ios")
    p_build.add_argument("--arch", default="")
    p_build.add_argument("--min-os-version", default="")
    p_build.add_argument("--sdk-root", default="")
    p_build.add_argument("--cxx", action="store_true")
    p_build.add_argument("--no-align-stroff", action="store_true")
    p_build.add_argument("compiler_args", nargs=argparse.REMAINDER)

    p_sign = sub.add_parser("codesign", help="Run pure-Rust codesign via apple-cross-core.wasm")
    p_sign.add_argument("--core-wasm", required=True)
    p_sign.add_argument("--target", required=True)
    p_sign.add_argument("--identifier", default="")
    p_sign.add_argument("--entitlements", default="")
    p_sign.add_argument("--deep", action="store_true")
    p_sign.add_argument("--hardened-runtime", action="store_true")

    p_pack = sub.add_parser("pack", help="Pack binary/bundle via apple-cross-core.wasm (zip-pack or udzo-compress)")
    p_pack.add_argument("--core-wasm", required=True)
    p_pack.add_argument("--mode", choices=("zip-pack", "udzo-compress"), default="zip-pack")
    p_pack.add_argument("--input", required=True)
    p_pack.add_argument("--output", required=True)

    p_up = sub.add_parser("upload-testflight", help="Upload signed .ipa/.pkg via pure-HTTPS src.asc_upload")
    p_up.add_argument("upload_args", nargs=argparse.REMAINDER)

    p_relay = sub.add_parser("relay", help="Send remote command/health check to iPhone/iPad a-Shell HTTPS 8765 relay")
    p_relay.add_argument("--url", required=True, help="https://<host>:8765")
    p_relay.add_argument("--token", default="", help="X-Token (or ASHELL_RELAY_TOKEN env var)")
    p_relay.add_argument("--ca-file", default="")
    p_relay.add_argument("--sni-hostname", default=ASHELL_RELAY_SNI_HOST)
    p_relay.add_argument("--allow-self-signed", action="store_true")
    p_relay.add_argument("--exec", dest="exec_cmd", default="")
    p_relay.add_argument("--cwd", default="")
    p_relay.add_argument("--output-file", default="")
    p_relay.add_argument("--spill-long-output", action="store_true")

    p_rinit = sub.add_parser(
        "ashell-relay-init",
        aliases=["relay-init"],
        help="Generate ~/Documents/.relay.json (0o600) with all 5 required a-Shell relay fields",
    )
    p_rinit.add_argument("--output", default="", help="Explicit config file path (default: ~/Documents/.relay.json)")
    p_rinit.add_argument("--home-dir", default="", help="Override home directory for ~/Documents/.relay.json")
    p_rinit.add_argument("--bind", default="", help="Bind address (default: 127.0.0.1)")
    p_rinit.add_argument("--port", type=int, default=None, help="HTTPS relay port (default: 8765; e.g. 8766 for mini)")
    p_rinit.add_argument("--mutual-tls", action="store_true", help="Enable mutualTLS (default: false)")
    p_rinit.add_argument("--token", default="", help="Explicit whitespace-free ASCII token (default: random 48 chars)")
    p_rinit.add_argument("--token-length", type=int, default=ASHELL_RELAY_DEFAULT_TOKEN_LEN)
    p_rinit.add_argument("--force", action="store_true", help="Overwrite existing .relay.json")

    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint (`python3 -m src.ashell_wasi_driver`)."""
    parser = _build_arg_parser()
    ns = parser.parse_args(argv)

    if ns.command == "detect":
        rt = detect_wasi_runtime()
        print(
            json.dumps(
                {
                    "is_ashell": rt.is_ashell,
                    "runtime_kind": rt.runtime_kind,
                    "runtime_bin": str(rt.runtime_bin) if rt.runtime_bin else "",
                    "tools_dir": str(rt.tools_dir),
                    "max_concurrency": rt.max_concurrency,
                    "git_command": rt.git_command,
                    "wasm_jit_port": rt.wasm_jit_port,
                    "relay_port": rt.relay_port,
                },
                indent=2,
            )
        )
        return 0

    if ns.command == "fetch":
        tc = fetch_llvm_apple_wasi_tools(
            dest_dir=ns.dest_dir or None,
            repo=ns.repo,
            release_tag=ns.release_tag,
            local_dist_dir=ns.local_dist_dir or None,
            local_core_wasm=ns.local_core_wasm or None,
            require_core_wasm=ns.require_core_wasm,
        )
        print(
            json.dumps(
                {
                    "tools_dir": str(tc.tools_dir),
                    "clang_wasm": str(tc.clang_wasm),
                    "ld64_lld_wasm": str(tc.ld64_lld_wasm),
                    "llvm_ar_wasm": str(tc.llvm_ar_wasm),
                    "llvm_lipo_wasm": str(tc.llvm_lipo_wasm),
                    "llvm_strip_wasm": str(tc.llvm_strip_wasm),
                    "clang_resource_dir": str(tc.clang_resource_dir),
                    "apple_cross_core_wasm": str(tc.apple_cross_core_wasm) if tc.apple_cross_core_wasm else "",
                },
                indent=2,
            )
        )
        return 0

    if ns.command == "synth-sdks":
        args = ["synth-sdks", "--macos-sdk", ns.macos_sdk, "--output-dir", ns.output_dir]
        if ns.flat:
            args.append("--flat")
        proc = run_core_wasm_command(
            args,
            core_wasm=ns.core_wasm,
            map_dirs=_collect_map_dirs([ns.macos_sdk, ns.output_dir]),
        )
        if proc.stdout:
            print(proc.stdout.strip())
        return 0

    if ns.command == "build":
        rt = detect_wasi_runtime()
        tdir = Path(ns.tools_dir) if ns.tools_dir else rt.tools_dir
        tc = WasiToolchainPaths(
            tools_dir=tdir,
            clang_wasm=tdir / "clang-apple.wasm",
            ld64_lld_wasm=tdir / "ld64-lld.wasm",
            llvm_ar_wasm=tdir / "llvm-ar.wasm",
            llvm_lipo_wasm=tdir / "llvm-lipo.wasm",
            llvm_strip_wasm=tdir / "llvm-strip.wasm",
            clang_resource_dir=tdir / "clang-resource",
            apple_cross_core_wasm=(tdir / OPTIONAL_CORE_WASM_ARTIFACT)
            if (tdir / OPTIONAL_CORE_WASM_ARTIFACT).is_file()
            else None,
        )
        c_args = [a for a in ns.compiler_args if a != "--"]
        res = compile_and_link_apple_wasi(
            c_args,
            toolchain=tc,
            runtime=rt,
            target_os=ns.target_os,
            arch=ns.arch,
            min_os_version=ns.min_os_version,
            sdk_root=ns.sdk_root or None,
            cxx_mode=ns.cxx,
            align_stroff=not ns.no_align_stroff,
        )
        print(json.dumps(res, indent=2))
        return 0

    if ns.command == "codesign":
        args = ["codesign"]
        if ns.deep:
            args.append("--deep")
        if ns.identifier:
            args.extend(["--identifier", ns.identifier])
        if ns.entitlements:
            args.extend(["--entitlements-xml-file", ns.entitlements])
        if ns.hardened_runtime:
            args.append("--hardened-runtime")
        args.append(ns.target)
        proc = run_core_wasm_command(
            args,
            core_wasm=ns.core_wasm,
            map_dirs=_collect_map_dirs([ns.target, ns.entitlements or None]),
        )
        if proc.stdout:
            print(proc.stdout.strip())
        return 0

    if ns.command == "pack":
        if ns.mode == "zip-pack":
            args = ["zip-pack", "--input", ns.input, "--output", ns.output]
        else:
            args = ["udzo-compress", "--input", ns.input, "--output", ns.output]
        proc = run_core_wasm_command(
            args,
            core_wasm=ns.core_wasm,
            map_dirs=_collect_map_dirs([ns.input, ns.output]),
        )
        if proc.stdout:
            print(proc.stdout.strip())
        return 0

    if ns.command == "upload-testflight":
        from src import asc_upload

        clean_args = [a for a in ns.upload_args if a != "--"]
        return asc_upload.main(clean_args)

    if ns.command == "relay":
        tok = ns.token or os.environ.get("ASHELL_RELAY_TOKEN", "")
        client = AShellRelayClient(
            ns.url,
            tok,
            ca_file=ns.ca_file or None,
            allow_self_signed=ns.allow_self_signed,
            sni_hostname=ns.sni_hostname,
        )
        out = (
            client.exec_command(
                ns.exec_cmd,
                cwd=ns.cwd,
                output_file=ns.output_file,
                spill_long_output=ns.spill_long_output,
            )
            if ns.exec_cmd
            else client.health()
        )
        print(json.dumps(out, indent=2))
        return 0

    if ns.command in ("ashell-relay-init", "relay-init"):
        out = init_ashell_relay_config(
            output_path=ns.output or None,
            home_dir=ns.home_dir or None,
            bind=ns.bind,
            port=ns.port,
            mutual_tls=ns.mutual_tls,
            token=ns.token,
            token_length=ns.token_length,
            force=ns.force,
        )
        print(json.dumps(out, indent=2))
        return 0

    return 2


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        log_error(str(exc))
        raise SystemExit(1)
