# SPDX-License-Identifier: Apache-2.0
"""Pure-HTTPS App Store Connect Provisioning (`actions/provision`) & TestFlight Uploader (`actions/upload-testflight`).

Zero macOS tools, zero `altool`, zero `iTMSTransporter`, zero Keychain:
  1. `actions/provision` (`run_provision()`):
     - Reuses `src/provision_and_sideload.py` ES256 JWT & ASC v1 REST helpers.
     - Auto-fetches an active matching `.mobileprovision`/`.provisionprofile` from
       `/v1/profiles` or creates one via `provision_via_app_store_connect`.
     - Extracts embedded CMS/PKCS#7 XML plist & `Entitlements` dictionary, expands
       `$(AppIdentifierPrefix)` / `$(CFBundleIdentifier)` / `$(PRODUCT_BUNDLE_IDENTIFIER)`,
       and aligns entitlements (`F27` profile whitelist compatible).
  2. `actions/upload-testflight` (`run()`):
     - Pure HTTPS concurrent chunked uploader using Apple's modern ASC v1
       `/v1/buildUploads` and `/v1/buildUploadFiles` endpoints for both iOS `.ipa` (`IOS`)
       and macOS `.pkg` (`MAC_OS`).
     - Supports resumable retries on the same `upload_id`, `auto-build-number` with
       `GITHUB_RUN_ATTEMPT` collision protection, build processing polling, and attaching
       `testflight-groups` + `whats-new` localizations.
     - Automatically resolves and secret-masks `APPSTORE_*` environment aliases.
"""

from __future__ import annotations

import argparse
import base64
import concurrent.futures
import fnmatch
import hashlib
import json
import os
import plistlib
import re
import struct
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
import zlib
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from src.common import (
    DEFAULT_RETRY_STATUSES,
    get_bool_input,
    get_input,
    get_work_dir,
    log_error,
    log_info,
    log_warn,
    mask_secret,
    redact_url,
    register_scrub_path,
    set_github_output,
    validate_https_url,
)
from src.provision_and_sideload import (
    ASC_API_BASE,
    _asc_json_request,
    _resolve_p8_pem,
    build_asc_es256_jwt,
    provision_via_app_store_connect,
)

_XAR_MAGIC = b"xar!"


class AscUploadError(RuntimeError):
    """Raised when App Store Connect provisioning or TestFlight upload fails."""


# ---------------------------------------------------------------------------
# Credential Resolution & `APPSTORE_*` Alias Masking
# ---------------------------------------------------------------------------


