# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations
from src.rust_core import get_rust_template as _ac_get_tpl
import json
import shutil
import struct
from pathlib import Path
from typing import Any
from src.icns_gen import generate_icns
_PNG_MAGIC = b'\x89PNG\r\n\x1a\n'

def _svg_dimensions(svg_bytes, default=(64, 64)):
  import re as _re
  head = svg_bytes[:8192].decode('utf-8', errors='ignore')
  svg_m = _re.search('<svg\\b([^>]*)>', head, flags=_re.IGNORECASE | _re.DOTALL)
  if not svg_m:
    return default
  attrs = svg_m.group(1)

  def _num(attr):
    m = _re.search(f"""\\b{attr}\\s*=\\s*["\\']\\s*([0-9]+(?:\\.[0-9]+)?)(?:px|pt)?\\s*["\\']""", attrs, flags=_re.IGNORECASE)
    return float(m.group(1)) if m else None
  w_val = _num('width')
  h_val = _num('height')
  if w_val and h_val and (w_val > 0) and (h_val > 0):
    return (max(1, int(round(w_val))), max(1, int(round(h_val))))
  vb_m = _re.search(_ac_get_tpl('tpl_317'), attrs, flags=_re.IGNORECASE)
  if vb_m:
    vw = float(vb_m.group(1))
    vh = float(vb_m.group(2))
    if vw > 0 and vh > 0:
      return (max(1, int(round(vw))), max(1, int(round(vh))))
  return default

def _png_dimensions(path):
  try:
    raw = path.read_bytes()
  except OSError:
    return (0, 0)
  if len(raw) >= 24 and raw[:8] == _PNG_MAGIC:
    return struct.unpack_from('>II', raw, 16)
  if path.suffix.lower() == '.svg' or b'<svg' in raw[:1024].lower():
    return _svg_dimensions(raw)
  try:
    from PIL import Image
    with Image.open(path) as img:
      return (int(img.size[0]), int(img.size[1]))
  except Exception:
    return (0, 0)

def _resize_or_copy_png(src, dst, size):
  dst.parent.mkdir(parents=True, exist_ok=True)
  if src.suffix.lower() == '.svg':
    _write_solid_rgba_png(dst, 3, 102, 214, 255, size=max(16, size))
    return
  try:
    from PIL import Image
    resample = getattr(getattr(Image, 'Resampling', Image), 'LANCZOS')
    with Image.open(src) as img:
      rgba = img.convert('RGBA')
      out_img = rgba if rgba.size == (size, size) else rgba.resize((size, size), resample=resample)
      out_img.save(dst, format='PNG')
      return
  except Exception:
    pass
  try:
    raw = src.read_bytes()
    if raw[:8] == _PNG_MAGIC:
      sw, sh, sbuf = _stdlib_decode_png_rgba(raw)
      if (sw, sh) != (size, size):
        dst.write_bytes(_stdlib_encode_png_rgba(size, size, _stdlib_resize_rgba(sw, sh, sbuf, size)))
        return
  except Exception:
    pass
  shutil.copy2(src, dst)

