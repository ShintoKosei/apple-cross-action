#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Zero-Keychain App Store Connect Provisioning & Sideloading Engine (`SideStore` / `LiveContainer` / USB).

Provides two zero-Mac developer workflows across Linux, WSL2, Pure Native Windows, and Android Termux:

  1. `apple-cross provision`:
     - Generates a fresh 2048-bit RSA private key + PKCS#10 DER/PEM CSR locally (zero macOS Keychain).
     - Signs an ES256 JWT with the user's App Store Connect `.p8` API key.
     - Calls App Store Connect REST API v1 (`/v1/certificates`, `/v1/bundleIds`, `/v1/devices`,
       `/v1/profiles`) to issue a signed Apple Development or Distribution `.cer` + `.mobileprovision`,
       and exports a ready-to-sign PEM / PKCS#12 bundle.
  2. `apple-cross sideload`:
     - Audits `.ipa` / `.tipa` bundles for `LiveContainer` & `SideStore` / `AltStore` compatibility
       (64-bit ARM64 `MH_EXECUTE` + `MH_PIE` position-independent executable, `@executable_path/Frameworks`
       rpath, `MinimumOSVersion`, `LC_CODE_SIGNATURE`).
     - Emits or updates a `SideStore` / `AltStore` repository JSON feed (`apps.json`).
     - Optionally pushes the `.ipa` over USB or Wi-Fi to a connected iPhone/iPad via
       `pymobiledevice3` or `ideviceinstaller`.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import re
import os
import plistlib
import shutil
import struct
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import Any, Mapping, Sequence

ASC_API_BASE = "https://api.appstoreconnect.apple.com/v1"
MH_MAGIC_64 = 0xFEEDFACF
MH_EXECUTE = 0x2
MH_PIE = 0x200000
LC_CODE_SIGNATURE = 0x1D
LC_RPATH = 0x8000001C


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _der_ecdsa_to_raw_rs(der_sig: bytes) -> bytes:
    """Convert ASN.1 DER `SEQUENCE { INTEGER r, INTEGER s }` into 64-byte IEEE P1363 `r || s` for ES256."""
    if len(der_sig) < 8 or der_sig[0] != 0x30:
        raise ValueError("Invalid DER ECDSA signature header")
    pos = 2 if der_sig[1] < 0x80 else 2 + (der_sig[1] & 0x7F)
    if der_sig[pos] != 0x02:
        raise ValueError("Expected INTEGER r in DER signature")
    r_len = der_sig[pos + 1]
    r_bytes = der_sig[pos + 2 : pos + 2 + r_len].lstrip(b"\x00")
    pos = pos + 2 + r_len
    if der_sig[pos] != 0x02:
        raise ValueError("Expected INTEGER s in DER signature")
    s_len = der_sig[pos + 1]
    s_bytes = der_sig[pos + 2 : pos + 2 + s_len].lstrip(b"\x00")
    if len(r_bytes) > 32 or len(s_bytes) > 32:
        raise ValueError("ES256 r/s component exceeds 32 bytes")
    return r_bytes.rjust(32, b"\x00") + s_bytes.rjust(32, b"\x00")


