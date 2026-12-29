"""Unit tests for prebuilt macOS Homebrew bottle sysroot (`src/brew_deps.py`)."""

from __future__ import annotations

import hashlib
import io
import json
import os
import struct
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.brew_deps import (
    parse_brew_deps_list,
    parse_macho_dylib_names,
    relocate_macho_install_names,
    rewrite_homebrew_text_placeholders,
    select_bottle_spec,
    stage_brew_deps,
)
from src.export_env import export_toolchain_env
from src.fetch_apple_clt import SDKStageResult


def _build_synthetic_dylib_with_install_names(
    dylib_id: str, deps: list[str]
) -> bytes:
    """Build a minimal 64-bit Mach-O dylib containing LC_ID_DYLIB and LC_LOAD_DYLIB commands."""
    cmds = bytearray()
    ncmds = 0

    def _pack_dylib_cmd(cmd_id: int, name: str) -> bytes:
        raw = name.encode("utf-8") + b"\x00"
        pad = (8 - ((24 + len(raw)) % 8)) % 8
        cmdsize = 24 + len(raw) + pad
        return struct.pack("<IIIIII", cmd_id, cmdsize, 24, 0, 0x00010000, 0x00010000) + raw + (b"\x00" * pad)

    cmds.extend(_pack_dylib_cmd(0x0D, dylib_id))  # LC_ID_DYLIB
    ncmds += 1
    for dep in deps:
        cmds.extend(_pack_dylib_cmd(0x0C, dep))  # LC_LOAD_DYLIB
        ncmds += 1

    header = struct.pack(
        "<IiiIIIII",
        0xFEEDFACF,  # MH_MAGIC_64
        0x0100000C,  # CPU_TYPE_ARM64
        0,
        6,  # MH_DYLIB
        ncmds,
        len(cmds),
        0,
        0,
    )
    return bytes(header) + bytes(cmds)


def _build_synthetic_bottle_tar_gz(formula: str, version: str) -> tuple[bytes, str]:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        files = {
            f"{formula}/{version}/include/{formula}.h": b"#pragma once\nint demo_init(void);\n",
            f"{formula}/{version}/lib/lib{formula}.a": b"!<arch>\n",
            f"{formula}/{version}/lib/lib{formula}.dylib": _build_synthetic_dylib_with_install_names(
                f"@@HOMEBREW_PREFIX@@/opt/{formula}/lib/lib{formula}.dylib",
                [f"@@HOMEBREW_CELLAR@@/zstd/1.5.6/lib/libzstd.1.dylib"],
            ),
            f"{formula}/{version}/lib/pkgconfig/{formula}.pc": (
                f"prefix=@@HOMEBREW_PREFIX@@\n"
                f"libdir=@@HOMEBREW_CELLAR@@/{formula}/{version}/lib\n"
                f"includedir=${{prefix}}/include\n"
                f"Name: {formula}\n"
                f"Version: {version}\n"
                f"Libs: -L${{libdir}} -l{formula}\n"
            ).encode("utf-8"),
            f"{formula}/{version}/lib/cmake/{formula}/{formula}Config.cmake": (
                f'set({formula.upper()}_PREFIX "@@HOMEBREW_PREFIX@@")\n'
            ).encode("utf-8"),
        }
        for rel, body in files.items():
            ti = tarfile.TarInfo(rel)
            ti.size = len(body)
            ti.mode = 0o644
            tf.addfile(ti, io.BytesIO(body))
    raw = buf.getvalue()
    return raw, hashlib.sha256(raw).hexdigest()


def test_parse_brew_deps_and_bottle_selection() -> None:
    assert parse_brew_deps_list("sdl3, libusb; zstd\nfreetype sdl3") == [
        "sdl3",
        "libusb",
        "zstd",
        "freetype",
    ]
    with pytest.raises(ValueError, match="Invalid Homebrew formula"):
        parse_brew_deps_list("../evil")

    meta = {
        "name": "sdl3",
        "bottle": {
            "stable": {
                "files": {
                    "arm64_sequoia": {
                        "url": "https://ghcr.io/v2/homebrew/core/sdl3/blobs/sha256:aaa",
                        "sha256": "a" * 64,
                    },
                    "sequoia": {
                        "url": "https://ghcr.io/v2/homebrew/core/sdl3/blobs/sha256:bbb",
                        "sha256": "b" * 64,
                    },
                    "x86_64_linux": {
                        "url": "https://ghcr.io/v2/homebrew/core/sdl3/blobs/sha256:ccc",
                        "sha256": "c" * 64,
                    },
                }
            }
        },
    }
    tag_arm, url_arm, sha_arm = select_bottle_spec(meta, "arm64")
    assert tag_arm == "arm64_sequoia"
    assert url_arm.endswith("sha256:aaa")
    assert sha_arm == "a" * 64

    tag_x64, url_x64, sha_x64 = select_bottle_spec(meta, "x86_64")
    assert tag_x64 == "sequoia"
    assert url_x64.endswith("sha256:bbb")
    assert sha_x64 == "b" * 64


