# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations
from src.rust_core import get_rust_template as _ac_get_tpl
import dataclasses
import json
import os
import posixpath
import re
import shlex
import shutil
import struct
import subprocess
import sys
import tempfile
import uuid
import zipfile
from pathlib import Path
from typing import Any, Mapping, Sequence
from src.common import DEFAULT_HARMONYBREW_ROOT, LLVM_PREFERRED_VERSIONS, ensure_executable, find_llvm_tool, find_wasi_runtime, get_host_arch, is_ashell_environment, is_drvfs_or_9p_path, is_harmonyos_environment, is_wsl_environment, log_info, log_warn, sanitize_wsl_path
DEFAULT_TERMUX_PREFIX = '/data/data/com.termux/files/usr'
DEFAULT_PROCURSUS_PREFIX = '/var/jb'
DEFAULT_RSP_THRESHOLD_CHARS = 24000
_ANDROID_FUSE_PREFIXES = ('/sdcard', '/storage/emulated', '/storage/self', '/mnt/sdcard', '/mnt/runtime', '/mnt/media_rw', '/mnt/pass_through')
_ANDROID_FUSE_FSTYPES = ('fuse', 'sdcardfs', 'esdfs', 'vfat', 'exfat', 'msdos')

@dataclasses.dataclass(frozen=True)
class HostInfo:
  host_kind: str
  arch: str
  is_windows: bool
  is_wsl: bool
  is_termux: bool
  exe_suffix: str
  termux_prefix: Path | None = None
  tls_ca_bundle: Path | None = None
  is_harmonyos: bool = False
  uses_musl: bool = False
  host_os: str = ''
  host_tag: str = ''
  harmonybrew_prefix: Path | None = None
  ld_library_paths: tuple[Path, ...] = ()
  is_ashell: bool = False
  uses_wasi: bool = False
  wasi_runtime: str = ''
  max_concurrency: int = 0
  allow_fork: bool = True
  git_fallback: str = ''
  is_ios_native: bool = False
  ios_track: str = ''
  procursus_prefix: Path | None = None
  is_idroid: bool = False

  @property
  def is_linux(self):
    return self.host_kind in ('linux', 'wsl2')

  def __post_init__(self):
    if not self.host_os:
      object.__setattr__(self, 'host_os', 'ios' if self.is_ashell or self.is_ios_native else self.host_kind)
    if not self.host_tag:
      if self.is_ios_native:
        arch_tag = 'arm64' if self.arch in ('aarch64', 'arm64') else self.arch
        object.__setattr__(self, 'host_tag', f'ios-native-{arch_tag}')
      elif self.is_ashell:
        object.__setattr__(self, 'host_tag', 'ios-ashell-wasi')
      else:
        arch_tag = 'arm64' if self.arch in ('aarch64', 'arm64') and self.is_harmonyos else self.arch
        object.__setattr__(self, 'host_tag', f'{self.host_os}-{arch_tag}')
    if not self.ios_track:
      if self.is_ios_native:
        object.__setattr__(self, 'ios_track', 'ios-native')
      elif self.is_ashell:
        object.__setattr__(self, 'ios_track', 'ashell-wasi')
    if self.is_windows and self.allow_fork:
      object.__setattr__(self, 'allow_fork', False)

def is_termux_environment(environ=None, *, bionic_linker_path='/system/bin/linker64', default_prefix_path=DEFAULT_TERMUX_PREFIX):
  env = os.environ if environ is None else environ
  override = env.get('APPLE_CROSS_HOST_OVERRIDE', '').strip().lower()
  if override:
    return override in ('android-termux', 'termux', 'android')
  if env.get('TERMUX_VERSION', '').strip():
    return True
  if env.get('TERMUX_APP_PID', '').strip() or env.get('TERMUX_APK_RELEASE', '').strip():
    return True
  prefix = env.get('PREFIX', '').strip().replace('\\', '/')
  if 'com.termux' in prefix:
    return True
  try:
    if Path(bionic_linker_path).exists() and Path(default_prefix_path).is_dir():
      return True
  except OSError:
    pass
  return False

def resolve_host_tls_ca_file(environ=None, *, termux_prefix=None):
  env = os.environ if environ is None else environ
  for env_key in ('SSL_CERT_FILE', 'CURL_CA_BUNDLE'):
    explicit = env.get(env_key, '').strip()
    if explicit:
      p = Path(explicit)
      if p.is_file():
        return p
  candidates = []
  if termux_prefix is not None:
    candidates.append(Path(termux_prefix) / 'etc' / 'tls' / 'cert.pem')
  env_prefix = env.get('PREFIX', '').strip()
  if env_prefix:
    candidates.append(Path(env_prefix) / 'etc' / 'tls' / 'cert.pem')
  candidates.extend([Path(DEFAULT_TERMUX_PREFIX) / 'etc' / 'tls' / 'cert.pem', Path('/etc/ssl/certs/ca-certificates.crt'), Path('/etc/pki/tls/certs/ca-bundle.crt'), Path('/etc/ssl/cert.pem')])
  for cand in candidates:
    try:
      if cand.is_file():
        return cand
    except OSError:
      continue
  return None

def configure_host_tls(environ=None):
  target_env = os.environ if environ is None else environ
  if not is_termux_environment(target_env):
    existing = target_env.get('SSL_CERT_FILE', '').strip()
    return existing if existing and Path(existing).is_file() else None
  prefix = target_env.get('PREFIX', '').strip() or DEFAULT_TERMUX_PREFIX
  ca_file = resolve_host_tls_ca_file(target_env, termux_prefix=prefix)
  if ca_file is None:
    return None
  ca_str = str(ca_file)
  if not target_env.get('SSL_CERT_FILE', '').strip():
    target_env['SSL_CERT_FILE'] = ca_str
  if not target_env.get('CURL_CA_BUNDLE', '').strip():
    target_env['CURL_CA_BUNDLE'] = ca_str
  return ca_str

def _detect_idroid_markers(env, *, uname_sysname=None, uname_release=None, idroid_marker_paths=('/etc/idroid-release', '/var/idroid')):
  for key in ('IDROID_ROOT', 'IDROID_KERNEL', 'IKERNEL', 'APPLE_CROSS_IDROID'):
    if env.get(key, '').strip().lower() not in ('', '0', 'false', 'no', 'off'):
      return True
  parts = [uname_sysname or '', uname_release or '']
  if not any(parts) and hasattr(os, 'uname'):
    try:
      un = os.uname()
      parts = [un.sysname, un.release, un.version]
    except OSError:
      pass
  joined = ' '.join(parts).lower()
  if 'ikernel' in joined or 'idroid' in joined:
    return True
  for mp in idroid_marker_paths:
    try:
      if Path(mp).exists():
        return True
    except OSError:
      continue
  return False

def _has_ashell_sandbox_markers(env, *, home_dir=None, cwd=None):
  if env.get('APP_SANDBOX_CONTAINER_ID', '').strip() or env.get('ASHELL_ENV', '').strip() or env.get('ASHELL_VERSION', '').strip() or env.get('IOS_SYSTEM', '').strip():
    return True
  if 'wasm32-wasip1' in env.get('CCC_OVERRIDE_OPTIONS', ''):
    return True
  if 'a-Shell' in env.get('PYTHONHOME', '') or 'a-Shell' in env.get('TMPDIR', ''):
    return True
  for candidate in (env.get('HOME', ''), env.get('PWD', ''), env.get('TMPDIR', ''), str(home_dir) if home_dir is not None else '', str(cwd) if cwd is not None else ''):
    if '/Containers/Data/Application/' in candidate.replace('\\', '/'):
      return True
  return False
_DEFAULT_SYSTEM_VERSION_PLIST = '/System/Library/CoreServices/SystemVersion.plist'

def _read_system_version_is_macos(plist_path):
  import plistlib
  try:
    if not plist_path.is_file():
      return False
    raw = plist_path.read_bytes()
  except OSError:
    return False
  try:
    parsed = plistlib.loads(raw)
    if isinstance(parsed, dict):
      prod = str(parsed.get('ProductName') or '').strip().lower()
      if prod:
        return 'macos' in prod or 'mac os x' in prod
  except Exception:
    pass
  text = raw.decode('utf-8', errors='ignore').lower()
  return 'macos' in text or 'mac os x' in text

def _probe_darwin_hw_machine(uname_machine, hw_machine, *, real_is_darwin):
  if hw_machine is not None and hw_machine.strip():
    return hw_machine.strip()
  if uname_machine and uname_machine.strip():
    return uname_machine.strip()
  if hasattr(os, 'uname'):
    try:
      m = os.uname().machine.strip()
      if m:
        if m.startswith(('iPhone', 'iPad', 'iPod')) or not real_is_darwin:
          return m
    except OSError:
      pass
  if real_is_darwin:
    try:
      res = subprocess.run(['sysctl', '-n', 'hw.machine'], capture_output=True, text=True, timeout=2, check=False)
      if res.returncode == 0 and res.stdout.strip():
        return res.stdout.strip()
    except (OSError, subprocess.SubprocessError):
      pass
  return ''

def is_ios_native_environment(environ=None, *, sys_platform=None, uname_sysname=None, uname_release=None, uname_machine=None, hw_machine=None, jb_root_path=DEFAULT_PROCURSUS_PREFIX, procursus_bin_path='/var/jb/usr/bin', system_version_plist=_DEFAULT_SYSTEM_VERSION_PLIST, idroid_marker_paths=('/etc/idroid-release', '/var/idroid'), home_dir=None, cwd=None):
  env = os.environ if environ is None else environ
  override = env.get('APPLE_CROSS_HOST_OVERRIDE', '').strip().lower()
  if override:
    return override in ('ios-native', 'ios-jailbroken', 'ios-root', 'ios-ssh', 'ios-procursus', 'idroid', 'idroid-ios')
  native_flag = env.get('APPLE_CROSS_IOS_NATIVE', '').strip().lower()
  if native_flag in ('1', 'true', 'yes', 'on'):
    return True
  if native_flag in ('0', 'false', 'no', 'off'):
    return False
  ashell_flag = env.get('APPLE_CROSS_ASHELL', '').strip().lower()
  if ashell_flag in ('1', 'true', 'yes', 'on'):
    return False
  if _has_ashell_sandbox_markers(env, home_dir=home_dir, cwd=cwd):
    return False
  eff_plat = (sys.platform if sys_platform is None else sys_platform).strip().lower()
  if eff_plat.startswith('win'):
    return False
  if eff_plat == 'ios':
    return True
  if _detect_idroid_markers(env, uname_sysname=uname_sysname, uname_release=uname_release, idroid_marker_paths=idroid_marker_paths):
    return True
  has_procursus = False
  for cand_dir in (Path(env['PROCURSUS_PREFIX']) if env.get('PROCURSUS_PREFIX', '').strip() else None, Path(jb_root_path) if jb_root_path else None, Path(procursus_bin_path) if procursus_bin_path else None):
    if cand_dir is None:
      continue
    try:
      if cand_dir.is_dir():
        has_procursus = True
        break
    except OSError:
      continue
  if has_procursus:
    return True
  real_sysname = ''
  if hasattr(os, 'uname'):
    try:
      real_sysname = os.uname().sysname
    except OSError:
      real_sysname = ''
  real_is_darwin = real_sysname == 'Darwin' or sys.platform == 'darwin'
  eff_sysname = uname_sysname if uname_sysname is not None else real_sysname
  is_darwin = eff_sysname == 'Darwin' or eff_plat == 'darwin'
  if is_darwin:
    machine = _probe_darwin_hw_machine(uname_machine, hw_machine, real_is_darwin=real_is_darwin)
    if machine.startswith(('iPhone', 'iPad', 'iPod')):
      return True
    sv_explicit = str(system_version_plist) != _DEFAULT_SYSTEM_VERSION_PLIST
    if real_is_darwin or sv_explicit:
      if not _read_system_version_is_macos(Path(system_version_plist)):
        return True
  return False

