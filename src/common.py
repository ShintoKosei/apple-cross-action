# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations
import hashlib
import hmac
import http.client
import json
import os
import platform
import posixpath
import re
import shutil
import ssl
import subprocess
import tarfile
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Iterable, Mapping, Sequence
APPLE_SDK_SLA_URL = 'https://www.apple.com/legal/sla/docs/xcode.pdf'
DEFAULT_RETRY_STATUSES = (408, 429, 500, 502, 503, 504)
DEFAULT_USER_AGENT = 'apple-cross-action/2.0'
LLVM_PREFERRED_VERSIONS = ('21', '20', '19', '18')
_WSL_DRVFS_PREFIX_RE = re.compile('^/mnt/[a-zA-Z](?:/|$)')
_WIN_DRIVE_PREFIX_RE = re.compile('^[A-Za-z]:[\\\\/]')
_SWIFT_BUNDLE_PATH_RE = re.compile('(?:^|[\\\\/])swift(?:-[^\\\\/]*)?[\\\\/]usr[\\\\/]bin(?:[\\\\/]|$)', re.IGNORECASE)

def log_info(message):
  print(f'[macos-cross-action] {message}', flush=True)

def log_warn(message):
  print(f'[macos-cross-action] WARNING: {message}', file=sys.stderr, flush=True)

def log_error(message):
  print(f'[macos-cross-action] ERROR: {message}', file=sys.stderr, flush=True)

def mask_secret(secret):
  if not secret or not isinstance(secret, str):
    return
  if os.environ.get('GITHUB_ACTIONS', '').strip().lower() != 'true':
    return
  for line in secret.splitlines():
    if line:
      print(f'::add-mask::{line}', flush=True)

def redact_url(url):
  raw = str(url or '').strip()
  if not raw:
    return ''
  try:
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme and parsed.hostname:
      host = parsed.hostname
      if ':' in host and (not host.startswith('[')):
        host = f'[{host}]'
      try:
        port = parsed.port
      except ValueError:
        port = None
      netloc = f'{host}:{port}' if port is not None else host
      return f'{parsed.scheme}://{netloc}{parsed.path}'
  except ValueError:
    pass
  no_frag = raw.split('#', 1)[0]
  no_query = no_frag.split('?', 1)[0]
  return re.sub('://[^/@\\s]+@', '://', no_query)

def validate_https_url(url, field_name='url'):
  cleaned = str(url or '').strip()
  if not cleaned:
    raise ValueError(f'{field_name} must be a non-empty https:// URL')
  try:
    parsed = urllib.parse.urlsplit(cleaned)
    _ = parsed.port
  except ValueError as exc:
    raise ValueError(f'{field_name} is not a valid https:// URL ({redact_url(cleaned)!r})') from exc
  if parsed.scheme.lower() != 'https' or not parsed.hostname:
    raise ValueError(f'{field_name} must use https:// with a valid hostname (got {redact_url(cleaned)!r})')
  return cleaned

def get_host_arch():
  raw = platform.machine().lower().strip()
  if raw in ('x86_64', 'amd64', 'x64'):
    return 'x86_64'
  if raw in ('aarch64', 'arm64', 'armv8l', 'armv8'):
    return 'aarch64'
  if raw in ('loongarch64', 'la64'):
    return 'loongarch64'
  if raw in ('riscv64', 'riscv64gc', 'rv64'):
    return 'riscv64'
  if raw in ('armv7l', 'armv7', 'armhf'):
    return 'armv7'
  return raw

def _parse_macos_version_tuple(version):
  cleaned = version.strip().lstrip('vV')
  nums = [int(n) for n in re.findall('\\d+', cleaned)[:2]]
  if not nums:
    return (0, 0)
  if len(nums) == 1:
    return (nums[0], 0)
  return (nums[0], nums[1])

def resolve_effective_deployment_target(requested, *, install_nsh=False, workspace_dir=None):
  ws = Path(workspace_dir) if workspace_dir is not None else Path(os.environ.get('GITHUB_WORKSPACE', '').strip() or os.getcwd())
  nsh_detected = bool(install_nsh) or (ws / 'nsh.json').is_file()
  effective = requested.strip() or '13.0'
  if nsh_detected and _parse_macos_version_tuple(effective) < (14, 0):
    log_info(f'Native Shell (nsh) detected; raising MACOSX_DEPLOYMENT_TARGET from {effective} to 14.0 (AppKit NSView DisplayLink requires macOS 14.0+).')
    effective = '14.0'
  return (effective, nsh_detected)

