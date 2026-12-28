# SPDX-License-Identifier: Apache-2.0
"""Pure-Python .xcodeproj / .xcworkspace / Package.swift direct cross-builder for Linux & WSL2.

Compiles pure SwiftUI / mixed Swift+C/ObjC targets directly using Apple CLT `.swiftinterface`
modules and official swift.org Linux toolchains — with zero Xcode.xip and zero Apple ID secrets.
"""

from __future__ import annotations

import os
import plistlib
import re
import shlex
import shutil
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from src.common import (
    ensure_executable,
    get_bool_input,
    get_input,
    get_work_dir,
    log_error,
    log_info,
    log_warn,
    mask_secret,
    run_cmd,
    set_github_output,
    which_linux_tool,
)
from src.xcassets_compiler import compile_storyboard_or_xib, compile_xcassets, compile_xcstrings
from src.xcframework_resolver import resolve_xcframework_slice

_PROPRIETARY_EXT_TOOLS: dict[str, str] = {
    ".storyboard": "ibtool",
    ".xib": "ibtool",
    ".xcdatamodeld": "momc",
    ".xcdatamodel": "momc",
    ".mlmodel": "coremlc",
    ".mlpackage": "coremlc",
    ".metal": "metallib",
}

_SWIFT_EXTS = frozenset({".swift"})
_C_EXTS = frozenset({".c", ".m"})
_CXX_EXTS = frozenset({".cc", ".cpp", ".cxx", ".mm"})

_VAR_RE = re.compile(r"\$\(([^)]+)\)|\$\{([^}]+)\}")
_XCCONFIG_INCLUDE_RE = re.compile(r'^\s*#include(\??)\s+"([^"]+)"\s*$')
_XCCONFIG_ASSIGN_RE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)(?:\[([^\]]*)\])?\s*=\s*(.*)$")


class XcodeprojBuildError(RuntimeError):
    """Raised when an Xcode project cannot be parsed or directly compiled on Linux."""


# ---------------------------------------------------------------------------
# OpenStep ASCII Plist Parser (project.pbxproj)
# ---------------------------------------------------------------------------


class _OpenStepParser:
    def __init__(self, text: str) -> None:
        self.text = text
        self.n = len(text)
        self.pos = 0

    def _skip_ws_and_comments(self) -> None:
        text = self.text
        n = self.n
        while self.pos < n:
            ch = text[self.pos]
            if ch in " \t\r\n\f":
                self.pos += 1
            elif ch == "/" and self.pos + 1 < n and text[self.pos + 1] == "/":
                self.pos += 2
                while self.pos < n and text[self.pos] != "\n":
                    self.pos += 1
            elif ch == "/" and self.pos + 1 < n and text[self.pos + 1] == "*":
                end = text.find("*/", self.pos + 2)
                if end == -1:
                    raise XcodeprojBuildError("Unterminated /* comment in project.pbxproj")
                self.pos = end + 2
            else:
                break

    def _parse_quoted(self) -> str:
        self.pos += 1  # consume opening '"'
        out: list[str] = []
        text = self.text
        n = self.n
        while self.pos < n:
            ch = text[self.pos]
            if ch == '"':
                self.pos += 1
                return "".join(out)
            if ch == "\\" and self.pos + 1 < n:
                self.pos += 1
                esc = text[self.pos]
                self.pos += 1
                if esc == "n":
                    out.append("\n")
                elif esc == "r":
                    out.append("\r")
                elif esc == "t":
                    out.append("\t")
                elif esc == "\\":
                    out.append("\\")
                elif esc == '"':
                    out.append('"')
                elif esc == "U" and self.pos + 4 <= n:
                    hex_digits = text[self.pos : self.pos + 4]
                    try:
                        out.append(chr(int(hex_digits, 16)))
                        self.pos += 4
                    except ValueError:
                        out.append("U")
                else:
                    out.append(esc)
                continue
            out.append(ch)
            self.pos += 1
        raise XcodeprojBuildError("Unterminated quoted string in project.pbxproj")

    def _parse_unquoted(self) -> str:
        start = self.pos
        text = self.text
        n = self.n
        while self.pos < n:
            ch = text[self.pos]
            if ch in " \t\r\n\f=;,(){}[]\"<>":
                break
            if ch == "/" and self.pos + 1 < n and text[self.pos + 1] in ("/", "*"):
                break
            self.pos += 1
        if self.pos == start:
            snippet = text[start : start + 24]
            raise XcodeprojBuildError(
                f"Unexpected token at offset {start} in project.pbxproj: {snippet!r}"
            )
        return text[start : self.pos]

    def _parse_string(self) -> str:
        self._skip_ws_and_comments()
        if self.pos >= self.n:
            raise XcodeprojBuildError("Unexpected EOF while reading string in project.pbxproj")
        if self.text[self.pos] == '"':
            return self._parse_quoted()
        return self._parse_unquoted()

    def _parse_data(self) -> bytes:
        self.pos += 1  # '<'
        end = self.text.find(">", self.pos)
        if end == -1:
            raise XcodeprojBuildError("Unterminated <data> token in project.pbxproj")
        hex_str = re.sub(r"\s+", "", self.text[self.pos : end])
        self.pos = end + 1
        try:
            return bytes.fromhex(hex_str)
        except ValueError as exc:
            raise XcodeprojBuildError(f"Invalid hex data in project.pbxproj: {exc}") from exc

    def _parse_array(self) -> list[Any]:
        self.pos += 1  # '('
        items: list[Any] = []
        while True:
            self._skip_ws_and_comments()
            if self.pos >= self.n:
                raise XcodeprojBuildError("Unterminated array '(' in project.pbxproj")
            if self.text[self.pos] == ")":
                self.pos += 1
                return items
            items.append(self.parse_value())
            self._skip_ws_and_comments()
            if self.pos < self.n and self.text[self.pos] == ",":
                self.pos += 1
                continue
            if self.pos < self.n and self.text[self.pos] == ")":
                self.pos += 1
                return items
            raise XcodeprojBuildError(
                f"Expected ',' or ')' in array at offset {self.pos} of project.pbxproj"
            )

    def _parse_dict(self) -> dict[str, Any]:
        self.pos += 1  # '{'
        mapping: dict[str, Any] = {}
        while True:
            self._skip_ws_and_comments()
            if self.pos >= self.n:
                raise XcodeprojBuildError("Unterminated dict '{' in project.pbxproj")
            if self.text[self.pos] == "}":
                self.pos += 1
                return mapping
            key = self._parse_string()
            self._skip_ws_and_comments()
            if self.pos >= self.n or self.text[self.pos] != "=":
                raise XcodeprojBuildError(
                    f"Expected '=' after key {key!r} at offset {self.pos} of project.pbxproj"
                )
            self.pos += 1
            val = self.parse_value()
            self._skip_ws_and_comments()
            if self.pos < self.n and self.text[self.pos] == ";":
                self.pos += 1
            else:
                raise XcodeprojBuildError(
                    f"Expected ';' after value for key {key!r} at offset {self.pos} of project.pbxproj"
                )
            mapping[key] = val

    def parse_value(self) -> Any:
        self._skip_ws_and_comments()
        if self.pos >= self.n:
            raise XcodeprojBuildError("Unexpected EOF in project.pbxproj")
        ch = self.text[self.pos]
        if ch == "{":
            return self._parse_dict()
        if ch == "(":
            return self._parse_array()
        if ch == "<":
            return self._parse_data()
        if ch == '"':
            return self._parse_quoted()
        return self._parse_unquoted()


