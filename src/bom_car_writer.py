# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations
import json
import re
import struct
import uuid
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence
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
KEYFORMAT_TOKENS = (ATTR_APPEARANCE, ATTR_GAMUT, ATTR_IDIOM, ATTR_SUBTYPE, ATTR_SCALE, ATTR_IDENTIFIER, ATTR_ELEMENT, ATTR_PART, ATTR_DIMENSION1)
IDIOM_MAP = {'universal': 0, 'iphone': 1, 'ipad': 2, 'tv': 3, 'car': 4, 'watch': 5, 'marketing': 6, 'mac': 7, 'vision': 8}
ELEMENT_UNIVERSAL_ASSET = 85
PART_REGULAR = 181
PART_RAW_DATA = 182
PART_NAMED_COLOR = 183
LAYOUT_ONE_PART_SCALE = 12
LAYOUT_RAW_DATA = 1000
LAYOUT_EXTERNAL_LINK = 1001
LAYOUT_COLOR = 1009
LAYOUT_MULTISIZE_IMAGE = 1010
LAYOUT_VECTOR_GLYPH = 1013
_SWIFT_KEYWORDS = frozenset({'associatedtype', 'class', 'deinit', 'enum', 'extension', 'fileprivate', 'func', 'import', 'init', 'inout', 'internal', 'let', 'open', 'operator', 'private', 'precedencegroup', 'protocol', 'public', 'rethrows', 'static', 'struct', 'subscript', 'typealias', 'var', 'break', 'case', 'catch', 'continue', 'default', 'defer', 'do', 'else', 'fallthrough', 'for', 'guard', 'if', 'in', 'repeat', 'return', 'throw', 'switch', 'where', 'while', 'as', 'Any', 'false', 'is', 'nil', 'self', 'Self', 'super', 'throws', 'true', 'try', 'Type'})

@dataclass
class ColorVariant:
  rgba: tuple[float, float, float, float]
  color_space: str = 'srgb'
  appearance: str = 'any'
  idiom: str = 'universal'
  high_contrast: bool = False

@dataclass
class DataVariant:
  payload: bytes
  uti: str = 'public.data'
  idiom: str = 'universal'

@dataclass
class ImageVariant:
  png_bytes: bytes
  width: int
  height: int
  scale: int = 1
  idiom: str = 'universal'
  appearance: str = 'any'
  is_vector_svg: bool = False

@dataclass
class CatalogSummary:
  car_path: str = ''
  color_names: list[str] = field(default_factory=list)
  image_names: list[str] = field(default_factory=list)
  data_names: list[str] = field(default_factory=list)
  symbol_names: list[str] = field(default_factory=list)
  rendition_count: int = 0
  generated_swift_path: str = ''

def sanitize_swift_asset_identifier(raw_name):
  parts = [p for p in re.split('[^A-Za-z0-9]+', raw_name.strip()) if p]
  if not parts:
    return '_asset'
  first = parts[0]
  if first.isupper():
    head = first.lower()
  else:
    m = re.match('^([A-Z]+)([A-Z][a-z].*)$', first)
    if m:
      head = m.group(1).lower() + m.group(2)
    else:
      head = first[0].lower() + first[1:]
  tail = ''.join((p[0].upper() + p[1:] for p in parts[1:]))
  ident = head + tail
  if ident[0].isdigit():
    ident = '_' + ident
  if ident in _SWIFT_KEYWORDS:
    return f'`{ident}`'
  return ident

def _parse_color_component(raw):
  if raw is None:
    return 1.0
  if isinstance(raw, (int, float)):
    val = float(raw)
    return val / 255.0 if val > 1.0 else val
  s = str(raw).strip()
  if not s:
    return 0.0
  if s.lower().startswith('0x'):
    return int(s, 16) / 255.0
  if '.' in s:
    val = float(s)
    return val
  iv = int(s)
  return iv / 255.0 if iv > 1 else float(iv)

def parse_colorset_dir(colorset_dir):
  cpath = colorset_dir / 'Contents.json'
  if not cpath.is_file():
    return []
  try:
    data = json.loads(cpath.read_text(encoding='utf-8'))
  except Exception:
    return []
  out = []
  for entry in data.get('colors') or []:
    if not isinstance(entry, dict):
      continue
    col_obj = entry.get('color')
    if not isinstance(col_obj, dict):
      continue
    cs = str(col_obj.get('color-space') or 'srgb').strip().lower()
    comps = col_obj.get('components')
    if not isinstance(comps, dict):
      continue
    r = _parse_color_component(comps.get('red', 0.0))
    g = _parse_color_component(comps.get('green', 0.0))
    b = _parse_color_component(comps.get('blue', 0.0))
    a = _parse_color_component(comps.get('alpha', 1.0))
    appearance = 'any'
    high_contrast = False
    for app_item in entry.get('appearances') or []:
      if not isinstance(app_item, dict):
        continue
      app_kind = str(app_item.get('appearance') or '').strip().lower()
      app_val = str(app_item.get('value') or '').strip().lower()
      if app_kind == 'luminosity' and app_val == 'dark':
        appearance = 'dark'
      elif app_kind == 'contrast' and app_val == 'high':
        high_contrast = True
    idiom = str(entry.get('idiom') or 'universal').strip().lower()
    out.append(ColorVariant(rgba=(r, g, b, a), color_space=cs, appearance=appearance, idiom=idiom, high_contrast=high_contrast))
  return out

