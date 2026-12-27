"""Unit tests for v1.1.0 security hardening, linkage/entitlements hooks, and aarch64 guards."""

from __future__ import annotations

import base64
import os
import platform
import struct
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import src.codesign_shim as shim
import src.package_macos as pkg
import src.pkg_builder as pkg_builder
import src.setup_kotlin_native as skn
import src.verify_artifacts as va


def _build_minimal_signed_macho64() -> bytes:
    cmds = bytearray()
    minos = (13 << 16) | (0 << 8)
    sdk = (15 << 16) | (0 << 8)
    cmds.extend(struct.pack("<IIIIII", va.LC_BUILD_VERSION, 24, va.PLATFORM_MACOS, minos, sdk, 0))
    sig_payload = b"\xfa\xde\x0c\xc0" + b"\x00" * 28
    sig_offset = 32 + 24 + 16
    cmds.extend(struct.pack("<IIII", va.LC_CODE_SIGNATURE, 16, sig_offset, len(sig_payload)))
    header = struct.pack("<IiiIIIII", va.MH_MAGIC_64, va.CPU_TYPE_ARM64, 0, va.MH_EXECUTE, 2, len(cmds), 0, 0)
    return bytes(header + cmds + sig_payload)


def test_codesign_shim_uses_password_file_never_cli_arg_and_scrubs_on_success_and_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    p12 = tmp_path / "devid.p12"
    p12.write_bytes(b"FAKE-P12")
    app = tmp_path / "Demo.app"
    app.mkdir()

    secret_pw = "SuperSecret-P12-Pass-98765!"
    scrub_manifest = tmp_path / ".scrub-manifest"

    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("MACOS_CROSS_SCRUB_MANIFEST", str(scrub_manifest))
    monkeypatch.setenv("MACOS_CROSS_P12_FILE", str(p12))
    monkeypatch.setenv("MACOS_CROSS_P12_PASSWORD", secret_pw)
    monkeypatch.delenv("MACOS_CROSS_P12_PASSWORD_FILE", raising=False)
    monkeypatch.setattr(shim, "_find_rcodesign", lambda environ=None: "/usr/local/bin/rcodesign")

    # 1. Success path: argv MUST NOT contain --p12-password or raw secret; file exists during call and is deleted after.
    observed_pw_files: list[Path] = []

    def _fake_run_ok(cmd, check=False, **kwargs):
        assert "--p12-password" not in cmd
        assert secret_pw not in cmd
        assert all(secret_pw not in tok for tok in cmd)
        idx = cmd.index("--p12-password-file")
        pw_path = Path(cmd[idx + 1])
        assert pw_path.is_file()
        assert pw_path.read_text(encoding="utf-8") == secret_pw
        observed_pw_files.append(pw_path)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(shim, "run_cmd", _fake_run_ok)
    rc = shim.main(["-f", "-s", "Developer ID Application: Test", str(app)])
    assert rc == 0
    assert len(observed_pw_files) == 1
    assert not observed_pw_files[0].exists()
    assert not observed_pw_files[0].parent.exists()

    stdout = capsys.readouterr().out
    assert f"::add-mask::{secret_pw}" in stdout

    # 2. Non-zero return code path: temp password file MUST still be deleted.
    failed_pw_files: list[Path] = []

    def _fake_run_fail(cmd, check=False, **kwargs):
        assert "--p12-password" not in cmd
        pw_path = Path(cmd[cmd.index("--p12-password-file") + 1])
        assert pw_path.is_file()
        failed_pw_files.append(pw_path)
        return subprocess.CompletedProcess(cmd, 2)

    monkeypatch.setattr(shim, "run_cmd", _fake_run_fail)
    rc_fail = shim.main(["-f", "-s", "Developer ID Application: Test", str(app)])
    assert rc_fail == 2
    assert len(failed_pw_files) == 1
    assert not failed_pw_files[0].exists()
    assert not failed_pw_files[0].parent.exists()

    # 3. Exception path: temp password file MUST still be deleted in finally.
    exc_pw_files: list[Path] = []

    def _fake_run_exc(cmd, check=False, **kwargs):
        pw_path = Path(cmd[cmd.index("--p12-password-file") + 1])
        assert pw_path.is_file()
        exc_pw_files.append(pw_path)
        raise RuntimeError("simulated rcodesign crash")

    monkeypatch.setattr(shim, "run_cmd", _fake_run_exc)
    with pytest.raises(RuntimeError, match="simulated rcodesign crash"):
        shim.main(["-f", "-s", "Developer ID Application: Test", str(app)])
    assert len(exc_pw_files) == 1
    assert not exc_pw_files[0].exists()
    assert not exc_pw_files[0].parent.exists()


