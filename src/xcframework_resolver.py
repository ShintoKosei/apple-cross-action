# SPDX-License-Identifier: Apache-2.0
"""Pure-Python Apple binary classifier, fat archive thinner, and .xcframework slice resolver.

Zero external subprocesses (`lipo` not required). Designed to be imported both
as `src.xcframework_resolver` and standalone by `src/ld64_wrapper.py`.
"""

from __future__ import annotations

import argparse
import plistlib
import struct
import sys
from dataclasses import dataclass
from pathlib import Path

_AR_MAGIC = b"!<arch>\n"
_MH_MAGIC_64_LE = b"\xcf\xfa\xed\xfe"
_MH_MAGIC_64_BE = b"\xfe\xed\xfa\xcf"
_MH_MAGIC_32_LE = b"\xce\xfa\xed\xfe"
_MH_MAGIC_32_BE = b"\xfe\xed\xfa\xce"
_FAT_MAGIC_32_BE = 0xCAFEBABE
_FAT_CIGAM_32_LE = 0xBEBAFECA
_FAT_MAGIC_64_BE = 0xCAFEBABF
_FAT_CIGAM_64_LE = 0xBFBAFECA

_ARCH_TO_CPUTYPE: dict[str, int] = {
    "arm64": 0x0100000C,
    "arm64e": 0x0100000C,
    "aarch64": 0x0100000C,
    "x86_64": 0x01000007,
    "x64": 0x01000007,
    "amd64": 0x01000007,
}

_FILETYPE_MAP: dict[int, str] = {
    1: "static",      # MH_OBJECT
    2: "executable",  # MH_EXECUTE
    6: "dylib",       # MH_DYLIB
    8: "bundle",      # MH_BUNDLE
}


@dataclass(frozen=True)
class ResolvedXCFrameworkSlice:
    library_id: str
    slice_dir: Path
    library_path: Path
    binary_path: Path
    headers_dir: Path | None
    binary_kind: str  # "dylib" | "static" | "bundle" | "executable" | "unknown"
    supported_platform: str
    supported_variant: str
    supported_arches: tuple[str, ...]


def _parse_fat_slices(fp) -> list[tuple[int, int, int, int]]:
    """Return list of (cputype, cpusubtype, offset, size) from an open fat binary."""
    fp.seek(0)
    header = fp.read(8)
    if len(header) < 8:
        return []
    magic_be = struct.unpack(">I", header[:4])[0]
    if magic_be not in (_FAT_MAGIC_32_BE, _FAT_MAGIC_64_BE):
        return []
    is_64 = magic_be == _FAT_MAGIC_64_BE
    nfat = struct.unpack(">I", header[4:8])[0]
    if nfat == 0 or nfat > 64:
        return []
    slices: list[tuple[int, int, int, int]] = []
    entry_size = 32 if is_64 else 20
    raw_entries = fp.read(entry_size * nfat)
    if len(raw_entries) < entry_size * nfat:
        return []
    for idx in range(nfat):
        base = idx * entry_size
        if is_64:
            cputype, cpusubtype, offset, size, _align, _res = struct.unpack_from(
                ">IIQQII", raw_entries, base
            )
        else:
            cputype, cpusubtype, offset, size, _align = struct.unpack_from(
                ">IIIII", raw_entries, base
            )
        slices.append((int(cputype), int(cpusubtype), int(offset), int(size)))
    return slices


def _classify_header_bytes(header: bytes) -> str:
    if header.startswith(_AR_MAGIC):
        return "static"
    if len(header) >= 16:
        magic = header[:4]
        if magic in (_MH_MAGIC_64_LE, _MH_MAGIC_32_LE):
            filetype = struct.unpack_from("<I", header, 12)[0]
            return _FILETYPE_MAP.get(filetype, "unknown")
        if magic in (_MH_MAGIC_64_BE, _MH_MAGIC_32_BE):
            filetype = struct.unpack_from(">I", header, 12)[0]
            return _FILETYPE_MAP.get(filetype, "unknown")
    return "unknown"