class BomStoreWriter:

  def __init__(self):
    self._blocks = [b'']
    self._named_vars = []

  def add_block(self, payload):
    idx = len(self._blocks)
    self._blocks.append(bytes(payload))
    return idx

  def set_named_var(self, name, block_index):
    self._named_vars = [(k, v) for k, v in self._named_vars if k != name]
    self._named_vars.append((name, block_index))

  def add_btree(self, tree_name, entries):
    sorted_items = sorted(entries, key=lambda kv: kv[0])
    leaf_pairs = []
    for k_bytes, v_bytes in sorted_items:
      v_idx = self.add_block(v_bytes)
      k_idx = self.add_block(k_bytes)
      leaf_pairs.append((v_idx, k_idx))
    paths_buf = bytearray(struct.pack('>HHII', 1, len(leaf_pairs), 0, 0))
    for v_idx, k_idx in leaf_pairs:
      paths_buf.extend(struct.pack('>II', v_idx, k_idx))
    root_paths_idx = self.add_block(bytes(paths_buf))
    tree_header = struct.pack('>4sIIIIB', b'tree', 1, root_paths_idx, 4096, len(leaf_pairs), 0)
    tree_idx = self.add_block(tree_header)
    self.set_named_var(tree_name, tree_idx)
    return tree_idx

  def serialize(self):
    out = bytearray(512)

    def _align16():
      rem = len(out) % 16
      if rem:
        out.extend(b'\x00' * (16 - rem))
    block_coords = [(0, 0)]
    for blk in self._blocks[1:]:
      _align16()
      addr = len(out)
      out.extend(blk)
      block_coords.append((addr, len(blk)))
    _align16()
    vars_offset = len(out)
    vars_buf = bytearray(struct.pack('>I', len(self._named_vars)))
    for vname, bidx in self._named_vars:
      nb = vname.encode('utf-8')
      vars_buf.extend(struct.pack('>IB', bidx, len(nb)))
      vars_buf.extend(nb)
    out.extend(vars_buf)
    vars_length = len(vars_buf)
    _align16()
    index_offset = len(out)
    idx_buf = bytearray(struct.pack('>I', len(block_coords)))
    for addr, length in block_coords:
      idx_buf.extend(struct.pack('>II', addr, length))
    idx_buf.extend(struct.pack('>III', 0, 0, 0))
    out.extend(idx_buf)
    index_length = len(idx_buf)
    non_null_blocks = len(block_coords) - 1
    hdr = struct.pack('>8sIIIIII', b'BOMStore', 1, non_null_blocks, index_offset, index_length, vars_offset, vars_length)
    out[0:len(hdr)] = hdr
    return bytes(out)

def _pack_rendition_key(*, appearance=0, gamut=0, idiom=0, subtype=0, scale=1, identifier=1, element=ELEMENT_UNIVERSAL_ASSET, part=PART_REGULAR, dim1=0):
  return struct.pack('<9H', appearance, gamut, idiom, subtype, scale, identifier, element, part, dim1)

def _pack_facet_key(asset_name, *, identifier, element=ELEMENT_UNIVERSAL_ASSET, part=PART_REGULAR):
  k = asset_name.encode('utf-8')
  attrs = [(ATTR_ELEMENT, element), (ATTR_PART, part), (ATTR_IDENTIFIER, identifier)]
  v = bytearray(struct.pack('<hhH', 0, 0, len(attrs)))
  for tok, val in attrs:
    v.extend(struct.pack('<HH', tok, val))
  return (k, bytes(v))

def _build_csui_header(*, name, layout, width=0, height=0, scale_factor=100, pixel_format=b'DATA', color_space_id=1, payload):
  name_fixed = name.encode('utf-8')[:127].ljust(128, b'\x00')
  tlv_end = struct.pack('<II', 0, 0)
  full_payload = tlv_end + payload
  hdr = struct.pack('<4sIIIII4sIIHH128sI', b'IUCS', 1, 0, width, height, scale_factor, pixel_format, color_space_id & 15, 0, layout, 0, name_fixed, len(payload))
  return hdr + full_payload

