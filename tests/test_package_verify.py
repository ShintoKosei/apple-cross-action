"""Unit tests for src.verify_artifacts, src.icns_gen, and src.package_macos."""

from __future__ import annotations

import base64
import io
import os
import plistlib
import struct
import sys
from pathlib import Path

import pytest
from PIL import Image

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from src import icns_gen
from src import package_macos as pkg
from src import verify_artifacts as va


def _build_synthetic_macho64(
    *,
    cputype: int = va.CPU_TYPE_ARM64,
    platform: int | None = va.PLATFORM_MACOS,
    include_codesign: bool = True,
    magic: int = va.MH_MAGIC_64,
) -> bytes:
    """Build a minimal valid 64-bit Mach-O binary with LC_BUILD_VERSION and LC_CODE_SIGNATURE."""
    cmds = bytearray()
    ncmds = 0

    if platform is not None:
        # build_version_command: cmd (4), cmdsize (4), platform (4), minos (4), sdk (4), ntools (4)
        minos = (13 << 16) | (0 << 8) | 0
        sdk = (15 << 16) | (2 << 8) | 0
        cmds.extend(struct.pack("<IIIIII", va.LC_BUILD_VERSION, 24, platform, minos, sdk, 0))
        ncmds += 1

    # Reserve payload space for synthetic code signature data after load commands.
    cs_blob = b"\xfa\xde\x0c\xc0" + b"\x00" * 60
    if include_codesign:
        cs_offset = 32 + len(cmds) + 16
        cmds.extend(struct.pack("<IIII", va.LC_CODE_SIGNATURE, 16, cs_offset, len(cs_blob)))
        ncmds += 1

    header = struct.pack(
        "<IIIIIIII",
        magic,
        cputype,
        0,         # cpusubtype
        2,         # MH_EXECUTE
        ncmds,
        len(cmds),
        0,         # flags
        0,         # reserved
    )
    body = header + bytes(cmds) + (cs_blob if include_codesign else b"\x00" * 16)
    return body


def _build_synthetic_fat_macho(slices: list[tuple[int, bytes]]) -> bytes:
    """Wrap multiple thin 64-bit Mach-O slices in a big-endian FAT_MAGIC universal binary."""
    header_size = 8 + 20 * len(slices)
    # Align slices to 16-byte boundaries for realism.
    cur_off = (header_size + 15) & ~15
    fat_entries = bytearray()
    slice_blobs = bytearray(b"\x00" * (cur_off - header_size))

    for cputype, blob in slices:
        fat_entries.extend(struct.pack(">IIIII", cputype, 0, cur_off, len(blob), 4))
        slice_blobs.extend(blob)
        cur_off += len(blob)
        pad = ((cur_off + 15) & ~15) - cur_off
        if pad:
            slice_blobs.extend(b"\x00" * pad)
            cur_off += pad

    return struct.pack(">II", va.FAT_MAGIC, len(slices)) + bytes(fat_entries) + bytes(slice_blobs)


def _build_synthetic_dmg(
    *,
    signature: bytes = va.KOLY_SIGNATURE,
    version: int = va.KOLY_VERSION,
    header_size: int = va.KOLY_HEADER_SIZE,
    data_bytes: bytes = b"SYNTHETIC_UDZO_DATA" * 32,
    xml_bytes: bytes = b'<?xml version="1.0" encoding="UTF-8"?>\n<plist version="1.0"><dict><key>resource-fork</key><dict><key>blkx</key><array/></dict></dict></plist>\n',
    override_data_len: int | None = None,
    override_xml_len: int | None = None,
) -> bytes:
    """Build a valid (or intentionally corrupted) UDIF koly v4 .dmg byte image."""
    data_offset = 0
    data_length = len(data_bytes) if override_data_len is None else override_data_len
    xml_offset = len(data_bytes)
    xml_length = len(xml_bytes) if override_xml_len is None else override_xml_len

    trailer = bytearray(512)
    trailer[0:4] = signature
    struct.pack_into(">III", trailer, 4, version, header_size, 1)
    struct.pack_into(">QQQ", trailer, 16, 0, data_offset, data_length)
    struct.pack_into(">QQ", trailer, 216, xml_offset, xml_length)
    struct.pack_into(">Q", trailer, 492, 64)  # sector_count

    return data_bytes + xml_bytes + bytes(trailer)


def test_verify_macho_positive_thin_and_universal(tmp_path: Path):
    arm_bin = tmp_path / "app-arm64"
    x64_bin = tmp_path / "app-x64"
    uni_bin = tmp_path / "app-universal"

    arm_bytes = _build_synthetic_macho64(cputype=va.CPU_TYPE_ARM64)
    x64_bytes = _build_synthetic_macho64(cputype=va.CPU_TYPE_X86_64)
    uni_bytes = _build_synthetic_fat_macho(
        [(va.CPU_TYPE_ARM64, arm_bytes), (va.CPU_TYPE_X86_64, x64_bytes)]
    )

    arm_bin.write_bytes(arm_bytes)
    x64_bin.write_bytes(x64_bytes)
    uni_bin.write_bytes(uni_bytes)

    res_arm = va.verify_macho(arm_bin, expected_archs=["arm64"])
    assert not res_arm.is_universal
    assert res_arm.archs == ("arm64",)
    assert res_arm.slices[0].build_platform == va.PLATFORM_MACOS
    assert res_arm.slices[0].has_code_signature is True

    res_x64 = va.verify_macho(x64_bin, expected_archs=["x86_64"])
    assert res_x64.archs == ("x86_64",)

    res_uni = va.verify_macho(uni_bin, expected_archs=["universal"])
    assert res_uni.is_universal is True
    assert set(res_uni.archs) == {"arm64", "x86_64"}


