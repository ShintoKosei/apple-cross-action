# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations
from src.rust_core import get_rust_template as _ac_get_tpl
import argparse
import hashlib
import hmac
import json
import os
import plistlib
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence
from urllib.parse import unquote, urlparse
from urllib.request import url2pathname
from src.common import download_file, ensure_executable, find_llvm_tool, get_bool_input, get_host_arch, get_input, get_work_dir, http_request_with_retry, log_error, log_info, log_warn, register_scrub_path, run_cmd, set_github_output, validate_https_url, verify_sha256, which_linux_tool
from src.host_adapter import detect_host_environment, is_flat_sdk_requested
from src.macho_align import align_bundle_machos, align_macho64_linkedit_stroff_file
from src.package_ios import package_ios
from src.xcframework_resolver import resolve_xcframework_slice
DEFAULT_FLUTTER_STORAGE_BASE = 'https://storage.googleapis.com'
DEFAULT_GEN_SNAPSHOT_REPO = 'ShintoKosei/flutter-ios-gen-snapshot'
FALLBACK_GEN_SNAPSHOT_REPOS = ('ShintoKosei/flutter-ios-gen-snapshot', 'ShintoKosei/apple-cross-action')
APPLE_CROSS_DART_REGISTRANT_MARKER = 'apple-cross-action F39'
_CPU_TYPE_X86_64 = 16777223
_CPU_TYPE_ARM64 = 16777228
_ENGINE_HASH_RE = re.compile('^[0-9a-fA-F]{7,64}$')
_BUILD_MODE_BUCKETS = {'release': 'ios-release', 'profile': 'ios-profile', 'debug': 'ios'}

class FlutterIosBuildError(RuntimeError):
  pass

@dataclass(frozen=True)
class FlutterHostTools:
  flutter_sdk: Path
  engine_version: str
  dart_bin: Path
  dartaotruntime_bin: Path | None
  frontend_server_snapshot: Path
  frontend_server_is_aot: bool
  patched_sdk_dir: Path
  font_subset_bin: Path | None
  impellerc_bin: Path | None
  host_artifact_dir: Path

@dataclass(frozen=True)
class GenSnapshotRunner:
  strategy: str
  command_prefix: tuple[str, ...]
  binary_path: Path
  engine_version: str

@dataclass(frozen=True)
class DartPluginInfo:
  package_name: str
  dart_plugin_class: str
  dart_file_name: str
  implements: str = ''
  root_dir: Path | None = None

@dataclass(frozen=True)
class DartPluginRegistrantResult:
  plugins: tuple[DartPluginInfo, ...]
  registrant_path: Path | None
  effective_entry_dart: Path
  generated: bool
  preserved_existing: bool
  wrapped_entrypoint: bool

@dataclass
class FlutterPluginInfo:
  name: str
  root_dir: Path
  kind: str
  plugin_class: str = ''
  module_name: str = ''
  podspec_path: Path | None = None
  swift_package_path: Path | None = None
  cargokit_manifest: Path | None = None
  source_files: list[Path] = field(default_factory=list)
  public_headers: list[Path] = field(default_factory=list)
  include_dirs: list[Path] = field(default_factory=list)
  frameworks: list[str] = field(default_factory=list)
  weak_frameworks: list[str] = field(default_factory=list)
  libraries: list[str] = field(default_factory=list)
  vendored_frameworks: list[Path] = field(default_factory=list)
  resource_paths: list[Path] = field(default_factory=list)
  rust_crate_name: str = ''
  rust_lib_name: str = ''

@dataclass(frozen=True)
class NativeCodeAssetItem:
  asset_id: str
  package_name: str
  link_mode_type: str
  source_file: Path | None = None
  framework_name: str = ''
  framework_dir: Path | None = None
  runtime_target: tuple[str, ...] = ()

@dataclass(frozen=True)
class NativeAssetsBuildResult:
  assets: tuple[NativeCodeAssetItem, ...]
  embedded_frameworks: tuple[Path, ...]
  force_load_archives: tuple[Path, ...]
  native_assets_yaml: Path | None
  manifest_json: dict[str, Any]

def _safe_extract_zip(zip_path, dest_dir, *, flatten_symlinks=None, fix_exec_perms=True):
  dest = dest_dir.resolve()
  dest.mkdir(parents=True, exist_ok=True)
  should_flatten = os.name == 'nt' or is_flat_sdk_requested() if flatten_symlinks is None else flatten_symlinks
  deferred_links = []
  extracted_paths = []
  with zipfile.ZipFile(zip_path, 'r') as zf:
    for info in zf.infolist():
      rel_name = info.filename.replace('\\', '/')
      if not rel_name or rel_name.startswith('/') or '..' in Path(rel_name).parts:
        raise FlutterIosBuildError(f'Refusing unsafe archive member path: {info.filename!r}')
      target = (dest / rel_name).resolve()
      if dest not in target.parents and target != dest:
        raise FlutterIosBuildError(f'Zip-slip path escaped destination: {info.filename!r}')
      unix_mode = info.external_attr >> 16 & 65535
      file_type = stat.S_IFMT(unix_mode)
      if info.is_dir():
        target.mkdir(parents=True, exist_ok=True)
        if fix_exec_perms and os.name != 'nt':
          try:
            target.chmod(493)
          except OSError:
            pass
        continue
      if file_type == stat.S_IFLNK:
        link_target = zf.read(info).decode('utf-8', errors='replace').strip()
        deferred_links.append((target, link_target))
        continue
      target.parent.mkdir(parents=True, exist_ok=True)
      with zf.open(info, 'r') as src_fh, open(target, 'wb') as dst_fh:
        shutil.copyfileobj(src_fh, dst_fh, length=1024 * 1024)
      extracted_paths.append(target)
      if fix_exec_perms and os.name != 'nt':
        is_exec = bool(unix_mode & 73) or _looks_like_binary_executable(target)
        try:
          target.chmod(493 if is_exec else 420)
        except OSError:
          pass
  for link_path, link_target in deferred_links:
    resolved_src = (link_path.parent / link_target).resolve()
    if dest not in resolved_src.parents and resolved_src != dest:
      log_warn(f'Skipping out-of-tree symlink in archive: {link_path.name} -> {link_target}')
      continue
    link_path.parent.mkdir(parents=True, exist_ok=True)
    if should_flatten:
      if resolved_src.is_dir():
        if link_path.exists():
          shutil.rmtree(link_path)
        shutil.copytree(resolved_src, link_path, symlinks=False)
      elif resolved_src.is_file():
        shutil.copy2(resolved_src, link_path)
        extracted_paths.append(link_path)
        if fix_exec_perms and os.name != 'nt':
          try:
            link_path.chmod(493 if _looks_like_binary_executable(link_path) else 420)
          except OSError:
            pass
    else:
      if link_path.exists() or link_path.is_symlink():
        link_path.unlink()
      os.symlink(link_target, link_path)
  if fix_exec_perms and os.name != 'nt':
    for root_str, dirnames, filenames in os.walk(dest, followlinks=False):
      cur = Path(root_str)
      try:
        cur.chmod(493)
      except OSError:
        pass
      for fname in filenames:
        fp = cur / fname
        if not fp.is_symlink() and _looks_like_binary_executable(fp):
          try:
            fp.chmod(493)
          except OSError:
            pass
  return extracted_paths

def _looks_like_binary_executable(path):
  if not path.is_file():
    return False
  if path.suffix.lower() in ('.dylib', '.so', '.sh', '.exe'):
    return True
  if path.name.startswith('gen_snapshot') or path.parent.name.endswith('.framework'):
    if path.name == path.parent.stem:
      return True
  try:
    with open(path, 'rb') as fh:
      magic = fh.read(4)
    return magic in (b'\xcf\xfa\xed\xfe', b'\xfe\xed\xfa\xcf', b'\xca\xfe\xba\xbe', b'\xca\xfe\xba\xbf', b'\x7fELF', b'#!/')
  except OSError:
    return False

def locate_flutter_sdk(explicit=''):
  candidates = []
  if explicit.strip():
    candidates.append(Path(os.path.expanduser(explicit.strip())).resolve())
  env_root = os.environ.get('FLUTTER_ROOT', '').strip()
  if env_root:
    candidates.append(Path(os.path.expanduser(env_root)).resolve())
  flutter_exe = shutil.which('flutter') or which_linux_tool('flutter')
  if flutter_exe:
    candidates.append(Path(flutter_exe).resolve().parent.parent)
  for cand in candidates:
    if (cand / 'bin' / 'internal' / 'engine.version').is_file():
      return cand
  raise FlutterIosBuildError(_ac_get_tpl('tpl_53'))

def read_flutter_engine_version(flutter_sdk):
  sdk = Path(flutter_sdk)
  ver_file = sdk / 'bin' / 'internal' / 'engine.version'
  if not ver_file.is_file():
    raise FlutterIosBuildError(f'Flutter engine.version file not found: {ver_file}')
  raw = ver_file.read_text(encoding='utf-8').strip()
  if not raw or not _ENGINE_HASH_RE.fullmatch(raw):
    raise FlutterIosBuildError(f'Malformed Flutter engine hash in {ver_file}: {raw!r}')
  return raw.lower()

def build_flutter_artifacts_url(engine_version, build_mode='release', *, mirror_base=''):
  mode = (build_mode or 'release').strip().lower()
  if mode not in _BUILD_MODE_BUCKETS:
    raise ValueError(f'Unsupported Flutter build-mode {build_mode!r}; expected one of: release, profile, debug.')
  eng = engine_version.strip().lower()
  if not _ENGINE_HASH_RE.fullmatch(eng):
    raise ValueError(f'Invalid Flutter engine version hash: {engine_version!r}')
  base = (mirror_base.strip() or os.environ.get('FLUTTER_STORAGE_BASE_URL', '').strip() or DEFAULT_FLUTTER_STORAGE_BASE).rstrip('/')
  validate_https_url(base, 'flutter-storage-base-url')
  bucket = _BUILD_MODE_BUCKETS[mode]
  return f'{base}/flutter_infra_release/flutter/{eng}/{bucket}/artifacts.zip'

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

def fetch_flutter_xcframework(engine_version, *, build_mode='release', cache_dir=None, mirror_base='', expected_sha256='', force=False):
  mode = (build_mode or 'release').strip().lower()
  bucket = _BUILD_MODE_BUCKETS.get(mode)
  if not bucket:
    raise ValueError(f'Unsupported Flutter build-mode: {build_mode!r}')
  tc = _resolve_tool_cache_dir(cache_dir)
  engine_cache = tc / 'flutter-engine' / engine_version.strip().lower() / bucket
  xcfw_dir = engine_cache / 'Flutter.xcframework'
  if not force and (xcfw_dir / 'Info.plist').is_file():
    log_info(f'Reusing cached Flutter.xcframework ({mode}): {xcfw_dir}')
    return xcfw_dir
  url = build_flutter_artifacts_url(engine_version, mode, mirror_base=mirror_base)
  engine_cache.mkdir(parents=True, exist_ok=True)
  archive_path = engine_cache / 'artifacts.zip'
  log_info(f'Fetching Flutter iOS engine artifacts ({bucket}) for engine {engine_version[:12]}...')
  download_file(url, archive_path, expected_sha256=expected_sha256)
  try:
    _safe_extract_zip(archive_path, engine_cache, fix_exec_perms=True)
  finally:
    archive_path.unlink(missing_ok=True)
  if not (xcfw_dir / 'Info.plist').is_file():
    matches = list(engine_cache.rglob('Flutter.xcframework/Info.plist'))
    if not matches:
      raise FlutterIosBuildError(f'Extracted Flutter {bucket}/artifacts.zip did not contain Flutter.xcframework/Info.plist')
    found = matches[0].parent
    if found != xcfw_dir:
      if xcfw_dir.exists():
        shutil.rmtree(xcfw_dir)
      shutil.move(str(found), str(xcfw_dir))
  for fw_bin in xcfw_dir.rglob('Flutter'):
    if fw_bin.is_file() and fw_bin.parent.name == 'Flutter.framework':
      ensure_executable([fw_bin])
  return xcfw_dir

def locate_flutter_host_tools(flutter_sdk, *, build_mode='release'):
  sdk = Path(flutter_sdk).resolve()
  engine_version = read_flutter_engine_version(sdk)
  host = detect_host_environment()
  exe_suf = '.exe' if host.is_windows else ''
  dart_bin = sdk / 'bin' / 'cache' / 'dart-sdk' / 'bin' / f'dart{exe_suf}'
  if not dart_bin.is_file():
    alt_dart = shutil.which('dart')
    if alt_dart:
      dart_bin = Path(alt_dart)
    else:
      raise FlutterIosBuildError(f'Host Dart executable not found under Flutter SDK: {dart_bin}')
  dartaot = sdk / 'bin' / 'cache' / 'dart-sdk' / 'bin' / f'dartaotruntime{exe_suf}'
  dartaot_opt = dartaot if dartaot.is_file() else None
  snap_dir = sdk / 'bin' / 'cache' / 'dart-sdk' / 'bin' / 'snapshots'
  aot_snap = snap_dir / 'frontend_server_aot.dart.snapshot'
  jit_snap = snap_dir / 'frontend_server.dart.snapshot'
  if aot_snap.is_file() and dartaot_opt is not None:
    fe_snap = aot_snap
    fe_is_aot = True
  elif jit_snap.is_file():
    fe_snap = jit_snap
    fe_is_aot = False
  else:
    raise FlutterIosBuildError(f'Flutter frontend_server.dart.snapshot not found in {snap_dir}. Run `flutter precache` on host first.')
  common_engine = sdk / 'bin' / 'cache' / 'artifacts' / 'engine' / 'common'
  mode = (build_mode or 'release').strip().lower()
  if mode in ('release', 'profile') and (common_engine / 'flutter_patched_sdk_product').is_dir():
    patched_sdk = common_engine / 'flutter_patched_sdk_product'
  else:
    patched_sdk = common_engine / 'flutter_patched_sdk'
  if not patched_sdk.is_dir():
    raise FlutterIosBuildError(f'Flutter patched SDK not found: {patched_sdk}')
  engine_dir = sdk / 'bin' / 'cache' / 'artifacts' / 'engine'
  host_candidates = []
  if host.is_windows:
    host_candidates = ['windows-x64', 'windows-arm64']
  elif host.arch == 'aarch64':
    host_candidates = ['linux-arm64', 'linux-x64']
  else:
    host_candidates = ['linux-x64', 'linux-arm64']
  host_art_dir = engine_dir / host_candidates[0]
  for cname in host_candidates:
    if (engine_dir / cname).is_dir():
      host_art_dir = engine_dir / cname
      break
  font_subset = host_art_dir / f'font-subset{exe_suf}'
  impellerc = host_art_dir / f'impellerc{exe_suf}'
  return FlutterHostTools(flutter_sdk=sdk, engine_version=engine_version, dart_bin=dart_bin, dartaotruntime_bin=dartaot_opt, frontend_server_snapshot=fe_snap, frontend_server_is_aot=fe_is_aot, patched_sdk_dir=patched_sdk, font_subset_bin=font_subset if font_subset.is_file() else None, impellerc_bin=impellerc if impellerc.is_file() else None, host_artifact_dir=host_art_dir)

def _resolve_package_config_uri(root_uri, package_config_path):
  raw = (root_uri or '').strip()
  if not raw:
    return None
  if raw.lower().startswith('file://'):
    parsed = urlparse(raw)
    path_part = url2pathname(unquote(parsed.path))
    if parsed.netloc and parsed.netloc.lower() != 'localhost':
      path_part = f'//{parsed.netloc}{path_part}'
    return Path(path_part).resolve()
  return (package_config_path.parent / unquote(raw)).resolve()

def _resolve_pub_cache_dir():
  env_cache = os.environ.get('PUB_CACHE', '').strip()
  if env_cache:
    return Path(os.path.expanduser(env_cache)).resolve()
  if os.name == 'nt':
    local_app = os.environ.get('LOCALAPPDATA', '').strip()
    if local_app:
      win_pub = Path(local_app) / 'Pub' / 'Cache'
      if win_pub.is_dir():
        return win_pub.resolve()
  return (Path.home() / '.pub-cache').resolve()

def _find_dart_package_config(project_dir, *, max_depth=8):
  proj = project_dir.resolve()
  direct = proj / '.dart_tool' / 'package_config.json'
  if direct.is_file():
    return direct
  app_name = str(_parse_pubspec(proj).get('name') or '').strip()
  cur = proj.parent
  for _ in range(max_depth):
    cand = cur / '.dart_tool' / 'package_config.json'
    if cand.is_file():
      ws_pub = _parse_pubspec(cur)
      if isinstance(ws_pub.get('workspace'), list):
        return cand
      ws_pub_path = cur / 'pubspec.yaml'
      if ws_pub_path.is_file():
        raw_ws = ws_pub_path.read_text(encoding='utf-8', errors='replace')
        if re.search('(?m)^workspace:\\s*$', raw_ws):
          return cand
      try:
        cfg = json.loads(cand.read_text(encoding='utf-8'))
        for item in cfg.get('packages') or []:
          if not isinstance(item, dict):
            continue
          name = str(item.get('name') or '').strip()
          root_uri = str(item.get('rootUri') or '').strip()
          resolved = _resolve_package_config_uri(root_uri, cand)
          if resolved is not None and (resolved == proj or (app_name and name == app_name)):
            return cand
      except (OSError, json.JSONDecodeError):
        pass
    if cur.parent == cur:
      break
    cur = cur.parent
  return None

def _find_pubspec_lock(project_dir):
  proj = project_dir.resolve()
  direct = proj / 'pubspec.lock'
  if direct.is_file():
    return direct
  pkg_cfg = _find_dart_package_config(proj)
  if pkg_cfg is not None:
    ws_lock = pkg_cfg.parent.parent / 'pubspec.lock'
    if ws_lock.is_file():
      return ws_lock
  return None

def _parse_pubspec_lock(project_dir):
  lock_path = _find_pubspec_lock(project_dir)
  if lock_path is None or not lock_path.is_file():
    return {}
  raw = lock_path.read_text(encoding='utf-8', errors='replace')
  try:
    import yaml
    loaded = yaml.safe_load(raw)
    if isinstance(loaded, dict) and isinstance(loaded.get('packages'), dict):
      return {str(k): v for k, v in loaded['packages'].items() if isinstance(v, dict)}
  except Exception:
    pass
  packages = {}
  in_packages = False
  cur_pkg = ''
  for line in raw.splitlines():
    if not line.strip() or line.lstrip().startswith('#'):
      continue
    if not line.startswith(' '):
      in_packages = line.strip() == 'packages:'
      cur_pkg = ''
      continue
    if not in_packages:
      continue
    m_pkg = re.match('^  ([A-Za-z0-9_.\\-]+):\\s*$', line)
    if m_pkg:
      cur_pkg = m_pkg.group(1)
      packages[cur_pkg] = {}
      continue
    if cur_pkg:
      m_kv = re.match('^    (dependency|source|version):\\s*[\'\\"]?([^\'\\"#]+?)[\'\\"]?\\s*$', line)
      if m_kv:
        packages[cur_pkg][m_kv.group(1)] = m_kv.group(2).strip()
      m_path = re.match('^      path:\\s*[\'\\"]?([^\'\\"#]+?)[\'\\"]?\\s*$', line)
      if m_path:
        desc = packages[cur_pkg].setdefault('description', {})
        if isinstance(desc, dict):
          desc['path'] = m_path.group(1).strip()
  return packages

def _extract_ios_dart_plugin_meta(pkg_name, pkg_root):
  pubspec_path = pkg_root / 'pubspec.yaml'
  if not pubspec_path.is_file():
    return (None, '')
  pub = _parse_pubspec(pkg_root)
  implements = ''
  dart_cls = ''
  dart_file = ''
  default_pkg = ''
  flutter_sec = pub.get('flutter') if isinstance(pub.get('flutter'), dict) else {}
  plugin_sec = flutter_sec.get('plugin') if isinstance(flutter_sec.get('plugin'), dict) else {}
  if plugin_sec:
    implements = str(plugin_sec.get('implements') or '').strip()
    platforms = plugin_sec.get('platforms') if isinstance(plugin_sec.get('platforms'), dict) else {}
    ios_plat = platforms.get('ios') if isinstance(platforms.get('ios'), dict) else {}
    if ios_plat:
      dart_cls = str(ios_plat.get('dartPluginClass') or '').strip()
      dart_file = str(ios_plat.get('dartFileName') or '').strip()
      default_pkg = str(ios_plat.get('default_package') or '').strip()
  else:
    raw = pubspec_path.read_text(encoding='utf-8', errors='replace')
    imp_m = re.search('(?m)^\\s+implements:\\s*([A-Za-z0-9_]+)\\s*$', raw)
    if imp_m:
      implements = imp_m.group(1).strip()
    ios_sec_m = re.search('(?ms)^([ \\t]+)ios:\\s*\\n((?:\\1[ \\t]+[^\\n]*\\n?)*)', raw)
    if ios_sec_m:
      ios_block = ios_sec_m.group(2)
      cls_m = re.search('(?m)^\\s+dartPluginClass:\\s*([A-Za-z0-9_]+)\\s*$', ios_block)
      if cls_m:
        dart_cls = cls_m.group(1).strip()
      file_m = re.search('(?m)^\\s+dartFileName:\\s*([^\\s#]+)\\s*$', ios_block)
      if file_m:
        dart_file = file_m.group(1).strip().strip('\'"')
      def_m = re.search('(?m)^\\s+default_package:\\s*([A-Za-z0-9_]+)\\s*$', ios_block)
      if def_m:
        default_pkg = def_m.group(1).strip()
  if dart_cls and dart_cls.lower() != 'none':
    info = DartPluginInfo(package_name=pkg_name, dart_plugin_class=dart_cls, dart_file_name=dart_file or f'{pkg_name}.dart', implements=implements, root_dir=pkg_root)
    return (info, default_pkg)
  return (None, default_pkg)

