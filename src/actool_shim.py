#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import plistlib
import sys
from pathlib import Path
from typing import Any, Sequence

from src.xcassets_compiler import compile_icon_composer_bundle, compile_xcassets

_VALUE_FLAGS = frozenset({
    '--compile',
    '--app-icon',
    '--alternate-app-icon',
    '--platform',
    '--target-device',
    '--minimum-deployment-target',
    '--output-partial-info-plist',
    '--output-format',
    '--stickers-icon-role',
    '--companion-watch-icon',
    '--product-type',
    '--export-dependency-info',
    '--development-region',
    '--lightweight-asset-runtime-mode',
    '--accent-color',
    '--widget-background-color',
})
_OPTIONAL_BOOL_FLAGS = frozenset({
    '--enable-on-demand-resources',
    '--enable-icon-stack-fallback-generation',
})
_BOOL_TOKENS = frozenset({'yes', 'no', 'true', 'false', '1', '0'})


def _normalize_platform(raw: str, target_devices: list[str]) -> str:
  low = raw.strip().lower()
  if low in ('macosx', 'macos', 'darwin'):
    return 'macos'
  if low.startswith('iphone') or low == 'ios':
    return 'ios'
  if low.startswith('watch'):
    return 'watchos'
  if low.startswith('appletv') or low.startswith('tv'):
    return 'tvos'
  if low.startswith('xr') or low.startswith('vision'):
    return 'visionos'
  if any((d == 'mac' for d in target_devices)):
    return 'macos'
  return 'macos' if not low else 'ios'


def _emit_actool_output(payload: dict[str, Any], fmt: str) -> None:
  norm = fmt.strip().lower() or 'xml1'
  if norm == 'binary1':
    sys.stdout.buffer.write(plistlib.dumps(payload, fmt=plistlib.FMT_BINARY))
    sys.stdout.buffer.flush()
    return
  if norm == 'human-readable-text':
    lines = []
    comp = payload.get('com.apple.actool.compilation-results')
    if isinstance(comp, dict):
      lines.append('/* com.apple.actool.compilation-results */')
      for fpath in comp.get('output-files') or []:
        lines.append(str(fpath))
    ver = payload.get('com.apple.actool.version')
    if isinstance(ver, dict):
      lines.append('/* com.apple.actool.version */')
      for k, v in ver.items():
        lines.append(f'{k}: {v}')
    errs = payload.get('com.apple.actool.errors')
    if isinstance(errs, list) and errs:
      lines.append('/* com.apple.actool.errors */')
      for item in errs:
        lines.append(str(item.get('description') if isinstance(item, dict) else item))
    sys.stdout.write('\n'.join(lines) + ('\n' if lines else ''))
    sys.stdout.flush()
    return
  xml_txt = plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=True).decode('utf-8')
  sys.stdout.write(xml_txt)
  sys.stdout.flush()


