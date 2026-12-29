// SPDX-License-Identifier: Apache-2.0
//! `apple-cross-core` CLI & `< 0.3ms` `argv[0]` native multicall entrypoint.

use apple_cross_core::asc_jwt::{
    run_asc_jwt, AscJwtConfig, DEFAULT_ASC_AUDIENCE, DEFAULT_ASC_TTL_SECS,
};
use apple_cross_core::cache_gc::{run_cache_gc, CacheGcConfig};
use apple_cross_core::certs::{run_certs_inspect, CertsInspectConfig};
use apple_cross_core::codesign::{
    run_codesign_adhoc, CodesignAdhocConfig, PKCS12_FALLBACK_PREFIX,
};
use apple_cross_core::constants::{
    init_rayon_global_pool, ENGINE_VERSION, SYNTHESIS_SCHEMA_VERSION,
};
use apple_cross_core::doctor::{run_doctor, DoctorConfig};
use apple_cross_core::driver::run_driver_invocation;
use apple_cross_core::entitlements::{run_entitlements_sanitize, EntitlementsSanitizeConfig};
use apple_cross_core::fetch_range::{run_fetch_clt_range, FetchRangeConfig};
use apple_cross_core::framework_symlinks::{
    run_zip_pack, scan_framework_symlinks, ZipPackConfig,
};
use apple_cross_core::macho::{
    run_macho_align, run_macho_verify, MachoVerifyOptions, EMBEDDED_APPLE_PLATFORMS, MH_BUNDLE,
    MH_DYLIB, MH_EXECUTE, MH_OBJECT, PLATFORM_BRIDGEOS, PLATFORM_DRIVERKIT, PLATFORM_IOS,
    PLATFORM_IOSSIMULATOR, PLATFORM_MACCATALYST, PLATFORM_MACOS, PLATFORM_TVOS,
    PLATFORM_TVOSSIMULATOR, PLATFORM_WATCHOS, PLATFORM_WATCHOSSIMULATOR, PLATFORM_XROS,
    PLATFORM_XROSSIMULATOR,
};
use apple_cross_core::synth_sdks::{run_synth_sdks, SynthSdksConfig};
use apple_cross_core::udzo::{run_udzo_compress, UdzoCompressConfig};
use serde_json::json;
use std::env;
use std::path::{Path, PathBuf};
use std::process::ExitCode;

fn normalize_stem(p: &Path) -> String {
    let fname = p
        .file_name()
        .and_then(|s| s.to_str())
        .unwrap_or("apple-cross-core");
    let lower = fname.to_ascii_lowercase();
    if cfg!(windows) && lower.ends_with(".exe") {
        return fname[..fname.len() - 4].to_string();
    }
    if lower.ends_with(".wasm") {
        return fname[..fname.len() - 5].to_string();
    }
    fname.to_string()
}

fn resolve_invoked_stem_and_dir(argv0: &str) -> (String, PathBuf) {
    let argv_p = Path::new(argv0);
    let invoked_stem = normalize_stem(argv_p);
    if let Some(parent) = argv_p.parent() {
        if !parent.as_os_str().is_empty() {
            return (invoked_stem, parent.to_path_buf());
        
        }
    }
    if let Ok(cur_exe) = env::current_exe() {
        let cur_stem = normalize_stem(&cur_exe);
        if cur_stem.eq_ignore_ascii_case(&invoked_stem) {
            if let Some(p) = cur_exe.parent() {
                return (invoked_stem, p.to_path_buf());
            
            }
        }
        // Search PATH when invoked as bare symlink name (e.g. `macos-arm64-clang`)
        if let Ok(raw_path) = env::var("PATH") {
            let sep = if cfg!(windows) { ';' } else { ':' };
            for dir in raw_path.split(sep) {
                let d = dir.trim().trim_matches('"');
                if d.is_empty() {
                    continue;
                }
                let cand = Path::new(d).join(argv0);
                if cand.exists() {
                    return (invoked_stem, PathBuf::from(d));
                }
                if cfg!(windows) && !argv0.to_ascii_lowercase().ends_with(".exe") {
                    let cand_exe = Path::new(d).join(format!("{argv0}.exe"));
                    if cand_exe.exists() {
                        return (invoked_stem, PathBuf::from(d));
                    }
                }
            }
        }
        if let Some(p) = cur_exe.parent() {
            return (invoked_stem, p.to_path_buf());
        }
    }
    (invoked_stem, PathBuf::from("."))
}

fn emit_json_error(msg: &str) {
    let payload = json!({ "ok": false, "error": msg });
    println!("{payload}");
    eprintln!("[apple-cross-core] ERROR: {msg}");
}

fn configure_threads(threads: Option<usize>) {
    init_rayon_global_pool(threads);
}