def is_github_actions(environ=None):
  env = os.environ if environ is None else environ
  if env.get('GITHUB_ACTIONS', '').strip().lower() == 'true':
    return True
  if env.get('GITHUB_ENV', '').strip():
    return True
  return False
DEFAULT_HARMONYBREW_ROOT = '/storage/Users/currentUser/.harmonybrew'

def is_harmonyos_environment(environ=None, *, sys_platform=None, uname_sysname=None, harmonybrew_path=DEFAULT_HARMONYBREW_ROOT, system_param_dir='/system/etc/param'):
  env = os.environ if environ is None else environ
  override = env.get('APPLE_CROSS_HOST_OVERRIDE', '').strip().lower()
  if override:
    return override in ('harmonyos', 'openharmony', 'harmonyos-arm64', 'ohos')
  flag = env.get('APPLE_CROSS_HARMONYOS', '').strip().lower()
  if flag in ('1', 'true', 'yes', 'on'):
    return True
  if flag in ('0', 'false', 'no', 'off'):
    return False
  eff_plat = (sys.platform if sys_platform is None else sys_platform).strip().lower()
  if eff_plat == 'openharmony':
    return True
  eff_uname = uname_sysname
  if eff_uname is None and hasattr(os, 'uname'):
    try:
      eff_uname = os.uname().sysname
    except OSError:
      eff_uname = ''
  eff_uname_norm = (eff_uname or '').strip().lower()
  if eff_uname_norm in ('harmonyos', 'openharmony') or eff_uname_norm.startswith(('harmonyos', 'openharmony')):
    return True
  if env.get('HARMONYBREW_PREFIX', '').strip() or env.get('APPLE_CROSS_HARMONYBREW_ROOT', '').strip():
    return True
  try:
    if harmonybrew_path and Path(harmonybrew_path).is_dir():
      return True
  except OSError:
    pass
  home_val = env.get('HOME', '').strip()
  if home_val:
    try:
      if (Path(home_val) / '.harmonybrew').is_dir():
        return True
    except OSError:
      pass
  try:
    if system_param_dir and Path(system_param_dir).is_dir():
      return True
  except OSError:
    pass
  return False

def is_ashell_environment(environ=None, *, sys_platform=None):
  env = os.environ if environ is None else environ
  override = env.get('APPLE_CROSS_HOST_OVERRIDE', '').strip().lower()
  if override:
    return override in ('ios-ashell', 'ios-ashell-wasi', 'ashell', 'a-shell')
  flag = env.get('APPLE_CROSS_ASHELL', '').strip().lower()
  if flag in ('1', 'true', 'yes', 'on'):
    return True
  if flag in ('0', 'false', 'no', 'off'):
    return False
  eff_plat = (sys.platform if sys_platform is None else sys_platform).strip().lower()
  if eff_plat == 'ios':
    return True
  if env.get('ASHELL_ENV', '').strip():
    return True
  if env.get('APP_SANDBOX_CONTAINER_ID', '').strip() and eff_plat != 'win32':
    return True
  return False

def find_wasi_runtime(environ=None):
  env = os.environ if environ is None else environ
  explicit = env.get('APPLE_CROSS_WASI_RUNTIME', '').strip()
  if explicit and Path(explicit).is_file():
    return explicit
  search_path = env.get('PATH', '')
  for name in ('wasmtime', 'iwasm', 'wasmer'):
    if os.name == 'nt':
      found = shutil.which(f'{name}.exe', path=search_path) or shutil.which(name, path=search_path)
    else:
      found = which_linux_tool(name, path=search_path)
    if found and Path(found).is_file():
      return found
  home_dir = env.get('HOME', '').strip()
  if home_dir:
    cand = Path(home_dir) / '.wasmtime' / 'bin' / ('wasmtime.exe' if os.name == 'nt' else 'wasmtime')
    try:
      if cand.is_file():
        return str(cand)
    except OSError:
      pass
  return None

def is_wsl_environment(environ=None, interop_path='/proc/sys/fs/binfmt_misc/WSLInterop', proc_version_path='/proc/version'):
  env = os.environ if environ is None else environ
  if env.get('WSL_DISTRO_NAME', '').strip() or env.get('WSL_INTEROP', '').strip():
    return True
  try:
    if Path(interop_path).exists():
      return True
  except OSError:
    pass
  try:
    pv = Path(proc_version_path)
    if pv.is_file():
      text = pv.read_text(encoding='utf-8', errors='ignore').lower()
      if 'microsoft' in text or 'wsl' in text:
        return True
  except OSError:
    pass
  return False

