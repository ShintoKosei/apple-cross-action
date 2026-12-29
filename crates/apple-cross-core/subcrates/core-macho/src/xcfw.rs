// SPDX-License-Identifier: Apache-2.0
//! Pure-Rust Apple binary classifier, Universal/Fat static archive thinner,
//! and `.xcframework` `Info.plist` slice resolver.

use std::collections::HashMap;
use std::fs::{self, File};
use std::io::{Read, Seek, SeekFrom, Write};
use std::path::{Path, PathBuf};

const AR_MAGIC: &[u8; 8] = b"!<arch>\n";
const MH_MAGIC_64_LE: [u8; 4] = [0xcf, 0xfa, 0xed, 0xfe];
const MH_MAGIC_64_BE: [u8; 4] = [0xfe, 0xed, 0xfa, 0xcf];
const MH_MAGIC_32_LE: [u8; 4] = [0xce, 0xfa, 0xed, 0xfe];
const MH_MAGIC_32_BE: [u8; 4] = [0xfe, 0xed, 0xfa, 0xce];
const FAT_MAGIC_32_BE: u32 = 0xCAFE_BABE;
const FAT_MAGIC_64_BE: u32 = 0xCAFE_BABF;

pub const CPU_TYPE_ARM64: u32 = 0x0100_000C;
pub const CPU_TYPE_X86_64: u32 = 0x0100_0007;

#[derive(Debug, Clone)]
pub struct ResolvedXcframeworkSlice {
    pub library_id: String,
    pub slice_dir: PathBuf,
    pub library_path: PathBuf,
    pub binary_path: PathBuf,
    pub headers_dir: Option<PathBuf>,
    pub binary_kind: String,
    pub supported_platform: String,
    pub supported_variant: String,
    pub supported_arches: Vec<String>,
}

fn arch_to_cputype(arch: &str) -> Option<u32> {
    match arch.trim().to_ascii_lowercase().as_str() {
        "arm64" | "arm64e" | "aarch64" => Some(CPU_TYPE_ARM64),
        "x86_64" | "x64" | "amd64" => Some(CPU_TYPE_X86_64),
        _ => None,
    }
}

fn parse_fat_slices(fh: &mut File) -> Vec<(u32, u32, u64, u64)> {
    if fh.seek(SeekFrom::Start(0)).is_err() {
        return Vec::new();
    }
    let mut header = [0u8; 8];
    if fh.read_exact(&mut header).is_err() {
        return Vec::new();
    }
    let magic_be = u32::from_be_bytes([header[0], header[1], header[2], header[3]]);
    if magic_be != FAT_MAGIC_32_BE && magic_be != FAT_MAGIC_64_BE {
        return Vec::new();
    }
    let is_64 = magic_be == FAT_MAGIC_64_BE;
    let nfat = u32::from_be_bytes([header[4], header[5], header[6], header[7]]) as usize;
    if nfat == 0 || nfat > 64 {
        return Vec::new();
    }
    let entry_size = if is_64 { 32 } else { 20 };
    let mut raw = vec![0u8; entry_size * nfat];
    if fh.read_exact(&mut raw).is_err() {
        return Vec::new();
    }
    let mut slices = Vec::with_capacity(nfat);
    for idx in 0..nfat {
        let b = idx * entry_size;
        let cputype = u32::from_be_bytes(raw[b..b + 4].try_into().unwrap());
        let cpusubtype = u32::from_be_bytes(raw[b + 4..b + 8].try_into().unwrap());
        let (offset, size) = if is_64 {
            (
                u64::from_be_bytes(raw[b + 8..b + 16].try_into().unwrap()),
                u64::from_be_bytes(raw[b + 16..b + 24].try_into().unwrap()),
            )
        } else {
            (
                u32::from_be_bytes(raw[b + 8..b + 12].try_into().unwrap()) as u64,
                u32::from_be_bytes(raw[b + 12..b + 16].try_into().unwrap()) as u64,
            )
        };
        slices.push((cputype, cpusubtype, offset, size));
    }
    slices
}

