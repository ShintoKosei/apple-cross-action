"""Pure-Python binary verifier for macOS Mach-O binaries, .app bundles, and UDIF koly v4 .dmg images.

Supports both programmatic verification and CLI usage:
    python3 -m src.verify_artifacts --macho <path> --dmg <path>
"""

from __future__ import annotations

import argparse
import os
import struct
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Sequence

# Mach-O magic numbers
MH_MAGIC_64 = 0xFEEDFACF
MH_CIGAM_64 = 0xCFFAEDFE
FAT_MAGIC = 0xCAFEBABE
FAT_CIGAM = 0xBEBAFECA
FAT_MAGIC_64 = 0xCAFEBABF
FAT_CIGAM_64 = 0xBFBAFECA

# Mach-O CPU types
CPU_TYPE_X86_64 = 0x01000007
CPU_TYPE_ARM64 = 0x0100000C

CPU_TYPE_NAMES: dict[int, str] = {
    CPU_TYPE_ARM64: "arm64",
    CPU_TYPE_X86_64: "x86_64",
}

ARCH_TO_CPU_TYPE: dict[str, int] = {
    "arm64": CPU_TYPE_ARM64,
    "aarch64": CPU_TYPE_ARM64,
    "x86_64": CPU_TYPE_X86_64,
    "x64": CPU_TYPE_X86_64,
    "amd64": CPU_TYPE_X86_64,
}

# Mach-O load commands
LC_CODE_SIGNATURE = 0x1D
LC_BUILD_VERSION = 0x32

# Mach-O file types (mach_header_64.filetype)
MH_EXECUTE = 0x2
MH_DYLIB = 0x6
MH_BUNDLE = 0x8

FILETYPE_NAMES: dict[int, str] = {
    MH_EXECUTE: "execute",
    MH_DYLIB: "dylib",
    MH_BUNDLE: "bundle",
}

NAME_TO_FILETYPE: dict[str, int] = {
    "execute": MH_EXECUTE,
    "mh_execute": MH_EXECUTE,
    "dylib": MH_DYLIB,
    "mh_dylib": MH_DYLIB,
    "bundle": MH_BUNDLE,
    "mh_bundle": MH_BUNDLE,
}

# Mach-O platform identifiers (LC_BUILD_VERSION.platform)
PLATFORM_MACOS = 1
PLATFORM_IOS = 2
PLATFORM_TVOS = 3
PLATFORM_WATCHOS = 4
PLATFORM_MACCATALYST = 6
PLATFORM_IOSSIMULATOR = 7

PLATFORM_NAMES: dict[int, str] = {
    PLATFORM_MACOS: "macOS",
    PLATFORM_IOS: "iOS",
    PLATFORM_TVOS: "tvOS",
    PLATFORM_WATCHOS: "watchOS",
    PLATFORM_MACCATALYST: "MacCatalyst",
    PLATFORM_IOSSIMULATOR: "iOSSimulator",
}

# Apple UDIF trailer constants
KOLY_SIGNATURE = b"koly"
KOLY_VERSION = 4
KOLY_HEADER_SIZE = 512

# Raw 4-byte prefixes recognized as 64-bit or Universal Mach-O files.
MACHO_MAGIC_BYTES: frozenset[bytes] = frozenset(
    {
        struct.pack("<I", MH_MAGIC_64),
        struct.pack(">I", MH_MAGIC_64),
        struct.pack(">I", FAT_MAGIC),
        struct.pack("<I", FAT_MAGIC),
        struct.pack(">I", FAT_MAGIC_64),
        struct.pack("<I", FAT_MAGIC_64),
    }
)


class VerificationError(ValueError):
    """Raised when a Mach-O binary, .app bundle, or .dmg image fails verification."""


@dataclass(frozen=True)
class MachOSliceInfo:
    """Parsed metadata for one thin Mach-O 64-bit slice."""

    cputype: int
    arch: str
    cpusubtype: int
    filetype: int
    ncmds: int
    build_platform: int | None
    minos: tuple[int, int, int] | None
    sdk: tuple[int, int, int] | None
    has_code_signature: bool
    code_signature_offset: int | None
    code_signature_size: int | None