def discover_ios_dart_plugins(project_dir):
  proj = project_dir.resolve()
  app_pub = _parse_pubspec(proj)
  app_name = str(app_pub.get('name') or '').strip()
  raw_deps = app_pub.get('dependencies')
  direct_deps = set(raw_deps.keys()) if isinstance(raw_deps, dict) else set()
  locked_pkgs = _parse_pubspec_lock(proj)
  candidate_roots = {}
  pkg_cfg_path = _find_dart_package_config(proj)
  if pkg_cfg_path is not None and pkg_cfg_path.is_file():
    try:
      cfg_data = json.loads(pkg_cfg_path.read_text(encoding='utf-8'))
      for item in cfg_data.get('packages') or []:
        if not isinstance(item, dict):
          continue
        name = str(item.get('name') or '').strip()
        root_uri = str(item.get('rootUri') or '').strip()
        if not name or not root_uri:
          continue
        resolved = _resolve_package_config_uri(root_uri, pkg_cfg_path)
        if resolved is not None and resolved.is_dir():
          candidate_roots[name] = resolved
    except (OSError, json.JSONDecodeError) as exc:
      log_warn(f'Failed to parse {pkg_cfg_path} for federated Dart plugins: {exc}')
  deps_json = proj / '.flutter-plugins-dependencies'
  if deps_json.is_file():
    try:
      data = json.loads(deps_json.read_text(encoding='utf-8'))
      for item in (data.get('plugins') or {}).get('ios') or []:
        if not isinstance(item, dict):
          continue
        name = str(item.get('name') or '').strip()
        p_str = str(item.get('path') or '').strip()
        if name and p_str and (name not in candidate_roots):
          p = Path(p_str)
          if not p.is_absolute():
            p = (proj / p).resolve()
          if p.is_dir():
            candidate_roots[name] = p
    except (OSError, json.JSONDecodeError):
      pass
  legacy_plugins = proj / '.flutter-plugins'
  if legacy_plugins.is_file():
    for raw_line in legacy_plugins.read_text(encoding='utf-8', errors='replace').splitlines():
      line = raw_line.strip()
      if not line or line.startswith('#') or '=' not in line:
        continue
      name, raw_p = line.split('=', 1)
      name = name.strip()
      if name and name not in candidate_roots:
        p = Path(raw_p.strip())
        if not p.is_absolute():
          p = (proj / p).resolve()
        if p.is_dir():
          candidate_roots[name] = p
  if locked_pkgs:
    pub_cache = _resolve_pub_cache_dir()
    for name, entry in locked_pkgs.items():
      if name in candidate_roots:
        continue
      source = str(entry.get('source') or '').strip().lower()
      desc = entry.get('description')
      if source == 'path' and isinstance(desc, dict) and desc.get('path'):
        p = Path(str(desc['path']))
        if not p.is_absolute():
          p = (proj / p).resolve()
        if p.is_dir():
          candidate_roots[name] = p
      elif source == 'hosted' and entry.get('version'):
        ver = str(entry['version']).strip()
        for host_dir in ('pub.dev', 'pub.dartlang.org'):
          cand = pub_cache / 'hosted' / host_dir / f'{name}-{ver}'
          if cand.is_dir():
            candidate_roots[name] = cand
            break
  default_packages = {}
  discovered_raw = []
  for pkg_name, pkg_root in sorted(candidate_roots.items()):
    if app_name and pkg_name == app_name and (pkg_root == proj):
      continue
    lock_meta = locked_pkgs.get(pkg_name)
    if isinstance(lock_meta, dict) and str(lock_meta.get('dependency') or '').strip().lower() == 'direct dev' and (pkg_name not in direct_deps):
      continue
    info, default_pkg = _extract_ios_dart_plugin_meta(pkg_name, pkg_root)
    if default_pkg:
      default_packages[pkg_name] = default_pkg
    if info is not None:
      discovered_raw.append(info)
  standalone = []
  by_interface = {}
  for info in discovered_raw:
    if info.implements:
      by_interface.setdefault(info.implements, []).append(info)
    else:
      standalone.append(info)
  resolved_plugins = list(standalone)
  for iface, impls in sorted(by_interface.items()):
    if len(impls) == 1:
      resolved_plugins.append(impls[0])
      continue
    direct_hits = [p for p in impls if p.package_name in direct_deps or str((locked_pkgs.get(p.package_name) or {}).get('dependency') or '').strip().lower() == 'direct main']
    if direct_hits:
      resolved_plugins.extend(sorted(direct_hits, key=lambda p: p.package_name))
      continue
    preferred = default_packages.get(iface, '')
    endorsed = [p for p in impls if p.package_name == preferred]
    if endorsed:
      resolved_plugins.extend(endorsed)
    else:
      resolved_plugins.extend(sorted(impls, key=lambda p: p.package_name))
  deduped = []
  seen = set()
  for p in sorted(resolved_plugins, key=lambda item: (item.package_name, item.dart_plugin_class)):
    key = (p.package_name, p.dart_plugin_class)
    if key not in seen:
      seen.add(key)
      deduped.append(p)
  return deduped

def _detect_project_dart_language_version(project_dir, app_name=''):
  pkg_cfg_path = _find_dart_package_config(project_dir)
  if pkg_cfg_path is not None and pkg_cfg_path.is_file():
    try:
      cfg = json.loads(pkg_cfg_path.read_text(encoding='utf-8'))
      proj_abs = project_dir.resolve()
      for item in cfg.get('packages') or []:
        if not isinstance(item, dict):
          continue
        name = str(item.get('name') or '').strip()
        root_uri = str(item.get('rootUri') or '').strip()
        lang_ver = str(item.get('languageVersion') or '').strip()
        resolved = _resolve_package_config_uri(root_uri, pkg_cfg_path)
        if lang_ver and re.fullmatch('\\d+\\.\\d+', lang_ver) and (app_name and name == app_name or root_uri in ('../', '..') or (resolved is not None and resolved == proj_abs)):
          return lang_ver
    except (OSError, json.JSONDecodeError):
      pass
  return '3.0'

def _detect_dart_main_signature(entry_dart):
  if not entry_dart.is_file():
    return (False, False)
  src = entry_dart.read_text(encoding='utf-8', errors='replace')
  stripped = re.sub('/\\*.*?\\*/', '', src, flags=re.DOTALL)
  stripped = re.sub('//[^\\n]*', '', stripped)
  m = re.search(_ac_get_tpl('tpl_54'), stripped)
  if not m:
    return (False, False)
  ret_type = (m.group(1) or '').strip()
  params = (m.group(2) or '').strip()
  async_kw = (m.group(3) or '').strip()
  takes_args = bool(params)
  is_async_or_future = bool(async_kw) or ret_type.startswith('Future')
  return (takes_args, is_async_or_future)

def _resolve_dart_entry_import_uri(project_dir, entry_dart):
  proj = project_dir.resolve()
  entry_abs = entry_dart.resolve()
  lib_dir = proj / 'lib'
  app_pub = _parse_pubspec(proj)
  app_name = str(app_pub.get('name') or '').strip()
  if app_name and lib_dir.is_dir():
    try:
      rel_lib = entry_abs.relative_to(lib_dir)
      pkg_cfg_path = _find_dart_package_config(proj)
      pkg_known = True
      if pkg_cfg_path is not None and pkg_cfg_path.is_file():
        try:
          cfg = json.loads(pkg_cfg_path.read_text(encoding='utf-8'))
          pkg_names = {str(item.get('name') or '').strip() for item in cfg.get('packages') or [] if isinstance(item, dict)}
          pkg_known = app_name in pkg_names
        except (OSError, json.JSONDecodeError):
          pkg_known = False
      if pkg_known:
        return f'package:{app_name}/{rel_lib.as_posix()}'
    except ValueError:
      pass
  return entry_abs.as_uri()

def _safe_dart_import_alias(package_name):
  clean = re.sub('[^A-Za-z0-9_]', '_', package_name)
  return f'_plugin_{clean}'

def generate_dart_plugin_registrant_source(plugins, *, dart_language_version='3.0'):
  imports = [f"import 'package:{p.package_name}/{p.dart_file_name}' as {_safe_dart_import_alias(p.package_name)};" for p in plugins]
  calls = []
  for p in plugins:
    alias = _safe_dart_import_alias(p.package_name)
    calls.append(f"    try {{\n      {alias}.{p.dart_plugin_class}.registerWith();\n    }} catch (err) {{\n      print('`{p.package_name}` threw an error: $err.');\n    }}")
  lines = ['//', f'// Auto-emitted file. Do not edit. ({APPLE_CROSS_DART_REGISTRANT_MARKER})', '//', '', f'// @dart = {dart_language_version}', '', "import 'dart:io'; // flutter_ignore: dart_io_import.", *imports, '', 'bool _iosDartPluginsRegistered = false;', '', 'void registerIosDartPlugins() {', '  if (_iosDartPluginsRegistered) {', '    return;', '  }', '  _iosDartPluginsRegistered = true;', '  if (Platform.isIOS) {', *calls, '  }', '}', '', "@pragma('vm:entry-point')", 'class _PluginRegistrant {', "  @pragma('vm:entry-point')", '  static void register() {', '    registerIosDartPlugins();', '  }', '}', '']
  return '\n'.join(lines)

def generate_ios_entrypoint_wrapper_source(*, entry_import_uri, registrant_import_uri='dart_plugin_registrant.dart', dart_language_version='3.0', takes_args=False, is_async_or_future=False):
  lines = [f'// Auto-emitted iOS entrypoint wrapper ({APPLE_CROSS_DART_REGISTRANT_MARKER}).', f'// @dart = {dart_language_version}', '', f"import '{registrant_import_uri}' as _registrant;", f"import '{entry_import_uri}' as _entrypoint;", '']
  if is_async_or_future:
    if takes_args:
      lines.extend(['Future<void> main(List<String> args) async {', '  _registrant.registerIosDartPlugins();', '  await _entrypoint.main(args);', '}'])
    else:
      lines.extend(['Future<void> main() async {', '  _registrant.registerIosDartPlugins();', '  await _entrypoint.main();', '}'])
  elif takes_args:
    lines.extend(['void main(List<String> args) {', '  _registrant.registerIosDartPlugins();', '  _entrypoint.main(args);', '}'])
  else:
    lines.extend(['void main() {', '  _registrant.registerIosDartPlugins();', '  _entrypoint.main();', '}'])
  lines.append('')
  return '\n'.join(lines)

def prepare_dart_plugin_registrant(*, project_dir, entry_dart, output_dir=None, wrap_entrypoint=True, force_overwrite=False):
  proj = project_dir.resolve()
  entry_abs = entry_dart.resolve()
  default_out_dir = proj / '.dart_tool' / 'flutter_build'
  out_dir = output_dir.resolve() if output_dir is not None else default_out_dir
  registrant_path = out_dir / 'dart_plugin_registrant.dart'
  wrapper_path = out_dir / 'main_ios_with_registrant.dart'
  existing_candidates = [default_out_dir / 'dart_plugin_registrant.dart']
  if registrant_path != existing_candidates[0]:
    existing_candidates.insert(0, registrant_path)
  if not force_overwrite:
    for cand in existing_candidates:
      if cand.is_file():
        existing_text = cand.read_text(encoding='utf-8', errors='replace')
        if existing_text.strip() and APPLE_CROSS_DART_REGISTRANT_MARKER not in existing_text:
          plugins = tuple(discover_ios_dart_plugins(proj))
          log_info(f'Preserving existing dart_plugin_registrant.dart: {cand}')
          return DartPluginRegistrantResult(plugins=plugins, registrant_path=cand, effective_entry_dart=entry_abs, generated=False, preserved_existing=True, wrapped_entrypoint=False)
  plugins = tuple(discover_ios_dart_plugins(proj))
  if not plugins:
    for stale in (registrant_path, wrapper_path):
      if stale.is_file():
        txt = stale.read_text(encoding='utf-8', errors='replace')
        if APPLE_CROSS_DART_REGISTRANT_MARKER in txt:
          stale.unlink(missing_ok=True)
    return DartPluginRegistrantResult(plugins=(), registrant_path=None, effective_entry_dart=entry_abs, generated=False, preserved_existing=False, wrapped_entrypoint=False)
  app_name = str(_parse_pubspec(proj).get('name') or '').strip()
  lang_ver = _detect_project_dart_language_version(proj, app_name=app_name)
  out_dir.mkdir(parents=True, exist_ok=True)
  reg_source = generate_dart_plugin_registrant_source(plugins, dart_language_version=lang_ver)
  registrant_path.write_bytes(reg_source.encode('utf-8'))
  log_info(f'Emitted F39 dart_plugin_registrant.dart ({len(plugins)} iOS Dart plugin(s)): {registrant_path}')
  if wrap_entrypoint:
    takes_args, is_async_or_future = _detect_dart_main_signature(entry_abs)
    entry_import_uri = _resolve_dart_entry_import_uri(proj, entry_abs)
    wrapper_source = generate_ios_entrypoint_wrapper_source(entry_import_uri=entry_import_uri, registrant_import_uri=registrant_path.name, dart_language_version=lang_ver, takes_args=takes_args, is_async_or_future=is_async_or_future)
    wrapper_path.write_bytes(wrapper_source.encode('utf-8'))
    return DartPluginRegistrantResult(plugins=plugins, registrant_path=registrant_path, effective_entry_dart=wrapper_path, generated=True, preserved_existing=False, wrapped_entrypoint=True)
  return DartPluginRegistrantResult(plugins=plugins, registrant_path=registrant_path, effective_entry_dart=entry_abs, generated=True, preserved_existing=False, wrapped_entrypoint=False)

def build_frontend_server_command(tools, *, project_dir, entry_dart, output_dill, build_mode='release', dart_defines=(), dart_plugin_registrant=None, native_assets_yaml=None):
  mode = (build_mode or 'release').strip().lower()
  if tools.frontend_server_is_aot and tools.dartaotruntime_bin is not None:
    cmd = [str(tools.dartaotruntime_bin), str(tools.frontend_server_snapshot)]
  else:
    cmd = [str(tools.dart_bin), str(tools.frontend_server_snapshot)]
  cmd.extend(['--sdk-root', str(tools.patched_sdk_dir) + os.sep, '--target=flutter', '--no-print-incremental-dependencies', '-DFLUTTER_WEB=false'])
  if mode == 'release':
    cmd.extend(['-Ddart.vm.product=true', '--aot', '--tfa'])
  elif mode == 'profile':
    cmd.extend(['-Ddart.vm.profile=true', '--aot', '--tfa'])
  else:
    cmd.append('--no-aot')
  for define in dart_defines:
    clean = define.strip()
    if clean:
      cmd.append(f'-D{clean}' if not clean.startswith('-D') else clean)
  pkg_config = _find_dart_package_config(project_dir)
  if pkg_config is not None and pkg_config.is_file():
    cmd.extend(['--packages', str(pkg_config)])
  if dart_plugin_registrant is not None and dart_plugin_registrant.is_file():
    reg_uri = dart_plugin_registrant.resolve().as_uri()
    cmd.extend(['--source', reg_uri, '--source', 'package:flutter/src/dart_plugin_registrant.dart', f'-Dflutter.dart_plugin_registrant={reg_uri}'])
  if native_assets_yaml is not None and native_assets_yaml.is_file():
    cmd.extend(['--native-assets', native_assets_yaml.resolve().as_uri()])
  cmd.extend(['--output-dill', str(output_dill), str(entry_dart)])
  return cmd

def compile_kernel_dill(tools, *, project_dir, entry_dart, output_dill, build_mode='release', dart_defines=(), dart_plugin_registrant=None, auto_dart_plugin_registrant=True, registrant_output_dir=None, native_assets_yaml=None):
  output_dill.parent.mkdir(parents=True, exist_ok=True)
  effective_entry = entry_dart
  effective_registrant = dart_plugin_registrant
  if auto_dart_plugin_registrant and effective_registrant is None:
    reg_res = prepare_dart_plugin_registrant(project_dir=project_dir, entry_dart=entry_dart, output_dir=registrant_output_dir, wrap_entrypoint=True)
    effective_entry = reg_res.effective_entry_dart
    effective_registrant = reg_res.registrant_path
  cmd = build_frontend_server_command(tools, project_dir=project_dir, entry_dart=effective_entry, output_dill=output_dill, build_mode=build_mode, dart_defines=dart_defines, dart_plugin_registrant=effective_registrant, native_assets_yaml=native_assets_yaml)
  log_info(f'Compiling Dart kernel ({build_mode}): {effective_entry.name} -> {output_dill.name}')
  run_cmd(cmd, cwd=project_dir)
  if not output_dill.is_file():
    raise FlutterIosBuildError(f'frontend_server did not emit output dill: {output_dill}')
  return output_dill

def _parse_pubspec(project_dir):
  pubspec_path = project_dir / 'pubspec.yaml'
  if not pubspec_path.is_file():
    return {}
  raw = pubspec_path.read_text(encoding='utf-8', errors='replace')
  try:
    import yaml
    loaded = yaml.safe_load(raw)
    if isinstance(loaded, dict):
      return loaded
  except Exception:
    pass
  meta = {}
  name_m = re.search('(?m)^name:\\s*([A-Za-z0-9_.\\-]+)\\s*$', raw)
  if name_m:
    meta['name'] = name_m.group(1)
  ver_m = re.search('(?m)^version:\\s*([^\\s#]+)', raw)
  if ver_m:
    meta['version'] = ver_m.group(1)
  return meta
_SMC_NULL = 0
_SMC_TRUE = 1
_SMC_FALSE = 2
_SMC_INT32 = 3
_SMC_INT64 = 4
_SMC_FLOAT64 = 6
_SMC_STRING = 7
_SMC_LIST = 12
_SMC_MAP = 13

def _smc_write_size(buf, size):
  if size < 0 or size > 4294967295:
    raise ValueError(f'StandardMessageCodec size out of range: {size}')
  if size < 254:
    buf.append(size)
  elif size <= 65535:
    buf.extend(struct.pack('<BH', 254, size))
  else:
    buf.extend(struct.pack('<BI', 255, size))

def _smc_write_value(buf, value):
  if value is None:
    buf.append(_SMC_NULL)
  elif isinstance(value, bool):
    buf.append(_SMC_TRUE if value else _SMC_FALSE)
  elif isinstance(value, int):
    if -2147483648 <= value <= 2147483647:
      buf.append(_SMC_INT32)
      buf.extend(struct.pack('<i', value))
    else:
      buf.append(_SMC_INT64)
      buf.extend(struct.pack('<q', value))
  elif isinstance(value, float):
    buf.append(_SMC_FLOAT64)
    rem = len(buf) % 8
    if rem:
      buf.extend(b'\x00' * (8 - rem))
    buf.extend(struct.pack('<d', value))
  elif isinstance(value, str):
    raw = value.encode('utf-8')
    buf.append(_SMC_STRING)
    _smc_write_size(buf, len(raw))
    buf.extend(raw)
  elif isinstance(value, (list, tuple)):
    buf.append(_SMC_LIST)
    _smc_write_size(buf, len(value))
    for item in value:
      _smc_write_value(buf, item)
  elif isinstance(value, Mapping):
    buf.append(_SMC_MAP)
    _smc_write_size(buf, len(value))
    for k, v in value.items():
      _smc_write_value(buf, k)
      _smc_write_value(buf, v)
  else:
    raise TypeError(f'Unsupported value type for StandardMessageCodec: {type(value).__name__}')

def encode_standard_message_codec(value):
  buf = bytearray()
  _smc_write_value(buf, value)
  return bytes(buf)

