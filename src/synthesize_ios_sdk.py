# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations
from src.rust_core import get_rust_template as _ac_get_tpl
import json
import os
import re
import shutil
from pathlib import Path
from typing import Any
from src.common import log_info
from src.fetch_apple_clt import sanitize_tbd_content
_SYNTH_MARKER = '.macos-cross-ios-synth-v1'
_SYNTHESIS_SCHEMA_VERSION = 40
_VISIONOS_SWIFTUI_TBD_SYMBOLS = tuple(__import__('src.rust_core', fromlist=['get_rust_template']).get_rust_template('synth__visionos_swiftui_tbd_symbols').splitlines())
_VISIONOS_REALITYVIEW_TBD_SYMBOLS = tuple(__import__('src.rust_core', fromlist=['get_rust_template']).get_rust_template('synth__visionos_realityview_tbd_symbols').splitlines())
_FRAMEWORK_VERSIONS_RE = re.compile('(\\.framework)/Versions/[^/\\"\',\\s\\]\\}]+/')
_CRYPTEX_IOSSUPPORT_SYS_RE = re.compile('/System/Cryptexes/OS/System/iOSSupport/System/Library/')
_CRYPTEX_IOSSUPPORT_USR_RE = re.compile('/System/Cryptexes/OS/System/iOSSupport/usr/lib/')
_CRYPTEX_IOSSUPPORT_ANY_RE = re.compile('/System/Cryptexes/OS/System/iOSSupport/')
_CRYPTEX_SYS_RE = re.compile('/System/Cryptexes/OS/System/Library/')
_CRYPTEX_USR_RE = re.compile('/System/Cryptexes/OS/usr/lib/')
_CRYPTEX_ANY_RE = re.compile('/System/Cryptexes/OS/')
_IOS_SUPPORT_SYS_RE = re.compile('/System/iOSSupport/System/Library/')
_IOS_SUPPORT_USR_RE = re.compile('/System/iOSSupport/usr/lib/')
_IOS_SUPPORT_ANY_RE = re.compile('/System/iOSSupport/')
_YAML_FLOW_ARRAY_RE = re.compile('^(\\s*(?:-\\s+)?)((?:targets|archs):\\s*)\\[([^\\]]*)\\](.*)$')
_YAML_BLOCK_SECTION_RE = re.compile('^(\\s*(?:-\\s+)?)(targets|archs):\\s*$')
_YAML_BLOCK_ITEM_RE = re.compile('^(\\s*)-\\s+([\'\\"]?)([^\'\\"#\\s]+)\\2(\\s*)$')
_ARM_CATALYST_OR_MAC = frozenset({'arm64-maccatalyst', 'arm64e-maccatalyst', 'arm64-macos', 'arm64e-macos'})
_X64_CATALYST_OR_MAC = frozenset({'x86_64-maccatalyst', 'x86_64-macos'})
_ARM_IOS_TARGETS = ('arm64-ios', 'arm64e-ios', 'arm64-ios-simulator', 'arm64-tvos', 'arm64-tvos-simulator', 'arm64-watchos', 'arm64e-watchos', 'arm64-watchos-simulator', 'arm64-xros', 'arm64-xros-simulator')
_X64_IOS_TARGETS = ('x86_64-ios-simulator', 'x86_64-tvos-simulator', 'x86_64-watchos-simulator', 'x86_64-xros-simulator')
_APPLE_SYNTH_SPECS = {'iphoneos': {'sdk_dir_name': 'iPhoneOS.sdk', 'plat_name': 'iphoneos', 'llvm_sys': 'ios', 'is_sim': False, 'avail_os': 'iOS', 'default_deploy': '16.0', 'min_deploy': '15.0', 'deploy_key': 'IPHONEOS_DEPLOYMENT_TARGET', 'display_prefix': 'iOS'}, 'iphonesimulator': {'sdk_dir_name': 'iPhoneSimulator.sdk', 'plat_name': 'iphonesimulator', 'llvm_sys': 'ios', 'is_sim': True, 'avail_os': 'iOS', 'default_deploy': '16.0', 'min_deploy': '15.0', 'deploy_key': 'IPHONEOS_DEPLOYMENT_TARGET', 'display_prefix': 'Simulator - iOS'}, 'watchos': {'sdk_dir_name': 'WatchOS.sdk', 'plat_name': 'watchos', 'llvm_sys': 'watchos', 'is_sim': False, 'avail_os': 'watchOS', 'default_deploy': '10.0', 'min_deploy': '9.0', 'deploy_key': 'WATCHOS_DEPLOYMENT_TARGET', 'display_prefix': 'watchOS'}, 'watchsimulator': {'sdk_dir_name': 'WatchSimulator.sdk', 'plat_name': 'watchsimulator', 'llvm_sys': 'watchos', 'is_sim': True, 'avail_os': 'watchOS', 'default_deploy': '10.0', 'min_deploy': '9.0', 'deploy_key': 'WATCHOS_DEPLOYMENT_TARGET', 'display_prefix': 'Simulator - watchOS'}, 'appletvos': {'sdk_dir_name': 'AppleTVOS.sdk', 'plat_name': 'appletvos', 'llvm_sys': 'tvos', 'is_sim': False, 'avail_os': 'tvOS', 'default_deploy': '17.0', 'min_deploy': '15.0', 'deploy_key': 'TVOS_DEPLOYMENT_TARGET', 'display_prefix': 'tvOS'}, 'appletvsimulator': {'sdk_dir_name': 'AppleTVSimulator.sdk', 'plat_name': 'appletvsimulator', 'llvm_sys': 'tvos', 'is_sim': True, 'avail_os': 'tvOS', 'default_deploy': '17.0', 'min_deploy': '15.0', 'deploy_key': 'TVOS_DEPLOYMENT_TARGET', 'display_prefix': 'Simulator - tvOS'}, 'xros': {'sdk_dir_name': 'XROS.sdk', 'plat_name': 'xros', 'llvm_sys': 'xros', 'is_sim': False, 'avail_os': 'visionOS', 'default_deploy': '2.0', 'min_deploy': '1.0', 'deploy_key': 'XROS_DEPLOYMENT_TARGET', 'display_prefix': 'visionOS'}, 'xrsimulator': {'sdk_dir_name': 'XRSimulator.sdk', 'plat_name': 'xrsimulator', 'llvm_sys': 'xros', 'is_sim': True, 'avail_os': 'visionOS', 'default_deploy': '2.0', 'min_deploy': '1.0', 'deploy_key': 'XROS_DEPLOYMENT_TARGET', 'display_prefix': 'Simulator - visionOS'}}
_PLATFORM_ALIASES = {'ios': 'iphoneos', 'iossimulator': 'iphonesimulator', 'tvos': 'appletvos', 'tvossimulator': 'appletvsimulator', 'visionos': 'xros', 'visionossimulator': 'xrsimulator'}
_MACOS_ONLY_FRAMEWORKS = frozenset({'AppKit', 'AppleScriptKit', 'AppleScriptObjC', 'ApplicationServices', 'Automator', 'Carbon', 'Cocoa', 'Collaboration', 'CoreWLAN', 'DiscRecording', 'DiscRecordingUI', 'DiskArbitration', 'DVDPlayback', 'ExceptionHandling', 'FinderSync', 'GLUT', 'InputMethodKit', 'InstallerPlugins', 'OpenDirectory', 'OSAKit', 'PreferencePanes', 'Quartz', 'ScreenSaver', 'ScriptingBridge', 'SecurityInterface', 'SecurityUI', 'ServiceManagement', 'SyncServices', 'Virtualization', 'Tcl', 'Tk', 'TWAIN'})
_SWIFT_FLAGS_LINE_RE = re.compile('^(\\s*//\\s*swift-module-flags(?:-ignorable)?:)(.*)$')
_SWIFT_TARGET_ANY_RE = re.compile(_ac_get_tpl('tpl_283'))
_SWIFT_TARGET_MACOS_ONLY_RE = re.compile('(-target(?:\\s+|=))[A-Za-z0-9_.]+-apple-macos(?:x)?([0-9]+(?:\\.[0-9]+)*)?\\b')
_SWIFT_TARGET_ARCH_VARIANT_RE = re.compile('\\s+-target-arch-variant\\s+\\S+')
_SWIFT_TARGET_VARIANT_RE = re.compile('\\s+-target-variant\\s+\\S+')
_SWIFT_UNSUPPORTED_EXP_FEATURE_RE = re.compile(_ac_get_tpl('tpl_284'))
_SWIFT_NONESCAPABLE_RE = re.compile('(-enable-experimental-feature\\s+)NonEscapableTypes\\b')
_SWIFT_STANDALONE_O_RE = re.compile('(^|\\s)-O(?=\\s|$)')
_SWIFTUI_WRAPPER_MACRO_DECL_RE = re.compile(_ac_get_tpl('tpl_285'))
_TOP_LEVEL_DECL_START_RE = re.compile(_ac_get_tpl('tpl_286'))
_AVAIL_ATTR_RE = re.compile('@available\\(((?:[^()"]+|"(?:\\\\.|[^"\\\\])*")*)\\)')
_AVAIL_KEYWORD_RE = re.compile(_ac_get_tpl('tpl_287'))
_QUOTED_STR_RE = re.compile('"(?:\\\\.|[^"\\\\])*"')
_MACOS_VER_TOKEN_RE = re.compile('\\bmacOS\\s+([0-9]+(?:\\.[0-9]+)*)\\b')
_MACCATALYST_VER_TOKEN_RE = re.compile('\\bmacCatalyst\\s+([0-9]+(?:\\.[0-9]+)*)\\b')
_IOS_VER_TOKEN_RE = re.compile('\\biOS\\s+([0-9]+(?:\\.[0-9]+)*)\\b')
_MACOS_SWIFT_SANITIZE_MARKER = '.apple-cross-macos-swift-v1'

def _sanitize_swift_module_flags(flags):
  flags = _SWIFT_UNSUPPORTED_EXP_FEATURE_RE.sub('', flags)
  flags = _SWIFT_NONESCAPABLE_RE.sub('\\1NonescapableTypes', flags)
  if '-parse-stdlib' not in flags:
    flags = _SWIFT_STANDALONE_O_RE.sub('\\1-Onone', flags)
  return flags
