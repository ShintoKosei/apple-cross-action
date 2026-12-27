"""Install and verify Linux cross-compilation tools (LLVM 18, rcodesign, libdmg-hfsplus, Swift)."""

from __future__ import annotations

import json
import os
import re
import shutil
import tarfile
from pathlib import Path

from src.common import (
    LLVM_PREFERRED_VERSIONS,
    append_github_env,
    append_github_path,
    download_file,
    ensure_executable,
    find_llvm_tool,
    get_host_arch,
    http_request_with_retry,
    is_github_actions,
    log_info,
    log_warn,
    register_scrub_path,
    run_cmd,
    verify_sha256,
    which_linux_tool,
)
from src.fetch_apple_clt import sanitize_archive_path

APT_BASE_PACKAGES: tuple[str, ...] = (
    "cmake",
    "zlib1g-dev",
    "genisoimage",
    "pkg-config",
    "cpio",
)
APT_PACKAGES: tuple[str, ...] = (
    "clang-18",
    "lld-18",
    "llvm-18",
    "cmake",
    "zlib1g-dev",
    "genisoimage",
    "pkg-config",
    "cpio",
)

RCODESIGN_VERSION = "0.29.0"
RCODESIGN_URLS: dict[str, str] = {
    "x86_64": (
        "https://github.com/indygreg/apple-platform-rs/releases/download/"
        "apple-codesign/0.29.0/"
        "apple-codesign-0.29.0-x86_64-unknown-linux-musl.tar.gz"
    ),
    "aarch64": (
        "https://github.com/indygreg/apple-platform-rs/releases/download/"
        "apple-codesign/0.29.0/"
        "apple-codesign-0.29.0-aarch64-unknown-linux-musl.tar.gz"
    ),
}
RCODESIGN_SHA256: dict[str, str] = {
    "x86_64": "dbe85cedd8ee4217b64e9a0e4c2aef92ab8bcaaa41f20bde99781ff02e600002",
    "aarch64": "4af92c87ddf52f5f2d1258a3b4e56c7dcb8f1b2468df744976c5f139e031961f",
}

LIBDMG_REPO_URL = "https://github.com/fanquake/libdmg-hfsplus.git"
LIBDMG_BRANCH = "only_what_core_needs"
LIBDMG_COMMIT_SHA = "1cc791e4173da9cb0b0cc16c5a1aaa25d5eb5efa"

NSH_INSTALL_SCRIPT_URL = "https://nsh.dev/install.sh"

# Default Ubuntu 24.04 Swift release mapping by major.minor when SDK version is inferred
SWIFT_DEFAULT_PATCH_VERSIONS: dict[str, str] = {
    "6.2": "6.2",
    "6.1": "6.1.2",
    "6.0": "6.0.3",
    "5.10": "5.10.1",
}


def _resolve_tool_cache(explicit: Path | None = None, fallback: Path | None = None) -> Path:
    if explicit is not None:
        return explicit
    env_cache = os.environ.get("RUNNER_TOOL_CACHE", "").strip()
    if env_cache:
        cache_path = Path(env_cache)
        try:
            cache_path.mkdir(parents=True, exist_ok=True)
            return cache_path
        except OSError:
            pass
    if fallback is not None:
        return fallback / "tool-cache"
    return Path.home() / ".cache" / "macos-cross-action"


def _select_apt_llvm_version(env: dict[str, str]) -> str:
    """Return the highest APT-available LLVM major version from 21 -> 20 -> 19 -> 18."""
    for ver in LLVM_PREFERRED_VERSIONS:
        res = run_cmd(
            ["apt-cache", "show", f"clang-{ver}"],
            env=env,
            check=False,
            capture_output=True,
        )
        if res.returncode == 0 and f"Package: clang-{ver}" in res.stdout:
            lld_res = run_cmd(
                ["apt-cache", "show", f"lld-{ver}"],
                env=env,
                check=False,
                capture_output=True,
            )
            if lld_res.returncode == 0 and f"Package: lld-{ver}" in lld_res.stdout:
                return ver
    return "18"