def test_verify_macho_negative_controls(tmp_path: Path):
    # 1. Missing LC_CODE_SIGNATURE must fail.
    unsigned = tmp_path / "unsigned"
    unsigned.write_bytes(_build_synthetic_macho64(include_codesign=False))
    with pytest.raises(va.VerificationError, match="LC_CODE_SIGNATURE"):
        va.verify_macho(unsigned)

    # 2. Wrong LC_BUILD_VERSION platform (iOS=2 instead of macOS=1) must fail.
    ios_bin = tmp_path / "ios-bin"
    ios_bin.write_bytes(_build_synthetic_macho64(platform=va.PLATFORM_IOS))
    with pytest.raises(va.VerificationError, match="platform mismatch"):
        va.verify_macho(ios_bin)

    # 3. Missing LC_BUILD_VERSION must fail.
    no_bv = tmp_path / "no-bv"
    no_bv.write_bytes(_build_synthetic_macho64(platform=None))
    with pytest.raises(va.VerificationError, match="LC_BUILD_VERSION"):
        va.verify_macho(no_bv)

    # 4. Wrong CPU slice must fail.
    x64_only = tmp_path / "x64-only"
    x64_only.write_bytes(_build_synthetic_macho64(cputype=va.CPU_TYPE_X86_64))
    with pytest.raises(va.VerificationError, match="CPU slice mismatch"):
        va.verify_macho(x64_only, expected_archs=["arm64"])

    # 5. Non-Mach-O magic (e.g. ELF) must fail.
    elf = tmp_path / "elf-bin"
    elf.write_bytes(b"\x7fELF" + b"\x00" * 64)
    with pytest.raises(va.VerificationError, match="unrecognized Mach-O magic"):
        va.verify_macho(elf)


def test_verify_dmg_positive_and_negative_controls(tmp_path: Path):
    good_dmg = tmp_path / "good.dmg"
    good_dmg.write_bytes(_build_synthetic_dmg())
    res = va.verify_dmg(good_dmg, max_size_bytes=1024 * 1024)
    assert res.version == 4
    assert res.header_size == 512
    assert res.data_fork_length > 0
    assert res.xml_length > 0

    # CLI integration check (exit 0 on valid Mach-O + valid DMG).
    arm_bin = tmp_path / "cli-arm64"
    arm_bin.write_bytes(_build_synthetic_macho64(cputype=va.CPU_TYPE_ARM64))
    assert va.main(["--macho", str(arm_bin), "--arch", "arm64", "--dmg", str(good_dmg)]) == 0

    # Negative 1: bad koly magic.
    bad_magic = tmp_path / "bad-magic.dmg"
    bad_magic.write_bytes(_build_synthetic_dmg(signature=b"NOPE"))
    with pytest.raises(va.VerificationError, match="trailer signature"):
        va.verify_dmg(bad_magic)

    # Negative 2: bad koly version.
    bad_ver = tmp_path / "bad-ver.dmg"
    bad_ver.write_bytes(_build_synthetic_dmg(version=3))
    with pytest.raises(va.VerificationError, match="koly version"):
        va.verify_dmg(bad_ver)

    # Negative 3: bad header_size.
    bad_hdr = tmp_path / "bad-hdr.dmg"
    bad_hdr.write_bytes(_build_synthetic_dmg(header_size=256))
    with pytest.raises(va.VerificationError, match="header_size"):
        va.verify_dmg(bad_hdr)

    # Negative 4: truncated file < 512 bytes.
    tiny = tmp_path / "tiny.dmg"
    tiny.write_bytes(b"koly" + b"\x00" * 100)
    with pytest.raises(va.VerificationError, match="too small"):
        va.verify_dmg(tiny)

    # Negative 5: out-of-bounds XML fork length.
    bad_xml_len = tmp_path / "bad-xml-len.dmg"
    bad_xml_len.write_bytes(_build_synthetic_dmg(override_xml_len=999999))
    with pytest.raises(va.VerificationError, match="XML fork"):
        va.verify_dmg(bad_xml_len)

    # Negative 6: size limit exceeded.
    with pytest.raises(va.VerificationError, match="exceeds max allowed"):
        va.verify_dmg(good_dmg, max_size_bytes=100)


def test_png_1024_to_icns_conversion(tmp_path: Path):
    src_png = tmp_path / "icon.png"
    img = Image.new("RGBA", (1024, 1024), (24, 118, 210, 255))
    img.save(src_png, format="PNG")

    out_icns = tmp_path / "AppIcon.icns"
    icns_gen.generate_icns(src_png, out_icns)

    chunks = icns_gen.parse_icns_chunks(out_icns)
    expected_dims = {
        b"ic11": (32, 32),
        b"ic12": (64, 64),
        b"ic07": (128, 128),
        b"ic13": (256, 256),
        b"ic08": (256, 256),
        b"ic14": (512, 512),
        b"ic09": (512, 512),
        b"ic10": (1024, 1024),
    }
    assert set(chunks.keys()) == set(expected_dims.keys())
    for ostype, expected_size in expected_dims.items():
        with Image.open(io.BytesIO(chunks[ostype])) as decoded:
            assert decoded.format == "PNG"
            assert decoded.size == expected_size


