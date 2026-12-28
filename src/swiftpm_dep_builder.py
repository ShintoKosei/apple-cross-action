# SPDX-License-Identifier: Apache-2.0
"""Full recursive SwiftPM `Package.resolved` + `swift package dump-package` DAG builder for `.xcodeproj`.

Resolves and cross-compiles multi-package, multi-target SwiftPM dependency graphs (pure Swift,
C/C++/Objective-C with synthesized Clang umbrella `module.modulemap`, `systemLibrary` modulemaps,
SwiftPM `Bundle.module` resource bundles, and `.binaryTarget` `.xcframework` / `.xcframework.zip`
artifacts) directly for all 5 Apple OS families (`ios`, `macos`, `watchos`, `tvos`, `visionos`).
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import os
import re
import shutil
import subprocess
import urllib.request
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from src.common import log_info, log_warn, run_cmd, which_linux_tool
from src.xcframework_resolver import resolve_xcframework_slice

_SWIFT_EXTS = frozenset({".swift"})
_C_EXTS = frozenset({".c", ".m"})
_CXX_EXTS = frozenset({".cc", ".cpp", ".cxx", ".mm"})

_CRAWLER_UA = (
    "Mozilla/5.0 (compatible; Google-Agent; "
    "+https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)"
)


@dataclass
class SpmBuildArtifacts:
    """Outputs produced by building a target's SwiftPM product dependency closure."""

    static_archives: list[Path] = field(default_factory=list)
    dynamic_frameworks: list[Path] = field(default_factory=list)
    include_dirs: list[Path] = field(default_factory=list)
    modulemap_files: list[Path] = field(default_factory=list)
    framework_search_dirs: list[Path] = field(default_factory=list)
    linked_frameworks: list[str] = field(default_factory=list)
    linked_libraries: list[str] = field(default_factory=list)
    resource_bundles: list[Path] = field(default_factory=list)


def _norm_repo_key(url_or_ident: str) -> str:
    s = url_or_ident.strip().rstrip("/")
    if s.lower().endswith(".git"):
        s = s[:-4]
    return s.lower()


def _repo_identity(url_or_ident: str) -> str:
    norm = _norm_repo_key(url_or_ident)
    return Path(norm).name if "/" in norm else norm


def _load_package_resolved_pins(xproj: Path, project_root: Path) -> dict[str, dict[str, str]]:
    pins_map: dict[str, dict[str, str]] = {}
    for cand in (
        xproj / "project.xcworkspace" / "xcshareddata" / "swiftpm" / "Package.resolved",
        project_root / "Package.resolved",
    ):
        if not cand.is_file():
            continue
        try:
            data = json.loads(cand.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        pins = data.get("pins") if "pins" in data else (data.get("object", {}).get("pins") or [])
        for pin in pins or []:
            if not isinstance(pin, dict):
                continue
            loc = str(pin.get("location") or pin.get("repositoryURL") or "").strip()
            ident = str(pin.get("identity") or pin.get("package") or "").strip().lower()
            state = pin.get("state") or {}
            rev = str(state.get("revision") or state.get("version") or state.get("branch") or "").strip()
            entry = {"url": loc, "rev": rev, "identity": ident or _repo_identity(loc)}
            if loc:
                pins_map[_norm_repo_key(loc)] = entry
                pins_map[_repo_identity(loc)] = entry
            if ident:
                pins_map[ident] = entry
    return pins_map


def _find_host_swift_cli() -> str:
    hit = which_linux_tool("swift")
    if hit:
        return hit
    if os.name == "nt":
        hit_win = shutil.which("swift.exe")
        if hit_win:
            return hit_win
    # Fallback: locate adjacent to wrapped `ios-arm64-swiftc` or `macos-arm64-swiftc`
    for w in ("ios-arm64-swiftc", "macos-arm64-swiftc"):
        wp = which_linux_tool(w)
        if wp and Path(wp).is_file():
            txt = Path(wp).read_text(encoding="utf-8", errors="ignore")
            m = re.search(r"(/[^\s'\"]+/usr/bin)/swiftc", txt)
            if m and (Path(m.group(1)) / "swift").is_file():
                return str(Path(m.group(1)) / "swift")
    raise RuntimeError("Missing `swift` CLI needed to inspect SwiftPM Package.swift manifests.")


def _resolve_spm_swift_version(manifest: dict[str, Any], swift_flags: list[str]) -> str | None:
    """Derive SwiftPM target `-swift-version` from target settings, package `swiftLanguageModes` /
    `swiftLanguageVersions`, or `toolsVersion._version` (SE-0411 / Swift 6 default for tools >= 6.0)."""
    if "-swift-version" in swift_flags or any(f.startswith("-swift-version=") for f in swift_flags):
        return None
    modes = manifest.get("swiftLanguageModes") or manifest.get("swiftLanguageVersions")
    if isinstance(modes, list) and modes:
        str_modes = {str(m).strip().lstrip("vV") for m in modes if m is not None}
        for cand in ("6", "5", "4.2", "4"):
            if cand in str_modes:
                return cand
    tv_raw = str((manifest.get("toolsVersion") or {}).get("_version") or "5.0.0").strip()
    parts = [int(p) for p in tv_raw.split(".") if p.isdigit()]
    maj = parts[0] if parts else 5
    min_ = parts[1] if len(parts) > 1 else 0
    if maj >= 6:
        return "6"
    if maj == 5:
        return "5"
    if maj == 4 and min_ >= 2:
        return "4.2"
    return "4"


def _condition_matches(cond: Any, *, platform: str, configuration: str) -> bool:
    if not isinstance(cond, dict):
        return True
    plat_names = cond.get("platformNames") or cond.get("platforms")
    if isinstance(plat_names, list) and plat_names:
        norm_plat = "visionos" if platform == "xros" else platform
        allowed = {str(p).lower() for p in plat_names}
        if "xros" in allowed:
            allowed.add("visionos")
        if "visionos" in allowed:
            allowed.add("xros")
        if norm_plat not in allowed:
            return False
    cfg_cond = cond.get("config") or cond.get("configuration")
    if isinstance(cfg_cond, str) and cfg_cond.strip():
        if cfg_cond.strip().lower() != configuration.strip().lower():
            return False
    return True


def _download_binary_xcframework_zip(url: str, expected_sha256: str, cache_dir: Path, name: str) -> Path:
    cache_dir.mkdir(parents=True, exist_ok=True)
    url_basename = Path(url.split("?")[0]).name
    zip_candidates = [
        cache_dir / f"{name}-{expected_sha256[:12] or 'bin'}.xcframework.zip",
        cache_dir / f"{name}.xcframework.zip",
        cache_dir / url_basename,
    ]
    zip_path = zip_candidates[0]
    for cand_z in zip_candidates:
        if cand_z.is_file() and (
            not expected_sha256
            or hashlib.sha256(cand_z.read_bytes()).hexdigest().lower() == expected_sha256.lower()
        ):
            zip_path = cand_z
            break
    if not zip_path.is_file() or (
        expected_sha256 and hashlib.sha256(zip_path.read_bytes()).hexdigest().lower() != expected_sha256.lower()
    ):
        curl_bin = which_linux_tool("curl")
        if curl_bin:
            run_cmd([curl_bin, "-fsSL", "--retry", "4", "-A", _CRAWLER_UA, "-o", str(zip_path), url])
        else:
            req = urllib.request.Request(url, headers={"User-Agent": _CRAWLER_UA})
            with urllib.request.urlopen(req, timeout=180) as resp:
                zip_path.write_bytes(resp.read())
        if expected_sha256:
            actual = hashlib.sha256(zip_path.read_bytes()).hexdigest().lower()
            if actual != expected_sha256.lower():
                zip_path.unlink(missing_ok=True)
                raise RuntimeError(
                    f"SHA-256 mismatch for binaryTarget {name} ({url}): expected {expected_sha256}, got {actual}"
                )

    extract_root = cache_dir / f"extracted-{name}-{expected_sha256[:12] or 'bin'}"
    existing_xcf = list(extract_root.glob("*.xcframework")) if extract_root.is_dir() else []
    if existing_xcf:
        return existing_xcf[0]
    if extract_root.exists():
        shutil.rmtree(extract_root)
    extract_root.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, "r") as zf:
        for member in zf.infolist():
            if ".." in Path(member.filename).parts or member.filename.startswith("/"):
                continue
            zf.extract(member, extract_root)
    found = [p for p in extract_root.rglob("*.xcframework") if p.is_dir() and "__MACOSX" not in p.parts]
    if not found:
        raise RuntimeError(f"No .xcframework directory found inside downloaded archive {zip_path}")
    return found[0]


