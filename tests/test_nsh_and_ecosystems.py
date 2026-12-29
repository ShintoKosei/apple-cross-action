"""Unit tests for Native Shell (nsh.dev), Linux `codesign` shim, Zig/PyO3 exports, and Marketplace metadata."""

from __future__ import annotations

import json
import os
import shutil
import struct
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.codesign_shim import (
    APPLE_TIMESTAMP_URL,
    build_rcodesign_sign_command,
    main as codesign_main,
    parse_codesign_args,
)
from src.common import resolve_effective_deployment_target
from src.export_env import export_toolchain_env
from src.fetch_apple_clt import SDKStageResult
from src.local_cli import render_env_exports
from src.setup_tools import NSH_INSTALL_SCRIPT_URL, install_nsh
from src.verify_artifacts import (
    CPU_TYPE_ARM64,
    LC_BUILD_VERSION,
    LC_CODE_SIGNATURE,
    MH_MAGIC_64,
    PLATFORM_MACOS,
)


def _build_synthetic_macho64(*, signed: bool = True) -> bytes:
    """Construct a minimal valid 64-bit ARM64 Mach-O binary with optional LC_CODE_SIGNATURE."""
    cmds = bytearray()
    ncmds = 0

    # LC_BUILD_VERSION (24 bytes): macOS 14.0
    minos = (14 << 16) | (0 << 8) | 0
    sdk = (15 << 16) | (0 << 8) | 0
    cmds.extend(struct.pack("<IIIIII", LC_BUILD_VERSION, 24, PLATFORM_MACOS, minos, sdk, 0))
    ncmds += 1

    sig_payload = b"\xfa\xde\x0c\xc0" + b"\x00" * 28
    if signed:
        # 32-byte header + 24-byte LC_BUILD_VERSION + 16-byte LC_CODE_SIGNATURE = 72
        sig_offset = 72
        cmds.extend(struct.pack("<IIII", LC_CODE_SIGNATURE, 16, sig_offset, len(sig_payload)))
        ncmds += 1

    header = struct.pack(
        "<IiiIIIII",
        MH_MAGIC_64,
        CPU_TYPE_ARM64,
        0,
        2,  # MH_EXECUTE
        ncmds,
        len(cmds),
        0,
        0,
    )
    out = bytearray(header)
    out.extend(cmds)
    if signed:
        out.extend(sig_payload)
    return bytes(out)


def test_codesign_shim_sign_modes_and_flags(tmp_path: Path) -> None:
    ent_file = tmp_path / "entitlements.plist"
    ent_file.write_text("<plist/>", encoding="utf-8")

    # 1. Ad-hoc signing: -f -s - --timestamp=none --entitlements ...
    parsed_adhoc = parse_codesign_args(
        [
            "-f",
            "-s",
            "-",
            "--timestamp=none",
            "--entitlements",
            str(ent_file),
            "--preserve-metadata=entitlements",
            "MyApp.app",
        ]
    )
    assert parsed_adhoc.mode == "sign"
    assert parsed_adhoc.force is True
    assert parsed_adhoc.sign_identity == "-"
    assert parsed_adhoc.timestamp_mode == "none"
    assert parsed_adhoc.preserve_metadata == ["entitlements"]

    from src.common import format_rcodesign_entitlements_arg

    cmd_adhoc = build_rcodesign_sign_command(
        parsed_adhoc, "MyApp.app", rcodesign_bin="/usr/local/bin/rcodesign", environ={}
    )
    assert cmd_adhoc == [
        "/usr/local/bin/rcodesign",
        "sign",
        "--entitlements-xml-path",
        format_rcodesign_entitlements_arg(ent_file),
        "MyApp.app",
    ]
    assert "--timestamp-url" not in cmd_adhoc

    # 2. Certificate signing with --options runtime, --timestamp, -i, and MACOS_CROSS_P12_*
    p12 = tmp_path / "cert.p12"
    pw = tmp_path / "cert.pw"
    p12.write_bytes(b"p12")
    pw.write_text("secret", encoding="utf-8")

    parsed_cert = parse_codesign_args(
        [
            "--force",
            "--sign",
            "Developer ID Application: Example Corp",
            "--options",
            "runtime",
            "--timestamp",
            "--preserve-metadata=identifier,entitlements",
            "-i",
            "com.example.nshapp",
            f"--entitlements={ent_file}",
            "MyApp.app",
        ]
    )
    cmd_cert = build_rcodesign_sign_command(
        parsed_cert,
        "MyApp.app",
        rcodesign_bin="rcodesign",
        environ={
            "MACOS_CROSS_P12_FILE": str(p12),
            "MACOS_CROSS_P12_PASSWORD_FILE": str(pw),
        },
    )
    assert cmd_cert == [
        "rcodesign",
        "sign",
        "--p12-file",
        str(p12),
        "--p12-password-file",
        str(pw),
        "--entitlements-xml-path",
        format_rcodesign_entitlements_arg(ent_file),
        "--code-signature-flags",
        "runtime",
        "--binary-identifier",
        "com.example.nshapp",
        "--timestamp-url",
        APPLE_TIMESTAMP_URL,
        "MyApp.app",
    ]

    # 3. Certificate signing with --timestamp=none omits --timestamp-url
    parsed_cert_nots = parse_codesign_args(
        ["-fs", str(p12), "-o", "runtime", "--timestamp=none", "MyApp.app"]
    )
    cmd_nots = build_rcodesign_sign_command(
        parsed_cert_nots, "MyApp.app", rcodesign_bin="rcodesign", environ={}
    )
    assert "--p12-file" in cmd_nots and str(p12) in cmd_nots
    assert "--code-signature-flags" in cmd_nots and "runtime" in cmd_nots
    assert "--timestamp-url" not in cmd_nots

    # 4. Unknown Keychain identity without MACOS_CROSS_P12_FILE fails cleanly
    parsed_missing = parse_codesign_args(["-s", "Developer ID Application: Missing", "MyApp.app"])
    with pytest.raises(ValueError, match="MACOS_CROSS_P12_FILE"):
        build_rcodesign_sign_command(parsed_missing, "MyApp.app", environ={})


