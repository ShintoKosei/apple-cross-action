# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations
from src.rust_core import get_rust_template as _ac_get_tpl
import argparse
import json
import os
import plistlib
import re
import shutil
import stat
import struct
import tarfile
import tempfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence
from src.common import download_file, ensure_executable, find_llvm_tool, get_bool_input, get_host_arch, get_input, get_work_dir, log_error, log_info, log_warn, run_cmd, set_github_output, tar_extractall_compat, validate_https_url, verify_sha256, which_linux_tool
from src.host_adapter import detect_host_environment, is_flat_sdk_requested
from src.ios_scene_bridge import BRIDGE_CLASS_NAME, IOS_SCENE_BRIDGE_OBJC_SRC
from src.macho_align import align_bundle_machos, align_macho64_linkedit_stroff_file
from src.package_ios import package_ios
from src.xcframework_resolver import resolve_xcframework_slice
HERMES_HBC_MAGIC = b'\xc6\x1f\xbc\x03\xc1\x03\x19\x1f'
EXPO_VECTOR_ICON_FONT_ALIAS_OBJC = _ac_get_tpl('tpl_172')
APPLE_CROSS_RN_BOOTSTRAP_OBJCXX = _ac_get_tpl('tpl_173')

def render_clean_room_rn_app_delegate_sources(module_name):
  safe_mod = module_name.replace('"', '\\"').strip() or 'main'
  app_delegate_h = _ac_get_tpl('tpl_174')
  app_delegate_mm = f"{_ac_get_tpl('tpl_176')}{safe_mod}{_ac_get_tpl('tpl_177')}"
  main_m = _ac_get_tpl('tpl_175')
  return {'AppDelegate.h': app_delegate_h, 'AppDelegate.mm': app_delegate_mm, 'main.m': main_m}
DEFAULT_HERMES_SOURCE_TAG = 'v0.12.0'
DEFAULT_RN_VERSION = '0.79.0'
MIN_AUTHENTIC_RN_IPA_BYTES = 6 * 1024 * 1024
REACT_PREBUILT_XCFRAMEWORKS = ('React.xcframework', 'ReactNativeDependencies.xcframework', 'ReactNativeHeaders.xcframework', 'hermes.xcframework')
_ELF_EM_X86_64 = 62
_ELF_EM_AARCH64 = 183
_PE_MACHINE_AMD64 = 34404
_PE_MACHINE_ARM64 = 43620

class ReactNativeIosBuildError(RuntimeError):
  pass

@dataclass
class ReactNativeModuleInfo:
  name: str
  root_dir: Path
  source_files: list[Path] = field(default_factory=list)
  include_dirs: list[Path] = field(default_factory=list)
  frameworks: list[str] = field(default_factory=list)
  vendored_xcframeworks: list[Path] = field(default_factory=list)

def detect_binary_arch(path):
  p = Path(path)
  if not p.is_file():
    return ('unknown', 'unknown')
  try:
    with open(p, 'rb') as fh:
      head = fh.read(256)
  except OSError:
    return ('unknown', 'unknown')
  if len(head) >= 20 and head[:4] == b'\x7fELF':
    endian = '<' if head[5] == 1 else '>'
    e_machine = struct.unpack_from(f'{endian}H', head, 18)[0]
    if e_machine == _ELF_EM_AARCH64:
      return ('linux', 'aarch64')
    if e_machine == _ELF_EM_X86_64:
      return ('linux', 'x86_64')
    return ('linux', f'elf-{e_machine}')
  if len(head) >= 64 and head[:2] == b'MZ':
    pe_off = struct.unpack_from('<I', head, 60)[0]
    try:
      with open(p, 'rb') as fh:
        fh.seek(pe_off)
        pe_hdr = fh.read(6)
      if len(pe_hdr) == 6 and pe_hdr[:4] == b'PE\x00\x00':
        machine = struct.unpack_from('<H', pe_hdr, 4)[0]
        if machine == _PE_MACHINE_AMD64:
          return ('windows', 'x86_64')
        if machine == _PE_MACHINE_ARM64:
          return ('windows', 'aarch64')
    except OSError:
      pass
    return ('windows', 'unknown')
  if len(head) >= 8:
    magic = head[:4]
    if magic in (b'\xcf\xfa\xed\xfe', b'\xfe\xed\xfa\xcf'):
      endian = '<' if magic == b'\xcf\xfa\xed\xfe' else '>'
      cputype = struct.unpack_from(f'{endian}I', head, 4)[0]
      if cputype == 16777228:
        return ('darwin', 'aarch64')
      if cputype == 16777223:
        return ('darwin', 'x86_64')
    if magic in (b'\xca\xfe\xba\xbe', b'\xbe\xba\xfe\xca'):
      return ('darwin', 'universal')
  return ('unknown', 'unknown')

def binary_matches_host_arch(path, *, host_os=None, host_arch=None):
  host = detect_host_environment()
  eff_os = (host_os or ('windows' if host.is_windows else 'linux')).strip().lower()
  if eff_os in ('android', 'android-termux', 'termux', 'wsl', 'wsl2'):
    eff_os = 'linux'
  eff_arch = (host_arch or get_host_arch()).strip().lower()
  if eff_arch == 'arm64':
    eff_arch = 'aarch64'
  elif eff_arch in ('amd64', 'x64'):
    eff_arch = 'x86_64'
  bin_os, bin_arch = detect_binary_arch(path)
  if bin_os == 'unknown':
    try:
      with open(path, 'rb') as fh:
        if fh.read(2) == b'#!':
          return eff_os != 'windows'
    except OSError:
      pass
    return False
  if bin_os != eff_os:
    return False
  return bin_arch == eff_arch or bin_arch == 'universal'

def _resolve_tool_cache_dir(explicit=None):
  if explicit is not None and str(explicit).strip():
    p = Path(os.path.abspath(str(explicit).strip()))
    p.mkdir(parents=True, exist_ok=True)
    return p
  for env_key in ('APPLE_CROSS_TOOL_CACHE', 'RUNNER_TOOL_CACHE'):
    val = os.environ.get(env_key, '').strip()
    if val:
      p = Path(os.path.abspath(val))
      p.mkdir(parents=True, exist_ok=True)
      return p
  p = Path.home() / '.cache' / 'macos-cross' / 'tools'
  p.mkdir(parents=True, exist_ok=True)
  return p

def infer_hermes_source_tag(project_dir, explicit=''):
  if explicit.strip():
    return explicit.strip()
  if project_dir is not None:
    hv_file = project_dir / 'node_modules' / 'react-native' / 'sdks' / '.hermesversion'
    if hv_file.is_file():
      raw = hv_file.read_text(encoding='utf-8', errors='replace').strip()
      if raw:
        return raw
    hc_pkg = project_dir / 'node_modules' / 'hermes-compiler' / 'package.json'
    if hc_pkg.is_file():
      try:
        data = json.loads(hc_pkg.read_text(encoding='utf-8'))
        ver = str(data.get('version') or '').strip()
        if ver:
          return f'v{ver}' if not ver.startswith('v') else ver
      except (OSError, json.JSONDecodeError):
        pass
  return DEFAULT_HERMES_SOURCE_TAG