_CLEAN_EAGL_H = _ac_get_tpl('tpl_264')
_CLEAN_EAGL_DRAWABLE_H = _ac_get_tpl('tpl_265')
_CLEAN_OPENGLES_MODULEMAP = _ac_get_tpl('tpl_266')
_CLEAN_OPENGLES_BASE_SYMBOLS = ('_kEAGLColorFormatRGB565', '_kEAGLColorFormatRGBA8', '_kEAGLColorFormatSRGBA8', '_kEAGLDrawablePropertyColorFormat', '_kEAGLDrawablePropertyRetainedBacking', '_glActiveShaderProgramEXT', '_glActiveTexture', '_glAlphaFunc', '_glAlphaFuncx', '_glAttachShader', '_glBeginQuery', '_glBeginQueryEXT', '_glBeginTransformFeedback', '_glBindAttribLocation', '_glBindBuffer', '_glBindBufferBase', '_glBindBufferRange', '_glBindFramebuffer', '_glBindFramebufferOES', '_glBindProgramPipelineEXT', '_glBindRenderbuffer', '_glBindRenderbufferOES', '_glBindSampler', '_glBindTexture', '_glBindTransformFeedback', '_glBindVertexArray', '_glBindVertexArrayOES', '_glBlendColor', '_glBlendEquation', '_glBlendEquationOES', '_glBlendEquationSeparate', '_glBlendEquationSeparateOES', '_glBlendFunc', '_glBlendFuncSeparate', '_glBlendFuncSeparateOES', '_glBlitFramebuffer', '_glBufferData', '_glBufferSubData', '_glCheckFramebufferStatus', '_glCheckFramebufferStatusOES', '_glClear', '_glClearBufferfi', '_glClearBufferfv', '_glClearBufferiv', '_glClearBufferuiv', '_glClearColor', '_glClearColorx', '_glClearDepthf', '_glClearDepthx', '_glClearStencil', '_glClientActiveTexture', '_glClientWaitSync', '_glClientWaitSyncAPPLE', '_glClipPlanef', '_glClipPlanex', '_glColor4f', '_glColor4ub', '_glColor4x', '_glColorMask', '_glColorPointer', '_glCompileShader', '_glCompressedTexImage2D', '_glCompressedTexImage3D', '_glCompressedTexSubImage2D', '_glCompressedTexSubImage3D', '_glCopyTexImage2D', '_glCopyTexSubImage2D', '_glCopyTexSubImage3D', '_glCopyTextureLevelsAPPLE', '_glCreateProgram', '_glCreateShader', '_glCreateShaderProgramvEXT', '_glCullFace', '_glCurrentPaletteMatrixOES', '_glDeleteBuffers', '_glDeleteFramebuffers', '_glDeleteFramebuffersOES', '_glDeleteProgram', '_glDeleteProgramPipelinesEXT', '_glDeleteQueries', '_glDeleteQueriesEXT', '_glDeleteRenderbuffers', '_glDeleteRenderbuffersOES', '_glDeleteSamplers', '_glDeleteShader', '_glDeleteSync', '_glDeleteSyncAPPLE', '_glDeleteTextures', '_glDeleteTransformFeedbacks', '_glDeleteVertexArrays', '_glDeleteVertexArraysOES', '_glDepthFunc', '_glDepthMask', '_glDepthRangef', '_glDepthRangex', '_glDetachShader', '_glDisable', '_glDisableClientState', '_glDisableVertexAttribArray', '_glDiscardFramebufferEXT', '_glDrawArrays', '_glDrawArraysInstanced', '_glDrawArraysInstancedEXT', '_glDrawBuffers', '_glDrawElements', '_glDrawElementsInstanced', '_glDrawElementsInstancedEXT', '_glDrawRangeElements', '_glDrawTexfOES', '_glDrawTexfvOES', '_glDrawTexiOES', '_glDrawTexivOES', '_glDrawTexsOES', '_glDrawTexsvOES', '_glDrawTexxOES', '_glDrawTexxvOES', '_glEnable', '_glEnableClientState', '_glEnableVertexAttribArray', '_glEndQuery', '_glEndQueryEXT', '_glEndTransformFeedback', '_glFenceSync', '_glFenceSyncAPPLE', '_glFinish', '_glFlush', '_glFlushMappedBufferRange', '_glFlushMappedBufferRangeEXT', '_glFogf', '_glFogfv', '_glFogx', '_glFogxv', '_glFramebufferRenderbuffer', '_glFramebufferRenderbufferOES', '_glFramebufferTexture2D', '_glFramebufferTexture2DOES', '_glFramebufferTextureLayer', '_glFrontFace', '_glFrustumf', '_glFrustumx', '_glGenBuffers', '_glGenFramebuffers', '_glGenFramebuffersOES', '_glGenProgramPipelinesEXT', '_glGenQueries', '_glGenQueriesEXT', '_glGenRenderbuffers', '_glGenRenderbuffersOES', '_glGenSamplers', '_glGenTextures', '_glGenTransformFeedbacks', '_glGenVertexArrays', '_glGenVertexArraysOES', '_glGenerateMipmap', '_glGenerateMipmapOES', '_glGetActiveAttrib', '_glGetActiveUniform', '_glGetActiveUniformBlockName', '_glGetActiveUniformBlockiv', '_glGetActiveUniformsiv', '_glGetAttachedShaders', '_glGetAttribLocation', '_glGetBooleanv', '_glGetBufferParameteri64v', '_glGetBufferParameteriv', '_glGetBufferPointerv', '_glGetBufferPointervOES', '_glGetClipPlanef', '_glGetClipPlanex', '_glGetError', '_glGetFixedv', '_glGetFloatv', '_glGetFragDataLocation', '_glGetFramebufferAttachmentParameteriv', '_glGetFramebufferAttachmentParameterivOES', '_glGetInteger64i_v', '_glGetInteger64v', '_glGetInteger64vAPPLE', '_glGetIntegeri_v', '_glGetIntegerv', '_glGetInternalformativ', '_glGetLightfv', '_glGetLightxv', '_glGetMaterialfv', '_glGetMaterialxv', '_glGetObjectLabelEXT', '_glGetPointerv', '_glGetProgramBinary', '_glGetProgramInfoLog', '_glGetProgramPipelineInfoLogEXT', '_glGetProgramPipelineivEXT', '_glGetProgramiv', '_glGetQueryObjectuiv', '_glGetQueryObjectuivEXT', '_glGetQueryiv', '_glGetQueryivEXT', '_glGetRenderbufferParameteriv', '_glGetRenderbufferParameterivOES', '_glGetSamplerParameterfv', '_glGetSamplerParameteriv', '_glGetShaderInfoLog', '_glGetShaderPrecisionFormat', '_glGetShaderSource', '_glGetShaderiv', '_glGetString', '_glGetStringi', '_glGetSynciv', '_glGetSyncivAPPLE', '_glGetTexEnvfv', '_glGetTexEnviv', '_glGetTexEnvxv', '_glGetTexParameterfv', '_glGetTexParameteriv', '_glGetTexParameterxv', '_glGetTransformFeedbackVarying', '_glGetUniformBlockIndex', '_glGetUniformIndices', '_glGetUniformLocation', '_glGetUniformfv', '_glGetUniformiv', '_glGetUniformuiv', '_glGetVertexAttribIiv', '_glGetVertexAttribIuiv', '_glGetVertexAttribPointerv', '_glGetVertexAttribfv', '_glGetVertexAttribiv', '_glHint', '_glInsertEventMarkerEXT', '_glInvalidateFramebuffer', '_glInvalidateSubFramebuffer', '_glIsBuffer', '_glIsEnabled', '_glIsFramebuffer', '_glIsFramebufferOES', '_glIsProgram', '_glIsProgramPipelineEXT', '_glIsQuery', '_glIsQueryEXT', '_glIsRenderbuffer', '_glIsRenderbufferOES', '_glIsSampler', '_glIsShader', '_glIsSync', '_glIsSyncAPPLE', '_glIsTexture', '_glIsTransformFeedback', '_glIsVertexArray', '_glIsVertexArrayOES', '_glLabelObjectEXT', '_glLightModelf', '_glLightModelfv', '_glLightModelx', '_glLightModelxv', '_glLightf', '_glLightfv', '_glLightx', '_glLightxv', '_glLineWidth', '_glLineWidthx', '_glLinkProgram', '_glLoadIdentity', '_glLoadMatrixf', '_glLoadMatrixx', '_glLoadPaletteFromModelViewMatrixOES', '_glLogicOp', '_glMapBufferOES', '_glMapBufferRange', '_glMapBufferRangeEXT', '_glMaterialf', '_glMaterialfv', '_glMaterialx', '_glMaterialxv', '_glMatrixIndexPointerOES', '_glMatrixMode', '_glMultMatrixf', '_glMultMatrixx', '_glMultiTexCoord4f', '_glMultiTexCoord4x', '_glNormal3f', '_glNormal3x', '_glNormalPointer', '_glOrthof', '_glOrthox', '_glPauseTransformFeedback', '_glPixelStorei', '_glPointParameterf', '_glPointParameterfv', '_glPointParameterx', '_glPointParameterxv', '_glPointSize', '_glPointSizePointerOES', '_glPointSizex', '_glPolygonOffset', '_glPolygonOffsetx', '_glPopGroupMarkerEXT', '_glPopMatrix', '_glProgramBinary', '_glProgramParameteri', '_glProgramParameteriEXT', '_glProgramUniform1fEXT', '_glProgramUniform1fvEXT', '_glProgramUniform1iEXT', '_glProgramUniform1ivEXT', '_glProgramUniform2fEXT', '_glProgramUniform2fvEXT', '_glProgramUniform2iEXT', '_glProgramUniform2ivEXT', '_glProgramUniform3fEXT', '_glProgramUniform3fvEXT', '_glProgramUniform3iEXT', '_glProgramUniform3ivEXT', '_glProgramUniform4fEXT', '_glProgramUniform4fvEXT', '_glProgramUniform4iEXT', '_glProgramUniform4ivEXT', '_glProgramUniformMatrix2fvEXT', '_glProgramUniformMatrix3fvEXT', '_glProgramUniformMatrix4fvEXT', '_glPushGroupMarkerEXT', '_glPushMatrix', '_glQueryMatrixxOES', '_glReadBuffer', '_glReadPixels', '_glReleaseShaderCompiler', '_glRenderbufferStorage', '_glRenderbufferStorageMultisample', '_glRenderbufferStorageMultisampleAPPLE', '_glRenderbufferStorageOES', '_glResolveMultisampleFramebufferAPPLE', '_glResumeTransformFeedback', '_glRotatef', '_glRotatex', '_glSampleCoverage', '_glSampleCoveragex', '_glSamplerParameterf', '_glSamplerParameterfv', '_glSamplerParameteri', '_glSamplerParameteriv', '_glScalef', '_glScalex', '_glScissor', '_glShadeModel', '_glShaderBinary', '_glShaderSource', '_glStencilFunc', '_glStencilFuncSeparate', '_glStencilMask', '_glStencilMaskSeparate', '_glStencilOp', '_glStencilOpSeparate', '_glTexCoordPointer', '_glTexEnvf', '_glTexEnvfv', '_glTexEnvi', '_glTexEnviv', '_glTexEnvx', '_glTexEnvxv', '_glTexImage2D', '_glTexImage3D', '_glTexParameterf', '_glTexParameterfv', '_glTexParameteri', '_glTexParameteriv', '_glTexParameterx', '_glTexParameterxv', '_glTexStorage1DEXT', '_glTexStorage2D', '_glTexStorage2DEXT', '_glTexStorage3D', '_glTexStorage3DEXT', '_glTexSubImage2D', '_glTexSubImage3D', '_glTransformFeedbackVaryings', '_glTranslatef', '_glTranslatex', '_glUniform1f', '_glUniform1fv', '_glUniform1i', '_glUniform1iv', '_glUniform1ui', '_glUniform1uiv', '_glUniform2f', '_glUniform2fv', '_glUniform2i', '_glUniform2iv', '_glUniform2ui', '_glUniform2uiv', '_glUniform3f', '_glUniform3fv', '_glUniform3i', '_glUniform3iv', '_glUniform3ui', '_glUniform3uiv', '_glUniform4f', '_glUniform4fv', '_glUniform4i', '_glUniform4iv', '_glUniform4ui', '_glUniform4uiv', '_glUniformBlockBinding', '_glUniformMatrix2fv', '_glUniformMatrix2x3fv', '_glUniformMatrix2x4fv', '_glUniformMatrix3fv', '_glUniformMatrix3x2fv', '_glUniformMatrix3x4fv', '_glUniformMatrix4fv', '_glUniformMatrix4x2fv', '_glUniformMatrix4x3fv', '_glUnmapBuffer', '_glUnmapBufferOES', '_glUseProgram', '_glUseProgramStagesEXT', '_glValidateProgram', '_glValidateProgramPipelineEXT', '_glVertexAttrib1f', '_glVertexAttrib1fv', '_glVertexAttrib2f', '_glVertexAttrib2fv', '_glVertexAttrib3f', '_glVertexAttrib3fv', '_glVertexAttrib4f', '_glVertexAttrib4fv', '_glVertexAttribDivisor', '_glVertexAttribDivisorEXT', '_glVertexAttribI4i', '_glVertexAttribI4iv', '_glVertexAttribI4ui', '_glVertexAttribI4uiv', '_glVertexAttribIPointer', '_glVertexAttribPointer', '_glVertexPointer', '_glViewport', '_glWaitSync', '_glWaitSyncAPPLE', '_glWeightPointerOES')

