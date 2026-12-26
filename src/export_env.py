"""Generate cross-compilation wrappers, CMake toolchains, and GitHub Actions env exports."""

from __future__ import annotations

import dataclasses
import os
import shlex
from pathlib import Path

from src.common import (
    append_github_env,
    append_github_path,
    ensure_executable,
    log_info,
    run_cmd,
    which_linux_tool,
)
from src.fetch_apple_clt import SDKStageResult

_WSL_PATH_SANITIZE_LINES: tuple[str, ...] = (
    'if [ -n "${WSL_DISTRO_NAME:-}${WSL_INTEROP:-}" ] || [ -e /proc/sys/fs/binfmt_misc/WSLInterop ]; then',
    '  _mc_path=""',
    '  IFS=":" read -r -a _mc_entries <<< "${PATH:-}"',
    '  for _mc_entry in "${_mc_entries[@]}"; do',
    '    case "$_mc_entry" in',
    '      ""|/mnt/[a-zA-Z]|/mnt/[a-zA-Z]/*) continue ;;',
    "    esac",
    '    if [ -n "$_mc_path" ]; then',
    '      _mc_path="${_mc_path}:${_mc_entry}"',
    "    else",
    '      _mc_path="${_mc_entry}"',
    "    fi",
    "  done",
    '  if [ -n "$_mc_path" ]; then',
    '    PATH="$_mc_path"',
    "    export PATH",
    "  fi",
    "fi",
)


@dataclasses.dataclass
class ExportedToolchain:
    """Artifacts and paths produced by export_toolchain_env."""

    bin_dir: Path
    cmake_toolchain_arm64: Path
    cmake_toolchain_x64: Path
    wrappers: dict[str, Path]
    env_vars: dict[str, str]
    codesign_shim_path: Path | None = None


def _prepare_clang_resource_dir(
    work_dir: Path, clang_rt_path: Path | None
) -> Path | None:
    """Build a runner-local Clang resource dir linking staged libclang_rt.osx.a.

    Allows `clang-18 -target <arch>-apple-macos<ver>` to satisfy its automatic
    `<resource-dir>/lib/darwin/libclang_rt.osx.a` lookup without modifying system dirs.
    """
    if clang_rt_path is None or not clang_rt_path.is_file():
        return None
    clang_exe = which_linux_tool("clang-18") or which_linux_tool("clang")
    if not clang_exe:
        return None
    try:
        res = run_cmd([clang_exe, "-print-resource-dir"], capture_output=True)
        sys_res_dir = Path(res.stdout.strip())
    except Exception:
        return None

    sys_inc = sys_res_dir / "include"
    if not sys_inc.is_dir():
        return None

    local_res = work_dir / "clang-resource"
    darwin_lib_dir = local_res / "lib" / "darwin"
    darwin_lib_dir.mkdir(parents=True, exist_ok=True)

    inc_link = local_res / "include"
    if not inc_link.exists() and not inc_link.is_symlink():
        os.symlink(sys_inc, inc_link)

    rt_link = darwin_lib_dir / "libclang_rt.osx.a"
    if rt_link.is_symlink() or rt_link.exists():
        rt_link.unlink()
    os.symlink(clang_rt_path, rt_link)
    return local_res


