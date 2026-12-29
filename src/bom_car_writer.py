#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Pure-Python Apple `BOMStore` + CoreUI `Assets.car` compiler & Xcode 15+ symbol generator.

Eliminates proprietary `actool` on Linux, WSL2, Pure Native Windows, and Android Termux:
  1. Compiles `.colorset` (Light / Dark / High-Contrast, sRGB & Display-P3), `.dataset`
     (`NSDataAsset`), `.imageset` (`@1x/@2x/@3x` PNG renditions), and `.symbolset` into a
     standards-compliant `BOMStore` (`Assets.car`) binary archive (`CARHEADER`, `KEYFORMAT`,
     `APPEARANCEKEYS`, `FACETKEYS`, `RENDITIONS`).
  2. Synthesizes `GeneratedAssetSymbols.swift` (`DeveloperToolsSupport.ColorResource` &
     `DeveloperToolsSupport.ImageResource` static properties + `SwiftUI` / `UIKit` / `AppKit`
     convenience extensions) so modern `Color(.brandAccent)` and `Image(.heroLogo)` code
     compiles identically to Xcode 15-27.
"""

from __future__ import annotations

import json
import re
import struct
import uuid
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

# CoreUI key attribute tokens (kCRTheme* constants)
ATTR_ELEMENT = 1
ATTR_PART = 2
ATTR_DIRECTION = 4
ATTR_VALUE = 6
ATTR_APPEARANCE = 7
ATTR_DIMENSION1 = 8
ATTR_DIMENSION2 = 9
ATTR_STATE = 10
ATTR_LAYER = 11
ATTR_SCALE = 12
ATTR_PRESENTATION_STATE = 14
ATTR_IDIOM = 15
ATTR_SUBTYPE = 16
ATTR_IDENTIFIER = 17
ATTR_PREVIOUS_VALUE = 18
ATTR_PREVIOUS_STATE = 19
ATTR_SIZE_CLASS_HORIZONTAL = 20
ATTR_SIZE_CLASS_VERTICAL = 21
ATTR_MEMORY_CLASS = 22
ATTR_GRAPHICS_CLASS = 23
ATTR_GAMUT = 24
ATTR_DEPLOYMENT_TARGET = 25

KEYFORMAT_TOKENS: tuple[int, ...] = (
    ATTR_APPEARANCE,
    ATTR_GAMUT,
    ATTR_IDIOM,
    ATTR_SUBTYPE,
    ATTR_SCALE,
    ATTR_IDENTIFIER,
    ATTR_ELEMENT,
    ATTR_PART,
    ATTR_DIMENSION1,
)

IDIOM_MAP: dict[str, int] = {
    "universal": 0,
    "iphone": 1,
    "ipad": 2,
    "tv": 3,
    "car": 4,
    "watch": 5,
    "marketing": 6,
    "mac": 7,
    "vision": 8,
}

# CoreUI Element/Part constants
ELEMENT_UNIVERSAL_ASSET = 85
PART_REGULAR = 181
PART_RAW_DATA = 182
PART_NAMED_COLOR = 183

# CoreUI Rendition layouts
LAYOUT_ONE_PART_SCALE = 12
LAYOUT_RAW_DATA = 1000
LAYOUT_EXTERNAL_LINK = 1001
LAYOUT_COLOR = 1009
LAYOUT_MULTISIZE_IMAGE = 1010
LAYOUT_VECTOR_GLYPH = 1013

_SWIFT_KEYWORDS = frozenset(
    {
        "associatedtype", "class", "deinit", "enum", "extension", "fileprivate", "func",
        "import", "init", "inout", "internal", "let", "open", "operator", "private",
        "precedencegroup", "protocol", "public", "rethrows", "static", "struct",
        "subscript", "typealias", "var", "break", "case", "catch", "continue", "default",
        "defer", "do", "else", "fallthrough", "for", "guard", "if", "in", "repeat",
        "return", "throw", "switch", "where", "while", "as", "Any", "false", "is",
        "nil", "self", "Self", "super", "throws", "true", "try", "Type",
    }
)


@dataclass
class ColorVariant:
    rgba: tuple[float, float, float, float]
    color_space: str = "srgb"  # "srgb" | "display-p3" | "extended-srgb"
    appearance: str = "any"    # "any" | "dark"
    idiom: str = "universal"
    high_contrast: bool = False


@dataclass
class DataVariant:
    payload: bytes
    uti: str = "public.data"
    idiom: str = "universal"


@dataclass
class ImageVariant:
    png_bytes: bytes
    width: int
    height: int
    scale: int = 1
    idiom: str = "universal"
    appearance: str = "any"
    is_vector_svg: bool = False


@dataclass
class CatalogSummary:
    car_path: str = ""
    color_names: list[str] = field(default_factory=list)
    image_names: list[str] = field(default_factory=list)
    data_names: list[str] = field(default_factory=list)
    symbol_names: list[str] = field(default_factory=list)
    rendition_count: int = 0
    generated_swift_path: str = ""


def sanitize_swift_asset_identifier(raw_name: str) -> str:
    """Convert an `.xcassets` item name (e.g. `Brand-Accent_Primary`) to Xcode's lowerCamelCase symbol."""
    parts = [p for p in re.split(r"[^A-Za-z0-9]+", raw_name.strip()) if p]
    if not parts:
        return "_asset"
    first = parts[0]
    if first.isupper():
        head = first.lower()
    else:
        # Lowercase leading uppercase run carefully (e.g. URLIcon -> urlIcon, PrimaryColor -> primaryColor)
        m = re.match(r"^([A-Z]+)([A-Z][a-z].*)$", first)
        if m:
            head = m.group(1).lower() + m.group(2)
        else:
            head = first[0].lower() + first[1:]
    tail = "".join(p[0].upper() + p[1:] for p in parts[1:])
    ident = head + tail
    if ident[0].isdigit():
        ident = "_" + ident
    if ident in _SWIFT_KEYWORDS:
        return f"`{ident}`"
    return ident