def _compile_appiconset(appicon_dir, resources_out, *, platform, icon_out_dir=None, app_icon_name=''):
  from src.bom_car_writer import ImageVariant
  contents_path = appicon_dir / 'Contents.json'
  if not contents_path.is_file():
    return {}
  try:
    contents = json.loads(contents_path.read_text(encoding='utf-8'))
  except Exception:
    return {}
  images = contents.get('images')
  if not isinstance(images, list):
    return {}
  plat = platform.strip().lower()
  icon_stem = app_icon_name.strip() or appicon_dir.stem or 'AppIcon'
  best_path = None
  best_score = (-1, -1, -1)
  car_variants = []
  for entry in images:
    if not isinstance(entry, dict):
      continue
    fname = str(entry.get('filename') or '').strip()
    if not fname:
      continue
    cand = appicon_dir / fname
    if not cand.is_file():
      continue
    fbytes = cand.read_bytes()
    w, h = _png_dimensions(cand)
    sc_str = str(entry.get('scale') or '1x').lower().rstrip('x')
    sc = int(sc_str) if sc_str.isdigit() else 1
    app_mode = 'any'
    for ap in entry.get('appearances') or []:
      if isinstance(ap, dict) and str(ap.get('value') or '').lower() == 'dark':
        app_mode = 'dark'
    idiom = str(entry.get('idiom') or ('mac' if plat == 'macos' else 'universal')).lower()
    car_variants.append(ImageVariant(png_bytes=fbytes, width=max(1, w), height=max(1, h), scale=max(1, sc), idiom=idiom, appearance=app_mode, is_vector_svg=fname.lower().endswith('.svg')))
    is_any = 1 if app_mode == 'any' else 0
    is_1024 = 1 if w == 1024 and h == 1024 else 0
    score = (is_any, is_1024, max(w, h))
    if score > best_score:
      best_score = score
      best_path = cand
  if best_path is None:
    return {}
  if plat == 'macos':
    out_dir = icon_out_dir or resources_out
    out_dir.mkdir(parents=True, exist_ok=True)
    icns_path = out_dir / f'{icon_stem}.icns'
    generate_icns(best_path, icns_path)
    return {'icon_path': str(icns_path), 'icon_name': icon_stem, 'car_variants': car_variants, 'plist_keys': {'CFBundleIconFile': icon_stem, 'CFBundleIconName': icon_stem}}
  resources_out.mkdir(parents=True, exist_ok=True)
  main_icon = resources_out / 'AppIcon.png'
  if best_path.read_bytes()[:8] == _PNG_MAGIC:
    shutil.copy2(best_path, main_icon)
  else:
    _resize_or_copy_png(best_path, main_icon, max(best_score[2], 120))
  for fname, px in (('AppIcon60x60@2x.png', 120), ('AppIcon60x60@3x.png', 180), ('AppIcon76x76@2x~ipad.png', 152)):
    _resize_or_copy_png(best_path, resources_out / fname, px)
  icon_files = ['AppIcon.png', 'AppIcon60x60@2x.png', 'AppIcon60x60@3x.png', 'AppIcon76x76@2x~ipad.png']
  return {'icon_path': str(main_icon), 'icon_name': icon_stem, 'car_variants': car_variants, 'plist_keys': {'CFBundleIconFile': 'AppIcon.png', 'CFBundleIconName': icon_stem, 'CFBundleIconFiles': icon_files, 'CFBundleIcons': {'CFBundlePrimaryIcon': {'CFBundleIconFiles': icon_files, 'CFBundleIconName': icon_stem, 'UIPrerenderedIcon': False}}}}

def _compile_imageset(imageset_dir, resources_out):
  contents_path = imageset_dir / 'Contents.json'
  if not contents_path.is_file():
    return 0
  try:
    contents = json.loads(contents_path.read_text(encoding='utf-8'))
  except Exception:
    return 0
  images = contents.get('images')
  if not isinstance(images, list):
    return 0
  name = imageset_dir.stem
  copied = 0
  first_src = None
  has_base = False
  resources_out.mkdir(parents=True, exist_ok=True)
  for entry in images:
    if not isinstance(entry, dict):
      continue
    fname = str(entry.get('filename') or '').strip()
    if not fname:
      continue
    src = imageset_dir / fname
    if not src.is_file():
      continue
    if first_src is None:
      first_src = src
    scale = str(entry.get('scale') or '').strip().lower()
    ext = src.suffix
    if scale in ('2x', '3x'):
      dst_name = f'{name}@{scale}{ext}'
    else:
      dst_name = f'{name}{ext}'
      has_base = True
    dst = resources_out / dst_name
    shutil.copy2(src, dst)
    copied += 1
  if not has_base and first_src is not None:
    base_dst = resources_out / f'{name}{first_src.suffix}'
    if not base_dst.exists():
      shutil.copy2(first_src, base_dst)
      copied += 1
  return copied

def _compile_dataset(dataset_dir, resources_out):
  contents_path = dataset_dir / 'Contents.json'
  if not contents_path.is_file():
    return 0
  try:
    contents = json.loads(contents_path.read_text(encoding='utf-8'))
  except Exception:
    return 0
  data_items = contents.get('data')
  if not isinstance(data_items, list):
    return 0
  copied = 0
  resources_out.mkdir(parents=True, exist_ok=True)
  for entry in data_items:
    if not isinstance(entry, dict):
      continue
    fname = str(entry.get('filename') or '').strip()
    if not fname:
      continue
    src = dataset_dir / fname
    if not src.is_file():
      continue
    shutil.copy2(src, resources_out / fname)
    copied += 1
  return copied