def decode_standard_message_codec(data):
  mv = memoryview(data)
  pos = 0

  def _read_u8():
    nonlocal pos
    if pos >= len(mv):
      raise ValueError('Truncated StandardMessageCodec stream')
    b = mv[pos]
    pos += 1
    return int(b)

  def _read_size():
    nonlocal pos
    first = _read_u8()
    if first < 254:
      return first
    if first == 254:
      val = struct.unpack_from('<H', mv, pos)[0]
      pos += 2
      return int(val)
    val = struct.unpack_from('<I', mv, pos)[0]
    pos += 4
    return int(val)

  def _read_value():
    nonlocal pos
    tag = _read_u8()
    if tag == _SMC_NULL:
      return None
    if tag == _SMC_TRUE:
      return True
    if tag == _SMC_FALSE:
      return False
    if tag == _SMC_INT32:
      val = struct.unpack_from('<i', mv, pos)[0]
      pos += 4
      return int(val)
    if tag == _SMC_INT64:
      val = struct.unpack_from('<q', mv, pos)[0]
      pos += 8
      return int(val)
    if tag == _SMC_FLOAT64:
      rem = pos % 8
      if rem:
        pos += 8 - rem
      val = struct.unpack_from('<d', mv, pos)[0]
      pos += 8
      return float(val)
    if tag == _SMC_STRING:
      length = _read_size()
      raw = bytes(mv[pos:pos + length])
      pos += length
      return raw.decode('utf-8')
    if tag == _SMC_LIST:
      count = _read_size()
      return [_read_value() for _ in range(count)]
    if tag == _SMC_MAP:
      count = _read_size()
      out = {}
      for _ in range(count):
        k = _read_value()
        v = _read_value()
        out[k] = v
      return out
    raise ValueError(f'Unsupported StandardMessageCodec type tag: {tag}')
  return _read_value()

def build_asset_manifest_bin(asset_manifest):
  structured = {}
  for key in sorted(asset_manifest.keys()):
    variants = list(dict.fromkeys(asset_manifest[key]))
    structured[key] = [{'asset': variant} for variant in variants]
  return encode_standard_message_codec(structured)

def _stage_font_file(src_font, dst_font, *, asset_key, tools, tree_shake_icons, used_codepoints, subset_fonts):
  dst_font.parent.mkdir(parents=True, exist_ok=True)
  did_subset = False
  if tree_shake_icons and tools.font_subset_bin is not None and (src_font.suffix.lower() in ('.ttf', '.otf')) and used_codepoints:
    cmd = [str(tools.font_subset_bin), str(dst_font), str(src_font)]
    cp_stdin = ' '.join((str(cp) for cp in used_codepoints)) + '\n'
    proc = subprocess.run(cmd, input=cp_stdin, text=True, capture_output=True, check=False)
    if proc.returncode == 0 and dst_font.is_file():
      did_subset = True
      subset_fonts.append(asset_key)
  if not did_subset:
    shutil.copy2(src_font, dst_font)

def _register_asset_entry(asset_manifest, key):
  variants = asset_manifest.setdefault(key, [])
  if key not in variants:
    variants.append(key)

def _bundle_dependency_package_assets_and_fonts(project_dir, output_assets_dir, *, app_pubspec, tools, tree_shake_icons, used_codepoints, asset_manifest, font_manifest, subset_fonts):
  proj = project_dir.resolve()
  pkg_cfg_path = _find_dart_package_config(proj)
  if pkg_cfg_path is None or not pkg_cfg_path.is_file():
    return 0
  try:
    cfg_data = json.loads(pkg_cfg_path.read_text(encoding='utf-8'))
  except (OSError, json.JSONDecodeError) as exc:
    log_warn(f'Failed to read {pkg_cfg_path} while bundling package assets: {exc}')
    return 0
  app_name = str(app_pubspec.get('name') or '').strip()
  raw_deps = app_pubspec.get('dependencies')
  direct_deps = set(raw_deps.keys()) if isinstance(raw_deps, dict) else set()
  locked_pkgs = _parse_pubspec_lock(proj)
  pkg_roots = []
  seen_pkgs = set()
  for item in cfg_data.get('packages') or []:
    if not isinstance(item, dict):
      continue
    pkg_name = str(item.get('name') or '').strip()
    root_uri = str(item.get('rootUri') or '').strip()
    if not pkg_name or not root_uri or pkg_name in seen_pkgs:
      continue
    pkg_root = _resolve_package_config_uri(root_uri, pkg_cfg_path)
    if pkg_root is None or not pkg_root.is_dir() or pkg_root == proj:
      continue
    if app_name and pkg_name == app_name:
      continue
    lock_meta = locked_pkgs.get(pkg_name)
    if isinstance(lock_meta, dict) and str(lock_meta.get('dependency') or '').strip().lower() == 'direct dev' and (pkg_name not in direct_deps):
      continue
    seen_pkgs.add(pkg_name)
    pkg_roots.append((pkg_name, pkg_root))
  staged_pkg_items = 0
  existing_families = {str(item.get('family') or '') for item in font_manifest}
  for pkg_name, pkg_root in sorted(pkg_roots, key=lambda pair: pair[0]):
    pkg_pub = _parse_pubspec(pkg_root)
    pkg_flutter = pkg_pub.get('flutter') if isinstance(pkg_pub.get('flutter'), dict) else {}
    if not pkg_flutter:
      continue
    pkg_prefix = f'packages/{pkg_name}/'
    for entry in pkg_flutter.get('assets') or []:
      rel_raw = str(entry.get('path') if isinstance(entry, dict) else entry).strip().lstrip('/')
      if not rel_raw:
        continue
      rel_norm = rel_raw[len(pkg_prefix):] if rel_raw.startswith(pkg_prefix) else rel_raw
      src = (pkg_root / rel_norm).resolve()
      src_base = pkg_root
      if not src.exists():
        lib_alt = (pkg_root / 'lib' / rel_norm).resolve()
        if lib_alt.exists():
          src = lib_alt
          src_base = pkg_root / 'lib'
        else:
          continue
      if src.is_dir():
        for fp in sorted(src.rglob('*')):
          if not fp.is_file():
            continue
          rel_posix = fp.relative_to(src_base).as_posix()
          if rel_posix.startswith('lib/'):
            rel_posix = rel_posix[4:]
          bundle_rel = rel_posix if rel_posix.startswith(pkg_prefix) else f'{pkg_prefix}{rel_posix}'
          dst = output_assets_dir / bundle_rel
          dst.parent.mkdir(parents=True, exist_ok=True)
          shutil.copy2(fp, dst)
          _register_asset_entry(asset_manifest, bundle_rel)
          staged_pkg_items += 1
      elif src.is_file():
        rel_posix = src.relative_to(src_base).as_posix()
        if rel_posix.startswith('lib/'):
          rel_posix = rel_posix[4:]
        bundle_rel = rel_posix if rel_posix.startswith(pkg_prefix) else f'{pkg_prefix}{rel_posix}'
        dst = output_assets_dir / bundle_rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        _register_asset_entry(asset_manifest, bundle_rel)
        staged_pkg_items += 1
    for fam_entry in pkg_flutter.get('fonts') or []:
      if not isinstance(fam_entry, dict):
        continue
      raw_family = str(fam_entry.get('family') or '').strip()
      if not raw_family:
        continue
      pkg_family = raw_family if raw_family.startswith(pkg_prefix) else f'{pkg_prefix}{raw_family}'
      fam_fonts = []
      for font_item in fam_entry.get('fonts') or []:
        if not isinstance(font_item, dict):
          continue
        asset_raw = str(font_item.get('asset') or '').strip().lstrip('/')
        if not asset_raw:
          continue
        asset_norm = asset_raw[len(pkg_prefix):] if asset_raw.startswith(pkg_prefix) else asset_raw
        src_font = (pkg_root / asset_norm).resolve()
        if not src_font.is_file():
          lib_alt = (pkg_root / 'lib' / asset_norm).resolve()
          if lib_alt.is_file():
            src_font = lib_alt
          else:
            continue
        bundle_sub = asset_norm[4:] if asset_norm.startswith('lib/') else asset_norm
        bundle_rel = bundle_sub if bundle_sub.startswith(pkg_prefix) else f'{pkg_prefix}{bundle_sub}'
        _stage_font_file(src_font, output_assets_dir / bundle_rel, asset_key=bundle_rel, tools=tools, tree_shake_icons=tree_shake_icons, used_codepoints=used_codepoints, subset_fonts=subset_fonts)
        font_meta = {'asset': bundle_rel}
        for k in ('weight', 'style'):
          if k in font_item:
            font_meta[k] = font_item[k]
        fam_fonts.append(font_meta)
        _register_asset_entry(asset_manifest, bundle_rel)
        staged_pkg_items += 1
      if fam_fonts and pkg_family not in existing_families:
        font_manifest.append({'family': pkg_family, 'fonts': fam_fonts})
        existing_families.add(pkg_family)
  return staged_pkg_items

def build_flutter_assets(project_dir, output_assets_dir, *, tools, tree_shake_icons=True, used_codepoints=(), native_assets_manifest=None):
  output_assets_dir.mkdir(parents=True, exist_ok=True)
  pubspec = _parse_pubspec(project_dir)
  flutter_cfg = pubspec.get('flutter') if isinstance(pubspec.get('flutter'), dict) else {}
  asset_manifest = {}
  font_manifest = []
  compiled_shaders = []
  subset_fonts = []
  material_icons_bundled = False
  raw_assets = flutter_cfg.get('assets') or []
  for entry in raw_assets:
    rel_str = str(entry.get('path') if isinstance(entry, dict) else entry).strip()
    if not rel_str:
      continue
    src = (project_dir / rel_str).resolve()
    if src.is_dir():
      for fp in sorted(src.rglob('*')):
        if fp.is_file():
          rel = fp.relative_to(project_dir).as_posix()
          dst = output_assets_dir / rel
          dst.parent.mkdir(parents=True, exist_ok=True)
          shutil.copy2(fp, dst)
          _register_asset_entry(asset_manifest, rel)
    elif src.is_file():
      rel = src.relative_to(project_dir).as_posix()
      dst = output_assets_dir / rel
      dst.parent.mkdir(parents=True, exist_ok=True)
      shutil.copy2(src, dst)
      _register_asset_entry(asset_manifest, rel)
  raw_fonts = flutter_cfg.get('fonts') or []
  for fam_entry in raw_fonts:
    if not isinstance(fam_entry, dict):
      continue
    family = str(fam_entry.get('family') or '').strip()
    if not family:
      continue
    fam_fonts = []
    for font_item in fam_entry.get('fonts') or []:
      if not isinstance(font_item, dict):
        continue
      asset_rel = str(font_item.get('asset') or '').strip()
      if not asset_rel:
        continue
      src_font = (project_dir / asset_rel).resolve()
      if not src_font.is_file():
        continue
      _stage_font_file(src_font, output_assets_dir / asset_rel, asset_key=asset_rel, tools=tools, tree_shake_icons=tree_shake_icons, used_codepoints=used_codepoints, subset_fonts=subset_fonts)
      font_meta = {'asset': asset_rel}
      for k in ('weight', 'style'):
        if k in font_item:
          font_meta[k] = font_item[k]
      fam_fonts.append(font_meta)
      _register_asset_entry(asset_manifest, asset_rel)
    if fam_fonts:
      font_manifest.append({'family': family, 'fonts': fam_fonts})
  uses_material = bool(flutter_cfg.get('uses-material-design'))
  if not uses_material and (not flutter_cfg):
    pubspec_path = project_dir / 'pubspec.yaml'
    if pubspec_path.is_file():
      raw_pub = pubspec_path.read_text(encoding='utf-8', errors='replace')
      uses_material = bool(re.search('(?m)^\\s+uses-material-design:\\s*true\\b', raw_pub))
  if uses_material:
    mat_src = tools.flutter_sdk / 'bin' / 'cache' / 'artifacts' / 'material_fonts' / 'MaterialIcons-Regular.otf'
    mat_rel = 'fonts/MaterialIcons-Regular.otf'
    if mat_src.is_file():
      _stage_font_file(mat_src, output_assets_dir / mat_rel, asset_key=mat_rel, tools=tools, tree_shake_icons=tree_shake_icons, used_codepoints=used_codepoints, subset_fonts=subset_fonts)
      if not any((f.get('family') == 'MaterialIcons' for f in font_manifest)):
        font_manifest.append({'family': 'MaterialIcons', 'fonts': [{'asset': mat_rel}]})
      _register_asset_entry(asset_manifest, mat_rel)
      material_icons_bundled = True
    else:
      log_warn(f'uses-material-design is true but MaterialIcons-Regular.otf not found at {mat_src}')
  package_assets_bundled = _bundle_dependency_package_assets_and_fonts(project_dir, output_assets_dir, app_pubspec=pubspec, tools=tools, tree_shake_icons=tree_shake_icons, used_codepoints=used_codepoints, asset_manifest=asset_manifest, font_manifest=font_manifest, subset_fonts=subset_fonts)
  raw_shaders = flutter_cfg.get('shaders') or []
  shader_lib_dir = tools.flutter_sdk / 'packages' / 'flutter_tools' / 'lib' / 'src' / 'build_system' / 'targets'
  with tempfile.TemporaryDirectory(prefix='flutter-impellerc-') as tmp_dir:
    for shader_entry in raw_shaders:
      rel_shader = str(shader_entry).strip()
      if not rel_shader:
        continue
      src_shader = (project_dir / rel_shader).resolve()
      if not src_shader.is_file():
        continue
      dst_shader = output_assets_dir / rel_shader
      dst_shader.parent.mkdir(parents=True, exist_ok=True)
      if tools.impellerc_bin is not None:
        spirv_tmp = Path(tmp_dir) / f'{src_shader.stem}.spirv'
        cmd = [str(tools.impellerc_bin), '--iplr', '--metal-ios', f'--sl={dst_shader}', f'--spirv={spirv_tmp}', f'--input={src_shader}', '--input-type=frag', f'--include={src_shader.parent}']
        if shader_lib_dir.is_dir():
          cmd.append(f'--include={shader_lib_dir}')
        proc = run_cmd(cmd, check=False, capture_output=True)
        if proc.returncode == 0 and dst_shader.is_file():
          compiled_shaders.append(rel_shader)
        else:
          log_warn(f'impellerc failed for {rel_shader} (rc={proc.returncode}); copying raw shader source.')
          shutil.copy2(src_shader, dst_shader)
      else:
        shutil.copy2(src_shader, dst_shader)
      _register_asset_entry(asset_manifest, rel_shader)
  native_manifest_written = False
  if native_assets_manifest and native_assets_manifest.get('native-assets'):
    na_json_path = output_assets_dir / 'NativeAssetsManifest.json'
    na_json_path.write_bytes((json.dumps(dict(native_assets_manifest), indent=2, sort_keys=True) + '\n').encode('utf-8'))
    _register_asset_entry(asset_manifest, 'NativeAssetsManifest.json')
    native_manifest_written = True
  (output_assets_dir / 'AssetManifest.json').write_bytes((json.dumps(asset_manifest, sort_keys=True) + '\n').encode('utf-8'))
  asset_manifest_bin_path = output_assets_dir / 'AssetManifest.bin'
  asset_manifest_bin_path.write_bytes(build_asset_manifest_bin(asset_manifest))
  (output_assets_dir / 'FontManifest.json').write_bytes((json.dumps(font_manifest, sort_keys=True) + '\n').encode('utf-8'))
  return {'assets_dir': str(output_assets_dir), 'asset_count': len(asset_manifest), 'font_families': len(font_manifest), 'subset_fonts': subset_fonts, 'compiled_shaders': compiled_shaders, 'material_icons_bundled': material_icons_bundled, 'package_assets_bundled': package_assets_bundled, 'asset_manifest_bin': str(asset_manifest_bin_path), 'native_assets_manifest_written': native_manifest_written}

def verify_dual_sha256(*, primary_path, primary_expected_sha256, secondary_path, secondary_expected_sha256):
  h1 = verify_sha256(primary_path, primary_expected_sha256)
  h2 = verify_sha256(secondary_path, secondary_expected_sha256)
  return (h1, h2)

def _parse_sha256sums_text(text):
  mapping = {}
  for raw_line in text.splitlines():
    line = raw_line.strip()
    if not line or line.startswith('#'):
      continue
    parts = line.split()
    if len(parts) >= 2 and len(parts[0]) == 64:
      fname = parts[1].lstrip('*')
      mapping[fname] = parts[0].lower()
  return mapping

def _host_gen_snapshot_asset_name(build_mode='release'):
  host = detect_host_environment()
  mode = (build_mode or 'release').strip().lower()
  if host.is_windows:
    if mode == 'profile':
      return f'gen_snapshot-profile-windows-{host.arch}.exe'
    return f'gen_snapshot-windows-{host.arch}.exe'
  if mode == 'profile':
    return f'gen_snapshot-profile-linux-{host.arch}'
  return f'gen_snapshot-linux-{host.arch}'

def _host_gen_snapshot_asset_candidates(build_mode='release'):
  host = detect_host_environment()
  mode = (build_mode or 'release').strip().lower()
  if host.is_windows:
    if mode == 'profile':
      return (f'gen_snapshot-profile-windows-{host.arch}.exe', f'gen_snapshot-windows-{host.arch}.exe')
    return (f'gen_snapshot-windows-{host.arch}.exe', f'gen_snapshot-release-windows-{host.arch}.exe')
  if mode == 'profile':
    return (f'gen_snapshot-profile-linux-{host.arch}', f'gen_snapshot-linux-{host.arch}')
  return (f'gen_snapshot-linux-{host.arch}', f'gen_snapshot-release-linux-{host.arch}')

def extract_macho_host_slice(binary_path, target_cputype, out_dir):
  if not binary_path.is_file():
    return None
  try:
    raw = binary_path.read_bytes()
  except OSError:
    return None
  if len(raw) < 16:
    return binary_path
  magic = raw[:4]
  if magic == b'\xcf\xfa\xed\xfe':
    cputype = struct.unpack_from('<I', raw, 4)[0]
    return binary_path if cputype == target_cputype else None
  arch_tag = 'arm64' if target_cputype == _CPU_TYPE_ARM64 else 'x86_64'
  if magic == b'\xca\xfe\xba\xbe':
    nfat = struct.unpack_from('>I', raw, 4)[0]
    pos = 8
    for _ in range(min(nfat, 16)):
      if pos + 20 > len(raw):
        break
      cputype, _sub, offset, size, _align = struct.unpack_from('>IIIII', raw, pos)
      pos += 20
      if cputype == target_cputype and 0 < size and (offset + size <= len(raw)):
        out_dir.mkdir(parents=True, exist_ok=True)
        thinned = out_dir / f'{binary_path.name}.{arch_tag}'
        thinned.write_bytes(raw[offset:offset + size])
        ensure_executable([thinned])
        return thinned
    return None
  if magic == b'\xca\xfe\xba\xbf':
    nfat = struct.unpack_from('>I', raw, 4)[0]
    pos = 8
    for _ in range(min(nfat, 16)):
      if pos + 32 > len(raw):
        break
      cputype, _sub, offset, size, _align, _res = struct.unpack_from('>IIQQII', raw, pos)
      pos += 32
      if cputype == target_cputype and 0 < size and (offset + size <= len(raw)):
        out_dir.mkdir(parents=True, exist_ok=True)
        thinned = out_dir / f'{binary_path.name}.{arch_tag}'
        thinned.write_bytes(raw[offset:offset + size])
        ensure_executable([thinned])
        return thinned
    return None
  return binary_path

def _locate_cached_darwin_gen_snapshot(flutter_engine_cache_dir):
  if flutter_engine_cache_dir is None or not flutter_engine_cache_dir.is_dir():
    return None
  for cand_name in ('gen_snapshot_arm64', 'arm64/gen_snapshot_arm64', 'gen_snapshot', 'gen_snapshot_x64'):
    cand = flutter_engine_cache_dir / cand_name
    if cand.is_file():
      return cand
  return None