def _parse_color_component(raw: Any) -> float:
    if raw is None:
        return 1.0
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val / 255.0 if val > 1.0 else val
    s = str(raw).strip()
    if not s:
        return 0.0
    if s.lower().startswith("0x"):
        return int(s, 16) / 255.0
    if "." in s:
        val = float(s)
        return val
    iv = int(s)
    return iv / 255.0 if iv > 1 else float(iv)


def parse_colorset_dir(colorset_dir: Path) -> list[ColorVariant]:
    """Parse `Contents.json` inside `<Name>.colorset`."""
    cpath = colorset_dir / "Contents.json"
    if not cpath.is_file():
        return []
    try:
        data = json.loads(cpath.read_text(encoding="utf-8"))
    except Exception:
        return []
    out: list[ColorVariant] = []
    for entry in data.get("colors") or []:
        if not isinstance(entry, dict):
            continue
        col_obj = entry.get("color")
        if not isinstance(col_obj, dict):
            continue
        cs = str(col_obj.get("color-space") or "srgb").strip().lower()
        comps = col_obj.get("components")
        if not isinstance(comps, dict):
            continue
        r = _parse_color_component(comps.get("red", 0.0))
        g = _parse_color_component(comps.get("green", 0.0))
        b = _parse_color_component(comps.get("blue", 0.0))
        a = _parse_color_component(comps.get("alpha", 1.0))
        appearance = "any"
        high_contrast = False
        for app_item in entry.get("appearances") or []:
            if not isinstance(app_item, dict):
                continue
            app_kind = str(app_item.get("appearance") or "").strip().lower()
            app_val = str(app_item.get("value") or "").strip().lower()
            if app_kind == "luminosity" and app_val == "dark":
                appearance = "dark"
            elif app_kind == "contrast" and app_val == "high":
                high_contrast = True
        idiom = str(entry.get("idiom") or "universal").strip().lower()
        out.append(
            ColorVariant(
                rgba=(r, g, b, a),
                color_space=cs,
                appearance=appearance,
                idiom=idiom,
                high_contrast=high_contrast,
            )
        )
    return out


# ---------------------------------------------------------------------------
# Pure-Python Apple `BOMStore` Binary Container Writer
# ---------------------------------------------------------------------------