def build_asc_es256_jwt(
    *,
    key_id: str,
    issuer_id: str,
    private_key_pem: str,
    now_epoch: int | None = None,
    ttl: int = 900,
) -> str:
    """Build an ES256 App Store Connect API v1 bearer JWT via pure-Rust `asc-jwt` (zero OpenSSL) or OpenSSL fallback."""
    if now_epoch is None:
        try:
            from src.rust_core import run_rust_asc_jwt

            rust_jwt = run_rust_asc_jwt(
                key_id=key_id,
                issuer_id=issuer_id,
                private_key_pem=private_key_pem,
                audience="appstoreconnect-v1",
                ttl=ttl,
            )
            if isinstance(rust_jwt, dict) and isinstance(rust_jwt.get("token"), str) and rust_jwt["token"]:
                return str(rust_jwt["token"])
        except Exception:
            pass

    openssl_bin = shutil.which("openssl")
    if not openssl_bin:
        raise RuntimeError(
            "Pure-Rust `apple-cross-core asc-jwt` unavailable and OpenSSL CLI ('openssl') not found on PATH."
        )

    iat = int(now_epoch if now_epoch is not None else time.time())
    header = {"alg": "ES256", "kid": key_id.strip(), "typ": "JWT"}
    payload = {
        "iss": issuer_id.strip(),
        "iat": iat,
        "exp": iat + int(ttl),
        "aud": "appstoreconnect-v1",
    }
    signing_input = (
        _b64url(json.dumps(header, separators=(",", ":")).encode("utf-8"))
        + "."
        + _b64url(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    )

    with tempfile.TemporaryDirectory(prefix="apple-cross-p8-") as td:
        p8_path = Path(td) / "AuthKey.p8"
        p8_path.write_text(private_key_pem.strip() + "\n", encoding="utf-8")
        try:
            os.chmod(p8_path, 0o600)
        except OSError:
            pass
        proc = subprocess.run(
            [openssl_bin, "dgst", "-sha256", "-sign", str(p8_path)],
            input=signing_input.encode("ascii"),
            capture_output=True,
            check=True,
        )
        raw_rs = _der_ecdsa_to_raw_rs(proc.stdout)
    return f"{signing_input}.{_b64url(raw_rs)}"


def generate_keypair_and_csr(
    out_dir: str | Path,
    *,
    common_name: str = "Apple Cross Developer",
    email: str = "dev@example.com",
) -> dict[str, str]:
    """Generate a 2048-bit RSA private key and PKCS#10 DER/PEM CSR without macOS Keychain."""
    openssl_bin = shutil.which("openssl")
    if not openssl_bin:
        raise RuntimeError("OpenSSL CLI ('openssl') is required on PATH to generate RSA keypair & CSR")

    dest = Path(out_dir)
    dest.mkdir(parents=True, exist_ok=True)
    key_pem = dest / "signing_key.pem"
    csr_pem = dest / "request.csr.pem"
    csr_der = dest / "request.csr.der"

    subj = f"/CN={common_name}/emailAddress={email}/C=US"
    subprocess.run(
        [
            openssl_bin,
            "req",
            "-new",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(key_pem),
            "-out",
            str(csr_pem),
            "-subj",
            subj,
        ],
        capture_output=True,
        check=True,
    )
    subprocess.run(
        [openssl_bin, "req", "-in", str(csr_pem), "-outform", "DER", "-out", str(csr_der)],
        capture_output=True,
        check=True,
    )
    try:
        os.chmod(key_pem, 0o600)
    except OSError:
        pass
    return {
        "private_key_pem_path": str(key_pem),
        "csr_pem_path": str(csr_pem),
        "csr_der_base64": base64.b64encode(csr_der.read_bytes()).decode("ascii"),
    }


def _resolve_p8_pem(raw_or_path: str) -> str:
    val = raw_or_path.strip()
    if "BEGIN PRIVATE KEY" in val:
        return val
    cand = Path(val)
    if cand.is_file():
        return cand.read_text(encoding="utf-8")
    decoded = base64.b64decode(val).decode("utf-8")
    if "BEGIN PRIVATE KEY" in decoded:
        return decoded
    raise ValueError("Invalid App Store Connect private key: provide .p8 path, PEM text, or base64 PEM")


def _asc_json_request(
    url: str,
    *,
    token: str,
    method: str = "GET",
    payload: Mapping[str, Any] | None = None,
    opener: Any = None,
) -> dict[str, Any]:
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "User-Agent": "apple-cross-action/1.6",
    }
    body_bytes: bytes | None = None
    if payload is not None:
        body_bytes = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body_bytes, headers=headers, method=method)
    open_fn = opener or urllib.request.urlopen
    with open_fn(req, timeout=60) as resp:
        raw = resp.read()
        return json.loads(raw.decode("utf-8")) if raw else {}


