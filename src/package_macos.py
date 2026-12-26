"""macOS .app bundler, JVM jlink packager, bottom-up rcodesign signer, notarizer, and DMG builder.

Supports three packaging modes on Linux runners:
  1. Native Binary mode: arm64-binary and/or x64-binary -> separate thin .dmg images
     by default, or optional Universal fat binary via llvm-lipo-18 when universal='true'.
  2. Pre-Built .app mode: existing .app directory (e.g. Electron) -> strip, bottom-up
     sign nested binaries/frameworks/helpers/app, optional notarize, pack .dmg.
  3. JVM jlink mode: downloads Eclipse Temurin macOS JDK, creates stripped compressed
     jlink runtime, compiles a lightweight Mach-O C launcher calling JLI_Launch via
     dlopen(libjli.dylib), bundles JARs into Contents/Java/, signs, and packs .dmg.
"""

from __future__ import annotations

import base64
import os
import plistlib
import re
import shlex
import shutil
import stat
import struct
import tarfile
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Mapping, Sequence

from src.common import (
    download_file,
    ensure_executable,
    get_bool_input,
    get_input,
    get_work_dir,
    is_drvfs_or_9p_path,
    is_github_actions,
    is_wsl_environment,
    log_error,
    log_info,
    log_warn,
    register_scrub_path,
    resolve_local_cache_dir,
    run_cmd,
    set_github_output,
    which_linux_tool,
)
from src.icns_gen import generate_icns
from src.verify_artifacts import (
    FAT_MAGIC,
    FAT_MAGIC_64,
    MH_MAGIC_64,
    PLATFORM_MACOS,
    is_macho_file,
    verify_app_bundle,
    verify_dmg,
    verify_macho,
)

LC_SEGMENT_64 = 0x19
DEFAULT_MIN_MACOS_VERSION = "13.0"
NSH_MIN_MACOS_VERSION = "14.0"

# Bundle extensions ordered by signing priority when at identical path depth.
BUNDLE_EXTENSIONS: dict[str, int] = {
    ".framework": 1,
    ".kext": 2,
    ".plugin": 2,
    ".xpc": 3,
    ".appex": 3,
    ".app": 4,
}

# Compact native Mach-O C launcher for JVM jlink mode (~60 lines).
# Resolves Contents/runtime/lib/libjli.dylib relative to _NSGetExecutablePath,
# loads JLI_Launch via dlopen/dlsym, and launches either -jar or main-class.
JVM_LAUNCHER_C_TEMPLATE = r"""#include <dlfcn.h>
#include <limits.h>
#include <mach-o/dyld.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

typedef int (*JLI_Launch_fn)(
    int argc, char **argv,
    int jargc, const char **jargv,
    int appclassc, const char **appclassv,
    const char *fullversion, const char *dotversion,
    const char *pname, const char *lname,
    int javaargs, int cpwildcard, int javaw, int ergo
);

static int resolve_contents_dir(char *out, size_t out_sz) {
    char raw[PATH_MAX];
    uint32_t sz = (uint32_t)sizeof(raw);
    if (_NSGetExecutablePath(raw, &sz) != 0) return -1;
    char resolved[PATH_MAX];
    if (!realpath(raw, resolved)) strncpy(resolved, raw, sizeof(resolved) - 1);
    resolved[sizeof(resolved) - 1] = '\0';
    for (int i = 0; i < 2; i++) {
        char *slash = strrchr(resolved, '/');
        if (!slash) return -1;
        *slash = '\0';
    }
    if (strlen(resolved) >= out_sz) return -1;
    strcpy(out, resolved);
    return 0;
}

int main(int argc, char **argv) {
    char contents[PATH_MAX];
    if (resolve_contents_dir(contents, sizeof(contents)) != 0) {
        fprintf(stderr, "Failed to resolve .app Contents directory\n");
        return 1;
    }
    char jli_path[PATH_MAX];
    snprintf(jli_path, sizeof(jli_path), "%s/runtime/lib/libjli.dylib", contents);
    void *handle = dlopen(jli_path, RTLD_NOW | RTLD_GLOBAL);
    if (!handle) {
        snprintf(jli_path, sizeof(jli_path), "%s/runtime/lib/jli/libjli.dylib", contents);
        handle = dlopen(jli_path, RTLD_NOW | RTLD_GLOBAL);
    }
    if (!handle) {
        fprintf(stderr, "dlopen(libjli.dylib) failed: %s\n", dlerror());
        return 1;
    }
    JLI_Launch_fn launch = (JLI_Launch_fn)dlsym(handle, "JLI_Launch");
    if (!launch) {
        fprintf(stderr, "dlsym(JLI_Launch) failed: %s\n", dlerror());
        return 1;
    }

    char cp_arg[PATH_MAX];
    snprintf(cp_arg, sizeof(cp_arg), "%s/Java/*", contents);
    char jar_arg[PATH_MAX];
    snprintf(jar_arg, sizeof(jar_arg), "%s/Java/%s", contents, MACOS_MAIN_JAR);

    const char *extra_opts[] = { MACOS_EXTRA_JVM_OPTS NULL };
    int extra_count = 0;
    while (extra_opts[extra_count] != NULL) extra_count++;

    int max_args = argc + extra_count + 8;
    char **jargs = (char **)calloc((size_t)max_args, sizeof(char *));
    int n = 0;
    jargs[n++] = argv[0];
    for (int i = 0; i < extra_count; i++) jargs[n++] = (char *)extra_opts[i];
    if (strlen(MACOS_MAIN_JAR) > 0) {
        jargs[n++] = "-jar";
        jargs[n++] = jar_arg;
    } else {
        jargs[n++] = "-cp";
        jargs[n++] = cp_arg;
        jargs[n++] = (char *)MACOS_MAIN_CLASS;
    }
    for (int i = 1; i < argc; i++) jargs[n++] = argv[i];

    int rc = launch(n, jargs, 0, NULL, 0, NULL, "1.0", "1.0",
                    MACOS_APP_NAME, MACOS_APP_NAME, 0, 1, 0, 0);
    free(jargs);
    return rc;
}
"""


@dataclass(frozen=True)
class SigningConfig:
    """Normalized signing and notarization configuration."""

    identity: str = "adhoc"
    p12_file: str = ""
    p12_base64: str = ""
    p12_password: str = ""
    entitlements_path: str = ""
    notarize: bool = False
    asc_key_id: str = ""
    asc_issuer_id: str = ""
    asc_private_key: str = ""

    @property
    def is_adhoc(self) -> bool:
        return self.identity.strip().lower() == "adhoc" and not self.p12_file and not self.p12_base64


