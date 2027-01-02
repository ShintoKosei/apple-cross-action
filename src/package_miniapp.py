# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations
from src.rust_core import get_rust_template as _ac_get_tpl
import json
import os
import shutil
import zipfile
from pathlib import Path
from typing import Mapping
from src.common import download_file, get_bool_input, get_input, get_work_dir, log_info, mask_secret, register_scrub_path, run_cmd, set_github_output, which_linux_tool
from src.package_ios import package_ios
_DEFAULT_SCENE_DELEGATE = 'AppleCrossSceneDelegate'

def _escape_objc_str(value):
  return value.replace('\\', '\\\\').replace('"', '\\"').replace('\n', '\\n').replace('\r', '')

def render_webview_ios_main_m(*, respect_safe_area=False):
  inset_behavior = 'UIScrollViewContentInsetAdjustmentAutomatic' if respect_safe_area else 'UIScrollViewContentInsetAdjustmentNever'
  return f"{_ac_get_tpl('tpl_148')}{inset_behavior}{_ac_get_tpl('tpl_149')}{_DEFAULT_SCENE_DELEGATE}{_ac_get_tpl('tpl_150')}{_DEFAULT_SCENE_DELEGATE}{_ac_get_tpl('tpl_151')}{_DEFAULT_SCENE_DELEGATE}{_ac_get_tpl('tpl_152')}"

def render_webview_macos_main_m(*, title):
  safe_title = _escape_objc_str(title)
  return f"{_ac_get_tpl('tpl_153')}{safe_title}{_ac_get_tpl('tpl_154')}"

def render_finclip_main_m(*, sdk_key, sdk_secret, api_server, applet_id, crypt_type, has_offline_zip):
  offline_zip_stmt = _ac_get_tpl('tpl_155') if has_offline_zip else ''
  return f'''{_ac_get_tpl('tpl_156')}{_escape_objc_str(sdk_key)}";\n    storeConfig.sdkSecret = @"{_escape_objc_str(sdk_secret)}";\n    storeConfig.apiServer = @"{_escape_objc_str(api_server)}";\n    storeConfig.cryptType = {('FATApiCryptTypeSM' if crypt_type.upper() == 'SM' else 'FATApiCryptTypeMD5')}{_ac_get_tpl('tpl_157')}{_escape_objc_str(applet_id)}";\n    {offline_zip_stmt}{_ac_get_tpl('tpl_158')}{_DEFAULT_SCENE_DELEGATE}{_ac_get_tpl('tpl_150')}{_DEFAULT_SCENE_DELEGATE}{_ac_get_tpl('tpl_159')}{_DEFAULT_SCENE_DELEGATE}{_ac_get_tpl('tpl_152')}'''

def render_uniapp_main_m():
  return f"{_ac_get_tpl('tpl_160')}{_DEFAULT_SCENE_DELEGATE}{_ac_get_tpl('tpl_150')}{_DEFAULT_SCENE_DELEGATE}{_ac_get_tpl('tpl_161')}{_DEFAULT_SCENE_DELEGATE}{_ac_get_tpl('tpl_152')}"

def _detect_uni_appid(www_dir, explicit):
  if explicit.strip():
    return explicit.strip()
  manifest = www_dir / 'manifest.json'
  if manifest.is_file():
    try:
      data = json.loads(manifest.read_text(encoding='utf-8'))
      app_id = str(data.get('id') or '').strip()
      if app_id:
        return app_id
    except Exception:
      pass
  raise ValueError("uni-appid is required when www/manifest.json does not specify an 'id' field.")

def _stage_uniapp_resources(*, www_dir, uni_appid, short_version, uni_sdk_dir, res_dir):
  pandora_www = res_dir / 'Pandora' / 'apps' / uni_appid / 'www'
  pandora_www.parent.mkdir(parents=True, exist_ok=True)
  shutil.copytree(www_dir, pandora_www, symlinks=True, dirs_exist_ok=True)
  control_xml = f'<HBuilder version="1.9.9"><apps><app appid="{uni_appid}" appver="{short_version}"/></apps></HBuilder>\n'
  (res_dir / 'control.xml').write_text(control_xml, encoding='utf-8', newline='\n')
  libs_dir = uni_sdk_dir / 'Libs'
  if not libs_dir.is_dir():
    libs_dir = uni_sdk_dir / 'SDK' / 'Libs'
  bundles_dir = uni_sdk_dir / 'Bundles'
  if not bundles_dir.is_dir():
    bundles_dir = uni_sdk_dir / 'SDK' / 'Bundles'
  fw_entries = []
  if libs_dir.is_dir():
    for entry in sorted(libs_dir.iterdir()):
      if entry.name.endswith(('.xcframework', '.framework', '.a')):
        fw_entries.append(str(entry))
  bundle_entries = []
  if bundles_dir.is_dir():
    for entry in sorted(bundles_dir.iterdir()):
      if entry.is_dir() and entry.name.endswith('.bundle'):
        bundle_entries.append(str(entry))
  return (fw_entries, bundle_entries)

