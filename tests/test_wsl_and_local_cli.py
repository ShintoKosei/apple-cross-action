"""Unit tests for WSL2 detection, PATH sanitization, DrvFS guard, and `bin/macos-cross` local CLI."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.common import (
    APPLE_SDK_SLA_URL,
    get_input,
    is_drvfs_or_9p_path,
    is_github_actions,
    is_wsl_environment,
    register_scrub_path,
    resolve_local_cache_dir,
    run_cmd,
    sanitize_wsl_path,
    which_linux_tool,
)
from src.fetch_apple_clt import SDKStageResult
from src.local_cli import build_local_build_env, compute_workspace_ext4_cache
from src.local_cli import main as local_cli_main
from src.local_cli import render_env_exports


def test_is_github_actions_detection() -> None:
    assert is_github_actions({"GITHUB_ACTIONS": "true"}) is True
    assert is_github_actions({"GITHUB_ENV": "/tmp/gh_env"}) is True
    assert is_github_actions({}) is False
    assert is_github_actions({"GITHUB_ACTIONS": "false", "GITHUB_ENV": ""}) is False


def test_is_wsl_environment_detection(tmp_path: Path) -> None:
    missing_interop = tmp_path / "no-interop"
    missing_proc = tmp_path / "no-proc-version"

    assert (
        is_wsl_environment(
            {"WSL_DISTRO_NAME": "Ubuntu-24.04"},
            interop_path=missing_interop,
            proc_version_path=missing_proc,
        )
        is True
    )
    assert (
        is_wsl_environment(
            {"WSL_INTEROP": "/run/WSL/123_interop"},
            interop_path=missing_interop,
            proc_version_path=missing_proc,
        )
        is True
    )

    interop_file = tmp_path / "WSLInterop"
    interop_file.write_text("enabled\n", encoding="utf-8")
    assert (
        is_wsl_environment(
            {},
            interop_path=interop_file,
            proc_version_path=missing_proc,
        )
        is True
    )

    proc_ver = tmp_path / "proc_version"
    proc_ver.write_text(
        "Linux version 5.15.153.1-microsoft-standard-WSL2 (gcc)\n", encoding="utf-8"
    )
    assert (
        is_wsl_environment(
            {},
            interop_path=missing_interop,
            proc_version_path=proc_ver,
        )
        is True
    )

    proc_ver_native = tmp_path / "proc_version_native"
    proc_ver_native.write_text(
        "Linux version 6.8.0-45-generic (Ubuntu 24.04)\n", encoding="utf-8"
    )
    assert (
        is_wsl_environment(
            {},
            interop_path=missing_interop,
            proc_version_path=proc_ver_native,
        )
        is False
    )


def test_wsl_path_sanitization_and_which_linux_tool(tmp_path: Path) -> None:
    dirty_posix_path = (
        "/mnt/c/Program Files (x86)/CMake/bin:"
        "/mnt/c/Program Files (x86)/Common Files/Oracle/Java/javapath:"
        "/usr/local/bin:"
        "/mnt/a/Tools (x86)/bin:"
        "/usr/bin:"
        "/opt/my tools (x86)/bin"
    )
    sanitized = sanitize_wsl_path(dirty_posix_path, is_wsl=True)
    assert sanitized == "/usr/local/bin:/usr/bin:/opt/my tools (x86)/bin"
    assert "/mnt/c" not in sanitized
    assert "/mnt/a" not in sanitized

    # Untouched when not running under WSL
    assert sanitize_wsl_path(dirty_posix_path, is_wsl=False) == dirty_posix_path

    # Verify which_linux_tool skips Windows .exe and /mnt/c entries in favor of Linux binaries
    win_dir = tmp_path / "win_tools (x86)"
    win_dir.mkdir()
    (win_dir / "cmake.exe").write_text("win-cmake", encoding="utf-8")
    (win_dir / "java.exe").write_text("win-java", encoding="utf-8")

    linux_dir = tmp_path / "linux_usr_bin"
    linux_dir.mkdir()
    linux_cmake = linux_dir / "cmake"
    linux_java = linux_dir / "java"
    linux_cmake.write_text("#!/bin/sh\n", encoding="utf-8")
    linux_java.write_text("#!/bin/sh\n", encoding="utf-8")
    if os.name != "nt":
        linux_cmake.chmod(0o755)
        linux_java.chmod(0o755)

    combined = os.pathsep.join(
        [
            "/mnt/c/Program Files (x86)/CMake/bin",
            str(win_dir),
            str(linux_dir),
        ]
    )
    assert which_linux_tool("cmake", path=combined, is_wsl=True) == str(linux_cmake)
    assert which_linux_tool("java", path=combined, is_wsl=True) == str(linux_java)
    assert which_linux_tool("cmake.exe", path=combined, is_wsl=True) is None


def test_run_cmd_sanitizes_path_on_wsl(monkeypatch: pytest.MonkeyPatch) -> None:
    captured_env: dict[str, str] = {}

    def fake_run(args, *, cwd=None, env=None, check=True, capture_output=False, text=True):
        captured_env.update(env or {})
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", fake_run)
    run_cmd(
        ["echo", "ok"],
        env={
            "WSL_DISTRO_NAME": "Ubuntu-24.04",
            "PATH": "/mnt/c/Program Files (x86)/CMake/bin:/usr/bin",
        },
    )
    assert captured_env["PATH"] == "/usr/bin"


def test_drvfs_and_9p_mount_detection_and_cache_guard(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mountinfo = (
        "28 1 8:16 / / rw,relatime - ext4 /dev/sdc rw,discard\n"
        "55 28 0:44 / /mnt/c rw,noatime - 9p drvfs rw,dirsync\n"
        "56 28 0:45 / /winshare rw,noatime - drvfs C:\\134 rw\n"
    )
    assert is_drvfs_or_9p_path("/mnt/c/Users/dev/cache", mounts_text=mountinfo) is True
    assert is_drvfs_or_9p_path("/mnt/A/workspace/cache", mounts_text=mountinfo) is True
    assert is_drvfs_or_9p_path("/winshare/macos-cache", mounts_text=mountinfo) is True
    assert is_drvfs_or_9p_path("/home/dev/.cache/macos-cross", mounts_text=mountinfo) is False

    # strict_drvfs=True rejects DrvFS / 9p cache paths immediately with clear instructions
    with pytest.raises(ValueError, match="NTFS case-insensitivity"):
        resolve_local_cache_dir(
            "/mnt/c/Users/dev/cache",
            strict_drvfs=True,
            home_dir="/home/dev",
            mounts_text=mountinfo,
        )

    with pytest.raises(ValueError, match="--cache-dir ~/.cache/macos-cross"):
        resolve_local_cache_dir(
            "/winshare/cache",
            strict_drvfs=True,
            home_dir="/home/dev",
            mounts_text=mountinfo,
        )

    # strict_drvfs=False warns to stderr and auto-falls back to ~/.cache/macos-cross on ext4
    resolved = resolve_local_cache_dir(
        "/mnt/c/Users/dev/cache",
        strict_drvfs=False,
        home_dir="/home/dev",
        mounts_text=mountinfo,
    )
    assert resolved.as_posix() == "/home/dev/.cache/macos-cross"
    err_text = capsys.readouterr().err
    assert "DrvFS" in err_text
    assert ".framework/Versions/Current" in err_text

    # Fallback itself on DrvFS must fail with ValueError
    with pytest.raises(ValueError, match="Fallback cache directory"):
        resolve_local_cache_dir(
            "/mnt/c/cache",
            strict_drvfs=False,
            home_dir="/mnt/c/Users/dev",
            mounts_text=mountinfo,
        )


def test_local_cli_setup_0s_cached_reuse_and_clean_env_eval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cache_dir = tmp_path / "ext4-cache"
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("GITHUB_ENV", raising=False)
    monkeypatch.delenv("GITHUB_STATE", raising=False)
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path / "runner-temp"))
    monkeypatch.delenv("RUNNER_TOOL_CACHE", raising=False)

    # Fail-closed license gate without --accept-apple-sdk-license
    with pytest.raises(SystemExit) as exc:
        local_cli_main(["setup", "--cache-dir", str(cache_dir)])
    assert exc.value.code != 0
    assert APPLE_SDK_SLA_URL in capsys.readouterr().err

    calls = {"apt": 0, "stage": 0, "rcodesign": 0, "dmg": 0}

    def fake_apt(*args: object, **kwargs: object) -> None:
        calls["apt"] += 1

    def fake_stage(work_dir: Path, **kwargs: object) -> SDKStageResult:
        calls["stage"] += 1
        sdk = work_dir / "MacOSX.sdk"
        (sdk / "System" / "Library" / "Frameworks").mkdir(parents=True, exist_ok=True)
        (sdk / "usr" / "lib").mkdir(parents=True, exist_ok=True)
        rt = work_dir / "clt-runtime" / "usr" / "lib" / "clang" / "16" / "lib" / "darwin" / "libclang_rt.osx.a"
        rt.parent.mkdir(parents=True, exist_ok=True)
        rt.write_bytes(b"!<arch>\n")
        swift_dir = work_dir / "clt-runtime" / "usr" / "lib" / "swift" / "macosx"
        swift_dir.mkdir(parents=True, exist_ok=True)
        cxx_dir = work_dir / "clt-runtime" / "usr" / "include" / "c++" / "v1"
        cxx_dir.mkdir(parents=True, exist_ok=True)
        return SDKStageResult(
            sdk_path=sdk,
            sdk_version="15.2",
            clang_rt_path=rt,
            swift_macosx_dir=swift_dir,
            cxx_include_dir=cxx_dir,
        )

    def fake_rcodesign(*, tool_cache_dir: Path, work_dir: Path) -> Path:
        calls["rcodesign"] += 1
        out = tool_cache_dir / "rcodesign" / "0.29.0" / "bin" / "rcodesign"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text("#!/bin/sh\n", encoding="utf-8")
        return out

    def fake_dmg(*, tool_cache_dir: Path, work_dir: Path) -> Path:
        calls["dmg"] += 1
        out = tool_cache_dir / "libdmg-hfsplus" / "bin" / "dmg"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text("#!/bin/sh\n", encoding="utf-8")
        return out

    monkeypatch.setattr("src.local_cli.install_apt_packages", fake_apt)
    monkeypatch.setattr("src.local_cli.stage_sdk", fake_stage)
    monkeypatch.setattr("src.local_cli.install_rcodesign", fake_rcodesign)
    monkeypatch.setattr("src.local_cli.install_libdmg_hfsplus", fake_dmg)

    # First run stages into persistent cache
    rc1 = local_cli_main(
        ["setup", "--accept-apple-sdk-license", "--cache-dir", str(cache_dir)]
    )
    assert rc1 == 0
    assert calls == {"apt": 1, "stage": 1, "rcodesign": 1, "dmg": 1}
    assert (cache_dir / "state.json").is_file()
    # Persistent local cache MUST NOT be registered for post.mjs deletion
    assert not (tmp_path / "runner-temp" / ".macos-cross-scrub-paths").exists()
    capsys.readouterr()

    # Second run reuses cached toolchain in 0s (zero extra downloads/installs)
    rc2 = local_cli_main(
        ["setup", "--accept-apple-sdk-license", "--cache-dir", str(cache_dir)]
    )
    assert rc2 == 0
    assert calls == {"apt": 1, "stage": 1, "rcodesign": 1, "dmg": 1}
    assert "0s reuse" in capsys.readouterr().out

    # Test `macos-cross env` stdout purity and shell-eval safety
    monkeypatch.setenv("WSL_DISTRO_NAME", "Ubuntu-24.04")
    monkeypatch.setenv(
        "PATH", "/mnt/c/Program Files (x86)/CMake/bin:/usr/local/bin:/usr/bin"
    )
    rc_env = local_cli_main(["env", "--cache-dir", str(cache_dir)])
    assert rc_env == 0
    env_captured = capsys.readouterr()
    assert env_captured.err == ""
    lines = [ln for ln in env_captured.out.splitlines() if ln.strip()]
    assert lines, "Expected export lines on stdout"
    exported_map: dict[str, str] = {}
    for line in lines:
        assert line.startswith("export "), f"Non-export line leaked to stdout: {line!r}"
        tokens = shlex.split(line)
        assert tokens[0] == "export" and "=" in tokens[1]
        k, v = tokens[1].split("=", 1)
        exported_map[k] = v

    assert "/mnt/c" not in exported_map["PATH"]
    assert str(cache_dir / "env" / "bin") in exported_map["PATH"]
    for req_key in (
        "SDKROOT",
        "MACOSX_SDKROOT",
        "MACOSX_DEPLOYMENT_TARGET",
        "APPLE_CLANG_RT_OSX",
        "APPLE_SWIFT_LIB_DIR",
        "APPLE_CXX_INCLUDE_DIR",
        "CARGO_TARGET_AARCH64_APPLE_DARWIN_LINKER",
        "CARGO_TARGET_X86_64_APPLE_DARWIN_LINKER",
        "CC_aarch64_apple_darwin",
        "CXX_aarch64_apple_darwin",
        "CMAKE_TOOLCHAIN_MACOS_ARM64",
        "CMAKE_TOOLCHAIN_MACOS_X86_64",
    ):
        assert req_key in exported_map and exported_map[req_key], f"Missing {req_key}"

    # Verify Kotlin/Native exports render when configured in state
    state = json.loads((cache_dir / "state.json").read_text(encoding="utf-8"))
    state["kotlin_native"] = {
        "kotlin_version": "2.5.0",
        "targets": "macos_arm64",
        "konan_dir": str(cache_dir / "konan"),
        "init_script": str(cache_dir / "kotlin-overlay" / "kmp-macos-init.gradle"),
        "gradle_args": f"--init-script={cache_dir / 'kotlin-overlay' / 'kmp-macos-init.gradle'}",
        "overlay_repo": str(cache_dir / "kotlin-overlay" / "maven-overlay"),
    }
    kn_lines = render_env_exports(
        state,
        include_kotlin_native=True,
        base_path="/mnt/c/Program Files (x86)/Java/bin:/usr/bin",
        is_wsl=True,
    )
    kn_text = "\n".join(kn_lines)
    assert "export KONAN_DATA_DIR=" in kn_text
    assert "export KMP_MACOS_INIT_GRADLE=" in kn_text
    assert "export KMP_MACOS_GRADLE_ARGS=" in kn_text
    assert "/mnt/c" not in kn_text


def test_local_cli_package_dispatches_dmg_out_on_drvfs_and_scrubs_temp_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache_dir = tmp_path / "ext4-cache"
    bin_dir = cache_dir / "env" / "bin"
    bin_dir.mkdir(parents=True)
    state = {
        "schema_version": 1,
        "arch": "x86_64",
        "bin_dir": str(bin_dir),
        "rcodesign_path": str(cache_dir / "tools" / "rcodesign"),
        "dmg_path": str(cache_dir / "tools" / "dmg"),
        "env_vars": {"SDKROOT": str(cache_dir / "sdk" / "MacOSX.sdk")},
    }
    (cache_dir / "state.json").write_text(json.dumps(state), encoding="utf-8")

    captured: dict[str, str] = {}
    secret_file = tmp_path / "temp-signing.p12"

    def fake_pkg_run() -> None:
        captured["app-name"] = get_input("app-name")
        captured["bundle-id"] = get_input("bundle-id")
        captured["dmg-out"] = get_input("dmg-out")
        captured["output-dir"] = get_input("output-dir")
        captured["arm64-binary"] = get_input("arm64-binary")
        captured["SDKROOT"] = os.environ.get("SDKROOT", "")
        # Simulate writing a temporary .p12 secret registered for scrubbing
        secret_file.write_bytes(b"ephemeral-p12")
        register_scrub_path(secret_file)

    fake_mod = SimpleNamespace(run=fake_pkg_run)
    orig_import = __import__("importlib").import_module

    def fake_import(name: str, package: str | None = None):
        if name == "src.package_macos":
            return fake_mod
        return orig_import(name, package)

    monkeypatch.setattr("src.local_cli.importlib.import_module", fake_import)

    rc = local_cli_main(
        [
            "package",
            "--cache-dir",
            str(cache_dir),
            "--app-name",
            "DemoApp",
            "--bundle-id",
            "com.example.demo",
            "--arm64-binary",
            "/tmp/demo-arm64",
            "--output-dir",
            "/mnt/c/Users/dev/Desktop/out",
            "--dmg-out",
            "/mnt/c/Users/dev/Desktop/DemoApp-macos-arm64.dmg",
        ]
    )
    assert rc == 0
    assert captured["app-name"] == "DemoApp"
    assert captured["bundle-id"] == "com.example.demo"
    assert captured["dmg-out"] == "/mnt/c/Users/dev/Desktop/DemoApp-macos-arm64.dmg"
    assert captured["output-dir"] == "/mnt/c/Users/dev/Desktop/out"
    assert captured["SDKROOT"] == str(cache_dir / "sdk" / "MacOSX.sdk")
    # Temporary signing secret scrubbed while persistent cache remains intact
    assert not secret_file.exists()
    assert (cache_dir / "state.json").is_file()


def test_bin_macos_cross_is_pure_lf_and_valid_bash() -> None:
    wrapper = REPO_ROOT / "bin" / "macos-cross"
    raw = wrapper.read_bytes()
    assert b"\r\n" not in raw, "bin/macos-cross must use pure LF line endings"
    assert raw.startswith(b"#!/usr/bin/env bash\n")

    bash_exe = shutil.which("bash")
    if bash_exe:
        proc = subprocess.run(
            [bash_exe, "-n", str(wrapper)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr


def test_local_cli_build_pins_ext4_workspace_caches_for_drvfs(tmp_path: Path) -> None:
    cache_dir = tmp_path / "ext4-cache"
    state = {
        "bin_dir": str(cache_dir / "env" / "bin"),
        "rcodesign_path": str(cache_dir / "tools" / "rcodesign"),
        "dmg_path": str(cache_dir / "tools" / "dmg"),
        "env_vars": {
            "SDKROOT": str(cache_dir / "sdk" / "MacOSX.sdk"),
            "MESON_CROSS_MACOS_ARM64": str(cache_dir / "env" / "toolchains" / "macos-arm64.meson.ini"),
            "_PYTHON_HOST_PLATFORM": "macosx-14.0-arm64",
        },
    }
    drvfs_ws = "/mnt/c/Projects/MyApp"
    env = build_local_build_env(
        cache_dir=cache_dir,
        state=state,
        workspace_dir=drvfs_ws,
        base_env={"PATH": "/usr/bin", "CARGO_TARGET_DIR": "/mnt/c/Projects/MyApp/target"},
    )
    expected_ws_cache = compute_workspace_ext4_cache(cache_dir, drvfs_ws)
    assert env["MACOS_CROSS_WORKSPACE_CACHE"] == str(expected_ws_cache)
    # On DrvFS, CARGO_TARGET_DIR & GRADLE_USER_HOME are pinned onto native ext4!
    assert env["CARGO_TARGET_DIR"] == str(expected_ws_cache / "cargo-target")
    assert env["GRADLE_USER_HOME"] == str(expected_ws_cache / "gradle-user-home")
    assert env["MACOS_CROSS_CMAKE_BUILD_DIR"] == str(expected_ws_cache / "cmake-build")
    assert env["MESON_CROSS_MACOS_ARM64"].endswith("macos-arm64.meson.ini")
    assert env["_PYTHON_HOST_PLATFORM"] == "macosx-14.0-arm64"


def test_local_cli_remote_test_dispatches_polls_and_downloads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("src.local_cli.which_linux_tool", lambda name, **kw: "/usr/bin/gh")
    monkeypatch.setattr("time.sleep", lambda s: None)

    calls: list[list[str]] = []
    view_polls = {"count": 0}

    def fake_run_cmd(args, *, check=True, capture_output=False, **kwargs):
        cmd = list(args)
        calls.append(cmd)
        if cmd[1:3] == ["workflow", "run"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[1:3] == ["run", "list"]:
            payload = [
                {
                    "databaseId": 987654,
                    "status": "queued",
                    "conclusion": None,
                    "url": "https://github.com/owner/repo/actions/runs/987654",
                }
            ]
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")
        if cmd[1:3] == ["run", "view"]:
            view_polls["count"] += 1
            status = "in_progress" if view_polls["count"] == 1 else "completed"
            conclusion = None if status == "in_progress" else "success"
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps(
                    {
                        "status": status,
                        "conclusion": conclusion,
                        "url": "https://github.com/owner/repo/actions/runs/987654",
                    }
                ),
                stderr="",
            )
        if cmd[1:3] == ["run", "download"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"Unexpected gh command: {cmd}")

    monkeypatch.setattr("src.local_cli.run_cmd", fake_run_cmd)
    out_dir = tmp_path / "artifacts"
    rc = local_cli_main(
        [
            "remote-test",
            "--repo",
            "owner/repo",
            "--workflow",
            "build-and-test-on-idroid.yml",
            "--ref",
            "main",
            "--artifact",
            "ios-test-results",
            "--out-dir",
            str(out_dir),
            "--poll-seconds",
            "10",
            "--input",
            "system=ios",
        ]
    )
    assert rc == 0
    assert calls[0][1:4] == ["workflow", "run", "build-and-test-on-idroid.yml"]
    assert "-f" in calls[0] and "system=ios" in calls[0]
    assert view_polls["count"] == 2
    assert any(c[1:3] == ["run", "download"] and "--name" in c and "ios-test-results" in c for c in calls)
