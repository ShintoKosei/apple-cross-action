"""Local Linux and WSL2 CLI (`bin/macos-cross`) with persistent native ext4 caching."""

from __future__ import annotations

import argparse
import importlib
import json
import os
import shlex
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any, Mapping, Sequence

from src.common import (
    enforce_apple_sdk_license,
    get_host_arch,
    is_wsl_environment,
    log_error,
    log_info,
    resolve_effective_deployment_target,
    resolve_local_cache_dir,
    sanitize_wsl_path,
)
from src.export_env import export_toolchain_env
from src.fetch_apple_clt import stage_sdk
from src.setup_tools import (
    LIBDMG_COMMIT_SHA,
    RCODESIGN_VERSION,
    install_apt_packages,
    install_libdmg_hfsplus,
    install_nsh,
    install_rcodesign,
    install_swift_toolchain,
)

STATE_FILE_NAME = "state.json"
STATE_SCHEMA_VERSION = 1


def _load_state(cache_dir: Path) -> dict[str, Any] | None:
    state_path = cache_dir / STATE_FILE_NAME
    if not state_path.is_file():
        return None
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("schema_version") == STATE_SCHEMA_VERSION:
            return data
    except Exception:
        return None
    return None


def _save_state(cache_dir: Path, state: Mapping[str, Any]) -> Path:
    cache_dir.mkdir(parents=True, exist_ok=True)
    state_path = cache_dir / STATE_FILE_NAME
    tmp_path = cache_dir / f"{STATE_FILE_NAME}.tmp"
    tmp_path.write_text(
        json.dumps(dict(state), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    os.replace(tmp_path, state_path)
    return state_path


def _core_cache_is_valid(
    state: Mapping[str, Any],
    args: argparse.Namespace,
    *,
    effective_deployment_target: str,
) -> bool:
    if state.get("arch") != get_host_arch():
        return False
    if state.get("deployment_target") != effective_deployment_target:
        return False
    if state.get("sdk_major_version", "") != args.sdk_major_version:
        return False
    if state.get("sdk_archive_url", "") != args.sdk_archive_url:
        return False
    if args.local_sdk_path.strip():
        expected_local = str(Path(os.path.abspath(args.local_sdk_path.strip())))
        if state.get("local_sdk_path", "") != expected_local:
            return False
    elif state.get("local_sdk_path", ""):
        return False

    required_paths = (
        state.get("sdk_path", ""),
        state.get("rcodesign_path", ""),
        state.get("dmg_path", ""),
        state.get("bin_dir", ""),
        state.get("cmake_toolchain_arm64", ""),
        state.get("cmake_toolchain_x64", ""),
    )
    if not all(p and Path(p).exists() for p in required_paths):
        return False

    if not getattr(args, "no_codesign_shim", False):
        shim = state.get("codesign_shim_path", "")
        if not shim or not Path(shim).exists():
            return False

    if args.install_swift:
        swift_info = state.get("swift") or {}
        if not swift_info.get("bundle_path") or not Path(swift_info["bundle_path"]).exists():
            return False
        if args.swift_version.strip() and swift_info.get("requested_version") != args.swift_version.strip():
            return False

    if getattr(args, "install_nsh", False):
        nsh_info = state.get("nsh") or {}
        if not nsh_info.get("nsh_path") or not Path(nsh_info["nsh_path"]).exists():
            return False
        req_nsh = getattr(args, "nsh_version", "").strip() or "latest"
        if nsh_info.get("nsh_version") != req_nsh:
            return False

    return True


def _kotlin_cache_is_valid(state: Mapping[str, Any], args: argparse.Namespace) -> bool:
    kn = state.get("kotlin_native")
    if not isinstance(kn, dict):
        return False
    if kn.get("kotlin_version") != args.kotlin_version:
        return False
    if kn.get("compose_version", "") != args.compose_version:
        return False
    if kn.get("targets") != args.targets:
        return False
    for key in ("konan_dir", "init_script", "overlay_repo"):
        p = kn.get(key, "")
        if not p or not Path(p).exists():
            return False
    return True


def _parse_github_output_file(path: Path) -> dict[str, str]:
    results: dict[str, str] = {}
    if not path.is_file():
        return results
    lines = path.read_text(encoding="utf-8").splitlines()
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        if "<<" in line and "=" not in line.split("<<", 1)[0]:
            key, delim = line.split("<<", 1)
            idx += 1
            buf: list[str] = []
            while idx < len(lines) and lines[idx] != delim:
                buf.append(lines[idx])
                idx += 1
            results[key.strip()] = "\n".join(buf)
        elif "=" in line:
            key, val = line.split("=", 1)
            results[key.strip()] = val
        idx += 1
    return results


def _scrub_manifest_paths(manifest_path: Path) -> None:
    """Wipe temporary secret/scratch files listed in a local-CLI scrub manifest."""
    if not manifest_path.is_file():
        return
    try:
        raw_lines = manifest_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for raw in raw_lines:
        target = raw.strip()
        if not target:
            continue
        p = Path(target)
        try:
            if p.is_symlink() or p.is_file():
                p.unlink(missing_ok=True)
            elif p.is_dir():
                shutil.rmtree(p, ignore_errors=True)
        except OSError:
            pass
    manifest_path.unlink(missing_ok=True)


def _run_kotlin_native_local(
    cache_dir: Path,
    state: Mapping[str, Any],
    args: argparse.Namespace,
) -> dict[str, str]:
    konan_dir = cache_dir / "konan"
    overlay_dir = cache_dir / "kotlin-overlay"
    konan_dir.mkdir(parents=True, exist_ok=True)
    overlay_dir.mkdir(parents=True, exist_ok=True)

    env_vars = dict(state.get("env_vars") or {})
    sdk_path = str(state.get("sdk_path") or env_vars.get("MACOSX_SDKROOT") or "")
    ios_sdk = args.ios_sdk_path.strip() or str(env_vars.get("IPHONEOS_SDKROOT") or "")
    ios_sim_sdk = args.ios_simulator_sdk_path.strip() or str(
        env_vars.get("IPHONESIMULATOR_SDKROOT") or ""
    )

    tmp_dir = Path(tempfile.mkdtemp(prefix="macos-cross-kn-out-"))
    out_file = tmp_dir / "github_output"
    out_file.write_text("", encoding="utf-8")

    saved_env = dict(os.environ)
    try:
        # Ensure is_github_actions() stays False during local CLI Kotlin/Native setup
        os.environ.pop("GITHUB_ACTIONS", None)
        os.environ.pop("GITHUB_ENV", None)
        os.environ["GITHUB_OUTPUT"] = str(out_file)
        os.environ["MACOS_CROSS_LOCAL_CACHE_DIR"] = str(cache_dir)
        os.environ["MACOS_CROSS_KOTLIN_OVERLAY_DIR"] = str(overlay_dir)
        os.environ["INPUT_KOTLIN-VERSION"] = args.kotlin_version
        os.environ["INPUT_COMPOSE-VERSION"] = args.compose_version
        os.environ["INPUT_TARGETS"] = args.targets
        os.environ["INPUT_KONAN-DATA-DIR"] = str(konan_dir)
        os.environ["INPUT_SDK-PATH"] = sdk_path
        os.environ["INPUT_IOS-SDK-PATH"] = ios_sdk
        os.environ["INPUT_IOS-SIMULATOR-SDK-PATH"] = ios_sim_sdk

        # Seed staged toolchain env so setup_kotlin_native finds libclang_rt.osx.a & Swift/C++ dirs
        for k, v in env_vars.items():
            if v:
                os.environ[k] = str(v)

        kn_mod = importlib.import_module("src.setup_kotlin_native")
        kn_mod.run()

        outputs = _parse_github_output_file(out_file)
        init_script = outputs.get("init-script") or os.environ.get("KMP_MACOS_INIT_GRADLE", "")
        gradle_args = outputs.get("gradle-args") or os.environ.get("KMP_MACOS_GRADLE_ARGS", "")
        resolved_konan = outputs.get("konan-dir") or os.environ.get("KONAN_DATA_DIR", str(konan_dir))
        resolved_overlay = outputs.get("overlay-repo") or str(overlay_dir)
        apple_tc = os.environ.get("KONAN_APPLE_TOOLCHAIN", "")

        kn_state: dict[str, str] = {
            "kotlin_version": args.kotlin_version,
            "compose_version": args.compose_version,
            "targets": args.targets,
            "konan_dir": resolved_konan,
            "init_script": init_script,
            "gradle_args": gradle_args,
            "overlay_repo": resolved_overlay,
        }
        if apple_tc:
            kn_state["apple_toolchain"] = apple_tc
        return kn_state
    finally:
        os.environ.clear()
        os.environ.update(saved_env)
        shutil.rmtree(tmp_dir, ignore_errors=True)


def cmd_setup(args: argparse.Namespace) -> int:
    """Persistently stage SDK, tools, wrappers, and optional Kotlin/Native under native ext4 cache."""
    try:
        cache_dir = resolve_local_cache_dir(
            args.cache_dir,
            strict_drvfs=args.strict_cache_dir,
        )
    except ValueError as exc:
        log_error(str(exc))
        return 1

    accept_val = "true" if args.accept_apple_sdk_license else "false"
    enforce_apple_sdk_license(accept_val, args.local_sdk_path)

    effective_deployment_target, nsh_detected = resolve_effective_deployment_target(
        args.deployment_target,
        install_nsh=getattr(args, "install_nsh", False),
    )

    existing = None if args.force else _load_state(cache_dir)
    core_cached = existing is not None and _core_cache_is_valid(
        existing,
        args,
        effective_deployment_target=effective_deployment_target,
    )

    if core_cached and existing is not None:
        if not args.kotlin_native or _kotlin_cache_is_valid(existing, args):
            log_info(f"Reusing cached macos-cross toolchain at {cache_dir} (0s reuse)")
            return 0
        state = dict(existing)
        log_info(
            f"Reusing cached SDK/tools at {cache_dir}; staging Kotlin/Native {args.kotlin_version}..."
        )
    else:
        sdk_dir = cache_dir / "sdk"
        tools_dir = cache_dir / "tools"
        env_dir = cache_dir / "env"
        sdk_dir.mkdir(parents=True, exist_ok=True)
        tools_dir.mkdir(parents=True, exist_ok=True)
        env_dir.mkdir(parents=True, exist_ok=True)

        install_apt_packages()
        staged = stage_sdk(
            sdk_dir,
            local_sdk_path=args.local_sdk_path,
            sdk_archive_url=args.sdk_archive_url,
            sdk_archive_sha256=args.sdk_archive_sha256,
            sdk_major_version=args.sdk_major_version,
            persist_cache=True,
        )
        if args.local_sdk_path.strip():
            if staged.clang_rt_path is None:
                env_rt = os.environ.get("APPLE_CLANG_RT_OSX", "").strip()
                if env_rt and Path(env_rt).is_file():
                    staged.clang_rt_path = Path(env_rt).resolve()
            if staged.swift_macosx_dir is None:
                env_swift = (
                    os.environ.get("APPLE_SWIFT_LIB_DIR", "").strip()
                    or os.environ.get("APPLE_SWIFT_MACOSX_LIB", "").strip()
                )
                if env_swift and Path(env_swift).is_dir():
                    staged.swift_macosx_dir = Path(env_swift).resolve()
            if staged.cxx_include_dir is None:
                env_cxx = os.environ.get("APPLE_CXX_INCLUDE_DIR", "").strip()
                if env_cxx and Path(env_cxx).is_dir():
                    staged.cxx_include_dir = Path(env_cxx).resolve()

        arch = get_host_arch()
        runner_cache = os.environ.get("RUNNER_TOOL_CACHE", "").strip()
        rcodesign_cache_dir = tools_dir
        dmg_cache_dir = tools_dir
        if runner_cache:
            rc_path = Path(runner_cache)
            if (
                not (tools_dir / "rcodesign" / RCODESIGN_VERSION / arch / "bin" / "rcodesign").is_file()
                and (rc_path / "rcodesign" / RCODESIGN_VERSION / arch / "bin" / "rcodesign").is_file()
            ):
                rcodesign_cache_dir = rc_path
            if (
                not (tools_dir / "libdmg-hfsplus" / LIBDMG_COMMIT_SHA / arch / "bin" / "dmg").is_file()
                and (rc_path / "libdmg-hfsplus" / LIBDMG_COMMIT_SHA / arch / "bin" / "dmg").is_file()
            ):
                dmg_cache_dir = rc_path

        rcodesign_path = install_rcodesign(
            tool_cache_dir=rcodesign_cache_dir, work_dir=tools_dir
        )
        dmg_path = install_libdmg_hfsplus(
            tool_cache_dir=dmg_cache_dir, work_dir=tools_dir
        )

        exported = export_toolchain_env(
            work_dir=env_dir,
            staged=staged,
            deployment_target=effective_deployment_target,
            rcodesign_path=rcodesign_path,
            dmg_path=dmg_path,
            write_github_files=False,
            install_codesign_shim=not getattr(args, "no_codesign_shim", False),
            nsh_detected=nsh_detected,
        )

        swift_state: dict[str, str] = {}
        nsh_state: dict[str, str] = {}
        env_vars = dict(exported.env_vars)
        if args.install_swift:
            bundle_info = install_swift_toolchain(
                work_dir=env_dir,
                sdk_path=staged.sdk_path,
                bin_dir=exported.bin_dir,
                deployment_target=effective_deployment_target,
                swift_version=args.swift_version,
                clang_rt_path=staged.clang_rt_path,
                swift_macosx_dir=staged.swift_macosx_dir,
                tool_cache_dir=tools_dir,
            )
            swift_state = {
                "requested_version": args.swift_version.strip(),
                "bundle_path": bundle_info.get("bundle_path", ""),
                "arm64": bundle_info.get("arm64", "arm64-apple-macosx"),
                "x86_64": bundle_info.get("x86_64", "x86_64-apple-macosx"),
                "swift_bin_dir": bundle_info.get("swift_bin_dir", ""),
            }
            env_vars["SWIFT_SDK_BUNDLE"] = swift_state["bundle_path"]
            env_vars["SWIFT_SDK_ARM64"] = swift_state["arm64"]
            env_vars["SWIFT_SDK_X86_64"] = swift_state["x86_64"]

        if getattr(args, "install_nsh", False):
            nsh_state = install_nsh(
                nsh_version=getattr(args, "nsh_version", ""),
                tool_cache_dir=tools_dir,
                work_dir=tools_dir,
                write_github_files=False,
            )
            env_vars["NSH_INSTALL_DIR"] = nsh_state["nsh_install_dir"]

        state = {
            "schema_version": STATE_SCHEMA_VERSION,
            "arch": get_host_arch(),
            "cache_dir": str(cache_dir),
            "deployment_target": effective_deployment_target,
            "sdk_major_version": args.sdk_major_version,
            "sdk_archive_url": args.sdk_archive_url,
            "local_sdk_path": (
                str(Path(os.path.abspath(args.local_sdk_path.strip())))
                if args.local_sdk_path.strip()
                else ""
            ),
            "sdk_path": str(staged.sdk_path),
            "sdk_version": staged.sdk_version,
            "clang_rt_path": str(staged.clang_rt_path) if staged.clang_rt_path else "",
            "swift_macosx_dir": str(staged.swift_macosx_dir) if staged.swift_macosx_dir else "",
            "cxx_include_dir": str(staged.cxx_include_dir) if staged.cxx_include_dir else "",
            "rcodesign_path": str(rcodesign_path),
            "dmg_path": str(dmg_path),
            "bin_dir": str(exported.bin_dir),
            "codesign_shim_path": (
                str(exported.codesign_shim_path) if exported.codesign_shim_path else ""
            ),
            "cmake_toolchain_arm64": str(exported.cmake_toolchain_arm64),
            "cmake_toolchain_x64": str(exported.cmake_toolchain_x64),
            "env_vars": env_vars,
            "swift": swift_state,
            "nsh": nsh_state,
        }
        if existing and isinstance(existing.get("kotlin_native"), dict):
            state["kotlin_native"] = existing["kotlin_native"]

    if args.kotlin_native:
        kn_state = _run_kotlin_native_local(cache_dir, state, args)
        state["kotlin_native"] = kn_state

    _save_state(cache_dir, state)
    log_info(
        f"macOS cross-compilation cache ready at {cache_dir}. "
        f'Run: eval "$(./bin/macos-cross env --cache-dir {shlex.quote(str(cache_dir))})"'
    )
    return 0


def _build_sanitized_tool_path(
    state: Mapping[str, Any],
    *,
    base_path: str | None = None,
    is_wsl: bool | None = None,
) -> str:
    wsl = is_wsl_environment() if is_wsl is None else is_wsl
    raw = os.environ.get("PATH", "") if base_path is None else base_path
    sanitized = sanitize_wsl_path(raw, is_wsl=wsl)

    prepend_dirs: list[str] = []
    for candidate in (
        state.get("bin_dir", ""),
        str(Path(state["rcodesign_path"]).parent) if state.get("rcodesign_path") else "",
        str(Path(state["dmg_path"]).parent) if state.get("dmg_path") else "",
        (state.get("swift") or {}).get("swift_bin_dir", ""),
        (state.get("nsh") or {}).get("nsh_bin_dir", ""),
    ):
        if candidate and candidate not in prepend_dirs:
            prepend_dirs.append(candidate)

    sep = ":" if (wsl or os.name != "nt" or (":" in sanitized and ";" not in sanitized)) else os.pathsep
    existing = [p for p in sanitized.split(sep) if p] if sanitized else []
    merged: list[str] = []
    for item in [*prepend_dirs, *existing]:
        if item not in merged:
            merged.append(item)
    return sep.join(merged)


def render_env_exports(
    state: Mapping[str, Any],
    *,
    include_kotlin_native: bool = False,
    base_path: str | None = None,
    is_wsl: bool | None = None,
) -> list[str]:
    """Build strictly shell-eval-safe `export KEY='...'` lines from cached state."""
    exports: dict[str, str] = {}
    exports["PATH"] = _build_sanitized_tool_path(
        state, base_path=base_path, is_wsl=is_wsl
    )

    env_vars = state.get("env_vars") or {}
    ordered_keys = (
        "SDKROOT",
        "MACOSX_SDKROOT",
        "MACOSX_DEPLOYMENT_TARGET",
        "APPLE_CLANG_RT_OSX",
        "APPLE_SWIFT_MACOSX_LIB",
        "APPLE_SWIFT_LIB_DIR",
        "APPLE_CXX_INCLUDE_DIR",
        "IPHONEOS_SDKROOT",
        "IPHONESIMULATOR_SDKROOT",
        "CARGO_TARGET_AARCH64_APPLE_DARWIN_LINKER",
        "CARGO_TARGET_X86_64_APPLE_DARWIN_LINKER",
        "CARGO_TARGET_AARCH64_APPLE_DARWIN_RUSTFLAGS",
        "CARGO_TARGET_X86_64_APPLE_DARWIN_RUSTFLAGS",
        "CC_aarch64_apple_darwin",
        "CXX_aarch64_apple_darwin",
        "CC_x86_64_apple_darwin",
        "CXX_x86_64_apple_darwin",
        "AR_aarch64_apple_darwin",
        "AR_x86_64_apple_darwin",
        "CFLAGS_aarch64_apple_darwin",
        "CFLAGS_x86_64_apple_darwin",
        "OBJCFLAGS_aarch64_apple_darwin",
        "OBJCFLAGS_x86_64_apple_darwin",
        "BINDGEN_EXTRA_CLANG_ARGS_aarch64_apple_darwin",
        "BINDGEN_EXTRA_CLANG_ARGS_x86_64_apple_darwin",
        "CMAKE_TOOLCHAIN_MACOS_ARM64",
        "CMAKE_TOOLCHAIN_MACOS_X86_64",
        "ZIG_MACOS_SDK_ARGS",
        "PYO3_CROSS_MACOS_SDKROOT",
        "ARCHFLAGS_MACOS_ARM64",
        "ARCHFLAGS_MACOS_X86_64",
        "NSH_INSTALL_DIR",
        "MACOS_CROSS_NSH_DETECTED",
        "SWIFT_SDK_BUNDLE",
        "SWIFT_SDK_ARM64",
        "SWIFT_SDK_X86_64",
    )
    for key in ordered_keys:
        if key in env_vars and env_vars[key] is not None:
            exports[key] = str(env_vars[key])

    # Include any additional custom env vars stored in state
    for key, val in env_vars.items():
        if key not in exports and val is not None:
            exports[key] = str(val)

    kn = state.get("kotlin_native")
    if isinstance(kn, dict) and kn:
        if kn.get("konan_dir"):
            exports["KONAN_DATA_DIR"] = str(kn["konan_dir"])
        if kn.get("init_script"):
            exports["KMP_MACOS_INIT_GRADLE"] = str(kn["init_script"])
        if kn.get("gradle_args"):
            exports["KMP_MACOS_GRADLE_ARGS"] = str(kn["gradle_args"])
        if kn.get("apple_toolchain"):
            exports["KONAN_APPLE_TOOLCHAIN"] = str(kn["apple_toolchain"])
    elif include_kotlin_native:
        raise ValueError(
            "Kotlin/Native is not configured in this cache directory. "
            "Run `macos-cross setup --accept-apple-sdk-license --kotlin-native` first."
        )

    return [f"export {k}={shlex.quote(v)}" for k, v in exports.items()]


def cmd_env(args: argparse.Namespace) -> int:
    """Print ONLY `export KEY='...'` lines to stdout suitable for `eval \"$(macos-cross env)\"`."""
    try:
        cache_dir = resolve_local_cache_dir(
            args.cache_dir,
            strict_drvfs=args.strict_cache_dir,
        )
    except ValueError as exc:
        log_error(str(exc))
        return 1

    state = _load_state(cache_dir)
    if state is None:
        log_error(
            f"No cached toolchain state found at {cache_dir / STATE_FILE_NAME}. "
            "Run `macos-cross setup --accept-apple-sdk-license` first."
        )
        return 1

    try:
        lines = render_env_exports(state, include_kotlin_native=args.kotlin_native)
    except ValueError as exc:
        log_error(str(exc))
        return 1

    sys.stdout.write("\n".join(lines) + "\n")
    sys.stdout.flush()
    return 0


def cmd_package(args: argparse.Namespace) -> int:
    """Invoke `src.package_macos.run()` using cached local tools; supports DrvFS output paths."""
    try:
        cache_dir = resolve_local_cache_dir(
            args.cache_dir,
            strict_drvfs=args.strict_cache_dir,
        )
    except ValueError as exc:
        log_error(str(exc))
        return 1

    state = _load_state(cache_dir)

    tmp_manifest_dir = Path(tempfile.mkdtemp(prefix="macos-cross-pkg-scrub-"))
    scrub_manifest = tmp_manifest_dir / ".macos-cross-scrub-paths"

    saved_env = dict(os.environ)
    try:
        os.environ.pop("GITHUB_ACTIONS", None)
        os.environ.pop("GITHUB_ENV", None)
        os.environ["MACOS_CROSS_SCRUB_MANIFEST"] = str(scrub_manifest)

        if state is not None:
            os.environ["PATH"] = _build_sanitized_tool_path(state)
            for k, v in (state.get("env_vars") or {}).items():
                if v:
                    os.environ[k] = str(v)

        input_map: dict[str, str] = {
            "app-name": args.app_name,
            "bundle-id": args.bundle_id,
            "version": args.version,
            "short-version": args.short_version,
            "min-macos-version": args.min_macos_version,
            "arm64-binary": args.arm64_binary,
            "x64-binary": args.x64_binary,
            "universal": "true" if args.universal else "false",
            "app-bundle": args.app_bundle,
            "jvm-jars-dir": args.jvm_jars_dir,
            "main-class": args.main_class,
            "main-jar": args.main_jar,
            "jdk-version": args.jdk_version,
            "jdk-modules": args.jdk_modules,
            "jvm-options": args.jvm_options,
            "jvm-arch": args.jvm_arch,
            "icon-path": args.icon_path,
            "info-plist-path": args.info_plist_path,
            "resources-dir": args.resources_dir,
            "frameworks-dir": args.frameworks_dir,
            "strip-symbols": "false" if args.no_strip_symbols else "true",
            "codesign-identity": args.codesign_identity,
            "p12-file": args.p12_file,
            "p12-base64": args.p12_base64,
            "p12-password": args.p12_password,
            "entitlements-path": args.entitlements_path,
            "notarize": "true" if args.notarize else "false",
            "app-store-connect-key-id": args.app_store_connect_key_id,
            "app-store-connect-issuer-id": args.app_store_connect_issuer_id,
            "app-store-connect-private-key": args.app_store_connect_private_key,
            "output-dir": args.output_dir,
            "dmg-out": args.dmg_out,
            "build-dmg": "false" if args.no_dmg else "true",
        }
        for key, val in input_map.items():
            env_name = f"INPUT_{key.upper()}"
            env_alt = f"INPUT_{key.upper().replace('-', '_')}"
            if val != "":
                os.environ[env_name] = val
                os.environ[env_alt] = val
            else:
                os.environ.pop(env_name, None)
                os.environ.pop(env_alt, None)

        pkg_mod = importlib.import_module("src.package_macos")
        pkg_mod.run()
        return 0
    finally:
        _scrub_manifest_paths(scrub_manifest)
        shutil.rmtree(tmp_manifest_dir, ignore_errors=True)
        os.environ.clear()
        os.environ.update(saved_env)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="macos-cross",
        description=(
            "Cross-compile, sign, notarize, and package macOS .app/.dmg apps "
            "locally on Linux and Windows WSL2."
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # --- setup ---
    p_setup = sub.add_parser(
        "setup",
        help="Stage macOS SDK, LLVM 18 wrappers, rcodesign, dmg, and optional Swift/Kotlin/Native into persistent native ext4 cache.",
    )
    p_setup.add_argument(
        "--accept-apple-sdk-license",
        action="store_true",
        help="Accept the Apple Xcode and Apple SDKs Agreement before fetching Apple CLT SDK packages.",
    )
    p_setup.add_argument(
        "--cache-dir",
        default=None,
        help="Persistent cache directory on native Linux ext4 (default: ~/.cache/macos-cross).",
    )
    p_setup.add_argument(
        "--strict-cache-dir",
        action="store_true",
        help="Fail immediately instead of auto-falling back to ~/.cache/macos-cross when --cache-dir is on DrvFS/9p.",
    )
    p_setup.add_argument("--deployment-target", default="13.0")
    p_setup.add_argument("--sdk-major-version", default="")
    p_setup.add_argument("--sdk-archive-url", default="")
    p_setup.add_argument("--sdk-archive-sha256", default="")
    p_setup.add_argument("--local-sdk-path", default="")
    p_setup.add_argument("--install-swift", action="store_true")
    p_setup.add_argument("--swift-version", default="")
    p_setup.add_argument(
        "--install-nsh",
        action="store_true",
        help="Install Native Shell (nsh.dev) into persistent cache and auto-bump MACOSX_DEPLOYMENT_TARGET to 14.0.",
    )
    p_setup.add_argument("--nsh-version", default="")
    p_setup.add_argument(
        "--no-codesign-shim",
        action="store_true",
        help="Skip installing the drop-in Linux `codesign` shim wrapper into <cache>/env/bin.",
    )
    p_setup.add_argument("--kotlin-native", action="store_true")
    p_setup.add_argument("--kotlin-version", default="2.5.0")
    p_setup.add_argument("--compose-version", default="")
    p_setup.add_argument("--targets", default="macos_arm64")
    p_setup.add_argument("--ios-sdk-path", default="")
    p_setup.add_argument("--ios-simulator-sdk-path", default="")
    p_setup.add_argument(
        "--force",
        action="store_true",
        help="Force re-staging even if a valid cached toolchain already exists.",
    )
    p_setup.set_defaults(handler=cmd_setup)

    # --- env ---
    p_env = sub.add_parser(
        "env",
        help='Print shell-safe `export KEY=...` lines for `eval "$(macos-cross env)"`.',
    )
    p_env.add_argument("--cache-dir", default=None)
    p_env.add_argument("--strict-cache-dir", action="store_true")
    p_env.add_argument(
        "--kotlin-native",
        action="store_true",
        help="Require and export Kotlin/Native environment variables (also exported automatically if configured).",
    )
    p_env.set_defaults(handler=cmd_env)

    # --- package ---
    p_pkg = sub.add_parser(
        "package",
        help="Bundle, strip, sign, optionally notarize, and build a UDIF .dmg using cached tools.",
    )
    p_pkg.add_argument("--cache-dir", default=None)
    p_pkg.add_argument("--strict-cache-dir", action="store_true")
    p_pkg.add_argument("--app-name", required=True)
    p_pkg.add_argument("--bundle-id", required=True)
    p_pkg.add_argument("--version", default="1.0.0")
    p_pkg.add_argument("--short-version", default="")
    p_pkg.add_argument("--min-macos-version", default="13.0")
    p_pkg.add_argument("--arm64-binary", default="")
    p_pkg.add_argument("--x64-binary", default="")
    p_pkg.add_argument("--universal", action="store_true")
    p_pkg.add_argument("--app-bundle", default="")
    p_pkg.add_argument("--jvm-jars-dir", default="")
    p_pkg.add_argument("--main-class", default="")
    p_pkg.add_argument("--main-jar", default="")
    p_pkg.add_argument("--jdk-version", default="21")
    p_pkg.add_argument(
        "--jdk-modules",
        default="java.base,java.desktop,java.logging,jdk.unsupported",
    )
    p_pkg.add_argument("--jvm-options", default="")
    p_pkg.add_argument("--jvm-arch", default="arm64")
    p_pkg.add_argument("--icon-path", default="")
    p_pkg.add_argument("--info-plist-path", default="")
    p_pkg.add_argument("--resources-dir", default="")
    p_pkg.add_argument("--frameworks-dir", default="")
    p_pkg.add_argument("--no-strip-symbols", action="store_true")
    p_pkg.add_argument("--codesign-identity", default="adhoc")
    p_pkg.add_argument("--p12-file", default="")
    p_pkg.add_argument("--p12-base64", default="")
    p_pkg.add_argument("--p12-password", default="")
    p_pkg.add_argument("--entitlements-path", default="")
    p_pkg.add_argument("--notarize", action="store_true")
    p_pkg.add_argument("--app-store-connect-key-id", default="")
    p_pkg.add_argument("--app-store-connect-issuer-id", default="")
    p_pkg.add_argument("--app-store-connect-private-key", default="")
    p_pkg.add_argument("--output-dir", default="dist-macos")
    p_pkg.add_argument(
        "--dmg-out",
        default="",
        help="Optional exact destination file path for the final .dmg (supports /mnt/c/... on WSL2).",
    )
    p_pkg.add_argument("--no-dmg", action="store_true")
    p_pkg.set_defaults(handler=cmd_package)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    return int(args.handler(args))


if __name__ == "__main__":
    raise SystemExit(main())