def build_hermes_source_url(hermes_tag):
  tag = hermes_tag.strip()
  if not tag:
    tag = DEFAULT_HERMES_SOURCE_TAG
  url = f'https://github.com/facebook/hermes/archive/refs/tags/{tag}.tar.gz'
  return validate_https_url(url, 'hermes-source-url')

def build_hermesc_from_source(*, hermes_tag, dest_binary, work_dir=None, source_tarball_url='', expected_sha256=''):
  cmake_bin = which_linux_tool('cmake') or shutil.which('cmake')
  ninja_bin = which_linux_tool('ninja') or shutil.which('ninja')
  if not cmake_bin:
    raise ReactNativeIosBuildError("CMake ('cmake') is required to build host ARM64 hermesc from MIT Hermes source.")
  url = source_tarball_url.strip() or build_hermes_source_url(hermes_tag)
  validate_https_url(url, 'hermes-source-url')
  wd = work_dir or get_work_dir(prefix='hermesc-src-', register_scrub=True)
  wd.mkdir(parents=True, exist_ok=True)
  tarball = wd / f"hermes-{re.sub('[^A-Za-z0-9._-]+', '_', hermes_tag)}.tar.gz"
  src_extract = wd / 'src'
  build_dir = wd / 'build'
  log_info(f'F30 ARM64 fallback: fetching MIT Hermes source ({hermes_tag}) to build host hermesc...')
  download_file(url, tarball, expected_sha256=expected_sha256)
  src_extract.mkdir(parents=True, exist_ok=True)
  with tarfile.open(tarball, 'r:*') as tf:
    tar_extractall_compat(tf, src_extract)
  subdirs = [d for d in src_extract.iterdir() if d.is_dir()]
  hermes_src_root = subdirs[0] if len(subdirs) == 1 else src_extract
  cfg_cmd = [cmake_bin, '-S', str(hermes_src_root), '-B', str(build_dir), '-DCMAKE_POLICY_VERSION_MINIMUM=3.5', '-DCMAKE_BUILD_TYPE=Release', '-DHERMES_BUILD_APPLE_FRAMEWORK=OFF', '-DHERMES_ENABLE_DEBUGGER=OFF', '-DHERMES_ENABLE_INTL=OFF', '-DHERMES_ENABLE_TEST_SUITE=OFF']
  if ninja_bin:
    cfg_cmd.extend(['-G', 'Ninja'])
  run_cmd(cfg_cmd)
  run_cmd([cmake_bin, '--build', str(build_dir), '--target', 'hermesc', '--parallel'])
  exe_name = 'hermesc.exe' if os.name == 'nt' else 'hermesc'
  built_candidates = [build_dir / 'bin' / exe_name, build_dir / 'tools' / 'hermesc' / exe_name]
  built_bin = next((c for c in built_candidates if c.is_file()), None)
  if built_bin is None:
    hits = list(build_dir.rglob(exe_name))
    built_bin = hits[0] if hits else None
  if built_bin is None or not built_bin.is_file():
    raise ReactNativeIosBuildError(f"Hermes CMake build succeeded but '{exe_name}' was not found under {build_dir}")
  dest_binary.parent.mkdir(parents=True, exist_ok=True)
  shutil.copy2(built_bin, dest_binary)
  ensure_executable([dest_binary])
  return dest_binary

def resolve_or_build_hermesc(project_dir=None, *, explicit_path='', tool_cache_dir=None, hermes_version='', host_os=None, host_arch=None, allow_source_build=True, env=None, work_dir=None):
  proc_env = os.environ if env is None else env
  host = detect_host_environment(proc_env)
  eff_os = (host_os or ('windows' if host.is_windows else 'linux')).strip().lower()
  if eff_os in ('android', 'android-termux', 'termux', 'wsl', 'wsl2'):
    eff_os = 'linux'
  eff_arch = (host_arch or get_host_arch()).strip().lower()
  if eff_arch == 'arm64':
    eff_arch = 'aarch64'
  elif eff_arch in ('amd64', 'x64'):
    eff_arch = 'x86_64'
  exe_suf = '.exe' if eff_os == 'windows' else ''
  env_cli = explicit_path.strip() or proc_env.get('HERMES_CLI_PATH', '').strip()
  if env_cli:
    p = Path(os.path.expanduser(env_cli)).resolve()
    if not p.is_file():
      raise ReactNativeIosBuildError(f'HERMES_CLI_PATH does not exist: {p}')
    if not binary_matches_host_arch(p, host_os=eff_os, host_arch=eff_arch):
      raise ReactNativeIosBuildError(f'HERMES_CLI_PATH binary {p} does not match host {eff_os}-{eff_arch}')
    ensure_executable([p])
    return p
  plat_dirs: list[str]
  if eff_os == 'windows':
    plat_dirs = ['win64-bin', 'win-arm64-bin'] if eff_arch == 'x86_64' else ['win-arm64-bin', 'win64-bin']
  elif eff_os == 'darwin':
    plat_dirs = ['osx-bin']
  elif eff_arch == 'aarch64':
    plat_dirs = ['linux-arm64-bin', 'linux64-bin']
  else:
    plat_dirs = ['linux64-bin']
  proj = Path(project_dir).resolve() if project_dir is not None else None
  npm_candidates = []
  if proj is not None:
    for pd in plat_dirs:
      npm_candidates.append(proj / 'node_modules' / 'hermes-compiler' / 'hermesc' / pd / f'hermesc{exe_suf}')
      npm_candidates.append(proj / 'node_modules' / 'react-native' / 'sdks' / 'hermesc' / pd / f'hermesc{exe_suf}')
  path_hit = shutil.which('hermesc')
  if path_hit:
    npm_candidates.append(Path(path_hit).resolve())
  for cand in npm_candidates:
    if not cand.is_file():
      continue
    if binary_matches_host_arch(cand, host_os=eff_os, host_arch=eff_arch):
      ensure_executable([cand])
      return cand
    log_warn(f'Skipping architecture-mismatched hermesc candidate {cand} on host {eff_os}-{eff_arch} (F30)')
  tag = infer_hermes_source_tag(proj, hermes_version)
  tc = _resolve_tool_cache_dir(tool_cache_dir)
  safe_tag = re.sub('[^A-Za-z0-9._-]+', '_', tag)
  cached_bin = tc / 'hermesc' / safe_tag / f'{eff_os}-{eff_arch}' / f'hermesc{exe_suf}'
  if cached_bin.is_file() and binary_matches_host_arch(cached_bin, host_os=eff_os, host_arch=eff_arch):
    ensure_executable([cached_bin])
    log_info(f'Reusing cached host hermesc ({eff_os}-{eff_arch}): {cached_bin}')
    return cached_bin
  if not allow_source_build:
    raise ReactNativeIosBuildError(f"No host-compatible hermesc found for {eff_os}-{eff_arch}{_ac_get_tpl('tpl_178')}")
  return build_hermesc_from_source(hermes_tag=tag, dest_binary=cached_bin, work_dir=work_dir)