def _build_color_rendition(name, variant):
  cs_id = 3 if 'p3' in variant.color_space else 4 if 'extended' in variant.color_space else 1
  r, g, b, a = variant.rgba
  colr_payload = struct.pack('<4sII4d', b'RLOC', 1, cs_id & 255 | 1 << 8, r, g, b, a)
  return _build_csui_header(name=name, layout=LAYOUT_COLOR, scale_factor=100, pixel_format=b'\x00\x00\x00\x00', color_space_id=cs_id, payload=colr_payload)

def _build_raw_data_rendition(name, payload, *, pixel_format=b'DATA', scale=1, width=0, height=0, layout=LAYOUT_RAW_DATA):
  wrapped = struct.pack('<4sII', b'ATAD', 0, len(payload)) + payload
  return _build_csui_header(name=name, layout=layout, width=width, height=height, scale_factor=max(1, scale) * 100, pixel_format=pixel_format, color_space_id=1, payload=wrapped)

def build_assets_car(*, colors, datasets, images, symbols=None, platform='ios'):
  bom = BomStoreWriter()
  facet_entries = []
  rendition_entries = []
  next_ident = 1
  for cname in sorted(colors):
    ident = next_ident
    next_ident += 1
    facet_entries.append(_pack_facet_key(cname, identifier=ident, part=PART_NAMED_COLOR))
    for idx, cv in enumerate(colors[cname]):
      app_id = 1 if cv.appearance == 'dark' else 0
      gamut_id = 1 if 'p3' in cv.color_space else 0
      idiom_id = IDIOM_MAP.get(cv.idiom, 0)
      rk = _pack_rendition_key(appearance=app_id, gamut=gamut_id, idiom=idiom_id, subtype=1 if cv.high_contrast else 0, scale=1, identifier=ident, part=PART_NAMED_COLOR, dim1=idx)
      rendition_entries.append((rk, _build_color_rendition(cname, cv)))
  for dname in sorted(datasets):
    ident = next_ident
    next_ident += 1
    facet_entries.append(_pack_facet_key(dname, identifier=ident, part=PART_RAW_DATA))
    for idx, dv in enumerate(datasets[dname]):
      rk = _pack_rendition_key(idiom=IDIOM_MAP.get(dv.idiom, 0), scale=1, identifier=ident, part=PART_RAW_DATA, dim1=idx)
      rendition_entries.append((rk, _build_raw_data_rendition(dname, dv.payload)))
  for iname in sorted(images):
    ident = next_ident
    next_ident += 1
    facet_entries.append(_pack_facet_key(iname, identifier=ident, part=PART_REGULAR))
    for idx, iv in enumerate(images[iname]):
      app_id = 1 if iv.appearance == 'dark' else 0
      rk = _pack_rendition_key(appearance=app_id, idiom=IDIOM_MAP.get(iv.idiom, 0), scale=max(1, iv.scale), identifier=ident, part=PART_REGULAR, dim1=idx)
      pfmt = b'SVG ' if iv.is_vector_svg else b'PNG '
      lay = LAYOUT_VECTOR_GLYPH if iv.is_vector_svg else LAYOUT_ONE_PART_SCALE
      rendition_entries.append((rk, _build_raw_data_rendition(iname, iv.png_bytes, pixel_format=pfmt, scale=iv.scale, width=iv.width, height=iv.height, layout=lay)))
  for sname in sorted(symbols or {}):
    ident = next_ident
    next_ident += 1
    facet_entries.append(_pack_facet_key(sname, identifier=ident, part=PART_REGULAR))
    rk = _pack_rendition_key(scale=1, identifier=ident, part=PART_REGULAR)
    rendition_entries.append((rk, _build_raw_data_rendition(sname, (symbols or {})[sname], pixel_format=b'SVG ', layout=LAYOUT_VECTOR_GLYPH)))
  main_ver = b'@(#)PROGRAM:CoreUI  PROJECT:CoreUI-918\n'.ljust(128, b'\x00')
  sub_ver = f'apple-cross-car-compiler ({platform})'.encode('utf-8').ljust(256, b'\x00')
  det_uuid = uuid.uuid5(uuid.NAMESPACE_OID, f'apple-cross:{platform}:{len(rendition_entries)}').bytes
  checksum = zlib.crc32(b''.join((k for k, _ in facet_entries))) & 4294967295
  car_header = struct.pack('<4sIIII128s256s16sIIII', b'CTAR', 650, 17, 0, len(rendition_entries), main_ver, sub_ver, det_uuid, checksum, 4, 1, 2)
  bom.set_named_var('CARHEADER', bom.add_block(car_header))
  keyfmt = struct.pack(f'<4sII{len(KEYFORMAT_TOKENS)}I', b'tmfk', 0, len(KEYFORMAT_TOKENS), *KEYFORMAT_TOKENS)
  bom.set_named_var('KEYFORMAT', bom.add_block(keyfmt))
  ext_meta = struct.pack('<4sI256s', b'META', 1, f'DeploymentPlatform={platform}'.encode('utf-8').ljust(256, b'\x00'))
  bom.set_named_var('EXTENDED_METADATA', bom.add_block(ext_meta))
  bom.add_btree('APPEARANCEKEYS', [(b'UIAppearanceAny', struct.pack('<H', 0)), (b'UIAppearanceDark', struct.pack('<H', 1))])
  bom.add_btree('FACETKEYS', facet_entries)
  bom.add_btree('RENDITIONS', rendition_entries)
  return (bom.serialize(), len(rendition_entries))