def _render_clean_opengles_tbd(src_sdk=None):
  syms = set(_CLEAN_OPENGLES_BASE_SYMBOLS)
  if src_sdk is not None:
    for rel in ('System/Library/Frameworks/OpenGL.framework/Versions/A/Libraries/libGL.tbd', 'System/Library/Frameworks/OpenGL.framework/Libraries/libGL.tbd'):
      gl_tbd = src_sdk / rel
      if gl_tbd.is_file():
        try:
          for m in re.finditer('\\b(_gl[A-Za-z0-9_]+)\\b', gl_tbd.read_text(encoding='utf-8', errors='ignore')):
            syms.add(m.group(1))
        except OSError:
          pass
        break
  sym_list = ', '.join(sorted(syms))
  tgts = _ac_get_tpl('tpl_288')
  return f"--- !tapi-tbd\ntbd-version:     4\ntargets:         [ {tgts}{_ac_get_tpl('tpl_289')}{tgts} ]\n    symbols:     [ {sym_list} ]\n    objc-classes: [ EAGLContext, EAGLSharegroup ]\n...\n"
_CLEAN_OPENGLES_TBD = _render_clean_opengles_tbd()

def _expand_target_tokens(tokens):
  cleaned = [t.strip() for t in tokens if t.strip()]
  bare = {t.strip('\'"') for t in cleaned}
  has_arm = any((t in _ARM_CATALYST_OR_MAC for t in bare))
  has_x64 = any((t in _X64_CATALYST_OR_MAC for t in bare))
  result = list(cleaned)
  if has_arm:
    for extra in _ARM_IOS_TARGETS:
      if extra not in bare:
        result.append(extra)
        bare.add(extra)
  if has_x64:
    for extra in _X64_IOS_TARGETS:
      if extra not in bare:
        result.append(extra)
        bare.add(extra)
  return result

def _strip_iossupport_and_flatten_versions(text):
  text = _CRYPTEX_IOSSUPPORT_SYS_RE.sub('/System/Library/', text)
  text = _CRYPTEX_IOSSUPPORT_USR_RE.sub('/usr/lib/', text)
  text = _CRYPTEX_IOSSUPPORT_ANY_RE.sub('/', text)
  text = _CRYPTEX_SYS_RE.sub('/System/Library/', text)
  text = _CRYPTEX_USR_RE.sub('/usr/lib/', text)
  text = _CRYPTEX_ANY_RE.sub('/', text)
  text = _IOS_SUPPORT_SYS_RE.sub('/System/Library/', text)
  text = _IOS_SUPPORT_USR_RE.sub('/usr/lib/', text)
  text = _IOS_SUPPORT_ANY_RE.sub('/', text)
  text = _FRAMEWORK_VERSIONS_RE.sub('\\1/', text)
  return text

def _expand_tbd_json(obj):
  if isinstance(obj, list):
    return [_expand_tbd_json(item) for item in obj]
  if isinstance(obj, dict):
    updated = {}
    for key, value in obj.items():
      if key == 'targets' and isinstance(value, list) and all((isinstance(v, str) for v in value)):
        updated[key] = _expand_target_tokens(value)
      elif key == 'target_info' and isinstance(value, list):
        new_entries = []
        seen_targets = set()
        for entry in value:
          if isinstance(entry, dict) and isinstance(entry.get('target'), str):
            seen_targets.add(entry['target'])
          new_entries.append(entry)
        for entry in value:
          if not (isinstance(entry, dict) and isinstance(entry.get('target'), str)):
            continue
          t_name = entry['target']
          extras = _ARM_IOS_TARGETS if t_name in _ARM_CATALYST_OR_MAC else _X64_IOS_TARGETS if t_name in _X64_CATALYST_OR_MAC else ()
          for extra in extras:
            if extra not in seen_targets:
              clone = dict(entry)
              clone['target'] = extra
              new_entries.append(clone)
              seen_targets.add(extra)
        updated[key] = new_entries
      else:
        updated[key] = _expand_tbd_json(value)
    return updated
  return obj

def _expand_tbd_yaml(content):
  lines = content.splitlines()
  out = []
  idx = 0
  total = len(lines)
  while idx < total:
    line = lines[idx]
    flow_start = re.match('^(\\s*(?:-\\s+)?)((?:targets|archs):\\s*)\\[(.*)$', line)
    if flow_start:
      buf_parts = [flow_start.group(3)]
      end_idx = idx
      while ']' not in buf_parts[-1] and end_idx + 1 < total:
        end_idx += 1
        buf_parts.append(lines[end_idx])
      combined = f'{flow_start.group(1)}{flow_start.group(2)}[' + ' '.join((p.strip() for p in buf_parts))
      fm = _YAML_FLOW_ARRAY_RE.match(combined)
      if fm:
        tokens = [t.strip() for t in fm.group(3).split(',') if t.strip()]
        expanded = _expand_target_tokens(tokens)
        out.append(f"{fm.group(1)}{fm.group(2)}[ {', '.join(expanded)} ]{fm.group(4)}")
        idx = end_idx + 1
        continue
    sec_m = _YAML_BLOCK_SECTION_RE.match(line)
    if sec_m:
      out.append(line)
      sec_indent = len(sec_m.group(1))
      j = idx + 1
      block_items = []
      while j < total:
        nxt = lines[j]
        if not nxt.strip():
          out.append(nxt)
          j += 1
          continue
        im = _YAML_BLOCK_ITEM_RE.match(nxt)
        if im and len(im.group(1)) >= sec_indent:
          block_items.append((im.group(1), im.group(2), im.group(3)))
          out.append(nxt)
          j += 1
          continue
        break
      if block_items:
        item_indent = block_items[0][0]
        quote = block_items[0][1]
        orig_tokens = [tok for _, _, tok in block_items]
        expanded = _expand_target_tokens(orig_tokens)
        for extra in expanded[len(orig_tokens):]:
          out.append(f'{item_indent}- {quote}{extra}{quote}')
      idx = j
      continue
    out.append(line)
    idx += 1
  trailing_nl = '\n' if content.endswith('\n') else ''
  return '\n'.join(out) + trailing_nl

def rewrite_tbd_for_ios(content):
  cleaned = sanitize_tbd_content(content)
  cleaned = _strip_iossupport_and_flatten_versions(cleaned)
  stripped = cleaned.lstrip()
  if stripped.startswith('{'):
    try:
      parsed = json.loads(cleaned)
    except json.JSONDecodeError:
      return cleaned
    expanded = _expand_tbd_json(parsed)
    return json.dumps(expanded, indent=2) + '\n'
  return _expand_tbd_yaml(cleaned)

def _derive_ios_version(macos_version, llvm_sys='ios'):
  parts = [p for p in macos_version.strip().split('.') if p.isdigit()]
  if not parts:
    return '2.0' if llvm_sys == 'xros' else '11.0' if llvm_sys == 'watchos' else '18.0'
  major = int(parts[0])
  minor = parts[1] if len(parts) > 1 else '0'
  if major >= 26:
    return f'{major}.{minor}'
  if llvm_sys == 'watchos':
    return f'{max(10, major - 4)}.{minor}' if major >= 14 else '10.0'
  if llvm_sys == 'xros':
    return f'{max(1, major - 13)}.{minor}' if major >= 14 else '2.0'
  if major >= 11:
    return f'{major + 3}.{minor}'
  return '18.0'

def _read_macos_sdk_version(macos_sdk):
  settings = macos_sdk / 'SDKSettings.json'
  if settings.is_file():
    try:
      data = json.loads(settings.read_text(encoding='utf-8'))
      ver = str(data.get('Version') or '').strip()
      if ver:
        return ver
    except Exception:
      pass
  m = re.search('MacOSX(\\d+(?:\\.\\d+)*)\\.sdk', macos_sdk.name)
  return m.group(1) if m else '15.0'

def _remove_path(target):
  if target.is_symlink():
    try:
      target.unlink()
    except (PermissionError, IsADirectoryError, OSError):
      os.rmdir(target)
  elif target.is_file():
    target.unlink()
  elif target.is_dir():
    shutil.rmtree(target)
_CLEAN_OPENGLES_GLTYPES_H = _ac_get_tpl('tpl_267')
_CLEAN_OPENGLES_AVAIL_H = _ac_get_tpl('tpl_268')
_CLEAN_OPENGLES_ES1_GL_H = _ac_get_tpl('tpl_269')
_CLEAN_OPENGLES_ES1_GLEXT_H = _ac_get_tpl('tpl_270')
_CLEAN_OPENGLES_ES2_GL_H = _ac_get_tpl('tpl_271')
_CLEAN_OPENGLES_ES2_GLEXT_H = _ac_get_tpl('tpl_272')
_CLEAN_OPENGLES_ES3_GL_H = _ac_get_tpl('tpl_273')
_CLEAN_OPENGLES_ES3_GLEXT_H = _ac_get_tpl('tpl_274')
_CLEAN_GLKVIEW_H = _ac_get_tpl('tpl_275')
_CLEAN_GLKVIEWCONTROLLER_H = _ac_get_tpl('tpl_276')
_CLEAN_DDUI_TBD = _ac_get_tpl('tpl_277')

def _build_clean_ddui_swiftinterface(target_triple):
  return f"{_ac_get_tpl('tpl_290')}{target_triple}{_ac_get_tpl('tpl_291')}"

def _inject_devicediscoveryui_stub(sdk_dir, *, llvm_sys, ios_version, is_sim):
  if llvm_sys not in ('ios', 'tvos'):
    return
  fw = sdk_dir / 'System' / 'Library' / 'Frameworks' / 'DeviceDiscoveryUI.framework'
  mod_dir = fw / 'Modules' / 'DeviceDiscoveryUI.swiftmodule'
  if (mod_dir / f"arm64-apple-{llvm_sys}{('-simulator' if is_sim else '')}.swiftinterface").is_file():
    return
  mod_dir.mkdir(parents=True, exist_ok=True)
  (fw / 'DeviceDiscoveryUI.tbd').write_text(_CLEAN_DDUI_TBD, encoding='utf-8', newline='\n')
  env_sfx = '-simulator' if is_sim else ''
  arches = ('arm64', 'x86_64') if is_sim else ('arm64', 'arm64e')
  for a in arches:
    triple = f'{a}-apple-{llvm_sys}{ios_version}{env_sfx}'
    iface_name = f'{a}-apple-{llvm_sys}{env_sfx}.swiftinterface'
    (mod_dir / iface_name).write_text(_build_clean_ddui_swiftinterface(triple), encoding='utf-8', newline='\n')
_CLEAN_WATCHKIT_TBD = _ac_get_tpl('tpl_278')
_CLEAN_WATCHKIT_MODULEMAP = _ac_get_tpl('tpl_279')
_CLEAN_WATCHKIT_H = _ac_get_tpl('tpl_280')