def detect_rn_project_metadata(project_dir, *, app_name='', bundle_id='', rn_version=''):
  pkg_json = project_dir / 'package.json'
  pkg = {}
  if pkg_json.is_file():
    try:
      pkg = json.loads(pkg_json.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError):
      pkg = {}
  deps = {}
  deps.update(pkg.get('dependencies') or {})
  deps.update(pkg.get('devDependencies') or {})
  is_expo = 'expo' in deps or (project_dir / 'app.json').is_file()
  app_cfg = {}
  app_json = project_dir / 'app.json'
  if app_json.is_file():
    try:
      raw_app = json.loads(app_json.read_text(encoding='utf-8'))
      app_cfg = raw_app.get('expo') if isinstance(raw_app.get('expo'), dict) else raw_app
    except (OSError, json.JSONDecodeError):
      app_cfg = {}
  raw_rn_ver = rn_version.strip() or str(deps.get('react-native') or '').strip()
  rn_pkg = project_dir / 'node_modules' / 'react-native' / 'package.json'
  if not rn_version.strip() and rn_pkg.is_file():
    try:
      raw_rn_ver = str(json.loads(rn_pkg.read_text(encoding='utf-8')).get('version') or raw_rn_ver)
    except (OSError, json.JSONDecodeError):
      pass
  ver_m = re.search('(\\d+\\.\\d+\\.\\d+(?:-[A-Za-z0-9.]+)?)', raw_rn_ver)
  eff_rn_ver = ver_m.group(1) if ver_m else DEFAULT_RN_VERSION
  inferred_name = app_name.strip() or str(app_cfg.get('name') or '').strip() or str(pkg.get('name') or 'ReactNativeApp').strip()
  safe_app_name = re.sub('[^A-Za-z0-9_]+', '', inferred_name) or 'ReactNativeApp'
  ios_cfg = app_cfg.get('ios') if isinstance(app_cfg.get('ios'), dict) else {}
  inferred_bid = bundle_id.strip() or str(ios_cfg.get('bundleIdentifier') or '').strip() or f'com.example.{safe_app_name.lower()}'
  return {'is_expo': is_expo, 'rn_version': eff_rn_ver, 'app_name': safe_app_name, 'display_name': app_name.strip() or inferred_name, 'bundle_id': inferred_bid, 'main_entry': str(pkg.get('main') or '').strip()}

def resolve_js_entry_file(project_dir, *, explicit_entry='', is_expo=False):
  if explicit_entry.strip():
    return explicit_entry.strip()
  candidates = ['index.ios.js', 'index.ios.ts', 'index.js', 'index.ts', 'index.tsx']
  if is_expo:
    candidates.extend(['node_modules/expo-router/entry.js', 'node_modules/expo/AppEntry.js', 'App.tsx', 'App.js'])
  for rel in candidates:
    if (project_dir / rel).is_file():
      return rel
  return 'node_modules/expo/AppEntry.js' if is_expo else 'index.js'

def bundle_js_with_metro_or_expo(project_dir, output_js, *, is_expo=False, entry_file='', assets_dest=None, dev=False):
  output_js.parent.mkdir(parents=True, exist_ok=True)
  if assets_dest is not None:
    assets_dest.mkdir(parents=True, exist_ok=True)
  npx_bin = shutil.which('npx') or which_linux_tool('npx')
  if not npx_bin:
    raise ReactNativeIosBuildError("Node.js 'npx' is required to bundle React Native / Expo JavaScript.")
  eff_entry = resolve_js_entry_file(project_dir, explicit_entry=entry_file, is_expo=is_expo)
  if is_expo:
    cmd = [npx_bin, '--no-install', 'expo', 'export:embed', '--platform', 'ios', '--entry-file', eff_entry, '--bundle-output', str(output_js), f"--dev={('true' if dev else 'false')}"]
  else:
    cmd = [npx_bin, '--no-install', 'react-native', 'bundle', '--platform', 'ios', '--dev', 'true' if dev else 'false', '--entry-file', eff_entry, '--bundle-output', str(output_js)]
  if assets_dest is not None:
    cmd.extend(['--assets-dest', str(assets_dest)])
  log_info(f"Bundling JS/TS via {('Expo' if is_expo else 'Metro')} ({eff_entry})...")
  run_cmd(cmd, cwd=project_dir)
  if not output_js.is_file():
    raise ReactNativeIosBuildError(f'JS bundler did not produce {output_js}')
  return output_js

def compile_hbc_bundle(hermesc_bin, input_js, output_hbc, *, optimization_level='-O', emit_source_map=False, verify_magic=True):
  output_hbc.parent.mkdir(parents=True, exist_ok=True)
  cmd = [str(hermesc_bin), '-emit-binary', optimization_level, '-out', str(output_hbc), str(input_js)]
  if emit_source_map:
    cmd.insert(2, '-output-source-map')
  log_info(f'Compiling Hermes .hbc bytecode: {input_js.name} -> {output_hbc.name}')
  run_cmd(cmd)
  if not output_hbc.is_file():
    raise ReactNativeIosBuildError(f'hermesc did not emit output file: {output_hbc}')
  if verify_magic:
    head = output_hbc.read_bytes()[:8]
    if head != HERMES_HBC_MAGIC:
      raise ReactNativeIosBuildError(f'Output {output_hbc} lacks Hermes .hbc magic header (got {head.hex()!r})')
  return output_hbc

def default_react_prebuilt_urls(rn_version, *, build_mode='release'):
  ver = rn_version.strip() or DEFAULT_RN_VERSION
  cfg = 'Release' if (build_mode or 'release').strip().lower() != 'debug' else 'Debug'
  maven_base = 'https://repo1.maven.org/maven2/com/facebook/react'
  return {'React.xcframework': f'{maven_base}/react-native-artifacts/{ver}/react-native-artifacts-{ver}-reactnative-core-{cfg.lower()}.tar.gz', 'ReactNativeDependencies.xcframework': f'{maven_base}/react-native-artifacts/{ver}/react-native-artifacts-{ver}-reactnative-dependencies-{cfg.lower()}.tar.gz', 'ReactNativeHeaders.xcframework': f'{maven_base}/react-native-artifacts/{ver}/react-native-artifacts-{ver}-reactnative-headers-{cfg.lower()}.tar.gz', 'hermes.xcframework': f'{maven_base}/react-native-artifacts/{ver}/react-native-artifacts-{ver}-hermes-ios-{cfg.lower()}.tar.gz'}

