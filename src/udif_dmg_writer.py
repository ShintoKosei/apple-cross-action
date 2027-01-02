# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations
import datetime
import os
import plistlib
import re
import stat
import struct
import sys
import uuid
import zipfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping, Sequence
_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
  sys.path.insert(0, _REPO_ROOT)
from src.rust_core import get_rust_template as _ac_get_tpl
ISO_SECTOR_SIZE = 2048
UDIF_SECTOR_SIZE = 512
ISO_TO_UDIF_SECTORS = ISO_SECTOR_SIZE // UDIF_SECTOR_SIZE
DEFAULT_CHUNK_SECTORS = 2048
MIN_SPARSE_ZERO_ISO_SECTORS = 16
KOLY_MAGIC = b'koly'
KOLY_VERSION = 4
KOLY_SIZE = 512
UDIF_FLAGS_FLATTENED = 1
UDIF_IMAGE_TYPE_DEVICE = 1
UDIF_CHECKSUM_TYPE_CRC32 = 2
UDIF_CHECKSUM_BIT_SIZE = 32
MISH_MAGIC = b'mish'
MISH_VERSION = 1
MISH_HEADER_SIZE = 204
MISH_ENTRY_SIZE = 40
BLKX_ZERO_FILL = 0
BLKX_RAW = 1
BLKX_FREE = 2
BLKX_COMMENT = 2147483646
BLKX_ZLIB = 2147483653
BLKX_TERMINATOR = 4294967295
MACHO_MAGICS = frozenset({b'\xfe\xed\xfa\xcf', b'\xcf\xfa\xed\xfe', b'\xfe\xed\xfa\xce', b'\xce\xfa\xed\xfe', b'\xca\xfe\xba\xbe', b'\xbe\xba\xfe\xca', b'\xca\xfe\xba\xbf', b'\xbf\xba\xfe\xca'})
_ZERO_ISO_SECTOR = b'\x00' * ISO_SECTOR_SIZE
_CRC_ZERO_BLOCK_64K = b'\x00' * 65536
_DETERMINISTIC_TIMESTAMP = datetime.datetime(2026, 1, 1, 0, 0, 0, tzinfo=datetime.timezone.utc)
_DETERMINISTIC_SEGMENT_UUID = uuid.UUID('85260000-0000-4000-8000-000000001400')
_RRIP_EXT_ID = b'RRIP_1991A'
_RRIP_EXT_DESC = b'THE ROCK RIDGE INTERCHANGE PROTOCOL PROVIDES POSIX FILE SYSTEM SUPPORT'
_RRIP_EXT_SRC = b'IEEE P1282 / ROCK RIDGE INTERCHANGE PROTOCOL 1.12'

class UdzoFormatError(RuntimeError):
  pass

@dataclass(frozen=True)
class VirtualSymlink:
  rel_path: str
  target: str

@dataclass(frozen=True)
class RockRidgeEntryInfo:
  path: str
  mode: int
  size: int
  inode: int
  is_dir: bool
  is_symlink: bool
  symlink_target: str = ''
  extent_lba: int = 0

@dataclass(frozen=True)
class UdzoPayloadVerificationResult:
  path: Path
  file_size: int
  uncompressed_bytes: int
  sector_count: int
  chunk_count: int
  zlib_chunks: int
  zero_chunks: int
  data_fork_crc32: int
  partition_crc32: int
  master_crc32: int
  volume_id: str
  entries: Mapping[str, RockRidgeEntryInfo]

def _crc32_zeros(seed_crc, byte_count):
  crc = seed_crc
  rem = byte_count
  while rem > 0:
    step = min(65536, rem)
    crc = zlib.crc32(_CRC_ZERO_BLOCK_64K[:step], crc) & 4294967295
    rem -= step
  return crc
_VERSIONED_FRAMEWORK_CANONICAL_ENTRIES = ('Resources', 'Helpers', 'Libraries', 'Headers', 'Modules')
import tempfile

def plan_versioned_framework_virtual_symlinks(app_bundle):
  from src.rust_core import ensure_rust_core_binary_required, run_rust_framework_symlinks
  bundle = Path(app_bundle)
  res = run_rust_framework_symlinks(root_dir=bundle, binary=ensure_rust_core_binary_required())
  if not isinstance(res, dict) or res.get('ok') is not True:
    return ([], set())
  vlinks = [VirtualSymlink(rel_path=str(item['rel_path']), target=str(item['target'])) for item in res.get('virtual_symlinks') or res.get('symlinks') or []]
  suppressed = {str(x) for x in res.get('suppressed_rel_paths') or res.get('suppressed_paths') or []}
  return (vlinks, suppressed)