fn parse_platform_list(csv: &str) -> Result<Option<Vec<u32>>, String> {
    let trimmed = csv.trim().to_ascii_lowercase();
    if trimmed.is_empty() || trimmed == "any" {
        return Ok(None);
    }
    let mut out = Vec::new();
    for part in trimmed.split(',') {
        let p = part.trim();
        if p.is_empty() {
            continue;
        }
        if p == "any" {
            return Ok(None);
        }
        if p == "embedded" || p == "mobile" {
            out.extend_from_slice(EMBEDDED_APPLE_PLATFORMS);
            continue;
        }
        if let Ok(num) = p.parse::<u32>() {
            out.push(num);
            continue;
        }
        let id = match p {
            "macos" | "macosx" => PLATFORM_MACOS,
            "ios" | "iphoneos" => PLATFORM_IOS,
            "tvos" | "appletvos" => PLATFORM_TVOS,
            "watchos" => PLATFORM_WATCHOS,
            "bridgeos" => PLATFORM_BRIDGEOS,
            "maccatalyst" | "catalyst" => PLATFORM_MACCATALYST,
            "iossimulator" | "ios-simulator" | "iphonesimulator" => PLATFORM_IOSSIMULATOR,
            "tvossimulator" | "tvos-simulator" | "appletvsimulator" => PLATFORM_TVOSSIMULATOR,
            "watchossimulator" | "watchos-simulator" | "watchsimulator" => {
                PLATFORM_WATCHOSSIMULATOR
            }
            "driverkit" => PLATFORM_DRIVERKIT,
            "xros" | "visionos" => PLATFORM_XROS,
            "xrossimulator" | "xros-simulator" | "xrsimulator" | "visionos-simulator"
            | "visionossimulator" => PLATFORM_XROSSIMULATOR,
            other => return Err(format!("Unknown Mach-O platform specifier: {other:?}")),
        };
        out.push(id);
    }
    Ok(if out.is_empty() { None } else { Some(out) })
}

fn parse_filetype_list(csv: &str) -> Result<Vec<u32>, String> {
    let mut out = Vec::new();
    for part in csv.split(',') {
        let p = part.trim().to_ascii_lowercase();
        if p.is_empty() {
            continue;
        }
        let ft = match p.as_str() {
            "object" | "mh_object" => MH_OBJECT,
            "execute" | "mh_execute" => MH_EXECUTE,
            "dylib" | "mh_dylib" => MH_DYLIB,
            "bundle" | "mh_bundle" => MH_BUNDLE,
            other => {
                return Err(format!(
                    "Unknown --filetype value {other:?} (expected execute, dylib, or bundle)"
                ))
            }
        };
        out.push(ft);
    }
    Ok(out)
}

fn cmd_synth_sdks(args: &[String]) -> i32 {
    let mut macos_sdk: Option<PathBuf> = None;
    let mut output_dir: Option<PathBuf> = None;
    let mut sdk_output: Option<PathBuf> = None;
    let mut platforms: Vec<String> = Vec::new();
    let mut ios_deploy = "16.0".to_string();
    let mut watchos_deploy = "10.0".to_string();
    let mut tvos_deploy = "17.0".to_string();
    let mut visionos_deploy = "2.0".to_string();
    let mut deploy_override: Option<String> = None;
    let mut runtime_swift_root: Option<PathBuf> = None;
    let mut flat_override: Option<bool> = None;
    let mut force = false;
    let mut threads: Option<usize> = None;

    let mut i = 0;
    while i < args.len() {
        let a = args[i].as_str();
        let next_val = |idx: &mut usize, flag: &str| -> Result<String, String> {
            if *idx + 1 >= args.len() {
                return Err(format!("Missing value for {flag}"));
            }
            *idx += 1;
            Ok(args[*idx].clone())
        };
        match a {
            "--macos-sdk" => match next_val(&mut i, a) {
                Ok(v) => macos_sdk = Some(PathBuf::from(v)),
                Err(e) => {
                    emit_json_error(&e);
                    return 2;
                }
            },
            "--output-dir" => match next_val(&mut i, a) {
                Ok(v) => output_dir = Some(PathBuf::from(v)),
                Err(e) => {
                    emit_json_error(&e);
                    return 2;
                }
            },
            "--sdk-output" => match next_val(&mut i, a) {
                Ok(v) => sdk_output = Some(PathBuf::from(v)),
                Err(e) => {
                    emit_json_error(&e);
                    return 2;
                }
            },
            "--platforms" | "--platform" => match next_val(&mut i, a) {
                Ok(v) => {
                    for p in v.split(',') {
                        let t = p.trim();
                        if !t.is_empty() {
                            platforms.push(t.to_string());
                        }
                    }
                }
                Err(e) => {
                    emit_json_error(&e);
                    return 2;
                }
            },
            "--ios-deploy" => match next_val(&mut i, a) {
                Ok(v) => ios_deploy = v,
                Err(e) => {
                    emit_json_error(&e);
                    return 2;
                }
            },
            "--watchos-deploy" => match next_val(&mut i, a) {
                Ok(v) => watchos_deploy = v,
                Err(e) => {
                    emit_json_error(&e);
                    return 2;
                }
            },
            "--tvos-deploy" => match next_val(&mut i, a) {
                Ok(v) => tvos_deploy = v,
                Err(e) => {
                    emit_json_error(&e);
                    return 2;
                }
            },
            "--visionos-deploy" => match next_val(&mut i, a) {
                Ok(v) => visionos_deploy = v,
                Err(e) => {
                    emit_json_error(&e);
                    return 2;
                }
            },
            "--deploy" => match next_val(&mut i, a) {
                Ok(v) => deploy_override = Some(v),
                Err(e) => {
                    emit_json_error(&e);
                    return 2;
                }
            },
            "--runtime-swift-root" => match next_val(&mut i, a) {
                Ok(v) => runtime_swift_root = Some(PathBuf::from(v)),
                Err(e) => {
                    emit_json_error(&e);
                    return 2;
                }
            },
            "--flat" => flat_override = Some(true),
            "--symlinks" => flat_override = Some(false),
            "--force" => force = true,
            "--threads" => match next_val(&mut i, a) {
                Ok(v) => threads = v.parse().ok(),
                Err(e) => {
                    emit_json_error(&e);
                    return 2;
                }
            },
            other => {
                emit_json_error(&format!("Unknown synth-sdks argument: {other}"));
                return 2;
            }
        }
        i += 1;
    }

    let Some(macos_sdk) = macos_sdk else {
        emit_json_error("synth-sdks requires --macos-sdk <path>");
        return 2;
    };
    configure_threads(threads);

    let cfg = SynthSdksConfig {
        macos_sdk,
        output_dir,
        sdk_output,
        platforms,
        ios_deploy,
        watchos_deploy,
        tvos_deploy,
        visionos_deploy,
        deploy_override,
        runtime_swift_root,
        flat_override,
        force,
    };
    match run_synth_sdks(&cfg) {
        Ok(report) => {
            println!("{}", serde_json::to_string(&report).unwrap());
            0
        }
        Err(e) => {
            emit_json_error(&e);
            1
        }
    }
}