def test_codesign_shim_verify_and_display_modes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Build a signed nested .app bundle
    signed_app = tmp_path / "Signed.app"
    main_bin = signed_app / "Contents" / "MacOS" / "Signed"
    helper_bin = signed_app / "Contents" / "Frameworks" / "Helper.app" / "Contents" / "MacOS" / "Helper"
    main_bin.parent.mkdir(parents=True)
    helper_bin.parent.mkdir(parents=True)
    main_bin.write_bytes(_build_synthetic_macho64(signed=True))
    helper_bin.write_bytes(_build_synthetic_macho64(signed=True))

    rc_ok = codesign_main(["--verify", "--deep", "--strict", "-v", str(signed_app)])
    assert rc_ok == 0
    assert "valid on disk" in capsys.readouterr().err

    # Also test short `-v` without `-s`/`-d` as verify mode
    assert codesign_main(["-v", "--deep", str(signed_app)]) == 0
    capsys.readouterr()

    # Unsigned nested helper MUST fail `--verify --deep --strict`
    unsigned_app = tmp_path / "Unsigned.app"
    u_main = unsigned_app / "Contents" / "MacOS" / "Unsigned"
    u_helper = unsigned_app / "Contents" / "Frameworks" / "libfoo.dylib"
    u_main.parent.mkdir(parents=True)
    u_helper.parent.mkdir(parents=True)
    u_main.write_bytes(_build_synthetic_macho64(signed=True))
    u_helper.write_bytes(_build_synthetic_macho64(signed=False))

    rc_fail = codesign_main(["--verify", "--deep", "--strict", str(unsigned_app)])
    assert rc_fail != 0
    assert "LC_CODE_SIGNATURE" in capsys.readouterr().err

    # Display mode (`-d`) delegates to `rcodesign print-signature-info`
    recorded: list[list[str]] = []

    def fake_run_cmd(args, **kwargs):
        recorded.append(list(args))
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr("src.codesign_shim._find_rcodesign", lambda: "/opt/bin/rcodesign")
    monkeypatch.setattr("src.codesign_shim.run_cmd", fake_run_cmd)
    rc_disp = codesign_main(["-dvvv", str(signed_app)])
    assert rc_disp == 0
    assert recorded == [["/opt/bin/rcodesign", "print-signature-info", str(signed_app)]]


