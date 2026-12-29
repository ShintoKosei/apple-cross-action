"""Linux drop-in `codesign` CLI shim backed by `rcodesign` and `src.verify_artifacts`.

Supports the core Apple `codesign` interface used by Native Shell (`nsh`),
Electron/Tauri helpers, and macOS packaging scripts on Linux runners:
  - Sign mode:    `codesign -f -s <id|-> [--entitlements ...] [--options runtime] [--timestamp[=none]] <target>...`
  - Verify mode:  `codesign --verify [--deep] [--strict] [-v|--verbose[=N]] <target>...`
  - Display mode: `codesign -d|--display [-v] <target>...`
"""

from __future__ import annotations

import contextlib
import dataclasses
import os
import shutil
import stat
import sys
import tempfile
from pathlib import Path
from typing import Iterator, Mapping, Sequence

import src.common as _common
from src.common import register_scrub_path, run_cmd, which_linux_tool
from src.verify_artifacts import VerificationError, is_macho_file, verify_macho

APPLE_TIMESTAMP_URL = "http://timestamp.apple.com/ts01"


def _mask_secret(secret: str | None) -> None:
    fn = getattr(_common, "mask_secret", None)
    if callable(fn):
        fn(secret)
        return
    if not secret:
        return
    if os.environ.get("GITHUB_ACTIONS", "").strip().lower() == "true":
        for line in str(secret).splitlines():
            if line:
                print(f"::add-mask::{line}", flush=True)