fn cmd_driver(args: &[String], exe_dir: &Path) -> i32 {
    if args.is_empty() {
        emit_json_error("driver requires <stem> [--config <json>] -- <args...>");
        return 2;
    }
    let stem = args[0].clone();
    let mut explicit_config: Option<PathBuf> = None;
    let mut rest_idx = 1usize;
    while rest_idx < args.len() {
        match args[rest_idx].as_str() {
            "--" => {
                rest_idx += 1;
                break;
            }
            "--config" if rest_idx + 1 < args.len() => {
                explicit_config = Some(PathBuf::from(&args[rest_idx + 1]));
                rest_idx += 2;
            }
            _ => break,
        }
    }
    let user_args = &args[rest_idx..];
    let dir = explicit_config
        .as_deref()
        .and_then(|p| p.parent())
        .unwrap_or(exe_dir);
    match run_driver_invocation(&stem, dir, explicit_config.as_deref(), user_args) {
        Ok(code) => code,
        Err(e) => {
            emit_json_error(&e);
            1
        }
    }
}

fn cmd_macho_align(args: &[String]) -> i32 {
    let mut paths: Vec<PathBuf> = Vec::new();
    let mut check_only = false;
    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--path" if i + 1 < args.len() => {
                paths.push(PathBuf::from(&args[i + 1]));
                i += 2;
            }
            "--check-only" => {
                check_only = true;
                i += 1;
            }
            other if other.starts_with('-') => {
                emit_json_error(&format!("Unknown macho-align option: {other}"));
                return 2;
            }
            pos => {
                paths.push(PathBuf::from(pos));
                i += 1;
            }
        }
    }
    if paths.is_empty() {
        emit_json_error("macho-align requires at least one <path>");
        return 2;
    }
    match run_macho_align(&paths, check_only) {
        Ok(rep) => {
            println!("{}", serde_json::to_string(&rep).unwrap());
            0
        }
        Err(e) => {
            emit_json_error(&e);
            1
        }
    }
}

fn cmd_macho_verify(args: &[String]) -> i32 {
    let mut paths: Vec<PathBuf> = Vec::new();
    let mut expected_archs: Vec<String> = Vec::new();
    let mut expected_platforms: Option<Vec<u32>> = None;
    let mut allowed_filetypes: Vec<u32> = Vec::new();
    let mut require_codesign = true;
    let mut strict_codesign = false;
    let mut check_linkage = true;
    let mut check_nested = true;
    let mut bundle_root: Option<PathBuf> = None;
    let mut executable_dir: Option<PathBuf> = None;
    let mut entitlements_path: Option<PathBuf> = None;
    let mut require_authentic_ui = false;
    let mut ui_stack = "auto".to_string();
    let mut min_bytes: Option<u64> = None;

    let mut i = 0;
    while i < args.len() {
        let a = args[i].as_str();
        match a {
            "--path" | "--macho" | "--app" if i + 1 < args.len() => {
                paths.push(PathBuf::from(&args[i + 1]));
                i += 2;
            }
            "--arch" | "--arches" if i + 1 < args.len() => {
                for p in args[i + 1].split(',') {
                    let t = p.trim();
                    if !t.is_empty() {
                        expected_archs.push(t.to_string());
                    }
                }
                i += 2;
            }
            "--platform" if i + 1 < args.len() => match parse_platform_list(&args[i + 1]) {
                Ok(p) => {
                    expected_platforms = p;
                    i += 2;
                }
                Err(e) => {
                    emit_json_error(&e);
                    return 2;
                }
            },
            "--filetype" if i + 1 < args.len() => match parse_filetype_list(&args[i + 1]) {
                Ok(fts) => {
                    allowed_filetypes.extend(fts);
                    i += 2;
                }
                Err(e) => {
                    emit_json_error(&e);
                    return 2;
                }
            },
            "--require-codesign" => {
                require_codesign = true;
                i += 1;
            }
            "--no-require-codesign" => {
                require_codesign = false;
                i += 1;
            }
            "--strict-codesign" => {
                strict_codesign = true;
                i += 1;
            }
            "--check-linkage" => {
                check_linkage = true;
                i += 1;
            }
            "--no-check-linkage" => {
                check_linkage = false;
                i += 1;
            }
            "--check-nested" => {
                check_nested = true;
                i += 1;
            }
            "--no-check-nested" => {
                check_nested = false;
                i += 1;
            }
            "--bundle-root" if i + 1 < args.len() => {
                bundle_root = Some(PathBuf::from(&args[i + 1]));
                i += 2;
            }
            "--executable-dir" if i + 1 < args.len() => {
                executable_dir = Some(PathBuf::from(&args[i + 1]));
                i += 2;
            }
            "--entitlements" | "--check-entitlements" if i + 1 < args.len() => {
                entitlements_path = Some(PathBuf::from(&args[i + 1]));
                i += 2;
            }
            "--require-authentic-ui" => {
                require_authentic_ui = true;
                i += 1;
            }
            "--ui-stack" if i + 1 < args.len() => {
                ui_stack = args[i + 1].clone();
                i += 2;
            }
            "--min-bytes" if i + 1 < args.len() => match args[i + 1].parse::<u64>() {
                Ok(n) => {
                    min_bytes = Some(n);
                    i += 2;
                }
                Err(_) => {
                    emit_json_error("Invalid --min-bytes value");
                    return 2;
                }
            },
            other if other.starts_with('-') => {
                emit_json_error(&format!("Unknown macho-verify option: {other}"));
                return 2;
            }
            pos => {
                paths.push(PathBuf::from(pos));
                i += 1;
            }
        }
    }

    if paths.is_empty() {
        emit_json_error("macho-verify requires at least one <path>");
        return 2;
    }

    let opts = MachoVerifyOptions {
        paths,
        expected_archs: if expected_archs.is_empty() {
            None
        } else {
            Some(expected_archs)
        },
        expected_platforms,
        allowed_filetypes: if allowed_filetypes.is_empty() {
            None
        } else {
            Some(allowed_filetypes)
        },
        require_codesign,
        strict_codesign,
        check_linkage,
        check_nested,
        bundle_root,
        executable_dir,
        entitlements_path,
        require_authentic_ui,
        ui_stack,
        min_bytes,
    };

    let rep = run_macho_verify(&opts);
    println!("{}", serde_json::to_string(&rep).unwrap());
    if rep.ok {
        0
    } else {
        if let Some(first) = rep.errors.first() {
            eprintln!("[macho-verify] FAILED: {first}");
        }
        1
    }
}