def _detected_clang_major(clang_path: str | None) -> int:
    """Return the major version of a detected clang binary, or 0 if unavailable."""
    if not clang_path:
        return 0
    m = re.search(r"clang(?:\+\+)?-(\d+)$", Path(clang_path).name)
    if m:
        return int(m.group(1))
    res = run_cmd([clang_path, "--version"], check=False, capture_output=True)
    if res.returncode == 0:
        vm = re.search(r"clang version (\d+)\.", res.stdout)
        if vm:
            return int(vm.group(1))
    return 0


def _try_offline_apt_deb_cache(
    tool_cache_dir: Path,
    *,
    prefix: list[str],
    env: dict[str, str],
    min_llvm_major: int = 19,
) -> bool:
    """Install cached Ubuntu .deb packages offline via dpkg -i when available."""
    apt_root = tool_cache_dir / "apt-debs"
    if not apt_root.is_dir():
        return False
    resolved_arch = get_host_arch()
    pattern = f"{resolved_arch}-ubuntu2404-llvm*"
    candidates = sorted(
        (d for d in apt_root.glob(pattern) if d.is_dir() and (d / ".complete").is_file()),
        reverse=True,
    )
    for deb_dir in candidates:
        m = re.search(r"llvm(\d+)$", deb_dir.name)
        cached_major = int(m.group(1)) if m else 0
        if cached_major and cached_major < min_llvm_major:
            continue
        debs = sorted(deb_dir.glob("*.deb"))
        if not debs:
            continue
        log_info(f"Installing {len(debs)} cached APT .deb package(s) offline from {deb_dir}...")
        res = run_cmd(
            [*prefix, "dpkg", "-i", *(str(p) for p in debs)],
            env=env,
            check=False,
            capture_output=True,
        )
        if res.returncode == 0:
            return True
        log_warn(f"Offline dpkg -i returned {res.returncode}; repairing dependencies via apt-get -f...")
        run_cmd([*prefix, "apt-get", "update", "-qq"], env=env, check=False)
        fix = run_cmd(
            [*prefix, "apt-get", "install", "-f", "-y", "--no-install-recommends"],
            env=env,
            check=False,
        )
        if fix.returncode == 0:
            return True
    return False


