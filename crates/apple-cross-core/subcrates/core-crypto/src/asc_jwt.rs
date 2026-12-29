// SPDX-License-Identifier: Apache-2.0
//! Pure-Rust App Store Connect ES256 JWT Generator (`apple-cross-core asc-jwt`).
//!
//! Generates RFC 7515 / Apple App Store Connect API v1 `ES256` JSON Web Tokens
//! (P-256 ECDSA + SHA-256, raw 64-byte `R||S` signature, RFC 6979 deterministic
//! nonce, base64url without padding) in 100% pure Rust with zero `openssl` CLI
//! or C cryptographic extensions — running identically on Linux, Windows, macOS,
//! Android Termux, HarmonyOS 7 (`ohos-musl`), and `wasm32-wasip1`.

use p256::ecdsa::signature::Signer;
use p256::ecdsa::{Signature, SigningKey};
use p256::pkcs8::DecodePrivateKey;
use p256::SecretKey;
use serde::Serialize;
use serde_json::json;
use std::fs;
use std::path::PathBuf;
use std::time::{SystemTime, UNIX_EPOCH};

pub const DEFAULT_ASC_AUDIENCE: &str = "appstoreconnect-v1";
pub const DEFAULT_ASC_TTL_SECS: u64 = 1140;
pub const MAX_ASC_TTL_SECS: u64 = 1200;

#[derive(Debug, Clone)]
pub struct AscJwtConfig {
    pub key_id: String,
    pub issuer_id: String,
    pub private_key_file: Option<PathBuf>,
    pub private_key_base64: Option<String>,
    pub audience: String,
    pub ttl_secs: u64,
}

#[derive(Debug, Serialize)]
pub struct AscJwtReport {
    pub ok: bool,
    pub token: String,
    pub expires_at: u64,
    pub algorithm: String,
}

const B64URL_TABLE: &[u8; 64] =
    b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_";

pub fn base64url_encode(input: &[u8]) -> String {
    let mut out = String::with_capacity(input.len().div_ceil(3) * 4);
    let mut i = 0;
    while i < input.len() {
        let b0 = input[i] as u32;
        let has1 = i + 1 < input.len();
        let has2 = i + 2 < input.len();
        let b1 = if has1 { input[i + 1] as u32 } else { 0 };
        let b2 = if has2 { input[i + 2] as u32 } else { 0 };
        let triple = (b0 << 16) | (b1 << 8) | b2;
        out.push(B64URL_TABLE[((triple >> 18) & 0x3F) as usize] as char);
        out.push(B64URL_TABLE[((triple >> 12) & 0x3F) as usize] as char);
        if has1 {
            out.push(B64URL_TABLE[((triple >> 6) & 0x3F) as usize] as char);
        }
        if has2 {
            out.push(B64URL_TABLE[(triple & 0x3F) as usize] as char);
        }
        i += 3;
    }
    out
}

pub fn base64_decode_any(input: &str) -> Result<Vec<u8>, String> {
    let mut vals: Vec<u8> = Vec::with_capacity(input.len());
    for b in input.bytes() {
        if b.is_ascii_whitespace() || b == b'=' {
            continue;
        }
        let v = match b {
            b'A'..=b'Z' => b - b'A',
            b'a'..=b'z' => b - b'a' + 26,
            b'0'..=b'9' => b - b'0' + 52,
            b'+' | b'-' => 62,
            b'/' | b'_' => 63,
            _ => return Err(format!("Invalid base64 byte 0x{b:02x}")),
        };
        vals.push(v);
    }
    let rem = vals.len() % 4;
    if rem == 1 {
        return Err("Invalid base64 length (mod 4 == 1)".to_string());
    }
    let mut out = Vec::with_capacity((vals.len() / 4) * 3 + 2);
    let full_chunks = vals.len() / 4;
    for c in 0..full_chunks {
        let base = c * 4;
        let a = vals[base];
        let b = vals[base + 1];
        let c_v = vals[base + 2];
        let d = vals[base + 3];
        out.push((a << 2) | (b >> 4));
        out.push((b << 4) | (c_v >> 2));
        out.push((c_v << 6) | d);
    }
    let tail = full_chunks * 4;
    if rem == 2 {
        out.push((vals[tail] << 2) | (vals[tail + 1] >> 4));
    } else if rem == 3 {
        out.push((vals[tail] << 2) | (vals[tail + 1] >> 4));
        out.push((vals[tail + 1] << 4) | (vals[tail + 2] >> 2));
    }
    Ok(out)
}