def test_nsh_deployment_target_auto_bump_and_preservation(tmp_path: Path) -> None:
    plain_ws = tmp_path / "plain-ws"
    plain_ws.mkdir()
    assert resolve_effective_deployment_target("13.0", install_nsh=False, workspace_dir=plain_ws) == (
        "13.0",
        False,
    )

    # install_nsh=True bumps 13.0 -> 14.0
    assert resolve_effective_deployment_target("13.0", install_nsh=True, workspace_dir=plain_ws) == (
        "14.0",
        True,
    )

    # Explicit higher version (15.0) is preserved
    assert resolve_effective_deployment_target("15.0", install_nsh=True, workspace_dir=plain_ws) == (
        "15.0",
        True,
    )

    # Presence of nsh.json in workspace triggers 14.0 auto-bump even if install_nsh=False
    nsh_ws = tmp_path / "nsh-ws"
    nsh_ws.mkdir()
    (nsh_ws / "nsh.json").write_text('{"name":"demo"}\n', encoding="utf-8")
    assert resolve_effective_deployment_target("13.0", install_nsh=False, workspace_dir=nsh_ws) == (
        "14.0",
        True,
    )
    assert resolve_effective_deployment_target("15.0", install_nsh=False, workspace_dir=nsh_ws) == (
        "15.0",
        True,
    )


def test_install_nsh_caching_and_nsh_install_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh_env = tmp_path / "gh_env"
    gh_path = tmp_path / "gh_path"
    gh_env.write_text("", encoding="utf-8")
    gh_path.write_text("", encoding="utf-8")
    monkeypatch.setenv("GITHUB_ENV", str(gh_env))
    monkeypatch.setenv("GITHUB_PATH", str(gh_path))

    fetches: list[str] = []
    runs: list[tuple[list[str], dict[str, str]]] = []

    class FakeResp:
        def read(self) -> bytes:
            return b"#!/bin/sh\necho installing nsh\n"

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

    def fake_http(url: str, **kwargs):
        fetches.append(url)
        return FakeResp()

    def fake_run_cmd(args, *, env=None, **kwargs):
        env_dict = dict(env or {})
        runs.append((list(args), env_dict))
        install_dir = Path(env_dict["NSH_INSTALL_DIR"])
        (install_dir / "bin").mkdir(parents=True, exist_ok=True)
        (install_dir / "runtime").mkdir(parents=True, exist_ok=True)
        (install_dir / "bin" / "nsh").write_text("#!/bin/sh\n", encoding="utf-8")
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr("src.setup_tools.http_request_with_retry", fake_http)
    monkeypatch.setattr("src.setup_tools.run_cmd", fake_run_cmd)

    tool_cache = tmp_path / "tool-cache"
    work_dir = tmp_path / "work"
    work_dir.mkdir()

    # 1. Tagged release install keeps NSH_INSTALL_DIR whole and caches in tool_cache/nsh/<ver>/<arch>
    info1 = install_nsh(
        nsh_version="v0.1.0",
        arch="x86_64",
        tool_cache_dir=tool_cache,
        work_dir=work_dir,
    )
    expected_dir = tool_cache / "nsh" / "v0.1.0" / "x86_64"
    assert info1["nsh_install_dir"] == str(expected_dir)
    assert info1["nsh_path"] == str(expected_dir / "bin" / "nsh")
    assert fetches == [NSH_INSTALL_SCRIPT_URL]
    assert runs[0][1]["NSH_INSTALL_DIR"] == str(expected_dir)
    assert runs[0][1]["NSH_VERSION"] == "v0.1.0"
    assert f"NSH_INSTALL_DIR={expected_dir}" in gh_env.read_text(encoding="utf-8")
    assert str(expected_dir / "bin") in gh_path.read_text(encoding="utf-8").splitlines()

    # 2. Repeat invocation hits cache in 0s (zero extra downloads or shell executions)
    info2 = install_nsh(
        nsh_version="v0.1.0",
        arch="x86_64",
        tool_cache_dir=tool_cache,
        work_dir=work_dir,
    )
    assert info2["nsh_path"] == info1["nsh_path"]
    assert len(fetches) == 1
    assert len(runs) == 1

    # 3. Nightly installs pass `--nightly` CLI arg
    install_nsh(
        nsh_version="nightly",
        arch="x86_64",
        tool_cache_dir=tool_cache,
        work_dir=work_dir,
    )
    assert "--nightly" in runs[1][0]