fn classify_header_bytes(header: &[u8]) -> &'static str {
    if header.len() >= 8 && &header[..8] == AR_MAGIC {
        return "static";
    }
    if header.len() >= 16 {
        let m: [u8; 4] = header[..4].try_into().unwrap();
        let filetype = if m == MH_MAGIC_64_LE || m == MH_MAGIC_32_LE {
            Some(u32::from_le_bytes(header[12..16].try_into().unwrap()))
        } else if m == MH_MAGIC_64_BE || m == MH_MAGIC_32_BE {
            Some(u32::from_be_bytes(header[12..16].try_into().unwrap()))
        } else {
            None
        };
        if let Some(ft) = filetype {
            return match ft {
                1 => "static",
                2 => "executable",
                6 => "dylib",
                8 => "bundle",
                _ => "unknown",
            };
        }
    }
    "unknown"
}

pub fn is_fat_apple_binary(path: &Path) -> bool {
    if !path.is_file() {
        return false;
    }
    let Ok(mut fh) = File::open(path) else {
        return false;
    };
    !parse_fat_slices(&mut fh).is_empty()
}

pub fn classify_apple_binary(path: &Path) -> &'static str {
    if !path.is_file() {
        return "unknown";
    }
    let Ok(mut fh) = File::open(path) else {
        return "unknown";
    };
    let mut head = [0u8; 32];
    let n = fh.read(&mut head).unwrap_or(0);
    let direct = classify_header_bytes(&head[..n]);
    if direct != "unknown" {
        return direct;
    }
    let slices = parse_fat_slices(&mut fh);
    for (_, _, offset, _) in slices {
        if fh.seek(SeekFrom::Start(offset)).is_ok() {
            let mut inner = [0u8; 32];
            let m = fh.read(&mut inner).unwrap_or(0);
            let k = classify_header_bytes(&inner[..m]);
            if k != "unknown" {
                return k;
            }
        }
    }
    "unknown"
}

pub fn extract_thin_archive_slice(
    fat_path: &Path,
    target_arch: &str,
    dest_path: &Path,
) -> Result<PathBuf, String> {
    let arch_key = target_arch.trim().to_ascii_lowercase();
    let want_cpu = arch_to_cputype(&arch_key).ok_or_else(|| {
        format!("Unsupported target architecture for fat slice extraction: {target_arch:?}")
    })?;

    let mut fh = File::open(fat_path)
        .map_err(|e| format!("Failed to open fat binary {}: {e}", fat_path.display()))?;
    let slices = parse_fat_slices(&mut fh);
    if slices.is_empty() {
        return Err(format!(
            "Not a fat universal Apple binary/archive: {}",
            fat_path.display()
        ));
    }

    let mut chosen: Option<(u64, u64)> = None;
    for (cputype, cpusubtype, offset, size) in slices {
        if cputype == want_cpu {
            if arch_key == "arm64" && (cpusubtype & 0xFF) != 0 && chosen.is_some() {
                continue;
            }
            chosen = Some((offset, size));
            if arch_key != "arm64" || (cpusubtype & 0xFF) == 0 {
                break;
            }
        }
    }

    let (offset, size) = chosen.ok_or_else(|| {
        format!(
            "Fat binary {} does not contain slice for arch {target_arch:?}",
            fat_path.display()
        )
    })?;

    fh.seek(SeekFrom::Start(offset))
        .map_err(|e| format!("Seek failed on {}: {e}", fat_path.display()))?;
    if let Some(parent) = dest_path.parent() {
        fs::create_dir_all(parent)
            .map_err(|e| format!("Failed creating {}: {e}", parent.display()))?;
    }
    let mut out = File::create(dest_path)
        .map_err(|e| format!("Failed creating {}: {e}", dest_path.display()))?;
    let mut remaining = size;
    let mut buf = vec![0u8; 256 * 1024];
    while remaining > 0 {
        let want = (remaining as usize).min(buf.len());
        let read_n = fh
            .read(&mut buf[..want])
            .map_err(|e| format!("Read error on {}: {e}", fat_path.display()))?;
        if read_n == 0 {
            return Err(format!(
                "Truncated fat slice in {} at offset {offset}",
                fat_path.display()
            ));
        }
        out.write_all(&buf[..read_n])
            .map_err(|e| format!("Write error on {}: {e}", dest_path.display()))?;
        remaining -= read_n as u64;
    }
    Ok(dest_path.to_path_buf())
}