def provision_via_app_store_connect(
    *,
    key_id: str,
    issuer_id: str,
    private_key_input: str,
    bundle_id: str,
    out_dir: str | Path,
    profile_name: str = "",
    profile_type: str = "IOS_APP_DEVELOPMENT",
    certificate_type: str = "IOS_DEVELOPMENT",
    device_udid: str = "",
    device_name: str = "Apple Cross Device",
    p12_password: str = "",
    opener: Any = None,
) -> dict[str, str]:
    """End-to-end zero-Keychain certificate + `.mobileprovision` issuance via App Store Connect API v1."""
    dest = Path(out_dir)
    dest.mkdir(parents=True, exist_ok=True)
    csr_info = generate_keypair_and_csr(dest)
    token = build_asc_es256_jwt(
        key_id=key_id,
        issuer_id=issuer_id,
        private_key_pem=_resolve_p8_pem(private_key_input),
    )

    # 1. Issue Certificate from local CSR
    cert_resp = _asc_json_request(
        f"{ASC_API_BASE}/certificates",
        token=token,
        method="POST",
        payload={
            "data": {
                "type": "certificates",
                "attributes": {
                    "certificateType": certificate_type,
                    "csrContent": csr_info["csr_der_base64"],
                },
            }
        },
        opener=opener,
    )
    cert_id = str(cert_resp["data"]["id"])
    cert_der = base64.b64decode(cert_resp["data"]["attributes"]["certificateContent"])
    cer_path = dest / "certificate.cer"
    cer_path.write_bytes(cert_der)

    # Convert DER .cer -> PEM and optionally pack PKCS#12 (.p12)
    openssl_bin = shutil.which("openssl")
    cert_pem_path = dest / "certificate.pem"
    p12_path = dest / "signing.p12"
    if openssl_bin:
        subprocess.run(
            [openssl_bin, "x509", "-inform", "DER", "-in", str(cer_path), "-out", str(cert_pem_path)],
            capture_output=True,
            check=True,
        )
        subprocess.run(
            [
                openssl_bin,
                "pkcs12",
                "-export",
                "-inkey",
                csr_info["private_key_pem_path"],
                "-in",
                str(cert_pem_path),
                "-out",
                str(p12_path),
                "-passout",
                f"pass:{p12_password}",
            ],
            capture_output=True,
            check=True,
        )

    # 2. Lookup or register Bundle ID
    q_bid = urllib.parse.quote(bundle_id.strip())
    bid_list = _asc_json_request(
        f"{ASC_API_BASE}/bundleIds?filter[identifier]={q_bid}",
        token=token,
        opener=opener,
    )
    existing_bids = [
        item for item in (bid_list.get("data") or [])
        if item.get("attributes", {}).get("identifier") == bundle_id.strip()
    ]
    if existing_bids:
        bid_resource_id = str(existing_bids[0]["id"])
    else:
        safe_name = re.sub(r"[^A-Za-z0-9 ]+", " ", bundle_id).strip() or "Apple Cross App"
        created_bid = _asc_json_request(
            f"{ASC_API_BASE}/bundleIds",
            token=token,
            method="POST",
            payload={
                "data": {
                    "type": "bundleIds",
                    "attributes": {
                        "identifier": bundle_id.strip(),
                        "name": safe_name[:50],
                        "platform": "MAC_OS" if "MAC" in profile_type else "IOS",
                    },
                }
            },
            opener=opener,
        )
        bid_resource_id = str(created_bid["data"]["id"])

    # 3. Lookup or register Device(s) for Development / Ad-Hoc profiles
    device_ids: list[str] = []
    needs_devices = any(k in profile_type for k in ("DEVELOPMENT", "ADHOC"))
    if needs_devices:
        if device_udid.strip():
            dev_q = urllib.parse.quote(device_udid.strip())
            dev_list = _asc_json_request(
                f"{ASC_API_BASE}/devices?filter[udid]={dev_q}",
                token=token,
                opener=opener,
            )
            hits = dev_list.get("data") or []
            if hits:
                device_ids.append(str(hits[0]["id"]))
            else:
                reg_dev = _asc_json_request(
                    f"{ASC_API_BASE}/devices",
                    token=token,
                    method="POST",
                    payload={
                        "data": {
                            "type": "devices",
                            "attributes": {
                                "name": device_name,
                                "platform": "MAC_OS" if "MAC" in profile_type else "IOS",
                                "udid": device_udid.strip(),
                            },
                        }
                    },
                    opener=opener,
                )
                device_ids.append(str(reg_dev["data"]["id"]))
        else:
            all_devs = _asc_json_request(
                f"{ASC_API_BASE}/devices?filter[status]=ENABLED",
                token=token,
                opener=opener,
            )
            device_ids = [str(d["id"]) for d in (all_devs.get("data") or [])]

    # 4. Issue Provisioning Profile
    eff_prof_name = profile_name.strip() or f"AppleCross {bundle_id} {int(time.time())}"
    relationships: dict[str, Any] = {
        "bundleId": {"data": {"type": "bundleIds", "id": bid_resource_id}},
        "certificates": {"data": [{"type": "certificates", "id": cert_id}]},
    }
    if needs_devices and device_ids:
        relationships["devices"] = {"data": [{"type": "devices", "id": d} for d in device_ids]}

    prof_resp = _asc_json_request(
        f"{ASC_API_BASE}/profiles",
        token=token,
        method="POST",
        payload={
            "data": {
                "type": "profiles",
                "attributes": {
                    "name": eff_prof_name,
                    "profileType": profile_type,
                },
                "relationships": relationships,
            }
        },
        opener=opener,
    )
    prof_bytes = base64.b64decode(prof_resp["data"]["attributes"]["profileContent"])
    ext = "provisionprofile" if "MAC" in profile_type else "mobileprovision"
    prof_path = dest / f"embedded.{ext}"
    prof_path.write_bytes(prof_bytes)

    return {
        "certificate_id": cert_id,
        "bundle_id_resource": bid_resource_id,
        "private_key_pem_path": csr_info["private_key_pem_path"],
        "certificate_cer_path": str(cer_path),
        "p12_path": str(p12_path) if p12_path.is_file() else "",
        "mobileprovision_path": str(prof_path),
    }


