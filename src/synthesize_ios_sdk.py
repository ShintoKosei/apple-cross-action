# SPDX-License-Identifier: Apache-2.0
"""Clean-room pure-Python synthesizer for iPhoneOS.sdk & iPhoneSimulator.sdk.

Builds low-footprint symlinked iOS SDK trees directly from a locally staged
Apple Command Line Tools `MacOSX.sdk` (including `System/iOSSupport`), rewriting
`.tbd` symbol stubs for iOS targets and injecting a minimal Clean-Room
`OpenGLES.framework` compatibility stub so iOS UIKit/CoreImage/QuartzCore headers
compile and link cleanly on Linux with zero Xcode archive and zero redistribution.
"""

from __future__ import annotations

import json
import os
import re
import shutil
from pathlib import Path
from typing import Any

from src.common import log_info
from src.fetch_apple_clt import sanitize_tbd_content

_SYNTH_MARKER = ".macos-cross-ios-synth-v1"

_FRAMEWORK_VERSIONS_RE = re.compile(r"(\.framework)/Versions/[^/\"',\s\]\}]+/")
_CRYPTEX_IOSSUPPORT_SYS_RE = re.compile(r"/System/Cryptexes/OS/System/iOSSupport/System/Library/")
_CRYPTEX_IOSSUPPORT_USR_RE = re.compile(r"/System/Cryptexes/OS/System/iOSSupport/usr/lib/")
_CRYPTEX_IOSSUPPORT_ANY_RE = re.compile(r"/System/Cryptexes/OS/System/iOSSupport/")
_CRYPTEX_SYS_RE = re.compile(r"/System/Cryptexes/OS/System/Library/")
_CRYPTEX_USR_RE = re.compile(r"/System/Cryptexes/OS/usr/lib/")
_CRYPTEX_ANY_RE = re.compile(r"/System/Cryptexes/OS/")
_IOS_SUPPORT_SYS_RE = re.compile(r"/System/iOSSupport/System/Library/")
_IOS_SUPPORT_USR_RE = re.compile(r"/System/iOSSupport/usr/lib/")
_IOS_SUPPORT_ANY_RE = re.compile(r"/System/iOSSupport/")

_YAML_FLOW_ARRAY_RE = re.compile(r"^(\s*(?:-\s+)?)((?:targets|archs):\s*)\[([^\]]*)\](.*)$")
_YAML_BLOCK_SECTION_RE = re.compile(r"^(\s*(?:-\s+)?)(targets|archs):\s*$")
_YAML_BLOCK_ITEM_RE = re.compile(r"^(\s*)-\s+(['\"]?)([^'\"#\s]+)\2(\s*)$")

_ARM_CATALYST_OR_MAC = frozenset(
    {"arm64-maccatalyst", "arm64e-maccatalyst", "arm64-macos", "arm64e-macos"}
)
_X64_CATALYST_OR_MAC = frozenset({"x86_64-maccatalyst", "x86_64-macos"})
_ARM_IOS_TARGETS = (
    "arm64-ios",
    "arm64e-ios",
    "arm64-ios-simulator",
    "arm64-tvos",
    "arm64-tvos-simulator",
    "arm64-watchos",
    "arm64e-watchos",
    "arm64-watchos-simulator",
    "arm64-xros",
    "arm64-xros-simulator",
)
_X64_IOS_TARGETS = (
    "x86_64-ios-simulator",
    "x86_64-tvos-simulator",
    "x86_64-watchos-simulator",
    "x86_64-xros-simulator",
)

_APPLE_SYNTH_SPECS: dict[str, dict[str, Any]] = {
    "iphoneos": {
        "sdk_dir_name": "iPhoneOS.sdk",
        "plat_name": "iphoneos",
        "llvm_sys": "ios",
        "is_sim": False,
        "avail_os": "iOS",
        "default_deploy": "16.0",
        "min_deploy": "15.0",
        "deploy_key": "IPHONEOS_DEPLOYMENT_TARGET",
        "display_prefix": "iOS",
    },
    "iphonesimulator": {
        "sdk_dir_name": "iPhoneSimulator.sdk",
        "plat_name": "iphonesimulator",
        "llvm_sys": "ios",
        "is_sim": True,
        "avail_os": "iOS",
        "default_deploy": "16.0",
        "min_deploy": "15.0",
        "deploy_key": "IPHONEOS_DEPLOYMENT_TARGET",
        "display_prefix": "Simulator - iOS",
    },
    "watchos": {
        "sdk_dir_name": "WatchOS.sdk",
        "plat_name": "watchos",
        "llvm_sys": "watchos",
        "is_sim": False,
        "avail_os": "watchOS",
        "default_deploy": "10.0",
        "min_deploy": "9.0",
        "deploy_key": "WATCHOS_DEPLOYMENT_TARGET",
        "display_prefix": "watchOS",
    },
    "watchsimulator": {
        "sdk_dir_name": "WatchSimulator.sdk",
        "plat_name": "watchsimulator",
        "llvm_sys": "watchos",
        "is_sim": True,
        "avail_os": "watchOS",
        "default_deploy": "10.0",
        "min_deploy": "9.0",
        "deploy_key": "WATCHOS_DEPLOYMENT_TARGET",
        "display_prefix": "Simulator - watchOS",
    },
    "appletvos": {
        "sdk_dir_name": "AppleTVOS.sdk",
        "plat_name": "appletvos",
        "llvm_sys": "tvos",
        "is_sim": False,
        "avail_os": "tvOS",
        "default_deploy": "17.0",
        "min_deploy": "15.0",
        "deploy_key": "TVOS_DEPLOYMENT_TARGET",
        "display_prefix": "tvOS",
    },
    "appletvsimulator": {
        "sdk_dir_name": "AppleTVSimulator.sdk",
        "plat_name": "appletvsimulator",
        "llvm_sys": "tvos",
        "is_sim": True,
        "avail_os": "tvOS",
        "default_deploy": "17.0",
        "min_deploy": "15.0",
        "deploy_key": "TVOS_DEPLOYMENT_TARGET",
        "display_prefix": "Simulator - tvOS",
    },
    "xros": {
        "sdk_dir_name": "XROS.sdk",
        "plat_name": "xros",
        "llvm_sys": "xros",
        "is_sim": False,
        "avail_os": "visionOS",
        "default_deploy": "2.0",
        "min_deploy": "1.0",
        "deploy_key": "XROS_DEPLOYMENT_TARGET",
        "display_prefix": "visionOS",
    },
    "xrsimulator": {
        "sdk_dir_name": "XRSimulator.sdk",
        "plat_name": "xrsimulator",
        "llvm_sys": "xros",
        "is_sim": True,
        "avail_os": "visionOS",
        "default_deploy": "2.0",
        "min_deploy": "1.0",
        "deploy_key": "XROS_DEPLOYMENT_TARGET",
        "display_prefix": "Simulator - visionOS",
    },
}

_PLATFORM_ALIASES: dict[str, str] = {
    "ios": "iphoneos",
    "iossimulator": "iphonesimulator",
    "tvos": "appletvos",
    "tvossimulator": "appletvsimulator",
    "visionos": "xros",
    "visionossimulator": "xrsimulator",
}

_MACOS_ONLY_FRAMEWORKS = frozenset(
    {
        "AppKit",
        "Cocoa",
        "Carbon",
        "ApplicationServices",
        "Automator",
        "FinderSync",
        "InputMethodKit",
        "PreferencePanes",
        "ScriptingBridge",
        "ServiceManagement",
        "Virtualization",
        "ScreenSaver",
        "OpenDirectory",
        "Quartz",
        "Tcl",
        "Tk",
        "TWAIN",
    }
)
_SWIFT_FLAGS_LINE_RE = re.compile(r"^(\s*//\s*swift-module-flags(?:-ignorable)?:)(.*)$")
_SWIFT_TARGET_ANY_RE = re.compile(
    r"(-target(?:\s+|=))[A-Za-z0-9_.]+-apple-(ios|macos|macosx|tvos|watchos|xros)([0-9]+(?:\.[0-9]+)*)?(-macabi|-simulator)?\b"
)
_SWIFT_TARGET_MACOS_ONLY_RE = re.compile(
    r"(-target(?:\s+|=))[A-Za-z0-9_.]+-apple-macos(?:x)?([0-9]+(?:\.[0-9]+)*)?\b"
)
_SWIFT_TARGET_ARCH_VARIANT_RE = re.compile(r"\s+-target-arch-variant\s+\S+")
_SWIFT_TARGET_VARIANT_RE = re.compile(r"\s+-target-variant\s+\S+")
_SWIFT_UNSUPPORTED_EXP_FEATURE_RE = re.compile(
    r"\s*-enable-experimental-feature\s+"
    r"(?:VariadicGenerics|NestedProtocols|GlobalActorInferenceCutoff|ModuleInterfaceExportAs)\b"
)
_SWIFT_NONESCAPABLE_RE = re.compile(
    r"(-enable-experimental-feature\s+)NonEscapableTypes\b"
)
_SWIFT_STANDALONE_O_RE = re.compile(r"(^|\s)-O(?=\s|$)")
_SWIFTUI_WRAPPER_MACRO_DECL_RE = re.compile(
    r"\bmacro\s+`?(?:State|Binding|Environment|StateObject|ObservedObject|"
    r"EnvironmentObject|FocusState|AppStorage|SceneStorage|Namespace|ScaledMetric|"
    r"GestureState|Bindable|FocusedValue|FocusedBinding|FocusedObject|"
    r"AccessibilityFocusState|FetchRequest|SectionedFetchRequest|PhysicalMetric)`?\b"
)
_TOP_LEVEL_DECL_START_RE = re.compile(
    r"^\s*(?:public|internal|private|fileprivate|open|package)\s+"
    r"(?:struct|class|enum|protocol|func|var|let|typealias|extension|actor|macro)\b"
)
_AVAIL_ATTR_RE = re.compile(r'@available\(((?:[^()"]+|"(?:\\.|[^"\\])*")*)\)')
_AVAIL_KEYWORD_RE = re.compile(
    r"\b(?:deprecated|obsoleted|introduced|renamed|unavailable|message|noasync|anyAppleOS)\b"
)
_QUOTED_STR_RE = re.compile(r'"(?:\\.|[^"\\])*"')
_MACOS_VER_TOKEN_RE = re.compile(r"\bmacOS\s+([0-9]+(?:\.[0-9]+)*)\b")
_MACCATALYST_VER_TOKEN_RE = re.compile(r"\bmacCatalyst\s+([0-9]+(?:\.[0-9]+)*)\b")
_IOS_VER_TOKEN_RE = re.compile(r"\biOS\s+([0-9]+(?:\.[0-9]+)*)\b")
_MACOS_SWIFT_SANITIZE_MARKER = ".apple-cross-macos-swift-v1"


def _sanitize_swift_module_flags(flags: str) -> str:
    flags = _SWIFT_UNSUPPORTED_EXP_FEATURE_RE.sub("", flags)
    flags = _SWIFT_NONESCAPABLE_RE.sub(r"\1NonescapableTypes", flags)
    if "-parse-stdlib" not in flags:
        flags = _SWIFT_STANDALONE_O_RE.sub(r"\1-Onone", flags)
    return flags

_CLEAN_EAGL_H = """\
#ifndef __OPENGLES_EAGL_H__
#define __OPENGLES_EAGL_H__

#import <Foundation/Foundation.h>

NS_ASSUME_NONNULL_BEGIN

typedef NS_ENUM(NSUInteger, EAGLRenderingAPI) {
    kEAGLRenderingAPIOpenGLES1 = 1,
    kEAGLRenderingAPIOpenGLES2 = 2,
    kEAGLRenderingAPIOpenGLES3 = 3
};

@interface EAGLSharegroup : NSObject
@property (nullable, copy, nonatomic) NSString *debugLabel;
@end

@interface EAGLContext : NSObject
- (nullable instancetype)initWithAPI:(EAGLRenderingAPI)api;
- (nullable instancetype)initWithAPI:(EAGLRenderingAPI)api sharegroup:(EAGLSharegroup *)sharegroup;
+ (BOOL)setCurrentContext:(nullable EAGLContext *)context;
+ (nullable EAGLContext *)currentContext;
@property (readonly) EAGLRenderingAPI API;
@property (nonnull, readonly) EAGLSharegroup *sharegroup;
@property (nullable, copy, nonatomic) NSString *debugLabel;
@property (getter=isMultiThreaded, nonatomic) BOOL multiThreaded;
@end

NS_ASSUME_NONNULL_END

#endif /* __OPENGLES_EAGL_H__ */
"""