def discover_ios_native_tools(environ=None, *, procursus_prefix=None, home_dir=None):
  env = os.environ if environ is None else environ
  prefix = Path(procursus_prefix) if procursus_prefix is not None else Path(env.get('PROCURSUS_PREFIX', '').strip() or DEFAULT_PROCURSUS_PREFIX)
  home = Path(home_dir) if home_dir is not None else Path.home()
  search_dirs = [prefix / 'usr' / 'local' / 'bin', prefix / 'usr' / 'bin', prefix / 'bin', home / '.local' / 'bin', home / 'Library' / 'bin', Path('/usr/local/bin'), Path('/usr/bin'), Path('/bin')]
  for raw_p in env.get('PATH', '').split(os.pathsep):
    if raw_p.strip():
      cand = Path(raw_p.strip())
      if cand not in search_dirs:
        search_dirs.append(cand)
  found = {}
  for explicit_key in ('APPLE_CROSS_RUST_CORE_BIN', 'APPLE_CROSS_IOS_CORE_BIN'):
    exp = env.get(explicit_key, '').strip()
    if exp and Path(exp).is_file():
      found['apple-cross-core'] = exp
      break
  tool_names = ('apple-cross-core', 'clang', 'clang++', 'ld64.lld', 'ld', 'llvm-ar', 'llvm-lipo', 'llvm-strip', 'ar', 'lipo', 'strip', 'codesign', 'ldid', 'git', 'python3', 'sshd')
  for stem in tool_names:
    if stem in found:
      continue
    aliases = ('apple-cross-core-ios-arm64', stem) if stem == 'apple-cross-core' else (stem,)
    for d in search_dirs:
      hit_path = None
      for nm in aliases:
        p = d / nm
        try:
          if p.is_file():
            hit_path = p
            break
        except OSError:
          continue
      if hit_path is not None:
        found[stem] = str(hit_path)
        break
  return found

def _build_ios_native_host_info(arch, env, *, jb_root_path=DEFAULT_PROCURSUS_PREFIX, procursus_bin_path='/var/jb/usr/bin', is_idroid=False):
  procursus_pref = None
  env_pref = env.get('PROCURSUS_PREFIX', '').strip()
  if env_pref and Path(env_pref).is_dir():
    procursus_pref = Path(env_pref)
  elif jb_root_path and Path(jb_root_path).is_dir():
    procursus_pref = Path(jb_root_path)
  elif procursus_bin_path and Path(procursus_bin_path).is_dir():
    procursus_pref = Path(procursus_bin_path).parent.parent
  tag_arch = 'arm64' if arch in ('aarch64', 'arm64') else arch
  return HostInfo(host_kind='ios-native', arch=arch or 'arm64', is_windows=False, is_wsl=False, is_termux=False, exe_suffix='', tls_ca_bundle=resolve_host_tls_ca_file(env), is_harmonyos=False, uses_musl=False, host_os='ios', host_tag=f'ios-native-{tag_arch}', is_ashell=False, uses_wasi=False, wasi_runtime='', max_concurrency=0, allow_fork=True, git_fallback='git', is_ios_native=True, ios_track='ios-native', procursus_prefix=procursus_pref, is_idroid=is_idroid)

def _build_ashell_host_info(arch, env):
  raw_engine = env.get('ASHELL_WASI_ENGINE', '').strip().lower()
  default_rt = 'ashell-wasmkit' if raw_engine in ('wasmkit', 'wasmkitcommand', 'native-wasmkit') else 'ashell-wkwebview'
  return HostInfo(host_kind='ios-ashell', arch=arch or 'arm64', is_windows=False, is_wsl=False, is_termux=False, exe_suffix='', tls_ca_bundle=resolve_host_tls_ca_file(env), is_harmonyos=False, uses_musl=False, host_os='ios', host_tag='ios-ashell-wasi', is_ashell=True, uses_wasi=True, wasi_runtime=env.get('APPLE_CROSS_WASI_RUNTIME', '').strip() or default_rt, max_concurrency=2, allow_fork=False, git_fallback='lg2', is_ios_native=False, ios_track='ashell-wasi')

def _build_harmonyos_host_info(arch, env):
  hb_root = None
  for raw_r in (env.get('APPLE_CROSS_HARMONYBREW_ROOT', '').strip(), env.get('HARMONYBREW_PREFIX', '').strip(), DEFAULT_HARMONYBREW_ROOT, str(Path(env.get('HOME', '').strip()) / '.harmonybrew') if env.get('HOME', '').strip() else ''):
    if raw_r:
      rp = Path(raw_r)
      try:
        if rp.is_dir():
          hb_root = rp
          break
      except OSError:
        continue
  if hb_root is None:
    hb_root = Path(DEFAULT_HARMONYBREW_ROOT)
  lib_dirs = []
  for rel in ('opt/llvm/lib', 'opt/lld/lib', 'musl-compat', 'lib/musl-compat', 'lib'):
    cand = hb_root / rel
    try:
      if cand.is_dir() and cand not in lib_dirs:
        lib_dirs.append(cand)
    except OSError:
      continue
  hb_tools = discover_harmonyos_tools(env, probe_versions=False)
  native_clang = str(hb_tools.get('clang', '') or '')
  native_ld64 = str(hb_tools.get('ld64.lld', '') or '')
  has_native_llvm19 = bool(native_clang and native_ld64 and (not _is_ohos_sdk_legacy_path(Path(native_clang))) and (not _is_ohos_sdk_legacy_path(Path(native_ld64))))
  force_wasi = env.get('APPLE_CROSS_FORCE_WASI', '').strip().lower() in ('1', 'true', 'yes')
  wasi_rt = find_wasi_runtime(env) or ''
  uses_wasi = not has_native_llvm19 and bool(wasi_rt) or force_wasi
  if uses_wasi and (not wasi_rt):
    wasi_rt = 'wasmtime'
  tag_arch = 'arm64' if arch in ('aarch64', 'arm64') else arch
  return HostInfo(host_kind='harmonyos', arch=arch, is_windows=False, is_wsl=False, is_termux=False, exe_suffix='', tls_ca_bundle=resolve_host_tls_ca_file(env), is_harmonyos=True, uses_musl=True, host_os='harmonyos', host_tag=f'harmonyos-{tag_arch}', harmonybrew_prefix=hb_root, ld_library_paths=tuple(lib_dirs), is_ashell=False, uses_wasi=uses_wasi, wasi_runtime=wasi_rt if uses_wasi else '', max_concurrency=2 if uses_wasi else 0, allow_fork=True)

def detect_host_environment(environ=None, *, os_name=None, sys_platform=None, uname_sysname=None, uname_release=None, uname_machine=None, hw_machine=None, interop_path='/proc/sys/fs/binfmt_misc/WSLInterop', proc_version_path='/proc/version', harmonybrew_path=DEFAULT_HARMONYBREW_ROOT, system_param_dir='/system/etc/param', jb_root_path=DEFAULT_PROCURSUS_PREFIX, procursus_bin_path='/var/jb/usr/bin', system_version_plist=_DEFAULT_SYSTEM_VERSION_PLIST, idroid_marker_paths=('/etc/idroid-release', '/var/idroid'), home_dir=None, cwd=None):
  env = os.environ if environ is None else environ
  eff_os_name = os.name if os_name is None else os_name
  eff_platform = sys.platform if sys_platform is None else sys_platform
  arch = get_host_arch()
  override = env.get('APPLE_CROSS_HOST_OVERRIDE', '').strip().lower()
  if override in ('windows', 'win32', 'windows-native'):
    return HostInfo(host_kind='windows', arch=arch, is_windows=True, is_wsl=False, is_termux=False, exe_suffix='.exe', host_os='windows', host_tag=f'windows-{arch}')
  if override in ('ios-native', 'ios-jailbroken', 'ios-root', 'ios-ssh', 'ios-procursus', 'idroid', 'idroid-ios'):
    return _build_ios_native_host_info(arch, env, jb_root_path=jb_root_path, procursus_bin_path=procursus_bin_path, is_idroid=override in ('idroid', 'idroid-ios') or _detect_idroid_markers(env, uname_sysname=uname_sysname, uname_release=uname_release, idroid_marker_paths=idroid_marker_paths))
  if not override and env.get('APPLE_CROSS_IOS_NATIVE', '').strip().lower() in ('1', 'true', 'yes', 'on'):
    return _build_ios_native_host_info(arch, env, jb_root_path=jb_root_path, procursus_bin_path=procursus_bin_path, is_idroid=_detect_idroid_markers(env, uname_sysname=uname_sysname, uname_release=uname_release, idroid_marker_paths=idroid_marker_paths))
  if override in ('ios-ashell', 'ios-ashell-wasi', 'ashell', 'a-shell'):
    return _build_ashell_host_info(arch, env)
  if not override and env.get('APPLE_CROSS_ASHELL', '').strip().lower() in ('1', 'true', 'yes', 'on'):
    return _build_ashell_host_info(arch, env)
  if override in ('harmonyos', 'openharmony', 'harmonyos-arm64', 'ohos'):
    return _build_harmonyos_host_info(arch, env)
  if not override and env.get('APPLE_CROSS_HARMONYOS', '').strip().lower() in ('1', 'true', 'yes', 'on'):
    return _build_harmonyos_host_info(arch, env)
  if override in ('android-termux', 'termux', 'android'):
    prefix = Path(env.get('PREFIX', '').strip() or DEFAULT_TERMUX_PREFIX)
    ca = resolve_host_tls_ca_file(env, termux_prefix=prefix)
    return HostInfo(host_kind='android-termux', arch=arch, is_windows=False, is_wsl=False, is_termux=True, exe_suffix='', termux_prefix=prefix, tls_ca_bundle=ca, host_os='android-termux', host_tag=f'android-termux-{arch}')
  if override in ('wsl', 'wsl2'):
    return HostInfo(host_kind='wsl2', arch=arch, is_windows=False, is_wsl=True, is_termux=False, exe_suffix='', host_os='wsl2', host_tag=f'wsl2-{arch}')
  if override == 'linux':
    return HostInfo(host_kind='linux', arch=arch, is_windows=False, is_wsl=False, is_termux=False, exe_suffix='', host_os='linux', host_tag=f'linux-{arch}')
  if eff_os_name == 'nt' or eff_platform.startswith('win'):
    return HostInfo(host_kind='windows', arch=arch, is_windows=True, is_wsl=False, is_termux=False, exe_suffix='.exe', host_os='windows', host_tag=f'windows-{arch}')
  if _has_ashell_sandbox_markers(env, home_dir=home_dir, cwd=cwd):
    return _build_ashell_host_info(arch, env)
  if is_ios_native_environment(env, sys_platform=eff_platform, uname_sysname=uname_sysname, uname_release=uname_release, uname_machine=uname_machine, hw_machine=hw_machine, jb_root_path=jb_root_path, procursus_bin_path=procursus_bin_path, system_version_plist=system_version_plist, idroid_marker_paths=idroid_marker_paths, home_dir=home_dir, cwd=cwd):
    return _build_ios_native_host_info(arch, env, jb_root_path=jb_root_path, procursus_bin_path=procursus_bin_path, is_idroid=_detect_idroid_markers(env, uname_sysname=uname_sysname, uname_release=uname_release, idroid_marker_paths=idroid_marker_paths))
  if is_ashell_environment(env, sys_platform=eff_platform):
    return _build_ashell_host_info(arch, env)
  if is_harmonyos_environment(env, sys_platform=eff_platform, uname_sysname=uname_sysname, harmonybrew_path=harmonybrew_path, system_param_dir=system_param_dir):
    return _build_harmonyos_host_info(arch, env)
  if is_termux_environment(env):
    prefix = Path(env.get('PREFIX', '').strip() or DEFAULT_TERMUX_PREFIX)
    ca = resolve_host_tls_ca_file(env, termux_prefix=prefix)
    return HostInfo(host_kind='android-termux', arch=arch, is_windows=False, is_wsl=False, is_termux=True, exe_suffix='', termux_prefix=prefix, tls_ca_bundle=ca, host_os='android-termux', host_tag=f'android-termux-{arch}')
  if is_wsl_environment(env, interop_path=interop_path, proc_version_path=proc_version_path):
    return HostInfo(host_kind='wsl2', arch=arch, is_windows=False, is_wsl=True, is_termux=False, exe_suffix='', host_os='wsl2', host_tag=f'wsl2-{arch}')
  return HostInfo(host_kind='linux', arch=arch, is_windows=False, is_wsl=False, is_termux=False, exe_suffix='', tls_ca_bundle=resolve_host_tls_ca_file(env), host_os='linux', host_tag=f'linux-{arch}')