def resolve_ios_gen_snapshot(engine_version, *, explicit_path='', gen_snapshot_url='', gen_snapshot_sha256='', companion_repo=None, tool_cache_dir=None, flutter_engine_cache_dir=None, ikernel_path='', build_mode='release', auto_build_gen_snapshot='auto', flutter_sdk=None):
  eng = engine_version.strip().lower()
  mode = (build_mode or 'release').strip().lower()
  tc = _resolve_tool_cache_dir(tool_cache_dir)
  cand_explicit = explicit_path.strip() or os.environ.get('FLUTTER_IOS_GEN_SNAPSHOT', '').strip()
  if cand_explicit:
    p = Path(os.path.expanduser(cand_explicit)).resolve()
    if not p.is_file():
      raise FlutterIosBuildError(f'Explicit --ios-gen-snapshot path not found: {p}')
    ensure_executable([p])
    return GenSnapshotRunner(strategy='explicit', command_prefix=(str(p),), binary_path=p, engine_version=eng)
  darwin_snap = _locate_cached_darwin_gen_snapshot(flutter_engine_cache_dir)
  if sys.platform == 'darwin' and darwin_snap is not None:
    ensure_executable([darwin_snap])
    return GenSnapshotRunner(strategy='darwin-native', command_prefix=(str(darwin_snap.resolve()),), binary_path=darwin_snap.resolve(), engine_version=eng)
  companion_errors = []
  explicit_url = gen_snapshot_url.strip()
  env_repo = os.environ.get('APPLE_CROSS_GEN_SNAPSHOT_REPO', '').strip()
  if companion_repo is None:
    eff_repo_input = env_repo or DEFAULT_GEN_SNAPSHOT_REPO
  else:
    eff_repo_input = companion_repo.strip()
  if eff_repo_input.lower() in ('none', 'off', 'disabled', 'false'):
    repo_candidates = []
  elif not eff_repo_input:
    repo_candidates = []
  elif eff_repo_input == DEFAULT_GEN_SNAPSHOT_REPO and (not env_repo):
    repo_candidates = list(dict.fromkeys((DEFAULT_GEN_SNAPSHOT_REPO, *FALLBACK_GEN_SNAPSHOT_REPOS)))
  else:
    repo_candidates = [eff_repo_input]
  asset_candidates = _host_gen_snapshot_asset_candidates(mode)
  snap_cache_dir = tc / 'flutter-ios-gen-snapshot' / eng
  if explicit_url or repo_candidates:
    for asset_cand in asset_candidates:
      cached_bin = snap_cache_dir / asset_cand
      cached_sha_file = snap_cache_dir / f'{asset_cand}.sha256'
      if cached_bin.is_file() and cached_sha_file.is_file():
        saved_sha = cached_sha_file.read_text(encoding='utf-8').strip().lower()
        if len(saved_sha) == 64:
          if gen_snapshot_sha256.strip() and (not hmac.compare_digest(saved_sha, gen_snapshot_sha256.strip().lower())):
            log_warn('Cached gen_snapshot SHA-256 differs from pinned digest; re-fetching.')
          else:
            verify_sha256(cached_bin, saved_sha)
            ensure_executable([cached_bin])
            return GenSnapshotRunner(strategy='companion-dual-sha256', command_prefix=(str(cached_bin),), binary_path=cached_bin, engine_version=eng)
  if explicit_url:
    asset_name = asset_candidates[0]
    cached_bin = snap_cache_dir / asset_name
    cached_sha_file = snap_cache_dir / f'{asset_name}.sha256'
    try:
      validate_https_url(explicit_url, 'gen-snapshot-url')
      pinned_sha = gen_snapshot_sha256.strip().lower()
      if not pinned_sha:
        raise FlutterIosBuildError('Dual-SHA256 verification for --gen-snapshot-url requires --gen-snapshot-sha256.')
      snap_cache_dir.mkdir(parents=True, exist_ok=True)
      download_file(explicit_url, cached_bin, expected_sha256=pinned_sha)
      actual_sha = hashlib.sha256(cached_bin.read_bytes()).hexdigest().lower()
      if not hmac.compare_digest(actual_sha, pinned_sha):
        cached_bin.unlink(missing_ok=True)
        raise FlutterIosBuildError(f'Secondary SHA-256 check failed for {cached_bin}')
      cached_sha_file.write_text(actual_sha + '\n', encoding='utf-8')
      ensure_executable([cached_bin])
      return GenSnapshotRunner(strategy='companion-dual-sha256', command_prefix=(str(cached_bin),), binary_path=cached_bin, engine_version=eng)
    except FlutterIosBuildError:
      if gen_snapshot_sha256.strip():
        raise
    except Exception as exc:
      companion_errors.append(str(exc))
  else:
    for repo_slug in repo_candidates:
      sums_url = f'https://github.com/{repo_slug}/releases/download/engine-{eng}/SHA256SUMS.txt'
      try:
        validate_https_url(sums_url, 'gen-snapshot-sums-url')
        with http_request_with_retry(sums_url, timeout=20.0, max_retries=2) as resp:
          sums_text = resp.read().decode('utf-8', errors='replace')
        sums_map = _parse_sha256sums_text(sums_text)
        chosen_asset = next((a for a in asset_candidates if a in sums_map), '')
        if not chosen_asset:
          raise FlutterIosBuildError(f'None of {asset_candidates!r} found in {sums_url}')
        manifest_sha = sums_map[chosen_asset]
        pinned_sha = gen_snapshot_sha256.strip().lower()
        if pinned_sha and (not hmac.compare_digest(pinned_sha, manifest_sha)):
          raise FlutterIosBuildError(f'Dual-SHA256 conflict for {chosen_asset}: pinned {pinned_sha} != manifest {manifest_sha}')
        effective_sha = pinned_sha or manifest_sha
        asset_url = f'https://github.com/{repo_slug}/releases/download/engine-{eng}/{chosen_asset}'
        validate_https_url(asset_url, 'gen-snapshot-url')
        snap_cache_dir.mkdir(parents=True, exist_ok=True)
        cached_bin = snap_cache_dir / chosen_asset
        cached_sha_file = snap_cache_dir / f'{chosen_asset}.sha256'
        download_file(asset_url, cached_bin, expected_sha256=effective_sha)
        actual_sha = hashlib.sha256(cached_bin.read_bytes()).hexdigest().lower()
        if not hmac.compare_digest(actual_sha, effective_sha):
          cached_bin.unlink(missing_ok=True)
          raise FlutterIosBuildError(f'Secondary SHA-256 check failed for {cached_bin}')
        cached_sha_file.write_text(actual_sha + '\n', encoding='utf-8')
        ensure_executable([cached_bin])
        return GenSnapshotRunner(strategy='companion-dual-sha256', command_prefix=(str(cached_bin),), binary_path=cached_bin, engine_version=eng)
      except FlutterIosBuildError as exc:
        if 'Dual-SHA256 conflict' in str(exc):
          raise
        companion_errors.append(f'{repo_slug}: {exc}')
      except Exception as exc:
        companion_errors.append(f'{repo_slug}: {exc}')
  if companion_errors:
    log_warn(f"Remote gen_snapshot fetch unavailable ({'; '.join(companion_errors)}); checking local Mach-O runner / source builder.")
  host_arch = get_host_arch()
  ikernel_bin = ikernel_path.strip() or os.environ.get('IKERNEL_PATH', '').strip() or shutil.which('ikernel') or ''
  if not ikernel_bin and host_arch == 'aarch64' and (darwin_snap is not None):
    try:
      from src.setup_tools import install_ikernel_arm64
      staged_ik = install_ikernel_arm64(tool_cache_dir=tc, write_github_files=False)
      if staged_ik is not None and staged_ik.is_file():
        ikernel_bin = str(staged_ik)
    except Exception:
      pass
  if ikernel_bin and Path(ikernel_bin).is_file() and (darwin_snap is not None) and (host_arch == 'aarch64'):
    thinned_arm = extract_macho_host_slice(darwin_snap, _CPU_TYPE_ARM64, snap_cache_dir / 'thinned-darwin')
    if thinned_arm is not None and thinned_arm.is_file():
      ensure_executable([Path(ikernel_bin), thinned_arm])
      return GenSnapshotRunner(strategy='ikernel', command_prefix=(str(Path(ikernel_bin).resolve()), str(thinned_arm.resolve())), binary_path=thinned_arm.resolve(), engine_version=eng)
  auto_mode = 'true' if auto_build_gen_snapshot is True else 'false' if auto_build_gen_snapshot is False else str(auto_build_gen_snapshot or 'auto').strip().lower()
  env_auto = os.environ.get('APPLE_CROSS_AUTO_BUILD_GEN_SNAPSHOT', '').strip().lower()
  should_build_src = auto_mode in ('1', 'true', 'yes', 'always') or (auto_mode == 'auto' and env_auto in ('1', 'true', 'yes'))
  if should_build_src:
    try:
      from src.build_ios_gen_snapshot import build_ios_gen_snapshot_from_dart_sdk
      built_map = build_ios_gen_snapshot_from_dart_sdk(engine_version=eng, modes=(mode,), output_dir=snap_cache_dir, flutter_sdk=flutter_sdk, host_arch=host_arch)
      chosen_built = next((built_map[a] for a in asset_candidates if a in built_map and built_map[a].is_file()), None)
      if chosen_built is not None:
        sha_hex = hashlib.sha256(chosen_built.read_bytes()).hexdigest().lower()
        (snap_cache_dir / f'{chosen_built.name}.sha256').write_text(sha_hex + '\n', encoding='utf-8')
        ensure_executable([chosen_built])
        return GenSnapshotRunner(strategy='source-dart-sdk', command_prefix=(str(chosen_built.resolve()),), binary_path=chosen_built.resolve(), engine_version=eng)
    except Exception as exc:
      companion_errors.append(f'source-build: {exc}')
  tier2_hint = f" (remote fetch failed: {'; '.join(companion_errors)})" if companion_errors else ''
  raise FlutterIosBuildError(f"Unable to resolve iOS ARM64 gen_snapshot for engine {eng}{tier2_hint}{_ac_get_tpl('tpl_58')}{eng}{_ac_get_tpl('tpl_59')}")

def _write_app_framework_info_plist(app_fw_dir, *, bundle_id, version='1.0.0', min_ios_version='16.0'):
  plist_path = app_fw_dir / 'Info.plist'
  payload = {'CFBundleDevelopmentRegion': 'en', 'CFBundleExecutable': 'App', 'CFBundleIdentifier': f'{bundle_id}.AppFramework' if bundle_id else 'io.flutter.flutter.app', 'CFBundleInfoDictionaryVersion': '6.0', 'CFBundleName': 'App', 'CFBundlePackageType': 'FMWK', 'CFBundleShortVersionString': version, 'CFBundleSignature': '????', 'CFBundleSupportedPlatforms': ['iPhoneOS'], 'CFBundleVersion': version, 'MinimumOSVersion': min_ios_version}
  plist_path.write_bytes(plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=True))
  return plist_path

def _find_ios_clang(cxx=False):
  names = ('ios-arm64-clang++', 'clang++') if cxx else ('ios-arm64-clang', 'clang')
  for name in names:
    hit = which_linux_tool(name) or shutil.which(name)
    if hit:
      return hit
  llvm = find_llvm_tool('clang++' if cxx else 'clang')
  if llvm:
    return llvm
  raise FlutterIosBuildError(f'Required iOS cross-compiler not found on PATH: {names[0]}')

def _is_wrapped_ios_clang(bin_path):
  stem = Path(bin_path).stem.lower()
  return stem.startswith('ios-arm64-clang')

def _parse_ios_version_tuple(ver):
  parts = [p for p in re.split('[^0-9]+', (ver or '').strip()) if p]
  if not parts:
    return (16, 0)
  major = int(parts[0])
  minor = int(parts[1]) if len(parts) > 1 else 0
  return (major, minor)
_CACHED_BARE_CLANG_RES_DIRS = {}

def _ios_clang_base_flags(clang_bin, *, ios_sdk, min_ios_version):
  if _is_wrapped_ios_clang(clang_bin):
    if _parse_ios_version_tuple(min_ios_version) > (16, 0):
      return [f'-miphoneos-version-min={min_ios_version}']
    return []
  flags = ['-target', f'arm64-apple-ios{min_ios_version}']
  if ios_sdk is not None and ios_sdk.is_dir():
    flags.extend(['-isysroot', str(ios_sdk)])
  if sys.platform != 'darwin':
    lld = find_llvm_tool('ld64.lld')
    if lld:
      flags.append('-fuse-ld=lld')
    if ios_sdk is not None and ios_sdk.is_dir() and Path(clang_bin).is_file():
      res_str = _CACHED_BARE_CLANG_RES_DIRS.get(clang_bin)
      if res_str is None:
        try:
          from src.export_env import _prepare_clang_resource_dir
          shim_wd = Path(tempfile.gettempdir()) / 'apple-cross-bare-clang-res'
          shim_wd.mkdir(parents=True, exist_ok=True)
          res_dir = _prepare_clang_resource_dir(shim_wd, None, clang_exe_override=clang_bin)
          res_str = str(res_dir) if res_dir and res_dir.is_dir() else ''
        except Exception:
          res_str = ''
        _CACHED_BARE_CLANG_RES_DIRS[clang_bin] = res_str
      if res_str:
        flags.extend(['-resource-dir', res_str])
  return flags

def compile_aot_app_framework(*, dill_path, flutter_assets_dir, output_dir, gen_snapshot, bundle_id, version='1.0.0', min_ios_version='16.0', ios_sdk=None, extra_gen_snapshot_args=()):
  output_dir.mkdir(parents=True, exist_ok=True)
  asm_path = output_dir / 'snapshot_assembly.S'
  obj_path = output_dir / 'snapshot_assembly.o'
  snap_cmd = [*gen_snapshot.command_prefix, '--deterministic', '--snapshot_kind=app-aot-assembly', f'--assembly={asm_path}', *extra_gen_snapshot_args, str(dill_path)]
  log_info(f'Running AOT gen_snapshot ({gen_snapshot.strategy}) -> {asm_path.name}')
  run_cmd(snap_cmd)
  if not asm_path.is_file():
    raise FlutterIosBuildError(f'gen_snapshot failed to emit {asm_path}')
  clang = _find_ios_clang(cxx=False)
  base_flags = _ios_clang_base_flags(clang, ios_sdk=ios_sdk, min_ios_version=min_ios_version)
  run_cmd([clang, *base_flags, '-c', str(asm_path), '-o', str(obj_path)])
  app_fw = output_dir / 'App.framework'
  if app_fw.exists():
    shutil.rmtree(app_fw)
  app_fw.mkdir(parents=True, exist_ok=True)
  app_bin = app_fw / 'App'
  link_cmd = [clang, *base_flags, '-dynamiclib', '-Wl,-install_name,@rpath/App.framework/App', '-Wl,-compatibility_version,1.0.0', '-Wl,-current_version,1.0.0', str(obj_path), '-o', str(app_bin)]
  run_cmd(link_cmd)
  ensure_executable([app_bin])
  align_macho64_linkedit_stroff_file(app_bin)
  _write_app_framework_info_plist(app_fw, bundle_id=bundle_id, version=version, min_ios_version=min_ios_version)
  dst_assets = app_fw / 'flutter_assets'
  if flutter_assets_dir.is_dir():
    shutil.copytree(flutter_assets_dir, dst_assets, symlinks=False, dirs_exist_ok=True)
  return app_fw

def build_debug_jit_app_framework(*, dill_path, flutter_assets_dir, output_dir, bundle_id, version='1.0.0', min_ios_version='16.0', ios_sdk=None, vm_snapshot_data=None, isolate_snapshot_data=None):
  output_dir.mkdir(parents=True, exist_ok=True)
  app_fw = output_dir / 'App.framework'
  if app_fw.exists():
    shutil.rmtree(app_fw)
  app_fw.mkdir(parents=True, exist_ok=True)
  stub_c = output_dir / 'flutter_debug_app_fw.c'
  stub_c.write_text(_ac_get_tpl('tpl_55'), encoding='utf-8')
  app_bin = app_fw / 'App'
  clang = _find_ios_clang(cxx=False)
  base_flags = _ios_clang_base_flags(clang, ios_sdk=ios_sdk, min_ios_version=min_ios_version)
  run_cmd([clang, *base_flags, '-dynamiclib', '-Wl,-install_name,@rpath/App.framework/App', '-Wl,-compatibility_version,1.0.0', '-Wl,-current_version,1.0.0', str(stub_c), '-o', str(app_bin)])
  ensure_executable([app_bin])
  align_macho64_linkedit_stroff_file(app_bin)
  _write_app_framework_info_plist(app_fw, bundle_id=bundle_id, version=version, min_ios_version=min_ios_version)
  dst_assets = app_fw / 'flutter_assets'
  dst_assets.mkdir(parents=True, exist_ok=True)
  if flutter_assets_dir.is_dir():
    shutil.copytree(flutter_assets_dir, dst_assets, symlinks=False, dirs_exist_ok=True)
  shutil.copy2(dill_path, dst_assets / 'kernel_blob.bin')
  if vm_snapshot_data is not None and vm_snapshot_data.is_file():
    shutil.copy2(vm_snapshot_data, dst_assets / 'vm_snapshot_data')
  if isolate_snapshot_data is not None and isolate_snapshot_data.is_file():
    shutil.copy2(isolate_snapshot_data, dst_assets / 'isolate_snapshot_data')
  return app_fw

def _parse_ruby_string_list(podspec_text, attr_name):
  values = []
  arr_pat = re.compile(f'\\b[a-z_][a-z0-9_]*\\.{re.escape(attr_name)}\\s*=\\s*\\[([^\\]]*)\\]', re.DOTALL)
  for m in arr_pat.finditer(podspec_text):
    for s_m in re.finditer('[\'\\"]([^\'\\"]+)[\'\\"]', m.group(1)):
      values.append(s_m.group(1).strip())
  line_pat = re.compile(f'(?m)^\\s*[a-z_][a-z0-9_]*\\.{re.escape(attr_name)}\\s*=\\s*([^#\\n\\[][^\\n#]*)$')
  for m in line_pat.finditer(podspec_text):
    for s_m in re.finditer('[\'\\"]([^\'\\"]+)[\'\\"]', m.group(1)):
      tok = s_m.group(1).strip()
      if tok not in values:
        values.append(tok)
  return values

def _expand_podspec_globs(base_dir, patterns):
  found = []
  seen = set()
  for pat in patterns:
    expanded_pats = [pat]
    brace_m = re.search('\\{([^}]+)\\}', pat)
    if brace_m:
      alts = [a.strip() for a in brace_m.group(1).split(',') if a.strip()]
      prefix = pat[:brace_m.start()]
      suffix = pat[brace_m.end():]
      expanded_pats = [f'{prefix}{alt}{suffix}' for alt in alts]
    for ep in expanded_pats:
      for cand in sorted(base_dir.glob(ep)):
        if cand.is_file():
          rp = cand.resolve()
          if rp not in seen:
            seen.add(rp)
            found.append(rp)
  return found

def parse_flutter_swiftpm_plugins(project_dir):
  pkg_swift = project_dir / 'ios' / 'Flutter' / 'ephemeral' / 'Packages' / 'FlutterGeneratedPluginSwiftPackage' / 'Package.swift'
  if not pkg_swift.is_file():
    return []
  text = pkg_swift.read_text(encoding='utf-8', errors='replace')
  plugins = []
  dep_re = re.compile('\\.package\\s*\\(\\s*name\\s*:\\s*"([^"]+)"\\s*,\\s*path\\s*:\\s*"([^"]+)"\\s*\\)')
  for m in dep_re.finditer(text):
    pkg_name = m.group(1).strip()
    raw_path = m.group(2).strip()
    pkg_dir = (pkg_swift.parent / raw_path).resolve()
    if not pkg_dir.is_dir():
      continue
    inner_pkg = pkg_dir / 'Package.swift'
    src_files = []
    hdr_files = []
    inc_dirs = []
    sources_root = pkg_dir / 'Sources'
    if sources_root.is_dir():
      for fp in sorted(sources_root.rglob('*')):
        if not fp.is_file():
          continue
        suf = fp.suffix.lower()
        if suf in ('.swift', '.m', '.mm', '.c', '.cc', '.cpp'):
          src_files.append(fp.resolve())
        elif suf in ('.h', '.hpp'):
          hdr_files.append(fp.resolve())
          if fp.parent.resolve() not in inc_dirs:
            inc_dirs.append(fp.parent.resolve())
    plugins.append(FlutterPluginInfo(name=pkg_name, root_dir=pkg_dir, kind='swiftpm', module_name=pkg_name.replace('-', '_'), swift_package_path=inner_pkg if inner_pkg.is_file() else None, source_files=src_files, public_headers=hdr_files, include_dirs=inc_dirs))
  return plugins

def parse_cargokit_crate(plugin_root, podspec_text=''):
  has_cargokit = 'cargokit' in podspec_text.lower() or (plugin_root / 'cargokit').is_dir() or (plugin_root / 'rust_builder').is_dir() or plugin_root.name.startswith('rust_lib_')
  if not has_cargokit:
    return (None, '', '')
  manifest_candidates = [plugin_root / 'rust' / 'Cargo.toml', plugin_root / 'Cargo.toml', plugin_root.parent / 'rust' / 'Cargo.toml', plugin_root / '..' / 'rust' / 'Cargo.toml']
  m_dir = re.search('build_pod\\.sh[^\\n]*?\\s+(\\S+)', podspec_text)
  if m_dir:
    hint = m_dir.group(1).strip('\'"')
    manifest_candidates.insert(0, (plugin_root / 'ios' / hint / 'Cargo.toml').resolve())
    manifest_candidates.insert(1, (plugin_root / hint / 'Cargo.toml').resolve())
  for cand in manifest_candidates:
    if cand.is_file():
      raw = cand.read_text(encoding='utf-8', errors='replace')
      pkg_m = re.search('(?ms)^\\[package\\].*?^name\\s*=\\s*"([^"]+)"', raw)
      lib_m = re.search('(?ms)^\\[lib\\].*?^name\\s*=\\s*"([^"]+)"', raw)
      crate_name = pkg_m.group(1).strip() if pkg_m else plugin_root.name
      lib_name = (lib_m.group(1).strip() if lib_m else crate_name).replace('-', '_')
      return (cand.resolve(), crate_name, lib_name)
  return (None, '', '')