_CLEAN_EAGL_DRAWABLE_H = """\
#ifndef __OPENGLES_EAGL_DRAWABLE_H__
#define __OPENGLES_EAGL_DRAWABLE_H__

#import <Foundation/Foundation.h>

NS_ASSUME_NONNULL_BEGIN

@protocol EAGLDrawable
@property (nullable, copy) NSDictionary<NSString *, id> *drawableProperties;
@end

FOUNDATION_EXPORT NSString *const kEAGLDrawablePropertyRetainedBacking;
FOUNDATION_EXPORT NSString *const kEAGLDrawablePropertyColorFormat;
FOUNDATION_EXPORT NSString *const kEAGLColorFormatRGBA8;
FOUNDATION_EXPORT NSString *const kEAGLColorFormatRGB565;
FOUNDATION_EXPORT NSString *const kEAGLColorFormatSRGBA8;

NS_ASSUME_NONNULL_END

#endif /* __OPENGLES_EAGL_DRAWABLE_H__ */
"""

_CLEAN_OPENGLES_MODULEMAP = """\
framework module OpenGLES [system] {
  header "EAGL.h"
  header "EAGLDrawable.h"
  export *
}
"""

_CLEAN_OPENGLES_TBD = """\
--- !tapi-tbd
tbd-version:     4
targets:         [ arm64-ios, arm64e-ios, arm64-ios-simulator, x86_64-ios-simulator, arm64-watchos, arm64e-watchos, arm64-watchos-simulator, x86_64-watchos-simulator, arm64-tvos, arm64-tvos-simulator, x86_64-tvos-simulator, arm64-xros, arm64-xros-simulator, x86_64-xros-simulator ]
install-name:    '/System/Library/Frameworks/OpenGLES.framework/OpenGLES'
exports:
  - targets:     [ arm64-ios, arm64e-ios, arm64-ios-simulator, x86_64-ios-simulator, arm64-watchos, arm64e-watchos, arm64-watchos-simulator, x86_64-watchos-simulator, arm64-tvos, arm64-tvos-simulator, x86_64-tvos-simulator, arm64-xros, arm64-xros-simulator, x86_64-xros-simulator ]
    symbols:     [ _kEAGLColorFormatRGB565, _kEAGLColorFormatRGBA8,
                   _kEAGLColorFormatSRGBA8, _kEAGLDrawablePropertyColorFormat,
                   _kEAGLDrawablePropertyRetainedBacking ]
    objc-classes: [ EAGLContext, EAGLSharegroup ]
...
"""


def _expand_target_tokens(tokens: list[str]) -> list[str]:
    """Append iOS & iOS Simulator targets when macOS/MacCatalyst targets are present."""
    cleaned = [t.strip() for t in tokens if t.strip()]
    bare = {t.strip("'\"") for t in cleaned}
    has_arm = any(t in _ARM_CATALYST_OR_MAC for t in bare)
    has_x64 = any(t in _X64_CATALYST_OR_MAC for t in bare)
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


def _strip_iossupport_and_flatten_versions(text: str) -> str:
    text = _CRYPTEX_IOSSUPPORT_SYS_RE.sub("/System/Library/", text)
    text = _CRYPTEX_IOSSUPPORT_USR_RE.sub("/usr/lib/", text)
    text = _CRYPTEX_IOSSUPPORT_ANY_RE.sub("/", text)
    text = _CRYPTEX_SYS_RE.sub("/System/Library/", text)
    text = _CRYPTEX_USR_RE.sub("/usr/lib/", text)
    text = _CRYPTEX_ANY_RE.sub("/", text)
    text = _IOS_SUPPORT_SYS_RE.sub("/System/Library/", text)
    text = _IOS_SUPPORT_USR_RE.sub("/usr/lib/", text)
    text = _IOS_SUPPORT_ANY_RE.sub("/", text)
    text = _FRAMEWORK_VERSIONS_RE.sub(r"\1/", text)
    return text


def _expand_tbd_json(obj: Any) -> Any:
    if isinstance(obj, list):
        return [_expand_tbd_json(item) for item in obj]
    if isinstance(obj, dict):
        updated: dict[str, Any] = {}
        for key, value in obj.items():
            if key == "targets" and isinstance(value, list) and all(isinstance(v, str) for v in value):
                updated[key] = _expand_target_tokens(value)
            elif key == "target_info" and isinstance(value, list):
                new_entries: list[dict[str, Any]] = []
                seen_targets: set[str] = set()
                for entry in value:
                    if isinstance(entry, dict) and isinstance(entry.get("target"), str):
                        seen_targets.add(entry["target"])
                    new_entries.append(entry)
                for entry in value:
                    if not (isinstance(entry, dict) and isinstance(entry.get("target"), str)):
                        continue
                    t_name = entry["target"]
                    extras = (
                        _ARM_IOS_TARGETS
                        if t_name in _ARM_CATALYST_OR_MAC
                        else (_X64_IOS_TARGETS if t_name in _X64_CATALYST_OR_MAC else ())
                    )
                    for extra in extras:
                        if extra not in seen_targets:
                            clone = dict(entry)
                            clone["target"] = extra
                            new_entries.append(clone)
                            seen_targets.add(extra)
                updated[key] = new_entries
            else:
                updated[key] = _expand_tbd_json(value)
        return updated
    return obj


def _expand_tbd_yaml(content: str) -> str:
    lines = content.splitlines()
    out: list[str] = []
    idx = 0
    total = len(lines)

    while idx < total:
        line = lines[idx]

        # 1. Flow array: `targets: [ arm64-macos, arm64e-maccatalyst ]` (or multi-line)
        flow_start = re.match(r"^(\s*(?:-\s+)?)((?:targets|archs):\s*)\[(.*)$", line)
        if flow_start:
            buf_parts = [flow_start.group(3)]
            end_idx = idx
            while "]" not in buf_parts[-1] and (end_idx + 1) < total:
                end_idx += 1
                buf_parts.append(lines[end_idx])
            combined = f"{flow_start.group(1)}{flow_start.group(2)}[" + " ".join(
                p.strip() for p in buf_parts
            )
            fm = _YAML_FLOW_ARRAY_RE.match(combined)
            if fm:
                tokens = [t.strip() for t in fm.group(3).split(",") if t.strip()]
                expanded = _expand_target_tokens(tokens)
                out.append(f"{fm.group(1)}{fm.group(2)}[ {', '.join(expanded)} ]{fm.group(4)}")
                idx = end_idx + 1
                continue

        # 2. Block sequence: `targets:\n  - arm64-maccatalyst`
        sec_m = _YAML_BLOCK_SECTION_RE.match(line)
        if sec_m:
            out.append(line)
            sec_indent = len(sec_m.group(1))
            j = idx + 1
            block_items: list[tuple[str, str, str]] = []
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
                for extra in expanded[len(orig_tokens) :]:
                    out.append(f"{item_indent}- {quote}{extra}{quote}")
            idx = j
            continue

        out.append(line)
        idx += 1

    trailing_nl = "\n" if content.endswith("\n") else ""
    return "\n".join(out) + trailing_nl


def rewrite_tbd_for_ios(content: str) -> str:
    """Rewrite a macOS/MacCatalyst .tbd stub for iOS & iOS Simulator linking."""
    cleaned = sanitize_tbd_content(content)
    cleaned = _strip_iossupport_and_flatten_versions(cleaned)

    stripped = cleaned.lstrip()
    if stripped.startswith("{"):
        try:
            parsed = json.loads(cleaned)
        except json.JSONDecodeError:
            return cleaned
        expanded = _expand_tbd_json(parsed)
        return json.dumps(expanded, indent=2) + "\n"

    return _expand_tbd_yaml(cleaned)


def _derive_ios_version(macos_version: str, llvm_sys: str = "ios") -> str:
    parts = [p for p in macos_version.strip().split(".") if p.isdigit()]
    if not parts:
        return "2.0" if llvm_sys == "xros" else ("11.0" if llvm_sys == "watchos" else "18.0")
    major = int(parts[0])
    minor = parts[1] if len(parts) > 1 else "0"
    if major >= 26:
        return f"{major}.{minor}"
    if llvm_sys == "watchos":
        return f"{max(10, major - 4)}.{minor}" if major >= 14 else "10.0"
    if llvm_sys == "xros":
        return f"{max(1, major - 13)}.{minor}" if major >= 14 else "2.0"
    if major >= 11:
        return f"{major + 3}.{minor}"
    return "18.0"


def _read_macos_sdk_version(macos_sdk: Path) -> str:
    settings = macos_sdk / "SDKSettings.json"
    if settings.is_file():
        try:
            data = json.loads(settings.read_text(encoding="utf-8"))
            ver = str(data.get("Version") or "").strip()
            if ver:
                return ver
        except Exception:
            pass
    m = re.search(r"MacOSX(\d+(?:\.\d+)*)\.sdk", macos_sdk.name)
    return m.group(1) if m else "15.0"


def _remove_path(target: Path) -> None:
    if target.is_symlink():
        try:
            target.unlink()
        except (PermissionError, IsADirectoryError, OSError):
            os.rmdir(target)
    elif target.is_file():
        target.unlink()
    elif target.is_dir():
        shutil.rmtree(target)


def _link_or_copy(
    src: Path,
    dst: Path,
    *,
    prefer_overwrite: bool = False,
    allow_symlinks: bool | None = None,
) -> None:
    if os.path.lexists(dst):
        if not prefer_overwrite:
            return
        _remove_path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    from src.host_adapter import is_flat_sdk_requested

    use_sym = (os.name != "nt") and ((not is_flat_sdk_requested()) if allow_symlinks is None else allow_symlinks)
    if use_sym:
        try:
            os.symlink(src, dst)
            return
        except (OSError, NotImplementedError):
            pass
    if src.is_dir():
        shutil.copytree(src, dst, symlinks=False, dirs_exist_ok=True)
    elif src.is_file():
        shutil.copy2(src, dst)


def _is_cross_tree_symlink(src_link: Path, link_target: str, src_root: Path) -> bool:
    """Return True if a symlink points across Cryptex/iOSSupport trees or outside src_root."""
    if os.path.isabs(link_target):
        return True
    if "Cryptexes" in link_target or "iOSSupport" in link_target:
        return True
    try:
        resolved = (src_link.parent / link_target).resolve()
        resolved.relative_to(src_root.resolve())
        return False
    except (OSError, ValueError):
        return True


def _mirror_tree_for_ios(
    src_root: Path,
    dst_root: Path,
    *,
    prefer_overwrite: bool = False,
) -> None:
    """Mirror src_root into dst_root with real dirs, leaf symlinks, and rewritten .tbd files."""
    if not src_root.is_dir():
        return
    dst_root.mkdir(parents=True, exist_ok=True)
    for cur_str, dirnames, filenames in os.walk(src_root, followlinks=False):
        cur = Path(cur_str)
        rel_dir = cur.relative_to(src_root)
        target_dir = dst_root if str(rel_dir) == "." else (dst_root / rel_dir)
        target_dir.mkdir(parents=True, exist_ok=True)

        # Preserve intra-framework symlinked subdirs (Headers -> Versions/Current/Headers),
        # but materialize cross-tree Cryptex/iOSSupport symlinks so nothing dangles.
        real_subdirs: list[str] = []
        for dname in dirnames:
            src_sub = cur / dname
            dst_sub = target_dir / dname
            if src_sub.is_symlink():
                if os.path.lexists(dst_sub):
                    if not prefer_overwrite:
                        continue
                    _remove_path(dst_sub)
                link_target = os.readlink(src_sub)
                if _is_cross_tree_symlink(src_sub, link_target, src_root):
                    try:
                        resolved_dir = src_sub.resolve()
                    except OSError:
                        resolved_dir = None
                    if resolved_dir is not None and resolved_dir.is_dir():
                        _mirror_tree_for_ios(
                            resolved_dir, dst_sub, prefer_overwrite=prefer_overwrite
                        )
                        continue
                from src.host_adapter import is_flat_sdk_requested

                if os.name != "nt" and not is_flat_sdk_requested():
                    try:
                        os.symlink(link_target, dst_sub)
                        continue
                    except (OSError, NotImplementedError):
                        pass
                resolved_sub = (src_sub.parent / link_target).resolve()
                if resolved_sub.is_dir():
                    _mirror_tree_for_ios(resolved_sub, dst_sub, prefer_overwrite=prefer_overwrite)
            else:
                real_subdirs.append(dname)
        dirnames[:] = real_subdirs

        for fname in filenames:
            src_file = cur / fname
            dst_file = target_dir / fname
            if src_file.is_symlink():
                if os.path.lexists(dst_file):
                    if not prefer_overwrite:
                        continue
                    _remove_path(dst_file)
                link_target = os.readlink(src_file)
                if _is_cross_tree_symlink(src_file, link_target, src_root):
                    try:
                        resolved_file = src_file.resolve()
                    except OSError:
                        resolved_file = None
                    if resolved_file is not None and resolved_file.is_file():
                        if fname.endswith(".tbd"):
                            try:
                                original = resolved_file.read_text(encoding="utf-8", errors="surrogateescape")
                                rewritten = rewrite_tbd_for_ios(original)
                                dst_file.write_text(rewritten, encoding="utf-8", errors="surrogateescape")
                                continue
                            except OSError:
                                pass
                        _link_or_copy(resolved_file, dst_file, prefer_overwrite=prefer_overwrite)
                        continue
                from src.host_adapter import is_flat_sdk_requested

                if os.name != "nt" and not is_flat_sdk_requested():
                    try:
                        os.symlink(link_target, dst_file)
                        continue
                    except (OSError, NotImplementedError):
                        pass
                resolved = (src_file.parent / link_target).resolve()
                if resolved.is_file():
                    if fname.endswith(".tbd"):
                        try:
                            orig_tbd = resolved.read_text(encoding="utf-8", errors="surrogateescape")
                            dst_file.write_text(
                                rewrite_tbd_for_ios(orig_tbd),
                                encoding="utf-8",
                                errors="surrogateescape",
                            )
                            continue
                        except OSError:
                            pass
                    shutil.copy2(resolved, dst_file)
                continue

            if fname.endswith(".tbd"):
                if os.path.lexists(dst_file):
                    if not prefer_overwrite:
                        continue
                    _remove_path(dst_file)
                try:
                    original = src_file.read_text(encoding="utf-8", errors="surrogateescape")
                    rewritten = rewrite_tbd_for_ios(original)
                    dst_file.write_text(rewritten, encoding="utf-8", errors="surrogateescape")
                except OSError:
                    continue
            else:
                _link_or_copy(src_file, dst_file, prefer_overwrite=prefer_overwrite)