def _parse_mount_entries(mounts_text):
  entries = []
  for raw_line in mounts_text.splitlines():
    line = raw_line.strip()
    if not line or line.startswith('#'):
      continue
    if ' - ' in line:
      left, right = line.split(' - ', 1)
      left_parts = left.split()
      right_parts = right.split()
      if len(left_parts) >= 5 and len(right_parts) >= 1:
        mount_point = left_parts[4].replace('\\040', ' ')
        fstype = right_parts[0]
        entries.append((mount_point, fstype))
    else:
      parts = line.split()
      if len(parts) >= 3:
        mount_point = parts[1].replace('\\040', ' ')
        fstype = parts[2]
        entries.append((mount_point, fstype))
  return entries

def _read_system_mounts():
  if os.name == 'nt':
    return ''
  for candidate in ('/proc/self/mountinfo', '/proc/mounts'):
    try:
      p = Path(candidate)
      if p.is_file():
        return p.read_text(encoding='utf-8', errors='ignore')
    except OSError:
      continue
  return ''

def is_drvfs_or_9p_path(path, mounts_text=None):
  raw = str(path).strip().replace('\\', '/')
  if not raw:
    return False
  expanded = os.path.expanduser(raw).replace('\\', '/')
  norm_posix = posixpath.normpath(expanded) if expanded.startswith('/') else expanded
  if _WSL_DRVFS_PREFIX_RE.match(norm_posix):
    return True
  text = _read_system_mounts() if mounts_text is None else mounts_text
  if not text:
    return False
  target = norm_posix
  if not target.startswith('/') and os.name != 'nt':
    target = posixpath.normpath(os.path.abspath(expanded))
  if not target.startswith('/'):
    return False
  best_mount = ''
  best_fstype = ''
  for mount_point, fstype in _parse_mount_entries(text):
    mp = posixpath.normpath(mount_point)
    if mp == '/':
      matched = True
    else:
      matched = target == mp or target.startswith(mp + '/')
    if matched and len(mp) >= len(best_mount):
      best_mount = mp
      best_fstype = fstype.lower()
  if not best_fstype:
    return False
  return best_fstype == '9p' or best_fstype.startswith('9p') or 'drvfs' in best_fstype

def resolve_local_cache_dir(requested_dir=None, *, strict_drvfs=False, home_dir=None, mounts_text=None):
  base_home = Path(home_dir) if home_dir is not None else Path.home()
  default_cache = base_home / '.cache' / 'macos-cross'
  req_str = str(requested_dir).strip() if requested_dir is not None and str(requested_dir).strip() else os.environ.get('APPLE_CROSS_CACHE_DIR', '').strip() or os.environ.get('MACOS_CROSS_CACHE_DIR', '').strip()
  from src.host_adapter import is_android_fuse_path
  if req_str:
    expanded_req = os.path.expanduser(req_str)
    if is_android_fuse_path(expanded_req, mounts_text=mounts_text):
      reason = f'Cache directory {req_str!r} is on Android FUSE/sdcardfs shared storage. Android shared storage lacks `chmod +x` execution permissions and POSIX symlinks.'
      if strict_drvfs:
        raise ValueError(f'{reason} Re-run with `--cache-dir ~/.cache/macos-cross` on Termux app-private storage.')
      log_warn(f'{reason} Falling back to native app-private cache directory: {default_cache}')
      if is_android_fuse_path(default_cache, mounts_text=mounts_text):
        raise ValueError(f'Fallback cache directory {default_cache} is also on Android FUSE/sdcardfs. Pass `--cache-dir` inside Termux `$HOME/.cache/macos-cross`.')
      return default_cache
    if is_drvfs_or_9p_path(expanded_req, mounts_text=mounts_text):
      reason = f'Cache directory {req_str!r} is on a Windows DrvFS/9p mount. NTFS case-insensitivity and 9p symlink translation break Apple SDK `.framework/Versions/Current` symlinks and hurt build I/O.'
      if strict_drvfs:
        raise ValueError(f'{reason} Re-run with `--cache-dir ~/.cache/macos-cross` on native Linux ext4.')
      log_warn(f'{reason} Falling back to native ext4 cache directory: {default_cache}')
      if is_drvfs_or_9p_path(default_cache, mounts_text=mounts_text):
        raise ValueError(f'Fallback cache directory {default_cache} is also on DrvFS/9p. Pass `--cache-dir` pointing to a native Linux ext4 path (e.g. ~/.cache/macos-cross).')
      return default_cache
    return Path(expanded_req)
  if is_android_fuse_path(default_cache, mounts_text=mounts_text):
    raise ValueError(f'Default cache directory {default_cache} is on Android FUSE/sdcardfs shared storage. Pass `--cache-dir` inside Termux app-private storage (e.g. /data/data/com.termux/files/home/.cache/macos-cross).')
  if is_drvfs_or_9p_path(default_cache, mounts_text=mounts_text):
    raise ValueError(f'Default cache directory {default_cache} is on a DrvFS/9p mount. NTFS case-insensitivity breaks Apple SDK `.framework/Versions/Current` symlinks; pass `--cache-dir` on a native Linux ext4 filesystem.')
  return default_cache