def parse_pbxproj(content: str | bytes) -> dict[str, Any]:
    """Parse an OpenStep, XML, or binary `project.pbxproj` into a Python dictionary."""
    raw = content.decode("utf-8", errors="replace") if isinstance(content, (bytes, bytearray)) else content
    stripped = raw.lstrip()
    if isinstance(content, (bytes, bytearray)) and content.startswith(b"bplist00"):
        data = plistlib.loads(content)
        if not isinstance(data, dict):
            raise XcodeprojBuildError("Binary project.pbxproj root is not a dictionary")
        return data
    if stripped.startswith("<?xml") or stripped.startswith("<plist"):
        data = plistlib.loads(raw.encode("utf-8"))
        if not isinstance(data, dict):
            raise XcodeprojBuildError("XML project.pbxproj root is not a dictionary")
        return data

    parser = _OpenStepParser(raw)
    result = parser.parse_value()
    if not isinstance(result, dict):
        raise XcodeprojBuildError("OpenStep project.pbxproj root is not a dictionary")
    return result


# ---------------------------------------------------------------------------
# .xcconfig Parser & Build Setting Expansion
# ---------------------------------------------------------------------------


def parse_xcconfig(
    path: str | Path,
    *,
    platform: str = "ios",
    _seen: set[Path] | None = None,
) -> dict[str, str]:
    """Parse an `.xcconfig` file including nested `#include` directives."""
    cfg_path = Path(path).resolve()
    seen = set() if _seen is None else _seen
    if cfg_path in seen or not cfg_path.is_file():
        return {}
    seen.add(cfg_path)

    settings: dict[str, str] = {}
    sdk_tag = "iphoneos" if platform == "ios" else "macosx"
    for raw_line in cfg_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.split("//", 1)[0].strip()
        if not line:
            continue
        inc = _XCCONFIG_INCLUDE_RE.match(line)
        if inc:
            inc_rel = inc.group(2)
            inc_path = (cfg_path.parent / inc_rel).resolve()
            if inc_path.is_file():
                settings.update(parse_xcconfig(inc_path, platform=platform, _seen=seen))
            continue
        assign = _XCCONFIG_ASSIGN_RE.match(line)
        if not assign:
            continue
        key, condition, val = assign.group(1), assign.group(2) or "", assign.group(3).strip()
        if condition:
            if f"sdk={sdk_tag}" not in condition and "sdk=*" not in condition:
                continue
        if "$(inherited)" in val and key in settings:
            val = val.replace("$(inherited)", settings[key]).strip()
        settings[key] = val
    return settings


def _normalize_setting_value(value: Any) -> str:
    if isinstance(value, list):
        return " ".join(str(x) for x in value if str(x).strip())
    if value is None:
        return ""
    return str(value)


def _merge_build_settings(
    base: dict[str, str],
    overlay: dict[str, Any],
) -> dict[str, str]:
    merged = dict(base)
    for key, raw_val in overlay.items():
        val = _normalize_setting_value(raw_val)
        if "$(inherited)" in val:
            prev = merged.get(key, "")
            val = re.sub(r"\s+", " ", val.replace("$(inherited)", prev)).strip()
        merged[key] = val
    return merged


def expand_build_setting(value: str, settings: dict[str, str], *, depth: int = 0) -> str:
    """Recursively expand `$(VAR)` and `${VAR}` Xcode build settings."""
    if depth > 8 or "$" not in value:
        return value

    def _repl(match: re.Match[str]) -> str:
        name = match.group(1) or match.group(2) or ""
        base_name = name.split(":", 1)[0]
        if base_name in settings:
            return expand_build_setting(settings[base_name], settings, depth=depth + 1)
        return ""

    expanded = _VAR_RE.sub(_repl, value)
    if expanded != value and "$" in expanded:
        return expand_build_setting(expanded, settings, depth=depth + 1)
    return expanded


# ---------------------------------------------------------------------------
# Workspace, Scheme, Group & Target Resolution
# ---------------------------------------------------------------------------


def _resolve_workspace_project(workspace_path: Path, scheme: str = "") -> Path:
    contents = workspace_path / "contents.xcworkspacedata"
    if not contents.is_file():
        raise XcodeprojBuildError(f"Missing contents.xcworkspacedata in {workspace_path}")
    tree = ET.parse(contents)
    candidates: list[Path] = []
    for elem in tree.iter("FileRef"):
        loc = elem.attrib.get("location", "")
        if loc.startswith("group:"):
            rel = loc[len("group:") :]
        elif loc.startswith("self:"):
            rel = loc[len("self:") :]
        else:
            continue
        p = (workspace_path.parent / rel).resolve()
        if p.suffix == ".xcodeproj" and p.is_dir():
            candidates.append(p)
    if not candidates:
        raise XcodeprojBuildError(f"No .xcodeproj referenced in workspace {workspace_path}")
    if scheme:
        for cand in candidates:
            if cand.stem.lower() == scheme.lower():
                return cand
    return candidates[0]


def _resolve_scheme_target_name(xcodeproj: Path, scheme: str) -> str:
    search_dirs = (
        xcodeproj / "xcshareddata" / "xcschemes",
        xcodeproj / "xcuserdata",
    )
    scheme_files: list[Path] = []
    for sdir in search_dirs:
        if sdir.is_dir():
            scheme_files.extend(sorted(sdir.rglob("*.xcscheme")))
    if not scheme_files:
        return ""
    chosen: Path | None = None
    if scheme:
        for sf in scheme_files:
            if sf.stem.lower() == scheme.lower():
                chosen = sf
                break
    else:
        chosen = scheme_files[0]
    if chosen is None:
        return ""
    try:
        tree = ET.parse(chosen)
        for entry in tree.iter("BuildActionEntry"):
            ref = entry.find("BuildableReference")
            if ref is not None and ref.attrib.get("BlueprintName"):
                return ref.attrib["BlueprintName"].strip()
    except ET.ParseError:
        return ""
    return ""


def _build_group_path_map(objects: dict[str, Any], project_root: Path) -> dict[str, Path]:
    """Map every PBXFileReference / PBXGroup / synchronized-group ID to an absolute Path."""
    resolved: dict[str, Path] = {}

    def _visit(obj_id: str, parent_dir: Path) -> None:
        obj = objects.get(obj_id)
        if not isinstance(obj, dict):
            return
        isa = str(obj.get("isa") or "")
        src_tree = str(obj.get("sourceTree") or "<group>")
        raw_path = str(obj.get("path") or "").strip()

        if src_tree == "<absolute>" and raw_path:
            cur = Path(raw_path)
        elif src_tree in ("SOURCE_ROOT", "PROJECT_DIR"):
            cur = (project_root / raw_path) if raw_path else project_root
        else:
            cur = (parent_dir / raw_path) if raw_path else parent_dir

        resolved[obj_id] = cur.resolve() if cur.exists() else cur
        if isa in ("PBXGroup", "PBXVariantGroup", "XCVersionGroup"):
            for child_id in obj.get("children") or []:
                if isinstance(child_id, str):
                    _visit(child_id, cur)

    root_id = None
    for oid, obj in objects.items():
        if isinstance(obj, dict) and obj.get("isa") == "PBXProject":
            root_id = obj.get("mainGroup")
            break
    if isinstance(root_id, str):
        _visit(root_id, project_root)
    return resolved


