# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations
import json
from pathlib import Path
import subprocess
import tempfile
from src.rust_core import ensure_rust_core_binary_required
MH_MAGIC_64 = 4277009103
FAT_MAGIC = 3405691582
FAT_MAGIC_64 = 3405691583
AR_MAGIC = b'!<arch>\n'

def _invoke_macho_align(paths):
  bin_p = ensure_rust_core_binary_required()
  proc = subprocess.run([str(bin_p), 'macho-align', *(str(p) for p in paths)], capture_output=True, text=True)
  raw_lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip().startswith('{')]
  payload = json.loads(raw_lines[-1]) if raw_lines else {'ok': False, 'error': proc.stderr.strip() or 'macho-align failed'}
  if not payload.get('ok'):
    errs = payload.get('errors') or ([payload.get('error')] if payload.get('error') else ['Mach-O alignment error'])
    raise ValueError('; '.join((str(e) for e in errs)))
  return payload

def align_macho64_linkedit_stroff_file(path):
  p = Path(path)
  if p.is_symlink() or not p.is_file() or p.suffix.lower() in ('.o', '.a', '.bc', '.class'):
    return False
  res = _invoke_macho_align([p])
  return int(res.get('aligned_count', 0)) > 0

def align_bundle_machos(target_root):
  root = Path(target_root)
  if root.is_symlink() or not root.exists():
    return []
  res = _invoke_macho_align([root])
  return [Path(x) for x in res.get('aligned_paths') or []]

def align_macho64_linkedit_stroff_bytes(data):
  with tempfile.NamedTemporaryFile(suffix='.macho', delete=False) as tf:
    tf.write(data)
    tmp = Path(tf.name)
  try:
    changed = align_macho64_linkedit_stroff_file(tmp)
    return (tmp.read_bytes() if changed else data, changed)
  finally:
    tmp.unlink(missing_ok=True)
align_thin_macho64_linkedit_stroff = align_macho64_linkedit_stroff_bytes
