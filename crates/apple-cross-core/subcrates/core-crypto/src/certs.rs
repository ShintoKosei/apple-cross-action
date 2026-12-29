// SPDX-License-Identifier: Apache-2.0
//! Multi-identity PKCS#12 & X.509 Certificate Inspector (`apple-cross-core certs-inspect`).
//!
//! Computes exact 40-character uppercase SHA-1 DER thumbprints, canonical Subject,
//! CN, Team ID (`OU`), ISO-8601 UTC `not_after`, and `has_private_key` in pure Rust
//! (ASN.1 DER X.509 parser + RFC 3174 SHA-1, zero C build dependencies).
//! For encrypted `.p12`/`.pfx` containers (both modern AES-256-CBC/PBES2 and legacy
//! RC2-40-CBC/3DES Keychain exports), invokes system `openssl pkcs12` (auto-retrying
//! `-legacy` on OpenSSL 3.x, password piped strictly via stdin) with Windows `.NET`
//! `X509Certificate2Collection` fallback when `openssl` is unavailable.

use serde::Serialize;
use std::collections::HashSet;
use std::env;
use std::fs;
use std::io::Write;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::Instant;

#[derive(Debug, Clone, Serialize, PartialEq, Eq)]
pub struct CertIdentity {
    pub sha1: String,
    pub subject: String,
    pub cn: String,
    pub team_id: String,
    pub not_after: String,
    pub has_private_key: bool,
}

#[derive(Debug, Serialize)]
pub struct CertsInspectReport {
    pub ok: bool,
    pub p12: String,
    pub identities: Vec<CertIdentity>,
    pub count: usize,
    pub backend: String,
    pub elapsed_ms: f64,
}

#[derive(Debug, Clone)]
pub struct CertsInspectConfig {
    pub p12: PathBuf,
    pub password: String,
}

/// Pure-Rust RFC 3174 SHA-1 returning raw 20-byte digest.
pub fn sha1_digest(data: &[u8]) -> [u8; 20] {
    let mut h0: u32 = 0x6745_2301;
    let mut h1: u32 = 0xEFCD_AB89;
    let mut h2: u32 = 0x98BA_DCFE;
    let mut h3: u32 = 0x1032_5476;
    let mut h4: u32 = 0xC3D2_E1F0;

    let bit_len = (data.len() as u64).wrapping_mul(8);
    let mut msg = Vec::with_capacity(data.len() + 72);
    msg.extend_from_slice(data);
    msg.push(0x80);
    while (msg.len() % 64) != 56 {
        msg.push(0);
    }
    msg.extend_from_slice(&bit_len.to_be_bytes());

    for chunk in msg.chunks_exact(64) {
        let mut w = [0u32; 80];
        for i in 0..16 {
            w[i] = u32::from_be_bytes([
                chunk[i * 4],
                chunk[i * 4 + 1],
                chunk[i * 4 + 2],
                chunk[i * 4 + 3],
            ]);
        }
        for i in 16..80 {
            w[i] = (w[i - 3] ^ w[i - 8] ^ w[i - 14] ^ w[i - 16]).rotate_left(1);
        }

        let mut a = h0;
        let mut b = h1;
        let mut c = h2;
        let mut d = h3;
        let mut e = h4;

        for (i, &wi) in w.iter().enumerate() {
            let (f, k) = match i {
                0..=19 => ((b & c) | ((!b) & d), 0x5A82_7999u32),
                20..=39 => (b ^ c ^ d, 0x6ED9_EBA1u32),
                40..=59 => ((b & c) | (b & d) | (c & d), 0x8F1B_BCDC),
                _ => (b ^ c ^ d, 0xCA62_C1D6u32),
            };
            let temp = a
                .rotate_left(5)
                .wrapping_add(f)
                .wrapping_add(e)
                .wrapping_add(k)
                .wrapping_add(wi);
            e = d;
            d = c;
            c = b.rotate_left(30);
            b = a;
            a = temp;
        }

        h0 = h0.wrapping_add(a);
        h1 = h1.wrapping_add(b);
        h2 = h2.wrapping_add(c);
        h3 = h3.wrapping_add(d);
        h4 = h4.wrapping_add(e);
    }

    let mut out = [0u8; 20];
    out[0..4].copy_from_slice(&h0.to_be_bytes());
    out[4..8].copy_from_slice(&h1.to_be_bytes());
    out[8..12].copy_from_slice(&h2.to_be_bytes());
    out[12..16].copy_from_slice(&h3.to_be_bytes());
    out[16..20].copy_from_slice(&h4.to_be_bytes());
    out
}