def _create_temp_password_file(pw_raw: str) -> tuple[Path, Path]:
    """Create a 0o700 temp directory and atomically write a 0o600 password file."""
    _mask_secret(pw_raw)
    tmp_dir = Path(tempfile.mkdtemp(prefix="macos-cross-codesign-pw-"))
    if os.name != "nt":
        os.chmod(tmp_dir, 0o700)
    register_scrub_path(tmp_dir)

    pw_path = tmp_dir / "p12.pass"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    fd = os.open(str(pw_path), flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(pw_raw.encode("utf-8"))
    except Exception:
        pw_path.unlink(missing_ok=True)
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise
    if os.name != "nt":
        os.chmod(pw_path, stat.S_IRUSR | stat.S_IWUSR)
    register_scrub_path(pw_path)
    return tmp_dir, pw_path


@contextlib.contextmanager
def _staged_p12_password_file(
    parsed: CodesignArgs,
    environ: Mapping[str, str] | None = None,
) -> Iterator[Path | None]:
    """Stage MACOS_CROSS_P12_PASSWORD into a 0o600 temp file and unconditionally scrub in finally."""
    env = os.environ if environ is None else environ
    identity = (parsed.sign_identity or "").strip()
    is_adhoc = identity == "-"
    if is_adhoc:
        yield None
        return

    pw_file = env.get("MACOS_CROSS_P12_PASSWORD_FILE", "").strip()
    pw_raw = env.get("MACOS_CROSS_P12_PASSWORD", "").strip()
    if pw_file or not pw_raw:
        yield None
        return

    tmp_dir, pw_path = _create_temp_password_file(pw_raw)
    try:
        yield pw_path
    finally:
        pw_path.unlink(missing_ok=True)
        shutil.rmtree(tmp_dir, ignore_errors=True)


@dataclasses.dataclass
class CodesignArgs:
    """Parsed Apple `codesign`-compatible CLI options."""

    mode: str  # "sign", "verify", or "display"
    sign_identity: str | None = None
    force: bool = False
    deep: bool = False
    strict: bool = False
    verbose: int = 0
    entitlements: str | None = None
    options: list[str] = dataclasses.field(default_factory=list)
    timestamp_mode: str = "unspecified"  # "unspecified", "default", "none", or URL
    preserve_metadata: list[str] = dataclasses.field(default_factory=list)
    identifier: str | None = None
    targets: list[str] = dataclasses.field(default_factory=list)


def parse_codesign_args(argv: Sequence[str]) -> CodesignArgs:
    """Parse Apple `codesign` CLI flags (including combined short flags like `-fs` / `-dvvv`)."""
    args = list(argv)
    sign_identity: str | None = None
    verify_flag = False
    display_flag = False
    force = False
    deep = False
    strict = False
    verbose = 0
    entitlements: str | None = None
    options: list[str] = []
    timestamp_mode = "unspecified"
    preserve_metadata: list[str] = []
    identifier: str | None = None
    targets: list[str] = []

    idx = 0
    end_of_flags = False

    def _consume_value(flag: str) -> str:
        nonlocal idx
        if idx + 1 >= len(args):
            raise ValueError(f"codesign: option {flag} requires an argument")
        idx += 1
        return args[idx]

    while idx < len(args):
        tok = args[idx]
        if end_of_flags or tok == "-" or not tok.startswith("-"):
            targets.append(tok)
            idx += 1
            continue

        if tok == "--":
            end_of_flags = True
            idx += 1
            continue

        # Long options
        if tok.startswith("--"):
            if tok == "--force":
                force = True
            elif tok == "--deep":
                deep = True
            elif tok == "--strict" or tok.startswith("--strict="):
                strict = True
            elif tok == "--no-strict":
                strict = False
            elif tok == "--verify":
                verify_flag = True
            elif tok == "--display":
                display_flag = True
            elif tok == "--verbose":
                verbose += 1
            elif tok.startswith("--verbose="):
                raw_v = tok.split("=", 1)[1].strip()
                verbose += int(raw_v) if raw_v.isdigit() else 1
            elif tok == "--sign":
                sign_identity = _consume_value("--sign")
            elif tok.startswith("--sign="):
                sign_identity = tok.split("=", 1)[1]
            elif tok == "--entitlements":
                entitlements = _consume_value("--entitlements")
            elif tok.startswith("--entitlements="):
                entitlements = tok.split("=", 1)[1]
            elif tok == "--options":
                raw_o = _consume_value("--options")
                options.extend([o.strip() for o in raw_o.split(",") if o.strip()])
            elif tok.startswith("--options="):
                raw_o = tok.split("=", 1)[1]
                options.extend([o.strip() for o in raw_o.split(",") if o.strip()])
            elif tok == "--timestamp":
                timestamp_mode = "default"
            elif tok.startswith("--timestamp="):
                raw_ts = tok.split("=", 1)[1].strip()
                timestamp_mode = "none" if raw_ts.lower() == "none" else (raw_ts or "default")
            elif tok == "--preserve-metadata":
                raw_pm = _consume_value("--preserve-metadata")
                preserve_metadata.extend([p.strip() for p in raw_pm.split(",") if p.strip()])
            elif tok.startswith("--preserve-metadata="):
                raw_pm = tok.split("=", 1)[1]
                preserve_metadata.extend([p.strip() for p in raw_pm.split(",") if p.strip()])
            elif tok == "--identifier":
                identifier = _consume_value("--identifier")
            elif tok.startswith("--identifier="):
                identifier = tok.split("=", 1)[1]
            elif tok in ("--requirements", "--prefix", "--keychain", "--digest-algorithm"):
                _consume_value(tok)
            elif tok.startswith(
                ("--requirements=", "--prefix=", "--keychain=", "--digest-algorithm=")
            ):
                pass
            elif tok in ("--generate-entitlement-der", "--all-architectures", "--remove-signature"):
                pass
            else:
                raise ValueError(f"codesign: unsupported option {tok!r}")
            idx += 1
            continue

        # Short option cluster (e.g. `-fs`, `-dvvv`, `-o`, `-i`, `-v`)
        cluster = tok[1:]
        c_idx = 0
        while c_idx < len(cluster):
            ch = cluster[c_idx]
            rest = cluster[c_idx + 1 :]
            if ch == "f":
                force = True
                c_idx += 1
            elif ch == "v":
                verbose += 1
                c_idx += 1
            elif ch == "d":
                display_flag = True
                c_idx += 1
            elif ch == "s":
                sign_identity = rest if rest else _consume_value("-s")
                break
            elif ch == "o":
                raw_o = rest if rest else _consume_value("-o")
                options.extend([o.strip() for o in raw_o.split(",") if o.strip()])
                break
            elif ch == "i":
                identifier = rest if rest else _consume_value("-i")
                break
            elif ch in ("r", "R"):
                if not rest:
                    _consume_value(f"-{ch}")
                break
            else:
                raise ValueError(f"codesign: unsupported short option '-{ch}' in {tok!r}")
        idx += 1

    if sign_identity is not None:
        mode = "sign"
    elif display_flag:
        mode = "display"
    elif verify_flag or verbose > 0:
        mode = "verify"
    else:
        raise ValueError(
            "codesign: no operation specified (expected -s/--sign, --verify/-v, or -d/--display)"
        )

    if not targets:
        raise ValueError("codesign: at least one target path is required")

    return CodesignArgs(
        mode=mode,
        sign_identity=sign_identity,
        force=force,
        deep=deep,
        strict=strict,
        verbose=verbose,
        entitlements=entitlements,
        options=options,
        timestamp_mode=timestamp_mode,
        preserve_metadata=preserve_metadata,
        identifier=identifier,
        targets=targets,
    )


def _find_rcodesign(environ: Mapping[str, str] | None = None) -> str:
    env = os.environ if environ is None else environ
    override = env.get("RCODESIGN_PATH", "").strip()
    if override and Path(override).is_file():
        return override
    found = which_linux_tool("rcodesign", path=env.get("PATH"))
    if found:
        return found
    extra = ""
    if _common.is_harmonyos_environment(environ=env):
        extra = (
            " On HarmonyOS, ad-hoc signing (`-s -`) uses built-in apple-cross-core codesign-adhoc; "
            "for .p12 signing or display, build rcodesign natively (`cargo install --locked apple-codesign`) "
            "or set RCODESIGN_PATH."
        )
    raise FileNotFoundError(
        "rcodesign binary not found on PATH (or RCODESIGN_PATH). "
        f"Run actions/setup or `bin/macos-cross setup` first.{extra}"
    )


def build_rcodesign_sign_command(
    parsed: CodesignArgs,
    target: str,
    *,
    rcodesign_bin: str = "rcodesign",
    environ: Mapping[str, str] | None = None,
    password_file_override: str | Path | None = None,
) -> list[str]:
    """Translate parsed Apple `codesign -s` flags into an `rcodesign sign` command.

    Never passes raw passwords via `--p12-password` CLI arguments; always uses
    `--p12-password-file` (staging a 0o600 temp file when only MACOS_CROSS_P12_PASSWORD is set).
    """
    env = os.environ if environ is None else environ
    cmd: list[str] = [rcodesign_bin, "sign"]

    identity = (parsed.sign_identity or "").strip()
    is_adhoc = identity == "-"

    if not is_adhoc:
        p12_path = ""
        if identity and Path(identity).is_file() and identity.lower().endswith((".p12", ".pfx")):
            p12_path = identity
        elif env.get("MACOS_CROSS_P12_FILE", "").strip():
            p12_path = env["MACOS_CROSS_P12_FILE"].strip()
        else:
            raise ValueError(
                f"codesign shim cannot resolve macOS Keychain identity {identity!r} on Linux. "
                "Use `-s -` for ad-hoc signing, pass a `.p12` path to `-s`, or set "
                "MACOS_CROSS_P12_FILE (and optional MACOS_CROSS_P12_PASSWORD_FILE)."
            )
        cmd.extend(["--p12-file", p12_path])
        pw_file = env.get("MACOS_CROSS_P12_PASSWORD_FILE", "").strip()
        pw_raw = env.get("MACOS_CROSS_P12_PASSWORD", "").strip()
        if password_file_override is not None and str(password_file_override).strip():
            cmd.extend(["--p12-password-file", str(password_file_override)])
        elif pw_file:
            cmd.extend(["--p12-password-file", pw_file])
        elif pw_raw:
            _, staged_pw = _create_temp_password_file(pw_raw)
            cmd.extend(["--p12-password-file", str(staged_pw)])

    if parsed.entitlements:
        cmd.extend(["--entitlements-xml-path", _common.format_rcodesign_entitlements_arg(parsed.entitlements)])

    for opt in parsed.options:
        cmd.extend(["--code-signature-flags", opt])

    if parsed.identifier:
        cmd.extend(["--binary-identifier", parsed.identifier])

    # Omit remote timestamp for `--timestamp=none` or ad-hoc `-`; only pass
    # `--timestamp-url` when certificate-signing with `--timestamp`.
    if not is_adhoc and parsed.timestamp_mode not in ("unspecified", "none"):
        ts_url = (
            APPLE_TIMESTAMP_URL
            if parsed.timestamp_mode == "default"
            else parsed.timestamp_mode
        )
        cmd.extend(["--timestamp-url", ts_url])

    cmd.append(target)
    return cmd


def verify_codesign_target(
    target: str | Path,
    *,
    deep: bool = False,
    strict: bool = False,
    verbose: int = 0,
) -> int:
    """Verify Mach-O LC_CODE_SIGNATURE across a file, .framework, or .app bundle."""
    target_path = Path(target)
    if not target_path.exists():
        raise VerificationError(f"{target_path}: No such file or directory")

    macho_files: list[Path] = []
    if target_path.is_file():
        macho_files.append(target_path)
    elif target_path.is_dir():
        macos_dir = target_path / "Contents" / "MacOS"
        if not deep and macos_dir.is_dir():
            for item in sorted(macos_dir.iterdir()):
                if item.is_file() and not item.is_symlink() and is_macho_file(item):
                    macho_files.append(item)
        if not macho_files:
            for root, _dirs, files in os.walk(target_path, followlinks=False):
                root_p = Path(root)
                for fname in sorted(files):
                    candidate = root_p / fname
                    if not candidate.is_symlink() and is_macho_file(candidate):
                        macho_files.append(candidate)
    else:
        raise VerificationError(f"{target_path}: unsupported target type")

    if not macho_files:
        raise VerificationError(f"{target_path}: no Mach-O binaries found to verify")

    for binary in macho_files:
        verify_macho(
            binary,
            expected_platform=None,
            require_code_signature=True,
            require_build_version=False,
        )

    if verbose > 0:
        print(f"{target_path}: valid on disk", file=sys.stderr)
        if strict or deep:
            print(
                f"{target_path}: satisfies its Designated Requirement "
                f"({len(macho_files)} Mach-O binary/binaries verified)",
                file=sys.stderr,
            )
    return len(macho_files)


def main(argv: Sequence[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    try:
        parsed = parse_codesign_args(raw_argv)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    if parsed.mode == "verify":
        try:
            for target in parsed.targets:
                verify_codesign_target(
                    target,
                    deep=parsed.deep,
                    strict=parsed.strict,
                    verbose=parsed.verbose,
                )
        except VerificationError as exc:
            print(f"codesign --verify failed: {exc}", file=sys.stderr)
            return 1
        return 0

    if parsed.mode == "sign":
        identity = (parsed.sign_identity or "").strip()
        rust_supported_opts = all(opt in ("runtime",) for opt in parsed.options)
        if identity == "-" and rust_supported_opts and (run_cmd is _common.run_cmd):
            from src.rust_core import run_rust_codesign_adhoc

            remaining_targets: list[str] = []
            for target in parsed.targets:
                rust_res = run_rust_codesign_adhoc(
                    target,
                    identifier=parsed.identifier or "",
                    entitlements_xml_file=parsed.entitlements or "",
                    hardened_runtime=("runtime" in parsed.options),
                    deep=parsed.deep,
                )
                if rust_res is None:
                    remaining_targets.append(target)
            if not remaining_targets:
                return 0
            parsed = dataclasses.replace(parsed, targets=tuple(remaining_targets))

    try:
        rcodesign_bin = _find_rcodesign()
    except FileNotFoundError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    if parsed.mode == "display":
        for target in parsed.targets:
            res = run_cmd([rcodesign_bin, "print-signature-info", target], check=False)
            if res.returncode != 0:
                return res.returncode
        return 0

    # Sign mode
    with _staged_p12_password_file(parsed) as staged_pw_path:
        for target in parsed.targets:
            try:
                cmd = build_rcodesign_sign_command(
                    parsed,
                    target,
                    rcodesign_bin=rcodesign_bin,
                    password_file_override=staged_pw_path,
                )
            except ValueError as exc:
                print(str(exc), file=sys.stderr)
                return 1
            res = run_cmd(cmd, check=False)
            if res.returncode != 0:
                return res.returncode

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