def main_actool(argv: Sequence[str] | None = None) -> int:
  args = list(sys.argv[1:] if argv is None else argv)
  compile_dir = ''
  app_icon = 'AppIcon'
  platform_raw = ''
  target_devices: list[str] = []
  partial_plist = ''
  output_format = 'xml1'
  dep_info_path = ''
  want_version = False
  want_notices = False
  want_warnings = False
  want_errors = False
  inputs: list[Path] = []

  i = 0
  while i < len(args):
    tok = args[i]
    if tok in ('-h', '--help'):
      sys.stdout.write('Usage: actool [options] <document.xcassets|document.icon> ...\n')
      return 0
    if tok == '--version':
      want_version = True
      i += 1
      continue
    if tok in ('--notices', '--warnings', '--errors', '--compress-pngs', '--include-all-app-icons'):
      if tok == '--notices':
        want_notices = True
      elif tok == '--warnings':
        want_warnings = True
      elif tok == '--errors':
        want_errors = True
      i += 1
      continue
    if tok in _OPTIONAL_BOOL_FLAGS:
      if i + 1 < len(args) and args[i + 1].strip().lower() in _BOOL_TOKENS:
        i += 2
      else:
        i += 1
      continue
    key, eq, inline_val = tok.partition('=')
    if eq and key in _VALUE_FLAGS:
      val = inline_val
      i += 1
    elif tok in _VALUE_FLAGS:
      if i + 1 >= len(args):
        return 2
      key = tok
      val = args[i + 1]
      i += 2
    elif tok.startswith('-'):
      i += 1
      continue
    else:
      inputs.append(Path(tok))
      i += 1
      continue

    if key == '--compile':
      compile_dir = val
    elif key == '--app-icon':
      app_icon = val.strip() or 'AppIcon'
    elif key == '--platform':
      platform_raw = val
    elif key == '--target-device':
      target_devices.append(val.strip().lower())
    elif key == '--output-partial-info-plist':
      partial_plist = val
    elif key == '--output-format':
      output_format = val
    elif key == '--export-dependency-info':
      dep_info_path = val

  if want_version and (not inputs):
    _emit_actool_output(
        {'com.apple.actool.version': {'bundle-version': '26.0', 'short-bundle-version': '26.0'}},
        output_format,
    )
    return 0

  if not inputs:
    _emit_actool_output(
        {'com.apple.actool.errors': [{'description': 'No input .xcassets or .icon documents specified.'}]},
        output_format,
    )
    return 1

  plat = _normalize_platform(platform_raw, target_devices)
  out_dir = Path(compile_dir) if compile_dir.strip() else Path.cwd()
  out_dir.mkdir(parents=True, exist_ok=True)

  merged_plist: dict[str, Any] = {}
  output_files: list[str] = []
  errors: list[dict[str, Any]] = []

  for src_doc in inputs:
    if not src_doc.exists():
      errors.append({'description': f'Document does not exist: {src_doc}'})
      continue
    low_name = src_doc.name.lower()
    if low_name.endswith('.icon') and src_doc.is_dir():
      res = compile_icon_composer_bundle(src_doc, out_dir, platform=plat, app_icon_name=app_icon, icon_out_dir=out_dir)
    elif low_name.endswith('.xcassets') and src_doc.is_dir():
      res = compile_xcassets(src_doc, out_dir, platform=plat, icon_out_dir=out_dir, app_icon_name=app_icon)
    else:
      errors.append({'description': f'Unsupported actool input document: {src_doc}'})
      continue
    for k_out in ('assets_car_path', 'icon_path'):
      fp = str(res.get(k_out) or '').strip()
      if fp and Path(fp).is_file() and fp not in output_files:
        output_files.append(fp)
    if plat != 'macos':
      for fn in ('AppIcon60x60@2x.png', 'AppIcon60x60@3x.png', 'AppIcon76x76@2x~ipad.png'):
        cand_p = out_dir / fn
        if cand_p.is_file() and str(cand_p) not in output_files:
          output_files.append(str(cand_p))
    pkeys = res.get('plist_keys')
    if isinstance(pkeys, dict):
      merged_plist.update(pkeys)

  if errors:
    _emit_actool_output({'com.apple.actool.errors': errors}, output_format)
    return 1

  if partial_plist.strip():
    pp = Path(partial_plist)
    pp.parent.mkdir(parents=True, exist_ok=True)
    pp.write_bytes(plistlib.dumps(merged_plist, fmt=plistlib.FMT_XML, sort_keys=True))
    if str(pp) not in output_files:
      output_files.append(str(pp))

  if dep_info_path.strip():
    dp = Path(dep_info_path)
    dp.parent.mkdir(parents=True, exist_ok=True)
    blob = bytearray(b'\x00actool-shim-26.0\x00')
    for s_in in inputs:
      blob.extend(b'\x10' + str(s_in.resolve()).encode('utf-8') + b'\x00')
    for f_out in output_files:
      blob.extend(b'\x40' + str(Path(f_out).resolve()).encode('utf-8') + b'\x00')
    dp.write_bytes(bytes(blob))

  report: dict[str, Any] = {
      'com.apple.actool.compilation-results': {'output-files': output_files},
  }
  if want_notices:
    report['com.apple.actool.document.notices'] = []
  if want_warnings:
    report['com.apple.actool.document.warnings'] = []
  if want_errors:
    report['com.apple.actool.errors'] = []
  _emit_actool_output(report, output_format)
  return 0


if __name__ == '__main__':
  raise SystemExit(main_actool())