def _normalize_private_framework_tbd(fw_dir: Path) -> None:
    """Ensure top-level <Name>.tbd install-name points to /System/Library/PrivateFrameworks/..."""
    fw_name = fw_dir.stem
    tbd_path = fw_dir / f"{fw_name}.tbd"
    if not tbd_path.is_file() and not tbd_path.is_symlink():
        # Check Versions/Current/<Name>.tbd
        for cand in sorted(fw_dir.glob(f"Versions/*/{fw_name}.tbd")):
            if cand.is_file():
                text = cand.read_text(encoding="utf-8", errors="surrogateescape")
                rewritten = rewrite_tbd_for_ios(text)
                rewritten = re.sub(
                    r"/System/Library/Frameworks/[^/]+\.framework/Frameworks/"
                    + re.escape(fw_name)
                    + r"\.framework/"
                    + re.escape(fw_name),
                    f"/System/Library/PrivateFrameworks/{fw_name}.framework/{fw_name}",
                    rewritten,
                )
                tbd_path.write_text(rewritten, encoding="utf-8", errors="surrogateescape")
                break
        return
    try:
        resolved = tbd_path.resolve() if tbd_path.is_symlink() else tbd_path
        if not resolved.is_file():
            return
        text = resolved.read_text(encoding="utf-8", errors="surrogateescape")
        rewritten = rewrite_tbd_for_ios(text)
        rewritten = re.sub(
            r"/System/Library/Frameworks/[^/]+\.framework/Frameworks/"
            + re.escape(fw_name)
            + r"\.framework/"
            + re.escape(fw_name),
            f"/System/Library/PrivateFrameworks/{fw_name}.framework/{fw_name}",
            rewritten,
        )
        if tbd_path.is_symlink():
            tbd_path.unlink()
        tbd_path.write_text(rewritten, encoding="utf-8", errors="surrogateescape")
    except OSError:
        return


def _bridge_cryptex_nested_frameworks(src_sdk: Path, sdk_dir: Path) -> None:
    """Bridge nested Cryptex subframeworks (e.g. WebKitLegacy, WebCore) into PrivateFrameworks."""
    priv_dst = sdk_dir / "System" / "Library" / "PrivateFrameworks"
    search_bases = (
        src_sdk / "System" / "Cryptexes" / "OS" / "System" / "iOSSupport" / "System" / "Library" / "Frameworks",
        src_sdk / "System" / "Cryptexes" / "OS" / "System" / "Library" / "Frameworks",
        src_sdk / "System" / "Library" / "Frameworks",
    )
    for base in search_bases:
        if not base.is_dir():
            continue
        for fw in sorted(base.glob("*.framework")):
            nested_candidates = list(fw.glob("Versions/*/Frameworks/*.framework")) + list(
                fw.glob("Frameworks/*.framework")
            )
            for nested in sorted(nested_candidates):
                if not nested.is_dir():
                    continue
                dst_fw = priv_dst / nested.name
                if os.path.lexists(dst_fw):
                    continue
                _mirror_tree_for_ios(nested.resolve(), dst_fw, prefer_overwrite=False)
                _normalize_private_framework_tbd(dst_fw)


def _link_subframeworks(sdk_dir: Path) -> None:
    """Symlink System/Library/SubFrameworks/*.framework into Frameworks/ if not present."""
    sub_dir = sdk_dir / "System" / "Library" / "SubFrameworks"
    fw_dir = sdk_dir / "System" / "Library" / "Frameworks"
    if not sub_dir.is_dir():
        return
    fw_dir.mkdir(parents=True, exist_ok=True)
    for entry in sorted(sub_dir.iterdir()):
        if not entry.name.endswith(".framework"):
            continue
        dst = fw_dir / entry.name
        if os.path.lexists(dst):
            continue
        from src.host_adapter import is_flat_sdk_requested

        rel_target = Path("..") / "SubFrameworks" / entry.name
        if os.name != "nt" and not is_flat_sdk_requested():
            try:
                os.symlink(rel_target, dst)
                continue
            except (OSError, NotImplementedError):
                pass
        if entry.is_dir():
            shutil.copytree(entry, dst, symlinks=False, dirs_exist_ok=True)


_CLEAN_OPENGLES_GLTYPES_H = """\
#ifndef _APPLE_CROSS_OPENGLES_GLTYPES_H_
#define _APPLE_CROSS_OPENGLES_GLTYPES_H_
#if __has_include(<OpenGL/gltypes.h>)
#include <OpenGL/gltypes.h>
#else
#include <stdint.h>
typedef uint32_t GLenum;
typedef uint8_t GLboolean;
typedef uint32_t GLbitfield;
typedef int8_t GLbyte;
typedef int16_t GLshort;
typedef int32_t GLint;
typedef int32_t GLsizei;
typedef uint8_t GLubyte;
typedef uint16_t GLushort;
typedef uint32_t GLuint;
typedef float GLfloat;
typedef float GLclampf;
typedef int32_t GLfixed;
typedef intptr_t GLintptr;
typedef intptr_t GLsizeiptr;
#endif
#endif
"""

_CLEAN_OPENGLES_AVAIL_H = """\
#ifndef _APPLE_CROSS_OPENGLES_AVAIL_H_
#define _APPLE_CROSS_OPENGLES_AVAIL_H_
#include <os/availability.h>
#ifndef OPENGLES_DEPRECATED
#define OPENGLES_DEPRECATED(...)
#endif
#endif
"""

_CLEAN_OPENGLES_GL_H = """\
#ifndef _APPLE_CROSS_OPENGLES_GL_H_
#define _APPLE_CROSS_OPENGLES_GL_H_
#include <OpenGLES/gltypes.h>
#if __has_include(<OpenGL/gl3.h>)
#include <OpenGL/gl3.h>
#endif
#ifndef GL_TEXTURE_2D
#define GL_TEXTURE_2D 0x0DE1
#endif
#ifndef GL_TEXTURE_CUBE_MAP
#define GL_TEXTURE_CUBE_MAP 0x8513
#endif
#endif
"""



_CLEAN_DDUI_TBD = """\
--- !tapi-tbd
tbd-version:     4
targets:         [ arm64-ios, arm64e-ios, arm64-ios-simulator, x86_64-ios-simulator, arm64-tvos, arm64-tvos-simulator, x86_64-tvos-simulator ]
install-name:    '/System/Library/Frameworks/DeviceDiscoveryUI.framework/DeviceDiscoveryUI'
swift-abi-version: 7
exports:
  - targets:     [ arm64-ios, arm64e-ios, arm64-ios-simulator, x86_64-ios-simulator, arm64-tvos, arm64-tvos-simulator, x86_64-tvos-simulator ]
    objc-classes: [ DDDevicePickerViewController ]
...
"""


def _build_clean_ddui_swiftinterface(target_triple: str) -> str:
    return (
        "// swift-interface-format-version: 1.0\n"
        "// swift-compiler-version: Swift version 6.4.4 (swift-6.4.4-RELEASE)\n"
        f"// swift-module-flags: -target {target_triple} -enable-objc-interop -enable-library-evolution -swift-version 5 -O -module-name DeviceDiscoveryUI\n"
        "import Foundation\n"
        "import Network\n"
        "import Swift\n"
        "import SwiftUI\n"
        "import _Concurrency\n"
        "@available(iOS 16.0, tvOS 16.0, *)\n"
        "@available(macOS, unavailable)\n"
        "@available(watchOS, unavailable)\n"
        "@frozen @_Concurrency.MainActor @preconcurrency public struct DevicePicker<Label, Fallback> : SwiftUI.View where Label : SwiftUI.View, Fallback : SwiftUI.View {\n"
        "  @usableFromInline internal let _fallback: Fallback\n"
        "  @_alwaysEmitIntoClient @_Concurrency.MainActor @preconcurrency public init<Provider>(_ browserProvider: Provider, onSelect: @escaping (Provider.Endpoint) -> Swift.Void, @SwiftUI.ViewBuilder label: () -> Label, @SwiftUI.ViewBuilder fallback: () -> Fallback, parameters: (() -> Network.NWParameters)? = nil) where Provider : Network.BrowserProvider {\n"
        "    _ = browserProvider\n"
        "    _ = onSelect\n"
        "    _ = label()\n"
        "    _ = parameters\n"
        "    self._fallback = fallback()\n"
        "  }\n"
        "  @_alwaysEmitIntoClient @_Concurrency.MainActor @preconcurrency public init(_ browseDescriptor: Network.NWBrowser.Descriptor, onSelect: @escaping (Network.NWEndpoint) -> Swift.Void, @SwiftUI.ViewBuilder label: () -> Label, @SwiftUI.ViewBuilder fallback: () -> Fallback, parameters: (() -> Network.NWParameters)? = nil) {\n"
        "    _ = browseDescriptor\n"
        "    _ = onSelect\n"
        "    _ = label()\n"
        "    _ = parameters\n"
        "    self._fallback = fallback()\n"
        "  }\n"
        "  @_alwaysEmitIntoClient @_Concurrency.MainActor @preconcurrency public var body: some SwiftUI.View {\n"
        "    get { return self._fallback }\n"
        "  }\n"
        "}\n"
        "@available(iOS 26.0, tvOS 26.0, *)\n"
        "@available(macOS, unavailable)\n"
        "@available(watchOS, unavailable)\n"
        "@frozen @_Concurrency.MainActor @preconcurrency public struct DevicePairingView<Label, Fallback> : SwiftUI.View where Label : SwiftUI.View, Fallback : SwiftUI.View {\n"
        "  @usableFromInline internal let _fallback: Fallback\n"
        "  @_alwaysEmitIntoClient @_Concurrency.MainActor @preconcurrency public init<Provider>(_ listenerProvider: Provider, @SwiftUI.ViewBuilder label: () -> Label, @SwiftUI.ViewBuilder fallback: () -> Fallback) where Provider : Network.ListenerProvider {\n"
        "    _ = listenerProvider\n"
        "    _ = label()\n"
        "    self._fallback = fallback()\n"
        "  }\n"
        "  @_alwaysEmitIntoClient @_Concurrency.MainActor @preconcurrency public var body: some SwiftUI.View {\n"
        "    get { return self._fallback }\n"
        "  }\n"
        "}\n"
    )