/// Pure-Rust RFC 3174 SHA-1 returning 40-char uppercase hex thumbprint.
pub fn sha1_hex_upper(data: &[u8]) -> String {
    let digest = sha1_digest(data);
    let mut s = String::with_capacity(40);
    for b in digest {
        use std::fmt::Write as _;
        let _ = write!(&mut s, "{b:02X}");
    }
    s
}

fn read_der_tlv<'a>(buf: &'a [u8], pos: &mut usize) -> Result<(u8, &'a [u8]), String> {
    if *pos >= buf.len() {
        return Err("Truncated ASN.1 DER element".to_string());
    }
    let tag = buf[*pos];
    *pos += 1;
    if *pos >= buf.len() {
        return Err("Truncated ASN.1 DER length".to_string());
    }
    let first_len = buf[*pos];
    *pos += 1;
    let len = if (first_len & 0x80) == 0 {
        first_len as usize
    } else {
        let count = (first_len & 0x7F) as usize;
        if count == 0 || count > 4 || *pos + count > buf.len() {
            return Err("Unsupported or truncated ASN.1 DER indefinite/long length".to_string());
        }
        let mut acc = 0usize;
        for _ in 0..count {
            acc = (acc << 8) | (buf[*pos] as usize);
            *pos += 1;
        }
        acc
    };
    if *pos + len > buf.len() {
        return Err("ASN.1 DER value exceeds buffer".to_string());
    }
    let val = &buf[*pos..*pos + len];
    *pos += len;
    Ok((tag, val))
}

fn decode_oid(bytes: &[u8]) -> String {
    if bytes.is_empty() {
        return String::new();
    }
    let mut arcs = Vec::new();
    arcs.push((bytes[0] / 40) as u64);
    arcs.push((bytes[0] % 40) as u64);
    let mut cur = 0u64;
    for &b in &bytes[1..] {
        cur = (cur << 7) | ((b & 0x7F) as u64);
        if (b & 0x80) == 0 {
            arcs.push(cur);
            cur = 0;
        }
    }
    arcs.into_iter()
        .map(|a| a.to_string())
        .collect::<Vec<_>>()
        .join(".")
}

fn decode_asn1_string(tag: u8, bytes: &[u8]) -> String {
    if tag == 0x1E && bytes.len() % 2 == 0 {
        let units: Vec<u16> = bytes
            .chunks_exact(2)
            .map(|c| u16::from_be_bytes([c[0], c[1]]))
            .collect();
        return String::from_utf16_lossy(&units);
    }
    String::from_utf8_lossy(bytes).into_owned()
}

fn parse_asn1_time(tag: u8, bytes: &[u8]) -> String {
    let raw = String::from_utf8_lossy(bytes).trim().to_string();
    let core = raw.trim_end_matches('Z');
    if tag == 0x17 && core.len() >= 12 {
        // UTCTime: YYMMDDHHMMSSZ (RFC 5280: >=50 -> 19YY, <50 -> 20YY)
        let yy: u32 = core[0..2].parse().unwrap_or(0);
        let year = if yy >= 50 { 1900 + yy } else { 2000 + yy };
        return format!(
            "{year:04}-{}-{}T{}:{}:{}Z",
            &core[2..4],
            &core[4..6],
            &core[6..8],
            &core[8..10],
            &core[10..12]
        );
    }
    if tag == 0x18 && core.len() >= 14 {
        // GeneralizedTime: YYYYMMDDHHMMSSZ
        return format!(
            "{}-{}-{}T{}:{}:{}Z",
            &core[0..4],
            &core[4..6],
            &core[6..8],
            &core[8..10],
            &core[10..12],
            &core[12..14]
        );
    }
    raw
}

fn extract_team_id_from_cn(cn: &str) -> String {
    if let Some(open) = cn.rfind('(') {
        if let Some(close) = cn[open + 1..].find(')') {
            let cand = cn[open + 1..open + 1 + close].trim();
            if cand.len() == 10 && cand.bytes().all(|b| b.is_ascii_alphanumeric()) {
                return cand.to_string();
            }
        }
    }
    String::new()
}

