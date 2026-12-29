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
    modulemap_path: Path | None = None
    headers_dir: Path | None = None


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


def _split_slice_path_and_attrs(raw_spec: str) -> tuple[str, dict[str, str]]:
    """Split `/path/libfoo.a;modulemap=/path/m.modulemap;headers=/path/hdr` into (path, attrs)."""
    parts = [seg.strip() for seg in raw_spec.split(";") if seg.strip()]
    if not parts:
        return ("", {})
    base_path = parts[0]
    attrs: dict[str, str] = {}
    for seg in parts[1:]:
        if "=" not in seg:
            raise ValueError(
                f"Invalid XCFramework slice suffix {seg!r} in {raw_spec!r}; expected 'modulemap=<path>' or 'headers=<path>'"
            )
        k, v = seg.split("=", 1)
        attrs[k.strip().lower()] = v.strip()
    return (base_path, attrs)


def parse_xcframework_slices(
    slices: str | Mapping[str, str | Path] | Sequence[str | tuple[str, str | Path]],
) -> list[XCFrameworkSlice]:
    """Parse JSON, comma/newline `slice_id=path[;modulemap=...][;headers=...]`, mappings, or tuples into slices."""
    entries: list[tuple[str, str, dict[str, str]]] = []

    if isinstance(slices, Mapping):
        for k, v in slices.items():
            spath, attrs = _split_slice_path_and_attrs(str(v).strip())
            entries.append((str(k).strip(), spath, attrs))
    elif isinstance(slices, str):
        raw = slices.strip()
        if not raw:
            raise ValueError("xcframework slices input is empty")
        if raw.startswith("{") or raw.startswith("["):
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                for k, v in parsed.items():
                    if isinstance(v, dict):
                        spath = str(v.get("path") or v.get("binary") or "").strip()
                        attrs = {}
                        if v.get("modulemap"):
                            attrs["modulemap"] = str(v["modulemap"]).strip()
                        if v.get("headers"):
                            attrs["headers"] = str(v["headers"]).strip()
                        entries.append((str(k).strip(), spath, attrs))
                    else:
                        spath, attrs = _split_slice_path_and_attrs(str(v).strip())
                        entries.append((str(k).strip(), spath, attrs))
            elif isinstance(parsed, list):
                for item in parsed:
                    if isinstance(item, dict):
                        sid = str(item.get("id") or item.get("slice_id") or "").strip()
                        spath = str(item.get("path") or item.get("binary") or "").strip()
                        attrs = {}
                        if item.get("modulemap"):
                            attrs["modulemap"] = str(item["modulemap"]).strip()
                        if item.get("headers"):
                            attrs["headers"] = str(item["headers"]).strip()
                        entries.append((sid, spath, attrs))
                    elif isinstance(item, str) and "=" in item:
                        sid, raw_val = item.split("=", 1)
                        spath, attrs = _split_slice_path_and_attrs(raw_val.strip())
                        entries.append((sid.strip(), spath, attrs))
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
                sid, raw_val = entry.split("=", 1)
                spath, attrs = _split_slice_path_and_attrs(raw_val.strip())
                entries.append((sid.strip(), spath, attrs))
    else:
        for item in slices:
            if isinstance(item, tuple) and len(item) == 2:
                spath, attrs = _split_slice_path_and_attrs(str(item[1]).strip())
                entries.append((str(item[0]).strip(), spath, attrs))
            elif isinstance(item, str):
                entry = item.strip()
                if not entry:
                    continue
                if "=" not in entry:
                    raise ValueError(
                        f"Invalid slice entry {entry!r}; expected 'slice_id=binary_path'"
                    )
                sid, raw_val = entry.split("=", 1)
                spath, attrs = _split_slice_path_and_attrs(raw_val.strip())
                entries.append((sid.strip(), spath, attrs))
            else:
                raise ValueError(f"Unsupported slice item: {item!r}")

    if not entries:
        raise ValueError("At least one XCFramework slice is required")

    result: list[XCFrameworkSlice] = []
    seen_ids: set[str] = set()
    for slice_id, raw_path, attrs in entries:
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
        sl_mod: Path | None = None
        if attrs.get("modulemap"):
            sl_mod = Path(attrs["modulemap"])
            if not sl_mod.is_file():
                raise FileNotFoundError(
                    f"XCFramework per-slice modulemap not found for {slice_id}: {sl_mod}"
                )
        sl_hdr: Path | None = None
        if attrs.get("headers"):
            sl_hdr = Path(attrs["headers"])
            if not sl_hdr.is_dir():
                raise FileNotFoundError(
                    f"XCFramework per-slice headers dir not found for {slice_id}: {sl_hdr}"
                )
        result.append(
            XCFrameworkSlice(
                library_identifier=slice_id,
                source_path=src_path,
                supported_platform=platform,
                supported_architectures=archs,
                supported_platform_variant=variant,
                modulemap_path=sl_mod,
                headers_dir=sl_hdr,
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
        eff_hdr = sl.headers_dir if sl.headers_dir is not None else hdr_src
        eff_mod = sl.modulemap_path if sl.modulemap_path is not None else mod_src

        if sl.source_path.is_dir() and sl.source_path.suffix.lower() == ".framework":
            dst_fw = slice_dir / sl.source_path.name
            _copy_tree_preserve_symlinks(sl.source_path, dst_fw)
            library_path = sl.source_path.name
            binary_path = _detect_framework_binary_relpath(dst_fw)

            if eff_hdr is not None and not (dst_fw / "Headers").exists():
                _copy_tree_preserve_symlinks(eff_hdr, dst_fw / "Headers")
            if eff_mod is not None:
                mod_dir = dst_fw / "Modules"
                mod_dir.mkdir(parents=True, exist_ok=True)
                shutil.copy2(eff_mod, mod_dir / "module.modulemap")
        elif sl.source_path.is_file():
            dst_bin = slice_dir / sl.source_path.name
            shutil.copy2(sl.source_path, dst_bin)
            library_path = sl.source_path.name
            binary_path = sl.source_path.name

            if eff_hdr is not None:
                dst_hdr = slice_dir / "Headers"
                _copy_tree_preserve_symlinks(eff_hdr, dst_hdr)
                headers_path_entry = "Headers"
            if eff_mod is not None:
                # Place module.modulemap in Modules/ and also inside Headers/ if Headers/ exists
                # so both Clang header-search (`HeadersPath`) and Modules/ tooling find it.
                mod_dir = slice_dir / "Modules"
                mod_dir.mkdir(parents=True, exist_ok=True)
                shutil.copy2(eff_mod, mod_dir / "module.modulemap")
                if headers_path_entry is not None:
                    shutil.copy2(eff_mod, slice_dir / "Headers" / "module.modulemap")
                else:
                    # Ensure Headers/ also exists if modulemap was given without headers_dir
                    dst_hdr = slice_dir / "Headers"
                    dst_hdr.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(eff_mod, dst_hdr / "module.modulemap")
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