def _split_path_entries(raw_path):
  if not raw_path:
    return ([], os.pathsep)
  if ';' in raw_path:
    return (raw_path.split(';'), ';')
  if os.name == 'nt' and _WIN_DRIVE_PREFIX_RE.match(raw_path):
    return ([raw_path], ';')
  if ':' in raw_path:
    return (raw_path.split(':'), ':')
  sep = ':' if raw_path.startswith('/') else os.pathsep
  return ([raw_path], sep)

def sanitize_wsl_path(raw_path=None, *, is_wsl=None):
  current = os.environ.get('PATH', '') if raw_path is None else raw_path
  wsl = is_wsl_environment() if is_wsl is None else is_wsl
  if not wsl:
    return current
  entries, sep = _split_path_entries(current)
  cleaned = []
  seen = set()
  for entry in entries:
    trimmed = entry.strip()
    if not trimmed:
      continue
    unquoted = trimmed.strip('"').strip("'")
    norm = unquoted.replace('\\', '/')
    if _WSL_DRVFS_PREFIX_RE.match(norm):
      continue
    if norm.lower().endswith('.exe'):
      continue
    if unquoted not in seen:
      seen.add(unquoted)
      cleaned.append(unquoted)
  return sep.join(cleaned)

def which_linux_tool(name, *, path=None, is_wsl=None):
  wsl = is_wsl_environment() if is_wsl is None else is_wsl
  raw_path = os.environ.get('PATH', '') if path is None else path
  if not wsl:
    return shutil.which(name, path=raw_path)
  sanitized = sanitize_wsl_path(raw_path, is_wsl=True)
  entries, _sep = _split_path_entries(sanitized)
  for entry in entries:
    if not entry:
      continue
    candidate = Path(entry) / name
    if str(candidate).replace('\\', '/').lower().endswith('.exe'):
      continue
    if is_drvfs_or_9p_path(str(candidate), mounts_text=''):
      continue
    try:
      if candidate.is_file():
        if os.name == 'nt' or os.access(candidate, os.X_OK):
          return str(candidate)
    except OSError:
      continue
  return None

def _is_swift_bundled_tool(path_str):
  return bool(_SWIFT_BUNDLE_PATH_RE.search(path_str))

def _is_usable_executable(candidate):
  try:
    if not candidate.is_file():
      return False
    return os.name == 'nt' or os.access(candidate, os.X_OK)
  except OSError:
    return False