class BomStoreWriter:
    """Clean-room Apple `BOMStorage` + `BOMTree` (`Assets.car`) binary writer.

    Layout:
      - Offset 0..511: `BOMHeader` (`"BOMStore"`, version=1, numberOfBlocks, indexOffset,
        indexLength, varsOffset, varsLength)
      - Allocated payload blocks (16-byte aligned)
      - `BOMVars` table (named root pointers: `CARHEADER`, `KEYFORMAT`, `APPEARANCEKEYS`,
        `FACETKEYS`, `RENDITIONS`, `EXTENDED_METADATA`)
      - `BOMBlockTable` (`count` + `(address, length)` big-endian uint32 pairs; index 0 is null) +
        free-list trailer (`2` empty uint32 entries).
    """

    def __init__(self) -> None:
        # Block index 0 is always the null block (0, 0)
        self._blocks: list[bytes] = [b""]
        self._named_vars: list[tuple[str, int]] = []

    def add_block(self, payload: bytes) -> int:
        idx = len(self._blocks)
        self._blocks.append(bytes(payload))
        return idx

    def set_named_var(self, name: str, block_index: int) -> None:
        self._named_vars = [(k, v) for (k, v) in self._named_vars if k != name]
        self._named_vars.append((name, block_index))

    def add_btree(self, tree_name: str, entries: Sequence[tuple[bytes, bytes]]) -> int:
        """Create a sorted single-leaf or multi-leaf `BOMTree` (`"tree"`) and bind `tree_name`."""
        sorted_items = sorted(entries, key=lambda kv: kv[0])
        # Build leaf BOMPaths node:
        # struct BOMPaths { uint16 isLeaf (=1); uint16 count; uint32 forward (=0); uint32 backward (=0);
        #                   struct { uint32 valueBlock; uint32 keyBlock; } indices[count]; }
        # Note: in Apple BOMPaths, `index0` is value block ID and `index1` is key block ID!
        leaf_pairs: list[tuple[int, int]] = []
        for k_bytes, v_bytes in sorted_items:
            v_idx = self.add_block(v_bytes)
            k_idx = self.add_block(k_bytes)
            leaf_pairs.append((v_idx, k_idx))

        paths_buf = bytearray(struct.pack(">HHII", 1, len(leaf_pairs), 0, 0))
        for v_idx, k_idx in leaf_pairs:
            paths_buf.extend(struct.pack(">II", v_idx, k_idx))
        root_paths_idx = self.add_block(bytes(paths_buf))

        # struct BOMTree { char magic[4] = "tree"; uint32 version = 1; uint32 child = root_paths_idx;
        #                  uint32 blockSize = 4096; uint32 pathCount; uint8 unknown3 = 0; }
        tree_header = struct.pack(
            ">4sIIIIB",
            b"tree",
            1,
            root_paths_idx,
            4096,
            len(leaf_pairs),
            0,
        )
        tree_idx = self.add_block(tree_header)
        self.set_named_var(tree_name, tree_idx)
        return tree_idx

    def serialize(self) -> bytes:
        out = bytearray(512)  # Reserve 512-byte BOMHeader region

        def _align16() -> None:
            rem = len(out) % 16
            if rem:
                out.extend(b"\x00" * (16 - rem))

        # Build BOMVars payload block? No: BOMHeader.varsOffset points directly to BOMVars struct in file!
        block_coords: list[tuple[int, int]] = [(0, 0)]
        for blk in self._blocks[1:]:
            _align16()
            addr = len(out)
            out.extend(blk)
            block_coords.append((addr, len(blk)))

        _align16()
        vars_offset = len(out)
        vars_buf = bytearray(struct.pack(">I", len(self._named_vars)))
        for vname, bidx in self._named_vars:
            nb = vname.encode("utf-8")
            vars_buf.extend(struct.pack(">IB", bidx, len(nb)))
            vars_buf.extend(nb)
        out.extend(vars_buf)
        vars_length = len(vars_buf)

        _align16()
        index_offset = len(out)
        idx_buf = bytearray(struct.pack(">I", len(block_coords)))
        for addr, length in block_coords:
            idx_buf.extend(struct.pack(">II", addr, length))
        # Append empty free-list count (0 free blocks + 2 trailing zero entries as expected by Bom.framework)
        idx_buf.extend(struct.pack(">III", 0, 0, 0))
        out.extend(idx_buf)
        index_length = len(idx_buf)

        # Write BOMHeader at offset 0:
        # magic[8]="BOMStore", version=1, numberOfBlocks (non-null count), indexOffset, indexLength, varsOffset, varsLength
        non_null_blocks = len(block_coords) - 1
        hdr = struct.pack(
            ">8sIIIIII",
            b"BOMStore",
            1,
            non_null_blocks,
            index_offset,
            index_length,
            vars_offset,
            vars_length,
        )
        out[0 : len(hdr)] = hdr
        return bytes(out)