def _find_tool(candidates: Sequence[str], env_var: str = "") -> str:
    wsl = is_wsl_environment()
    if env_var:
        explicit = os.environ.get(env_var, "").strip()
        if explicit and Path(explicit).is_file():
            return explicit
    for cand in candidates:
        if "/" in cand or "\\" in cand:
            if wsl and (
                is_drvfs_or_9p_path(cand, mounts_text="")
                or cand.lower().endswith((".exe", ".bat", ".cmd", ".com"))
            ):
                continue
            if Path(cand).is_file():
                return cand
            continue
        found = which_linux_tool(cand, is_wsl=wsl)
        if found:
            return found
    raise FileNotFoundError(
        f"Required tool not found. Tried: {', '.join(candidates)}"
    )


def resolve_package_staging(
    output_dir: str | Path,
    dmg_out: str | Path = "",
    *,
    mounts_text: str | None = None,
    cache_dir: str | Path | None = None,
) -> tuple[Path, bool]:
    """Return (staging_root, uses_ephemeral_ext4_stage).

    When output_dir or dmg_out resides on a Windows DrvFS (/mnt/<drive>) or 9p
    mount, intermediate .app bundle assembly, rcodesign signing, and genisoimage
    HFS+ /Applications symlink staging MUST execute on a native Linux ext4
    directory before copying the finished .dmg to /mnt/*.
    """
    out_str = str(output_dir).strip()
    dmg_str = str(dmg_out).strip()
    on_drvfs = is_drvfs_or_9p_path(out_str, mounts_text=mounts_text) or (
        bool(dmg_str) and is_drvfs_or_9p_path(dmg_str, mounts_text=mounts_text)
    )
    if not on_drvfs:
        return Path(os.path.abspath(out_str)), False

    ext4_parent: Path
    if is_github_actions():
        base = os.environ.get("RUNNER_TEMP", "").strip() or tempfile.gettempdir()
        ext4_parent = Path(base)
    else:
        try:
            ext4_parent = resolve_local_cache_dir(
                cache_dir, strict_drvfs=False, mounts_text=mounts_text
            ) / "tmp"
        except ValueError:
            ext4_parent = Path(tempfile.gettempdir())
    ext4_parent.mkdir(parents=True, exist_ok=True)
    stage_root = Path(tempfile.mkdtemp(prefix="macos-cross-ext4-stage-", dir=str(ext4_parent)))
    log_info(
        f"DrvFS/9p target detected; staging intermediate .app/HFS+ work on native ext4: {stage_root}"
    )
    return stage_root, True


def finalize_dmg_destination(
    built_dmg: Path,
    *,
    final_output_dir: Path,
    dmg_out: str | Path = "",
    total_dmgs: int = 1,
    on_drvfs: bool = False,
) -> Path:
    """Place the finished UDIF .dmg at exact dmg_out (or final_output_dir when staged on ext4)."""
    dmg_out_str = str(dmg_out).strip()
    if dmg_out_str:
        dst = Path(os.path.abspath(dmg_out_str))
        if total_dmgs > 1:
            if dst.suffix.lower() == ".dmg":
                raise ValueError(
                    "dmg-out specifies a single .dmg file path, but multiple .dmg images were built. "
                    "Pass a single architecture, enable universal='true', or pass a directory for dmg-out."
                )
            dst = dst / built_dmg.name
        dst.parent.mkdir(parents=True, exist_ok=True)
        if built_dmg.resolve() != dst.resolve():
            shutil.copy2(built_dmg, dst)
        return dst

    if on_drvfs:
        final_output_dir.mkdir(parents=True, exist_ok=True)
        dst = final_output_dir / built_dmg.name
        if built_dmg.resolve() != dst.resolve():
            shutil.copy2(built_dmg, dst)
        return dst

    return built_dmg


def sanitize_filename(name: str) -> str:
    """Create a filesystem-friendly lowercase slug from an application name for DMG filenames."""
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", name.strip()).strip("-")
    return slug or "App"