def discover_flutter_plugins(project_dir):
  discovered = {}
  for spm_plugin in parse_flutter_swiftpm_plugins(project_dir):
    discovered[spm_plugin.name] = spm_plugin
  plugin_entries = []
  deps_json = project_dir / '.flutter-plugins-dependencies'
  if deps_json.is_file():
    try:
      data = json.loads(deps_json.read_text(encoding='utf-8'))
      ios_list = (data.get('plugins') or {}).get('ios') or []
      for item in ios_list:
        if not isinstance(item, dict):
          continue
        name = str(item.get('name') or '').strip()
        p_path = str(item.get('path') or '').strip()
        if name and p_path:
          resolved = Path(p_path)
          if not resolved.is_absolute():
            resolved = (project_dir / resolved).resolve()
          plugin_entries.append((name, resolved, ''))
    except (OSError, json.JSONDecodeError) as exc:
      log_warn(f'Failed to parse {deps_json}: {exc}')
  legacy_file = project_dir / '.flutter-plugins'
  if not plugin_entries and legacy_file.is_file():
    for raw_line in legacy_file.read_text(encoding='utf-8', errors='replace').splitlines():
      line = raw_line.strip()
      if not line or line.startswith('#') or '=' not in line:
        continue
      name, raw_p = line.split('=', 1)
      p = Path(raw_p.strip())
      if not p.is_absolute():
        p = (project_dir / p).resolve()
      plugin_entries.append((name.strip(), p, ''))
  for name, root_dir, _hint in plugin_entries:
    plugin_pub = _parse_pubspec(root_dir)
    plugin_class = ''
    try:
      platforms = plugin_pub.get('flutter', {}).get('plugin', {}).get('platforms', {})
      ios_plat = platforms.get('ios') or {}
      if isinstance(ios_plat, dict):
        plugin_class = str(ios_plat.get('pluginClass') or '').strip()
    except Exception:
      pass
    if name in discovered:
      if plugin_class and (not discovered[name].plugin_class):
        discovered[name].plugin_class = plugin_class
      continue
    podspec_path = None
    for sub in ('ios', 'darwin', ''):
      search_dir = root_dir / sub if sub else root_dir
      if search_dir.is_dir():
        pods = sorted(search_dir.glob('*.podspec'))
        if pods:
          podspec_path = pods[0]
          break
    podspec_text = podspec_path.read_text(encoding='utf-8', errors='replace') if podspec_path else ''
    cargo_manifest, crate_name, lib_name = parse_cargokit_crate(root_dir, podspec_text)
    if cargo_manifest is not None:
      discovered[name] = FlutterPluginInfo(name=name, root_dir=root_dir, kind='cargokit', plugin_class=plugin_class, module_name=name.replace('-', '_'), podspec_path=podspec_path, cargokit_manifest=cargo_manifest, rust_crate_name=crate_name, rust_lib_name=lib_name)
      continue
    if podspec_path is not None:
      pod_base = podspec_path.parent
      src_pats = _parse_ruby_string_list(podspec_text, 'source_files') or ['Classes/**/*.{h,m,mm,c,cpp,swift}', 'Sources/**/*.{h,m,mm,c,cpp,swift}']
      hdr_pats = _parse_ruby_string_list(podspec_text, 'public_header_files')
      res_pats = _parse_ruby_string_list(podspec_text, 'resources')
      all_files = _expand_podspec_globs(pod_base, src_pats)
      src_files = [f for f in all_files if f.suffix.lower() in ('.m', '.mm', '.c', '.cc', '.cpp', '.swift')]
      hdr_files = _expand_podspec_globs(pod_base, hdr_pats) if hdr_pats else [f for f in all_files if f.suffix.lower() in ('.h', '.hpp')]
      res_files = _expand_podspec_globs(pod_base, res_pats) if res_pats else []
      inc_dirs = sorted({f.parent for f in hdr_files} | {f.parent for f in all_files})
      vendored = [(pod_base / vf).resolve() for vf in _parse_ruby_string_list(podspec_text, 'vendored_frameworks') if (pod_base / vf).exists()]
      pkg_swift = next((p.resolve() for p in sorted(pod_base.rglob('Package.swift')) if not ({'example', 'examples', 'Tests', 'test'} & set(p.parts))), None)
      discovered[name] = FlutterPluginInfo(name=name, root_dir=root_dir, kind='podspec', plugin_class=plugin_class, module_name=name.replace('-', '_'), podspec_path=podspec_path, swift_package_path=pkg_swift, source_files=src_files, public_headers=hdr_files, include_dirs=inc_dirs, frameworks=_parse_ruby_string_list(podspec_text, 'frameworks'), weak_frameworks=_parse_ruby_string_list(podspec_text, 'weak_frameworks'), libraries=_parse_ruby_string_list(podspec_text, 'libraries'), vendored_frameworks=vendored, resource_paths=res_files)
  return list(discovered.values())

def generate_plugin_registrant_m(plugins, output_dir):
  output_dir.mkdir(parents=True, exist_ok=True)
  header_path = output_dir / 'GeneratedPluginRegistrant.h'
  impl_path = output_dir / 'GeneratedPluginRegistrant.m'
  header_src = _ac_get_tpl('tpl_52')
  imports = []
  registrations = []
  for plugin in plugins:
    cls = plugin.plugin_class.strip()
    if not cls or cls == 'none':
      continue
    mod = plugin.module_name or plugin.name.replace('-', '_')
    header_name = f'{cls}.h'
    imports.append(f'#if __has_include(<{mod}/{header_name}>)\n#import <{mod}/{header_name}>\n#elif __has_include("{header_name}")\n#import "{header_name}"\n#else\n@import {mod};\n#endif\n')
    registrations.append(f'  [{cls} registerWithRegistrar:[registry registrarForPlugin:@"{cls}"]];\n')
  impl_src = _ac_get_tpl('tpl_62') + ''.join(imports) + _ac_get_tpl('tpl_60') + (''.join(registrations) if registrations else '  (void)registry;\n') + '}\n\n@end\n'
  header_path.write_text(header_src, encoding='utf-8')
  impl_path.write_text(impl_src, encoding='utf-8')
  return (header_path, impl_path)

def compile_cargokit_rust_crate(plugin, *, target_dir, release=True):
  if plugin.cargokit_manifest is None or not plugin.cargokit_manifest.is_file():
    raise FlutterIosBuildError(f'Cargokit plugin {plugin.name} lacks Cargo.toml')
  cargo_bin = shutil.which('cargo') or which_linux_tool('cargo')
  if not cargo_bin:
    raise FlutterIosBuildError("Rust 'cargo' binary is required to build Cargokit FFI plugins")
  profile = 'release' if release else 'debug'
  cmd = [cargo_bin, 'build', '--manifest-path', str(plugin.cargokit_manifest), '--target', 'aarch64-apple-ios', '--target-dir', str(target_dir)]
  if release:
    cmd.append('--release')
  log_info(f'Building Cargokit Rust FFI crate {plugin.rust_crate_name} for aarch64-apple-ios...')
  run_cmd(cmd, cwd=plugin.cargokit_manifest.parent)
  lib_name = plugin.rust_lib_name or plugin.rust_crate_name.replace('-', '_')
  static_lib = target_dir / 'aarch64-apple-ios' / profile / f'lib{lib_name}.a'
  if not static_lib.is_file():
    candidates = list((target_dir / 'aarch64-apple-ios' / profile).glob('lib*.a'))
    if candidates:
      static_lib = candidates[0]
    else:
      raise FlutterIosBuildError(f'Cargokit cargo build did not produce static archive {static_lib}')
  return static_lib

def build_cargokit_dylib_framework(static_lib, *, framework_name, output_dir, bundle_id='', version='1.0.0', min_ios_version='16.0', ios_sdk=None, clang_bin='', extra_frameworks=('Foundation', 'Security', 'SystemConfiguration', 'CFNetwork', 'Network')):
  src_a = Path(os.path.abspath(str(static_lib)))
  if not src_a.is_file():
    raise FileNotFoundError(f'Cargokit static archive not found: {src_a}')
  fw_name = framework_name.strip().replace('-', '_')
  if not fw_name:
    raise ValueError('framework_name must be non-empty')
  out_root = Path(os.path.abspath(str(output_dir)))
  fw_dir = out_root / f'{fw_name}.framework'
  fw_dir.mkdir(parents=True, exist_ok=True)
  dylib_path = fw_dir / fw_name
  clang = clang_bin.strip() or _find_ios_clang(cxx=False)
  base_flags = _ios_clang_base_flags(clang, ios_sdk=ios_sdk, min_ios_version=min_ios_version)
  cmd = [clang, *base_flags, '-dynamiclib', f'-Wl,-install_name,@rpath/{fw_name}.framework/{fw_name}', '-Wl,-force_load', str(src_a), *[arg for fw in extra_frameworks for arg in ('-framework', fw)], '-lc++', '-lresolv', '-o', str(dylib_path)]
  log_info(f'Wrapping Cargokit FFI staticlib into embedded framework: {fw_name}.framework')
  run_cmd(cmd)
  ensure_executable([dylib_path])
  align_macho64_linkedit_stroff_file(dylib_path)
  eff_bid = bundle_id.strip() or f'org.applecross.cargokit.{fw_name}'
  fw_plist = {'CFBundleDevelopmentRegion': 'en', 'CFBundleExecutable': fw_name, 'CFBundleIdentifier': eff_bid, 'CFBundleInfoDictionaryVersion': '6.0', 'CFBundleName': fw_name, 'CFBundlePackageType': 'FMWK', 'CFBundleShortVersionString': version or '1.0.0', 'CFBundleSupportedPlatforms': ['iPhoneOS'], 'CFBundleVersion': '1', 'MinimumOSVersion': min_ios_version, 'UIDeviceFamily': [1, 2]}
  (fw_dir / 'Info.plist').write_bytes(plistlib.dumps(fw_plist, fmt=plistlib.FMT_XML, sort_keys=True))
  return fw_dir

def _expand_ios_plist_vars(plist_obj, variables):
  if isinstance(plist_obj, str):

    def _repl(match):
      key = (match.group(1) or match.group(2) or '').strip()
      return variables.get(key, '')
    return re.sub('\\$\\(([^)]+)\\)|\\$\\{([^}]+)\\}', _repl, plist_obj)
  if isinstance(plist_obj, list):
    return [_expand_ios_plist_vars(v, variables) for v in plist_obj]
  if isinstance(plist_obj, dict):
    return {k: _expand_ios_plist_vars(v, variables) for k, v in plist_obj.items()}
  return plist_obj

def _infer_runner_metadata(project_dir, *, app_name='', bundle_id='', version='', short_version=''):
  pubspec = _parse_pubspec(project_dir)
  pub_name = str(pubspec.get('name') or 'Runner').strip()
  pub_ver = str(pubspec.get('version') or '1.0.0+1').strip()
  if '+' in pub_ver:
    p_short, p_build = pub_ver.split('+', 1)
  else:
    p_short, p_build = (pub_ver, '1')
  pbxproj = project_dir / 'ios' / 'Runner.xcodeproj' / 'project.pbxproj'
  pbx_bid = ''
  if pbxproj.is_file():
    pbx_text = pbxproj.read_text(encoding='utf-8', errors='replace')
    m = re.search('PRODUCT_BUNDLE_IDENTIFIER\\s*=\\s*"?([A-Za-z0-9_.\\-]+)"?\\s*;', pbx_text)
    if m:
      pbx_bid = m.group(1).strip()
  eff_app = app_name.strip() or 'Runner'
  eff_bid = bundle_id.strip() or pbx_bid or f"com.example.{re.sub('[^A-Za-z0-9]+', '', pub_name.lower()) or 'flutterapp'}"
  eff_short = short_version.strip() or p_short or '1.0.0'
  eff_build = version.strip() or p_build or '1'
  return {'app_name': eff_app, 'display_name': app_name.strip() or pub_name, 'bundle_id': eff_bid, 'short_version': eff_short, 'version': eff_build}

def discover_flutter_ios_icon(project_dir):
  candidates = [project_dir / 'ios' / 'Runner' / 'Assets.xcassets' / 'AppIcon.appiconset', project_dir / 'assets' / 'img' / 'logo-512.png', project_dir / 'assets' / 'icon' / 'icon.png', project_dir / 'assets' / 'icons' / 'icon.png', project_dir / 'assets' / 'logo.png', project_dir / 'assets' / 'icon.png']
  for cand in candidates:
    if cand.is_dir():
      if any((p.is_file() and p.suffix.lower() in ('.png', '.jpg', '.jpeg', '.webp') for p in cand.iterdir())):
        return cand
    elif cand.is_file():
      return cand
  return None

def discover_native_asset_hook_packages(project_dir):
  proj = project_dir.resolve()
  app_pub = _parse_pubspec(proj)
  app_pkg_name = str(app_pub.get('name') or proj.name).strip() or proj.name
  raw_deps = app_pub.get('dependencies')
  direct_deps = set(raw_deps.keys()) if isinstance(raw_deps, dict) else set()
  locked_pkgs = _parse_pubspec_lock(proj)
  dep_roots = {}
  pkg_cfg_path = _find_dart_package_config(proj)
  if pkg_cfg_path is not None and pkg_cfg_path.is_file():
    try:
      cfg_data = json.loads(pkg_cfg_path.read_text(encoding='utf-8'))
      for item in cfg_data.get('packages') or []:
        if not isinstance(item, dict):
          continue
        name = str(item.get('name') or '').strip()
        root_uri = str(item.get('rootUri') or '').strip()
        if not name or not root_uri:
          continue
        resolved = _resolve_package_config_uri(root_uri, pkg_cfg_path)
        if resolved is None or not resolved.is_dir():
          continue
        if resolved == proj or name == app_pkg_name:
          continue
        lock_meta = locked_pkgs.get(name)
        if isinstance(lock_meta, dict) and str(lock_meta.get('dependency') or '').strip().lower() == 'direct dev' and (name not in direct_deps):
          continue
        dep_roots[name] = resolved
    except (OSError, json.JSONDecodeError) as exc:
      log_warn(f'Failed reading {pkg_cfg_path} for Dart Native Assets hooks: {exc}')
  ordered = []
  for name in sorted(dep_roots.keys()):
    rdir = dep_roots[name]
    if (rdir / 'hook' / 'build.dart').is_file():
      ordered.append((name, rdir))
  if (proj / 'hook' / 'build.dart').is_file():
    ordered.append((app_pkg_name, proj))
  return ordered

def _rewrite_macho_dylib_install_name(dylib_path, new_install_name):
  inst_tool = find_llvm_tool('llvm-install-name-tool') or which_linux_tool('install_name_tool') or shutil.which('llvm-install-name-tool') or shutil.which('install_name_tool')
  if inst_tool:
    res = run_cmd([inst_tool, '-id', new_install_name, str(dylib_path)], check=False, capture_output=True)
    if res.returncode == 0:
      align_macho64_linkedit_stroff_file(dylib_path)
      return
  raw = bytearray(dylib_path.read_bytes())
  if len(raw) < 32 or raw[:4] != b'\xcf\xfa\xed\xfe':
    return
  _magic, _cpu, _sub, filetype, ncmds, sizeofcmds, _flags, _res = struct.unpack_from('<IIIIIIII', raw, 0)
  if filetype != 6:
    return
  LC_ID_DYLIB = 13
  LC_SEGMENT_64 = 25
  pos = 32
  id_off = -1
  id_size = 0
  id_ts = 2
  id_cur_ver = 65536
  id_compat_ver = 65536
  min_sect_fileoff = len(raw)
  for _ in range(ncmds):
    if pos + 8 > len(raw):
      return
    cmd, cmdsize = struct.unpack_from('<II', raw, pos)
    if cmdsize < 8 or pos + cmdsize > len(raw):
      return
    if cmd == LC_ID_DYLIB and cmdsize >= 24:
      id_off = pos
      id_size = cmdsize
      _str_off, id_ts, id_cur_ver, id_compat_ver = struct.unpack_from('<IIII', raw, pos + 8)
    elif cmd == LC_SEGMENT_64 and cmdsize >= 72:
      nsects = struct.unpack_from('<I', raw, pos + 64)[0]
      spos = pos + 72
      for _s in range(nsects):
        if spos + 80 > pos + cmdsize:
          break
        sect_size = struct.unpack_from('<Q', raw, spos + 40)[0]
        sect_off = struct.unpack_from('<I', raw, spos + 48)[0]
        if sect_size > 0 and sect_off > 0:
          min_sect_fileoff = min(min_sect_fileoff, sect_off)
        spos += 80
    pos += cmdsize
  name_bytes = new_install_name.encode('utf-8') + b'\x00'
  new_cmdsize = 24 + len(name_bytes) + 7 & ~7
  new_cmd = bytearray(new_cmdsize)
  struct.pack_into('<IIIIII', new_cmd, 0, LC_ID_DYLIB, new_cmdsize, 24, id_ts, id_cur_ver, id_compat_ver)
  new_cmd[24:24 + len(name_bytes)] = name_bytes
  cmds_end = 32 + sizeofcmds
  if id_off != -1:
    new_sizeofcmds = sizeofcmds - id_size + new_cmdsize
    if 32 + new_sizeofcmds > min_sect_fileoff:
      return
    tail = bytes(raw[id_off + id_size:cmds_end])
    raw[id_off:id_off + new_cmdsize] = new_cmd
    raw[id_off + new_cmdsize:id_off + new_cmdsize + len(tail)] = tail
    if new_sizeofcmds < sizeofcmds:
      raw[32 + new_sizeofcmds:cmds_end] = b'\x00' * (sizeofcmds - new_sizeofcmds)
    struct.pack_into('<I', raw, 20, new_sizeofcmds)
  else:
    new_sizeofcmds = sizeofcmds + new_cmdsize
    if 32 + new_sizeofcmds > min_sect_fileoff:
      return
    raw[cmds_end:cmds_end + new_cmdsize] = new_cmd
    struct.pack_into('<II', raw, 16, ncmds + 1, new_sizeofcmds)
  dylib_path.write_bytes(bytes(raw))
  align_macho64_linkedit_stroff_file(dylib_path)

def wrap_dylib_into_ios_framework(dylib_src, *, framework_name, output_dir, bundle_id='', version='1.0.0', min_ios_version='16.0'):
  src_p = Path(os.path.abspath(str(dylib_src)))
  if not src_p.is_file():
    raise FileNotFoundError(f'Native CodeAsset dylib not found: {src_p}')
  fw_name = re.sub('[^A-Za-z0-9_]', '_', framework_name.strip()).strip('_') or 'native_asset'
  out_root = Path(os.path.abspath(str(output_dir)))
  fw_dir = out_root / f'{fw_name}.framework'
  if fw_dir.exists():
    shutil.rmtree(fw_dir)
  fw_dir.mkdir(parents=True, exist_ok=True)
  dst_bin = fw_dir / fw_name
  shutil.copy2(src_p, dst_bin)
  ensure_executable([dst_bin])
  _rewrite_macho_dylib_install_name(dst_bin, f'@rpath/{fw_name}.framework/{fw_name}')
  ensure_executable([dst_bin])
  eff_bid = bundle_id.strip() or f'org.applecross.nativeassets.{fw_name}'
  fw_plist = {'CFBundleDevelopmentRegion': 'en', 'CFBundleExecutable': fw_name, 'CFBundleIdentifier': eff_bid.replace('_', '-'), 'CFBundleInfoDictionaryVersion': '6.0', 'CFBundleName': fw_name, 'CFBundlePackageType': 'FMWK', 'CFBundleShortVersionString': version or '1.0.0', 'CFBundleSupportedPlatforms': ['iPhoneOS'], 'CFBundleVersion': '1', 'MinimumOSVersion': min_ios_version, 'UIDeviceFamily': [1, 2]}
  (fw_dir / 'Info.plist').write_bytes(plistlib.dumps(fw_plist, fmt=plistlib.FMT_XML, sort_keys=True))
  return fw_dir

def _ensure_dir_uri_slash(path_val):
  raw = str(path_val).strip()
  if not raw:
    return '/'
  normalized = raw.replace('\\', '/')
  stripped = normalized.rstrip('/')
  return f'{stripped}/' if stripped else '/'

def _ensure_file_no_trailing_slash(path_val):
  raw = str(path_val).strip()
  if raw in ('', '/'):
    return raw
  return raw.rstrip('/\\')

def _derive_framework_name_from_asset_id(asset_id, used_names):
  raw = asset_id.strip()
  if raw.startswith('package:'):
    raw = raw[len('package:'):]
  parts = [p for p in raw.split('/') if p]
  pkg_part = re.sub('[^A-Za-z0-9_]', '_', parts[0]) if parts else 'native_asset'
  leaf = parts[-1] if len(parts) > 1 else pkg_part
  low_leaf = leaf.lower()
  for ext in ('.dylib', '.dart', '.dll', '.so', '.a'):
    if len(leaf) > len(ext) and low_leaf.endswith(ext):
      leaf = leaf[:-len(ext)]
      break
  if leaf.startswith('lib') and len(leaf) > 3 and (len(parts) > 1) and (leaf[3:].lower() == pkg_part.lower()):
    leaf = leaf[3:]
  cand = re.sub('[^A-Za-z0-9_]', '_', leaf).strip('_') or pkg_part
  if cand.lower() in ('ffi', 'bindings', 'native', 'lib', 'src'):
    cand = f'{pkg_part}_{cand}'
  base = cand
  idx = 2
  while cand in used_names:
    cand = f'{base}_{idx}'
    idx += 1
  used_names.add(cand)
  return cand