fn parse_p256_signing_key(raw_bytes: &[u8]) -> Result<SigningKey, String> {
    if let Ok(text) = std::str::from_utf8(raw_bytes) {
        let trimmed = text.trim();
        if trimmed.contains("-----BEGIN ") {
            if let Ok(sk) = SigningKey::from_pkcs8_pem(trimmed) {
                return Ok(sk);
            }
            if let Ok(secret) = SecretKey::from_sec1_pem(trimmed) {
                return Ok(SigningKey::from(secret));
            }
            return Err("Failed parsing P-256 PEM private key (expected PKCS#8 .p8 or SEC1 EC PRIVATE KEY)".to_string());
        }
    }
    if let Ok(sk) = SigningKey::from_pkcs8_der(raw_bytes) {
        return Ok(sk);
    }
    if let Ok(secret) = SecretKey::from_sec1_der(raw_bytes) {
        return Ok(SigningKey::from(secret));
    }
    Err("Failed parsing P-256 private key (expected PKCS#8 PEM/DER or SEC1 PEM/DER)".to_string())
}

fn load_p256_signing_key(cfg: &AscJwtConfig) -> Result<SigningKey, String> {
    if let Some(ref path) = cfg.private_key_file {
        let raw = fs::read(path)
            .map_err(|e| format!("Failed reading private key file {}: {e}", path.display()))?;
        return parse_p256_signing_key(&raw);
    }
    if let Some(ref b64) = cfg.private_key_base64 {
        let trimmed = b64.trim();
        if trimmed.is_empty() {
            return Err("Empty --private-key-base64 payload".to_string());
        }
        if trimmed.contains("-----BEGIN ") {
            return parse_p256_signing_key(trimmed.as_bytes());
        }
        let decoded = base64_decode_any(trimmed)
            .map_err(|e| format!("Invalid --private-key-base64 encoding: {e}"))?;
        return parse_p256_signing_key(&decoded);
    }
    Err("Provide either --private-key-file <p8> or --private-key-base64 <b64>".to_string())
}

/// Generate a signed App Store Connect ES256 JWT at explicit Unix timestamp `now_secs`.
pub fn generate_asc_jwt_at(cfg: &AscJwtConfig, now_secs: u64) -> Result<AscJwtReport, String> {
    let kid = cfg.key_id.trim();
    if kid.is_empty() {
        return Err("Missing --key-id <KID>".to_string());
    }
    let iss = cfg.issuer_id.trim();
    if iss.is_empty() {
        return Err("Missing --issuer-id <ISS>".to_string());
    }
    let aud = if cfg.audience.trim().is_empty() {
        DEFAULT_ASC_AUDIENCE
    } else {
        cfg.audience.trim()
    };
    let ttl = if cfg.ttl_secs == 0 {
        DEFAULT_ASC_TTL_SECS
    } else {
        cfg.ttl_secs.min(MAX_ASC_TTL_SECS)
    };
    let exp = now_secs.saturating_add(ttl);

    let signing_key = load_p256_signing_key(cfg)?;

    let header_json = json!({
        "alg": "ES256",
        "kid": kid,
        "typ": "JWT",
    })
    .to_string();
    let payload_json = json!({
        "aud": aud,
        "exp": exp,
        "iat": now_secs,
        "iss": iss,
    })
    .to_string();

    let hdr_b64 = base64url_encode(header_json.as_bytes());
    let pay_b64 = base64url_encode(payload_json.as_bytes());
    let signing_input = format!("{hdr_b64}.{pay_b64}");

    let sig: Signature = signing_key.sign(signing_input.as_bytes());
    let sig_bytes = sig.to_bytes();
    debug_assert_eq!(sig_bytes.len(), 64);
    let sig_b64 = base64url_encode(sig_bytes.as_slice());

    Ok(AscJwtReport {
        ok: true,
        token: format!("{signing_input}.{sig_b64}"),
        expires_at: exp,
        algorithm: "ES256".to_string(),
    })
}

/// Entrypoint for `apple-cross-core asc-jwt`.
pub fn run_asc_jwt(cfg: &AscJwtConfig) -> Result<AscJwtReport, String> {
    let now_secs = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_err(|e| format!("System clock error: {e}"))?
        .as_secs();
    generate_asc_jwt_at(cfg, now_secs)
}

#[cfg(test)]
mod tests {
    use super::*;
    use p256::ecdsa::signature::Verifier;
    use p256::ecdsa::VerifyingKey;
    use p256::pkcs8::{EncodePrivateKey, LineEnding};
    use serde_json::Value;