def posix_bash_shebang(host=None, *, environ=None):
  info = host or detect_host_environment(environ)
  if info.is_termux:
    candidates = []
    if info.termux_prefix is not None:
      candidates.append(info.termux_prefix / 'bin' / 'bash')
      candidates.append(info.termux_prefix / 'bin' / 'env')
    candidates.append(Path(DEFAULT_TERMUX_PREFIX) / 'bin' / 'bash')
    for cand in candidates:
      if cand.name == 'bash' and cand.is_file():
        return f'#!{cand}'
      if cand.name == 'env' and cand.is_file():
        return f'#!{cand} bash'
    found_bash = shutil.which('bash')
    if found_bash and (not Path('/usr/bin/env').exists()):
      return f'#!{found_bash}'
  return '#!/usr/bin/env bash'

def is_android_fuse_path(path, mounts_text=None):
  raw = str(path).strip().replace('\\', '/')
  if not raw:
    return False
  expanded = os.path.expanduser(raw).replace('\\', '/')
  norm = posixpath.normpath(expanded) if expanded.startswith('/') else expanded
  for prefix in _ANDROID_FUSE_PREFIXES:
    if norm == prefix or norm.startswith(prefix + '/'):
      return True
  if mounts_text:
    if not norm.startswith('/'):
      return False
    best_mp = ''
    best_fs = ''
    for raw_line in mounts_text.splitlines():
      line = raw_line.strip()
      if not line or line.startswith('#'):
        continue
      if ' - ' in line:
        left, right = line.split(' - ', 1)
        lp, rp = (left.split(), right.split())
        if len(lp) >= 5 and len(rp) >= 1:
          mp, fs = (posixpath.normpath(lp[4].replace('\\040', ' ')), rp[0].lower())
        else:
          continue
      else:
        parts = line.split()
        if len(parts) >= 3:
          mp, fs = (posixpath.normpath(parts[1].replace('\\040', ' ')), parts[2].lower())
        else:
          continue
      matched = True if mp == '/' else norm == mp or norm.startswith(mp + '/')
      if matched and len(mp) >= len(best_mp):
        best_mp = mp
        best_fs = fs
    if best_fs in _ANDROID_FUSE_FSTYPES and best_mp.startswith(('/storage', '/sdcard', '/mnt')):
      return True
  return False

def is_flat_sdk_requested(environ=None):
  env = os.environ if environ is None else environ
  raw = env.get('APPLE_CROSS_FLAT_SDK', '').strip().lower()
  return raw in ('1', 'true', 'yes', 'on')

def can_create_symlinks(probe_dir=None, *, environ=None):
  if is_flat_sdk_requested(environ):
    return False
  base = Path(probe_dir) if probe_dir is not None else Path(tempfile.gettempdir())
  try:
    base.mkdir(parents=True, exist_ok=True)
  except OSError:
    return False
  probe_link = base / f'.apple-cross-symprobe-{uuid.uuid4().hex[:10]}'
  try:
    os.symlink('symprobe_target', probe_link)
    return True
  except (OSError, NotImplementedError):
    return False
  finally:
    try:
      if probe_link.is_symlink() or probe_link.exists():
        probe_link.unlink()
    except OSError:
      pass

def _remove_lexisting_path(dst):
  if not os.path.lexists(dst):
    return
  if dst.is_symlink():
    try:
      dst.unlink()
    except (PermissionError, IsADirectoryError, OSError):
      os.rmdir(dst)
  elif dst.is_dir():
    shutil.rmtree(dst)
  else:
    dst.unlink()

def _copy_materialized_path(src, dst):
  if not src.exists():
    return False
  dst.parent.mkdir(parents=True, exist_ok=True)
  _remove_lexisting_path(dst)
  if src.is_dir():
    shutil.copytree(src, dst, symlinks=False, dirs_exist_ok=True)
  else:
    shutil.copy2(src, dst)
  return True

def safe_symlink_or_copy(src, dst, *, target_is_directory=False, allow_symlinks=None, resolve_base=None):
  dst.parent.mkdir(parents=True, exist_ok=True)
  _remove_lexisting_path(dst)
  use_symlinks = not is_flat_sdk_requested() if allow_symlinks is None else allow_symlinks
  if use_symlinks:
    try:
      if os.name == 'nt':
        os.symlink(str(src), dst, target_is_directory=target_is_directory)
      else:
        os.symlink(str(src), dst)
      return 'symlink'
    except (OSError, NotImplementedError):
      pass
  src_path = Path(src)
  if not src_path.is_absolute():
    anchor = resolve_base if resolve_base is not None else dst.parent
    src_path = (anchor / src_path).resolve()
  else:
    src_path = src_path.resolve()
  if _copy_materialized_path(src_path, dst):
    return 'copy'
  return 'unresolved'

class DeferredSymlinkQueue:

  def __init__(self):
    self._items = []

  def __len__(self):
    return len(self._items)

  def add(self, link_path, raw_target):
    self._items.append((link_path, raw_target))

  def materialize_all(self, root_dir, *, max_passes=12):
    if not self._items:
      return 0
    root_resolved = root_dir.resolve()
    pending = sorted(self._items, key=lambda pair: (-len(pair[0].parts), pair[0].as_posix()))
    materialized = 0
    lookup_map = {p.resolve() if p.parent.exists() else p: t for p, t in pending}
    for pass_idx in range(max_passes):
      if not pending:
        break
      pending_ancestors = set()
      for pend_link, _pend_target in pending:
        anc = pend_link.parent
        while anc != anc.parent:
          if anc in pending_ancestors:
            break
          pending_ancestors.add(anc)
          if anc == root_resolved:
            break
          anc = anc.parent
      next_pending = []
      progressed = 0
      for link_path, raw_target in pending:
        clean_target = raw_target.replace('\\', '/').strip()
        if not clean_target or clean_target.startswith('/'):
          continue
        candidate = link_path.parent / Path(*[seg for seg in clean_target.split('/') if seg])
        hop_guard = 0
        while not candidate.exists() and hop_guard < 8:
          hop_guard += 1
          replaced = False
          probes = [candidate]
          cur_p = candidate
          while cur_p != root_resolved and cur_p.parent != cur_p:
            cur_p = cur_p.parent
            probes.append(cur_p)
            if cur_p == root_resolved:
              break
          for prefix_p in reversed(probes):
            mapped = lookup_map.get(prefix_p)
            if mapped and (not mapped.startswith('/')):
              rel_tail = candidate.relative_to(prefix_p)
              rebased = prefix_p.parent / Path(*[s for s in mapped.replace('\\', '/').split('/') if s])
              candidate = rebased / rel_tail if str(rel_tail) != '.' else rebased
              try:
                candidate = Path(os.path.normpath(str(candidate)))
              except OSError:
                pass
              replaced = True
              break
          if not replaced:
            break
        try:
          resolved_src = candidate.resolve()
        except OSError:
          next_pending.append((link_path, raw_target))
          continue
        if not resolved_src.is_relative_to(root_resolved):
          continue
        if resolved_src == link_path:
          continue
        if resolved_src.exists():
          if pass_idx < max_passes - 1 and resolved_src.is_dir() and (resolved_src in pending_ancestors):
            next_pending.append((link_path, raw_target))
            continue
          if _copy_materialized_path(resolved_src, link_path):
            materialized += 1
            progressed += 1
            continue
        next_pending.append((link_path, raw_target))
      pending = next_pending
      if progressed == 0:
        break
    return materialized

def flatten_symlink_tree(root_dir):
  root_resolved = root_dir.resolve()
  links = []
  for cur_str, dirnames, filenames in os.walk(root_resolved, followlinks=False):
    cur = Path(cur_str)
    for name in [*dirnames, *filenames]:
      cand = cur / name
      if cand.is_symlink():
        try:
          links.append((cand, os.readlink(cand)))
        except OSError:
          continue
  if not links:
    return 0
  queue = DeferredSymlinkQueue()
  for lp, target in links:
    lp.unlink(missing_ok=True)
    queue.add(lp, target)
  return queue.materialize_all(root_resolved)

def _iter_windows_search_dirs(environ=None):
  env = os.environ if environ is None else environ
  dirs = []

  def _add(p):
    if p not in dirs:
      dirs.append(p)
  explicit_swift = env.get('APPLE_CROSS_HOST_SWIFT_BIN', '').strip()
  if explicit_swift:
    _add(Path(explicit_swift))
  explicit_llvm = env.get('APPLE_CROSS_HOST_LLVM_BIN', '').strip()
  if explicit_llvm:
    _add(Path(explicit_llvm))
  raw_path = env.get('PATH', '')
  sep = ';' if ';' in raw_path else os.pathsep
  for entry in raw_path.split(sep):
    cleaned = entry.strip().strip('"')
    if cleaned:
      _add(Path(cleaned))
  local_app = env.get('LOCALAPPDATA', '').strip()
  if local_app:
    la = Path(local_app)
    tc_root = la / 'Programs' / 'Swift' / 'Toolchains'
    if tc_root.is_dir():
      for tc in sorted(tc_root.iterdir(), reverse=True):
        cand = tc / 'usr' / 'bin'
        if cand.is_dir():
          _add(cand)
    rt_root = la / 'Programs' / 'Swift' / 'Runtimes'
    if rt_root.is_dir():
      for rt in sorted(rt_root.iterdir(), reverse=True):
        cand = rt / 'usr' / 'bin'
        if cand.is_dir():
          _add(cand)
    _add(la / 'Programs' / 'LLVM' / 'bin')
  for env_key in ('ProgramFiles', 'ProgramFiles(x86)'):
    pf = env.get(env_key, '').strip()
    if pf:
      _add(Path(pf) / 'LLVM' / 'bin')
      _add(Path(pf) / 'Swift' / 'Toolchains' / '0.0.0+Asserts' / 'usr' / 'bin')
  user_profile = env.get('USERPROFILE', '').strip()
  if user_profile:
    up = Path(user_profile)
    _add(up / 'scoop' / 'apps' / 'llvm' / 'current' / 'bin')
    _add(up / 'scoop' / 'shims')
  return dirs

def discover_windows_tools(environ=None):
  search_dirs = _iter_windows_search_dirs(environ)
  stems = ('clang', 'clang++', 'ld64.lld', 'lld', 'llvm-ar', 'llvm-ranlib', 'llvm-lipo', 'llvm-objcopy', 'llvm-objdump', 'llvm-strip', 'llvm-install-name-tool', 'llvm-otool', 'dsymutil', 'swift', 'swiftc', 'rcodesign', 'python')
  found = {}
  for stem in stems:
    names = (f'{stem}.exe', stem)
    for d in search_dirs:
      hit = None
      for nm in names:
        cand = d / nm
        try:
          if cand.is_file():
            hit = cand
            break
        except OSError:
          continue
      if hit is not None:
        found[stem] = str(hit)
        break
  return found

def discover_termux_tools(environ=None):
  env = os.environ if environ is None else environ
  prefix = Path(env.get('PREFIX', '').strip() or DEFAULT_TERMUX_PREFIX)
  search_dirs = []
  explicit_swift = env.get('APPLE_CROSS_HOST_SWIFT_BIN', '').strip()
  if explicit_swift:
    search_dirs.append(Path(explicit_swift))
  if (prefix / 'bin').is_dir():
    search_dirs.append(prefix / 'bin')
  for entry in env.get('PATH', '').split(':'):
    cleaned = entry.strip()
    if cleaned:
      p = Path(cleaned)
      if p not in search_dirs:
        search_dirs.append(p)
  stems = ('clang', 'clang++', 'ld64.lld', 'llvm-ar', 'llvm-ranlib', 'llvm-lipo', 'llvm-objcopy', 'llvm-objdump', 'llvm-strip', 'llvm-install-name-tool', 'llvm-otool', 'dsymutil', 'swift', 'swiftc', 'rcodesign', 'python3', 'bash')
  found = {}
  for stem in stems:
    for d in search_dirs:
      cand = d / stem
      try:
        if cand.is_file() and os.access(cand, os.X_OK):
          found[stem] = str(cand)
          break
      except OSError:
        continue
    if stem not in found:
      for ver in LLVM_PREFERRED_VERSIONS:
        for d in search_dirs:
          cand = d / f'{stem}-{ver}'
          try:
            if cand.is_file() and os.access(cand, os.X_OK):
              found[stem] = str(cand)
              break
          except OSError:
            continue
        if stem in found:
          break
  return found