# ---------------------------------------------------------------------------
# `LiveContainer` / `SideStore` / `AltStore` Audit, Source Feed & Device Sideload
# ---------------------------------------------------------------------------


def audit_ipa_for_livecontainer_and_sidestore(ipa_path: str | Path) -> dict[str, Any]:
    """Inspect a packaged `.ipa`/`.tipa` for `LiveContainer` in-process guest compatibility & `SideStore` signing."""
    p = Path(ipa_path).resolve()
    issues: list[str] = []
    warnings: list[str] = []
    info_dict: dict[str, Any] = {}
    is_pie = False
    is_signed = False
    rpaths: list[str] = []

    with zipfile.ZipFile(p, "r") as zf:
        names = zf.namelist()
        plist_matches = [
            n for n in names
            if n.startswith("Payload/") and n.count("/") == 2 and n.endswith(".app/Info.plist")
        ]
        if not plist_matches:
            return {
                "passed": False,
                "ipa_path": str(p),
                "issues": ["Archive missing Payload/<App>.app/Info.plist"],
            }
        app_prefix = plist_matches[0][: -len("Info.plist")]
        info_dict = plistlib.loads(zf.read(plist_matches[0]))
        exec_name = str(info_dict.get("CFBundleExecutable") or "").strip()
        exec_entry = f"{app_prefix}{exec_name}"
        if not exec_name or exec_entry not in names:
            issues.append(f"Missing main Mach-O executable {exec_entry!r}")
        else:
            exe = zf.read(exec_entry)
            if len(exe) < 32:
                issues.append("Main executable truncated (< 32 bytes)")
            else:
                magic, _cpu, _sub, filetype, ncmds, _sz, flags, _res = struct.unpack_from("<IIIIIIII", exe, 0)
                if magic != MH_MAGIC_64:
                    issues.append(f"Expected 64-bit ARM64 Mach-O (0xfeedfacf), got {hex(magic)}")
                if filetype != MH_EXECUTE:
                    issues.append(f"Expected MH_EXECUTE (2), got filetype={filetype}")
                is_pie = bool(flags & MH_PIE)
                if not is_pie:
                    issues.append(
                        "Executable lacks MH_PIE (0x200000); LiveContainer requires position-independent executables"
                    )
                off = 32
                for _ in range(ncmds):
                    if off + 8 > len(exe):
                        break
                    cmd, cmdsize = struct.unpack_from("<II", exe, off)
                    if cmdsize < 8:
                        break
                    if cmd == LC_CODE_SIGNATURE:
                        is_signed = True
                    elif cmd == LC_RPATH and cmdsize >= 12:
                        s_off = struct.unpack_from("<I", exe, off + 8)[0]
                        if 12 <= s_off < cmdsize:
                            raw_rp = exe[off + s_off : off + cmdsize].split(b"\x00", 1)[0]
                            rpaths.append(raw_rp.decode("utf-8", errors="replace"))
                    off += cmdsize
                if not is_signed:
                    issues.append("Executable lacks LC_CODE_SIGNATURE (0x1d); SideStore/LiveContainer require ad-hoc or cert signature")

        nested_fws = [n for n in names if n.startswith(f"{app_prefix}Frameworks/")]
        if nested_fws and "@executable_path/Frameworks" not in rpaths and "@loader_path/Frameworks" not in rpaths:
            warnings.append("App embeds Frameworks/ without '@executable_path/Frameworks' LC_RPATH")

    raw_bytes = p.read_bytes()
    return {
        "passed": len(issues) == 0,
        "livecontainer_ready": len(issues) == 0 and is_pie,
        "sidestore_ready": len(issues) == 0 and is_signed,
        "ipa_path": str(p),
        "bundle_id": str(info_dict.get("CFBundleIdentifier") or ""),
        "app_name": str(info_dict.get("CFBundleDisplayName") or info_dict.get("CFBundleName") or p.stem),
        "version": str(info_dict.get("CFBundleShortVersionString") or info_dict.get("CFBundleVersion") or "1.0.0"),
        "build_version": str(info_dict.get("CFBundleVersion") or "1"),
        "min_os_version": str(info_dict.get("MinimumOSVersion") or "15.0"),
        "size": len(raw_bytes),
        "sha256": hashlib.sha256(raw_bytes).hexdigest(),
        "is_pie": is_pie,
        "is_signed": is_signed,
        "rpaths": rpaths,
        "issues": issues,
        "warnings": warnings,
    }


