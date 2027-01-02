// SPDX-License-Identifier: Apache-2.0
//! **Pure-Rust iOS Native-Assets Mach-O `.framework` Rewriter & `package_config.json` Hook Planner (`F53`/`F70`)**.
//!
//! Provides binary-exact Mach-O 64 `MH_DYLIB` `LC_ID_DYLIB` (`0x0000000D`) install-name rewriting
//! (`@rpath/<fw>.framework/<fw>`) with 8-byte load-command sizing (`Formal/HooksUriAndMachoAlign.lean`
//! `lc_id_dylib_cmdsize_aligned8_and_bounded`) and header-pad overflow protection, paired with a
//! `package_config.json` native-hook topological discovery engine for Flutter iOS builds.

use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;

pub const MH_MAGIC_64_LE: u32 = 0xFEED_FACF;
pub const MH_DYLIB_FILETYPE: u32 = 0x0000_0006;
pub const LC_SEGMENT_64_CMD: u32 = 0x0000_0019;
pub const LC_ID_DYLIB_CMD: u32 = 0x0000_000D;

#[inline]
pub const fn align_up_8(x: usize) -> usize {
    (x + 7) & !7
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct DylibIdRewriteReport {
    pub previous_install_name: Option<String>,
    pub new_install_name: String,
    pub new_cmdsize: usize,
    pub sizeofcmds_after: usize,
    pub first_section_offset: usize,
}

/// Rewrite (or insert) `LC_ID_DYLIB` inside an `arm64-apple-ios` 64-bit Mach-O `.dylib` byte buffer in place,
/// verifying that `32 + sizeofcmds_after <= first_section_offset` so section data is never corrupted!
pub fn rewrite_macho64_dylib_install_name(
    macho: &mut [u8],
    new_install_name: &str,
) -> Result<DylibIdRewriteReport, String> {
    if macho.len() < 32 {
        return Err("Mach-O buffer < 32-byte mach_header_64".to_string());
    }
    let magic = u32::from_le_bytes(macho[0..4].try_into().unwrap());
    if magic != MH_MAGIC_64_LE {
        return Err(format!("Expected 64-bit LE Mach-O 0xFEEDFACF, got 0x{magic:08X}"));
    }
    let ncmds = u32::from_le_bytes(macho[16..20].try_into().unwrap()) as usize;
    let sizeofcmds = u32::from_le_bytes(macho[20..24].try_into().unwrap()) as usize;
    if 32usize.saturating_add(sizeofcmds) > macho.len() {
        return Err("Mach-O load commands exceed file size".to_string());
    }

    let mut first_sect_off = macho.len();
    let mut id_cmd_range: Option<(usize, usize)> = None;
    let mut id_fields = (24u32, 2u32, 0x0001_0000u32, 0x0001_0000u32);
    let mut prev_name: Option<String> = None;

    let mut cur = 32usize;
    for _ in 0..ncmds {
        if cur + 8 > 32 + sizeofcmds {
            return Err("Truncated load command header".to_string());
        }
        let cmd = u32::from_le_bytes(macho[cur..cur + 4].try_into().unwrap());
        let cmdsize = u32::from_le_bytes(macho[cur + 4..cur + 8].try_into().unwrap()) as usize;
        if cmdsize < 8 || cur + cmdsize > 32 + sizeofcmds {
            return Err(format!("Invalid load command size {cmdsize} at offset {cur}"));
        }
        if cmd == LC_SEGMENT_64_CMD && cmdsize >= 72 {
            let nsects = u32::from_le_bytes(macho[cur + 64..cur + 68].try_into().unwrap()) as usize;
            for s_idx in 0..nsects {
                let s_off = cur + 72 + s_idx * 80;
                if s_off + 80 <= cur + cmdsize {
                    let sect_size = u64::from_le_bytes(macho[s_off + 40..s_off + 48].try_into().unwrap());
                    let file_off = u32::from_le_bytes(macho[s_off + 48..s_off + 52].try_into().unwrap()) as usize;
                    if sect_size > 0 && file_off > 0 && file_off < first_sect_off {
                        first_sect_off = file_off;
                    }
                }
            }
        } else if cmd == LC_ID_DYLIB_CMD && cmdsize >= 24 && id_cmd_range.is_none() {
            let str_off = u32::from_le_bytes(macho[cur + 8..cur + 12].try_into().unwrap()) as usize;
            let ts = u32::from_le_bytes(macho[cur + 12..cur + 16].try_into().unwrap());
            let cur_v = u32::from_le_bytes(macho[cur + 16..cur + 20].try_into().unwrap());
            let compat_v = u32::from_le_bytes(macho[cur + 20..cur + 24].try_into().unwrap());
            id_fields = (24, ts, cur_v, compat_v);
            if str_off < cmdsize {
                let raw_s = &macho[cur + str_off..cur + cmdsize];
                let nul = raw_s.iter().position(|&b| b == 0).unwrap_or(raw_s.len());
                prev_name = Some(String::from_utf8_lossy(&raw_s[..nul]).into_owned());
            }
            id_cmd_range = Some((cur, cmdsize));
        }
        cur += cmdsize;
    }

    let name_bytes = new_install_name.as_bytes();
    let new_cmdsize = align_up_8(24 + name_bytes.len() + 1);
    let mut new_cmd_buf = vec![0u8; new_cmdsize];
    new_cmd_buf[0..4].copy_from_slice(&LC_ID_DYLIB_CMD.to_le_bytes());
    new_cmd_buf[4..8].copy_from_slice(&(new_cmdsize as u32).to_le_bytes());
    new_cmd_buf[8..12].copy_from_slice(&id_fields.0.to_le_bytes());
    new_cmd_buf[12..16].copy_from_slice(&id_fields.1.to_le_bytes());
    new_cmd_buf[16..20].copy_from_slice(&id_fields.2.to_le_bytes());
    new_cmd_buf[20..24].copy_from_slice(&id_fields.3.to_le_bytes());
    new_cmd_buf[24..24 + name_bytes.len()].copy_from_slice(name_bytes);

    let (new_ncmds, new_sizeofcmds) = if let Some((id_off, old_sz)) = id_cmd_range {
        let updated_sizeof = (sizeofcmds - old_sz) + new_cmdsize;
        if 32 + updated_sizeof > first_sect_off {
            return Err(format!(
                "Insufficient Mach-O headerpad for LC_ID_DYLIB rewrite: need {} B, first section at {} B",
                32 + updated_sizeof,
                first_sect_off
            ));
        }
        let tail_start = id_off + old_sz;
        let tail_end = 32 + sizeofcmds;
        let tail = macho[tail_start..tail_end].to_vec();
        // Zero existing load-command tail region before writing shifted commands
        let clear_end = (32 + sizeofcmds).max(32 + updated_sizeof);
        for b in &mut macho[id_off..clear_end] {
            *b = 0;
        }
        macho[id_off..id_off + new_cmdsize].copy_from_slice(&new_cmd_buf);
        macho[id_off + new_cmdsize..id_off + new_cmdsize + tail.len()].copy_from_slice(&tail);
        (ncmds, updated_sizeof)
    } else {
        let updated_sizeof = sizeofcmds + new_cmdsize;
        if 32 + updated_sizeof > first_sect_off {
            return Err(format!(
                "Insufficient Mach-O headerpad to append LC_ID_DYLIB: need {} B, first section at {} B",
                32 + updated_sizeof,
                first_sect_off
            ));
        }
        let append_off = 32 + sizeofcmds;
        macho[append_off..append_off + new_cmdsize].copy_from_slice(&new_cmd_buf);
        (ncmds + 1, updated_sizeof)
    };

    macho[16..20].copy_from_slice(&(new_ncmds as u32).to_le_bytes());
    macho[20..24].copy_from_slice(&(new_sizeofcmds as u32).to_le_bytes());

    Ok(DylibIdRewriteReport {
        previous_install_name: prev_name,
        new_install_name: new_install_name.to_string(),
        new_cmdsize,
        sizeofcmds_after: new_sizeofcmds,
        first_section_offset: first_sect_off,
    })
}

/// Render an Apple iOS embedded `.framework/Info.plist` XML document (`CFBundlePackageType = FMWK`).
pub fn render_ios_framework_info_plist_xml(
    framework_name: &str,
    bundle_id: &str,
    short_version: &str,
    min_ios_version: &str,
) -> String {
    let clean_bid = bundle_id.replace('_', "-");
    format!(
        "<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n\
         <!DOCTYPE plist PUBLIC \"-//Apple//DTD PLIST 1.0//EN\" \"http://www.apple.com/DTDs/PropertyList-1.0.dtd\">\n\
         <plist version=\"1.0\">\n\
         <dict>\n\
         \t<key>CFBundleDevelopmentRegion</key>\n\
         \t<string>en</string>\n\
         \t<key>CFBundleExecutable</key>\n\
         \t<string>{framework_name}</string>\n\
         \t<key>CFBundleIdentifier</key>\n\
         \t<string>{clean_bid}</string>\n\
         \t<key>CFBundleInfoDictionaryVersion</key>\n\
         \t<string>6.0</string>\n\
         \t<key>CFBundleName</key>\n\
         \t<string>{framework_name}</string>\n\
         \t<key>CFBundlePackageType</key>\n\
         \t<string>FMWK</string>\n\
         \t<key>CFBundleShortVersionString</key>\n\
         \t<string>{short_version}</string>\n\
         \t<key>CFBundleSupportedPlatforms</key>\n\
         \t<array>\n\
         \t\t<string>iPhoneOS</string>\n\
         \t</array>\n\
         \t<key>CFBundleVersion</key>\n\
         \t<string>1</string>\n\
         \t<key>MinimumOSVersion</key>\n\
         \t<string>{min_ios_version}</string>\n\
         \t<key>UIDeviceFamily</key>\n\
         \t<array>\n\
         \t\t<integer>1</integer>\n\
         \t\t<integer>2</integer>\n\
         \t</array>\n\
         </dict>\n\
         </plist>\n"
    )
}

/// Deterministically order discovered Dart hook packages (`dependencies` before root package).
pub fn order_dart_hook_packages(
    root_package_name: &str,
    discovered: &BTreeMap<String, String>,
) -> Vec<(String, String)> {
    let mut deps: Vec<(String, String)> = discovered
        .iter()
        .filter(|(k, _)| k.as_str() != root_package_name)
        .map(|(k, v)| (k.clone(), v.clone()))
        .collect();
    deps.sort_by(|a, b| a.0.cmp(&b.0));
    if let Some(root_dir) = discovered.get(root_package_name) {
        deps.push((root_package_name.to_string(), root_dir.clone()));
    }
    deps
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn macho64_lc_id_dylib_rewrites_in_place_and_preserves_trailing_commands() {
        // Build a minimal 512-byte Mach-O 64 MH_DYLIB with an initial short LC_ID_DYLIB + trailing LC_UUID (0x1B)
        let mut buf = vec![0u8; 512];
        buf[0..4].copy_from_slice(&MH_MAGIC_64_LE.to_le_bytes());
        buf[4..8].copy_from_slice(&0x0100_000Cu32.to_le_bytes()); // CPU_TYPE_ARM64
        buf[12..16].copy_from_slice(&MH_DYLIB_FILETYPE.to_le_bytes());
        buf[16..20].copy_from_slice(&2u32.to_le_bytes()); // ncmds = 2
        // Cmd 1: LC_ID_DYLIB ("liba.dylib\0" -> 24 + 11 = 35 -> 40 bytes)
        let old_id = b"liba.dylib\0";
        buf[32..36].copy_from_slice(&LC_ID_DYLIB_CMD.to_le_bytes());
        buf[36..40].copy_from_slice(&40u32.to_le_bytes());
        buf[40..44].copy_from_slice(&24u32.to_le_bytes());
        buf[56..56 + old_id.len()].copy_from_slice(old_id);
        // Cmd 2 at offset 72: LC_UUID (cmd=0x1B, cmdsize=24)
        buf[72..76].copy_from_slice(&0x1Bu32.to_le_bytes());
        buf[76..80].copy_from_slice(&24u32.to_le_bytes());
        buf[80..96].copy_from_slice(&[0xAA; 16]);
        buf[20..24].copy_from_slice(&64u32.to_le_bytes()); // sizeofcmds = 40 + 24 = 64

        let rep = rewrite_macho64_dylib_install_name(&mut buf, "@rpath/objective_c.framework/objective_c")
            .expect("LC_ID_DYLIB rewrite must succeed");
        assert_eq!(rep.previous_install_name.as_deref(), Some("liba.dylib"));
        assert_eq!(rep.new_cmdsize % 8, 0);
        // Trailing LC_UUID must still be intact right after `32 + rep.new_cmdsize`!
        let uuid_off = 32 + rep.new_cmdsize;
        assert_eq!(u32::from_le_bytes(buf[uuid_off..uuid_off + 4].try_into().unwrap()), 0x1B);
        assert_eq!(&buf[uuid_off + 8..uuid_off + 24], &[0xAA; 16]);
    }
}