/// Parse an X.509 DER certificate into a `CertIdentity`.
pub fn parse_x509_cert_der(der: &[u8], has_private_key: bool) -> Result<CertIdentity, String> {
    let sha1 = sha1_hex_upper(der);
    let mut pos = 0;
    let (top_tag, cert_seq) = read_der_tlv(der, &mut pos)?;
    if top_tag != 0x30 {
        return Err(format!("Expected X.509 SEQUENCE (0x30), got 0x{top_tag:02x}"));
    }

    let mut cpos = 0;
    let (tbs_tag, tbs) = read_der_tlv(cert_seq, &mut cpos)?;
    if tbs_tag != 0x30 {
        return Err("Expected TBSCertificate SEQUENCE".to_string());
    }

    let mut tpos = 0;
    let (first_tag, _) = read_der_tlv(tbs, &mut tpos)?;
    if first_tag == 0xA0 {
        // Explicit [0] version present -> consume serialNumber next
        let _ = read_der_tlv(tbs, &mut tpos)?;
    }
    // signature AlgorithmIdentifier
    let _ = read_der_tlv(tbs, &mut tpos)?;
    // issuer Name
    let _ = read_der_tlv(tbs, &mut tpos)?;
    // validity SEQUENCE { notBefore, notAfter }
    let (val_tag, validity) = read_der_tlv(tbs, &mut tpos)?;
    if val_tag != 0x30 {
        return Err("Expected Validity SEQUENCE".to_string());
    }
    let mut vpos = 0;
    let _ = read_der_tlv(validity, &mut vpos)?;
    let (na_tag, na_bytes) = read_der_tlv(validity, &mut vpos)?;
    let not_after = parse_asn1_time(na_tag, na_bytes);

    // subject Name SEQUENCE of SET of SEQUENCE { oid, value }
    let (subj_tag, subject_seq) = read_der_tlv(tbs, &mut tpos)?;
    if subj_tag != 0x30 {
        return Err("Expected Subject Name SEQUENCE".to_string());
    }

    let mut cn = String::new();
    let mut ou = String::new();
    let mut parts: Vec<String> = Vec::new();
    let mut spos = 0;
    while spos < subject_seq.len() {
        let (_, rdn_set) = read_der_tlv(subject_seq, &mut spos)?;
        let mut rpos = 0;
        while rpos < rdn_set.len() {
            let (_, atv) = read_der_tlv(rdn_set, &mut rpos)?;
            let mut apos = 0;
            let (oid_tag, oid_bytes) = read_der_tlv(atv, &mut apos)?;
            if oid_tag != 0x06 {
                continue;
            }
            let (vtag, vbytes) = read_der_tlv(atv, &mut apos)?;
            let oid = decode_oid(oid_bytes);
            let val = decode_asn1_string(vtag, vbytes);
            let label = match oid.as_str() {
                "2.5.4.3" => {
                    if cn.is_empty() {
                        cn = val.clone();
                    }
                    "CN"
                }
                "2.5.4.11" => {
                    if ou.is_empty() {
                        ou = val.clone();
                    }
                    "OU"
                }
                "2.5.4.10" => "O",
                "2.5.4.6" => "C",
                "0.9.2342.19200300.100.1.1" => "UID",
                _ => continue,
            };
            parts.push(format!("{label}={val}"));
        }
    }

    let team_id = if !ou.is_empty() {
        ou
    } else {
        extract_team_id_from_cn(&cn)
    };
    let subject = parts.join(", ");

    Ok(CertIdentity {
        sha1,
        subject,
        cn,
        team_id,
        not_after,
        has_private_key,
    })
}

fn decode_base64(input: &str) -> Result<Vec<u8>, String> {
    let mut out = Vec::with_capacity(input.len() * 3 / 4);
    let mut buf = [0u8; 4];
    let mut n = 0usize;
    let mut pad = 0usize;

    for b in input.bytes() {
        if b.is_ascii_whitespace() {
            continue;
        }
        let v = match b {
            b'A'..=b'Z' => b - b'A',
            b'a'..=b'z' => b - b'a' + 26,
            b'0'..=b'9' => b - b'0' + 52,
            b'+' => 62,
            b'/' => 63,
            b'=' => {
                pad += 1;
                0
            }
            _ => return Err(format!("Invalid base64 character 0x{b:02x}")),
        };
        buf[n] = v;
        n += 1;
        if n == 4 {
            let triple = ((buf[0] as u32) << 18)
                | ((buf[1] as u32) << 12)
                | ((buf[2] as u32) << 6)
                | (buf[3] as u32);
            out.push(((triple >> 16) & 0xFF) as u8);
            if pad < 2 {
                out.push(((triple >> 8) & 0xFF) as u8);
            }
            if pad < 1 {
                out.push((triple & 0xFF) as u8);
            }
            n = 0;
            pad = 0;
        }
    }
    Ok(out)
}