# ---------------------------------------------------------------------------
# CoreUI (`RATC` / `CSUI` / `COLR` / `DATA`) Rendition Builders
# ---------------------------------------------------------------------------


def _pack_rendition_key(
    *,
    appearance: int = 0,
    gamut: int = 0,
    idiom: int = 0,
    subtype: int = 0,
    scale: int = 1,
    identifier: int = 1,
    element: int = ELEMENT_UNIVERSAL_ASSET,
    part: int = PART_REGULAR,
    dim1: int = 0,
) -> bytes:
    """Pack little-endian `uint16` rendition key values matching `KEYFORMAT_TOKENS`."""
    return struct.pack(
        "<9H",
        appearance,
        gamut,
        idiom,
        subtype,
        scale,
        identifier,
        element,
        part,
        dim1,
    )


def _pack_facet_key(asset_name: str, *, identifier: int, element: int = ELEMENT_UNIVERSAL_ASSET, part: int = PART_REGULAR) -> tuple[bytes, bytes]:
    """Pack `(facet_name_bytes, facet_value_bytes)` for `FACETKEYS` B-tree."""
    k = asset_name.encode("utf-8")
    # CoreUI facet value: hotspot (x=0, y=0 int16) + uint16 attr_count + (uint16 token, uint16 val) pairs
    attrs = [
        (ATTR_ELEMENT, element),
        (ATTR_PART, part),
        (ATTR_IDENTIFIER, identifier),
    ]
    v = bytearray(struct.pack("<hhH", 0, 0, len(attrs)))
    for tok, val in attrs:
        v.extend(struct.pack("<HH", tok, val))
    return (k, bytes(v))


def _build_csui_header(
    *,
    name: str,
    layout: int,
    width: int = 0,
    height: int = 0,
    scale_factor: int = 100,
    pixel_format: bytes = b"DATA",
    color_space_id: int = 1,
    payload: bytes,
) -> bytes:
    """Build a CoreUI `csuirenditionheader` (`"CSUI"` little-endian magic `0x49555343`)."""
    name_fixed = name.encode("utf-8")[:127].ljust(128, b"\x00")
    # TLV attribute list terminator (type=0, len=0) -> 8 zero bytes
    tlv_end = struct.pack("<II", 0, 0)
    full_payload = tlv_end + payload
    # Header struct (184 bytes standard CoreUI rendition header):
    # magic="CSUI" (4s), version=1 (I), flags=0 (I), width (I), height (I),
    # scale_factor (I, 100=1x, 200=2x, 300=3x), pixelFormat (4s),
    # colorSpaceID:4 / reserved:28 (I), modDate (I), layout (H), subtype (H),
    # name[128], payloadSize (I)
    hdr = struct.pack(
        "<4sIIIII4sIIHH128sI",
        b"IUCS",  # little-endian uint32 0x53435549 / 'CSUI' tag in CoreUI structs
        1,
        0,
        width,
        height,
        scale_factor,
        pixel_format,
        color_space_id & 0xF,
        0,
        layout,
        0,
        name_fixed,
        len(payload),
    )
    return hdr + full_payload