def install_apt_packages(tool_cache_dir: Path | None = None) -> None:
    """Install highest available LLVM (21->18), CMake, zlib1g-dev, genisoimage, pkg-config, and cpio."""
    if os.name == "nt" or which_linux_tool("apt-get") is None:
        log_warn("apt-get not available on this host; skipping APT package installation.")
        return

    needed: list[str] = []
    clang_path = find_llvm_tool("clang")
    clang_major = _detected_clang_major(clang_path)
    need_llvm = (
        clang_path is None
        or find_llvm_tool("ld64.lld") is None
        or find_llvm_tool("llvm-lipo") is None
    )
    want_llvm_upgrade = not need_llvm and clang_major > 0 and clang_major < 19

    binary_checks = {
        "cmake": "cmake",
        "genisoimage": "genisoimage",
        "pkg-config": "pkg-config",
        "cpio": "cpio",
    }
    for pkg in APT_BASE_PACKAGES:
        bin_name = binary_checks.get(pkg)
        if bin_name is None:
            res = run_cmd(["dpkg", "-s", pkg], check=False, capture_output=True)
            if res.returncode != 0:
                needed.append(pkg)
        elif which_linux_tool(bin_name) is None:
            needed.append(pkg)

    if not need_llvm and not want_llvm_upgrade and not needed:
        log_info(
            "All required APT packages (LLVM 21-18, CMake, zlib1g-dev, genisoimage, pkg-config, cpio) already installed."
        )
        return

    prefix = []
    if hasattr(os, "geteuid") and os.geteuid() != 0 and which_linux_tool("sudo"):
        prefix = ["sudo", "-E"]

    env = dict(os.environ)
    env["DEBIAN_FRONTEND"] = "noninteractive"

    if tool_cache_dir is not None and _try_offline_apt_deb_cache(
        Path(tool_cache_dir), prefix=prefix, env=env, min_llvm_major=19 if (need_llvm or want_llvm_upgrade) else 0
    ):
        return

    run_cmd([*prefix, "apt-get", "update", "-qq"], env=env)

    target_llvm_major = clang_major
    if need_llvm:
        llvm_ver = _select_apt_llvm_version(env)
        target_llvm_major = int(llvm_ver)
        needed = [f"clang-{llvm_ver}", f"lld-{llvm_ver}", f"llvm-{llvm_ver}", *needed]
    elif want_llvm_upgrade:
        llvm_ver = _select_apt_llvm_version(env)
        if int(llvm_ver) > clang_major:
            target_llvm_major = int(llvm_ver)
            log_info(
                f"Upgrading host LLVM from clang-{clang_major} to clang-{llvm_ver} for Apple CLT libc++ compatibility."
            )
            needed = [f"clang-{llvm_ver}", f"lld-{llvm_ver}", f"llvm-{llvm_ver}", *needed]

    if not needed:
        log_info(
            f"All required APT packages already installed (clang-{clang_major}; no newer LLVM found in APT)."
        )
        return

    log_info(f"Installing APT packages: {', '.join(needed)}")
    apt_opts: list[str] = []
    deb_dir: Path | None = None
    if tool_cache_dir is not None:
        resolved_arch = get_host_arch()
        deb_dir = Path(tool_cache_dir) / "apt-debs" / f"{resolved_arch}-ubuntu2404-llvm{target_llvm_major or 0}"
        (deb_dir / "partial").mkdir(parents=True, exist_ok=True)
        apt_opts = [
            "-o",
            "APT::Keep-Downloaded-Packages=true",
            "-o",
            f"Dir::Cache::archives={deb_dir}",
        ]
    run_cmd(
        [*prefix, "apt-get", "install", "-y", "--no-install-recommends", *apt_opts, *needed],
        env=env,
    )
    if deb_dir is not None:
        # apt-get runs as _apt/root and may leave root-owned 0700 partial/ or lock files.
        run_cmd([*prefix, "rm", "-rf", str(deb_dir / "partial"), str(deb_dir / "lock")], env=env, check=False)
        run_cmd([*prefix, "chmod", "-R", "a+rX", str(deb_dir)], env=env, check=False)
        if any(deb_dir.glob("*.deb")):
            (deb_dir / ".complete").write_text("ok\n", encoding="utf-8", newline="\n")


def install_rcodesign(
    *,
    arch: str | None = None,
    tool_cache_dir: Path | None = None,
    work_dir: Path | None = None,
) -> Path:
    """Download and verify pinned apple-codesign (rcodesign) for x86_64 or aarch64."""
    resolved_arch = arch or get_host_arch()
    if resolved_arch not in RCODESIGN_URLS:
        raise ValueError(
            f"Unsupported host architecture for rcodesign: {resolved_arch!r}. "
            f"Supported: {sorted(RCODESIGN_URLS.keys())}"
        )

    cache_root = _resolve_tool_cache(tool_cache_dir, work_dir)
    bin_dir = cache_root / "rcodesign" / RCODESIGN_VERSION / resolved_arch / "bin"
    rcodesign_bin = bin_dir / "rcodesign"

    if rcodesign_bin.is_file():
        log_info(f"Using cached rcodesign: {rcodesign_bin}")
        ensure_executable([rcodesign_bin])
        return rcodesign_bin

    bin_dir.mkdir(parents=True, exist_ok=True)
    archive_dir = work_dir if work_dir is not None else bin_dir
    archive_path = archive_dir / f"apple-codesign-{RCODESIGN_VERSION}-{resolved_arch}.tar.gz"
    url = RCODESIGN_URLS[resolved_arch]
    expected_sha = RCODESIGN_SHA256[resolved_arch]

    log_info(f"Downloading rcodesign {RCODESIGN_VERSION} ({resolved_arch})...")
    download_file(url, archive_path, expected_sha256=expected_sha)
    verify_sha256(archive_path, expected_sha)

    extracted = False
    try:
        with tarfile.open(archive_path, mode="r:gz") as tf:
            for member in tf.getmembers():
                clean = sanitize_archive_path(member.name)
                if member.isfile() and clean.rsplit("/", 1)[-1] == "rcodesign":
                    src_fp = tf.extractfile(member)
                    if src_fp is None:
                        continue
                    with src_fp, open(rcodesign_bin, "wb") as dst_fp:
                        shutil.copyfileobj(src_fp, dst_fp)
                    extracted = True
                    break
    finally:
        archive_path.unlink(missing_ok=True)

    if not extracted:
        raise RuntimeError(
            f"rcodesign binary not found inside downloaded archive from {url}"
        )

    ensure_executable([rcodesign_bin])
    log_info(f"Installed verified rcodesign to {rcodesign_bin}")
    return rcodesign_bin