fn find_openssl_bin() -> Option<String> {
    if let Ok(explicit) = env::var("OPENSSL_BIN") {
        let t = explicit.trim();
        if !t.is_empty() && Path::new(t).is_file() {
            return Some(t.to_string());
        }
    }
    let exe_name = if cfg!(windows) {
        "openssl.exe"
    } else {
        "openssl"
    };
    if let Ok(path_var) = env::var("PATH") {
        let sep = if cfg!(windows) { ';' } else { ':' };
        for dir in path_var.split(sep) {
            let d = dir.trim().trim_matches('"');
            if d.is_empty() {
                continue;
            }
            let cand = Path::new(d).join(exe_name);
            if cand.is_file() {
                return Some(cand.to_string_lossy().into_owned());
            }
        }
    }
    #[cfg(windows)]
    {
        for cand in [
            r"C:\Program Files\Git\usr\bin\openssl.exe",
            r"C:\Program Files\Git\mingw64\bin\openssl.exe",
            r"C:\Program Files\OpenSSL-Win64\bin\openssl.exe",
        ] {
            if Path::new(cand).is_file() {
                return Some(cand.to_string());
            }
        }
    }
    None
}

fn parse_openssl_pkcs12_output(pem_stream: &str) -> Result<Vec<CertIdentity>, String> {
    let mut key_ids: HashSet<String> = HashSet::new();
    let mut cert_records: Vec<(String, Vec<u8>)> = Vec::new();
    let mut any_private_key = false;

    let mut cur_local_key_id = String::new();
    let mut in_cert = false;
    let mut in_key = false;
    let mut b64_buf = String::new();

    for line in pem_stream.lines() {
        let trimmed = line.trim();
        if trimmed.starts_with("Bag Attributes") {
            cur_local_key_id.clear();
            continue;
        }
        if let Some(rest) = trimmed.strip_prefix("localKeyID:") {
            cur_local_key_id = rest.trim().to_ascii_uppercase();
            continue;
        }
        if trimmed == "-----BEGIN CERTIFICATE-----" {
            in_cert = true;
            b64_buf.clear();
            continue;
        }
        if trimmed == "-----END CERTIFICATE-----" && in_cert {
            in_cert = false;
            let der = decode_base64(&b64_buf)?;
            cert_records.push((cur_local_key_id.clone(), der));
            b64_buf.clear();
            continue;
        }
        if trimmed.starts_with("-----BEGIN ") && trimmed.ends_with("PRIVATE KEY-----") {
            in_key = true;
            any_private_key = true;
            if !cur_local_key_id.is_empty() {
                key_ids.insert(cur_local_key_id.clone());
            }
            continue;
        }
        if trimmed.starts_with("-----END ") && trimmed.ends_with("PRIVATE KEY-----") && in_key {
            in_key = false;
            continue;
        }
        if in_cert {
            b64_buf.push_str(trimmed);
        }
    }

    let mut seen_sha1: HashSet<String> = HashSet::new();
    let mut out = Vec::new();
    for (lkid, der) in cert_records {
        let has_key = if !lkid.is_empty() && !key_ids.is_empty() {
            key_ids.contains(&lkid)
        } else {
            any_private_key
        };
        let ident = parse_x509_cert_der(&der, has_key)?;
        if seen_sha1.insert(ident.sha1.clone()) {
            out.push(ident);
        }
    }
    Ok(out)
}