def _fix_visionos_header_availability_mismatches(sdk_dir, *, llvm_sys):
  if llvm_sys != 'xros':
    return
  for rel in (Path(_ac_get_tpl('tpl_293')), Path(_ac_get_tpl('tpl_294'))):
    hp = sdk_dir / rel
    if not os.path.lexists(hp):
      continue
    try:
      raw = hp.resolve().read_text(encoding='utf-8', errors='surrogateescape')
    except OSError:
      continue
    updated = raw.replace('API_UNAVAILABLE(ios, macos, tvos)', 'API_UNAVAILABLE(ios, macos, tvos, visionos)')
    if updated != raw:
      parent = hp.parent
      if parent.is_symlink():
        target_dir = parent.resolve()
        parent.unlink()
        parent.mkdir(parents=True, exist_ok=True)
        for child in target_dir.iterdir():
          shutil.copy2(child.resolve(), parent / child.name)
      elif hp.is_symlink():
        hp.unlink()
      hp.write_text(updated, encoding='utf-8', errors='surrogateescape', newline='\n')
  visionos_uikit_classes = ('UIAcceleration', 'UIAccelerometer', 'UIConversationContext', 'UIConversationEntry', 'UILookToScrollInteraction', 'UIMailConversationContext', 'UIMailConversationEntry', 'UIMessageConversationContext', 'UIMessageConversationEntry', 'UISmartReplySuggestion', 'UIWindowSceneGeometryPreferencesVision', 'UIWindowScenePushPlacement', 'UIWindowSceneReplacePlacement')
  for tbd_rel in (Path('System/Library/Frameworks/UIKit.framework/Versions/A/UIKit.tbd'), Path('System/Library/Frameworks/UIKit.framework/UIKit.tbd'), Path('System/Library/PrivateFrameworks/UIKitCore.framework/Versions/A/UIKitCore.tbd'), Path('System/Library/PrivateFrameworks/UIKitCore.framework/UIKitCore.tbd')):
    tp = sdk_dir / tbd_rel
    if tp.is_file() and (not tp.is_symlink()):
      ttxt = tp.read_text(encoding='utf-8', errors='ignore')
      to_add = [c for c in visionos_uikit_classes if c and c not in ttxt]
      if to_add and 'objc-classes:' in ttxt:
        inject_cls = ', '.join(to_add) + ', '
        ridx = ttxt.rfind('objc-classes:')
        bidx = ttxt.find('[ ', ridx)
        if bidx != -1:
          ttxt = ttxt[:bidx + 2] + inject_cls + ttxt[bidx + 2:]
          tp.write_text(ttxt, encoding='utf-8', newline='\n')

def _inject_watchkit_stub(sdk_dir, *, llvm_sys):
  if llvm_sys != 'watchos':
    return
  fw = sdk_dir / 'System' / 'Library' / 'Frameworks' / 'WatchKit.framework'
  hdrs = fw / 'Headers'
  mods = fw / 'Modules'
  hdrs.mkdir(parents=True, exist_ok=True)
  mods.mkdir(parents=True, exist_ok=True)
  (hdrs / 'WatchKit.h').write_text(_CLEAN_WATCHKIT_H, encoding='utf-8', newline='\n')
  (mods / 'module.modulemap').write_text(_CLEAN_WATCHKIT_MODULEMAP, encoding='utf-8', newline='\n')
  (fw / 'WatchKit.tbd').write_text(_CLEAN_WATCHKIT_TBD, encoding='utf-8', newline='\n')

def _inject_opengles_stub(sdk_dir, *, src_sdk=None):
  fw = sdk_dir / 'System' / 'Library' / 'Frameworks' / 'OpenGLES.framework'
  hdrs = fw / 'Headers'
  hdrs.mkdir(parents=True, exist_ok=True)
  (fw / 'Modules').mkdir(parents=True, exist_ok=True)
  (hdrs / 'EAGL.h').write_text(_CLEAN_EAGL_H, encoding='utf-8', newline='\n')
  (hdrs / 'EAGLDrawable.h').write_text(_CLEAN_EAGL_DRAWABLE_H, encoding='utf-8', newline='\n')
  (hdrs / 'gltypes.h').write_text(_CLEAN_OPENGLES_GLTYPES_H, encoding='utf-8', newline='\n')
  (hdrs / 'OpenGLESAvailability.h').write_text(_CLEAN_OPENGLES_AVAIL_H, encoding='utf-8', newline='\n')
  es_headers = {'ES1': (_CLEAN_OPENGLES_ES1_GL_H, _CLEAN_OPENGLES_ES1_GLEXT_H), 'ES2': (_CLEAN_OPENGLES_ES2_GL_H, _CLEAN_OPENGLES_ES2_GLEXT_H), 'ES3': (_CLEAN_OPENGLES_ES3_GL_H, _CLEAN_OPENGLES_ES3_GLEXT_H)}
  for sub, (gl_h, glext_h) in es_headers.items():
    (hdrs / sub).mkdir(parents=True, exist_ok=True)
    (hdrs / sub / 'gl.h').write_text(gl_h, encoding='utf-8', newline='\n')
    (hdrs / sub / 'glext.h').write_text(glext_h, encoding='utf-8', newline='\n')
  (fw / 'Modules' / 'module.modulemap').write_text(_CLEAN_OPENGLES_MODULEMAP, encoding='utf-8', newline='\n')
  (fw / 'OpenGLES.tbd').write_text(_render_clean_opengles_tbd(src_sdk), encoding='utf-8', newline='\n')

def _patch_uikit_uidevice_geometry_import(sdk_dir):
  for rel in (Path('System/Library/Frameworks/UIKit.framework/Headers/UIDevice.h'), Path('System/Library/Frameworks/UIKit.framework/Versions/A/Headers/UIDevice.h')):
    hp = sdk_dir / rel
    if not hp.is_file():
      continue
    raw = hp.read_text(encoding='utf-8', errors='ignore')
    if '<UIKit/UIGeometry.h>' in raw or '#import <UIKit/UIOrientation.h>' not in raw:
      continue
    patched = raw.replace('#import <UIKit/UIOrientation.h>', '#import <UIKit/UIOrientation.h>\n#import <UIKit/UIGeometry.h>', 1)
    if hp.is_symlink():
      hp.unlink()
    hp.write_text(patched, encoding='utf-8', newline='\n')
_IOS26_BACKGROUNDTASKS_CLASSES = ('BGContinuedProcessingTask', 'BGContinuedProcessingTaskRequest')

def _patch_ios_backgroundtasks_tbd(sdk_dir, *, llvm_sys):
  if llvm_sys != 'ios':
    return
  fw = sdk_dir / 'System' / 'Library' / 'Frameworks' / 'BackgroundTasks.framework'
  if not fw.is_dir():
    return
  for tbd_candidate in (fw / 'Versions' / 'A' / 'BackgroundTasks.tbd', fw / 'BackgroundTasks.tbd'):
    if not tbd_candidate.is_file() or tbd_candidate.is_symlink():
      continue
    tbd_txt = tbd_candidate.read_text(encoding='utf-8', errors='ignore')
    to_add = [cls for cls in _IOS26_BACKGROUNDTASKS_CLASSES if cls not in tbd_txt]
    if not to_add or 'objc-classes:' not in tbd_txt:
      continue
    ridx = tbd_txt.rfind('objc-classes:')
    bidx = tbd_txt.find('[', ridx)
    if bidx == -1:
      continue
    patched = tbd_txt[:bidx + 1] + ' ' + ', '.join(to_add) + ',' + tbd_txt[bidx + 1:]
    tbd_candidate.unlink(missing_ok=True)
    tbd_candidate.write_text(patched, encoding='utf-8', newline='\n')

def _inject_glkit_ios_views_stub(sdk_dir, *, llvm_sys):
  if llvm_sys not in ('ios', 'tvos'):
    return
  fw = sdk_dir / 'System' / 'Library' / 'Frameworks' / 'GLKit.framework'
  if not fw.is_dir():
    return
  ver_hdrs = fw / 'Versions' / 'A' / 'Headers'
  hdrs = ver_hdrs if ver_hdrs.is_dir() else fw / 'Headers'
  hdrs.mkdir(parents=True, exist_ok=True)
  top_hdrs = fw / 'Headers'
  for name, body in (('GLKView.h', _CLEAN_GLKVIEW_H), ('GLKViewController.h', _CLEAN_GLKVIEWCONTROLLER_H)):
    dst = hdrs / name
    if not dst.is_file():
      dst.write_text(body, encoding='utf-8', newline='\n')
    if top_hdrs.is_dir() and (not top_hdrs.is_symlink()) and (not (top_hdrs / name).exists()):
      (top_hdrs / name).write_text(body, encoding='utf-8', newline='\n')
  for tbd_candidate in (fw / 'Versions' / 'A' / 'GLKit.tbd', fw / 'GLKit.tbd'):
    if tbd_candidate.is_file() and (not tbd_candidate.is_symlink()):
      tbd_txt = tbd_candidate.read_text(encoding='utf-8', errors='ignore')
      if 'GLKView,' not in tbd_txt and 'GLKView ' not in tbd_txt and ('objc-classes:' in tbd_txt):
        tbd_txt = tbd_txt.replace('objc-classes:    [ ', 'objc-classes:    [ GLKView, GLKViewController, ', 1)
        tbd_candidate.write_text(tbd_txt, encoding='utf-8', newline='\n')
_FW_ANGLE_INCLUDE_LINE_RE = re.compile('^(\\s*#\\s*(?:include|import)\\s*<([A-Za-z0-9_]+)/([^>]+)>[^\\n]*)$')

def _resolve_synth_spec(platform):
  raw = platform.strip().lower()
  key = _PLATFORM_ALIASES.get(raw, raw)
  if key not in _APPLE_SYNTH_SPECS:
    raise ValueError(f'Unsupported Apple SDK synthesis platform: {platform!r}')
  return _APPLE_SYNTH_SPECS[key]

def _ver_tuple(ver_str):
  parts = [int(p) for p in ver_str.split('.') if p.isdigit()]
  while len(parts) < 3:
    parts.append(0)
  return (parts[0], parts[1], parts[2])

def _format_ver_tuple(ver):
  return f'{ver[0]}.{ver[1]}.{ver[2]}' if ver[2] > 0 else f'{ver[0]}.{ver[1]}'

def _strip_quoted_strings(text):
  return _QUOTED_STR_RE.sub('', text)

def _map_macos_to_ios_tuple(mac_ver_str, avail_os='iOS'):
  maj, min_, _patch = _ver_tuple(mac_ver_str)
  if avail_os == 'visionOS':
    if maj >= 26:
      return (maj, min_, 0)
    if maj >= 15:
      return (2, 0, 0)
    return (1, 0, 0)
  if avail_os == 'watchOS':
    if maj >= 26:
      return (maj, min_, 0)
    if maj >= 11:
      return max((7, 0, 0), (maj - 4, min_, 0))
    return (9, 0, 0)
  if maj == 11:
    return (14, min_, 0)
  if maj == 12:
    return (15, min_, 0)
  if maj == 13:
    return (16, min_, 0)
  if maj == 14:
    return (17, min_, 0)
  if maj == 15:
    return (18, min_, 0)
  if maj >= 26:
    return (maj, min_, 0)
  return (13, 0, 0)