def _prepare_ios_hook_toolchain_shims(work_dir, *, ios_sdk, clang_bin, clangxx_bin, min_ios_version):
  import shlex
  shim_dir = work_dir / 'hook-toolchain-bin'
  shim_dir.mkdir(parents=True, exist_ok=True)
  ar_bin = find_llvm_tool('llvm-ar') or which_linux_tool('ios-arm64-ar') or which_linux_tool('ar') or shutil.which('ar') or 'ar'
  ld_bin = which_linux_tool('macos-ld64') or shutil.which('macos-ld64') or find_llvm_tool('ld64.lld') or clang_bin
  strip_bin = find_llvm_tool('llvm-strip') or shutil.which('strip') or 'strip'
  ranlib_bin = find_llvm_tool('llvm-ranlib') or shutil.which('ranlib') or 'ranlib'
  c_flags = _ios_clang_base_flags(clang_bin, ios_sdk=ios_sdk, min_ios_version=min_ios_version)
  cxx_flags = _ios_clang_base_flags(clangxx_bin, ios_sdk=ios_sdk, min_ios_version=min_ios_version)
  cc_shim = shim_dir / 'apple-cross-ios-clang'
  cxx_shim = shim_dir / 'apple-cross-ios-clang++'
  if os.name != 'nt':
    c_flags_q = ' '.join((shlex.quote(x) for x in c_flags))
    cxx_flags_q = ' '.join((shlex.quote(x) for x in cxx_flags))
    cc_shim.write_text(f'#!/usr/bin/env bash\nexec {shlex.quote(clang_bin)} {c_flags_q} "$@"\n', encoding='utf-8', newline='\n')
    cxx_shim.write_text(f'#!/usr/bin/env bash\nexec {shlex.quote(clangxx_bin)} {cxx_flags_q} "$@"\n', encoding='utf-8', newline='\n')
    ensure_executable([cc_shim, cxx_shim])
    if sys.platform != 'darwin':
      sdk_str = str(ios_sdk) if ios_sdk is not None else ''
      xcrun_shim = shim_dir / 'xcrun'
      xcrun_shim.write_text(_ac_get_tpl('tpl_65') + shlex.quote(sdk_str) + '; exit 0 ;;\n  sdk_ver) echo ' + shlex.quote(min_ios_version) + f"{_ac_get_tpl('tpl_63')}{shlex.quote(str(cc_shim))} ;;\n  clang++|c++) RESOLVED={shlex.quote(str(cxx_shim))} ;;\n  ar) RESOLVED={shlex.quote(str(ar_bin))} ;;\n  ranlib) RESOLVED={shlex.quote(str(ranlib_bin))} ;;\n  strip) RESOLVED={shlex.quote(str(strip_bin))} ;;\n  ld) RESOLVED={shlex.quote(str(ld_bin))}{_ac_get_tpl('tpl_64')}", encoding='utf-8', newline='\n')
      strip_shim = shim_dir / 'strip'
      strip_shim.write_text(f'#!/usr/bin/env bash\nexec {shlex.quote(str(strip_bin))} "$@"\n', encoding='utf-8', newline='\n')
      ranlib_shim = shim_dir / 'ranlib'
      ranlib_shim.write_text(f'#!/usr/bin/env bash\nexec {shlex.quote(str(ranlib_bin))} "$@"\n', encoding='utf-8', newline='\n')
      ensure_executable([xcrun_shim, strip_shim, ranlib_shim])
    eff_cc = str(cc_shim)
    eff_cxx = str(cxx_shim)
  else:
    eff_cc = clang_bin
    eff_cxx = clangxx_bin
  return {'bin_dir': str(shim_dir), 'cc': eff_cc, 'cxx': eff_cxx, 'ar': str(ar_bin), 'ld': str(ld_bin)}

def _maybe_ensure_rust_ios_target(hook_packages):
  rustup_bin = shutil.which('rustup') or which_linux_tool('rustup')
  if not rustup_bin:
    return
  uses_rust = False
  for _pkg_name, pkg_root in hook_packages:
    hook_file = pkg_root / 'hook' / 'build.dart'
    if hook_file.is_file():
      txt = hook_file.read_text(encoding='utf-8', errors='ignore')
      if 'cargo' in txt.lower() or 'rust' in txt.lower():
        uses_rust = True
        break
    if any(pkg_root.glob('**/Cargo.toml')):
      uses_rust = True
      break
  if not uses_rust:
    return
  chk = run_cmd([rustup_bin, 'target', 'list', '--installed'], check=False, capture_output=True)
  if chk.returncode == 0 and 'aarch64-apple-ios' in chk.stdout.splitlines():
    return
  log_info(_ac_get_tpl('tpl_56'))
  run_cmd([rustup_bin, 'target', 'add', 'aarch64-apple-ios'], check=False)

def _resolve_hook_asset_file_path(raw_file, base_dir):
  val = (raw_file or '').strip()
  if not val:
    return None
  if val.lower().startswith('file://'):
    parsed = urlparse(val)
    p = Path(url2pathname(unquote(parsed.path)))
    return p.resolve()
  p = Path(val)
  if not p.is_absolute():
    p = (base_dir / p).resolve()
  return p

def _parse_hook_emitted_code_assets(output_json, *, package_name, package_root, include_for_linking=True):
  raw_items = []
  scan_keys = ('assets', 'assets_for_linking', 'assetsForLinking') if include_for_linking else ('assets',)
  for key in scan_keys:
    val = output_json.get(key)
    if isinstance(val, list):
      raw_items.extend(val)
    elif isinstance(val, dict):
      for nested in val.values():
        if isinstance(nested, list):
          raw_items.extend(nested)
  parsed_list = []
  for item in raw_items:
    if not isinstance(item, dict):
      continue
    asset_type = str(item.get('type') or '').strip()
    if asset_type and asset_type not in ('code_assets/code', 'native_code', 'native_assets_cli/native_code'):
      continue
    payload = item.get('encoding') if isinstance(item.get('encoding'), dict) else item
    raw_id = str(payload.get('id') or item.get('id') or '').strip()
    if not raw_id:
      continue
    if not raw_id.startswith('package:'):
      raw_id = f"package:{package_name}/{raw_id.lstrip('/')}"
    raw_file = str(payload.get('file') or item.get('file') or '').strip()
    lm = payload.get('link_mode') or item.get('link_mode') or {}
    if isinstance(lm, dict):
      lm_type = str(lm.get('type') or 'dynamic_loading_bundle').strip()
      lm_uri = str(lm.get('uri') or '').strip()
    else:
      lm_str = str(lm).strip().lower()
      lm_type = 'static' if lm_str == 'static' else 'dynamic_loading_bundle'
      lm_uri = ''
    if not raw_file and lm_uri and (lm_type != 'dynamic_loading_system'):
      raw_file = lm_uri
    parsed_list.append({'id': raw_id, 'package_name': package_name, 'file': _resolve_hook_asset_file_path(raw_file, package_root), 'link_mode_type': lm_type, 'system_uri': lm_uri, 'raw': item})
  return parsed_list

def format_native_assets_yaml(manifest_map):
  lines = ['format-version:', '  - 1', '  - 0', '  - 0', 'native-assets:', '  ios_arm64:']
  for asset_id in sorted(manifest_map.keys()):
    target = list(manifest_map[asset_id])
    escaped_id = json.dumps(asset_id)
    lines.append(f'    {escaped_id}:')
    for elem in target:
      lines.append(f'      - {json.dumps(str(elem))}')
  lines.append('')
  return '\n'.join(lines)

def run_dart_native_assets_build_hooks(tools, *, project_dir, work_dir, frameworks_out_dir, build_mode='release', bundle_id='', version='1.0.0', min_ios_version='16.0', ios_sdk=None, clang_bin='', clangxx_bin=''):
  proj = project_dir.resolve()
  hook_pkgs = discover_native_asset_hook_packages(proj)
  if not hook_pkgs:
    return NativeAssetsBuildResult(assets=(), embedded_frameworks=(), force_load_archives=(), native_assets_yaml=None, manifest_json={})
  _maybe_ensure_rust_ios_target(hook_pkgs)
  clang = clang_bin.strip() or _find_ios_clang(cxx=False)
  clangxx = clangxx_bin.strip() or _find_ios_clang(cxx=True)
  shims = _prepare_ios_hook_toolchain_shims(work_dir, ios_sdk=ios_sdk, clang_bin=clang, clangxx_bin=clangxx, min_ios_version=min_ios_version)
  hook_env = dict(os.environ)
  hook_env['PATH'] = f"{shims['bin_dir']}{os.pathsep}{hook_env.get('PATH', '')}"
  if ios_sdk is not None and ios_sdk.is_dir():
    hook_env['SDKROOT'] = str(ios_sdk)
    hook_env['IPHONEOS_SDKROOT'] = str(ios_sdk)
  hook_env['IPHONEOS_DEPLOYMENT_TARGET'] = min_ios_version
  hook_env['CC_aarch64_apple_ios'] = shims['cc']
  hook_env['CXX_aarch64_apple_ios'] = shims['cxx']
  hook_env['AR_aarch64_apple_ios'] = shims['ar']
  hook_env['CARGO_TARGET_AARCH64_APPLE_IOS_LINKER'] = shims['cc']
  if '-C target-cpu=native' in hook_env.get('RUSTFLAGS', ''):
    hook_env['RUSTFLAGS'] = hook_env['RUSTFLAGS'].replace('-C target-cpu=native', '').strip()
  pkg_cfg = _find_dart_package_config(proj)
  ios_target_major = _parse_ios_version_tuple(min_ios_version)[0]
  mode = (build_mode or 'release').strip().lower()
  hooks_root = work_dir / 'dart_native_assets'
  shared_root = hooks_root / 'shared'
  shared_root.mkdir(parents=True, exist_ok=True)
  dep_encoded_assets = {}
  collected_raw_assets = []
  for pkg_name, pkg_root in hook_pkgs:
    hook_script = pkg_root / 'hook' / 'build.dart'
    link_script = pkg_root / 'hook' / 'link.dart'
    has_link_hook = link_script.is_file() and mode in ('release', 'profile')
    pkg_out_dir = hooks_root / 'build' / pkg_name
    pkg_shared_dir = shared_root / pkg_name
    pkg_out_dir.mkdir(parents=True, exist_ok=True)
    pkg_shared_dir.mkdir(parents=True, exist_ok=True)
    out_file = pkg_out_dir / 'output.json'
    code_assets_ext = {'target_os': 'ios', 'target_architecture': 'arm64', 'link_mode_preference': 'dynamic', 'ios': {'target_sdk': 'iphoneos', 'target_version': ios_target_major}, 'c_compiler': {'ar': shims['ar'], 'cc': shims['cc'], 'ld': shims['ld']}}
    build_input = {'assets': dict(dep_encoded_assets), 'config': {'build_asset_types': ['code_assets/code', 'native_code'], 'linking_enabled': bool(has_link_hook), 'extensions': {'code_assets': code_assets_ext}}, 'out_dir': _ensure_dir_uri_slash(pkg_out_dir), 'out_dir_shared': _ensure_dir_uri_slash(pkg_shared_dir), 'out_file': _ensure_file_no_trailing_slash(out_file), 'package_name': pkg_name, 'package_root': _ensure_dir_uri_slash(pkg_root), 'user_defines': {}, 'version': '1.9.0', 'build_mode': 'release' if mode in ('release', 'profile') else 'debug', 'dry_run': False, 'target_os': 'ios', 'target_architecture': 'arm64', 'target_ios_sdk': 'iphoneos', 'target_ios_version': ios_target_major, 'link_mode_preference': 'dynamic', 'supported_asset_types': ['code_assets/code', 'native_code'], 'c_compiler': code_assets_ext['c_compiler']}
    input_path = pkg_out_dir / 'input.json'
    input_path.write_text(json.dumps(build_input, indent=2) + '\n', encoding='utf-8')
    dart_cmd = [str(tools.dart_bin)]
    if pkg_cfg is not None and pkg_cfg.is_file():
      dart_cmd.append(f'--packages={pkg_cfg}')
    dart_cmd.extend([str(hook_script), f'--config={input_path}'])
    log_info(f'Running Dart Native Assets hook/build.dart for package `{pkg_name}` (ios-arm64)...')
    run_cmd(dart_cmd, cwd=pkg_root, env=hook_env)
    actual_out = out_file if out_file.is_file() else pkg_out_dir / 'build_output.json'
    if not actual_out.is_file():
      raise FlutterIosBuildError(f'Dart Native Assets hook {hook_script} did not emit {out_file}')
    out_data = json.loads(actual_out.read_text(encoding='utf-8'))
    status = str(out_data.get('status') or 'success').strip().lower()
    if status not in ('', 'success', 'ok'):
      raise FlutterIosBuildError(f'Dart Native Assets hook {hook_script} reported failure: {out_data}')
    if has_link_hook:
      link_dir = hooks_root / 'link' / pkg_name
      link_dir.mkdir(parents=True, exist_ok=True)
      link_out_file = link_dir / 'output.json'
      for_linking = (out_data.get('assets_for_linking', {}).get(pkg_name) if isinstance(out_data.get('assets_for_linking'), dict) else out_data.get('assetsForLinking', {}).get(pkg_name) if isinstance(out_data.get('assetsForLinking'), dict) else []) or []
      link_input = dict(build_input)
      link_input['assets'] = for_linking
      link_input['out_dir'] = _ensure_dir_uri_slash(link_dir)
      link_input['out_file'] = _ensure_file_no_trailing_slash(link_out_file)
      link_in_path = link_dir / 'input.json'
      link_in_path.write_text(json.dumps(link_input, indent=2) + '\n', encoding='utf-8')
      link_cmd = [str(tools.dart_bin)]
      if pkg_cfg is not None and pkg_cfg.is_file():
        link_cmd.append(f'--packages={pkg_cfg}')
      link_cmd.extend([str(link_script), f'--config={link_in_path}'])
      run_cmd(link_cmd, cwd=pkg_root, env=hook_env)
      if link_out_file.is_file():
        link_data = json.loads(link_out_file.read_text(encoding='utf-8'))
        collected_raw_assets.extend(_parse_hook_emitted_code_assets(link_data, package_name=pkg_name, package_root=pkg_root))
    emitted = _parse_hook_emitted_code_assets(out_data, package_name=pkg_name, package_root=pkg_root, include_for_linking=not has_link_hook)
    collected_raw_assets.extend(emitted)
    if isinstance(out_data.get('assets'), list):
      dep_encoded_assets[pkg_name] = list(out_data['assets'])
  if not collected_raw_assets:
    return NativeAssetsBuildResult(assets=(), embedded_frameworks=(), force_load_archives=(), native_assets_yaml=None, manifest_json={})
  frameworks_out_dir.mkdir(parents=True, exist_ok=True)
  used_fw_names = {'Flutter', 'App'}
  built_items = []
  embedded_fws = []
  force_loads = []
  file_to_fw = {}
  manifest_entries = {}
  for entry in collected_raw_assets:
    aid = str(entry['id'])
    pname = str(entry['package_name'])
    lm_type = str(entry['link_mode_type'])
    src_file = entry['file']
    sys_uri = str(entry['system_uri'] or '')
    if lm_type == 'dynamic_loading_process':
      rt_target = ('process',)
      built_items.append(NativeCodeAssetItem(asset_id=aid, package_name=pname, link_mode_type=lm_type, runtime_target=rt_target))
      manifest_entries[aid] = rt_target
      continue
    if lm_type == 'dynamic_loading_executable':
      rt_target = ('executable',)
      built_items.append(NativeCodeAssetItem(asset_id=aid, package_name=pname, link_mode_type=lm_type, source_file=src_file, runtime_target=rt_target))
      if src_file is not None and src_file.is_file() and (src_file.suffix.lower() == '.a'):
        force_loads.append(src_file)
      manifest_entries[aid] = rt_target
      continue
    if lm_type == 'dynamic_loading_system':
      clean_sys = sys_uri
      if clean_sys.lower().startswith('file://'):
        clean_sys = url2pathname(unquote(urlparse(clean_sys).path))
      rt_target = ('system', clean_sys or sys_uri)
      built_items.append(NativeCodeAssetItem(asset_id=aid, package_name=pname, link_mode_type=lm_type, runtime_target=rt_target))
      manifest_entries[aid] = rt_target
      continue
    if src_file is None or not src_file.is_file():
      raise FlutterIosBuildError(f'Dart Native Assets CodeAsset {aid!r} file does not exist: {src_file}')
    if src_file in file_to_fw:
      fw_name, fw_dir = file_to_fw[src_file]
    else:
      fw_name = _derive_framework_name_from_asset_id(aid, used_fw_names)
      is_static = lm_type == 'static' or src_file.suffix.lower() == '.a' or src_file.read_bytes()[:8] == b'!<arch>\n'
      if is_static:
        force_loads.append(src_file)
        fw_dir = build_cargokit_dylib_framework(src_file, framework_name=fw_name, output_dir=frameworks_out_dir, bundle_id=f'{bundle_id}.{fw_name}' if bundle_id else f'org.applecross.nativeassets.{fw_name}', version=version, min_ios_version=min_ios_version, ios_sdk=ios_sdk, clang_bin=clang)
      else:
        fw_dir = wrap_dylib_into_ios_framework(src_file, framework_name=fw_name, output_dir=frameworks_out_dir, bundle_id=f'{bundle_id}.{fw_name}' if bundle_id else f'org.applecross.nativeassets.{fw_name}', version=version, min_ios_version=min_ios_version)
      file_to_fw[src_file] = (fw_name, fw_dir)
      embedded_fws.append(fw_dir)
    rt_target = ('absolute', f'@rpath/{fw_name}.framework/{fw_name}')
    manifest_entries[aid] = rt_target
    built_items.append(NativeCodeAssetItem(asset_id=aid, package_name=pname, link_mode_type=lm_type, source_file=src_file, framework_name=fw_name, framework_dir=fw_dir, runtime_target=rt_target))
  yaml_path = work_dir / 'native_assets.yaml'
  yaml_path.write_text(format_native_assets_yaml(manifest_entries), encoding='utf-8', newline='\n')
  manifest_json = {'format-version': [1, 0, 0], 'native-assets': {'ios_arm64': {k: list(v) for k, v in sorted(manifest_entries.items())}}}
  log_info(f'Packaged {len(built_items)} Dart Native Assets CodeAsset(s) into {len(embedded_fws)} embedded iOS framework(s).')
  return NativeAssetsBuildResult(assets=tuple(built_items), embedded_frameworks=tuple(embedded_fws), force_load_archives=tuple(dict.fromkeys(force_loads)), native_assets_yaml=yaml_path, manifest_json=manifest_json)
_STANDARD_IOS_FRAMEWORKS = frozenset({'AVFoundation', 'AVKit', 'Accelerate', 'ActivityKit', 'AudioToolbox', 'AuthenticationServices', 'BackgroundTasks', 'CFNetwork', 'Charts', 'Combine', 'Contacts', 'CoreAnimation', 'CoreAudio', 'CoreBluetooth', 'CoreData', 'CoreFoundation', 'CoreGraphics', 'CoreHaptics', 'CoreImage', 'CoreLocation', 'CoreMedia', 'CoreML', 'CoreMotion', 'CoreServices', 'CoreTelephony', 'CoreText', 'CoreVideo', 'CryptoKit', 'DeviceCheck', 'EventKit', 'FileProvider', 'Foundation', 'GameController', 'GameplayKit', 'HealthKit', 'ImageIO', 'Intents', 'JavaScriptCore', 'LinkPresentation', 'LocalAuthentication', 'MapKit', 'MediaPlayer', 'MessageUI', 'Metal', 'MetalKit', 'MetalPerformanceShaders', 'MetricKit', 'NaturalLanguage', 'Network', 'NetworkExtension', 'NotificationCenter', 'OSLog', 'Observation', 'PDFKit', 'PassKit', 'PencilKit', 'Photos', 'PhotosUI', 'PushKit', 'QuartzCore', 'QuickLook', 'ReplayKit', 'SafariServices', 'SceneKit', 'Security', 'SensorKit', 'Social', 'SoundAnalysis', 'Speech', 'SpriteKit', 'StoreKit', 'SwiftData', 'SwiftUI', 'SystemConfiguration', 'TipKit', 'UIKit', 'UniformTypeIdentifiers', 'UserNotifications', 'VideoToolbox', 'Vision', 'VisionKit', 'WatchConnectivity', 'WebKit', 'WidgetKit'})

def ensure_ios_sdk_backgroundtasks_tbd(ios_sdk):
  if ios_sdk is None or not ios_sdk.is_dir():
    return
  try:
    from src.synthesize_ios_sdk import _patch_ios_backgroundtasks_tbd
    _patch_ios_backgroundtasks_tbd(ios_sdk, llvm_sys='ios')
  except OSError:
    pass