def compile_xcassets(xcassets_dir, resources_out, *, platform='ios', icon_out_dir=None, codegen_dir=None, app_icon_name=''):
  from src.bom_car_writer import ColorVariant, DataVariant, ImageVariant, build_assets_car, generate_asset_symbols_swift, parse_colorset_dir
  src_root = Path(xcassets_dir)
  out_root = Path(resources_out)
  icon_dir = Path(icon_out_dir) if icon_out_dir is not None else None
  result = {'icon_path': '', 'plist_keys': {}, 'images_copied': 0, 'datasets_copied': 0, 'colors_compiled': 0, 'symbols_compiled': 0, 'assets_car_path': '', 'generated_swift_path': ''}
  if not src_root.is_dir():
    return result
  car_colors = {}
  car_datasets = {}
  car_images = {}
  car_symbols = {}
  image_symbol_names = []
  want_icon = app_icon_name.strip().lower()
  appicon_dirs = [p for p in sorted(src_root.rglob('*')) if p.is_dir() and p.name.lower().endswith('.appiconset')]
  chosen_appicon = next((p for p in appicon_dirs if want_icon and p.stem.lower() == want_icon), appicon_dirs[0] if appicon_dirs else None)
  for entry in sorted(src_root.rglob('*')):
    if not entry.is_dir():
      continue
    low = entry.name.lower()
    if low.endswith('.appiconset'):
      is_primary = chosen_appicon is not None and entry == chosen_appicon
      icon_info = _compile_appiconset(entry, out_root, platform=platform, icon_out_dir=icon_dir, app_icon_name=app_icon_name if is_primary else entry.stem)
      if icon_info:
        if icon_info.get('car_variants'):
          car_images[icon_info['icon_name']] = icon_info['car_variants']
        if is_primary and (not result['icon_path']):
          result['icon_path'] = icon_info['icon_path']
          result['plist_keys'] = icon_info['plist_keys']
    elif low.endswith('.imageset'):
      result['images_copied'] += _compile_imageset(entry, out_root)
      image_symbol_names.append(entry.stem)
      cjson = entry / 'Contents.json'
      if cjson.is_file():
        try:
          cdata = json.loads(cjson.read_text(encoding='utf-8'))
          ivariants = []
          for img_item in cdata.get('images') or []:
            if not isinstance(img_item, dict):
              continue
            fn = str(img_item.get('filename') or '').strip()
            if not fn or not (entry / fn).is_file():
              continue
            fbytes = (entry / fn).read_bytes()
            w, h = _png_dimensions(entry / fn)
            sc_str = str(img_item.get('scale') or '1x').lower().rstrip('x')
            sc = int(sc_str) if sc_str.isdigit() else 1
            app_mode = 'any'
            for ap in img_item.get('appearances') or []:
              if isinstance(ap, dict) and str(ap.get('value') or '').lower() == 'dark':
                app_mode = 'dark'
            ivariants.append(ImageVariant(png_bytes=fbytes, width=w, height=h, scale=sc, idiom=str(img_item.get('idiom') or 'universal').lower(), appearance=app_mode, is_vector_svg=fn.lower().endswith('.svg')))
          if ivariants:
            car_images[entry.stem] = ivariants
        except Exception:
          pass
    elif low.endswith('.colorset'):
      cvariants = parse_colorset_dir(entry)
      if cvariants:
        car_colors[entry.stem] = cvariants
        result['colors_compiled'] += len(cvariants)
    elif low.endswith('.dataset'):
      result['datasets_copied'] += _compile_dataset(entry, out_root)
      cjson = entry / 'Contents.json'
      if cjson.is_file():
        try:
          cdata = json.loads(cjson.read_text(encoding='utf-8'))
          dvariants = []
          for ditem in cdata.get('data') or []:
            if isinstance(ditem, dict):
              fn = str(ditem.get('filename') or '').strip()
              if fn and (entry / fn).is_file():
                dvariants.append(DataVariant(payload=(entry / fn).read_bytes(), uti=str(ditem.get('universal-type-identifier') or 'public.data'), idiom=str(ditem.get('idiom') or 'universal').lower()))
          if dvariants:
            car_datasets[entry.stem] = dvariants
        except Exception:
          pass
    elif low.endswith('.symbolset'):
      cjson = entry / 'Contents.json'
      if cjson.is_file():
        try:
          cdata = json.loads(cjson.read_text(encoding='utf-8'))
          for sitem in cdata.get('symbols') or []:
            if isinstance(sitem, dict):
              fn = str(sitem.get('filename') or '').strip()
              if fn and (entry / fn).is_file():
                car_symbols[entry.stem] = (entry / fn).read_bytes()
                image_symbol_names.append(entry.stem)
                result['symbols_compiled'] += 1
                break
        except Exception:
          pass
  if car_colors or car_datasets or car_images or car_symbols:
    out_root.mkdir(parents=True, exist_ok=True)
    car_bytes, _rcount = build_assets_car(colors=car_colors, datasets=car_datasets, images=car_images, symbols=car_symbols, platform=platform)
    car_path = out_root / 'Assets.car'
    car_path.write_bytes(car_bytes)
    result['assets_car_path'] = str(car_path)
  if codegen_dir is not None and (car_colors or image_symbol_names):
    cgen = Path(codegen_dir)
    cgen.mkdir(parents=True, exist_ok=True)
    swift_txt = generate_asset_symbols_swift(color_variants=car_colors, image_names=image_symbol_names)
    gen_file = cgen / f'GeneratedAssetSymbols_{src_root.stem}.swift'
    gen_file.write_text(swift_txt, encoding='utf-8')
    result['generated_swift_path'] = str(gen_file)
  return result