def _split_leading_attrs(line):
  n = len(line)
  i = 0
  while i < n and line[i] in ' \t':
    i += 1
  if i >= n or line[i] != '@':
    return ('', line)
  while i < n:
    if line[i] == '@':
      i += 1
      if i >= n or not (line[i].isalpha() or line[i] == '_'):
        return ('', line)
      while i < n and (line[i].isalnum() or line[i] == '_'):
        i += 1
      if i < n and line[i] == '(':
        depth = 1
        i += 1
        in_str = False
        while i < n and depth > 0:
          ch = line[i]
          if in_str:
            if ch == '\\' and i + 1 < n:
              i += 2
              continue
            if ch == '"':
              in_str = False
          elif ch == '"':
            in_str = True
          elif ch == '(':
            depth += 1
          elif ch == ')':
            depth -= 1
          i += 1
      while i < n and line[i] in ' \t':
        i += 1
      continue
    break
  return (line[:i], line[i:])

def _is_pure_attr_line(line):
  attr_prefix, rest = _split_leading_attrs(line)
  rest_s = rest.lstrip()
  return bool(attr_prefix.strip()) and (not rest_s or rest_s.startswith('//'))

def _paren_delta_outside_strings(line):
  delta = 0
  i = 0
  n = len(line)
  in_str = False
  while i < n:
    ch = line[i]
    if in_str:
      if ch == '\\' and i + 1 < n:
        i += 2
        continue
      if ch == '"':
        in_str = False
      i += 1
      continue
    if ch == '/' and i + 1 < n and (line[i + 1] == '/'):
      break
    if ch == '"':
      in_str = True
    elif ch == '(':
      delta += 1
    elif ch == ')':
      delta -= 1
    i += 1
  return delta

def _pop_preceding_attrs(out_lines):
  while out_lines:
    last = out_lines[-1]
    if _is_pure_attr_line(last):
      out_lines.pop()
      continue
    if last.rstrip().endswith(')'):
      depth = 0
      idx = len(out_lines) - 1
      matched = False
      while idx >= 0:
        cur = out_lines[idx]
        depth += _paren_delta_outside_strings(cur)
        if cur.lstrip().startswith('@') and depth == 0:
          matched = True
          break
        if depth >= 0:
          break
        idx -= 1
      if matched:
        del out_lines[idx:]
        continue
    break

def _strip_swiftui_wrapper_macros(lines):
  out_lines = []
  i = 0
  n = len(lines)
  while i < n:
    line = lines[i]
    if line.lstrip().startswith('//') or not _SWIFTUI_WRAPPER_MACRO_DECL_RE.search(line):
      out_lines.append(line)
      i += 1
      continue
    max_j = min(n - 1, i + 11)
    j = i
    seen_eq = False
    paren_depth = 0
    while j <= max_j:
      cur = lines[j]
      if j > i:
        s = cur.lstrip()
        if s.startswith(('}', '#endif', '#else')) or _TOP_LEVEL_DECL_START_RE.match(cur):
          j -= 1
          break
      if not seen_eq and '=' in _strip_quoted_strings(cur):
        seen_eq = True
        eq_idx = cur.find('=')
        paren_depth += _paren_delta_outside_strings(cur[eq_idx + 1:])
      elif seen_eq:
        paren_depth += _paren_delta_outside_strings(cur)
      if seen_eq and paren_depth <= 0:
        break
      j += 1
    end_idx = min(j, n - 1)
    joined = '\n'.join(lines[i:end_idx + 1])
    if 'SwiftUIMacros' in joined or 'externalMacro' in joined:
      _pop_preceding_attrs(out_lines)
      i = end_idx + 1
      continue
    out_lines.append(line)
    i += 1
  return out_lines

def _scan_braces_outside_strings(line):
  braces = []
  i = 0
  n = len(line)
  in_str = False
  in_block_comment = False
  while i < n:
    ch = line[i]
    if in_block_comment:
      if ch == '*' and i + 1 < n and (line[i + 1] == '/'):
        in_block_comment = False
        i += 2
        continue
      i += 1
      continue
    if in_str:
      if ch == '\\' and i + 1 < n:
        i += 2
        continue
      if ch == '"':
        in_str = False
      i += 1
      continue
    if ch == '/' and i + 1 < n and (line[i + 1] == '/'):
      break
    if ch == '/' and i + 1 < n and (line[i + 1] == '*'):
      in_block_comment = True
      i += 2
      continue
    if ch == '"':
      in_str = True
    elif ch in ('{', '}'):
      braces.append(ch)
    i += 1
  return braces

def _normalize_ios_availability(lines, *, avail_os='iOS'):
  scope_stack = []
  pending_attrs = []
  result = []
  os_word_re = re.compile(f'\\b{re.escape(avail_os)}\\b')
  os_ver_re = re.compile(f'\\b{re.escape(avail_os)}\\s+([0-9]+(?:\\.[0-9]+)*)\\b')
  os_unavail_re = re.compile(f'^\\s*{re.escape(avail_os)}\\s*,.*\\bunavailable\\b')
  floor_tuple = (1, 0, 0) if avail_os == 'visionOS' else (9, 0, 0) if avail_os == 'watchOS' else (13, 0, 0)

  def _rewrite_attr_text(text, eff_base_min):
    best_min = eff_base_min

    def _repl(match):
      nonlocal best_min
      inner = match.group(1)
      stripped = _strip_quoted_strings(inner)
      if '*' not in stripped.split(',') and (not re.search(',\\s*\\*\\s*$', stripped)):
        return match.group(0)
      if _AVAIL_KEYWORD_RE.search(stripped):
        return match.group(0)
      if os_word_re.search(stripped):
        return match.group(0)
      m_cat = _MACCATALYST_VER_TOKEN_RE.search(stripped)
      m_mac = _MACOS_VER_TOKEN_RE.search(stripped)
      m_ios = _IOS_VER_TOKEN_RE.search(stripped)
      if m_cat and avail_os in ('iOS', 'tvOS'):
        mapped = _ver_tuple(m_cat.group(1))
        token_re = _MACCATALYST_VER_TOKEN_RE
      elif m_mac:
        mapped = _map_macos_to_ios_tuple(m_mac.group(1), avail_os=avail_os)
        token_re = _MACOS_VER_TOKEN_RE
      elif m_ios:
        ios_maj, ios_min, _ = _ver_tuple(m_ios.group(1))
        if avail_os == 'visionOS':
          mapped = (ios_maj, ios_min, 0) if ios_maj >= 26 else (2, 0, 0) if ios_maj >= 18 else (1, 0, 0)
        elif avail_os == 'watchOS':
          mapped = (ios_maj, ios_min, 0) if ios_maj >= 26 else max((9, 0, 0), (ios_maj - 7, ios_min, 0))
        else:
          mapped = (ios_maj, ios_min, 0)
        token_re = _IOS_VER_TOKEN_RE
      else:
        return match.group(0)
      candidates = [mapped, floor_tuple]
      if eff_base_min is not None:
        candidates.append(eff_base_min)
      eff_tuple = max(candidates)
      if best_min is None or eff_tuple > best_min:
        best_min = eff_tuple
      os_clause = f', {avail_os} {_format_ver_tuple(eff_tuple)}'
      new_inner = token_re.sub(lambda tm: f'{tm.group(0)}{os_clause}', inner, count=1)
      return f'@available({new_inner})'
    return (_AVAIL_ATTR_RE.sub(_repl, text), best_min)
  for line in lines:
    stripped_line = line.strip()
    if not stripped_line or stripped_line.startswith('//') or stripped_line.startswith(('#if', '#else', '#elseif', '#endif')):
      if pending_attrs:
        result.extend(pending_attrs)
        pending_attrs.clear()
      result.append(line)
      continue
    attr_prefix, rest = _split_leading_attrs(line)
    rest_stripped = rest.lstrip()
    if attr_prefix.strip() and (not rest_stripped or rest_stripped.startswith('//')):
      pending_attrs.append(line)
      continue
    group_texts = [*pending_attrs]
    if attr_prefix.strip():
      group_texts.append(attr_prefix)
    group_ios_unavail = False
    group_explicit_ios = None
    for gt in group_texts:
      for am in _AVAIL_ATTR_RE.finditer(gt):
        s_inner = _strip_quoted_strings(am.group(1))
        if os_unavail_re.match(s_inner):
          group_ios_unavail = True
        elif ('*' in s_inner.split(',') or re.search(',\\s*\\*\\s*$', s_inner)) and (not _AVAIL_KEYWORD_RE.search(s_inner)):
          mi = os_ver_re.search(s_inner)
          if mi:
            vt = _ver_tuple(mi.group(1))
            if group_explicit_ios is None or vt > group_explicit_ios:
              group_explicit_ios = vt
    enc_unavail = any((u for u, _ in scope_stack))
    enc_min_ios = max((m for _, m in scope_stack if m is not None), default=None)
    eff_unavail = enc_unavail or group_ios_unavail
    eff_base_candidates = [v for v in (enc_min_ios, group_explicit_ios) if v is not None]
    eff_base_min = max(eff_base_candidates) if eff_base_candidates else None
    decl_min_ios = eff_base_min
    if not eff_unavail and group_texts:
      new_pending = []
      for pl in pending_attrs:
        rw_pl, decl_min_ios = _rewrite_attr_text(pl, decl_min_ios)
        new_pending.append(rw_pl)
      pending_attrs = new_pending
      if attr_prefix.strip():
        attr_prefix, decl_min_ios = _rewrite_attr_text(attr_prefix, decl_min_ios)
    if pending_attrs:
      result.extend(pending_attrs)
      pending_attrs.clear()
    result.append(attr_prefix + rest)
    for br in _scan_braces_outside_strings(line):
      if br == '{':
        scope_stack.append((eff_unavail, decl_min_ios))
      elif br == '}' and scope_stack:
        scope_stack.pop()
  if pending_attrs:
    result.extend(pending_attrs)
  return result