fn cmd_udzo_compress(args: &[String]) -> i32 {
    let mut input: Option<PathBuf> = None;
    let mut output: Option<PathBuf> = None;
    let mut volume_name = String::new();
    let mut level = 6u32;
    let mut deterministic = true;
    let mut threads: Option<usize> = None;
    let mut positional: Vec<String> = Vec::new();

    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--input" | "-i" if i + 1 < args.len() => {
                input = Some(PathBuf::from(&args[i + 1]));
                i += 2;
            }
            "--output" | "-o" if i + 1 < args.len() => {
                output = Some(PathBuf::from(&args[i + 1]));
                i += 2;
            }
            "--volume-name" if i + 1 < args.len() => {
                volume_name = args[i + 1].clone();
                i += 2;
            }
            "--level" if i + 1 < args.len() => {
                level = args[i + 1].parse().unwrap_or(6);
                i += 2;
            }
            "--deterministic" => {
                deterministic = true;
                i += 1;
            }
            "--no-deterministic" => {
                deterministic = false;
                i += 1;
            }
            "--threads" if i + 1 < args.len() => {
                threads = args[i + 1].parse().ok();
                i += 2;
            }
            other if other.starts_with('-') => {
                emit_json_error(&format!("Unknown udzo-compress option: {other}"));
                return 2;
            }
            pos => {
                positional.push(pos.to_string());
                i += 1;
            }
        }
    }

    if input.is_none() && !positional.is_empty() {
        input = Some(PathBuf::from(&positional[0]));
    }
    if output.is_none() && positional.len() >= 2 {
        output = Some(PathBuf::from(&positional[1]));
    }
    let (Some(input), Some(output)) = (input, output) else {
        emit_json_error("udzo-compress requires --input <raw.img> --output <out.dmg>");
        return 2;
    };
    configure_threads(threads);

    match run_udzo_compress(&UdzoCompressConfig {
        input,
        output,
        volume_name,
        compression_level: level,
        deterministic,
    }) {
        Ok(rep) => {
            println!("{}", serde_json::to_string(&rep).unwrap());
            0
        }
        Err(e) => {
            emit_json_error(&e);
            1
        }
    }
}

fn cmd_cache_gc(args: &[String]) -> i32 {
    let mut cache_dir: Option<PathBuf> = None;
    let mut max_size_bytes: u64 = 20 * 1024 * 1024 * 1024;
    let mut max_unused_secs: u64 = 7 * 86400;
    let mut dry_run = false;

    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--cache-dir" if i + 1 < args.len() => {
                cache_dir = Some(PathBuf::from(&args[i + 1]));
                i += 2;
            }
            "--max-size-gib" if i + 1 < args.len() => match args[i + 1].parse::<f64>() {
                Ok(v) if v >= 0.0 => {
                    max_size_bytes = (v * (1024.0 * 1024.0 * 1024.0)) as u64;
                    i += 2;
                }
                _ => {
                    emit_json_error("Invalid --max-size-gib value");
                    return 2;
                }
            },
            "--max-size-bytes" if i + 1 < args.len() => match args[i + 1].parse::<u64>() {
                Ok(v) => {
                    max_size_bytes = v;
                    i += 2;
                }
                Err(_) => {
                    emit_json_error("Invalid --max-size-bytes value");
                    return 2;
                }
            },
            "--max-unused-days" if i + 1 < args.len() => match args[i + 1].parse::<f64>() {
                Ok(v) if v >= 0.0 => {
                    max_unused_secs = (v * 86400.0) as u64;
                    i += 2;
                }
                _ => {
                    emit_json_error("Invalid --max-unused-days value");
                    return 2;
                }
            },
            "--max-unused-secs" if i + 1 < args.len() => match args[i + 1].parse::<u64>() {
                Ok(v) => {
                    max_unused_secs = v;
                    i += 2;
                }
                Err(_) => {
                    emit_json_error("Invalid --max-unused-secs value");
                    return 2;
                }
            },
            "--dry-run" => {
                dry_run = true;
                i += 1;
            }
            other => {
                emit_json_error(&format!("Unknown cache-gc option: {other}"));
                return 2;
            }
        }
    }

    let Some(cache_dir) = cache_dir else {
        emit_json_error("cache-gc requires --cache-dir <dir>");
        return 2;
    };

    match run_cache_gc(&CacheGcConfig {
        cache_dir,
        max_size_bytes,
        max_unused_secs,
        dry_run,
    }) {
        Ok(rep) => {
            println!("{}", serde_json::to_string(&rep).unwrap());
            0
        }
        Err(e) => {
            emit_json_error(&e);
            1
        }
    }
}