fn inspect_via_openssl(
    openssl_bin: &str,
    p12: &Path,
    password: &str,
) -> Result<(Vec<CertIdentity>, &'static str), String> {
    let run_once = |legacy: bool| -> Result<std::process::Output, String> {
        let mut cmd = Command::new(openssl_bin);
        cmd.arg("pkcs12")
            .arg("-in")
            .arg(p12)
            .arg("-passin")
            .arg("stdin")
            .arg("-nodes")
            .arg("-clcerts");
        if legacy {
            cmd.arg("-legacy");
        }
        let mut child = cmd
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .map_err(|e| format!("Failed spawning openssl: {e}"))?;
        if let Some(mut stdin) = child.stdin.take() {
            let _ = writeln!(stdin, "{password}");
        }
        child
            .wait_with_output()
            .map_err(|e| format!("Failed waiting for openssl: {e}"))
    };

    let out = run_once(false)?;
    if out.status.success() {
        let stdout = String::from_utf8_lossy(&out.stdout);
        let idents = parse_openssl_pkcs12_output(&stdout)?;
        if !idents.is_empty() {
            return Ok((idents, "openssl"));
        }
    }

    // OpenSSL 3.x requires `-legacy` for older RC2-40-CBC / 3DES Keychain PKCS#12 exports
    let out_leg = run_once(true)?;
    if out_leg.status.success() {
        let stdout = String::from_utf8_lossy(&out_leg.stdout);
        let idents = parse_openssl_pkcs12_output(&stdout)?;
        return Ok((idents, "openssl-legacy"));
    }

    let stderr1 = String::from_utf8_lossy(&out.stderr);
    let stderr2 = String::from_utf8_lossy(&out_leg.stderr);
    Err(format!(
        "openssl pkcs12 failed on {}: {} | legacy retry: {}",
        p12.display(),
        stderr1.trim(),
        stderr2.trim()
    ))
}

#[cfg(windows)]
fn inspect_via_windows_dotnet(p12: &Path, password: &str) -> Result<Vec<CertIdentity>, String> {
    let script = r#"
$ErrorActionPreference = 'Stop'
$pw = [Console]::In.ReadLine()
$p12Path = $env:APPLE_CROSS_INSPECT_P12
$col = New-Object System.Security.Cryptography.X509Certificates.X509Certificate2Collection
$flags = [System.Security.Cryptography.X509Certificates.X509KeyStorageFlags]::Exportable -bor [System.Security.Cryptography.X509Certificates.X509KeyStorageFlags]::EphemeralKeySet
$col.Import($p12Path, $pw, $flags)
foreach ($c in $col) {
    $b64 = [Convert]::ToBase64String($c.RawData)
    $hk = if ($c.HasPrivateKey) { '1' } else { '0' }
    Write-Output "$hk|$b64"
}
"#;
    let mut child = Command::new("powershell")
        .args(["-NoProfile", "-NonInteractive", "-Command", script])
        .env("APPLE_CROSS_INSPECT_P12", p12)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .map_err(|e| format!("Failed spawning PowerShell X509 fallback: {e}"))?;
    if let Some(mut stdin) = child.stdin.take() {
        let _ = writeln!(stdin, "{password}");
    }
    let out = child
        .wait_with_output()
        .map_err(|e| format!("Failed waiting for PowerShell X509 fallback: {e}"))?;
    if !out.status.success() {
        return Err(format!(
            "Windows X509Certificate2Collection import failed: {}",
            String::from_utf8_lossy(&out.stderr).trim()
        ));
    }
    let mut seen = HashSet::new();
    let mut idents = Vec::new();
    for line in String::from_utf8_lossy(&out.stdout).lines() {
        let t = line.trim();
        if let Some((hk, b64)) = t.split_once('|') {
            let der = decode_base64(b64)?;
            let ident = parse_x509_cert_der(&der, hk == "1")?;
            if seen.insert(ident.sha1.clone()) {
                idents.push(ident);
            }
        }
    }
    Ok(idents)
}