def _infer_project_min_ios_version(project_dir, requested_min_ios='16.0'):
  best_str = (requested_min_ios or '16.0').strip() or '16.0'
  best_ver = _parse_ios_version_tuple(best_str)
  pbxproj = project_dir / 'ios' / 'Runner.xcodeproj' / 'project.pbxproj'
  if pbxproj.is_file():
    pbx_txt = pbxproj.read_text(encoding='utf-8', errors='replace')
    for m in re.finditer('IPHONEOS_DEPLOYMENT_TARGET\\s*=\\s*"?([0-9]+(?:\\.[0-9]+)?)"?\\s*;', pbx_txt):
      cand_s = m.group(1).strip()
      cand_t = _parse_ios_version_tuple(cand_s)
      if cand_t > best_ver:
        best_ver = cand_t
        best_str = cand_s
  podfile = project_dir / 'ios' / 'Podfile'
  if podfile.is_file():
    pod_txt = podfile.read_text(encoding='utf-8', errors='replace')
    m_pod = re.search('(?m)^\\s*platform\\s*:ios\\s*,\\s*[\'"]([0-9]+(?:\\.[0-9]+)?)[\'"]', pod_txt)
    if m_pod:
      cand_s = m_pod.group(1).strip()
      cand_t = _parse_ios_version_tuple(cand_s)
      if cand_t > best_ver:
        best_ver = cand_t
        best_str = cand_s
  return best_str

def _discover_runner_sources_recursive(project_dir, runner_dir):
  skip_dir_names = {'.git', '.svn', '.symlinks', '.build', 'build', 'deriveddata', 'pods', 'ephemeral', 'flutter', 'runner.xcodeproj', 'runner.xcworkspace', 'runnertests', 'runneruitests'}
  skip_dir_suffixes = ('.xcassets', '.lproj', '.bundle', '.framework', '.xcframework', '.storyboardc', '.xcstrings')
  c_sources = []
  swift_sources = []
  inc_dirs = [runner_dir.resolve()]
  seen_files = set()
  for root_str, dirnames, filenames in os.walk(runner_dir, followlinks=False):
    dirnames[:] = sorted((d for d in dirnames if not d.startswith('.') and d.lower() not in skip_dir_names and (not d.lower().endswith(skip_dir_suffixes)) and (not d.lower().endswith('tests'))))
    cur_dir = Path(root_str)
    for fname in sorted(filenames):
      if fname.startswith('.') or fname.lower() in ('generatedpluginregistrant.m', 'generatedpluginregistrant.mm', 'generatedpluginregistrant.h'):
        continue
      fp = (cur_dir / fname).resolve()
      suf = fp.suffix.lower()
      if suf in ('.h', '.hpp'):
        if fp.parent not in inc_dirs:
          inc_dirs.append(fp.parent)
      elif suf in ('.m', '.mm', '.c', '.cc', '.cpp') and fp not in seen_files:
        seen_files.add(fp)
        c_sources.append(fp)
      elif suf == '.swift' and fp not in seen_files:
        seen_files.add(fp)
        swift_sources.append(fp)
  pbxproj = project_dir / 'ios' / 'Runner.xcodeproj' / 'project.pbxproj'
  if pbxproj.is_file():
    ios_root = project_dir / 'ios'
    pbx_txt = pbxproj.read_text(encoding='utf-8', errors='replace')
    for m in re.finditer('path\\s*=\\s*"?([^";\\n]+\\.(?:swift|m|mm|c|cc|cpp|h|hpp))"?\\s*;', pbx_txt):
      rel_p = m.group(1).strip()
      if '$' in rel_p or 'Pods/' in rel_p or 'Flutter/' in rel_p or ('Tests/' in rel_p) or (Path(rel_p).name.lower() in ('generatedpluginregistrant.m', 'generatedpluginregistrant.mm', 'generatedpluginregistrant.h')):
        continue
      for base_cand in (ios_root, runner_dir):
        cand = (base_cand / rel_p).resolve()
        if cand.is_file() and project_dir.resolve() in cand.parents:
          suf = cand.suffix.lower()
          if suf in ('.h', '.hpp'):
            if cand.parent not in inc_dirs:
              inc_dirs.append(cand.parent)
          elif cand not in seen_files:
            seen_files.add(cand)
            if suf == '.swift':
              swift_sources.append(cand)
            else:
              c_sources.append(cand)
          break
  if swift_sources and any((p.stem.lower() == 'main' for p in c_sources)):
    swift_has_entry = False
    entry_re = re.compile('(?m)^\\s*@(?:main|UIApplicationMain)\\b')
    for sw_p in swift_sources:
      try:
        if entry_re.search(sw_p.read_text(encoding='utf-8', errors='ignore')):
          swift_has_entry = True
          break
      except OSError:
        pass
    if swift_has_entry:
      c_sources = [p for p in c_sources if p.stem.lower() != 'main']
  return (c_sources, swift_sources, inc_dirs)

def _scan_swift_imported_frameworks(swift_files, *, ios_sdk, excluded_modules):
  import_re = re.compile(_ac_get_tpl('tpl_57'))
  sdk_fw_root = ios_sdk / 'System' / 'Library' / 'Frameworks' if ios_sdk is not None and ios_sdk.is_dir() else None
  found = []
  skip = {'Swift', 'Darwin', 'Dispatch', 'ObjectiveC', '_Concurrency', 'Flutter', 'App'} | excluded_modules
  for sf in swift_files:
    try:
      txt = sf.read_text(encoding='utf-8', errors='ignore')
    except OSError:
      continue
    for m in import_re.finditer(txt):
      mod = m.group(1).strip()
      if mod in skip or mod in found:
        continue
      if sdk_fw_root is not None and sdk_fw_root.is_dir():
        if (sdk_fw_root / f'{mod}.framework').is_dir():
          found.append(mod)
      elif mod in _STANDARD_IOS_FRAMEWORKS:
        found.append(mod)
  return found

def _scan_objc_imported_frameworks(c_and_hdr_files, *, ios_sdk, excluded_modules):
  sdk_fw_root = ios_sdk / 'System' / 'Library' / 'Frameworks' if ios_sdk is not None and ios_sdk.is_dir() else None
  found = []
  skip = {'Flutter', 'App'} | excluded_modules
  for cf in c_and_hdr_files:
    try:
      txt = cf.read_text(encoding='utf-8', errors='ignore')
    except OSError:
      continue
    for m in re.finditer('(?m)^\\s*#(?:import|include)\\s*<([A-Za-z0-9_]+)/', txt):
      mod = m.group(1).strip()
      if mod in skip or mod in found:
        continue
      if sdk_fw_root is not None and sdk_fw_root.is_dir():
        if (sdk_fw_root / f'{mod}.framework').is_dir():
          found.append(mod)
      elif mod in _STANDARD_IOS_FRAMEWORKS:
        found.append(mod)
  return found

def _discover_runner_entitlements(project_dir, runner_dir, build_mode):
  pbxproj = project_dir / 'ios' / 'Runner.xcodeproj' / 'project.pbxproj'
  ios_dir = project_dir / 'ios'
  if pbxproj.is_file():
    pbx_txt = pbxproj.read_text(encoding='utf-8', errors='replace')
    for m in re.finditer('CODE_SIGN_ENTITLEMENTS\\s*=\\s*"?([^";\\n]+\\.entitlements)"?\\s*;', pbx_txt):
      rel = m.group(1).strip()
      if '$' in rel:
        continue
      for base in (ios_dir, runner_dir):
        cand = (base / rel).resolve()
        if cand.is_file():
          return str(cand)
  names = ('RunnerRelease.entitlements', 'Runner.entitlements') if build_mode != 'debug' else ('RunnerProfile.entitlements', 'RunnerDebug.entitlements', 'Runner.entitlements')
  for name in names:
    cand = runner_dir / name
    if cand.is_file():
      return str(cand.resolve())
  return ''