def _extract_archive_zero_symlink(archive_path, dest_dir):
  dest = dest_dir.resolve()
  dest.mkdir(parents=True, exist_ok=True)
  flatten = os.name == 'nt' or is_flat_sdk_requested()
  lower = archive_path.name.lower()
  if lower.endswith('.zip'):
    from src.flutter_ios_builder import _safe_extract_zip
    _safe_extract_zip(archive_path, dest, flatten_symlinks=flatten, fix_exec_perms=True)
    return
  deferred_links = []
  with tarfile.open(archive_path, 'r:*') as tf:
    safe_members = []
    for member in tf.getmembers():
      raw_name = member.name.replace('\\', '/')
      if raw_name in ('.', './'):
        continue
      if raw_name.startswith('/') or '..' in Path(raw_name).parts:
        raise ReactNativeIosBuildError(f'Unsafe tar member path: {member.name!r}')
      rel = raw_name
      while rel.startswith('./'):
        rel = rel[2:]
      if not rel:
        continue
      target = (dest / rel).resolve()
      if dest not in target.parents and target != dest:
        raise ReactNativeIosBuildError(f'Tar member escaped destination: {member.name!r}')
      if member.issym() or member.islnk():
        deferred_links.append((target, member.linkname))
        continue
      safe_members.append(member)
    tar_extractall_compat(tf, dest, members=safe_members)
  for link_path, link_target in deferred_links:
    src = (link_path.parent / link_target).resolve()
    if dest not in src.parents and src != dest:
      continue
    link_path.parent.mkdir(parents=True, exist_ok=True)
    if flatten:
      if src.is_dir():
        if link_path.exists():
          shutil.rmtree(link_path)
        shutil.copytree(src, link_path, symlinks=False)
      elif src.is_file():
        shutil.copy2(src, link_path)
    else:
      if link_path.exists() or link_path.is_symlink():
        link_path.unlink()
      os.symlink(link_target, link_path)

def stage_react_prebuilt_xcframeworks(*, rn_version, cache_dir=None, prebuilt_urls=None, expected_sha256s=None, local_prebuilt_dir=None, build_mode='release', required_frameworks=REACT_PREBUILT_XCFRAMEWORKS):
  tc = _resolve_tool_cache_dir(cache_dir)
  ver = rn_version.strip() or DEFAULT_RN_VERSION
  mode = (build_mode or 'release').strip().lower()
  stage_root = tc / 'rn-prebuilt' / ver / mode
  stage_root.mkdir(parents=True, exist_ok=True)
  urls = default_react_prebuilt_urls(ver, build_mode=mode)
  if prebuilt_urls:
    urls.update(prebuilt_urls)
  sha_map = {k: v.strip().lower() for k, v in (expected_sha256s or {}).items() if v.strip()}
  local_dir = Path(local_prebuilt_dir).resolve() if local_prebuilt_dir and str(local_prebuilt_dir).strip() else None
  staged = {}
  for xcfw_name in required_frameworks:
    if local_dir is not None:
      local_cand = local_dir / xcfw_name
      if (local_cand / 'Info.plist').is_file():
        staged[xcfw_name] = local_cand
        continue
    cached_xcfw = stage_root / xcfw_name
    if (cached_xcfw / 'Info.plist').is_file():
      log_info(f'Reusing cached {xcfw_name}: {cached_xcfw}')
      staged[xcfw_name] = cached_xcfw
      continue
    url = urls.get(xcfw_name, '').strip()
    if not url:
      raise ReactNativeIosBuildError(f'No prebuilt artifact URL configured for {xcfw_name}')
    validate_https_url(url, f'prebuilt-{xcfw_name}')
    ext = '.zip' if url.lower().endswith('.zip') else '.tar.gz'
    archive_path = stage_root / f'{xcfw_name}{ext}'
    exp_sha = sha_map.get(xcfw_name, '')
    log_info(f'Downloading prebuilt {xcfw_name} for React Native {ver}...')
    download_file(url, archive_path, expected_sha256=exp_sha)
    extract_tmp = stage_root / f'.extract-{Path(xcfw_name).stem}'
    if extract_tmp.exists():
      shutil.rmtree(extract_tmp)
    try:
      _extract_archive_zero_symlink(archive_path, extract_tmp)
    finally:
      archive_path.unlink(missing_ok=True)
    found_plist = next(extract_tmp.rglob(f'{xcfw_name}/Info.plist'), None)
    if found_plist is None:
      any_plist = next(extract_tmp.rglob('*.xcframework/Info.plist'), None)
      found_plist = any_plist
    if found_plist is None:
      raise ReactNativeIosBuildError(f'Downloaded archive for {xcfw_name} did not contain an .xcframework Info.plist')
    found_xcfw = found_plist.parent
    if cached_xcfw.exists():
      shutil.rmtree(cached_xcfw)
    shutil.move(str(found_xcfw), str(cached_xcfw))
    shutil.rmtree(extract_tmp, ignore_errors=True)
    staged[xcfw_name] = cached_xcfw
  return staged

def normalize_react_xcframework_headers(xcfws, dest_dir):
  react_xcfw = xcfws.get('React.xcframework')
  if react_xcfw is None or not react_xcfw.is_dir():
    return None
  src_headers = None
  try:
    sl = resolve_xcframework_slice(react_xcfw, platform='ios', arch='arm64', simulator=False)
    if sl.headers_dir and sl.headers_dir.is_dir():
      src_headers = sl.headers_dir
  except Exception:
    src_headers = None
  if src_headers is None:
    for cand in (react_xcfw / 'ios-arm64' / 'React.framework' / 'Headers', react_xcfw / 'Headers'):
      if cand.is_dir():
        src_headers = cand
        break
  if src_headers is None:
    return None
  overlay = dest_dir / 'rn-normalized-headers'
  react_out = overlay / 'React'
  react_out.mkdir(parents=True, exist_ok=True)
  for top_h in sorted(src_headers.glob('*.h')):
    dst = react_out / top_h.name
    if not dst.exists():
      shutil.copy2(top_h, dst)
  for sub in sorted(src_headers.iterdir()):
    if not sub.is_dir():
      continue
    if sub.name.startswith('React_') or sub.name.startswith('RCT'):
      for hdr in sorted(sub.glob('*.h')):
        dst = react_out / hdr.name
        if not dst.exists():
          shutil.copy2(hdr, dst)
    elif sub.name == 'Yoga':
      yoga_dst = overlay / 'yoga'
      if not yoga_dst.exists():
        shutil.copytree(sub, yoga_dst, symlinks=False)
  return overlay
_RN_EXCLUDED_NATIVE_SUBDIRS = frozenset({'android', 'macos', 'osx', 'windows', 'web', 'tvos', 'visionos', 'watchos', 'example', 'examples', '__tests__', 'test', 'tests', 'pods', 'build', 'codegen', 'gamma', 'paper'})