def build_app_filesystem_tree(app_bundle, **_kwargs):
  p = Path(app_bundle)
  if not p.is_dir():
    raise FileNotFoundError(f'Application bundle directory does not exist: {app_bundle}')
  return p

def _open_udzo_reader_from_dmg(dmg_path):
  dmg_bytes = dmg_path.read_bytes()
  trailer = dmg_bytes[len(dmg_bytes) - KOLY_SIZE:]
  xml_off, xml_len = struct.unpack_from('>QQ', trailer, 216)
  plist_obj = plistlib.loads(dmg_bytes[xml_off:xml_off + xml_len])
  blkx_list = (plist_obj.get('resource-fork') or {}).get('blkx') or []
  primary_runs = []
  primary_sec_count = 0
  for blkx_entry in blkx_list:
    mish = blkx_entry.get('Data') or b''
    m_start_sec, m_sec_cnt = struct.unpack_from('>QQ', mish, 8)
    num_entries = struct.unpack_from('>I', mish, 200)[0]
    runs = [struct.unpack_from('>IIQQQQ', mish, MISH_HEADER_SIZE + i * MISH_ENTRY_SIZE) for i in range(num_entries)]
    if m_sec_cnt > primary_sec_count:
      primary_runs = runs
      primary_sec_count = m_sec_cnt + m_start_sec
  return _UdzoVirtualBlockReader(dmg_bytes, primary_runs, primary_sec_count)

class IsoRockRidgeImage:

  def __init__(self, *, volume_name, root_node, **_kwargs):
    self.volume_name = volume_name
    self.root_node = Path(root_node)

  def iter_iso_sectors(self):
    with tempfile.TemporaryDirectory(prefix='ac-iso-') as td:
      tmp_dmg = Path(td) / 'stage.dmg'
      create_udzo_dmg(self.root_node, tmp_dmg, volume_name=self.volume_name)
      reader = _open_udzo_reader_from_dmg(tmp_dmg)
      total_iso = reader._total_sectors * UDIF_SECTOR_SIZE // ISO_SECTOR_SIZE
      for sec_idx in range(total_iso):
        yield reader.read_iso_sector(sec_idx)

def create_udzo_dmg(app_bundle, output_dmg, *, volume_name='', compression_level=6, include_applications_symlink=True, extra_symlinks=(), restore_framework_symlinks=True, deterministic=True):
  from src.rust_core import ensure_rust_core_binary_required, run_rust_dmg_pack
  bundle_path = Path(app_bundle)
  if not bundle_path.is_dir():
    raise FileNotFoundError(f'Application bundle directory does not exist: {app_bundle}')
  out_path = Path(output_dmg)
  out_path.parent.mkdir(parents=True, exist_ok=True)
  vol_title = (volume_name.strip() or bundle_path.stem)[:27] or 'Application'
  res = run_rust_dmg_pack(app_bundle=bundle_path, output_dmg=out_path, volume_name=vol_title, level=compression_level, include_applications_symlink=include_applications_symlink, restore_framework_symlinks=restore_framework_symlinks, extra_symlinks=extra_symlinks, deterministic=deterministic, binary=ensure_rust_core_binary_required())
  if not isinstance(res, dict) or res.get('ok') is not True or (not out_path.is_file()):
    raise UdzoFormatError(f'apple-cross-core dmg-pack failed: {res}')
  return out_path

def compress_raw_image_to_udzo(input_image, output_dmg, *, volume_name='disk', compression_level=6, deterministic=True):
  from src.rust_core import ensure_rust_core_binary_required, run_rust_udzo_compress
  in_path = Path(input_image)
  if not in_path.is_file():
    raise FileNotFoundError(f'Input raw disk image does not exist: {in_path}')
  out_path = Path(output_dmg)
  out_path.parent.mkdir(parents=True, exist_ok=True)
  vol_title = (volume_name.strip() or in_path.stem)[:27] or 'disk'
  res = run_rust_udzo_compress(input_image=in_path, output_dmg=out_path, volume_name=vol_title, level=compression_level, deterministic=deterministic, binary=ensure_rust_core_binary_required())
  if not isinstance(res, dict) or res.get('ok') is not True or (not out_path.is_file()):
    raise UdzoFormatError(f'apple-cross-core udzo-compress failed: {res}')
  return out_path

