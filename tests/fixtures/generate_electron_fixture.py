#!/usr/bin/env python3
"""Synthesize a realistic nested Electron-style macOS .app bundle for smoke CI.

Compiles genuine ARM64 Mach-O binaries using ``macos-arm64-clang``:
  - Contents/Frameworks/libsample_native.dylib
  - Contents/Frameworks/SampleFramework.framework/Versions/A/SampleFramework
  - Contents/Frameworks/<AppName> Helper.app/Contents/MacOS/<AppName> Helper
  - Contents/Frameworks/<AppName> Helper (Renderer).app/Contents/MacOS/<AppName> Helper (Renderer)
  - Contents/MacOS/<AppName>
"""

from __future__ import annotations

import argparse
import os
import plistlib
import shutil
import subprocess
import tempfile
from pathlib import Path

DYLIB_SOURCE = r"""
#include <stdint.h>

__attribute__((visibility("default")))
int32_t sample_native_abi_version(void) {
    return 100;
}
"""

FRAMEWORK_SOURCE = r"""
#import <Foundation/Foundation.h>
#include <stdint.h>

__attribute__((visibility("default")))
int32_t sample_framework_runtime_tier(void) {
    if (@available(macOS 14.0, *)) {
        return 14;
    }
    if (@available(macOS 13.0, *)) {
        return 13;
    }
    return 12;
}
"""

HELPER_SOURCE = r"""
#import <Foundation/Foundation.h>
#include <stdio.h>

int main(void) {
    @autoreleasepool {
        int tier = 13;
        if (@available(macOS 14.0, *)) {
            tier = 14;
        }
        printf("helper ok (tier=%d)\n", tier);
    }
    return 0;
}
"""

MAIN_APP_SOURCE = r"""
#import <AppKit/AppKit.h>
#import <Foundation/Foundation.h>
#include <stdint.h>
#include <stdio.h>

extern int32_t sample_native_abi_version(void);
extern int32_t sample_framework_runtime_tier(void);

int main(void) {
    @autoreleasepool {
        int32_t abi = sample_native_abi_version();
        int32_t tier = sample_framework_runtime_tier();
        Class app_cls = [NSApplication class];
        printf("electron-smoke ok (abi=%d, tier=%d, appkit=%d)\n", abi, tier, app_cls != Nil ? 1 : 0);
    }
    return 0;
}
"""