def _is_ios_pod_source_path(mod_root, cand):
  rel_parts = [pt.lower() for pt in cand.relative_to(mod_root).parts[:-1]]
  if any((pt in _RN_EXCLUDED_NATIVE_SUBDIRS for pt in rel_parts)):
    return False
  if len(rel_parts) >= 2 and rel_parts[0] == 'common' and (rel_parts[1] == 'cpp'):
    return False
  if 'fabric' in rel_parts and cand.suffix.lower() in ('.cpp', '.mm', '.m'):
    try:
      head = cand.read_text(encoding='utf-8', errors='ignore')[:4096]
      if 'react/renderer/components/' in head and '#ifdef RCT_NEW_ARCH_ENABLED' not in head and ('#if RCT_NEW_ARCH_ENABLED' not in head):
        return False
    except OSError:
      return False
  return True

def discover_rn_native_modules(project_dir):
  nm = project_dir / 'node_modules'
  if not nm.is_dir():
    return []
  modules = []
  seen_roots = set()
  for podspec in sorted(nm.rglob('*.podspec')):
    rel_parts = podspec.relative_to(nm).parts
    if 'node_modules' in rel_parts[2:]:
      continue
    top_pkg = rel_parts[0] if rel_parts else ''
    mod_root = podspec.parent.resolve()
    if mod_root in seen_roots or top_pkg in ('react-native', 'hermes-engine') or mod_root.name in ('react-native', 'hermes-engine'):
      continue
    seen_roots.add(mod_root)
    text = podspec.read_text(encoding='utf-8', errors='replace')
    if 'React-Core' not in text and 'ExpoModulesCore' not in text and ('install_modules_dependencies' not in text):
      continue
    src_files = [p.resolve() for p in sorted(mod_root.rglob('*')) if p.is_file() and p.suffix.lower() in ('.m', '.mm', '.c', '.cpp', '.swift') and _is_ios_pod_source_path(mod_root, p)]
    inc_dirs = sorted({p.parent.resolve() for p in mod_root.rglob('*.h') if p.is_file() and _is_ios_pod_source_path(mod_root, p)})
    xcfws = [p.resolve() for p in mod_root.glob('*.xcframework') if p.is_dir()]
    modules.append(ReactNativeModuleInfo(name=podspec.stem, root_dir=mod_root, source_files=src_files, include_dirs=inc_dirs, vendored_xcframeworks=xcfws))
  return modules

def _is_objc_autolinkable_rn_module(mod):
  if mod.root_dir.name.lower() in ('expo', 'expo-modules-core') or mod.name.lower() in ('expo', 'expomodulescore'):
    return False
  if any((p.suffix.lower() == '.swift' for p in mod.source_files)):
    return False
  return True

def verify_rn_ipa_authenticity(ipa_path, *, min_bytes=MIN_AUTHENTIC_RN_IPA_BYTES):
  p = Path(ipa_path).resolve()
  if not p.is_file():
    raise ReactNativeIosBuildError(f'IPA not found: {p}')
  size = p.stat().st_size
  issues = []
  if size < min_bytes:
    issues.append(f'RN IPA size {size} bytes is below authentic non-stub minimum {min_bytes} bytes (6 MiB)')
  has_jsbundle = False
  is_hbc = False
  has_react_link = False
  with zipfile.ZipFile(p, 'r') as zf:
    names = zf.namelist()
    bundle_hits = [n for n in names if n.endswith('/main.jsbundle')]
    if bundle_hits:
      has_jsbundle = True
      is_hbc = zf.read(bundle_hits[0])[:8] == HERMES_HBC_MAGIC
    else:
      issues.append('IPA missing Payload/<App>.app/main.jsbundle')
    react_fw_hits = [n for n in names if 'React.framework' in n or 'hermes.framework' in n]
    plist_hits = [n for n in names if n.startswith('Payload/') and n.count('/') == 2 and n.endswith('.app/Info.plist')]
    if plist_hits:
      info = plistlib.loads(zf.read(plist_hits[0]))
      exe_name = str(info.get('CFBundleExecutable') or '')
      exe_entry = f"{plist_hits[0][:-len('Info.plist')]}{exe_name}"
      if exe_entry in names:
        exe_bytes = zf.read(exe_entry)
        has_react_link = b'React.framework' in exe_bytes or b'RCTAppDelegate' in exe_bytes or b'RCTRootView' in exe_bytes or bool(react_fw_hits)
    if not has_react_link:
      issues.append('IPA executable does not link React / RCTAppDelegate')
  return {'passed': len(issues) == 0, 'size': size, 'has_main_jsbundle': has_jsbundle, 'is_hermes_hbc': is_hbc, 'links_react': has_react_link, 'issues': issues}

def _find_ios_clang(cxx=True):
  names = ('ios-arm64-clang++', 'clang++') if cxx else ('ios-arm64-clang', 'clang')
  for name in names:
    hit = which_linux_tool(name) or shutil.which(name)
    if hit:
      return hit
  llvm = find_llvm_tool('clang++' if cxx else 'clang')
  if llvm:
    return llvm
  raise ReactNativeIosBuildError(f'Required iOS compiler not found on PATH: {names[0]}')

def discover_rn_expo_ios_icon(project_dir, app_src_dir=None):
  app_json = project_dir / 'app.json'
  if app_json.is_file():
    try:
      raw = json.loads(app_json.read_text(encoding='utf-8'))
      expo_cfg = raw.get('expo') if isinstance(raw.get('expo'), dict) else raw
      ios_cfg = expo_cfg.get('ios') if isinstance(expo_cfg.get('ios'), dict) else {}
      for raw_ic in (ios_cfg.get('icon'), expo_cfg.get('icon'), raw.get('icon')):
        if isinstance(raw_ic, str) and raw_ic.strip():
          cand = (project_dir / raw_ic.strip()).resolve()
          if cand.is_file():
            return cand
    except (OSError, json.JSONDecodeError):
      pass
  search_dirs = []
  if app_src_dir is not None and app_src_dir.is_dir():
    search_dirs.append(app_src_dir / 'Images.xcassets' / 'AppIcon.appiconset')
    search_dirs.append(app_src_dir / 'Assets.xcassets' / 'AppIcon.appiconset')
  search_dirs.extend([project_dir / 'assets' / 'icon.png', project_dir / 'assets' / 'images' / 'icon.png'])
  for cand in search_dirs:
    if cand.is_dir():
      if any((p.is_file() and p.suffix.lower() in ('.png', '.jpg', '.jpeg', '.webp') for p in cand.iterdir())):
        return cand
    elif cand.is_file():
      return cand
  return None