@dataclass(frozen=True)
class MachOVerificationResult:
    """Aggregated verification result for a thin or fat/universal Mach-O file."""

    path: Path
    is_universal: bool
    slices: tuple[MachOSliceInfo, ...]

    @property
    def archs(self) -> tuple[str, ...]:
        return tuple(s.arch for s in self.slices)


@dataclass(frozen=True)
class DmgVerificationResult:
    """Parsed UDIF koly v4 trailer metadata for a .dmg file."""

    path: Path
    file_size: int
    version: int
    header_size: int
    data_fork_offset: int
    data_fork_length: int
    xml_offset: int
    xml_length: int
    sector_count: int


def _decode_packed_version(raw: int) -> tuple[int, int, int]:
    """Decode Mach-O XXXX.YY.ZZ packed version uint32 into (major, minor, patch)."""
    return ((raw >> 16) & 0xFFFF, (raw >> 8) & 0xFF, raw & 0xFF)


def is_macho_file(path: str | Path) -> bool:
    """Return True if path is a regular non-symlink file starting with Mach-O 64/fat magic."""
    p = Path(path)
    if p.is_symlink() or not p.is_file():
        return False
    try:
        with open(p, "rb") as fh:
            head = fh.read(4)
        return head in MACHO_MAGIC_BYTES
    except OSError:
        return False


def _parse_thin_macho64(
    data: bytes, slice_offset: int, slice_size: int, label: str
) -> MachOSliceInfo:
    """Parse a 64-bit Mach-O header and walk its load commands."""
    if slice_size < 32 or slice_offset + slice_size > len(data):
        raise VerificationError(
            f"{label}: truncated Mach-O 64-bit slice (offset={slice_offset}, size={slice_size})"
        )

    raw_le = struct.unpack_from("<I", data, slice_offset)[0]
    raw_be = struct.unpack_from(">I", data, slice_offset)[0]
    if raw_le == MH_MAGIC_64:
        endian = "<"
    elif raw_be == MH_MAGIC_64:
        endian = ">"
    else:
        raise VerificationError(
            f"{label}: expected MH_MAGIC_64 (0x{MH_MAGIC_64:08x}), got 0x{raw_le:08x}"
        )

    (
        _magic,
        cputype,
        cpusubtype,
        filetype,
        ncmds,
        sizeofcmds,
        _flags,
        _reserved,
    ) = struct.unpack_from(f"{endian}IIIIIIII", data, slice_offset)

    cmds_start = slice_offset + 32
    cmds_end = cmds_start + sizeofcmds
    slice_end = slice_offset + slice_size
    if cmds_end > slice_end:
        raise VerificationError(
            f"{label}: sizeofcmds ({sizeofcmds}) exceeds slice size ({slice_size})"
        )

    build_platform: int | None = None
    minos: tuple[int, int, int] | None = None
    sdk: tuple[int, int, int] | None = None
    has_code_signature = False
    cs_off: int | None = None
    cs_size: int | None = None

    pos = cmds_start
    for idx in range(ncmds):
        if pos + 8 > cmds_end:
            raise VerificationError(
                f"{label}: load command #{idx} header exceeds sizeofcmds"
            )
        cmd, cmdsize = struct.unpack_from(f"{endian}II", data, pos)
        if cmdsize < 8 or pos + cmdsize > cmds_end:
            raise VerificationError(
                f"{label}: invalid load command #{idx} size {cmdsize} at offset {pos}"
            )

        if cmd == LC_BUILD_VERSION:
            if cmdsize < 24:
                raise VerificationError(
                    f"{label}: LC_BUILD_VERSION too small ({cmdsize} bytes)"
                )
            platform, minos_raw, sdk_raw, _ntools = struct.unpack_from(
                f"{endian}IIII", data, pos + 8
            )
            build_platform = platform
            minos = _decode_packed_version(minos_raw)
            sdk = _decode_packed_version(sdk_raw)
        elif cmd == LC_CODE_SIGNATURE:
            if cmdsize < 16:
                raise VerificationError(
                    f"{label}: LC_CODE_SIGNATURE too small ({cmdsize} bytes)"
                )
            dataoff, datasize = struct.unpack_from(f"{endian}II", data, pos + 8)
            if datasize == 0 or dataoff + datasize > slice_size:
                raise VerificationError(
                    f"{label}: LC_CODE_SIGNATURE range invalid "
                    f"(dataoff={dataoff}, datasize={datasize}, slice_size={slice_size})"
                )
            has_code_signature = True
            cs_off = dataoff
            cs_size = datasize

        pos += cmdsize

    arch = CPU_TYPE_NAMES.get(cputype, f"0x{cputype:08x}")
    return MachOSliceInfo(
        cputype=cputype,
        arch=arch,
        cpusubtype=cpusubtype,
        filetype=filetype,
        ncmds=ncmds,
        build_platform=build_platform,
        minos=minos,
        sdk=sdk,
        has_code_signature=has_code_signature,
        code_signature_offset=cs_off,
        code_signature_size=cs_size,
    )