def _probe_llvm_major_version(tool_path, *, ld_library_path=''):
  m = re.search('-(\\d+)$', tool_path.name)
  if m:
    return int(m.group(1))
  m_dir = re.search('llvm@?(\\d+)', str(tool_path).replace('\\', '/'), re.IGNORECASE)
  if m_dir:
    return int(m_dir.group(1))
  env = dict(os.environ)
  if ld_library_path:
    cur = env.get('LD_LIBRARY_PATH', '').strip()
    env['LD_LIBRARY_PATH'] = f'{ld_library_path}:{cur}' if cur else ld_library_path
  try:
    res = subprocess.run([str(tool_path), '--version'], env=env, capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=5, check=False)
    out = f'{res.stdout}\n{res.stderr}'
    for pat in ('(?:clang|LLD|LLVM)\\s+version\\s+(\\d+)\\.', 'version\\s+(\\d+)\\.\\d+\\.\\d+'):
      vm = re.search(pat, out, re.IGNORECASE)
      if vm:
        return int(vm.group(1))
  except OSError:
    pass
  except subprocess.TimeoutExpired:
    pass
  return 0

def _is_ohos_sdk_legacy_path(path):
  norm = str(path).replace('\\', '/').lower()
  return 'ohos-sdk' in norm or '/native/llvm/bin' in norm

def discover_harmonyos_tools(environ=None, *, roots=None, probe_versions=True):
  env = os.environ if environ is None else environ
  hb_roots = []
  if roots is not None:
    raw_roots = [str(r) for r in roots if str(r).strip()]
  else:
    home_dir = env.get('HOME', '').strip()
    raw_roots = [env.get('APPLE_CROSS_HARMONYBREW_ROOT', '').strip(), env.get('HARMONYBREW_PREFIX', '').strip(), DEFAULT_HARMONYBREW_ROOT, str(Path(home_dir) / '.harmonybrew') if home_dir else '', str(Path.home() / '.harmonybrew')]
  for raw_r in raw_roots:
    if not raw_r:
      continue
    rp = Path(raw_r)
    if rp not in hb_roots:
      try:
        if rp.is_dir():
          hb_roots.append(rp)
      except OSError:
        continue
  ld_library_paths = []
  for extra_lib in env.get('APPLE_CROSS_HARMONYOS_LIB_DIRS', '').split(os.pathsep):
    cleaned = extra_lib.strip()
    if cleaned and Path(cleaned).is_dir() and (cleaned not in ld_library_paths):
      ld_library_paths.append(cleaned)
  for root in hb_roots:
    for rel in ('opt/llvm/lib', 'opt/lld/lib', 'musl-compat', 'lib/musl-compat', 'lib'):
      cand = root / rel
      try:
        if cand.is_dir():
          cs = str(cand)
          if cs not in ld_library_paths:
            ld_library_paths.append(cs)
      except OSError:
        continue
    opt_dir = root / 'opt'
    try:
      if opt_dir.is_dir():
        for child in sorted(opt_dir.iterdir(), reverse=True):
          if child.name.startswith(('llvm@', 'lld@')) and (child / 'lib').is_dir():
            cs = str(child / 'lib')
            if cs not in ld_library_paths:
              ld_library_paths.append(cs)
    except OSError:
      continue
  ld_path_str = ':'.join(ld_library_paths)
  hb_bin_dirs = []
  for root in hb_roots:
    opt_dir = root / 'opt'
    try:
      if opt_dir.is_dir():
        for child in sorted(opt_dir.iterdir(), reverse=True):
          if child.name.startswith(('llvm@', 'lld@')) and (child / 'bin').is_dir():
            b = child / 'bin'
            if b not in hb_bin_dirs:
              hb_bin_dirs.append(b)
    except OSError:
      continue
    for rel in ('opt/llvm/bin', 'opt/lld/bin', 'bin'):
      b = root / rel
      try:
        if b.is_dir() and b not in hb_bin_dirs:
          hb_bin_dirs.append(b)
      except OSError:
        continue
  path_dirs = []
  for entry in env.get('PATH', '').split(os.pathsep):
    cleaned = entry.strip()
    if cleaned:
      p = Path(cleaned)
      if p not in hb_bin_dirs and p not in path_dirs:
        path_dirs.append(p)
  regular_path_dirs = [p for p in path_dirs if not _is_ohos_sdk_legacy_path(p)]
  legacy_path_dirs = [p for p in path_dirs if _is_ohos_sdk_legacy_path(p)]
  ordered_dirs = [*hb_bin_dirs, *regular_path_dirs, *legacy_path_dirs]
  llvm_stems = {'clang', 'clang++', 'ld64.lld', 'lld', 'llvm-ar', 'llvm-ranlib', 'llvm-lipo', 'llvm-objcopy', 'llvm-objdump', 'llvm-strip', 'llvm-install-name-tool', 'llvm-otool', 'dsymutil'}
  all_stems = ('clang', 'clang++', 'ld64.lld', 'lld', 'llvm-ar', 'llvm-ranlib', 'llvm-lipo', 'llvm-objcopy', 'llvm-objdump', 'llvm-strip', 'llvm-install-name-tool', 'llvm-otool', 'dsymutil', 'cmake', 'ninja', 'cargo', 'rustc', 'python3', 'node', 'rcodesign', 'bash')

  def _is_exec(p):
    try:
      if not p.is_file():
        return False
      return True if os.name == 'nt' else os.access(p, os.X_OK)
    except OSError:
      return False
  found = {}
  for stem in all_stems:
    candidates = []
    for idx, d in enumerate(ordered_dirs):
      names = [f'{stem}-{v}' for v in LLVM_PREFERRED_VERSIONS] + [stem] if stem in llvm_stems else [stem]
      for nm in names:
        cand = d / nm
        if not _is_exec(cand):
          continue
        is_legacy = _is_ohos_sdk_legacy_path(cand)
        is_hb = d in hb_bin_dirs
        ver = 0
        if stem in llvm_stems:
          if probe_versions:
            ver = _probe_llvm_major_version(cand, ld_library_path=ld_path_str)
          else:
            m = re.search('-(\\d+)$', cand.name)
            ver = int(m.group(1)) if m else 15 if is_legacy else 20 if is_hb else 0
        tier_19_plus = 1 if stem not in llvm_stems or ver >= 19 or (ver == 0 and (not is_legacy)) else 0
        not_legacy = 0 if is_legacy else 1
        candidates.append((tier_19_plus, not_legacy, ver * 10 + (1 if is_hb else 0), -idx, str(cand)))
        break
    if candidates:
      candidates.sort(reverse=True)
      found[stem] = candidates[0][4]
  found['ld_library_paths'] = ld_library_paths
  found['harmonybrew_root'] = str(hb_roots[0]) if hb_roots else ''
  found['bin_dirs'] = [str(d) for d in hb_bin_dirs]
  return found

def is_path_noexec(path, *, mounts_text=None, run_exec_probe=True):
  raw = str(path).strip()
  if not raw:
    return False
  if mounts_text is None and os.name == 'nt':
    return False
  text = mounts_text
  if text is None:
    for cand in ('/proc/self/mountinfo', '/proc/mounts'):
      try:
        cp = Path(cand)
        if cp.is_file():
          text = cp.read_text(encoding='utf-8', errors='ignore')
          break
      except OSError:
        continue
  if text:
    expanded = os.path.expanduser(raw).replace('\\', '/')
    norm = posixpath.normpath(expanded) if expanded.startswith('/') else posixpath.normpath(os.path.abspath(expanded).replace('\\', '/'))
    best_mp = ''
    best_opts = []
    for raw_line in text.splitlines():
      line = raw_line.strip()
      if not line or line.startswith('#'):
        continue
      if ' - ' in line:
        left, right = line.split(' - ', 1)
        lp = left.split()
        rp = right.split()
        if len(lp) >= 6:
          mp = posixpath.normpath(lp[4].replace('\\040', ' '))
          opts = [o.strip() for o in lp[5].split(',') if o.strip()]
          if len(rp) >= 3:
            opts.extend((o.strip() for o in rp[2].split(',') if o.strip()))
        else:
          continue
      else:
        parts = line.split()
        if len(parts) >= 4:
          mp = posixpath.normpath(parts[1].replace('\\040', ' '))
          opts = [o.strip() for o in parts[3].split(',') if o.strip()]
        else:
          continue
      matched = True if mp == '/' else norm == mp or norm.startswith(mp + '/')
      if matched and len(mp) >= len(best_mp):
        best_mp = mp
        best_opts = opts
    if 'noexec' in best_opts:
      return True
  if run_exec_probe and os.name != 'nt' and (mounts_text is None):
    probe_dir = Path(raw)
    try:
      target_dir = probe_dir if probe_dir.is_dir() else probe_dir.parent
      if not target_dir.is_dir():
        target_dir.mkdir(parents=True, exist_ok=True)
      probe_file = target_dir / f'.apple-cross-execprobe-{uuid.uuid4().hex[:10]}.sh'
      try:
        shebang = '#!/bin/sh\n' if Path('/bin/sh').exists() else f'{posix_bash_shebang()}\n'
        probe_file.write_text(f'{shebang}exit 0\n', encoding='utf-8', newline='\n')
        probe_file.chmod(493)
        res = subprocess.run([str(probe_file)], capture_output=True, timeout=5, check=False)
        if res.returncode == 126:
          return True
      except PermissionError:
        return True
      except OSError as exc:
        if getattr(exc, 'errno', None) in (13, 1):
          return True
      finally:
        try:
          probe_file.unlink(missing_ok=True)
        except OSError:
          pass
    except OSError:
      pass
  return False

def resolve_executable_work_dir(preferred, fallbacks=(), *, mounts_text=None, run_exec_probe=True):
  candidates = [Path(preferred)]
  for fb in fallbacks:
    p = Path(fb)
    if p not in candidates:
      candidates.append(p)
  default_fallbacks = [Path.home() / '.cache' / 'apple-cross-exec', Path(tempfile.gettempdir()) / 'apple-cross-exec']
  for df in default_fallbacks:
    if df not in candidates:
      candidates.append(df)
  for cand in candidates:
    if is_path_noexec(cand, mounts_text=mounts_text, run_exec_probe=run_exec_probe):
      continue
    try:
      cand.mkdir(parents=True, exist_ok=True)
      return cand
    except OSError:
      continue
  return Path(preferred)

def discover_host_swift_toolchain(host=None, *, environ=None):
  env = os.environ if environ is None else environ
  info = host or detect_host_environment(env)
  explicit_bin = env.get('APPLE_CROSS_HOST_SWIFT_BIN', '').strip()
  use_host_flag = env.get('APPLE_CROSS_USE_HOST_SWIFT', '').strip().lower() in ('1', 'true', 'yes')
  if not (info.is_windows or info.is_termux or explicit_bin or use_host_flag):
    return None
  candidates = []
  if explicit_bin:
    candidates.append(Path(explicit_bin))
  if info.is_windows:
    win_tools = discover_windows_tools(env)
    if 'swiftc' in win_tools:
      candidates.append(Path(win_tools['swiftc']).parent)
  elif info.is_termux:
    t_tools = discover_termux_tools(env)
    if 'swiftc' in t_tools:
      candidates.append(Path(t_tools['swiftc']).parent)
    if info.termux_prefix is not None:
      candidates.append(info.termux_prefix / 'bin')
  else:
    found_swiftc = shutil.which('swiftc', path=env.get('PATH'))
    if found_swiftc:
      candidates.append(Path(found_swiftc).parent)
  for bin_dir in candidates:
    if info.is_windows:
      swiftc_cand = bin_dir / 'swiftc.exe'
    else:
      swiftc_cand = bin_dir / 'swiftc.exe' if (bin_dir / 'swiftc.exe').is_file() else bin_dir / 'swiftc'
    if not swiftc_cand.is_file():
      continue
    parent = bin_dir.parent
    for lib_dir in (parent / 'lib', parent / 'usr' / 'lib'):
      if (lib_dir / 'swift').is_dir():
        return (bin_dir, lib_dir)
    if (parent / 'lib').is_dir():
      return (bin_dir, parent / 'lib')
  return None