def is_fat_apple_binary(path: str | Path) -> bool:
    """Return True if path is a Mach-O fat/universal archive or binary."""
    p = Path(path)
    if not p.is_file():
        return False
    try:
        with open(p, "rb") as fh:
            slices = _parse_fat_slices(fh)
        return len(slices) > 0
    except OSError:
        return False


def classify_apple_binary(path: str | Path) -> str:
    """Classify an Apple library/binary as 'static', 'dylib', 'executable', 'bundle', or 'unknown'."""
    p = Path(path)
    if not p.is_file():
        return "unknown"
    try:
        with open(p, "rb") as fh:
            head = fh.read(32)
            direct = _classify_header_bytes(head)
            if direct != "unknown":
                return direct
            slices = _parse_fat_slices(fh)
            for _cputype, _cpusubtype, offset, _size in slices:
                fh.seek(offset)
                inner_head = fh.read(32)
                kind = _classify_header_bytes(inner_head)
                if kind != "unknown":
                    return kind
    except OSError:
        return "unknown"
    return "unknown"


def extract_thin_archive_slice(
    fat_path: str | Path,
    target_arch: str,
    dest_path: str | Path,
) -> Path:
    """Extract the exact thin slice bytes matching target_arch from a fat Mach-O/ar file."""
    src = Path(fat_path)
    dst = Path(dest_path)
    arch_key = target_arch.strip().lower()
    if arch_key not in _ARCH_TO_CPUTYPE:
        raise ValueError(f"Unsupported target architecture for fat slice extraction: {target_arch!r}")
    want_cpu = _ARCH_TO_CPUTYPE[arch_key]

    with open(src, "rb") as fh:
        slices = _parse_fat_slices(fh)
        if not slices:
            raise ValueError(f"Not a fat universal Apple binary/archive: {src}")
        chosen = None
        for cputype, cpusubtype, offset, size in slices:
            if cputype == want_cpu:
                # Prefer plain arm64 (subtype 0) over arm64e when target_arch == "arm64"
                if arch_key == "arm64" and (cpusubtype & 0xFF) != 0 and chosen is not None:
                    continue
                chosen = (offset, size)
                if arch_key != "arm64" or (cpusubtype & 0xFF) == 0:
                    break
        if chosen is None:
            raise ValueError(f"Fat binary {src} does not contain slice for arch {target_arch!r}")
        offset, size = chosen
        fh.seek(offset)
        dst.parent.mkdir(parents=True, exist_ok=True)
        with open(dst, "wb") as out:
            remaining = size
            while remaining > 0:
                chunk = fh.read(min(remaining, 1024 * 1024))
                if not chunk:
                    raise ValueError(f"Truncated fat slice in {src} at offset {offset}")
                out.write(chunk)
                remaining -= len(chunk)
    return dst