def pack_macos_zip_with_virtual_symlinks(source_path, output_zip, *, restore_framework_symlinks=True, extra_symlinks=(), deterministic=True):
  from src.rust_core import ensure_rust_core_binary_required, run_rust_zip_pack
  src = Path(source_path)
  if not src.exists():
    raise FileNotFoundError(f'Source path does not exist: {src}')
  out = Path(output_zip)
  out.parent.mkdir(parents=True, exist_ok=True)
  res = run_rust_zip_pack(input_dir=src, output_zip=out, restore_framework_symlinks=restore_framework_symlinks, deterministic=deterministic, binary=ensure_rust_core_binary_required())
  if extra_symlinks and out.is_file():
    with zipfile.ZipFile(out, 'a') as zf:
      existing = set(zf.namelist())
      for vl in extra_symlinks:
        rel = vl.rel_path.strip('/')
        if rel not in existing:
          zi = zipfile.ZipInfo(rel, (2026, 1, 1, 0, 0, 0) if deterministic else (2026, 1, 1, 0, 0, 0))
          zi.create_system = 3
          zi.external_attr = 41471 << 16
          zf.writestr(zi, vl.target.encode('utf-8'))
  if not isinstance(res, dict) or res.get('ok') is not True or (not out.is_file()):
    raise RuntimeError(f'apple-cross-core zip-pack failed: {res}')
  res.setdefault('output', str(out))
  res.setdefault('output_zip', str(out))
  return res

class _UdzoVirtualBlockReader:

  def __init__(self, dmg_bytes, runs, total_sectors):
    self._dmg = dmg_bytes
    self._runs = [r for r in runs if r[0] not in (BLKX_TERMINATOR, BLKX_COMMENT) and r[3] > 0]
    self._total_sectors = total_sectors
    self._cache = {}

  def _decode_non_zero_run(self, run_idx):
    if run_idx in self._cache:
      return self._cache[run_idx]
    etype, _c, _start, scount, coff, clen = self._runs[run_idx]
    expected_len = scount * UDIF_SECTOR_SIZE
    if etype == BLKX_RAW:
      raw = self._dmg[coff:coff + clen]
    elif etype == BLKX_ZLIB:
      try:
        raw = zlib.decompress(self._dmg[coff:coff + clen])
      except zlib.error as exc:
        raise UdzoFormatError(f'Failed to decompress UDZO zlib run #{run_idx}: {exc}') from exc
    else:
      raise UdzoFormatError(f'Unsupported UDIF blkx run entry type 0x{etype:08x}')
    if len(raw) != expected_len:
      raise UdzoFormatError(f'UDZO run #{run_idx} decoded length mismatch: got {len(raw)}, expected {expected_len}')
    if len(self._cache) >= 16:
      self._cache.pop(next(iter(self._cache)))
    self._cache[run_idx] = raw
    return raw

  def compute_uncompressed_crc32(self):
    crc = 0
    for idx, (etype, _c, _start, scount, _co, _cl) in enumerate(self._runs):
      if etype in (BLKX_ZERO_FILL, BLKX_FREE):
        crc = _crc32_zeros(crc, scount * UDIF_SECTOR_SIZE)
      else:
        decoded = self._decode_non_zero_run(idx)
        crc = zlib.crc32(decoded, crc) & 4294967295
    return crc

  def read_bytes(self, byte_offset, length):
    if length == 0:
      return b''
    limit = self._total_sectors * UDIF_SECTOR_SIZE
    if byte_offset < 0 or byte_offset + length > limit:
      raise UdzoFormatError(f'Virtual disk read out of range: {byte_offset}..{byte_offset + length} > {limit}')
    out = bytearray()
    cur_off = byte_offset
    rem = length
    for idx, (etype, _c, start_sec, sec_cnt, _co, _cl) in enumerate(self._runs):
      run_byte_start = start_sec * UDIF_SECTOR_SIZE
      run_byte_end = (start_sec + sec_cnt) * UDIF_SECTOR_SIZE
      if run_byte_end <= cur_off:
        continue
      if run_byte_start >= cur_off + rem:
        break
      take = min(rem, run_byte_end - cur_off)
      if etype in (BLKX_ZERO_FILL, BLKX_FREE):
        out.extend(b'\x00' * take)
      else:
        decoded = self._decode_non_zero_run(idx)
        rel_start = cur_off - run_byte_start
        out.extend(decoded[rel_start:rel_start + take])
      cur_off += take
      rem -= take
      if rem == 0:
        break
    if rem != 0:
      raise UdzoFormatError(f'Unmapped sector gap while reading {length} bytes at {byte_offset}')
    return bytes(out)

  def read_iso_sector(self, lba):
    return self.read_bytes(lba * ISO_SECTOR_SIZE, ISO_SECTOR_SIZE)