def test_bottom_up_nested_app_signing_order(tmp_path: Path):
    macho = _build_synthetic_macho64(cputype=va.CPU_TYPE_ARM64)
    app = tmp_path / "SampleApp.app"

    # Root app
    (app / "Contents" / "MacOS").mkdir(parents=True)
    (app / "Contents" / "Info.plist").write_bytes(
        pkg.build_info_plist(app_name="SampleApp", bundle_id="com.example.sample", version="1.0.0")
    )
    (app / "Contents" / "MacOS" / "SampleApp").write_bytes(macho)

    # Top-level standalone dylib
    fw_dir = app / "Contents" / "Frameworks"
    fw_dir.mkdir(parents=True)
    standalone_dylib = fw_dir / "libsample.dylib"
    standalone_dylib.write_bytes(macho)

    # Nested framework with versioned binary + Info.plist
    framework = fw_dir / "SampleFramework.framework"
    fw_ver_a = framework / "Versions" / "A"
    (fw_ver_a / "Resources").mkdir(parents=True)
    fw_bin = fw_ver_a / "SampleFramework"
    fw_bin.write_bytes(macho)
    (fw_ver_a / "Resources" / "Info.plist").write_bytes(
        pkg.build_info_plist(app_name="SampleFramework", bundle_id="com.example.fw", version="1.0.0")
    )

    # Nested helper .app containing an even deeper .dylib
    helper_app = fw_dir / "SampleApp Helper.app"
    (helper_app / "Contents" / "MacOS").mkdir(parents=True)
    (helper_app / "Contents" / "Frameworks").mkdir(parents=True)
    (helper_app / "Contents" / "Info.plist").write_bytes(
        pkg.build_info_plist(app_name="SampleApp Helper", bundle_id="com.example.helper", version="1.0.0")
    )
    (helper_app / "Contents" / "MacOS" / "SampleApp Helper").write_bytes(macho)
    helper_dylib = helper_app / "Contents" / "Frameworks" / "libhelper.dylib"
    helper_dylib.write_bytes(macho)

    targets = pkg.collect_sign_targets(app)
    resolved = [t.resolve() for t in targets]

    # Deepest nested dylib inside Helper.app MUST be signed before Helper.app.
    assert resolved.index(helper_dylib.resolve()) < resolved.index(helper_app.resolve())
    # Framework binary MUST be signed before the framework bundle wrapper.
    assert resolved.index(fw_bin.resolve()) < resolved.index(framework.resolve())
    # Standalone dylib and nested bundles MUST ALL precede the outer .app.
    assert resolved.index(standalone_dylib.resolve()) < resolved.index(app.resolve())
    assert resolved.index(framework.resolve()) < resolved.index(app.resolve())
    assert resolved.index(helper_app.resolve()) < resolved.index(app.resolve())
    # Outer .app MUST ALWAYS be last!
    assert resolved[-1] == app.resolve()

    # verify_app_bundle should also find and verify all 5 Mach-O binaries inside the tree.
    verified = va.verify_app_bundle(app)
    assert len(verified) == 5