def _ensure_originally_defined_in_for_os(lines, *, avail_os):
  if avail_os not in ('tvOS', 'watchOS', 'visionOS'):
    return lines
  move_ver_map = {'tvOS': ('13.0', '18.0', (18, 0)), 'watchOS': ('6.0', '11.0', (11, 0)), 'visionOS': ('1.0', '2.0', (2, 0))}
  default_intro, target_ver_str, target_ver_tup = move_ver_map[avail_os]
  avail_ver_re = re.compile(f'\\b{re.escape(avail_os)}\\s+([0-9]+(?:\\.[0-9]+)*)')
  orig_re = re.compile(_ac_get_tpl('tpl_292'))
  out = []
  brace_depth = 0
  ext_avail_line_idx = None
  i = 0
  n = len(lines)
  while i < n:
    m = orig_re.match(lines[i])
    if not m:
      ln = lines[i]
      if brace_depth == 0 and re.match('^\\s*(?:public\\s+)?extension\\s+', ln):
        ext_avail_line_idx = None
        k = len(out) - 1
        while k >= 0 and out[k].lstrip().startswith('@'):
          if '@available(' in out[k] and ', *)' in out[k] and ('unavailable' not in out[k]):
            ext_avail_line_idx = k
            break
          k -= 1
      brace_depth += ln.count('{') - ln.count('}')
      if brace_depth <= 0:
        brace_depth = 0
        ext_avail_line_idx = None
      out.append(ln)
      i += 1
      continue
    indent = m.group(1)
    mod_name = m.group(2)
    block = []
    seen_oses = set()
    back_indices = []
    k = len(out) - 1
    while k >= 0 and out[k].lstrip().startswith('@'):
      back_indices.append(k)
      k -= 1
    back_indices.reverse()
    while i < n:
      s_strip = lines[i].lstrip()
      m_cur = orig_re.match(lines[i])
      if m_cur:
        seen_oses.add(m_cur.group(3))
        block.append(lines[i])
        i += 1
      elif s_strip.startswith('@'):
        block.append(lines[i])
        i += 1
      else:
        break
    avail_only_lines = [out[idx_o] for idx_o in back_indices if '@available' in out[idx_o] and '@_originallyDefinedIn' not in out[idx_o]] + [bln for bln in block if '@available' in bln and '@_originallyDefinedIn' not in bln]
    has_unavail = any((f'{avail_os}, unavailable' in aln for aln in avail_only_lines))
    os_avail_matches = [tuple((int(x) for x in vm.group(1).split('.'))) for aln in avail_only_lines if 'unavailable' not in aln for vm in avail_ver_re.finditer(aln)]
    if has_unavail:
      block = [bln for bln in block if not (orig_re.match(bln) and orig_re.match(bln).group(3) == avail_os)]
      out.extend(block)
      continue
    if not os_avail_matches:
      patched_avail = False
      for idx_o in back_indices:
        if '@available(' in out[idx_o] and ', *)' in out[idx_o] and ('unavailable' not in out[idx_o]):
          out[idx_o] = out[idx_o].replace(', *)', f', {avail_os} {default_intro}, *)', 1)
          patched_avail = True
          break
      if not patched_avail:
        for idx_b, bln in enumerate(block):
          if '@available(' in bln and ', *)' in bln and ('unavailable' not in bln):
            block[idx_b] = bln.replace(', *)', f', {avail_os} {default_intro}, *)', 1)
            patched_avail = True
            break
      if not patched_avail:
        block.insert(0, f'{indent}@available({avail_os} {default_intro}, *)')
      os_avail_matches = [tuple((int(x) for x in default_intro.split('.')))]
    if brace_depth > 0 and ext_avail_line_idx is not None:
      ext_ln = out[ext_avail_line_idx]
      if not avail_ver_re.search(ext_ln) and ', *)' in ext_ln:
        out[ext_avail_line_idx] = ext_ln.replace(', *)', f', {avail_os} {default_intro}, *)', 1)
    min_intro = min(os_avail_matches)
    padded_intro = (min_intro + (0, 0))[:2]
    cleaned_block = []
    kept_avail_os = False
    for bln in block:
      mb = orig_re.match(bln)
      if mb and mb.group(3) == avail_os:
        orig_tup = (tuple((int(x) for x in mb.group(4).split('.'))) + (0, 0))[:2]
        if orig_tup <= padded_intro:
          continue
        kept_avail_os = True
      cleaned_block.append(bln)
    block = cleaned_block
    if not kept_avail_os and padded_intro < target_ver_tup and ('iOS' in seen_oses or 'macOS' in seen_oses):
      last_orig_idx = 0
      for idx_b, bln in enumerate(block):
        if orig_re.match(bln):
          last_orig_idx = idx_b
      block.insert(last_orig_idx + 1, f'{indent}@_originallyDefinedIn(module: "{mod_name}", {avail_os} {target_ver_str})')
    out.extend(block)
  return out
_VISIONOS_REALITYKIT_SWIFTUI_OVERLAY = _ac_get_tpl('tpl_281')
_VISIONOS_SWIFTUI_SPATIAL_OVERLAY = _ac_get_tpl('tpl_282')

def rewrite_swiftinterface_for_ios(content, *, out_arch, ios_version, simulator=False, min_ios_version='13.0', llvm_sys='ios', avail_os='iOS', fw_stem=''):
  env_suffix = '-simulator' if simulator else ''
  fallback_ver = ios_version or min_ios_version
  min_floor = (1, 0, 0) if llvm_sys == 'xros' else (9, 0, 0) if llvm_sys == 'watchos' else (13, 0, 0)
  out_lines = []

  def _replace_target(match):
    prefix, os_name, ver = (match.group(1), match.group(2), match.group(3))
    if os_name != llvm_sys or not ver or _ver_tuple(ver) < min_floor:
      eff_ver = fallback_ver
    else:
      eff_ver = ver
    return f'{prefix}{out_arch}-apple-{llvm_sys}{eff_ver}{env_suffix}'
  skip_nscontrol_ext = False
  nscontrol_brace_depth = 0
  for line in content.splitlines():
    if skip_nscontrol_ext:
      nscontrol_brace_depth += line.count('{') - line.count('}')
      if nscontrol_brace_depth <= 0:
        skip_nscontrol_ext = False
      continue
    if re.match(_ac_get_tpl('tpl_295'), line) or (llvm_sys == 'xros' and ('ARMeshAnchor' in line or re.search('\\b(?:__)?ARView(?:DelegatePrivate|Base)?\\b', line) is not None)) or re.search(_ac_get_tpl('tpl_297'), line) is not None or (llvm_sys == 'xros' and re.match('^\\s*extension\\s+ARKit(?:::|\\.)AR[A-Z]', line) is not None) or (llvm_sys in ('watchos', 'tvos', 'xros') and ('AVCaption' in line or 'AVMutableCaption' in line or 'AVLegibleMediaOptionsMenuController' in line or ('AVCaptureEvent' in line) or (llvm_sys == 'watchos' and 'MKSelectionAccessory' in line) or (llvm_sys in ('watchos', 'tvos') and ('LookAroundPreview' in line or 'MKLookAround' in line or 'lookAroundViewer' in line)))):
      _pop_preceding_attrs(out_lines)
      nscontrol_brace_depth = line.count('{') - line.count('}')
      if nscontrol_brace_depth > 0:
        skip_nscontrol_ext = True
      continue
    if 'NSControl.ControlSize' in line and re.match('^\\s*public\\s+init\\s*\\(', line):
      _pop_preceding_attrs(out_lines)
      continue
    if (any((tok in line for tok in ('Security::SecTask', 'Security.SecTask', 'Security::SecStaticCode', 'Security.SecStaticCode', 'Security::SecCode,', 'Security.SecCode,'))) or (llvm_sys in ('watchos', 'tvos', 'xros') and ('AVCaption' in line or 'AVMutableCaption' in line or (llvm_sys == 'watchos' and 'MKSelectionAccessory' in line) or (llvm_sys in ('watchos', 'tvos') and ('LookAroundPreview' in line or 'MKLookAround' in line or 'lookAroundViewer' in line))))) and '{' not in line:
      _pop_preceding_attrs(out_lines)
      continue
    m = _SWIFT_FLAGS_LINE_RE.match(line)
    if m:
      prefix, flags = (m.group(1), m.group(2))
      flags, count = _SWIFT_TARGET_ANY_RE.subn(_replace_target, flags)
      if count == 0 and '-ignorable' not in prefix:
        flags = f' -target {out_arch}-apple-{llvm_sys}{fallback_ver}{env_suffix}{flags}'
      flags = _SWIFT_TARGET_ARCH_VARIANT_RE.sub('', flags)
      flags = _SWIFT_TARGET_VARIANT_RE.sub('', flags)
      flags = _sanitize_swift_module_flags(flags)
      flags = _strip_iossupport_and_flatten_versions(flags)
      out_lines.append(f'{prefix}{flags}')
    else:
      out_lines.append(line)
  out_lines = _strip_swiftui_wrapper_macros(out_lines)
  if llvm_sys in ('watchos', 'tvos', 'xros'):
    out_lines = [re.sub('@backDeployed\\s*\\([^)]*\\)\\s*', '', ln) for ln in out_lines]
  if llvm_sys == 'watchos' and fw_stem == 'SwiftUI':
    joined_sw = '\n'.join(out_lines)
    joined_sw = re.sub('get\\s*\\{\\s*\\.navigationBar(?:Leading|Trailing)\\s*\\}', 'get', joined_sw)
    if 'import WatchKit' not in joined_sw:
      joined_sw = joined_sw.replace('import Swift\n', 'import Swift\n@_exported import WatchKit\n', 1)
    out_lines = joined_sw.splitlines()
  if llvm_sys == 'watchos':

    def _align_watch8(m):
      inner = m.group(1)
      m_ios = re.search('\\biOS\\s+([0-9]+)(?:\\.([0-9]+))?', inner)
      if m_ios and 17 <= int(m_ios.group(1)) <= 18 and re.search('\\bwatchOS\\s+[1-8](?:\\.[0-9]+)?\\b', inner):
        w_maj = max(10, int(m_ios.group(1)) - 7)
        w_min = int(m_ios.group(2) or '0')
        inner = re.sub('\\bwatchOS\\s+[1-8](?:\\.[0-9]+)?\\b', f'watchOS {w_maj}.{w_min}', inner)
      return f'@available({inner})'
    fixed_w = []
    recent_ios_unavail = False
    for ln in out_lines:
      s_ln = ln.strip()
      if re.search('@available\\(\\s*iOS\\s*,\\s*unavailable', s_ln):
        recent_ios_unavail = True
      if fw_stem == 'UIKit' and (not recent_ios_unavail):
        ln = re.sub('@available\\(\\s*watchOS\\s*,\\s*unavailable[^)]*\\)\\s*', '', ln)
      elif fw_stem == 'SwiftUI' and re.match(_ac_get_tpl('tpl_298'), s_ln):
        fixed_w.append('@available(watchOS, unavailable)')
      ln = re.sub('@available\\(([^)]*\\bwatchOS\\s+[0-9]+[^)]*)\\)', _align_watch8, ln)
      if s_ln and (not s_ln.startswith('@')):
        recent_ios_unavail = False
      if ln.strip():
        fixed_w.append(ln)
    out_lines = fixed_w
  if llvm_sys == 'tvos' and fw_stem == 'UIKit':
    fixed_tv = []
    recent_ios_unavail = False
    for ln in out_lines:
      s_ln = ln.strip()
      if re.search('@available\\(\\s*iOS\\s*,\\s*unavailable', s_ln):
        recent_ios_unavail = True
      if not recent_ios_unavail:
        ln = re.sub('@available\\(\\s*tvOS\\s*,\\s*unavailable[^)]*\\)\\s*', '', ln)
      if s_ln and (not s_ln.startswith('@')):
        recent_ios_unavail = False
      if ln.strip():
        fixed_tv.append(ln)
    out_lines = fixed_tv
  out_lines = _normalize_ios_availability(out_lines, avail_os=avail_os)
  out_lines = _ensure_originally_defined_in_for_os(out_lines, avail_os=avail_os)
  if llvm_sys == 'xros' and fw_stem == 'SwiftUI' and ('struct PreviewWindowStyle' not in content):
    out_lines.append(_VISIONOS_SWIFTUI_SPATIAL_OVERLAY.strip())
  if llvm_sys == 'xros' and fw_stem == '_RealityKit_SwiftUI' and ('struct RealityViewContent ' not in content):
    out_lines.append(_VISIONOS_REALITYKIT_SWIFTUI_OVERLAY.strip())
  trailing_nl = '\n' if content.endswith('\n') else ''
  return '\n'.join(out_lines) + trailing_nl

def rewrite_swiftinterface_for_macos(content, *, out_arch, min_macos_version='13.0'):
  out_lines = []

  def _replace_mac_target(match):
    prefix, ver = (match.group(1), match.group(2))
    eff_ver = ver if ver else min_macos_version
    return f'{prefix}{out_arch}-apple-macos{eff_ver}'
  for line in content.splitlines():
    m = _SWIFT_FLAGS_LINE_RE.match(line)
    if m:
      prefix, flags = (m.group(1), m.group(2))
      flags = _SWIFT_TARGET_MACOS_ONLY_RE.sub(_replace_mac_target, flags)
      flags = _SWIFT_TARGET_ARCH_VARIANT_RE.sub('', flags)
      flags = _SWIFT_TARGET_VARIANT_RE.sub('', flags)
      flags = _sanitize_swift_module_flags(flags)
      out_lines.append(f'{prefix}{flags}')
    else:
      out_lines.append(line)
  out_lines = _strip_swiftui_wrapper_macros(out_lines)
  trailing_nl = '\n' if content.endswith('\n') else ''
  return '\n'.join(out_lines) + trailing_nl