fn cmd_entitlements_sanitize(args: &[String]) -> i32 {
    let mut input: Option<PathBuf> = None;
    let mut output: Option<PathBuf> = None;
    let mut mode: Option<String> = None;
    let mut bundle_id = String::new();
    let mut team_id = String::new();
    let mut profile: Option<PathBuf> = None;
    let mut preserve_raw = false;

    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--input" | "-i" if i + 1 < args.len() => {
                input = Some(PathBuf::from(&args[i + 1]));
                i += 2;
            }
            "--output" | "-o" if i + 1 < args.len() => {
                output = Some(PathBuf::from(&args[i + 1]));
                i += 2;
            }
            "--mode" if i + 1 < args.len() => {
                mode = Some(args[i + 1].clone());
                i += 2;
            }
            "--bundle-id" if i + 1 < args.len() => {
                bundle_id = args[i + 1].clone();
                i += 2;
            }
            "--team-id" if i + 1 < args.len() => {
                team_id = args[i + 1].clone();
                i += 2;
            }
            "--profile" if i + 1 < args.len() => {
                profile = Some(PathBuf::from(&args[i + 1]));
                i += 2;
            }
            "--preserve-raw" => {
                preserve_raw = true;
                i += 1;
            }
            other => {
                emit_json_error(&format!("Unknown entitlements-sanitize option: {other}"));
                return 2;
            }
        }
    }

    let (Some(input), Some(output)) = (input, output) else {
        emit_json_error("entitlements-sanitize requires --input <plist> --output <plist>");
        return 2;
    };
    let effective_mode = mode.unwrap_or_else(|| {
        if profile.is_some() {
            "profile".to_string()
        } else {
            "adhoc".to_string()
        }
    });

    match run_entitlements_sanitize(&EntitlementsSanitizeConfig {
        input,
        output,
        mode: effective_mode,
        bundle_id,
        team_id,
        profile,
        preserve_raw,
    }) {
        Ok(rep) => {
            println!("{}", serde_json::to_string(&rep).unwrap());
            0
        }
        Err(e) => {
            emit_json_error(&e);
            1
        }
    }
}

fn cmd_certs_inspect(args: &[String]) -> i32 {
    let mut p12: Option<PathBuf> = None;
    let mut password = String::new();
    let mut password_file: Option<PathBuf> = None;

    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--p12" if i + 1 < args.len() => {
                p12 = Some(PathBuf::from(&args[i + 1]));
                i += 2;
            }
            "--password" if i + 1 < args.len() => {
                password = args[i + 1].clone();
                i += 2;
            }
            "--password-file" if i + 1 < args.len() => {
                password_file = Some(PathBuf::from(&args[i + 1]));
                i += 2;
            }
            other => {
                emit_json_error(&format!("Unknown certs-inspect option: {other}"));
                return 2;
            }
        }
    }

    let Some(p12) = p12 else {
        emit_json_error("certs-inspect requires --p12 <path>");
        return 2;
    };
    if let Some(pf) = password_file {
        match std::fs::read_to_string(&pf) {
            Ok(raw) => {
                password = raw.trim_end_matches(&['\r', '\n'][..]).to_string();
            }
            Err(e) => {
                emit_json_error(&format!("Failed reading --password-file {}: {e}", pf.display()));
                return 1;
            }
        }
    }

    match run_certs_inspect(&CertsInspectConfig { p12, password }) {
        Ok(rep) => {
            println!("{}", serde_json::to_string(&rep).unwrap());
            0
        }
        Err(e) => {
            emit_json_error(&e);
            1
        }
    }
}

fn cmd_fetch_clt_range(args: &[String]) -> i32 {
    let mut url: Option<String> = None;
    let mut output: Option<PathBuf> = None;
    let mut sha256: Option<String> = None;
    let mut range_start: Option<u64> = None;
    let mut range_end: Option<u64> = None;
    let mut extract_prefixes: Vec<String> = Vec::new();
    let mut fallback_full = false;

    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--url" if i + 1 < args.len() => {
                url = Some(args[i + 1].clone());
                i += 2;
            }
            "--output" | "-o" if i + 1 < args.len() => {
                output = Some(PathBuf::from(&args[i + 1]));
                i += 2;
            }
            "--sha256" if i + 1 < args.len() => {
                sha256 = Some(args[i + 1].clone());
                i += 2;
            }
            "--range-start" if i + 1 < args.len() => match args[i + 1].parse::<u64>() {
                Ok(n) => {
                    range_start = Some(n);
                    i += 2;
                }
                Err(_) => {
                    emit_json_error("Invalid --range-start value");
                    return 2;
                }
            },
            "--range-end" if i + 1 < args.len() => match args[i + 1].parse::<u64>() {
                Ok(n) => {
                    range_end = Some(n);
                    i += 2;
                }
                Err(_) => {
                    emit_json_error("Invalid --range-end value");
                    return 2;
                }
            },
            "--extract-prefixes" if i + 1 < args.len() => {
                for p in args[i + 1].split(',') {
                    let t = p.trim();
                    if !t.is_empty() {
                        extract_prefixes.push(t.to_string());
                    }
                }
                i += 2;
            }
            "--fallback-full" => {
                fallback_full = true;
                i += 1;
            }
            other => {
                emit_json_error(&format!("Unknown fetch-clt-range option: {other}"));
                return 2;
            }
        }
    }

    let (Some(url), Some(output)) = (url, output) else {
        emit_json_error("fetch-clt-range requires --url <url> --output <path>");
        return 2;
    };

    match run_fetch_clt_range(&FetchRangeConfig {
        url,
        output,
        sha256,
        range_start,
        range_end,
        extract_prefixes,
        fallback_full,
    }) {
        Ok(rep) => {
            println!("{}", serde_json::to_string(&rep).unwrap());
            0
        }
        Err(e) => {
            emit_json_error(&e);
            1
        }
    }
}