def _write_secret_file(path: Path, data: bytes) -> Path:
    """Write secret bytes with 0o600 permissions and register path for post.mjs scrubbing."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    if os.name != "nt":
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
    register_scrub_path(path)
    return path


def _parse_macos_version_tuple(raw: str) -> tuple[int, int]:
    """Parse a macOS version string like '13.0' or '14.2.1' into (major, minor)."""
    cleaned = raw.strip()
    match = re.match(r"^(\d+)(?:\.(\d+))?", cleaned)
    if not match:
        return (0, 0)
    return (int(match.group(1)), int(match.group(2) or 0))


def resolve_effective_min_macos_version(
    requested: str = DEFAULT_MIN_MACOS_VERSION,
    *,
    environ: Mapping[str, str] | None = None,
    workspace_dir: str | Path | None = None,
) -> tuple[str, bool]:
    """Resolve effective LSMinimumSystemVersion with Native Shell (NSH) 14.0 safeguard.

    Returns (effective_version, was_bumped). Automatically bumps versions < 14.0 to
    '14.0' when MACOS_CROSS_NSH_DETECTED == 'true', when nsh.json exists in
    $GITHUB_WORKSPACE or cwd, or when requested is left at default '13.0' while
    MACOSX_DEPLOYMENT_TARGET >= 14.0. Explicit higher versions (e.g. '15.0') are
    always preserved untouched.
    """
    env = os.environ if environ is None else environ
    req = requested.strip() or DEFAULT_MIN_MACOS_VERSION
    req_ver = _parse_macos_version_tuple(req)

    if req_ver >= (14, 0):
        return (req, False)

    nsh_detected = env.get("MACOS_CROSS_NSH_DETECTED", "").strip().lower() == "true"
    if not nsh_detected:
        candidates: list[Path] = []
        if workspace_dir is not None and str(workspace_dir).strip():
            candidates.append(Path(workspace_dir))
        else:
            gh_ws = env.get("GITHUB_WORKSPACE", "").strip()
            if gh_ws:
                candidates.append(Path(gh_ws))
            candidates.append(Path.cwd())
        for root in candidates:
            try:
                if (root / "nsh.json").is_file():
                    nsh_detected = True
                    break
            except OSError:
                continue

    if nsh_detected:
        log_info(
            f"Native Shell (nsh) detected; raising LSMinimumSystemVersion from {req} to {NSH_MIN_MACOS_VERSION}."
        )
        return (NSH_MIN_MACOS_VERSION, True)

    deploy_target = env.get("MACOSX_DEPLOYMENT_TARGET", "").strip()
    if req == DEFAULT_MIN_MACOS_VERSION and deploy_target:
        if _parse_macos_version_tuple(deploy_target) >= (14, 0):
            log_info(
                f"MACOSX_DEPLOYMENT_TARGET={deploy_target} >= 14.0 with default min-macos-version={req}; "
                f"raising LSMinimumSystemVersion to {NSH_MIN_MACOS_VERSION}."
            )
            return (NSH_MIN_MACOS_VERSION, True)

    return (req, False)


def build_info_plist(
    *,
    app_name: str,
    bundle_id: str,
    version: str,
    short_version: str = "",
    min_macos_version: str = "13.0",
    executable_name: str = "",
    has_icon: bool = False,
) -> bytes:
    """Build standard Apple XML Info.plist bytes for a macOS .app bundle."""
    exe = executable_name or app_name
    short_ver = short_version.strip() or version.strip() or "1.0.0"
    payload: dict[str, object] = {
        "CFBundleDevelopmentRegion": "en",
        "CFBundleDisplayName": app_name,
        "CFBundleExecutable": exe,
        "CFBundleIdentifier": bundle_id,
        "CFBundleInfoDictionaryVersion": "6.0",
        "CFBundleName": app_name,
        "CFBundlePackageType": "APPL",
        "CFBundleShortVersionString": short_ver,
        "CFBundleSignature": "????",
        "CFBundleVersion": version.strip() or short_ver,
        "LSMinimumSystemVersion": min_macos_version.strip() or "13.0",
        "NSHighResolutionCapable": True,
    }
    if has_icon:
        payload["CFBundleIconFile"] = "AppIcon"
    return plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=True)


def _slice_has_segment_after_linkedit(data: bytes, offset: int, size: int) -> bool:
    """Return True if a thin 64-bit Mach-O slice has any LC_SEGMENT_64 after __LINKEDIT."""
    if size < 32 or offset + size > len(data):
        return False
    raw_le = struct.unpack_from("<I", data, offset)[0]
    raw_be = struct.unpack_from(">I", data, offset)[0]
    if raw_le == MH_MAGIC_64:
        endian = "<"
    elif raw_be == MH_MAGIC_64:
        endian = ">"
    else:
        return False

    _, _, _, _, ncmds, sizeofcmds, _, _ = struct.unpack_from(f"{endian}IIIIIIII", data, offset)
    pos = offset + 32
    cmds_end = min(pos + sizeofcmds, offset + size)
    segments: list[str] = []
    for _ in range(ncmds):
        if pos + 8 > cmds_end:
            break
        cmd, cmdsize = struct.unpack_from(f"{endian}II", data, pos)
        if cmdsize < 8 or pos + cmdsize > cmds_end:
            break
        if cmd == LC_SEGMENT_64 and cmdsize >= 24:
            segname = data[pos + 8 : pos + 24].split(b"\x00", 1)[0].decode("ascii", errors="ignore")
            segments.append(segname)
        pos += cmdsize
    return "__LINKEDIT" in segments and segments[-1] != "__LINKEDIT"


def has_segment_after_linkedit(binary_path: Path) -> bool:
    """Return True if any Mach-O slice has an LC_SEGMENT_64 after __LINKEDIT (e.g. Go __DWARF)."""
    try:
        data = binary_path.read_bytes()
    except OSError:
        return False
    if len(data) < 32:
        return False

    be_magic = struct.unpack_from(">I", data, 0)[0]
    le_magic = struct.unpack_from("<I", data, 0)[0]
    if be_magic in (FAT_MAGIC, FAT_MAGIC_64) or le_magic in (FAT_MAGIC, FAT_MAGIC_64):
        fat_endian = ">" if be_magic in (FAT_MAGIC, FAT_MAGIC_64) else "<"
        is_fat64 = (be_magic == FAT_MAGIC_64) or (le_magic == FAT_MAGIC_64)
        _, nfat_arch = struct.unpack_from(f"{fat_endian}II", data, 0)
        entry_size = 32 if is_fat64 else 20
        for idx in range(min(nfat_arch, 64)):
            entry_off = 8 + idx * entry_size
            if entry_off + entry_size > len(data):
                break
            if is_fat64:
                _, _, slice_off, slice_sz, _, _ = struct.unpack_from(
                    f"{fat_endian}IIQQII", data, entry_off
                )
            else:
                _, _, slice_off, slice_sz, _ = struct.unpack_from(
                    f"{fat_endian}IIIII", data, entry_off
                )
            if _slice_has_segment_after_linkedit(data, slice_off, slice_sz):
                return True
        return False
    return _slice_has_segment_after_linkedit(data, 0, len(data))


def strip_macho_binary(binary_path: Path) -> None:
    """Strip symbols from a Mach-O binary using llvm-strip-18 (removing trailing __DWARF if present)."""
    strip_bin = _find_tool(
        ("llvm-strip-18", "/usr/bin/llvm-strip-18", "llvm-strip", "strip")
    )
    if has_segment_after_linkedit(binary_path):
        log_info(
            f"Stripping debug and local symbols (-S -x) to keep __LINKEDIT final: {binary_path.name}"
        )
        run_cmd([strip_bin, "-S", "-x", str(binary_path)])
    else:
        log_info(f"Stripping local symbols: {binary_path.name}")
        run_cmd([strip_bin, "-x", str(binary_path)])


def strip_app_bundle_machos(app_bundle: Path) -> int:
    """Find every Mach-O binary inside an .app bundle and strip local symbols."""
    count = 0
    for root, _dirs, files in os.walk(app_bundle, followlinks=False):
        root_path = Path(root)
        for fname in sorted(files):
            candidate = root_path / fname
            if is_macho_file(candidate):
                strip_macho_binary(candidate)
                count += 1
    return count


def lipo_universal_binary(arm64_bin: Path, x64_bin: Path, output_bin: Path) -> Path:
    """Combine thin arm64 and x86_64 Mach-O binaries into a fat Universal binary via llvm-lipo-18."""
    lipo_bin = _find_tool(
        ("llvm-lipo-18", "/usr/bin/llvm-lipo-18", "llvm-lipo", "lipo")
    )
    output_bin.parent.mkdir(parents=True, exist_ok=True)
    log_info(f"Creating Universal Mach-O binary via {Path(lipo_bin).name}: {output_bin.name}")
    run_cmd([lipo_bin, "-create", str(arm64_bin), str(x64_bin), "-output", str(output_bin)])
    ensure_executable([output_bin])
    return output_bin


def _copy_tree_contents(src_dir: Path, dst_dir: Path) -> None:
    """Copy directory contents into dst_dir preserving symlinks."""
    dst_dir.mkdir(parents=True, exist_ok=True)
    for entry in sorted(src_dir.iterdir()):
        target = dst_dir / entry.name
        if entry.is_symlink():
            if target.exists() or target.is_symlink():
                if target.is_dir() and not target.is_symlink():
                    shutil.rmtree(target)
                else:
                    target.unlink()
            os.symlink(os.readlink(entry), target)
        elif entry.is_dir():
            shutil.copytree(entry, target, symlinks=True, dirs_exist_ok=True)
        else:
            shutil.copy2(entry, target)


def _apply_optional_bundle_assets(
    app_bundle: Path,
    *,
    icon_path: str = "",
    resources_dir: str = "",
    frameworks_dir: str = "",
) -> bool:
    """Embed icon, resources-dir, and frameworks-dir into an .app bundle; return True if icon added."""
    contents = app_bundle / "Contents"
    res_dst = contents / "Resources"
    fw_dst = contents / "Frameworks"
    res_dst.mkdir(parents=True, exist_ok=True)

    has_icon = False
    if icon_path.strip():
        generate_icns(Path(icon_path), res_dst / "AppIcon.icns")
        has_icon = True

    if resources_dir.strip():
        src_res = Path(resources_dir)
        if not src_res.is_dir():
            raise FileNotFoundError(f"resources-dir not found: {src_res}")
        _copy_tree_contents(src_res, res_dst)

    if frameworks_dir.strip():
        src_fw = Path(frameworks_dir)
        if not src_fw.is_dir():
            raise FileNotFoundError(f"frameworks-dir not found: {src_fw}")
        _copy_tree_contents(src_fw, fw_dst)

    return has_icon


def assemble_native_app_bundle(
    *,
    binary_path: Path,
    app_bundle: Path,
    app_name: str,
    bundle_id: str,
    version: str,
    short_version: str = "",
    min_macos_version: str = "13.0",
    icon_path: str = "",
    info_plist_path: str = "",
    resources_dir: str = "",
    frameworks_dir: str = "",
) -> Path:
    """Assemble a complete macOS .app bundle around a native Mach-O executable."""
    if app_bundle.exists():
        shutil.rmtree(app_bundle)

    contents = app_bundle / "Contents"
    macos_dir = contents / "MacOS"
    macos_dir.mkdir(parents=True, exist_ok=True)

    dst_binary = macos_dir / app_name
    shutil.copy2(binary_path, dst_binary)
    ensure_executable([dst_binary])

    has_icon = _apply_optional_bundle_assets(
        app_bundle,
        icon_path=icon_path,
        resources_dir=resources_dir,
        frameworks_dir=frameworks_dir,
    )

    (contents / "PkgInfo").write_bytes(b"APPL????")

    if info_plist_path.strip():
        src_plist = Path(info_plist_path)
        if not src_plist.is_file():
            raise FileNotFoundError(f"info-plist-path not found: {src_plist}")
        shutil.copy2(src_plist, contents / "Info.plist")
    else:
        plist_bytes = build_info_plist(
            app_name=app_name,
            bundle_id=bundle_id,
            version=version,
            short_version=short_version,
            min_macos_version=min_macos_version,
            executable_name=app_name,
            has_icon=has_icon,
        )
        (contents / "Info.plist").write_bytes(plist_bytes)

    return app_bundle


def _is_valid_nested_bundle(bundle_dir: Path) -> bool:
    """Return True if a nested bundle has an Info.plist structure recognized by rcodesign."""
    suffix = bundle_dir.suffix.lower()
    if suffix == ".framework":
        candidates = (
            bundle_dir / "Resources" / "Info.plist",
            bundle_dir / "Versions" / "Current" / "Resources" / "Info.plist",
            bundle_dir / "Versions" / "A" / "Resources" / "Info.plist",
            bundle_dir / "Info.plist",
        )
        return any(c.is_file() for c in candidates)
    return (bundle_dir / "Contents" / "Info.plist").is_file() or (bundle_dir / "Info.plist").is_file()


def _enclosing_bundle_for_file(file_path: Path, root_app: Path) -> Path:
    """Return the innermost enclosing bundle directory (.app/.framework/.xpc/...) for file_path."""
    current = file_path.parent
    while current != root_app and root_app in current.parents:
        if current.suffix.lower() in BUNDLE_EXTENSIONS:
            return current
        current = current.parent
    return root_app


def _is_bundle_main_executable(macho_path: Path, enclosing_bundle: Path) -> bool:
    """Return True if macho_path is the main executable inside enclosing_bundle/Contents/MacOS/."""
    if enclosing_bundle.suffix.lower() in (".app", ".xpc", ".appex", ".plugin"):
        try:
            rel = macho_path.relative_to(enclosing_bundle)
            return len(rel.parts) == 3 and rel.parts[0] == "Contents" and rel.parts[1] == "MacOS"
        except ValueError:
            return False
    return False


def collect_sign_targets(app_bundle: Path) -> list[Path]:
    """Return all signing targets inside app_bundle in strict bottom-up (deepest-first) order.

    Order invariant:
      1. Nested Mach-O binaries (`.dylib`, `.so`, framework binaries, helper binaries that are
         not a bundle's own Contents/MacOS main executable) sorted deepest-first.
      2. Nested bundles (`.framework`, `.plugin`, `.kext`, `.xpc`, `.appex`, `.app`) sorted
         deepest-first (at equal depth: `.framework` before `.app`).
      3. Top-level `app_bundle` ALWAYS last, sealing all already-signed nested artifacts.
    """
    root = app_bundle.resolve()
    if not root.is_dir():
        raise FileNotFoundError(f".app bundle not found: {root}")

    nested_bundles: list[Path] = []
    standalone_machos: list[Path] = []

    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        current_dir = Path(dirpath)
        dirnames.sort()
        for dname in dirnames:
            dpath = current_dir / dname
            if dpath.is_symlink():
                continue
            if dpath.suffix.lower() in BUNDLE_EXTENSIONS:
                nested_bundles.append(dpath)

        for fname in sorted(filenames):
            fpath = current_dir / fname
            if not is_macho_file(fpath):
                continue
            enclosing = _enclosing_bundle_for_file(fpath, root)
            # Bundle main executables under Contents/MacOS/ are signed when their enclosing bundle is signed.
            if (enclosing == root or _is_valid_nested_bundle(enclosing)) and _is_bundle_main_executable(fpath, enclosing):
                continue
            standalone_machos.append(fpath)

    # Sort deepest first, deterministic lexicographical tie-breaker.
    standalone_machos.sort(
        key=lambda p: (-len(p.relative_to(root).parts), p.relative_to(root).as_posix())
    )
    nested_bundles.sort(
        key=lambda p: (
            -len(p.relative_to(root).parts),
            BUNDLE_EXTENSIONS.get(p.suffix.lower(), 99),
            p.relative_to(root).as_posix(),
        )
    )

    ordered: list[Path] = []
    seen: set[Path] = set()

    # Interleave standalone Mach-O binaries and nested bundles strictly from deepest to shallowest
    # so a binary inside a deeply nested Helper.app is always signed before Helper.app itself.
    combined: list[tuple[int, int, str, Path]] = []
    for m in standalone_machos:
        rel = m.relative_to(root)
        # Priority 0 for raw binaries before bundle wrappers at the same depth.
        combined.append((-len(rel.parts), 0, rel.as_posix(), m))
    for b in nested_bundles:
        if not _is_valid_nested_bundle(b):
            # Minimal frameworks without Info.plist still had their Mach-O binaries collected above.
            continue
        rel = b.relative_to(root)
        combined.append((-len(rel.parts), BUNDLE_EXTENSIONS.get(b.suffix.lower(), 50), rel.as_posix(), b))

    combined.sort(key=lambda item: (item[0], item[1], item[2]))
    for _, _, _, path in combined:
        if path not in seen:
            ordered.append(path)
            seen.add(path)

    ordered.append(root)
    return ordered


def _prepare_signing_credentials(
    cfg: SigningConfig, secrets_dir: Path
) -> tuple[Path | None, Path | None]:
    """Stage temporary .p12 and password files with 0o600 perms and post.mjs scrub registration."""
    if cfg.is_adhoc:
        return None, None

    p12_path: Path | None = None
    if cfg.p12_file.strip():
        p12_path = Path(cfg.p12_file).resolve()
        if not p12_path.is_file():
            raise FileNotFoundError(f"p12-file not found: {p12_path}")
    elif cfg.p12_base64.strip():
        raw_p12 = base64.b64decode(cfg.p12_base64.strip())
        p12_path = _write_secret_file(secrets_dir / "signing-cert.p12", raw_p12)
    else:
        raise ValueError(
            "Developer ID signing requested (codesign-identity != 'adhoc') "
            "but neither p12-file nor p12-base64 was provided."
        )

    pw_path: Path | None = None
    if cfg.p12_password != "":
        pw_path = _write_secret_file(
            secrets_dir / "signing-cert.pass",
            cfg.p12_password.encode("utf-8"),
        )

    return p12_path, pw_path


def sign_app_bundle(
    app_bundle: Path,
    cfg: SigningConfig,
    work_dir: Path,
) -> list[Path]:
    """Sign an .app bundle bottom-up using rcodesign (ad-hoc or Developer ID .p12)."""
    rcodesign = _find_tool(("rcodesign",), env_var="RCODESIGN_PATH")
    targets = collect_sign_targets(app_bundle)

    secrets_dir = work_dir / "signing-secrets"
    secrets_dir.mkdir(parents=True, exist_ok=True)
    register_scrub_path(secrets_dir)

    p12_path, pw_path = _prepare_signing_credentials(cfg, secrets_dir)

    try:
        for target in targets:
            cmd: list[str] = [rcodesign, "sign"]
            if p12_path is not None:
                cmd.extend(["--p12-file", str(p12_path)])
                if pw_path is not None:
                    cmd.extend(["--p12-password-file", str(pw_path)])
                cmd.extend(["--code-signature-flags", "runtime"])

            is_entitleable = target.is_dir() and target.suffix.lower() in (".app", ".xpc", ".appex")
            if cfg.entitlements_path.strip() and is_entitleable:
                ent_path = Path(cfg.entitlements_path).resolve()
                if not ent_path.is_file():
                    raise FileNotFoundError(f"entitlements-path not found: {ent_path}")
                cmd.extend(["--entitlements-xml-file", str(ent_path)])

            cmd.append(str(target))
            log_info(f"Signing ({'adhoc' if cfg.is_adhoc else 'Developer ID'}): {target.name}")
            run_cmd(cmd)
    finally:
        # Immediately erase staged secret files after signing completes.
        if secrets_dir.exists():
            shutil.rmtree(secrets_dir, ignore_errors=True)

    return targets


def _decode_private_key_pem(raw_key: str) -> bytes:
    stripped = raw_key.strip()
    if "BEGIN PRIVATE KEY" in stripped or "BEGIN EC PRIVATE KEY" in stripped:
        return (stripped + "\n").encode("utf-8")
    return base64.b64decode(stripped)


def notarize_artifact(artifact_path: Path, cfg: SigningConfig, work_dir: Path) -> None:
    """Notarize and staple an artifact using rcodesign notary-submit --wait --staple."""
    if not cfg.notarize:
        return
    if cfg.is_adhoc:
        raise ValueError(
            "Apple notarization requires a Developer ID certificate (p12-file/p12-base64); "
            "ad-hoc signed artifacts cannot be notarized."
        )
    if not (cfg.asc_key_id.strip() and cfg.asc_issuer_id.strip() and cfg.asc_private_key.strip()):
        raise ValueError(
            "Notarization enabled (notarize='true') but app-store-connect-key-id, "
            "app-store-connect-issuer-id, and app-store-connect-private-key are all required."
        )

    rcodesign = _find_tool(("rcodesign",), env_var="RCODESIGN_PATH")
    notary_dir = work_dir / "notary-secrets"
    notary_dir.mkdir(parents=True, exist_ok=True)
    register_scrub_path(notary_dir)

    try:
        p8_path = _write_secret_file(
            notary_dir / f"AuthKey_{cfg.asc_key_id.strip()}.p8",
            _decode_private_key_pem(cfg.asc_private_key),
        )
        api_key_json = notary_dir / "asc-api-key.json"
        register_scrub_path(api_key_json)

        run_cmd(
            [
                rcodesign,
                "encode-app-store-connect-api-key",
                "--output-path",
                str(api_key_json),
                cfg.asc_issuer_id.strip(),
                cfg.asc_key_id.strip(),
                str(p8_path),
            ]
        )
        if os.name != "nt" and api_key_json.exists():
            os.chmod(api_key_json, stat.S_IRUSR | stat.S_IWUSR)

        log_info(f"Submitting {artifact_path.name} to Apple Notary service (--wait --staple)")
        run_cmd(
            [
                rcodesign,
                "notary-submit",
                "--api-key-path",
                str(api_key_json),
                "--wait",
                "--staple",
                str(artifact_path),
            ]
        )
    finally:
        if notary_dir.exists():
            shutil.rmtree(notary_dir, ignore_errors=True)


def create_dmg(
    app_bundle: Path,
    output_dmg: Path,
    *,
    volume_name: str,
    work_dir: Path,
) -> Path:
    """Create a compressed UDIF UDZO .dmg via genisoimage + libdmg-hfsplus `dmg <in.iso> <out.dmg>`."""
    genisoimage = _find_tool(("genisoimage", "mkisofs"))
    dmg_tool = _find_tool(("dmg",), env_var="DMG_PATH")

    output_dmg.parent.mkdir(parents=True, exist_ok=True)
    stage_dir = Path(tempfile.mkdtemp(prefix="dmg-stage-", dir=str(work_dir)))
    raw_iso = work_dir / f"{output_dmg.stem}.raw.iso"
    try:
        staged_app = stage_dir / app_bundle.name
        shutil.copytree(app_bundle, staged_app, symlinks=True)
        apps_link = stage_dir / "Applications"
        os.symlink("/Applications", apps_link)

        log_info(f"Building HFS+ image for {app_bundle.name}")
        run_cmd(
            [
                genisoimage,
                "-V",
                volume_name[:27],
                "-D",
                "-R",
                "-apple",
                "-no-pad",
                "-o",
                str(raw_iso),
                str(stage_dir),
            ]
        )

        log_info(f"Compressing UDIF UDZO DMG: {output_dmg.name}")
        run_cmd([dmg_tool, str(raw_iso), str(output_dmg)])
    finally:
        shutil.rmtree(stage_dir, ignore_errors=True)
        raw_iso.unlink(missing_ok=True)

    verify_dmg(output_dmg)
    return output_dmg


def _c_string_literal(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _download_temurin_macos_jdk(
    jdk_version: str,
    arch: str,
    work_dir: Path,
) -> Path:
    """Download and extract official Eclipse Temurin macOS JDK for jlink cross-targeting."""
    adoptium_arch = "aarch64" if arch == "arm64" else "x64"
    cache_base = Path(
        os.environ.get("RUNNER_TOOL_CACHE", "").strip() or str(work_dir)
    ) / "temurin-macos-jdk" / jdk_version / adoptium_arch
    jmods_marker = list(cache_base.glob("**/Contents/Home/jmods"))
    if jmods_marker:
        return jmods_marker[0].parent

    cache_base.mkdir(parents=True, exist_ok=True)
    url = (
        f"https://api.adoptium.net/v3/binary/latest/{jdk_version}/ga/mac/"
        f"{adoptium_arch}/jdk/hotspot/normal/eclipse"
    )
    tar_path = work_dir / f"temurin-{jdk_version}-mac-{adoptium_arch}.tar.gz"
    log_info(f"Downloading Eclipse Temurin macOS JDK {jdk_version} ({adoptium_arch})")
    download_file(url, tar_path)

    with tarfile.open(tar_path, mode="r:gz") as tar:
        root_resolved = cache_base.resolve()
        for member in tar.getmembers():
            rel = member.name.lstrip("./")
            if not rel:
                continue
            target = (cache_base / rel).resolve()
            if target != root_resolved and root_resolved not in target.parents:
                raise ValueError(f"Unsafe JDK archive path rejected: {member.name!r}")
        tar.extractall(path=cache_base)
    tar_path.unlink(missing_ok=True)

    jmods_found = list(cache_base.glob("**/Contents/Home/jmods"))
    if not jmods_found:
        raise RuntimeError(f"Unable to locate Contents/Home/jmods inside extracted JDK at {cache_base}")
    return jmods_found[0].parent


def _compile_jvm_launcher(
    *,
    arch: str,
    app_name: str,
    main_class: str,
    main_jar: str,
    jvm_options: str,
    min_macos_version: str,
    output_bin: Path,
    work_dir: Path,
) -> Path:
    """Compile the compact native Mach-O C launcher invoking JLI_Launch via dlopen(libjli.dylib)."""
    extra_tokens = shlex.split(jvm_options) if jvm_options.strip() else []
    extra_c = " ".join(f"{_c_string_literal(tok)}," for tok in extra_tokens)

    c_source = (
        f"#define MACOS_APP_NAME {_c_string_literal(app_name)}\n"
        f"#define MACOS_MAIN_CLASS {_c_string_literal(main_class)}\n"
        f"#define MACOS_MAIN_JAR {_c_string_literal(main_jar)}\n"
        f"#define MACOS_EXTRA_JVM_OPTS {extra_c}\n"
        + JVM_LAUNCHER_C_TEMPLATE
    )
    src_file = work_dir / f"jvm_launcher_{arch}.c"
    src_file.write_text(c_source, encoding="utf-8")

    wrapper_name = "macos-arm64-clang" if arch == "arm64" else "macos-x64-clang"
    compiler = which_linux_tool(wrapper_name)
    output_bin.parent.mkdir(parents=True, exist_ok=True)

    if compiler:
        cmd = [
            compiler,
            "-Os",
            "-Wl,-dead_strip",
            str(src_file),
            "-o",
            str(output_bin),
        ]
    else:
        clang = _find_tool(("clang-18", "clang"))
        sdk = os.environ.get("MACOSX_SDKROOT", "") or os.environ.get("SDKROOT", "")
        if not sdk:
            raise RuntimeError(
                "MACOSX_SDKROOT / SDKROOT must be set to compile the JVM Mach-O launcher."
            )
        target_triple = (
            f"{'arm64' if arch == 'arm64' else 'x86_64'}-apple-macos{min_macos_version}"
        )
        cmd = [
            clang,
            "-target",
            target_triple,
            "-isysroot",
            sdk,
            "-fuse-ld=lld",
            "-Os",
            "-Wl,-dead_strip",
            str(src_file),
            "-o",
            str(output_bin),
        ]

    log_info(f"Compiling native Mach-O JVM launcher ({arch}) -> {output_bin.name}")
    run_cmd(cmd)
    ensure_executable([output_bin])
    return output_bin


def build_jvm_jlink_app(
    *,
    arch: str,
    app_bundle: Path,
    app_name: str,
    bundle_id: str,
    version: str,
    short_version: str,
    min_macos_version: str,
    jvm_jars_dir: Path,
    main_class: str,
    main_jar: str,
    jdk_version: str,
    jdk_modules: str,
    jvm_options: str,
    icon_path: str,
    info_plist_path: str,
    resources_dir: str,
    frameworks_dir: str,
    strip_symbols: bool,
    work_dir: Path,
) -> Path:
    """Mode 3: Build a self-contained macOS .app using Eclipse Temurin jlink + native C launcher."""
    if not jvm_jars_dir.is_dir():
        raise FileNotFoundError(f"jvm-jars-dir not found: {jvm_jars_dir}")
    if not main_class.strip() and not main_jar.strip():
        raise ValueError("JVM jlink mode requires either main-class or main-jar.")

    jlink_bin = _find_tool(
        (
            str(Path(os.environ.get("JAVA_HOME", "")) / "bin" / "jlink")
            if os.environ.get("JAVA_HOME")
            else "jlink",
            "jlink",
        )
    )
    macos_jdk_home = _download_temurin_macos_jdk(jdk_version, arch, work_dir)
    launcher_bin = _compile_jvm_launcher(
        arch=arch,
        app_name=app_name,
        main_class=main_class.strip(),
        main_jar=main_jar.strip(),
        jvm_options=jvm_options,
        min_macos_version=min_macos_version,
        output_bin=work_dir / f"launcher-{arch}",
        work_dir=work_dir,
    )
    if strip_symbols:
        strip_macho_binary(launcher_bin)

    assemble_native_app_bundle(
        binary_path=launcher_bin,
        app_bundle=app_bundle,
        app_name=app_name,
        bundle_id=bundle_id,
        version=version,
        short_version=short_version,
        min_macos_version=min_macos_version,
        icon_path=icon_path,
        info_plist_path=info_plist_path,
        resources_dir=resources_dir,
        frameworks_dir=frameworks_dir,
    )

    runtime_dir = app_bundle / "Contents" / "runtime"
    log_info(f"Running jlink for macOS {arch} modules={jdk_modules}")
    run_cmd(
        [
            jlink_bin,
            "--module-path",
            str(macos_jdk_home / "jmods"),
            "--add-modules",
            jdk_modules,
            "--output",
            str(runtime_dir),
            "--compress=zip-9",
            "--strip-debug",
            "--no-man-pages",
            "--no-header-files",
        ]
    )

    # Ensure Contents/runtime/lib/libjli.dylib symlink exists for dlopen.
    lib_dir = runtime_dir / "lib"
    jli_direct = lib_dir / "libjli.dylib"
    jli_nested = lib_dir / "jli" / "libjli.dylib"
    if jli_nested.is_file() and not jli_direct.exists():
        os.symlink("jli/libjli.dylib", jli_direct)

    if strip_symbols:
        for dylib in sorted(runtime_dir.rglob("*.dylib")):
            if is_macho_file(dylib):
                strip_macho_binary(dylib)

    java_dir = app_bundle / "Contents" / "Java"
    _copy_tree_contents(jvm_jars_dir, java_dir)
    return app_bundle


def _parse_jvm_arches(raw: str) -> list[str]:
    arches: list[str] = []
    for part in re.split(r"[\s,;]+", raw.strip().lower()):
        if not part:
            continue
        if part in ("both", "all"):
            for a in ("arm64", "x64"):
                if a not in arches:
                    arches.append(a)
        elif part in ("arm64", "aarch64"):
            if "arm64" not in arches:
                arches.append("arm64")
        elif part in ("x64", "x86_64", "amd64"):
            if "x64" not in arches:
                arches.append("x64")
        else:
            raise ValueError(f"Unsupported jvm-arch value: {part!r} (use arm64, x64, or arm64,x64)")
    return arches or ["arm64"]


def package_macos(
    *,
    app_name: str,
    bundle_id: str,
    version: str = "1.0.0",
    short_version: str = "",
    min_macos_version: str = "13.0",
    arm64_binary: str = "",
    x64_binary: str = "",
    universal: bool = False,
    app_bundle: str = "",
    jvm_jars_dir: str = "",
    main_class: str = "",
    main_jar: str = "",
    jdk_version: str = "21",
    jdk_modules: str = "java.base,java.desktop,java.logging,jdk.unsupported",
    jvm_options: str = "",
    jvm_arch: str = "arm64",
    icon_path: str = "",
    info_plist_path: str = "",
    resources_dir: str = "",
    frameworks_dir: str = "",
    strip_symbols: bool = True,
    signing_cfg: SigningConfig | None = None,
    output_dir: str | Path = "dist-macos",
    dmg_out: str | Path = "",
    build_dmg: bool = True,
    cache_dir: str | Path | None = None,
    mounts_text: str | None = None,
) -> dict[str, str]:
    """Package, sign, optionally notarize, and build UDIF .dmg artifacts (CI & local/WSL2)."""
    if not app_name.strip():
        raise ValueError("Missing required input: app-name")
    if not bundle_id.strip():
        raise ValueError("Missing required input: bundle-id")

    min_macos_version, _ = resolve_effective_min_macos_version(min_macos_version)

    cfg = SigningConfig() if signing_cfg is None else signing_cfg
    final_output_dir = Path(os.path.abspath(str(output_dir)))
    dmg_out_str = str(dmg_out).strip()

    stage_root, on_drvfs = resolve_package_staging(
        output_dir, dmg_out_str, mounts_text=mounts_text, cache_dir=cache_dir
    )
    if on_drvfs:
        stage_root.mkdir(parents=True, exist_ok=True)
        work_dir = stage_root / ".work"
        work_dir.mkdir(parents=True, exist_ok=True)
        active_out_dir = stage_root / "out"
        active_out_dir.mkdir(parents=True, exist_ok=True)
    else:
        final_output_dir.mkdir(parents=True, exist_ok=True)
        work_dir = get_work_dir(prefix="macos-cross-pkg-")
        active_out_dir = final_output_dir

    slug = sanitize_filename(app_name)
    # Built artifacts keyed by variant: 'arm64', 'x64', 'universal', or 'bundle'.
    built_apps: list[tuple[str, Path]] = []

    try:
        if app_bundle:
            # Mode 2: Pre-Built .app (e.g. Electron)
            src_app = Path(app_bundle).resolve()
            if not src_app.is_dir():
                raise FileNotFoundError(f"Pre-built app-bundle not found: {src_app}")
            dst_app = active_out_dir / f"{app_name}.app"
            if dst_app.exists():
                shutil.rmtree(dst_app)
            shutil.copytree(src_app, dst_app, symlinks=True)
            _apply_optional_bundle_assets(
                dst_app,
                icon_path=icon_path,
                resources_dir=resources_dir,
                frameworks_dir=frameworks_dir,
            )
            if strip_symbols:
                strip_app_bundle_machos(dst_app)
            built_apps.append(("bundle", dst_app))

        elif jvm_jars_dir:
            # Mode 3: JVM jlink
            arches = _parse_jvm_arches(jvm_arch)
            for arch in arches:
                variant_dir = active_out_dir / arch if len(arches) > 1 else active_out_dir
                variant_dir.mkdir(parents=True, exist_ok=True)
                dst_app = variant_dir / f"{app_name}.app"
                build_jvm_jlink_app(
                    arch=arch,
                    app_bundle=dst_app,
                    app_name=app_name,
                    bundle_id=bundle_id,
                    version=version,
                    short_version=short_version,
                    min_macos_version=min_macos_version,
                    jvm_jars_dir=Path(jvm_jars_dir),
                    main_class=main_class,
                    main_jar=main_jar,
                    jdk_version=jdk_version,
                    jdk_modules=jdk_modules,
                    jvm_options=jvm_options,
                    icon_path=icon_path,
                    info_plist_path=info_plist_path,
                    resources_dir=resources_dir,
                    frameworks_dir=frameworks_dir,
                    strip_symbols=strip_symbols,
                    work_dir=work_dir,
                )
                built_apps.append((arch, dst_app))

        elif arm64_binary or x64_binary:
            # Mode 1: Native Binary (separate thin by default, optional Universal fat)
            staged_bins: dict[str, Path] = {}
            for arch_key, raw_path in (("arm64", arm64_binary), ("x64", x64_binary)):
                if not raw_path:
                    continue
                src_bin = Path(raw_path).resolve()
                if not src_bin.is_file():
                    raise FileNotFoundError(f"{arch_key}-binary not found: {src_bin}")
                copied = work_dir / f"{slug}-{arch_key}"
                shutil.copy2(src_bin, copied)
                ensure_executable([copied])
                if strip_symbols:
                    strip_macho_binary(copied)
                staged_bins[arch_key] = copied

            if universal:
                if "arm64" not in staged_bins or "x64" not in staged_bins:
                    raise ValueError(
                        "universal='true' requires both arm64-binary and x64-binary inputs."
                    )
                uni_bin = lipo_universal_binary(
                    staged_bins["arm64"],
                    staged_bins["x64"],
                    work_dir / f"{slug}-universal",
                )
                dst_app = active_out_dir / f"{app_name}.app"
                assemble_native_app_bundle(
                    binary_path=uni_bin,
                    app_bundle=dst_app,
                    app_name=app_name,
                    bundle_id=bundle_id,
                    version=version,
                    short_version=short_version,
                    min_macos_version=min_macos_version,
                    icon_path=icon_path,
                    info_plist_path=info_plist_path,
                    resources_dir=resources_dir,
                    frameworks_dir=frameworks_dir,
                )
                built_apps.append(("universal", dst_app))
            else:
                multi = len(staged_bins) > 1
                for arch_key in ("arm64", "x64"):
                    if arch_key not in staged_bins:
                        continue
                    variant_dir = active_out_dir / arch_key if multi else active_out_dir
                    variant_dir.mkdir(parents=True, exist_ok=True)
                    dst_app = variant_dir / f"{app_name}.app"
                    assemble_native_app_bundle(
                        binary_path=staged_bins[arch_key],
                        app_bundle=dst_app,
                        app_name=app_name,
                        bundle_id=bundle_id,
                        version=version,
                        short_version=short_version,
                        min_macos_version=min_macos_version,
                        icon_path=icon_path,
                        info_plist_path=info_plist_path,
                        resources_dir=resources_dir,
                        frameworks_dir=frameworks_dir,
                    )
                    built_apps.append((arch_key, dst_app))
        else:
            raise ValueError(
                "No package input specified. Provide arm64-binary/x64-binary (Native mode), "
                "app-bundle (Pre-Built .app mode), or jvm-jars-dir (JVM jlink mode)."
            )

        app_paths: list[str] = []
        dmg_paths: list[str] = []
        dmg_arm64 = ""
        dmg_x64 = ""
        dmg_universal = ""

        for variant, app_path in built_apps:
            sign_app_bundle(app_path, cfg, work_dir)
            verified = verify_app_bundle(
                app_path,
                expected_platform=PLATFORM_MACOS,
                require_code_signature=True,
            )
            log_info(
                f"Verified signed .app bundle {app_path.name} "
                f"({len(verified)} Mach-O binary/binaries checked)"
            )

            # Copy .app out of ephemeral ext4 staging when output_dir is requested on another mount.
            delivered_app = app_path
            if on_drvfs:
                rel_app = app_path.relative_to(active_out_dir)
                target_app = final_output_dir / rel_app
                target_app.parent.mkdir(parents=True, exist_ok=True)
                try:
                    if target_app.exists():
                        shutil.rmtree(target_app)
                    shutil.copytree(app_path, target_app, symlinks=True)
                    delivered_app = target_app
                except OSError as copy_err:
                    if build_dmg:
                        log_warn(
                            f"Skipped copying .app bundle to DrvFS ({target_app}): {copy_err}; "
                            "delivering finished .dmg instead."
                        )
                    else:
                        raise
            app_paths.append(str(delivered_app))

            if build_dmg:
                if variant == "bundle":
                    slices = {s.arch for res in verified for s in res.slices}
                    if slices == {"arm64"}:
                        dmg_label = "arm64"
                    elif slices == {"x86_64"}:
                        dmg_label = "x64"
                    elif slices == {"arm64", "x86_64"}:
                        dmg_label = "universal"
                    else:
                        dmg_label = "bundle"
                else:
                    dmg_label = variant

                staged_dmg = active_out_dir / f"{slug}-macos-{dmg_label}.dmg"
                create_dmg(app_path, staged_dmg, volume_name=app_name, work_dir=work_dir)

                if cfg.notarize:
                    notarize_artifact(staged_dmg, cfg, work_dir)

                final_dmg = finalize_dmg_destination(
                    staged_dmg,
                    final_output_dir=final_output_dir,
                    dmg_out=dmg_out_str,
                    total_dmgs=len(built_apps),
                    on_drvfs=on_drvfs,
                )
                dmg_paths.append(str(final_dmg))
                if dmg_label == "arm64":
                    dmg_arm64 = str(final_dmg)
                elif dmg_label == "x64":
                    dmg_x64 = str(final_dmg)
                elif dmg_label == "universal":
                    dmg_universal = str(final_dmg)
            elif cfg.notarize:
                notarize_artifact(app_path, cfg, work_dir)

        outputs = {
            "app-path": app_paths[0] if app_paths else "",
            "app-paths": ",".join(app_paths),
            "dmg-paths": ",".join(dmg_paths),
            "dmg-arm64-path": dmg_arm64,
            "dmg-x64-path": dmg_x64,
            "dmg-universal-path": dmg_universal,
        }
        for key, value in outputs.items():
            set_github_output(key, value)

        log_info(
            f"Packaging complete: {len(app_paths)} .app bundle(s), {len(dmg_paths)} .dmg image(s)."
        )
        return outputs
    finally:
        if on_drvfs and stage_root.exists():
            shutil.rmtree(stage_root, ignore_errors=True)


def run() -> None:
    """Entry point invoked by `python -m src.cli package`."""
    signing_cfg = SigningConfig(
        identity=get_input("codesign-identity", "adhoc"),
        p12_file=get_input("p12-file", ""),
        p12_base64=get_input("p12-base64", ""),
        p12_password=get_input("p12-password", ""),
        entitlements_path=get_input("entitlements-path", ""),
        notarize=get_bool_input("notarize", False),
        asc_key_id=get_input("app-store-connect-key-id", ""),
        asc_issuer_id=get_input("app-store-connect-issuer-id", ""),
        asc_private_key=get_input("app-store-connect-private-key", ""),
    )
    try:
        package_macos(
            app_name=get_input("app-name", ""),
            bundle_id=get_input("bundle-id", ""),
            version=get_input("version", "1.0.0"),
            short_version=get_input("short-version", ""),
            min_macos_version=get_input("min-macos-version", "13.0"),
            arm64_binary=get_input("arm64-binary", ""),
            x64_binary=get_input("x64-binary", ""),
            universal=get_bool_input("universal", False),
            app_bundle=get_input("app-bundle", ""),
            jvm_jars_dir=get_input("jvm-jars-dir", ""),
            main_class=get_input("main-class", ""),
            main_jar=get_input("main-jar", ""),
            jdk_version=get_input("jdk-version", "21"),
            jdk_modules=get_input("jdk-modules", "java.base,java.desktop,java.logging,jdk.unsupported"),
            jvm_options=get_input("jvm-options", ""),
            jvm_arch=get_input("jvm-arch", "arm64"),
            icon_path=get_input("icon-path", ""),
            info_plist_path=get_input("info-plist-path", ""),
            resources_dir=get_input("resources-dir", ""),
            frameworks_dir=get_input("frameworks-dir", ""),
            strip_symbols=get_bool_input("strip-symbols", True),
            signing_cfg=signing_cfg,
            output_dir=get_input("output-dir", "dist-macos"),
            dmg_out=get_input("dmg-out", ""),
            build_dmg=get_bool_input("build-dmg", True),
            cache_dir=get_input("cache-dir", "") or os.environ.get("MACOS_CROSS_LOCAL_CACHE_DIR", "").strip() or None,
        )
    except Exception as exc:
        log_error(str(exc))
        raise SystemExit(1) from exc