def _resolve_sdk_input(*, sdk_path, sdk_url, sdk_sha256, work_dir, label):
  if sdk_path.strip():
    src = Path(sdk_path.strip())
    if not src.exists():
      raise FileNotFoundError(f'{label} path not found: {src}')
    if src.is_file() and src.suffix.lower() == '.zip':
      extract_dir = work_dir / f'{label}-extracted'
      extract_dir.mkdir(parents=True, exist_ok=True)
      with zipfile.ZipFile(src, 'r') as zf:
        zf.extractall(extract_dir)
      xcfws = sorted(extract_dir.rglob('*.xcframework'))
      return xcfws[0] if xcfws else extract_dir
    return src
  if sdk_url.strip():
    zip_dst = work_dir / f'{label}.zip'
    download_file(sdk_url.strip(), zip_dst, expected_sha256=sdk_sha256)
    extract_dir = work_dir / f'{label}-extracted'
    extract_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_dst, 'r') as zf:
      zf.extractall(extract_dir)
    xcfws = sorted(extract_dir.rglob('*.xcframework'))
    return xcfws[0] if xcfws else extract_dir
  return None

def package_miniapp(*, engine='webview', app_name, bundle_id, display_name='', version='1', short_version='1.0.0', min_ios_version='16.0', min_macos_version='13.0', www_dir='', respect_safe_area=False, build_macos_dmg=False, sdk_path='', sdk_url='', sdk_sha256='', ext_sdk_path='', ext_sdk_url='', miniapp_dir='', miniapp_zip='', applet_id='', finclip_sdk_key='', finclip_sdk_secret='', finclip_api_server='https://api.finclip.com', crypt_type='SM', uni_sdk_dir='', uni_appid='', dcloud_appkey='', dcloud_uniplugins='', icon_path='', info_plist_path='', privacy_manifest_path='', strip_symbols=True, codesign_identity='adhoc', p12_file='', p12_base64='', p12_password='', mobileprovision_file='', mobileprovision_base64='', entitlements_path='', package_format='ipa', create_tipa=False, output_dir='dist-miniapp', ipa_out='', check_linkage=True, altstore_source_out='', download_url='', icon_url='', tint_color='#0366d6', developer_name='', app_subtitle='', localized_description='', work_dir=None):
  eng = (engine or 'webview').strip().lower()
  if eng not in ('webview', 'finclip', 'uniapp'):
    raise ValueError(f'Unsupported miniapp engine {engine!r}; expected webview, finclip, or uniapp.')
  mask_secret(finclip_sdk_key)
  mask_secret(finclip_sdk_secret)
  mask_secret(dcloud_appkey)
  eff_format = 'both' if create_tipa else package_format
  wd = work_dir or get_work_dir(prefix='apple-cross-miniapp-', register_scrub=True)
  register_scrub_path(wd)
  out_root = Path(os.path.abspath(output_dir.strip() or 'dist-miniapp'))
  out_root.mkdir(parents=True, exist_ok=True)
  res_dir = wd / 'staged-res'
  res_dir.mkdir(parents=True, exist_ok=True)
  ios_bin = wd / app_name
  fw_arg = ''
  bundles_arg = ''
  extra_plist_keys = None
  ios_clang = which_linux_tool('ios-arm64-clang') or 'ios-arm64-clang'
  if eng == 'webview':
    if not www_dir.strip():
      raise ValueError("engine 'webview' requires 'www-dir'.")
    src_www = Path(www_dir.strip())
    if not src_www.is_dir():
      raise FileNotFoundError(f'www-dir not found: {src_www}')
    shutil.copytree(src_www, res_dir / 'www', symlinks=True, dirs_exist_ok=True)
    src_m = wd / 'webview_main.m'
    src_m.write_text(render_webview_ios_main_m(respect_safe_area=respect_safe_area), encoding='utf-8', newline='\n')
    run_cmd([ios_clang, '-fobjc-arc', '-O2', str(src_m), '-framework', 'UIKit', '-framework', 'Foundation', '-framework', 'WebKit', '-framework', 'CoreGraphics', '-o', str(ios_bin)])
  elif eng == 'finclip':
    sdk_xcfw = _resolve_sdk_input(sdk_path=sdk_path, sdk_url=sdk_url, sdk_sha256=sdk_sha256, work_dir=wd, label='finclip-sdk')
    if sdk_xcfw is None:
      raise ValueError("engine 'finclip' requires 'sdk-path' or 'sdk-url'.")
    ext_xcfw = _resolve_sdk_input(sdk_path=ext_sdk_path, sdk_url=ext_sdk_url, sdk_sha256='', work_dir=wd, label='finclip-ext-sdk')
    has_zip = False
    if miniapp_zip.strip():
      shutil.copy2(Path(miniapp_zip.strip()), res_dir / 'miniapp.zip')
      has_zip = True
    elif miniapp_dir.strip():
      with zipfile.ZipFile(res_dir / 'miniapp.zip', 'w', zipfile.ZIP_DEFLATED) as zf:
        base = Path(miniapp_dir.strip())
        for fp in sorted(base.rglob('*')):
          if fp.is_file():
            zf.write(fp, fp.relative_to(base).as_posix())
      has_zip = True
    src_m = wd / 'finclip_main.m'
    src_m.write_text(render_finclip_main_m(sdk_key=finclip_sdk_key, sdk_secret=finclip_sdk_secret, api_server=finclip_api_server, applet_id=applet_id, crypt_type=crypt_type, has_offline_zip=has_zip), encoding='utf-8', newline='\n')
    cmd = [ios_clang, '-fobjc-arc', '-O2', '-ObjC', str(src_m), '-xcframework', str(sdk_xcfw)]
    fw_items = [str(sdk_xcfw)]
    if ext_xcfw is not None:
      cmd.extend(['-xcframework', str(ext_xcfw)])
      fw_items.append(str(ext_xcfw))
    for fw in ('WebKit', 'JavaScriptCore', 'UIKit', 'Foundation', 'Security', 'SystemConfiguration', 'AVFoundation', 'CoreLocation', 'Photos', 'AudioToolbox', 'QuartzCore', 'CoreGraphics', 'CoreTelephony', 'MobileCoreServices'):
      cmd.extend(['-framework', fw])
    cmd.extend(['-lc++', '-lz', '-lxml2', '-o', str(ios_bin)])
    run_cmd(cmd)
    fw_arg = ','.join(fw_items)
  else:
    if not uni_sdk_dir.strip() or not www_dir.strip():
      raise ValueError("engine 'uniapp' requires both 'uni-sdk-dir' and 'www-dir'.")
    src_www = Path(www_dir.strip())
    resolved_appid = _detect_uni_appid(src_www, uni_appid)
    fw_entries, bundle_entries = _stage_uniapp_resources(www_dir=src_www, uni_appid=resolved_appid, short_version=short_version, uni_sdk_dir=Path(uni_sdk_dir.strip()), res_dir=res_dir)
    extra_plist_keys = {}
    if dcloud_appkey.strip():
      extra_plist_keys['dcloud_appkey'] = dcloud_appkey.strip()
    if dcloud_uniplugins.strip():
      extra_plist_keys['dcloud_uniplugins'] = json.loads(dcloud_uniplugins)
    src_m = wd / 'uniapp_main.m'
    src_m.write_text(render_uniapp_main_m(), encoding='utf-8', newline='\n')
    cmd = [ios_clang, '-fobjc-arc', '-O2', '-ObjC', str(src_m)]
    for item in fw_entries:
      p = Path(item)
      if p.suffix.lower() == '.xcframework':
        cmd.extend(['-xcframework', item])
      elif p.suffix.lower() == '.framework':
        cmd.extend([f'-F{p.parent}', '-framework', p.stem])
      else:
        cmd.append(item)
    for fw in ('UIKit', 'Foundation', 'WebKit', 'JavaScriptCore', 'CoreGraphics', 'QuartzCore'):
      cmd.extend(['-framework', fw])
    cmd.extend(['-lc++', '-lsqlite3', '-lz', '-liconv', '-lxml2', '-o', str(ios_bin)])
    run_cmd(cmd)
    fw_arg = ','.join((e for e in fw_entries if e.endswith(('.xcframework', '.framework'))))
    bundles_arg = ','.join(bundle_entries)
  res = package_ios(app_name=app_name, bundle_id=bundle_id, display_name=display_name, version=version, short_version=short_version, min_ios_version=min_ios_version, arm64_binary=str(ios_bin), icon_path=icon_path, info_plist_path=info_plist_path, privacy_manifest_path=privacy_manifest_path, resources_dir=str(res_dir), frameworks_dir=fw_arg, bundles_dir=bundles_arg, scene_delegate_class=_DEFAULT_SCENE_DELEGATE, extra_info_plist_keys=extra_plist_keys, strip_symbols=strip_symbols, codesign_identity=codesign_identity, p12_file=p12_file, p12_base64=p12_base64, p12_password=p12_password, mobileprovision_file=mobileprovision_file, mobileprovision_base64=mobileprovision_base64, entitlements_path=entitlements_path, package_format=eff_format, output_dir=str(out_root), ipa_out=ipa_out, check_linkage=check_linkage, altstore_source_out=altstore_source_out, download_url=download_url, icon_url=icon_url, tint_color=tint_color, developer_name=developer_name, app_subtitle=app_subtitle, localized_description=localized_description, work_dir=wd)
  dmg_arm64_path = ''
  if eng == 'webview' and build_macos_dmg:
    from src.package_macos import package_macos
    mac_clang = which_linux_tool('macos-arm64-clang') or 'macos-arm64-clang'
    mac_bin = wd / f'{app_name}-macos'
    mac_m = wd / 'webview_macos_main.m'
    mac_m.write_text(render_webview_macos_main_m(title=display_name.strip() or app_name), encoding='utf-8', newline='\n')
    run_cmd([mac_clang, '-fobjc-arc', '-O2', str(mac_m), '-framework', 'Cocoa', '-framework', 'WebKit', '-o', str(mac_bin)])
    mac_res = package_macos(app_name=app_name, bundle_id=bundle_id, version=short_version, min_macos_version=min_macos_version, arm64_binary=str(mac_bin), resources_dir=str(res_dir), icon_path=icon_path, strip_symbols=strip_symbols, output_dir=str(out_root / 'macos'))
    dmg_arm64_path = str(mac_res.get('dmg-arm64-path') or mac_res.get('dmg_arm64_path') or '')
  return {'app-path': str(res.get('app-path', '')), 'ipa-path': str(res.get('ipa-path', '')), 'tipa-path': str(res.get('tipa-path', '')), 'dmg-arm64-path': dmg_arm64_path, 'altstore-source-path': str(res.get('altstore-source-path', ''))}