def _resolve_build_config(
    objects: dict[str, Any],
    config_list_id: str | None,
    configuration: str,
    *,
    platform: str,
    base_settings: dict[str, str],
) -> dict[str, str]:
    if not config_list_id or config_list_id not in objects:
        return dict(base_settings)
    cfg_list = objects[config_list_id]
    cfg_ids = cfg_list.get("buildConfigurations") or []
    chosen: dict[str, Any] | None = None
    for cid in cfg_ids:
        cfg = objects.get(cid)
        if isinstance(cfg, dict) and str(cfg.get("name") or "").lower() == configuration.lower():
            chosen = cfg
            break
    if chosen is None and cfg_ids:
        first = objects.get(cfg_ids[0])
        if isinstance(first, dict):
            chosen = first
    if chosen is None:
        return dict(base_settings)

    merged = dict(base_settings)
    base_ref_id = chosen.get("baseConfigurationReference")
    if isinstance(base_ref_id, str) and base_ref_id in objects:
        xccfg_obj = objects[base_ref_id]
        xccfg_path = str(xccfg_obj.get("path") or "").strip()
        if xccfg_path:
            src_root = Path(merged.get("SRCROOT", "."))
            cand = (src_root / xccfg_path).resolve()
            if cand.is_file():
                merged = _merge_build_settings(merged, parse_xcconfig(cand, platform=platform))

    bs = chosen.get("buildSettings") or {}
    if isinstance(bs, dict):
        merged = _merge_build_settings(merged, bs)
    return merged


def _pick_target(
    objects: dict[str, Any],
    project_obj: dict[str, Any],
    *,
    target: str = "",
    scheme_target: str = "",
) -> dict[str, Any]:
    target_ids = project_obj.get("targets") or []
    targets = [
        (tid, objects[tid])
        for tid in target_ids
        if isinstance(tid, str) and isinstance(objects.get(tid), dict)
    ]
    if not targets:
        raise XcodeprojBuildError("No build targets found in project.pbxproj")

    for wanted in (target, scheme_target):
        if wanted:
            for _tid, tobj in targets:
                if str(tobj.get("name") or "").lower() == wanted.lower():
                    return tobj
    # Prefer application targets over unit test / extension targets
    for _tid, tobj in targets:
        if "application" in str(tobj.get("productType") or ""):
            return tobj
    return targets[0][1]


def _collect_target_dependencies(
    objects: dict[str, Any],
    target_obj: dict[str, Any],
) -> list[dict[str, Any]]:
    ordered: list[dict[str, Any]] = []
    visited: set[str] = set()

    def _visit(tobj: dict[str, Any]) -> None:
        tname = str(tobj.get("name") or "")
        for dep_id in tobj.get("dependencies") or []:
            dep = objects.get(dep_id)
            if not isinstance(dep, dict):
                continue
            tid = dep.get("target")
            if isinstance(tid, str) and tid not in visited and isinstance(objects.get(tid), dict):
                visited.add(tid)
                dep_target = objects[tid]
                _visit(dep_target)
                ordered.append(dep_target)
        if tname:
            visited.add(tname)

    _visit(target_obj)
    return ordered


def _collect_phase_files(
    objects: dict[str, Any],
    target_obj: dict[str, Any],
    phase_isa: str,
    group_paths: dict[str, Path],
) -> list[Path]:
    files: list[Path] = []
    seen: set[Path] = set()
    for phase_id in target_obj.get("buildPhases") or []:
        phase = objects.get(phase_id)
        if not isinstance(phase, dict) or phase.get("isa") != phase_isa:
            continue
        for bf_id in phase.get("files") or []:
            bf = objects.get(bf_id)
            if not isinstance(bf, dict):
                continue
            fref_id = bf.get("fileRef")
            if isinstance(fref_id, str) and fref_id in group_paths:
                p = group_paths[fref_id]
                if p not in seen:
                    seen.add(p)
                    files.append(p)
    return files


def _collect_synchronized_files(
    objects: dict[str, Any],
    target_obj: dict[str, Any],
    project_root: Path,
) -> list[Path]:
    """Support Xcode 16+ PBXFileSystemSynchronizedRootGroup targets."""
    collected: list[Path] = []
    for gid in target_obj.get("fileSystemSynchronizedGroups") or []:
        gobj = objects.get(gid)
        if not isinstance(gobj, dict):
            continue
        rel = str(gobj.get("path") or "").strip()
        root = (project_root / rel).resolve() if rel else project_root
        if root.is_dir():
            for item in sorted(root.rglob("*")):
                if item.is_file() or item.suffix.lower() in (".xcassets", ".xcframework", ".bundle"):
                    collected.append(item)
    return collected


def _is_bridged_launch_ib_file(p: Path, *, launch_storyboard_name: str = "", has_programmatic_entry: bool = False) -> bool:
    ext = p.suffix.lower()
    if ext not in (".storyboard", ".xib"):
        return False
    stem_low = p.stem.lower()
    if "launch" in stem_low:
        return True
    if launch_storyboard_name and stem_low == Path(launch_storyboard_name).stem.lower():
        return True
    if p.is_file():
        try:
            head = p.read_text(encoding="utf-8", errors="ignore")[:2048]
            if 'launchScreen="YES"' in head:
                return True
        except OSError:
            pass
    # Hybrid SwiftUI @main / programmatic SceneDelegate apps often retain template Main.storyboard unused
    if has_programmatic_entry:
        return True
    return False


def _check_proprietary_assets(
    paths: list[Path],
    *,
    allow_skip: bool = False,
    launch_storyboard_name: str = "",
    has_programmatic_entry: bool = False,
) -> list[Path]:
    offending: list[tuple[Path, str]] = []
    for p in paths:
        ext = p.suffix.lower()
        if ext in _PROPRIETARY_EXT_TOOLS:
            if _is_bridged_launch_ib_file(
                p,
                launch_storyboard_name=launch_storyboard_name,
                has_programmatic_entry=has_programmatic_entry,
            ):
                continue
            offending.append((p, _PROPRIETARY_EXT_TOOLS[ext]))
    if not offending:
        return paths

    details = ", ".join(f"{p.name} (requires {tool})" for p, tool in offending[:6])
    if allow_skip:
        log_warn(
            f"Skipping {len(offending)} proprietary Xcode-only asset(s) because "
            f"--allow-skip-proprietary-assets is enabled: {details}"
        )
        blocked = {p for p, _ in offending}
        return [p for p in paths if p not in blocked]

    raise XcodeprojBuildError(
        f"Cannot directly compile proprietary Xcode-only asset(s) on zero-Xcode Linux: {details}. "
        "Switch to pure-code SwiftUI + UILaunchScreen (GENERATE_INFOPLIST_FILE = YES), pass "
        "--allow-skip-proprietary-assets to skip them, or build via "
        "ShintoKosei/xcode-linux-arm-action@v1."
    )


# ---------------------------------------------------------------------------
# Info.plist Synthesis
# ---------------------------------------------------------------------------


def _coerce_plist_setting(key: str, raw: str) -> Any:
    upper = raw.strip().upper()
    if upper == "YES":
        return True
    if upper == "NO":
        return False
    if key.startswith("UISupportedInterfaceOrientations"):
        return [tok for tok in raw.split() if tok.strip()]
    return raw