def verify_macho(
    path: str | Path,
    *,
    expected_archs: Sequence[str] | None = None,
    expected_platform: int | None = PLATFORM_MACOS,
    allowed_filetypes: Sequence[int] | None = None,
    require_code_signature: bool = True,
    require_build_version: bool = True,
) -> MachOVerificationResult:
    """Verify a thin 64-bit or Universal/Fat Mach-O binary."""
    file_path = Path(path)
    if not file_path.is_file():
        raise VerificationError(f"Mach-O file does not exist: {file_path}")

    data = file_path.read_bytes()
    if len(data) < 8:
        raise VerificationError(
            f"{file_path}: file too small to be Mach-O ({len(data)} bytes)"
        )

    be_magic = struct.unpack_from(">I", data, 0)[0]
    le_magic = struct.unpack_from("<I", data, 0)[0]

    slices: list[MachOSliceInfo] = []
    is_universal = False

    if be_magic in (FAT_MAGIC, FAT_MAGIC_64) or le_magic in (FAT_MAGIC, FAT_MAGIC_64):
        is_universal = True
        if be_magic in (FAT_MAGIC, FAT_MAGIC_64):
            fat_endian = ">"
            is_fat64 = be_magic == FAT_MAGIC_64
        else:
            fat_endian = "<"
            is_fat64 = le_magic == FAT_MAGIC_64

        _, nfat_arch = struct.unpack_from(f"{fat_endian}II", data, 0)
        if nfat_arch == 0 or nfat_arch > 64:
            raise VerificationError(
                f"{file_path}: invalid fat binary slice count ({nfat_arch})"
            )

        entry_size = 32 if is_fat64 else 20
        header_end = 8 + nfat_arch * entry_size
        if header_end > len(data):
            raise VerificationError(
                f"{file_path}: truncated fat arch table ({nfat_arch} slices)"
            )

        for idx in range(nfat_arch):
            entry_off = 8 + idx * entry_size
            if is_fat64:
                fat_cpu, _fat_sub, slice_off, slice_sz, _align, _res = struct.unpack_from(
                    f"{fat_endian}IIQQII", data, entry_off
                )
            else:
                fat_cpu, _fat_sub, slice_off, slice_sz, _align = struct.unpack_from(
                    f"{fat_endian}IIIII", data, entry_off
                )
            slice_info = _parse_thin_macho64(
                data,
                slice_off,
                slice_sz,
                f"{file_path}[slice {idx}]",
            )
            if slice_info.cputype != fat_cpu:
                raise VerificationError(
                    f"{file_path}[slice {idx}]: fat header cputype 0x{fat_cpu:08x} "
                    f"does not match Mach-O header cputype 0x{slice_info.cputype:08x}"
                )
            slices.append(slice_info)
    elif le_magic == MH_MAGIC_64 or be_magic == MH_MAGIC_64:
        slices.append(_parse_thin_macho64(data, 0, len(data), str(file_path)))
    else:
        raise VerificationError(
            f"{file_path}: unrecognized Mach-O magic 0x{le_magic:08x} (BE 0x{be_magic:08x})"
        )

    for s in slices:
        if s.cputype not in (CPU_TYPE_ARM64, CPU_TYPE_X86_64):
            raise VerificationError(
                f"{file_path}: unexpected CPU type 0x{s.cputype:08x} "
                f"(expected arm64 0x{CPU_TYPE_ARM64:08x} or x86_64 0x{CPU_TYPE_X86_64:08x})"
            )
        if require_build_version:
            if s.build_platform is None:
                raise VerificationError(
                    f"{file_path} ({s.arch}): missing LC_BUILD_VERSION (0x{LC_BUILD_VERSION:02x}) load command"
                )
            if expected_platform is not None and s.build_platform != expected_platform:
                got_name = PLATFORM_NAMES.get(s.build_platform, str(s.build_platform))
                exp_name = PLATFORM_NAMES.get(expected_platform, str(expected_platform))
                raise VerificationError(
                    f"{file_path} ({s.arch}): LC_BUILD_VERSION platform mismatch: "
                    f"got {s.build_platform} ({got_name}), expected {expected_platform} ({exp_name})"
                )
        if require_code_signature and not s.has_code_signature:
            raise VerificationError(
                f"{file_path} ({s.arch}): missing LC_CODE_SIGNATURE (0x{LC_CODE_SIGNATURE:02x}) load command"
            )
        if allowed_filetypes is not None and s.filetype not in allowed_filetypes:
            got_ft = FILETYPE_NAMES.get(s.filetype, f"0x{s.filetype:x}")
            exp_ft = [FILETYPE_NAMES.get(ft, f"0x{ft:x}") for ft in allowed_filetypes]
            raise VerificationError(
                f"{file_path} ({s.arch}): Mach-O filetype mismatch: got {got_ft}, expected one of {exp_ft}"
            )

    if expected_archs is not None:
        normalized_expected: set[int] = set()
        for name in expected_archs:
            key = name.strip().lower()
            if key == "universal":
                normalized_expected.update({CPU_TYPE_ARM64, CPU_TYPE_X86_64})
            elif key in ARCH_TO_CPU_TYPE:
                normalized_expected.add(ARCH_TO_CPU_TYPE[key])
            else:
                raise VerificationError(f"Unknown expected architecture: {name!r}")
        actual_cpus = {s.cputype for s in slices}
        if actual_cpus != normalized_expected:
            exp_names = sorted(CPU_TYPE_NAMES.get(c, hex(c)) for c in normalized_expected)
            got_names = sorted(CPU_TYPE_NAMES.get(c, hex(c)) for c in actual_cpus)
            raise VerificationError(
                f"{file_path}: CPU slice mismatch: got {got_names}, expected {exp_names}"
            )

    return MachOVerificationResult(
        path=file_path,
        is_universal=is_universal,
        slices=tuple(slices),
    )