def _render_clang_wrapper(
    *,
    arch: str,
    is_cxx: bool,
    sdk_path: Path,
    deployment_target: str,
    swift_macosx_dir: Path | None,
    clang_rt_path: Path | None,
    cxx_include_dir: Path | None,
    clang_include_dir: Path | None,
    clang_resource_dir: Path | None,
) -> str:
    compiler_var = "MACOS_CROSS_CLANGXX" if is_cxx else "MACOS_CROSS_CLANG"
    default_compiler = "clang++-18" if is_cxx else "clang-18"
    q = shlex.quote

    lines = [
        "#!/usr/bin/env bash",
        "set -euo pipefail",
        *_WSL_PATH_SANITIZE_LINES,
        f'COMPILER="${{{compiler_var}:-{default_compiler}}}"',
        f"DEFAULT_SDK={q(str(sdk_path))}",
        'SDK="${MACOSX_SDKROOT:-$DEFAULT_SDK}"',
        f"DEFAULT_DEPLOY={q(deployment_target)}",
        'DEPLOY="${MACOSX_DEPLOYMENT_TARGET:-$DEFAULT_DEPLOY}"',
        f"SWIFT_LIB={q(str(swift_macosx_dir) if swift_macosx_dir else '')}",
        f"DEFAULT_CLANG_RT={q(str(clang_rt_path) if clang_rt_path else '')}",
        'CLANG_RT="${APPLE_CLANG_RT_OSX:-$DEFAULT_CLANG_RT}"',
        f"CXX_INC={q(str(cxx_include_dir) if (is_cxx and cxx_include_dir) else '')}",
        f"CLANG_INC={q(str(clang_include_dir) if clang_include_dir else '')}",
        f"CLANG_RES_DIR={q(str(clang_resource_dir) if clang_resource_dir else '')}",
        'LLVM_BIN_DIR="/usr/lib/llvm-18/bin"',
        "",
        '_PROG_NAME=""',
        "_NEXT_IS_PROG=0",
        'for arg in "$@"; do',
        '  if [ "$_NEXT_IS_PROG" -eq 1 ]; then',
        '    _PROG_NAME="$arg"',
        "    _NEXT_IS_PROG=0",
        "    continue",
        "  fi",
        '  case "$arg" in',
        "    --print-prog-name|-print-prog-name)",
        "      _NEXT_IS_PROG=1 ;;",
        "    --print-prog-name=*|-print-prog-name=*)",
        '      _PROG_NAME="${arg#*=}" ;;',
        "  esac",
        "done",
        'if [ -n "$_PROG_NAME" ]; then',
        '  _MAPPED=""',
        '  case "$_PROG_NAME" in',
        '    strip) _MAPPED="$(command -v llvm-strip-18 2>/dev/null || command -v llvm-strip 2>/dev/null || true)" ;;',
        '    dsymutil) _MAPPED="$(command -v dsymutil-18 2>/dev/null || command -v dsymutil 2>/dev/null || true)" ;;',
        '    ar) _MAPPED="$(command -v llvm-ar-18 2>/dev/null || command -v llvm-ar 2>/dev/null || true)" ;;',
        '    ranlib) _MAPPED="$(command -v llvm-ranlib-18 2>/dev/null || command -v llvm-ranlib 2>/dev/null || true)" ;;',
        '    lipo) _MAPPED="$(command -v llvm-lipo-18 2>/dev/null || command -v llvm-lipo 2>/dev/null || true)" ;;',
        '    install_name_tool) _MAPPED="$(command -v llvm-install-name-tool-18 2>/dev/null || command -v llvm-install-name-tool 2>/dev/null || true)" ;;',
        "  esac",
        '  if [ -n "$_MAPPED" ]; then',
        '    printf \'%s\\n\' "$_MAPPED"',
        "    exit 0",
        "  fi",
        '  exec "$COMPILER" "$@"',
        "fi",
        "",
        "IS_INFO=0",
        "IS_COMPILE_ONLY=0",
        "HAS_MIN_VER=0",
        "HAS_TARGET=0",
        "HAS_SYSROOT=0",
        "HAS_CLANG_RT=0",
        'if [ "$#" -eq 1 ] && [ "$1" = "-v" ]; then',
        "  IS_INFO=1",
        "fi",
        'for arg in "$@"; do',
        '  case "$arg" in',
        "    --version|-dumpversion|-dumpmachine|-print-*|--print-*)",
        "      IS_INFO=1 ;;",
        "    -c|-E|-S|-M|-MM|-fsyntax-only)",
        "      IS_COMPILE_ONLY=1 ;;",
        "    -mmacosx-version-min=*|-mmacos-version-min=*|-mtargetos=*)",
        "      HAS_MIN_VER=1 ;;",
        "    -target|--target|--target=*)",
        "      HAS_TARGET=1 ;;",
        "    -isysroot|--sysroot|--sysroot=*)",
        "      HAS_SYSROOT=1 ;;",
        "    *libclang_rt.osx.a)",
        "      HAS_CLANG_RT=1 ;;",
        "  esac",
        "done",
        "",
        'if [ "$IS_INFO" -eq 1 ]; then',
        '  exec "$COMPILER" "$@"',
        "fi",
        "",
        "COMMON_ARGS=()",
        'if [ "$HAS_TARGET" -eq 0 ]; then',
        '  if [ "$HAS_MIN_VER" -eq 1 ]; then',
        f'    COMMON_ARGS+=("-target" "{arch}-apple-darwin")',
        "  else",
        f'    COMMON_ARGS+=("-target" "{arch}-apple-macos${{DEPLOY}}")',
        "  fi",
        "fi",
        'if [ "$HAS_SYSROOT" -eq 0 ]; then',
        '  COMMON_ARGS+=("-isysroot" "$SDK")',
        "fi",
        'COMMON_ARGS+=("-iframework" "$SDK/System/Library/Frameworks")',
        'if [ -n "$CLANG_RES_DIR" ] && [ -d "$CLANG_RES_DIR/include" ]; then',
        '  COMMON_ARGS+=("-resource-dir" "$CLANG_RES_DIR")',
        "fi",
        'if [ -n "$CXX_INC" ] && [ -d "$CXX_INC" ]; then',
        '  COMMON_ARGS+=("-idirafter" "$CXX_INC")',
        "fi",
        'if [ -n "$CLANG_INC" ] && [ -d "$CLANG_INC" ]; then',
        '  COMMON_ARGS+=("-idirafter" "$CLANG_INC")',
        "fi",
        "",
        'if [ "$IS_COMPILE_ONLY" -eq 1 ]; then',
        '  exec "$COMPILER" "${COMMON_ARGS[@]}" "$@"',
        "fi",
        "",
        'LINK_ARGS=("-fuse-ld=lld")',
        'if [ -d "$LLVM_BIN_DIR" ]; then',
        '  LINK_ARGS+=("-B$LLVM_BIN_DIR")',
        "fi",
        'LINK_ARGS+=("-F$SDK/System/Library/Frameworks" "-L$SDK/usr/lib")',
        'if [ -n "$SWIFT_LIB" ] && [ -d "$SWIFT_LIB" ]; then',
        '  LINK_ARGS+=("-L$SWIFT_LIB")',
        "fi",
        "",
        "TAIL_ARGS=()",
        'if [ "$HAS_CLANG_RT" -eq 0 ] && [ -n "$CLANG_RT" ] && [ -f "$CLANG_RT" ]; then',
        '  TAIL_ARGS+=("-x" "none" "$CLANG_RT")',
        "fi",
        "",
        'exec "$COMPILER" "${COMMON_ARGS[@]}" "${LINK_ARGS[@]}" "$@" "${TAIL_ARGS[@]}"',
        "",
    ]
    return "\n".join(lines)