def generate_sidestore_source_feed(
    ipa_path: str | Path,
    source_json_out: str | Path,
    *,
    download_url: str,
    source_name: str = "",
    source_identifier: str = "",
    icon_url: str = "",
    subtitle: str = "Built zero-Mac with apple-cross-action",
    description: str = "",
) -> dict[str, Any]:
    """Generate or update a `SideStore` / `AltStore` compatible `apps.json` repository feed."""
    audit = audit_ipa_for_livecontainer_and_sidestore(ipa_path)
    out_p = Path(source_json_out).resolve()
    out_p.parent.mkdir(parents=True, exist_ok=True)

    today_iso = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
    bid = audit["bundle_id"] or "com.example.app"
    app_name = audit["app_name"]
    version_entry = {
        "version": audit["version"],
        "buildVersion": audit["build_version"],
        "date": today_iso,
        "localizedDescription": description or f"Release {audit['version']}",
        "downloadURL": download_url,
        "size": audit["size"],
        "sha256": audit["sha256"],
        "minOSVersion": audit["min_os_version"],
    }

    if out_p.is_file():
        try:
            feed = json.loads(out_p.read_text(encoding="utf-8"))
        except Exception:
            feed = {}
    else:
        feed = {}

    feed.setdefault("name", source_name or f"{app_name} Source")
    feed.setdefault("identifier", source_identifier or f"{bid}.sidestore")
    feed.setdefault("subtitle", subtitle)
    apps_list: list[dict[str, Any]] = list(feed.get("apps") or [])

    matched = next((a for a in apps_list if a.get("bundleIdentifier") == bid), None)
    if matched is None:
        matched = {
            "name": app_name,
            "bundleIdentifier": bid,
            "developerName": bid.split(".")[1] if "." in bid else "Developer",
            "subtitle": subtitle,
            "localizedDescription": description or f"{app_name} for iOS/iPadOS",
            "iconURL": icon_url or "https://raw.githubusercontent.com/github/explore/main/topics/swift/swift.png",
            "tintColor": "#2575FC",
            "category": "developer",
            "appPermissions": {"entitlements": [], "privacy": {}},
            "versions": [version_entry],
        }
        apps_list.append(matched)
    else:
        versions = [v for v in (matched.get("versions") or []) if v.get("version") != audit["version"]]
        versions.insert(0, version_entry)
        matched["versions"] = versions
        if icon_url:
            matched["iconURL"] = icon_url

    feed["apps"] = apps_list
    feed.setdefault("news", [])
    out_p.write_text(json.dumps(feed, indent=2) + "\n", encoding="utf-8")
    return {
        "source_json_path": str(out_p),
        "audit": audit,
    }


def push_ipa_to_connected_device(
    ipa_path: str | Path,
    *,
    udid: str = "",
) -> dict[str, Any]:
    """Install `.ipa` onto a USB/Wi-Fi connected iOS/iPadOS device via `pymobiledevice3` or `ideviceinstaller`."""
    p = Path(ipa_path).resolve()
    audit = audit_ipa_for_livecontainer_and_sidestore(p)
    if not audit["passed"]:
        raise RuntimeError(f"Refusing to sideload invalid IPA: {audit['issues']}")

    pmd3 = shutil.which("pymobiledevice3")
    if pmd3:
        cmd = [pmd3, "apps", "install"]
        if udid.strip():
            cmd.extend(["--udid", udid.strip()])
        cmd.append(str(p))
        subprocess.run(cmd, check=True)
        return {"installed": True, "backend": "pymobiledevice3", "audit": audit}

    idevice = shutil.which("ideviceinstaller")
    if idevice:
        cmd = [idevice]
        if udid.strip():
            cmd.extend(["-u", udid.strip()])
        cmd.extend(["-i", str(p)])
        subprocess.run(cmd, check=True)
        return {"installed": True, "backend": "ideviceinstaller", "audit": audit}

    return {
        "installed": False,
        "backend": "none",
        "message": (
            "No USB/Wi-Fi device installer found on PATH. Install 'pip install pymobiledevice3' "
            "or 'ideviceinstaller', or serve the generated SideStore/AltStore apps.json feed."
        ),
        "audit": audit,
    }