def build_flutter_ios(*, project_dir='.', flutter_sdk='', build_mode='release', target='lib/main.dart', app_name='', bundle_id='', version='', short_version='', min_ios_version='16.0', icon_path='', ios_gen_snapshot='', gen_snapshot_url='', gen_snapshot_sha256='', gen_snapshot_repo=DEFAULT_GEN_SNAPSHOT_REPO, flutter_storage_base_url='', tool_cache_dir='', dart_defines=(), tree_shake_icons=True, strip_symbols=True, codesign_identity='adhoc', p12_file='', p12_base64='', p12_password='', windows_cert_thumbprint='', mobileprovision_file='', mobileprovision_base64='', entitlements_path='', output_dir='dist-flutter-ios', ipa_out='', check_linkage=True, enable_native_assets=True, auto_build_gen_snapshot='auto', work_dir=None):
  proj = Path(os.path.abspath(str(project_dir)))
  if not proj.is_dir():
    raise FileNotFoundError(f'Flutter project directory not found: {proj}')
  mode = (build_mode or 'release').strip().lower()
  if mode not in _BUILD_MODE_BUCKETS:
    raise ValueError(f'Unsupported Flutter build-mode: {build_mode!r}')
  wd = work_dir or get_work_dir(prefix='flutter-ios-', register_scrub=True)
  sdk_root = locate_flutter_sdk(flutter_sdk)
  tools = locate_flutter_host_tools(sdk_root, build_mode=mode)
  meta = _infer_runner_metadata(proj, app_name=app_name, bundle_id=bundle_id, version=version, short_version=short_version)
  eff_min_ios = _infer_project_min_ios_version(proj, min_ios_version)
  if eff_min_ios != min_ios_version:
    log_info(f'Auto-upgraded iOS deployment target from {min_ios_version} to {eff_min_ios} (from Xcode project config).')
  ios_sdk_env = os.environ.get('IPHONEOS_SDKROOT', '').strip() or os.environ.get('SDKROOT', '').strip()
  ios_sdk = Path(ios_sdk_env) if ios_sdk_env and Path(ios_sdk_env).is_dir() else None
  ensure_ios_sdk_backgroundtasks_tbd(ios_sdk)
  flutter_xcfw = fetch_flutter_xcframework(tools.engine_version, build_mode=mode, cache_dir=tool_cache_dir or None, mirror_base=flutter_storage_base_url)
  flutter_slice = resolve_xcframework_slice(flutter_xcfw, platform='ios', arch='arm64', simulator=False)
  fw_stage = wd / 'frameworks'
  fw_stage.mkdir(parents=True, exist_ok=True)
  clang = _find_ios_clang(cxx=False)
  clangxx = _find_ios_clang(cxx=True)
  if enable_native_assets:
    native_assets_res = run_dart_native_assets_build_hooks(tools, project_dir=proj, work_dir=wd, frameworks_out_dir=fw_stage, build_mode=mode, bundle_id=meta['bundle_id'], version=meta['short_version'], min_ios_version=eff_min_ios, ios_sdk=ios_sdk, clang_bin=clang, clangxx_bin=clangxx)
  else:
    native_assets_res = NativeAssetsBuildResult(assets=(), embedded_frameworks=(), force_load_archives=(), native_assets_yaml=None, manifest_json={})
  entry_path = (proj / target).resolve()
  if not entry_path.is_file():
    raise FileNotFoundError(f'Flutter entry Dart target not found: {entry_path}')
  dill_path = wd / 'app.dill'
  registrant_res = prepare_dart_plugin_registrant(project_dir=proj, entry_dart=entry_path, wrap_entrypoint=True)
  compile_kernel_dill(tools, project_dir=proj, entry_dart=registrant_res.effective_entry_dart, output_dill=dill_path, build_mode=mode, dart_defines=dart_defines, dart_plugin_registrant=registrant_res.registrant_path, auto_dart_plugin_registrant=False, native_assets_yaml=native_assets_res.native_assets_yaml)
  assets_dir = wd / 'flutter_assets'
  build_flutter_assets(proj, assets_dir, tools=tools, tree_shake_icons=tree_shake_icons, native_assets_manifest=native_assets_res.manifest_json)
  if mode in ('release', 'profile'):
    runner = resolve_ios_gen_snapshot(tools.engine_version, explicit_path=ios_gen_snapshot, gen_snapshot_url=gen_snapshot_url, gen_snapshot_sha256=gen_snapshot_sha256, companion_repo=gen_snapshot_repo, tool_cache_dir=tool_cache_dir or None, flutter_engine_cache_dir=flutter_xcfw.parent, build_mode=mode, auto_build_gen_snapshot=auto_build_gen_snapshot, flutter_sdk=sdk_root)
    app_fw = compile_aot_app_framework(dill_path=dill_path, flutter_assets_dir=assets_dir, output_dir=fw_stage, gen_snapshot=runner, bundle_id=meta['bundle_id'], version=meta['short_version'], min_ios_version=eff_min_ios, ios_sdk=ios_sdk)
  else:
    vm_snap = flutter_xcfw.parent / 'vm_snapshot_data'
    iso_snap = flutter_xcfw.parent / 'isolate_snapshot_data'
    app_fw = build_debug_jit_app_framework(dill_path=dill_path, flutter_assets_dir=assets_dir, output_dir=fw_stage, bundle_id=meta['bundle_id'], version=meta['short_version'], min_ios_version=eff_min_ios, ios_sdk=ios_sdk, vm_snapshot_data=vm_snap if vm_snap.is_file() else None, isolate_snapshot_data=iso_snap if iso_snap.is_file() else None)
  runner_dir = proj / 'ios' / 'Runner'
  if not runner_dir.is_dir():
    raise FlutterIosBuildError(f'Upstream Flutter ios/Runner directory not found: {runner_dir}')
  gen_dir = wd / 'generated'
  gen_dir.mkdir(parents=True, exist_ok=True)
  res_stage = wd / 'resources'
  res_stage.mkdir(parents=True, exist_ok=True)
  generated_asset_swift_files = []
  for xcassets in sorted((p for p in runner_dir.rglob('*.xcassets') if p.is_dir())):
    from src.xcassets_compiler import compile_xcassets
    xc_res = compile_xcassets(xcassets, res_stage, platform='ios', codegen_dir=gen_dir)
    gen_sw = str(xc_res.get('generated_swift_path') or '').strip()
    if gen_sw and Path(gen_sw).is_file():
      generated_asset_swift_files.append(Path(gen_sw).resolve())
  for xcstrings in sorted((p for p in runner_dir.rglob('*.xcstrings') if p.is_file())):
    from src.xcassets_compiler import compile_xcstrings
    compile_xcstrings(xcstrings, res_stage)
  for lproj in sorted((p for p in runner_dir.glob('*.lproj') if p.is_dir())):
    dst_lproj = res_stage / lproj.name
    dst_lproj.mkdir(parents=True, exist_ok=True)
    for item in sorted(lproj.iterdir()):
      if item.is_file() and item.suffix.lower() not in ('.storyboard', '.xib'):
        shutil.copy2(item, dst_lproj / item.name)
  for ib_file in sorted((p for p in runner_dir.rglob('*') if p.is_file() and p.suffix.lower() in ('.storyboard', '.xib'))):
    from src.apple_asset_compilers import compile_ib_asset
    ib_out = res_stage / ib_file.parent.name if ib_file.parent.name.endswith('.lproj') else res_stage
    ib_out.mkdir(parents=True, exist_ok=True)
    compile_ib_asset(ib_file, ib_out, module_name=meta['app_name'], platform='ios')
    if ib_out != res_stage:
      compile_ib_asset(ib_file, res_stage, module_name=meta['app_name'], platform='ios')
  plugins = discover_flutter_plugins(proj)
  _reg_h, reg_m = generate_plugin_registrant_m(plugins, gen_dir)
  obj_dir = wd / 'obj'
  obj_dir.mkdir(parents=True, exist_ok=True)
  swift_mod_dir = wd / 'swift-modules'
  swift_mod_dir.mkdir(parents=True, exist_ok=True)
  clang_mod_dir = wd / 'clang-modules'
  clang_mod_dir.mkdir(parents=True, exist_ok=True)
  base_flags = _ios_clang_base_flags(clang, ios_sdk=ios_sdk, min_ios_version=eff_min_ios)
  cxx_base_flags = _ios_clang_base_flags(clangxx, ios_sdk=ios_sdk, min_ios_version=eff_min_ios)
  compiled_objs = []
  spm_static_archives = []
  force_load_libs = list(native_assets_res.force_load_archives)
  plugin_frameworks = ['UIKit', 'Foundation', 'CoreGraphics', 'QuartzCore', 'Metal']
  for na_fw in native_assets_res.embedded_frameworks:
    if na_fw.stem not in plugin_frameworks:
      plugin_frameworks.append(na_fw.stem)
  plugin_weak_frameworks = []
  plugin_libraries = []
  extra_fw_dirs = [flutter_slice.slice_dir, fw_stage]
  swift_inc_dirs = [gen_dir, swift_mod_dir]
  clang_inc_dirs = [gen_dir, clang_mod_dir, swift_mod_dir]
  spm_inc_dirs = []
  spm_modulemaps = []
  embed_fw_paths = [flutter_slice.library_path, app_fw, *native_assets_res.embedded_frameworks]
  plugin_module_names = set()
  has_swift_units = False
  swiftc_bin = None

  def _require_ios_swiftc():
    nonlocal swiftc_bin
    if swiftc_bin is not None:
      return swiftc_bin
    found = which_linux_tool('ios-arm64-swiftc') or shutil.which('ios-arm64-swiftc')
    if not found and sys.platform == 'darwin':
      found = shutil.which('swiftc')
    if not found:
      raise FlutterIosBuildError(_ac_get_tpl('tpl_61'))
    swiftc_bin = found
    return found

  def _swiftc_target_flags(sw_exe):
    flags = ['-target', f'arm64-apple-ios{eff_min_ios}']
    if Path(sw_exe).stem == 'swiftc' and ios_sdk is not None and ios_sdk.is_dir():
      flags.extend(['-sdk', str(ios_sdk)])
    return flags

  def _run_maybe_spilled(cmd_args, prefix):
    from src.host_adapter import maybe_spill_response_file
    spilled, rsp = maybe_spill_response_file(cmd_args, rsp_dir=wd, prefix=prefix)
    try:
      run_cmd(spilled)
    finally:
      if rsp is not None:
        rsp.unlink(missing_ok=True)

  def _stage_plugin_clang_module(pmod_name, public_hdrs, swift_objc_hdr=None):
    pmod_map_dir = clang_mod_dir / pmod_name
    pmod_map_dir.mkdir(parents=True, exist_ok=True)
    umbrella_imports = []
    seen_hdrs = set()
    for ph in public_hdrs:
      if ph.is_file() and ph.name not in seen_hdrs:
        shutil.copy2(ph, pmod_map_dir / ph.name)
        seen_hdrs.add(ph.name)
        umbrella_imports.append(f'#import "{ph.name}"\n')
    if swift_objc_hdr is not None and swift_objc_hdr.is_file():
      swift_hdr_name = f'{pmod_name}-Swift.h'
      shutil.copy2(swift_objc_hdr, pmod_map_dir / swift_hdr_name)
      if swift_hdr_name not in seen_hdrs:
        umbrella_imports.append(f'#import "{swift_hdr_name}"\n')
    if not umbrella_imports:
      return
    umbrella_name = f'{pmod_name}_umbrella.h'
    (pmod_map_dir / umbrella_name).write_text(''.join(umbrella_imports), encoding='utf-8', newline='\n')
    (pmod_map_dir / 'module.modulemap').write_text(f'module {pmod_name} {{\n  header "{umbrella_name}"\n  export *\n}}\n', encoding='utf-8', newline='\n')
  if any((p.swift_package_path is not None for p in plugins)):
    from src.swiftpm_dep_builder import build_flutter_plugin_remote_swiftpm_dependencies, extract_remote_swiftpm_products_from_package_swift
    if any((extract_remote_swiftpm_products_from_package_swift(p.swift_package_path) for p in plugins)):
      _require_ios_swiftc()
      has_swift_units = True
      spm_art = build_flutter_plugin_remote_swiftpm_dependencies(plugins=plugins, project_root=proj, deployment_target=eff_min_ios, build_mode=mode, work_dir=wd, module_dir=swift_mod_dir)
      for ar_p in spm_art.static_archives:
        if ar_p not in spm_static_archives:
          spm_static_archives.append(ar_p)
      for dfw in spm_art.dynamic_frameworks:
        if dfw not in embed_fw_paths:
          embed_fw_paths.append(dfw)
      for inc_p in spm_art.include_dirs:
        if inc_p not in spm_inc_dirs:
          spm_inc_dirs.append(inc_p)
      for mm_p in spm_art.modulemap_files:
        if mm_p not in spm_modulemaps:
          spm_modulemaps.append(mm_p)
      for fd_p in spm_art.framework_search_dirs:
        if fd_p not in extra_fw_dirs:
          extra_fw_dirs.append(fd_p)
      for fw_n in spm_art.linked_frameworks:
        if fw_n not in plugin_frameworks:
          plugin_frameworks.append(fw_n)
      for lb_n in spm_art.linked_libraries:
        if lb_n not in plugin_libraries:
          plugin_libraries.append(lb_n)
      for rbun in spm_art.resource_bundles:
        if rbun.is_dir():
          shutil.copytree(rbun, res_stage / rbun.name, symlinks=False, dirs_exist_ok=True)
  for plugin in plugins:
    if plugin.kind == 'cargokit':
      static_a = compile_cargokit_rust_crate(plugin, target_dir=wd / 'cargo-target' / plugin.name, release=mode != 'debug')
      force_load_libs.append(static_a)
      cargokit_fw_name = (plugin.rust_lib_name or plugin.rust_crate_name or plugin.name).replace('-', '_')
      cargokit_fw = build_cargokit_dylib_framework(static_a, framework_name=cargokit_fw_name, output_dir=fw_stage, bundle_id=f"{meta['bundle_id']}.{cargokit_fw_name}", version=meta['short_version'], min_ios_version=eff_min_ios, ios_sdk=ios_sdk, clang_bin=clang)
      embed_fw_paths.append(cargokit_fw)
      continue
    pmod = re.sub('[^A-Za-z0-9_]', '_', plugin.module_name or plugin.name)
    plugin_module_names.add(pmod)
    for rp in plugin.resource_paths:
      if rp.is_file() and rp.suffix.lower() in ('.storyboard', '.xib'):
        from src.apple_asset_compilers import compile_ib_asset
        rp_out = res_stage / rp.parent.name if rp.parent.name.endswith('.lproj') else res_stage
        rp_out.mkdir(parents=True, exist_ok=True)
        compile_ib_asset(rp, rp_out, module_name=pmod, platform='ios')
    for fw in plugin.frameworks:
      if fw not in plugin_frameworks:
        plugin_frameworks.append(fw)
    for wfw in plugin.weak_frameworks:
      if wfw not in plugin_weak_frameworks:
        plugin_weak_frameworks.append(wfw)
    for lib in plugin.libraries:
      if lib not in plugin_libraries:
        plugin_libraries.append(lib)
    for inc in plugin.include_dirs:
      if inc not in clang_inc_dirs:
        clang_inc_dirs.append(inc)
    for vfw in plugin.vendored_frameworks:
      if vfw.suffix.lower() == '.xcframework':
        sl = resolve_xcframework_slice(vfw, platform='ios', arch='arm64', simulator=False)
        extra_fw_dirs.append(sl.slice_dir)
        embed_fw_paths.append(sl.library_path)
      elif vfw.suffix.lower() == '.framework':
        extra_fw_dirs.append(vfw.parent)
        embed_fw_paths.append(vfw)
    plugin_c_files = [s for s in plugin.source_files if s.suffix.lower() != '.swift']
    plugin_swift_files = [s for s in plugin.source_files if s.suffix.lower() == '.swift']
    for auto_c_fw in _scan_objc_imported_frameworks([*plugin_c_files, *plugin.public_headers], ios_sdk=ios_sdk, excluded_modules=plugin_module_names):
      if auto_c_fw not in plugin_frameworks:
        plugin_frameworks.append(auto_c_fw)
    pmod_objc_hdr = None
    if plugin_swift_files:
      sw_exe = _require_ios_swiftc()
      has_swift_units = True
      for auto_fw in _scan_swift_imported_frameworks(plugin_swift_files, ios_sdk=ios_sdk, excluded_modules=plugin_module_names):
        if auto_fw not in plugin_frameworks:
          plugin_frameworks.append(auto_fw)
      pmod_o = obj_dir / f'plugin_swift_{pmod}.o'
      pmod_swiftmod = swift_mod_dir / f'{pmod}.swiftmodule'
      pmod_objc_hdr = swift_mod_dir / f'{pmod}-Swift.h'
      pmod_cmd = [sw_exe, *_swiftc_target_flags(sw_exe), '-parse-as-library', '-whole-module-optimization', '-module-name', pmod, '-emit-module', '-emit-module-path', str(pmod_swiftmod), '-emit-objc-header', '-emit-objc-header-path', str(pmod_objc_hdr), '-emit-object', *[f'-F{d}' for d in dict.fromkeys(extra_fw_dirs)], f'-I{swift_mod_dir}', *[f'-I{d}' for d in spm_inc_dirs], *[arg for inc_d in spm_inc_dirs for arg in ('-Xcc', f'-I{inc_d}')], *[arg for mm_f in spm_modulemaps for arg in ('-Xcc', f'-fmodule-map-file={mm_f}')], *[f'-I{d}' for d in plugin.include_dirs], *[arg for inc_d in plugin.include_dirs for arg in ('-Xcc', f'-I{inc_d}')], *[str(s) for s in plugin_swift_files], '-o', str(pmod_o)]
      _run_maybe_spilled(pmod_cmd, f'fl-pmod-{pmod}-')
      compiled_objs.append(pmod_o)
      if pmod_objc_hdr.is_file():
        (clang_mod_dir / pmod).mkdir(parents=True, exist_ok=True)
        shutil.copy2(pmod_objc_hdr, clang_mod_dir / pmod / f'{pmod}-Swift.h')
    for idx, src in enumerate(plugin_c_files):
      is_cxx = src.suffix.lower() in ('.mm', '.cpp', '.cc', '.cxx')
      compiler = clangxx if is_cxx else clang
      cflags = cxx_base_flags if is_cxx else base_flags
      out_o = obj_dir / f'plugin_{plugin.name}_{idx}_{src.stem}.o'
      c_cmd = [compiler, *cflags, '-fobjc-arc', '-fmodules', *[f'-F{d}' for d in dict.fromkeys(extra_fw_dirs)], *[f'-I{d}' for d in plugin.include_dirs], f'-I{clang_mod_dir}', f'-I{swift_mod_dir}', '-c', str(src), '-o', str(out_o)]
      run_cmd(c_cmd)
      compiled_objs.append(out_o)
    _stage_plugin_clang_module(pmod, plugin.public_headers, pmod_objc_hdr)
  reg_o = obj_dir / 'GeneratedPluginRegistrant.o'
  run_cmd([clang, *base_flags, '-fobjc-arc', '-fmodules', *[f'-F{d}' for d in dict.fromkeys(extra_fw_dirs)], *[f'-I{d}' for d in dict.fromkeys(clang_inc_dirs)], '-c', str(reg_m), '-o', str(reg_o)])
  compiled_objs.append(reg_o)
  runner_c_sources, runner_swift_sources, runner_inc_dirs = _discover_runner_sources_recursive(proj, runner_dir)
  for r_inc in runner_inc_dirs:
    if r_inc not in clang_inc_dirs:
      clang_inc_dirs.append(r_inc)
    if r_inc not in swift_inc_dirs:
      swift_inc_dirs.append(r_inc)
  if runner_swift_sources:
    for gen_sw in generated_asset_swift_files:
      if gen_sw not in runner_swift_sources:
        runner_swift_sources.append(gen_sw)
  for idx, src in enumerate(runner_c_sources):
    is_cxx = src.suffix.lower() in ('.mm', '.cpp', '.cc', '.cxx')
    compiler = clangxx if is_cxx else clang
    cflags = cxx_base_flags if is_cxx else base_flags
    out_o = obj_dir / f'runner_{idx}_{src.stem}.o'
    run_cmd([compiler, *cflags, '-fobjc-arc', '-fmodules', *[f'-F{d}' for d in dict.fromkeys(extra_fw_dirs)], *[f'-I{d}' for d in dict.fromkeys(clang_inc_dirs)], '-c', str(src), '-o', str(out_o)])
    compiled_objs.append(out_o)
  if runner_swift_sources:
    sw_exe = _require_ios_swiftc()
    has_swift_units = True
    for auto_fw in _scan_swift_imported_frameworks(runner_swift_sources, ios_sdk=ios_sdk, excluded_modules=plugin_module_names | {meta['app_name']}):
      if auto_fw not in plugin_frameworks:
        plugin_frameworks.append(auto_fw)
    swift_o = obj_dir / 'runner_swift.o'
    bridging = runner_dir / 'Runner-Bridging-Header.h'
    if not bridging.is_file():
      alt_bridging = next(iter(sorted(runner_dir.rglob('*-Bridging-Header.h'))), None)
      if alt_bridging is not None:
        bridging = alt_bridging
    sw_cmd = [sw_exe, *_swiftc_target_flags(sw_exe), '-parse-as-library', '-whole-module-optimization', '-module-name', re.sub('[^A-Za-z0-9_]', '_', meta['app_name']) or 'Runner', *[f'-F{d}' for d in dict.fromkeys(extra_fw_dirs)], *[f'-I{d}' for d in dict.fromkeys([*swift_inc_dirs, *spm_inc_dirs])], '-Xcc', f'-I{gen_dir}', *[arg for inc_d in dict.fromkeys([*runner_inc_dirs, *spm_inc_dirs]) for arg in ('-Xcc', f'-I{inc_d}')], *[arg for mm_f in spm_modulemaps for arg in ('-Xcc', f'-fmodule-map-file={mm_f}')], '-c', *[str(s) for s in runner_swift_sources], '-o', str(swift_o)]
    if bridging.is_file():
      sw_cmd.extend(['-import-objc-header', str(bridging)])
    log_info(f'Compiling {len(runner_swift_sources)} iOS Swift/SwiftUI source file(s) (target=ios{eff_min_ios})...')
    _run_maybe_spilled(sw_cmd, 'fl-runner-swift-')
    compiled_objs.append(swift_o)
  if has_swift_units and _parse_ios_version_tuple(eff_min_ios) < (16, 0):
    compat_c = gen_dir / 'swift_compat_backdeploy.c'
    compat_lines = [f'__attribute__((weak, visibility("hidden"), used)) char _ac_sc_{idx} __asm__("__swift_FORCE_LOAD_$_swiftCompatibility{suf}") = 0;\n' for idx, suf in enumerate(('50', '51', '56', 'Concurrency', 'Packs', 'DynamicReplacements', 'Span'))]
    compat_c.write_text(''.join(compat_lines), encoding='utf-8', newline='\n')
    compat_o = obj_dir / 'swift_compat_backdeploy.o'
    run_cmd([clang, *base_flags, '-ffreestanding', '-fno-builtin', '-c', str(compat_c), '-o', str(compat_o)])
    compiled_objs.append(compat_o)
  runner_bin = wd / meta['app_name']
  dedup_fw_dirs = list(dict.fromkeys(extra_fw_dirs))
  dedup_fws = [fw for fw in dict.fromkeys(plugin_frameworks) if fw not in ('Flutter', 'App')]
  dedup_weak_fws = [wfw for wfw in dict.fromkeys(plugin_weak_frameworks) if wfw not in dedup_fws]
  if has_swift_units:
    sw_exe = _require_ios_swiftc()
    link_cmd = [sw_exe, *_swiftc_target_flags(sw_exe), '-Xlinker', '-rpath', '-Xlinker', '/usr/lib/swift', '-Xlinker', '-rpath', '-Xlinker', '@executable_path/Frameworks', *[f'-F{d}' for d in dedup_fw_dirs], *[str(o) for o in compiled_objs], *[str(a) for a in spm_static_archives], *[arg for lib in force_load_libs for arg in ('-Xlinker', '-force_load', '-Xlinker', str(lib))], '-framework', 'Flutter', '-framework', 'App', *[arg for fw in dedup_fws for arg in ('-framework', fw)], *[arg for wfw in dedup_weak_fws for arg in ('-Xlinker', '-weak_framework', '-Xlinker', wfw)], *[f'-l{lib}' for lib in dict.fromkeys(plugin_libraries)], '-o', str(runner_bin)]
  else:
    link_cmd = [clang, *base_flags, '-fobjc-arc', '-Wl,-rpath,@executable_path/Frameworks', *[f'-F{d}' for d in dedup_fw_dirs], *[str(o) for o in compiled_objs], *[str(a) for a in spm_static_archives], *[arg for lib in force_load_libs for arg in ('-Wl,-force_load', str(lib))], '-framework', 'Flutter', '-framework', 'App', *[arg for fw in dedup_fws for arg in ('-framework', fw)], *[arg for wfw in dedup_weak_fws for arg in ('-weak_framework', wfw)], *[f'-l{lib}' for lib in dict.fromkeys(plugin_libraries)], '-o', str(runner_bin)]
  _run_maybe_spilled(link_cmd, 'fl-link-')
  ensure_executable([runner_bin])
  align_macho64_linkedit_stroff_file(runner_bin)
  runner_plist_src = runner_dir / 'Info.plist'
  expanded_plist_path = ''
  if runner_plist_src.is_file():
    plist_data = plistlib.loads(runner_plist_src.read_bytes())
    vars_map = {'PRODUCT_BUNDLE_IDENTIFIER': meta['bundle_id'], 'PRODUCT_NAME': meta['app_name'], 'EXECUTABLE_NAME': meta['app_name'], 'FLUTTER_BUILD_NAME': meta['short_version'], 'FLUTTER_BUILD_NUMBER': meta['version'], 'DEVELOPMENT_LANGUAGE': 'en'}
    expanded = _expand_ios_plist_vars(plist_data, vars_map)
    expanded['CFBundleExecutable'] = meta['app_name']
    expanded['CFBundleIdentifier'] = meta['bundle_id']
    expanded['CFBundleShortVersionString'] = meta['short_version']
    expanded['CFBundleVersion'] = meta['version']
    expanded['MinimumOSVersion'] = eff_min_ios
    expanded.setdefault('UILaunchScreen', {})
    dst_plist = wd / 'Info.plist'
    dst_plist.write_bytes(plistlib.dumps(expanded, fmt=plistlib.FMT_XML, sort_keys=True))
    expanded_plist_path = str(dst_plist)
  eff_icon = icon_path.strip()
  if not eff_icon:
    discovered_icon = discover_flutter_ios_icon(proj)
    if discovered_icon is not None:
      eff_icon = str(discovered_icon)
  privacy_src = runner_dir / 'PrivacyInfo.xcprivacy'
  eff_privacy = str(privacy_src.resolve()) if privacy_src.is_file() else ''
  eff_entitlements = entitlements_path.strip() or _discover_runner_entitlements(proj, runner_dir, mode)
  fw_list_str = '\n'.join((str(p) for p in dict.fromkeys(embed_fw_paths)))
  pkg_res = package_ios(app_name=meta['app_name'], bundle_id=meta['bundle_id'], display_name=meta['display_name'], version=meta['version'], short_version=meta['short_version'], min_ios_version=eff_min_ios, arm64_binary=str(runner_bin), icon_path=eff_icon, info_plist_path=expanded_plist_path, privacy_manifest_path=eff_privacy, resources_dir=str(res_stage), frameworks_dir=fw_list_str, strip_symbols=strip_symbols, codesign_identity=codesign_identity, p12_file=p12_file, p12_base64=p12_base64, p12_password=p12_password, windows_cert_thumbprint=windows_cert_thumbprint, mobileprovision_file=mobileprovision_file, mobileprovision_base64=mobileprovision_base64, entitlements_path=eff_entitlements, output_dir=output_dir, ipa_out=ipa_out, check_linkage=check_linkage, work_dir=wd)
  app_path = Path(str(pkg_res['app-path']))
  align_bundle_machos(app_path)
  return {'ipa-path': str(pkg_res.get('ipa-path', '')), 'app-path': str(app_path), 'engine-version': tools.engine_version, 'build-mode': mode, 'flutter-xcframework-path': str(flutter_xcfw), 'app-framework-path': str(app_fw), 'plugins-count': str(len(plugins)), 'dart-plugins-count': str(len(registrant_res.plugins)), 'native-assets-count': str(len(native_assets_res.assets))}

def _parse_multi_defines(raw):
  out = []
  for line in raw.replace(',', '\n').splitlines():
    tok = line.strip()
    if tok:
      out.append(tok)
  return out

def run():
  raw_repo = get_input('gen-snapshot-repo', '').strip()
  result = build_flutter_ios(project_dir=get_input('project-dir', '.'), flutter_sdk=get_input('flutter-sdk', ''), build_mode=get_input('build-mode', 'release'), target=get_input('target', 'lib/main.dart'), app_name=get_input('app-name', ''), bundle_id=get_input('bundle-id', ''), version=get_input('version', ''), short_version=get_input('short-version', ''), min_ios_version=get_input('min-ios-version', '16.0'), ios_gen_snapshot=get_input('ios-gen-snapshot', ''), gen_snapshot_url=get_input('gen-snapshot-url', ''), gen_snapshot_sha256=get_input('gen-snapshot-sha256', ''), gen_snapshot_repo=raw_repo if raw_repo else DEFAULT_GEN_SNAPSHOT_REPO, flutter_storage_base_url=get_input('flutter-storage-base-url', ''), tool_cache_dir=get_input('tool-cache-dir', ''), dart_defines=_parse_multi_defines(get_input('dart-defines', '')), tree_shake_icons=get_bool_input('tree-shake-icons', True), strip_symbols=get_bool_input('strip-symbols', True), codesign_identity=get_input('codesign-identity', 'adhoc'), p12_file=get_input('p12-file', ''), p12_base64=get_input('p12-base64', ''), p12_password=get_input('p12-password', ''), windows_cert_thumbprint=get_input('windows-cert-thumbprint', ''), mobileprovision_file=get_input('mobileprovision-file', ''), mobileprovision_base64=get_input('mobileprovision-base64', ''), entitlements_path=get_input('entitlements-path', ''), output_dir=get_input('output-dir', 'dist-flutter-ios'), ipa_out=get_input('ipa-out', ''), check_linkage=get_bool_input('check-linkage', True), enable_native_assets=get_bool_input('enable-native-assets', True), auto_build_gen_snapshot=get_input('auto-build-gen-snapshot', 'auto'))
  for key, val in result.items():
    set_github_output(key, str(val))
  log_info(f"Built Flutter iOS IPA ({result['build-mode']}): {result['ipa-path']}")
  return result

def main(argv=None):
  parser = argparse.ArgumentParser(description='Zero-Mac Flutter iOS AOT/JIT cross-builder and .ipa packager')
  parser.add_argument('--project-dir', default='.')
  parser.add_argument('--flutter-sdk', default='')
  parser.add_argument('--build-mode', default='release', choices=['release', 'profile', 'debug'])
  parser.add_argument('--target', default='lib/main.dart')
  parser.add_argument('--app-name', default='')
  parser.add_argument('--bundle-id', default='')
  parser.add_argument('--version', default='')
  parser.add_argument('--short-version', default='')
  parser.add_argument('--min-ios-version', default='16.0')
  parser.add_argument('--ios-gen-snapshot', '--gen-snapshot-bin', dest='ios_gen_snapshot', default='')
  parser.add_argument('--gen-snapshot-url', default='')
  parser.add_argument('--gen-snapshot-sha256', default='')
  parser.add_argument('--gen-snapshot-repo', default=DEFAULT_GEN_SNAPSHOT_REPO)
  parser.add_argument('--flutter-storage-base-url', default='')
  parser.add_argument('--tool-cache-dir', default='')
  parser.add_argument('--dart-define', action='append', default=[])
  parser.add_argument('--no-tree-shake-icons', action='store_true')
  parser.add_argument('--no-strip', action='store_true')
  parser.add_argument('--no-native-assets', action='store_true')
  parser.add_argument('--auto-build-gen-snapshot', default='auto')
  parser.add_argument('--codesign-identity', default='adhoc')
  parser.add_argument('--p12-file', default='')
  parser.add_argument('--mobileprovision-file', default='')
  parser.add_argument('--entitlements-path', default='')
  parser.add_argument('--output-dir', default='dist-flutter-ios')
  parser.add_argument('--ipa-out', default='')
  parser.add_argument('--no-check-linkage', action='store_true')
  args = parser.parse_args(argv)
  try:
    res = build_flutter_ios(project_dir=args.project_dir, flutter_sdk=args.flutter_sdk, build_mode=args.build_mode, target=args.target, app_name=args.app_name, bundle_id=args.bundle_id, version=args.version, short_version=args.short_version, min_ios_version=args.min_ios_version, ios_gen_snapshot=args.ios_gen_snapshot, gen_snapshot_url=args.gen_snapshot_url, gen_snapshot_sha256=args.gen_snapshot_sha256, gen_snapshot_repo=args.gen_snapshot_repo, flutter_storage_base_url=args.flutter_storage_base_url, tool_cache_dir=args.tool_cache_dir, dart_defines=args.dart_define, tree_shake_icons=not args.no_tree_shake_icons, strip_symbols=not args.no_strip, codesign_identity=args.codesign_identity, p12_file=args.p12_file, mobileprovision_file=args.mobileprovision_file, entitlements_path=args.entitlements_path, output_dir=args.output_dir, ipa_out=args.ipa_out, check_linkage=not args.no_check_linkage, enable_native_assets=not args.no_native_assets, auto_build_gen_snapshot=args.auto_build_gen_snapshot)
    print(json.dumps(res, indent=2))
    return 0
  except Exception as exc:
    log_error(str(exc))
    return 1
if __name__ == '__main__':
  raise SystemExit(main())