def _render_ld64_wrapper(
    *,
    sdk_path: Path,
    swift_macosx_dir: Path | None,
    clang_rt_path: Path | None,
) -> str:
    q = shlex.quote
    lines = [
        "#!/usr/bin/env bash",
        "set -euo pipefail",
        *_WSL_PATH_SANITIZE_LINES,
        'LINKER="${MACOS_CROSS_LD64:-ld64.lld-18}"',
        'if ! command -v "$LINKER" >/dev/null 2>&1; then',
        '  LINKER="ld64.lld"',
        "fi",
        f"DEFAULT_SDK={q(str(sdk_path))}",
        'SDK="${MACOSX_SDKROOT:-$DEFAULT_SDK}"',
        f"SWIFT_LIB={q(str(swift_macosx_dir) if swift_macosx_dir else '')}",
        f"DEFAULT_CLANG_RT={q(str(clang_rt_path) if clang_rt_path else '')}",
        'CLANG_RT="${APPLE_CLANG_RT_OSX:-$DEFAULT_CLANG_RT}"',
        "",
        "HAS_SYSROOT=0",
        'for arg in "$@"; do',
        '  if [ "$arg" = "-syslibroot" ]; then',
        "    HAS_SYSROOT=1",
        "  fi",
        "done",
        "",
        "EXTRA_ARGS=()",
        'if [ "$HAS_SYSROOT" -eq 0 ]; then',
        '  EXTRA_ARGS+=("-syslibroot" "$SDK")',
        "fi",
        'EXTRA_ARGS+=("-F$SDK/System/Library/Frameworks" "-L$SDK/usr/lib")',
        'if [ -n "$SWIFT_LIB" ] && [ -d "$SWIFT_LIB" ]; then',
        '  EXTRA_ARGS+=("-L$SWIFT_LIB")',
        "fi",
        "",
        "TAIL_ARGS=()",
        'if [ -n "$CLANG_RT" ] && [ -f "$CLANG_RT" ]; then',
        '  TAIL_ARGS+=("$CLANG_RT")',
        "fi",
        "",
        'exec "$LINKER" "${EXTRA_ARGS[@]}" "$@" "${TAIL_ARGS[@]}"',
        "",
    ]
    return "\n".join(lines)


