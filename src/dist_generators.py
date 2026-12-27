"""Last-mile macOS distribution generators: Homebrew Cask/Formula & updater archives."""

from __future__ import annotations

import hashlib
import os
import re
import stat
import tarfile
from pathlib import Path

from src.common import log_info

MACOS_VERSION_CODENAMES: dict[tuple[int, int], str] = {
    (12, 0): "monterey",
    (13, 0): "ventura",
    (14, 0): "sonoma",
    (15, 0): "sequoia",
    (26, 0): "tahoe",
}

_MACHO_MAGICS = frozenset(
    {
        b"\xfe\xed\xfa\xce",
        b"\xce\xfa\xed\xfe",
        b"\xfe\xed\xfa\xcf",
        b"\xcf\xfa\xed\xfe",
        b"\xca\xfe\xba\xbe",
        b"\xbe\xba\xfe\xca",
        b"\xca\xfe\xba\xbf",
        b"\xbf\xba\xfe\xca",
    }
)


def _sha256_file(path: str | Path) -> str:
    hasher = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest().lower()


def _ruby_string(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _slugify_token(raw: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", raw.strip().lower()).strip("-")
    if not slug:
        raise ValueError(f"Cannot derive Homebrew token from {raw!r}")
    return slug


def _formula_class_name(raw: str) -> str:
    parts = re.findall(r"[A-Za-z0-9]+", raw.strip())
    if not parts:
        raise ValueError(f"Cannot derive Homebrew Formula class name from {raw!r}")
    name = "".join(p[:1].upper() + p[1:] for p in parts)
    if name[0].isdigit():
        name = f"App{name}"
    return name


def _resolve_sha256(explicit_sha: str, artifact_path: str | Path | None, label: str) -> str:
    cleaned = explicit_sha.strip().lower()
    if cleaned:
        if cleaned != "no_check" and (
            len(cleaned) != 64 or any(c not in "0123456789abcdef" for c in cleaned)
        ):
            raise ValueError(f"Invalid SHA-256 for {label}: {explicit_sha!r}")
        return cleaned
    if artifact_path is not None and str(artifact_path).strip():
        p = Path(artifact_path)
        if not p.is_file():
            raise FileNotFoundError(f"Artifact file not found for {label}: {p}")
        return _sha256_file(p)
    return "no_check"


def _macos_codename_for_version(min_macos: str) -> str:
    nums = [int(n) for n in re.findall(r"\d+", min_macos.strip())[:2]]
    if not nums:
        return ""
    major = nums[0]
    minor = nums[1] if len(nums) > 1 else 0
    return MACOS_VERSION_CODENAMES.get((major, 0), MACOS_VERSION_CODENAMES.get((major, minor), ""))


def generate_homebrew_cask(
    *,
    app_name: str,
    version: str,
    url_arm64: str = "",
    sha256_arm64: str = "",
    url_x64: str = "",
    sha256_x64: str = "",
    artifact_arm64_path: str | Path | None = None,
    artifact_x64_path: str | Path | None = None,
    homepage: str = "",
    desc: str = "",
    token: str = "",
    bundle_id: str = "",
    artifact_type: str = "app",
    artifact_name: str = "",
    min_macos: str = "",
    output_path: str | Path | None = None,
) -> Path | str:
    """Generate a Homebrew Cask `.rb` supporting split `on_arm`/`on_intel` or single-arch releases.

    Writes and returns `Path(output_path)` when `output_path` is provided; otherwise
    returns the rendered Ruby source text.
    """
    if not app_name.strip():
        raise ValueError("app_name is required for Homebrew Cask generation")
    if not version.strip():
        raise ValueError("version is required for Homebrew Cask generation")

    cask_token = _slugify_token(token or app_name)
    arm_url = url_arm64.strip()
    x64_url = url_x64.strip()

    if not arm_url and artifact_arm64_path is not None and str(artifact_arm64_path).strip():
        arm_url = f"https://example.com/releases/download/v{version.strip()}/{Path(artifact_arm64_path).name}"
    if not x64_url and artifact_x64_path is not None and str(artifact_x64_path).strip():
        x64_url = f"https://example.com/releases/download/v{version.strip()}/{Path(artifact_x64_path).name}"

    if not arm_url and not x64_url:
        raise ValueError(
            "At least one of url_arm64/artifact_arm64_path or url_x64/artifact_x64_path is required"
        )

    lines: list[str] = [
        f"cask {_ruby_string(cask_token)} do",
        f"  version {_ruby_string(version.strip())}",
        "",
    ]

    if arm_url and x64_url:
        arm_sha = _resolve_sha256(sha256_arm64, artifact_arm64_path, "arm64")
        x64_sha = _resolve_sha256(sha256_x64, artifact_x64_path, "x64")
        arm_sha_expr = ":no_check" if arm_sha == "no_check" else _ruby_string(arm_sha)
        x64_sha_expr = ":no_check" if x64_sha == "no_check" else _ruby_string(x64_sha)
        lines.extend(
            [
                "  on_arm do",
                f"    sha256 {arm_sha_expr}",
                f"    url {_ruby_string(arm_url)}",
                "  end",
                "  on_intel do",
                f"    sha256 {x64_sha_expr}",
                f"    url {_ruby_string(x64_url)}",
                "  end",
            ]
        )
    else:
        single_url = arm_url or x64_url
        single_sha = _resolve_sha256(
            sha256_arm64 if arm_url else sha256_x64,
            artifact_arm64_path if arm_url else artifact_x64_path,
            "arm64" if arm_url else "x64",
        )
        sha_expr = ":no_check" if single_sha == "no_check" else _ruby_string(single_sha)
        lines.extend(
            [
                f"  sha256 {sha_expr}",
                f"  url {_ruby_string(single_url)}",
            ]
        )

    lines.extend(
        [
            "",
            f"  name {_ruby_string(app_name.strip())}",
            f"  desc {_ruby_string((desc or f'{app_name.strip()} for macOS').strip())}",
            f"  homepage {_ruby_string((homepage or 'https://example.com').strip())}",
        ]
    )

    codename = _macos_codename_for_version(min_macos)
    if codename:
        lines.extend(["", f'  depends_on macos: ">= :{codename}"'])

    art_kind = artifact_type.strip().lower() or "app"
    if art_kind == "pkg":
        pkg_name = artifact_name.strip() or f"{cask_token}-{version.strip()}.pkg"
        lines.extend(["", f"  pkg {_ruby_string(pkg_name)}"])
        if bundle_id.strip():
            lines.extend(["", f"  uninstall pkgutil: {_ruby_string(bundle_id.strip())}"])
    else:
        bundle_file = artifact_name.strip() or (
            app_name.strip()
            if app_name.strip().endswith(".app")
            else f"{app_name.strip()}.app"
        )
        lines.extend(["", f"  app {_ruby_string(bundle_file)}"])

    lines.append("end")
    rendered = "\n".join(lines) + "\n"

    if output_path is not None and str(output_path).strip():
        out = Path(output_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(rendered, encoding="utf-8", newline="\n")
        log_info(f"Generated Homebrew Cask: {out}")
        return out
    return rendered


def generate_homebrew_formula(
    *,
    name: str,
    version: str,
    binary_name: str = "",
    url_arm64: str = "",
    sha256_arm64: str = "",
    url_x64: str = "",
    sha256_x64: str = "",
    artifact_arm64_path: str | Path | None = None,
    artifact_x64_path: str | Path | None = None,
    homepage: str = "",
    desc: str = "",
    license_id: str = "Apache-2.0",
    output_path: str | Path | None = None,
) -> Path | str:
    """Generate a Homebrew Formula `.rb` for macOS CLI binaries (`on_macos` + `on_arm`/`on_intel`).

    Writes and returns `Path(output_path)` when `output_path` is provided; otherwise
    returns the rendered Ruby source text.
    """
    if not name.strip():
        raise ValueError("name is required for Homebrew Formula generation")
    if not version.strip():
        raise ValueError("version is required for Homebrew Formula generation")

    cls_name = _formula_class_name(name)
    bin_name = (binary_name or _slugify_token(name)).strip()

    arm_url = url_arm64.strip()
    x64_url = url_x64.strip()
    if not arm_url and artifact_arm64_path is not None and str(artifact_arm64_path).strip():
        arm_url = f"https://example.com/releases/download/v{version.strip()}/{Path(artifact_arm64_path).name}"
    if not x64_url and artifact_x64_path is not None and str(artifact_x64_path).strip():
        x64_url = f"https://example.com/releases/download/v{version.strip()}/{Path(artifact_x64_path).name}"

    if not arm_url and not x64_url:
        raise ValueError(
            "At least one of url_arm64/artifact_arm64_path or url_x64/artifact_x64_path is required"
        )

    lines: list[str] = [
        f"class {cls_name} < Formula",
        f"  desc {_ruby_string((desc or f'{name.strip()} CLI for macOS').strip())}",
        f"  homepage {_ruby_string((homepage or 'https://example.com').strip())}",
        f"  version {_ruby_string(version.strip())}",
    ]
    if license_id.strip():
        lines.append(f"  license {_ruby_string(license_id.strip())}")

    lines.extend(["", "  on_macos do"])
    if arm_url:
        arm_sha = _resolve_sha256(sha256_arm64, artifact_arm64_path, "arm64")
        lines.extend(
            [
                "    on_arm do",
                f"      url {_ruby_string(arm_url)}",
                f"      sha256 {_ruby_string(arm_sha)}",
                "    end",
            ]
        )
    if x64_url:
        x64_sha = _resolve_sha256(sha256_x64, artifact_x64_path, "x64")
        lines.extend(
            [
                "    on_intel do",
                f"      url {_ruby_string(x64_url)}",
                f"      sha256 {_ruby_string(x64_sha)}",
                "    end",
            ]
        )
    lines.append("  end")

    lines.extend(
        [
            "",
            "  def install",
            f"    bin.install {_ruby_string(bin_name)}",
            "  end",
            "",
            "  test do",
            f"    assert_predicate bin/{_ruby_string(bin_name)}, :exist?",
            "  end",
            "end",
        ]
    )
    rendered = "\n".join(lines) + "\n"

    if output_path is not None and str(output_path).strip():
        out = Path(output_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(rendered, encoding="utf-8", newline="\n")
        log_info(f"Generated Homebrew Formula: {out}")
        return out
    return rendered


def generate_altstore_source(
    *,
    ipa_path: str | Path,
    app_name: str,
    bundle_id: str,
    version: str,
    download_url: str,
    output_path: str | Path,
    source_name: str = "",
    source_identifier: str = "",
    subtitle: str = "",
    developer_name: str = "",
    version_description: str = "",
    localized_description: str = "",
    icon_url: str = "",
    tint_color: str = "#0366d6",
    min_os_version: str = "16.0",
) -> Path:
    """Emit an AltStore / SideStore / LiveContainer compatible source JSON feed."""
    import datetime
    import json

    ipa = Path(ipa_path)
    if not ipa.is_file():
        raise FileNotFoundError(f"IPA artifact not found for AltStore feed: {ipa}")
    size_bytes = int(ipa.stat().st_size)
    sha256_hex = _sha256_file(ipa)
    now_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    app_entry: dict[str, object] = {
        "name": app_name,
        "bundleIdentifier": bundle_id,
        "developerName": developer_name.strip() or app_name,
        "subtitle": subtitle.strip() or f"{app_name} iOS release",
        "localizedDescription": localized_description.strip() or f"Built cleanly via apple-cross-action.",
        "tintColor": tint_color.strip() or "#0366d6",
        "version": version,
        "versionDate": now_iso,
        "versionDescription": version_description.strip() or f"Release {version}",
        "downloadURL": download_url,
        "size": size_bytes,
        "sha256": sha256_hex,
        "minOSVersion": min_os_version,
        "versions": [
            {
                "version": version,
                "date": now_iso,
                "localizedDescription": version_description.strip() or f"Release {version}",
                "downloadURL": download_url,
                "size": size_bytes,
                "sha256": sha256_hex,
                "minOSVersion": min_os_version,
            }
        ],
    }
    if icon_url.strip():
        app_entry["iconURL"] = icon_url.strip()

    source_payload: dict[str, object] = {
        "name": source_name.strip() or f"{app_name} Source",
        "identifier": source_identifier.strip() or f"{bundle_id}.source",
        "subtitle": subtitle.strip() or f"Automated iOS releases for {app_name}",
        "apps": [app_entry],
    }
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(source_payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    log_info(f"Generated AltStore/SideStore source JSON: {out}")
    return out


def _looks_like_macho(path: Path) -> bool:
    try:
        with open(path, "rb") as fh:
            return fh.read(4) in _MACHO_MAGICS
    except OSError:
        return False


def _is_bundle_executable(rel_posix: str, path: Path) -> bool:
    parts = rel_posix.split("/")
    if "MacOS" in parts and "Contents" in parts:
        return True
    if path.suffix.lower() in (".dylib", ".so", ".sh", ".command"):
        return True
    if _looks_like_macho(path):
        return True
    return False


def build_updater_archive(
    app_dir: str | Path,
    output_tar_gz: str | Path,
) -> Path:
    """Create a post-signing `<App>.app.tar.gz` preserving symlinks, 0o755 modes, and LC_CODE_SIGNATURE.

    Suitable for Tauri v2 Updater, NSH, and Sparkle 2 macOS auto-update pipelines.
    """
    src = Path(app_dir)
    if not src.is_dir():
        raise FileNotFoundError(f"App bundle directory not found: {src}")

    out_path = Path(output_tar_gz)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    bundle_root_name = src.name

    # Collect entries deterministically without dereferencing symlinks.
    entries: list[tuple[Path, str]] = [(src, bundle_root_name)]
    for current, dirnames, filenames in os.walk(src, followlinks=False):
        cur_path = Path(current)
        dirnames.sort()
        filenames.sort()

        kept_dirs: list[str] = []
        for dirname in dirnames:
            child = cur_path / dirname
            rel = child.relative_to(src).as_posix()
            entries.append((child, f"{bundle_root_name}/{rel}"))
            # Do not descend into directory symlinks (e.g. Versions/Current in .framework).
            if not child.is_symlink():
                kept_dirs.append(dirname)
        dirnames[:] = kept_dirs

        for filename in filenames:
            child = cur_path / filename
            rel = child.relative_to(src).as_posix()
            entries.append((child, f"{bundle_root_name}/{rel}"))

    with tarfile.open(out_path, mode="w:gz", format=tarfile.PAX_FORMAT) as tf:
        for fs_path, arcname in entries:
            st = os.lstat(fs_path)
            ti = tarfile.TarInfo(name=arcname)
            ti.mtime = int(st.st_mtime)
            ti.uid = 0
            ti.gid = 0
            ti.uname = "root"
            ti.gname = "wheel"

            if stat.S_ISLNK(st.st_mode):
                ti.type = tarfile.SYMTYPE
                ti.linkname = os.readlink(fs_path)
                ti.mode = 0o755
                ti.size = 0
                tf.addfile(ti)
            elif stat.S_ISDIR(st.st_mode):
                ti.type = tarfile.DIRTYPE
                mode = stat.S_IMODE(st.st_mode)
                ti.mode = 0o755 if os.name == "nt" else (mode or 0o755)
                ti.size = 0
                tf.addfile(ti)
            elif stat.S_ISREG(st.st_mode):
                ti.type = tarfile.REGTYPE
                ti.size = st.st_size
                mode = stat.S_IMODE(st.st_mode)
                if _is_bundle_executable(arcname, fs_path):
                    ti.mode = 0o755 if os.name == "nt" else (mode | 0o755)
                elif os.name == "nt":
                    ti.mode = 0o644
                else:
                    ti.mode = mode or 0o644
                with open(fs_path, "rb") as fh:
                    tf.addfile(ti, fh)

    log_info(f"Built auto-updater archive: {out_path} ({out_path.stat().st_size} bytes)")
    return out_path