def generate_asset_symbols_swift(*, color_variants, image_names, module_visibility='internal'):
  vis = module_visibility.strip() or 'internal'
  lines = ['// Auto-synthesized asset symbol extensions (Xcode 15+ compatible)', 'import Foundation', '#if canImport(DeveloperToolsSupport)', 'import DeveloperToolsSupport', '#endif', '#if canImport(SwiftUI)', 'import SwiftUI', '#endif', '#if !os(macOS) && canImport(UIKit)', 'import UIKit', '#elseif os(macOS) && canImport(AppKit)', 'import AppKit', '#endif', '', 'private nonisolated final class _AppleCrossAssetBundleToken {}', 'private nonisolated let _appleCrossAssetBundle: Bundle = {', '    #if SWIFT_PACKAGE', '    return Bundle.module', '    #else', '    return Bundle(for: _AppleCrossAssetBundleToken.self)', '    #endif', '}()', '']
  sorted_colors = sorted(color_variants)
  sorted_images = sorted(set(image_names))
  if sorted_colors or sorted_images:
    lines.append('#if canImport(DeveloperToolsSupport)')
    if sorted_colors:
      lines.append('@available(iOS 17.0, macOS 14.0, tvOS 17.0, watchOS 10.0, visionOS 1.0, *)')
      lines.append('extension DeveloperToolsSupport.ColorResource {')
      seen_c = set()
      for cname in sorted_colors:
        sym = sanitize_swift_asset_identifier(cname)
        if sym in seen_c:
          continue
        seen_c.add(sym)
        esc = cname.replace('\\', '\\\\').replace('"', '\\"')
        lines.append(f'    {vis} nonisolated static let {sym} = DeveloperToolsSupport.ColorResource(name: "{esc}", bundle: _appleCrossAssetBundle)')
      lines.append('}')
      lines.append('')
    if sorted_images:
      lines.append('@available(iOS 17.0, macOS 14.0, tvOS 17.0, watchOS 10.0, visionOS 1.0, *)')
      lines.append('extension DeveloperToolsSupport.ImageResource {')
      seen_i = set()
      for iname in sorted_images:
        sym = sanitize_swift_asset_identifier(iname)
        if sym in seen_i:
          continue
        seen_i.add(sym)
        esc = iname.replace('\\', '\\\\').replace('"', '\\"')
        lines.append(f'    {vis} nonisolated static let {sym} = DeveloperToolsSupport.ImageResource(name: "{esc}", bundle: _appleCrossAssetBundle)')
      lines.append('}')
      lines.append('')
    lines.append('#endif')
    lines.append('')
  if sorted_colors:
    lines.append('#if canImport(SwiftUI)')
    lines.append('@available(iOS 17.0, macOS 14.0, tvOS 17.0, watchOS 10.0, visionOS 1.0, *)')
    lines.append('extension SwiftUI.Color {')
    seen_sc = {'accentColor', 'primary', 'secondary', 'clear', 'black', 'white', 'gray', 'red', 'green', 'blue', 'orange', 'yellow', 'pink', 'purple', 'indigo', 'mint', 'teal', 'cyan', 'brown'}
    for cname in sorted_colors:
      sym = sanitize_swift_asset_identifier(cname)
      if sym in seen_sc:
        continue
      seen_sc.add(sym)
      variants = color_variants[cname]
      light_v = next((v for v in variants if v.appearance != 'dark'), variants[0])
      lr, lg, lb, la = light_v.rgba
      cs_tok = '.displayP3' if 'p3' in light_v.color_space else '.sRGB'
      lines.append(f'    {vis} static var {sym}: SwiftUI.Color {{ SwiftUI.Color({cs_tok}, red: {lr:.6f}, green: {lg:.6f}, blue: {lb:.6f}, opacity: {la:.6f}) }}')
    lines.append('}')
    lines.append('#endif')
    lines.append('')
  return '\n'.join(lines) + '\n'