def test_assemble_native_app_bundle_and_secret_scrub_registration(tmp_path: Path, monkeypatch):
    manifest = tmp_path / ".scrub-manifest"
    monkeypatch.setenv("MACOS_CROSS_SCRUB_MANIFEST", str(manifest))

    binary = tmp_path / "demo"
    binary.write_bytes(_build_synthetic_macho64(cputype=va.CPU_TYPE_ARM64))
    icon_png = tmp_path / "icon.png"
    Image.new("RGBA", (1024, 1024), (10, 200, 120, 255)).save(icon_png, format="PNG")

    app_bundle = tmp_path / "out" / "DemoApp.app"
    pkg.assemble_native_app_bundle(
        binary_path=binary,
        app_bundle=app_bundle,
        app_name="DemoApp",
        bundle_id="com.example.demo",
        version="2.3.4",
        min_macos_version="13.0",
        icon_path=str(icon_png),
    )

    assert (app_bundle / "Contents" / "PkgInfo").read_bytes() == b"APPL????"
    assert (app_bundle / "Contents" / "Resources" / "AppIcon.icns").is_file()
    info = plistlib.loads((app_bundle / "Contents" / "Info.plist").read_bytes())
    assert info["CFBundleIdentifier"] == "com.example.demo"
    assert info["CFBundleVersion"] == "2.3.4"
    assert info["CFBundleIconFile"] == "AppIcon"
    assert info["LSMinimumSystemVersion"] == "13.0"

    # Verify temporary .p12 and password files are registered in scrub manifest.
    secrets_dir = tmp_path / "secrets"
    cfg = pkg.SigningConfig(
        identity="Developer ID Application",
        p12_base64=base64.b64encode(b"FAKE-P12-BYTES").decode("ascii"),
        p12_password="test-password",
    )
    p12_path, pw_path = pkg._prepare_signing_credentials(cfg, secrets_dir)
    assert p12_path is not None and p12_path.is_file()
    assert pw_path is not None and pw_path.is_file()

    scrub_lines = [line.strip() for line in manifest.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert os.path.abspath(str(p12_path)) in scrub_lines
    assert os.path.abspath(str(pw_path)) in scrub_lines


def test_drvfs_dmg_out_stages_intermediate_work_on_native_ext4(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("GITHUB_ENV", raising=False)

    ext4_cache = tmp_path / "ext4-cache"
    ext4_cache.mkdir()

    # 1. Direct path detection for /mnt/c/... must stage on native ext4 outside /mnt/*.
    stage_root, on_drvfs = pkg.resolve_package_staging(
        "/mnt/c/export/out",
        "/mnt/c/export/Desktop/MyApp.dmg",
        cache_dir=ext4_cache,
    )
    try:
        assert on_drvfs is True
        assert not str(stage_root).replace("\\", "/").startswith("/mnt/")
        assert ext4_cache.resolve() in stage_root.resolve().parents
    finally:
        if stage_root.exists():
            import shutil

            shutil.rmtree(stage_root, ignore_errors=True)

    # 2. End-to-end package_macos with simulated DrvFS dmg_out verifies HFS+/signing
    #    happens inside native ext4 staging and finished .dmg lands at exact dmg_out.
    arm_bin = tmp_path / "input-arm64"
    arm_bin.write_bytes(_build_synthetic_macho64(cputype=va.CPU_TYPE_ARM64))

    simulated_drvfs_dir = tmp_path / "simulated_drvfs"
    simulated_drvfs_dir.mkdir()
    final_dmg_out = simulated_drvfs_dir / "Desktop" / "CustomOutput.dmg"

    orig_is_drvfs = pkg.is_drvfs_or_9p_path

    def _fake_is_drvfs(path, mounts_text=None):
        if "simulated_drvfs" in str(path):
            return True
        return orig_is_drvfs(path, mounts_text=mounts_text)

    monkeypatch.setattr(pkg, "is_drvfs_or_9p_path", _fake_is_drvfs)

    recorded: dict[str, Path] = {}

    def _fake_sign(app_bundle: Path, cfg, work_dir: Path):
        recorded["signed_app"] = app_bundle
        recorded["sign_work_dir"] = work_dir
        return [app_bundle]

    def _fake_create_dmg(app_bundle: Path, output_dmg: Path, *, volume_name: str, work_dir: Path, backend: str = ""):
        recorded["dmg_app"] = app_bundle
        recorded["dmg_work_dir"] = work_dir
        recorded["staged_dmg"] = output_dmg
        output_dmg.parent.mkdir(parents=True, exist_ok=True)
        output_dmg.write_bytes(_build_synthetic_dmg())
        return output_dmg

    monkeypatch.setattr(pkg, "sign_app_bundle", _fake_sign)
    monkeypatch.setattr(pkg, "create_dmg", _fake_create_dmg)

    outputs = pkg.package_macos(
        app_name="DemoApp",
        bundle_id="com.example.demo",
        arm64_binary=str(arm_bin),
        strip_symbols=False,
        output_dir=simulated_drvfs_dir / "out",
        dmg_out=final_dmg_out,
        cache_dir=ext4_cache,
    )

    # Intermediate signing and HFS+ DMG staging MUST occur under ext4_cache, never simulated_drvfs.
    assert ext4_cache.resolve() in recorded["signed_app"].resolve().parents
    assert ext4_cache.resolve() in recorded["dmg_work_dir"].resolve().parents
    assert "simulated_drvfs" not in str(recorded["dmg_work_dir"])

    # Final DMG MUST be copied to exact dmg_out path and pass UDIF koly v4 verification.
    assert final_dmg_out.is_file()
    assert Path(outputs["dmg-arm64-path"]).resolve() == final_dmg_out.resolve()
    assert va.verify_dmg(final_dmg_out).version == 4
    # Ephemeral ext4 staging directory must be cleaned up afterwards.
    assert not recorded["dmg_work_dir"].exists()


def test_create_dmg_invokes_libdmg_two_arg_cli(tmp_path: Path, monkeypatch):
    app = tmp_path / "Sample.app"
    (app / "Contents" / "MacOS").mkdir(parents=True)
    (app / "Contents" / "MacOS" / "Sample").write_bytes(
        _build_synthetic_macho64(cputype=va.CPU_TYPE_ARM64)
    )
    out_dmg = tmp_path / "Sample-macos-arm64.dmg"
    work = tmp_path / "work"
    work.mkdir()

    invoked: list[list[str]] = []

    def _fake_find_tool(candidates, env_var=""):
        if "genisoimage" in candidates:
            return "/usr/bin/genisoimage"
        if "dmg" in candidates:
            return "/opt/tools/dmg"
        raise AssertionError(f"Unexpected tool lookup: {candidates}")

    def _fake_run_cmd(args, **kwargs):
        invoked.append(list(args))
        if args[0] == "/usr/bin/genisoimage":
            iso_path = Path(args[args.index("-o") + 1])
            iso_path.write_bytes(b"FAKE_HFS_ISO")
        elif args[0] == "/opt/tools/dmg":
            Path(args[2]).write_bytes(_build_synthetic_dmg())

    monkeypatch.setattr(pkg, "_find_tool", _fake_find_tool)
    monkeypatch.setattr(pkg, "run_cmd", _fake_run_cmd)
    if os.name == "nt":
        # Avoid Windows symlink privilege requirement in unit test.
        monkeypatch.setattr(os, "symlink", lambda src, dst: Path(dst).write_text(str(src), encoding="utf-8"))

    res = pkg.create_dmg(app, out_dmg, volume_name="Sample", work_dir=work, backend="legacy")
    assert res == out_dmg
    assert out_dmg.is_file()

    dmg_cmds = [cmd for cmd in invoked if cmd[0] == "/opt/tools/dmg"]
    assert len(dmg_cmds) == 1
    # fanquake/libdmg-hfsplus@1cc791e4 dmg/dmg.c expects exact 2-arg syntax: `dmg <in.iso> <out.dmg>` (no `build` subcommand).
    assert len(dmg_cmds[0]) == 3
    assert "build" not in dmg_cmds[0]
    assert dmg_cmds[0][1].endswith(".raw.iso")
    assert Path(dmg_cmds[0][2]) == out_dmg


def test_create_dmg_default_pure_python_udzo_zero_external_tools(tmp_path: Path, monkeypatch):
    app = tmp_path / "ZeroToolApp.app"
    (app / "Contents" / "MacOS").mkdir(parents=True)
    (app / "Contents" / "Info.plist").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<plist version="1.0"><dict>'
        "<key>CFBundleExecutable</key><string>ZeroToolApp</string>"
        "<key>CFBundleIdentifier</key><string>com.example.zerotool</string>"
        "</dict></plist>\n",
        encoding="utf-8",
    )
    exe = app / "Contents" / "MacOS" / "ZeroToolApp"
    exe.write_bytes(_build_synthetic_macho64(cputype=va.CPU_TYPE_ARM64))
    os.chmod(exe, 0o644)

    def _forbid_external_tools(*_a, **_kw):
        raise AssertionError("Pure-Python UDZO create_dmg must not look up genisoimage or C dmg")

    monkeypatch.setattr(pkg, "_find_tool", _forbid_external_tools)
    out_dmg = tmp_path / "ZeroToolApp.dmg"
    built = pkg.create_dmg(app, out_dmg, volume_name="ZeroToolApp", work_dir=tmp_path)
    assert built == out_dmg and built.is_file()
    verified = va.verify_dmg(built, deep_payload=True)
    assert verified.version == 4


def _build_macho_with_segments(segment_names: list[str]) -> bytes:
    cmds = bytearray()
    for name in segment_names:
        raw_name = name.encode("ascii")[:16].ljust(16, b"\x00")
        # Minimal LC_SEGMENT_64 command (72 bytes: cmd, cmdsize, segname[16], ...).
        seg_cmd = struct.pack("<II", pkg.LC_SEGMENT_64, 72) + raw_name + b"\x00" * 48
        cmds.extend(seg_cmd)
    header = struct.pack(
        "<IIIIIIII",
        va.MH_MAGIC_64,
        va.CPU_TYPE_ARM64,
        0,
        2,
        len(segment_names),
        len(cmds),
        0,
        0,
    )
    return header + bytes(cmds)


def test_strip_macho_uses_debug_strip_when_dwarf_follows_linkedit(tmp_path: Path, monkeypatch):
    normal_bin = tmp_path / "normal-arm64"
    normal_bin.write_bytes(_build_macho_with_segments(["__PAGEZERO", "__TEXT", "__DATA", "__LINKEDIT"]))

    go_dwarf_bin = tmp_path / "go-dwarf-arm64"
    go_dwarf_bin.write_bytes(
        _build_macho_with_segments(["__PAGEZERO", "__TEXT", "__DATA", "__LINKEDIT", "__DWARF"])
    )

    assert pkg.has_segment_after_linkedit(normal_bin) is False
    assert pkg.has_segment_after_linkedit(go_dwarf_bin) is True

    invoked: list[list[str]] = []
    monkeypatch.setattr(pkg._common, "find_llvm_tool", lambda stem, **kw: "/usr/bin/llvm-strip-18")
    monkeypatch.setattr(pkg, "_find_tool", lambda cands, env_var="": "/usr/bin/llvm-strip-18")
    monkeypatch.setattr(pkg, "run_cmd", lambda args, **kw: invoked.append(list(args)))

    pkg.strip_macho_binary(normal_bin)
    pkg.strip_macho_binary(go_dwarf_bin)

    assert invoked[0] == ["/usr/bin/llvm-strip-18", "-x", str(normal_bin)]
    assert invoked[1] == ["/usr/bin/llvm-strip-18", "-S", "-x", str(go_dwarf_bin)]


def test_nsh_min_macos_version_safeguard_and_explicit_preservation(tmp_path: Path, monkeypatch):
    # 1. Baseline non-NSH project keeps default 13.0.
    plain_ws = tmp_path / "plain-ws"
    plain_ws.mkdir()
    ver, bumped = pkg.resolve_effective_min_macos_version(
        "13.0", environ={"GITHUB_WORKSPACE": str(plain_ws)}, workspace_dir=plain_ws
    )
    assert (ver, bumped) == ("13.0", False)

    # 2. MACOS_CROSS_NSH_DETECTED="true" bumps 13.0 -> 14.0.
    ver, bumped = pkg.resolve_effective_min_macos_version(
        "13.0",
        environ={"MACOS_CROSS_NSH_DETECTED": "true"},
        workspace_dir=plain_ws,
    )
    assert (ver, bumped) == ("14.0", True)

    # 3. nsh.json in workspace bumps 13.0 -> 14.0.
    nsh_ws = tmp_path / "nsh-ws"
    nsh_ws.mkdir()
    (nsh_ws / "nsh.json").write_text('{"name":"demo"}\n', encoding="utf-8")
    ver, bumped = pkg.resolve_effective_min_macos_version(
        "13.0", environ={"GITHUB_WORKSPACE": str(nsh_ws)}, workspace_dir=nsh_ws
    )
    assert (ver, bumped) == ("14.0", True)

    # 4. MACOSX_DEPLOYMENT_TARGET >= 14.0 with default 13.0 bumps -> 14.0.
    ver, bumped = pkg.resolve_effective_min_macos_version(
        "13.0",
        environ={"MACOSX_DEPLOYMENT_TARGET": "14.2"},
        workspace_dir=plain_ws,
    )
    assert (ver, bumped) == ("14.0", True)

    # 5. Explicit higher version (15.0) is always preserved even with NSH detected.
    ver, bumped = pkg.resolve_effective_min_macos_version(
        "15.0",
        environ={"MACOS_CROSS_NSH_DETECTED": "true", "MACOSX_DEPLOYMENT_TARGET": "14.0"},
        workspace_dir=nsh_ws,
    )
    assert (ver, bumped) == ("15.0", False)

    # 6. End-to-end package_macos writes LSMinimumSystemVersion=14.0 when nsh.json is present
    #    and preserves 15.0 when explicitly passed.
    monkeypatch.setenv("GITHUB_WORKSPACE", str(nsh_ws))
    monkeypatch.delenv("MACOS_CROSS_NSH_DETECTED", raising=False)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("GITHUB_ENV", raising=False)

    arm_bin = tmp_path / "nsh-arm64"
    arm_bin.write_bytes(_build_synthetic_macho64(cputype=va.CPU_TYPE_ARM64))
    monkeypatch.setattr(pkg, "sign_app_bundle", lambda app_bundle, cfg, work_dir: [app_bundle])

    out_auto = tmp_path / "out-auto"
    pkg.package_macos(
        app_name="NshAutoApp",
        bundle_id="com.example.nshauto",
        arm64_binary=str(arm_bin),
        strip_symbols=False,
        build_dmg=False,
        output_dir=out_auto,
    )
    plist_auto = plistlib.loads((out_auto / "NshAutoApp.app" / "Contents" / "Info.plist").read_bytes())
    assert plist_auto["LSMinimumSystemVersion"] == "14.0"

    out_explicit = tmp_path / "out-explicit"
    pkg.package_macos(
        app_name="NshExplicitApp",
        bundle_id="com.example.nshexplicit",
        min_macos_version="15.0",
        arm64_binary=str(arm_bin),
        strip_symbols=False,
        build_dmg=False,
        output_dir=out_explicit,
    )
    plist_exp = plistlib.loads((out_explicit / "NshExplicitApp.app" / "Contents" / "Info.plist").read_bytes())
    assert plist_exp["LSMinimumSystemVersion"] == "15.0"


def _build_macho64_with_filetype(filetype: int, cputype: int = va.CPU_TYPE_ARM64) -> bytes:
    cmds = bytearray()
    minos = (13 << 16) | (0 << 8) | 0
    sdk = (15 << 16) | (2 << 8) | 0
    cmds.extend(struct.pack("<IIIIII", va.LC_BUILD_VERSION, 24, va.PLATFORM_MACOS, minos, sdk, 0))
    cs_blob = b"\xfa\xde\x0c\xc0" + b"\x00" * 60
    cs_offset = 32 + len(cmds) + 16
    cmds.extend(struct.pack("<IIII", va.LC_CODE_SIGNATURE, 16, cs_offset, len(cs_blob)))
    header = struct.pack("<IIIIIIII", va.MH_MAGIC_64, cputype, 0, filetype, 2, len(cmds), 0, 0)
    return header + bytes(cmds) + cs_blob


def test_plugin_and_framework_bundles_accept_mh_bundle_and_mh_dylib(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("GITHUB_ENV", raising=False)
    monkeypatch.setattr(pkg, "sign_app_bundle", lambda app_bundle, cfg, work_dir: [app_bundle])

    vst_bin = tmp_path / "MySynth"
    vst_bin.write_bytes(_build_macho64_with_filetype(va.MH_BUNDLE))
    fw_bin = tmp_path / "MySDK"
    fw_bin.write_bytes(_build_macho64_with_filetype(va.MH_DYLIB))

    # Verify verify_macho accepts MH_BUNDLE and MH_DYLIB explicitly.
    res_bundle = va.verify_macho(vst_bin, allowed_filetypes=[va.MH_BUNDLE])
    assert res_bundle.slices[0].filetype == va.MH_BUNDLE
    res_dylib = va.verify_macho(fw_bin, allowed_filetypes=[va.MH_DYLIB])
    assert res_dylib.slices[0].filetype == va.MH_DYLIB
    with pytest.raises(va.VerificationError, match="filetype mismatch"):
        va.verify_macho(vst_bin, allowed_filetypes=[va.MH_EXECUTE])

    # Package as .vst3 plugin bundle (CFBundlePackageType == BNDL).
    out_vst = tmp_path / "out-vst"
    vst_outputs = pkg.package_macos(
        app_name="MySynth",
        bundle_id="com.example.mysynth",
        bundle_type="plugin",
        bundle_extension=".vst3",
        arm64_binary=str(vst_bin),
        strip_symbols=False,
        build_dmg=False,
        output_dir=out_vst,
    )
    vst_bundle = Path(vst_outputs["app-path"])
    assert vst_bundle.name == "MySynth.vst3"
    assert (vst_bundle / "Contents" / "PkgInfo").read_bytes() == b"BNDL????"
    vst_plist = plistlib.loads((vst_bundle / "Contents" / "Info.plist").read_bytes())
    assert vst_plist["CFBundlePackageType"] == "BNDL"

    # Package as .framework bundle (CFBundlePackageType == FMWK).
    out_fw = tmp_path / "out-fw"
    fw_outputs = pkg.package_macos(
        app_name="MySDK",
        bundle_id="com.example.mysdk",
        bundle_type="framework",
        arm64_binary=str(fw_bin),
        strip_symbols=False,
        build_dmg=False,
        output_dir=out_fw,
    )
    fw_bundle = Path(fw_outputs["app-path"])
    assert fw_bundle.name == "MySDK.framework"
    fw_plist = plistlib.loads((fw_bundle / "Versions" / "A" / "Resources" / "Info.plist").read_bytes())
    assert fw_plist["CFBundlePackageType"] == "FMWK"


def test_unity_mono_normalization_and_nested_plugin_signing_order(tmp_path: Path):
    exe_macho = _build_macho64_with_filetype(va.MH_EXECUTE)
    dylib_macho = _build_macho64_with_filetype(va.MH_DYLIB)
    bundle_macho = _build_macho64_with_filetype(va.MH_BUNDLE)

    app = tmp_path / "UnityGame.app"
    (app / "Contents" / "MacOS").mkdir(parents=True)
    (app / "Contents" / "Info.plist").write_bytes(
        pkg.build_info_plist(app_name="UnityGame", bundle_id="com.example.unity", version="1.0.0")
    )
    main_exe = app / "Contents" / "MacOS" / "UnityGame"
    main_exe.write_bytes(exe_macho)
    if os.name != "nt":
        main_exe.chmod(0o644)

    # Unity MonoBleedingEdge nested dylib + PlugIns audio bundle + .vst3
    mono_dylib = app / "Contents" / "Frameworks" / "MonoBleedingEdge" / "libmonobdwgc-2.0.dylib"
    mono_dylib.parent.mkdir(parents=True)
    mono_dylib.write_bytes(dylib_macho)

    audio_bundle = app / "Contents" / "PlugIns" / "AudioPlugin.bundle"
    (audio_bundle / "Contents" / "MacOS").mkdir(parents=True)
    (audio_bundle / "Contents" / "Info.plist").write_bytes(
        pkg.build_info_plist(app_name="AudioPlugin", bundle_id="com.example.audio", version="1.0.0", package_type="BNDL")
    )
    audio_bin = audio_bundle / "Contents" / "MacOS" / "AudioPlugin"
    audio_bin.write_bytes(bundle_macho)
    if os.name != "nt":
        audio_bin.chmod(0o644)

    vst3 = app / "Contents" / "PlugIns" / "Synth.vst3"
    (vst3 / "Contents" / "MacOS").mkdir(parents=True)
    (vst3 / "Contents" / "Info.plist").write_bytes(
        pkg.build_info_plist(app_name="Synth", bundle_id="com.example.synth", version="1.0.0", package_type="BNDL")
    )
    (vst3 / "Contents" / "MacOS" / "Synth").write_bytes(bundle_macho)

    normalized = pkg.normalize_bundle_executables(app)
    assert normalized >= 2
    if os.name != "nt":
        assert (main_exe.stat().st_mode & 0o111) == 0o111
        assert (audio_bin.stat().st_mode & 0o111) == 0o111

    targets = [t.resolve() for t in pkg.collect_sign_targets(app)]
    assert mono_dylib.resolve() in targets
    assert audio_bundle.resolve() in targets
    assert vst3.resolve() in targets
    assert targets.index(mono_dylib.resolve()) < targets.index(app.resolve())
    assert targets.index(audio_bundle.resolve()) < targets.index(app.resolve())
    assert targets.index(vst3.resolve()) < targets.index(app.resolve())
    assert targets[-1] == app.resolve()


def test_extract_dsym_runs_before_strip_and_emits_zip(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("GITHUB_ENV", raising=False)

    arm_bin = tmp_path / "demo-arm64"
    arm_bin.write_bytes(_build_synthetic_macho64(cputype=va.CPU_TYPE_ARM64))

    events: list[str] = []

    def _fake_find_llvm(stem, **kwargs):
        return f"/usr/lib/llvm-21/bin/{stem}"

    def _fake_run_cmd(args, **kwargs):
        exe_name = Path(args[0]).name
        events.append(exe_name)
        if exe_name == "dsymutil":
            dsym_out = Path(args[args.index("-o") + 1])
            (dsym_out / "Contents" / "Resources" / "DWARF").mkdir(parents=True, exist_ok=True)
            (dsym_out / "Contents" / "Info.plist").write_text("<plist/>", encoding="utf-8")
            (dsym_out / "Contents" / "Resources" / "DWARF" / "demo").write_bytes(b"DWARF_DATA")

    monkeypatch.setattr(pkg, "_find_llvm_tool", _fake_find_llvm)
    monkeypatch.setattr(pkg, "run_cmd", _fake_run_cmd)
    monkeypatch.setattr(pkg, "sign_app_bundle", lambda app_bundle, cfg, work_dir: [app_bundle])

    out_dir = tmp_path / "out-dsym"
    outputs = pkg.package_macos(
        app_name="DsymApp",
        bundle_id="com.example.dsym",
        arm64_binary=str(arm_bin),
        extract_dsym=True,
        strip_symbols=True,
        build_dmg=False,
        output_dir=out_dir,
    )

    assert events == ["dsymutil", "llvm-strip"]
    dsym_zip = Path(outputs["dsym-paths"])
    assert dsym_zip.is_file()
    import zipfile

    with zipfile.ZipFile(dsym_zip, "r") as zf:
        assert any(name.endswith("Contents/Resources/DWARF/demo") for name in zf.namelist())

    # Also verify no-DWARF release binary fallback still produces a valid .dSYM.zip.
    monkeypatch.setattr(pkg, "run_cmd", lambda args, **kwargs: None)
    nodwarf_zip = tmp_path / "nodwarf.dSYM.zip"
    pkg.extract_dsym_archive(arm_bin, nodwarf_zip, work_dir=tmp_path)
    with zipfile.ZipFile(nodwarf_zip, "r") as zf:
        names = zf.namelist()
        assert any(name.endswith(".dSYM/Contents/Info.plist") for name in names)


def test_package_macos_pillar2_pkg_xcframework_homebrew_updater_and_signpost(
    tmp_path: Path, monkeypatch
):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("GITHUB_ENV", raising=False)
    summary_file = tmp_path / "step_summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_file))

    arm_bin = tmp_path / "app-arm64"
    arm_bin.write_bytes(_build_synthetic_macho64(cputype=va.CPU_TYPE_ARM64))

    lib_arm = tmp_path / "libcore_arm64.a"
    lib_arm.write_bytes(b"!<arch>\nARM64_STATIC_LIB")
    headers = tmp_path / "include"
    headers.mkdir()
    (headers / "core.h").write_text("int core_ver(void);\n", encoding="utf-8")

    # Mock rcodesign invocations; ensure static-archive .xcframework under adhoc never calls rcodesign.
    rcodesign_calls: list[list[str]] = []

    def _fake_sign_app(app_bundle, cfg, work_dir):
        rcodesign_calls.append(["sign_app", app_bundle.name])
        return [app_bundle]

    monkeypatch.setattr(pkg, "sign_app_bundle", _fake_sign_app)
    monkeypatch.setattr(
        pkg,
        "run_cmd",
        lambda args, **kw: rcodesign_calls.append(list(args)),
    )

    out_dir = tmp_path / "dist-p2"
    outputs = pkg.package_macos(
        app_name="PillarApp",
        bundle_id="com.example.pillarapp",
        version="1.2.3",
        arm64_binary=str(arm_bin),
        strip_symbols=False,
        build_dmg=False,
        build_pkg=True,
        pkg_install_location="/Applications",
        build_xcframework=True,
        xcframework_name="CoreSDK",
        xcframework_slices=f"macos-arm64={lib_arm}",
        xcframework_headers=str(headers),
        generate_homebrew=True,
        homebrew_homepage="https://example.com/pillarapp",
        homebrew_desc="Pillar test app",
        homebrew_url_arm64="https://example.com/releases/PillarApp-1.2.3.pkg",
        build_updater_archive=True,
        output_dir=out_dir,
    )

    # 1. Flat .pkg built & valid
    pkg_file = Path(outputs["pkg-paths"])
    assert pkg_file.is_file()
    from src.pkg_builder import verify_flat_pkg

    pkg_report = verify_flat_pkg(pkg_file)
    assert pkg_report["valid"] is True
    assert pkg_report["package_info"]["identifier"] == "com.example.pillarapp"

    # 2. XCFramework built & zipped with 64-char SHA-256 checksum (without calling rcodesign on static .a xcfw)
    xcfw_zip = Path(outputs["xcframework-path"])
    assert xcfw_zip.is_file()
    assert len(outputs["xcframework-checksum"]) == 64
    assert rcodesign_calls == [["sign_app", "PillarApp.app"]]

    # 3. Homebrew Cask generated pointing at .pkg with real SHA-256
    rb_file = Path(outputs["homebrew-path"])
    assert rb_file.is_file()
    rb_text = rb_file.read_text(encoding="utf-8")
    assert 'cask "pillarapp" do' in rb_text
    assert 'pkg "' in rb_text

    # 4. Auto-updater .app.tar.gz archive generated
    upd_tar = Path(outputs["updater-archive-paths"])
    assert upd_tar.is_file()

    # 5. Collapsible companion signpost written to GITHUB_STEP_SUMMARY
    assert summary_file.is_file()
    summary_text = summary_file.read_text(encoding="utf-8")
    assert "ShintoKosei/xcode-linux-arm-action" in summary_text


def test_auxiliary_executable_in_contents_macos_is_signed_before_outer_app(tmp_path: Path):
    exe_macho = _build_macho64_with_filetype(va.MH_EXECUTE)
    app = tmp_path / "MultiBin.app"
    (app / "Contents" / "MacOS").mkdir(parents=True)
    (app / "Contents" / "Info.plist").write_bytes(
        pkg.build_info_plist(app_name="MultiBin", bundle_id="com.example.multi", version="1.0.0")
    )
    main_exe = app / "Contents" / "MacOS" / "MultiBin"
    aux_exe = app / "Contents" / "MacOS" / "crashpad_handler"
    main_exe.write_bytes(exe_macho)
    aux_exe.write_bytes(exe_macho)

    targets = [t.resolve() for t in pkg.collect_sign_targets(app)]
    assert main_exe.resolve() not in targets
    assert aux_exe.resolve() in targets
    assert targets.index(aux_exe.resolve()) < targets.index(app.resolve())
    assert targets[-1] == app.resolve()