def resolve_xcframework_slice(
    xcfw_path: str | Path,
    *,
    platform: str = "ios",
    arch: str = "arm64",
    simulator: bool = False,
) -> ResolvedXCFrameworkSlice:
    """Resolve the matching slice inside an `.xcframework` bundle from its Info.plist."""
    xcfw = Path(xcfw_path)
    info_plist = xcfw / "Info.plist"
    if not info_plist.is_file():
        raise FileNotFoundError(f"Invalid .xcframework (missing Info.plist): {xcfw}")
    data = plistlib.loads(info_plist.read_bytes())
    libs = data.get("AvailableLibraries")
    if not isinstance(libs, list) or not libs:
        raise ValueError(f"Invalid .xcframework (empty AvailableLibraries): {xcfw}")

    want_plat = platform.strip().lower()
    want_catalyst = False
    if want_plat in ("maccatalyst", "ios-maccatalyst", "catalyst"):
        want_plat = "ios"
        want_catalyst = True
    elif want_plat in ("iphoneos", "iphonesimulator", "ios-simulator"):
        if "sim" in want_plat:
            simulator = True
        want_plat = "ios"
    elif want_plat in ("appletvos", "appletvsimulator", "tvos-simulator"):
        if "sim" in want_plat:
            simulator = True
        want_plat = "tvos"
    elif want_plat in ("watchsimulator", "watchos-simulator"):
        simulator = True
        want_plat = "watchos"
    elif want_plat in ("visionos", "xros", "xrsimulator", "visionos-simulator"):
        if "sim" in want_plat:
            simulator = True
        want_plat = "xros"
    want_arch = arch.strip().lower()
    if want_arch == "aarch64":
        want_arch = "arm64"
    elif want_arch in ("x64", "amd64"):
        want_arch = "x86_64"

    for entry in libs:
        if not isinstance(entry, dict):
            continue
        sup_plat = str(entry.get("SupportedPlatform") or "").strip().lower()
        sup_var = str(entry.get("SupportedPlatformVariant") or "").strip().lower()
        sup_arches = [str(a).strip().lower() for a in (entry.get("SupportedArchitectures") or [])]
        if sup_plat != want_plat:
            continue
        want_var = "maccatalyst" if want_catalyst else ("simulator" if simulator else "")
        if sup_var != want_var:
            continue
        if want_arch not in sup_arches:
            continue

        lib_id = str(entry.get("LibraryIdentifier") or "").strip()
        lib_path_str = str(entry.get("LibraryPath") or "").strip()
        if not lib_id or not lib_path_str:
            continue
        slice_dir = xcfw / lib_id
        lib_path = slice_dir / lib_path_str
        bin_rel = str(entry.get("BinaryPath") or "").strip()
        if bin_rel:
            bin_path = slice_dir / bin_rel
        elif lib_path.suffix.lower() == ".framework":
            bin_path = lib_path / lib_path.stem
        else:
            bin_path = lib_path
        hdr_rel = str(entry.get("HeadersPath") or "").strip()
        headers_dir: Path | None = (slice_dir / hdr_rel) if hdr_rel else None
        if headers_dir is None and lib_path.suffix.lower() == ".framework":
            cand_hdr = lib_path / "Headers"
            if cand_hdr.is_dir():
                headers_dir = cand_hdr
        kind = classify_apple_binary(bin_path)
        return ResolvedXCFrameworkSlice(
            library_id=lib_id,
            slice_dir=slice_dir,
            library_path=lib_path,
            binary_path=bin_path,
            headers_dir=headers_dir,
            binary_kind=kind,
            supported_platform=sup_plat,
            supported_variant=sup_var,
            supported_arches=tuple(sup_arches),
        )

    raise ValueError(
        f"No matching slice in {xcfw} for platform={want_plat!r}, "
        f"simulator={simulator}, arch={want_arch!r}"
    )


def _cli_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Resolve .xcframework slice flags for clang/ld64")
    parser.add_argument("xcframework", help="Path to .xcframework directory")
    parser.add_argument("--platform", default="ios")
    parser.add_argument("--arch", default="arm64")
    parser.add_argument("--simulator", action="store_true")
    parser.add_argument("--clang-flags", action="store_true")
    args = parser.parse_args(argv)
    sl = resolve_xcframework_slice(
        args.xcframework,
        platform=args.platform,
        arch=args.arch,
        simulator=args.simulator,
    )
    if args.clang_flags:
        if sl.library_path.suffix.lower() == ".framework":
            print(f"-F{sl.slice_dir}")
            print("-framework")
            print(sl.library_path.stem)
        else:
            if sl.headers_dir and sl.headers_dir.is_dir():
                print(f"-I{sl.headers_dir}")
            print(str(sl.library_path))
    else:
        print(str(sl.library_path))
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli_main())