def _inject_devicediscoveryui_stub(sdk_dir: Path, *, llvm_sys: str, ios_version: str, is_sim: bool) -> None:
    """Inject a Clean-Room public `DeviceDiscoveryUI.framework` stub (`DevicePicker`, `DevicePairingView`)
    on synthesized iOS/tvOS SDKs where Apple CLT only ships the macOS AirDrop PrivateFramework."""
    if llvm_sys not in ("ios", "tvos"):
        return
    fw = sdk_dir / "System" / "Library" / "Frameworks" / "DeviceDiscoveryUI.framework"
    mod_dir = fw / "Modules" / "DeviceDiscoveryUI.swiftmodule"
    if (mod_dir / f"arm64-apple-{llvm_sys}{'-simulator' if is_sim else ''}.swiftinterface").is_file():
        return
    mod_dir.mkdir(parents=True, exist_ok=True)
    (fw / "DeviceDiscoveryUI.tbd").write_text(_CLEAN_DDUI_TBD, encoding="utf-8", newline="\n")
    env_sfx = "-simulator" if is_sim else ""
    arches = ("arm64", "x86_64") if is_sim else ("arm64", "arm64e")
    for a in arches:
        triple = f"{a}-apple-{llvm_sys}{ios_version}{env_sfx}"
        iface_name = f"{a}-apple-{llvm_sys}{env_sfx}.swiftinterface"
        (mod_dir / iface_name).write_text(
            _build_clean_ddui_swiftinterface(triple),
            encoding="utf-8",
            newline="\n",
        )



_CLEAN_WATCHKIT_TBD = """\
--- !tapi-tbd
tbd-version:     4
targets:         [ arm64-watchos, arm64e-watchos, arm64-watchos-simulator, x86_64-watchos-simulator ]
install-name:    '/System/Library/Frameworks/WatchKit.framework/WatchKit'
exports:
  - targets:     [ arm64-watchos, arm64e-watchos, arm64-watchos-simulator, x86_64-watchos-simulator ]
    objc-classes: [ WKApplication, WKExtendedRuntimeSession, WKExtension, WKInterfaceDevice ]
...
"""

_CLEAN_WATCHKIT_MODULEMAP = """\
framework module WatchKit [system] {
  umbrella header "WatchKit.h"
  link framework "WatchKit"
  export *
  module * { export * }
}
"""

_CLEAN_WATCHKIT_H = """\
#ifndef _APPLE_CROSS_WATCHKIT_H_
#define _APPLE_CROSS_WATCHKIT_H_
#import <Foundation/Foundation.h>
#import <CoreGraphics/CoreGraphics.h>

NS_ASSUME_NONNULL_BEGIN

typedef NS_ENUM(NSInteger, WKHapticType) {
    WKHapticTypeNotification = 0,
    WKHapticTypeDirectionUp = 1,
    WKHapticTypeDirectionDown = 2,
    WKHapticTypeSuccess = 3,
    WKHapticTypeFailure = 4,
    WKHapticTypeRetry = 5,
    WKHapticTypeStart = 6,
    WKHapticTypeStop = 7,
    WKHapticTypeClick = 8,
    WKHapticTypeNavigationLeftTurn = 9,
    WKHapticTypeNavigationRightTurn = 10,
    WKHapticTypeNavigationGenericManeuver = 11,
    WKHapticTypeUnderwaterDepthPrompt = 12,
    WKHapticTypeUnderwaterDepthCriticalPrompt = 13,
};

typedef NS_ENUM(NSInteger, WKWristLocation) {
    WKWristLocationLeft = 0,
    WKWristLocationRight = 1,
};

typedef NS_ENUM(NSInteger, WKCrownOrientation) {
    WKCrownOrientationLeft = 0,
    WKCrownOrientationRight = 1,
};

@interface WKInterfaceDevice : NSObject
+ (WKInterfaceDevice *)currentDevice NS_SWIFT_NAME(current());
- (void)playHaptic:(WKHapticType)type NS_SWIFT_NAME(play(_:));
@property (nonatomic, readonly) CGRect screenBounds;
@property (nonatomic, readonly) CGFloat screenScale;
@property (nonatomic, readonly, copy) NSString *systemVersion;
@property (nonatomic, readonly, copy) NSString *name;
@property (nonatomic, readonly, copy) NSString *model;
@property (nonatomic, readonly, copy) NSString *localizedModel;
@property (nonatomic, readonly, copy) NSString *systemName;
@property (nonatomic, readonly) WKWristLocation wristLocation;
@property (nonatomic, readonly) WKCrownOrientation crownOrientation;
@property (nonatomic, getter=isBatteryMonitoringEnabled) BOOL batteryMonitoringEnabled;
@property (nonatomic, readonly) float batteryLevel;
@property (nonatomic, readonly) BOOL isWaterLockEnabled;
- (void)enableWaterLock;
@end

@protocol WKApplicationDelegate <NSObject>
@optional
- (void)applicationDidFinishLaunching;
- (void)applicationDidBecomeActive;
- (void)applicationWillResignActive;
- (void)applicationWillEnterForeground;
- (void)applicationDidEnterBackground;
@end

@interface WKApplication : NSObject
+ (WKApplication *)sharedApplication NS_SWIFT_NAME(shared());
@property (nonatomic, weak, nullable) id<WKApplicationDelegate> delegate;
@end

@protocol WKExtensionDelegate <NSObject>
@optional
- (void)applicationDidFinishLaunching;
- (void)applicationDidBecomeActive;
- (void)applicationWillResignActive;
@end

@interface WKExtension : NSObject
+ (WKExtension *)sharedExtension NS_SWIFT_NAME(shared());
@property (nonatomic, weak, nullable) id<WKExtensionDelegate> delegate;
@end

@class WKExtendedRuntimeSession;
@protocol WKExtendedRuntimeSessionDelegate <NSObject>
@optional
- (void)extendedRuntimeSessionDidStart:(WKExtendedRuntimeSession *)extendedRuntimeSession;
- (void)extendedRuntimeSessionWillExpire:(WKExtendedRuntimeSession *)extendedRuntimeSession;
@end

@interface WKExtendedRuntimeSession : NSObject
+ (instancetype)session;
@property (nonatomic, weak, nullable) id<WKExtendedRuntimeSessionDelegate> delegate;
- (void)start;
- (void)invalidate;
@end

NS_ASSUME_NONNULL_END
#endif
"""


def _inject_watchkit_stub(sdk_dir: Path, *, llvm_sys: str) -> None:
    """Inject a Clean-Room public `WatchKit.framework` stub (`WKInterfaceDevice`, `WKHapticType`,
    `WKApplication`, `WKExtendedRuntimeSession`) on synthesized watchOS SDKs."""
    if llvm_sys != "watchos":
        return
    fw = sdk_dir / "System" / "Library" / "Frameworks" / "WatchKit.framework"
    hdrs = fw / "Headers"
    mods = fw / "Modules"
    hdrs.mkdir(parents=True, exist_ok=True)
    mods.mkdir(parents=True, exist_ok=True)
    (hdrs / "WatchKit.h").write_text(_CLEAN_WATCHKIT_H, encoding="utf-8", newline="\n")
    (mods / "module.modulemap").write_text(_CLEAN_WATCHKIT_MODULEMAP, encoding="utf-8", newline="\n")
    (fw / "WatchKit.tbd").write_text(_CLEAN_WATCHKIT_TBD, encoding="utf-8", newline="\n")


def _inject_opengles_stub(sdk_dir: Path) -> None:
    """Inject a Clean-Room OpenGLES.framework compatibility stub required under TARGET_OS_IOS=1."""
    fw = sdk_dir / "System" / "Library" / "Frameworks" / "OpenGLES.framework"
    hdrs = fw / "Headers"
    hdrs.mkdir(parents=True, exist_ok=True)
    (fw / "Modules").mkdir(parents=True, exist_ok=True)
    (hdrs / "EAGL.h").write_text(_CLEAN_EAGL_H, encoding="utf-8", newline="\n")
    (hdrs / "EAGLDrawable.h").write_text(_CLEAN_EAGL_DRAWABLE_H, encoding="utf-8", newline="\n")
    (hdrs / "gltypes.h").write_text(_CLEAN_OPENGLES_GLTYPES_H, encoding="utf-8", newline="\n")
    (hdrs / "OpenGLESAvailability.h").write_text(_CLEAN_OPENGLES_AVAIL_H, encoding="utf-8", newline="\n")
    for sub in ("ES1", "ES2", "ES3"):
        (hdrs / sub).mkdir(parents=True, exist_ok=True)
        (hdrs / sub / "gl.h").write_text(_CLEAN_OPENGLES_GL_H, encoding="utf-8", newline="\n")
        (hdrs / sub / "glext.h").write_text(_CLEAN_OPENGLES_GL_H, encoding="utf-8", newline="\n")
    (fw / "Modules" / "module.modulemap").write_text(
        _CLEAN_OPENGLES_MODULEMAP, encoding="utf-8", newline="\n"
    )
    (fw / "OpenGLES.tbd").write_text(_CLEAN_OPENGLES_TBD, encoding="utf-8", newline="\n")


_FW_ANGLE_INCLUDE_LINE_RE = re.compile(
    r"^(\s*#\s*(?:include|import)\s*<([A-Za-z0-9_]+)/([^>]+)>[^\n]*)$"
)


def _guard_missing_clt_framework_includes(sdk_dir: Path) -> int:
    """Wrap any `#include <Fw/Hdr.h>` / `#import <Fw/Hdr.h>` whose target header was omitted from
    the CLT `MacOSX.sdk` (e.g., `<AudioToolbox/CASpatialAudioExperience.h>`, `<GLKit/GLKView.h>`)
    with `#if __has_include(<Fw/Hdr.h>) ... #endif` without mutating symlink targets in `MacOSX.sdk`.
    """
    fw_roots = (
        sdk_dir / "System" / "Library" / "Frameworks",
        sdk_dir / "System" / "Library" / "SubFrameworks",
        sdk_dir / "System" / "Library" / "PrivateFrameworks",
    )
    usr_inc = sdk_dir / "usr" / "include"
    known_fws: set[str] = set()
    for r in fw_roots:
        if r.is_dir():
            for entry in r.iterdir():
                if entry.name.endswith(".framework"):
                    known_fws.add(entry.name[:-10])

    header_exists_cache: dict[tuple[str, str], bool] = {}

    def _target_header_exists(pkg: str, sub: str) -> bool:
        key = (pkg, sub)
        if key in header_exists_cache:
            return header_exists_cache[key]
        found = False
        for r in fw_roots:
            fw_p = r / f"{pkg}.framework"
            if (fw_p / "Headers" / sub).is_file() or (fw_p / "PrivateHeaders" / sub).is_file():
                found = True
                break
        if not found and (usr_inc / pkg / sub).is_file():
            found = True
        header_exists_cache[key] = found
        return found

    patched_files = 0
    for r in fw_roots[:2]:
        if not r.is_dir():
            continue
        for fw in sorted(r.glob("*.framework")):
            if fw.stem == "Kernel":
                continue
            hdir = fw / "Headers"
            if not hdir.is_dir():
                continue
            # Collect concrete .h paths inside Headers/ (avoiding duplicate Versions/A/Headers walks)
            for hfile in sorted(hdir.rglob("*.h")):
                if not hfile.is_file():
                    continue
                try:
                    raw = hfile.read_text(encoding="utf-8", errors="surrogateescape")
                except OSError:
                    continue
                if "<" not in raw:
                    continue
                lines = raw.splitlines()
                changed = False
                new_lines: list[str] = []
                for idx, ln in enumerate(lines):
                    m = _FW_ANGLE_INCLUDE_LINE_RE.match(ln)
                    if m:
                        pkg, sub = m.group(2), m.group(3)
                        if pkg in known_fws and not _target_header_exists(pkg, sub):
                            prev_ln = lines[idx - 1].strip() if idx > 0 else ""
                            if f"__has_include(<{pkg}/{sub}>)" not in prev_ln:
                                new_lines.append(f"#if __has_include(<{pkg}/{sub}>)")
                                new_lines.append(ln)
                                new_lines.append("#endif")
                                changed = True
                                continue
                    new_lines.append(ln)
                if changed:
                    # Materialize parent directory if symlinked, then unlink symlink on hfile
                    cur_ancestors: list[Path] = []
                    p_cur = hfile.parent
                    while p_cur != sdk_dir and sdk_dir in p_cur.parents:
                        cur_ancestors.append(p_cur)
                        p_cur = p_cur.parent
                    for anc in reversed(cur_ancestors):
                        if anc.is_symlink():
                            target_dir = anc.resolve()
                            anc.unlink()
                            anc.mkdir(parents=True, exist_ok=True)
                            for child in target_dir.iterdir():
                                dst_c = anc / child.name
                                try:
                                    os.symlink(child, dst_c)
                                except OSError:
                                    if child.is_dir():
                                        shutil.copytree(child, dst_c, symlinks=False, dirs_exist_ok=True)
                                    else:
                                        shutil.copy2(child, dst_c)
                    if hfile.is_symlink():
                        hfile.unlink()
                    hfile.write_text("\n".join(new_lines) + "\n", encoding="utf-8", errors="surrogateescape", newline="\n")
                    patched_files += 1
    return patched_files