def _escape_strings_literal(value):
  return value.replace('\\', '\\\\').replace('"', '\\"').replace('\r\n', '\\n').replace('\r', '\\n').replace('\n', '\\n').replace('\t', '\\t')

def _extract_string_unit(loc_entry):
  unit = loc_entry.get('stringUnit')
  if isinstance(unit, dict) and isinstance(unit.get('value'), str):
    return unit['value']
  variations = loc_entry.get('variations')
  if isinstance(variations, dict):
    plural = variations.get('plural')
    if isinstance(plural, dict):
      for key in ('other', 'one', 'zero'):
        item = plural.get(key)
        if isinstance(item, dict):
          punit = item.get('stringUnit')
          if isinstance(punit, dict) and isinstance(punit.get('value'), str):
            return punit['value']
  return None

def compile_xcstrings(xcstrings_path, resources_out):
  src = Path(xcstrings_path)
  out_root = Path(resources_out)
  if not src.is_file():
    return []
  catalog = json.loads(src.read_text(encoding='utf-8'))
  source_lang = str(catalog.get('sourceLanguage') or 'en').strip() or 'en'
  strings_map = catalog.get('strings')
  if not isinstance(strings_map, dict):
    return []
  table_name = src.stem
  per_lang = {source_lang: {}}
  for key, meta in strings_map.items():
    if not isinstance(key, str):
      continue
    meta_dict = meta if isinstance(meta, dict) else {}
    if meta_dict.get('shouldTranslate') is False:
      continue
    locs = meta_dict.get('localizations')
    if isinstance(locs, dict):
      for lang, loc_entry in locs.items():
        if not isinstance(loc_entry, dict):
          continue
        val = _extract_string_unit(loc_entry)
        if val is not None:
          per_lang.setdefault(lang, {})[key] = val
    if key not in per_lang[source_lang]:
      per_lang[source_lang][key] = key
  written = []
  for lang, kv in sorted(per_lang.items()):
    if not kv:
      continue
    lproj_dir = out_root / f'{lang}.lproj'
    lproj_dir.mkdir(parents=True, exist_ok=True)
    out_file = lproj_dir / f'{table_name}.strings'
    lines = [f'"{_escape_strings_literal(k)}" = "{_escape_strings_literal(v)}";' for k, v in sorted(kv.items())]
    out_file.write_text('\n'.join(lines) + '\n', encoding='utf-8', newline='\n')
    written.append(out_file)
  return written

def _write_solid_rgba_png(out_path, r, g, b, a=255, size=16):
  import struct
  import zlib

  def _chunk(tag, data):
    crc = zlib.crc32(tag + data) & 4294967295
    return struct.pack('>I', len(data)) + tag + data + struct.pack('>I', crc)
  row = b'\x00' + bytes([r & 255, g & 255, b & 255, a & 255]) * size
  raw = row * size
  png = b'\x89PNG\r\n\x1a\n' + _chunk(b'IHDR', struct.pack('>IIBBBBB', size, size, 8, 6, 0, 0, 0)) + _chunk(b'IDAT', zlib.compress(raw, 9)) + _chunk(b'IEND', b'')
  out_path.parent.mkdir(parents=True, exist_ok=True)
  out_path.write_bytes(png)
  return out_path