def verify_bundle(
    bundle_path: str | Path,
    *,
    expected_platform: int | None = PLATFORM_MACOS,
    allowed_filetypes: Sequence[int] | None = None,
    require_code_signature: bool = True,
) -> list[MachOVerificationResult]:
    """Walk a macOS bundle (.app, .vst3, .clap, .component, .plugin, .driver, .bundle, .framework)
    and verify every Mach-O binary inside it.
    """
    bundle = Path(bundle_path)
    if not bundle.is_dir():
        raise VerificationError(f"Bundle directory does not exist: {bundle}")

    macho_files: list[Path] = []
    for root, _dirs, files in os.walk(bundle, followlinks=False):
        root_path = Path(root)
        for fname in sorted(files):
            candidate = root_path / fname
            if is_macho_file(candidate):
                macho_files.append(candidate)

    if not macho_files:
        raise VerificationError(f"No Mach-O binaries found inside {bundle}")

    results: list[MachOVerificationResult] = []
    for binary in sorted(macho_files):
        results.append(
            verify_macho(
                binary,
                expected_platform=expected_platform,
                allowed_filetypes=allowed_filetypes,
                require_code_signature=require_code_signature,
            )
        )
    return results


def verify_app_bundle(
    app_path: str | Path,
    *,
    expected_platform: int | None = PLATFORM_MACOS,
    require_code_signature: bool = True,
) -> list[MachOVerificationResult]:
    """Walk a .app (or plugin/framework) bundle and verify every Mach-O binary inside it."""
    return verify_bundle(
        app_path,
        expected_platform=expected_platform,
        require_code_signature=require_code_signature,
    )