def _resolve_synth_spec(platform: str) -> dict[str, Any]:
    raw = platform.strip().lower()
    key = _PLATFORM_ALIASES.get(raw, raw)
    if key not in _APPLE_SYNTH_SPECS:
        raise ValueError(f"Unsupported Apple SDK synthesis platform: {platform!r}")
    return _APPLE_SYNTH_SPECS[key]


def _write_ios_sdk_settings(
    sdk_dir: Path,
    *,
    platform: str,
    ios_version: str,
    ios_deployment_target: str,
) -> None:
    spec = _resolve_synth_spec(platform)
    is_sim = bool(spec["is_sim"])
    plat_name = str(spec["plat_name"])
    llvm_sys = str(spec["llvm_sys"])
    deploy_key = str(spec["deploy_key"])
    display_prefix = str(spec["display_prefix"])
    min_deploy = str(spec["min_deploy"])
    archs = ["arm64", "x86_64"] if is_sim else ["arm64", "arm64e"]
    target_cfg: dict[str, Any] = {
        "Archs": archs,
        "DefaultDeploymentTarget": ios_deployment_target,
        "LLVMTargetTripleVendor": "apple",
        "LLVMTargetTripleSys": llvm_sys,
        "LLVMTargetTripleEnvironment": "simulator" if is_sim else "",
        "MinimumDeploymentTarget": min_deploy,
        "MaximumDeploymentTarget": ios_version,
        "ValidDeploymentTargets": sorted({min_deploy, ios_deployment_target, ios_version}),
    }

    version_map: dict[str, dict[str, str]] = {}
    if llvm_sys == "watchos":
        ios_to_w = {
            "11.0": "4.0", "12.0": "5.0", "13.0": "6.0", "14.0": "7.0",
            "15.0": "8.0", "16.0": "9.0", "17.0": "10.0", "18.0": "11.0",
            "26.0": "26.0", "27.0": "27.0", ios_version: ios_version,
        }
        version_map = {
            "iOS_watchOS": ios_to_w,
            "watchOS_iOS": {v: k for k, v in ios_to_w.items()},
        }
    elif llvm_sys == "tvos":
        ios_to_tv = {
            f"{m}.0": f"{m}.0" for m in (12, 13, 14, 15, 16, 17, 18, 26, 27)
        }
        ios_to_tv[ios_version] = ios_version
        version_map = {"iOS_tvOS": ios_to_tv, "tvOS_iOS": dict(ios_to_tv)}
    elif llvm_sys == "xros":
        ios_to_xr = {
            "13.0": "1.0", "14.0": "1.0", "15.0": "1.0", "16.0": "1.0",
            "17.0": "1.0", "17.1": "1.0", "17.4": "1.1", "18.0": "2.0",
            "26.0": "26.0", "27.0": "27.0", ios_version: ios_version,
        }
        xr_to_ios = {
            "1.0": "17.1", "1.1": "17.4", "2.0": "18.0",
            "26.0": "26.0", "27.0": "27.0", ios_version: ios_version,
        }
        version_map = {
            "iOS_visionOS": ios_to_xr,
            "visionOS_iOS": xr_to_ios,
            "iOS_xrOS": dict(ios_to_xr),
            "xrOS_iOS": dict(xr_to_ios),
        }

    settings: dict[str, Any] = {
        "CanonicalName": f"{plat_name}{ios_version}",
        "DisplayName": f"{display_prefix} {ios_version}",
        "IsBaseSDK": "YES",
        "MinimalDisplayName": ios_version,
        "MaximumDeploymentTarget": ios_version,
        "Version": ios_version,
        "DefaultProperties": {
            "PLATFORM_NAME": plat_name,
            deploy_key: ios_deployment_target,
        },
        "SupportedTargets": {plat_name: target_cfg},
    }
    if version_map:
        settings["VersionMap"] = version_map
    (sdk_dir / "SDKSettings.json").write_text(
        json.dumps(settings, indent=2) + "\n", encoding="utf-8", newline="\n"
    )


def _ver_tuple(ver_str: str) -> tuple[int, int, int]:
    parts = [int(p) for p in ver_str.split(".") if p.isdigit()]
    while len(parts) < 3:
        parts.append(0)
    return (parts[0], parts[1], parts[2])


def _format_ver_tuple(ver: tuple[int, int, int]) -> str:
    return f"{ver[0]}.{ver[1]}.{ver[2]}" if ver[2] > 0 else f"{ver[0]}.{ver[1]}"


def _strip_quoted_strings(text: str) -> str:
    return _QUOTED_STR_RE.sub("", text)


def _map_macos_to_ios_tuple(mac_ver_str: str, avail_os: str = "iOS") -> tuple[int, int, int]:
    maj, min_, _patch = _ver_tuple(mac_ver_str)
    if avail_os == "visionOS":
        if maj >= 26:
            return (maj, min_, 0)
        if maj >= 15:
            return (2, 0, 0)
        return (1, 0, 0)
    if avail_os == "watchOS":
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


def _split_leading_attrs(line: str) -> tuple[str, str]:
    n = len(line)
    i = 0
    while i < n and line[i] in " \t":
        i += 1
    if i >= n or line[i] != "@":
        return ("", line)
    while i < n:
        if line[i] == "@":
            i += 1
            if i >= n or not (line[i].isalpha() or line[i] == "_"):
                return ("", line)
            while i < n and (line[i].isalnum() or line[i] == "_"):
                i += 1
            if i < n and line[i] == "(":
                depth = 1
                i += 1
                in_str = False
                while i < n and depth > 0:
                    ch = line[i]
                    if in_str:
                        if ch == "\\" and i + 1 < n:
                            i += 2
                            continue
                        if ch == '"':
                            in_str = False
                    else:
                        if ch == '"':
                            in_str = True
                        elif ch == "(":
                            depth += 1
                        elif ch == ")":
                            depth -= 1
                    i += 1
            while i < n and line[i] in " \t":
                i += 1
            continue
        break
    return (line[:i], line[i:])


def _is_pure_attr_line(line: str) -> bool:
    attr_prefix, rest = _split_leading_attrs(line)
    rest_s = rest.lstrip()
    return bool(attr_prefix.strip()) and (not rest_s or rest_s.startswith("//"))


def _paren_delta_outside_strings(line: str) -> int:
    delta = 0
    i = 0
    n = len(line)
    in_str = False
    while i < n:
        ch = line[i]
        if in_str:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_str = False
            i += 1
            continue
        if ch == "/" and i + 1 < n and line[i + 1] == "/":
            break
        if ch == '"':
            in_str = True
        elif ch == "(":
            delta += 1
        elif ch == ")":
            delta -= 1
        i += 1
    return delta


def _pop_preceding_attrs(out_lines: list[str]) -> None:
    while out_lines:
        last = out_lines[-1]
        if _is_pure_attr_line(last):
            out_lines.pop()
            continue
        if last.rstrip().endswith(")"):
            depth = 0
            idx = len(out_lines) - 1
            matched = False
            while idx >= 0:
                cur = out_lines[idx]
                depth += _paren_delta_outside_strings(cur)
                if cur.lstrip().startswith("@") and depth == 0:
                    matched = True
                    break
                if depth >= 0:
                    break
                idx -= 1
            if matched:
                del out_lines[idx:]
                continue
        break


def _strip_swiftui_wrapper_macros(lines: list[str]) -> list[str]:
    out_lines: list[str] = []
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        if line.lstrip().startswith("//") or not _SWIFTUI_WRAPPER_MACRO_DECL_RE.search(line):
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
                if s.startswith(("}", "#endif", "#else")) or _TOP_LEVEL_DECL_START_RE.match(cur):
                    j -= 1
                    break
            if not seen_eq and "=" in _strip_quoted_strings(cur):
                seen_eq = True
                eq_idx = cur.find("=")
                paren_depth += _paren_delta_outside_strings(cur[eq_idx + 1 :])
            elif seen_eq:
                paren_depth += _paren_delta_outside_strings(cur)
            if seen_eq and paren_depth <= 0:
                break
            j += 1
        end_idx = min(j, n - 1)
        joined = "\n".join(lines[i : end_idx + 1])
        if "SwiftUIMacros" in joined or "externalMacro" in joined:
            _pop_preceding_attrs(out_lines)
            i = end_idx + 1
            continue
        out_lines.append(line)
        i += 1
    return out_lines


def _scan_braces_outside_strings(line: str) -> list[str]:
    braces: list[str] = []
    i = 0
    n = len(line)
    in_str = False
    in_block_comment = False
    while i < n:
        ch = line[i]
        if in_block_comment:
            if ch == "*" and i + 1 < n and line[i + 1] == "/":
                in_block_comment = False
                i += 2
                continue
            i += 1
            continue
        if in_str:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_str = False
            i += 1
            continue
        if ch == "/" and i + 1 < n and line[i + 1] == "/":
            break
        if ch == "/" and i + 1 < n and line[i + 1] == "*":
            in_block_comment = True
            i += 2
            continue
        if ch == '"':
            in_str = True
        elif ch in ("{", "}"):
            braces.append(ch)
        i += 1
    return braces


def _normalize_ios_availability(lines: list[str], *, avail_os: str = "iOS") -> list[str]:
    scope_stack: list[tuple[bool, tuple[int, int, int] | None]] = []
    pending_attrs: list[str] = []
    result: list[str] = []
    os_word_re = re.compile(rf"\b{re.escape(avail_os)}\b")
    os_ver_re = re.compile(rf"\b{re.escape(avail_os)}\s+([0-9]+(?:\.[0-9]+)*)\b")
    os_unavail_re = re.compile(rf"^\s*{re.escape(avail_os)}\s*,.*\bunavailable\b")
    floor_tuple = (1, 0, 0) if avail_os == "visionOS" else ((9, 0, 0) if avail_os == "watchOS" else (13, 0, 0))

    def _rewrite_attr_text(
        text: str,
        eff_base_min: tuple[int, int, int] | None,
    ) -> tuple[str, tuple[int, int, int] | None]:
        best_min = eff_base_min

        def _repl(match: re.Match[str]) -> str:
            nonlocal best_min
            inner = match.group(1)
            stripped = _strip_quoted_strings(inner)
            if "*" not in stripped.split(",") and not re.search(r",\s*\*\s*$", stripped):
                return match.group(0)
            if _AVAIL_KEYWORD_RE.search(stripped):
                return match.group(0)
            if os_word_re.search(stripped):
                return match.group(0)
            m_cat = _MACCATALYST_VER_TOKEN_RE.search(stripped)
            m_mac = _MACOS_VER_TOKEN_RE.search(stripped)
            m_ios = _IOS_VER_TOKEN_RE.search(stripped)
            if m_cat and avail_os in ("iOS", "tvOS"):
                mapped = _ver_tuple(m_cat.group(1))
                token_re = _MACCATALYST_VER_TOKEN_RE
            elif m_mac:
                mapped = _map_macos_to_ios_tuple(m_mac.group(1), avail_os=avail_os)
                token_re = _MACOS_VER_TOKEN_RE
            elif m_ios:
                ios_maj, ios_min, _ = _ver_tuple(m_ios.group(1))
                if avail_os == "visionOS":
                    mapped = (ios_maj, ios_min, 0) if ios_maj >= 26 else ((2, 0, 0) if ios_maj >= 18 else (1, 0, 0))
                elif avail_os == "watchOS":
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
            os_clause = f", {avail_os} {_format_ver_tuple(eff_tuple)}"
            new_inner = token_re.sub(lambda tm: f"{tm.group(0)}{os_clause}", inner, count=1)
            return f"@available({new_inner})"

        return _AVAIL_ATTR_RE.sub(_repl, text), best_min

    for line in lines:
        stripped_line = line.strip()
        if not stripped_line or stripped_line.startswith("//") or stripped_line.startswith(("#if", "#else", "#elseif", "#endif")):
            if pending_attrs:
                result.extend(pending_attrs)
                pending_attrs.clear()
            result.append(line)
            continue

        attr_prefix, rest = _split_leading_attrs(line)
        rest_stripped = rest.lstrip()
        if attr_prefix.strip() and (not rest_stripped or rest_stripped.startswith("//")):
            pending_attrs.append(line)
            continue

        # Inspect combined attribute group (pending_attrs + inline attr_prefix)
        group_texts = [*pending_attrs]
        if attr_prefix.strip():
            group_texts.append(attr_prefix)
        group_ios_unavail = False
        group_explicit_ios: tuple[int, int, int] | None = None
        for gt in group_texts:
            for am in _AVAIL_ATTR_RE.finditer(gt):
                s_inner = _strip_quoted_strings(am.group(1))
                if os_unavail_re.match(s_inner):
                    group_ios_unavail = True
                elif (
                    ("*" in s_inner.split(",") or re.search(r",\s*\*\s*$", s_inner))
                    and not _AVAIL_KEYWORD_RE.search(s_inner)
                ):
                    mi = os_ver_re.search(s_inner)
                    if mi:
                        vt = _ver_tuple(mi.group(1))
                        if group_explicit_ios is None or vt > group_explicit_ios:
                            group_explicit_ios = vt

        enc_unavail = any(u for u, _ in scope_stack)
        enc_min_ios = max((m for _, m in scope_stack if m is not None), default=None)
        eff_unavail = enc_unavail or group_ios_unavail
        eff_base_candidates = [v for v in (enc_min_ios, group_explicit_ios) if v is not None]
        eff_base_min = max(eff_base_candidates) if eff_base_candidates else None
        decl_min_ios = eff_base_min

        if not eff_unavail and group_texts:
            new_pending: list[str] = []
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
            if br == "{":
                scope_stack.append((eff_unavail, decl_min_ios))
            elif br == "}" and scope_stack:
                scope_stack.pop()

    if pending_attrs:
        result.extend(pending_attrs)
    return result