def _create_go_helper_bin(work_dir: Path) -> Path:
    """Create a Go-private helper dir exposing `strip -> llvm-strip-18` for Mach-O Go CGO builds."""
    go_bin_dir = work_dir / "go-bin"
    go_bin_dir.mkdir(parents=True, exist_ok=True)
    resolved_strip = (
        which_linux_tool("llvm-strip-18")
        or which_linux_tool("llvm-strip")
        or "llvm-strip-18"
    )
    strip_wrapper = go_bin_dir / "strip"
    strip_wrapper.write_text(
        "\n".join(
            [
                "#!/usr/bin/env bash",
                "set -euo pipefail",
                f"DEFAULT_STRIP={shlex.quote(resolved_strip)}",
                'STRIP_BIN="${MACOS_CROSS_LLVM_STRIP:-$DEFAULT_STRIP}"',
                'if ! command -v "$STRIP_BIN" >/dev/null 2>&1; then',
                '  STRIP_BIN="llvm-strip-18"',
                "fi",
                'exec "$STRIP_BIN" "$@"',
                "",
            ]
        ),
        encoding="utf-8",
        newline="\n",
    )
    ensure_executable([strip_wrapper])
    return go_bin_dir


def _render_go_wrapper(
    *,
    goarch: str,
    cc_wrapper: Path,
    cxx_wrapper: Path,
    sdk_path: Path,
    deployment_target: str,
    swift_macosx_dir: Path | None,
    go_bin_dir: Path,
) -> str:
    q = shlex.quote
    cgo_cflags = (
        f"-isysroot {sdk_path} "
        f"-mmacosx-version-min={deployment_target} "
        f"-iframework {sdk_path / 'System' / 'Library' / 'Frameworks'}"
    )
    cgo_ldflags_parts = [
        f"-isysroot {sdk_path}",
        f"-mmacosx-version-min={deployment_target}",
        f"-F{sdk_path / 'System' / 'Library' / 'Frameworks'}",
        f"-L{sdk_path / 'usr' / 'lib'}",
    ]
    if swift_macosx_dir and swift_macosx_dir.is_dir():
        cgo_ldflags_parts.append(f"-L{swift_macosx_dir}")
    cgo_ldflags = " ".join(cgo_ldflags_parts)

    lines = [
        "#!/usr/bin/env bash",
        "set -euo pipefail",
        *_WSL_PATH_SANITIZE_LINES,
        f"GO_HELPER_BIN={q(str(go_bin_dir))}",
        'export PATH="${GO_HELPER_BIN}:${PATH:-}"',
        "export GOOS=darwin",
        f"export GOARCH={goarch}",
        "export CGO_ENABLED=1",
        f"export CC={q(str(cc_wrapper))}",
        f"export CXX={q(str(cxx_wrapper))}",
        f"DEFAULT_DEPLOY={q(deployment_target)}",
        'export MACOSX_DEPLOYMENT_TARGET="${MACOSX_DEPLOYMENT_TARGET:-$DEFAULT_DEPLOY}"',
        f"EXTRA_CGO_CFLAGS={q(cgo_cflags)}",
        f"EXTRA_CGO_LDFLAGS={q(cgo_ldflags)}",
        'export CGO_CFLAGS="${CGO_CFLAGS:+$CGO_CFLAGS }${EXTRA_CGO_CFLAGS}"',
        'export CGO_CXXFLAGS="${CGO_CXXFLAGS:+$CGO_CXXFLAGS }${EXTRA_CGO_CFLAGS}"',
        'export CGO_LDFLAGS="${CGO_LDFLAGS:+$CGO_LDFLAGS }${EXTRA_CGO_LDFLAGS}"',
        "",
        "# Go's darwin machoCombineDwarf appends LC_SEGMENT_64(__DWARF) after LC_SEGMENT_64(__LINKEDIT)",
        "# in the load commands table, causing rcodesign to fail with '__LINKEDIT isn't final Mach-O segment'.",
        "# Ensure -w is present in -ldflags on link subcommands so __LINKEDIT stays the final segment.",
        'if [ "${MACOS_CROSS_GO_KEEP_DWARF:-0}" = "1" ] || [ "$#" -eq 0 ]; then',
        '  exec go "$@"',
        "fi",
        'SUBCMD="$1"',
        'case "$SUBCMD" in',
        "  build|install|run|test)",
        "    shift",
        "    NEW_ARGS=()",
        "    FOUND_LDFLAGS=0",
        "    END_OF_FLAGS=0",
        '    while [ "$#" -gt 0 ]; do',
        '      arg="$1"',
        "      shift",
        '      if [ "$END_OF_FLAGS" -eq 1 ]; then',
        '        NEW_ARGS+=("$arg")',
        "        continue",
        "      fi",
        '      case "$arg" in',
        "        --)",
        "          END_OF_FLAGS=1",
        '          NEW_ARGS+=("$arg") ;;',
        "        -ldflags=*|--ldflags=*)",
        "          FOUND_LDFLAGS=1",
        '          flag_key="${arg%%=*}"',
        '          flag_val="${arg#*=}"',
        '          case " $flag_val " in',
        '            *" -w "*) NEW_ARGS+=("$arg") ;;',
        '            *) NEW_ARGS+=("${flag_key}=${flag_val:+${flag_val} }-w") ;;',
        "          esac ;;",
        "        -ldflags|--ldflags)",
        "          FOUND_LDFLAGS=1",
        '          if [ "$#" -gt 0 ]; then',
        '            flag_val="$1"',
        "            shift",
        '            case " $flag_val " in',
        '              *" -w "*) NEW_ARGS+=("$arg" "$flag_val") ;;',
        '              *) NEW_ARGS+=("$arg" "${flag_val:+${flag_val} }-w") ;;',
        "            esac",
        "          else",
        '            NEW_ARGS+=("$arg")',
        "          fi ;;",
        "        *)",
        '          NEW_ARGS+=("$arg") ;;',
        "      esac",
        "    done",
        '    if [ "$FOUND_LDFLAGS" -eq 0 ]; then',
        '      exec go "$SUBCMD" "-ldflags=-w" "${NEW_ARGS[@]}"',
        "    else",
        '      exec go "$SUBCMD" "${NEW_ARGS[@]}"',
        "    fi ;;",
        "  *)",
        '    exec go "$@" ;;',
        "esac",
        "",
    ]
    return "\n".join(lines)


