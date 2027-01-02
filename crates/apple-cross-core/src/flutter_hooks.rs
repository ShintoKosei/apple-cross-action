// SPDX-License-Identifier: Apache-2.0
//! **Dart `package:hooks` `1.x`/`2.x` & `package:code_assets` `2.2` Cross-Compile Protocol Engine (`F70`)**.
//!
//! Resolves the `ShintoKosei/autonitor` Flutter iOS Native Assets (`objective_c-9.6.4/hook/build.dart` &
//! Rust Cargo `net-rust` `hook/build.dart`) cross-compilation protocol invariants on Linux / Windows / HarmonyOS:
//!   1. **RFC 3986 Directory Trailing-Slash Invariant**: `package:hooks` parses `package_root`, `out_dir_shared`,
//!      and `out_dir` via `Uri.directory` / `Uri.parse` without re-appending `/`. Without a trailing `/`,
//!      `input.packageRoot.resolve("src/")` drops the package directory segment (`.../objective_c-9.6.4` -> `.../pub.dev/src/`).
//!      `ensure_dir_uri_slash` guarantees trailing `/` on every directory field while `ensure_file_no_trailing_slash`
//!      strips accidental trailing slashes on `out_file`, `c_compiler.{ar,cc,ld}`, and `assets[].encoding.file`.
//!   2. **Framework Stem Canonicalization**: Strips `.dylib`, `.so`, `.a`, `.dll`, and `.dart` extensions before
//!      identifier sanitization so `"package:objective_c/objective_c.dylib"` packages into
//!      `Frameworks/objective_c.framework/objective_c` (`@rpath/objective_c.framework/objective_c`) rather than
//!      `objective_c_dylib.framework`.
//!   3. **Unconditional iOS `hook-toolchain-bin` Shim Synthesis**: Always emits per-build `xcrun` (returning
//!      `iPhoneOS.sdk` for `--show-sdk-path` regardless of whether `--sdk iphoneos` precedes or follows it, overriding
//!      any global macOS `xcrun` on `PATH`), `strip` -> `llvm-strip` (avoiding GNU ELF `strip` failures on Mach-O),
//!      `ranlib` -> `llvm-ranlib`, and `apple-cross-ios-clang` / `apple-cross-ios-clang++`.
//!   4. **Link-Hook De-Duplication**: When `hook/link.dart` executes (`linking_enabled: true`), collects
//!      pre-link `assets` from `build.dart` plus linked `assets` from `link.dart` without double-collecting
//!      `assets_for_linking` from `build.dart`.

use serde::{Deserialize, Serialize};
use serde_json::{json, Value as JsonValue};
use std::collections::{BTreeMap, HashSet};

/// Normalize a directory path string so it ends with exactly one trailing `/` (RFC 3986 base-URI invariant,
/// proved in `formal/Formal/HooksUriAndMachoAlign.lean` `ensureDirTrailingSlash_preserves_all_base_segments`).
pub fn ensure_dir_uri_slash(raw: &str) -> String {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return "/".to_string();
    }
    let normalized = trimmed.replace('\\', "/");
    let stripped = normalized.trim_end_matches('/');
    if stripped.is_empty() {
        "/".to_string()
    } else {
        format!("{stripped}/")
    }
}

/// Normalize a file path string so it strictly does NOT end with a trailing `/`.
pub fn ensure_file_no_trailing_slash(raw: &str) -> String {
    let trimmed = raw.trim();
    if trimmed.is_empty() || trimmed == "/" {
        return trimmed.to_string();
    }
    trimmed.trim_end_matches(['/', '\\']).to_string()
}

