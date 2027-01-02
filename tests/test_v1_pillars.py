"""Unit tests for v1.0.0 pillars: PowerShell/WSL2 bridge, Flat .pkg, .xcframework, dist generators, and signpost."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import plistlib
import shutil
import stat
import struct
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.dist_generators import (
    build_updater_archive,
    generate_homebrew_cask,
    generate_homebrew_formula,
)
from src.fetch_apple_clt import iter_cpio_odc, iter_pbzx_chunks, iter_xar_payloads
from src.pkg_builder import BOM_MAGIC, build_flat_pkg, verify_flat_pkg
from src.signpost import (
    COMPANION_ACTION,
    COMPANION_BOOT_AND_TEST_ACTION,
    COMPANION_TEST_BINARY_ACTION,
    append_step_summary_signpost,
    check_workspace_signpost,
    detect_xcode_only_workspace,
)
from src.xcframework_builder import build_xcframework, parse_slice_identifier


def _find_powershell() -> str | None:
    for cand in ("powershell.exe", "pwsh", "powershell"):
        found = shutil.which(cand)
        if found:
            return found
    return None


def _find_bash() -> str | None:
    if os.name == "nt":
        git_exe = shutil.which("git")
        if git_exe:
            git_dir = Path(git_exe).resolve().parent.parent
            for rel in ("bin/bash.exe", "usr/bin/bash.exe"):
                cand = git_dir / rel
                if cand.is_file():
                    return str(cand)
    return shutil.which("bash")


def _make_fake_app(root: Path, name: str = "DemoApp.app") -> Path:
    app = root / name
    macos_dir = app / "Contents" / "MacOS"
    res_dir = app / "Contents" / "Resources"
    fw_ver = app / "Contents" / "Frameworks" / "Helper.framework" / "Versions" / "A"
    macos_dir.mkdir(parents=True)
    res_dir.mkdir(parents=True)
    fw_ver.mkdir(parents=True)

    # Synthetic Mach-O 64-bit little-endian header + mock code signature bytes
    macho_bytes = b"\xcf\xfa\xed\xfe" + b"\x00" * 28 + b"MOCK_LC_CODE_SIGNATURE_PAYLOAD_v1"
    exe_path = macos_dir / "DemoApp"
    exe_path.write_bytes(macho_bytes)
    if os.name != "nt":
        exe_path.chmod(0o755)

    (res_dir / "readme.txt").write_text("hello macOS\n", encoding="utf-8")
    (fw_ver / "Helper").write_bytes(b"\xcf\xfa\xed\xfe" + b"\x11" * 16)

    info_plist = {
        "CFBundleIdentifier": "com.example.demoapp",
        "CFBundleName": "DemoApp",
        "CFBundleExecutable": "DemoApp",
        "CFBundleVersion": "42",
        "CFBundleShortVersionString": "1.2.3",
        "CFBundlePackageType": "APPL",
    }
    (app / "Contents" / "Info.plist").write_bytes(plistlib.dumps(info_plist))

    # Add a framework symlink when supported by the OS / privileges
    current_link = app / "Contents" / "Frameworks" / "Helper.framework" / "Versions" / "Current"
    try:
        os.symlink("A", current_link)
    except OSError:
        pass

    return app


# ---------------------------------------------------------------------------
# 1. Windows PowerShell -> WSL2 Bridge & Installers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "rel_ps1",
    ["bin/macos-cross.ps1", "scripts/install.ps1"],
)
def test_powershell_scripts_ast_syntax_and_ps51_compat(rel_ps1: str) -> None:
    ps1_path = REPO_ROOT / rel_ps1
    assert ps1_path.is_file(), f"Missing {ps1_path}"
    text = ps1_path.read_text(encoding="utf-8")

    # Guard against PowerShell 7-only operators (??, &&, ||)
    assert " ?? " not in text
    assert " && " not in text
    assert " || " not in text

    ps_exe = _find_powershell()
    if ps_exe is not None:
        check_cmd = (
            "$errs = $null; "
            f"[void][System.Management.Automation.Language.Parser]::ParseFile('{ps1_path}', [ref]$null, [ref]$errs); "
            "if ($errs -and $errs.Count -gt 0) { $errs | ForEach-Object { Write-Error $_.Message }; exit 1 }"
        )
        proc = subprocess.run(
            [ps_exe, "-NoProfile", "-Command", check_cmd],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"PS AST parse failed for {rel_ps1}: {proc.stderr}"


def test_powershell_bridge_wsl_path_translation_and_ext4_pinning() -> None:
    ps1_path = REPO_ROOT / "bin" / "macos-cross.ps1"
    cmd_path = REPO_ROOT / "bin" / "macos-cross.cmd"
    assert cmd_path.is_file()
    cmd_text = cmd_path.read_text(encoding="utf-8")
    assert "macos-cross.ps1" in cmd_text
    assert "%*" in cmd_text

    ps_exe = _find_powershell()
    if ps_exe is None:
        # Fallback static verification on Linux runners without PowerShell
        text = ps1_path.read_text(encoding="utf-8")
        assert "wslpath -u" in text
        assert "CARGO_TARGET_DIR" in text
        assert "KONAN_DATA_DIR" in text
        assert "~/.cache/macos-cross/workspaces/" in text or "/workspaces/" in text
        return

    probe_script = (
        f". '{ps1_path}'\n"
        "$p1 = ConvertTo-WslPath -InputPath 'D:\\Builds\\MyApp\\out.dmg' -AllowNonExistent -OfflineOnly\n"
        "$p2 = ConvertTo-WslPath -InputPath '/home/dev/out.dmg' -OfflineOnly\n"
        "$slug1 = Get-WorkspaceCacheSlug -WorkspacePath 'D:\\Projects\\Demo'\n"
        "$slug2 = Get-WorkspaceCacheSlug -WorkspacePath 'd:/projects/demo/'\n"
        "$argsOut = Convert-MacosCrossArguments -RawArgs @(\n"
        "  '--distro', 'Ubuntu-24.04',\n"
        "  'package',\n"
        "  '--arm64-binary', 'C:\\Work\\bin\\app',\n"
        "  '--output-dir=D:\\Release Out\\dist',\n"
        "  '--dmg-out', 'D:\\Release Out\\Demo.dmg',\n"
        "  '--xcframework-slices', 'macos-arm64=C:\\Libs\\liba.a,ios-arm64=D:\\Libs\\libb.a',\n"
        "  '--cache-dir', 'C:\\bad-ntfs-cache'\n"
        ") -OfflineOnly 3>$null\n"
        "$bashText = Build-WslBridgeScript -WslRepoRoot '/mnt/a/repo' -WslWorkDir '/mnt/d/proj' -WorkspaceSlug $slug1 -TranslatedArgs $argsOut\n"
        "$payload = [PSCustomObject]@{\n"
        "  p1 = $p1\n"
        "  p2 = $p2\n"
        "  slug1 = $slug1\n"
        "  slug2 = $slug2\n"
        "  args = $argsOut\n"
        "  bash = $bashText\n"
        "}\n"
        "$payload | ConvertTo-Json -Depth 5\n"
    )
    proc = subprocess.run(
        [ps_exe, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", "[Console]::OutputEncoding=[Text.UTF8Encoding]::UTF8; " + probe_script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    data = json.loads(proc.stdout)

    assert data["p1"] == "/mnt/d/Builds/MyApp/out.dmg"
    assert data["p2"] == "/home/dev/out.dmg"
    assert len(data["slug1"]) == 12
    assert data["slug1"] == data["slug2"]

    translated = data["args"]
    assert "--distro" not in translated
    assert "--cache-dir" not in translated
    assert "/mnt/c/Work/bin/app" in translated
    assert "--output-dir=/mnt/d/Release Out/dist" in translated
    assert "/mnt/d/Release Out/Demo.dmg" in translated
    assert "macos-arm64=/mnt/c/Libs/liba.a,ios-arm64=/mnt/d/Libs/libb.a" in translated

    bash_text = data["bash"]
    assert "/mnt/[a-zA-Z]/*" in bash_text
    assert 'export KONAN_DATA_DIR="${MACOS_CROSS_CACHE_DIR}/konan"' in bash_text
    assert 'export CARGO_TARGET_DIR="${MACOS_CROSS_WORKSPACE_CACHE}/cargo-target"' in bash_text
    assert 'export GRADLE_USER_HOME="${MACOS_CROSS_WORKSPACE_CACHE}/gradle-home"' in bash_text
    assert 'export CMAKE_BINARY_DIR="${MACOS_CROSS_WORKSPACE_CACHE}/cmake-build"' in bash_text
    assert data["slug1"] in bash_text


def test_install_sh_pure_lf_and_bash_syntax(tmp_path: Path) -> None:
    install_sh = REPO_ROOT / "scripts" / "install.sh"
    assert install_sh.is_file()
    raw = install_sh.read_bytes()
    assert b"\r" not in raw, "scripts/install.sh must use pure LF line endings"
    assert raw.startswith(b"#!/usr/bin/env bash\n")

    bash_exe = _find_bash()
    if bash_exe is not None:
        proc = subprocess.run(
            [bash_exe, "-n", str(install_sh)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"bash -n failed: {proc.stderr}"


# ---------------------------------------------------------------------------
# 2. Pure-Linux Flat `.pkg` Builder & Verifier
# ---------------------------------------------------------------------------


def test_flat_pkg_component_roundtrip_xar_bom_packageinfo(tmp_path: Path) -> None:
    app_dir = _make_fake_app(tmp_path, "SynthPlugin.vst3")
    pkg_out = tmp_path / "SynthPlugin-1.2.3.pkg"

    built = build_flat_pkg(
        app_dir,
        pkg_out,
        bundle_id="com.example.synth.vst3",
        version="1.2.3",
        install_location="/Library/Audio/Plug-Ins/VST3",
    )
    assert built == pkg_out
    assert pkg_out.is_file()

    # Verify via verify_flat_pkg
    report = verify_flat_pkg(pkg_out)
    assert report["valid"] is True
    assert report["xar_version"] == 1
    assert report["bom_magic"] == BOM_MAGIC
    assert report["bom_version"] == 1
    assert report["has_scripts"] is False
    assert report["has_distribution"] is False
    assert report["package_info"]["identifier"] == "com.example.synth.vst3"
    assert report["package_info"]["version"] == "1.2.3"
    assert report["package_info"]["install_location"] == "/Library/Audio/Plug-Ins/VST3"
    assert report["package_info"]["number_of_files"] >= 6

    # Direct round-trip via src.fetch_apple_clt.iter_xar_payloads -> iter_cpio_odc
    extracted_entries: dict[str, tuple[int, bytes]] = {}
    with open(pkg_out, "rb") as fp:
        payloads = list(iter_xar_payloads(fp))
        assert len(payloads) == 1
        stream, _size = payloads[0]
        for entry in iter_cpio_odc(iter_pbzx_chunks(stream)):
            extracted_entries[entry.name] = (entry.mode, entry.data)

    assert "SynthPlugin.vst3" in extracted_entries
    assert extracted_entries["SynthPlugin.vst3"][0] == 0o040755
    assert "SynthPlugin.vst3/Contents/Info.plist" in extracted_entries
    exe_key = "SynthPlugin.vst3/Contents/MacOS/DemoApp"
    assert exe_key in extracted_entries
    exe_mode, exe_data = extracted_entries[exe_key]
    assert (exe_mode & 0o755) == 0o755
    assert exe_data.startswith(b"\xcf\xfa\xed\xfe")

    # If OS allowed creating symlink, ensure symlink survived into cpio ODC
    link_src = app_dir / "Contents" / "Frameworks" / "Helper.framework" / "Versions" / "Current"
    if link_src.is_symlink():
        link_key = "SynthPlugin.vst3/Contents/Frameworks/Helper.framework/Versions/Current"
        assert link_key in extracted_entries
        lmode, ldata = extracted_entries[link_key]
        assert (lmode & 0o170000) == 0o120000
        assert ldata == b"A"

    # Negative control: corrupting a byte in the XAR Payload heap fails checksum verification
    tampered = tmp_path / "tampered.pkg"
    raw_pkg = bytearray(pkg_out.read_bytes())
    raw_pkg[-1] ^= 0xFF
    tampered.write_bytes(bytes(raw_pkg))
    with pytest.raises(ValueError, match="checksum mismatch"):
        verify_flat_pkg(tampered)


def test_flat_pkg_product_archive_with_distribution_and_scripts(tmp_path: Path) -> None:
    app_dir = _make_fake_app(tmp_path, "DemoApp.app")
    scripts_dir = tmp_path / "pkg-scripts"
    scripts_dir.mkdir()
    (scripts_dir / "preinstall").write_text("#!/bin/sh\necho pre\n", encoding="utf-8")
    (scripts_dir / "postinstall").write_text("#!/bin/sh\necho post\n", encoding="utf-8")

    pkg_out = tmp_path / "DemoApp-Installer.pkg"
    build_flat_pkg(
        app_dir,
        pkg_out,
        bundle_id="com.example.demoapp",
        version="2.0.0",
        install_location="/Applications",
        scripts_dir=scripts_dir,
        distribution_title="DemoApp Installer",
    )

    report = verify_flat_pkg(pkg_out)
    assert report["valid"] is True
    assert report["has_distribution"] is True
    assert report["has_scripts"] is True
    assert "Distribution" in report["files"]
    assert "preinstall" in report["script_entries"]
    assert "postinstall" in report["script_entries"]
    assert (report["script_modes"]["preinstall"] & 0o777) == 0o755
    assert (report["script_modes"]["postinstall"] & 0o777) == 0o755
    assert "DemoApp.app/Contents/MacOS/DemoApp" in report["payload_entries"]


def test_flat_pkg_signing_and_notarization_scrubs_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cli_bin = tmp_path / "mycli"
    cli_bin.write_bytes(b"\xcf\xfa\xed\xfe" + b"\x00" * 32)
    pkg_out = tmp_path / "mycli.pkg"

    fake_rcodesign = tmp_path / "rcodesign"
    fake_rcodesign.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    monkeypatch.setenv("RCODESIGN_PATH", str(fake_rcodesign))

    scrub_manifest = tmp_path / ".scrub-manifest"
    monkeypatch.setenv("MACOS_CROSS_SCRUB_MANIFEST", str(scrub_manifest))

    recorded_cmds: list[list[str]] = []

    def fake_run_cmd(args, **kwargs):
        recorded_cmds.append(list(args))
        # Verify temp files exist during invocation
        if "sign" in args:
            p12_idx = args.index("--p12-file") + 1
            pw_idx = args.index("--p12-password-file") + 1
            assert Path(args[p12_idx]).is_file()
            assert Path(args[pw_idx]).is_file()
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr("src.pkg_builder.run_cmd", fake_run_cmd)

    build_flat_pkg(
        cli_bin,
        pkg_out,
        bundle_id="com.example.mycli",
        version="1.0.0",
        install_location="/usr/local/bin",
        p12_base64=base64.b64encode(b"FAKE-P12-BYTES").decode("ascii"),
        p12_password="secret-password",
        notarize_opts={
            "asc_key_id": "KEY1234567",
            "asc_issuer_id": "00000000-0000-0000-0000-000000000000",
            "asc_private_key": "-----BEGIN PRIVATE KEY-----\nFAKE\n-----END PRIVATE KEY-----",
        },
        work_dir=tmp_path / "work",
    )

    assert len(recorded_cmds) == 3
    assert recorded_cmds[0][1] == "sign"
    assert recorded_cmds[1][1] == "encode-app-store-connect-api-key"
    assert recorded_cmds[2][1] == "notary-submit"
    assert "--wait" in recorded_cmds[2]
    assert "--staple" in recorded_cmds[2]

    # Every temporary secret path must have been registered in scrub manifest AND deleted in finally.
    assert scrub_manifest.is_file()
    scrub_paths = [
        line.strip()
        for line in scrub_manifest.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(scrub_paths) >= 4
    for sp in scrub_paths:
        assert not Path(sp).exists(), f"Secret path leaked after finally: {sp}"


# ---------------------------------------------------------------------------
# 3. Pure-Linux `.xcframework` Builder
# ---------------------------------------------------------------------------


def test_xcframework_multi_slice_info_plist_zip_and_checksum(tmp_path: Path) -> None:
    lib_macos = tmp_path / "libcore_macos.a"
    lib_macos_uni = tmp_path / "libcore_uni.a"
    lib_ios = tmp_path / "libcore_ios.a"
    lib_ios_sim = tmp_path / "libcore_sim.a"
    for p, tag in (
        (lib_macos, b"MACOS_ARM64"),
        (lib_macos_uni, b"MACOS_FAT"),
        (lib_ios, b"IOS_ARM64"),
        (lib_ios_sim, b"IOS_SIM_FAT"),
    ):
        p.write_bytes(b"!<arch>\n" + tag)

    headers = tmp_path / "include"
    headers.mkdir()
    (headers / "core.h").write_text("int core_init(void);\n", encoding="utf-8")

    modulemap = tmp_path / "module.modulemap"
    modulemap.write_text(
        'module CoreSDK {\n  header "core.h"\n  export *\n}\n',
        encoding="utf-8",
    )

    signed_paths: list[Path] = []
    out_dir = tmp_path / "out"
    slices_str = (
        f"macos-arm64={lib_macos},"
        f"macos-arm64_x86_64={lib_macos_uni},"
        f"ios-arm64={lib_ios},"
        f"ios-arm64_x86_64-simulator={lib_ios_sim}"
    )

    result = build_xcframework(
        "CoreSDK",
        slices_str,
        out_dir,
        headers_dir=headers,
        modulemap_path=modulemap,
        sign_fn=lambda p: signed_paths.append(p),
    )

    xcf_dir = Path(result["xcframework_dir"])
    xcf_zip = Path(result["xcframework_zip"])
    checksum = result["checksum"]

    assert xcf_dir == out_dir / "CoreSDK.xcframework"
    assert xcf_zip == out_dir / "CoreSDK.xcframework.zip"
    assert xcf_dir.is_dir()
    assert xcf_zip.is_file()
    assert signed_paths == [xcf_dir]

    # Verify SwiftPM SHA-256 checksum matches zip digest
    expected_sha = hashlib.sha256(xcf_zip.read_bytes()).hexdigest().lower()
    assert checksum == expected_sha
    assert len(checksum) == 64

    # Verify canonical Info.plist
    info = plistlib.loads((xcf_dir / "Info.plist").read_bytes())
    assert info["CFBundlePackageType"] == "XFWK"
    assert info["XCFrameworkFormatVersion"] == "1.0"
    libs = {entry["LibraryIdentifier"]: entry for entry in info["AvailableLibraries"]}
    assert set(libs.keys()) == {
        "macos-arm64",
        "macos-arm64_x86_64",
        "ios-arm64",
        "ios-arm64_x86_64-simulator",
    }

    assert libs["macos-arm64"]["SupportedPlatform"] == "macos"
    assert libs["macos-arm64"]["SupportedArchitectures"] == ["arm64"]
    assert libs["macos-arm64"]["HeadersPath"] == "Headers"
    assert "SupportedPlatformVariant" not in libs["macos-arm64"]

    assert libs["macos-arm64_x86_64"]["SupportedArchitectures"] == ["arm64", "x86_64"]

    assert libs["ios-arm64"]["SupportedPlatform"] == "ios"
    assert "SupportedPlatformVariant" not in libs["ios-arm64"]

    assert libs["ios-arm64_x86_64-simulator"]["SupportedPlatform"] == "ios"
    assert libs["ios-arm64_x86_64-simulator"]["SupportedArchitectures"] == ["arm64", "x86_64"]
    assert libs["ios-arm64_x86_64-simulator"]["SupportedPlatformVariant"] == "simulator"

    # Verify Headers/ and Modules/module.modulemap present inside slices and zip
    assert (xcf_dir / "macos-arm64" / "Headers" / "core.h").is_file()
    assert (xcf_dir / "macos-arm64" / "Modules" / "module.modulemap").is_file()

    with zipfile.ZipFile(xcf_zip, "r") as zf:
        names = set(zf.namelist())
        assert "CoreSDK.xcframework/Info.plist" in names
        assert "CoreSDK.xcframework/ios-arm64_x86_64-simulator/libcore_sim.a" in names
        assert "CoreSDK.xcframework/macos-arm64/Modules/module.modulemap" in names


def test_xcframework_slice_identifier_parser_validation() -> None:
    assert parse_slice_identifier("macos-arm64_x86_64") == ("macos", ("arm64", "x86_64"), None)
    assert parse_slice_identifier("ios-arm64-simulator") == ("ios", ("arm64",), "simulator")
    with pytest.raises(ValueError):
        parse_slice_identifier("linux-x86_64")


def test_xcframework_framework_bundle_slice_and_json_input(tmp_path: Path) -> None:
    fw_dir = tmp_path / "SharedKit.framework"
    (fw_dir / "Headers").mkdir(parents=True)
    (fw_dir / "Headers" / "SharedKit.h").write_text("void shared_fn(void);\n", encoding="utf-8")
    (fw_dir / "SharedKit").write_bytes(b"\xcf\xfa\xed\xfe" + b"\x00" * 24)
    (fw_dir / "Info.plist").write_bytes(
        plistlib.dumps(
            {
                "CFBundleIdentifier": "com.example.sharedkit",
                "CFBundleExecutable": "SharedKit",
                "CFBundlePackageType": "FMWK",
            }
        )
    )

    out_dir = tmp_path / "xcf-fw-out"
    res = build_xcframework(
        "SharedKit",
        json.dumps({"ios-arm64": str(fw_dir)}),
        out_dir,
    )
    info = plistlib.loads((Path(res["xcframework_dir"]) / "Info.plist").read_bytes())
    assert len(info["AvailableLibraries"]) == 1
    entry = info["AvailableLibraries"][0]
    assert entry["LibraryPath"] == "SharedKit.framework"
    assert entry["BinaryPath"] == "SharedKit.framework/SharedKit"
    assert entry["SupportedPlatform"] == "ios"
    assert entry["SupportedArchitectures"] == ["arm64"]
    assert Path(res["xcframework_zip"]).is_file()


# ---------------------------------------------------------------------------
# 4. Last-Mile Distribution Generators (Homebrew Cask/Formula & Updater)
# ---------------------------------------------------------------------------


def test_homebrew_cask_dual_arch_and_single_arch_pkg(tmp_path: Path) -> None:
    dmg_arm = tmp_path / "DemoApp-macos-arm64.dmg"
    dmg_x64 = tmp_path / "DemoApp-macos-x64.dmg"
    dmg_arm.write_bytes(b"ARM64-DMG-CONTENT")
    dmg_x64.write_bytes(b"X64-DMG-CONTENT")
    sha_arm = hashlib.sha256(dmg_arm.read_bytes()).hexdigest()
    sha_x64 = hashlib.sha256(dmg_x64.read_bytes()).hexdigest()

    cask_out = tmp_path / "demo-app.rb"
    written = generate_homebrew_cask(
        app_name="Demo App",
        version="1.4.0",
        url_arm64="https://example.com/v1.4.0/DemoApp-macos-arm64.dmg",
        url_x64="https://example.com/v1.4.0/DemoApp-macos-x64.dmg",
        artifact_arm64_path=dmg_arm,
        artifact_x64_path=dmg_x64,
        homepage="https://demo.example.com",
        desc="Fast cross-compiled macOS demo app",
        min_macos="14.0",
        output_path=cask_out,
    )
    assert written == cask_out
    rb = cask_out.read_text(encoding="utf-8")
    assert 'cask "demo-app" do' in rb
    assert 'version "1.4.0"' in rb
    assert "on_arm do" in rb
    assert f'sha256 "{sha_arm}"' in rb
    assert "on_intel do" in rb
    assert f'sha256 "{sha_x64}"' in rb
    assert 'depends_on macos: ">= :sonoma"' in rb
    assert 'app "Demo App.app"' in rb

    # Single-arch .pkg Cask (no on_arm / on_intel blocks)
    single_rb = generate_homebrew_cask(
        app_name="AudioSuite",
        version="2.1.0",
        url_arm64="https://example.com/AudioSuite-2.1.0.pkg",
        sha256_arm64="a" * 64,
        bundle_id="com.example.audiosuite",
        artifact_type="pkg",
        artifact_name="AudioSuite-2.1.0.pkg",
    )
    assert isinstance(single_rb, str)
    assert "on_arm" not in single_rb
    assert 'sha256 "' + ("a" * 64) + '"' in single_rb
    assert 'pkg "AudioSuite-2.1.0.pkg"' in single_rb
    assert 'uninstall pkgutil: "com.example.audiosuite"' in single_rb


def test_homebrew_formula_generation(tmp_path: Path) -> None:
    tar_arm = tmp_path / "fasttool-arm64.tar.gz"
    tar_x64 = tmp_path / "fasttool-x64.tar.gz"
    tar_arm.write_bytes(b"ARM-CLI-TAR")
    tar_x64.write_bytes(b"X64-CLI-TAR")

    formula_path = tmp_path / "fast-tool.rb"
    written = generate_homebrew_formula(
        name="fast-tool",
        version="3.2.0",
        binary_name="fasttool",
        url_arm64="https://example.com/fasttool-arm64.tar.gz",
        url_x64="https://example.com/fasttool-x64.tar.gz",
        artifact_arm64_path=tar_arm,
        artifact_x64_path=tar_x64,
        homepage="https://fasttool.example.com",
        desc="Native macOS CLI utility",
        output_path=formula_path,
    )
    assert written == formula_path
    rb = formula_path.read_text(encoding="utf-8")
    assert "class FastTool < Formula" in rb
    assert "on_macos do" in rb
    assert "on_arm do" in rb
    assert "on_intel do" in rb
    assert hashlib.sha256(tar_arm.read_bytes()).hexdigest() in rb
    assert hashlib.sha256(tar_x64.read_bytes()).hexdigest() in rb
    assert 'bin.install "fasttool"' in rb


def test_updater_archive_preserves_symlinks_modes_and_signature_bytes(tmp_path: Path) -> None:
    app_dir = _make_fake_app(tmp_path, "UpdaterDemo.app")
    orig_exe = (app_dir / "Contents" / "MacOS" / "DemoApp").read_bytes()
    out_tgz = tmp_path / "UpdaterDemo.app.tar.gz"

    built = build_updater_archive(app_dir, out_tgz)
    assert built == out_tgz
    assert out_tgz.is_file()

    # Inspect tar headers directly for modes & symlinks
    with tarfile.open(out_tgz, "r:gz") as tf:
        members = {m.name: m for m in tf.getmembers()}
        exe_member = members["UpdaterDemo.app/Contents/MacOS/DemoApp"]
        assert (exe_member.mode & 0o755) == 0o755

        link_src = app_dir / "Contents" / "Frameworks" / "Helper.framework" / "Versions" / "Current"
        if link_src.is_symlink():
            link_member = members[
                "UpdaterDemo.app/Contents/Frameworks/Helper.framework/Versions/Current"
            ]
            assert link_member.issym()
            assert link_member.linkname == "A"

        # Extract using Python 3.12-3.14 clean filter="tar"
        extract_dir = tmp_path / "extracted"
        extract_dir.mkdir()
        tar_kw = {"filter": "tar"} if hasattr(tarfile, "tar_filter") else {}
        try:
            tf.extractall(extract_dir, **tar_kw)
        except OSError:
            # Windows without Developer Mode may forbid creating symlinks during extractall;
            # verify extraction of all non-symlink members in that environment.
            non_links = [m for m in tf.getmembers() if not m.issym()]
            tf.extractall(extract_dir, members=non_links, **tar_kw)

    extracted_exe = extract_dir / "UpdaterDemo.app" / "Contents" / "MacOS" / "DemoApp"
    assert extracted_exe.read_bytes() == orig_exe


# ---------------------------------------------------------------------------
# 5. Smart Companion Signposting (Zero GPL Coupling)
# ---------------------------------------------------------------------------


def test_signpost_detection_and_step_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Xcode-only workspace
    xcode_ws = tmp_path / "ios-app"
    (xcode_ws / "MyApp.xcodeproj").mkdir(parents=True)
    (xcode_ws / "Podfile").write_text("platform :ios, '17.0'\n", encoding="utf-8")
    (xcode_ws / "Main.storyboard").write_text("<document/>\n", encoding="utf-8")

    is_xcode_only, markers = detect_xcode_only_workspace(xcode_ws)
    assert is_xcode_only is True
    assert "MyApp.xcodeproj" in markers
    assert "Podfile" in markers
    assert "Main.storyboard" in markers

    msg = check_workspace_signpost(xcode_ws, has_native_inputs=False)
    assert msg is not None
    assert f"uses: {COMPANION_ACTION}" in msg
    assert "xcode-archive-url:" in msg
    assert "prepare-cocoapods:" in msg
    assert "audit-ipa:" in msg

    # Suppressed when native inputs are explicitly passed
    assert check_workspace_signpost(xcode_ws, has_native_inputs=True) is None

    # Hybrid workspace containing Cargo.toml is NOT Xcode-only
    (xcode_ws / "Cargo.toml").write_text('[package]\nname = "core"\n', encoding="utf-8")
    is_xcode_only_after, _ = detect_xcode_only_workspace(xcode_ws)
    assert is_xcode_only_after is False
    assert check_workspace_signpost(xcode_ws, has_native_inputs=False) is None

    # Explicit requested_ipa=True ALWAYS triggers signpost even in hybrid workspace
    ipa_msg = check_workspace_signpost(xcode_ws, requested_ipa=True, has_native_inputs=True)
    assert ipa_msg is not None
    assert COMPANION_ACTION in ipa_msg

    # $GITHUB_STEP_SUMMARY collapsible block
    summary_file = tmp_path / "step_summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_file))
    md = append_step_summary_signpost(
        ["dist-macos/DemoApp.app", "dist-macos/DemoApp-macos-arm64.dmg", "dist-macos/test-bin"]
    )
    assert summary_file.is_file()
    written = summary_file.read_text(encoding="utf-8")
    assert written == md
    assert "<details>" in written
    assert "Next step: Run real Apple OS smoke tests or TestFlight upload without a Mac" in written
    assert COMPANION_TEST_BINARY_ACTION in written
    assert COMPANION_BOOT_AND_TEST_ACTION in written