def verify_dmg(
    path: str | Path,
    *,
    max_size_bytes: int | None = None,
) -> DmgVerificationResult:
    """Verify a compressed UDIF .dmg file's 512-byte koly v4 trailer at EOF."""
    file_path = Path(path)
    if not file_path.is_file():
        raise VerificationError(f"DMG file does not exist: {file_path}")

    file_size = file_path.stat().st_size
    if file_size < KOLY_HEADER_SIZE:
        raise VerificationError(
            f"{file_path}: file too small ({file_size} bytes) to contain a 512-byte UDIF koly trailer"
        )
    if max_size_bytes is not None and file_size > max_size_bytes:
        raise VerificationError(
            f"{file_path}: DMG size {file_size} bytes exceeds max allowed {max_size_bytes} bytes"
        )

    with open(file_path, "rb") as fh:
        fh.seek(file_size - KOLY_HEADER_SIZE)
        trailer = fh.read(KOLY_HEADER_SIZE)

        if len(trailer) != KOLY_HEADER_SIZE:
            raise VerificationError(f"{file_path}: failed to read 512-byte EOF trailer")

        signature = trailer[0:4]
        if signature != KOLY_SIGNATURE:
            raise VerificationError(
                f"{file_path}: invalid UDIF trailer signature {signature!r} (expected {KOLY_SIGNATURE!r})"
            )

        version, header_size, _flags = struct.unpack_from(">III", trailer, 4)
        if version != KOLY_VERSION:
            raise VerificationError(
                f"{file_path}: unsupported UDIF koly version {version} (expected {KOLY_VERSION})"
            )
        if header_size != KOLY_HEADER_SIZE:
            raise VerificationError(
                f"{file_path}: invalid UDIF koly header_size {header_size} (expected {KOLY_HEADER_SIZE})"
            )

        _running_data_off, data_fork_offset, data_fork_length = struct.unpack_from(
            ">QQQ", trailer, 16
        )
        xml_offset, xml_length = struct.unpack_from(">QQ", trailer, 216)
        sector_count = struct.unpack_from(">Q", trailer, 492)[0]

        payload_limit = file_size - KOLY_HEADER_SIZE
        if data_fork_length == 0 or data_fork_offset + data_fork_length > payload_limit:
            raise VerificationError(
                f"{file_path}: invalid UDIF data fork range "
                f"(offset={data_fork_offset}, length={data_fork_length}, limit={payload_limit})"
            )
        if xml_length == 0 or xml_offset + xml_length > payload_limit:
            raise VerificationError(
                f"{file_path}: invalid UDIF XML fork range "
                f"(offset={xml_offset}, length={xml_length}, limit={payload_limit})"
            )
        if (
            data_fork_offset < xml_offset + xml_length
            and xml_offset < data_fork_offset + data_fork_length
        ):
            raise VerificationError(
                f"{file_path}: UDIF data fork and XML fork overlap "
                f"(data={data_fork_offset}..{data_fork_offset + data_fork_length}, "
                f"xml={xml_offset}..{xml_offset + xml_length})"
            )

        fh.seek(xml_offset)
        xml_head = fh.read(min(xml_length, 4096))
        if b"<plist" not in xml_head:
            raise VerificationError(
                f"{file_path}: UDIF XML fork at offset {xml_offset} does not contain a plist header"
            )

    return DmgVerificationResult(
        path=file_path,
        file_size=file_size,
        version=version,
        header_size=header_size,
        data_fork_offset=data_fork_offset,
        data_fork_length=data_fork_length,
        xml_offset=xml_offset,
        xml_length=xml_length,
        sector_count=sector_count,
    )