def _parse_susp_chain(reader, inline_sua):
  entries = []
  queue = [inline_sua]
  hops = 0
  while queue:
    buf = queue.pop(0)
    pos = 0
    while pos + 4 <= len(buf):
      sig = buf[pos:pos + 2]
      if sig == b'\x00\x00':
        break
      elen = buf[pos + 2]
      ever = buf[pos + 3]
      if elen < 4 or pos + elen > len(buf):
        raise UdzoFormatError(f'Malformed SUSP entry {sig!r} (length={elen}) at SUA offset {pos}')
      edata = buf[pos + 4:pos + elen]
      pos += elen
      if sig == b'ST':
        break
      if sig == b'CE':
        if len(edata) < 24:
          raise UdzoFormatError('Truncated SUSP CE entry')
        hops += 1
        if hops > 32:
          raise UdzoFormatError('Excessive SUSP CE continuation hops (>32)')
        ce_lba = struct.unpack_from('<I', edata, 0)[0]
        ce_off = struct.unpack_from('<I', edata, 8)[0]
        ce_len = struct.unpack_from('<I', edata, 16)[0]
        queue.append(reader.read_bytes(ce_lba * ISO_SECTOR_SIZE + ce_off, ce_len))
      else:
        entries.append((sig, ever, edata))
  return entries

def _decode_rrip_sl(sl_payloads):
  parts = []
  leading_root = False
  carry = bytearray()
  for _sl_flags, data in sl_payloads:
    pos = 0
    while pos + 2 <= len(data):
      cflags = data[pos]
      clen = data[pos + 1]
      if pos + 2 + clen > len(data):
        raise UdzoFormatError('Truncated Rock Ridge SL component record')
      cdata = data[pos + 2:pos + 2 + clen]
      pos += 2 + clen
      if cflags & 8:
        leading_root = True
      elif cflags & 2:
        parts.append('.')
      elif cflags & 4:
        parts.append('..')
      else:
        carry.extend(cdata)
        if not cflags & 1:
          parts.append(carry.decode('utf-8'))
          carry.clear()
  if carry:
    parts.append(carry.decode('utf-8'))
  joined = '/'.join(parts)
  if leading_root:
    return '/' + joined
  return joined