def find_llvm_tool(stem, *, preferred_versions=LLVM_PREFERRED_VERSIONS, extra_dirs=None, is_wsl=None, path=None, include_system_dirs=True):
  wsl = is_wsl_environment() if is_wsl is None else is_wsl
  raw_path = os.environ.get('PATH', '') if path is None else path
  sanitized_path = sanitize_wsl_path(raw_path, is_wsl=wsl) if wsl else raw_path
  path_entries, _ = _split_path_entries(sanitized_path)
  search_dirs = []
  if extra_dirs:
    for d in extra_dirs:
      p = Path(d)
      if p not in search_dirs:
        search_dirs.append(p)
  if include_system_dirs:
    if is_harmonyos_environment():
      hb_roots = []
      for raw_r in (os.environ.get('APPLE_CROSS_HARMONYBREW_ROOT', '').strip(), os.environ.get('HARMONYBREW_PREFIX', '').strip(), DEFAULT_HARMONYBREW_ROOT, str(Path.home() / '.harmonybrew')):
        if raw_r:
          rp = Path(raw_r)
          if rp.is_dir() and rp not in hb_roots:
            hb_roots.append(rp)
      for root in hb_roots:
        for rel in ('opt/llvm/bin', 'opt/lld/bin', 'bin'):
          cand_dir = root / rel
          if cand_dir.is_dir() and cand_dir not in search_dirs:
            search_dirs.append(cand_dir)
    termux_prefix = os.environ.get('PREFIX', '').strip()
    if termux_prefix and 'com.termux' in termux_prefix.replace('\\', '/'):
      tp_bin = Path(termux_prefix) / 'bin'
      if tp_bin.is_dir() and tp_bin not in search_dirs:
        search_dirs.append(tp_bin)
    if os.name == 'nt':
      from src.host_adapter import _iter_windows_search_dirs
      for wd in _iter_windows_search_dirs():
        if wd not in search_dirs:
          search_dirs.append(wd)
  for entry in path_entries:
    if not entry:
      continue
    if wsl and (_WSL_DRVFS_PREFIX_RE.match(entry.replace('\\', '/')) or entry.lower().endswith('.exe')):
      continue
    p = Path(entry)
    if p not in search_dirs:
      search_dirs.append(p)
  swift_fallback = None

  def _check_candidate(cand):
    nonlocal swift_fallback
    cand_str = str(cand)
    if wsl and cand_str.replace('\\', '/').lower().endswith('.exe'):
      return None
    if not _is_usable_executable(cand):
      return None
    if _is_swift_bundled_tool(cand_str):
      if swift_fallback is None:
        swift_fallback = cand_str
      return None
    return cand_str
  suffixes = ('.exe', '') if os.name == 'nt' else ('',)
  for ver in preferred_versions:
    for suf in suffixes:
      versioned_name = f'{stem}-{ver}{suf}'
      for d in search_dirs:
        hit = _check_candidate(d / versioned_name)
        if hit:
          return hit
    if include_system_dirs and os.name != 'nt':
      llvm_dir_cand = Path(f'/usr/lib/llvm-{ver}/bin') / stem
      hit = _check_candidate(llvm_dir_cand)
      if hit:
        return hit
  for suf in suffixes:
    for d in search_dirs:
      hit = _check_candidate(d / f'{stem}{suf}')
      if hit:
        return hit
  return swift_fallback

def get_input(name, default=''):
  normalized = name.strip()
  candidates = [f'INPUT_{normalized.upper()}', f"INPUT_{normalized.upper().replace('_', '-')}", f"INPUT_{normalized.upper().replace('-', '_')}"]
  seen = set()
  for env_key in candidates:
    if env_key in seen:
      continue
    seen.add(env_key)
    value = os.environ.get(env_key)
    if value is not None:
      stripped = value.strip()
      if stripped != '':
        return stripped
  return default

def get_bool_input(name, default=False):
  raw = get_input(name, 'true' if default else 'false').lower()
  return raw in ('true', '1', 'yes', 'on')

def _format_github_file_entry(name, value):
  if '\n' in value or '\r' in value:
    delimiter = f'__MACOS_CROSS_EOF_{uuid.uuid4().hex}__'
    return f'{name}<<{delimiter}\n{value}\n{delimiter}\n'
  return f'{name}={value}\n'

def append_github_env(name, value):
  str_val = str(value)
  os.environ[name] = str_val
  env_file = os.environ.get('GITHUB_ENV', '').strip()
  if env_file:
    with open(env_file, 'a', encoding='utf-8') as fh:
      fh.write(_format_github_file_entry(name, str_val))

def append_github_path(dir_path):
  str_path = str(dir_path)
  current_path = os.environ.get('PATH', '')
  parts = current_path.split(os.pathsep) if current_path else []
  if str_path not in parts:
    os.environ['PATH'] = f'{str_path}{os.pathsep}{current_path}' if current_path else str_path
  path_file = os.environ.get('GITHUB_PATH', '').strip()
  if path_file:
    with open(path_file, 'a', encoding='utf-8') as fh:
      fh.write(f'{str_path}\n')

def set_github_output(name, value):
  str_val = str(value)
  output_file = os.environ.get('GITHUB_OUTPUT', '').strip()
  if output_file:
    with open(output_file, 'a', encoding='utf-8') as fh:
      fh.write(_format_github_file_entry(name, str_val))

def get_scrub_manifest_path():
  override = os.environ.get('MACOS_CROSS_SCRUB_MANIFEST', '').strip()
  if override:
    return Path(os.path.abspath(override))
  runner_temp = os.environ.get('RUNNER_TEMP', '').strip()
  base = Path(runner_temp) if runner_temp else Path(tempfile.gettempdir())
  return base / '.macos-cross-scrub-paths'