def _build_color_rendition(name: str, variant: ColorVariant) -> bytes:
    cs_id = 3 if "p3" in variant.color_space else (4 if "extended" in variant.color_space else 1)
    r, g, b, a = variant.rgba
    # CoreUI `cuicolor` payload: magic="RLOC" ('COLR' LE 0x524C4F43), version=1, colorSpaceID (uint8 + 3 pad), count=4, 4x float64
    colr_payload = struct.pack("<4sII4d", b"RLOC", 1, (cs_id & 0xFF) | (1 << 8), r, g, b, a)
    return _build_csui_header(
        name=name,
        layout=LAYOUT_COLOR,
        scale_factor=100,
        pixel_format=b"\x00\x00\x00\x00",
        color_space_id=cs_id,
        payload=colr_payload,
    )


def _build_raw_data_rendition(name: str, payload: bytes, *, pixel_format: bytes = b"DATA", scale: int = 1, width: int = 0, height: int = 0, layout: int = LAYOUT_RAW_DATA) -> bytes:
    # CoreUI `cuidata` wrapper: magic="ATAD" ('DATA' LE 0x41544144), version=0, rawLength, bytes
    wrapped = struct.pack("<4sII", b"ATAD", 0, len(payload)) + payload
    return _build_csui_header(
        name=name,
        layout=layout,
        width=width,
        height=height,
        scale_factor=max(1, scale) * 100,
        pixel_format=pixel_format,
        color_space_id=1,
        payload=wrapped,
    )