def sanitize_macos_sdk_for_swift(sdk_path, *, min_macos_version='13.0', force=False):
  sdk_root = Path(sdk_path).resolve()
  if not sdk_root.is_dir():
    return 0
  marker = sdk_root / _MACOS_SWIFT_SANITIZE_MARKER
  expected = f'schema=5\nmin_macos={min_macos_version}\n'
  if not force and marker.is_file():
    try:
      if marker.read_text(encoding='utf-8') == expected:
        return 0
    except OSError:
      pass
  _prune_duplicate_usr_swiftmodules(sdk_root)
  roots = (sdk_root / 'System' / 'Library' / 'Frameworks', sdk_root / 'System' / 'Library' / 'PrivateFrameworks', sdk_root / 'System' / 'Library' / 'SubFrameworks', sdk_root / 'usr' / 'lib' / 'swift')
  visited_swiftmods = set()
  rewritten = 0
  for root in roots:
    if not root.is_dir():
      continue
    for cur_str, dirnames, _filenames in os.walk(root, followlinks=False):
      cur = Path(cur_str)
      next_dirs = []
      for dname in sorted(dirnames):
        cand_dir = cur / dname
        if dname.endswith('.swiftmodule'):
          try:
            resolved_mod = cand_dir.resolve()
          except OSError:
            continue
          if not resolved_mod.is_dir() or resolved_mod in visited_swiftmods or (not resolved_mod.is_relative_to(sdk_root)):
            continue
          visited_swiftmods.add(resolved_mod)
          arm64_src = None
          for cand_name in ('arm64-apple-macos.swiftinterface', 'arm64e-apple-macos.swiftinterface', 'arm64e.x1-apple-macos.swiftinterface'):
            c = resolved_mod / cand_name
            if c.is_file() or c.is_symlink():
              arm64_src = c
              break
          arm64_raw = ''
          if arm64_src is not None:
            try:
              rs = arm64_src.resolve()
              if rs.is_file():
                arm64_raw = rs.read_text(encoding='utf-8', errors='surrogateescape')
            except OSError:
              arm64_raw = ''
          for out_arch, fname in (('arm64e', 'arm64e-apple-macos.swiftinterface'), ('x86_64', 'x86_64-apple-macos.swiftinterface')):
            target_file = resolved_mod / fname
            if target_file.is_file() or target_file.is_symlink():
              try:
                rt = target_file.resolve()
                if not rt.is_file():
                  continue
                raw = rt.read_text(encoding='utf-8', errors='surrogateescape')
                cleaned = rewrite_swiftinterface_for_macos(raw, out_arch=out_arch, min_macos_version=min_macos_version)
                if target_file.is_symlink():
                  target_file.unlink()
                target_file.write_text(cleaned, encoding='utf-8', errors='surrogateescape', newline='\n')
                rewritten += 1
              except OSError:
                continue
          if arm64_raw:
            try:
              cleaned_arm64 = rewrite_swiftinterface_for_macos(arm64_raw, out_arch='arm64', min_macos_version=min_macos_version)
              dst_arm64 = resolved_mod / 'arm64-apple-macos.swiftinterface'
              if dst_arm64.exists() or dst_arm64.is_symlink():
                dst_arm64.unlink()
              dst_arm64.write_text(cleaned_arm64, encoding='utf-8', errors='surrogateescape', newline='\n')
              rewritten += 1
            except OSError:
              pass
          for entry in list(resolved_mod.iterdir()):
            if entry.name.startswith('arm64e.x1-'):
              _remove_path(entry)
        elif not cand_dir.is_symlink():
          next_dirs.append(dname)
      dirnames[:] = next_dirs
  try:
    marker.write_text(expected, encoding='utf-8', newline='\n')
  except OSError:
    pass
  log_info(f'Sanitized {sdk_root.name} for Swift 6.4.4 (min_macos={min_macos_version}, swiftinterfaces={rewritten})')
  return rewritten

def _reexport_coreaudio_in_audio_swiftinterfaces(sdk_dir):
  ca_dir = sdk_dir / 'usr' / 'lib' / 'swift' / 'CoreAudio.swiftmodule'
  if not ca_dir.is_dir():
    return 0
  patched = 0
  for fw in ('AVFAudio', 'AVFoundation', 'AudioToolbox', 'CoreMedia', 'CoreAudioTypes'):
    cands = [sdk_dir / 'System' / 'Library' / 'Frameworks' / f'{fw}.framework' / 'Modules' / f'{fw}.swiftmodule', sdk_dir / 'System' / 'Library' / 'PrivateFrameworks' / f'{fw}.framework' / 'Modules' / f'{fw}.swiftmodule', sdk_dir / 'usr' / 'lib' / 'swift' / f'{fw}.swiftmodule']
    for sm_dir in cands:
      if not sm_dir.is_dir():
        continue
      for bin_mod in list(sm_dir.glob('*.swiftmodule')):
        if bin_mod.is_file():
          bin_mod.unlink()
      for sif in sorted(sm_dir.glob('*.swiftinterface')):
        try:
          txt = sif.read_text(encoding='utf-8', errors='surrogateescape')
        except OSError:
          continue
        if '@_exported import CoreAudio' not in txt and 'import Swift\n' in txt:
          txt = txt.replace('import Swift\n', 'import Swift\n@_exported import CoreAudio\n', 1)
          sif.write_text(txt, encoding='utf-8', errors='surrogateescape', newline='\n')
          patched += 1
  return patched
_MACOS_ONLY_FRAMEWORK_NAMES = frozenset({'AppKit', 'Cocoa', 'Automator', 'AppleScriptKit', 'AppleScriptObjC', 'InstallerPlugins', 'PreferencePanes', 'ScreenSaver', 'ScriptingBridge', 'SecurityInterface', 'SecurityUI'})

def _prune_macos_only_frameworks(sdk_dir, *, llvm_sys='ios'):
  for rel in (Path('System/Library/Frameworks'), Path('System/Library/SubFrameworks'), Path('System/Library/PrivateFrameworks')):
    fdir = sdk_dir / rel
    if not fdir.is_dir():
      continue
    for entry in list(fdir.iterdir()):
      if not entry.name.endswith('.framework'):
        continue
      stem = entry.name[:-10]
      if stem in _MACOS_ONLY_FRAMEWORK_NAMES or stem.endswith('_AppKit'):
        _remove_path(entry)
      elif stem in _MACOS_ONLY_FRAMEWORKS:
        for tbd_p in list(entry.rglob('*.tbd')):
          _remove_path(tbd_p)
        for mod_p in [entry / 'Modules', *entry.glob('Versions/*/Modules')]:
          if mod_p.exists() or mod_p.is_symlink():
            _remove_path(mod_p)
  usr_swift = sdk_dir / 'usr' / 'lib' / 'swift'
  if usr_swift.is_dir():
    for pat in ('AppKit.swiftmodule', '*_AppKit.swiftmodule', 'libswiftAppKit.tbd'):
      for item in list(usr_swift.glob(pat)):
        _remove_path(item)
    for fw_name in _MACOS_ONLY_FRAMEWORKS:
      for item in (usr_swift / f'{fw_name}.swiftmodule', usr_swift / f'libswift{fw_name}.tbd'):
        if item.exists() or item.is_symlink():
          _remove_path(item)
  if llvm_sys in ('watchos', 'tvos'):
    for omit_fw in ('FileProvider', 'AVKit', '_AVKit_SwiftUI') if llvm_sys == 'watchos' else ('FileProvider',):
      fw_p = sdk_dir / f'System/Library/Frameworks/{omit_fw}.framework'
      if fw_p.is_dir():
        for sm in [fw_p / f'Modules/{omit_fw}.swiftmodule', *fw_p.glob(f'Versions/*/Modules/{omit_fw}.swiftmodule'), fw_p / f'Modules/{omit_fw}.swiftcrossimport', *fw_p.glob(f'Versions/*/Modules/{omit_fw}.swiftcrossimport')]:
          if sm.exists() or sm.is_symlink():
            _remove_path(sm)

def _relax_embedded_c_unavailability(sdk_dir, *, llvm_sys):
  if llvm_sys not in ('watchos', 'tvos'):
    return
  from src.host_adapter import is_flat_sdk_requested
  allow_symlinks = os.name != 'nt' and (not is_flat_sdk_requested())
  inc = sdk_dir / 'usr' / 'include'
  if not inc.exists():
    return
  if inc.is_symlink():
    target = inc.resolve()
    inc.unlink()
    inc.mkdir(parents=True, exist_ok=True)
    for child in target.iterdir():
      dst_c = inc / child.name
      if allow_symlinks:
        try:
          os.symlink(child, dst_c)
          continue
        except OSError:
          pass
      if child.is_dir():
        shutil.copytree(child, dst_c, symlinks=False, dirs_exist_ok=True)
      else:
        shutil.copy2(child, dst_c)
  intro_ver = '2.0' if llvm_sys == 'watchos' else '9.0'
  for rel_name, repls in (('AvailabilityInternal.h', ((f'{llvm_sys},unavailable', f'{llvm_sys},introduced={intro_ver}'), (f'{llvm_sys},introduced=x,deprecated=y,obsoleted=z', f'{llvm_sys},introduced=x,deprecated=y'))), ('Availability.h', ((f'__OS_AVAILABILITY({llvm_sys},unavailable)', ''),))):
    hp = inc / rel_name
    if not hp.exists():
      continue
    try:
      raw = hp.resolve().read_text(encoding='utf-8', errors='surrogateescape')
    except OSError:
      continue
    updated = raw
    for old_s, new_s in repls:
      updated = updated.replace(old_s, new_s)
    if updated != raw:
      if hp.is_symlink():
        hp.unlink()
      hp.write_text(updated, encoding='utf-8', errors='surrogateescape', newline='\n')

  def _materialize_writable_dir(dir_path):
    cur_anc = []
    p_c = dir_path
    while p_c != sdk_dir and sdk_dir in p_c.parents:
      cur_anc.append(p_c)
      p_c = p_c.parent
    for anc in reversed(cur_anc):
      if anc.is_symlink():
        t_dir = anc.resolve()
        anc.unlink()
        anc.mkdir(parents=True, exist_ok=True)
        for ch in t_dir.iterdir():
          dst_ch = anc / ch.name
          if allow_symlinks:
            try:
              os.symlink(ch, dst_ch)
              continue
            except OSError:
              pass
          if ch.is_dir():
            shutil.copytree(ch, dst_ch, symlinks=False, dirs_exist_ok=True)
          else:
            shutil.copy2(ch, dst_ch)
  if llvm_sys == 'tvos':
    utp_h = sdk_dir / 'System/Library/Frameworks/UIKit.framework/Headers/UITargetedPreview.h'
    if utp_h.exists():
      try:
        raw_u = utp_h.resolve().read_text(encoding='utf-8', errors='surrogateescape')
        upd_u = raw_u.replace('tvos(17.0)', 'tvos(13.0)')
        if upd_u != raw_u:
          _materialize_writable_dir(utp_h.parent)
          if utp_h.is_symlink():
            utp_h.unlink()
          utp_h.write_text(upd_u, encoding='utf-8', errors='surrogateescape', newline='\n')
      except OSError:
        pass
    avp_add_h = sdk_dir / 'System/Library/Frameworks/AVKit.framework/Headers/AVPlayerItem+AVKitAdditions.h'
    if avp_add_h.exists():
      try:
        raw_avp = avp_add_h.resolve().read_text(encoding='utf-8', errors='surrogateescape')
        upd_avp = raw_avp.replace('API_AVAILABLE(ios(12.2), visionos(1.0))', 'API_AVAILABLE(ios(12.2), tvos(9.0), visionos(1.0))').replace('API_AVAILABLE(ios(16.0), visionos(1.0))', 'API_AVAILABLE(ios(16.0), tvos(9.0), visionos(1.0))')
        _materialize_writable_dir(avp_add_h.parent)
        if upd_avp != raw_avp:
          if avp_add_h.is_symlink():
            avp_add_h.unlink()
          avp_add_h.write_text(upd_avp, encoding='utf-8', errors='surrogateescape', newline='\n')
        avp_tv_h = avp_add_h.parent / 'AVPlayerItem.h'
        if not avp_tv_h.exists():
          avp_tv_h.write_text('#import <AVKit/AVPlayerItem+AVKitAdditions.h>\n', encoding='utf-8', newline='\n')
      except OSError:
        pass
  wcs_hdr = sdk_dir / 'System/Library/Frameworks/WatchConnectivity.framework/Headers/WCSession.h'
  if wcs_hdr.exists():
    try:
      wcs_raw = wcs_hdr.resolve().read_text(encoding='utf-8', errors='surrogateescape')
    except OSError:
      wcs_raw = ''
    target_wcs = '- (void)sessionDidBecomeInactive:(WCSession *)session'
    if target_wcs in wcs_raw and '@optional\n- (void)sessionDidBecomeInactive:' not in wcs_raw:
      _materialize_writable_dir(wcs_hdr.parent)
      if wcs_hdr.is_symlink():
        wcs_hdr.unlink()
      wcs_hdr.write_text(wcs_raw.replace(target_wcs, '@optional\n' + target_wcs, 1), encoding='utf-8', errors='surrogateescape', newline='\n')