def register_scrub_path(path):
  abs_path = os.path.abspath(str(path))
  manifest_path = get_scrub_manifest_path()
  manifest_path.parent.mkdir(parents=True, exist_ok=True)
  existing = []
  if manifest_path.exists():
    try:
      existing = [line.strip() for line in manifest_path.read_text(encoding='utf-8').splitlines() if line.strip()]
    except OSError:
      existing = []
  if abs_path not in existing:
    existing.append(abs_path)
  manifest_path.write_text('\n'.join(existing) + '\n', encoding='utf-8')
  state_file = os.environ.get('GITHUB_STATE', '').strip()
  if state_file:
    delimiter = f'__MACOS_CROSS_SCRUB_{uuid.uuid4().hex}__'
    with open(state_file, 'a', encoding='utf-8') as fh:
      fh.write(f'SCRUB_MANIFEST_PATH={manifest_path}\n')
      fh.write(f'SCRUB_PATHS<<{delimiter}\n')
      fh.write('\n'.join(existing) + '\n')
      fh.write(f'{delimiter}\n')
  return Path(abs_path)

def enforce_apple_sdk_license(accept_value, local_sdk_path='', *, skip_sdk=False, sdk_mode='full', sdk_archive_url=''):
  if str(local_sdk_path).strip():
    return
  norm_mode = str(sdk_mode or 'full').strip().lower()
  has_archive_url = bool(str(sdk_archive_url).strip())
  if skip_sdk and (not has_archive_url):
    return
  if norm_mode == 'minimal-stubs' and (not has_archive_url):
    return
  if str(accept_value).strip().lower() == 'true':
    return
  log_error(f"Apple SDK license acceptance is required before downloading or staging Apple Command Line Tools SDK components.\nReview the Apple Xcode and Apple SDKs Agreement at: {APPLE_SDK_SLA_URL}\nSet `accept-apple-sdk-license: 'true'` (or `--accept-apple-sdk-license` in local CLI) if you accept these terms, use `skip-sdk: 'true'` / `sdk-mode: 'minimal-stubs'` when no Apple SDK download is required, or provide a pre-staged SDK directory via `local-sdk-path`.")
  raise SystemExit(1)

def _escape_gh_cmd_data(value):
  return value.replace('%', '%25').replace('\r', '%0D').replace('\n', '%0A')

def _escape_gh_cmd_prop(value):
  return _escape_gh_cmd_data(value).replace(':', '%3A').replace(',', '%2C')

def emit_github_annotation(level, message, *, file='', line=None, col=None, title='', emit=None):
  norm_level = level.strip().lower()
  if norm_level not in ('error', 'warning', 'notice'):
    norm_level = 'warning'
  props = []
  if file.strip():
    props.append(f'file={_escape_gh_cmd_prop(file.strip())}')
  if line is not None and int(line) > 0:
    props.append(f'line={int(line)}')
  if col is not None and int(col) > 0:
    props.append(f'col={int(col)}')
  if title.strip():
    props.append(f'title={_escape_gh_cmd_prop(title.strip())}')
  prop_str = ' ' + ','.join(props) if props else ''
  formatted = f'::{norm_level}{prop_str}::{_escape_gh_cmd_data(str(message))}'
  should_emit = is_github_actions() if emit is None else bool(emit)
  if should_emit:
    print(formatted, flush=True)
  return formatted

def parse_info_plist_extra(raw):
  if raw is None:
    return {}
  if isinstance(raw, Mapping):
    return {str(k): v for k, v in raw.items()}
  text = str(raw).strip()
  if not text:
    return {}
  if text.startswith('{'):
    parsed = json.loads(text)
    if not isinstance(parsed, dict):
      raise ValueError('info-plist-extra JSON must be a top-level object')
    return {str(k): v for k, v in parsed.items()}
  result = {}
  for raw_line in text.splitlines():
    line = raw_line.strip()
    if not line or line.startswith('#'):
      continue
    if '=' not in line:
      raise ValueError(f'Invalid info-plist-extra entry {line!r}; expected JSON object or KEY=VALUE lines')
    key, raw_val = line.split('=', 1)
    k = key.strip()
    v = raw_val.strip()
    if not k:
      raise ValueError(f'Empty key in info-plist-extra entry {line!r}')
    low = v.lower()
    coerced: object
    if low == 'true':
      coerced = True
    elif low == 'false':
      coerced = False
    elif v.startswith(('{', '[', '"')):
      try:
        coerced = json.loads(v)
      except json.JSONDecodeError:
        coerced = v
    elif re.fullmatch('-?\\d+', v):
      coerced = int(v)
    else:
      coerced = v
    result[k] = coerced
  return result