def stage_rn_expo_fonts(project_dir, resources_dir):
  font_candidates = []
  if resources_dir.is_dir():
    for p in sorted(resources_dir.rglob('*')):
      if p.is_file() and p.suffix.lower() in ('.ttf', '.otf'):
        font_candidates.append(p)
  for extra_dir in (project_dir / 'node_modules' / '@expo' / 'vector-icons' / 'build' / 'vendor' / 'react-native-vector-icons' / 'Fonts', project_dir / 'assets' / 'fonts', project_dir / 'src' / 'assets' / 'fonts'):
    if extra_dir.is_dir():
      for p in sorted(extra_dir.rglob('*')):
        if p.is_file() and p.suffix.lower() in ('.ttf', '.otf'):
          font_candidates.append(p)
  if not font_candidates:
    return []
  fonts_out = resources_dir / 'Fonts'
  fonts_out.mkdir(parents=True, exist_ok=True)
  staged = {}
  for src_font in font_candidates:
    if src_font.name in staged:
      continue
    dst_font = fonts_out / src_font.name
    if src_font.resolve() != dst_font.resolve():
      shutil.copy2(src_font, dst_font)
    staged[src_font.name] = dst_font
  return [f'Fonts/{name}' for name in sorted(staged)]

def build_rn_ios(*, project_dir='.', entry_file='', app_name='', bundle_id='', version='1', short_version='1.0.0', min_ios_version='16.0', icon_path='', build_mode='release', react_native_version='', hermes_version='', hermesc_path='', allow_hermesc_source_build=True, prebuilt_xcframeworks_dir='', prebuilt_manifest=None, tool_cache_dir='', skip_js_bundle=False, js_bundle_path='', strip_symbols=True, codesign_identity='adhoc', p12_file='', p12_base64='', p12_password='', windows_cert_thumbprint='', mobileprovision_file='', mobileprovision_base64='', entitlements_path='', output_dir='dist-rn-ios', ipa_out='', check_linkage=True, work_dir=None):
  proj = Path(os.path.abspath(str(project_dir)))
  if not proj.is_dir():
    raise FileNotFoundError(f'React Native / Expo project directory not found: {proj}')
  wd = work_dir or get_work_dir(prefix='rn-ios-', register_scrub=True)
  meta = detect_rn_project_metadata(proj, app_name=app_name, bundle_id=bundle_id, rn_version=react_native_version)
  hermesc = resolve_or_build_hermesc(proj, explicit_path=hermesc_path, tool_cache_dir=tool_cache_dir or None, hermes_version=hermes_version, allow_source_build=allow_hermesc_source_build, work_dir=wd / 'hermesc-build')
  res_stage = wd / 'resources'
  res_stage.mkdir(parents=True, exist_ok=True)
  main_jsbundle = res_stage / 'main.jsbundle'
  if skip_js_bundle and js_bundle_path.strip():
    src_bundle = Path(os.path.abspath(js_bundle_path.strip()))
    if not src_bundle.is_file():
      raise FileNotFoundError(f'js-bundle-path not found: {src_bundle}')
    if src_bundle.read_bytes()[:8] == HERMES_HBC_MAGIC:
      shutil.copy2(src_bundle, main_jsbundle)
    else:
      compile_hbc_bundle(hermesc, src_bundle, main_jsbundle)
  else:
    raw_js = wd / 'index.ios.bundle.js'
    bundle_js_with_metro_or_expo(proj, raw_js, is_expo=bool(meta['is_expo']), entry_file=entry_file, assets_dest=res_stage, dev=build_mode.strip().lower() == 'debug')
    compile_hbc_bundle(hermesc, raw_js, main_jsbundle)
  url_overrides = {}
  sha_overrides = {}
  if prebuilt_manifest:
    for fw_name, entry in prebuilt_manifest.items():
      if entry.get('url'):
        url_overrides[fw_name] = str(entry['url'])
      if entry.get('sha256'):
        sha_overrides[fw_name] = str(entry['sha256'])
  xcfws = stage_react_prebuilt_xcframeworks(rn_version=meta['rn_version'], cache_dir=tool_cache_dir or None, prebuilt_urls=url_overrides or None, expected_sha256s=sha_overrides or None, local_prebuilt_dir=prebuilt_xcframeworks_dir or None, build_mode=build_mode)
  fw_search_dirs = []
  inc_dirs = []
  link_fw_names = []
  link_static_libs = []
  embed_fws = []
  for fw_name, xcfw_path in xcfws.items():
    if fw_name == 'ReactNativeHeaders.xcframework':
      for hdr_cand in (xcfw_path / 'Headers', xcfw_path):
        if hdr_cand.is_dir():
          inc_dirs.append(hdr_cand)
      try:
        sl = resolve_xcframework_slice(xcfw_path, platform='ios', arch='arm64', simulator=False)
        if sl.headers_dir and sl.headers_dir.is_dir():
          inc_dirs.append(sl.headers_dir)
      except Exception:
        pass
      continue
    sl = resolve_xcframework_slice(xcfw_path, platform='ios', arch='arm64', simulator=False)
    if sl.headers_dir and sl.headers_dir.is_dir():
      inc_dirs.append(sl.headers_dir)
    if sl.library_path.suffix.lower() == '.framework':
      fw_search_dirs.append(sl.slice_dir)
      link_fw_names.append(sl.library_path.stem)
      if sl.binary_kind == 'dylib':
        embed_fws.append(sl.library_path)
    else:
      link_static_libs.append(sl.library_path)
  norm_hdrs = normalize_react_xcframework_headers(xcfws, wd)
  if norm_hdrs is not None and norm_hdrs.is_dir():
    inc_dirs.append(norm_hdrs)
  ios_dir = proj / 'ios'
  app_src_dir = None
  if ios_dir.is_dir():
    for cand in sorted(ios_dir.iterdir()):
      if cand.is_dir() and any(((cand / fn).is_file() for fn in ('AppDelegate.mm', 'AppDelegate.m', 'AppDelegate.swift'))):
        app_src_dir = cand
        break
  use_synthesized_objc_app_delegate = False
  if app_src_dir is None:
    use_synthesized_objc_app_delegate = True
  else:
    has_objc_del = (app_src_dir / 'AppDelegate.mm').is_file() or (app_src_dir / 'AppDelegate.m').is_file()
    swift_del = app_src_dir / 'AppDelegate.swift'
    has_pods = (ios_dir / 'Pods').is_dir()
    if not has_objc_del and swift_del.is_file() and (not has_pods):
      swift_txt = swift_del.read_text(encoding='utf-8', errors='ignore')
      if 'import Expo' in swift_txt or 'import ReactAppDependencyProvider' in swift_txt:
        log_info(_ac_get_tpl('tpl_180'))
        use_synthesized_objc_app_delegate = True
  if use_synthesized_objc_app_delegate:
    synth_dir = wd / 'synth_ios_app'
    synth_dir.mkdir(parents=True, exist_ok=True)
    root_mod_name = 'main' if bool(meta.get('is_expo')) else str(meta['app_name'])
    for fname, content in render_clean_room_rn_app_delegate_sources(root_mod_name).items():
      (synth_dir / fname).write_text(content, encoding='utf-8', newline='\n')
    if app_src_dir is not None:
      for asset_item in sorted(app_src_dir.iterdir()):
        if asset_item.suffix.lower() in ('.xcassets', '.storyboard'):
          dst_asset = synth_dir / asset_item.name
          if asset_item.is_dir():
            shutil.copytree(asset_item, dst_asset, symlinks=False, dirs_exist_ok=True)
          elif asset_item.is_file():
            shutil.copy2(asset_item, dst_asset)
    app_src_dir = synth_dir
  assert app_src_dir is not None
  native_modules = discover_rn_native_modules(proj)
  clangxx = _find_ios_clang(cxx=True)
  ios_sdk_env = os.environ.get('IPHONEOS_SDKROOT', '').strip() or os.environ.get('SDKROOT', '').strip()
  is_wrapped = Path(clangxx).stem.lower().startswith('ios-arm64-clang')
  base_flags = [] if is_wrapped else ['-target', f'arm64-apple-ios{min_ios_version}']
  if not is_wrapped and ios_sdk_env and Path(ios_sdk_env).is_dir():
    base_flags.extend(['-isysroot', ios_sdk_env])
  obj_dir = wd / 'obj'
  obj_dir.mkdir(parents=True, exist_ok=True)
  objs = []
  core_c_sources = []
  for src in sorted(app_src_dir.rglob('*')):
    if src.is_file() and src.suffix.lower() in ('.m', '.mm', '.c', '.cpp'):
      core_c_sources.append(('app', src, [app_src_dir]))
  rn_boot_mm = wd / 'AppleCrossRNBootstrap.mm'
  rn_boot_mm.write_text(APPLE_CROSS_RN_BOOTSTRAP_OBJCXX, encoding='utf-8', newline='\n')
  core_c_sources.append(('rn_bootstrap', rn_boot_mm, []))
  if not is_wrapped:
    sb_m = wd / 'apple_cross_scene_bridge.m'
    sb_m.write_text(IOS_SCENE_BRIDGE_OBJC_SRC, encoding='utf-8', newline='\n')
    core_c_sources.append(('scene_bridge', sb_m, []))
  has_vector_icons = bool(meta.get('is_expo')) or (proj / 'node_modules' / '@expo' / 'vector-icons').is_dir() or any(res_stage.rglob('*.ttf'))
  if has_vector_icons:
    alias_m = wd / 'AppleCrossExpoVectorIconAlias.m'
    alias_m.write_text(EXPO_VECTOR_ICON_FONT_ALIAS_OBJC, encoding='utf-8', newline='\n')
    core_c_sources.append(('expo_font_alias', alias_m, []))

  def _build_compile_cmd(src_file, out_obj, extra_incs):
    return [clangxx, *base_flags, '-fobjc-arc', '-ObjC++' if src_file.suffix.lower() in ('.mm', '.cpp') else '-ObjC', '-std=c++20' if src_file.suffix.lower() in ('.mm', '.cpp') else '-std=gnu11', '-DFOLLY_NO_CONFIG=1', '-DFOLLY_MOBILE=1', '-DFOLLY_USE_LIBCPP=1', *[f'-F{d}' for d in dict.fromkeys(fw_search_dirs)], *[f'-I{d}' for d in dict.fromkeys([*inc_dirs, *extra_incs])], '-c', str(src_file), '-o', str(out_obj)]
  idx = 0
  for tag, src, mod_incs in core_c_sources:
    out_o = obj_dir / f'{tag}_{idx}_{src.stem}.o'
    idx += 1
    run_cmd(_build_compile_cmd(src, out_o, mod_incs))
    objs.append(out_o)
  for mod in native_modules:
    if not _is_objc_autolinkable_rn_module(mod):
      log_info(f"Skipping Swift/ExpoModulesCore bridge pod '{mod.name}' during prebuilt RCTAppDelegate ObjC link (F48).")
      continue
    mod_objs = []
    mod_failed = False
    for src in mod.source_files:
      if src.suffix.lower() not in ('.m', '.mm', '.c', '.cpp'):
        continue
      out_o = obj_dir / f'{mod.name}_{idx}_{src.stem}.o'
      idx += 1
      try:
        run_cmd(_build_compile_cmd(src, out_o, mod.include_dirs))
        mod_objs.append(out_o)
      except Exception as exc:
        log_warn(f"Skipping optional native pod '{mod.name}' ({src.name} requires external CocoaPods codegen): {exc}")
        mod_failed = True
        break
    if mod_failed:
      for stale_o in mod_objs:
        stale_o.unlink(missing_ok=True)
    else:
      objs.extend(mod_objs)
      for v_xcfw in mod.vendored_xcframeworks:
        try:
          v_sl = resolve_xcframework_slice(v_xcfw, platform='ios', arch='arm64', simulator=False)
          if v_sl.library_path.suffix.lower() == '.framework':
            fw_search_dirs.append(v_sl.slice_dir)
            link_fw_names.append(v_sl.library_path.stem)
            if v_sl.binary_kind == 'dylib':
              embed_fws.append(v_sl.library_path)
          else:
            link_static_libs.append(v_sl.library_path)
        except Exception:
          pass
  app_swift_sources = [] if use_synthesized_objc_app_delegate else sorted(app_src_dir.rglob('*.swift'))
  if app_swift_sources:
    swiftc = which_linux_tool('ios-arm64-swiftc') or shutil.which('ios-arm64-swiftc')
    if not swiftc:
      raise ReactNativeIosBuildError(_ac_get_tpl('tpl_179'))
    sw_o = obj_dir / 'rn_app_swift.o'
    sw_cmd = [swiftc, '-parse-as-library', '-module-name', meta['app_name'], *[f'-F{d}' for d in dict.fromkeys(fw_search_dirs)], *[f'-I{d}' for d in dict.fromkeys(inc_dirs)], '-c', *[str(s) for s in app_swift_sources], '-o', str(sw_o)]
    bridging = next(app_src_dir.glob('*-Bridging-Header.h'), None)
    if bridging and bridging.is_file():
      sw_cmd.extend(['-import-objc-header', str(bridging)])
    run_cmd(sw_cmd)
    objs.append(sw_o)
  rn_bin = wd / meta['app_name']
  apple_fws = ['UIKit', 'Foundation', 'CoreGraphics', 'QuartzCore', 'JavaScriptCore', 'WebKit', 'AudioToolbox', 'CoreText', 'MobileCoreServices', 'AVFoundation', 'Security']
  link_cmd = [clangxx, *base_flags, '-ObjC', '-fobjc-arc', '-Wl,-rpath,@executable_path/Frameworks', *[f'-F{d}' for d in dict.fromkeys(fw_search_dirs)], *[str(o) for o in objs], *[str(lib) for lib in link_static_libs], *[arg for fw in dict.fromkeys(link_fw_names) for arg in ('-framework', fw)], *[arg for fw in apple_fws for arg in ('-framework', fw)], '-lc++', '-o', str(rn_bin)]
  run_cmd(link_cmd)
  ensure_executable([rn_bin])
  align_macho64_linkedit_stroff_file(rn_bin)
  xcassets = next(app_src_dir.glob('*.xcassets'), None)
  if xcassets and xcassets.is_dir():
    from src.xcassets_compiler import compile_xcassets
    compile_xcassets(xcassets, res_stage, platform='ios')
  for sb in sorted(app_src_dir.rglob('*.storyboard')):
    from src.apple_asset_compilers import compile_ib_asset
    compile_ib_asset(sb, res_stage, module_name=meta['app_name'], platform='ios')
  eff_icon = icon_path.strip()
  if not eff_icon:
    discovered_icon = discover_rn_expo_ios_icon(proj, app_src_dir=app_src_dir)
    if discovered_icon is not None:
      eff_icon = str(discovered_icon)
  staged_fonts = stage_rn_expo_fonts(proj, res_stage)
  extra_plist = {'UIAppFonts': staged_fonts} if staged_fonts else None
  pkg_res = package_ios(app_name=meta['app_name'], bundle_id=meta['bundle_id'], display_name=meta['display_name'], version=version, short_version=short_version, min_ios_version=min_ios_version, arm64_binary=str(rn_bin), icon_path=eff_icon, resources_dir=str(res_stage), frameworks_dir='\n'.join((str(p) for p in embed_fws)), extra_info_plist_keys=extra_plist, strip_symbols=strip_symbols, codesign_identity=codesign_identity, p12_file=p12_file, p12_base64=p12_base64, p12_password=p12_password, windows_cert_thumbprint=windows_cert_thumbprint, mobileprovision_file=mobileprovision_file, mobileprovision_base64=mobileprovision_base64, entitlements_path=entitlements_path, output_dir=output_dir, ipa_out=ipa_out, check_linkage=check_linkage, work_dir=wd)
  app_path = Path(str(pkg_res['app-path']))
  align_bundle_machos(app_path)
  react_fw_dir = str(next(iter(xcfws.values())).parent) if xcfws else ''
  return {'ipa-path': str(pkg_res.get('ipa-path', '')), 'app-path': str(app_path), 'js-bundle-path': str(main_jsbundle), 'hermesc-path': str(hermesc), 'react-xcframework-dir': react_fw_dir}