def install_libdmg_hfsplus(
    *,
    arch: str | None = None,
    tool_cache_dir: Path | None = None,
    work_dir: Path | None = None,
) -> Path:
    """Build and cache fanquake/libdmg-hfsplus `dmg` tool at the exact pinned commit SHA."""
    resolved_arch = arch or get_host_arch()
    cache_root = _resolve_tool_cache(tool_cache_dir, work_dir)
    bin_dir = (
        cache_root / "libdmg-hfsplus" / LIBDMG_COMMIT_SHA / resolved_arch / "bin"
    )
    dmg_bin = bin_dir / "dmg"

    if dmg_bin.is_file():
        log_info(f"Using cached libdmg-hfsplus dmg: {dmg_bin}")
        ensure_executable([dmg_bin])
        return dmg_bin

    build_base = (work_dir / "libdmg-build") if work_dir is not None else (bin_dir.parent / "build-tmp")
    src_dir = build_base / "src"
    cmake_build_dir = build_base / "build"
    if is_github_actions():
        register_scrub_path(build_base)
    if build_base.exists():
        shutil.rmtree(build_base, ignore_errors=True)
    build_base.mkdir(parents=True, exist_ok=True)

    try:
        log_info(
            f"Cloning libdmg-hfsplus ({LIBDMG_BRANCH} @ {LIBDMG_COMMIT_SHA[:12]})..."
        )
        run_cmd(
            [
                "git",
                "clone",
                "--branch",
                LIBDMG_BRANCH,
                "--single-branch",
                LIBDMG_REPO_URL,
                str(src_dir),
            ]
        )
        run_cmd(["git", "checkout", "--detach", LIBDMG_COMMIT_SHA], cwd=src_dir)
        rev = run_cmd(["git", "rev-parse", "HEAD"], cwd=src_dir, capture_output=True)
        actual_sha = rev.stdout.strip()
        if actual_sha != LIBDMG_COMMIT_SHA:
            raise RuntimeError(
                f"libdmg-hfsplus commit mismatch: expected {LIBDMG_COMMIT_SHA}, got {actual_sha}"
            )

        jobs = str(os.cpu_count() or 2)
        run_cmd(
            [
                "cmake",
                "-S",
                str(src_dir),
                "-B",
                str(cmake_build_dir),
                "-DCMAKE_BUILD_TYPE=Release",
            ]
        )
        run_cmd(["cmake", "--build", str(cmake_build_dir), "--target", "dmg-bin", "-j", jobs])

        built_dmg: Path | None = None
        for candidate in (
            cmake_build_dir / "dmg" / "dmg",
            cmake_build_dir / "dmg" / "dmg-bin",
            cmake_build_dir / "dmg",
        ):
            if candidate.is_file():
                built_dmg = candidate
                break
        if built_dmg is None:
            raise RuntimeError(f"Built `dmg` executable not found under {cmake_build_dir}")

        bin_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(built_dmg, dmg_bin)
        ensure_executable([dmg_bin])
    finally:
        shutil.rmtree(build_base, ignore_errors=True)
    log_info(f"Built and cached libdmg-hfsplus dmg at {dmg_bin}")
    return dmg_bin