def rewrite_swiftinterface_for_ios(
    content: str,
    *,
    out_arch: str,
    ios_version: str,
    simulator: bool = False,
    min_ios_version: str = "13.0",
    llvm_sys: str = "ios",
    avail_os: str = "iOS",
    fw_stem: str = "",
) -> str:
    """Rewrite a MacCatalyst/macOS .swiftinterface header for iOS, watchOS, tvOS, visionOS, or Simulators."""
    env_suffix = "-simulator" if simulator else ""
    fallback_ver = ios_version or min_ios_version
    min_floor = (1, 0, 0) if llvm_sys == "xros" else ((9, 0, 0) if llvm_sys == "watchos" else (13, 0, 0))
    out_lines: list[str] = []

    def _replace_target(match: re.Match[str]) -> str:
        prefix, os_name, ver = match.group(1), match.group(2), match.group(3)
        if os_name != llvm_sys or not ver or _ver_tuple(ver) < min_floor:
            eff_ver = fallback_ver
        else:
            eff_ver = ver
        return f"{prefix}{out_arch}-apple-{llvm_sys}{eff_ver}{env_suffix}"

    skip_nscontrol_ext = False
    nscontrol_brace_depth = 0
    for line in content.splitlines():
        if skip_nscontrol_ext:
            nscontrol_brace_depth += line.count("{") - line.count("}")
            if nscontrol_brace_depth <= 0:
                skip_nscontrol_ext = False
            continue
        if re.match(r"^\s*extension\s+(?:NSControl\.ControlSize|Foundation(?:::|\.)Process|XPC(?:::|\.)XPCPeerRequirement)\b", line) or (llvm_sys in ("watchos", "tvos", "xros") and ("AVCaption" in line or "AVMutableCaption" in line or (llvm_sys == "watchos" and "MKSelectionAccessory" in line) or (llvm_sys in ("watchos", "tvos") and ("LookAroundPreview" in line or "MKLookAround" in line or "lookAroundViewer" in line)))):
            _pop_preceding_attrs(out_lines)
            nscontrol_brace_depth = line.count("{") - line.count("}")
            if nscontrol_brace_depth > 0:
                skip_nscontrol_ext = True
            continue
        if "NSControl.ControlSize" in line and re.match(r"^\s*public\s+init\s*\(", line):
            _pop_preceding_attrs(out_lines)
            continue
        if (any(tok in line for tok in ("Security::SecTask", "Security.SecTask", "Security::SecStaticCode", "Security.SecStaticCode", "Security::SecCode,", "Security.SecCode,")) or (llvm_sys in ("watchos", "tvos", "xros") and ("AVCaption" in line or "AVMutableCaption" in line or (llvm_sys == "watchos" and "MKSelectionAccessory" in line) or (llvm_sys in ("watchos", "tvos") and ("LookAroundPreview" in line or "MKLookAround" in line or "lookAroundViewer" in line))))) and "{" not in line:
            _pop_preceding_attrs(out_lines)
            continue
        m = _SWIFT_FLAGS_LINE_RE.match(line)
        if m:
            prefix, flags = m.group(1), m.group(2)
            flags, count = _SWIFT_TARGET_ANY_RE.subn(_replace_target, flags)
            if count == 0 and "-ignorable" not in prefix:
                flags = f" -target {out_arch}-apple-{llvm_sys}{fallback_ver}{env_suffix}{flags}"
            flags = _SWIFT_TARGET_ARCH_VARIANT_RE.sub("", flags)
            flags = _SWIFT_TARGET_VARIANT_RE.sub("", flags)
            flags = _sanitize_swift_module_flags(flags)
            flags = _strip_iossupport_and_flatten_versions(flags)
            out_lines.append(f"{prefix}{flags}")
        else:
            out_lines.append(line)
    out_lines = _strip_swiftui_wrapper_macros(out_lines)
    if llvm_sys in ("watchos", "tvos", "xros"):
        out_lines = [re.sub(r"@backDeployed\s*\([^)]*\)\s*", "", ln) for ln in out_lines]
    if llvm_sys == "watchos" and fw_stem == "SwiftUI":
        joined_sw = "\n".join(out_lines)
        joined_sw = re.sub(
            r"get\s*\{\s*\.navigationBar(?:Leading|Trailing)\s*\}",
            "get",
            joined_sw,
        )
        if "import WatchKit" not in joined_sw:
            joined_sw = joined_sw.replace("import Swift\n", "import Swift\n@_exported import WatchKit\n", 1)
        out_lines = joined_sw.splitlines()
    if llvm_sys == "watchos":
        def _align_watch8(m: re.Match[str]) -> str:
            inner = m.group(1)
            m_ios = re.search(r"\biOS\s+([0-9]+)(?:\.([0-9]+))?", inner)
            if m_ios and 17 <= int(m_ios.group(1)) <= 18 and re.search(r"\bwatchOS\s+[1-8](?:\.[0-9]+)?\b", inner):
                w_maj = max(10, int(m_ios.group(1)) - 7)
                w_min = int(m_ios.group(2) or "0")
                inner = re.sub(r"\bwatchOS\s+[1-8](?:\.[0-9]+)?\b", f"watchOS {w_maj}.{w_min}", inner)
            return f"@available({inner})"
        fixed_w: list[str] = []
        recent_ios_unavail = False
        for ln in out_lines:
            s_ln = ln.strip()
            if re.search(r"@available\(\s*iOS\s*,\s*unavailable", s_ln):
                recent_ios_unavail = True
            if fw_stem == "UIKit" and not recent_ios_unavail:
                ln = re.sub(r"@available\(\s*watchOS\s*,\s*unavailable[^)]*\)\s*", "", ln)
            elif fw_stem == "SwiftUI" and re.match(
                r"^\s*extension\s+(?:SwiftUI(?:\.|::))?(?:UIViewControllerRepresentable|UIViewRepresentable)\b",
                s_ln,
            ):
                fixed_w.append("@available(watchOS, unavailable)")

            ln = re.sub(r"@available\(([^)]*\bwatchOS\s+[0-9]+[^)]*)\)", _align_watch8, ln)
            if s_ln and not s_ln.startswith("@"):
                recent_ios_unavail = False
            if ln.strip():
                fixed_w.append(ln)
        out_lines = fixed_w
    out_lines = _normalize_ios_availability(out_lines, avail_os=avail_os)
    trailing_nl = "\n" if content.endswith("\n") else ""
    return "\n".join(out_lines) + trailing_nl


def rewrite_swiftinterface_for_macos(
    content: str,
    *,
    out_arch: str,
    min_macos_version: str = "13.0",
) -> str:
    """Sanitize a macOS .swiftinterface header for OSS Swift 6.4.4 cross-compilation."""
    out_lines: list[str] = []

    def _replace_mac_target(match: re.Match[str]) -> str:
        prefix, ver = match.group(1), match.group(2)
        eff_ver = ver if ver else min_macos_version
        return f"{prefix}{out_arch}-apple-macos{eff_ver}"

    for line in content.splitlines():
        m = _SWIFT_FLAGS_LINE_RE.match(line)
        if m:
            prefix, flags = m.group(1), m.group(2)
            flags = _SWIFT_TARGET_MACOS_ONLY_RE.sub(_replace_mac_target, flags)
            flags = _SWIFT_TARGET_ARCH_VARIANT_RE.sub("", flags)
            flags = _SWIFT_TARGET_VARIANT_RE.sub("", flags)
            flags = _sanitize_swift_module_flags(flags)
            out_lines.append(f"{prefix}{flags}")
        else:
            out_lines.append(line)
    out_lines = _strip_swiftui_wrapper_macros(out_lines)
    trailing_nl = "\n" if content.endswith("\n") else ""
    return "\n".join(out_lines) + trailing_nl


def _pick_swiftinterface_source(
    swiftmod_dir: Path,
    *,
    out_arch: str,
    allow_macos_fallback: bool,
) -> Path | None:
    if out_arch == "x86_64":
        macabi_order = (
            "x86_64-apple-ios-macabi.swiftinterface",
            "arm64-apple-ios-macabi.swiftinterface",
            "arm64e-apple-ios-macabi.swiftinterface",
        )
        macos_order = (
            "x86_64-apple-macos.swiftinterface",
            "arm64-apple-macos.swiftinterface",
        )
    else:
        macabi_order = (
            "arm64e-apple-ios-macabi.swiftinterface",
            "arm64-apple-ios-macabi.swiftinterface",
            "arm64e.x1-apple-ios-macabi.swiftinterface",
        )
        macos_order = (
            "arm64e-apple-macos.swiftinterface",
            "arm64-apple-macos.swiftinterface",
            "arm64e.x1-apple-macos.swiftinterface",
        )

    for name in macabi_order:
        cand = swiftmod_dir / name
        if cand.is_file() or cand.is_symlink():
            return cand

    # Any non-private *-ios-macabi.swiftinterface
    for cand in sorted(swiftmod_dir.glob("*-ios-macabi.swiftinterface")):
        if ".private." in cand.name:
            continue
        if cand.is_file() or cand.is_symlink():
            return cand

    if allow_macos_fallback:
        for name in macos_order:
            cand = swiftmod_dir / name
            if cand.is_file() or cand.is_symlink():
                return cand
    ios_order = (
        (
            "x86_64-apple-ios-simulator.swiftinterface",
            "arm64-apple-ios-simulator.swiftinterface",
            "arm64-apple-ios.swiftinterface",
        )
        if out_arch == "x86_64"
        else (
            "arm64e-apple-ios.swiftinterface",
            "arm64-apple-ios.swiftinterface",
        )
    )
    for name in ios_order:
        cand = swiftmod_dir / name
        if cand.is_file() or cand.is_symlink():
            return cand
    return None


def _framework_stem_for_path(swiftmod_dir: Path) -> str:
    for parent in swiftmod_dir.parents:
        if parent.name.endswith(".framework"):
            return parent.stem
    return ""