def compile_storyboard_or_xib(ib_path, resources_out):
  import xml.etree.ElementTree as ET
  src = Path(ib_path)
  out_root = Path(resources_out)
  root = ET.fromstring(src.read_text(encoding='utf-8'))
  is_launch = root.attrib.get('launchScreen') == 'YES' or 'launch' in src.stem.lower()
  launch_dict = {}
  image_name = ''
  respects_safe_area = False
  has_nav_bar = False
  has_tab_bar = False
  has_toolbar = False
  bg_color_elem = None
  for elem in root.iter():
    tag = elem.tag
    if tag == 'viewLayoutGuide' and elem.attrib.get('key') == 'safeArea':
      respects_safe_area = True
    elif tag == 'imageView' and (not image_name):
      cand_img = (elem.attrib.get('image') or '').strip()
      if cand_img:
        image_name = cand_img
    elif tag == 'navigationBar':
      has_nav_bar = True
    elif tag == 'tabBar':
      has_tab_bar = True
    elif tag == 'toolbar':
      has_toolbar = True
    elif tag == 'color' and elem.attrib.get('key') == 'backgroundColor' and (bg_color_elem is None):
      bg_color_elem = elem
  if image_name:
    launch_dict['UIImageName'] = image_name
    if respects_safe_area:
      launch_dict['UIImageRespectsSafeAreaInsets'] = True
  if bg_color_elem is not None:
    named = (bg_color_elem.attrib.get('name') or '').strip()
    if named:
      launch_dict['UIColorName'] = named
    elif all((k in bg_color_elem.attrib for k in ('red', 'green', 'blue'))):
      try:
        r = max(0, min(255, round(float(bg_color_elem.attrib['red']) * 255)))
        g = max(0, min(255, round(float(bg_color_elem.attrib['green']) * 255)))
        b = max(0, min(255, round(float(bg_color_elem.attrib['blue']) * 255)))
        a = max(0, min(255, round(float(bg_color_elem.attrib.get('alpha', '1.0')) * 255)))
        swatch_name = f'__AppleCrossLaunchBG_{src.stem}'
        _write_solid_rgba_png(out_root / f'{swatch_name}.png', r, g, b, a)
        if 'UIImageName' not in launch_dict:
          launch_dict['UIImageName'] = swatch_name
      except ValueError:
        pass
  if has_nav_bar:
    launch_dict['UINavigationBar'] = {}
  if has_tab_bar:
    launch_dict['UITabBar'] = {}
  if has_toolbar:
    launch_dict['UIToolbar'] = {}
  return {'stem': src.stem, 'is_launch_screen': is_launch, 'ui_launch_screen': launch_dict}

def _parse_icon_color_spec(spec, default=(255, 255, 255, 255)):
  if isinstance(spec, str):
    s = spec.strip()
    if not s:
      return default
    if s.startswith('#'):
      hx = s[1:]
      if len(hx) == 3:
        hx = ''.join((c * 2 for c in hx)) + 'ff'
      elif len(hx) == 6:
        hx += 'ff'
      if len(hx) == 8:
        try:
          return (int(hx[0:2], 16), int(hx[2:4], 16), int(hx[4:6], 16), int(hx[6:8], 16))
        except ValueError:
          return default
    if ':' in s:
      _cs, rest = s.split(':', 1)
      parts = [p.strip() for p in rest.split(',') if p.strip()]
      if len(parts) >= 3:
        try:
          vals = [float(x) for x in parts[:4]]
          if len(vals) == 3:
            vals.append(1.0)
          scale = 1.0 if max(vals[:3]) > 1.0 else 255.0
          return (max(0, min(255, round(vals[0] * scale))), max(0, min(255, round(vals[1] * scale))), max(0, min(255, round(vals[2] * scale))), max(0, min(255, round(vals[3] * (1.0 if vals[3] > 1.0 else 255.0)))))
        except ValueError:
          return default
  if isinstance(spec, dict):
    if 'solid' in spec:
      return _parse_icon_color_spec(spec['solid'], default)
    for gk in ('automatic-gradient', 'linear-gradient', 'radial-gradient', 'gradient', 'colors', 'stops'):
      if gk in spec:
        gv = spec[gk]
        if isinstance(gv, str):
          return _parse_icon_color_spec(gv, default)
        if isinstance(gv, list) and gv:
          parsed = [_parse_icon_color_spec(x, default) for x in gv]
          n = len(parsed)
          return tuple((round(sum((c[i] for c in parsed)) / n) for i in range(4)))
        if isinstance(gv, dict):
          return _parse_icon_color_spec(gv, default)
  if isinstance(spec, list) and spec:
    return _parse_icon_color_spec(spec[0], default)
  return default

def _stdlib_encode_png_rgba(w, h, rgba):
  import zlib

  def _ck(tag, data):
    return struct.pack('>I', len(data)) + tag + data + struct.pack('>I', zlib.crc32(tag + data) & 4294967295)
  stride = w * 4
  rows = bytearray((stride + 1) * h)
  for y in range(h):
    dst_o = y * (stride + 1)
    src_o = y * stride
    rows[dst_o + 1:dst_o + 1 + stride] = rgba[src_o:src_o + stride]
  return _PNG_MAGIC + _ck(b'IHDR', struct.pack('>IIBBBBB', w, h, 8, 6, 0, 0, 0)) + _ck(b'IDAT', zlib.compress(bytes(rows), 6)) + _ck(b'IEND', b'')