def synthesize_info_plist(
    *,
    settings: dict[str, str],
    platform: str,
    app_name: str,
    bundle_id: str,
    version: str,
    short_version: str,
    deployment_target: str,
    project_root: Path,
    icon_plist_keys: dict[str, Any] | None = None,
    launch_screen_dict: dict[str, Any] | None = None,
    scene_delegate_class: str = "",
) -> dict[str, Any]:
    """Synthesize a complete Info.plist dict from build settings & `INFOPLIST_KEY_*` entries."""
    is_ios = platform in ("ios", "watchos", "tvos", "visionos")
    plist: dict[str, Any] = {}

    info_file_rel = expand_build_setting(settings.get("INFOPLIST_FILE", ""), settings).strip()
    if info_file_rel:
        info_path = (project_root / info_file_rel).resolve()
        if info_path.is_file():
            loaded = plistlib.loads(info_path.read_bytes())
            if isinstance(loaded, dict):
                plist.update(loaded)

    # Apply INFOPLIST_KEY_* build settings (Xcode 13+ GENERATE_INFOPLIST_FILE = YES)
    gen_scene_manifest = False
    gen_launch_screen = False
    for k, v in sorted(settings.items()):
        if not k.startswith("INFOPLIST_KEY_"):
            continue
        expanded = expand_build_setting(v, settings).strip()
        if not expanded:
            continue
        subkey = k[len("INFOPLIST_KEY_") :]
        if subkey == "UIApplicationSceneManifest_Generation":
            gen_scene_manifest = expanded.upper() == "YES"
            continue
        if subkey == "UILaunchScreen_Generation":
            gen_launch_screen = expanded.upper() == "YES"
            continue
        plist[subkey] = _coerce_plist_setting(subkey, expanded)

    plist.setdefault("CFBundleDevelopmentRegion", "en")
    plist["CFBundleExecutable"] = app_name
    plist["CFBundleIdentifier"] = bundle_id
    plist["CFBundleInfoDictionaryVersion"] = "6.0"
    plist["CFBundleName"] = app_name
    plist.setdefault("CFBundleDisplayName", app_name)
    plist["CFBundlePackageType"] = "APPL"
    plist["CFBundleShortVersionString"] = short_version
    plist["CFBundleVersion"] = version

    if is_ios:
        plist["LSRequiresIPhoneOS"] = True
        plist["MinimumOSVersion"] = deployment_target
        plist.setdefault("UIDeviceFamily", [1, 2])
        plist.setdefault("UIRequiredDeviceCapabilities", ["arm64"])
        if launch_screen_dict is not None:
            plist["UILaunchScreen"] = dict(launch_screen_dict)
            plist.pop("UILaunchStoryboardName", None)
        elif gen_launch_screen or "UILaunchScreen" not in plist:
            plist["UILaunchScreen"] = {}
        # iOS 27 BaseBoard requires UIApplicationSceneManifest for apps linked against SDK >= 27.
        # Pure SwiftUI @main apps register their own scene delegate dynamically, so an empty
        # UISceneConfigurations dict satisfies the manifest check cleanly.
        if scene_delegate_class.strip():
            plist["UIApplicationSceneManifest"] = {
                "UIApplicationSupportsMultipleScenes": False,
                "UISceneConfigurations": {
                    "UIWindowSceneSessionRoleApplication": [
                        {
                            "UISceneConfigurationName": "Default Configuration",
                            "UISceneDelegateClassName": scene_delegate_class.strip(),
                        }
                    ]
                },
            }
        elif gen_scene_manifest or "UIApplicationSceneManifest" not in plist:
            plist["UIApplicationSceneManifest"] = {
                "UIApplicationSupportsMultipleScenes": False,
                "UISceneConfigurations": {},
            }
    else:
        plist["LSMinimumSystemVersion"] = deployment_target
        plist.setdefault("NSHighResolutionCapable", True)

    if icon_plist_keys:
        for ik, iv in icon_plist_keys.items():
            plist[ik] = iv

    return plist


# ---------------------------------------------------------------------------
# Compilation Helpers
# ---------------------------------------------------------------------------


def _split_flags(raw: str) -> list[str]:
    if not raw.strip():
        return []
    try:
        return shlex.split(raw)
    except ValueError:
        return raw.split()


def _parse_swift_conditions(raw_conditions: str) -> list[str]:
    flags: list[str] = []
    for tok in _split_flags(raw_conditions):
        if tok == "$(inherited)":
            continue
        if tok.startswith("-D"):
            flags.append(tok)
        else:
            flags.append(f"-D{tok}")
    return flags


def _resolve_swift_module_cache(platform: str) -> Path:
    """Resolve persistent native ModuleCache (never WSL /mnt/* DrvFS or Android FUSE /sdcard) and purge stale locks."""
    from src.host_adapter import is_android_fuse_path

    default_base = Path.home() / ".cache" / "apple-cross" / "swift-module-cache"
    raw = os.environ.get("APPLE_CROSS_SWIFT_MODULE_CACHE", "").strip()
    base = Path(raw) if raw else default_base
    if is_android_fuse_path(base):
        log_warn(
            f"APPLE_CROSS_SWIFT_MODULE_CACHE={raw!r} is on Android FUSE/sdcardfs; "
            f"redirecting to native app-private path {default_base}"
        )
        base = default_base
    elif base.as_posix().startswith("/mnt/"):
        log_warn(
            f"APPLE_CROSS_SWIFT_MODULE_CACHE={raw!r} is on WSL DrvFS (/mnt/*); "
            f"redirecting to native ext4 path {default_base}"
        )
        base = default_base
    cache_dir = base / platform
    cache_dir.mkdir(parents=True, exist_ok=True)
    for pattern in ("*.lock*", "*/*.lock*"):
        for lock_file in cache_dir.glob(pattern):
            try:
                lock_file.unlink(missing_ok=True)
            except OSError:
                pass
    return cache_dir