def run():
  raw_manifest = get_input('prebuilt-manifest-json', '')
  manifest = None
  if raw_manifest:
    loaded = json.loads(raw_manifest)
    if not isinstance(loaded, dict):
      raise ValueError('prebuilt-manifest-json must be a JSON object')
    manifest = loaded
  result = build_rn_ios(project_dir=get_input('project-dir', '.'), entry_file=get_input('entry-file', ''), app_name=get_input('app-name', ''), bundle_id=get_input('bundle-id', ''), version=get_input('version', '1'), short_version=get_input('short-version', '1.0.0'), min_ios_version=get_input('min-ios-version', '16.0'), build_mode=get_input('build-mode', 'release'), react_native_version=get_input('react-native-version', ''), hermes_version=get_input('hermes-version', ''), hermesc_path=get_input('hermesc-path', ''), allow_hermesc_source_build=get_bool_input('allow-hermesc-source-build', True), prebuilt_xcframeworks_dir=get_input('prebuilt-xcframeworks-dir', ''), prebuilt_manifest=manifest, tool_cache_dir=get_input('tool-cache-dir', ''), skip_js_bundle=get_bool_input('skip-js-bundle', False), js_bundle_path=get_input('js-bundle-path', ''), strip_symbols=get_bool_input('strip-symbols', True), codesign_identity=get_input('codesign-identity', 'adhoc'), p12_file=get_input('p12-file', ''), p12_base64=get_input('p12-base64', ''), p12_password=get_input('p12-password', ''), windows_cert_thumbprint=get_input('windows-cert-thumbprint', ''), mobileprovision_file=get_input('mobileprovision-file', ''), mobileprovision_base64=get_input('mobileprovision-base64', ''), entitlements_path=get_input('entitlements-path', ''), output_dir=get_input('output-dir', 'dist-rn-ios'), ipa_out=get_input('ipa-out', ''), check_linkage=get_bool_input('check-linkage', True))
  for key, val in result.items():
    set_github_output(key, str(val))
  log_info(f"Built React Native / Expo iOS IPA: {result['ipa-path']}")
  return result