fn cmd_doctor(args: &[String]) -> i32 {
    let mut project_dir = env::current_dir().unwrap_or_else(|_| PathBuf::from("."));
    let mut github_annotations = false;
    let mut _json_flag = false;

    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--project-dir" if i + 1 < args.len() => {
                project_dir = PathBuf::from(&args[i + 1]);
                i += 2;
            }
            "--github-annotations" => {
                github_annotations = true;
                i += 1;
            }
            "--json" => {
                _json_flag = true;
                i += 1;
            }
            other => {
                emit_json_error(&format!("Unknown doctor option: {other}"));
                return 2;
            }
        }
    }

    match run_doctor(&DoctorConfig {
        project_dir,
        github_annotations,
    }) {
        Ok(rep) => {
            if github_annotations {
                for ann in &rep.annotations {
                    println!("{ann}");
                }
            }
            println!("{}", serde_json::to_string(&rep).unwrap());
            if rep.ok { 0 } else { 1 }
        }
        Err(e) => {
            emit_json_error(&e);
            1
        }
    }
}

fn cmd_framework_symlinks(args: &[String]) -> i32 {
    let mut root: Option<PathBuf> = None;
    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--root" | "--input" if i + 1 < args.len() => {
                root = Some(PathBuf::from(&args[i + 1]));
                i += 2;
            }
            other if other.starts_with('-') => {
                emit_json_error(&format!("Unknown framework-symlinks option: {other}"));
                return 2;
            }
            pos => {
                if root.is_none() {
                    root = Some(PathBuf::from(pos));
                }
                i += 1;
            }
        }
    }
    let Some(root) = root else {
        emit_json_error("framework-symlinks requires --root <app_dir>");
        return 2;
    };
    match scan_framework_symlinks(&root) {
        Ok(rep) => {
            println!("{}", serde_json::to_string(&rep).unwrap());
            0
        }
        Err(e) => {
            emit_json_error(&e);
            1
        }
    }
}

fn cmd_zip_pack(args: &[String]) -> i32 {
    let mut input: Option<PathBuf> = None;
    let mut output: Option<PathBuf> = None;
    let mut prefix: Option<String> = None;
    let mut restore_framework_symlinks = false;
    let mut deterministic = true;
    let mut level = 6u32;

    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--input" | "-i" if i + 1 < args.len() => {
                input = Some(PathBuf::from(&args[i + 1]));
                i += 2;
            }
            "--output" | "-o" if i + 1 < args.len() => {
                output = Some(PathBuf::from(&args[i + 1]));
                i += 2;
            }
            "--prefix" if i + 1 < args.len() => {
                prefix = Some(args[i + 1].clone());
                i += 2;
            }
            "--restore-framework-symlinks" => {
                restore_framework_symlinks = true;
                i += 1;
            }
            "--deterministic" => {
                deterministic = true;
                i += 1;
            }
            "--no-deterministic" => {
                deterministic = false;
                i += 1;
            }
            "--level" if i + 1 < args.len() => match args[i + 1].parse::<u32>() {
                Ok(n) if n <= 9 => {
                    level = n;
                    i += 2;
                }
                _ => {
                    emit_json_error("Invalid --level value (expected 0..=9)");
                    return 2;
                }
            },
            other => {
                emit_json_error(&format!("Unknown zip-pack option: {other}"));
                return 2;
            }
        }
    }

    let (Some(input), Some(output)) = (input, output) else {
        emit_json_error("zip-pack requires --input <app_dir> --output <zip_path>");
        return 2;
    };

    match run_zip_pack(&ZipPackConfig {
        input,
        output,
        prefix,
        restore_framework_symlinks,
        deterministic,
        compression_level: level,
    }) {
        Ok(rep) => {
            println!("{}", serde_json::to_string(&rep).unwrap());
            0
        }
        Err(e) => {
            emit_json_error(&e);
            1
        }
    }
}