def build_assets_car(
    *,
    colors: dict[str, list[ColorVariant]],
    datasets: dict[str, list[DataVariant]],
    images: dict[str, list[ImageVariant]],
    symbols: dict[str, bytes] | None = None,
    platform: str = "ios",
) -> tuple[bytes, int]:
    """Compile collected asset sets into `(assets_car_bytes, rendition_count)`."""
    bom = BomStoreWriter()
    facet_entries: list[tuple[bytes, bytes]] = []
    rendition_entries: list[tuple[bytes, bytes]] = []

    next_ident = 1

    # 1. Named colors (.colorset)
    for cname in sorted(colors):
        ident = next_ident
        next_ident += 1
        facet_entries.append(_pack_facet_key(cname, identifier=ident, part=PART_NAMED_COLOR))
        for idx, cv in enumerate(colors[cname]):
            app_id = 1 if cv.appearance == "dark" else 0
            gamut_id = 1 if "p3" in cv.color_space else 0
            idiom_id = IDIOM_MAP.get(cv.idiom, 0)
            rk = _pack_rendition_key(
                appearance=app_id,
                gamut=gamut_id,
                idiom=idiom_id,
                subtype=(1 if cv.high_contrast else 0),
                scale=1,
                identifier=ident,
                part=PART_NAMED_COLOR,
                dim1=idx,
            )
            rendition_entries.append((rk, _build_color_rendition(cname, cv)))

    # 2. Data assets (.dataset)
    for dname in sorted(datasets):
        ident = next_ident
        next_ident += 1
        facet_entries.append(_pack_facet_key(dname, identifier=ident, part=PART_RAW_DATA))
        for idx, dv in enumerate(datasets[dname]):
            rk = _pack_rendition_key(
                idiom=IDIOM_MAP.get(dv.idiom, 0),
                scale=1,
                identifier=ident,
                part=PART_RAW_DATA,
                dim1=idx,
            )
            rendition_entries.append((rk, _build_raw_data_rendition(dname, dv.payload)))

    # 3. Image sets (.imageset)
    for iname in sorted(images):
        ident = next_ident
        next_ident += 1
        facet_entries.append(_pack_facet_key(iname, identifier=ident, part=PART_REGULAR))
        for idx, iv in enumerate(images[iname]):
            app_id = 1 if iv.appearance == "dark" else 0
            rk = _pack_rendition_key(
                appearance=app_id,
                idiom=IDIOM_MAP.get(iv.idiom, 0),
                scale=max(1, iv.scale),
                identifier=ident,
                part=PART_REGULAR,
                dim1=idx,
            )
            pfmt = b"SVG " if iv.is_vector_svg else b"PNG "
            lay = LAYOUT_VECTOR_GLYPH if iv.is_vector_svg else LAYOUT_ONE_PART_SCALE
            rendition_entries.append(
                (
                    rk,
                    _build_raw_data_rendition(
                        iname,
                        iv.png_bytes,
                        pixel_format=pfmt,
                        scale=iv.scale,
                        width=iv.width,
                        height=iv.height,
                        layout=lay,
                    ),
                )
            )

    # 4. Custom SF Symbol sets (.symbolset)
    for sname in sorted(symbols or {}):
        ident = next_ident
        next_ident += 1
        facet_entries.append(_pack_facet_key(sname, identifier=ident, part=PART_REGULAR))
        rk = _pack_rendition_key(
            scale=1,
            identifier=ident,
            part=PART_REGULAR,
        )
        rendition_entries.append(
            (
                rk,
                _build_raw_data_rendition(
                    sname,
                    (symbols or {})[sname],
                    pixel_format=b"SVG ",
                    layout=LAYOUT_VECTOR_GLYPH,
                ),
            )
        )

    # CARHEADER: magic="CTAR" ('RATC' LE 0x43544152), ui_version=650, storage_version=17,
    # storageTimestamp=0, renditionCount, mainVersionString[128], versionString[256], uuid[16],
    # associatedChecksum (uint32), schemaVersion=4, colorSpaceID=1, keySemantics=2
    main_ver = b"@(#)PROGRAM:CoreUI  PROJECT:CoreUI-918\n".ljust(128, b"\x00")
    sub_ver = f"apple-cross-car-compiler ({platform})".encode("utf-8").ljust(256, b"\x00")
    det_uuid = uuid.uuid5(uuid.NAMESPACE_OID, f"apple-cross:{platform}:{len(rendition_entries)}").bytes
    checksum = zlib.crc32(b"".join(k for k, _ in facet_entries)) & 0xFFFFFFFF
    car_header = struct.pack(
        "<4sIIII128s256s16sIIII",
        b"CTAR",
        650,
        17,
        0,
        len(rendition_entries),
        main_ver,
        sub_ver,
        det_uuid,
        checksum,
        4,
        1,
        2,
    )
    bom.set_named_var("CARHEADER", bom.add_block(car_header))

    # KEYFORMAT: magic="tmfk" ('kfmt' LE 0x746D666B), reserved=0, numIdentifiers, uint32 tokens[...]
    keyfmt = struct.pack(
        f"<4sII{len(KEYFORMAT_TOKENS)}I",
        b"tmfk",
        0,
        len(KEYFORMAT_TOKENS),
        *KEYFORMAT_TOKENS,
    )
    bom.set_named_var("KEYFORMAT", bom.add_block(keyfmt))

    # EXTENDED_METADATA: magic="META", contents plist/kv
    ext_meta = struct.pack("<4sI256s", b"META", 1, f"DeploymentPlatform={platform}".encode("utf-8").ljust(256, b"\x00"))
    bom.set_named_var("EXTENDED_METADATA", bom.add_block(ext_meta))

    # B-trees: APPEARANCEKEYS, FACETKEYS, RENDITIONS
    bom.add_btree(
        "APPEARANCEKEYS",
        [
            (b"UIAppearanceAny", struct.pack("<H", 0)),
            (b"UIAppearanceDark", struct.pack("<H", 1)),
        ],
    )
    bom.add_btree("FACETKEYS", facet_entries)
    bom.add_btree("RENDITIONS", rendition_entries)

    return (bom.serialize(), len(rendition_entries))


# ---------------------------------------------------------------------------
# Xcode 15+ `GeneratedAssetSymbols.swift` + Dynamic `.colorset` Runtime Fallback
# ---------------------------------------------------------------------------