def detect_sdk_swift_version(
    sdk_path: Path, swift_macosx_dir: Path | None = None
) -> str | None:
    """Inspect SDK .swiftinterface headers to infer the matching Swift compiler version."""
    search_roots = [sdk_path]
    if swift_macosx_dir and swift_macosx_dir.is_dir():
        search_roots.insert(0, swift_macosx_dir)

    version_re = re.compile(
        r"//\s*swift-compiler-version:.*Swift version\s+(\d+\.\d+(?:\.\d+)?)"
    )

    for root in search_roots:
        for dirpath, _dirs, filenames in os.walk(root):
            for fname in filenames:
                if not fname.endswith(".swiftinterface"):
                    continue
                fpath = Path(dirpath) / fname
                try:
                    with open(fpath, "r", encoding="utf-8", errors="ignore") as fh:
                        head = fh.read(2048)
                except OSError:
                    continue
                match = version_re.search(head)
                if match:
                    return match.group(1)
    return None


def resolve_swift_download_url(swift_version: str, arch: str) -> tuple[str, str]:
    """Build official swift.org Ubuntu 24.04 toolchain URL for x86_64 or aarch64."""
    ver = swift_version.strip()
    if ver in SWIFT_DEFAULT_PATCH_VERSIONS:
        ver = SWIFT_DEFAULT_PATCH_VERSIONS[ver]
    if not ver:
        ver = "6.0.3"

    if arch == "x86_64":
        platform_dir = "ubuntu2404"
        platform_suffix = "ubuntu24.04"
    elif arch == "aarch64":
        platform_dir = "ubuntu2404-aarch64"
        platform_suffix = "ubuntu24.04-aarch64"
    else:
        raise ValueError(f"Unsupported architecture for Swift toolchain: {arch!r}")

    url = (
        f"https://download.swift.org/swift-{ver}-release/{platform_dir}/"
        f"swift-{ver}-RELEASE/swift-{ver}-RELEASE-{platform_suffix}.tar.gz"
    )
    return ver, url


def generate_swift_sdk_bundle(
    *,
    work_dir: Path,
    sdk_path: Path,
    bin_dir: Path,
    deployment_target: str,
    clang_rt_path: Path | None = None,
    swift_macosx_dir: Path | None = None,
) -> dict[str, str]:
    """Generate a SwiftPM cross-compilation Swift SDK artifact bundle for macOS arm64 & x86_64."""
    bundle_dir = work_dir / "swift-sdks" / "macos-cross.artifactbundle"
    sdk_def_dir = bundle_dir / "macos-cross-sdk"
    sdk_def_dir.mkdir(parents=True, exist_ok=True)

    def _toolset(arch_tag: str, triple: str) -> dict[str, object]:
        clang_wrapper = str(bin_dir / f"macos-{arch_tag}-clang")
        clangxx_wrapper = str(bin_dir / f"macos-{arch_tag}-clang++")
        ld_wrapper = str(bin_dir / "macos-ld64")
        extra_linker_flags = [
            f"-F{sdk_path / 'System' / 'Library' / 'Frameworks'}",
            f"-L{sdk_path / 'usr' / 'lib'}",
        ]
        if swift_macosx_dir and swift_macosx_dir.is_dir():
            extra_linker_flags.append(f"-L{swift_macosx_dir}")
        if clang_rt_path and clang_rt_path.is_file():
            extra_linker_flags.append(str(clang_rt_path))

        swift_flags = [
            "-sdk",
            str(sdk_path),
            "-target",
            f"{triple}{deployment_target}",
        ]
        if swift_macosx_dir and swift_macosx_dir.is_dir():
            swift_flags.extend(["-I", str(swift_macosx_dir), "-L", str(swift_macosx_dir)])

        return {
            "schemaVersion": "1.0",
            "swiftCompiler": {"extraCLIOptions": swift_flags},
            "cCompiler": {"path": clang_wrapper},
            "cxxCompiler": {"path": clangxx_wrapper},
            "linker": {"path": ld_wrapper, "extraCLIOptions": extra_linker_flags},
        }

    (sdk_def_dir / "toolset-arm64.json").write_text(
        json.dumps(_toolset("arm64", "arm64-apple-macosx"), indent=2) + "\n",
        encoding="utf-8",
    )
    (sdk_def_dir / "toolset-x86_64.json").write_text(
        json.dumps(_toolset("x64", "x86_64-apple-macosx"), indent=2) + "\n",
        encoding="utf-8",
    )

    swift_sdk_json = {
        "schemaVersion": "4.0",
        "targetTriples": {
            "arm64-apple-macosx": {
                "sdkRootPath": str(sdk_path),
                "toolsetPaths": ["toolset-arm64.json"],
            },
            "x86_64-apple-macosx": {
                "sdkRootPath": str(sdk_path),
                "toolsetPaths": ["toolset-x86_64.json"],
            },
        },
    }
    (sdk_def_dir / "swift-sdk.json").write_text(
        json.dumps(swift_sdk_json, indent=2) + "\n", encoding="utf-8"
    )

    info_json = {
        "schemaVersion": "1.0",
        "artifacts": {
            "macos-cross-sdk": {
                "version": deployment_target,
                "type": "swiftSDK",
                "variants": [{"path": "macos-cross-sdk"}],
            }
        },
    }
    (bundle_dir / "info.json").write_text(
        json.dumps(info_json, indent=2) + "\n", encoding="utf-8"
    )

    return {
        "bundle_path": str(bundle_dir),
        "arm64": "arm64-apple-macosx",
        "x86_64": "x86_64-apple-macosx",
    }


