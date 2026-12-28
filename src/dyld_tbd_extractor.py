#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Pure-Python Apple Mach-O & `dyld_shared_cache` -> TAPI `.tbd` v4 stub extractor & platform retagger.

Zero external binary tools (`tapi`, `otool`, `nm`, `ipsw`) required:
  - Parses thin 64-bit (`MH_MAGIC_64`) and Universal (`FAT_MAGIC` / `FAT_MAGIC_64`) Mach-O dylibs.
  - Walks Apple's ULEB128 export trie (`LC_DYLD_EXPORTS_TRIE` / `LC_DYLD_INFO[_ONLY]`) and/or
    classic `LC_SYMTAB` `nlist_64` symbol tables to classify regular symbols, weak definitions,
    Objective-C classes (`_OBJC_CLASS_$_*`), EH types (`_OBJC_EHTYPE_$_*`), and ivars (`_OBJC_IVAR_$_*`).
  - Reads Apple `dyld_shared_cache` v1 images (`dyld_v1  arm64e`, `dyld_v1   arm64`) and `.01`/`.02`/`.symbols`
    subcaches directly via VM mapping tables to emit `.framework/<Name>.tbd` & `/usr/lib/*.tbd` trees
    for pure-iOS hardware frameworks (`ARKit`, `ActivityKit`, `HealthKit`, `CoreNFC`, `CallKit`, etc.).
  - Retags BSD `ar` static archives (`libclang_rt.ios.a` -> `libclang_rt.{tvos,watchos,xros}.a`) by
    rewriting Mach-O `LC_BUILD_VERSION` (`0x32`) headers in-memory for zero-warning multi-OS linking.