def _relax_watchos_c_unavailability(sdk_dir):
  _relax_embedded_c_unavailability(sdk_dir, llvm_sys='watchos')

def _prune_duplicate_usr_swiftmodules(sdk_dir):
  fw_stems = set()
  for base in (sdk_dir / 'System' / 'Library' / 'Frameworks', sdk_dir / 'System' / 'Library' / 'SubFrameworks'):
    if not base.is_dir():
      continue
    for fw in base.glob('*.framework'):
      stem = fw.stem
      candidates = [fw / 'Modules' / f'{stem}.swiftmodule', *fw.glob(f'Versions/*/Modules/{stem}.swiftmodule')]
      if any((c.exists() or c.is_symlink() for c in candidates)):
        fw_stems.add(stem)
  usr_swift = sdk_dir / 'usr' / 'lib' / 'swift'
  pruned_usr = []
  if usr_swift.is_dir() and fw_stems:
    for entry in sorted(usr_swift.glob('*.swiftmodule')):
      if entry.stem in fw_stems:
        _remove_path(entry)
        pruned_usr.append(entry.stem)
  priv_dir = sdk_dir / 'System' / 'Library' / 'PrivateFrameworks'
  pruned_priv = set()
  if priv_dir.is_dir() and fw_stems:
    priv_entries = sorted(priv_dir.rglob('*.swiftmodule'))
    for entry in priv_entries:
      if entry.stem in fw_stems and (entry.exists() or entry.is_symlink()):
        _remove_path(entry)
        pruned_priv.add(entry.stem)
  if pruned_usr:
    log_info(f"Pruned {len(pruned_usr)} duplicate usr/lib/swift/*.swiftmodule overlay(s) shadowed by Frameworks: {', '.join(pruned_usr)}")
  if pruned_priv:
    sorted_priv = sorted(pruned_priv)
    log_info(f"Pruned {len(sorted_priv)}{_ac_get_tpl('tpl_296')}{', '.join(sorted_priv)}")
  return sorted(set(pruned_usr) | pruned_priv)

def synthesize_ios_sdk(macos_sdk, output_dir, *, platform='iphoneos', ios_deployment_target='16.0', runtime_swift_root=None, force=False):
  spec = _resolve_synth_spec(platform)
  plat = str(spec['plat_name'])
  llvm_sys = str(spec['llvm_sys'])
  src_sdk = Path(macos_sdk).resolve()
  if not src_sdk.is_dir():
    raise FileNotFoundError(f'MacOSX.sdk directory not found: {src_sdk}')
  sdk_dir = Path(output_dir)
  macos_ver = _read_macos_sdk_version(src_sdk)
  ios_ver = _derive_ios_version(macos_ver, llvm_sys=llvm_sys)
  from src.host_adapter import can_create_symlinks
  symlinks_ok = os.name != 'nt' and can_create_symlinks(sdk_dir.parent if sdk_dir.parent.exists() else None)
  flat_suffix = '' if symlinks_ok else 'flat=1\n'
  marker = sdk_dir / _SYNTH_MARKER
  if plat in ('xros', 'xrsimulator'):
    sui_tbd = sdk_dir / 'System' / 'Library' / 'Frameworks' / 'SwiftUI.framework' / 'SwiftUI.tbd'
    if sui_tbd.is_file():
      sui_txt = sui_tbd.read_text(encoding='utf-8')
      missing_sui = [s for s in _VISIONOS_SWIFTUI_TBD_SYMBOLS if s not in sui_txt]
      if missing_sui:
        inj_sui = ', '.join((f"'{s}'" for s in missing_sui)) + ', '
        sui_txt = sui_txt.replace('symbols:         [ ', 'symbols:         [ ' + inj_sui, 1)
        sui_tbd.write_text(sui_txt, encoding='utf-8', newline='\n')
    rk_tbd = sdk_dir / 'System' / 'Library' / 'Frameworks' / '_RealityKit_SwiftUI.framework' / '_RealityKit_SwiftUI.tbd'
    if rk_tbd.is_file():
      rk_txt = rk_tbd.read_text(encoding='utf-8')
      missing_syms = [s for s in _VISIONOS_REALITYVIEW_TBD_SYMBOLS if s not in rk_txt]
      if missing_syms:
        inject = ', '.join((f"'{s}'" for s in missing_syms)) + ', '
        rk_txt = rk_txt.replace('symbols:         [ ', 'symbols:         [ ' + inject, 1)
        rk_tbd.write_text(rk_txt, encoding='utf-8', newline='\n')
  expected_marker = f'schema={_SYNTHESIS_SCHEMA_VERSION}\nplatform={plat}\nsource={macos_ver}\nos_ver={ios_ver}\ndeploy={ios_deployment_target}\n{flat_suffix}'
  if not force and marker.is_file() and (sdk_dir / 'SDKSettings.json').is_file():
    try:
      if marker.read_text(encoding='utf-8') == expected_marker:
        ogles_tbd = sdk_dir / 'System' / 'Library' / 'Frameworks' / 'OpenGLES.framework' / 'OpenGLES.tbd'
        eagl_drw = sdk_dir / 'System' / 'Library' / 'Frameworks' / 'OpenGLES.framework' / 'Headers' / 'EAGLDrawable.h'
        if not ogles_tbd.is_file() or '_glBindVertexArrayOES' not in ogles_tbd.read_text(encoding='utf-8', errors='ignore') or (not eagl_drw.is_file()) or ('EAGLContextDrawableAdditions' not in eagl_drw.read_text(encoding='utf-8', errors='ignore')):
          _inject_opengles_stub(sdk_dir, src_sdk=src_sdk)
        _inject_glkit_ios_views_stub(sdk_dir, llvm_sys=llvm_sys)
        _patch_ios_backgroundtasks_tbd(sdk_dir, llvm_sys=llvm_sys)
        _patch_uikit_uidevice_geometry_import(sdk_dir)
        _fix_visionos_header_availability_mismatches(sdk_dir, llvm_sys=llvm_sys)
        _prune_macos_only_frameworks(sdk_dir, llvm_sys=llvm_sys)
        return sdk_dir.resolve()
    except OSError:
      pass
  from src.rust_core import ensure_rust_core_binary_required, run_rust_synth_sdks
  _rust_single = run_rust_synth_sdks(macos_sdk=src_sdk, sdk_output=sdk_dir, platforms=plat, deploy=ios_deployment_target, runtime_swift_root=runtime_swift_root, flat=not symlinks_ok, force=force, binary=ensure_rust_core_binary_required())
  if not isinstance(_rust_single, dict) or _rust_single.get('ok') is not True or (not (sdk_dir / 'SDKSettings.json').is_file()):
    raise RuntimeError(f'apple-cross-core synth-sdks failed for {plat}: {_rust_single}')
  _prune_macos_only_frameworks(sdk_dir, llvm_sys=llvm_sys)
  _patch_ios_backgroundtasks_tbd(sdk_dir, llvm_sys=llvm_sys)
  _reexport_coreaudio_in_audio_swiftinterfaces(sdk_dir)
  if not marker.is_file():
    marker.write_text(expected_marker, encoding='utf-8', newline='\n')
  return sdk_dir.resolve()

def synthesize_ios_sdks(macos_sdk, output_root, *, ios_deployment_target='16.0', runtime_swift_root=None, force=False):
  root = Path(output_root)
  root.mkdir(parents=True, exist_ok=True)
  ios_sdk = synthesize_ios_sdk(macos_sdk, root / 'iPhoneOS.sdk', platform='iphoneos', ios_deployment_target=ios_deployment_target, runtime_swift_root=runtime_swift_root, force=force)
  sim_sdk = synthesize_ios_sdk(macos_sdk, root / 'iPhoneSimulator.sdk', platform='iphonesimulator', ios_deployment_target=ios_deployment_target, runtime_swift_root=runtime_swift_root, force=force)
  return (ios_sdk, sim_sdk)

def synthesize_apple_platform_sdks(macos_sdk, output_root, *, platform_family, deployment_target='', runtime_swift_root=None, force=False):
  fam = platform_family.strip().lower()
  pair_map = {'ios': ('iphoneos', 'iphonesimulator'), 'watchos': ('watchos', 'watchsimulator'), 'tvos': ('appletvos', 'appletvsimulator'), 'visionos': ('xros', 'xrsimulator'), 'xros': ('xros', 'xrsimulator')}
  if fam not in pair_map:
    raise ValueError(f'Unsupported Apple platform family: {platform_family!r}')
  dev_plat, sim_plat = pair_map[fam]
  dev_spec = _APPLE_SYNTH_SPECS[dev_plat]
  sim_spec = _APPLE_SYNTH_SPECS[sim_plat]
  eff_deploy = deployment_target.strip() or str(dev_spec['default_deploy'])
  root = Path(output_root)
  root.mkdir(parents=True, exist_ok=True)
  dev_sdk = synthesize_ios_sdk(macos_sdk, root / str(dev_spec['sdk_dir_name']), platform=dev_plat, ios_deployment_target=eff_deploy, runtime_swift_root=runtime_swift_root, force=force)
  sim_sdk = synthesize_ios_sdk(macos_sdk, root / str(sim_spec['sdk_dir_name']), platform=sim_plat, ios_deployment_target=eff_deploy, runtime_swift_root=runtime_swift_root, force=force)
  return (dev_sdk, sim_sdk)