def run():
  result = package_miniapp(engine=get_input('engine', 'webview'), app_name=get_input('app-name', ''), bundle_id=get_input('bundle-id', ''), display_name=get_input('display-name', ''), version=get_input('version', '1'), short_version=get_input('short-version', '1.0.0'), min_ios_version=get_input('min-ios-version', '16.0'), min_macos_version=get_input('min-macos-version', '13.0'), www_dir=get_input('www-dir', ''), respect_safe_area=get_bool_input('respect-safe-area', False), build_macos_dmg=get_bool_input('build-macos-dmg', False), sdk_path=get_input('sdk-path', ''), sdk_url=get_input('sdk-url', ''), sdk_sha256=get_input('sdk-sha256', ''), ext_sdk_path=get_input('ext-sdk-path', ''), ext_sdk_url=get_input('ext-sdk-url', ''), miniapp_dir=get_input('miniapp-dir', ''), miniapp_zip=get_input('miniapp-zip', ''), applet_id=get_input('applet-id', ''), finclip_sdk_key=get_input('finclip-sdk-key', ''), finclip_sdk_secret=get_input('finclip-sdk-secret', ''), finclip_api_server=get_input('finclip-api-server', 'https://api.finclip.com'), crypt_type=get_input('crypt-type', 'SM'), uni_sdk_dir=get_input('uni-sdk-dir', ''), uni_appid=get_input('uni-appid', ''), dcloud_appkey=get_input('dcloud-appkey', ''), dcloud_uniplugins=get_input('dcloud-uniplugins', ''), icon_path=get_input('icon-path', ''), info_plist_path=get_input('info-plist-path', ''), privacy_manifest_path=get_input('privacy-manifest-path', ''), strip_symbols=get_bool_input('strip-symbols', True), codesign_identity=get_input('codesign-identity', 'adhoc'), p12_file=get_input('p12-file', ''), p12_base64=get_input('p12-base64', ''), p12_password=get_input('p12-password', ''), mobileprovision_file=get_input('mobileprovision-file', ''), mobileprovision_base64=get_input('mobileprovision-base64', ''), entitlements_path=get_input('entitlements-path', ''), package_format=get_input('package-format', 'ipa'), create_tipa=get_bool_input('create-tipa', False), output_dir=get_input('output-dir', 'dist-miniapp'), ipa_out=get_input('ipa-out', ''), check_linkage=get_bool_input('check-linkage', True), altstore_source_out=get_input('altstore-source-out', ''), download_url=get_input('download-url', ''), icon_url=get_input('icon-url', ''), tint_color=get_input('tint-color', '#0366d6'), developer_name=get_input('developer-name', ''), app_subtitle=get_input('app-subtitle', ''), localized_description=get_input('localized-description', ''))
  for k, v in result.items():
    set_github_output(k, str(v))
  log_info(f"Packaged miniapp/webview bundle: {result['app-path']}")
  return result