fn cmd_codesign_adhoc(args: &[String]) -> i32 {
    let mut target_path: Option<PathBuf> = None;
    let mut identifier: Option<String> = None;
    let mut entitlements_xml_file: Option<PathBuf> = None;
    let mut hardened_runtime = false;
    let mut deep = false;
    let mut p12_file: Option<PathBuf> = None;
    let mut p12_password_file: Option<PathBuf> = None;
    let mut p12_password: Option<String> = None;
    let mut cert_sha1: Option<String> = None;

    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--identifier" if i + 1 < args.len() => {
                identifier = Some(args[i + 1].clone());
                i += 2;
            }
            "--entitlements-xml-file" | "--entitlements" if i + 1 < args.len() => {
                entitlements_xml_file = Some(PathBuf::from(&args[i + 1]));
                i += 2;
            }
            "--hardened-runtime" => {
                hardened_runtime = true;
                i += 1;
            }
            "--deep" => {
                deep = true;
                i += 1;
            }
            "--p12-file" if i + 1 < args.len() => {
                p12_file = Some(PathBuf::from(&args[i + 1]));
                i += 2;
            }
            "--p12-password-file" if i + 1 < args.len() => {
                p12_password_file = Some(PathBuf::from(&args[i + 1]));
                i += 2;
            }
            "--p12-password" if i + 1 < args.len() => {
                p12_password = Some(args[i + 1].clone());
                i += 2;
            }
            "--cert-sha1" if i + 1 < args.len() => {
                cert_sha1 = Some(args[i + 1].clone());
                i += 2;
            }
            "--target" if i + 1 < args.len() => {
                target_path = Some(PathBuf::from(&args[i + 1]));
                i += 2;
            }
            s if !s.starts_with('-') && target_path.is_none() => {
                target_path = Some(PathBuf::from(s));
                i += 1;
            }
            other => {
                emit_json_error(&format!("Unknown codesign option: {other}"));
                return 2;
            }
        }
    }

    let Some(target_path) = target_path else {
        emit_json_error(
            "codesign requires <target_path> [--identifier <id>] [--entitlements-xml-file <path>] [--hardened-runtime] [--deep] [--p12-file <path>]",
        );
        return 2;
    };

    configure_threads(None);
    match run_codesign_adhoc(&CodesignAdhocConfig {
        target_path,
        identifier,
        entitlements_xml_file,
        hardened_runtime,
        deep,
        p12_file,
        p12_password_file,
        p12_password,
        cert_sha1,
    }) {
        Ok(rep) => {
            println!("{}", serde_json::to_string(&rep).unwrap());
            0
        }
        Err(e) => {
            if let Some(msg) = e.strip_prefix(PKCS12_FALLBACK_PREFIX) {
                let clean = msg.trim();
                let payload = json!({
                    "ok": false,
                    "fallback": "rcodesign",
                    "error": clean,
                });
                println!("{payload}");
                eprintln!("[apple-cross-core] {clean}");
                1
            } else {
                emit_json_error(&e);
                1
            }
        }
    }
}

fn cmd_asc_jwt(args: &[String]) -> i32 {
    let mut key_id = String::new();
    let mut issuer_id = String::new();
    let mut private_key_file: Option<PathBuf> = None;
    let mut private_key_base64: Option<String> = None;
    let mut audience = DEFAULT_ASC_AUDIENCE.to_string();
    let mut ttl_secs = DEFAULT_ASC_TTL_SECS;

    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--key-id" if i + 1 < args.len() => {
                key_id = args[i + 1].clone();
                i += 2;
            }
            "--issuer-id" if i + 1 < args.len() => {
                issuer_id = args[i + 1].clone();
                i += 2;
            }
            "--private-key-file" if i + 1 < args.len() => {
                private_key_file = Some(PathBuf::from(&args[i + 1]));
                i += 2;
            }
            "--private-key-base64" if i + 1 < args.len() => {
                private_key_base64 = Some(args[i + 1].clone());
                i += 2;
            }
            "--audience" if i + 1 < args.len() => {
                audience = args[i + 1].clone();
                i += 2;
            }
            "--ttl" if i + 1 < args.len() => match args[i + 1].parse::<u64>() {
                Ok(n) if n > 0 => {
                    ttl_secs = n;
                    i += 2;
                }
                _ => {
                    emit_json_error("Invalid --ttl value (expected positive integer seconds)");
                    return 2;
                }
            },
            other => {
                emit_json_error(&format!("Unknown asc-jwt option: {other}"));
                return 2;
            }
        }
    }

    if key_id.trim().is_empty() || issuer_id.trim().is_empty() {
        emit_json_error(
            "asc-jwt requires --key-id <KID> --issuer-id <ISS> (--private-key-file <p8> | --private-key-base64 <b64>)",
        );
        return 2;
    }

    match run_asc_jwt(&AscJwtConfig {
        key_id,
        issuer_id,
        private_key_file,
        private_key_base64,
        audience,
        ttl_secs,
    }) {
        Ok(rep) => {
            println!("{}", serde_json::to_string(&rep).unwrap());
            0
        }
        Err(e) => {
            emit_json_error(&e);
            1
        }
    }
}

#[cfg(any(not(windows), test))]
fn normalize_posix_exit_byte(code: i32) -> u8 {
    if code == 0 {
        0
    } else {
        let low = (code & 0xFF) as u8;
        if low == 0 {
            1
        } else {
            low
        }
    }
}

fn exit_with_code(code: i32) -> ExitCode {
    if code == 0 {
        return ExitCode::SUCCESS;
    }
    #[cfg(windows)]
    {
        std::process::exit(code);
    }
    #[cfg(not(windows))]
    {
        ExitCode::from(normalize_posix_exit_byte(code))
    }
}

fn is_core_cli_stem(stem: &str) -> bool {
    let lower = stem.to_ascii_lowercase();
    if lower == "apple-cross-core" || lower == "apple_cross_core" {
        return true;
    }
    if let Some(suffix) = lower
        .strip_prefix("apple-cross-core-")
        .or_else(|| lower.strip_prefix("apple_cross_core_"))
    {
        let is_driver_alias = suffix.ends_with("clang")
            || suffix.ends_with("clang++")
            || suffix.ends_with("swiftc")
            || suffix.ends_with("ld64")
            || suffix.ends_with("ld64.lld");
        return !suffix.is_empty() && !is_driver_alias;
    }
    false
}