    #[test]
    fn asc_jwt_generates_and_cryptographically_verifies_es256_token() {
        let secret = SecretKey::from_slice(&[0x37u8; 32]).unwrap();
        let signing = SigningKey::from(&secret);
        let verifying = VerifyingKey::from(&signing);
        let pkcs8_pem = secret.to_pkcs8_pem(LineEnding::LF).unwrap();
        let pkcs8_der = secret.to_pkcs8_der().unwrap();

        let tmp = std::env::temp_dir().join(format!(
            "apple-cross-asc-jwt-test-{}-{}",
            core_macho::constants::safe_process_id(),
            SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        fs::create_dir_all(&tmp).unwrap();
        let p8_path = tmp.join("AuthKey_TEST123456.p8");
        fs::write(&p8_path, pkcs8_pem.as_bytes()).unwrap();

        // 1. Test --private-key-file with PKCS#8 PEM
        let now = 1_798_000_000u64;
        let rep = generate_asc_jwt_at(
            &AscJwtConfig {
                key_id: "TEST123456".to_string(),
                issuer_id: "11111111-2222-3333-4444-555555555555".to_string(),
                private_key_file: Some(p8_path.clone()),
                private_key_base64: None,
                audience: DEFAULT_ASC_AUDIENCE.to_string(),
                ttl_secs: 1140,
            },
            now,
        )
        .unwrap();

        assert!(rep.ok);
        assert_eq!(rep.algorithm, "ES256");
        assert_eq!(rep.expires_at, now + 1140);

        let parts: Vec<&str> = rep.token.split('.').collect();
        assert_eq!(parts.len(), 3);
        assert!(!rep.token.contains('='));
        assert!(!rep.token.contains('+'));
        assert!(!rep.token.contains('/'));

        let hdr: Value =
            serde_json::from_slice(&base64_decode_any(parts[0]).unwrap()).unwrap();
        assert_eq!(hdr["alg"], "ES256");
        assert_eq!(hdr["kid"], "TEST123456");
        assert_eq!(hdr["typ"], "JWT");

        let pay: Value =
            serde_json::from_slice(&base64_decode_any(parts[1]).unwrap()).unwrap();
        assert_eq!(pay["iss"], "11111111-2222-3333-4444-555555555555");
        assert_eq!(pay["aud"], "appstoreconnect-v1");
        assert_eq!(pay["iat"], now);
        assert_eq!(pay["exp"], now + 1140);

        let sig_raw = base64_decode_any(parts[2]).unwrap();
        assert_eq!(sig_raw.len(), 64, "ES256 JWT signature must be raw 64-byte R||S");
        let sig = Signature::from_slice(&sig_raw).unwrap();
        let signing_input = format!("{}.{}", parts[0], parts[1]);
        verifying
            .verify(signing_input.as_bytes(), &sig)
            .expect("ES256 signature must verify cleanly");

        // Tampered payload must fail cryptographic verification
        let tampered = format!("{}.{}X", parts[0], parts[1]);
        assert!(verifying.verify(tampered.as_bytes(), &sig).is_err());

        // 2. Test --private-key-base64 with base64-encoded PKCS#8 PEM and raw PKCS#8 DER
        let pem_b64 = base64url_encode(pkcs8_pem.as_bytes());
        let rep_b64_pem = generate_asc_jwt_at(
            &AscJwtConfig {
                key_id: "TEST123456".to_string(),
                issuer_id: "11111111-2222-3333-4444-555555555555".to_string(),
                private_key_file: None,
                private_key_base64: Some(pem_b64),
                audience: DEFAULT_ASC_AUDIENCE.to_string(),
                ttl_secs: 600,
            },
            now,
        )
        .unwrap();
        assert_eq!(rep_b64_pem.expires_at, now + 600);

        let der_b64 = base64url_encode(pkcs8_der.as_bytes());
        let rep_b64_der = generate_asc_jwt_at(
            &AscJwtConfig {
                key_id: "TEST123456".to_string(),
                issuer_id: "11111111-2222-3333-4444-555555555555".to_string(),
                private_key_file: None,
                private_key_base64: Some(der_b64),
                audience: DEFAULT_ASC_AUDIENCE.to_string(),
                ttl_secs: 900,
            },
            now,
        )
        .unwrap();
        assert_eq!(rep_b64_der.expires_at, now + 900);
        let dparts: Vec<&str> = rep_b64_der.token.split('.').collect();
        let dsig = Signature::from_slice(&base64_decode_any(dparts[2]).unwrap()).unwrap();
        verifying
            .verify(format!("{}.{}", dparts[0], dparts[1]).as_bytes(), &dsig)
            .expect("DER-loaded ES256 signature must verify");

        let _ = fs::remove_dir_all(&tmp);
    }
}