def test_package_macos_masks_secrets_and_invokes_linkage_and_entitlements_hooks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.delenv("GITHUB_ENV", raising=False)
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)

    arm_bin = tmp_path / "demo-arm64"
    arm_bin.write_bytes(_build_minimal_signed_macho64())
    ent_plist = tmp_path / "entitlements.plist"
    ent_plist.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<plist version="1.0"><dict><key>com.apple.security.app-sandbox</key><true/></dict></plist>\n',
        encoding="utf-8",
    )

    p12_b64 = base64.b64encode(b"FAKE-CERT-DATA").decode("ascii")
    p12_pw = "AppCertSecret!42"
    asc_key = "-----BEGIN PRIVATE KEY-----\nSECRET_ASC_LINE\n-----END PRIVATE KEY-----"
    inst_b64 = base64.b64encode(b"FAKE-INSTALLER-CERT").decode("ascii")
    inst_pw = "InstallerSecret!99"

    monkeypatch.setattr(pkg, "sign_app_bundle", lambda app_bundle, cfg, work_dir: [app_bundle])
    monkeypatch.setattr(
        pkg,
        "verify_app_bundle",
        lambda app_path, **kw: [
            va.MachOVerificationResult(
                path=app_path / "Contents" / "MacOS" / "LinkApp",
                is_universal=False,
                slices=(
                    va.MachOSliceInfo(
                        arch="arm64",
                        cputype=va.CPU_TYPE_ARM64,
                        cpusubtype=0,
                        filetype=va.MH_EXECUTE,
                        ncmds=2,
                        build_platform=va.PLATFORM_MACOS,
                        minos=(13, 0, 0),
                        sdk=(15, 0, 0),
                        has_code_signature=True,
                        code_signature_offset=72,
                        code_signature_size=32,
                    ),
                ),
            )
        ],
    )

    linkage_calls: list[tuple[Path, dict]] = []
    entitlement_calls: list[tuple[Path, str]] = []

    def _fake_verify_bundle(bundle_path, *, check_linkage=True, check_nested=True, require_signed=False, **kw):
        linkage_calls.append(
            (Path(bundle_path), {"check_linkage": check_linkage, "check_nested": check_nested, "require_signed": require_signed})
        )
        return []

    def _fake_verify_entitlements(macho_path, plist_path):
        entitlement_calls.append((Path(macho_path), str(plist_path)))

    monkeypatch.setattr(va, "verify_bundle", _fake_verify_bundle)
    monkeypatch.setattr(va, "verify_entitlements_slot", _fake_verify_entitlements, raising=False)

    cfg = pkg.SigningConfig(
        identity="Developer ID Application",
        p12_base64=p12_b64,
        p12_password=p12_pw,
        entitlements_path=str(ent_plist),
        notarize=False,
        asc_private_key=asc_key,
    )
    out_dir = tmp_path / "dist"
    pkg.package_macos(
        app_name="LinkApp",
        bundle_id="com.example.linkapp",
        arm64_binary=str(arm_bin),
        strip_symbols=False,
        check_linkage=True,
        signing_cfg=cfg,
        build_dmg=False,
        installer_p12_base64=inst_b64,
        installer_p12_password=inst_pw,
        output_dir=out_dir,
    )

    out_text = capsys.readouterr().out
    assert f"::add-mask::{p12_b64}" in out_text
    assert f"::add-mask::{p12_pw}" in out_text
    assert "::add-mask::SECRET_ASC_LINE" in out_text
    assert f"::add-mask::{inst_b64}" in out_text
    assert f"::add-mask::{inst_pw}" in out_text

    assert len(linkage_calls) == 1
    assert linkage_calls[0][1]["check_linkage"] is True
    assert linkage_calls[0][1]["check_nested"] is True
    assert len(entitlement_calls) == 1
    assert entitlement_calls[0][0].name == "LinkApp"
    assert entitlement_calls[0][1] == str(ent_plist)

    # Also verify pkg_builder masks installer secrets directly.
    pkg_builder._mask_secret("DirectPkgSecret123")
    assert "::add-mask::DirectPkgSecret123" in capsys.readouterr().out


def test_setup_kotlin_native_fails_fast_on_aarch64_linux(monkeypatch: pytest.MonkeyPatch) -> None:
    for raw_arch in ("aarch64", "arm64"):
        monkeypatch.setattr(platform, "machine", lambda a=raw_arch: a)
        with pytest.raises(RuntimeError) as exc_info:
            skn.setup_kotlin_native(kotlin_version="2.5.0", targets="macos_arm64", sdk_path="/opt/MacOSX.sdk")
        msg = str(exc_info.value)
        assert "kotlin-native-prebuilt-linux-x86_64" in msg
        assert "ubuntu-24.04" in msg
        assert "ubuntu-24.04-arm" in msg


def test_package_and_root_action_manifests_declare_check_linkage_and_preserve_branding() -> None:
    root_manifest = yaml.safe_load((REPO_ROOT / "action.yml").read_text(encoding="utf-8"))
    pkg_manifest = yaml.safe_load((REPO_ROOT / "actions" / "package" / "action.yml").read_text(encoding="utf-8"))

    assert root_manifest["inputs"]["check-linkage"]["default"] == "true"
    assert pkg_manifest["inputs"]["check-linkage"]["default"] == "true"

    # Root Marketplace metadata MUST remain intact and within the 125-char description cap.
    assert root_manifest["name"] == "Apple Cross-Compile & DMG/IPA Packager (Linux)"
    assert root_manifest["author"] == "ShintoKosei"
    assert root_manifest["branding"] == {"icon": "package", "color": "blue"}
    assert len(root_manifest["description"]) <= 125
    assert root_manifest["runs"]["using"] == "node24"
    assert pkg_manifest["runs"]["using"] == "node24"