def stage_host_swift_overlay(*, host_swift_bin_dir, host_swift_lib_dir, overlay_dir, allow_symlinks=None):
  usr_bin = overlay_dir / 'usr' / 'bin'
  usr_lib_swift = overlay_dir / 'usr' / 'lib' / 'swift'
  usr_lib_clang = overlay_dir / 'usr' / 'lib' / 'clang'
  usr_bin.mkdir(parents=True, exist_ok=True)
  usr_lib_swift.mkdir(parents=True, exist_ok=True)
  can_sym = can_create_symlinks(overlay_dir) if allow_symlinks is None else allow_symlinks
  for entry in sorted(host_swift_bin_dir.iterdir()):
    low = entry.name.lower()
    if low.startswith(('swift', 'sourcekit', 'plutil')) or low in ('clang', 'clang++', 'clang.exe', 'clang++.exe', 'ld64.lld', 'ld64.lld.exe'):
      dst = usr_bin / entry.name
      if not dst.exists() and (not dst.is_symlink()):
        safe_symlink_or_copy(entry, dst, target_is_directory=entry.is_dir(), allow_symlinks=can_sym)
  src_swift = host_swift_lib_dir / 'swift'
  if src_swift.is_dir():
    for name in ('shims', 'clang', 'bridging', 'swiftToCxx', 'host', 'macosx'):
      cand = src_swift / name
      if cand.exists() or cand.is_symlink():
        resolved = cand.resolve() if cand.exists() else cand
        dst = usr_lib_swift / name
        if not dst.exists() and (not dst.is_symlink()):
          safe_symlink_or_copy(resolved, dst, target_is_directory=resolved.is_dir(), allow_symlinks=can_sym)
  src_clang = host_swift_lib_dir / 'clang'
  if src_clang.is_dir():
    usr_lib_clang.mkdir(parents=True, exist_ok=True)
    for child in sorted(src_clang.iterdir()):
      if not child.is_dir():
        continue
      dst_ver = usr_lib_clang / child.name
      dst_ver.mkdir(parents=True, exist_ok=True)
      inc = child / 'include'
      if inc.is_dir() and (not (dst_ver / 'include').exists()):
        safe_symlink_or_copy(inc.resolve(), dst_ver / 'include', target_is_directory=True, allow_symlinks=can_sym)
  return overlay_dir

def format_llvm_rsp_token(arg):
  if not arg:
    return '""'
  needs_quote = any((ch.isspace() or ch in ('"', "'", '\\', '@', '#') for ch in arg))
  if not needs_quote:
    return arg
  escaped = arg.replace('\\', '\\\\').replace('"', '\\"')
  return f'"{escaped}"'

def maybe_spill_response_file(cmd, *, threshold_chars=None, rsp_dir=None, prefix='apple-cross-'):
  argv = [str(x) for x in cmd]
  if len(argv) <= 1:
    return (argv, None)
  if threshold_chars is None:
    raw_env = os.environ.get('APPLE_CROSS_RSP_THRESHOLD', '').strip()
    threshold = int(raw_env) if raw_env.isdigit() else DEFAULT_RSP_THRESHOLD_CHARS
  else:
    threshold = threshold_chars
  estimated_len = sum((len(tok) + 3 for tok in argv))
  if estimated_len <= threshold:
    return (argv, None)
  base_dir = Path(rsp_dir) if rsp_dir is not None else Path(tempfile.gettempdir())
  base_dir.mkdir(parents=True, exist_ok=True)
  rsp_path = base_dir / f'{prefix}{uuid.uuid4().hex[:12]}.rsp'
  lines = [format_llvm_rsp_token(tok) for tok in argv[1:]]
  rsp_path.write_text('\n'.join(lines) + '\n', encoding='utf-8', newline='\n')
  return ([argv[0], f'@{rsp_path}'], rsp_path)

def _align_up(value, alignment):
  return value + alignment - 1 & ~(alignment - 1)

def _assemble_win64_shim_code(*, text_rva, iat_rvas, prefix_wstr_rva, si_rva, pi_rva, exit_code_rva, cmd_buf_rva):
  ops = [('bytes', b'H\x83\xecX'), ('rip', (b'\xff\x15', iat_rvas['GetCommandLineW'])), ('bytes', b'H\x89\xc6'), ('bytes', b'\x0f\xb7\x06'), ('bytes', b'f\x83\xf8"'), ('jcc8', (117, 'unquoted_loop')), ('bytes', b'H\x83\xc6\x02'), ('label', 'quoted_loop'), ('bytes', b'\x0f\xb7\x06'), ('bytes', b'f\x85\xc0'), ('jcc8', (116, 'skip_ws')), ('bytes', b'H\x83\xc6\x02'), ('bytes', b'f\x83\xf8"'), ('jcc8', (117, 'quoted_loop')), ('jcc8', (235, 'skip_ws')), ('label', 'unquoted_loop'), ('bytes', b'\x0f\xb7\x06'), ('bytes', b'f\x85\xc0'), ('jcc8', (116, 'skip_ws')), ('bytes', b'f\x83\xf8 '), ('jcc8', (116, 'skip_ws')), ('bytes', b'f\x83\xf8\t'), ('jcc8', (116, 'skip_ws')), ('bytes', b'H\x83\xc6\x02'), ('jcc8', (235, 'unquoted_loop')), ('label', 'skip_ws'), ('bytes', b'\x0f\xb7\x06'), ('bytes', b'f\x83\xf8 '), ('jcc8', (116, 'eat_ws')), ('bytes', b'f\x83\xf8\t'), ('jcc8', (117, 'copy_start')), ('label', 'eat_ws'), ('bytes', b'H\x83\xc6\x02'), ('jcc8', (235, 'skip_ws')), ('label', 'copy_start'), ('rip', (b'H\x8d=', cmd_buf_rva)), ('bytes', b'H\x8d\x9f\xf0\xff\x00\x00'), ('rip', (b'H\x8d\r', prefix_wstr_rva)), ('label', 'copy_prefix'), ('bytes', b'\x0f\xb7\x01'), ('bytes', b'f\x85\xc0'), ('jcc8', (116, 'copy_tail')), ('bytes', b'H9\xdf'), ('jcc8', (115, 'write_nul')), ('bytes', b'f\x89\x07'), ('bytes', b'H\x83\xc1\x02'), ('bytes', b'H\x83\xc7\x02'), ('jcc8', (235, 'copy_prefix')), ('label', 'copy_tail'), ('bytes', b'\x0f\xb7\x06'), ('bytes', b'f\x85\xc0'), ('jcc8', (116, 'write_nul')), ('bytes', b'H9\xdf'), ('jcc8', (115, 'write_nul')), ('bytes', b'f\x89\x07'), ('bytes', b'H\x83\xc6\x02'), ('bytes', b'H\x83\xc7\x02'), ('jcc8', (235, 'copy_tail')), ('label', 'write_nul'), ('bytes', b'1\xc0'), ('bytes', b'f\x89\x07'), ('rip', (b'L\x8d\x15', si_rva)), ('bytes', b'A\xc7\x02h\x00\x00\x00'), ('rip', (b'L\x8d\x1d', pi_rva)), ('bytes', b'1\xc9'), ('rip', (b'H\x8d\x15', cmd_buf_rva)), ('bytes', b'E1\xc0'), ('bytes', b'E1\xc9'), ('bytes', b'H\xc7D$ \x01\x00\x00\x00'), ('bytes', b'H\xc7D$(\x00\x00\x00\x00'), ('bytes', b'H\xc7D$0\x00\x00\x00\x00'), ('bytes', b'H\xc7D$8\x00\x00\x00\x00'), ('bytes', b'L\x89T$@'), ('bytes', b'L\x89\\$H'), ('rip', (b'\xff\x15', iat_rvas['CreateProcessW'])), ('bytes', b'\x85\xc0'), ('jcc8', (117, 'wait_child')), ('bytes', b'\xb9\x7f\x00\x00\x00'), ('rip', (b'\xff\x15', iat_rvas['ExitProcess'])), ('label', 'wait_child'), ('rip', (b'H\x8b\r', pi_rva)), ('bytes', b'\xba\xff\xff\xff\xff'), ('rip', (b'\xff\x15', iat_rvas['WaitForSingleObject'])), ('rip', (b'H\x8d\x15', exit_code_rva)), ('bytes', b'\xc7\x02\x01\x00\x00\x00'), ('rip', (b'H\x8b\r', pi_rva)), ('rip', (b'\xff\x15', iat_rvas['GetExitCodeProcess'])), ('rip', (b'\x8b\r', exit_code_rva)), ('rip', (b'\xff\x15', iat_rvas['ExitProcess'])), ('bytes', b'\xcc')]
  labels = {}
  pc = 0
  for kind, payload in ops:
    if kind == 'label':
      labels[payload] = pc
    elif kind == 'bytes':
      pc += len(payload)
    elif kind == 'jcc8':
      pc += 2
    elif kind == 'rip':
      prefix_bytes, _target_rva = payload
      pc += len(prefix_bytes) + 4
  out = bytearray()
  pc = 0
  for kind, payload in ops:
    if kind == 'label':
      continue
    if kind == 'bytes':
      out.extend(payload)
      pc += len(payload)
    elif kind == 'jcc8':
      opcode, target_label = payload
      next_pc = pc + 2
      disp = labels[target_label] - next_pc
      if not -128 <= disp <= 127:
        raise ValueError(f'Short jump out of range for {target_label}: {disp}')
      out.extend(struct.pack('<Bb', opcode, disp))
      pc = next_pc
    elif kind == 'rip':
      prefix_bytes, target_rva = payload
      next_pc = pc + len(prefix_bytes) + 4
      next_rva = text_rva + next_pc
      disp32 = target_rva - next_rva
      out.extend(prefix_bytes)
      out.extend(struct.pack('<i', disp32))
      pc = next_pc
  return bytes(out)

def _quote_win32_arg(arg):
  if arg and (not any((c in arg for c in (' ', '\t', '"')))):
    return arg
  out = ['"']
  bs = 0
  for ch in arg:
    if ch == '\\':
      bs += 1
    elif ch == '"':
      out.append('\\' * (bs * 2 + 1))
      out.append('"')
      bs = 0
    else:
      if bs:
        out.append('\\' * bs)
        bs = 0
      out.append(ch)
  if bs:
    out.append('\\' * (bs * 2))
  out.append('"')
  return ''.join(out)