def _render_cmake_toolchain(
    *,
    arch: str,
    cc_wrapper: Path,
    cxx_wrapper: Path,
    sdk_path: Path,
    deployment_target: str,
) -> str:
    llvm_ar = which_linux_tool("llvm-ar-18") or which_linux_tool("llvm-ar") or "llvm-ar-18"
    llvm_ranlib = (
        which_linux_tool("llvm-ranlib-18")
        or which_linux_tool("llvm-ranlib")
        or "llvm-ranlib-18"
    )
    llvm_strip = (
        which_linux_tool("llvm-strip-18")
        or which_linux_tool("llvm-strip")
        or "llvm-strip-18"
    )
    llvm_install_name_tool = (
        which_linux_tool("llvm-install-name-tool-18")
        or which_linux_tool("llvm-install-name-tool")
        or "llvm-install-name-tool-18"
    )
    triple = f"{arch}-apple-darwin"

    def _cmake_path(val: str | Path) -> str:
        return str(val).replace("\\", "/")

    return "\n".join(
        [
            f"# Auto-generated CMake toolchain file for macOS ({arch})",
            "set(CMAKE_SYSTEM_NAME Darwin)",
            f"set(CMAKE_SYSTEM_PROCESSOR {arch})",
            f'set(CMAKE_OSX_ARCHITECTURES "{arch}" CACHE STRING "" FORCE)',
            f'set(CMAKE_OSX_DEPLOYMENT_TARGET "{deployment_target}" CACHE STRING "" FORCE)',
            f'set(CMAKE_OSX_SYSROOT "{_cmake_path(sdk_path)}" CACHE PATH "" FORCE)',
            "",
            f'set(CMAKE_C_COMPILER "{_cmake_path(cc_wrapper)}")',
            f'set(CMAKE_CXX_COMPILER "{_cmake_path(cxx_wrapper)}")',
            f'set(CMAKE_OBJC_COMPILER "{_cmake_path(cc_wrapper)}")',
            f'set(CMAKE_OBJCXX_COMPILER "{_cmake_path(cxx_wrapper)}")',
            f'set(CMAKE_C_COMPILER_TARGET "{triple}")',
            f'set(CMAKE_CXX_COMPILER_TARGET "{triple}")',
            f'set(CMAKE_OBJC_COMPILER_TARGET "{triple}")',
            f'set(CMAKE_OBJCXX_COMPILER_TARGET "{triple}")',
            "",
            f'set(CMAKE_AR "{_cmake_path(llvm_ar)}" CACHE FILEPATH "" FORCE)',
            f'set(CMAKE_RANLIB "{_cmake_path(llvm_ranlib)}" CACHE FILEPATH "" FORCE)',
            f'set(CMAKE_STRIP "{_cmake_path(llvm_strip)}" CACHE FILEPATH "" FORCE)',
            f'set(CMAKE_INSTALL_NAME_TOOL "{_cmake_path(llvm_install_name_tool)}" CACHE FILEPATH "" FORCE)',
            "",
            f'set(CMAKE_FIND_ROOT_PATH "{_cmake_path(sdk_path)}")',
            "set(CMAKE_FIND_ROOT_PATH_MODE_PROGRAM NEVER)",
            "set(CMAKE_FIND_ROOT_PATH_MODE_LIBRARY ONLY)",
            "set(CMAKE_FIND_ROOT_PATH_MODE_INCLUDE ONLY)",
            "set(CMAKE_FIND_ROOT_PATH_MODE_PACKAGE ONLY)",
            "",
        ]
    )