def install_swift_toolchain(
    *,
    work_dir: Path,
    sdk_path: Path,
    bin_dir: Path,
    deployment_target: str,
    swift_version: str = "",
    clang_rt_path: Path | None = None,
    swift_macosx_dir: Path | None = None,
    arch: str | None = None,
    tool_cache_dir: Path | None = None,
) -> dict[str, str]:
    """Install matching swift.org Ubuntu 24.04 toolchain and register Swift SDK bundle."""
    resolved_arch = arch or get_host_arch()
    requested = swift_version.strip()
    if not requested:
        detected = detect_sdk_swift_version(sdk_path, swift_macosx_dir)
        if detected:
            parts = detected.split(".")
            minor_key = ".".join(parts[:2])
            requested = SWIFT_DEFAULT_PATCH_VERSIONS.get(minor_key, detected)
            log_info(
                f"Detected Swift version {detected} from SDK .swiftinterface; "
                f"selecting toolchain {requested}"
            )
        else:
            requested = "6.0.3"
            log_info(f"Using default Swift toolchain version {requested}")

    resolved_ver, url = resolve_swift_download_url(requested, resolved_arch)
    cache_root = _resolve_tool_cache(tool_cache_dir, work_dir)
    install_dir = cache_root / "swift" / resolved_ver / resolved_arch
    swift_bin_dir = install_dir / "usr" / "bin"

    if not (swift_bin_dir / "swift").is_file():
        archive_path = work_dir / f"swift-{resolved_ver}-{resolved_arch}.tar.gz"
        if is_github_actions():
            register_scrub_path(archive_path)
        log_info(f"Downloading Swift {resolved_ver} toolchain from {url}")
        try:
            download_file(url, archive_path)
            install_dir.mkdir(parents=True, exist_ok=True)
            with tarfile.open(archive_path, mode="r:gz") as tf:
                members = tf.getmembers()
                for member in members:
                    sanitize_archive_path(member.name)
                    if member.islnk() and member.linkname:
                        sanitize_archive_path(member.linkname)
                # Strip leading top-level swift-... directory from names and hardlinks
                for member in members:
                    parts = member.name.split("/", 1)
                    if len(parts) < 2 or not parts[1]:
                        continue
                    member.name = parts[1]
                    if member.islnk() and member.linkname:
                        link_parts = member.linkname.split("/", 1)
                        if len(link_parts) == 2 and link_parts[1]:
                            member.linkname = link_parts[1]
                    tf.extract(member, path=install_dir, filter="tar")
        finally:
            archive_path.unlink(missing_ok=True)

    append_github_path(swift_bin_dir)

    bundle_info = generate_swift_sdk_bundle(
        work_dir=work_dir,
        sdk_path=sdk_path,
        bin_dir=bin_dir,
        deployment_target=deployment_target,
        clang_rt_path=clang_rt_path,
        swift_macosx_dir=swift_macosx_dir,
    )
    bundle_info["swift_bin_dir"] = str(swift_bin_dir)
    bundle_info["swift_version"] = resolved_ver

    swift_exe = swift_bin_dir / "swift"
    if swift_exe.is_file() and os.name != "nt":
        ensure_executable([swift_exe])
        res = run_cmd(
            [str(swift_exe), "sdk", "install", bundle_info["bundle_path"]],
            check=False,
            capture_output=True,
        )
        if res.returncode != 0 and "already installed" not in (res.stderr + res.stdout):
            log_warn(f"`swift sdk install` exited {res.returncode}: {res.stderr.strip()}")

    append_github_env("SWIFT_SDK_BUNDLE", bundle_info["bundle_path"])
    append_github_env("SWIFT_SDK_ARM64", bundle_info["arm64"])
    append_github_env("SWIFT_SDK_X86_64", bundle_info["x86_64"])
    return bundle_info