def _compile_mixed_and_swift(
    *,
    sources: list[Path],
    frameworks: list[Path],
    module_name: str,
    output_bin: Path,
    platform: str,
    deployment_target: str,
    settings: dict[str, str],
    project_root: Path,
    work_dir: Path,
    emit_static_lib: bool = False,
    extra_link_inputs: list[Path] | None = None,
) -> Path:
    def _which_cross_wrapper(stem: str) -> str | None:
        hit = which_linux_tool(stem)
        if hit:
            return hit
        if os.name == "nt":
            for ext in (".exe", ".cmd"):
                hit_win = shutil.which(f"{stem}{ext}")
                if hit_win:
                    return hit_win
        return None

    is_ios = platform in ("ios", "watchos", "tvos", "visionos")
    wrapper_prefix_map = {
        "ios": "ios-arm64",
        "macos": "macos-arm64",
        "watchos": "watchos-arm64",
        "tvos": "tvos-arm64",
        "visionos": "visionos-arm64",
    }
    w_prefix = wrapper_prefix_map.get(platform, "ios-arm64")
    swiftc = _which_cross_wrapper(f"{w_prefix}-swiftc")
    clang_c = _which_cross_wrapper(f"{w_prefix}-clang")
    clang_cxx = _which_cross_wrapper(f"{w_prefix}-clang++")
    if not swiftc:
        raise XcodeprojBuildError(
            f"Missing {w_prefix}-swiftc wrapper. Run actions/setup with install-swift: 'true' "
            f"and enable-{platform}: 'true'."
        )

    obj_dir = work_dir / f"objs-{module_name}-{platform}"
    obj_dir.mkdir(parents=True, exist_ok=True)
    mod_cache = _resolve_swift_module_cache(platform)

    swift_files = [p for p in sources if p.suffix.lower() in _SWIFT_EXTS and p.is_file()]
    c_files = [p for p in sources if p.suffix.lower() in _C_EXTS and p.is_file()]
    cxx_files = [p for p in sources if p.suffix.lower() in _CXX_EXTS and p.is_file()]

    obj_files: list[Path] = []
    if c_files or cxx_files:
        for idx, src in enumerate([*c_files, *cxx_files]):
            compiler = clang_cxx if src.suffix.lower() in _CXX_EXTS else clang_c
            if not compiler:
                raise XcodeprojBuildError(f"Missing C/ObjC cross-compiler for {src.name}")
            obj_out = obj_dir / f"{idx}-{src.stem}.o"
            cmd = [compiler, "-O2", "-fobjc-arc", "-c", str(src), "-o", str(obj_out)]
            if src.suffix.lower() in _CXX_EXTS:
                cmd.append("-std=c++20")
            run_cmd(cmd)
            obj_files.append(obj_out)

    framework_names: list[str] = []
    framework_dirs: list[Path] = []
    link_libs: list[str] = []
    dynamic_frameworks_to_embed: list[Path] = []

    for fw in frameworks:
        lower_name = fw.name.lower()
        if lower_name.endswith(".xcframework") and fw.is_dir():
            sl = resolve_xcframework_slice(
                fw, platform=("ios" if is_ios else "macos"), arch="arm64", simulator=False
            )
            if sl.binary_kind == "static":
                link_libs.append(str(sl.binary_path))
            elif sl.library_path.suffix.lower() == ".framework":
                framework_dirs.append(sl.slice_dir)
                framework_names.append(sl.library_path.stem)
                dynamic_frameworks_to_embed.append(fw)
            else:
                link_libs.append(str(sl.library_path))
        elif lower_name.endswith(".framework"):
            if fw.stem and fw.stem not in framework_names:
                framework_names.append(fw.stem)
            if fw.exists() and "System/Library/Frameworks" not in fw.as_posix():
                framework_dirs.append(fw.parent)
                dynamic_frameworks_to_embed.append(fw)
        elif lower_name.endswith((".a", ".dylib")) and fw.is_file():
            link_libs.append(str(fw))
        elif lower_name.endswith(".tbd"):
            if fw.stem.startswith("lib"):
                link_libs.append(f"-l{fw.stem[3:]}")

    llvm_sys_map = {
        "ios": "ios",
        "macos": "macos",
        "watchos": "watchos",
        "tvos": "tvos",
        "visionos": "xros",
    }
    target_triple = f"arm64-apple-{llvm_sys_map.get(platform, 'ios')}{deployment_target}"
    bridging_rel = expand_build_setting(settings.get("SWIFT_OBJC_BRIDGING_HEADER", ""), settings).strip()
    swift_ver_raw = expand_build_setting(settings.get("SWIFT_VERSION", ""), settings).strip()
    swift_conds = expand_build_setting(settings.get("SWIFT_ACTIVE_COMPILATION_CONDITIONS", ""), settings)
    other_swift_flags = _split_flags(expand_build_setting(settings.get("OTHER_SWIFT_FLAGS", ""), settings))
    other_ld_flags = _split_flags(expand_build_setting(settings.get("OTHER_LDFLAGS", ""), settings))

    cmd = [
        swiftc,
        "-target",
        target_triple,
        "-module-name",
        re.sub(r"[^A-Za-z0-9_]", "_", module_name),
        "-module-cache-path",
        str(mod_cache),
        "-diagnostic-style=llvm",
        "-whole-module-optimization",
        "-explicit-module-build",
        "-j",
        str(min(os.cpu_count() or 4, 4)),
        "-Xfrontend",
        "-Rmodule-interface-rebuild",
        "-O",
    ]
    if swift_ver_raw.startswith("6"):
        cmd.extend(["-swift-version", "6"])
    elif swift_ver_raw.startswith("5"):
        cmd.extend(["-swift-version", "5"])

    cmd.extend(_parse_swift_conditions(swift_conds))
    cmd.extend(other_swift_flags)

    if bridging_rel:
        hdr = (project_root / bridging_rel).resolve()
        if hdr.is_file():
            cmd.extend(["-import-objc-header", str(hdr)])

    for fdir in framework_dirs:
        cmd.extend(["-F", str(fdir)])
    for fw_name in framework_names:
        cmd.extend(["-framework", fw_name])
    for lib_tok in link_libs:
        if lib_tok.startswith("-"):
            cmd.append(lib_tok)
        else:
            cmd.append(lib_tok)
    for dep_bin in extra_link_inputs or []:
        cmd.append(str(dep_bin))

    if emit_static_lib:
        cmd.append("-emit-library")
        cmd.append("-static")
    else:
        has_at_main = any(
            "@main" in sf.read_text(encoding="utf-8", errors="ignore")
            for sf in swift_files
        )
        if has_at_main:
            cmd.append("-parse-as-library")
        rpath = "@executable_path/Frameworks" if is_ios else "@loader_path/../Frameworks"
        cmd.extend(["-Xlinker", "-rpath", "-Xlinker", rpath])

    for lf in other_ld_flags:
        cmd.extend(["-Xlinker", lf])

    cmd.extend(str(o) for o in obj_files)
    cmd.extend(str(s) for s in swift_files)
    output_bin.parent.mkdir(parents=True, exist_ok=True)
    cmd.extend(["-o", str(output_bin)])

    log_info(
        f"Compiling {module_name} ({platform}, {len(swift_files)} Swift + {len(obj_files)} C/ObjC, "
        f"module-cache={mod_cache})..."
    )
    output_lines: list[str] = []
    child_env = dict(os.environ)
    sdk_env_lookup = {
        "ios": "IPHONEOS_SDKROOT",
        "watchos": "WATCHOS_SDKROOT",
        "tvos": "APPLETVOS_SDKROOT",
        "visionos": "XROS_SDKROOT",
        "macos": "MACOSX_SDKROOT",
    }
    target_sdk = os.environ.get(sdk_env_lookup.get(platform, "SDKROOT"), "") or (
        os.environ.get("SDKROOT", "") if platform == "macos" else ""
    )
    if target_sdk:
        child_env["SDKROOT"] = target_sdk
    from src.host_adapter import maybe_spill_response_file

    spilled_cmd, swift_rsp_path = maybe_spill_response_file(cmd, rsp_dir=work_dir, prefix="swiftc-")
    proc = subprocess.Popen(
        spilled_cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        env=child_env,
    )
    import threading

    def _drain() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            output_lines.append(line)
            print(line, end="", flush=True)

    reader = threading.Thread(target=_drain, daemon=True)
    reader.start()
    timeout_sec = int(os.environ.get("APPLE_CROSS_SWIFTC_TIMEOUT", "720") or "720")
    try:
        rc = proc.wait(timeout=timeout_sec)
    except subprocess.TimeoutExpired:
        proc.kill()
        reader.join(timeout=5)
        lock_files = sorted(p.name for p in mod_cache.glob("*.lock*")) if mod_cache.is_dir() else []
        built_mods = sorted(p.name for p in mod_cache.glob("*.swiftmodule")) if mod_cache.is_dir() else []
        tail = " | ".join(ln.strip() for ln in output_lines[-5:] if ln.strip())
        log_error(
            f"Swift compilation timed out after {timeout_sec}s for {module_name} ({platform}): "
            f"built={len(built_mods)} {built_mods[-10:]}, locks={lock_files}, tail={tail}"
        )
        raise XcodeprojBuildError(
            f"Swift compilation timed out after {timeout_sec}s for {module_name} ({platform}). "
            f"Built modules ({len(built_mods)}): {built_mods}. "
            f"Lock files ({len(lock_files)}): {lock_files}\n{''.join(output_lines[-40:])}"
        )
    reader.join(timeout=5)
    if swift_rsp_path is not None:
        swift_rsp_path.unlink(missing_ok=True)
    if rc != 0:
        err_lines: list[str] = []
        for ln in output_lines:
            stripped = ln.strip()
            if "error:" in stripped and stripped not in err_lines:
                err_lines.append(stripped)
                if len(err_lines) >= 3:
                    break
        if not err_lines:
            tail = [ln.strip() for ln in output_lines if ln.strip()]
            if tail:
                err_lines.append(tail[-1])
        if err_lines:
            log_error(f"Swift compilation failed for {module_name} ({platform}): {' | '.join(err_lines)}")
        header_notes: list[str] = []
        seen_ifaces: list[Path] = []
        for ln in output_lines:
            if "error:" in ln and ".swiftinterface" in ln:
                m_iface = re.search(r"(/[^\s:]+\.swiftinterface)", ln)
                if m_iface:
                    iface_path = Path(m_iface.group(1))
                    if iface_path not in seen_ifaces and iface_path.is_file():
                        seen_ifaces.append(iface_path)
                        if len(seen_ifaces) >= 2:
                            break
        for iface_path in seen_ifaces:
            try:
                head = "\n".join(iface_path.read_text(encoding="utf-8", errors="replace").splitlines()[:8])
                header_notes.append(f"\n--- {iface_path} (first 8 lines) ---\n{head}")
            except OSError:
                continue
        full_out = "".join(output_lines)
        if "SwiftUIMacros" in full_out:
            sdk_root_env = os.environ.get("IPHONEOS_SDKROOT" if is_ios else "SDKROOT", "")
            diag_lines: list[str] = []
            if sdk_root_env and Path(sdk_root_env).is_dir():
                sdk_root = Path(sdk_root_env)
                hits: list[str] = []
                search_roots = (
                    sdk_root / "System/Library/Frameworks",
                    sdk_root / "System/Library/PrivateFrameworks",
                    sdk_root / "System/Library/SubFrameworks",
                    sdk_root / "usr/lib/swift",
                )
                for sroot in search_roots:
                    if not sroot.is_dir():
                        continue
                    for mod_dir in sorted(sroot.rglob("SwiftUI*.swiftmodule")):
                        if not mod_dir.is_dir():
                            continue
                        entries = sorted(p.name for p in mod_dir.iterdir())
                        diag_lines.append(f"{mod_dir}: {entries}")
                        for iface in sorted(mod_dir.glob("*.swiftinterface")):
                            if len(hits) >= 15:
                                break
                            try:
                                ilines = iface.read_text(encoding="utf-8", errors="replace").splitlines()
                            except OSError:
                                continue
                            for idx, il in enumerate(ilines):
                                if "SwiftUIMacros" in il or "macro State" in il:
                                    lo = max(0, idx - 1)
                                    hi = min(len(ilines), idx + 2)
                                    ctx = " / ".join(f"{k + 1}:{ilines[k]}" for k in range(lo, hi))
                                    hits.append(f"{iface}:{idx + 1}: {ctx}")
                                    if len(hits) >= 15:
                                        break
                if not hits:
                    for iface in sorted(sdk_root.rglob("*.swiftinterface")):
                        if len(hits) >= 10:
                            break
                        try:
                            ilines = iface.read_text(encoding="utf-8", errors="replace").splitlines()
                        except OSError:
                            continue
                        for idx, il in enumerate(ilines):
                            if "StateMacro" in il:
                                hits.append(f"{iface}:{idx + 1}: {il}")
                                if len(hits) >= 10:
                                    break
                diag_lines.extend(hits)
            if diag_lines:
                diag_text = "\n".join(diag_lines)
                log_error(f"SwiftUIMacros SDK diagnostic:\n{diag_text}")
                header_notes.append(f"\n--- SwiftUIMacros SDK diagnostic ---\n{diag_text}")
        raise XcodeprojBuildError(
            f"Swift compilation failed for {module_name} ({platform}):\n{full_out}{''.join(header_notes)}"
        )
    if not emit_static_lib and output_bin.is_file():
        ensure_executable([output_bin])
    return output_bin