def resolve_asc_credentials(
    *,
    key_id: str = "",
    issuer_id: str = "",
    private_key: str = "",
    environ: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Resolve and mask App Store Connect API credentials + `APPSTORE_*` env aliases."""
    env = os.environ if environ is None else environ

    # Mask all APPSTORE_* environment secrets immediately so they never leak in logs
    appstore_env = {
        "key_id": env.get("APPSTORE_API_KEY_ID", "").strip(),
        "issuer_id": env.get("APPSTORE_ISSUER_ID", "").strip(),
        "private_key": env.get("APPSTORE_API_PRIVATE_KEY", "").strip(),
        "p12_base64": env.get("APPSTORE_CERTIFICATES_FILE_BASE64", "").strip(),
        "p12_password": env.get("APPSTORE_CERTIFICATES_PASSWORD", ""),
    }
    for sec in appstore_env.values():
        if sec:
            mask_secret(sec)

    eff_key_id = (
        key_id.strip()
        or get_input("app-store-connect-key-id", "")
        or get_input("asc-key-id", "")
        or appstore_env["key_id"]
    )
    eff_issuer_id = (
        issuer_id.strip()
        or get_input("app-store-connect-issuer-id", "")
        or get_input("asc-issuer-id", "")
        or appstore_env["issuer_id"]
    )
    eff_private_key = (
        private_key.strip()
        or get_input("app-store-connect-private-key", "")
        or get_input("asc-private-key", "")
        or appstore_env["private_key"]
    )

    for sec in (eff_key_id, eff_issuer_id, eff_private_key):
        if sec:
            mask_secret(sec)

    return {
        "key_id": eff_key_id,
        "issuer_id": eff_issuer_id,
        "private_key": eff_private_key,
        "p12_base64": appstore_env["p12_base64"],
        "p12_password": appstore_env["p12_password"],
    }


def _require_asc_token(
    *,
    key_id: str = "",
    issuer_id: str = "",
    private_key: str = "",
    environ: Mapping[str, str] | None = None,
    jwt_builder: Callable[..., str] | None = None,
) -> str:
    creds = resolve_asc_credentials(
        key_id=key_id,
        issuer_id=issuer_id,
        private_key=private_key,
        environ=environ,
    )
    missing = [k for k in ("key_id", "issuer_id", "private_key") if not creds[k]]
    if missing:
        raise AscUploadError(
            "Missing App Store Connect credentials: "
            + ", ".join(missing)
            + ". Provide action inputs or set APPSTORE_API_KEY_ID / APPSTORE_ISSUER_ID / APPSTORE_API_PRIVATE_KEY."
        )
    pem = _resolve_p8_pem(creds["private_key"])
    mask_secret(pem)
    builder = jwt_builder or build_asc_es256_jwt
    token = builder(
        key_id=creds["key_id"],
        issuer_id=creds["issuer_id"],
        private_key_pem=pem,
    )
    mask_secret(token)
    return token


# ---------------------------------------------------------------------------
# Task 4a: `.mobileprovision` Parsing, Entitlement Alignment (`F27`), & Provisioning
# ---------------------------------------------------------------------------


def extract_mobileprovision_plist(profile_source: bytes | str | Path) -> dict[str, Any]:
    """Extract and parse the embedded XML plist from a CMS/PKCS#7 `.mobileprovision` file or bytes."""
    if isinstance(profile_source, (bytes, bytearray)):
        raw = bytes(profile_source)
    else:
        p = Path(profile_source)
        if not p.is_file():
            raise FileNotFoundError(f"Provisioning profile not found: {p}")
        raw = p.read_bytes()

    start = raw.find(b"<?xml")
    if start == -1:
        start = raw.find(b"<plist")
    end_tag = b"</plist>"
    end = raw.find(end_tag, max(start, 0))
    if start == -1 or end == -1:
        raise ValueError("Provisioning profile does not contain an embedded XML <plist> payload")
    xml_bytes = raw[start : end + len(end_tag)]
    parsed = plistlib.loads(xml_bytes)
    if not isinstance(parsed, dict):
        raise ValueError("Provisioning profile XML plist root is not a dictionary")
    return parsed


def _expand_entitlement_value(value: Any, variables: Mapping[str, str]) -> Any:
    if isinstance(value, str):
        def _sub(match: re.Match[str]) -> str:
            key = (match.group(1) or match.group(2) or "").strip()
            return variables.get(key, match.group(0))

        return re.sub(r"\$\(([^)]+)\)|\$\{([^}]+)\}", _sub, value)
    if isinstance(value, list):
        return [_expand_entitlement_value(item, variables) for item in value]
    if isinstance(value, dict):
        return {k: _expand_entitlement_value(v, variables) for k, v in value.items()}
    return value


def _value_allowed_by_profile_entry(requested: Any, allowed: Any) -> Any | None:
    """Validate/filter a requested entitlement value against a provisioning profile's allowed value."""
    if allowed == "*":
        return requested
    if isinstance(allowed, bool):
        return requested if bool(requested) == allowed or not bool(requested) else None
    if isinstance(allowed, str):
        if isinstance(requested, str) and fnmatch.fnmatchcase(requested, allowed):
            return requested
        return None
    if isinstance(allowed, list):
        if not isinstance(requested, list):
            return None
        kept: list[Any] = []
        for item in requested:
            if any(
                (isinstance(a, str) and isinstance(item, str) and fnmatch.fnmatchcase(item, a))
                or item == a
                for a in allowed
            ):
                kept.append(item)
        return kept if kept else None
    if requested == allowed:
        return requested
    return None


def align_entitlements_with_profile(
    profile_plist: Mapping[str, Any],
    *,
    output_entitlements_path: str | Path,
    input_entitlements_path: str | Path | None = None,
    bundle_id: str = "",
    preserve_raw: bool = False,
) -> dict[str, Any]:
    """Extract profile `Entitlements`, expand team/bundle variables, and align (`F27` compatible)."""
    prof_ent_raw = profile_plist.get("Entitlements")
    if not isinstance(prof_ent_raw, dict):
        raise ValueError("Provisioning profile plist lacks 'Entitlements' dictionary")
    prof_ent: dict[str, Any] = dict(prof_ent_raw)

    team_ids = profile_plist.get("TeamIdentifier") or []
    team_id = str(team_ids[0]).strip() if isinstance(team_ids, list) and team_ids else ""
    prefixes = profile_plist.get("ApplicationIdentifierPrefix") or []
    app_prefix = str(prefixes[0]).strip() if isinstance(prefixes, list) and prefixes else team_id
    if app_prefix and not app_prefix.endswith("."):
        app_prefix = f"{app_prefix}."

    eff_bid = bundle_id.strip()
    if not eff_bid:
        prof_app_id = str(prof_ent.get("application-identifier") or "")
        if app_prefix and prof_app_id.startswith(app_prefix):
            tail = prof_app_id[len(app_prefix) :]
            if tail and tail != "*":
                eff_bid = tail

    variables = {
        "AppIdentifierPrefix": app_prefix,
        "TeamIdentifierPrefix": f"{team_id}." if team_id else app_prefix,
        "CFBundleIdentifier": eff_bid,
        "PRODUCT_BUNDLE_IDENTIFIER": eff_bid,
    }

    aligned: dict[str, Any] = {}
    if input_entitlements_path is not None and str(input_entitlements_path).strip():
        src_p = Path(input_entitlements_path)
        if not src_p.is_file():
            raise FileNotFoundError(f"Input entitlements plist not found: {src_p}")
        raw_in = plistlib.loads(src_p.read_bytes())
        if not isinstance(raw_in, dict):
            raise ValueError(f"Input entitlements plist root is not a dictionary: {src_p}")
        expanded_in = _expand_entitlement_value(raw_in, variables)

        if preserve_raw:
            aligned = dict(expanded_in)
        else:
            for key, req_val in expanded_in.items():
                if key in prof_ent:
                    matched = _value_allowed_by_profile_entry(req_val, prof_ent[key])
                    if matched is not None:
                        aligned[key] = matched
                else:
                    log_warn(f"Trimming entitlement key not present in provisioning profile: {key}")

        # Ensure core profile-mandated identifiers are always populated cleanly
        if "application-identifier" not in aligned and "application-identifier" in prof_ent:
            raw_ai = str(prof_ent["application-identifier"])
            if raw_ai.endswith(".*") and app_prefix and eff_bid:
                aligned["application-identifier"] = f"{app_prefix}{eff_bid}"
            else:
                aligned["application-identifier"] = raw_ai
        if "com.apple.developer.team-identifier" not in aligned and team_id:
            aligned["com.apple.developer.team-identifier"] = team_id
        if "get-task-allow" not in aligned and "get-task-allow" in prof_ent:
            aligned["get-task-allow"] = bool(prof_ent["get-task-allow"])
    else:
        for key, val in prof_ent.items():
            if key == "application-identifier" and isinstance(val, str) and val.endswith(".*") and app_prefix and eff_bid:
                aligned[key] = f"{app_prefix}{eff_bid}"
            elif key == "keychain-access-groups" and isinstance(val, list) and app_prefix and eff_bid:
                aligned[key] = [
                    f"{app_prefix}{eff_bid}" if isinstance(v, str) and v.endswith(".*") else v
                    for v in val
                ]
            else:
                aligned[key] = val

    out_p = Path(output_entitlements_path)
    out_p.parent.mkdir(parents=True, exist_ok=True)
    xml_bytes = plistlib.dumps(aligned, fmt=plistlib.FMT_XML, sort_keys=True).replace(b"\r\n", b"\n")
    out_p.write_bytes(xml_bytes)

    return {
        "entitlements_path": str(out_p.resolve()),
        "entitlements": aligned,
        "team_id": team_id,
        "app_identifier_prefix": app_prefix,
    }


def _find_matching_active_profile(
    *,
    token: str,
    bundle_id: str,
    profile_type: str,
    profile_name: str = "",
    opener: Any = None,
) -> dict[str, Any] | None:
    q_type = urllib.parse.quote(profile_type.strip())
    url = (
        f"{ASC_API_BASE}/profiles?"
        f"filter[profileState]=ACTIVE&filter[profileType]={q_type}&include=bundleId&limit=50"
    )
    resp = _asc_json_request(url, token=token, method="GET", opener=opener)
    included = resp.get("included") or []
    bid_map: dict[str, str] = {}
    for inc in included:
        if isinstance(inc, dict) and inc.get("type") == "bundleIds":
            bid_map[str(inc.get("id") or "")] = str(
                (inc.get("attributes") or {}).get("identifier") or ""
            ).strip()

    want_bid = bundle_id.strip()
    want_name = profile_name.strip()
    for item in resp.get("data") or []:
        if not isinstance(item, dict):
            continue
        attrs = item.get("attributes") or {}
        if want_name and str(attrs.get("name") or "").strip() != want_name:
            continue
        rel_bid_id = str(
            ((item.get("relationships") or {}).get("bundleId") or {}).get("data", {}).get("id") or ""
        )
        matched_bid = bid_map.get(rel_bid_id, "")
        if matched_bid == want_bid or (matched_bid.endswith(".*") and fnmatch.fnmatchcase(want_bid, matched_bid)):
            if attrs.get("profileContent"):
                return item
    return None


def provision_and_align(
    *,
    bundle_id: str,
    key_id: str = "",
    issuer_id: str = "",
    private_key: str = "",
    profile_type: str = "IOS_APP_STORE",
    profile_name: str = "",
    certificate_type: str = "IOS_DISTRIBUTION",
    device_udid: str = "",
    device_name: str = "Apple Cross Device",
    p12_password: str = "",
    reuse_existing_profile: bool = True,
    create_certificate: bool = False,
    entitlements_in: str = "",
    entitlements_out: str = "",
    preserve_raw_entitlements: bool = False,
    output_dir: str = "",
    opener: Any = None,
    jwt_builder: Callable[..., str] | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Auto-fetch or create `.mobileprovision` via ASC v1 and emit aligned `F27` entitlements plist."""
    if not bundle_id.strip():
        raise ValueError("bundle-id is required for provisioning")

    creds = resolve_asc_credentials(
        key_id=key_id,
        issuer_id=issuer_id,
        private_key=private_key,
        environ=environ,
    )
    out_root = (
        Path(os.path.abspath(output_dir.strip()))
        if output_dir.strip()
        else get_work_dir(prefix="asc-provision-", register_scrub=True)
    )
    out_root.mkdir(parents=True, exist_ok=True)
    register_scrub_path(out_root)

    ext = "provisionprofile" if "MAC" in profile_type.upper() else "mobileprovision"
    prof_path = out_root / f"embedded.{ext}"
    p12_path = ""
    cert_id = ""

    fetched_existing = False
    if reuse_existing_profile and not create_certificate:
        token = _require_asc_token(
            key_id=creds["key_id"],
            issuer_id=creds["issuer_id"],
            private_key=creds["private_key"],
            environ=environ,
            jwt_builder=jwt_builder,
        )
        matched = _find_matching_active_profile(
            token=token,
            bundle_id=bundle_id,
            profile_type=profile_type,
            profile_name=profile_name,
            opener=opener,
        )
        if matched is not None:
            prof_b64 = str((matched.get("attributes") or {}).get("profileContent") or "")
            prof_path.write_bytes(base64.b64decode(prof_b64))
            register_scrub_path(prof_path)
            fetched_existing = True
            log_info(
                f"Fetched active provisioning profile {matched.get('attributes', {}).get('name')!r} "
                f"for {bundle_id}"
            )

    if not fetched_existing:
        eff_p12_pw = p12_password if p12_password != "" else creds["p12_password"]
        mask_secret(eff_p12_pw)
        prov_res = provision_via_app_store_connect(
            key_id=creds["key_id"],
            issuer_id=creds["issuer_id"],
            private_key_input=creds["private_key"],
            bundle_id=bundle_id,
            out_dir=out_root,
            profile_name=profile_name,
            profile_type=profile_type,
            certificate_type=certificate_type,
            device_udid=device_udid,
            device_name=device_name,
            p12_password=eff_p12_pw,
            opener=opener,
        )
        prof_path = Path(prov_res["mobileprovision_path"])
        p12_path = prov_res.get("p12_path", "")
        cert_id = prov_res.get("certificate_id", "")
        for p_item in (prof_path, p12_path, prov_res.get("private_key_pem_path", "")):
            if p_item:
                register_scrub_path(p_item)

    prof_plist = extract_mobileprovision_plist(prof_path)
    eff_ent_out = (
        Path(os.path.abspath(entitlements_out.strip()))
        if entitlements_out.strip()
        else (out_root / "aligned.entitlements.plist")
    )
    aligned_res = align_entitlements_with_profile(
        prof_plist,
        output_entitlements_path=eff_ent_out,
        input_entitlements_path=entitlements_in.strip() or None,
        bundle_id=bundle_id,
        preserve_raw=preserve_raw_entitlements,
    )

    return {
        "mobileprovision-path": str(prof_path.resolve()),
        "entitlements-path": aligned_res["entitlements_path"],
        "team-id": aligned_res["team_id"],
        "profile-uuid": str(prof_plist.get("UUID") or ""),
        "profile-name": str(prof_plist.get("Name") or ""),
        "p12-path": p12_path,
        "certificate-id": cert_id,
    }


def run_provision() -> dict[str, str]:
    """GitHub Action & `src.cli` entrypoint for `provision` (`actions/provision`)."""
    bundle_id = get_input("bundle-id", "")
    if not bundle_id:
        raise ValueError("provision requires input 'bundle-id'.")
    res = provision_and_align(
        bundle_id=bundle_id,
        key_id=get_input("app-store-connect-key-id", ""),
        issuer_id=get_input("app-store-connect-issuer-id", ""),
        private_key=get_input("app-store-connect-private-key", ""),
        profile_type=get_input("profile-type", "IOS_APP_STORE"),
        profile_name=get_input("profile-name", ""),
        certificate_type=get_input("certificate-type", "IOS_DISTRIBUTION"),
        device_udid=get_input("device-udid", ""),
        device_name=get_input("device-name", "Apple Cross Device"),
        p12_password=get_input("p12-password", ""),
        reuse_existing_profile=get_bool_input("reuse-existing-profile", True),
        create_certificate=get_bool_input("create-certificate", False),
        entitlements_in=get_input("entitlements-in", ""),
        entitlements_out=get_input("entitlements-out", ""),
        preserve_raw_entitlements=get_bool_input("preserve-raw-entitlements", False),
        output_dir=get_input("output-dir", ""),
    )
    for key, val in res.items():
        set_github_output(key, val)
    log_info(
        f"Provisioned {bundle_id}: profile={res['mobileprovision-path']}, "
        f"entitlements={res['entitlements-path']}"
    )
    return res


# ---------------------------------------------------------------------------
# Task 4b: Pure-HTTPS Concurrent Chunked TestFlight Uploader (`v1/buildUploads`)
# ---------------------------------------------------------------------------


def _inspect_xar_pkg_metadata(pkg_path: Path) -> dict[str, str]:
    """Read bundle_id and version from a flat macOS `.pkg` XAR archive (`Distribution`/`PackageInfo`)."""
    raw = pkg_path.read_bytes()
    if len(raw) < 28 or raw[:4] != _XAR_MAGIC:
        raise AscUploadError(f"Invalid macOS .pkg (missing 'xar!' XAR header): {pkg_path}")
    hdr_size, _ver, toc_comp_len, _toc_uncomp_len, _cksum = struct.unpack_from(">HHQQI", raw, 4)
    toc_start = hdr_size
    toc_end = toc_start + toc_comp_len
    if toc_end > len(raw):
        raise AscUploadError(f"Truncated XAR TOC in {pkg_path}")
    toc_xml = zlib.decompress(raw[toc_start:toc_end]).decode("utf-8", errors="replace")
    root = ET.fromstring(toc_xml)
    heap_base = toc_end

    def _read_xar_file(file_elem: ET.Element) -> bytes:
        data_el = file_elem.find("data")
        if data_el is None:
            return b""
        off = int(data_el.findtext("offset", "0"))
        length = int(data_el.findtext("length", "0"))
        enc_el = data_el.find("encoding")
        style = enc_el.attrib.get("style", "") if enc_el is not None else ""
        blob = raw[heap_base + off : heap_base + off + length]
        if "gzip" in style or "zlib" in style:
            return zlib.decompress(blob)
        return blob

    bundle_id = ""
    short_version = ""
    build_number = ""

    for f_el in root.iter("file"):
        name = (f_el.findtext("name") or "").strip()
        if name in ("Distribution", "PackageInfo"):
            content = _read_xar_file(f_el).decode("utf-8", errors="replace")
            if name == "Distribution":
                pkg_ref = re.search(r'<pkg-ref[^>]+id="([^"]+)"[^>]*version="([^"]+)"', content)
                if pkg_ref:
                    bundle_id = bundle_id or pkg_ref.group(1)
                    short_version = short_version or pkg_ref.group(2)
                prod = re.search(r'<product[^>]+id="([^"]+)"[^>]*version="([^"]+)"', content)
                if prod:
                    bundle_id = prod.group(1)
                    short_version = prod.group(2)
            elif name == "PackageInfo":
                id_m = re.search(r'identifier="([^"]+)"', content)
                ver_m = re.search(r'version="([^"]+)"', content)
                if id_m and not bundle_id:
                    bundle_id = id_m.group(1)
                if ver_m and not short_version:
                    short_version = ver_m.group(1)
                bv_m = re.search(r'CFBundleVersion="([^"]+)"', content)
                if bv_m and not build_number:
                    build_number = bv_m.group(1)

    return {
        "platform": "MAC_OS",
        "uti": "com.apple.pkg",
        "bundle_id": bundle_id,
        "short_version": short_version,
        "build_number": build_number or short_version or "1",
    }


def inspect_upload_artifact(artifact_path: str | Path, *, platform_override: str = "auto") -> dict[str, Any]:
    """Inspect an iOS `.ipa` or macOS `.pkg` artifact for ASC `v1/buildUploads` metadata & hashes."""
    p = Path(os.path.abspath(str(artifact_path)))
    if not p.is_file():
        raise FileNotFoundError(f"Upload artifact not found: {p}")

    ext = p.suffix.lower()
    if ext == ".ipa":
        with zipfile.ZipFile(p, "r") as zf:
            plists = [
                n
                for n in zf.namelist()
                if n.startswith("Payload/") and n.count("/") == 2 and n.endswith(".app/Info.plist")
            ]
            if not plists:
                raise AscUploadError(f"Invalid .ipa (missing Payload/<App>.app/Info.plist): {p}")
            info = plistlib.loads(zf.read(plists[0]))
        meta: dict[str, Any] = {
            "platform": "IOS",
            "uti": "com.apple.ipa",
            "bundle_id": str(info.get("CFBundleIdentifier") or "").strip(),
            "short_version": str(info.get("CFBundleShortVersionString") or "1.0.0").strip(),
            "build_number": str(info.get("CFBundleVersion") or "1").strip(),
        }
    elif ext == ".pkg":
        meta = _inspect_xar_pkg_metadata(p)
    else:
        raise AscUploadError(f"Unsupported upload artifact extension {ext!r}; expected .ipa or .pkg")

    plat_ov = (platform_override or "auto").strip().upper()
    if plat_ov and plat_ov != "AUTO":
        if plat_ov not in ("IOS", "MAC_OS"):
            raise ValueError(f"Unsupported platform {platform_override!r}; expected auto, IOS, or MAC_OS")
        meta["platform"] = plat_ov

    sha256_h = hashlib.sha256()
    md5_h = hashlib.md5()
    total_size = 0
    with open(p, "rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            sha256_h.update(chunk)
            md5_h.update(chunk)
            total_size += len(chunk)

    meta["file_path"] = str(p)
    meta["file_name"] = p.name
    meta["file_size"] = total_size
    meta["sha256"] = sha256_h.hexdigest().lower()
    meta["md5"] = md5_h.hexdigest().lower()
    return meta


def resolve_next_build_number(
    *,
    token: str,
    app_id: str,
    short_version: str,
    base_build_number: str = "1",
    environ: Mapping[str, str] | None = None,
    opener: Any = None,
) -> str:
    """Query ASC highest existing build number and apply `GITHUB_RUN_ATTEMPT` collision protection."""
    env = os.environ if environ is None else environ
    q_ver = urllib.parse.quote(short_version.strip())
    q_app = urllib.parse.quote(app_id.strip())
    url = (
        f"{ASC_API_BASE}/builds?"
        f"filter[app]={q_app}&filter[preReleaseVersion.version]={q_ver}&limit=50"
    )
    resp = _asc_json_request(url, token=token, method="GET", opener=opener)

    highest_existing = 0
    for item in resp.get("data") or []:
        if not isinstance(item, dict):
            continue
        raw_v = str((item.get("attributes") or {}).get("version") or "").strip()
        # Extract leading integer component (e.g. "42" or "42.1" -> 42)
        m = re.match(r"^(\d+)", raw_v)
        if m:
            highest_existing = max(highest_existing, int(m.group(1)))

    base_m = re.match(r"^(\d+)", str(base_build_number).strip())
    base_int = int(base_m.group(1)) if base_m else 1

    raw_run_num = env.get("GITHUB_RUN_NUMBER", "").strip()
    run_num = int(raw_run_num) if raw_run_num.isdigit() else 0

    raw_attempt = env.get("GITHUB_RUN_ATTEMPT", "1").strip()
    run_attempt = int(raw_attempt) if raw_attempt.isdigit() and int(raw_attempt) >= 1 else 1

    candidate = max(highest_existing + 1, base_int, run_num)
    if run_attempt > 1:
        # Collision protection on GitHub Actions workflow re-runs: monotonically offset attempt > 1
        candidate = candidate + (run_attempt - 1)
    return str(candidate)


def _upload_single_chunk(
    *,
    artifact_path: Path,
    operation: Mapping[str, Any],
    max_retries: int = 5,
    base_delay: float = 0.5,
    opener: Any = None,
) -> dict[str, Any]:
    """Upload one pre-signed chunk slice via HTTP PUT with exponential retry (zero Bearer token leak)."""
    method = str(operation.get("method") or "PUT").strip().upper()
    url = validate_https_url(str(operation.get("url") or ""), "upload-operation-url")
    offset = int(operation.get("offset", 0))
    length = int(operation.get("length", 0))
    headers: dict[str, str] = {"User-Agent": "apple-cross-action/2.0"}
    for hdr in operation.get("requestHeaders") or []:
        if isinstance(hdr, dict) and hdr.get("name"):
            headers[str(hdr["name"])] = str(hdr.get("value", ""))
    headers.setdefault("Content-Length", str(length))

    with open(artifact_path, "rb") as fh:
        fh.seek(offset)
        payload = fh.read(length)
    if len(payload) != length:
        raise AscUploadError(
            f"Short read for chunk offset={offset} length={length}: read {len(payload)} bytes"
        )

    open_fn = opener or urllib.request.urlopen
    attempt = 0
    while True:
        req = urllib.request.Request(url, data=payload, headers=headers, method=method)
        try:
            with open_fn(req, timeout=180) as resp:
                status = getattr(resp, "status", None)
                if status is None and hasattr(resp, "getcode"):
                    status = resp.getcode()
                etag = ""
                resp_hdrs = getattr(resp, "headers", None)
                if resp_hdrs is not None and hasattr(resp_hdrs, "get"):
                    etag = str(resp_hdrs.get("ETag") or "").strip()
                if status is not None and not (200 <= int(status) < 300):
                    raise AscUploadError(
                        f"Chunk upload failed with HTTP {status} at offset={offset} ({redact_url(url)})"
                    )
                return {
                    "offset": offset,
                    "length": length,
                    "status": int(status) if status is not None else 200,
                    "etag": etag,
                }
        except urllib.error.HTTPError as err:
            if err.code in DEFAULT_RETRY_STATUSES and attempt < max_retries:
                delay = base_delay * (2**attempt)
                log_warn(
                    f"HTTP {err.code} uploading chunk offset={offset}; retrying in {delay:.1f}s "
                    f"({attempt + 1}/{max_retries})"
                )
                err.close()
                time.sleep(delay)
                attempt += 1
                continue
            raise
        except (urllib.error.URLError, TimeoutError, OSError) as err:
            if attempt < max_retries:
                delay = base_delay * (2**attempt)
                log_warn(
                    f"Network error ({err}) uploading chunk offset={offset}; retrying in {delay:.1f}s "
                    f"({attempt + 1}/{max_retries})"
                )
                time.sleep(delay)
                attempt += 1
                continue
            raise


def _resolve_app_id(token: str, bundle_id: str, *, opener: Any = None) -> str:
    q = urllib.parse.quote(bundle_id.strip())
    resp = _asc_json_request(f"{ASC_API_BASE}/apps?filter[bundleId]={q}", token=token, opener=opener)
    for item in resp.get("data") or []:
        if isinstance(item, dict) and (item.get("attributes") or {}).get("bundleId") == bundle_id.strip():
            return str(item["id"])
    raise AscUploadError(f"App Store Connect app not found for bundleId={bundle_id!r}")


def _parse_group_list(raw: str | Sequence[str]) -> list[str]:
    if isinstance(raw, str):
        items = [t.strip() for t in raw.replace(",", "\n").splitlines() if t.strip()]
    else:
        items = [str(t).strip() for t in raw if str(t).strip()]
    return list(dict.fromkeys(items))


def _attach_whats_new_localizations(
    *,
    token: str,
    build_id: str,
    whats_new: str | Mapping[str, str],
    default_locale: str = "en-US",
    opener: Any = None,
) -> list[str]:
    notes_map: dict[str, str] = {}
    if isinstance(whats_new, Mapping):
        notes_map = {str(k).strip(): str(v).strip() for k, v in whats_new.items() if str(v).strip()}
    else:
        raw = str(whats_new or "").strip()
        if not raw:
            return []
        if raw.startswith("{"):
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    notes_map = {str(k).strip(): str(v).strip() for k, v in parsed.items() if str(v).strip()}
            except json.JSONDecodeError:
                notes_map = {default_locale: raw}
        else:
            notes_map = {default_locale: raw}

    if not notes_map:
        return []

    existing_resp = _asc_json_request(
        f"{ASC_API_BASE}/builds/{urllib.parse.quote(build_id)}/betaBuildLocalizations",
        token=token,
        opener=opener,
    )
    existing_by_locale: dict[str, str] = {}
    for item in existing_resp.get("data") or []:
        if isinstance(item, dict):
            loc = str((item.get("attributes") or {}).get("locale") or "").strip()
            if loc:
                existing_by_locale[loc] = str(item["id"])

    updated_locales: list[str] = []
    for loc, text in notes_map.items():
        if loc in existing_by_locale:
            loc_id = existing_by_locale[loc]
            _asc_json_request(
                f"{ASC_API_BASE}/betaBuildLocalizations/{urllib.parse.quote(loc_id)}",
                token=token,
                method="PATCH",
                payload={
                    "data": {
                        "type": "betaBuildLocalizations",
                        "id": loc_id,
                        "attributes": {"whatsNew": text},
                    }
                },
                opener=opener,
            )
        else:
            _asc_json_request(
                f"{ASC_API_BASE}/betaBuildLocalizations",
                token=token,
                method="POST",
                payload={
                    "data": {
                        "type": "betaBuildLocalizations",
                        "attributes": {"locale": loc, "whatsNew": text},
                        "relationships": {
                            "build": {"data": {"type": "builds", "id": build_id}}
                        },
                    }
                },
                opener=opener,
            )
        updated_locales.append(loc)
    return updated_locales


def _attach_testflight_groups(
    *,
    token: str,
    app_id: str,
    build_id: str,
    groups: Sequence[str],
    opener: Any = None,
) -> list[str]:
    want = _parse_group_list(groups)
    if not want:
        return []
    resp = _asc_json_request(
        f"{ASC_API_BASE}/apps/{urllib.parse.quote(app_id)}/betaGroups?limit=100",
        token=token,
        opener=opener,
    )
    by_id: dict[str, str] = {}
    by_name_lower: dict[str, str] = {}
    for g in resp.get("data") or []:
        if not isinstance(g, dict):
            continue
        gid = str(g.get("id") or "").strip()
        gname = str((g.get("attributes") or {}).get("name") or "").strip()
        if gid:
            by_id[gid] = gid
        if gname and gid:
            by_name_lower[gname.lower()] = gid

    attached_ids: list[str] = []
    for target in want:
        gid = by_id.get(target) or by_name_lower.get(target.lower())
        if not gid:
            raise AscUploadError(
                f"TestFlight beta group {target!r} not found for app_id={app_id}"
            )
        _asc_json_request(
            f"{ASC_API_BASE}/betaGroups/{urllib.parse.quote(gid)}/relationships/builds",
            token=token,
            method="POST",
            payload={"data": [{"type": "builds", "id": build_id}]},
            opener=opener,
        )
        attached_ids.append(gid)
    return attached_ids


def poll_build_processing(
    *,
    token: str,
    upload_id: str,
    app_id: str,
    short_version: str,
    build_number: str,
    timeout_seconds: float = 900.0,
    interval_seconds: float = 15.0,
    opener: Any = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, str]:
    """Poll ASC `v1/buildUploads/{id}` and `v1/builds` until processingState reaches VALID."""
    deadline = time.monotonic() + max(timeout_seconds, 1.0)
    last_state = "PROCESSING"
    build_id = ""

    while True:
        up_resp = _asc_json_request(
            f"{ASC_API_BASE}/buildUploads/{urllib.parse.quote(upload_id)}",
            token=token,
            opener=opener,
        )
        up_attrs = (up_resp.get("data") or {}).get("attributes") or {}
        up_state_obj = up_attrs.get("state") or {}
        up_state = str(
            up_state_obj.get("state") if isinstance(up_state_obj, dict) else up_state_obj or ""
        ).upper()
        if up_state == "FAILED":
            errs = up_state_obj.get("errors") if isinstance(up_state_obj, dict) else []
            raise AscUploadError(f"ASC buildUpload {upload_id} FAILED: {errs}")

        # Check build resource processingState
        q_app = urllib.parse.quote(app_id)
        q_ver = urllib.parse.quote(short_version)
        q_bnd = urllib.parse.quote(build_number)
        b_resp = _asc_json_request(
            f"{ASC_API_BASE}/builds?filter[app]={q_app}"
            f"&filter[preReleaseVersion.version]={q_ver}&filter[version]={q_bnd}&limit=5",
            token=token,
            opener=opener,
        )
        builds = b_resp.get("data") or []
        if builds:
            b_item = builds[0]
            build_id = str(b_item.get("id") or "")
            pstate = str((b_item.get("attributes") or {}).get("processingState") or "").upper()
            last_state = pstate or up_state or "PROCESSING"
            if pstate == "VALID":
                return {"build_id": build_id, "processing_state": "VALID"}
            if pstate in ("INVALID", "FAILED"):
                raise AscUploadError(
                    f"ASC build {build_id} entered terminal processingState={pstate}"
                )
        elif up_state == "COMPLETE":
            last_state = "COMPLETE"

        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"Timed out after {timeout_seconds}s waiting for ASC build processing "
                f"(upload_id={upload_id}, last_state={last_state})"
            )
        sleep_fn(interval_seconds)


def upload_to_testflight(
    *,
    artifact_path: str | Path,
    platform: str = "auto",
    app_id: str = "",
    bundle_id: str = "",
    short_version: str = "",
    build_number: str = "",
    auto_build_number: bool = False,
    upload_id: str = "",
    key_id: str = "",
    issuer_id: str = "",
    private_key: str = "",
    concurrency: int = 4,
    max_retries: int = 5,
    wait_for_processing: bool = True,
    poll_timeout_seconds: float = 900.0,
    poll_interval_seconds: float = 15.0,
    testflight_groups: str | Sequence[str] = "",
    whats_new: str | Mapping[str, str] = "",
    locale: str = "en-US",
    opener: Any = None,
    jwt_builder: Callable[..., str] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Pure-HTTPS concurrent chunked ASC `v1/buildUploads` + `v1/buildUploadFiles` uploader."""
    meta = inspect_upload_artifact(artifact_path, platform_override=platform)
    eff_bundle_id = bundle_id.strip() or str(meta["bundle_id"])
    eff_short_ver = short_version.strip() or str(meta["short_version"]) or "1.0.0"
    eff_build_num = build_number.strip() or str(meta["build_number"]) or "1"
    eff_platform = str(meta["platform"])

    token = _require_asc_token(
        key_id=key_id,
        issuer_id=issuer_id,
        private_key=private_key,
        environ=environ,
        jwt_builder=jwt_builder,
    )

    eff_app_id = app_id.strip()
    if not eff_app_id:
        if not eff_bundle_id:
            raise AscUploadError("Provide either 'app-id' or 'bundle-id' (not found inside artifact).")
        eff_app_id = _resolve_app_id(token, eff_bundle_id, opener=opener)

    if auto_build_number and not upload_id.strip():
        eff_build_num = resolve_next_build_number(
            token=token,
            app_id=eff_app_id,
            short_version=eff_short_ver,
            base_build_number=eff_build_num,
            environ=environ,
            opener=opener,
        )
        log_info(f"Resolved collision-safe build number: {eff_build_num}")

    # 1. Create or resume buildUploads & buildUploadFiles
    eff_upload_id = upload_id.strip()
    upload_file_id = ""
    upload_ops: list[dict[str, Any]] = []
    already_committed = False

    if eff_upload_id:
        log_info(f"Resuming existing ASC buildUpload: {eff_upload_id}")
        _asc_json_request(
            f"{ASC_API_BASE}/buildUploads/{urllib.parse.quote(eff_upload_id)}",
            token=token,
            opener=opener,
        )
        files_resp = _asc_json_request(
            f"{ASC_API_BASE}/buildUploads/{urllib.parse.quote(eff_upload_id)}/buildUploadFiles",
            token=token,
            opener=opener,
        )
        existing_files = files_resp.get("data") or []
        if existing_files:
            f_item = existing_files[0]
            upload_file_id = str(f_item["id"])
            f_attrs = f_item.get("attributes") or {}
            if bool(f_attrs.get("uploaded")):
                already_committed = True
            else:
                upload_ops = list(f_attrs.get("uploadOperations") or [])
    else:
        create_up = _asc_json_request(
            f"{ASC_API_BASE}/buildUploads",
            token=token,
            method="POST",
            payload={
                "data": {
                    "type": "buildUploads",
                    "attributes": {
                        "cfBundleShortVersionString": eff_short_ver,
                        "cfBundleVersion": eff_build_num,
                        "platform": eff_platform,
                    },
                    "relationships": {
                        "app": {"data": {"type": "apps", "id": eff_app_id}}
                    },
                }
            },
            opener=opener,
        )
        eff_upload_id = str(create_up["data"]["id"])

    if not upload_file_id:
        create_file = _asc_json_request(
            f"{ASC_API_BASE}/buildUploadFiles",
            token=token,
            method="POST",
            payload={
                "data": {
                    "type": "buildUploadFiles",
                    "attributes": {
                        "assetType": "ASSET",
                        "fileName": meta["file_name"],
                        "fileSize": int(meta["file_size"]),
                        "uti": meta["uti"],
                    },
                    "relationships": {
                        "buildUpload": {"data": {"type": "buildUploads", "id": eff_upload_id}}
                    },
                }
            },
            opener=opener,
        )
        upload_file_id = str(create_file["data"]["id"])
        upload_ops = list((create_file["data"].get("attributes") or {}).get("uploadOperations") or [])

    # 2. Concurrent chunked HTTPS upload of remaining operations
    art_p = Path(meta["file_path"])
    uploaded_chunks = 0
    if not already_committed:
        pending_ops = [op for op in upload_ops if not bool(op.get("uploaded"))]
        workers = max(1, min(int(concurrency), max(len(pending_ops), 1)))
        log_info(
            f"Uploading {len(pending_ops)} chunk(s) ({meta['file_size']} bytes) "
            f"for {eff_platform} via {workers} worker(s)..."
        )
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [
                pool.submit(
                    _upload_single_chunk,
                    artifact_path=art_p,
                    operation=op,
                    max_retries=max_retries,
                    opener=opener,
                )
                for op in pending_ops
            ]
            for fut in concurrent.futures.as_completed(futs):
                fut.result()
                uploaded_chunks += 1

        # 3. Commit buildUploadFile with SHA-256 + MD5 checksums
        _asc_json_request(
            f"{ASC_API_BASE}/buildUploadFiles/{urllib.parse.quote(upload_file_id)}",
            token=token,
            method="PATCH",
            payload={
                "data": {
                    "type": "buildUploadFiles",
                    "id": upload_file_id,
                    "attributes": {
                        "uploaded": True,
                        "sourceFileChecksums": {
                            "file": {"hash": meta["sha256"], "algorithm": "SHA_256"},
                            "composite": {"hash": meta["md5"], "algorithm": "MD5"},
                        },
                    },
                }
            },
            opener=opener,
        )

    # 4. Poll build processing state & attach TestFlight groups + whats-new notes
    build_id = ""
    processing_state = "UPLOADED"
    attached_groups: list[str] = []
    updated_locales: list[str] = []

    if wait_for_processing or testflight_groups or whats_new:
        poll_res = poll_build_processing(
            token=token,
            upload_id=eff_upload_id,
            app_id=eff_app_id,
            short_version=eff_short_ver,
            build_number=eff_build_num,
            timeout_seconds=poll_timeout_seconds,
            interval_seconds=poll_interval_seconds,
            opener=opener,
            sleep_fn=sleep_fn,
        )
        build_id = poll_res["build_id"]
        processing_state = poll_res["processing_state"]

        if build_id and whats_new:
            updated_locales = _attach_whats_new_localizations(
                token=token,
                build_id=build_id,
                whats_new=whats_new,
                default_locale=locale,
                opener=opener,
            )
        if build_id and testflight_groups:
            attached_groups = _attach_testflight_groups(
                token=token,
                app_id=eff_app_id,
                build_id=build_id,
                groups=testflight_groups,
                opener=opener,
            )

    return {
        "upload-id": eff_upload_id,
        "upload-file-id": upload_file_id,
        "build-id": build_id,
        "build-number": eff_build_num,
        "processing-state": processing_state,
        "platform": eff_platform,
        "sha256": meta["sha256"],
        "chunks-uploaded": uploaded_chunks,
        "testflight-groups-attached": ",".join(attached_groups),
        "localized-whats-new": ",".join(updated_locales),
    }


def run() -> dict[str, Any]:
    """GitHub Action & `src.cli` entrypoint for `upload-testflight` (`actions/upload-testflight`)."""
    artifact_path = get_input("artifact-path", "")
    if not artifact_path:
        raise ValueError("upload-testflight requires input 'artifact-path'.")
    res = upload_to_testflight(
        artifact_path=artifact_path,
        platform=get_input("platform", "auto"),
        app_id=get_input("app-id", ""),
        bundle_id=get_input("bundle-id", ""),
        short_version=get_input("short-version", ""),
        build_number=get_input("build-number", ""),
        auto_build_number=get_bool_input("auto-build-number", False),
        upload_id=get_input("upload-id", ""),
        key_id=get_input("app-store-connect-key-id", ""),
        issuer_id=get_input("app-store-connect-issuer-id", ""),
        private_key=get_input("app-store-connect-private-key", ""),
        concurrency=int(get_input("concurrency", "4") or "4"),
        max_retries=int(get_input("max-retries", "5") or "5"),
        wait_for_processing=get_bool_input("wait-for-processing", True),
        poll_timeout_seconds=float(get_input("poll-timeout-seconds", "900") or "900"),
        poll_interval_seconds=float(get_input("poll-interval-seconds", "15") or "15"),
        testflight_groups=get_input("testflight-groups", ""),
        whats_new=get_input("whats-new", ""),
        locale=get_input("locale", "en-US"),
    )
    for key in (
        "upload-id",
        "upload-file-id",
        "build-id",
        "build-number",
        "processing-state",
        "platform",
        "sha256",
        "testflight-groups-attached",
    ):
        set_github_output(key, str(res.get(key, "")))
    log_info(
        f"Uploaded {res['platform']} build {res['build-number']} "
        f"(upload_id={res['upload-id']}, state={res['processing-state']})"
    )
    return res


def main(argv: list[str] | None = None) -> int:
    """Standalone CLI entrypoint (`python -m src.asc_upload <provision|upload-testflight>`)."""
    parser = argparse.ArgumentParser(
        description="Zero-Keychain App Store Connect provisioning & pure-HTTPS TestFlight uploader"
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_prov = sub.add_parser("provision", help="Fetch or create .mobileprovision and align entitlements")
    p_prov.add_argument("--bundle-id", required=True)
    p_prov.add_argument("--key-id", default="")
    p_prov.add_argument("--issuer-id", default="")
    p_prov.add_argument("--private-key", default="")
    p_prov.add_argument("--profile-type", default="IOS_APP_STORE")
    p_prov.add_argument("--profile-name", default="")
    p_prov.add_argument("--certificate-type", default="IOS_DISTRIBUTION")
    p_prov.add_argument("--device-udid", default="")
    p_prov.add_argument("--no-reuse-existing", action="store_true")
    p_prov.add_argument("--create-certificate", action="store_true")
    p_prov.add_argument("--entitlements-in", default="")
    p_prov.add_argument("--entitlements-out", default="")
    p_prov.add_argument("--preserve-raw-entitlements", action="store_true")
    p_prov.add_argument("--output-dir", default="")

    p_up = sub.add_parser("upload-testflight", help="Upload .ipa or .pkg via ASC v1/buildUploads")
    p_up.add_argument("--artifact-path", required=True)
    p_up.add_argument("--platform", default="auto")
    p_up.add_argument("--app-id", default="")
    p_up.add_argument("--bundle-id", default="")
    p_up.add_argument("--short-version", default="")
    p_up.add_argument("--build-number", default="")
    p_up.add_argument("--auto-build-number", action="store_true")
    p_up.add_argument("--upload-id", default="")
    p_up.add_argument("--key-id", default="")
    p_up.add_argument("--issuer-id", default="")
    p_up.add_argument("--private-key", default="")
    p_up.add_argument("--concurrency", type=int, default=4)
    p_up.add_argument("--max-retries", type=int, default=5)
    p_up.add_argument("--no-wait", action="store_true")
    p_up.add_argument("--poll-timeout-seconds", type=float, default=900.0)
    p_up.add_argument("--poll-interval-seconds", type=float, default=15.0)
    p_up.add_argument("--testflight-groups", default="")
    p_up.add_argument("--whats-new", default="")
    p_up.add_argument("--locale", default="en-US")

    args = parser.parse_args(argv)
    try:
        if args.cmd == "provision":
            res = provision_and_align(
                bundle_id=args.bundle_id,
                key_id=args.key_id,
                issuer_id=args.issuer_id,
                private_key=args.private_key,
                profile_type=args.profile_type,
                profile_name=args.profile_name,
                certificate_type=args.certificate_type,
                device_udid=args.device_udid,
                reuse_existing_profile=not args.no_reuse_existing,
                create_certificate=args.create_certificate,
                entitlements_in=args.entitlements_in,
                entitlements_out=args.entitlements_out,
                preserve_raw_entitlements=args.preserve_raw_entitlements,
                output_dir=args.output_dir,
            )
            print(json.dumps(res, indent=2))
            return 0

        res = upload_to_testflight(
            artifact_path=args.artifact_path,
            platform=args.platform,
            app_id=args.app_id,
            bundle_id=args.bundle_id,
            short_version=args.short_version,
            build_number=args.build_number,
            auto_build_number=args.auto_build_number,
            upload_id=args.upload_id,
            key_id=args.key_id,
            issuer_id=args.issuer_id,
            private_key=args.private_key,
            concurrency=args.concurrency,
            max_retries=args.max_retries,
            wait_for_processing=not args.no_wait,
            poll_timeout_seconds=args.poll_timeout_seconds,
            poll_interval_seconds=args.poll_interval_seconds,
            testflight_groups=args.testflight_groups,
            whats_new=args.whats_new,
            locale=args.locale,
        )
        print(json.dumps(res, indent=2))
        return 0
    except Exception as exc:
        log_error(str(exc))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