class _SafeAuthRedirectHandler(urllib.request.HTTPRedirectHandler):

  def redirect_request(self, req, fp, code, msg, headers, newurl):
    new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
    if new_req is None:
      return None
    old_host = (urllib.parse.urlsplit(req.full_url).hostname or '').lower()
    new_host = (urllib.parse.urlsplit(newurl).hostname or '').lower()
    if old_host and new_host and (old_host != new_host):
      new_req.remove_header('Authorization')
      new_req.remove_header('authorization')
      new_req.unredirected_hdrs.pop('Authorization', None)
      new_req.unredirected_hdrs.pop('authorization', None)
    return new_req
_ORIG_URLOPEN = urllib.request.urlopen

def _open_url(req, *, timeout):
  if urllib.request.urlopen is not _ORIG_URLOPEN:
    return urllib.request.urlopen(req, timeout=timeout)
  from src.host_adapter import configure_host_tls
  ca_file = configure_host_tls()
  handlers = [_SafeAuthRedirectHandler()]
  if ca_file and Path(ca_file).is_file():
    ssl_ctx = ssl.create_default_context(cafile=ca_file)
    handlers.append(urllib.request.HTTPSHandler(context=ssl_ctx))
  opener = urllib.request.build_opener(*handlers)
  return opener.open(req, timeout=timeout)

def tar_extractall_compat(tf, path, *, members=None):
  kwargs = {'path': path}
  if members is not None:
    kwargs['members'] = list(members)
  if hasattr(tarfile, 'tar_filter'):
    kwargs['filter'] = 'tar'
  tf.extractall(**kwargs)

def tar_extract_member_compat(tf, member, path):
  if hasattr(tarfile, 'tar_filter'):
    tf.extract(member, path=path, filter='tar')
  else:
    tf.extract(member, path=path)

def http_request_with_retry(url, *, headers=None, timeout=60.0, max_retries=5, base_delay=1.0, method='GET', retry_statuses=DEFAULT_RETRY_STATUSES):
  req_headers = {'User-Agent': DEFAULT_USER_AGENT}
  if headers:
    req_headers.update(headers)
  attempt = 0
  while True:
    req = urllib.request.Request(url, headers=req_headers, method=method)
    try:
      return _open_url(req, timeout=timeout)
    except urllib.error.HTTPError as err:
      should_retry = err.code in retry_statuses and attempt < max_retries
      if not should_retry:
        raise
      retry_after = err.headers.get('Retry-After') if err.headers else None
      delay = base_delay * 2 ** attempt
      if retry_after and retry_after.isdigit():
        delay = min(max(float(retry_after), delay), 60.0)
      log_warn(f'HTTP {err.code} fetching {redact_url(url)}; retrying in {delay:.1f}s (attempt {attempt + 1}/{max_retries})')
      err.close()
      time.sleep(delay)
      attempt += 1
    except (urllib.error.URLError, TimeoutError, OSError) as err:
      if attempt >= max_retries:
        raise
      delay = base_delay * 2 ** attempt
      log_warn(f'Network error ({err}) fetching {redact_url(url)}; retrying in {delay:.1f}s (attempt {attempt + 1}/{max_retries})')
      time.sleep(delay)
      attempt += 1

def verify_sha256(path, expected_hex):
  file_path = Path(path)
  expected = expected_hex.strip().lower()
  if len(expected) != 64 or any((c not in '0123456789abcdef' for c in expected)):
    raise ValueError(f'Invalid expected SHA-256 hex digest: {expected_hex!r}')
  hasher = hashlib.sha256()
  with open(file_path, 'rb') as fh:
    while True:
      chunk = fh.read(1024 * 1024)
      if not chunk:
        break
      hasher.update(chunk)
  actual = hasher.hexdigest().lower()
  if not hmac.compare_digest(actual, expected):
    raise ValueError(f'SHA-256 mismatch for {file_path}: expected {expected}, got {actual}')
  return actual