def _render_codesign_shim_wrapper() -> str:
    repo_root = Path(__file__).resolve().parent.parent
    q = shlex.quote
    lines = [
        "#!/usr/bin/env bash",
        "set -euo pipefail",
        *_WSL_PATH_SANITIZE_LINES,
        f"REPO_ROOT={q(str(repo_root))}",
        'if [ -n "${PYTHONPATH:-}" ]; then',
        '  export PYTHONPATH="${REPO_ROOT}:${PYTHONPATH}"',
        "else",
        '  export PYTHONPATH="${REPO_ROOT}"',
        "fi",
        'PYTHON_BIN="${MACOS_CROSS_PYTHON:-}"',
        'if [ -z "$PYTHON_BIN" ]; then',
        '  if command -v python3 >/dev/null 2>&1 && python3 --version >/dev/null 2>&1; then',
        '    PYTHON_BIN="python3"',
        "  else",
        '    PYTHON_BIN="python"',
        "  fi",
        "fi",
        'exec "$PYTHON_BIN" -m src.codesign_shim "$@"',
        "",
    ]
    return "\n".join(lines)


def _create_llvm_tool_symlinks(bin_dir: Path) -> None:
    """Ensure unversioned LLVM 18 tool names (ld64.lld, llvm-lipo, etc.) exist in bin_dir."""
    if os.name == "nt":
        return
    tool_pairs = (
        ("ld64.lld", "ld64.lld-18"),
        ("llvm-ar", "llvm-ar-18"),
        ("llvm-ranlib", "llvm-ranlib-18"),
        ("llvm-strip", "llvm-strip-18"),
        ("llvm-lipo", "llvm-lipo-18"),
        ("llvm-install-name-tool", "llvm-install-name-tool-18"),
        ("dsymutil", "dsymutil-18"),
    )
    for alias, versioned in tool_pairs:
        target = which_linux_tool(versioned)
        if not target:
            continue
        link_path = bin_dir / alias
        if not link_path.exists() and not link_path.is_symlink():
            os.symlink(target, link_path)


