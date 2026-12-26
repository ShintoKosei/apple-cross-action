"""Pure-Linux Apple `.xcframework` SDK bundler, Info.plist generator, and SwiftPM checksum builder."""

from __future__ import annotations

import hashlib
import json
import os
import plistlib
import re
import shutil
import stat
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from src.common import log_info

VALID_PLATFORMS = frozenset({"macos", "ios", "tvos", "watchos", "xros"})
VALID_VARIANTS = frozenset({"simulator", "maccatalyst"})

_SLICE_ID_RE = re.compile(
    r"^(?P<platform>macos|ios|tvos|watchos|xros)-(?P<archs>[A-Za-z0-9_]+)(?:-(?P<variant>simulator|maccatalyst))?$"
)

# Tokenize concatenated arch strings like "arm64_x86_64" without splitting "x86_64".
_KNOWN_ARCHS = (
    "arm64e",
    "arm64",
    "x86_64h",
    "x86_64",
    "armv7s",
    "armv7k",
    "armv7",
    "i386",
)


@dataclass(frozen=True)
class XCFrameworkSlice:
    """Normalized `.xcframework` library slice specification."""

    library_identifier: str
    source_path: Path
    supported_platform: str
    supported_architectures: tuple[str, ...]
    supported_platform_variant: str | None = None


def _parse_arch_tokens(raw_archs: str) -> tuple[str, ...]:
    remaining = raw_archs.strip()
    found: list[str] = []
    while remaining:
        matched = False
        for arch in _KNOWN_ARCHS:
            if remaining == arch:
                found.append(arch)
                remaining = ""
                matched = True
                break
            if remaining.startswith(arch + "_"):
                found.append(arch)
                remaining = remaining[len(arch) + 1 :]
                matched = True
                break
        if not matched:
            raise ValueError(
                f"Unrecognized architecture token in XCFramework slice: {raw_archs!r}"
            )
    if not found:
        raise ValueError(f"No architectures parsed from {raw_archs!r}")
    return tuple(found)


def parse_slice_identifier(slice_id: str) -> tuple[str, tuple[str, ...], str | None]:
    """Parse an XCFramework slice identifier (e.g. `ios-arm64_x86_64-simulator`)."""
    cleaned = slice_id.strip()
    m = _SLICE_ID_RE.match(cleaned)
    if not m:
        raise ValueError(
            f"Invalid XCFramework slice identifier {slice_id!r}. "
            "Expected '<platform>-<arch[_arch]>[-(simulator|maccatalyst)]', "
            "e.g. 'macos-arm64', 'macos-arm64_x86_64', 'ios-arm64', or 'ios-arm64_x86_64-simulator'."
        )
    platform = m.group("platform")
    archs = _parse_arch_tokens(m.group("archs"))
    variant = m.group("variant")
    return platform, archs, variant


def parse_xcframework_slices(
    slices: str | Mapping[str, str | Path] | Sequence[str | tuple[str, str | Path]],
) -> list[XCFrameworkSlice]:
    """Parse JSON, comma/newline `slice_id=path` strings, mappings, or tuples into slices."""
    pairs: list[tuple[str, str]] = []

    if isinstance(slices, Mapping):
        for k, v in slices.items():
            pairs.append((str(k).strip(), str(v).strip()))
    elif isinstance(slices, str):
        raw = slices.strip()
        if not raw:
            raise ValueError("xcframework slices input is empty")
        if raw.startswith("{") or raw.startswith("["):
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                for k, v in parsed.items():
                    pairs.append((str(k).strip(), str(v).strip()))
            elif isinstance(parsed, list):
                for item in parsed:
                    if isinstance(item, dict):
                        sid = str(item.get("id") or item.get("slice_id") or "").strip()
                        spath = str(item.get("path") or item.get("binary") or "").strip()
                        pairs.append((sid, spath))
                    elif isinstance(item, str) and "=" in item:
                        sid, spath = item.split("=", 1)
                        pairs.append((sid.strip(), spath.strip()))
                    else:
                        raise ValueError(f"Unsupported slice entry in JSON list: {item!r}")
            else:
                raise ValueError("JSON slices input must be an object or array")
        else:
            for token in re.split(r"[\r\n,]+", raw):
                entry = token.strip()
                if not entry:
                    continue
                if "=" not in entry:
                    raise ValueError(
                        f"Invalid slice entry {entry!r}; expected 'slice_id=binary_path'"
                    )
                sid, spath = entry.split("=", 1)
                pairs.append((sid.strip(), spath.strip()))
    else:
        for item in slices:
            if isinstance(item, tuple) and len(item) == 2:
                pairs.append((str(item[0]).strip(), str(item[1]).strip()))
            elif isinstance(item, str):
                entry = item.strip()
                if not entry:
                    continue
                if "=" not in entry:
                    raise ValueError(
                        f"Invalid slice entry {entry!r}; expected 'slice_id=binary_path'"
                    )
                sid, spath = entry.split("=", 1)
                pairs.append((sid.strip(), spath.strip()))
            else:
                raise ValueError(f"Unsupported slice item: {item!r}")

    if not pairs:
        raise ValueError("At least one XCFramework slice is required")

    result: list[XCFrameworkSlice] = []
    seen_ids: set[str] = set()
    for slice_id, raw_path in pairs:
        if not slice_id or not raw_path:
            raise ValueError(f"Empty slice identifier or binary path in ({slice_id!r}, {raw_path!r})")
        if slice_id in seen_ids:
            raise ValueError(f"Duplicate XCFramework slice identifier: {slice_id!r}")
        seen_ids.add(slice_id)
        platform, archs, variant = parse_slice_identifier(slice_id)
        src_path = Path(raw_path)
        if not src_path.exists():
            raise FileNotFoundError(
                f"XCFramework slice binary/framework not found for {slice_id}: {src_path}"
            )
        result.append(
            XCFrameworkSlice(
                library_identifier=slice_id,
                source_path=src_path,
                supported_platform=platform,
                supported_architectures=archs,
                supported_platform_variant=variant,
            )
        )
    return result