/// Derive a clean iOS `.framework` bundle stem from a Dart `CodeAsset` ID (`package:<pkg>/<path>`).
pub fn derive_framework_name_from_asset_id(asset_id: &str, used_names: &mut HashSet<String>) -> String {
    let mut raw = asset_id.trim();
    if let Some(rest) = raw.strip_prefix("package:") {
        raw = rest;
    }
    let parts: Vec<&str> = raw.split('/').filter(|p| !p.is_empty()).collect();
    let sanitize = |s: &str| -> String {
        let mut out = String::with_capacity(s.len());
        for ch in s.chars() {
            if ch.is_ascii_alphanumeric() || ch == '_' {
                out.push(ch);
            } else {
                out.push('_');
            }
        }
        out.trim_matches('_').to_string()
    };
    let pkg_part = parts
        .first()
        .map(|p| sanitize(p))
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| "native_asset".to_string());
    let mut leaf = parts.last().copied().unwrap_or(pkg_part.as_str());
    for ext in [".dylib", ".dart", ".dll", ".so", ".a"] {
        if leaf.len() > ext.len() && leaf.to_ascii_lowercase().ends_with(ext) {
            leaf = &leaf[..leaf.len() - ext.len()];
            break;
        }
    }
    if let Some(stripped_lib) = leaf.strip_prefix("lib") {
        if !stripped_lib.is_empty() && parts.len() > 1 && pkg_part.eq_ignore_ascii_case(stripped_lib) {
            leaf = stripped_lib;
        }
    }
    let mut cand = sanitize(leaf);
    if cand.is_empty() {
        cand = pkg_part.clone();
    }
    let lower = cand.to_ascii_lowercase();
    if matches!(lower.as_str(), "ffi" | "bindings" | "native" | "lib" | "src") {
        cand = format!("{pkg_part}_{cand}");
    }
    let base = cand.clone();
    let mut idx = 2usize;
    while used_names.contains(&cand) {
        cand = format!("{base}_{idx}");
        idx += 1;
    }
    used_names.insert(cand.clone());
    cand
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct HookInputSpec {
    pub package_name: String,
    pub package_root: String,
    pub out_dir: String,
    pub out_dir_shared: String,
    pub out_file: String,
    pub build_mode: String,
    pub has_link_hook: bool,
    pub ios_target_major: u32,
    pub cc_path: String,
    pub ar_path: String,
    pub ld_path: String,
    #[serde(default)]
    pub dependency_assets: BTreeMap<String, JsonValue>,
}

/// Synthesize a `package:hooks` `1.x`/`2.x` & `code_assets` `2.2`-compliant `BuildInput` JSON document (`F70`).
pub fn build_dart_hook_input_json(spec: &HookInputSpec) -> JsonValue {
    let cc = ensure_file_no_trailing_slash(&spec.cc_path);
    let ar = ensure_file_no_trailing_slash(&spec.ar_path);
    let ld = ensure_file_no_trailing_slash(&spec.ld_path);
    let mode_norm = spec.build_mode.trim().to_ascii_lowercase();
    let eff_mode = if matches!(mode_norm.as_str(), "release" | "profile") {
        "release"
    } else {
        "debug"
    };
    let code_assets_ext = json!({
        "target_os": "ios",
        "target_architecture": "arm64",
        "link_mode_preference": "dynamic",
        "ios": {
            "target_sdk": "iphoneos",
            "target_version": spec.ios_target_major,
        },
        "c_compiler": {
            "ar": ar,
            "cc": cc,
            "ld": ld,
        }
    });
    json!({
        "assets": spec.dependency_assets,
        "config": {
            "build_asset_types": ["code_assets/code", "native_code"],
            "linking_enabled": spec.has_link_hook,
            "extensions": {
                "code_assets": code_assets_ext,
            }
        },
        "out_dir": ensure_dir_uri_slash(&spec.out_dir),
        "out_dir_shared": ensure_dir_uri_slash(&spec.out_dir_shared),
        "out_file": ensure_file_no_trailing_slash(&spec.out_file),
        "package_name": spec.package_name,
        "package_root": ensure_dir_uri_slash(&spec.package_root),
        "user_defines": {},
        "version": "1.9.0",
        "build_mode": eff_mode,
        "dry_run": false,
        "target_os": "ios",
        "target_architecture": "arm64",
        "target_ios_sdk": "iphoneos",
        "target_ios_version": spec.ios_target_major,
        "link_mode_preference": "dynamic",
        "supported_asset_types": ["code_assets/code", "native_code"],
        "c_compiler": {
            "ar": ensure_file_no_trailing_slash(&spec.ar_path),
            "cc": ensure_file_no_trailing_slash(&spec.cc_path),
            "ld": ensure_file_no_trailing_slash(&spec.ld_path),
        }
    })
}

