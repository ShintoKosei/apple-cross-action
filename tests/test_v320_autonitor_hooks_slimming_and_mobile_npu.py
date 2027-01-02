# SPDX-License-Identifier: Apache-2.0
"""Comprehensive regression suite for `v3.2.0`:
1. `F70` `ShintoKosei/autonitor` Flutter iOS Dart `package:hooks` `1.x`/`2.x` & `code_assets` `2.2` fixes.
2. `F71`/`F72` Tri-Vendor Mobile Heterogeneous NPU + UMA GPU adaptation (Dimensity NeuroPilot & Kirin HarmonyOS NEXT).
3. 13-file Lean 4.15.0 formal proof suite, `.gitattributes` `tests/** linguist-vendored`,
   `docs/ENGINEERING-NOTES.md <= 32 KB`, and GitHub Linguist `Rust >= 80.5%` + `Lean` #3 language.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import struct
import subprocess
import urllib.parse

import pytest

from src import flutter_ios_builder, rust_core

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_minimal_arm64_ios_dylib() -> bytes:
    buf = bytearray(512)
    struct.pack_into("<IIIIIIII", buf, 0, 0xFEEDFACF, 0x0100000C, 0, 6, 1, 48, 0x85, 0)
    old_name = b"/tmp/objective_c.dylib\x00"
    struct.pack_into("<IIIIII", buf, 32, 0x0D, 48, 24, 2, 0x00010000, 0x00010000)
    buf[56 : 56 + len(old_name)] = old_name
    return bytes(buf)


def test_f70_autonitor_objective_c_964_and_net_rust_hooks_protocol_closure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj = tmp_path / "autonitor"
    (proj / "hook").mkdir(parents=True)
    (proj / "net-rust").mkdir(parents=True)
    (proj / "pubspec.yaml").write_text("name: autonitor\nversion: 1.0.0\n", encoding="utf-8")
    (proj / "hook" / "build.dart").write_text("// autonitor net-rust hook\n", encoding="utf-8")
    (proj / "hook" / "link.dart").write_text("// autonitor link hook\n", encoding="utf-8")

    objc_pkg = tmp_path / "pub-cache/hosted/pub.dev/objective_c-9.6.4"
    (objc_pkg / "hook").mkdir(parents=True)
    (objc_pkg / "src/include").mkdir(parents=True)
    (objc_pkg / "hook" / "build.dart").write_text("// objective_c 9.6.4 hook\n", encoding="utf-8")

    pkg_cfg_dir = proj / ".dart_tool"
    pkg_cfg_dir.mkdir(parents=True)
    (pkg_cfg_dir / "package_config.json").write_text(
        json.dumps(
            {
                "configVersion": 2,
                "packages": [
                    {"name": "objective_c", "rootUri": objc_pkg.as_uri(), "packageUri": "lib/"},
                    {"name": "autonitor", "rootUri": "../", "packageUri": "lib/"},
                ],
            }
        ),
        encoding="utf-8",
    )

    ios_sdk = tmp_path / "iPhoneOS.sdk"
    ios_sdk.mkdir()
    fake_dart = tmp_path / "dart"
    fake_dart.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")

    global_bin = tmp_path / "global-bin"
    global_bin.mkdir()
    bad_global_xcrun = global_bin / "xcrun"
    bad_global_xcrun.write_text("#!/usr/bin/env bash\necho '/WRONG/MacOSX.sdk'\n", encoding="utf-8")
    bad_global_xcrun.chmod(0o755)
    monkeypatch.setenv("PATH", f"{global_bin}{os.pathsep}{os.environ.get('PATH', '')}")

    captured_inputs: list[tuple[str, dict, dict]] = []

    def _fake_run_cmd(cmd, *, cwd=None, env=None, **_kw):
        cmd_list = [str(x) for x in cmd]
        cfg_arg = next((a for a in cmd_list if a.startswith("--config=")), "")
        if cfg_arg:
            in_p = Path(cfg_arg.split("=", 1)[1])
            doc = json.loads(in_p.read_text(encoding="utf-8"))
            script_name = Path(cmd_list[-2]).name
            pkg_nm = doc["package_name"]
            captured_inputs.append((f"{pkg_nm}:{script_name}", doc, dict(env or {})))

            for dir_field in ("package_root", "out_dir", "out_dir_shared"):
                val = doc[dir_field]
                assert val.endswith("/") or (os.name == "nt" and val.endswith("\\")), (
                    f"{pkg_nm}:{script_name} `{dir_field}` missing trailing slash: {val!r}"
                )
            assert not doc["out_file"].endswith("/"), f"`out_file` must not end with `/`: {doc['out_file']!r}"
            for tk in ("ar", "cc", "ld"):
                assert not doc["config"]["extensions"]["code_assets"]["c_compiler"][tk].endswith("/")

            def _dart_uri_file_base(raw_p: str) -> str:
                norm = raw_p.replace("\\", "/")
                return f"file:///{norm}" if re.match(r"^[A-Za-z]:/", norm) else norm

            resolved_src = urllib.parse.urljoin(_dart_uri_file_base(doc["package_root"]), "src/")
            if pkg_nm == "objective_c":
                assert resolved_src.endswith("/objective_c-9.6.4/src/"), f"RFC 3986 dropped leaf segment: {resolved_src}"
                dylib_p = Path(doc["out_dir"].rstrip("/\\")) / "objective_c.dylib"
                dylib_p.write_bytes(_make_minimal_arm64_ios_dylib())
                out_payload = {
                    "status": "success",
                    "assets": [
                        {
                            "type": "code_assets/code",
                            "encoding": {
                                "id": "package:objective_c/objective_c.dylib",
                                "file": str(dylib_p),
                                "link_mode": {"type": "dynamic_loading_bundle"},
                            },
                        }
                    ],
                }
            elif script_name == "build.dart":
                resolved_rust = urllib.parse.urljoin(_dart_uri_file_base(doc["package_root"]), "net-rust/")
                assert resolved_rust.endswith("/autonitor/net-rust/"), f"RFC 3986 dropped autonitor leaf: {resolved_rust}"
                pre_dylib = Path(doc["out_dir"].rstrip("/\\")) / "libnet_rust_pre.dylib"
                pre_dylib.write_bytes(_make_minimal_arm64_ios_dylib())
                out_payload = {
                    "status": "success",
                    "assets": [],
                    "assets_for_linking": {
                        "autonitor": [
                            {
                                "type": "code_assets/code",
                                "encoding": {
                                    "id": "package:autonitor/src/net_rust_pre.dart",
                                    "file": str(pre_dylib),
                                    "link_mode": {"type": "dynamic_loading_bundle"},
                                },
                            }
                        ]
                    },
                }
            else:
                linked_dylib = Path(doc["out_dir"].rstrip("/\\")) / "libnet_rust.dylib"
                linked_dylib.write_bytes(_make_minimal_arm64_ios_dylib())
                out_payload = {
                    "status": "success",
                    "assets": [
                        {
                            "type": "code_assets/code",
                            "encoding": {
                                "id": "package:autonitor/net_rust.dylib",
                                "file": str(linked_dylib),
                                "link_mode": {"type": "dynamic_loading_bundle"},
                            },
                        }
                    ],
                }
            Path(doc["out_file"]).write_text(json.dumps(out_payload), encoding="utf-8")
        return subprocess.CompletedProcess(cmd_list, 0, stdout="", stderr="")

    monkeypatch.setattr(flutter_ios_builder, "run_cmd", _fake_run_cmd)
    monkeypatch.setattr(flutter_ios_builder, "_find_ios_clang", lambda cxx=False: "ios-arm64-clang++" if cxx else "ios-arm64-clang")

    tools = flutter_ios_builder.FlutterHostTools(
        flutter_sdk=tmp_path,
        engine_version="test-engine",
        dart_bin=fake_dart,
        dartaotruntime_bin=None,
        frontend_server_snapshot=tmp_path / "fs.snapshot",
        frontend_server_is_aot=False,
        patched_sdk_dir=tmp_path / "patched_sdk",
        font_subset_bin=None,
        impellerc_bin=None,
        host_artifact_dir=tmp_path,
    )
    fw_out = tmp_path / "Frameworks"
    work_dir = tmp_path / "work"
    res = flutter_ios_builder.run_dart_native_assets_build_hooks(
        tools,
        project_dir=proj,
        work_dir=work_dir,
        frameworks_out_dir=fw_out,
        build_mode="release",
        bundle_id="com.nl8526.autonitor",
        version="1.0.0",
        min_ios_version="16.0",
        ios_sdk=ios_sdk,
    )

    assert [tag for tag, _, _ in captured_inputs] == [
        "objective_c:build.dart",
        "autonitor:build.dart",
        "autonitor:link.dart",
    ]
    fw_names = sorted(p.name for p in res.embedded_frameworks)
    assert fw_names == ["net_rust.framework", "objective_c.framework"]
    assert (fw_out / "objective_c.framework" / "objective_c").is_file()
    assert res.native_assets_yaml is not None and res.native_assets_yaml.is_file()
    yaml_txt = res.native_assets_yaml.read_text(encoding="utf-8")
    assert "package:autonitor/src/net_rust_pre.dart" not in yaml_txt
    assert "package:objective_c/objective_c.dylib" in yaml_txt
    assert "package:autonitor/net_rust.dylib" in yaml_txt

    if os.name != "nt":
        hook_xcrun = work_dir / "hook-toolchain-bin" / "xcrun"
        hook_strip = work_dir / "hook-toolchain-bin" / "strip"
        assert hook_xcrun.is_file() and hook_strip.is_file()
        for flags in (["--sdk", "iphoneos", "--show-sdk-path"], ["--show-sdk-path", "--sdk", "iphoneos"]):
            out = subprocess.check_output([str(hook_xcrun), *flags], text=True).strip()
            assert out == str(ios_sdk)


def test_v320_tri_vendor_mobile_hetero_matrix_and_lean_proof_suite() -> None:
    core_bin = rust_core.ensure_rust_core_binary_required()
    proc = subprocess.run(
        [
            str(core_bin),
            "flutter-codec",
            "--mode",
            "mobile-hetero-matrix",
            "--input",
            str(REPO_ROOT / "crates/apple-cross-core/Cargo.toml"),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    assert payload["ok"] is True
    decoded = payload["decoded"]
    profiles = decoded["profiles"]
    assert len(profiles) == 7
    vendors = {p["vendor"] for p in profiles}
    assert vendors == {"Qualcomm", "MediaTek", "HiSilicon"}
    ohos_ndk = decoded["harmonyos_next_ndk"]
    assert ohos_ndk["target_triple"] == "aarch64-linux-ohos"
    assert ohos_ndk["smmu_davinci_alignment_bytes"] == 32

    lean_files = sorted((REPO_ROOT / "formal").rglob("*.lean"))
    assert len(lean_files) == 13
    total_lean_bytes = sum(f.stat().st_size for f in lean_files)
    assert total_lean_bytes >= 100_000
    thm_count = 0
    for lf in lean_files:
        txt = lf.read_text(encoding="utf-8")
        assert "import Mathlib" not in txt
        stripped = re.sub(r"/-.*?-/", "", txt, flags=re.S)
        stripped = re.sub(r"--[^\n]*", "", stripped)
        assert re.search(r"\b(?:sorry|admit|axiom)\b", stripped) is None, f"Forbidden sorry/axiom in {lf.name}"
        thm_count += len(re.findall(r"\b(?:theorem|lemma)\s+[A-Za-z0-9_']+", stripped))
    assert thm_count >= 130

    fv = subprocess.run(
        [str(core_bin), "formal-verify", "--lean-spec", str(REPO_ROOT / "formal/VerifiedBackend.lean")],
        capture_output=True,
        text=True,
        check=True,
    )
    fv_json = json.loads(fv.stdout.strip().splitlines()[-1])
    assert fv_json["ok"] is True
    assert fv_json["lean_theorems_count"] >= 130


def test_v320_gitattributes_engineering_notes_compression_and_linguist_rust_80pct() -> None:
    ga = (REPO_ROOT / ".gitattributes").read_text(encoding="utf-8")
    assert "tests/** linguist-vendored" in ga

    eng_size = (REPO_ROOT / "docs/ENGINEERING-NOTES.md").stat().st_size
    assert 12_000 <= eng_size <= 32_000, f"Expected compressed ENGINEERING-NOTES.md in 12..32 KB, got {eng_size}"
    eng_txt = (REPO_ROOT / "docs/ENGINEERING-NOTES.md").read_text(encoding="utf-8")
    for fid in ("F69", "F70", "F71", "F72"):
        assert fid in eng_txt

    rust_b = sum(f.stat().st_size for f in (REPO_ROOT / "crates").rglob("*.rs"))
    py_b = sum(f.stat().st_size for f in (REPO_ROOT / "src").glob("*.py"))
    lean_b = sum(f.stat().st_size for f in (REPO_ROOT / "formal").rglob("*.lean"))
    ps_b = sum(f.stat().st_size for f in (REPO_ROOT / "bin").glob("*.ps1")) + sum(
        f.stat().st_size for f in (REPO_ROOT / "scripts").glob("*.ps1")
    )
    sh_b = (
        (REPO_ROOT / "bin/apple-cross").stat().st_size
        + (REPO_ROOT / "bin/macos-cross").stat().st_size
        + sum(f.stat().st_size for f in (REPO_ROOT / "scripts").glob("*.sh"))
    )
    c_b = sum(f.stat().st_size for f in (REPO_ROOT / "src").glob("*.h"))
    total = rust_b + py_b + lean_b + ps_b + sh_b + c_b
    rust_pct = 100.0 * rust_b / total
    assert rust_pct >= 80.5, f"Expected GitHub Linguist Rust >= 80.5%, got {rust_pct:.2f}% (Rust={rust_b}, Py={py_b})"
    assert lean_b > ps_b > sh_b > c_b, "Expected Lean to rank as #3 language ahead of PowerShell, Shell, and C"