fn xml_unescape(s: &str) -> String {
    s.replace("&amp;", "&")
        .replace("&lt;", "<")
        .replace("&gt;", ">")
        .replace("&quot;", "\"")
        .replace("&apos;", "'")
}

#[derive(Debug, Clone)]
enum PlistVal {
    Str(String),
    Array(Vec<PlistVal>),
    Dict(HashMap<String, PlistVal>),
}

/// Minimal pure-Rust XML `<plist>` parser supporting `<dict>`, `<array>`, `<key>`, `<string>`, `<true/>`, `<false/>`.
fn parse_xml_plist(xml: &str) -> Result<PlistVal, String> {
    let bytes = xml.as_bytes();
    let mut pos = 0usize;

    fn skip_ws_and_decl(s: &str, pos: &mut usize) {
        let b = s.as_bytes();
        loop {
            while *pos < b.len() && b[*pos].is_ascii_whitespace() {
                *pos += 1;
            }
            if s[*pos..].starts_with("<!--") {
                if let Some(end) = s[*pos + 4..].find("-->") {
                    *pos += 4 + end + 3;
                    continue;
                
                }
            }
            if s[*pos..].starts_with("<?") || s[*pos..].starts_with("<!") {
                if let Some(end) = s[*pos..].find('>') {
                    *pos += end + 1;
                    continue;
                
                }
            }
            break;
        }
    }

    fn read_tag<'a>(s: &'a str, pos: &mut usize) -> Option<&'a str> {
        skip_ws_and_decl(s, pos);
        if !s[*pos..].starts_with('<') {
            return None;
        }
        let end = s[*pos..].find('>')?;
        let tag = &s[*pos + 1..*pos + end];
        *pos += end + 1;
        Some(tag.trim())
    }

    fn read_text_until_close(s: &str, pos: &mut usize, close_tag: &str) -> Result<String, String> {
        let needle = format!("</{close_tag}>");
        let rel = s[*pos..]
            .find(&needle)
            .ok_or_else(|| format!("Missing closing tag {needle}"))?;
        let raw = &s[*pos..*pos + rel];
        *pos += rel + needle.len();
        Ok(xml_unescape(raw))
    }

    fn parse_val(s: &str, pos: &mut usize) -> Result<PlistVal, String> {
        let tag = read_tag(s, pos).ok_or_else(|| "Unexpected EOF in XML plist".to_string())?;
        let tag_name = tag.split_whitespace().next().unwrap_or("");
        match tag_name {
            "string" => {
                if tag.ends_with('/') {
                    Ok(PlistVal::Str(String::new()))
                } else {
                    Ok(PlistVal::Str(read_text_until_close(s, pos, "string")?))
                }
            }
            "integer" | "real" | "data" | "date" => {
                if tag.ends_with('/') {
                    Ok(PlistVal::Str(String::new()))
                } else {
                    Ok(PlistVal::Str(read_text_until_close(s, pos, tag_name)?))
                }
            }
            "true/" | "true" => Ok(PlistVal::Str("true".to_string())),
            "false/" | "false" => Ok(PlistVal::Str("false".to_string())),
            "array/" => Ok(PlistVal::Array(Vec::new())),
            "array" => {
                let mut items = Vec::new();
                loop {
                    skip_ws_and_decl(s, pos);
                    if s[*pos..].starts_with("</array>") {
                        *pos += "</array>".len();
                        break;
                    }
                    items.push(parse_val(s, pos)?);
                }
                Ok(PlistVal::Array(items))
            }
            "dict/" => Ok(PlistVal::Dict(HashMap::new())),
            "dict" => {
                let mut map = HashMap::new();
                loop {
                    skip_ws_and_decl(s, pos);
                    if s[*pos..].starts_with("</dict>") {
                        *pos += "</dict>".len();
                        break;
                    }
                    let ktag = read_tag(s, pos)
                        .ok_or_else(|| "Expected <key> inside <dict>".to_string())?;
                    if ktag != "key" {
                        return Err(format!("Expected <key>, got <{ktag}>"));
                    }
                    let key = read_text_until_close(s, pos, "key")?;
                    let val = parse_val(s, pos)?;
                    map.insert(key, val);
                }
                Ok(PlistVal::Dict(map))
            }
            other => Err(format!("Unsupported XML plist tag <{other}>")),
        }
    }

    // Advance past <plist ...>
    while pos < bytes.len() {
        let Some(tag) = read_tag(xml, &mut pos) else {
            break;
        };
        if tag.starts_with("plist") {
            return parse_val(xml, &mut pos);
        }
    }
    Err("Missing <plist> root element".to_string())
}