def download_file(url, dest, *, expected_sha256='', headers=None, timeout=300.0, max_retries=5, base_delay=1.0):
  dest_path = Path(dest)
  dest_path.parent.mkdir(parents=True, exist_ok=True)
  part_path = dest_path.with_name(f'{dest_path.name}.part.{uuid.uuid4().hex[:8]}')
  attempt = 0
  while True:
    existing_bytes = part_path.stat().st_size if part_path.is_file() else 0
    req_headers = dict(headers) if headers else {}
    if existing_bytes > 0:
      req_headers['Accept-Encoding'] = 'identity'
      req_headers['Range'] = f'bytes={existing_bytes}-'
    try:
      with http_request_with_retry(url, headers=req_headers or None, timeout=timeout, max_retries=max_retries, base_delay=base_delay) as resp:
        status = getattr(resp, 'status', None)
        if status is None and hasattr(resp, 'getcode'):
          status = resp.getcode()
        if existing_bytes > 0 and status == 206:
          mode = 'ab'
          base_bytes = existing_bytes
        else:
          mode = 'wb'
          base_bytes = 0
        raw_cl = None
        resp_headers = getattr(resp, 'headers', None)
        if resp_headers is not None and hasattr(resp_headers, 'get'):
          raw_cl = resp_headers.get('Content-Length')
        with open(part_path, mode) as out:
          shutil.copyfileobj(resp, out, length=1024 * 1024)
        if raw_cl is not None:
          try:
            expected_chunk = int(str(raw_cl).strip())
          except ValueError:
            expected_chunk = -1
          actual_chunk = (part_path.stat().st_size if part_path.is_file() else 0) - base_bytes
          if expected_chunk > 0 and actual_chunk < expected_chunk:
            raise http.client.IncompleteRead(b'', expected_chunk - actual_chunk)
      break
    except urllib.error.HTTPError as err:
      if err.code == 416 and existing_bytes > 0:
        err.close()
        break
      part_path.unlink(missing_ok=True)
      raise
    except (OSError, http.client.HTTPException, urllib.error.URLError) as err:
      kept = part_path.stat().st_size if part_path.is_file() else 0
      made_progress = kept > existing_bytes
      if not made_progress and attempt >= max_retries:
        part_path.unlink(missing_ok=True)
        raise
      if made_progress:
        attempt = 0
        delay = min(base_delay, 0.5)
      else:
        delay = base_delay * 2 ** attempt
        attempt += 1
      log_warn(f"Stream error ({err}) downloading {redact_url(url)}; resuming from {kept} byte(s) in {delay:.1f}s ({('progress-reset' if made_progress else f'attempt {attempt}/{max_retries}')})")
      time.sleep(delay)
  try:
    if expected_sha256.strip():
      verify_sha256(part_path, expected_sha256)
    os.replace(part_path, dest_path)
  except Exception:
    part_path.unlink(missing_ok=True)
    raise
  return dest_path

def get_work_dir(explicit='', prefix='macos-cross-', *, register_scrub=None):
  if explicit.strip():
    work = Path(os.path.abspath(explicit.strip()))
    work.mkdir(parents=True, exist_ok=True)
  else:
    base = os.environ.get('RUNNER_TEMP', '').strip() or tempfile.gettempdir()
    Path(base).mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=prefix, dir=base))
  should_scrub = is_github_actions() if register_scrub is None else register_scrub
  if should_scrub:
    register_scrub_path(work)
  return work
_RCODESIGN_FIGMENT_CONFLICT_VARS = frozenset({'RCODESIGN_PATH', 'RCODESIGN_BIN'})
_WIN_DRIVE_ABS_RE = re.compile('^[A-Za-z]:[\\\\/]')

def format_rcodesign_entitlements_arg(path, *, scope='main'):
  raw = str(path).strip()
  if not raw:
    return raw
  if _WIN_DRIVE_ABS_RE.match(raw):
    return f'{scope}:{raw}'
  if os.name == 'nt' and len(raw) >= 2 and raw[0].isalpha() and (raw[1] == ':'):
    return f'{scope}:{raw}'
  return raw

def strip_rcodesign_figment_env(environ=None):
  src_env = os.environ if environ is None else environ
  return {k: v for k, v in src_env.items() if k.upper() not in _RCODESIGN_FIGMENT_CONFLICT_VARS}

def run_cmd(args, *, cwd=None, env=None, check=True, capture_output=False):
  proc_env = dict(os.environ if env is None else env)
  if args and Path(str(args[0])).stem.lower() == 'rcodesign':
    proc_env = strip_rcodesign_figment_env(proc_env)
  ld_preload = proc_env.get('LD_PRELOAD', '')
  if 'libtermux-exec' in ld_preload:
    cleaned_preload = ':'.join((p for p in ld_preload.replace(' ', ':').split(':') if p and 'libtermux-exec' not in p))
    if cleaned_preload:
      proc_env['LD_PRELOAD'] = cleaned_preload
    else:
      proc_env.pop('LD_PRELOAD', None)
  if is_wsl_environment(proc_env):
    proc_env['PATH'] = sanitize_wsl_path(proc_env.get('PATH', ''), is_wsl=True)
  return subprocess.run(list(args), cwd=str(cwd) if cwd is not None else None, env=proc_env, check=check, capture_output=capture_output, text=True)

def ensure_executable(paths):
  if os.name == 'nt':
    return
  for item in paths:
    p = Path(item)
    if p.exists():
      mode = p.stat().st_mode
      p.chmod(mode | 493)