def synthesize_ios_swiftinterfaces(
    sdk_dir: Path,
    *,
    platform: str,
    ios_version: str,
) -> int:
    """Synthesize Apple platform (.swiftinterface) files across a staged SDK tree."""
    spec = _resolve_synth_spec(platform)
    is_sim = bool(spec["is_sim"])
    llvm_sys = str(spec["llvm_sys"])
    avail_os = str(spec["avail_os"])
    targets = (
        (
            ("arm64", f"arm64-apple-{llvm_sys}-simulator.swiftinterface"),
            ("x86_64", f"x86_64-apple-{llvm_sys}-simulator.swiftinterface"),
        )
        if is_sim
        else (
            ("arm64", f"arm64-apple-{llvm_sys}.swiftinterface"),
            ("arm64e", f"arm64e-apple-{llvm_sys}.swiftinterface"),
        )
    )
    roots = (
        (sdk_dir / "System" / "Library" / "Frameworks", False),
        (sdk_dir / "System" / "Library" / "PrivateFrameworks", False),
        (sdk_dir / "System" / "Library" / "SubFrameworks", False),
        (sdk_dir / "usr" / "lib" / "swift", True),
    )

    written = 0
    sdk_root = sdk_dir.resolve()
    keep_names = {out_name for _arch, out_name in targets}
    visited_swiftmods: set[Path] = set()
    for root, in_usr_lib_swift in roots:
        if not root.is_dir():
            continue
        for cur_str, dirnames, _filenames in os.walk(root, followlinks=False):
            cur = Path(cur_str)
            next_dirs: list[str] = []
            for dname in sorted(dirnames):
                cand_dir = cur / dname
                if dname.endswith(".swiftmodule"):
                    try:
                        resolved_mod = cand_dir.resolve()
                    except OSError:
                        continue
                    if (
                        not resolved_mod.is_dir()
                        or resolved_mod in visited_swiftmods
                        or not resolved_mod.is_relative_to(sdk_root)
                    ):
                        continue
                    visited_swiftmods.add(resolved_mod)
                    fw_stem = "" if in_usr_lib_swift else _framework_stem_for_path(cand_dir)
                    allow_macos = in_usr_lib_swift or (fw_stem not in _MACOS_ONLY_FRAMEWORKS)
                    for out_arch, out_name in targets:
                        src = _pick_swiftinterface_source(
                            resolved_mod,
                            out_arch=out_arch,
                            allow_macos_fallback=allow_macos,
                        )
                        if src is None:
                            continue
                        try:
                            resolved_src = src.resolve()
                            if not resolved_src.is_file():
                                continue
                            raw_text = resolved_src.read_text(encoding="utf-8", errors="surrogateescape")
                        except OSError:
                            continue
                        rewritten = rewrite_swiftinterface_for_ios(
                            raw_text,
                            out_arch=out_arch,
                            ios_version=ios_version,
                            simulator=is_sim,
                            llvm_sys=llvm_sys,
                            avail_os=avail_os,
                            fw_stem=fw_stem,
                        )
                        dst = resolved_mod / out_name
                        if dst.exists() or dst.is_symlink():
                            dst.unlink()
                        dst.write_text(rewritten, encoding="utf-8", errors="surrogateescape", newline="\n")
                        written += 1
                    for leftover in list(resolved_mod.iterdir()):
                        lname = leftover.name
                        if lname in keep_names:
                            continue
                        if lname.endswith(".swiftinterface") or lname.startswith("arm64e.x1-"):
                            _remove_path(leftover)
                elif not cand_dir.is_symlink():
                    next_dirs.append(dname)
            dirnames[:] = next_dirs
    return written


def sanitize_macos_sdk_for_swift(
    sdk_path: Path,
    *,
    min_macos_version: str = "13.0",
    force: bool = False,
) -> int:
    """Sanitize a staged MacOSX.sdk for OSS Swift 6.4.4 cross-compilation (idempotent)."""
    sdk_root = Path(sdk_path).resolve()
    if not sdk_root.is_dir():
        return 0
    marker = sdk_root / _MACOS_SWIFT_SANITIZE_MARKER
    expected = f"schema=5\nmin_macos={min_macos_version}\n"
    if not force and marker.is_file():
        try:
            if marker.read_text(encoding="utf-8") == expected:
                return 0
        except OSError:
            pass

    _prune_duplicate_usr_swiftmodules(sdk_root)

    roots = (
        sdk_root / "System" / "Library" / "Frameworks",
        sdk_root / "System" / "Library" / "PrivateFrameworks",
        sdk_root / "System" / "Library" / "SubFrameworks",
        sdk_root / "usr" / "lib" / "swift",
    )
    visited_swiftmods: set[Path] = set()
    rewritten = 0

    for root in roots:
        if not root.is_dir():
            continue
        for cur_str, dirnames, _filenames in os.walk(root, followlinks=False):
            cur = Path(cur_str)
            next_dirs: list[str] = []
            for dname in sorted(dirnames):
                cand_dir = cur / dname
                if dname.endswith(".swiftmodule"):
                    try:
                        resolved_mod = cand_dir.resolve()
                    except OSError:
                        continue
                    if (
                        not resolved_mod.is_dir()
                        or resolved_mod in visited_swiftmods
                        or not resolved_mod.is_relative_to(sdk_root)
                    ):
                        continue
                    visited_swiftmods.add(resolved_mod)

                    # Read arm64 source before modifying/removing anything
                    arm64_src: Path | None = None
                    for cand_name in (
                        "arm64-apple-macos.swiftinterface",
                        "arm64e-apple-macos.swiftinterface",
                        "arm64e.x1-apple-macos.swiftinterface",
                    ):
                        c = resolved_mod / cand_name
                        if c.is_file() or c.is_symlink():
                            arm64_src = c
                            break
                    arm64_raw = ""
                    if arm64_src is not None:
                        try:
                            rs = arm64_src.resolve()
                            if rs.is_file():
                                arm64_raw = rs.read_text(encoding="utf-8", errors="surrogateescape")
                        except OSError:
                            arm64_raw = ""

                    # Sanitize arm64e and x86_64 in-place
                    for out_arch, fname in (
                        ("arm64e", "arm64e-apple-macos.swiftinterface"),
                        ("x86_64", "x86_64-apple-macos.swiftinterface"),
                    ):
                        target_file = resolved_mod / fname
                        if target_file.is_file() or target_file.is_symlink():
                            try:
                                rt = target_file.resolve()
                                if not rt.is_file():
                                    continue
                                raw = rt.read_text(encoding="utf-8", errors="surrogateescape")
                                cleaned = rewrite_swiftinterface_for_macos(
                                    raw, out_arch=out_arch, min_macos_version=min_macos_version
                                )
                                if target_file.is_symlink():
                                    target_file.unlink()
                                target_file.write_text(
                                    cleaned, encoding="utf-8", errors="surrogateescape", newline="\n"
                                )
                                rewritten += 1
                            except OSError:
                                continue

                    # Write arm64-apple-macos.swiftinterface
                    if arm64_raw:
                        try:
                            cleaned_arm64 = rewrite_swiftinterface_for_macos(
                                arm64_raw, out_arch="arm64", min_macos_version=min_macos_version
                            )
                            dst_arm64 = resolved_mod / "arm64-apple-macos.swiftinterface"
                            if dst_arm64.exists() or dst_arm64.is_symlink():
                                dst_arm64.unlink()
                            dst_arm64.write_text(
                                cleaned_arm64, encoding="utf-8", errors="surrogateescape", newline="\n"
                            )
                            rewritten += 1
                        except OSError:
                            pass

                    # Remove arm64e.x1-* after reading
                    for entry in list(resolved_mod.iterdir()):
                        if entry.name.startswith("arm64e.x1-"):
                            _remove_path(entry)
                elif not cand_dir.is_symlink():
                    next_dirs.append(dname)
            dirnames[:] = next_dirs

    try:
        marker.write_text(expected, encoding="utf-8", newline="\n")
    except OSError:
        pass
    log_info(
        f"Sanitized {sdk_root.name} for Swift 6.4.4 (min_macos={min_macos_version}, "
        f"swiftinterfaces={rewritten})"
    )
    return rewritten


def _mirror_runtime_swift_support(
    runtime_swift_root: Path,
    sdk_dir: Path,
    *,
    platform: str,
) -> None:
    """Link/mirror Swift shims, bridging, clang, and platform swiftmodules into sdk_dir."""
    if not runtime_swift_root.is_dir():
        return
    dst_swift = sdk_dir / "usr" / "lib" / "swift"
    dst_swift.mkdir(parents=True, exist_ok=True)
    for name in ("shims", "clang", "bridging", "swiftToCxx"):
        src_entry = runtime_swift_root / name
        if src_entry.is_dir():
            _mirror_tree_for_ios(src_entry, dst_swift / name, prefer_overwrite=False)
        elif src_entry.is_file():
            _link_or_copy(src_entry, dst_swift / name, prefer_overwrite=False)

    # Mirror top-level *.swiftmodule dirs from CLT runtime if present
    for entry in sorted(runtime_swift_root.iterdir()):
        if entry.name.endswith(".swiftmodule") and entry.is_dir():
            _mirror_tree_for_ios(entry, dst_swift / entry.name, prefer_overwrite=False)

    plat_dir = runtime_swift_root / platform
    if plat_dir.is_dir():
        _mirror_tree_for_ios(plat_dir, dst_swift, prefer_overwrite=True)


def _ensure_usr_lib_swift_tbds_rewritten(sdk_dir: Path) -> None:
    swift_dir = sdk_dir / "usr" / "lib" / "swift"
    if not swift_dir.is_dir():
        return
    for tbd in sorted(swift_dir.glob("libswift*.tbd")):
        try:
            resolved = tbd.resolve() if tbd.is_symlink() else tbd
            if not resolved.is_file():
                continue
            orig = resolved.read_text(encoding="utf-8", errors="surrogateescape")
            updated = rewrite_tbd_for_ios(orig)
            if updated != orig:
                if tbd.is_symlink():
                    tbd.unlink()
                tbd.write_text(updated, encoding="utf-8", errors="surrogateescape")
        except OSError:
            continue


_MACOS_ONLY_FRAMEWORK_NAMES = frozenset({
    "AppKit",
    "Cocoa",
    "Automator",
    "AppleScriptKit",
    "AppleScriptObjC",
    "InstallerPlugins",
    "PreferencePanes",
    "ScreenSaver",
    "ScriptingBridge",
    "SecurityInterface",
    "SecurityUI",
})


def _prune_macos_only_frameworks(sdk_dir: Path, *, llvm_sys: str = "ios") -> None:
    """Remove macOS-exclusive AppKit/Cocoa frameworks from synthesized embedded-OS SDKs so
    `#if canImport(AppKit)` / `#if canImport(Cocoa)` evaluates to false on iOS/watchOS/tvOS/visionOS."""
    for rel in (
        Path("System/Library/Frameworks"),
        Path("System/Library/SubFrameworks"),
        Path("System/Library/PrivateFrameworks"),
    ):
        fdir = sdk_dir / rel
        if not fdir.is_dir():
            continue
        for entry in list(fdir.iterdir()):
            if not entry.name.endswith(".framework"):
                continue
            stem = entry.name[:-10]
            if stem in _MACOS_ONLY_FRAMEWORK_NAMES or stem.endswith("_AppKit"):
                _remove_path(entry)
    usr_swift = sdk_dir / "usr" / "lib" / "swift"
    if usr_swift.is_dir():
        for pat in ("AppKit.swiftmodule", "*_AppKit.swiftmodule", "libswiftAppKit.tbd"):
            for item in list(usr_swift.glob(pat)):
                _remove_path(item)
    if llvm_sys in ("watchos", "tvos"):
        for omit_fw in (("FileProvider", "AVKit", "_AVKit_SwiftUI") if llvm_sys == "watchos" else ("FileProvider",)):
            fw_p = sdk_dir / f"System/Library/Frameworks/{omit_fw}.framework"
            if fw_p.is_dir():
                for sm in [
                    fw_p / f"Modules/{omit_fw}.swiftmodule",
                    *fw_p.glob(f"Versions/*/Modules/{omit_fw}.swiftmodule"),
                    fw_p / f"Modules/{omit_fw}.swiftcrossimport",
                    *fw_p.glob(f"Versions/*/Modules/{omit_fw}.swiftcrossimport"),
                ]:
                    if sm.exists() or sm.is_symlink():
                        _remove_path(sm)


def _relax_watchos_c_unavailability(sdk_dir: Path) -> None:
    """Allow MacCatalyst-derived SwiftUICore/SwiftUI/WidgetKit .swiftinterface files to compile on
    synthesized watchOS SDKs where C headers mark CALayer/UIView `API_UNAVAILABLE(watchos)`."""
    inc = sdk_dir / "usr" / "include"
    if not inc.exists():
        return
    if inc.is_symlink():
        target = inc.resolve()
        inc.unlink()
        inc.mkdir(parents=True, exist_ok=True)
        for child in target.iterdir():
            dst_c = inc / child.name
            try:
                os.symlink(child, dst_c)
            except OSError:
                if child.is_dir():
                    shutil.copytree(child, dst_c, symlinks=False, dirs_exist_ok=True)
                else:
                    shutil.copy2(child, dst_c)
    for rel_name, repls in (
        ("AvailabilityInternal.h", (("watchos,unavailable", "watchos,introduced=2.0"),)),
        ("Availability.h", (("__OS_AVAILABILITY(watchos,unavailable)", ""),)),
    ):
        hp = inc / rel_name
        if not hp.exists():
            continue
        try:
            raw = hp.resolve().read_text(encoding="utf-8", errors="surrogateescape")
        except OSError:
            continue
        updated = raw
        for old_s, new_s in repls:
            updated = updated.replace(old_s, new_s)
        if updated != raw:
            if hp.is_symlink():
                hp.unlink()
            hp.write_text(updated, encoding="utf-8", errors="surrogateescape", newline="\n")
    wcs_hdr = sdk_dir / "System/Library/Frameworks/WatchConnectivity.framework/Headers/WCSession.h"
    if wcs_hdr.exists():
        try:
            wcs_raw = wcs_hdr.resolve().read_text(encoding="utf-8", errors="surrogateescape")
        except OSError:
            wcs_raw = ""
        target_wcs = "- (void)sessionDidBecomeInactive:(WCSession *)session"
        if target_wcs in wcs_raw and "@optional\n- (void)sessionDidBecomeInactive:" not in wcs_raw:
            cur_anc: list[Path] = []
            p_c = wcs_hdr.parent
            while p_c != sdk_dir and sdk_dir in p_c.parents:
                cur_anc.append(p_c)
                p_c = p_c.parent
            for anc in reversed(cur_anc):
                if anc.is_symlink():
                    t_dir = anc.resolve()
                    anc.unlink()
                    anc.mkdir(parents=True, exist_ok=True)
                    for ch in t_dir.iterdir():
                        try:
                            os.symlink(ch, anc / ch.name)
                        except OSError:
                            if ch.is_dir():
                                shutil.copytree(ch, anc / ch.name, symlinks=False, dirs_exist_ok=True)
                            else:
                                shutil.copy2(ch, anc / ch.name)
            if wcs_hdr.is_symlink():
                wcs_hdr.unlink()
            wcs_hdr.write_text(
                wcs_raw.replace(target_wcs, "@optional\n" + target_wcs, 1),
                encoding="utf-8",
                errors="surrogateescape",
                newline="\n",
            )


