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
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Mapping, Sequence

from src.common import get_host_arch, log_info, log_warn, which_linux_tool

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
    """Compute a deterministic SHA-256 over Cargo manifests and all Rust source files."""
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


def _host_cache_tag() -> str:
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

    crate_dir = get_crate_dir()
    src_hash = compute_crate_source_hash(crate_dir)
    if not src_hash:
        return None

    cache_root = _resolve_tool_cache_dir(tool_cache_dir, env)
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
    cache_key = (
        explicit,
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
