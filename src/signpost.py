# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations
from src.rust_core import get_rust_template as _ac_get_tpl
import os
from pathlib import Path
from typing import Sequence
from src.common import log_info
COMPANION_REPO = 'ShintoKosei/xcode-linux-arm-action'
COMPANION_ACTION = f'{COMPANION_REPO}@v1'
COMPANION_TEST_BINARY_ACTION = f'{COMPANION_REPO}/actions/test-binary@v1'
COMPANION_BOOT_AND_TEST_ACTION = f'{COMPANION_REPO}/actions/boot-and-test@v1'
_NATIVE_PROJECT_FILES = frozenset({'Cargo.toml', 'go.mod', 'build.gradle', 'build.gradle.kts', 'CMakeLists.txt', 'meson.build', 'build.zig', 'Package.swift'})
_XCODE_DIR_SUFFIXES = ('.xcodeproj', '.xcworkspace')
_XCODE_FILE_NAMES = frozenset({'Podfile'})
_XCODE_FILE_SUFFIXES = ('.storyboard',)
_SKIP_DIRS = frozenset({'.git', '.hg', '.svn', 'node_modules', 'target', 'build', 'dist', 'DerivedData', 'Pods', '.gradle', '.venv', 'venv', '__pycache__', '.pytest_cache'})

def detect_xcode_only_workspace(workspace_dir, *, max_depth=2):
  root = Path(workspace_dir)
  if not root.is_dir():
    return (False, [])
  xcode_markers = []
  has_native_manifest = False
  for current, dirnames, filenames in os.walk(root):
    cur_path = Path(current)
    try:
      rel_parts = cur_path.relative_to(root).parts
    except ValueError:
      rel_parts = ()
    depth = len(rel_parts)
    kept_dirs = []
    for dirname in sorted(dirnames):
      if dirname in _SKIP_DIRS:
        continue
      rel_str = '/'.join((*rel_parts, dirname)) if rel_parts else dirname
      if dirname.endswith(_XCODE_DIR_SUFFIXES):
        xcode_markers.append(rel_str)
        continue
      if depth < max_depth:
        kept_dirs.append(dirname)
    dirnames[:] = kept_dirs
    for filename in sorted(filenames):
      if filename in _NATIVE_PROJECT_FILES:
        has_native_manifest = True
      rel_str = '/'.join((*rel_parts, filename)) if rel_parts else filename
      if filename in _XCODE_FILE_NAMES or filename.endswith(_XCODE_FILE_SUFFIXES):
        xcode_markers.append(rel_str)
  unique_markers = sorted(set(xcode_markers))
  is_xcode_only = bool(unique_markers) and (not has_native_manifest)
  return (is_xcode_only, unique_markers)

def _format_companion_guidance(reason, markers):
  marker_line = f"Detected Xcode-only markers: {', '.join(markers[:8])}\n" if markers else ''
  return f"[companion-signpost] {reason}\n{marker_line}{_ac_get_tpl('tpl_234')}{COMPANION_ACTION}{_ac_get_tpl('tpl_235')}{COMPANION_ACTION}{_ac_get_tpl('tpl_236')}"

def check_workspace_signpost(workspace_dir, *, requested_ipa=False, has_native_inputs=False):
  if requested_ipa:
    _, markers = detect_xcode_only_workspace(workspace_dir)
    message = _format_companion_guidance('An iOS `.ipa` workflow was requested.', markers)
    log_info(message)
    return message
  if has_native_inputs:
    return None
  is_xcode_only, markers = detect_xcode_only_workspace(workspace_dir)
  if not is_xcode_only:
    return None
  message = _format_companion_guidance(_ac_get_tpl('tpl_237'), markers)
  log_info(message)
  return message

def append_step_summary_signpost(artifacts, *, summary_path=None):
  cleaned = [str(item).strip() for item in artifacts if str(item).strip()]
  binary_hint = next((a for a in cleaned if not a.lower().endswith(('.dmg', '.pkg', '.rb', '.zip', '.tar.gz'))), 'dist-macos/my-test-bin')
  app_hint = next((a for a in cleaned if a.lower().endswith(('.app', '.ipa'))), 'dist-macos/MyApp.app')
  artifact_bullets = ''
  if cleaned:
    shown = '\n'.join((f'- `{item}`' for item in cleaned[:10]))
    artifact_bullets = f'\nProduced artifacts:\n{shown}\n'
  markdown = f"{_ac_get_tpl('tpl_238')}{artifact_bullets}\nChain your cross-compiled ARM64 macOS/iOS outputs into [`{COMPANION_REPO}`](https://github.com/{COMPANION_REPO}{_ac_get_tpl('tpl_239')}{COMPANION_TEST_BINARY_ACTION}{_ac_get_tpl('tpl_240')}{binary_hint}{_ac_get_tpl('tpl_241')}{COMPANION_BOOT_AND_TEST_ACTION}{_ac_get_tpl('tpl_242')}{app_hint}{_ac_get_tpl('tpl_243')}"
  target = None
  if summary_path is not None and str(summary_path).strip():
    target = Path(summary_path)
  else:
    env_summary = os.environ.get('GITHUB_STEP_SUMMARY', '').strip()
    if env_summary:
      target = Path(env_summary)
  if target is not None:
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(target, 'a', encoding='utf-8', newline='\n') as fh:
      fh.write(markdown)
  return markdown