pub fn resolve_xcframework_slice(
    xcfw_path: &Path,
    platform: &str,
    arch: &str,
    mut simulator: bool,
) -> Result<ResolvedXcframeworkSlice, String> {
    let info_plist = xcfw_path.join("Info.plist");
    if !info_plist.is_file() {
        return Err(format!(
            "Invalid .xcframework (missing Info.plist): {}",
            xcfw_path.display()
        ));
    }
    let raw = fs::read_to_string(&info_plist)
        .map_err(|e| format!("Failed reading {}: {e}", info_plist.display()))?;
    let root = parse_xml_plist(&raw)?;
    let PlistVal::Dict(root_map) = root else {
        return Err(format!(
            "Invalid .xcframework Info.plist root: {}",
            xcfw_path.display()
        ));
    };
    let Some(PlistVal::Array(libs)) = root_map.get("AvailableLibraries") else {
        return Err(format!(
            "Invalid .xcframework (empty AvailableLibraries): {}",
            xcfw_path.display()
        ));
    };

    let mut want_plat = platform.trim().to_ascii_lowercase();
    let mut want_catalyst = false;
    match want_plat.as_str() {
        "maccatalyst" | "ios-maccatalyst" | "catalyst" => {
            want_plat = "ios".to_string();
            want_catalyst = true;
        }
        "iphoneos" | "iphonesimulator" | "ios-simulator" => {
            if want_plat.contains("sim") {
                simulator = true;
            }
            want_plat = "ios".to_string();
        }
        "appletvos" | "appletvsimulator" | "tvos-simulator" => {
            if want_plat.contains("sim") {
                simulator = true;
            }
            want_plat = "tvos".to_string();
        }
        "watchsimulator" | "watchos-simulator" => {
            simulator = true;
            want_plat = "watchos".to_string();
        }
        "visionos" | "xros" | "xrsimulator" | "visionos-simulator" => {
            if want_plat.contains("sim") {
                simulator = true;
            }
            want_plat = "xros".to_string();
        }
        _ => {}
    }

    let want_arch = match arch.trim().to_ascii_lowercase().as_str() {
        "aarch64" => "arm64".to_string(),
        "x64" | "amd64" => "x86_64".to_string(),
        other => other.to_string(),
    };
    let want_var = if want_catalyst {
        "maccatalyst"
    } else if simulator {
        "simulator"
    } else {
        ""
    };

    let get_str = |m: &HashMap<String, PlistVal>, k: &str| -> String {
        match m.get(k) {
            Some(PlistVal::Str(s)) => s.trim().to_string(),
            _ => String::new(),
        }
    };

    for entry in libs {
        let PlistVal::Dict(m) = entry else { continue };
        let sup_plat = get_str(m, "SupportedPlatform").to_ascii_lowercase();
        let sup_var = get_str(m, "SupportedPlatformVariant").to_ascii_lowercase();
        let sup_arches: Vec<String> = match m.get("SupportedArchitectures") {
            Some(PlistVal::Array(arr)) => arr
                .iter()
                .filter_map(|v| match v {
                    PlistVal::Str(s) => Some(s.trim().to_ascii_lowercase()),
                    _ => None,
                })
                .collect(),
            _ => Vec::new(),
        };

        if sup_plat != want_plat || sup_var != want_var || !sup_arches.iter().any(|a| a == &want_arch)
        {
            continue;
        }

        let lib_id = get_str(m, "LibraryIdentifier");
        let lib_path_str = get_str(m, "LibraryPath");
        if lib_id.is_empty() || lib_path_str.is_empty() {
            continue;
        }
        let slice_dir = xcfw_path.join(&lib_id);
        let library_path = slice_dir.join(&lib_path_str);
        let bin_rel = get_str(m, "BinaryPath");
        let binary_path = if !bin_rel.is_empty() {
            slice_dir.join(bin_rel)
        } else if library_path
            .extension()
            .and_then(|s| s.to_str())
            .is_some_and(|e| e.eq_ignore_ascii_case("framework"))
        {
            let stem = library_path
                .file_stem()
                .and_then(|s| s.to_str())
                .unwrap_or("");
            library_path.join(stem)
        } else {
            library_path.clone()
        };

        let hdr_rel = get_str(m, "HeadersPath");
        let mut headers_dir = if !hdr_rel.is_empty() {
            Some(slice_dir.join(hdr_rel))
        } else {
            None
        };
        if headers_dir.is_none()
            && library_path
                .extension()
                .and_then(|s| s.to_str())
                .is_some_and(|e| e.eq_ignore_ascii_case("framework"))
        {
            let cand = library_path.join("Headers");
            if cand.is_dir() {
                headers_dir = Some(cand);
            }
        }

        let binary_kind = classify_apple_binary(&binary_path).to_string();
        return Ok(ResolvedXcframeworkSlice {
            library_id: lib_id,
            slice_dir,
            library_path,
            binary_path,
            headers_dir,
            binary_kind,
            supported_platform: sup_plat,
            supported_variant: sup_var,
            supported_arches: sup_arches,
        });
    }

    Err(format!(
        "No matching slice in {} for platform={want_plat:?}, simulator={simulator}, arch={want_arch:?}",
        xcfw_path.display()
    ))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn resolves_xcframework_slice_and_thins_fat_archive() {
        let tmp = std::env::temp_dir().join(format!(
            "apple-cross-xcfw-test-{}",
            crate::constants::safe_process_id()
        ));
        let _ = fs::remove_dir_all(&tmp);
        let xcfw = tmp.join("Demo.xcframework");
        let slice = xcfw.join("ios-arm64");
        fs::create_dir_all(&slice).unwrap();

        // Build a 2-slice fat archive (x86_64 + arm64)
        let x64_ar = b"!<arch>\nx64slice".to_vec();
        let arm_ar = b"!<arch>\narm64slice".to_vec();
        let mut fat = Vec::new();
        fat.extend_from_slice(&FAT_MAGIC_32_BE.to_be_bytes());
        fat.extend_from_slice(&2u32.to_be_bytes());
        let off1 = 48u32;
        let off2 = 48 + x64_ar.len() as u32;
        fat.extend_from_slice(&CPU_TYPE_X86_64.to_be_bytes());
        fat.extend_from_slice(&3u32.to_be_bytes());
        fat.extend_from_slice(&off1.to_be_bytes());
        fat.extend_from_slice(&(x64_ar.len() as u32).to_be_bytes());
        fat.extend_from_slice(&3u32.to_be_bytes());
        fat.extend_from_slice(&CPU_TYPE_ARM64.to_be_bytes());
        fat.extend_from_slice(&0u32.to_be_bytes());
        fat.extend_from_slice(&off2.to_be_bytes());
        fat.extend_from_slice(&(arm_ar.len() as u32).to_be_bytes());
        fat.extend_from_slice(&3u32.to_be_bytes());
        fat.extend_from_slice(&x64_ar);
        fat.extend_from_slice(&arm_ar);

        let fat_path = slice.join("libDemo.a");
        fs::write(&fat_path, &fat).unwrap();

        let plist = r#"<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0">
<dict>
  <key>AvailableLibraries</key>
  <array>
    <dict>
      <key>LibraryIdentifier</key><string>ios-arm64</string>
      <key>LibraryPath</key><string>libDemo.a</string>
      <key>SupportedArchitectures</key><array><string>arm64</string></array>
      <key>SupportedPlatform</key><string>ios</string>
    </dict>
  </array>
  <key>CFBundlePackageType</key><string>XFWK</string>
</dict>
</plist>
"#;
        fs::write(xcfw.join("Info.plist"), plist).unwrap();

        let resolved = resolve_xcframework_slice(&xcfw, "ios", "arm64", false).unwrap();
        assert_eq!(resolved.binary_kind, "static");
        assert!(is_fat_apple_binary(&resolved.binary_path));

        let thin_dst = tmp.join("thin_arm64.a");
        extract_thin_archive_slice(&resolved.binary_path, "arm64", &thin_dst).unwrap();
        assert_eq!(fs::read(&thin_dst).unwrap(), arm_ar);

        let _ = fs::remove_dir_all(&tmp);
    }
}