def _stdlib_decode_png_rgba(png_bytes):
  import zlib
  if len(png_bytes) < 33 or png_bytes[:8] != _PNG_MAGIC:
    raise ValueError('Invalid PNG signature')
  pos = 8
  w = h = bit_depth = color_type = interlace = 0
  plte = b''
  trns = b''
  idat = bytearray()
  while pos + 8 <= len(png_bytes):
    clen, ctype = struct.unpack_from('>I4s', png_bytes, pos)
    pos += 8
    cdata = png_bytes[pos:pos + clen]
    pos += clen + 4
    if ctype == b'IHDR':
      w, h, bit_depth, color_type, _cm, _fm, interlace = struct.unpack_from('>IIBBBBB', cdata, 0)
    elif ctype == b'PLTE':
      plte = cdata
    elif ctype == b'tRNS':
      trns = cdata
    elif ctype == b'IDAT':
      idat.extend(cdata)
    elif ctype == b'IEND':
      break
  if w <= 0 or h <= 0 or bit_depth != 8 or interlace != 0:
    raise ValueError(f'Unsupported PNG format ({w}x{h}, depth={bit_depth}, type={color_type}, interlace={interlace})')
  channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(color_type)
  if channels is None:
    raise ValueError(f'Unsupported PNG color_type={color_type}')
  bpp = channels
  stride = w * bpp
  raw = zlib.decompress(bytes(idat))
  recon = bytearray(h * stride)
  prev = bytearray(stride)
  rpos = 0
  for y in range(h):
    ftype = raw[rpos]
    rpos += 1
    cur = bytearray(raw[rpos:rpos + stride])
    rpos += stride
    if ftype == 1:
      for i in range(bpp, stride):
        cur[i] = cur[i] + cur[i - bpp] & 255
    elif ftype == 2:
      for i in range(stride):
        cur[i] = cur[i] + prev[i] & 255
    elif ftype == 3:
      for i in range(stride):
        a = cur[i - bpp] if i >= bpp else 0
        cur[i] = cur[i] + ((a + prev[i]) >> 1) & 255
    elif ftype == 4:
      for i in range(stride):
        a = cur[i - bpp] if i >= bpp else 0
        b = prev[i]
        c = prev[i - bpp] if i >= bpp else 0
        p = a + b - c
        pa, pb, pc = (abs(p - a), abs(p - b), abs(p - c))
        pr = a if pa <= pb and pa <= pc else b if pb <= pc else c
        cur[i] = cur[i] + pr & 255
    recon[y * stride:(y + 1) * stride] = cur
    prev = cur
  if color_type == 6:
    return (w, h, recon)
  out = bytearray(w * h * 4)
  if color_type == 2:
    for p in range(w * h):
      out[p * 4:p * 4 + 3] = recon[p * 3:p * 3 + 3]
      out[p * 4 + 3] = 255
  elif color_type == 4:
    for p in range(w * h):
      g = recon[p * 2]
      out[p * 4:p * 4 + 4] = bytes((g, g, g, recon[p * 2 + 1]))
  elif color_type == 0:
    for p in range(w * h):
      g = recon[p]
      out[p * 4:p * 4 + 4] = bytes((g, g, g, 255))
  elif color_type == 3:
    for p in range(w * h):
      idx = recon[p]
      r = plte[idx * 3] if idx * 3 + 2 < len(plte) else 0
      g = plte[idx * 3 + 1] if idx * 3 + 2 < len(plte) else 0
      b = plte[idx * 3 + 2] if idx * 3 + 2 < len(plte) else 0
      a = trns[idx] if idx < len(trns) else 255
      out[p * 4:p * 4 + 4] = bytes((r, g, b, a))
  return (w, h, out)