def _synthesize_bundle_module_swift(pkg_name: str, target_name: str) -> str:
    bundle_name = f"{pkg_name}_{target_name}"
    return (
        "import Foundation\n"
        "private class _AppleCrossBundleFinder {}\n"
        "extension Foundation.Bundle {\n"
        "    static let module: Bundle = {\n"
        f'        let bundleName = "{bundle_name}"\n'
        "        let candidates: [URL?] = [\n"
        "            Bundle.main.resourceURL,\n"
        "            Bundle(for: _AppleCrossBundleFinder.self).resourceURL,\n"
        "            Bundle.main.bundleURL,\n"
        "        ]\n"
        "        for cand in candidates {\n"
        '            if let path = cand?.appendingPathComponent(bundleName + ".bundle"),\n'
        "               let bundle = Bundle(url: path) {\n"
        "                return bundle\n"
        "            }\n"
        "        }\n"
        "        return Bundle.main\n"
        "    }()\n"
        "}\n"
    )


class _SpmWorkspaceBuilder:
    def __init__(
        self,
        *,
        xproj: Path,
        project_root: Path,
        work_dir: Path,
        configuration: str,
    ) -> None:
        self.xproj = xproj
        self.project_root = project_root
        self.work_dir = work_dir
        self.configuration = configuration
        self.swift_cli = _find_host_swift_cli()
        self.pins = _load_package_resolved_pins(xproj, project_root)
        env_spm_cache = os.environ.get("APPLE_CROSS_SPM_CACHE_DIR", "").strip()
        self.checkouts_dir = Path(env_spm_cache).resolve() if env_spm_cache else (work_dir / "spm-checkouts")
        self.checkouts_dir.mkdir(parents=True, exist_ok=True)
        env_xcf_cache = os.environ.get("APPLE_CROSS_XCF_CACHE_DIR", "").strip()
        self.xcf_cache_dir = Path(env_xcf_cache).resolve() if env_xcf_cache else (work_dir / "spm-xcframeworks")
        self.xcf_cache_dir.mkdir(parents=True, exist_ok=True)
        self._pkg_dirs: dict[str, Path] = {}
        self._manifests: dict[str, dict[str, Any]] = {}
        self._built_targets: dict[tuple[str, str, str, str], SpmBuildArtifacts] = {}

    def register_local_package(self, ident: str, local_dir: Path) -> None:
        self._pkg_dirs[ident.lower()] = local_dir.resolve()

    def resolve_package_dir(self, ident_or_url: str) -> Path:
        key_norm = _norm_repo_key(ident_or_url)
        ident = _repo_identity(ident_or_url)
        for k in (key_norm, ident):
            if k in self._pkg_dirs:
                return self._pkg_dirs[k]

        # Check pre-populated checkouts directory first (case-insensitive)
        if self.checkouts_dir.is_dir():
            for child in self.checkouts_dir.iterdir():
                if child.is_dir() and child.name.lower() in (ident, key_norm) and (child / "Package.swift").is_file():
                    self._pkg_dirs[ident] = child.resolve()
                    return child.resolve()

        pin = self.pins.get(key_norm) or self.pins.get(ident)
        url = pin["url"] if pin else ident_or_url
        rev = pin.get("rev", "") if pin else ""
        dest = self.checkouts_dir / (ident or "pkg")
        if not (dest / "Package.swift").is_file():
            if dest.exists():
                shutil.rmtree(dest)
            if Path(url).is_dir():
                shutil.copytree(Path(url), dest)
            else:
                dest.mkdir(parents=True, exist_ok=True)
                run_cmd(["git", "init", "-q"], cwd=dest)
                run_cmd(["git", "remote", "add", "origin", url], cwd=dest)
                if rev:
                    res_f = run_cmd(
                        ["git", "-c", f"http.userAgent={_CRAWLER_UA}", "fetch", "--depth", "1", "origin", rev],
                        cwd=dest,
                        check=False,
                        capture_output=True,
                    )
                    if res_f.returncode == 0:
                        run_cmd(["git", "checkout", "-q", "FETCH_HEAD"], cwd=dest)
                    else:
                        shutil.rmtree(dest)
                        run_cmd(
                            ["git", "-c", f"http.userAgent={_CRAWLER_UA}", "clone", "--depth", "1", url, str(dest)]
                        )
                else:
                    shutil.rmtree(dest)
                    run_cmd(["git", "-c", f"http.userAgent={_CRAWLER_UA}", "clone", "--depth", "1", url, str(dest)])
        resolved = dest.resolve()
        self._pkg_dirs[ident] = resolved
        self._pkg_dirs[key_norm] = resolved
        return resolved

    def get_manifest(self, pkg_dir: Path) -> dict[str, Any]:
        key = str(pkg_dir.resolve())
        if key in self._manifests:
            return self._manifests[key]
        cache_json = self.work_dir / "spm-dump-cache" / f"{pkg_dir.name}.json"
        if cache_json.is_file():
            data = json.loads(cache_json.read_text(encoding="utf-8"))
            self._manifests[key] = data
            return data
        host_env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("SDKROOT", "MACOSX_DEPLOYMENT_TARGET", "IPHONEOS_DEPLOYMENT_TARGET")
        }
        res = run_cmd(
            [self.swift_cli, "package", "--package-path", str(pkg_dir), "dump-package"],
            capture_output=True,
            env=host_env,
        )
        data = json.loads(res.stdout)
        cache_json.parent.mkdir(parents=True, exist_ok=True)
        cache_json.write_text(res.stdout, encoding="utf-8")
        self._manifests[key] = data
        return data

    def _resolve_dep_package_dir(self, parent_manifest: dict[str, Any], dep_pkg_ident: str) -> Path:
        want = dep_pkg_ident.strip().lower()
        for dep_entry in parent_manifest.get("dependencies") or []:
            sc_list = dep_entry.get("sourceControl")
            if isinstance(sc_list, list) and sc_list:
                sc = sc_list[0]
                sc_id = str(sc.get("identity") or "").lower()
                loc = sc.get("location") or {}
                remote_list = loc.get("remote") if isinstance(loc, dict) else None
                remote_url = ""
                if isinstance(remote_list, list) and remote_list:
                    r0 = remote_list[0]
                    remote_url = str(r0.get("urlString") if isinstance(r0, dict) else r0)
                if sc_id == want or _repo_identity(remote_url) == want:
                    return self.resolve_package_dir(remote_url or want)
            fs_list = dep_entry.get("fileSystem")
            if isinstance(fs_list, list) and fs_list:
                fs = fs_list[0]
                fs_id = str(fs.get("identity") or "").lower()
                fs_path = str(fs.get("path") or "")
                if fs_id == want and fs_path:
                    return Path(fs_path).resolve()
        return self.resolve_package_dir(want)

    def build_product(
        self,
        pkg_dir: Path,
        product_name: str,
        *,
        platform: str,
        deployment_target: str,
        arch: str,
        module_dir: Path,
    ) -> SpmBuildArtifacts:
        manifest = self.get_manifest(pkg_dir)
        target_names: list[str] = []
        for prod in manifest.get("products") or []:
            if str(prod.get("name") or "") == product_name:
                target_names.extend(str(t) for t in (prod.get("targets") or []))
                break
        if not target_names:
            # Fallback: target matching product_name directly
            for t in manifest.get("targets") or []:
                if str(t.get("name") or "") == product_name:
                    target_names.append(product_name)
                    break

        combined = SpmBuildArtifacts()
        for tname in target_names:
            sub = self.build_target(
                pkg_dir,
                tname,
                platform=platform,
                deployment_target=deployment_target,
                arch=arch,
                module_dir=module_dir,
            )
            _merge_artifacts(combined, sub)
        return combined

    def build_target(
        self,
        pkg_dir: Path,
        target_name: str,
        *,
        platform: str,
        deployment_target: str,
        arch: str,
        module_dir: Path,
    ) -> SpmBuildArtifacts:
        cache_key = (str(pkg_dir.resolve()), target_name, platform, arch)
        if cache_key in self._built_targets:
            return self._built_targets[cache_key]

        manifest = self.get_manifest(pkg_dir)
        pkg_name = str(manifest.get("name") or pkg_dir.name)
        tobj: dict[str, Any] | None = None
        for t in manifest.get("targets") or []:
            if str(t.get("name") or "") == target_name:
                tobj = t
                break
        if tobj is None:
            empty = SpmBuildArtifacts()
            self._built_targets[cache_key] = empty
            return empty

        ttype = str(tobj.get("type") or "regular")
        out = SpmBuildArtifacts()

        # 1. Build direct dependencies first (topological bottom-up)
        for dep in tobj.get("dependencies") or []:
            if not isinstance(dep, dict):
                continue
            if "byName" in dep:
                bn_name, bn_cond = dep["byName"][0], dep["byName"][1]
                if not _condition_matches(bn_cond, platform=platform, configuration=self.configuration):
                    continue
                is_local_target = any(str(x.get("name") or "") == bn_name for x in (manifest.get("targets") or []))
                if is_local_target:
                    sub = self.build_target(
                        pkg_dir,
                        bn_name,
                        platform=platform,
                        deployment_target=deployment_target,
                        arch=arch,
                        module_dir=module_dir,
                    )
                else:
                    dep_pkg = self._resolve_dep_package_dir(manifest, bn_name)
                    sub = self.build_product(
                        dep_pkg,
                        bn_name,
                        platform=platform,
                        deployment_target=deployment_target,
                        arch=arch,
                        module_dir=module_dir,
                    )
                _merge_artifacts(out, sub)
            elif "target" in dep:
                tn_name, tn_cond = dep["target"][0], dep["target"][1]
                if not _condition_matches(tn_cond, platform=platform, configuration=self.configuration):
                    continue
                sub = self.build_target(
                    pkg_dir,
                    tn_name,
                    platform=platform,
                    deployment_target=deployment_target,
                    arch=arch,
                    module_dir=module_dir,
                )
                _merge_artifacts(out, sub)
            elif "product" in dep:
                p_arr = dep["product"]
                p_name = str(p_arr[0])
                p_pkg_ident = str(p_arr[1] or p_name)
                p_cond = p_arr[3] if len(p_arr) > 3 else None
                if not _condition_matches(p_cond, platform=platform, configuration=self.configuration):
                    continue
                dep_pkg = self._resolve_dep_package_dir(manifest, p_pkg_ident)
                sub = self.build_product(
                    dep_pkg,
                    p_name,
                    platform=platform,
                    deployment_target=deployment_target,
                    arch=arch,
                    module_dir=module_dir,
                )
                _merge_artifacts(out, sub)

        # 2. Materialize this target
        if ttype == "binary":
            if tobj.get("url"):
                xcf_dir = _download_binary_xcframework_zip(
                    str(tobj["url"]),
                    str(tobj.get("checksum") or ""),
                    self.xcf_cache_dir,
                    target_name,
                )
            else:
                rel_p = str(tobj.get("path") or f"{target_name}.xcframework")
                xcf_dir = (pkg_dir / rel_p).resolve()
            sl = resolve_xcframework_slice(xcf_dir, platform=platform, arch=arch, simulator=False)
            if sl.headers_dir and sl.headers_dir.is_dir():
                _add_unique(out.include_dirs, sl.headers_dir)
                for mm in sorted(sl.headers_dir.rglob("module.modulemap")):
                    _add_unique(out.modulemap_files, mm)
                    _add_unique(out.include_dirs, mm.parent)
            if sl.binary_kind == "static":
                _add_unique(out.static_archives, sl.binary_path)
                try:
                    raw_ar = sl.binary_path.read_bytes()
                    if b"__ZNSt3__1" in raw_ar or b"___gxx_personality" in raw_ar:
                        _add_unique(out.linked_libraries, "c++")
                except OSError:
                    pass
            elif sl.library_path.suffix.lower() == ".framework":
                _add_unique(out.framework_search_dirs, sl.slice_dir)
                _add_unique(out.linked_frameworks, sl.library_path.stem)
                _add_unique(out.dynamic_frameworks, xcf_dir)
            else:
                _add_unique(out.static_archives, sl.library_path)
            self._built_targets[cache_key] = out
            return out

        rel_tpath = tobj.get("path")
        t_dir = (pkg_dir / str(rel_tpath)).resolve() if rel_tpath else (pkg_dir / "Sources" / target_name).resolve()
        if not t_dir.is_dir() and not rel_tpath and (pkg_dir / "Sources").is_dir():
            subdirs = [d for d in sorted((pkg_dir / "Sources").iterdir()) if d.is_dir()]
            if len(subdirs) == 1:
                t_dir = subdirs[0].resolve()

        if ttype == "system":
            if t_dir.is_dir():
                _add_unique(out.include_dirs, t_dir)
                mm = t_dir / "module.modulemap"
                if mm.is_file():
                    _add_unique(out.modulemap_files, mm)
            self._built_targets[cache_key] = out
            return out

        if ttype != "regular" or not t_dir.is_dir():
            self._built_targets[cache_key] = out
            return out

        # Parse target settings
        c_inc_dirs: list[Path] = []
        c_flags: list[str] = []
        swift_flags: list[str] = []
        for st in tobj.get("settings") or []:
            if not isinstance(st, dict):
                continue
            if not _condition_matches(st.get("condition"), platform=platform, configuration=self.configuration):
                continue
            tool = str(st.get("tool") or "")
            kind = st.get("kind") or {}
            if not isinstance(kind, dict):
                continue
            if tool in ("c", "cxx"):
                if "headerSearchPath" in kind:
                    h_rel = str(kind["headerSearchPath"].get("_0") or "")
                    hp = (t_dir / h_rel).resolve()
                    if hp.is_dir():
                        _add_unique(c_inc_dirs, hp)
                elif "define" in kind:
                    d_val = str(kind["define"].get("_0") or "")
                    if d_val:
                        c_flags.append(f"-D{d_val}")
                elif "unsafeFlags" in kind:
                    c_flags.extend(str(x) for x in (kind["unsafeFlags"].get("_0") or []))
            elif tool == "swift":
                if "define" in kind:
                    d_val = str(kind["define"].get("_0") or "")
                    if d_val:
                        swift_flags.append(f"-D{d_val}")
                elif "enableExperimentalFeature" in kind:
                    f_val = str(kind["enableExperimentalFeature"].get("_0") or "")
                    if f_val:
                        swift_flags.extend(["-enable-experimental-feature", f_val])
                elif "enableUpcomingFeature" in kind:
                    f_val = str(kind["enableUpcomingFeature"].get("_0") or "")
                    if f_val:
                        swift_flags.extend(["-enable-upcoming-feature", f_val])
                elif "swiftLanguageMode" in kind:
                    m_val = str(kind["swiftLanguageMode"].get("_0") or "")
                    if m_val:
                        swift_flags.extend(["-swift-version", m_val])
                elif "strictMemorySafety" in kind:
                    swift_flags.append("-strict-memory-safety")
                elif "unsafeFlags" in kind:
                    swift_flags.extend(str(x) for x in (kind["unsafeFlags"].get("_0") or []))
            elif tool == "linker":
                if "linkedFramework" in kind:
                    fw_val = str(kind["linkedFramework"].get("_0") or "")
                    if fw_val:
                        _add_unique(out.linked_frameworks, fw_val)
                elif "linkedLibrary" in kind:
                    lib_val = str(kind["linkedLibrary"].get("_0") or "")
                    if lib_val:
                        _add_unique(out.linked_libraries, lib_val)

        # Collect source files respecting `exclude` and `sources`
        excluded_abs = {(t_dir / str(ex)).resolve() for ex in (tobj.get("exclude") or [])}
        res_rules = tobj.get("resources") or []
        for rr in res_rules:
            if isinstance(rr, dict) and rr.get("path"):
                rp = (t_dir / str(rr["path"])).resolve()
                if rp.exists():
                    excluded_abs.add(rp)

        t_dir_resolved = t_dir.resolve()

        def _is_excluded(cand: Path) -> bool:
            rc = cand.resolve()
            try:
                rel_parts = rc.relative_to(t_dir_resolved).parts
            except ValueError:
                rel_parts = (rc.name,)
            if any(p.startswith(".") for p in rel_parts):
                return True
            for ex in excluded_abs:
                if rc == ex or ex in rc.parents:
                    return True
            for part in rel_parts:
                if part.endswith((".xcassets", ".docc", ".xcdatamodeld", ".bundle", ".lproj")):
                    return True
            return False

        explicit_sources = tobj.get("sources")
        search_roots: list[Path] = []
        if isinstance(explicit_sources, list) and explicit_sources:
            for sp in explicit_sources:
                cand_s = (t_dir / str(sp)).resolve()
                if cand_s.exists():
                    search_roots.append(cand_s)
        else:
            search_roots.append(t_dir)

        swift_files: list[Path] = []
        c_files: list[Path] = []
        cxx_files: list[Path] = []
        for sroot in search_roots:
            items = [sroot] if sroot.is_file() else sorted(sroot.rglob("*"))
            for item in items:
                if not item.is_file() or _is_excluded(item):
                    continue
                ext = item.suffix.lower()
                if ext in _SWIFT_EXTS and item not in swift_files:
                    swift_files.append(item)
                elif ext in _C_EXTS and item not in c_files:
                    c_files.append(item)
                elif ext in _CXX_EXTS and item not in cxx_files:
                    cxx_files.append(item)

        # Resolve publicHeadersPath for Clang / header-only targets
        raw_pub_hdr = tobj.get("publicHeadersPath")
        if raw_pub_hdr is None:
            pub_hdr_dir = t_dir / "include"
        elif str(raw_pub_hdr).strip() in ("", "."):
            pub_hdr_dir = t_dir
        else:
            pub_hdr_dir = (t_dir / str(raw_pub_hdr)).resolve()

        has_clang_headers = (not swift_files) and pub_hdr_dir.is_dir() and any(pub_hdr_dir.rglob("*.h"))
        if c_files or cxx_files or has_clang_headers:
            inc_stage_root = self.work_dir / "spm-include-stage" / f"{pkg_dir.name}_{target_name}"
            mod_inc_dir = inc_stage_root / target_name
            mod_inc_dir.mkdir(parents=True, exist_ok=True)
            hdr_sources = [pub_hdr_dir, *c_inc_dirs] if pub_hdr_dir.is_dir() else list(c_inc_dirs)
            for hdir in hdr_sources:
                for hfile in sorted(hdir.rglob("*.h")):
                    if _is_excluded(hfile):
                        continue
                    dst_h = mod_inc_dir / hfile.name
                    if not dst_h.exists():
                        shutil.copy2(hfile, dst_h)
                if hdir == pub_hdr_dir:
                    for hfile in sorted(hdir.rglob("*.h")):
                        if _is_excluded(hfile):
                            continue
                        rel_h = hfile.relative_to(hdir)
                        if len(rel_h.parts) > 1:
                            sub_dst = mod_inc_dir / rel_h
                            sub_dst.parent.mkdir(parents=True, exist_ok=True)
                            if not sub_dst.exists():
                                shutil.copy2(hfile, sub_dst)

            # Top-level umbrella header sibling (e.g., Sources/AppAuthCore.h in AppAuth-iOS)
            sibling_umbrella = pub_hdr_dir.parent / f"{target_name}.h"
            if sibling_umbrella.is_file() and not (mod_inc_dir / f"{target_name}.h").exists():
                shutil.copy2(sibling_umbrella, mod_inc_dir / f"{target_name}.h")

            _add_unique(out.include_dirs, inc_stage_root)
            if pub_hdr_dir.is_dir():
                _add_unique(out.include_dirs, pub_hdr_dir)
            for cid in c_inc_dirs:
                _add_unique(out.include_dirs, cid)

            existing_mm = pub_hdr_dir / "module.modulemap"
            if existing_mm.is_file():
                _add_unique(out.modulemap_files, existing_mm)
            elif any(mod_inc_dir.rglob("*.h")):
                mm_dir = self.work_dir / "spm-modulemaps" / f"{pkg_dir.name}_{target_name}"
                mm_dir.mkdir(parents=True, exist_ok=True)
                mm_file = mm_dir / "module.modulemap"
                safe_c_mod = re.sub(r"[^A-Za-z0-9_]", "_", target_name)
                umbrella_hdr = mod_inc_dir / f"{target_name}.h"
                if umbrella_hdr.is_file():
                    mm_body = (
                        f"module {safe_c_mod} {{\n"
                        f'    umbrella header "{umbrella_hdr.as_posix()}"\n'
                        f"    export *\n"
                        f"}}\n"
                    )
                else:
                    mm_body = (
                        f"module {safe_c_mod} {{\n"
                        f'    umbrella "{mod_inc_dir.as_posix()}"\n'
                        f"    export *\n"
                        f"}}\n"
                    )
                mm_file.write_text(mm_body, encoding="utf-8")
                _add_unique(out.modulemap_files, mm_file)

        # Stage SwiftPM resource bundle & Bundle.module accessor if needed
        needs_bundle_mod = bool(res_rules) or any(
            "Bundle.module" in sf.read_text(encoding="utf-8", errors="ignore") for sf in swift_files
        )
        if needs_bundle_mod and swift_files:
            gen_dir = self.work_dir / "spm-generated" / f"{pkg_dir.name}_{target_name}"
            gen_dir.mkdir(parents=True, exist_ok=True)
            acc_file = gen_dir / "resource_bundle_accessor.swift"
            acc_file.write_text(_synthesize_bundle_module_swift(pkg_name, target_name), encoding="utf-8")
            swift_files.append(acc_file)

            rbundle = self.work_dir / "spm-resource-bundles" / f"{pkg_name}_{target_name}.bundle"
            rbundle.mkdir(parents=True, exist_ok=True)
            for rr in res_rules:
                if isinstance(rr, dict) and rr.get("path"):
                    rp = (t_dir / str(rr["path"])).resolve()
                    if rp.is_file():
                        shutil.copy2(rp, rbundle / rp.name)
                    elif rp.is_dir():
                        for sub_item in sorted(rp.rglob("*")):
                            if sub_item.is_file() and not any(p.startswith(".") for p in sub_item.relative_to(rp).parts):
                                shutil.copy2(sub_item, rbundle / sub_item.name)
            _add_unique(out.resource_bundles, rbundle)

        # Compile C/C++/ObjC and/or Swift into static archive
        eff_arch = "x86_64" if (platform == "macos" and arch == "x86_64") else "arm64"
        wrapper_prefix_map = {
            "ios": "ios-arm64",
            "macos": ("macos-x64" if eff_arch == "x86_64" else "macos-arm64"),
            "watchos": "watchos-arm64",
            "tvos": "tvos-arm64",
            "visionos": "visionos-arm64",
        }
        w_prefix = wrapper_prefix_map.get(platform, "ios-arm64")
        swiftc = which_linux_tool(f"{w_prefix}-swiftc")
        clang_c = which_linux_tool(f"{w_prefix}-clang")
        clang_cxx = which_linux_tool(f"{w_prefix}-clang++")
        ar_bin = which_linux_tool("llvm-ar") or which_linux_tool("llvm-ar-19") or which_linux_tool("ar")
        if not ar_bin:
            raise RuntimeError("Missing llvm-ar / ar for SwiftPM static archive creation")

        safe_pkg = re.sub(r"[^A-Za-z0-9_]", "_", pkg_dir.name)
        safe_tgt = re.sub(r"[^A-Za-z0-9_]", "_", target_name)
        lib_out = self.work_dir / "spm-libs" / f"{platform}-{eff_arch}" / f"libSPM_{safe_pkg}_{safe_tgt}.a"
        lib_out.parent.mkdir(parents=True, exist_ok=True)
        obj_dir = self.work_dir / "spm-objs" / f"{platform}-{eff_arch}" / f"{safe_pkg}_{safe_tgt}"
        obj_dir.mkdir(parents=True, exist_ok=True)

        if cxx_files:
            _add_unique(out.linked_libraries, "c++")
        if c_files or cxx_files:
            sdk_env_map = {
                "ios": "IPHONEOS_SDKROOT",
                "watchos": "WATCHOS_SDKROOT",
                "tvos": "APPLETVOS_SDKROOT",
                "visionos": "XROS_SDKROOT",
                "macos": "MACOSX_SDKROOT",
            }
            sdk_p = os.environ.get(sdk_env_map.get(platform, "SDKROOT"), "") or os.environ.get("SDKROOT", "")
            fw_dir = (Path(sdk_p) / "System/Library/Frameworks") if sdk_p else None
            if fw_dir and fw_dir.is_dir():
                hdr_scan_files = [*c_files, *cxx_files]
                if pub_hdr_dir.is_dir():
                    hdr_scan_files.extend(sorted(pub_hdr_dir.rglob("*.h")))
                for cf in hdr_scan_files:
                    try:
                        ctext = cf.read_text(encoding="utf-8", errors="ignore")
                    except OSError:
                        continue
                    for m_fw in re.finditer(r"^\s*#\s*(?:import|include)\s*<([A-Za-z0-9_]+)/", ctext, re.M):
                        cand_fw = m_fw.group(1)
                        if (fw_dir / f"{cand_fw}.framework").is_dir():
                            _add_unique(out.linked_frameworks, cand_fw)

        done_marker = lib_out.with_suffix(".done")
        swift_mod_ok = (not swift_files) or (module_dir / f"{safe_tgt}.swiftmodule").is_file()
        if done_marker.is_file() and lib_out.is_file() and swift_mod_ok:
            _add_unique(out.static_archives, lib_out)
            self._built_targets[cache_key] = out
            return out

        obj_files: list[Path] = []
        if c_files or cxx_files:
            all_inc = [t_dir, *c_inc_dirs, *out.include_dirs]
            if pub_hdr_dir.is_dir() and pub_hdr_dir not in all_inc:
                all_inc.insert(0, pub_hdr_dir)
            inc_args = [f"-I{d}" for d in all_inc if d.is_dir()]
            fw_args = [f"-F{fd}" for fd in out.framework_search_dirs if fd.is_dir()]

            def _compile_one_c(idx_src: tuple[int, Path]) -> Path:
                idx, src = idx_src
                is_cxx = src.suffix.lower() in _CXX_EXTS
                comp = clang_cxx if is_cxx else clang_c
                if not comp:
                    raise RuntimeError(f"Missing {w_prefix}-clang cross-compiler for {src}")
                obj_p = obj_dir / f"c_{idx}_{src.stem}.o"
                cc_cmd = [comp, "-O2", *inc_args, *fw_args, f"-I{src.parent}", *c_flags]
                if src.suffix.lower() in (".m", ".mm"):
                    cc_cmd.append("-fobjc-arc")
                if is_cxx:
                    cc_cmd.append("-std=c++20")
                cc_cmd.extend(["-c", str(src), "-o", str(obj_p)])
                run_cmd(cc_cmd)
                return obj_p

            with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, os.cpu_count() or 4)) as pool:
                obj_files.extend(pool.map(_compile_one_c, enumerate([*c_files, *cxx_files])))

        if swift_files:
            if not swiftc:
                raise RuntimeError(f"Missing {w_prefix}-swiftc wrapper")
            from src.xcodeproj_builder import _resolve_swift_module_cache
            from src.host_adapter import maybe_spill_response_file

            mod_cache = _resolve_swift_module_cache(platform)
            llvm_sys = "xros" if platform == "visionos" else platform
            triple = f"{eff_arch}-apple-{llvm_sys}{deployment_target}"
            module_dir.mkdir(parents=True, exist_ok=True)
            swift_obj = obj_dir / f"{safe_tgt}_swift.o"

            scmd: list[str] = [
                swiftc,
                "-target",
                triple,
                "-module-name",
                safe_tgt,
                "-package-name",
                pkg_name,
                "-module-cache-path",
                str(mod_cache),
                "-whole-module-optimization",
                "-j",
                str(min(os.cpu_count() or 4, 4)),
                "-O",
                "-parse-as-library",
                "-emit-module",
                "-emit-module-path",
                str(module_dir / f"{safe_tgt}.swiftmodule"),
                "-I",
                str(module_dir),
            ]
            for inc_d in out.include_dirs:
                if inc_d.is_dir():
                    scmd.extend(["-I", str(inc_d), "-Xcc", f"-I{inc_d}"])
            for mm_f in out.modulemap_files:
                if mm_f.is_file():
                    scmd.extend(["-Xcc", f"-fmodule-map-file={mm_f}"])
            for fd in out.framework_search_dirs:
                if fd.is_dir():
                    scmd.extend(["-F", str(fd)])
            inferred_sv = _resolve_spm_swift_version(manifest, swift_flags)
            if inferred_sv:
                scmd.extend(["-swift-version", inferred_sv])
            scmd.extend(swift_flags)
            scmd.extend(["-c", *(str(sf) for sf in swift_files), "-o", str(swift_obj)])

            log_info(f"Compiling SwiftPM target {pkg_name}/{target_name} ({platform}-{eff_arch}, {len(swift_files)} Swift)...")
            sdk_env_lookup = {
                "ios": "IPHONEOS_SDKROOT",
                "watchos": "WATCHOS_SDKROOT",
                "tvos": "APPLETVOS_SDKROOT",
                "visionos": "XROS_SDKROOT",
                "macos": "MACOSX_SDKROOT",
            }
            child_env = dict(os.environ)
            tsdk = os.environ.get(sdk_env_lookup.get(platform, "SDKROOT"), "")
            if tsdk:
                child_env["SDKROOT"] = tsdk
            spilled, rsp = maybe_spill_response_file(scmd, rsp_dir=self.work_dir, prefix=f"spm-{safe_tgt}-")
            try:
                run_cmd(spilled, env=child_env)
            finally:
                if rsp is not None:
                    rsp.unlink(missing_ok=True)
            obj_files.append(swift_obj)

        if obj_files:
            if lib_out.exists():
                lib_out.unlink()
            run_cmd([ar_bin, "rcs", str(lib_out), *(str(o) for o in obj_files)])
            _add_unique(out.static_archives, lib_out)
            (lib_out.with_suffix(".done")).write_text("ok\n", encoding="utf-8")

        self._built_targets[cache_key] = out
        return out