def build_win64_pe_shim_exe(python_exe, driver_script, *, extra_args=()):
  prefix_tokens = [_quote_win32_arg(str(python_exe)), _quote_win32_arg(str(driver_script))]
  for item in extra_args:
    prefix_tokens.append(_quote_win32_arg(str(item)))
  prefix_str = ' '.join(prefix_tokens) + ' '
  prefix_utf16 = prefix_str.encode('utf-16le') + b'\x00\x00'
  file_align = 512
  sec_align = 4096
  text_rva = 4096
  rdata_rva = 8192
  imports = ('GetCommandLineW', 'CreateProcessW', 'WaitForSingleObject', 'GetExitCodeProcess', 'ExitProcess')
  ilt_offset = 40
  iat_offset = 88
  dll_name_offset = 136
  dll_name_bytes = b'KERNEL32.dll\x00\x00'
  rdata_tail = bytearray()
  hint_rvas = []
  base_hint_offset = dll_name_offset + len(dll_name_bytes)
  for fn_name in imports:
    if len(rdata_tail) % 2 != 0:
      rdata_tail.append(0)
    entry_rva = rdata_rva + base_hint_offset + len(rdata_tail)
    hint_rvas.append(entry_rva)
    rdata_tail.extend(b'\x00\x00')
    rdata_tail.extend(fn_name.encode('ascii') + b'\x00')
  if len(rdata_tail) % 2 != 0:
    rdata_tail.append(0)
  prefix_offset = base_hint_offset + len(rdata_tail)
  prefix_wstr_rva = rdata_rva + prefix_offset
  rdata_tail.extend(prefix_utf16)
  idt_entry = struct.pack('<IIIII', rdata_rva + ilt_offset, 0, 0, rdata_rva + dll_name_offset, rdata_rva + iat_offset)
  idt_null = b'\x00' * 20
  thunk_array = b''.join((struct.pack('<Q', rva) for rva in [*hint_rvas, 0]))
  rdata_raw = idt_entry + idt_null + thunk_array + thunk_array + dll_name_bytes + bytes(rdata_tail)
  rdata_virtual_size = len(rdata_raw)
  rdata_raw_size = _align_up(rdata_virtual_size, file_align)
  rdata_padded = rdata_raw.ljust(rdata_raw_size, b'\x00')
  bss_rva = rdata_rva + _align_up(rdata_virtual_size, sec_align)
  si_rva = bss_rva + 0
  pi_rva = bss_rva + 112
  exit_code_rva = bss_rva + 136
  cmd_buf_rva = bss_rva + 256
  bss_virtual_size = 66048
  iat_rvas = {name: rdata_rva + iat_offset + idx * 8 for idx, name in enumerate(imports)}
  code_raw = _assemble_win64_shim_code(text_rva=text_rva, iat_rvas=iat_rvas, prefix_wstr_rva=prefix_wstr_rva, si_rva=si_rva, pi_rva=pi_rva, exit_code_rva=exit_code_rva, cmd_buf_rva=cmd_buf_rva)
  text_virtual_size = len(code_raw)
  text_raw_size = _align_up(text_virtual_size, file_align)
  text_padded = code_raw.ljust(text_raw_size, b'\x00')
  headers_size = 1024
  text_file_ptr = headers_size
  rdata_file_ptr = text_file_ptr + text_raw_size
  size_of_image = bss_rva + _align_up(bss_virtual_size, sec_align)
  dos_hdr = bytearray(128)
  dos_hdr[0:2] = b'MZ'
  struct.pack_into('<I', dos_hdr, 60, 128)
  coff_hdr = struct.pack('<4sHHIIIHH', b'PE\x00\x00', 34404, 3, 0, 0, 0, 240, 34)
  data_dirs = [(0, 0)] * 16
  data_dirs[1] = (rdata_rva, 40)
  data_dirs[12] = (rdata_rva + iat_offset, len(thunk_array))
  opt_fixed = struct.pack('<HBBIIIIIQIIHHHHHHIIIIHHQQQQII', 523, 14, 0, text_raw_size, rdata_raw_size, _align_up(bss_virtual_size, file_align), text_rva, text_rva, 5368709120, sec_align, file_align, 6, 0, 0, 0, 6, 0, 0, size_of_image, headers_size, 0, 3, 33120, 1048576, 16384, 1048576, 4096, 0, 16)
  opt_dirs = b''.join((struct.pack('<II', rva, sz) for rva, sz in data_dirs))
  opt_hdr = opt_fixed + opt_dirs
  assert len(opt_hdr) == 240

  def _sec_hdr(name, vsize, vrva, raw_sz, raw_ptr, flags):
    return struct.pack('<8sIIIIIIHHI', name.ljust(8, b'\x00'), vsize, vrva, raw_sz, raw_ptr, 0, 0, 0, 0, flags)
  sec_table = _sec_hdr(b'.text', text_virtual_size, text_rva, text_raw_size, text_file_ptr, 1610612768) + _sec_hdr(b'.rdata', rdata_virtual_size, rdata_rva, rdata_raw_size, rdata_file_ptr, 1073741888) + _sec_hdr(b'.bss', bss_virtual_size, bss_rva, 0, 0, 3221225600)
  header_blob = (bytes(dos_hdr) + coff_hdr + opt_hdr + sec_table).ljust(headers_size, b'\x00')
  return header_blob + text_padded + rdata_padded

def parse_pe32plus_shim_metadata(exe_bytes):
  if len(exe_bytes) < 1024 or exe_bytes[:2] != b'MZ':
    raise ValueError('Invalid DOS MZ header')
  e_lfanew = struct.unpack_from('<I', exe_bytes, 60)[0]
  if exe_bytes[e_lfanew:e_lfanew + 4] != b'PE\x00\x00':
    raise ValueError('Invalid PE signature')
  machine, num_sections, _ts, _sym_ptr, _num_syms, opt_size, characteristics = struct.unpack_from('<HHIIIHH', exe_bytes, e_lfanew + 4)
  opt_off = e_lfanew + 24
  magic = struct.unpack_from('<H', exe_bytes, opt_off)[0]
  if magic != 523:
    raise ValueError(f'Expected PE32+ magic 0x20B, got {magic:#x}')
  entry_rva = struct.unpack_from('<I', exe_bytes, opt_off + 16)[0]
  image_base = struct.unpack_from('<Q', exe_bytes, opt_off + 24)[0]
  subsystem, dll_chars = struct.unpack_from('<HH', exe_bytes, opt_off + 68)
  import_rva, import_size = struct.unpack_from('<II', exe_bytes, opt_off + 112 + 8)
  sec_off = opt_off + opt_size
  sections = []
  for idx in range(num_sections):
    raw_name, vsize, vrva, rsize, rptr, *_rest, flags = struct.unpack_from('<8sIIIIIIHHI', exe_bytes, sec_off + idx * 40)
    sections.append({'name': raw_name.rstrip(b'\x00').decode('ascii', errors='replace'), 'virtual_size': vsize, 'virtual_address': vrva, 'raw_size': rsize, 'raw_ptr': rptr, 'characteristics': flags})

  def _rva_to_off(rva):
    for s in sections:
      if s['raw_size'] > 0 and s['virtual_address'] <= rva < s['virtual_address'] + max(s['virtual_size'], s['raw_size']):
        return int(s['raw_ptr'] + (rva - s['virtual_address']))
    raise ValueError(f'Unmapped RVA {rva:#x}')
  imp_off = _rva_to_off(import_rva)
  ilt_rva, _ts2, _fwd, dll_name_rva, iat_rva = struct.unpack_from('<IIIII', exe_bytes, imp_off)
  dll_off = _rva_to_off(dll_name_rva)
  dll_name = exe_bytes[dll_off:exe_bytes.index(b'\x00', dll_off)].decode('ascii')
  imported_funcs = []
  cursor = _rva_to_off(ilt_rva)
  last_hint_end = 0
  while True:
    thunk = struct.unpack_from('<Q', exe_bytes, cursor)[0]
    cursor += 8
    if thunk == 0:
      break
    hint_off = _rva_to_off(thunk)
    end_nul = exe_bytes.index(b'\x00', hint_off + 2)
    imported_funcs.append(exe_bytes[hint_off + 2:end_nul].decode('ascii'))
    last_hint_end = max(last_hint_end, end_nul + 1)
  if last_hint_end % 2 != 0:
    last_hint_end += 1
  u16_end = last_hint_end
  while u16_end + 1 < len(exe_bytes):
    if exe_bytes[u16_end] == 0 and exe_bytes[u16_end + 1] == 0:
      break
    u16_end += 2
  embedded_prefix = exe_bytes[last_hint_end:u16_end].decode('utf-16le', errors='replace')
  return {'machine': machine, 'characteristics': characteristics, 'magic': magic, 'entry_rva': entry_rva, 'image_base': image_base, 'subsystem': subsystem, 'dll_characteristics': dll_chars, 'import_rva': import_rva, 'import_size': import_size, 'iat_rva': iat_rva, 'dll_name': dll_name, 'imports': imported_funcs, 'sections': sections, 'embedded_prefix': embedded_prefix}

def _find_host_llvm_binary(stem):
  found = find_llvm_tool(stem)
  if found:
    return found
  if os.name == 'nt':
    win_tools = discover_windows_tools()
    if stem in win_tools:
      return win_tools[stem]
    return f'{stem}.exe'
  return f'{stem}-18'