def _stdlib_resize_rgba(sw, sh, sbuf, size):
  if sw == size and sh == size:
    return bytearray(sbuf)
  out = bytearray(size * size * 4)
  x_map = [min(sw - 1, x * sw // size) * 4 for x in range(size)]
  for y in range(size):
    sy_off = min(sh - 1, y * sh // size) * sw * 4
    dy_off = y * size * 4
    for x in range(size):
      so = sy_off + x_map[x]
      do = dy_off + x * 4
      out[do:do + 4] = sbuf[so:so + 4]
  return out

def _stdlib_composite_icon(bg_rgba, layers_data, canvas=1024):
  base = bytearray(bytes(bg_rgba) * (canvas * canvas))
  for lw, lh, lbuf, scale_f, dx, dy, opacity in layers_data:
    tw = max(1, min(canvas * 2, round(lw * scale_f)))
    th = max(1, min(canvas * 2, round(lh * scale_f)))
    scaled = _stdlib_resize_rgba(lw, lh, lbuf, tw) if tw == th else None
    ox = (canvas - tw) // 2 + round(dx)
    oy = (canvas - th) // 2 + round(dy)
    op_i = max(0, min(255, round(opacity * 255)))
    if op_i == 0:
      continue
    y0, y1 = (max(0, oy), min(canvas, oy + th))
    x0, x1 = (max(0, ox), min(canvas, ox + tw))
    if y0 >= y1 or x0 >= x1:
      continue
    for cy in range(y0, y1):
      ly = cy - oy
      sy = ly if scaled is not None else min(lh - 1, ly * lh // th)
      s_stride = tw if scaled is not None else lw
      src_arr = scaled if scaled is not None else lbuf
      s_row = sy * s_stride * 4
      d_row = cy * canvas * 4
      for cx in range(x0, x1):
        lx = cx - ox
        sx = lx if scaled is not None else min(lw - 1, lx * lw // tw)
        so = s_row + sx * 4
        sa = src_arr[so + 3] * op_i // 255
        if sa == 0:
          continue
        do = d_row + cx * 4
        if sa == 255:
          base[do:do + 4] = bytes((src_arr[so], src_arr[so + 1], src_arr[so + 2], 255))
        else:
          inv = 255 - sa
          da = base[do + 3]
          oa = sa + da * inv // 255
          if oa > 0:
            base[do] = (src_arr[so] * sa + base[do] * da * inv // 255) // oa
            base[do + 1] = (src_arr[so + 1] * sa + base[do + 1] * da * inv // 255) // oa
            base[do + 2] = (src_arr[so + 2] * sa + base[do + 2] * da * inv // 255) // oa
            base[do + 3] = oa
  return _stdlib_encode_png_rgba(canvas, canvas, base)

def compile_icon_composer_bundle(icon_dir: Path, resources_out: Path, *, platform: str = 'macos', app_icon_name: str = 'AppIcon', icon_out_dir: Path | None = None) -> dict[str, Any]:
  import io
  from src.bom_car_writer import ImageVariant, build_assets_car
  src_dir = Path(icon_dir)
  out_root = Path(resources_out)
  if not src_dir.is_dir():
    raise FileNotFoundError(f'Icon Composer bundle directory not found: {src_dir}')
  icon_json_p = src_dir / 'icon.json'
  doc = json.loads(icon_json_p.read_text(encoding='utf-8')) if icon_json_p.is_file() else {}
  if not isinstance(doc, dict):
    doc = {}
  plat = platform.strip().lower()
  if plat in ('macosx', 'darwin'):
    plat = 'macos'
  elif plat.startswith('iphone') or plat == 'ios':
    plat = 'ios'
  icon_stem = app_icon_name.strip() or src_dir.stem or 'AppIcon'
  assets_sub = src_dir / 'Assets'
  fills_by_mode = {'any': _parse_icon_color_spec(doc.get('fill'), (255, 255, 255, 255))}
  for fspec in doc.get('fill-specializations') or []:
    if isinstance(fspec, dict):
      amode = 'dark' if str(fspec.get('appearance') or '').strip().lower() == 'dark' else 'any'
      fills_by_mode[amode] = _parse_icon_color_spec(fspec.get('value'), fills_by_mode['any'])
  layer_specs = []
  for grp in doc.get('groups') or []:
    if not isinstance(grp, dict) or grp.get('hidden') is True:
      continue
    g_op = float(grp.get('opacity', 1.0)) if isinstance(grp.get('opacity'), (int, float)) else 1.0
    for lyr in grp.get('layers') or []:
      if not isinstance(lyr, dict) or lyr.get('hidden') is True:
        continue
      img_ref = str(lyr.get('image-name') or lyr.get('filename') or lyr.get('image') or lyr.get('asset') or '').strip()
      if not img_ref:
        continue
      cand = assets_sub / img_ref if (assets_sub / img_ref).is_file() else src_dir / img_ref
      if not cand.is_file():
        continue
      l_op = float(lyr.get('opacity', 1.0)) if isinstance(lyr.get('opacity'), (int, float)) else 1.0
      pos = lyr.get('position') if isinstance(lyr.get('position'), dict) else {}
      sc = float(pos.get('scale', 1.0)) if isinstance(pos.get('scale'), (int, float)) else 1.0
      tr = pos.get('translation-in-points') if isinstance(pos.get('translation-in-points'), (list, tuple)) and len(pos.get('translation-in-points')) >= 2 else (0.0, 0.0)
      layer_specs.append((cand, max(0.05, sc), float(tr[0]), float(tr[1]), max(0.0, min(1.0, g_op * l_op))))
  if not layer_specs and assets_sub.is_dir():
    for png_p in sorted(assets_sub.glob('*.png'))[:1]:
      layer_specs.append((png_p, 1.0, 0.0, 0.0, 1.0))
  canvas = 1024
  rendered_by_mode = {}
  backend = 'stdlib'
  try:
    from PIL import Image
    resample = getattr(getattr(Image, 'Resampling', Image), 'LANCZOS')
    for amode, bg_c in fills_by_mode.items():
      im = Image.new('RGBA', (canvas, canvas), bg_c)
      for lp, sc, dx, dy, op in layer_specs:
        if lp.suffix.lower() == '.svg':
          continue
        with Image.open(lp) as limg:
          rgba = limg.convert('RGBA')
          tw, th = (max(1, round(rgba.width * sc)), max(1, round(rgba.height * sc)))
          if (tw, th) != rgba.size:
            rgba = rgba.resize((tw, th), resample=resample)
          if op < 0.999:
            r_ch, g_ch, b_ch, a_ch = rgba.split()
            a_ch = a_ch.point(lambda v, f=op: round(v * f))
            rgba = Image.merge('RGBA', (r_ch, g_ch, b_ch, a_ch))
          ox = (canvas - tw) // 2 + round(dx)
          oy = (canvas - th) // 2 + round(dy)
          layer_canvas = Image.new('RGBA', (canvas, canvas), (0, 0, 0, 0))
          layer_canvas.paste(rgba, (ox, oy))
          im = Image.alpha_composite(im, layer_canvas)
      buf = io.BytesIO()
      im.save(buf, format='PNG')
      rendered_by_mode[amode] = buf.getvalue()
    backend = 'pillow'
  except ImportError:
    decoded_layers = []
    for lp, sc, dx, dy, op in layer_specs:
      raw_b = lp.read_bytes()
      if raw_b[:8] == _PNG_MAGIC:
        lw, lh, lbuf = _stdlib_decode_png_rgba(raw_b)
        decoded_layers.append((lw, lh, lbuf, sc, dx, dy, op))
    for amode, bg_c in fills_by_mode.items():
      rendered_by_mode[amode] = _stdlib_composite_icon(bg_c, decoded_layers, canvas=canvas)
  out_root.mkdir(parents=True, exist_ok=True)
  idiom = 'mac' if plat == 'macos' else 'universal'
  car_variants = [ImageVariant(png_bytes=pbytes, width=canvas, height=canvas, scale=2 if plat == 'macos' else 1, idiom=idiom, appearance=amode) for amode, pbytes in sorted(rendered_by_mode.items())]
  car_bytes, _rc = build_assets_car(colors={}, datasets={}, images={icon_stem: car_variants}, platform=plat)
  car_path = out_root / 'Assets.car'
  car_path.write_bytes(car_bytes)
  master_png = rendered_by_mode['any']
  if plat == 'macos':
    ic_dir = Path(icon_out_dir) if icon_out_dir is not None else out_root
    ic_dir.mkdir(parents=True, exist_ok=True)
    tmp_master = ic_dir / f'.{icon_stem}-master-1024.png'
    icns_path = ic_dir / f'{icon_stem}.icns'
    try:
      tmp_master.write_bytes(master_png)
      generate_icns(tmp_master, icns_path)
    finally:
      tmp_master.unlink(missing_ok=True)
    plist_keys = {'CFBundleIconFile': icon_stem, 'CFBundleIconName': icon_stem}
    return {'icon_path': str(icns_path), 'assets_car_path': str(car_path), 'plist_keys': plist_keys, 'layers_composited': len(layer_specs), 'backend': backend}
  main_icon = out_root / 'AppIcon.png'
  main_icon.write_bytes(master_png)
  for fname, px in (('AppIcon60x60@2x.png', 120), ('AppIcon60x60@3x.png', 180), ('AppIcon76x76@2x~ipad.png', 152)):
    _resize_or_copy_png(main_icon, out_root / fname, px)
  icon_files = ['AppIcon.png', 'AppIcon60x60@2x.png', 'AppIcon60x60@3x.png', 'AppIcon76x76@2x~ipad.png']
  plist_keys = {'CFBundleIconFile': 'AppIcon.png', 'CFBundleIconName': icon_stem, 'CFBundleIconFiles': icon_files, 'CFBundleIcons': {'CFBundlePrimaryIcon': {'CFBundleIconFiles': icon_files, 'CFBundleIconName': icon_stem, 'UIPrerenderedIcon': False}}}
  return {'icon_path': str(main_icon), 'assets_car_path': str(car_path), 'plist_keys': plist_keys, 'layers_composited': len(layer_specs), 'backend': backend}