def write_plist(path: Path, data: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as handle:
        plistlib.dump(data, handle, fmt=plistlib.FMT_XML, sort_keys=True)


def run_compiler(compiler: str, args: list[str]) -> None:
    cmd = [compiler, *args]
    subprocess.run(cmd, check=True)


def create_symlink(link_path: Path, target: str) -> None:
    if link_path.exists() or link_path.is_symlink():
        link_path.unlink()
    link_path.symlink_to(target)


def build_helper_app(
    compiler: str,
    src_file: Path,
    helper_app_dir: Path,
    helper_name: str,
    bundle_id: str,
    version: str,
) -> Path:
    contents = helper_app_dir / "Contents"
    macos_dir = contents / "MacOS"
    macos_dir.mkdir(parents=True, exist_ok=True)
    helper_bin = macos_dir / helper_name

    run_compiler(
        compiler,
        [
            "-x",
            "objective-c",
            "-fobjc-arc",
            "-O2",
            "-Wno-unused-command-line-argument",
            str(src_file),
            "-framework",
            "Foundation",
            "-o",
            str(helper_bin),
        ],
    )
    os.chmod(helper_bin, 0o755)

    (contents / "PkgInfo").write_text("APPL????", encoding="ascii")
    write_plist(
        contents / "Info.plist",
        {
            "CFBundleDevelopmentRegion": "en",
            "CFBundleExecutable": helper_name,
            "CFBundleIdentifier": bundle_id,
            "CFBundleInfoDictionaryVersion": "6.0",
            "CFBundleName": helper_name,
            "CFBundlePackageType": "APPL",
            "CFBundleShortVersionString": version,
            "CFBundleVersion": version,
            "LSMinimumSystemVersion": "13.0",
            "LSUIElement": True,
        },
    )
    return helper_bin


def synthesize_electron_app(
    output_app: Path,
    compiler: str,
    app_name: str,
    bundle_id: str,
    version: str = "1.0.0",
) -> list[Path]:
    if output_app.exists():
        shutil.rmtree(output_app)

    contents = output_app / "Contents"
    macos_dir = contents / "MacOS"
    frameworks_dir = contents / "Frameworks"
    resources_dir = contents / "Resources"
    for directory in (macos_dir, frameworks_dir, resources_dir):
        directory.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="electron-fixture-") as tmp:
        tmp_dir = Path(tmp)
        dylib_src = tmp_dir / "sample_native.c"
        fw_src = tmp_dir / "sample_framework.m"
        helper_src = tmp_dir / "helper.m"
        main_src = tmp_dir / "main.m"

        dylib_src.write_text(DYLIB_SOURCE, encoding="utf-8")
        fw_src.write_text(FRAMEWORK_SOURCE, encoding="utf-8")
        helper_src.write_text(HELPER_SOURCE, encoding="utf-8")
        main_src.write_text(MAIN_APP_SOURCE, encoding="utf-8")

        # 1. Standalone dynamic library in Contents/Frameworks/
        dylib_path = frameworks_dir / "libsample_native.dylib"
        run_compiler(
            compiler,
            [
                "-O2",
                "-dynamiclib",
                "-Wno-unused-command-line-argument",
                "-install_name",
                "@rpath/libsample_native.dylib",
                str(dylib_src),
                "-o",
                str(dylib_path),
            ],
        )
        os.chmod(dylib_path, 0o755)

        # 2. Versioned macOS Framework bundle in Contents/Frameworks/
        fw_root = frameworks_dir / "SampleFramework.framework"
        fw_version_a = fw_root / "Versions" / "A"
        fw_resources = fw_version_a / "Resources"
        fw_resources.mkdir(parents=True, exist_ok=True)
        fw_binary = fw_version_a / "SampleFramework"

        run_compiler(
            compiler,
            [
                "-x",
                "objective-c",
                "-fobjc-arc",
                "-O2",
                "-dynamiclib",
                "-Wno-unused-command-line-argument",
                "-install_name",
                "@rpath/SampleFramework.framework/Versions/A/SampleFramework",
                str(fw_src),
                "-framework",
                "Foundation",
                "-o",
                str(fw_binary),
            ],
        )
        os.chmod(fw_binary, 0o755)

        write_plist(
            fw_resources / "Info.plist",
            {
                "CFBundleDevelopmentRegion": "en",
                "CFBundleExecutable": "SampleFramework",
                "CFBundleIdentifier": f"{bundle_id}.framework.SampleFramework",
                "CFBundleInfoDictionaryVersion": "6.0",
                "CFBundleName": "SampleFramework",
                "CFBundlePackageType": "FMWK",
                "CFBundleShortVersionString": version,
                "CFBundleVersion": version,
                "LSMinimumSystemVersion": "13.0",
            },
        )
        create_symlink(fw_root / "Versions" / "Current", "A")
        create_symlink(fw_root / "SampleFramework", "Versions/Current/SampleFramework")
        create_symlink(fw_root / "Resources", "Versions/Current/Resources")

        # 3. Nested Electron-style Helper .app bundles
        helper_name = f"{app_name} Helper"
        helper_bin = build_helper_app(
            compiler=compiler,
            src_file=helper_src,
            helper_app_dir=frameworks_dir / f"{helper_name}.app",
            helper_name=helper_name,
            bundle_id=f"{bundle_id}.helper",
            version=version,
        )

        renderer_name = f"{app_name} Helper (Renderer)"
        renderer_bin = build_helper_app(
            compiler=compiler,
            src_file=helper_src,
            helper_app_dir=frameworks_dir / f"{renderer_name}.app",
            helper_name=renderer_name,
            bundle_id=f"{bundle_id}.helper.renderer",
            version=version,
        )

        # 4. Main application Mach-O executable linking both the dylib and framework
        main_bin = macos_dir / app_name
        run_compiler(
            compiler,
            [
                "-x",
                "objective-c",
                "-fobjc-arc",
                "-O2",
                "-Wno-unused-command-line-argument",
                str(main_src),
                f"-L{frameworks_dir}",
                "-lsample_native",
                f"-F{frameworks_dir}",
                "-framework",
                "SampleFramework",
                "-framework",
                "Foundation",
                "-framework",
                "AppKit",
                "-Wl,-rpath,@executable_path/../Frameworks",
                "-o",
                str(main_bin),
            ],
        )
        os.chmod(main_bin, 0o755)

    (contents / "PkgInfo").write_text("APPL????", encoding="ascii")
    write_plist(
        contents / "Info.plist",
        {
            "CFBundleDevelopmentRegion": "en",
            "CFBundleDisplayName": app_name,
            "CFBundleExecutable": app_name,
            "CFBundleIdentifier": bundle_id,
            "CFBundleInfoDictionaryVersion": "6.0",
            "CFBundleName": app_name,
            "CFBundlePackageType": "APPL",
            "CFBundleShortVersionString": version,
            "CFBundleVersion": version,
            "LSMinimumSystemVersion": "13.0",
            "NSHighResolutionCapable": True,
        },
    )
    (resources_dir / "app.asar.txt").write_text(
        "synthetic-electron-resource-payload\n", encoding="utf-8"
    )

    return [dylib_path, fw_binary, helper_bin, renderer_bin, main_bin]


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Generate a synthetic nested Electron-style macOS .app bundle."
    )
    parser.add_argument(
        "--output",
        required=True,
        help="Destination path for the generated .app bundle (e.g. build/SampleApp.app).",
    )
    parser.add_argument(
        "--compiler",
        default=os.environ.get("MACOS_ARM64_CLANG", "macos-arm64-clang"),
        help="macOS arm64 Clang wrapper executable (default: macos-arm64-clang).",
    )
    parser.add_argument(
        "--app-name",
        default="SampleApp",
        help="Application bundle and main executable name (default: SampleApp).",
    )
    parser.add_argument(
        "--bundle-id",
        default="com.example.sampleelectronapp",
        help="CFBundleIdentifier for the generated app (default: com.example.sampleelectronapp).",
    )
    parser.add_argument(
        "--version",
        default="1.0.0",
        help="CFBundleVersion and CFBundleShortVersionString (default: 1.0.0).",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    binaries = synthesize_electron_app(
        output_app=Path(args.output),
        compiler=args.compiler,
        app_name=args.app_name,
        bundle_id=args.bundle_id,
        version=args.version,
    )
    for binary in binaries:
        print(binary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