def test_stage_brew_deps_relocates_pc_cmake_and_macho_install_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    arm_tar, arm_sha = _build_synthetic_bottle_tar_gz("demo", "1.2.3")
    x64_tar, x64_sha = _build_synthetic_bottle_tar_gz("demo", "1.2.3")

    meta = {
        "name": "demo",
        "dependencies": [],
        "bottle": {
            "stable": {
                "files": {
                    "arm64_sequoia": {
                        "url": f"https://ghcr.io/v2/homebrew/core/demo/blobs/sha256:{arm_sha}",
                        "sha256": arm_sha,
                    },
                    "sequoia": {
                        "url": f"https://ghcr.io/v2/homebrew/core/demo/blobs/sha256:{x64_sha}",
                        "sha256": x64_sha,
                    },
                }
            }
        },
    }

    monkeypatch.setattr("src.brew_deps.fetch_formula_metadata", lambda name: meta)
    monkeypatch.setattr("src.brew_deps.fetch_ghcr_anonymous_token", lambda name: "anon-tok")

    downloads: list[tuple[str, str]] = []

    def fake_download(url: str, dest: Path, *, expected_sha256: str = "", headers=None, **kwargs):
        downloads.append((url, (headers or {}).get("Authorization", "")))
        payload = arm_tar if expected_sha256 == arm_sha else x64_tar
        dest.write_bytes(payload)
        from src.common import verify_sha256

        verify_sha256(dest, expected_sha256)
        return dest

    monkeypatch.setattr("src.brew_deps.download_file", fake_download)

    install_name_calls: list[list[str]] = []

    def fake_run_cmd(args, **kwargs):
        install_name_calls.append(list(args))
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr("src.brew_deps.find_llvm_tool", lambda stem: "/usr/bin/llvm-install-name-tool-21")
    monkeypatch.setattr("src.brew_deps.run_cmd", fake_run_cmd)

    sysroot_base = tmp_path / "brew-sysroot"
    result = stage_brew_deps("demo", sysroot_base, work_dir=tmp_path / "w")

    assert result.arm64_dir == (sysroot_base / "arm64").resolve()
    assert result.x86_64_dir == (sysroot_base / "x86_64").resolve()
    assert result.formulas == ("demo",)
    assert len(downloads) == 2
    assert all(auth == "Bearer anon-tok" for _, auth in downloads)

    # Check merged include/lib + rewritten .pc & .cmake placeholders
    pc_text = (result.arm64_dir / "lib" / "pkgconfig" / "demo.pc").read_text(encoding="utf-8")
    assert "@@HOMEBREW_PREFIX@@" not in pc_text
    assert "@@HOMEBREW_CELLAR@@" not in pc_text
    assert result.arm64_dir.as_posix() in pc_text

    cmake_text = (
        result.arm64_dir / "lib" / "cmake" / "demo" / "demoConfig.cmake"
    ).read_text(encoding="utf-8")
    assert "@@HOMEBREW_PREFIX@@" not in cmake_text
    assert result.arm64_dir.as_posix() in cmake_text

    # Check pure-Python Mach-O dylib parser & llvm-install-name-tool invocation
    dylib_path = result.arm64_dir / "lib" / "libdemo.dylib"
    did, deps = parse_macho_dylib_names(dylib_path)
    assert did == "@@HOMEBREW_PREFIX@@/opt/demo/lib/libdemo.dylib"
    assert deps == ["@@HOMEBREW_CELLAR@@/zstd/1.5.6/lib/libzstd.1.dylib"]
    assert any(
        "/usr/bin/llvm-install-name-tool-21" in cmd and "-id" in cmd and "-change" in cmd
        for cmd in install_name_calls
    )

    # Repeat call hits manifest cache in 0s (no extra downloads)
    result2 = stage_brew_deps("demo", sysroot_base, work_dir=tmp_path / "w")
    assert result2.arm64_dir == result.arm64_dir
    assert len(downloads) == 2

    # Verify export_toolchain_env wires brew sysroot + Meson cross file + _PYTHON_HOST_PLATFORM
    sdk = tmp_path / "MacOSX.sdk"
    (sdk / "System" / "Library" / "Frameworks").mkdir(parents=True)
    (sdk / "usr" / "lib").mkdir(parents=True)
    exported = export_toolchain_env(
        work_dir=tmp_path / "env-w",
        staged=SDKStageResult(sdk_path=sdk),
        deployment_target="14.0",
        write_github_files=False,
        brew_sysroot_arm64=result.arm64_dir,
        brew_sysroot_x64=result.x86_64_dir,
    )
    assert exported.env_vars["BREW_SYSROOT_ARM64"] == str(result.arm64_dir)
    assert exported.env_vars["BREW_SYSROOT_X86_64"] == str(result.x86_64_dir)
    assert exported.env_vars["PKG_CONFIG_SYSROOT_DIR_ARM64"] == str(result.arm64_dir)
    assert "pkgconfig" in exported.env_vars["PKG_CONFIG_LIBDIR_ARM64"]
    assert exported.env_vars["_PYTHON_HOST_PLATFORM"] == "macosx-14.0-arm64"
    assert exported.env_vars["_PYTHON_HOST_PLATFORM_X86_64"] == "macosx-14.0-x86_64"
    assert exported.meson_cross_arm64 is not None and exported.meson_cross_arm64.is_file()
    meson_ini = exported.meson_cross_arm64.read_text(encoding="utf-8")
    assert "system = 'darwin'" in meson_ini
    assert "cpu_family = 'aarch64'" in meson_ini
    assert "pkg_config_libdir" in meson_ini
    assert str(result.arm64_dir) in exported.wrappers["macos-arm64-clang"].with_suffix("").read_text(encoding="utf-8")