def _build_swiftpm_package(
    *,
    package_path: Path,
    platform: str,
    configuration: str,
    product_name: str,
) -> Path:
    swift_bin = which_linux_tool("swift")
    if not swift_bin and os.name == "nt":
        swift_bin = shutil.which("swift.exe")
    if not swift_bin:
        raise XcodeprojBuildError("Missing `swift` binary. Run actions/setup with install-swift: 'true'.")
    sdk_triple = (
        os.environ.get("SWIFT_IOS_SDK_ARM64", "arm64-apple-ios")
        if platform == "ios"
        else os.environ.get("SWIFT_SDK_ARM64", "arm64-apple-macosx")
    )
    cfg_flag = "release" if configuration.lower() == "release" else "debug"
    base_args = [swift_bin, "build", "--package-path", str(package_path), "-c", cfg_flag, "--swift-sdk", sdk_triple]
    cmd = list(base_args)
    if product_name:
        cmd.extend(["--product", product_name])
    log_info(f"Building SwiftPM package at {package_path} for {sdk_triple} ({cfg_flag})...")
    run_cmd(cmd)

    search_dirs: list[Path] = []
    bin_probe = run_cmd([*base_args, "--show-bin-path"], check=False, capture_output=True)
    if bin_probe.returncode == 0 and bin_probe.stdout.strip():
        cand_dir = Path(bin_probe.stdout.strip().splitlines()[-1].strip())
        if cand_dir.is_dir():
            search_dirs.append(cand_dir)
    for fallback_dir in (
        package_path / ".build" / sdk_triple / cfg_flag,
        package_path / ".build" / f"arm64-apple-{'ios' if platform == 'ios' else 'macosx'}" / cfg_flag,
        package_path / ".build" / cfg_flag,
    ):
        if fallback_dir.is_dir() and fallback_dir not in search_dirs:
            search_dirs.append(fallback_dir)

    from src.verify_artifacts import is_macho_file

    for bdir in search_dirs:
        if product_name:
            cand = bdir / product_name
            if cand.is_file():
                return cand
        for item in sorted(bdir.iterdir()):
            if item.is_file() and not item.name.endswith((".d", ".o", ".swiftmodule", ".swiftdoc", ".abi.json")):
                if is_macho_file(item) or os.access(item, os.X_OK):
                    return item
    raise XcodeprojBuildError(f"Could not locate built SwiftPM executable in {search_dirs or [package_path / '.build']}")


# ---------------------------------------------------------------------------
# Public Entry Point
# ---------------------------------------------------------------------------