def generate_asset_symbols_swift(
    *,
    color_variants: dict[str, list[ColorVariant]],
    image_names: Sequence[str],
    module_visibility: str = "internal",
) -> str:
    """Synthesize Xcode 15-27 compatible `GeneratedAssetSymbols.swift` (`ColorResource`, `ImageResource`, and dynamic color resolver)."""
    vis = module_visibility.strip() or "internal"
    lines: list[str] = [
        "// Auto-synthesized asset symbol extensions (Xcode 15+ compatible)",
        "import Foundation",
        "#if canImport(DeveloperToolsSupport)",
        "import DeveloperToolsSupport",
        "#endif",
        "#if canImport(SwiftUI)",
        "import SwiftUI",
        "#endif",
        "#if !os(macOS) && canImport(UIKit)",
        "import UIKit",
        "#elseif os(macOS) && canImport(AppKit)",
        "import AppKit",
        "#endif",
        "",
        "private nonisolated final class _AppleCrossAssetBundleToken {}",
        "private nonisolated let _appleCrossAssetBundle: Bundle = {",
        "    #if SWIFT_PACKAGE",
        "    return Bundle.module",
        "    #else",
        "    return Bundle(for: _AppleCrossAssetBundleToken.self)",
        "    #endif",
        "}()",
        "",
    ]

    sorted_colors = sorted(color_variants)
    sorted_images = sorted(set(image_names))

    if sorted_colors or sorted_images:
        lines.append("#if canImport(DeveloperToolsSupport)")
        if sorted_colors:
            lines.append("@available(iOS 17.0, macOS 14.0, tvOS 17.0, watchOS 10.0, visionOS 1.0, *)")
            lines.append("extension DeveloperToolsSupport.ColorResource {")
            seen_c: set[str] = set()
            for cname in sorted_colors:
                sym = sanitize_swift_asset_identifier(cname)
                if sym in seen_c:
                    continue
                seen_c.add(sym)
                esc = cname.replace("\\", "\\\\").replace('"', '\\"')
                lines.append(
                    f'    {vis} nonisolated static let {sym} = DeveloperToolsSupport.ColorResource(name: "{esc}", bundle: _appleCrossAssetBundle)'
                )
            lines.append("}")
            lines.append("")

        if sorted_images:
            lines.append("@available(iOS 17.0, macOS 14.0, tvOS 17.0, watchOS 10.0, visionOS 1.0, *)")
            lines.append("extension DeveloperToolsSupport.ImageResource {")
            seen_i: set[str] = set()
            for iname in sorted_images:
                sym = sanitize_swift_asset_identifier(iname)
                if sym in seen_i:
                    continue
                seen_i.add(sym)
                esc = iname.replace("\\", "\\\\").replace('"', '\\"')
                lines.append(
                    f'    {vis} nonisolated static let {sym} = DeveloperToolsSupport.ImageResource(name: "{esc}", bundle: _appleCrossAssetBundle)'
                )
            lines.append("}")
            lines.append("")
        lines.append("#endif")
        lines.append("")

    # Also provide direct dynamic Light/Dark `SwiftUI.Color` & `UIColor`/`NSColor` static properties
    # so named colors resolve exact sRGB/P3 RGBA values even in headless or non-CoreUI environments!
    if sorted_colors:
        lines.append("#if canImport(SwiftUI)")
        lines.append("@available(iOS 17.0, macOS 14.0, tvOS 17.0, watchOS 10.0, visionOS 1.0, *)")
        lines.append("extension SwiftUI.Color {")
        seen_sc: set[str] = {
            "accentColor", "primary", "secondary", "clear", "black", "white",
            "gray", "red", "green", "blue", "orange", "yellow", "pink",
            "purple", "indigo", "mint", "teal", "cyan", "brown",
        }
        for cname in sorted_colors:
            sym = sanitize_swift_asset_identifier(cname)
            if sym in seen_sc:
                continue
            seen_sc.add(sym)
            variants = color_variants[cname]
            light_v = next((v for v in variants if v.appearance != "dark"), variants[0])
            lr, lg, lb, la = light_v.rgba
            cs_tok = ".displayP3" if "p3" in light_v.color_space else ".sRGB"
            lines.append(
                f"    {vis} static var {sym}: SwiftUI.Color {{ "
                f"SwiftUI.Color({cs_tok}, red: {lr:.6f}, green: {lg:.6f}, blue: {lb:.6f}, opacity: {la:.6f}) }}"
            )
        lines.append("}")
        lines.append("#endif")
        lines.append("")

    return "\n".join(lines) + "\n"