def execute_cross_driver(config, user_args):
  mode = str(config.get('mode') or '')
  args = [str(a) for a in user_args]
  if mode == 'ld64-wrapper':
    from src.ld64_wrapper import main as ld64_main
    return int(ld64_main(args))
  if mode == 'codesign':
    from src.codesign_shim import main as cs_main
    return int(cs_main(args))
  if mode == 'dmg':
    from src.udif_dmg_writer import main as udif_main
    return int(udif_main(args))
  if mode == 'macro-plugin':
    from src.swift_macro_plugin_server import main as macro_main
    cfg_p = str(config.get('config_path') or '')
    plugin_args = ['--config', cfg_p, *args] if cfg_p else args
    return int(macro_main(plugin_args))
  rsp_path = None
  child_env = dict(os.environ)
  if is_wsl_environment(child_env):
    child_env['PATH'] = sanitize_wsl_path(child_env.get('PATH', ''), is_wsl=True)
  configure_host_tls(child_env)
  try:
    if mode in ('macos-clang', 'ios-clang'):
      is_ios = mode == 'ios-clang'
      is_cxx = bool(config.get('is_cxx', False))
      is_sim = bool(config.get('is_sim', False))
      arch = str(config.get('arch') or 'arm64')
      compiler_env_key = 'MACOS_CROSS_CLANGXX' if is_cxx else 'MACOS_CROSS_CLANG'
      compiler_stem = 'clang++' if is_cxx else 'clang'
      compiler = child_env.get(compiler_env_key, '').strip() or _find_host_llvm_binary(compiler_stem)
      prog_name = ''
      next_is_prog = False
      for tok in args:
        if next_is_prog:
          prog_name = tok
          next_is_prog = False
          continue
        if tok in ('--print-prog-name', '-print-prog-name'):
          next_is_prog = True
        elif tok.startswith(('--print-prog-name=', '-print-prog-name=')):
          prog_name = tok.split('=', 1)[1]
      if prog_name:
        prog_map = {'strip': 'llvm-strip', 'dsymutil': 'dsymutil', 'ar': 'llvm-ar', 'ranlib': 'llvm-ranlib', 'lipo': 'llvm-lipo', 'install_name_tool': 'llvm-install-name-tool', 'otool': 'llvm-otool', 'nm': 'llvm-nm'}
        mapped_stem = prog_map.get(prog_name)
        if mapped_stem:
          cfg_bin_dir = str(config.get('bin_dir') or '')
          local_cand = None
          if cfg_bin_dir:
            for _cand_stem in (mapped_stem, prog_name):
              _cp = Path(cfg_bin_dir) / (f'{_cand_stem}.exe' if os.name == 'nt' else _cand_stem)
              if _cp.is_file():
                local_cand = _cp
                break
          resolved_tool = (str(local_cand) if local_cand is not None else None) or find_llvm_tool(mapped_stem) or (discover_windows_tools(child_env).get(mapped_stem) if os.name == 'nt' else None)
          if resolved_tool:
            sys.stdout.write(f'{resolved_tool}\n')
            sys.stdout.flush()
            return 0
        return subprocess.run([compiler, *args], env=child_env, check=False).returncode
      is_info = len(args) == 1 and args[0] == '-v'
      is_compile_only = False
      has_min_ver = False
      has_target = False
      has_sysroot = False
      has_clang_rt = False
      expanded_args = []
      expect_xcfw = False
      for tok in args:
        if expect_xcfw:
          expect_xcfw = False
          from src.xcframework_resolver import resolve_xcframework_clang_flags
          expanded_args.extend(resolve_xcframework_clang_flags(Path(tok), platform='ios' if is_ios else 'macos', arch=arch, simulator=is_sim))
          continue
        if tok == '-xcframework':
          expect_xcfw = True
          continue
        if tok in ('--version', '-dumpversion', '-dumpmachine') or tok.startswith(('-print-', '--print-')):
          is_info = True
        elif tok in ('-c', '-E', '-S', '-M', '-MM', '-fsyntax-only'):
          is_compile_only = True
        elif tok.startswith(('-mmacosx-version-min=', '-mmacos-version-min=', '-miphoneos-version-min=', '-mtargetos=')):
          has_min_ver = True
        elif tok in ('-target', '--target') or tok.startswith('--target='):
          has_target = True
        elif tok in ('-isysroot', '--sysroot') or tok.startswith('--sysroot='):
          has_sysroot = True
        elif 'libclang_rt.' in tok and tok.endswith('.a'):
          has_clang_rt = True
        expanded_args.append(tok)
      if is_info:
        return subprocess.run([compiler, *args], env=child_env, check=False).returncode
      llvm_sys = str(config.get('llvm_sys') or ('ios' if is_ios else 'macos'))
      sdk_env_key = str(config.get('sdk_env_key') or (('IPHONESIMULATOR_SDKROOT' if is_sim else 'IPHONEOS_SDKROOT') if is_ios else 'MACOSX_SDKROOT'))
      sdk = child_env.get(sdk_env_key, '').strip() or str(config.get('sdk_path') or '')
      deploy_env_key = str(config.get('deploy_env_key') or ('IPHONEOS_DEPLOYMENT_TARGET' if is_ios else 'MACOSX_DEPLOYMENT_TARGET'))
      deploy = child_env.get(deploy_env_key, '').strip() or str(config.get('deployment_target') or '13.0')
      rt_env_key = str(config.get('rt_env_key') or (('APPLE_CLANG_RT_IOSSIM' if is_sim else 'APPLE_CLANG_RT_IOS') if is_ios else 'APPLE_CLANG_RT_OSX'))
      clang_rt = child_env.get(rt_env_key, '').strip() or str(config.get('clang_rt_path') or '')
      common_args = []
      if not has_target:
        if is_ios:
          sim_suf = '-simulator' if is_sim else ''
          common_args.extend(['-target', f'arm64-apple-{llvm_sys}{deploy}{sim_suf}'])
        elif has_min_ver:
          common_args.extend(['-target', f'{arch}-apple-darwin'])
        else:
          common_args.extend(['-target', f'{arch}-apple-macos{deploy}'])
      if not has_sysroot and sdk:
        common_args.extend(['-isysroot', sdk])
      if sdk:
        common_args.extend(['-iframework', str(Path(sdk) / 'System' / 'Library' / 'Frameworks')])
      clang_res = str(config.get('clang_resource_dir') or '')
      applied_clang_res = bool(clang_res and (Path(clang_res) / 'include').is_dir())
      if applied_clang_res:
        common_args.extend(['-resource-dir', clang_res])
      cxx_inc = str(config.get('cxx_include_dir') or '')
      if is_cxx and cxx_inc and Path(cxx_inc).is_dir():
        common_args.extend(['-idirafter', cxx_inc])
      clang_inc = str(config.get('clang_include_dir') or '')
      if not applied_clang_res and clang_inc and Path(clang_inc).is_dir() and (not (Path(clang_inc) / 'module.modulemap').is_file()):
        common_args.extend(['-idirafter', clang_inc])
      brew_sysroot = str(config.get('brew_sysroot_dir') or '')
      if brew_sysroot and (Path(brew_sysroot) / 'include').is_dir():
        common_args.extend(['-isystem', str(Path(brew_sysroot) / 'include')])
      if is_compile_only:
        full_cmd = [compiler, *common_args, *expanded_args]
      else:
        link_args = ['-fuse-ld=lld']
        ld_bin_dir = str(config.get('ld_bin_dir') or '')
        if ld_bin_dir and Path(ld_bin_dir).is_dir():
          link_args.append(f'-B{ld_bin_dir}')
          ld_candidates = ('ld64.lld.exe', 'ld64.lld') if os.name == 'nt' else ('ld64.lld',)
          for cand_name in ld_candidates:
            cand_ld = Path(ld_bin_dir) / cand_name
            if cand_ld.is_file() and (os.name == 'nt' or os.access(cand_ld, os.X_OK)):
              link_args.append(f'--ld-path={cand_ld}')
              break
        else:
          cfg_bin_dir = str(config.get('bin_dir') or '')
          win_local_ld = Path(cfg_bin_dir) / 'ld64.lld.exe' if os.name == 'nt' and cfg_bin_dir else None
          found_ld = (str(win_local_ld) if win_local_ld and win_local_ld.is_file() else None) or find_llvm_tool('ld64.lld') or (discover_windows_tools(child_env).get('ld64.lld') if os.name == 'nt' else None)
          if found_ld:
            link_args.append(f'-B{Path(found_ld).parent}')
            link_args.append(f'--ld-path={found_ld}')
        if sdk:
          link_args.extend([f"-F{Path(sdk) / 'System' / 'Library' / 'Frameworks'}", f"-L{Path(sdk) / 'usr' / 'lib'}"])
        swift_lib = str(config.get('swift_macosx_dir') or '')
        if not is_ios and swift_lib and Path(swift_lib).is_dir():
          link_args.append(f'-L{swift_lib}')
        if brew_sysroot and (Path(brew_sysroot) / 'lib').is_dir():
          link_args.append(f"-L{Path(brew_sysroot) / 'lib'}")
        tail_args = []
        if not has_clang_rt and clang_rt and Path(clang_rt).is_file():
          tail_args.extend(['-x', 'none', clang_rt])
        full_cmd = [compiler, *common_args, *link_args, *expanded_args, *tail_args]
      spilled_cmd, rsp_path = maybe_spill_response_file(full_cmd)
      return subprocess.run(spilled_cmd, env=child_env, check=False).returncode
    if mode == 'macos-ld64':
      explicit_ld = child_env.get('MACOS_CROSS_LD64', '').strip()
      cfg_bin_dir = str(config.get('bin_dir') or '')
      win_local_ld = Path(cfg_bin_dir) / 'ld64.lld.exe' if os.name == 'nt' and cfg_bin_dir else None
      if explicit_ld:
        linker_cmd = [explicit_ld]
      elif win_local_ld and win_local_ld.is_file():
        linker_cmd = [str(win_local_ld)]
      else:
        found_ld64 = find_llvm_tool('ld64.lld') or (discover_windows_tools(child_env).get('ld64.lld') if os.name == 'nt' else None)
        if found_ld64:
          linker_cmd = [found_ld64]
        elif os.name == 'nt' and discover_windows_tools(child_env).get('lld'):
          linker_cmd = [discover_windows_tools(child_env)['lld'], '-flavor', 'darwin']
        else:
          linker_cmd = [_find_host_llvm_binary('ld64.lld')]
      sdk = child_env.get('MACOSX_SDKROOT', '').strip() or str(config.get('sdk_path') or '')
      clang_rt = child_env.get('APPLE_CLANG_RT_OSX', '').strip() or str(config.get('clang_rt_path') or '')
      swift_lib = str(config.get('swift_macosx_dir') or '')
      brew_arm = str(config.get('brew_sysroot_arm64') or '')
      brew_x64 = str(config.get('brew_sysroot_x64') or '')
      has_sysroot = False
      target_arch = ''
      next_arch = False
      for tok in args:
        if next_arch:
          target_arch = tok
          next_arch = False
          continue
        if tok == '-syslibroot':
          has_sysroot = True
        elif tok == '-arch':
          next_arch = True
      extra = []
      if not has_sysroot and sdk:
        extra.extend(['-syslibroot', sdk])
      if sdk:
        extra.extend([f"-F{Path(sdk) / 'System' / 'Library' / 'Frameworks'}", f"-L{Path(sdk) / 'usr' / 'lib'}"])
      if swift_lib and Path(swift_lib).is_dir():
        extra.append(f'-L{swift_lib}')
      if target_arch == 'x86_64' and brew_x64 and (Path(brew_x64) / 'lib').is_dir():
        extra.append(f"-L{Path(brew_x64) / 'lib'}")
      elif brew_arm and (Path(brew_arm) / 'lib').is_dir():
        extra.append(f"-L{Path(brew_arm) / 'lib'}")
      tail = [clang_rt] if clang_rt and Path(clang_rt).is_file() else []
      link_payload = [*extra, *args, *tail]
      if len(linker_cmd) > 1:
        spilled_tail, rsp_path = maybe_spill_response_file([linker_cmd[0], *link_payload])
        spilled_cmd = [*linker_cmd, *spilled_tail[1:]]
      else:
        spilled_cmd, rsp_path = maybe_spill_response_file([*linker_cmd, *link_payload])
      return subprocess.run(spilled_cmd, env=child_env, check=False).returncode
    if mode == 'swiftc':
      swiftc_exe = str(config['swiftc_exe'])
      default_target = str(config['default_target'])
      default_sdk = str(config['sdk_path'])
      base_flags = [str(x) for x in config.get('base_flags') or []]
      has_target = False
      has_sdk = False
      eff_sdk = default_sdk
      prev_sdk = False
      for tok in args:
        if prev_sdk:
          eff_sdk = tok
          prev_sdk = False
          continue
        if tok in ('-target', '--target') or tok.startswith('-target='):
          has_target = True
        elif tok in ('-sdk', '--sdk'):
          has_sdk = True
          prev_sdk = True
        elif tok.startswith(('-sdk=', '--sdk=')):
          has_sdk = True
          eff_sdk = tok.split('=', 1)[1]
      def_args = []
      if not has_target:
        def_args.extend(['-target', default_target])
      if not has_sdk:
        def_args.extend(['-sdk', default_sdk])
      child_env['SDKROOT'] = eff_sdk
      full_cmd = [swiftc_exe, *def_args, *base_flags, '-Xclang-linker', '-isysroot', '-Xclang-linker', eff_sdk, *args]
      spilled_cmd, rsp_path = maybe_spill_response_file(full_cmd)
      return subprocess.run(spilled_cmd, env=child_env, check=False).returncode
    if mode == 'actool':
      from src.actool_shim import main_actool
      return main_actool(args)
    if mode == 'xcrun':
      from src.xcodebuild_shim import main_xcrun
      return main_xcrun(args)
    if mode == 'xcodebuild':
      from src.xcodebuild_shim import main_xcodebuild
      return main_xcodebuild(args)
    raise ValueError(f'Unsupported cross driver mode: {mode!r}')
  finally:
    if rsp_path is not None:
      rsp_path.unlink(missing_ok=True)

def write_windows_native_wrapper_bundle(*, bin_dir, stem, driver_config, python_exe=None):
  bin_dir.mkdir(parents=True, exist_ok=True)
  repo_root = Path(__file__).resolve().parent.parent
  eff_python = str(python_exe or os.environ.get('APPLE_CROSS_PYTHON') or sys.executable or 'python.exe')
  driver_py = bin_dir / f'.{stem}-driver.py'
  cfg_json = json.dumps(dict(driver_config), sort_keys=True)
  driver_py.write_text('\n'.join(['from __future__ import annotations', 'import json', 'import os', 'import subprocess', 'import sys', f'REPO_ROOT = {str(repo_root)!r}', f'CONFIG = json.loads({cfg_json!r})', 'def _fast_compile(cfg, args):', "    mode = cfg.get('mode', '')", "    if mode not in ('macos-clang', 'ios-clang') or '-c' not in args:", '        return None', "    if os.environ.get('WSL_DISTRO_NAME') or os.environ.get('WSL_INTEROP'):", '        return None', '    for t in args:', _ac_get_tpl('tpl_72'), '            return None', "    is_cxx = bool(cfg.get('is_cxx', False))", _ac_get_tpl('tpl_73'), "    if not cc or not cc.lower().endswith('.exe') or not os.path.isfile(cc):", '        return None', "    is_ios = mode == 'ios-clang'", "    is_sim = bool(cfg.get('is_sim', False))", "    arch = str(cfg.get('arch') or 'arm64')", "    llvm_sys = str(cfg.get('llvm_sys') or ('ios' if is_ios else 'macos'))", _ac_get_tpl('tpl_74'), "    sdk = os.environ.get(sdk_k, '').strip() or str(cfg.get('sdk_path') or '')", _ac_get_tpl('tpl_75'), _ac_get_tpl('tpl_76'), _ac_get_tpl('tpl_77'), _ac_get_tpl('tpl_78'), _ac_get_tpl('tpl_79'), '    ca = []', '    if not has_t:', '        if is_ios:', "            sim = '-simulator' if is_sim else ''", "            ca.extend(['-target', f'arm64-apple-{llvm_sys}{dep}{sim}'])", '        elif has_m:', "            ca.extend(['-target', f'{arch}-apple-darwin'])", '        else:', "            ca.extend(['-target', f'{arch}-apple-macos{dep}'])", '    if not has_s and sdk:', "        ca.extend(['-isysroot', sdk])", '    if sdk:', _ac_get_tpl('tpl_80'), "    cr = str(cfg.get('clang_resource_dir') or '')", "    _has_cr = bool(cr and os.path.isdir(os.path.join(cr, 'include')))", '    if _has_cr:', "        ca.extend(['-resource-dir', cr])", "    cx = str(cfg.get('cxx_include_dir') or '')", '    if is_cxx and cx and os.path.isdir(cx):', "        ca.extend(['-idirafter', cx])", "    ci = str(cfg.get('clang_include_dir') or '')", _ac_get_tpl('tpl_81'), "        ca.extend(['-idirafter', ci])", "    br = str(cfg.get('brew_sysroot_dir') or '')", "    if br and os.path.isdir(os.path.join(br, 'include')):", "        ca.extend(['-isystem', os.path.join(br, 'include')])", '    cmd = [cc, *ca, *args]', "    _rt = os.environ.get('APPLE_CROSS_RSP_THRESHOLD', '').strip()", '    _thr = int(_rt) if _rt.isdigit() else 24000', '    if sum(len(x) + 3 for x in cmd) >= _thr:', '        return None', '    return subprocess.run(cmd, check=False).returncode', "if __name__ == '__main__':", '    _rc = _fast_compile(CONFIG, sys.argv[1:])', '    if _rc is not None:', '        raise SystemExit(_rc)', '    if REPO_ROOT not in sys.path:', '        sys.path.insert(0, REPO_ROOT)', '    from src.host_adapter import execute_cross_driver', '    raise SystemExit(execute_cross_driver(CONFIG, sys.argv[1:]))', '']), encoding='utf-8', newline='\n')
  ensure_executable([driver_py])
  cmd_path = bin_dir / f'{stem}.cmd'
  cmd_path.write_text(f'@echo off\r\nsetlocal\r\n"{eff_python}" "{driver_py}" %*\r\nexit /b %ERRORLEVEL%\r\n', encoding='utf-8', newline='')
  exe_path = bin_dir / f'{stem}.exe'
  exe_path.write_bytes(build_win64_pe_shim_exe(eff_python, driver_py))
  return (exe_path, cmd_path, driver_py)