fn main() -> ExitCode {
    let raw_args: Vec<String> = env::args().collect();
    let argv0 = raw_args
        .first()
        .map(|s| s.as_str())
        .unwrap_or("apple-cross-core");
    let (invoked_stem, exe_dir) = resolve_invoked_stem_and_dir(argv0);

    // Native argv[0] multicall dispatch (< 0.3ms overhead)
    if !is_core_cli_stem(&invoked_stem) {
        configure_threads(None);
        let user_args = if raw_args.len() > 1 {
            &raw_args[1..]
        } else {
            &[]
        };
        let code = match run_driver_invocation(&invoked_stem, &exe_dir, None, user_args) {
            Ok(rc) => rc,
            Err(e) => {
                eprintln!("[{invoked_stem}] ERROR: {e}");
                1
            }
        };
        return exit_with_code(code);
    }

    if raw_args.len() < 2 {
        emit_json_error(
            "Missing subcommand (expected version, synth-sdks, driver, macho-align, macho-verify, udzo-compress, cache-gc, entitlements-sanitize, certs-inspect, fetch-clt-range, doctor, framework-symlinks, zip-pack, codesign, codesign-adhoc, or asc-jwt)",
        );
        return ExitCode::from(2);
    }

    let sub = raw_args[1].as_str();
    let rest = &raw_args[2..];
    let rc = match sub {
        "version" | "--version" | "-V" => {
            let info = json!({
                "ok": true,
                "name": "apple-cross-core",
                "version": ENGINE_VERSION,
                "schema_version": SYNTHESIS_SCHEMA_VERSION,
                "subcommands": [
                    "synth-sdks",
                    "driver",
                    "macho-align",
                    "macho-verify",
                    "udzo-compress",
                    "cache-gc",
                    "entitlements-sanitize",
                    "certs-inspect",
                    "fetch-clt-range",
                    "doctor",
                    "framework-symlinks",
                    "zip-pack",
                    "codesign",
                    "codesign-adhoc",
                    "asc-jwt"
                ]
            });
            println!("{info}");
            0
        }
        "--help" | "-h" | "help" => {
            println!(
                "apple-cross-core {ENGINE_VERSION} (schema={SYNTHESIS_SCHEMA_VERSION})\n\
                 Subcommands: version, synth-sdks, driver, macho-align, macho-verify, udzo-compress, cache-gc, entitlements-sanitize, certs-inspect, fetch-clt-range, doctor, framework-symlinks, zip-pack, codesign, codesign-adhoc, asc-jwt"
            );
            0
        }
        "synth-sdks" => cmd_synth_sdks(rest),
        "driver" => {
            configure_threads(None);
            cmd_driver(rest, &exe_dir)
        }
        "macho-align" => {
            configure_threads(None);
            cmd_macho_align(rest)
        }
        "macho-verify" => {
            configure_threads(None);
            cmd_macho_verify(rest)
        }
        "udzo-compress" => cmd_udzo_compress(rest),
        "cache-gc" => {
            configure_threads(None);
            cmd_cache_gc(rest)
        }
        "entitlements-sanitize" => cmd_entitlements_sanitize(rest),
        "certs-inspect" => cmd_certs_inspect(rest),
        "fetch-clt-range" => cmd_fetch_clt_range(rest),
        "doctor" => cmd_doctor(rest),
        "framework-symlinks" => cmd_framework_symlinks(rest),
        "zip-pack" => {
            configure_threads(None);
            cmd_zip_pack(rest)
        }
        "codesign" | "codesign-adhoc" => cmd_codesign_adhoc(rest),
        "asc-jwt" => cmd_asc_jwt(rest),
        other => {
            emit_json_error(&format!("Unknown subcommand: {other}"));
            2
        }
    };

    exit_with_code(rc)
}

#[cfg(test)]
mod tests {
    use super::{is_core_cli_stem, normalize_posix_exit_byte};

    #[test]
    fn exit_code_never_masks_nonzero_to_zero() {
        assert_eq!(normalize_posix_exit_byte(0), 0);
        assert_eq!(normalize_posix_exit_byte(1), 1);
        assert_eq!(normalize_posix_exit_byte(42), 42);
        assert_eq!(normalize_posix_exit_byte(256), 1);
        assert_eq!(normalize_posix_exit_byte(-256), 1);
        assert_eq!(normalize_posix_exit_byte(0x0100_0000), 1);
    }

    #[test]
    fn core_cli_stem_accepts_platform_suffixes_and_rejects_driver_aliases() {
        assert!(is_core_cli_stem("apple-cross-core"));
        assert!(is_core_cli_stem("apple_cross_core"));
        assert!(is_core_cli_stem("apple-cross-core-ios-arm64"));
        assert!(is_core_cli_stem("apple-cross-core-linux-x86_64"));
        assert!(is_core_cli_stem("apple-cross-core-ohos-aarch64"));
        assert!(is_core_cli_stem("apple-cross-core-wasi"));
        assert!(!is_core_cli_stem("apple-cross-core-"));
        assert!(!is_core_cli_stem("apple-cross-core-clang"));
        assert!(!is_core_cli_stem("apple-cross-core-clang++"));
        assert!(!is_core_cli_stem("apple-cross-core-swiftc"));
        assert!(!is_core_cli_stem("apple-cross-core-ld64"));
        assert!(!is_core_cli_stem("apple-cross-core-ld64.lld"));
        assert!(!is_core_cli_stem("ios-arm64-clang"));
        assert!(!is_core_cli_stem("ld64.lld"));
    }
}