def _prune_duplicate_usr_swiftmodules(sdk_dir: Path) -> list[str]:
    """Remove usr/lib/swift and PrivateFrameworks *.swiftmodule shadowed by Frameworks/SubFrameworks.

    In MacOSX27.3.sdk, modules like DataDetection, Contacts, NearbyInteraction, and Vision
    exist in BOTH Frameworks/<Name>.framework/Modules/<Name>.swiftmodule and
    usr/lib/swift/<Name>.swiftmodule, and modules like CoreGraphics, CoreText, and ImageIO
    are duplicated under System/Library/PrivateFrameworks/, causing LockFileManager deadlocks.
    """
    fw_stems: set[str] = set()
    for base in (
        sdk_dir / "System" / "Library" / "Frameworks",
        sdk_dir / "System" / "Library" / "SubFrameworks",
    ):
        if not base.is_dir():
            continue
        for fw in base.glob("*.framework"):
            stem = fw.stem
            candidates = [
                fw / "Modules" / f"{stem}.swiftmodule",
                *fw.glob(f"Versions/*/Modules/{stem}.swiftmodule"),
            ]
            if any(c.exists() or c.is_symlink() for c in candidates):
                fw_stems.add(stem)

    usr_swift = sdk_dir / "usr" / "lib" / "swift"
    pruned_usr: list[str] = []
    if usr_swift.is_dir() and fw_stems:
        for entry in sorted(usr_swift.glob("*.swiftmodule")):
            if entry.stem in fw_stems:
                _remove_path(entry)
                pruned_usr.append(entry.stem)

    priv_dir = sdk_dir / "System" / "Library" / "PrivateFrameworks"
    pruned_priv: set[str] = set()
    if priv_dir.is_dir() and fw_stems:
        priv_entries = sorted(priv_dir.rglob("*.swiftmodule"))
        for entry in priv_entries:
            if entry.stem in fw_stems and (entry.exists() or entry.is_symlink()):
                _remove_path(entry)
                pruned_priv.add(entry.stem)

    if pruned_usr:
        log_info(
            f"Pruned {len(pruned_usr)} duplicate usr/lib/swift/*.swiftmodule overlay(s) "
            f"shadowed by Frameworks: {', '.join(pruned_usr)}"
        )
    if pruned_priv:
        sorted_priv = sorted(pruned_priv)
        log_info(
            f"Pruned {len(sorted_priv)} duplicate PrivateFrameworks/**/*.swiftmodule overlay(s) "
            f"shadowed by Frameworks: {', '.join(sorted_priv)}"
        )
    return sorted(set(pruned_usr) | pruned_priv)


def synthesize_ios_sdk(
    macos_sdk: Path,
    output_dir: Path,
    *,
    platform: str = "iphoneos",
    ios_deployment_target: str = "16.0",
    runtime_swift_root: Path | None = None,
    force: bool = False,
) -> Path:
    """Synthesize a single Apple platform SDK (iOS, watchOS, tvOS, visionOS, or Simulator) from MacOSX.sdk."""
    spec = _resolve_synth_spec(platform)
    plat = str(spec["plat_name"])
    llvm_sys = str(spec["llvm_sys"])

    src_sdk = Path(macos_sdk).resolve()
    if not src_sdk.is_dir():
        raise FileNotFoundError(f"MacOSX.sdk directory not found: {src_sdk}")

    sdk_dir = Path(output_dir)
    macos_ver = _read_macos_sdk_version(src_sdk)
    ios_ver = _derive_ios_version(macos_ver, llvm_sys=llvm_sys)
    from src.host_adapter import can_create_symlinks

    symlinks_ok = (os.name != "nt") and can_create_symlinks(
        sdk_dir.parent if sdk_dir.parent.exists() else None
    )
    flat_suffix = "" if symlinks_ok else "flat=1\n"
    marker = sdk_dir / _SYNTH_MARKER
    expected_marker = (
        f"schema=36\nplatform={plat}\nsource={macos_ver}\nos_ver={ios_ver}\ndeploy={ios_deployment_target}\n{flat_suffix}"
    )

    if not force and marker.is_file() and (sdk_dir / "SDKSettings.json").is_file():
        try:
            if marker.read_text(encoding="utf-8") == expected_marker:
                return sdk_dir.resolve()
        except OSError:
            pass

    if sdk_dir.exists():
        shutil.rmtree(sdk_dir)
    sdk_dir.mkdir(parents=True, exist_ok=True)

    ios_support = src_sdk / "System" / "iOSSupport"

    # 1. usr/include
    src_inc = src_sdk / "usr" / "include"
    sup_inc = ios_support / "usr" / "include"
    dst_inc = sdk_dir / "usr" / "include"
    if sup_inc.is_dir() and src_inc.is_dir():
        _mirror_tree_for_ios(src_inc, dst_inc, prefer_overwrite=False)
        _mirror_tree_for_ios(sup_inc, dst_inc, prefer_overwrite=True)
    elif src_inc.is_dir():
        dst_inc.parent.mkdir(parents=True, exist_ok=True)
        if symlinks_ok:
            try:
                os.symlink(src_inc, dst_inc)
            except (OSError, NotImplementedError):
                shutil.copytree(src_inc, dst_inc, symlinks=False, dirs_exist_ok=True)
        else:
            shutil.copytree(src_inc, dst_inc, symlinks=False, dirs_exist_ok=True)

    # 2. Mirror base MacOSX.sdk usr/lib & System/Library/{Frameworks,PrivateFrameworks,SubFrameworks}
    rel_subtrees = (
        Path("usr") / "lib",
        Path("System") / "Library" / "Frameworks",
        Path("System") / "Library" / "PrivateFrameworks",
        Path("System") / "Library" / "SubFrameworks",
    )
    for rel in rel_subtrees:
        _mirror_tree_for_ios(src_sdk / rel, sdk_dir / rel, prefer_overwrite=False)

    # 3. Overlay System/iOSSupport with prefer_overwrite=True
    for rel in rel_subtrees:
        _mirror_tree_for_ios(ios_support / rel, sdk_dir / rel, prefer_overwrite=True)

    # 3b. Bridge Cryptex nested frameworks (WebKitLegacy, WebCore) into PrivateFrameworks
    _bridge_cryptex_nested_frameworks(src_sdk, sdk_dir)

    # 3c. Mirror CLT runtime Swift shims/clang/bridging/swiftToCxx & platform swiftmodules
    if runtime_swift_root is not None:
        _mirror_runtime_swift_support(runtime_swift_root, sdk_dir, platform=plat)

    # 4. Complete SubFrameworks -> Frameworks symlinks (e.g. UIUtilities.framework)
    _link_subframeworks(sdk_dir)

    # 5. Inject Clean-Room OpenGLES.framework stub & guard CLT-stripped framework includes
    _inject_opengles_stub(sdk_dir)
    _inject_devicediscoveryui_stub(sdk_dir, llvm_sys=llvm_sys, ios_version=ios_ver, is_sim=bool(spec["is_sim"]))
    _inject_watchkit_stub(sdk_dir, llvm_sys=llvm_sys)
    _guard_missing_clt_framework_includes(sdk_dir)

    # 5b. Prune macOS-only AppKit/Cocoa frameworks & duplicate usr/lib/swift overlays
    _prune_macos_only_frameworks(sdk_dir, llvm_sys=llvm_sys)
    if llvm_sys == "watchos":
        _relax_watchos_c_unavailability(sdk_dir)
    _prune_duplicate_usr_swiftmodules(sdk_dir)

    # 6. Synthesize iOS / Simulator .swiftinterface files & normalize libswift*.tbd
    iface_count = synthesize_ios_swiftinterfaces(sdk_dir, platform=plat, ios_version=ios_ver)
    _ensure_usr_lib_swift_tbds_rewritten(sdk_dir)

    # 7. Emit SDKSettings.json + idempotency marker
    _write_ios_sdk_settings(
        sdk_dir,
        platform=plat,
        ios_version=ios_ver,
        ios_deployment_target=ios_deployment_target,
    )
    marker.write_text(expected_marker, encoding="utf-8", newline="\n")
    log_info(
        f"Synthesized {sdk_dir.name} ({ios_ver}, deploy={ios_deployment_target}, "
        f"swiftinterfaces={iface_count}) from {src_sdk.name}"
    )
    return sdk_dir.resolve()


def synthesize_ios_sdks(
    macos_sdk: Path,
    output_root: Path,
    *,
    ios_deployment_target: str = "16.0",
    runtime_swift_root: Path | None = None,
    force: bool = False,
) -> tuple[Path, Path]:
    """Synthesize both `<output_root>/iPhoneOS.sdk` and `<output_root>/iPhoneSimulator.sdk`."""
    root = Path(output_root)
    root.mkdir(parents=True, exist_ok=True)
    ios_sdk = synthesize_ios_sdk(
        macos_sdk,
        root / "iPhoneOS.sdk",
        platform="iphoneos",
        ios_deployment_target=ios_deployment_target,
        runtime_swift_root=runtime_swift_root,
        force=force,
    )
    sim_sdk = synthesize_ios_sdk(
        macos_sdk,
        root / "iPhoneSimulator.sdk",
        platform="iphonesimulator",
        ios_deployment_target=ios_deployment_target,
        runtime_swift_root=runtime_swift_root,
        force=force,
    )
    return ios_sdk, sim_sdk


def synthesize_apple_platform_sdks(
    macos_sdk: Path,
    output_root: Path,
    *,
    platform_family: str,
    deployment_target: str = "",
    runtime_swift_root: Path | None = None,
    force: bool = False,
) -> tuple[Path, Path]:
    """Synthesize `<Device>.sdk` and `<Simulator>.sdk` for `ios`, `watchos`, `tvos`, or `visionos`."""
    fam = platform_family.strip().lower()
    pair_map: dict[str, tuple[str, str]] = {
        "ios": ("iphoneos", "iphonesimulator"),
        "watchos": ("watchos", "watchsimulator"),
        "tvos": ("appletvos", "appletvsimulator"),
        "visionos": ("xros", "xrsimulator"),
        "xros": ("xros", "xrsimulator"),
    }
    if fam not in pair_map:
        raise ValueError(f"Unsupported Apple platform family: {platform_family!r}")
    dev_plat, sim_plat = pair_map[fam]
    dev_spec = _APPLE_SYNTH_SPECS[dev_plat]
    sim_spec = _APPLE_SYNTH_SPECS[sim_plat]
    eff_deploy = deployment_target.strip() or str(dev_spec["default_deploy"])

    root = Path(output_root)
    root.mkdir(parents=True, exist_ok=True)
    dev_sdk = synthesize_ios_sdk(
        macos_sdk,
        root / str(dev_spec["sdk_dir_name"]),
        platform=dev_plat,
        ios_deployment_target=eff_deploy,
        runtime_swift_root=runtime_swift_root,
        force=force,
    )
    sim_sdk = synthesize_ios_sdk(
        macos_sdk,
        root / str(sim_spec["sdk_dir_name"]),
        platform=sim_plat,
        ios_deployment_target=eff_deploy,
        runtime_swift_root=runtime_swift_root,
        force=force,
    )
    return dev_sdk, sim_sdk