def verify_udzo_payload(dmg_path, *, expect_applications_symlink=True, expected_app_name=None, require_executable_macho=True):
  path = Path(dmg_path)
  if not path.is_file():
    raise UdzoFormatError(f'DMG file does not exist: {path}')
  dmg_bytes = path.read_bytes()
  file_size = len(dmg_bytes)
  if file_size < KOLY_SIZE:
    raise UdzoFormatError(f'{path}: file too small ({file_size} B) for 512-byte koly trailer')
  trailer = dmg_bytes[file_size - KOLY_SIZE:]
  if trailer[:4] != KOLY_MAGIC:
    raise UdzoFormatError(f'{path}: invalid koly magic {trailer[:4]!r}')
  version, hdr_size, _flags = struct.unpack_from('>III', trailer, 4)
  if version != KOLY_VERSION or hdr_size != KOLY_SIZE:
    raise UdzoFormatError(f'{path}: invalid koly version/size ({version}, {hdr_size})')
  _run_off, data_off, data_len = struct.unpack_from('>QQQ', trailer, 16)
  df_ck_type, df_ck_bits, df_expected_crc = struct.unpack_from('>III', trailer, 80)
  xml_off, xml_len = struct.unpack_from('>QQ', trailer, 216)
  ms_ck_type, ms_ck_bits, ms_expected_crc = struct.unpack_from('>III', trailer, 352)
  sector_count = struct.unpack_from('>Q', trailer, 492)[0]
  payload_limit = file_size - KOLY_SIZE
  if data_len == 0 or data_off + data_len > payload_limit:
    raise UdzoFormatError(f'{path}: invalid DataFork bounds ({data_off}..{data_off + data_len})')
  if xml_len == 0 or xml_off + xml_len > payload_limit or xml_off < data_off + data_len:
    raise UdzoFormatError(f'{path}: invalid or overlapping XML bounds ({xml_off}..{xml_off + xml_len})')
  if df_ck_type == UDIF_CHECKSUM_TYPE_CRC32 and df_ck_bits == 32:
    actual_df_crc = zlib.crc32(dmg_bytes[data_off:data_off + data_len]) & 4294967295
    if actual_df_crc != df_expected_crc:
      raise UdzoFormatError(f'{path}: DataFork CRC-32 mismatch: got 0x{actual_df_crc:08x}, expected 0x{df_expected_crc:08x}')
  else:
    actual_df_crc = 0
  try:
    plist_obj = plistlib.loads(dmg_bytes[xml_off:xml_off + xml_len])
  except Exception as exc:
    raise UdzoFormatError(f'{path}: malformed UDIF XML plist: {exc}') from exc
  blkx_list = (plist_obj.get('resource-fork') or {}).get('blkx') or []
  if not blkx_list:
    raise UdzoFormatError(f'{path}: UDIF XML plist missing resource-fork.blkx entries')
  part_crc_buf = bytearray()
  primary_runs = []
  primary_sec_count = 0
  primary_expected_crc = 0
  zlib_chunks = 0
  zero_chunks = 0
  for idx, blkx_entry in enumerate(blkx_list):
    mish = blkx_entry.get('Data')
    if not isinstance(mish, (bytes, bytearray)) or len(mish) < MISH_HEADER_SIZE:
      raise UdzoFormatError(f'{path}: blkx[{idx}] missing 204-byte mish data')
    if mish[:4] != MISH_MAGIC:
      raise UdzoFormatError(f'{path}: blkx[{idx}] invalid mish magic {mish[:4]!r}')
    m_ver = struct.unpack_from('>I', mish, 4)[0]
    m_start_sec, m_sec_cnt = struct.unpack_from('>QQ', mish, 8)
    m_ck_type, m_ck_bits, m_crc = struct.unpack_from('>III', mish, 64)
    num_entries = struct.unpack_from('>I', mish, 200)[0]
    if m_ver != MISH_VERSION:
      raise UdzoFormatError(f'{path}: unsupported mish version {m_ver}')
    if len(mish) < MISH_HEADER_SIZE + num_entries * MISH_ENTRY_SIZE:
      raise UdzoFormatError(f'{path}: truncated mish chunk array in blkx[{idx}]')
    if m_ck_type == UDIF_CHECKSUM_TYPE_CRC32 and m_ck_bits == 32:
      part_crc_buf.extend(struct.pack('>I', m_crc))
    runs = []
    for r_i in range(num_entries):
      off = MISH_HEADER_SIZE + r_i * MISH_ENTRY_SIZE
      run_tuple = struct.unpack_from('>IIQQQQ', mish, off)
      runs.append(run_tuple)
      if run_tuple[0] == BLKX_ZLIB:
        zlib_chunks += 1
      elif run_tuple[0] in (BLKX_ZERO_FILL, BLKX_FREE):
        zero_chunks += 1
    if m_sec_cnt > primary_sec_count:
      primary_runs = runs
      primary_sec_count = m_sec_cnt + m_start_sec
      primary_expected_crc = m_crc if m_ck_type == UDIF_CHECKSUM_TYPE_CRC32 else 0
  if ms_ck_type == UDIF_CHECKSUM_TYPE_CRC32 and ms_ck_bits == 32 and part_crc_buf:
    actual_master_crc = zlib.crc32(bytes(part_crc_buf)) & 4294967295
    if actual_master_crc != ms_expected_crc:
      raise UdzoFormatError(f'{path}: MasterChecksum CRC-32 mismatch: got 0x{actual_master_crc:08x}, expected 0x{ms_expected_crc:08x}')
  else:
    actual_master_crc = 0
  reader = _UdzoVirtualBlockReader(dmg_bytes, primary_runs, primary_sec_count)
  calc_part_crc = reader.compute_uncompressed_crc32()
  if primary_expected_crc and calc_part_crc != primary_expected_crc:
    raise UdzoFormatError(f'{path}: mish uncompressed partition CRC-32 mismatch: got 0x{calc_part_crc:08x}, expected 0x{primary_expected_crc:08x}')
  pvd = reader.read_iso_sector(16)
  if pvd[0] != 1 or pvd[1:6] != b'CD001':
    raise UdzoFormatError(f'{path}: missing ISO 9660 Primary Volume Descriptor at LBA 16')
  vol_id = pvd[40:72].decode('ascii', errors='replace').strip()
  root_rec = pvd[156:190]
  root_lba = struct.unpack_from('<I', root_rec, 2)[0]
  root_len = struct.unpack_from('<I', root_rec, 10)[0]
  entries_map = {}
  sp_verified = False
  er_verified = False

  def _walk_dir(dir_lba, dir_byte_len, prefix, *, is_root):
    nonlocal sp_verified, er_verified
    num_secs = max(1, (dir_byte_len + ISO_SECTOR_SIZE - 1) // ISO_SECTOR_SIZE)
    for s_idx in range(num_secs):
      sec = reader.read_iso_sector(dir_lba + s_idx)
      pos = 0
      while pos < ISO_SECTOR_SIZE:
        rec_len = sec[pos]
        if rec_len == 0:
          break
        if pos + rec_len > ISO_SECTOR_SIZE or rec_len < 34:
          raise UdzoFormatError(f'Malformed ISO directory record at LBA {dir_lba + s_idx}+{pos}')
        rec = sec[pos:pos + rec_len]
        pos += rec_len
        ext_lba = struct.unpack_from('<I', rec, 2)[0]
        d_len = struct.unpack_from('<I', rec, 10)[0]
        flags = rec[25]
        fi_len = rec[32]
        fi_bytes = rec[33:33 + fi_len]
        sua_off = 33 + fi_len + (fi_len + 1) % 2
        inline_sua = rec[sua_off:]
        susp = _parse_susp_chain(reader, inline_sua)
        if is_root and fi_bytes == b'\x00':
          for sig, _ver, edata in susp:
            if sig == b'SP' and len(edata) >= 2 and (edata[:2] == b'\xbe\xef'):
              sp_verified = True
            elif sig == b'ER' and _RRIP_EXT_ID in edata:
              er_verified = True
        if fi_bytes in (b'\x00', b'\x01'):
          continue
        px_mode = None
        px_ino = 0
        nm_buf = bytearray()
        sl_records = []
        for sig, _ver, edata in susp:
          if sig == b'PX' and len(edata) >= 32:
            px_mode = struct.unpack_from('<I', edata, 0)[0]
            if len(edata) >= 40:
              px_ino = struct.unpack_from('<I', edata, 32)[0]
          elif sig == b'NM' and len(edata) >= 1:
            nm_flags = edata[0]
            if not nm_flags & 6:
              nm_buf.extend(edata[1:])
          elif sig == b'SL' and len(edata) >= 1:
            sl_records.append((edata[0], edata[1:]))
        if px_mode is None:
          raise UdzoFormatError(f'Directory entry {fi_bytes!r} missing Rock Ridge PX attributes')
        name = nm_buf.decode('utf-8') if nm_buf else fi_bytes.decode('ascii', errors='replace').split(';')[0]
        full_path = f'{prefix}/{name}' if prefix else f'/{name}'
        is_dir_entry = bool(flags & 2) or stat.S_ISDIR(px_mode)
        is_sym_entry = stat.S_ISLNK(px_mode)
        sym_target = _decode_rrip_sl(sl_records) if is_sym_entry or sl_records else ''
        info = RockRidgeEntryInfo(path=full_path, mode=px_mode, size=d_len, inode=px_ino, is_dir=is_dir_entry, is_symlink=is_sym_entry, symlink_target=sym_target, extent_lba=ext_lba)
        entries_map[full_path] = info
        if is_dir_entry and (not is_sym_entry):
          _walk_dir(ext_lba, d_len, full_path, is_root=False)
  _walk_dir(root_lba, root_len, '', is_root=True)
  if not sp_verified or not er_verified:
    raise UdzoFormatError(f"{path}: Rock Ridge SUSP SP(0xBEEF)/ER(RRIP_1991A) handshake missing on root '.'")
  if expect_applications_symlink:
    apps_entry = entries_map.get('/Applications')
    if apps_entry is None or not apps_entry.is_symlink or apps_entry.symlink_target != '/Applications':
      raise UdzoFormatError(f'{path}: missing or invalid /Applications symlink inside DMG (got {apps_entry!r})')
  top_apps = [e for p, e in entries_map.items() if p.count('/') == 1 and p.endswith('.app') and e.is_dir]
  if expected_app_name:
    want = f'/{expected_app_name}' if not expected_app_name.startswith('/') else expected_app_name
    if not want.endswith('.app'):
      want += '.app'
    if want not in entries_map:
      raise UdzoFormatError(f'{path}: expected bundle {want!r} not found in DMG (found {[a.path for a in top_apps]})')
  if require_executable_macho:
    for entry in entries_map.values():
      if entry.is_dir or entry.is_symlink or entry.size < 4:
        continue
      head4 = reader.read_bytes(entry.extent_lba * ISO_SECTOR_SIZE, 4)
      if head4 in MACHO_MAGICS:
        perm = entry.mode & 511
        if perm != 493:
          raise UdzoFormatError(f'{path}: Mach-O binary {entry.path!r} inside DMG has mode 0o{perm:03o} (expected 0o755)')
    for app_entry in top_apps:
      plist_entry = entries_map.get(f'{app_entry.path}/Contents/Info.plist')
      if plist_entry is not None and plist_entry.size > 0:
        plist_raw = reader.read_bytes(plist_entry.extent_lba * ISO_SECTOR_SIZE, plist_entry.size)
        info_dict = plistlib.loads(plist_raw)
        exe_name = str(info_dict.get('CFBundleExecutable') or '').strip()
        if exe_name:
          exe_entry = entries_map.get(f'{app_entry.path}/Contents/MacOS/{exe_name}')
          if exe_entry is None:
            raise UdzoFormatError(f'{path}: CFBundleExecutable {exe_name!r} missing under {app_entry.path}/Contents/MacOS/')
          if exe_entry.mode & 511 != 493:
            raise UdzoFormatError(f'{path}: main executable {exe_entry.path!r} lacks 0o755 permission (got 0o{exe_entry.mode & 511:03o})')
  return UdzoPayloadVerificationResult(path=path, file_size=file_size, uncompressed_bytes=primary_sec_count * UDIF_SECTOR_SIZE, sector_count=sector_count, chunk_count=len(reader._runs), zlib_chunks=zlib_chunks, zero_chunks=zero_chunks, data_fork_crc32=actual_df_crc, partition_crc32=calc_part_crc, master_crc32=actual_master_crc, volume_id=vol_id, entries=entries_map)

def main(argv=None):
  import sys
  args = list(sys.argv[1:] if argv is None else argv)
  if not args or args[0] in ('-h', '--help'):
    print(_ac_get_tpl('tpl_301'), file=sys.stderr)
    return 0 if args else 2
  if args[0] == 'verify':
    if len(args) != 2:
      print('Usage: python3 -m src.udif_dmg_writer verify <output.dmg>', file=sys.stderr)
      return 2
    rep = verify_udzo_payload(args[1])
    print(f'Verified UDZO DMG: {rep.path} ({rep.file_size} B -> {rep.uncompressed_bytes} B, zlib={rep.zlib_chunks}, sparse={rep.zero_chunks}, entries={len(rep.entries)})')
    return 0
  vol_name = ''
  filtered = []
  idx = 0
  while idx < len(args):
    tok = args[idx]
    if tok == '--volume-name' and idx + 1 < len(args):
      vol_name = args[idx + 1]
      idx += 2
      continue
    if tok.startswith('--volume-name='):
      vol_name = tok.split('=', 1)[1]
      idx += 1
      continue
    filtered.append(tok)
    idx += 1
  if filtered and filtered[0] in ('dmg', 'build', 'create'):
    filtered = filtered[1:]
  if len(filtered) != 2:
    print('Expected `<input.iso|App.app> <output.dmg>` arguments.', file=sys.stderr)
    return 2
  src_p = Path(filtered[0])
  dst_p = Path(filtered[1])
  if src_p.is_dir():
    create_udzo_dmg(src_p, dst_p, volume_name=vol_name, deterministic=False)
  else:
    compress_raw_image_to_udzo(src_p, dst_p, volume_name=vol_name, deterministic=False)
  return 0
if __name__ == '__main__':
  raise SystemExit(main())