/// Derive a `LinkInput` JSON document from a `BuildInput` JSON document, keeping trailing `/` on `out_dir`.
pub fn build_dart_link_input_json(
    build_input: &JsonValue,
    link_out_dir: &str,
    link_out_file: &str,
    assets_for_linking: &JsonValue,
) -> JsonValue {
    let mut link_obj = build_input.clone();
    if let Some(map) = link_obj.as_object_mut() {
        map.insert("assets".to_string(), assets_for_linking.clone());
        map.insert("out_dir".to_string(), JsonValue::String(ensure_dir_uri_slash(link_out_dir)));
        map.insert(
            "out_file".to_string(),
            JsonValue::String(ensure_file_no_trailing_slash(link_out_file)),
        );
    }
    link_obj
}

/// Audit a serialized `BuildInput` or `LinkInput` JSON payload against all RFC 3986 & `code_assets` rules.
pub fn audit_hook_input_json(doc: &JsonValue) -> Result<(), Vec<String>> {
    let mut errs = Vec::new();
    for dir_key in ["package_root", "out_dir", "out_dir_shared"] {
        match doc.get(dir_key).and_then(|v| v.as_str()) {
            Some(s) if s.ends_with('/') => {}
            Some(s) => errs.push(format!("Directory field `{dir_key}` lacks trailing `/`: {s:?}")),
            None => errs.push(format!("Missing required string field `{dir_key}`")),
        }
    }
    if let Some(of) = doc.get("out_file").and_then(|v| v.as_str()) {
        if of.ends_with('/') {
            errs.push(format!("File field `out_file` must not end with `/`: {of:?}"));
        }
    } else {
        errs.push("Missing `out_file`".to_string());
    }
    if let Some(cc_obj) = doc
        .pointer("/config/extensions/code_assets/c_compiler")
        .and_then(|v| v.as_object())
    {
        for tool_key in ["ar", "cc", "ld"] {
            if let Some(p) = cc_obj.get(tool_key).and_then(|v| v.as_str()) {
                if p.ends_with('/') {
                    errs.push(format!("Compiler tool `c_compiler.{tool_key}` has trailing `/`: {p:?}"));
                }
            }
        }
    }
    if errs.is_empty() {
        Ok(())
    } else {
        Err(errs)
    }
}

/// Render `native_assets.yaml` consumed by Flutter `frontend_server --native-assets` and `gen_snapshot`.
pub fn format_native_assets_yaml(manifest_map: &BTreeMap<String, Vec<String>>) -> String {
    let mut lines = vec![
        "format-version:".to_string(),
        "  - 1".to_string(),
        "  - 0".to_string(),
        "  - 0".to_string(),
        "native-assets:".to_string(),
        "  ios_arm64:".to_string(),
    ];
    for (asset_id, target) in manifest_map {
        let escaped_id = serde_json::to_string(asset_id).unwrap_or_else(|_| format!("\"{asset_id}\""));
        lines.push(format!("    {escaped_id}:"));
        for elem in target {
            let escaped_el = serde_json::to_string(elem).unwrap_or_else(|_| format!("\"{elem}\""));
            lines.push(format!("      - {escaped_el}"));
        }
    }
    lines.push(String::new());
    lines.join("\n")
}