def build_xcodeproj(
    *,
    project_path: str = "",
    workspace_path: str = "",
    package_path: str = "",
    scheme: str = "",
    target: str = "",
    configuration: str = "Release",
    platform: str = "ios",
    bundle_id: str = "",
    version: str = "",
    short_version: str = "",
    deployment_target: str = "",
    scene_delegate_class: str = "",
    allow_skip_proprietary_assets: bool = False,
    strip_symbols: bool = True,
    codesign_identity: str = "adhoc",
    p12_file: str = "",
    p12_base64: str = "",
    p12_password: str = "",
    windows_cert_thumbprint: str = "",
    mobileprovision_file: str = "",
    mobileprovision_base64: str = "",
    entitlements_path: str = "",
    output_dir: str = "dist-xcodebuild",
    ipa_out: str = "",
    create_tipa: bool = False,
    dmg_out: str = "",
    altstore_source_out: str = "",
    download_url: str = "",
    icon_url: str = "",
    check_linkage: bool = True,
    work_dir: Path | None = None,
) -> dict[str, str]:
    """Directly build a pure SwiftUI `.xcodeproj`, `.xcworkspace`, or `Package.swift` on Linux."""
    plat = platform.strip().lower()
    if plat == "xros":
        plat = "visionos"
    if plat not in ("ios", "macos", "watchos", "tvos", "visionos"):
        raise ValueError(
            f"Unsupported platform {platform!r}; expected 'ios', 'macos', 'watchos', 'tvos', or 'visionos'."
        )

    mask_secret(p12_base64)
    mask_secret(p12_password)

    wd = work_dir or get_work_dir(prefix="apple-cross-xcodeproj-", register_scrub=True)
    out_root = Path(os.path.abspath(output_dir.strip() or "dist-xcodebuild"))
    out_root.mkdir(parents=True, exist_ok=True)
    res_stage = wd / "compiled-resources"
    res_stage.mkdir(parents=True, exist_ok=True)

    icon_path = ""
    icon_plist_keys: dict[str, Any] = {}
    app_name = target.strip() or scheme.strip() or "App"
    eff_bundle_id = bundle_id.strip() or "com.example.app"
    eff_version = version.strip() or "1"
    eff_short_version = short_version.strip() or "1.0.0"
    default_deploys = {"ios": "17.0", "macos": "14.0", "watchos": "10.0", "tvos": "17.0", "visionos": "2.0"}
    eff_deploy = deployment_target.strip() or default_deploys[plat]
    info_plist_path = ""
    fw_stage_paths: list[str] = []

    if package_path.strip() and not project_path.strip() and not workspace_path.strip():
        pkg_dir = Path(os.path.abspath(package_path.strip()))
        if not (pkg_dir / "Package.swift").is_file():
            raise FileNotFoundError(f"Package.swift not found under {pkg_dir}")
        built_bin = _build_swiftpm_package(
            package_path=pkg_dir,
            platform=plat,
            configuration=configuration,
            product_name=target.strip() or scheme.strip(),
        )
        app_name = built_bin.name
        swiftpm_launch_dict: dict[str, Any] | None = None
        sources_root = pkg_dir / "Sources"
        if sources_root.is_dir():
            for res_cand in sorted(sources_root.rglob("*")):
                low_c = res_cand.name.lower()
                if low_c.endswith(".xcassets") and res_cand.is_dir():
                    xc_res = compile_xcassets(res_cand, res_stage, platform=plat, icon_out_dir=wd)
                    if xc_res.get("icon_path") and not icon_path:
                        icon_path = str(xc_res["icon_path"])
                        icon_plist_keys = dict(xc_res.get("plist_keys") or {})
                elif low_c.endswith(".xcstrings") and res_cand.is_file():
                    compile_xcstrings(res_cand, res_stage)
                elif low_c.endswith((".storyboard", ".xib")) and res_cand.is_file():
                    ib_info = compile_storyboard_or_xib(res_cand, res_stage)
                    if ib_info.get("is_launch_screen"):
                        swiftpm_launch_dict = dict(ib_info.get("ui_launch_screen") or {})
        plist_dict = synthesize_info_plist(
            settings={},
            platform=plat,
            app_name=app_name,
            bundle_id=eff_bundle_id,
            version=eff_version,
            short_version=eff_short_version,
            deployment_target=eff_deploy,
            project_root=pkg_dir,
            icon_plist_keys=icon_plist_keys,
            launch_screen_dict=swiftpm_launch_dict,
            scene_delegate_class=scene_delegate_class,
        )
        plist_file = wd / "Info.plist"
        plist_file.write_bytes(plistlib.dumps(plist_dict, fmt=plistlib.FMT_XML, sort_keys=True))
        info_plist_path = str(plist_file)
    else:
        if workspace_path.strip():
            ws = Path(os.path.abspath(workspace_path.strip()))
            xproj = _resolve_workspace_project(ws, scheme=scheme)
        elif project_path.strip():
            xproj = Path(os.path.abspath(project_path.strip()))
        else:
            raise ValueError("Provide one of project-path, workspace-path, or package-path.")

        pbx_path = xproj / "project.pbxproj"
        if not pbx_path.is_file():
            raise FileNotFoundError(f"project.pbxproj not found at {pbx_path}")

        pbx = parse_pbxproj(pbx_path.read_bytes())
        objects = pbx.get("objects")
        if not isinstance(objects, dict):
            raise XcodeprojBuildError("Invalid project.pbxproj: missing objects dictionary")
        root_id = str(pbx.get("rootObject") or "")
        project_obj = objects.get(root_id)
        if not isinstance(project_obj, dict):
            raise XcodeprojBuildError("Invalid project.pbxproj: missing root PBXProject object")

        project_root = xproj.parent
        group_paths = _build_group_path_map(objects, project_root)
        scheme_target = _resolve_scheme_target_name(xproj, scheme)
        target_obj = _pick_target(objects, project_obj, target=target, scheme_target=scheme_target)
        tname = str(target_obj.get("name") or app_name)

        proj_defaults = {
            "SRCROOT": str(project_root),
            "PROJECT_DIR": str(project_root),
            "SOURCE_ROOT": str(project_root),
            "TARGET_NAME": tname,
            "PRODUCT_NAME": tname,
        }
        proj_settings = _resolve_build_config(
            objects,
            project_obj.get("buildConfigurationList"),
            configuration,
            platform=plat,
            base_settings=proj_defaults,
        )
        t_settings = _resolve_build_config(
            objects,
            target_obj.get("buildConfigurationList"),
            configuration,
            platform=plat,
            base_settings=proj_settings,
        )

        app_name = expand_build_setting(t_settings.get("PRODUCT_NAME", tname), t_settings).strip() or tname
        eff_bundle_id = (
            bundle_id.strip()
            or expand_build_setting(t_settings.get("PRODUCT_BUNDLE_IDENTIFIER", ""), t_settings).strip()
            or f"com.example.{re.sub(r'[^a-zA-Z0-9]+', '', app_name).lower() or 'app'}"
        )
        eff_short_version = (
            short_version.strip()
            or expand_build_setting(t_settings.get("MARKETING_VERSION", ""), t_settings).strip()
            or "1.0.0"
        )
        eff_version = (
            version.strip()
            or expand_build_setting(t_settings.get("CURRENT_PROJECT_VERSION", ""), t_settings).strip()
            or "1"
        )
        if not deployment_target.strip():
            dep_key = "IPHONEOS_DEPLOYMENT_TARGET" if plat == "ios" else "MACOSX_DEPLOYMENT_TARGET"
            raw_dep = expand_build_setting(t_settings.get(dep_key, ""), t_settings).strip()
            if raw_dep:
                eff_deploy = raw_dep

        # Compile internal target dependencies first
        dep_libs: list[Path] = []
        for dep_obj in _collect_target_dependencies(objects, target_obj):
            dep_name = str(dep_obj.get("name") or "Dep")
            dep_sources = _collect_phase_files(objects, dep_obj, "PBXSourcesBuildPhase", group_paths)
            dep_fws = _collect_phase_files(objects, dep_obj, "PBXFrameworksBuildPhase", group_paths)
            dep_settings = _resolve_build_config(
                objects,
                dep_obj.get("buildConfigurationList"),
                configuration,
                platform=plat,
                base_settings=proj_settings,
            )
            dep_out = wd / f"lib{dep_name}.a"
            _compile_mixed_and_swift(
                sources=dep_sources,
                frameworks=dep_fws,
                module_name=dep_name,
                output_bin=dep_out,
                platform=plat,
                deployment_target=eff_deploy,
                settings=dep_settings,
                project_root=project_root,
                work_dir=wd,
                emit_static_lib=True,
            )
            dep_libs.append(dep_out)

        sources = _collect_phase_files(objects, target_obj, "PBXSourcesBuildPhase", group_paths)
        resources = _collect_phase_files(objects, target_obj, "PBXResourcesBuildPhase", group_paths)
        frameworks = _collect_phase_files(objects, target_obj, "PBXFrameworksBuildPhase", group_paths)

        sync_files = _collect_synchronized_files(objects, target_obj, project_root)
        if sync_files and not sources:
            for sf in sync_files:
                if sf.suffix.lower() in (_SWIFT_EXTS | _C_EXTS | _CXX_EXTS):
                    sources.append(sf)
                elif sf.suffix.lower() in (".xcassets", ".xcstrings", ".plist", ".json"):
                    resources.append(sf)

        has_prog_entry = bool(scene_delegate_class.strip()) or any(
            p.is_file() and ("@main" in p.read_text(encoding="utf-8", errors="ignore") or "@UIApplicationMain" in p.read_text(encoding="utf-8", errors="ignore"))
            for p in sources
            if p.suffix.lower() in _SWIFT_EXTS
        )
        launch_sb_setting = expand_build_setting(
            t_settings.get("INFOPLIST_KEY_UILaunchStoryboardName", "")
            or t_settings.get("UILaunchStoryboardName", ""),
            t_settings,
        ).strip()
        _check_proprietary_assets(
            sources,
            allow_skip=allow_skip_proprietary_assets,
            launch_storyboard_name=launch_sb_setting,
            has_programmatic_entry=has_prog_entry,
        )
        resources = _check_proprietary_assets(
            resources,
            allow_skip=allow_skip_proprietary_assets,
            launch_storyboard_name=launch_sb_setting,
            has_programmatic_entry=has_prog_entry,
        )

        if not sources:
            raise XcodeprojBuildError(f"Target {tname!r} has no Swift/C/ObjC source files.")

        launch_screen_dict: dict[str, Any] | None = None
        for res_item in resources:
            if not res_item.exists():
                continue
            low = res_item.name.lower()
            if low.endswith(".xcassets") and res_item.is_dir():
                xc_res = compile_xcassets(res_item, res_stage, platform=plat, icon_out_dir=wd)
                if xc_res.get("icon_path") and not icon_path:
                    icon_path = str(xc_res["icon_path"])
                    icon_plist_keys = dict(xc_res.get("plist_keys") or {})
            elif low.endswith(".xcstrings") and res_item.is_file():
                compile_xcstrings(res_item, res_stage)
            elif low.endswith((".storyboard", ".xib")) and res_item.is_file():
                ib_res = compile_storyboard_or_xib(res_item, res_stage)
                if ib_res.get("is_launch_screen") or (
                    launch_sb_setting and res_item.stem.lower() == Path(launch_sb_setting).stem.lower()
                ):
                    launch_screen_dict = dict(ib_res.get("ui_launch_screen") or {})
            elif res_item.is_file():
                shutil.copy2(res_item, res_stage / res_item.name)
            elif res_item.is_dir():
                shutil.copytree(res_item, res_stage / res_item.name, dirs_exist_ok=True)

        built_bin = wd / f"{app_name}-{plat}"
        _compile_mixed_and_swift(
            sources=sources,
            frameworks=frameworks,
            module_name=app_name,
            output_bin=built_bin,
            platform=plat,
            deployment_target=eff_deploy,
            settings=t_settings,
            project_root=project_root,
            work_dir=wd,
            extra_link_inputs=dep_libs,
        )

        for fw in frameworks:
            if fw.exists() and "System/Library/Frameworks" not in fw.as_posix():
                if fw.suffix.lower() in (".xcframework", ".framework"):
                    fw_stage_paths.append(str(fw))

        plist_dict = synthesize_info_plist(
            settings=t_settings,
            platform=plat,
            app_name=app_name,
            bundle_id=eff_bundle_id,
            version=eff_version,
            short_version=eff_short_version,
            deployment_target=eff_deploy,
            project_root=project_root,
            icon_plist_keys=icon_plist_keys,
            launch_screen_dict=launch_screen_dict,
            scene_delegate_class=scene_delegate_class,
        )
        if has_prog_entry:
            plist_dict.pop("UIMainStoryboardFile", None)
        plist_file = wd / "Info.plist"
        plist_file.write_bytes(plistlib.dumps(plist_dict, fmt=plistlib.FMT_XML, sort_keys=True))
        info_plist_path = str(plist_file)

    if plat in ("ios", "watchos", "tvos", "visionos"):
        from src.package_ios import package_ios

        pkg_fmt = "both" if create_tipa else "ipa"
        res = package_ios(
            app_name=app_name,
            bundle_id=eff_bundle_id,
            version=eff_version,
            short_version=eff_short_version,
            min_ios_version=eff_deploy,
            arm64_binary=str(built_bin),
            icon_path=icon_path,
            info_plist_path=info_plist_path,
            resources_dir=str(res_stage),
            frameworks_dir=",".join(fw_stage_paths),
            strip_symbols=strip_symbols,
            codesign_identity=codesign_identity,
            p12_file=p12_file,
            p12_base64=p12_base64,
            p12_password=p12_password,
            windows_cert_thumbprint=windows_cert_thumbprint,
            mobileprovision_file=mobileprovision_file,
            mobileprovision_base64=mobileprovision_base64,
            entitlements_path=entitlements_path,
            package_format=pkg_fmt,
            output_dir=str(out_root),
            ipa_out=ipa_out,
            check_linkage=check_linkage,
            altstore_source_out=altstore_source_out,
            download_url=download_url,
            icon_url=icon_url,
            work_dir=wd,
        )
        return {
            "binary-path": str(built_bin),
            "app-path": str(res.get("app-path", "")),
            "ipa-path": str(res.get("ipa-path", "")),
            "tipa-path": str(res.get("tipa-path", "")),
            "dmg-path": "",
            "altstore-source-path": str(res.get("altstore-source-path", "")),
        }

    from src.package_macos import SigningConfig, package_macos

    mac_res = package_macos(
        app_name=app_name,
        bundle_id=eff_bundle_id,
        version=eff_short_version,
        short_version=eff_short_version,
        min_macos_version=eff_deploy,
        arm64_binary=str(built_bin),
        icon_path=icon_path,
        info_plist_path=info_plist_path,
        resources_dir=str(res_stage),
        frameworks_dir=",".join(fw_stage_paths),
        strip_symbols=strip_symbols,
        check_linkage=check_linkage,
        signing_cfg=SigningConfig(
            identity=codesign_identity,
            p12_file=p12_file,
            p12_base64=p12_base64,
            p12_password=p12_password,
            windows_cert_thumbprint=windows_cert_thumbprint,
            entitlements_path=entitlements_path,
        ),
        output_dir=str(out_root),
        dmg_out=dmg_out,
        build_dmg=True,
    )
    return {
        "binary-path": str(built_bin),
        "app-path": str(mac_res.get("app-path", "")),
        "ipa-path": "",
        "tipa-path": "",
        "dmg-path": str(mac_res.get("dmg-arm64-path") or mac_res.get("dmg-path") or ""),
        "altstore-source-path": "",
    }


