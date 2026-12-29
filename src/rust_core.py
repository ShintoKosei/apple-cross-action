# SPDX-License-Identifier: Apache-2.0
"""Auto-built Rust acceleration core (`apple-cross-core`) discovery, caching, and CLI bridge.

Automatically compiles `crates/apple-cross-core` in `--release` mode when host
`cargo`/`rustc` is available, caches the binary by deterministic source-tree
content hash under `tool_cache`, and exposes zero-overhead wrappers for the 5
hot paths (`synth-sdks`, native multicall `driver`, `macho-align` /
`macho-verify`, `udzo-compress`, and `cache-gc`).

When Rust is unavailable, `APPLE_CROSS_DISABLE_RUST_CORE=1` is set, or compilation
fails for any reason, every helper returns `None` so callers transparently fall
back to the pure-Python implementation with identical semantics.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from src.common import (
    find_wasi_runtime,
    get_host_arch,
    is_ashell_environment,
    is_harmonyos_environment,
    log_info,
    log_warn,
    which_linux_tool,
)

_BINARY_STEM = "apple-cross-core"
_BINARY_NAME = f"{_BINARY_STEM}.exe" if os.name == "nt" else _BINARY_STEM
_MEMOIZED_BIN: dict[tuple[str, str, str, bool], Path | None] = {}


def is_rust_core_disabled(environ: Mapping[str, str] | None = None) -> bool:
    """Return True if `APPLE_CROSS_DISABLE_RUST_CORE` disables the Rust core."""
    env = os.environ if environ is None else environ
    raw = env.get("APPLE_CROSS_DISABLE_RUST_CORE", "").strip().lower()
    return raw in ("1", "true", "yes", "on")


def clear_rust_core_cache() -> None:
    """Clear in-process binary lookup memoization (primarily for unit tests)."""
    _MEMOIZED_BIN.clear()


def get_crate_dir() -> Path:
    """Return the path to `crates/apple-cross-core` inside this repository."""
    return Path(__file__).resolve().parent.parent / "crates" / _BINARY_STEM


def compute_crate_source_hash(crate_dir: Path | None = None) -> str:
    """Compute a deterministic SHA-256 over Cargo manifests and all Rust source files (including micro-workspace subcrates)."""
    root = crate_dir if crate_dir is not None else get_crate_dir()
    if not (root / "Cargo.toml").is_file():
        return ""
    h = hashlib.sha256()
    candidates: list[Path] = []
    for name in ("Cargo.toml", "Cargo.lock", "build.rs"):
        p = root / name
        if p.is_file():
            candidates.append(p)
    src_dir = root / "src"
    if src_dir.is_dir():
        candidates.extend(sorted(p for p in src_dir.rglob("*.rs") if p.is_file()))
    subcrates_dir = root / "subcrates"
    if subcrates_dir.is_dir():
        for fp in subcrates_dir.rglob("*"):
            if not fp.is_file():
                continue
            rel_parts = fp.relative_to(subcrates_dir).parts
            if "target" in rel_parts:
                continue
            if fp.name in ("Cargo.toml", "build.rs") or (
                fp.suffix == ".rs" and "src" in rel_parts[:-1]
            ):
                candidates.append(fp)
    for fp in sorted(set(candidates), key=lambda p: p.relative_to(root).as_posix()):
        rel = fp.relative_to(root).as_posix().encode("utf-8")
        h.update(rel + b"\x00")
        h.update(fp.read_bytes())
        h.update(b"\x00")
    return h.hexdigest()


def _resolve_tool_cache_dir(
    tool_cache_dir: str | Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> Path:
    if tool_cache_dir is not None and str(tool_cache_dir).strip():
        return Path(tool_cache_dir)
    env = os.environ if environ is None else environ
    for key in ("APPLE_CROSS_TOOL_CACHE", "RUNNER_TOOL_CACHE"):
        val = env.get(key, "").strip()
        if val:
            return Path(val)
    return Path.home() / ".cache" / "macos-cross-action"


def resolve_cargo_bin(environ: Mapping[str, str] | None = None) -> str | None:
    """Locate a working host `cargo` executable without leaking WSL /mnt/* binaries."""
    env = os.environ if environ is None else environ
    for key in ("APPLE_CROSS_CARGO", "CARGO"):
        val = env.get(key, "").strip()
        if val and Path(val).is_file():
            return val
    exe_name = "cargo.exe" if os.name == "nt" else "cargo"
    found = shutil.which(exe_name, path=env.get("PATH", "")) if os.name == "nt" else which_linux_tool("cargo", path=env.get("PATH", ""))
    if found and Path(found).is_file():
        return found
    home_cargo = Path.home() / ".cargo" / "bin" / exe_name
    if home_cargo.is_file():
        return str(home_cargo)
    return None


def sanitize_rustflags_for_harmonyos(raw_flags: str) -> str:
    """Strip `-C target-feature=+crt-static` so HarmonyOS `ohos-musl` links dynamically against `libc.so`."""
    if not raw_flags or "crt-static" not in raw_flags:
        return raw_flags
    is_encoded = "\x1f" in raw_flags
    if is_encoded:
        tokens = raw_flags.split("\x1f")
    else:
        try:
            tokens = shlex.split(raw_flags)
        except ValueError:
            tokens = raw_flags.split()

    out: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == "-C" and i + 1 < len(tokens) and tokens[i + 1].startswith("target-feature="):
            feat_val = tokens[i + 1][len("target-feature=") :]
            kept = [f for f in feat_val.split(",") if f.strip() and f.strip() != "+crt-static"]
            if kept:
                out.extend(["-C", f"target-feature={','.join(kept)}"])
            i += 2
            continue
        if tok.startswith("-Ctarget-feature="):
            feat_val = tok[len("-Ctarget-feature=") :]
            kept = [f for f in feat_val.split(",") if f.strip() and f.strip() != "+crt-static"]
            if kept:
                out.append(f"-Ctarget-feature={','.join(kept)}")
            i += 1
            continue
        out.append(tok)
        i += 1
    return "\x1f".join(out) if is_encoded else " ".join(out)


def configure_harmonyos_cargo_env(
    build_env: dict[str, str],
    *,
    hb_tools: Mapping[str, Any] | None = None,
    which_fn: Callable[[str], str | None] | None = None,
) -> dict[str, str]:
    """Harden Cargo build env on HarmonyOS 7 (`aarch64-unknown-linux-ohos`).

    - Strips `+crt-static` so binaries dynamically link `/lib/ld-musl-aarch64.so.1` (`libc.so`).
    - Wires `LD_LIBRARY_PATH` from discovered Harmonybrew library dirs.
    - When `cc` symlink is absent on `PATH` (default Harmonybrew layout), injects
      `CARGO_TARGET_AARCH64_UNKNOWN_LINUX_OHOS_LINKER=<hb_clang>`, `-C link-arg=-fuse-ld=lld`,
      and `-C target-feature=-crt-static` (plus split `opt/lld/bin` `-B` search dir).
    """
    for k in list(build_env.keys()):
        if k == "RUSTFLAGS" or k == "CARGO_ENCODED_RUSTFLAGS" or (
            k.startswith("CARGO_TARGET_") and k.endswith("_RUSTFLAGS")
        ):
            if k == "CARGO_ENCODED_RUSTFLAGS":
                parts = [p for p in build_env[k].split("\x1f") if "crt-static" not in p]
                build_env[k] = "\x1f".join(parts)
            else:
                build_env[k] = sanitize_rustflags_for_harmonyos(build_env[k])

    if hb_tools is None:
        from src.host_adapter import discover_harmonyos_tools

        hb_tools = discover_harmonyos_tools(build_env, probe_versions=False)

    hb_libs = hb_tools.get("ld_library_paths") or []
    if hb_libs:
        cur_ld = build_env.get("LD_LIBRARY_PATH", "").strip()
        joined = ":".join(str(p) for p in hb_libs)
        build_env["LD_LIBRARY_PATH"] = f"{joined}:{cur_ld}" if cur_ld else joined

    hb_clang = str(hb_tools.get("clang", "") or "").strip()
    hb_lld = str(hb_tools.get("ld.lld", "") or hb_tools.get("ld64.lld", "") or "").strip()
    path_str = build_env.get("PATH", "")
    has_cc = bool(
        which_fn("cc") if which_fn is not None else which_linux_tool("cc", path=path_str)
    )
    if hb_clang and (not has_cc or not build_env.get("CARGO_TARGET_AARCH64_UNKNOWN_LINUX_OHOS_LINKER", "").strip()):
        build_env.setdefault("CARGO_TARGET_AARCH64_UNKNOWN_LINUX_OHOS_LINKER", hb_clang)
        if not has_cc:
            build_env.setdefault("CC", hb_clang)
        rf_key = "CARGO_TARGET_AARCH64_UNKNOWN_LINUX_OHOS_RUSTFLAGS"
        cur_rf = sanitize_rustflags_for_harmonyos(build_env.get(rf_key, ""))
        extra_parts: list[str] = []
        if "-fuse-ld=lld" not in cur_rf:
            extra_parts.append("-C link-arg=-fuse-ld=lld")
        if hb_lld:
            lld_dir = str(Path(hb_lld).parent)
            if lld_dir and f"-B{lld_dir}" not in cur_rf:
                extra_parts.append(f"-C link-arg=-B{lld_dir}")
        if "target-feature=-crt-static" not in cur_rf:
            extra_parts.append("-C target-feature=-crt-static")
        if extra_parts:
            build_env[rf_key] = f"{cur_rf} {' '.join(extra_parts)}".strip()
    return build_env


def _is_ios_native_host(environ: Mapping[str, str] | None = None) -> bool:
    try:
        from src.host_adapter import is_ios_native_environment

        return is_ios_native_environment(environ)
    except Exception:
        return False


def find_native_ios_rust_core_binary(
    environ: Mapping[str, str] | None = None,
    *,
    procursus_prefix: str | Path | None = None,
    home_dir: str | Path | None = None,
    search_roots: Sequence[str | Path] | None = None,
) -> Path | None:
    """Locate a pre-built native `aarch64-apple-ios` Mach-O `apple-cross-core` for Track B."""
    env = os.environ if environ is None else environ
    for key in ("APPLE_CROSS_RUST_CORE_BIN", "APPLE_CROSS_IOS_CORE_BIN"):
        exp = env.get(key, "").strip()
        if exp:
            p = Path(exp)
            if p.is_file():
                return p.resolve()

    home = Path(home_dir) if home_dir is not None else Path(env.get("HOME", "").strip() or str(Path.home()))
    pref = (
        Path(procursus_prefix)
        if procursus_prefix is not None
        else Path(env.get("PROCURSUS_PREFIX", "").strip() or "/var/jb")
    )
    dirs: list[Path] = (
        [Path(r) for r in search_roots]
        if search_roots is not None
        else [
            pref / "usr" / "local" / "bin",
            pref / "usr" / "bin",
            Path("/usr/local/bin"),
            Path("/usr/bin"),
            home / ".cache" / "macos-cross-action" / _BINARY_STEM / "ios-native-arm64",
            home / ".local" / "bin",
            home / "Library" / "bin",
        ]
    )
    for d in dirs:
        for nm in (_BINARY_STEM, f"{_BINARY_STEM}-ios-arm64"):
            cand = d / nm
            try:
                if cand.is_file():
                    return cand.resolve()
            except OSError:
                continue

    for nm in (_BINARY_STEM, f"{_BINARY_STEM}-ios-arm64"):
        hit = shutil.which(nm, path=env.get("PATH", ""))
        if hit and Path(hit).is_file():
            return Path(hit).resolve()
    return None


def resolve_rust_core_execution_track(
    environ: Mapping[str, str] | None = None,
    *,
    binary: Path | None = None,
    wasm_path: Path | None = None,
    procursus_prefix: str | Path | None = None,
    home_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Resolve active Rust core track: Track B native iOS Mach-O vs Track A a-Shell WASI vs desktop."""
    env = os.environ if environ is None else environ
    if _is_ios_native_host(env):
        native_bin = binary or find_native_ios_rust_core_binary(
            env, procursus_prefix=procursus_prefix, home_dir=home_dir
        )
        return {
            "track": "ios-native",
            "skips_wasm": True,
            "binary": str(native_bin) if native_bin is not None else "",
            "wasm_path": "",
        }
    if is_ashell_environment(env):
        wb = wasm_path or get_rust_core_wasm(env)
        return {
            "track": "ashell-wasi",
            "skips_wasm": False,
            "binary": "",
            "wasm_path": str(wb) if wb is not None else "",
        }
    nb = binary or get_rust_core_binary(auto_build=False, environ=env)
    if nb is not None:
        return {"track": "native", "skips_wasm": True, "binary": str(nb), "wasm_path": ""}
    wb = wasm_path or get_rust_core_wasm(env)
    if wb is not None:
        return {"track": "wasi-fallback", "skips_wasm": False, "binary": "", "wasm_path": str(wb)}
    return {"track": "python-fallback", "skips_wasm": True, "binary": "", "wasm_path": ""}


def _host_cache_tag() -> str:
    if _is_ios_native_host():
        arch = get_host_arch()
        return f"ios-native-{'arm64' if arch in ('aarch64', 'arm64') else arch}"
    if is_harmonyos_environment():
        return f"harmonyos-{get_host_arch()}"
    os_tag = "windows" if os.name == "nt" else sys.platform
    return f"{os_tag}-{get_host_arch()}"


def _verify_core_binary(binary: Path) -> bool:
    if not binary.is_file():
        return False
    try:
        res = subprocess.run(
            [str(binary), "version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=False,
        )
        if res.returncode != 0:
            return False
        payload = json.loads(res.stdout.strip().splitlines()[-1])
        return bool(payload.get("ok")) and payload.get("name") == _BINARY_STEM
    except Exception:
        return False


def ensure_rust_core_binary(
    tool_cache_dir: str | Path | None = None,
    *,
    force_rebuild: bool = False,
    auto_build: bool = True,
    environ: Mapping[str, str] | None = None,
) -> Path | None:
    """Return path to cached `apple-cross-core(.exe)`, building `--release` on demand if cargo exists."""
    env = os.environ if environ is None else environ
    if is_rust_core_disabled(env):
        return None

    explicit = env.get("APPLE_CROSS_RUST_CORE_BIN", "").strip()
    if explicit:
        p_exp = Path(explicit)
        if p_exp.is_file():
            return p_exp.resolve()
        return None

    # Track B (Jailbroken iOS OpenSSH/Procursus & iDroid Root): use native aarch64-apple-ios Mach-O directly.
    if _is_ios_native_host(env):
        ios_native_bin = find_native_ios_rust_core_binary(env)
        if ios_native_bin is not None:
            return ios_native_bin

    # Track A (Unjailbroken a-Shell WASI): bypass native cargo build and let callers use apple-cross-core.wasm.
    if is_ashell_environment(env) and not _is_ios_native_host(env):
        return None

    crate_dir = get_crate_dir()
    src_hash = compute_crate_source_hash(crate_dir)
    if not src_hash:
        return None

    cache_root = _resolve_tool_cache_dir(tool_cache_dir, env)
    is_ohos = is_harmonyos_environment(env)
    if is_ohos:
        from src.host_adapter import resolve_executable_work_dir

        cache_root = resolve_executable_work_dir(
            cache_root,
            fallbacks=(
                Path.home() / ".cache" / "apple-cross-exec",
                Path(tempfile.gettempdir()) / "apple-cross-exec",
            ),
        )
    cached_bin = cache_root / _BINARY_STEM / _host_cache_tag() / src_hash[:16] / _BINARY_NAME
    if not force_rebuild and cached_bin.is_file():
        return cached_bin.resolve()

    # Fast reuse of a prebuilt target/release binary when already compiled against identical sources
    local_release = crate_dir / "target" / "release" / _BINARY_NAME
    local_stamp = crate_dir / "target" / "release" / ".apple-cross-core.hash"
    if (
        not force_rebuild
        and local_release.is_file()
        and local_stamp.is_file()
        and local_stamp.read_text(encoding="utf-8", errors="ignore").strip() == src_hash
    ):
        cached_bin.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(local_release, cached_bin)
        if os.name != "nt":
            try:
                cached_bin.chmod(0o755)
            except OSError:
                pass
        return cached_bin.resolve()

    if not auto_build:
        return None

    cargo_bin = resolve_cargo_bin(env)
    if not cargo_bin:
        return None

    target_dir = cache_root / _BINARY_STEM / _host_cache_tag() / "target"
    target_dir.mkdir(parents=True, exist_ok=True)
    build_env = dict(env)
    build_env.setdefault("CARGO_INCREMENTAL", "0")
    if is_ohos:
        configure_harmonyos_cargo_env(build_env)
    cargo_parent = str(Path(cargo_bin).parent)
    if cargo_parent and cargo_parent not in build_env.get("PATH", "").split(os.pathsep):
        build_env["PATH"] = f"{cargo_parent}{os.pathsep}{build_env.get('PATH', '')}"

    try:
        log_info(f"Building Rust core {_BINARY_STEM} ({src_hash[:12]}) via {cargo_bin}...")
        res = subprocess.run(
            [
                cargo_bin,
                "build",
                "--release",
                "--manifest-path",
                str(crate_dir / "Cargo.toml"),
                "--target-dir",
                str(target_dir),
            ],
            env=build_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=600,
            check=False,
        )
        built = target_dir / "release" / _BINARY_NAME
        if res.returncode != 0 or not built.is_file():
            log_warn(
                f"Rust core build failed (rc={res.returncode}); falling back to pure Python: "
                f"{(res.stderr or res.stdout)[-400:]}"
            )
            return None
        if not _verify_core_binary(built):
            log_warn("Built Rust core failed version self-check; falling back to pure Python.")
            return None

        cached_bin.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".core-", dir=str(cached_bin.parent))
        os.close(fd)
        tmp_p = Path(tmp_name)
        try:
            shutil.copy2(built, tmp_p)
            if os.name != "nt":
                tmp_p.chmod(0o755)
            os.replace(tmp_p, cached_bin)
        except Exception:
            tmp_p.unlink(missing_ok=True)
            raise
        return cached_bin.resolve()
    except Exception as exc:
        log_warn(f"Rust core auto-build skipped ({exc}); falling back to pure Python.")
        return None


def get_rust_core_binary(
    tool_cache_dir: str | Path | None = None,
    *,
    auto_build: bool = True,
    environ: Mapping[str, str] | None = None,
) -> Path | None:
    """Memoized lookup for `apple-cross-core(.exe)` (zero overhead on repeated calls)."""
    env = os.environ if environ is None else environ
    if is_rust_core_disabled(env):
        return None
    explicit = env.get("APPLE_CROSS_RUST_CORE_BIN", "").strip()
    ios_mode = "ios-native" if _is_ios_native_host(env) else ("ashell" if is_ashell_environment(env) else "std")
    cache_key = (
        f"{ios_mode}:{explicit}",
        str(tool_cache_dir or env.get("APPLE_CROSS_TOOL_CACHE", "") or env.get("RUNNER_TOOL_CACHE", "")),
        str(get_crate_dir()),
        auto_build,
    )
    if cache_key in _MEMOIZED_BIN:
        cached = _MEMOIZED_BIN[cache_key]
        if cached is None or cached.is_file():
            return cached
    resolved = ensure_rust_core_binary(
        tool_cache_dir=tool_cache_dir,
        auto_build=auto_build,
        environ=env,
    )
    _MEMOIZED_BIN[cache_key] = resolved
    return resolved


def _run_json_subcommand(
    binary: Path,
    args: Sequence[str],
    *,
    timeout: int = 600,
    env: Mapping[str, str] | None = None,
    return_on_error: bool = False,
) -> dict[str, Any] | None:
    try:
        proc = subprocess.run(
            [str(binary), *args],
            env=dict(env) if env is not None else None,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except Exception:
        return None
    stdout_lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    if not stdout_lines:
        return None
    try:
        parsed = json.loads(stdout_lines[-1])
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict):
        return None
    if proc.returncode == 0 and parsed.get("ok") is True:
        return parsed
    if return_on_error:
        parsed.setdefault("_returncode", proc.returncode)
        return parsed
    return None


def run_rust_synth_sdks(
    *,
    macos_sdk: Path,
    output_dir: Path | None = None,
    sdk_output: Path | None = None,
    platforms: str | Sequence[str] = "all",
    ios_deploy: str = "16.0",
    watchos_deploy: str = "10.0",
    tvos_deploy: str = "17.0",
    visionos_deploy: str = "2.0",
    deploy: str | None = None,
    runtime_swift_root: Path | None = None,
    flat: bool | None = None,
    force: bool = False,
    threads: int | None = None,
    binary: Path | None = None,
) -> dict[str, Any] | None:
    """Delegate Apple SDK synthesis (`schema=40`) to `apple-cross-core synth-sdks`."""
    core_bin = binary or get_rust_core_binary()
    if core_bin is None:
        return None
    plat_arg = platforms if isinstance(platforms, str) else ",".join(platforms)
    cmd = ["synth-sdks", "--macos-sdk", str(macos_sdk), "--platforms", plat_arg]
    if sdk_output is not None:
        cmd.extend(["--sdk-output", str(sdk_output)])
    elif output_dir is not None:
        cmd.extend(["--output-dir", str(output_dir)])
    else:
        return None
    if deploy:
        cmd.extend(["--deploy", deploy])
    else:
        cmd.extend(
            [
                "--ios-deploy",
                ios_deploy,
                "--watchos-deploy",
                watchos_deploy,
                "--tvos-deploy",
                tvos_deploy,
                "--visionos-deploy",
                visionos_deploy,
            ]
        )
    if runtime_swift_root is not None and runtime_swift_root.is_dir():
        cmd.extend(["--runtime-swift-root", str(runtime_swift_root)])
    if flat is True:
        cmd.append("--flat")
    elif flat is False:
        cmd.append("--symlinks")
    if force:
        cmd.append("--force")
    if threads is not None and threads > 0:
        cmd.extend(["--threads", str(threads)])
    return _run_json_subcommand(core_bin, cmd, timeout=600)


def install_rust_multicall_driver(
    bin_dir: Path,
    stem: str,
    driver_config: Mapping[str, Any],
    *,
    binary: Path | None = None,
) -> Path | None:
    """Install a native `argv[0]` multicall driver (`<stem>(.exe)`) backed by `apple-cross-core`.

    Uses hardlinks (`os.link`) when on the same volume with transparent `shutil.copy2`
    fallback so Windows NTFS remains strictly zero-ReparsePoint.
    """
    core_bin = binary or get_rust_core_binary()
    if core_bin is None or not core_bin.is_file():
        return None
    bin_dir.mkdir(parents=True, exist_ok=True)
    exe_suffix = ".exe" if os.name == "nt" else ""
    dst_exe = bin_dir / f"{stem}{exe_suffix}"
    if dst_exe.exists() or dst_exe.is_symlink():
        try:
            dst_exe.unlink()
        except OSError:
            pass
    linked = False
    if hasattr(os, "link"):
        try:
            os.link(core_bin, dst_exe)
            linked = True
        except (AttributeError, OSError, NotImplementedError):
            linked = False
    if not linked:
        shutil.copy2(core_bin, dst_exe)
    if os.name != "nt":
        try:
            dst_exe.chmod(0o755)
        except OSError:
            pass

    manifest_path = bin_dir / ".apple-cross-drivers.json"
    manifest: dict[str, Any] = {"drivers": {}}
    if manifest_path.is_file():
        try:
            existing = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(existing, dict):
                if isinstance(existing.get("drivers"), dict):
                    manifest = existing
                else:
                    manifest = {"drivers": existing}
        except (OSError, json.JSONDecodeError):
            manifest = {"drivers": {}}
    manifest["drivers"][stem] = dict(driver_config)
    manifest_path.write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return dst_exe


def run_rust_macho_align(
    paths: Sequence[str | Path],
    *,
    check_only: bool = False,
    binary: Path | None = None,
) -> dict[str, Any] | None:
    """Delegate 64-bit / Universal2 Mach-O `LC_SYMTAB.stroff` alignment to `apple-cross-core macho-align`."""
    core_bin = binary or get_rust_core_binary()
    if core_bin is None or not paths:
        return None
    cmd = ["macho-align", *(str(p) for p in paths)]
    if check_only:
        cmd.append("--check-only")
    return _run_json_subcommand(core_bin, cmd, timeout=300)


def run_rust_macho_verify(
    paths: Sequence[str | Path],
    *,
    arches: Sequence[str] | None = None,
    platform: str | None = None,
    filetypes: Sequence[str] | None = None,
    require_codesign: bool = True,
    strict_codesign: bool = False,
    check_linkage: bool = False,
    check_nested: bool = False,
    bundle_root: Path | None = None,
    executable_dir: Path | None = None,
    entitlements: Path | None = None,
    require_authentic_ui: bool = False,
    ui_stack: str = "",
    min_bytes: int | None = None,
    binary: Path | None = None,
) -> dict[str, Any] | None:
    """Delegate Mach-O structural/linkage/F24/F25/authenticity verification to `apple-cross-core macho-verify`."""
    core_bin = binary or get_rust_core_binary()
    if core_bin is None or not paths:
        return None
    cmd = ["macho-verify", *(str(p) for p in paths)]
    if arches:
        cmd.extend(["--arch", ",".join(arches)])
    if platform:
        cmd.extend(["--platform", platform])
    if filetypes:
        cmd.extend(["--filetype", ",".join(filetypes)])
    cmd.append("--require-codesign" if require_codesign else "--no-require-codesign")
    if strict_codesign:
        cmd.append("--strict-codesign")
    cmd.append("--check-linkage" if check_linkage else "--no-check-linkage")
    cmd.append("--check-nested" if check_nested else "--no-check-nested")
    if bundle_root is not None:
        cmd.extend(["--bundle-root", str(bundle_root)])
    if executable_dir is not None:
        cmd.extend(["--executable-dir", str(executable_dir)])
    if entitlements is not None:
        cmd.extend(["--entitlements", str(entitlements)])
    if require_authentic_ui:
        cmd.append("--require-authentic-ui")
    if ui_stack.strip():
        cmd.extend(["--ui-stack", ui_stack.strip()])
    if min_bytes is not None and int(min_bytes) > 0:
        cmd.extend(["--min-bytes", str(int(min_bytes))])
    return _run_json_subcommand(core_bin, cmd, timeout=300, return_on_error=True)


def run_rust_udzo_compress(
    *,
    input_image: Path,
    output_dmg: Path,
    volume_name: str = "",
    level: int = 6,
    deterministic: bool = True,
    threads: int | None = None,
    binary: Path | None = None,
) -> dict[str, Any] | None:
    """Delegate parallel UDIF UDZO zlib compression + mish/koly assembly to `apple-cross-core udzo-compress`."""
    core_bin = binary or get_rust_core_binary()
    if core_bin is None:
        return None
    cmd = [
        "udzo-compress",
        "--input",
        str(input_image),
        "--output",
        str(output_dmg),
        "--level",
        str(max(1, min(9, int(level)))),
        "--deterministic" if deterministic else "--no-deterministic",
    ]
    if volume_name.strip():
        cmd.extend(["--volume-name", volume_name.strip()])
    if threads is not None and threads > 0:
        cmd.extend(["--threads", str(threads)])
    return _run_json_subcommand(core_bin, cmd, timeout=600)


def run_rust_cache_gc(
    *,
    cache_dir: Path,
    max_size_gib: float = 20.0,
    max_size_bytes: int | None = None,
    max_unused_days: float = 7.0,
    max_unused_secs: int | None = None,
    dry_run: bool = False,
    binary: Path | None = None,
) -> dict[str, Any] | None:
    """Delegate LRU + lock-safe shared-spm cache garbage collection to `apple-cross-core cache-gc`."""
    core_bin = binary or get_rust_core_binary()
    if core_bin is None:
        return None
    cmd = ["cache-gc", "--cache-dir", str(cache_dir)]
    if max_size_bytes is not None:
        cmd.extend(["--max-size-bytes", str(int(max_size_bytes))])
    else:
        cmd.extend(["--max-size-gib", str(max_size_gib)])
    if max_unused_secs is not None:
        cmd.extend(["--max-unused-secs", str(int(max_unused_secs))])
    else:
        cmd.extend(["--max-unused-days", str(max_unused_days)])
    if dry_run:
        cmd.append("--dry-run")
    return _run_json_subcommand(core_bin, cmd, timeout=300)


def run_rust_entitlements_sanitize(
    *,
    input_path: Path,
    output_path: Path,
    mode: str = "adhoc",
    bundle_id: str = "",
    team_id: str = "",
    profile_path: Path | None = None,
    preserve_raw: bool = False,
    binary: Path | None = None,
) -> dict[str, Any] | None:
    """Delegate iOS entitlements sanitization (F27) to `apple-cross-core entitlements-sanitize`."""
    core_bin = binary or get_rust_core_binary()
    if core_bin is None:
        return None
    cmd = [
        "entitlements-sanitize",
        "--input",
        str(input_path),
        "--output",
        str(output_path),
        "--mode",
        mode.strip().lower() or "adhoc",
    ]
    if bundle_id.strip():
        cmd.extend(["--bundle-id", bundle_id.strip()])
    if team_id.strip():
        cmd.extend(["--team-id", team_id.strip()])
    if profile_path is not None:
        cmd.extend(["--profile", str(profile_path)])
    if preserve_raw:
        cmd.append("--preserve-raw")
    return _run_json_subcommand(core_bin, cmd, timeout=60, return_on_error=True)


def run_rust_certs_inspect(
    *,
    p12_path: Path,
    password: str = "",
    password_file: Path | None = None,
    binary: Path | None = None,
) -> dict[str, Any] | None:
    """Delegate PKCS#12 multi-identity SHA-1 inspection to `apple-cross-core certs-inspect`."""
    core_bin = binary or get_rust_core_binary()
    if core_bin is None:
        return None
    cmd = ["certs-inspect", "--p12", str(p12_path)]
    tmp_dir: tempfile.TemporaryDirectory[str] | None = None
    try:
        if password_file is not None:
            cmd.extend(["--password-file", str(password_file)])
        elif password != "":
            tmp_dir = tempfile.TemporaryDirectory(prefix="apple-cross-p12pw-")
            pw_path = Path(tmp_dir.name) / "p12.pass"
            pw_path.write_bytes(password.encode("utf-8"))
            if os.name != "nt":
                os.chmod(pw_path, 0o600)
            cmd.extend(["--password-file", str(pw_path)])
        return _run_json_subcommand(core_bin, cmd, timeout=60, return_on_error=True)
    finally:
        if tmp_dir is not None:
            tmp_dir.cleanup()


def run_rust_fetch_clt_range(
    *,
    url: str,
    output_path: Path,
    sha256: str = "",
    range_start: int | None = None,
    range_end: int | None = None,
    extract_prefixes: Sequence[str] | None = None,
    fallback_full: bool = True,
    binary: Path | None = None,
) -> dict[str, Any] | None:
    """Delegate HTTP Range partial fetch to `apple-cross-core fetch-clt-range`."""
    core_bin = binary or get_rust_core_binary()
    if core_bin is None:
        return None
    cmd = [
        "fetch-clt-range",
        "--url",
        url,
        "--output",
        str(output_path),
    ]
    if sha256.strip():
        cmd.extend(["--sha256", sha256.strip().lower()])
    if range_start is not None:
        cmd.extend(["--range-start", str(int(range_start))])
    if range_end is not None:
        cmd.extend(["--range-end", str(int(range_end))])
    if extract_prefixes:
        cleaned = [p.strip() for p in extract_prefixes if p.strip()]
        if cleaned:
            cmd.extend(["--extract-prefixes", ",".join(cleaned)])
    if fallback_full:
        cmd.append("--fallback-full")
    return _run_json_subcommand(core_bin, cmd, timeout=300, return_on_error=True)


def run_rust_doctor(
    *,
    project_dir: Path | None = None,
    github_annotations: bool = False,
    json_output: bool = True,
    binary: Path | None = None,
) -> dict[str, Any] | None:
    """Delegate project/environment preflight diagnosis to `apple-cross-core doctor`."""
    core_bin = binary or get_rust_core_binary()
    if core_bin is None:
        return None
    cmd = ["doctor"]
    if project_dir is not None:
        cmd.extend(["--project-dir", str(project_dir)])
    if github_annotations:
        cmd.append("--github-annotations")
    if json_output:
        cmd.append("--json")
    return _run_json_subcommand(core_bin, cmd, timeout=60, return_on_error=True)


def run_rust_framework_symlinks(
    *,
    root_dir: Path,
    binary: Path | None = None,
) -> dict[str, Any] | None:
    """Delegate Versioned `.framework` virtual symlink planning to `apple-cross-core framework-symlinks`."""
    core_bin = binary or get_rust_core_binary()
    if core_bin is None:
        return None
    cmd = ["framework-symlinks", "--root", str(root_dir)]
    res = _run_json_subcommand(core_bin, cmd, timeout=60, return_on_error=False)
    if isinstance(res, dict) and res.get("ok") is True and isinstance(res.get("symlinks"), list):
        return res
    return None


def run_rust_zip_pack(
    *,
    input_dir: Path,
    output_zip: Path,
    restore_framework_symlinks: bool = True,
    deterministic: bool = True,
    level: int = 6,
    binary: Path | None = None,
) -> dict[str, Any] | None:
    """Delegate pure-Rust macOS `.zip` packing with virtual POSIX symlinks to `apple-cross-core zip-pack`."""
    core_bin = binary or get_rust_core_binary()
    if core_bin is None:
        return None
    cmd = [
        "zip-pack",
        "--input",
        str(input_dir),
        "--output",
        str(output_zip),
        "--level",
        str(max(1, min(9, int(level)))),
    ]
    if restore_framework_symlinks:
        cmd.append("--restore-framework-symlinks")
    if deterministic:
        cmd.append("--deterministic")
    res = _run_json_subcommand(core_bin, cmd, timeout=600, return_on_error=False)
    if isinstance(res, dict) and res.get("ok") is True and output_zip.is_file():
        return res
    return None


def get_rust_core_wasm(environ: Mapping[str, str] | None = None) -> Path | None:
    """Locate `apple-cross-core.wasm` for iOS a-Shell / HarmonyOS WASI execution."""
    env = os.environ if environ is None else environ
    if is_rust_core_disabled(env):
        return None
    explicit = env.get("APPLE_CROSS_RUST_CORE_WASM", "").strip()
    if explicit:
        p = Path(explicit)
        if p.is_file():
            return p
    candidates: list[Path] = []
    home_val = env.get("HOME", "").strip()
    if home_val:
        candidates.append(Path(home_val) / "Library" / "bin" / "apple-cross-core.wasm")
        candidates.append(Path(home_val) / ".cache" / "macos-cross-action" / "wasi" / "apple-cross-core.wasm")
    cache_root = _resolve_tool_cache_dir(environ=env)
    candidates.append(cache_root / "wasi" / "apple-cross-core.wasm")
    candidates.append(get_crate_dir() / "target" / "wasm32-wasip1" / "release" / "apple-cross-core.wasm")
    for cand in candidates:
        try:
            if cand.is_file():
                return cand
        except OSError:
            continue
    return None


def _run_wasi_json_subcommand(
    wasm_path: Path,
    sub_args: Sequence[str],
    *,
    preopen_dirs: Sequence[str | Path] = (),
    timeout: int = 300,
    return_on_error: bool = False,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any] | None:
    """Execute an `apple-cross-core.wasm` subcommand via iOS a-Shell driver or host WASI runtime."""
    env = os.environ if environ is None else environ
    if is_ashell_environment(env) and not _is_ios_native_host(env):
        try:
            import importlib

            ashell_mod = importlib.import_module("src.ashell_wasi_driver")
            runner = getattr(ashell_mod, "run_wasi_tool", None)
            if callable(runner):
                proc = runner(
                    str(wasm_path),
                    list(sub_args),
                    preopen_dirs=[str(d) for d in preopen_dirs],
                    capture_output=True,
                    environ=env,
                )
                stdout = getattr(proc, "stdout", "") if not isinstance(proc, str) else proc
                rc = getattr(proc, "returncode", 0) if not isinstance(proc, str) else 0
                lines = [ln.strip() for ln in str(stdout).splitlines() if ln.strip()]
                if lines and (rc == 0 or return_on_error):
                    parsed = json.loads(lines[-1])
                    if isinstance(parsed, dict):
                        return parsed
        except Exception:
            pass

    wasi_rt = find_wasi_runtime(env)
    if not wasi_rt:
        return None

    dirs: list[str] = []
    for raw_d in preopen_dirs:
        s = str(raw_d).strip()
        if s and s not in dirs:
            dirs.append(s)

    def _to_guest(raw_p: str) -> str:
        norm = raw_p.replace("\\", "/")
        if len(norm) >= 2 and norm[0].isalpha() and norm[1] == ":":
            return f"/{norm[0].lower()}{norm[2:]}"
        return norm

    mapped_args: list[str] = []
    if os.name == "nt" and dirs:
        norm_pairs = [(d.replace("\\", "/").rstrip("/"), _to_guest(d).rstrip("/")) for d in dirs]
        for tok in sub_args:
            t_norm = tok.replace("\\", "/")
            replaced = tok
            for h_pre, g_pre in norm_pairs:
                if t_norm.lower() == h_pre.lower():
                    replaced = g_pre
                    break
                if t_norm.lower().startswith(h_pre.lower() + "/"):
                    replaced = g_pre + t_norm[len(h_pre) :]
                    break
            mapped_args.append(replaced)
    else:
        mapped_args = list(sub_args)

    rt_name = Path(wasi_rt).name.lower()
    if "iwasm" in rt_name:
        cmd: list[str] = [wasi_rt]
        for d in dirs:
            cmd.append(f"--dir={d}" if os.name != "nt" else f"--dir={d}::{_to_guest(d)}")
        cmd.extend([str(wasm_path), *mapped_args])
    else:
        cmd = [wasi_rt, "run"]
        for d in dirs:
            cmd.append(f"--dir={d}" if os.name != "nt" else f"--dir={d}::{_to_guest(d)}")
        cmd.extend([str(wasm_path), *mapped_args])

    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None

    lines = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
    if not lines:
        return None
    try:
        parsed = json.loads(lines[-1])
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict):
        return None
    if res.returncode != 0 and not return_on_error:
        return None
    return parsed


def run_rust_codesign_adhoc(
    target_path: str | Path,
    *,
    identifier: str = "",
    entitlements_xml_file: str | Path = "",
    hardened_runtime: bool = False,
    deep: bool = True,
    binary: Path | None = None,
) -> dict[str, Any] | None:
    """Delegate zero-dependency pure-Rust ad-hoc signing to `apple-cross-core codesign-adhoc`."""
    core_bin = binary or get_rust_core_binary()
    wasm_bin = None if core_bin is not None else get_rust_core_wasm()
    if core_bin is None and wasm_bin is None:
        return None
    cmd: list[str] = ["codesign-adhoc", str(target_path)]
    preopens: list[Path] = [Path(target_path).resolve().parent]
    if identifier.strip():
        cmd.extend(["--identifier", identifier.strip()])
    ent_raw = str(entitlements_xml_file).strip()
    if ent_raw:
        # Strip optional rcodesign `main:` scope prefix if passed by a caller
        if ent_raw.startswith("main:"):
            ent_raw = ent_raw[len("main:") :]
        cmd.extend(["--entitlements-xml-file", ent_raw])
        preopens.append(Path(ent_raw).resolve().parent)
    if hardened_runtime:
        cmd.append("--hardened-runtime")
    if deep:
        cmd.append("--deep")
    if core_bin is not None:
        res = _run_json_subcommand(core_bin, cmd, timeout=300, return_on_error=False)
    else:
        assert wasm_bin is not None
        res = _run_wasi_json_subcommand(wasm_bin, cmd, preopen_dirs=preopens, timeout=300, return_on_error=False)
    if isinstance(res, dict) and res.get("ok") is True:
        return res
    return None


def run_rust_codesign(
    target_path: str | Path,
    *,
    identifier: str = "",
    entitlements_xml_file: str | Path = "",
    hardened_runtime: bool = False,
    deep: bool = True,
    p12_file: str | Path = "",
    p12_password_file: str | Path = "",
    cert_sha1: str = "",
    binary: Path | None = None,
    wasm_path: Path | None = None,
) -> dict[str, Any] | None:
    """Delegate signing to `apple-cross-core codesign` (native or WASI), falling back to `codesign-adhoc`."""
    core_bin = binary if binary is not None else (None if wasm_path is not None else get_rust_core_binary())
    wasm_bin = wasm_path or (None if core_bin is not None else get_rust_core_wasm())
    if core_bin is None and wasm_bin is None:
        return None
    cmd: list[str] = ["codesign", str(target_path)]
    preopens: list[Path] = [Path(target_path).resolve().parent]
    if identifier.strip():
        cmd.extend(["--identifier", identifier.strip()])
    ent_raw = str(entitlements_xml_file).strip()
    if ent_raw:
        if ent_raw.startswith("main:"):
            ent_raw = ent_raw[len("main:") :]
        cmd.extend(["--entitlements-xml-file", ent_raw])
        preopens.append(Path(ent_raw).resolve().parent)
    if hardened_runtime:
        cmd.append("--hardened-runtime")
    if deep:
        cmd.append("--deep")
    p12_raw = str(p12_file).strip()
    if p12_raw:
        cmd.extend(["--p12-file", p12_raw])
        preopens.append(Path(p12_raw).resolve().parent)
    pw_raw = str(p12_password_file).strip()
    if pw_raw:
        cmd.extend(["--p12-password-file", pw_raw])
        preopens.append(Path(pw_raw).resolve().parent)
    if cert_sha1.strip():
        cmd.extend(["--cert-sha1", cert_sha1.strip()])

    if core_bin is not None:
        res = _run_json_subcommand(core_bin, cmd, timeout=300, return_on_error=False)
    else:
        assert wasm_bin is not None
        res = _run_wasi_json_subcommand(wasm_bin, cmd, preopen_dirs=preopens, timeout=300, return_on_error=False)
    if isinstance(res, dict) and res.get("ok") is True:
        return res
    if not p12_raw:
        return run_rust_codesign_adhoc(
            target_path,
            identifier=identifier,
            entitlements_xml_file=entitlements_xml_file,
            hardened_runtime=hardened_runtime,
            deep=deep,
            binary=core_bin,
        )
    return None


def run_rust_asc_jwt(
    *,
    key_id: str,
    issuer_id: str,
    private_key_pem: str = "",
    private_key_file: str | Path | None = None,
    private_key_base64: str = "",
    audience: str = "appstoreconnect-v1",
    ttl: int = 1140,
    binary: Path | None = None,
    wasm_path: Path | None = None,
) -> dict[str, Any] | None:
    """Delegate pure-Rust ES256 App Store Connect JWT generation to `apple-cross-core asc-jwt` (native or WASI)."""
    core_bin = binary if binary is not None else (None if wasm_path is not None else get_rust_core_binary())
    wasm_bin = wasm_path or (None if core_bin is not None else get_rust_core_wasm())
    if core_bin is None and wasm_bin is None:
        return None

    tmp_dir: tempfile.TemporaryDirectory[str] | None = None
    try:
        cmd: list[str] = [
            "asc-jwt",
            "--key-id",
            key_id.strip(),
            "--issuer-id",
            issuer_id.strip(),
            "--audience",
            audience.strip() or "appstoreconnect-v1",
            "--ttl",
            str(int(ttl)),
        ]
        preopens: list[Path] = []
        if private_key_file is not None and str(private_key_file).strip():
            kf = Path(private_key_file).resolve()
            cmd.extend(["--private-key-file", str(kf)])
            preopens.append(kf.parent)
        elif private_key_pem.strip():
            tmp_dir = tempfile.TemporaryDirectory(prefix="apple-cross-asc-p8-")
            p8_path = Path(tmp_dir.name) / "AuthKey.p8"
            p8_path.write_text(private_key_pem.strip() + "\n", encoding="utf-8", newline="\n")
            if os.name != "nt":
                try:
                    os.chmod(p8_path, 0o600)
                except OSError:
                    pass
            cmd.extend(["--private-key-file", str(p8_path)])
            preopens.append(p8_path.parent)
        elif private_key_base64.strip():
            cmd.extend(["--private-key-base64", private_key_base64.strip()])
        else:
            return None

        if core_bin is not None:
            res = _run_json_subcommand(core_bin, cmd, timeout=30, return_on_error=False)
        else:
            assert wasm_bin is not None
            res = _run_wasi_json_subcommand(wasm_bin, cmd, preopen_dirs=preopens, timeout=30, return_on_error=False)
        if isinstance(res, dict) and res.get("ok") is True and isinstance(res.get("token"), str) and res["token"]:
            return res
        return None
    finally:
        if tmp_dir is not None:
            tmp_dir.cleanup()