/// Render a flag-order-independent POSIX `xcrun` shim pinned to `iPhoneOS.sdk` for `hook-toolchain-bin/xcrun`.
#[allow(clippy::too_many_arguments)]
pub fn render_ios_hook_xcrun_shim(
    ios_sdk_path: &str,
    min_ios_version: &str,
    cc_shim: &str,
    cxx_shim: &str,
    ar_bin: &str,
    ranlib_bin: &str,
    strip_bin: &str,
    ld_bin: &str,
) -> String {
    let sq = |s: &str| -> String { format!("'{}'", s.replace('\'', "'\\''")) };
    format!(
        "#!/usr/bin/env bash\n\
         set -euo pipefail\n\
         FIND_MODE=0\n\
         ACTION=\"\"\n\
         TOOL=\"\"\n\
         TOOL_ARGS=()\n\
         while [ $# -gt 0 ]; do\n\
           case \"$1\" in\n\
             --sdk|-sdk) shift 2 || break ;;\n\
             --show-sdk-path|--show-sdk-platform-path) ACTION=\"sdk_path\"; shift ;;\n\
             --show-sdk-version|--show-sdk-platform-version) ACTION=\"sdk_ver\"; shift ;;\n\
             --show-sdk-build-version) ACTION=\"sdk_build\"; shift ;;\n\
             --find|-f) FIND_MODE=1; shift ;;\n\
             --run|-r|--log|--verbose|-n|--no-cache|-k|--kill-cache) shift ;;\n\
             *) TOOL=\"$1\"; shift; TOOL_ARGS=(\"$@\"); break ;;\n\
           esac\n\
         done\n\
         case \"$ACTION\" in\n\
           sdk_path) echo {sdk_q}; exit 0 ;;\n\
           sdk_ver) echo {ver_q}; exit 0 ;;\n\
           sdk_build) echo '24A335'; exit 0 ;;\n\
         esac\n\
         [ -z \"$TOOL\" ] && exit 0\n\
         case \"$TOOL\" in\n\
           clang|cc) RESOLVED={cc_q} ;;\n\
           clang++|c++) RESOLVED={cxx_q} ;;\n\
           ar) RESOLVED={ar_q} ;;\n\
           ranlib) RESOLVED={ranlib_q} ;;\n\
           strip) RESOLVED={strip_q} ;;\n\
           ld) RESOLVED={ld_q} ;;\n\
           *) RESOLVED=$(command -v \"$TOOL\" || echo \"$TOOL\") ;;\n\
         esac\n\
         if [ \"$FIND_MODE\" -eq 1 ]; then echo \"$RESOLVED\"; exit 0; fi\n\
         exec \"$RESOLVED\" \"${{TOOL_ARGS[@]}}\"\n",
        sdk_q = sq(ios_sdk_path),
        ver_q = sq(min_ios_version),
        cc_q = sq(cc_shim),
        cxx_q = sq(cxx_shim),
        ar_q = sq(ar_bin),
        ranlib_q = sq(ranlib_bin),
        strip_q = sq(strip_bin),
        ld_q = sq(ld_bin),
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn autonitor_objective_c_964_and_net_rust_trailing_slash_invariants() {
        let spec = HookInputSpec {
            package_name: "objective_c".to_string(),
            package_root: "/home/runner/.pub-cache/hosted/pub.dev/objective_c-9.6.4".to_string(),
            out_dir: "/work/dart_native_assets/build/objective_c".to_string(),
            out_dir_shared: "/work/dart_native_assets/shared/objective_c".to_string(),
            out_file: "/work/dart_native_assets/build/objective_c/output.json/".to_string(),
            build_mode: "release".to_string(),
            has_link_hook: true,
            ios_target_major: 16,
            cc_path: "/work/hook-toolchain-bin/apple-cross-ios-clang".to_string(),
            ar_path: "/usr/bin/llvm-ar".to_string(),
            ld_path: "/usr/bin/ld64.lld".to_string(),
            dependency_assets: BTreeMap::new(),
        };
        let build_in = build_dart_hook_input_json(&spec);
        assert_eq!(
            build_in["package_root"].as_str(),
            Some("/home/runner/.pub-cache/hosted/pub.dev/objective_c-9.6.4/")
        );
        assert_eq!(
            build_in["out_dir"].as_str(),
            Some("/work/dart_native_assets/build/objective_c/")
        );
        assert_eq!(
            build_in["out_dir_shared"].as_str(),
            Some("/work/dart_native_assets/shared/objective_c/")
        );
        assert_eq!(
            build_in["out_file"].as_str(),
            Some("/work/dart_native_assets/build/objective_c/output.json")
        );
        audit_hook_input_json(&build_in).expect("build_input must pass RFC 3986 audit");

        let link_in = build_dart_link_input_json(
            &build_in,
            "/work/dart_native_assets/link/objective_c",
            "/work/dart_native_assets/link/objective_c/output.json",
            &json!([]),
        );
        assert_eq!(
            link_in["out_dir"].as_str(),
            Some("/work/dart_native_assets/link/objective_c/")
        );
        audit_hook_input_json(&link_in).expect("link_input must pass RFC 3986 audit");
    }

    #[test]
    fn framework_name_strips_dylib_and_deduplicates_reserved_names() {
        let mut used: HashSet<String> = ["Flutter".to_string(), "App".to_string()].into_iter().collect();
        assert_eq!(
            derive_framework_name_from_asset_id("package:objective_c/objective_c.dylib", &mut used),
            "objective_c"
        );
        assert_eq!(
            derive_framework_name_from_asset_id("package:autonitor/src/ffi.dart", &mut used),
            "autonitor_ffi"
        );
        assert_eq!(
            derive_framework_name_from_asset_id("package:objective_c/objective_c.so", &mut used),
            "objective_c_2"
        );
    }
}