def install_nsh(
    *,
    nsh_version: str = "",
    arch: str | None = None,
    tool_cache_dir: Path | None = None,
    work_dir: Path | None = None,
    write_github_files: bool = True,
) -> dict[str, str]:
    """Install and cache Native Shell (`nsh.dev`) keeping NSH_INSTALL_DIR whole."""
    resolved_arch = arch or get_host_arch()
    requested = nsh_version.strip()
    ver_key = requested or "latest"
    cache_root = _resolve_tool_cache(tool_cache_dir, work_dir)
    nsh_install_dir = cache_root / "nsh" / ver_key / resolved_arch
    nsh_bin_dir = nsh_install_dir / "bin"
    nsh_bin = nsh_bin_dir / "nsh"

    if nsh_bin.is_file():
        log_info(f"Using cached Native Shell (nsh) at {nsh_install_dir}")
        ensure_executable([nsh_bin])
    else:
        nsh_install_dir.mkdir(parents=True, exist_ok=True)
        script_dir = work_dir if work_dir is not None else nsh_install_dir.parent
        script_dir.mkdir(parents=True, exist_ok=True)
        script_path = script_dir / "nsh-install.sh"

        log_info(
            f"Downloading Native Shell installer ({NSH_INSTALL_SCRIPT_URL}) "
            f"into NSH_INSTALL_DIR={nsh_install_dir}..."
        )
        try:
            with http_request_with_retry(NSH_INSTALL_SCRIPT_URL, timeout=60.0) as resp:
                script_bytes = resp.read()
            script_path.write_bytes(script_bytes)

            sh_exe = which_linux_tool("sh") or "sh"
            env = dict(os.environ)
            env["NSH_INSTALL_DIR"] = str(nsh_install_dir)
            cmd = [sh_exe, str(script_path)]
            if requested.lower() == "nightly":
                cmd.append("--nightly")
            elif requested:
                env["NSH_VERSION"] = requested

            run_cmd(cmd, env=env)
        finally:
            script_path.unlink(missing_ok=True)

        if not nsh_bin.is_file():
            raise RuntimeError(
                f"Native Shell binary not found at {nsh_bin} after running {NSH_INSTALL_SCRIPT_URL}"
            )
        ensure_executable([nsh_bin])
        log_info(f"Installed Native Shell (nsh) at {nsh_bin}")

    if write_github_files:
        append_github_path(nsh_bin_dir)
        append_github_env("NSH_INSTALL_DIR", nsh_install_dir)

    return {
        "nsh_install_dir": str(nsh_install_dir),
        "nsh_bin_dir": str(nsh_bin_dir),
        "nsh_path": str(nsh_bin),
        "nsh_version": ver_key,
    }