def _copy_tree_preserve_symlinks(src: Path, dst: Path) -> None:
    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(src, dst, symlinks=True)


def _zip_directory_preserve_symlinks(source_dir: Path, zip_path: Path) -> None:
    """Create a deterministic zip archive preserving POSIX modes and symlinks."""
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    base_name = source_dir.name

    items: list[tuple[Path, str]] = [(source_dir, base_name)]
    for current, dirnames, filenames in os.walk(source_dir, followlinks=False):
        cur_path = Path(current)
        dirnames.sort()
        filenames.sort()

        kept_dirs: list[str] = []
        for dirname in dirnames:
            child = cur_path / dirname
            rel = child.relative_to(source_dir).as_posix()
            items.append((child, f"{base_name}/{rel}"))
            if not child.is_symlink():
                kept_dirs.append(dirname)
        dirnames[:] = kept_dirs

        for filename in filenames:
            child = cur_path / filename
            rel = child.relative_to(source_dir).as_posix()
            items.append((child, f"{base_name}/{rel}"))

    with zipfile.ZipFile(zip_path, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for fs_path, arcname in items:
            st = os.lstat(fs_path)
            if stat.S_ISLNK(st.st_mode):
                target = os.readlink(fs_path)
                zi = zipfile.ZipInfo(arcname)
                zi.create_system = 3  # Unix
                zi.external_attr = (stat.S_IFLNK | 0o755) << 16
                zf.writestr(zi, target.encode("utf-8"))
            elif stat.S_ISDIR(st.st_mode):
                zi = zipfile.ZipInfo(arcname.rstrip("/") + "/")
                zi.create_system = 3
                zi.external_attr = (stat.S_IFDIR | 0o755) << 16
                zf.writestr(zi, b"")
            elif stat.S_ISREG(st.st_mode):
                mode = stat.S_IMODE(st.st_mode)
                if os.name == "nt":
                    mode = 0o755 if fs_path.suffix.lower() in (".dylib", "") else 0o644
                zi = zipfile.ZipInfo(arcname)
                zi.create_system = 3
                zi.external_attr = (stat.S_IFREG | mode) << 16
                zi.compress_type = zipfile.ZIP_DEFLATED
                zf.writestr(zi, fs_path.read_bytes())


def _sha256_file(path: Path) -> str:
    hasher = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest().lower()


def _detect_framework_binary_relpath(framework_dir: Path) -> str:
    """Resolve `BinaryPath` relative to the slice directory for a `.framework` bundle."""
    fw_name = framework_dir.stem
    info_candidates = (
        framework_dir / "Resources" / "Info.plist",
        framework_dir / "Versions" / "Current" / "Resources" / "Info.plist",
        framework_dir / "Info.plist",
    )
    exec_name = fw_name
    for info_plist in info_candidates:
        if info_plist.is_file():
            try:
                data = plistlib.loads(info_plist.read_bytes())
                if isinstance(data, dict) and data.get("CFBundleExecutable"):
                    exec_name = str(data["CFBundleExecutable"]).strip()
                    break
            except Exception:
                pass
    return f"{framework_dir.name}/{exec_name}"


def build_xcframework(
    name: str,
    slices: str | Mapping[str, str | Path] | Sequence[str | tuple[str, str | Path]],
    output_dir: str | Path,
    *,
    headers_dir: str | Path | None = None,
    modulemap_path: str | Path | None = None,
    sign_fn: Callable[[Path], Any] | None = None,
) -> dict[str, str]:
    """Assemble a multi-slice `.xcframework`, optionally sign it, zip it, and compute SwiftPM SHA-256.

    Returns:
        {"xcframework_dir": ..., "xcframework_zip": ..., "checksum": ...}
    """
    clean_name = name.strip()
    if clean_name.lower().endswith(".xcframework"):
        clean_name = clean_name[: -len(".xcframework")]
    if not clean_name:
        raise ValueError("XCFramework name must not be empty")

    parsed_slices = parse_xcframework_slices(slices)

    hdr_src: Path | None = None
    if headers_dir is not None and str(headers_dir).strip():
        hdr_src = Path(headers_dir)
        if not hdr_src.is_dir():
            raise FileNotFoundError(f"XCFramework headers_dir not found: {hdr_src}")

    mod_src: Path | None = None
    if modulemap_path is not None and str(modulemap_path).strip():
        mod_src = Path(modulemap_path)
        if not mod_src.is_file():
            raise FileNotFoundError(f"XCFramework modulemap_path not found: {mod_src}")

    out_root = Path(output_dir)
    out_root.mkdir(parents=True, exist_ok=True)
    xcf_dir = out_root / f"{clean_name}.xcframework"
    if xcf_dir.exists():
        shutil.rmtree(xcf_dir)
    xcf_dir.mkdir(parents=True, exist_ok=True)

    available_libraries: list[dict[str, Any]] = []

    for sl in parsed_slices:
        slice_dir = xcf_dir / sl.library_identifier
        slice_dir.mkdir(parents=True, exist_ok=True)

        headers_path_entry: str | None = None

        if sl.source_path.is_dir() and sl.source_path.suffix.lower() == ".framework":
            dst_fw = slice_dir / sl.source_path.name
            _copy_tree_preserve_symlinks(sl.source_path, dst_fw)
            library_path = sl.source_path.name
            binary_path = _detect_framework_binary_relpath(dst_fw)

            if hdr_src is not None and not (dst_fw / "Headers").exists():
                _copy_tree_preserve_symlinks(hdr_src, dst_fw / "Headers")
            if mod_src is not None:
                mod_dir = dst_fw / "Modules"
                mod_dir.mkdir(parents=True, exist_ok=True)
                shutil.copy2(mod_src, mod_dir / "module.modulemap")
        elif sl.source_path.is_file():
            dst_bin = slice_dir / sl.source_path.name
            shutil.copy2(sl.source_path, dst_bin)
            library_path = sl.source_path.name
            binary_path = sl.source_path.name

            if hdr_src is not None:
                dst_hdr = slice_dir / "Headers"
                _copy_tree_preserve_symlinks(hdr_src, dst_hdr)
                headers_path_entry = "Headers"
            if mod_src is not None:
                # Place module.modulemap in Modules/ and also inside Headers/ if Headers/ exists
                # so both Clang header-search (`HeadersPath`) and Modules/ tooling find it.
                mod_dir = slice_dir / "Modules"
                mod_dir.mkdir(parents=True, exist_ok=True)
                shutil.copy2(mod_src, mod_dir / "module.modulemap")
                if headers_path_entry is not None:
                    shutil.copy2(mod_src, slice_dir / "Headers" / "module.modulemap")
                else:
                    # Ensure Headers/ also exists if modulemap was given without headers_dir
                    dst_hdr = slice_dir / "Headers"
                    dst_hdr.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(mod_src, dst_hdr / "module.modulemap")
                    headers_path_entry = "Headers"
        else:
            raise ValueError(
                f"Unsupported XCFramework slice source (expected .a, .dylib, or .framework dir): "
                f"{sl.source_path}"
            )

        lib_entry: dict[str, Any] = {
            "BinaryPath": binary_path,
            "LibraryIdentifier": sl.library_identifier,
            "LibraryPath": library_path,
            "SupportedArchitectures": list(sl.supported_architectures),
            "SupportedPlatform": sl.supported_platform,
        }
        if headers_path_entry is not None:
            lib_entry["HeadersPath"] = headers_path_entry
        if sl.supported_platform_variant is not None:
            lib_entry["SupportedPlatformVariant"] = sl.supported_platform_variant
        available_libraries.append(lib_entry)

    info_plist = {
        "AvailableLibraries": available_libraries,
        "CFBundlePackageType": "XFWK",
        "XCFrameworkFormatVersion": "1.0",
    }
    (xcf_dir / "Info.plist").write_bytes(
        plistlib.dumps(info_plist, fmt=plistlib.FMT_XML, sort_keys=True)
    )

    if sign_fn is not None:
        log_info(f"Signing XCFramework: {xcf_dir.name}")
        sign_fn(xcf_dir)

    xcf_zip = out_root / f"{clean_name}.xcframework.zip"
    _zip_directory_preserve_symlinks(xcf_dir, xcf_zip)
    checksum = _sha256_file(xcf_zip)

    log_info(
        f"Built {xcf_zip.name} ({len(available_libraries)} slice(s), "
        f"SwiftPM checksum={checksum})"
    )
    return {
        "xcframework_dir": str(xcf_dir),
        "xcframework_zip": str(xcf_zip),
        "checksum": checksum,
    }