pub fn run_certs_inspect(cfg: &CertsInspectConfig) -> Result<CertsInspectReport, String> {
    let t0 = Instant::now();
    if !cfg.p12.is_file() {
        return Err(format!("Certificate file does not exist: {}", cfg.p12.display()));
    }

    let raw = fs::read(&cfg.p12)
        .map_err(|e| format!("Failed reading {}: {e}", cfg.p12.display()))?;

    // Fast pure-Rust path for PEM certificate bundles
    if raw.windows(27).any(|w| w == b"-----BEGIN CERTIFICATE-----") {
        let text = String::from_utf8_lossy(&raw);
        let idents = parse_openssl_pkcs12_output(&text)?;
        let count = idents.len();
        return Ok(CertsInspectReport {
            ok: true,
            p12: cfg.p12.to_string_lossy().into_owned(),
            identities: idents,
            count,
            backend: "pem-der".to_string(),
            elapsed_ms: t0.elapsed().as_secs_f64() * 1000.0,
        });
    }

    if let Some(openssl_bin) = find_openssl_bin() {
        match inspect_via_openssl(&openssl_bin, &cfg.p12, &cfg.password) {
            Ok((identities, backend)) => {
                let count = identities.len();
                return Ok(CertsInspectReport {
                    ok: true,
                    p12: cfg.p12.to_string_lossy().into_owned(),
                    identities,
                    count,
                    backend: backend.to_string(),
                    elapsed_ms: t0.elapsed().as_secs_f64() * 1000.0,
                });
            }
            Err(err) => {
                #[cfg(windows)]
                {
                    if let Ok(identities) = inspect_via_windows_dotnet(&cfg.p12, &cfg.password) {
                        let count = identities.len();
                        return Ok(CertsInspectReport {
                            ok: true,
                            p12: cfg.p12.to_string_lossy().into_owned(),
                            identities,
                            count,
                            backend: "windows-dotnet".to_string(),
                            elapsed_ms: t0.elapsed().as_secs_f64() * 1000.0,
                        });
                    }
                }
                return Err(err);
            }
        }
    }

    #[cfg(windows)]
    {
        let identities = inspect_via_windows_dotnet(&cfg.p12, &cfg.password)?;
        let count = identities.len();
        Ok(CertsInspectReport {
            ok: true,
            p12: cfg.p12.to_string_lossy().into_owned(),
            identities,
            count,
            backend: "windows-dotnet".to_string(),
            elapsed_ms: t0.elapsed().as_secs_f64() * 1000.0,
        })
    }

    #[cfg(not(windows))]
    Err("No openssl binary found in PATH to decrypt PKCS#12 archive".to_string())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn der_tlv(tag: u8, body: &[u8]) -> Vec<u8> {
        let mut out = vec![tag];
        if body.len() < 128 {
            out.push(body.len() as u8);
        } else if body.len() < 256 {
            out.push(0x81);
            out.push(body.len() as u8);
        } else {
            out.push(0x82);
            out.push((body.len() >> 8) as u8);
            out.push((body.len() & 0xFF) as u8);
        }
        out.extend_from_slice(body);
        out
    }

    fn build_synthetic_x509_der(cn: &str, ou: &str, not_after_utc: &str) -> Vec<u8> {
        let mk_rdn = |oid: &[u8], val: &str| {
            let mut seq = Vec::new();
            seq.extend_from_slice(&der_tlv(0x06, oid));
            seq.extend_from_slice(&der_tlv(0x0C, val.as_bytes()));
            der_tlv(0x31, &der_tlv(0x30, &seq))
        };
        let mut subj_body = Vec::new();
        subj_body.extend_from_slice(&mk_rdn(&[0x55, 0x04, 0x03], cn)); // 2.5.4.3 CN
        subj_body.extend_from_slice(&mk_rdn(&[0x55, 0x04, 0x0B], ou)); // 2.5.4.11 OU
        subj_body.extend_from_slice(&mk_rdn(&[0x55, 0x04, 0x0A], "Example Org")); // 2.5.4.10 O
        let subject = der_tlv(0x30, &subj_body);

        let mut val_body = Vec::new();
        val_body.extend_from_slice(&der_tlv(0x17, b"260101000000Z"));
        val_body.extend_from_slice(&der_tlv(0x17, not_after_utc.as_bytes()));
        let validity = der_tlv(0x30, &val_body);

        let mut tbs_body = Vec::new();
        tbs_body.extend_from_slice(&der_tlv(0xA0, &der_tlv(0x02, &[2]))); // v3
        tbs_body.extend_from_slice(&der_tlv(0x02, &[1])); // serial
        tbs_body.extend_from_slice(&der_tlv(0x30, &[])); // sig alg
        tbs_body.extend_from_slice(&subject); // issuer
        tbs_body.extend_from_slice(&validity);
        tbs_body.extend_from_slice(&subject);
        let tbs = der_tlv(0x30, &tbs_body);

        let mut cert_body = Vec::new();
        cert_body.extend_from_slice(&tbs);
        cert_body.extend_from_slice(&der_tlv(0x30, &[]));
        cert_body.extend_from_slice(&der_tlv(0x03, &[0]));
        der_tlv(0x30, &cert_body)
    }

    #[test]
    fn sha1_matches_rfc3174_and_x509_der_parser_extracts_all_fields() {
        assert_eq!(
            sha1_hex_upper(b"abc"),
            "A9993E364706816ABA3E25717850C26C9CD0D89D"
        );
        assert_eq!(
            sha1_hex_upper(b""),
            "DA39A3EE5E6B4B0D3255BFEF95601890AFD80709"
        );

        let der = build_synthetic_x509_der(
            "Apple Distribution: Demo Corp (TEAM987654)",
            "TEAM987654",
            "281231235959Z",
        );
        let ident = parse_x509_cert_der(&der, true).unwrap();
        assert_eq!(ident.sha1.len(), 40);
        assert_eq!(ident.cn, "Apple Distribution: Demo Corp (TEAM987654)");
        assert_eq!(ident.team_id, "TEAM987654");
        assert_eq!(ident.not_after, "2028-12-31T23:59:59Z");
        assert!(ident.has_private_key);
        assert!(ident.subject.contains("OU=TEAM987654"));
    }

    #[test]
    fn inspects_real_multi_identity_pkcs12_when_openssl_available() {
        let Some(openssl_bin) = find_openssl_bin() else {
            return;
        };
        let tmp = std::env::temp_dir().join(format!(
            "apple-cross-certs-test-{}-{}",
            core_macho::constants::safe_process_id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        fs::create_dir_all(&tmp).unwrap();

        let key1 = tmp.join("k1.pem");
        let crt1 = tmp.join("c1.pem");
        let p12 = tmp.join("id.p12");

        let ok = Command::new(&openssl_bin)
            .args([
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-keyout",
                key1.to_str().unwrap(),
                "-out",
                crt1.to_str().unwrap(),
                "-days",
                "30",
                "-subj",
                "/CN=Apple Development: Test User (ABC1234567)/OU=ABC1234567/O=TestOrg/C=US",
            ])
            .output()
            .unwrap();
        if !ok.status.success() {
            let _ = fs::remove_dir_all(&tmp);
            return;
        }

        let exp = Command::new(&openssl_bin)
            .args([
                "pkcs12",
                "-export",
                "-inkey",
                key1.to_str().unwrap(),
                "-in",
                crt1.to_str().unwrap(),
                "-out",
                p12.to_str().unwrap(),
                "-passout",
                "pass:testpass123",
            ])
            .output()
            .unwrap();
        assert!(
            exp.status.success(),
            "openssl export failed: {}",
            String::from_utf8_lossy(&exp.stderr)
        );

        let rep = run_certs_inspect(&CertsInspectConfig {
            p12,
            password: "testpass123".to_string(),
        })
        .unwrap();
        assert!(rep.ok);
        assert_eq!(rep.count, 1);
        assert_eq!(rep.identities[0].sha1.len(), 40);
        assert_eq!(rep.identities[0].team_id, "ABC1234567");
        assert!(rep.identities[0].cn.contains("Apple Development"));
        assert!(rep.identities[0].has_private_key);
        assert!(rep.identities[0].not_after.ends_with('Z'));

        // Legacy RC2-40-CBC PKCS#12 test (if host openssl supports -legacy export)
        let p12_leg = tmp.join("legacy.p12");
        let exp_leg = Command::new(&openssl_bin)
            .args([
                "pkcs12",
                "-export",
                "-legacy",
                "-inkey",
                key1.to_str().unwrap(),
                "-in",
                crt1.to_str().unwrap(),
                "-out",
                p12_leg.to_str().unwrap(),
                "-passout",
                "pass:legpass",
            ])
            .output()
            .unwrap();
        if exp_leg.status.success() {
            let rep_leg = run_certs_inspect(&CertsInspectConfig {
                p12: p12_leg,
                password: "legpass".to_string(),
            })
            .unwrap();
            assert!(rep_leg.ok);
            assert_eq!(rep_leg.count, 1);
            assert_eq!(rep_leg.identities[0].sha1, rep.identities[0].sha1);
            assert_eq!(rep_leg.identities[0].team_id, "ABC1234567");
        }

        let _ = fs::remove_dir_all(&tmp);
    }
}
