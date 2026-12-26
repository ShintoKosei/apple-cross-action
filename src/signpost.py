"""Smart companion ecosystem signposting for Xcode/iOS-only workspaces and CI summaries.

Apache-2.0 clean-room module: contains zero GPL source coupling; emits only
documentation guidance and GitHub Actions YAML snippets referencing the companion
`ShintoKosei/xcode-linux-arm-action` repository.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Sequence

from src.common import log_info

COMPANION_REPO = "ShintoKosei/xcode-linux-arm-action"
COMPANION_ACTION = f"{COMPANION_REPO}@v1"
COMPANION_TEST_BINARY_ACTION = f"{COMPANION_REPO}/actions/test-binary@v1"
COMPANION_BOOT_AND_TEST_ACTION = f"{COMPANION_REPO}/actions/boot-and-test@v1"

_NATIVE_PROJECT_FILES = frozenset(
    {
        "Cargo.toml",
        "go.mod",
        "build.gradle",
        "build.gradle.kts",
        "CMakeLists.txt",
        "meson.build",
        "build.zig",
        "Package.swift",
    }
)

_XCODE_DIR_SUFFIXES = (".xcodeproj", ".xcworkspace")
_XCODE_FILE_NAMES = frozenset({"Podfile"})
_XCODE_FILE_SUFFIXES = (".storyboard",)

_SKIP_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "node_modules",
        "target",
        "build",
        "dist",
        "DerivedData",
        "Pods",
        ".gradle",
        ".venv",
        "venv",
        "__pycache__",
        ".pytest_cache",
    }
)


def detect_xcode_only_workspace(
    workspace_dir: str | Path,
    *,
    max_depth: int = 2,
) -> tuple[bool, list[str]]:
    """Return (is_xcode_only, xcode_indicators) for a repository workspace.

    Returns True when the workspace contains Xcode project/workspace markers
    (`.xcodeproj`, `.xcworkspace`, `Podfile`, or `.storyboard`) AND contains none
    of the native cross-build manifests (`Cargo.toml`, `go.mod`, `build.gradle*`,
    `CMakeLists.txt`, `meson.build`, `build.zig`, `Package.swift`).
    """
    root = Path(workspace_dir)
    if not root.is_dir():
        return False, []

    xcode_markers: list[str] = []
    has_native_manifest = False

    for current, dirnames, filenames in os.walk(root):
        cur_path = Path(current)
        try:
            rel_parts = cur_path.relative_to(root).parts
        except ValueError:
            rel_parts = ()
        depth = len(rel_parts)

        # Check directory entries first so .xcodeproj / .xcworkspace bundles are
        # recorded without descending into their internal files.
        kept_dirs: list[str] = []
        for dirname in sorted(dirnames):
            if dirname in _SKIP_DIRS:
                continue
            rel_str = (
                "/".join((*rel_parts, dirname)) if rel_parts else dirname
            )
            if dirname.endswith(_XCODE_DIR_SUFFIXES):
                xcode_markers.append(rel_str)
                continue
            if depth < max_depth:
                kept_dirs.append(dirname)
        dirnames[:] = kept_dirs

        for filename in sorted(filenames):
            if filename in _NATIVE_PROJECT_FILES:
                has_native_manifest = True
            rel_str = (
                "/".join((*rel_parts, filename)) if rel_parts else filename
            )
            if filename in _XCODE_FILE_NAMES or filename.endswith(_XCODE_FILE_SUFFIXES):
                xcode_markers.append(rel_str)

    unique_markers = sorted(set(xcode_markers))
    is_xcode_only = bool(unique_markers) and not has_native_manifest
    return is_xcode_only, unique_markers


def _format_companion_guidance(reason: str, markers: Sequence[str]) -> str:
    marker_line = (
        f"Detected Xcode-only markers: {', '.join(markers[:8])}\n"
        if markers
        else ""
    )
    return (
        f"[companion-signpost] {reason}\n"
        f"{marker_line}"
        f"`macos-cross-action` focuses on fast Linux cross-compilation and packaging "
        f"for macOS (Rust, Go, C/C++, Meson, Zig, SwiftPM, KMP, JVM, Electron, NSH, plugins).\n"
        f"For Xcode projects (`.xcodeproj`/`.xcworkspace`, CocoaPods, Storyboards) or "
        f"iOS `.ipa` builds & real Apple OS runtime tests on free Linux ARM64 runners, "
        f"use the companion action `{COMPANION_ACTION}`:\n\n"
        f"```yaml\n"
        f"jobs:\n"
        f"  build-ios:\n"
        f"    runs-on: ubuntu-24.04-arm\n"
        f"    steps:\n"
        f"      - uses: actions/checkout@v7\n"
        f"      - uses: {COMPANION_ACTION}\n"
        f"        with:\n"
        f"          accept-apple-license: \"true\"\n"
        f"          xcode-archive-url: ${{{{ secrets.XCODE_ARCHIVE_URL }}}}\n"
        f"          prepare-cocoapods: \"true\"\n"
        f"          audit-ipa: \"true\"\n"
        f"```\n"
    )


def check_workspace_signpost(
    workspace_dir: str | Path,
    *,
    requested_ipa: bool = False,
    has_native_inputs: bool = False,
) -> str | None:
    """Emit structured guidance when a user requests `.ipa` or runs on an Xcode-only repo."""
    if requested_ipa:
        _, markers = detect_xcode_only_workspace(workspace_dir)
        message = _format_companion_guidance(
            "An iOS `.ipa` workflow was requested.",
            markers,
        )
        log_info(message)
        return message

    if has_native_inputs:
        return None

    is_xcode_only, markers = detect_xcode_only_workspace(workspace_dir)
    if not is_xcode_only:
        return None

    message = _format_companion_guidance(
        "Workspace appears to be an Xcode/iOS project with no native cross-build manifests.",
        markers,
    )
    log_info(message)
    return message


def append_step_summary_signpost(
    artifacts: Sequence[str],
    *,
    summary_path: str | Path | None = None,
) -> str:
    """Append a collapsible next-step companion signpost to `$GITHUB_STEP_SUMMARY`."""
    cleaned = [str(item).strip() for item in artifacts if str(item).strip()]
    binary_hint = next(
        (
            a
            for a in cleaned
            if not a.lower().endswith((".dmg", ".pkg", ".rb", ".zip", ".tar.gz"))
        ),
        "dist-macos/my-test-bin",
    )
    app_hint = next(
        (a for a in cleaned if a.lower().endswith((".app", ".ipa"))),
        "dist-macos/MyApp.app",
    )

    artifact_bullets = ""
    if cleaned:
        shown = "\n".join(f"- `{item}`" for item in cleaned[:10])
        artifact_bullets = f"\nProduced artifacts:\n{shown}\n"

    markdown = (
        "\n<details>\n"
        "<summary>Next step: Run real Apple OS smoke tests or TestFlight upload without a Mac</summary>\n"
        f"{artifact_bullets}\n"
        f"Chain your cross-compiled ARM64 macOS/iOS outputs into "
        f"[`{COMPANION_REPO}`](https://github.com/{COMPANION_REPO}) on free GitHub-hosted "
        f"`ubuntu-24.04-arm` runners (no Xcode secret required for runtime smoke tests):\n\n"
        "```yaml\n"
        "  apple-os-test:\n"
        "    needs: build-macos\n"
        "    runs-on: ubuntu-24.04-arm\n"
        "    steps:\n"
        "      - uses: actions/download-artifact@v8\n"
        "      - name: Run cross-compiled ARM64 unit-test binary on real Apple dylibs\n"
        f"        uses: {COMPANION_TEST_BINARY_ACTION}\n"
        "        with:\n"
        "          accept-apple-license: \"true\"\n"
        "          system: \"macos\"\n"
        f"          binary-path: \"{binary_hint}\"\n"
        "      - name: Boot headless Apple OS UI & capture screenshot/audio\n"
        f"        uses: {COMPANION_BOOT_AND_TEST_ACTION}\n"
        "        with:\n"
        "          accept-apple-license: \"true\"\n"
        "          system: \"ios\"\n"
        f"          app-path: \"{app_hint}\"\n"
        "          gpu-record: \"true\"\n"
        "          ui-script: |\n"
        "            wait 3\n"
        "            shot home.png\n"
        "```\n"
        "</details>\n"
    )

    target: Path | None = None
    if summary_path is not None and str(summary_path).strip():
        target = Path(summary_path)
    else:
        env_summary = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
        if env_summary:
            target = Path(env_summary)

    if target is not None:
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(markdown)

    return markdown