def _parse_arch_args(values: Iterable[str] | None) -> list[str] | None:
    if not values:
        return None
    result: list[str] = []
    for entry in values:
        for part in entry.split(","):
            stripped = part.strip()
            if stripped:
                result.append(stripped)
    return result or None


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m src.verify_artifacts",
        description="Verify macOS Mach-O binaries, .app bundles, and UDIF koly v4 .dmg images.",
    )
    parser.add_argument(
        "--macho",
        action="append",
        default=[],
        help="Path to a Mach-O binary to verify (repeatable).",
    )
    parser.add_argument(
        "--app",
        action="append",
        default=[],
        help="Path to a .app / plugin / .framework bundle whose nested Mach-O binaries will all be verified (repeatable).",
    )
    parser.add_argument(
        "--arch",
        action="append",
        default=[],
        help="Expected CPU slice(s) for --macho (e.g. arm64, x86_64, universal).",
    )
    parser.add_argument(
        "--filetype",
        action="append",
        default=[],
        help="Allowed Mach-O filetype(s) for --macho (execute, dylib, bundle).",
    )
    parser.add_argument(
        "--platform",
        type=int,
        default=PLATFORM_MACOS,
        help="Expected LC_BUILD_VERSION platform id (default 1 = macOS).",
    )
    parser.add_argument(
        "--no-require-codesign",
        action="store_true",
        help="Do not require LC_CODE_SIGNATURE on Mach-O slices.",
    )
    parser.add_argument(
        "--dmg",
        action="append",
        default=[],
        help="Path to a UDIF .dmg file to verify (repeatable).",
    )
    parser.add_argument(
        "--max-dmg-bytes",
        type=int,
        default=None,
        help="Optional maximum permitted DMG file size in bytes.",
    )
    args = parser.parse_args(argv)

    if not args.macho and not args.app and not args.dmg:
        parser.error("Provide at least one of --macho, --app, or --dmg.")

    expected_archs = _parse_arch_args(args.arch)
    raw_filetypes = _parse_arch_args(args.filetype)
    allowed_filetypes: list[int] | None = None
    if raw_filetypes:
        allowed_filetypes = []
        for ft_name in raw_filetypes:
            ft_val = NAME_TO_FILETYPE.get(ft_name.lower())
            if ft_val is None:
                parser.error(f"Unknown --filetype value: {ft_name!r} (expected execute, dylib, or bundle)")
            allowed_filetypes.append(ft_val)
    require_cs = not args.no_require_codesign

    try:
        for macho_path in args.macho:
            res = verify_macho(
                macho_path,
                expected_archs=expected_archs,
                expected_platform=args.platform,
                allowed_filetypes=allowed_filetypes,
                require_code_signature=require_cs,
            )
            kind = "universal" if res.is_universal else "thin"
            fts = ",".join(FILETYPE_NAMES.get(s.filetype, hex(s.filetype)) for s in res.slices)
            print(
                f"[verify] OK Mach-O ({kind}): {res.path} "
                f"archs={','.join(res.archs)} filetypes={fts} codesigned={all(s.has_code_signature for s in res.slices)}"
            )

        for app_path in args.app:
            results = verify_app_bundle(
                app_path,
                expected_platform=args.platform,
                require_code_signature=require_cs,
            )
            print(
                f"[verify] OK .app bundle: {app_path} "
                f"verified_macho_count={len(results)}"
            )

        for dmg_path in args.dmg:
            res = verify_dmg(dmg_path, max_size_bytes=args.max_dmg_bytes)
            print(
                f"[verify] OK DMG (UDIF koly v{res.version}): {res.path} "
                f"size={res.file_size} data={res.data_fork_length} xml={res.xml_length}"
            )
    except VerificationError as exc:
        print(f"[verify] FAILED: {exc}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