def main(argv=None):
  parser = argparse.ArgumentParser(description='Zero-Mac React Native / Expo iOS cross-builder with F30 ARM64 hermesc resolver')
  parser.add_argument('--project-dir', default='.')
  parser.add_argument('--entry-file', default='')
  parser.add_argument('--app-name', default='')
  parser.add_argument('--bundle-id', default='')
  parser.add_argument('--version', default='1')
  parser.add_argument('--short-version', default='1.0.0')
  parser.add_argument('--min-ios-version', default='16.0')
  parser.add_argument('--build-mode', default='release', choices=['release', 'debug'])
  parser.add_argument('--react-native-version', default='')
  parser.add_argument('--hermes-version', default='')
  parser.add_argument('--hermesc-path', default='')
  parser.add_argument('--no-hermesc-source-build', action='store_true')
  parser.add_argument('--prebuilt-xcframeworks-dir', default='')
  parser.add_argument('--tool-cache-dir', default='')
  parser.add_argument('--skip-js-bundle', action='store_true')
  parser.add_argument('--js-bundle-path', default='')
  parser.add_argument('--no-strip', action='store_true')
  parser.add_argument('--codesign-identity', default='adhoc')
  parser.add_argument('--p12-file', default='')
  parser.add_argument('--mobileprovision-file', default='')
  parser.add_argument('--entitlements-path', default='')
  parser.add_argument('--output-dir', default='dist-rn-ios')
  parser.add_argument('--ipa-out', default='')
  parser.add_argument('--no-check-linkage', action='store_true')
  args = parser.parse_args(argv)
  try:
    res = build_rn_ios(project_dir=args.project_dir, entry_file=args.entry_file, app_name=args.app_name, bundle_id=args.bundle_id, version=args.version, short_version=args.short_version, min_ios_version=args.min_ios_version, build_mode=args.build_mode, react_native_version=args.react_native_version, hermes_version=args.hermes_version, hermesc_path=args.hermesc_path, allow_hermesc_source_build=not args.no_hermesc_source_build, prebuilt_xcframeworks_dir=args.prebuilt_xcframeworks_dir, tool_cache_dir=args.tool_cache_dir, skip_js_bundle=args.skip_js_bundle, js_bundle_path=args.js_bundle_path, strip_symbols=not args.no_strip, codesign_identity=args.codesign_identity, p12_file=args.p12_file, mobileprovision_file=args.mobileprovision_file, entitlements_path=args.entitlements_path, output_dir=args.output_dir, ipa_out=args.ipa_out, check_linkage=not args.no_check_linkage)
    print(json.dumps(res, indent=2))
    return 0
  except Exception as exc:
    log_error(str(exc))
    return 1
if __name__ == '__main__':
  raise SystemExit(main())