def run() -> dict[str, str]:
    result = build_xcodeproj(
        project_path=get_input("project-path", ""),
        workspace_path=get_input("workspace-path", ""),
        package_path=get_input("package-path", ""),
        scheme=get_input("scheme", ""),
        target=get_input("target", ""),
        configuration=get_input("configuration", "Release"),
        platform=get_input("platform", "ios"),
        bundle_id=get_input("bundle-id", ""),
        version=get_input("version", ""),
        short_version=get_input("short-version", ""),
        deployment_target=get_input("deployment-target", ""),
        scene_delegate_class=get_input("scene-delegate-class", ""),
        allow_skip_proprietary_assets=get_bool_input("allow-skip-proprietary-assets", False),
        strip_symbols=get_bool_input("strip-symbols", True),
        codesign_identity=get_input("codesign-identity", "adhoc"),
        p12_file=get_input("p12-file", ""),
        p12_base64=get_input("p12-base64", ""),
        p12_password=get_input("p12-password", ""),
        windows_cert_thumbprint=get_input("windows-cert-thumbprint", ""),
        mobileprovision_file=get_input("mobileprovision-file", ""),
        mobileprovision_base64=get_input("mobileprovision-base64", ""),
        entitlements_path=get_input("entitlements-path", ""),
        output_dir=get_input("output-dir", "dist-xcodebuild"),
        ipa_out=get_input("ipa-out", ""),
        create_tipa=get_bool_input("create-tipa", False),
        dmg_out=get_input("dmg-out", ""),
        altstore_source_out=get_input("altstore-source-out", ""),
        download_url=get_input("download-url", ""),
        icon_url=get_input("icon-url", ""),
        check_linkage=get_bool_input("check-linkage", True),
    )
    for key, val in result.items():
        set_github_output(key, val)
    log_info(f"Built Xcode project ({get_input('platform', 'ios')}): {result.get('app-path', '')}")
    return result