def export_toolchain_env(
    *,
    work_dir: Path,
    staged: SDKStageResult,
    deployment_target: str = "13.0",
    rcodesign_path: Path | None = None,
    dmg_path: Path | None = None,
    write_github_files: bool = True,
    install_codesign_shim: bool = True,
    nsh_detected: bool = False,
) -> ExportedToolchain:
    """Create wrapper scripts, CMake toolchains, and export all env vars to GITHUB_ENV/PATH."""
    bin_dir = work_dir / "bin"
    toolchains_dir = work_dir / "toolchains"
    bin_dir.mkdir(parents=True, exist_ok=True)
    toolchains_dir.mkdir(parents=True, exist_ok=True)

    _create_llvm_tool_symlinks(bin_dir)
    clang_res_dir = _prepare_clang_resource_dir(work_dir, staged.clang_rt_path)

    wrappers: dict[str, Path] = {}
    for label, arch, is_cxx in (
        ("macos-arm64-clang", "arm64", False),
        ("macos-arm64-clang++", "arm64", True),
        ("macos-x64-clang", "x86_64", False),
        ("macos-x64-clang++", "x86_64", True),
    ):
        script_path = bin_dir / label
        content = _render_clang_wrapper(
            arch=arch,
            is_cxx=is_cxx,
            sdk_path=staged.sdk_path,
            deployment_target=deployment_target,
            swift_macosx_dir=staged.swift_macosx_dir,
            clang_rt_path=staged.clang_rt_path,
            cxx_include_dir=staged.cxx_include_dir,
            clang_include_dir=staged.clang_include_dir,
            clang_resource_dir=clang_res_dir,
        )
        script_path.write_text(content, encoding="utf-8", newline="\n")
        wrappers[label] = script_path

    ld64_path = bin_dir / "macos-ld64"
    ld64_path.write_text(
        _render_ld64_wrapper(
            sdk_path=staged.sdk_path,
            swift_macosx_dir=staged.swift_macosx_dir,
            clang_rt_path=staged.clang_rt_path,
        ),
        encoding="utf-8",
        newline="\n",
    )
    wrappers["macos-ld64"] = ld64_path

    go_bin_dir = _create_go_helper_bin(work_dir)

    go_arm64_path = bin_dir / "macos-go-arm64"
    go_arm64_path.write_text(
        _render_go_wrapper(
            goarch="arm64",
            cc_wrapper=wrappers["macos-arm64-clang"],
            cxx_wrapper=wrappers["macos-arm64-clang++"],
            sdk_path=staged.sdk_path,
            deployment_target=deployment_target,
            swift_macosx_dir=staged.swift_macosx_dir,
            go_bin_dir=go_bin_dir,
        ),
        encoding="utf-8",
        newline="\n",
    )
    wrappers["macos-go-arm64"] = go_arm64_path

    go_x64_path = bin_dir / "macos-go-x64"
    go_x64_path.write_text(
        _render_go_wrapper(
            goarch="amd64",
            cc_wrapper=wrappers["macos-x64-clang"],
            cxx_wrapper=wrappers["macos-x64-clang++"],
            sdk_path=staged.sdk_path,
            deployment_target=deployment_target,
            swift_macosx_dir=staged.swift_macosx_dir,
            go_bin_dir=go_bin_dir,
        ),
        encoding="utf-8",
        newline="\n",
    )
    wrappers["macos-go-x64"] = go_x64_path

    codesign_shim_path: Path | None = None
    if install_codesign_shim:
        codesign_shim_path = bin_dir / "codesign"
        codesign_shim_path.write_text(
            _render_codesign_shim_wrapper(),
            encoding="utf-8",
            newline="\n",
        )
        wrappers["codesign"] = codesign_shim_path

    ensure_executable(wrappers.values())

    cmake_arm64 = toolchains_dir / "macos-arm64.cmake"
    cmake_arm64.write_text(
        _render_cmake_toolchain(
            arch="arm64",
            cc_wrapper=wrappers["macos-arm64-clang"],
            cxx_wrapper=wrappers["macos-arm64-clang++"],
            sdk_path=staged.sdk_path,
            deployment_target=deployment_target,
        ),
        encoding="utf-8",
        newline="\n",
    )

    cmake_x64 = toolchains_dir / "macos-x86_64.cmake"
    cmake_x64.write_text(
        _render_cmake_toolchain(
            arch="x86_64",
            cc_wrapper=wrappers["macos-x64-clang"],
            cxx_wrapper=wrappers["macos-x64-clang++"],
            sdk_path=staged.sdk_path,
            deployment_target=deployment_target,
        ),
        encoding="utf-8",
        newline="\n",
    )

    frameworks_dir = staged.sdk_path / "System" / "Library" / "Frameworks"
    usr_lib_dir = staged.sdk_path / "usr" / "lib"

    rustflags_parts = [
        f"-C link-arg=-isysroot -C link-arg={staged.sdk_path}",
        f"-C link-arg=-F{frameworks_dir}",
        f"-C link-arg=-L{usr_lib_dir}",
    ]
    if staged.swift_macosx_dir:
        rustflags_parts.append(f"-C link-arg=-L{staged.swift_macosx_dir}")
    if staged.clang_rt_path:
        rustflags_parts.append(f"-C link-arg={staged.clang_rt_path}")
    rustflags = " ".join(rustflags_parts)

    arm64_cflags = (
        f"-target arm64-apple-macos{deployment_target} "
        f"-isysroot {staged.sdk_path} -iframework {frameworks_dir}"
    )
    x64_cflags = (
        f"-target x86_64-apple-macos{deployment_target} "
        f"-isysroot {staged.sdk_path} -iframework {frameworks_dir}"
    )
    arm64_bindgen = (
        f"--target=arm64-apple-macos{deployment_target} "
        f"-isysroot {staged.sdk_path} -iframework {frameworks_dir}"
    )
    x64_bindgen = (
        f"--target=x86_64-apple-macos{deployment_target} "
        f"-isysroot {staged.sdk_path} -iframework {frameworks_dir}"
    )

    llvm_ar = which_linux_tool("llvm-ar-18") or which_linux_tool("llvm-ar") or "llvm-ar-18"

    zig_sdk_parts = [
        f"-isysroot {staged.sdk_path}",
        f"-F{frameworks_dir}",
        f"-L{usr_lib_dir}",
    ]
    if staged.swift_macosx_dir:
        zig_sdk_parts.append(f"-L{staged.swift_macosx_dir}")
    zig_macos_sdk_args = " ".join(zig_sdk_parts)

    env_vars: dict[str, str] = {
        "SDKROOT": str(staged.sdk_path),
        "MACOSX_SDKROOT": str(staged.sdk_path),
        "MACOSX_DEPLOYMENT_TARGET": deployment_target,
        "APPLE_CLANG_RT_OSX": str(staged.clang_rt_path) if staged.clang_rt_path else "",
        "CMAKE_TOOLCHAIN_MACOS_ARM64": str(cmake_arm64),
        "CMAKE_TOOLCHAIN_MACOS_X86_64": str(cmake_x64),
        "CARGO_TARGET_AARCH64_APPLE_DARWIN_LINKER": str(wrappers["macos-arm64-clang"]),
        "CARGO_TARGET_X86_64_APPLE_DARWIN_LINKER": str(wrappers["macos-x64-clang"]),
        "CARGO_TARGET_AARCH64_APPLE_DARWIN_RUSTFLAGS": rustflags,
        "CARGO_TARGET_X86_64_APPLE_DARWIN_RUSTFLAGS": rustflags,
        "CC_aarch64_apple_darwin": str(wrappers["macos-arm64-clang"]),
        "CXX_aarch64_apple_darwin": str(wrappers["macos-arm64-clang++"]),
        "CC_x86_64_apple_darwin": str(wrappers["macos-x64-clang"]),
        "CXX_x86_64_apple_darwin": str(wrappers["macos-x64-clang++"]),
        "AR_aarch64_apple_darwin": llvm_ar,
        "AR_x86_64_apple_darwin": llvm_ar,
        "CFLAGS_aarch64_apple_darwin": arm64_cflags,
        "CFLAGS_x86_64_apple_darwin": x64_cflags,
        "OBJCFLAGS_aarch64_apple_darwin": arm64_cflags,
        "OBJCFLAGS_x86_64_apple_darwin": x64_cflags,
        "BINDGEN_EXTRA_CLANG_ARGS_aarch64_apple_darwin": arm64_bindgen,
        "BINDGEN_EXTRA_CLANG_ARGS_x86_64_apple_darwin": x64_bindgen,
        "ZIG_MACOS_SDK_ARGS": zig_macos_sdk_args,
        "PYO3_CROSS_MACOS_SDKROOT": str(staged.sdk_path),
        "ARCHFLAGS_MACOS_ARM64": "-arch arm64",
        "ARCHFLAGS_MACOS_X86_64": "-arch x86_64",
    }
    if nsh_detected:
        env_vars["MACOS_CROSS_NSH_DETECTED"] = "true"
    if staged.swift_macosx_dir:
        env_vars["APPLE_SWIFT_MACOSX_LIB"] = str(staged.swift_macosx_dir)
        env_vars["APPLE_SWIFT_LIB_DIR"] = str(staged.swift_macosx_dir)
    if staged.cxx_include_dir:
        env_vars["APPLE_CXX_INCLUDE_DIR"] = str(staged.cxx_include_dir)
    if staged.iphoneos_sdk_path:
        env_vars["IPHONEOS_SDKROOT"] = str(staged.iphoneos_sdk_path)
    if staged.iphonesimulator_sdk_path:
        env_vars["IPHONESIMULATOR_SDKROOT"] = str(staged.iphonesimulator_sdk_path)

    if write_github_files:
        for key, val in env_vars.items():
            append_github_env(key, val)

        append_github_path(bin_dir)
        if rcodesign_path is not None:
            append_github_path(rcodesign_path.parent)
        if dmg_path is not None:
            append_github_path(dmg_path.parent)

    log_info(
        f"Exported macOS cross-compilation environment (SDKROOT={staged.sdk_path}, "
        f"MACOSX_DEPLOYMENT_TARGET={deployment_target})"
    )

    return ExportedToolchain(
        bin_dir=bin_dir,
        cmake_toolchain_arm64=cmake_arm64,
        cmake_toolchain_x64=cmake_x64,
        wrappers=wrappers,
        env_vars=env_vars,
        codesign_shim_path=codesign_shim_path,
    )