"""

from __future__ import annotations

import argparse
import os
import struct
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Sequence

MH_MAGIC_64 = 0xFEEDFACF
FAT_MAGIC = 0xCAFEBABE
FAT_MAGIC_64 = 0xCAFEBABF

CPU_TYPE_X86_64 = 0x01000007
CPU_TYPE_ARM64 = 0x0100000C
CPU_SUBTYPE_ARM64E = 2

LC_REQ_DYLD = 0x80000000
LC_SYMTAB = 0x02
LC_ID_DYLIB = 0x0D
LC_SEGMENT_64 = 0x19
LC_REEXPORT_DYLIB = 0x1F | LC_REQ_DYLD
LC_DYLD_INFO = 0x22
LC_DYLD_INFO_ONLY = 0x22 | LC_REQ_DYLD
LC_VERSION_MIN_MACOSX = 0x24
LC_VERSION_MIN_IPHONEOS = 0x25
LC_VERSION_MIN_TVOS = 0x2F
LC_VERSION_MIN_WATCHOS = 0x30
LC_BUILD_VERSION = 0x32
LC_DYLD_EXPORTS_TRIE = 0x33 | LC_REQ_DYLD

EXPORT_SYMBOL_FLAGS_KIND_MASK = 0x03
EXPORT_SYMBOL_FLAGS_WEAK_DEFINITION = 0x04
EXPORT_SYMBOL_FLAGS_REEXPORT = 0x08
EXPORT_SYMBOL_FLAGS_STUB_AND_RESOLVER = 0x10

N_STAB = 0xE0
N_EXT = 0x01
N_TYPE = 0x0E
N_SECT = 0x0E
N_WEAK_DEF = 0x0080

PLATFORM_ID_TO_TAPI_OS: dict[int, str] = {
    1: "macos",
    2: "ios",
    3: "tvos",
    4: "watchos",
    6: "maccatalyst",
    7: "ios-simulator",
    8: "tvos-simulator",
    9: "watchos-simulator",
    11: "xros",
    12: "xros-simulator",
}

TAPI_OS_TO_PLATFORM_ID: dict[str, int] = {v: k for k, v in PLATFORM_ID_TO_TAPI_OS.items()}

AR_GLOBAL_MAGIC = b"!<arch>\n"


@dataclass
class ExtractedDylibExports:
    """Normalized export set parsed from one or more Mach-O slices."""

    install_name: str
    targets: list[str] = field(default_factory=list)
    current_version: str = "1.0.0"
    compatibility_version: str = "1.0.0"
    reexports: list[str] = field(default_factory=list)
    symbols: set[str] = field(default_factory=set)
    weak_symbols: set[str] = field(default_factory=set)
    objc_classes: set[str] = field(default_factory=set)
    objc_eh_types: set[str] = field(default_factory=set)
    objc_ivars: set[str] = field(default_factory=set)


def _decode_packed_version(ver: int) -> str:
    major = (ver >> 16) & 0xFFFF
    minor = (ver >> 8) & 0xFF
    patch = ver & 0xFF
    if major == 0 and minor == 0 and patch == 0:
        return "1.0.0"
    return f"{major}.{minor}.{patch}" if patch else f"{major}.{minor}"


def _encode_packed_version(ver_str: str) -> int:
    parts = [int(p) for p in ver_str.strip().split(".") if p.isdigit()]
    major = parts[0] if len(parts) > 0 else 1
    minor = parts[1] if len(parts) > 1 else 0
    patch = parts[2] if len(parts) > 2 else 0
    return ((major & 0xFFFF) << 16) | ((minor & 0xFF) << 8) | (patch & 0xFF)


def _read_uleb128(buf: bytes | memoryview, pos: int, end: int) -> tuple[int, int]:
    result = 0
    shift = 0
    while pos < end:
        byte = buf[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if (byte & 0x80) == 0:
            return result, pos
        shift += 7
        if shift > 70:
            raise ValueError("Malformed ULEB128 in Mach-O export trie")
    raise ValueError("Truncated ULEB128 in Mach-O export trie")


def _read_cstring(buf: bytes | memoryview, pos: int, end: int) -> tuple[str, int]:
    cur = pos
    while cur < end and buf[cur] != 0:
        cur += 1
    raw = bytes(buf[pos:cur]).decode("utf-8", errors="replace")
    return raw, min(cur + 1, end)


def walk_macho_export_trie(trie_bytes: bytes | memoryview) -> list[tuple[str, int]]:
    """Walk an Apple Mach-O ULEB128 export trie and return `[(symbol_name, flags), ...]`."""
    end = len(trie_bytes)
    if end == 0:
        return []

    exports: list[tuple[str, int]] = []
    visited: set[int] = set()
    stack: list[tuple[int, str]] = [(0, "")]

    while stack:
        node_off, prefix = stack.pop()
        if node_off < 0 or node_off >= end or node_off in visited:
            continue
        visited.add(node_off)

        term_size, cur = _read_uleb128(trie_bytes, node_off, end)
        children_pos = cur + term_size
        if term_size > 0 and children_pos <= end:
            flags, fpos = _read_uleb128(trie_bytes, cur, children_pos)
            if flags & EXPORT_SYMBOL_FLAGS_REEXPORT:
                _ord, fpos = _read_uleb128(trie_bytes, fpos, children_pos)
                imp_name, _ = _read_cstring(trie_bytes, fpos, children_pos)
                exports.append((prefix or imp_name, flags))
            else:
                exports.append((prefix, flags))

        if children_pos >= end:
            continue
        child_count = trie_bytes[children_pos]
        edge_pos = children_pos + 1
        edges: list[tuple[int, str]] = []
        for _ in range(child_count):
            if edge_pos >= end:
                break
            edge_str, edge_pos = _read_cstring(trie_bytes, edge_pos, end)
            child_off, edge_pos = _read_uleb128(trie_bytes, edge_pos, end)
            edges.append((child_off, prefix + edge_str))
        for item in reversed(edges):
            stack.append(item)

    return exports


def _classify_symbol(sym: str, flags: int, out: ExtractedDylibExports) -> None:
    if not sym or sym == "__mh_dylib_header":
        return
    if sym.startswith("_OBJC_CLASS_$_"):
        cls = sym[len("_OBJC_CLASS_$_") :]
        if cls:
            out.objc_classes.add(cls)
        return
    if sym.startswith("_OBJC_METACLASS_$_"):
        cls = sym[len("_OBJC_METACLASS_$_") :]
        if cls:
            out.objc_classes.add(cls)
        return
    if sym.startswith("_OBJC_EHTYPE_$_"):
        eh = sym[len("_OBJC_EHTYPE_$_") :]
        if eh:
            out.objc_eh_types.add(eh)
        return
    if sym.startswith("_OBJC_IVAR_$_"):
        iv = sym[len("_OBJC_IVAR_$_") :]
        if iv:
            out.objc_ivars.add(iv)
        return
    if flags & EXPORT_SYMBOL_FLAGS_WEAK_DEFINITION:
        out.weak_symbols.add(sym)
    else:
        out.symbols.add(sym)


def _target_from_header(cputype: int, cpusubtype: int, platform_id: int) -> str:
    if cputype == CPU_TYPE_ARM64:
        arch = "arm64e" if (cpusubtype & 0xFF) == CPU_SUBTYPE_ARM64E else "arm64"
    elif cputype == CPU_TYPE_X86_64:
        arch = "x86_64"
    else:
        arch = "arm64"
    tapi_os = PLATFORM_ID_TO_TAPI_OS.get(platform_id, "ios")
    return f"{arch}-{tapi_os}"


def _parse_thin_macho64_exports(
    buf: bytes | memoryview,
    *,
    default_install_name: str = "",
    default_platform: str = "ios",
    cache_view: "DyldSharedCacheReader | None" = None,
) -> ExtractedDylibExports:
    if len(buf) < 32:
        raise ValueError("Mach-O slice smaller than 32-byte mach_header_64")
    magic, cputype, cpusubtype, _filetype, ncmds, sizeofcmds, _flags, _res = struct.unpack_from(
        "<IIIIIIII", buf, 0
    )
    if magic != MH_MAGIC_64:
        raise ValueError(f"Expected little-endian MH_MAGIC_64 (0xFEEDFACF), got 0x{magic:08x}")

    install_name = default_install_name
    curr_ver = "1.0.0"
    compat_ver = "1.0.0"
    platform_id = TAPI_OS_TO_PLATFORM_ID.get(default_platform, 2)
    reexports: list[str] = []
    trie_off = 0
    trie_size = 0
    symoff = 0
    nsyms = 0
    stroff = 0
    strsize = 0

    pos = 32
    cmd_end = min(len(buf), 32 + sizeofcmds)
    for _ in range(ncmds):
        if pos + 8 > cmd_end:
            break
        cmd, cmdsize = struct.unpack_from("<II", buf, pos)
        if cmdsize < 8 or pos + cmdsize > cmd_end:
            break

        if cmd == LC_ID_DYLIB and cmdsize >= 24:
            str_off, _ts, cur_raw, compat_raw = struct.unpack_from("<IIII", buf, pos + 8)
            if 8 <= str_off < cmdsize:
                install_name, _ = _read_cstring(buf, pos + str_off, pos + cmdsize)
            curr_ver = _decode_packed_version(cur_raw)
            compat_ver = _decode_packed_version(compat_raw)
        elif cmd in (LC_REEXPORT_DYLIB, 0x1F) and cmdsize >= 24:
            str_off = struct.unpack_from("<I", buf, pos + 8)[0]
            if 8 <= str_off < cmdsize:
                re_path, _ = _read_cstring(buf, pos + str_off, pos + cmdsize)
                if re_path and re_path not in reexports:
                    reexports.append(re_path)
        elif cmd == LC_BUILD_VERSION and cmdsize >= 24:
            platform_id = struct.unpack_from("<I", buf, pos + 8)[0]
        elif cmd == LC_VERSION_MIN_MACOSX:
            platform_id = 1
        elif cmd == LC_VERSION_MIN_IPHONEOS:
            platform_id = 2
        elif cmd == LC_VERSION_MIN_TVOS:
            platform_id = 3
        elif cmd == LC_VERSION_MIN_WATCHOS:
            platform_id = 4
        elif cmd == LC_DYLD_EXPORTS_TRIE and cmdsize >= 16:
            trie_off, trie_size = struct.unpack_from("<II", buf, pos + 8)
        elif cmd in (LC_DYLD_INFO, LC_DYLD_INFO_ONLY) and cmdsize >= 48 and trie_size == 0:
            trie_off, trie_size = struct.unpack_from("<II", buf, pos + 40)
        elif cmd == LC_SYMTAB and cmdsize >= 24:
            symoff, nsyms, stroff, strsize = struct.unpack_from("<IIII", buf, pos + 8)

        pos += cmdsize

    out = ExtractedDylibExports(
        install_name=install_name or default_install_name or "/usr/lib/libunknown.dylib",
        targets=[_target_from_header(cputype, cpusubtype, platform_id)],
        current_version=curr_ver,
        compatibility_version=compat_ver,
        reexports=reexports,
    )

    def _slice_linkedit(off: int, sz: int) -> bytes | memoryview:
        if sz <= 0:
            return b""
        if cache_view is not None:
            resolved = cache_view.read_file_offset(off, sz)
            if resolved is not None:
                return resolved
        if 0 <= off and off + sz <= len(buf):
            return buf[off : off + sz]
        return b""

    if trie_size > 0:
        trie_slice = _slice_linkedit(trie_off, trie_size)
        if trie_slice:
            for sym, flags in walk_macho_export_trie(trie_slice):
                _classify_symbol(sym, flags, out)

    if nsyms > 0 and strsize > 0 and not (out.symbols or out.objc_classes or out.weak_symbols):
        sym_bytes = _slice_linkedit(symoff, nsyms * 16)
        str_bytes = _slice_linkedit(stroff, strsize)
        if len(sym_bytes) == nsyms * 16 and len(str_bytes) == strsize:
            for idx in range(nsyms):
                n_strx, n_type, _n_sect, n_desc, _n_val = struct.unpack_from(
                    "<IBBHQ", sym_bytes, idx * 16
                )
                if (n_type & N_STAB) != 0:
                    continue
                if (n_type & N_EXT) == 0 or (n_type & N_TYPE) != N_SECT:
                    continue
                if 0 < n_strx < strsize:
                    sym_name, _ = _read_cstring(str_bytes, n_strx, strsize)
                    weak_flag = EXPORT_SYMBOL_FLAGS_WEAK_DEFINITION if (n_desc & N_WEAK_DEF) else 0
                    _classify_symbol(sym_name, weak_flag, out)

    return out


def _yaml_quote_symbol(sym: str) -> str:
    if not sym:
        return "''"
    if sym[0] in ("$", "@", "*", "!", "%", "&", "?", "-", ":") or any(
        ch in sym for ch in (" ", ",", "[", "]", "{", "}", "'", '"', "#")
    ):
        escaped = sym.replace("'", "''")
        return f"'{escaped}'"
    return sym


def _format_yaml_flow_list(items: Iterable[str], *, indent: int = 19, width: int = 96) -> str:
    quoted = [_yaml_quote_symbol(x) for x in sorted(set(items)) if x]
    if not quoted:
        return "[]"
    lines: list[str] = []
    cur = "[ "
    pad = " " * indent
    for idx, tok in enumerate(quoted):
        sep = ", " if idx < len(quoted) - 1 else " ]"
        piece = tok + sep
        if len(cur) > 2 and len(cur) + len(piece) > width:
            lines.append(cur.rstrip())
            cur = pad + piece
        else:
            cur += piece
    lines.append(cur)
    return "\n".join(lines)


def render_tbd_v4(
    exports: ExtractedDylibExports,
    *,
    extra_targets: Sequence[str] = (),
) -> str:
    """Render an `ExtractedDylibExports` structure as an `ld64.lld`-compatible TAPI `.tbd` v4 YAML stub."""
    targets: list[str] = []
    for t in [*exports.targets, *extra_targets]:
        t_clean = t.strip()
        if t_clean and t_clean not in targets:
            targets.append(t_clean)
    if not targets:
        targets = ["arm64-ios", "arm64e-ios", "arm64-ios-simulator"]

    targets_flow = f"[ {', '.join(targets)} ]"
    lines = [
        "--- !tapi-tbd",
        "tbd-version:     4",
        f"targets:         {targets_flow}",
        f"install-name:    '{exports.install_name}'",
    ]
    if exports.current_version and exports.current_version != "1.0.0":
        lines.append(f"current-version: {exports.current_version}")
    if exports.compatibility_version and exports.compatibility_version != "1.0.0":
        lines.append(f"compatibility-version: {exports.compatibility_version}")

    has_exports = any(
        (
            exports.reexports,
            exports.symbols,
            exports.weak_symbols,
            exports.objc_classes,
            exports.objc_eh_types,
            exports.objc_ivars,
        )
    )
    if has_exports:
        lines.append("exports:")
        lines.append(f"  - targets:         {targets_flow}")
        if exports.reexports:
            lines.append(
                f"    re-exports:      {_format_yaml_flow_list(exports.reexports)}"
            )
        if exports.symbols:
            lines.append(
                f"    symbols:         {_format_yaml_flow_list(exports.symbols)}"
            )
        if exports.weak_symbols:
            lines.append(
                f"    weak-symbols:     {_format_yaml_flow_list(exports.weak_symbols)}"
            )
        if exports.objc_classes:
            lines.append(
                f"    objc-classes:    {_format_yaml_flow_list(exports.objc_classes)}"
            )
        if exports.objc_eh_types:
            lines.append(
                f"    objc-eh-types:   {_format_yaml_flow_list(exports.objc_eh_types)}"
            )
        if exports.objc_ivars:
            lines.append(
                f"    objc-ivars:      {_format_yaml_flow_list(exports.objc_ivars)}"
            )

    lines.append("...")
    return "\n".join(lines) + "\n"


def extract_tbd_from_macho_bytes(
    data: bytes | memoryview,
    *,
    default_install_name: str = "",
    default_platform: str = "ios",
    extra_targets: Sequence[str] = (),
) -> str:
    """Parse a thin 64-bit or fat/Universal Mach-O binary and return a `.tbd` v4 YAML stub."""
    if len(data) < 8:
        raise ValueError("Input smaller than 8-byte Mach-O header")
    be_magic = struct.unpack_from(">I", data, 0)[0]
    le_magic = struct.unpack_from("<I", data, 0)[0]

    slices: list[ExtractedDylibExports] = []
    if be_magic in (FAT_MAGIC, FAT_MAGIC_64):
        is_fat64 = be_magic == FAT_MAGIC_64
        nfat = struct.unpack_from(">I", data, 4)[0]
        ent_sz = 32 if is_fat64 else 20
        for idx in range(nfat):
            off_pos = 8 + idx * ent_sz
            if is_fat64:
                _cpu, _sub, s_off, s_sz, _al, _r = struct.unpack_from(">IIQQII", data, off_pos)
            else:
                _cpu, _sub, s_off, s_sz, _al = struct.unpack_from(">IIIII", data, off_pos)
            if struct.unpack_from("<I", data, s_off)[0] == MH_MAGIC_64:
                slices.append(
                    _parse_thin_macho64_exports(
                        memoryview(data)[s_off : s_off + s_sz],
                        default_install_name=default_install_name,
                        default_platform=default_platform,
                    )
                )
    elif le_magic == MH_MAGIC_64:
        slices.append(
            _parse_thin_macho64_exports(
                data,
                default_install_name=default_install_name,
                default_platform=default_platform,
            )
        )
    else:
        raise ValueError(f"Unsupported Mach-O magic: 0x{le_magic:08x}")

    if not slices:
        raise ValueError("No 64-bit Mach-O slices found")

    merged = slices[0]
    for extra in slices[1:]:
        for t in extra.targets:
            if t not in merged.targets:
                merged.targets.append(t)
        for r in extra.reexports:
            if r not in merged.reexports:
                merged.reexports.append(r)
        merged.symbols.update(extra.symbols)
        merged.weak_symbols.update(extra.weak_symbols)
        merged.objc_classes.update(extra.objc_classes)
        merged.objc_eh_types.update(extra.objc_eh_types)
        merged.objc_ivars.update(extra.objc_ivars)

    # automatically broaden arm64e-ios <-> arm64-ios for seamless Apple Silicon linking
    if "arm64e-ios" in merged.targets and "arm64-ios" not in merged.targets:
        merged.targets.insert(0, "arm64-ios")

    return render_tbd_v4(merged, extra_targets=extra_targets)


@dataclass
class _CacheMapping:
    address: int
    size: int
    file_offset: int
    blob: bytes | memoryview


class DyldSharedCacheReader:
    """Pure-Python reader for Apple `dyld_shared_cache` v1 images (including iOS 16-27 subcaches)."""

    def __init__(self, primary_path: str | Path) -> None:
        self.primary_path = Path(primary_path)
        self._raw_files: list[bytes] = []
        self.mappings: list[_CacheMapping] = []
        self.images: list[tuple[str, int]] = []
        self._load()

    def _load_single_cache_blob(self, blob: bytes, *, is_primary: bool) -> None:
        if len(blob) < 64 or not blob[:8].startswith(b"dyld_v1"):
            raise ValueError(f"Not a valid dyld_v1 shared cache header: {blob[:16]!r}")
        mapping_off, mapping_cnt, images_off_old, images_cnt_old = struct.unpack_from(
            "<IIII", blob, 16
        )
        for idx in range(mapping_cnt):
            m_pos = mapping_off + idx * 32
            if m_pos + 32 > len(blob):
                break
            addr, sz, f_off, _max_p, _init_p = struct.unpack_from("<QQQII", blob, m_pos)
            if sz > 0 and f_off + sz <= len(blob):
                self.mappings.append(
                    _CacheMapping(address=addr, size=sz, file_offset=f_off, blob=blob)
                )

        if not is_primary:
            return

        images_off = images_off_old
        images_cnt = images_cnt_old
        # Modern iOS 16+ dyld_cache_header stores imagesOffset / imagesCount at offset 0x1C0 (448)
        # when imagesCountOld == 0.
        if images_cnt == 0 and mapping_off >= 0x1C8 and len(blob) >= 0x1C8:
            cand_off, cand_cnt = struct.unpack_from("<II", blob, 0x1C0)
            if cand_cnt > 0 and cand_off + cand_cnt * 32 <= len(blob):
                images_off, images_cnt = cand_off, cand_cnt

        for idx in range(images_cnt):
            i_pos = images_off + idx * 32
            if i_pos + 32 > len(blob):
                break
            img_addr, _mtime, _inode, path_off, _pad = struct.unpack_from("<QQQII", blob, i_pos)
            if 0 < path_off < len(blob):
                img_path, _ = _read_cstring(blob, path_off, len(blob))
                if img_path:
                    self.images.append((img_path, img_addr))

    def _load(self) -> None:
        primary_bytes = self.primary_path.read_bytes()
        self._raw_files.append(primary_bytes)
        self._load_single_cache_blob(primary_bytes, is_primary=True)

        # Load sibling subcaches (`.01`, `.02`, ..., `.symbols`) when present
        parent = self.primary_path.parent
        base_name = self.primary_path.name
        for cand in sorted(parent.glob(f"{base_name}.*")):
            if cand.is_file() and cand != self.primary_path:
                try:
                    sub_bytes = cand.read_bytes()
                    if sub_bytes[:8].startswith(b"dyld_v1"):
                        self._raw_files.append(sub_bytes)
                        self._load_single_cache_blob(sub_bytes, is_primary=False)
                except OSError:
                    continue

    def vm_to_slice(self, vm_addr: int) -> tuple[_CacheMapping, int] | None:
        untagged = vm_addr & 0x0000FFFFFFFFFFFF
        for addr_cand in (vm_addr, untagged):
            for mp in self.mappings:
                if mp.address <= addr_cand < mp.address + mp.size:
                    rel = addr_cand - mp.address
                    return (mp, mp.file_offset + rel)
        return None

    def read_file_offset(self, file_off: int, size: int) -> memoryview | None:
        for mp in self.mappings:
            if mp.file_offset <= file_off and file_off + size <= mp.file_offset + mp.size:
                return memoryview(mp.blob)[file_off : file_off + size]
        return None

    def extract_image_tbd(
        self,
        install_name: str,
        *,
        default_platform: str = "ios",
        extra_targets: Sequence[str] = (),
    ) -> str:
        target_addr: int | None = None
        for path_str, addr in self.images:
            if path_str == install_name:
                target_addr = addr
                break
        if target_addr is None:
            raise KeyError(f"Image {install_name!r} not found in dyld_shared_cache")
        loc = self.vm_to_slice(target_addr)
        if loc is None:
            raise ValueError(f"Unmapped VM address 0x{target_addr:x} for {install_name}")
        mp, header_file_off = loc
        exports = _parse_thin_macho64_exports(
            memoryview(mp.blob)[header_file_off:],
            default_install_name=install_name,
            default_platform=default_platform,
            cache_view=self,
        )
        if "arm64e-ios" in exports.targets and "arm64-ios" not in exports.targets:
            exports.targets.insert(0, "arm64-ios")
        return render_tbd_v4(exports, extra_targets=extra_targets)


def extract_tbds_from_dyld_shared_cache(
    cache_path: str | Path,
    output_sdk_dir: str | Path,
    *,
    frameworks: Sequence[str] = (),
    default_platform: str = "ios",
    extra_targets: Sequence[str] = (),
) -> dict[str, Path]:
    """Extract `.tbd` v4 stubs from a `dyld_shared_cache` into an SDK layout (`System/Library/Frameworks/...` & `usr/lib/...`)."""
    reader = DyldSharedCacheReader(cache_path)
    sdk_root = Path(output_sdk_dir)
    wanted_fw = {fw.strip().removesuffix(".framework") for fw in frameworks if fw.strip()}
    written: dict[str, Path] = {}

    for install_name, _addr in reader.images:
        out_rel: Path | None = None
        if install_name.startswith("/System/Library/Frameworks/"):
            parts = Path(install_name).parts
            # ('/', 'System', 'Library', 'Frameworks', 'ARKit.framework', 'ARKit')
            if len(parts) >= 6 and parts[4].endswith(".framework"):
                fw_stem = parts[4][: -len(".framework")]
                if wanted_fw and fw_stem not in wanted_fw:
                    continue
                if parts[-1] == fw_stem:
                    out_rel = Path("System/Library/Frameworks") / parts[4] / f"{fw_stem}.tbd"
        elif install_name.startswith("/usr/lib/") and not wanted_fw:
            rel_str = install_name[len("/usr/lib/") :]
            if rel_str.endswith(".dylib"):
                out_rel = Path("usr/lib") / (rel_str[: -len(".dylib")] + ".tbd")

        if out_rel is None:
            continue
        tbd_text = reader.extract_image_tbd(
            install_name,
            default_platform=default_platform,
            extra_targets=extra_targets,
        )
        dst = sdk_root / out_rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(tbd_text, encoding="utf-8", newline="\n")
        written[install_name] = dst

    return written


def _retag_thin_macho64_platform(
    buf: bytearray,
    slice_off: int,
    slice_sz: int,
    *,
    platform_id: int,
    minos_packed: int,
    sdk_packed: int,
) -> bool:
    if slice_sz < 32:
        return False
    magic = struct.unpack_from("<I", buf, slice_off)[0]
    if magic != MH_MAGIC_64:
        return False
    ncmds, sizeofcmds = struct.unpack_from("<II", buf, slice_off + 16)
    pos = slice_off + 32
    end = min(slice_off + slice_sz, pos + sizeofcmds)
    mutated = False
    while pos + 8 <= end and ncmds > 0:
        cmd, cmdsize = struct.unpack_from("<II", buf, pos)
        if cmdsize < 8 or pos + cmdsize > end:
            break
        if cmd == LC_BUILD_VERSION and cmdsize >= 24:
            struct.pack_into("<III", buf, pos + 8, platform_id, minos_packed, sdk_packed)
            mutated = True
        elif cmd in (
            LC_VERSION_MIN_MACOSX,
            LC_VERSION_MIN_IPHONEOS,
            LC_VERSION_MIN_TVOS,
            LC_VERSION_MIN_WATCHOS,
        ) and cmdsize == 16:
            # Map legacy 16-byte LC_VERSION_MIN_* when target has matching legacy command
            legacy_cmd = {
                1: LC_VERSION_MIN_MACOSX,
                2: LC_VERSION_MIN_IPHONEOS,
                3: LC_VERSION_MIN_TVOS,
                4: LC_VERSION_MIN_WATCHOS,
            }.get(platform_id)
            if legacy_cmd is not None:
                struct.pack_into("<IIII", buf, pos, legacy_cmd, 16, minos_packed, sdk_packed)
                mutated = True
        pos += cmdsize
        ncmds -= 1
    return mutated


def retag_macho_or_ar_platform(
    data: bytes,
    *,
    target_platform: str,
    minos_version: str,
    sdk_version: str = "",
) -> bytes:
    """Retag `LC_BUILD_VERSION` across a thin/fat Mach-O `.o` or BSD/Darwin `ar` static archive (`.a`).

    Enables zero-warning synthesis of `libclang_rt.{tvos,watchos,xros}.a` (and simulators)
    directly from Apple CLT's `libclang_rt.ios.a` / `libclang_rt.iossim.a`.
    """
    plat_id = TAPI_OS_TO_PLATFORM_ID[target_platform]
    minos_packed = _encode_packed_version(minos_version)
    sdk_packed = _encode_packed_version(sdk_version or minos_version)

    # Fat archive containing BSD `ar` slices (`FAT_MAGIC` wrapping `!<arch>\n` per arch!)
    if len(data) >= 8 and struct.unpack_from(">I", data, 0)[0] in (FAT_MAGIC, FAT_MAGIC_64):
        buf = bytearray(data)
        is_fat64 = struct.unpack_from(">I", buf, 0)[0] == FAT_MAGIC_64
        nfat = struct.unpack_from(">I", buf, 4)[0]
        ent_sz = 32 if is_fat64 else 20
        for idx in range(nfat):
            off_pos = 8 + idx * ent_sz
            if is_fat64:
                _c, _s, s_off, s_sz, _a, _r = struct.unpack_from(">IIQQII", buf, off_pos)
            else:
                _c, _s, s_off, s_sz, _a = struct.unpack_from(">IIIII", buf, off_pos)
            inner = bytes(buf[s_off : s_off + s_sz])
            if inner.startswith(AR_GLOBAL_MAGIC):
                retagged_inner = retag_macho_or_ar_platform(
                    inner,
                    target_platform=target_platform,
                    minos_version=minos_version,
                    sdk_version=sdk_version,
                )
                if len(retagged_inner) == s_sz:
                    buf[s_off : s_off + s_sz] = retagged_inner
            else:
                _retag_thin_macho64_platform(
                    buf,
                    s_off,
                    s_sz,
                    platform_id=plat_id,
                    minos_packed=minos_packed,
                    sdk_packed=sdk_packed,
                )
        return bytes(buf)

    if data.startswith(AR_GLOBAL_MAGIC):
        buf = bytearray(data)
        pos = len(AR_GLOBAL_MAGIC)
        end = len(buf)
        while pos + 60 <= end:
            hdr = bytes(buf[pos : pos + 60])
            if hdr[58:60] != b"`\n":
                break
            name_field = hdr[0:16].decode("latin1").rstrip(" ")
            size_str = hdr[48:58].decode("latin1").strip()
            if not size_str.isdigit():
                break
            member_sz = int(size_str)
            payload_start = pos + 60
            payload_end = payload_start + member_sz
            if payload_end > end:
                break
            obj_off = payload_start
            if name_field.startswith("#1/"):
                ext_len = int(name_field[3:])
                obj_off += ext_len
            if obj_off + 32 <= payload_end:
                _retag_thin_macho64_platform(
                    buf,
                    obj_off,
                    payload_end - obj_off,
                    platform_id=plat_id,
                    minos_packed=minos_packed,
                    sdk_packed=sdk_packed,
                )
            pos = payload_end + (payload_end & 1)
        return bytes(buf)

    buf = bytearray(data)
    _retag_thin_macho64_platform(
        buf,
        0,
        len(buf),
        platform_id=plat_id,
        minos_packed=minos_packed,
        sdk_packed=sdk_packed,
    )
    return bytes(buf)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="dyld_tbd_extractor",
        description="Pure-Python Mach-O & dyld_shared_cache -> TAPI .tbd v4 stub extractor.",
    )
    p.add_argument("--macho", default="", help="Path to a thin or Universal Mach-O dylib/framework binary")
    p.add_argument("--dyld-cache", default="", help="Path to a dyld_shared_cache primary file")
    p.add_argument("--output", "-o", required=True, help="Output .tbd file path (for --macho) or SDK directory (for --dyld-cache)")
    p.add_argument("--install-name", default="", help="Fallback install-name if LC_ID_DYLIB is absent")
    p.add_argument("--platform", default="ios", help="Default TAPI platform (default: ios)")
    p.add_argument(
        "--framework",
        action="append",
        default=[],
        help="Framework name filter when extracting from --dyld-cache (repeatable)",
    )
    p.add_argument(
        "--extra-target",
        action="append",
        default=[],
        help="Additional TAPI target triple(s) to include (e.g. arm64-ios-simulator)",
    )
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(sys.argv[1:] if argv is None else list(argv))
    if args.macho:
        raw = Path(args.macho).read_bytes()
        tbd = extract_tbd_from_macho_bytes(
            raw,
            default_install_name=args.install_name,
            default_platform=args.platform,
            extra_targets=args.extra_target,
        )
        out_p = Path(os.path.abspath(args.output))
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(tbd, encoding="utf-8", newline="\n")
        return 0
    if args.dyld_cache:
        extract_tbds_from_dyld_shared_cache(
            args.dyld_cache,
            args.output,
            frameworks=args.framework,
            default_platform=args.platform,
            extra_targets=args.extra_target,
        )
        return 0
    raise SystemExit("Specify either --macho or --dyld-cache")


if __name__ == "__main__":
    raise SystemExit(main())