def is_elf_static_et_exec(path):
  p = Path(path)
  try:
    with p.open('rb') as fh:
      hdr = fh.read(64)
      if len(hdr) < 52 or hdr[:4] != b'\x7fELF':
        return False
      ei_class = hdr[4]
      endian = '<' if hdr[5] == 1 else '>' if hdr[5] == 2 else ''
      if not endian:
        return False
      e_type = struct.unpack_from(f'{endian}H', hdr, 16)[0]
      if e_type != 2:
        return False
      if ei_class == 2:
        if len(hdr) < 64:
          return False
        e_phoff = struct.unpack_from(f'{endian}Q', hdr, 32)[0]
        e_phentsize, e_phnum = struct.unpack_from(f'{endian}HH', hdr, 54)
      elif ei_class == 1:
        e_phoff = struct.unpack_from(f'{endian}I', hdr, 28)[0]
        e_phentsize, e_phnum = struct.unpack_from(f'{endian}HH', hdr, 42)
      else:
        return False
      if e_phoff == 0 or e_phentsize < 4 or e_phnum == 0 or (e_phnum > 128):
        return True
      fh.seek(e_phoff)
      for _ in range(e_phnum):
        ph = fh.read(e_phentsize)
        if len(ph) < 4:
          break
        p_type = struct.unpack_from(f'{endian}I', ph, 0)[0]
        if p_type == 3:
          return False
      return True
  except OSError:
    return False

def wrap_termux_static_et_exec(binary_path, *, force_termux=None):
  is_t = is_termux_environment() if force_termux is None else force_termux
  if not is_t:
    return False
  bin_path = Path(binary_path)
  real_path = bin_path.with_name(f'{bin_path.name}.real')
  if real_path.is_file() or not bin_path.is_file():
    return False
  if not is_elf_static_et_exec(bin_path):
    return False
  bin_path.rename(real_path)
  py_shebang = f"#!{Path(DEFAULT_TERMUX_PREFIX) / 'bin' / 'python3'}"
  if sys.executable and 'com.termux' in sys.executable.replace('\\', '/'):
    py_shebang = f'#!{sys.executable}'
  wrapper_src = f"{py_shebang}\nimport os, shlex, subprocess, sys\nREAL = {str(real_path)!r}{_ac_get_tpl('tpl_68')}{DEFAULT_TERMUX_PREFIX}{_ac_get_tpl('tpl_69')}"
  bin_path.write_text(wrapper_src, encoding='utf-8', newline='\n')
  try:
    os.chmod(real_path, 493)
    os.chmod(bin_path, 493)
  except OSError:
    pass
  return True

def stage_ipa_for_local_idroid(ipa_path, *, idroid_root='/data/local/idroid', bundle_id_override='', rcodesign_path=None, app_uuid='', dry_run=False):
  import plistlib
  src_ipa = Path(ipa_path).resolve()
  if not src_ipa.is_file():
    raise FileNotFoundError(f'IPA/TIPA archive not found: {src_ipa}')
  container_uuid = (app_uuid.strip() or str(uuid.uuid4())).upper()
  root_path = Path(idroid_root)
  if (root_path / 'private' / 'var' / 'containers').is_dir():
    bundle_container = root_path / 'private' / 'var' / 'containers' / 'Bundle' / 'Application' / container_uuid
  else:
    bundle_container = root_path / 'data' / 'Containers' / 'Bundle' / 'Application' / container_uuid
  with tempfile.TemporaryDirectory(prefix='apple-cross-idroid-') as tmp_str:
    tmp_dir = Path(tmp_str)
    with zipfile.ZipFile(src_ipa, 'r') as zf:
      for member in zf.infolist():
        norm_name = member.filename.replace('\\', '/')
        if norm_name.startswith('/') or '..' in norm_name.split('/'):
          raise ValueError(f'Unsafe path in IPA archive: {member.filename!r}')
      zf.extractall(tmp_dir)
    payload_dir = tmp_dir / 'Payload'
    app_dirs = sorted(payload_dir.glob('*.app')) if payload_dir.is_dir() else []
    if not app_dirs:
      raise ValueError(f'No Payload/<App>.app bundle found inside {src_ipa}')
    extracted_app = app_dirs[0]
    info_plist_path = extracted_app / 'Info.plist'
    if not info_plist_path.is_file():
      raise ValueError(f'Missing Info.plist inside {extracted_app.name}')
    plist_data = plistlib.loads(info_plist_path.read_bytes())
    bundle_id = bundle_id_override.strip() or str(plist_data.get('CFBundleIdentifier') or 'com.example.app')
    exe_name = str(plist_data.get('CFBundleExecutable') or extracted_app.stem)
    idroid_ident = f'IDROIDAPPS.{bundle_id}'
    main_bin = extracted_app / exe_name
    if main_bin.is_file():
      ensure_executable([main_bin])
    eff_rcodesign = str(rcodesign_path) if rcodesign_path and Path(rcodesign_path).is_file() else discover_termux_tools().get('rcodesign') or shutil.which('rcodesign') or ''
    resigned = False
    if eff_rcodesign and (not dry_run):
      res = subprocess.run([eff_rcodesign, 'sign', '--binary-identifier', f'{bundle_id}={idroid_ident}', str(extracted_app)], capture_output=True, text=True, check=False)
      if res.returncode == 0:
        resigned = True
      else:
        res2 = subprocess.run([eff_rcodesign, 'sign', str(extracted_app)], capture_output=True, text=True, check=False)
        resigned = res2.returncode == 0
    dest_app = bundle_container / extracted_app.name
    metadata_plist_path = bundle_container / '.com.apple.mobile_container_manager.metadata.plist'
    manifest_path = bundle_container / 'idroid-install-manifest.json'
    if not dry_run:
      bundle_container.mkdir(parents=True, exist_ok=True)
      if dest_app.exists():
        shutil.rmtree(dest_app)
      shutil.copytree(extracted_app, dest_app, symlinks=True)
      if (dest_app / exe_name).is_file():
        ensure_executable([dest_app / exe_name])
      mcm_meta = {'MCMMetadataIdentifier': bundle_id, 'MCMMetadataUUID': container_uuid, 'MCMMetadataContentDataClass': 1}
      metadata_plist_path.write_bytes(plistlib.dumps(mcm_meta, fmt=plistlib.FMT_XML, sort_keys=True))
      manifest = {'app_name': extracted_app.stem, 'bundle_id': bundle_id, 'idroid_identifier': idroid_ident, 'executable': exe_name, 'container_uuid': container_uuid, 'app_path': str(dest_app), 'resigned': resigned}
      manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + '\n', encoding='utf-8', newline='\n')
  return {'bundle_id': bundle_id, 'idroid_identifier': idroid_ident, 'container_uuid': container_uuid, 'app_path': str(dest_app), 'manifest_path': str(manifest_path), 'resigned': 'true' if resigned else 'false', 'dry_run': 'true' if dry_run else 'false'}

def collect_doctor_report(*, cache_dir=None, environ=None):
  env = os.environ if environ is None else environ
  host = detect_host_environment(env)
  probe_target = cache_dir if cache_dir and cache_dir.exists() else None
  symlinks_ok = can_create_symlinks(probe_target, environ=env)
  if host.is_windows:
    tools = discover_windows_tools(env)
  elif host.is_termux:
    tools = discover_termux_tools(env)
  elif host.is_harmonyos:
    raw_hb = discover_harmonyos_tools(env, probe_versions=False)
    tools = {k: str(v) for k, v in raw_hb.items() if isinstance(v, str)}
  elif host.is_ios_native:
    tools = discover_ios_native_tools(env, procursus_prefix=host.procursus_prefix)
  elif host.is_ashell:
    tools = {'wasi_runtime': host.wasi_runtime, 'git': host.git_fallback or 'lg2'}
  else:
    tools = {}
    for stem in ('clang', 'clang++', 'ld64.lld', 'llvm-ar', 'llvm-lipo', 'llvm-strip', 'dsymutil'):
      hit = find_llvm_tool(stem)
      if hit:
        tools[stem] = hit
    for extra in ('swift', 'swiftc', 'rcodesign'):
      hit = shutil.which(extra, path=env.get('PATH'))
      if hit:
        tools[extra] = hit
  host_swift = discover_host_swift_toolchain(host, environ=env)
  recommendations = []
  has_linker = 'ld64.lld' in tools or 'lld' in tools
  if host.is_ios_native:
    recommendations.append(_ac_get_tpl('tpl_70'))
  elif host.is_ashell:
    recommendations.append(_ac_get_tpl('tpl_82'))
  elif host.is_harmonyos and host.uses_wasi:
    recommendations.append(f'Native Harmonybrew LLVM 19+ absent; falling back to WASI toolchain via {host.wasi_runtime} (`llvm-apple-wasi` + `apple-cross-core.wasm`).')
  elif 'clang' not in tools or not has_linker:
    if host.is_windows:
      recommendations.append(_ac_get_tpl('tpl_83'))
    elif host.is_termux:
      recommendations.append(_ac_get_tpl('tpl_84'))
    elif host.is_harmonyos:
      recommendations.append(_ac_get_tpl('tpl_85'))
    else:
      recommendations.append(_ac_get_tpl('tpl_86'))
  if host.is_termux and host.tls_ca_bundle is None:
    recommendations.append(_ac_get_tpl('tpl_71'))
  return {'host_kind': host.host_kind, 'host_os': host.host_os, 'host_tag': host.host_tag, 'arch': host.arch, 'python_version': platform_python_version(), 'is_windows': host.is_windows, 'is_wsl': host.is_wsl, 'is_termux': host.is_termux, 'is_harmonyos': host.is_harmonyos, 'is_ashell': host.is_ashell, 'is_ios_native': host.is_ios_native, 'ios_track': host.ios_track, 'is_idroid': host.is_idroid, 'procursus_prefix': str(host.procursus_prefix) if host.procursus_prefix else '', 'uses_musl': host.uses_musl, 'uses_wasi': host.uses_wasi, 'wasi_runtime': host.wasi_runtime, 'max_concurrency': host.max_concurrency, 'allow_fork': host.allow_fork, 'git_fallback': host.git_fallback, 'symlinks_supported': symlinks_ok, 'sdk_layout_mode': 'symlink' if symlinks_ok else 'flattened-copy (zero-admin)', 'tls_ca_bundle': str(host.tls_ca_bundle) if host.tls_ca_bundle else '', 'host_swift_toolchain': {'bin_dir': str(host_swift[0]), 'lib_dir': str(host_swift[1])} if host_swift is not None else None, 'udif_dmg_engine': 'pure-python-udzo (zlib + ISO9660/RockRidge + koly/mish)', 'cache_dir': str(cache_dir) if cache_dir is not None else '', 'discovered_tools': tools, 'recommendations': recommendations}

def platform_python_version():
  return f'{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}'