def test_zig_pyo3_archflags_and_codesign_shim_exports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sdk_dir = tmp_path / "MacOSX.sdk"
    (sdk_dir / "System" / "Library" / "Frameworks").mkdir(parents=True)
    (sdk_dir / "usr" / "lib").mkdir(parents=True)
    swift_dir = tmp_path / "clt-runtime" / "usr" / "lib" / "swift" / "macosx"
    swift_dir.mkdir(parents=True)

    staged = SDKStageResult(
        sdk_path=sdk_dir,
        sdk_version="15.2",
        swift_macosx_dir=swift_dir,
    )
    gh_env = tmp_path / "gh_env"
    gh_path = tmp_path / "gh_path"
    gh_env.write_text("", encoding="utf-8")
    gh_path.write_text("", encoding="utf-8")
    monkeypatch.setenv("GITHUB_ENV", str(gh_env))
    monkeypatch.setenv("GITHUB_PATH", str(gh_path))

    work_dir = tmp_path / "work"
    work_dir.mkdir()
    exported = export_toolchain_env(
        work_dir=work_dir,
        staged=staged,
        deployment_target="14.0",
        install_codesign_shim=True,
        nsh_detected=True,
    )

    assert exported.codesign_shim_path == work_dir / "bin" / ("codesign.exe" if os.name == "nt" else "codesign")
    assert exported.codesign_shim_path.is_file()
    _shim_sh = exported.codesign_shim_path.with_suffix("") if exported.codesign_shim_path.suffix.lower() == ".exe" else exported.codesign_shim_path
    shim_text = _shim_sh.read_text(encoding="utf-8")
    assert "src.codesign_shim" in shim_text

    bash_exe = shutil.which("bash")
    if bash_exe:
        subprocess.run([bash_exe, "-n", str(_shim_sh)], check=True)

    zig_args = exported.env_vars["ZIG_MACOS_SDK_ARGS"]
    assert f"-isysroot {sdk_dir}" in zig_args
    assert f"-F{sdk_dir / 'System' / 'Library' / 'Frameworks'}" in zig_args
    assert f"-L{sdk_dir / 'usr' / 'lib'}" in zig_args
    assert f"-L{swift_dir}" in zig_args
    assert exported.env_vars["PYO3_CROSS_MACOS_SDKROOT"] == str(sdk_dir)
    assert exported.env_vars["ARCHFLAGS_MACOS_ARM64"] == "-arch arm64"
    assert exported.env_vars["ARCHFLAGS_MACOS_X86_64"] == "-arch x86_64"
    assert exported.env_vars["MACOS_CROSS_NSH_DETECTED"] == "true"

    # Also verify `macos-cross env` (`render_env_exports`) exports Zig/PyO3/NSH vars
    state = {
        "bin_dir": str(exported.bin_dir),
        "env_vars": dict(exported.env_vars, NSH_INSTALL_DIR=str(tmp_path / "nsh")),
        "nsh": {"nsh_bin_dir": str(tmp_path / "nsh" / "bin")},
    }
    env_output = "\n".join(render_env_exports(state, base_path="/usr/bin", is_wsl=False))
    for key in (
        "ZIG_MACOS_SDK_ARGS",
        "PYO3_CROSS_MACOS_SDKROOT",
        "ARCHFLAGS_MACOS_ARM64",
        "ARCHFLAGS_MACOS_X86_64",
        "NSH_INSTALL_DIR",
        "MACOS_CROSS_NSH_DETECTED",
    ):
        assert f"export {key}=" in env_output


def test_root_action_yml_marketplace_metadata() -> None:
    import yaml

    root_data = yaml.safe_load((REPO_ROOT / "action.yml").read_text(encoding="utf-8"))
    assert root_data["name"] == "Apple Cross-Compile & DMG/IPA Packager (Linux)"
    assert root_data["author"] == "ShintoKosei"
    assert len(root_data["description"]) <= 125
    assert root_data["branding"] == {"icon": "package", "color": "blue"}
    for inp in ("install-nsh", "nsh-version", "install-codesign-shim"):
        assert inp in root_data["inputs"]
    for out in ("nsh-path", "codesign-shim-path"):
        assert out in root_data["outputs"]