def _add_unique(lst: list[Any], item: Any) -> None:
    if item not in lst:
        lst.append(item)


def _merge_artifacts(dst: SpmBuildArtifacts, src: SpmBuildArtifacts) -> None:
    for p in src.static_archives:
        _add_unique(dst.static_archives, p)
    for p in src.dynamic_frameworks:
        _add_unique(dst.dynamic_frameworks, p)
    for p in src.include_dirs:
        _add_unique(dst.include_dirs, p)
    for p in src.modulemap_files:
        _add_unique(dst.modulemap_files, p)
    for p in src.framework_search_dirs:
        _add_unique(dst.framework_search_dirs, p)
    for s in src.linked_frameworks:
        _add_unique(dst.linked_frameworks, s)
    for s in src.linked_libraries:
        _add_unique(dst.linked_libraries, s)
    for p in src.resource_bundles:
        _add_unique(dst.resource_bundles, p)


def build_xcodeproj_swiftpm_dependencies(
    *,
    objects: dict[str, Any],
    target_obj: dict[str, Any],
    xproj: Path,
    project_root: Path,
    platform: str,
    deployment_target: str,
    arch: str,
    configuration: str,
    work_dir: Path,
    module_dir: Path,
) -> SpmBuildArtifacts:
    """Resolve and compile all `packageProductDependencies` of an Xcode target."""
    dep_ids = target_obj.get("packageProductDependencies") or []
    if not isinstance(dep_ids, list) or not dep_ids:
        return SpmBuildArtifacts()

    builder = _SpmWorkspaceBuilder(
        xproj=xproj,
        project_root=project_root,
        work_dir=work_dir,
        configuration=configuration,
    )

    # Pre-register any local packages declared on PBXProject
    for obj in objects.values():
        if isinstance(obj, dict) and obj.get("isa") == "XCLocalSwiftPackageReference":
            rel = str(obj.get("relativePath") or obj.get("path") or "").strip()
            if rel:
                cand = (project_root / rel).resolve()
                if cand.is_dir():
                    builder.register_local_package(cand.name.lower(), cand)

    total = SpmBuildArtifacts()
    seen: set[tuple[str, str]] = set()
    for prod_id in dep_ids:
        prod_obj = objects.get(str(prod_id))
        if not isinstance(prod_obj, dict):
            continue
        product_name = str(prod_obj.get("productName") or "").strip()
        if not product_name:
            continue
        pkg_ref_id = str(prod_obj.get("package") or "")
        pkg_ref = objects.get(pkg_ref_id) if pkg_ref_id else None
        pkg_dir: Path | None = None

        if isinstance(pkg_ref, dict):
            isa = str(pkg_ref.get("isa") or "")
            if isa == "XCLocalSwiftPackageReference":
                rel = str(pkg_ref.get("relativePath") or pkg_ref.get("path") or "").strip()
                if rel and (project_root / rel).is_dir():
                    pkg_dir = (project_root / rel).resolve()
            elif isa == "XCRemoteSwiftPackageReference":
                repo_url = str(pkg_ref.get("repositoryURL") or "").strip()
                if repo_url:
                    pkg_dir = builder.resolve_package_dir(repo_url)
        else:
            # Orphan XCSwiftPackageProductDependency without `package` ref (e.g. duplicate Rist / Srt entry in Moblin):
            # match against another XCSwiftPackageProductDependency with same productName or pins!
            for other in objects.values():
                if (
                    isinstance(other, dict)
                    and other.get("isa") == "XCSwiftPackageProductDependency"
                    and str(other.get("productName") or "") == product_name
                    and other.get("package")
                ):
                    ref2 = objects.get(str(other["package"]))
                    if isinstance(ref2, dict) and ref2.get("repositoryURL"):
                        pkg_dir = builder.resolve_package_dir(str(ref2["repositoryURL"]))
                        break
            if pkg_dir is None and product_name.lower() in builder.pins:
                pkg_dir = builder.resolve_package_dir(product_name.lower())

        if pkg_dir is None or not pkg_dir.is_dir():
            log_warn(f"Skipping unresolved SwiftPM product dependency {product_name!r}")
            continue

        dedup_key = (str(pkg_dir), product_name)
        if dedup_key in seen:
            continue
        seen.add(dedup_key)

        art = builder.build_product(
            pkg_dir,
            product_name,
            platform=platform,
            deployment_target=deployment_target,
            arch=arch,
            module_dir=module_dir,
        )
        _merge_artifacts(total, art)

    return total
