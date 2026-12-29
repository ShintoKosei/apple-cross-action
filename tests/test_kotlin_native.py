"""Unit tests for src.setup_kotlin_native."""

from __future__ import annotations

import io
import re
import sys
import tarfile
import zipfile
from functools import reduce
from pathlib import Path

import pytest

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from src import setup_kotlin_native as skn

# Realistic upstream HostManager.kt snippet matching JetBrains/kotlin 2.5.0
# (commit 9e595e8c8769c928d75875e38cf9daa27f10105e: MACOS_X64 removed).
UPSTREAM_HOST_MANAGER_2_5_0 = """\
package org.jetbrains.kotlin.konan.target

import org.jetbrains.kotlin.konan.target.KonanTarget.*

open class HostManager() {
    private val commonTargets = setOf(
        LINUX_X64,
        LINUX_ARM32_HFP,
        LINUX_ARM64,
        MINGW_X64,
        ANDROID_X86,
        ANDROID_X64,
        ANDROID_ARM32,
        ANDROID_ARM64,
    )

    private val appleTargets = setOf(
        MACOS_ARM64,
        IOS_ARM64,
        IOS_X64,
        IOS_SIMULATOR_ARM64,
        WATCHOS_ARM64,
        WATCHOS_X64,
        WATCHOS_SIMULATOR_ARM64,
        WATCHOS_DEVICE_ARM64,
        TVOS_ARM64,
        TVOS_X64,
        TVOS_SIMULATOR_ARM64,
    )

    val enabledByHost: Map<KonanTarget, Set<KonanTarget>> = mapOf(
        LINUX_X64 to commonTargets,
        MINGW_X64 to commonTargets,
        MACOS_ARM64 to commonTargets + appleTargets
    )
}
"""

# Realistic upstream HostManager.kt snippet matching JetBrains/kotlin 2.4.21
# (commit 9180ce6a7a7d3627f88b424717583f28ddca052d: includes MACOS_X64).
UPSTREAM_HOST_MANAGER_2_4_21 = """\
package org.jetbrains.kotlin.konan.target

import org.jetbrains.kotlin.konan.target.KonanTarget.*

open class HostManager() {
    private val commonTargets = setOf(
        LINUX_X64,
        LINUX_ARM32_HFP,
        LINUX_ARM64,
        MINGW_X64,
        ANDROID_X86,
        ANDROID_X64,
        ANDROID_ARM32,
        ANDROID_ARM64,
    )

    private val appleTargets = setOf(
        MACOS_X64,
        MACOS_ARM64,
        IOS_ARM64,
        IOS_X64,
        IOS_SIMULATOR_ARM64,
    )

    val enabledByHost: Map<KonanTarget, Set<KonanTarget>> = mapOf(
        LINUX_X64 to commonTargets,
        MINGW_X64 to commonTargets,
        MACOS_X64 to commonTargets + appleTargets,
        MACOS_ARM64 to commonTargets + appleTargets
    )
}
"""

# Realistic upstream Apple.kt snippet matching JetBrains/kotlin 2.5.0.
UPSTREAM_APPLE_2_5_0 = """\
package org.jetbrains.kotlin.konan.target

class AppleConfigurablesImpl(
    target: KonanTarget,
    properties: Properties,
    dependenciesDir: String?,
    progressCallback: ProgressCallback,
) : AppleConfigurables, KonanPropertiesLoader(target, properties, dependenciesDir, progressCallback = progressCallback) {

    private val sdkDependency = this.targetSysRoot!!
    private val toolchainDependency = this.targetToolchain!!
    private val xcodeAddonDependency = this.additionalToolsDir!!

    override val absoluteTargetSysRoot: String get() = when (val provider = xcodePartsProvider) {
        is XcodePartsProvider.Local -> {
            val platformName = if (targetTriple.isMacabi) "MacOSX" else platformName()
            provider.xcode.pathToPlatformSdk(platformName)
        }
        XcodePartsProvider.InternalServer -> absolute(sdkDependency)
    }

    override val absoluteTargetToolchain: String get() = when (val provider = xcodePartsProvider) {
        is XcodePartsProvider.Local -> provider.xcode.toolchain
        XcodePartsProvider.InternalServer -> "${absolute(toolchainDependency)}/usr"
    }

    override val absoluteAdditionalToolsDir: String get() = when (val provider = xcodePartsProvider) {
        is XcodePartsProvider.Local -> provider.xcode.additionalTools
        XcodePartsProvider.InternalServer -> absolute(additionalToolsDir)
    }
}
"""

# Realistic upstream ClangArgs.kt snippets (2.2.21 single-line branch & 2.5.0 block branch).
UPSTREAM_CLANG_ARGS_2_2_21 = """\
package org.jetbrains.kotlin.konan.target

sealed class ClangArgs(private val configurables: Configurables, private val forJni: Boolean) {
    private val commonClangArgs: List<String> = mutableListOf<List<String>>().apply {
        if (!hasCustomSysroot) {
            when (configurables) {
                is AppleConfigurables -> add(listOf("-isysroot", absoluteTargetSysRoot))
                else -> add(listOf("--sysroot=$absoluteTargetSysRoot"))
            }
        }
    }.flatten()

    val clangXXArgs: Array<String> = clangArgs + when (configurables) {
        is AppleConfigurables -> arrayOf(
                "-stdlib=libc++"
        )
        else -> emptyArray()
    }
}
"""

UPSTREAM_CLANG_ARGS_2_5_0 = """\
package org.jetbrains.kotlin.konan.target

sealed class ClangArgs(private val configurables: Configurables, private val forJni: Boolean) {
    private val commonClangArgs: List<String> = mutableListOf<List<String>>().apply {
        if (!hasCustomSysroot) {
            when (configurables) {
                is AppleConfigurables -> {
                    add(listOf("-isysroot", absoluteTargetSysRoot))
                    if (targetTriple.isMacabi) {
                        add(listOf("-F$absoluteTargetSysRoot/System/iOSSupport/System/Library/Frameworks"))
                    }
                }
                else -> add(listOf("--sysroot=$absoluteTargetSysRoot"))
            }
        }
    }.flatten()

    val clangXXArgs: Array<String> = clangArgs + when (configurables) {
        is AppleConfigurables -> arrayOf(
                "-stdlib=libc++"
        )
        else -> emptyArray()
    }
}
"""


def _evaluate_enabled_by_host(source: str) -> dict[str, set[str]]:
    """Parse commonTargets, appleTargets, and enabledByHost sets from HostManager.kt source."""
    def _extract_set(var_name: str) -> set[str]:
        m = re.search(rf"private\s+val\s+{var_name}\s*=\s*setOf\(([\s\S]*?)\)", source)
        assert m, f"{var_name} not found"
        return {tok.strip() for tok in m.group(1).replace("\n", ",").split(",") if tok.strip()}

    common = _extract_set("commonTargets")
    apple = _extract_set("appleTargets")

    block_m = re.search(r"val\s+enabledByHost[^=]*=\s*mapOf\(([\s\S]*?)\n    \)", source)
    assert block_m, "enabledByHost map not found"

    result: dict[str, set[str]] = {}
    for line in block_m.group(1).splitlines():
        entry = line.strip().rstrip(",")
        if not entry or " to " not in entry:
            continue
        host, expr = entry.split(" to ", 1)
        targets: set[str] = set()
        for part in [p.strip() for p in expr.split("+")]:
            if part == "commonTargets":
                targets |= common
            elif part == "appleTargets":
                targets |= apple
            elif part.startswith("setOf(") and part.endswith(")"):
                inner = part[len("setOf(") : -1]
                targets |= {t.strip() for t in inner.split(",") if t.strip()}
            else:
                raise AssertionError(f"Unexpected enabledByHost expression: {part!r}")
        result[host.strip()] = targets
    return result


def test_patch_host_manager_2_5_0_preserves_mingw_and_p2pkit614_intersection():
    patched = skn.patch_host_manager_kt(UPSTREAM_HOST_MANAGER_2_5_0, ["macos_arm64", "ios_arm64"])
    enabled = _evaluate_enabled_by_host(patched)

    assert "MACOS_ARM64" in enabled["LINUX_X64"]
    assert "IOS_ARM64" in enabled["LINUX_X64"]
    # P2pKit#614 safety invariant: MINGW_X64 MUST remain untouched!
    assert "MACOS_ARM64" not in enabled["MINGW_X64"]
    assert "IOS_ARM64" not in enabled["MINGW_X64"]
    assert "MINGW_X64 to commonTargets," in patched

    # enabledByHost.values.reduce(intersect) MUST exclude all Apple targets.
    intersection = reduce(set.intersection, enabled.values())
    assert "MACOS_ARM64" not in intersection
    assert "IOS_ARM64" not in intersection
    assert "LINUX_X64" in intersection
    assert "MINGW_X64" in intersection


def test_patch_host_manager_2_4_21_allows_macos_x64_only_on_linux():
    patched = skn.patch_host_manager_kt(
        UPSTREAM_HOST_MANAGER_2_4_21, ["macos_arm64", "macos_x64"]
    )
    enabled = _evaluate_enabled_by_host(patched)

    assert {"MACOS_ARM64", "MACOS_X64"}.issubset(enabled["LINUX_X64"])
    assert "MACOS_X64" not in enabled["MINGW_X64"]
    assert "MACOS_ARM64" not in enabled["MINGW_X64"]

    intersection = reduce(set.intersection, enabled.values())
    assert "MACOS_X64" not in intersection
    assert "MACOS_ARM64" not in intersection


def test_patch_apple_and_clang_args():
    patched_apple = skn.patch_apple_kt(UPSTREAM_APPLE_2_5_0)
    assert 'this.targetSysRoot ?: ""' in patched_apple
    assert 'System.getenv("MACOSX_SDKROOT")' in patched_apple
    assert 'System.getenv("IPHONEOS_SDKROOT")' in patched_apple
    assert 'System.getenv("IPHONESIMULATOR_SDKROOT")' in patched_apple
    assert 'System.getenv("KONAN_APPLE_TOOLCHAIN")' in patched_apple
    assert "if (HostManager.hostIsLinux)" in patched_apple

    for src in (UPSTREAM_CLANG_ARGS_2_2_21, UPSTREAM_CLANG_ARGS_2_5_0):
        patched_clang = skn.patch_clang_args_kt(src)
        assert '-F$absoluteTargetSysRoot/System/Library/Frameworks' in patched_clang
        assert 'java.io.File(sdkCxx).isDirectory' in patched_clang
        assert 'APPLE_CXX_INCLUDE_DIR' in patched_clang


def test_preflight_macos_x64_guards():
    # Kotlin >= 2.5.0 must reject macos_x64 (and alias macosX64).
    with pytest.raises(ValueError, match="2.5.0"):
        skn.validate_version_and_targets("2.5.0", "", "macos_x64")
    with pytest.raises(ValueError, match="2.5.0"):
        skn.validate_version_and_targets("2.5.1", "", "macos_arm64,macosX64")

    # Compose Multiplatform >= 1.11.0 must reject macos_x64 even on Kotlin 2.4.21.
    with pytest.raises(ValueError, match="1.11"):
        skn.validate_version_and_targets("2.4.21", "1.11.0", "macos_x64")
    with pytest.raises(ValueError, match="1.11"):
        skn.validate_version_and_targets("2.4.21", "1.13.0", "macos_arm64,macos_x64")

    # Kotlin <= 2.4.21 with CMP unset or < 1.11.0 must allow macos_x64.
    assert skn.validate_version_and_targets("2.4.21", "", "macos_arm64,macos_x64") == [
        "macos_arm64",
        "macos_x64",
    ]
    assert skn.validate_version_and_targets("2.4.21", "1.10.2", "macosX64") == ["macos_x64"]

    # Kotlin 2.5.0 with CMP 1.13.0 and macos_arm64 (+ optional iOS) must pass.
    assert skn.validate_version_and_targets(
        "2.5.0", "1.13.0", "macos_arm64,ios_arm64"
    ) == ["macos_arm64", "ios_arm64"]


def test_host_arch_guard(monkeypatch):
    monkeypatch.setattr(skn, "get_host_arch", lambda: "aarch64")
    with pytest.raises(RuntimeError, match="kotlin-native-prebuilt-linux-x86_64"):
        skn.validate_host_arch()

    monkeypatch.setattr(skn, "get_host_arch", lambda: "x86_64")
    assert skn.validate_host_arch() == "x86_64"


def test_pinned_upstream_commits_and_dynamic_ref():
    expected_pins = {
        "2.2.21": "2146684dcba708e5a304758b41a9e4ec9c7eff71",
        "2.4.10": "5687445832cd835b4509b9fbc264cdf1a8201093",
        "2.4.20": "890ac1d94fdb80eb85f0eeb5be5e4352df987b2f",
        "2.4.21": "9180ce6a7a7d3627f88b424717583f28ddca052d",
        "2.5.0": "9e595e8c8769c928d75875e38cf9daa27f10105e",
    }
    for ver, sha in expected_pins.items():
        assert skn.resolve_upstream_ref(ver) == sha
        url = skn.upstream_raw_url(ver, "HostManager.kt")
        assert sha in url
        assert url.endswith(
            "native/utils/src/org/jetbrains/kotlin/konan/target/HostManager.kt"
        )

    assert skn.resolve_upstream_ref("2.5.20") == "v2.5.20"


def test_gradle_init_script_uses_add_first_and_include_version(tmp_path: Path):
    overlay_repo = tmp_path / "maven-overlay"
    overlay_repo.mkdir()
    konan_dist = tmp_path / "kotlin-native-prebuilt-linux-x86_64-2.5.0"
    konan_dist.mkdir()
    init_script = tmp_path / "kmp-macos-init.gradle"

    skn.generate_gradle_init_script(
        overlay_repo, "2.5.0", init_script, konan_dist_dir=konan_dist
    )
    text = init_script.read_text(encoding="utf-8")

    assert "repositories.addFirst(repo)" in text
    assert 'includeVersion("org.jetbrains.kotlin", "kotlin-native-utils", kotlinOverlayVersion)' in text
    assert 'includeVersion("org.jetbrains.kotlin", "kotlin-compiler-embeddable", kotlinOverlayVersion)' in text
    assert "mavenPom()" in text
    assert "settings.pluginManagement.repositories" in text
    assert "settings.dependencyResolutionManagement.repositories" in text
    assert 'kotlinOverlayVersion = "2.5.0"' in text
    # Must NOT unconditionally mutate proj.repositories (preserves settings.dependencyResolutionManagement in PREFER_PROJECT mode).
    assert "if (!proj.repositories.isEmpty())" in text
    # Must copy startParameter.projectProperties into a mutable LinkedHashMap before assigning
    # (Gradle 9.9.4 returns an unmodifiable Map from startParameter.projectProperties),
    # and run both at top-level and in gradle.beforeSettings BEFORE gradle.beforeProject.
    before_settings_idx = text.index("gradle.beforeSettings { settings ->")
    before_project_idx = text.index("gradle.beforeProject { proj ->")
    assert before_settings_idx < before_project_idx
    assert "new LinkedHashMap<String, String>(startParam.projectProperties)" in text
    assert 'mergedProps.putIfAbsent("kotlin.native.home", premergedKonanHome)' in text
    assert 'mergedProps.putIfAbsent("kotlin.disableSwiftPMImport", "true")' in text
    assert 'mergedProps.putIfAbsent("kotlin.native.cacheKind", "none")' in text
    assert 'mergedProps.putIfAbsent("kotlin.native.binary.enableDebugTransparentStepping", "false")' in text
    assert "startParam.projectProperties = mergedProps" in text
    assert "injectCrossProjectProps(gradle.startParameter)" in text
    assert "injectCrossProjectProps(settings.gradle.startParameter)" in text
    # Must keep beforeProject extraProperties fallback underneath as dual-layer compatibility insurance.
    assert 'proj.extensions.extraProperties.set("kotlin.native.home", premergedKonanHome)' in text
    assert 'proj.extensions.extraProperties.set("kotlin.disableSwiftPMImport", "true")' in text
    assert 'proj.extensions.extraProperties.set("kotlin.native.cacheKind", "none")' in text
    assert 'proj.extensions.extraProperties.set("kotlin.native.binary.enableDebugTransparentStepping", "false")' in text
    assert konan_dist.resolve().as_posix() in text

    # When konan_dist_dir=None, kotlin.native.home & premergedKonanHome must be omitted cleanly.
    init_no_konan = tmp_path / "kmp-macos-init-no-konan.gradle"
    skn.generate_gradle_init_script(
        overlay_repo, "2.5.0", init_no_konan, konan_dist_dir=None
    )
    text_no_konan = init_no_konan.read_text(encoding="utf-8")
    assert "premergedKonanHome" not in text_no_konan
    assert '"kotlin.native.home"' not in text_no_konan
    assert 'mergedProps.putIfAbsent("kotlin.disableSwiftPMImport", "true")' in text_no_konan
    assert 'mergedProps.putIfAbsent("kotlin.native.cacheKind", "none")' in text_no_konan
    assert 'mergedProps.putIfAbsent("kotlin.native.binary.enableDebugTransparentStepping", "false")' in text_no_konan

    # Verify _merge_gradle_opts preserves existing flags and appends missing -Dorg.gradle.project.* defaults.
    merged_opts = skn._merge_gradle_opts(
        "-Xmx2g -Dorg.gradle.project.kotlin.native.cacheKind=static",
        {
            "kotlin.native.home": "/opt/konan",
            "kotlin.disableSwiftPMImport": "true",
            "kotlin.native.cacheKind": "none",
        },
    )
    assert "-Xmx2g" in merged_opts
    assert "-Dorg.gradle.project.kotlin.native.cacheKind=static" in merged_opts
    assert "-Dorg.gradle.project.kotlin.native.cacheKind=none" not in merged_opts
    assert "-Dorg.gradle.project.kotlin.native.home=/opt/konan" in merged_opts
    assert "-Dorg.gradle.project.kotlin.disableSwiftPMImport=true" in merged_opts

    # Prevent CI Smoke Lane 4 masking: fixture gradle.properties must NOT hardcode the 4 injected keys.
    fixture_props_path = (
        Path(__file__).resolve().parent / "fixtures" / "kmp-compose-app" / "gradle.properties"
    )
    fixture_props_keys = {
        line.split("=", 1)[0].strip()
        for line in fixture_props_path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#") and "=" in line
    }
    for injected_key in (
        "kotlin.native.home",
        "kotlin.disableSwiftPMImport",
        "kotlin.native.cacheKind",
        "kotlin.native.binary.enableDebugTransparentStepping",
    ):
        assert injected_key not in fixture_props_keys, (
            f"Fixture gradle.properties must not mask init-script injection of {injected_key}"
        )


def test_selective_apple_platform_libs_extraction(tmp_path: Path):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        members = {
            "kotlin-native-prebuilt-macos-aarch64-2.5.0/konan/targets/macos_arm64/runtime.bc": b"rt",
            "kotlin-native-prebuilt-macos-aarch64-2.5.0/klib/platform/macos_arm64/Foundation/manifest": b"fd",
            "kotlin-native-prebuilt-macos-aarch64-2.5.0/klib/common/stdlib/default/targets/macos_arm64/included/a": b"st",
            "kotlin-native-prebuilt-macos-aarch64-2.5.0/bin/konanc": b"host-macos-script",
            "kotlin-native-prebuilt-macos-aarch64-2.5.0/klib/platform/tvos_arm64/UIKit/manifest": b"skip",
        }
        for name, data in members.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))

    buf.seek(0)
    konan_dist = tmp_path / "kotlin-native-prebuilt-linux-x86_64-2.5.0"
    konan_dist.mkdir()

    extracted = skn.extract_apple_platform_libs(buf, konan_dist, ["macos_arm64"])
    assert extracted == 3
    assert (konan_dist / "konan/targets/macos_arm64/runtime.bc").read_bytes() == b"rt"
    assert (konan_dist / "klib/platform/macos_arm64/Foundation/manifest").read_bytes() == b"fd"
    assert (
        konan_dist / "klib/common/stdlib/default/targets/macos_arm64/included/a"
    ).read_bytes() == b"st"
    assert not (konan_dist / "bin/konanc").exists()
    assert not (konan_dist / "klib/platform/tvos_arm64").exists()


def test_javap_descriptor_parser_and_jar_overlay(tmp_path: Path):
    sample_javap = """\
Compiled from "HostManager.kt"
public class org.jetbrains.kotlin.konan.target.HostManager {
  private final java.util.Set<org.jetbrains.kotlin.konan.target.KonanTarget> commonTargets;
    descriptor: Ljava/util/Set;
  public final java.util.Map<org.jetbrains.kotlin.konan.target.KonanTarget, java.util.Set<org.jetbrains.kotlin.konan.target.KonanTarget>> getEnabledByHost();
    descriptor: ()Ljava/util/Map;
  public final boolean isEnabled(org.jetbrains.kotlin.konan.target.KonanTarget);
    descriptor: (Lorg/jetbrains/kotlin/konan/target/KonanTarget;)Z
}
"""
    parsed = skn.parse_javap_descriptors(sample_javap)
    assert len(parsed["non_private"]) == 2
    assert len(parsed["all"]) == 3

    # Test JAR overlay replaces owned classes and preserves unrelated entries.
    orig_jar = tmp_path / "orig.jar"
    with zipfile.ZipFile(orig_jar, "w") as zf:
        zf.writestr("org/jetbrains/kotlin/konan/target/HostManager.class", b"OLD_HM")
        zf.writestr("org/jetbrains/kotlin/konan/target/Other.class", b"KEEP_OTHER")

    classes_dir = tmp_path / "classes"
    hm_cls = classes_dir / "org/jetbrains/kotlin/konan/target/HostManager.class"
    hm_cls.parent.mkdir(parents=True)
    hm_cls.write_bytes(b"NEW_HM")

    out_jar = tmp_path / "out.jar"
    skn.overlay_jar_classes(orig_jar, out_jar, classes_dir)
    skn.write_maven_checksums(out_jar)

    with zipfile.ZipFile(out_jar, "r") as zf:
        assert zf.read("org/jetbrains/kotlin/konan/target/HostManager.class") == b"NEW_HM"
        assert zf.read("org/jetbrains/kotlin/konan/target/Other.class") == b"KEEP_OTHER"
    assert out_jar.with_name("out.jar.sha256").is_file()
    assert out_jar.with_name("out.jar.sha1").is_file()


def test_update_konan_properties_is_idempotent(tmp_path: Path):
    props = tmp_path / "konan.properties"
    props.write_text("dependenciesUrl = https://download.jetbrains.com/kotlin/native\n", encoding="utf-8")
    tc = tmp_path / "apple-linux-toolchain"
    tc.mkdir()

    skn.update_konan_properties(props, tc, ["macos_arm64"], sdk_paths={"macos_arm64": "/sdk/MacOSX.sdk"})
    first = props.read_text(encoding="utf-8")
    skn.update_konan_properties(props, tc, ["macos_arm64"], sdk_paths={"macos_arm64": "/sdk/MacOSX.sdk"})
    second = props.read_text(encoding="utf-8")

    assert first == second
    assert "ignoreXcodeVersionCheck = true" in second
    assert "dependencies.linux_x64-macos_arm64 =" in second
    assert f"linker.linux_x64-macos_arm64 = {(tc / 'bin' / 'ld').as_posix()}" in second


def test_wsl_skips_windows_java_and_javap_exe_and_handles_spaces_parens(tmp_path: Path):
    win_shadow = tmp_path / "win-jdk"
    win_shadow.mkdir()
    (win_shadow / "java.exe").write_text("fake-win-java", encoding="utf-8")
    (win_shadow / "javap.exe").write_text("fake-win-javap", encoding="utf-8")

    linux_jdk_bin = tmp_path / "linux jdk (x86)" / "bin"
    linux_jdk_bin.mkdir(parents=True)
    linux_java = linux_jdk_bin / "java"
    linux_javap = linux_jdk_bin / "javap"
    linux_java.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    linux_javap.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    if skn.os.name != "nt":
        linux_java.chmod(0o755)
        linux_javap.chmod(0o755)

    sep = ";" if skn.os.name == "nt" else ":"
    wsl_path = sep.join(
        [
            "/mnt/c/Program Files (x86)/Common Files/Oracle/Java/javapath",
            str(win_shadow),
            str(linux_jdk_bin),
        ]
    )
    resolved_java = skn._find_linux_tool(("java",), path=wsl_path, is_wsl=True)
    resolved_javap = skn._find_linux_tool(("javap",), path=wsl_path, is_wsl=True)

    assert resolved_java is not None and Path(resolved_java) == linux_java
    assert resolved_javap is not None and Path(resolved_javap) == linux_javap
    assert not resolved_java.lower().endswith(".exe")
    assert not resolved_javap.lower().endswith(".exe")


def test_local_persistent_cache_reuse_skips_scrub_registration(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("GITHUB_ENV", raising=False)
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    monkeypatch.delenv("KONAN_DATA_DIR", raising=False)
    monkeypatch.setattr(skn, "get_host_arch", lambda: "x86_64")

    manifest = tmp_path / ".scrub-manifest"
    monkeypatch.setenv("MACOS_CROSS_SCRUB_MANIFEST", str(manifest))

    cache_root = tmp_path / "local-ext4-cache"
    ver = "2.5.0"
    konan_dir = cache_root / "konan"
    konan_dist = konan_dir / f"kotlin-native-prebuilt-linux-x86_64-{ver}"
    (konan_dist / "konan").mkdir(parents=True)
    (konan_dist / "konan" / "konan.properties").write_text("dependenciesUrl = https://example.invalid\n", encoding="utf-8")
    (konan_dist / "klib" / "platform" / "macos_arm64").mkdir(parents=True)
    (konan_dist / "konan" / "targets" / "macos_arm64").mkdir(parents=True)
    toolchain_dir = konan_dist / "apple-linux-toolchain"
    (toolchain_dir / "bin").mkdir(parents=True)
    (toolchain_dir / "bin" / "ld").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")

    overlay_repo = cache_root / "kotlin-overlay" / ver
    for artifact in ("kotlin-native-utils", "kotlin-compiler-embeddable"):
        jar = overlay_repo / "org" / "jetbrains" / "kotlin" / artifact / ver / f"{artifact}-{ver}.jar"
        jar.parent.mkdir(parents=True, exist_ok=True)
        jar.write_bytes(b"PK\x05\x06" + b"\x00" * 18)

    init_script = cache_root / "env" / f"kmp-macos-init-{ver}.gradle"
    skn.generate_gradle_init_script(overlay_repo, ver, init_script)
    skn._write_kmp_cache_state(overlay_repo, ver, ["macos_arm64"], konan_dist, toolchain_dir, init_script)

    # Ensure network fetch / compilation are NEVER invoked on cache hit.
    def _must_not_run(*args, **kwargs):
        raise AssertionError("Should have reused cached Kotlin/Native artifacts without rebuilding!")

    monkeypatch.setattr(skn, "fetch_upstream_sources", _must_not_run)
    monkeypatch.setattr(skn, "compile_and_overlay_jars", _must_not_run)
    monkeypatch.setattr(skn, "ensure_linux_konan_dist", _must_not_run)

    result = skn.setup_kotlin_native(
        kotlin_version=ver,
        targets="macos_arm64",
        sdk_path="/opt/MacOSX.sdk",
        cache_dir=cache_root,
    )
    assert result["reused"] == "true"
    assert f"-Pkotlin.native.home={konan_dist.resolve()}" in result["gradle_args"]
    assert "-Pkotlin.disableSwiftPMImport=true" in result["gradle_args"]
    assert Path(result["konan_dir"]) == konan_dir.resolve()
    assert Path(result["overlay_repo"]) == overlay_repo.resolve()
    assert Path(result["init_script"]) == init_script.resolve()
    # Persistent local cache dirs MUST NOT be registered for post.mjs scrubbing.
    assert not manifest.exists()


def test_parse_pom_dependencies_includes_compiler_runtime_jars(tmp_path: Path):
    pom = tmp_path / "kotlin-compiler-embeddable-2.5.0.pom"
    pom.write_text(
        """\
<?xml version="1.0" encoding="UTF-8"?>
<project xmlns="http://maven.apache.org/POM/4.0.0">
  <dependencyManagement>
    <dependencies>
      <dependency>
        <groupId>org.jetbrains.kotlin</groupId>
        <artifactId>kotlin-stdlib-common</artifactId>
        <version>2.5.0</version>
      </dependency>
    </dependencies>
  </dependencyManagement>
  <dependencies>
    <dependency>
      <groupId>org.jetbrains.kotlin</groupId>
      <artifactId>kotlin-build-tools-api</artifactId>
      <version>2.5.0</version>
      <scope>compile</scope>
    </dependency>
    <dependency>
      <groupId>org.jetbrains.kotlin</groupId>
      <artifactId>kotlin-stdlib</artifactId>
      <version>2.5.0</version>
      <scope>runtime</scope>
    </dependency>
    <dependency>
      <groupId>org.jetbrains.kotlin</groupId>
      <artifactId>kotlin-reflect</artifactId>
      <version>1.6.10</version>
      <scope>runtime</scope>
      <exclusions>
        <exclusion>
          <groupId>*</groupId>
          <artifactId>*</artifactId>
        </exclusion>
      </exclusions>
    </dependency>
    <dependency>
      <groupId>org.jetbrains.kotlinx</groupId>
      <artifactId>kotlinx-coroutines-core-jvm</artifactId>
      <version>1.8.0</version>
      <scope>runtime</scope>
    </dependency>
    <dependency>
      <groupId>junit</groupId>
      <artifactId>junit</artifactId>
      <version>4.13.2</version>
      <scope>test</scope>
    </dependency>
    <dependency>
      <groupId>org.example</groupId>
      <artifactId>optional-lib</artifactId>
      <version>1.0.0</version>
      <optional>true</optional>
    </dependency>
  </dependencies>
</project>
""",
        encoding="utf-8",
    )
    deps = skn.parse_pom_dependencies(pom)
    assert ("org.jetbrains.kotlin", "kotlin-build-tools-api", "2.5.0", False) in deps
    assert ("org.jetbrains.kotlin", "kotlin-stdlib", "2.5.0", False) in deps
    assert ("org.jetbrains.kotlin", "kotlin-reflect", "1.6.10", True) in deps
    assert ("org.jetbrains.kotlinx", "kotlinx-coroutines-core-jvm", "1.8.0", False) in deps
    assert all(a not in ("junit", "optional-lib", "kotlin-stdlib-common") for _, a, _, _ in deps)


def test_maven_artifact_download_falls_back_on_http_429_and_uses_gradle_cache(
    tmp_path: Path, monkeypatch
):
    import urllib.error

    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(skn, "_PREFERRED_MAVEN_MIRROR", None)
    empty_gradle_home = tmp_path / "empty-gradle"
    empty_gradle_home.mkdir()

    attempted_urls: list[str] = []

    def _fake_http(url, **kwargs):
        attempted_urls.append(url)
        if url.startswith("https://repo1.maven.org/"):
            raise urllib.error.HTTPError(url, 429, "Too Many Requests", hdrs=None, fp=None)
        if url.startswith("https://maven-central.storage-download.googleapis.com/"):
            return io.BytesIO(b"PK\x05\x06" + b"\x00" * 18)
        raise AssertionError(f"Unexpected mirror URL: {url}")

    monkeypatch.setattr(skn, "http_request_with_retry", _fake_http)

    dl_dir = tmp_path / "downloads"
    jar = skn._download_maven_artifact(
        dl_dir,
        "org.jetbrains.kotlin",
        "kotlin-native-utils",
        "2.5.0",
        "jar",
        gradle_user_home=empty_gradle_home,
    )
    assert jar.is_file()
    assert len(attempted_urls) == 2
    assert attempted_urls[0].startswith("https://repo1.maven.org/maven2/")
    assert attempted_urls[1].startswith(
        "https://maven-central.storage-download.googleapis.com/maven2/"
    )
    # Working fallback mirror should now be preferred first for subsequent downloads.
    assert (
        skn._PREFERRED_MAVEN_MIRROR
        == "https://maven-central.storage-download.googleapis.com/maven2"
    )

    # Verify local Gradle cache hit avoids all network calls.
    gradle_home = tmp_path / "gradle-home"
    cached_pom = (
        gradle_home
        / "caches"
        / "modules-2"
        / "files-2.1"
        / "org.jetbrains.kotlin"
        / "kotlin-native-utils"
        / "2.5.0"
        / "abc123"
        / "kotlin-native-utils-2.5.0.pom"
    )
    cached_pom.parent.mkdir(parents=True)
    cached_pom.write_text("<project/>", encoding="utf-8")

    monkeypatch.setattr(
        skn,
        "http_request_with_retry",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("Should use local Gradle cache")),
    )
    pom = skn._download_maven_artifact(
        dl_dir,
        "org.jetbrains.kotlin",
        "kotlin-native-utils",
        "2.5.0",
        "pom",
        gradle_user_home=gradle_home,
    )
    assert pom.read_text(encoding="utf-8") == "<project/>"


def test_descending_llvm_probe_and_konan_os_min_sdk_version(tmp_path: Path):
    bin_dir = tmp_path / "llvm-multi"
    bin_dir.mkdir()
    _ext = ".exe" if skn.os.name == "nt" else ""
    for tool_name in (f"llvm-strip-18{_ext}", f"llvm-strip-21{_ext}", f"ld64.lld-18{_ext}", f"ld64.lld-21{_ext}"):
        f = bin_dir / tool_name
        f.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        if skn.os.name != "nt":
            f.chmod(0o755)

    # Ensure LLVM 21 beats LLVM 18 in descending probe.
    found_strip = skn._find_llvm_tool_descending("llvm-strip", path=str(bin_dir), is_wsl=False)
    assert found_strip is not None and Path(found_strip).name.lower() == f"llvm-strip-21{_ext}"

    # Ensure Swift's bundled ld64.lld is skipped when a real LLVM ld64.lld exists.
    swift_bin = tmp_path / "swift-bin"
    swift_bin.mkdir()
    for name in (f"swift{_ext}", f"ld64.lld{_ext}"):
        p = swift_bin / name
        p.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        if skn.os.name != "nt":
            p.chmod(0o755)
    sep = ";" if skn.os.name == "nt" else ":"
    found_lld = skn._find_llvm_tool_descending(
        "ld64.lld", path=sep.join([str(swift_bin), str(bin_dir)]), is_wsl=False
    )
    assert found_lld is not None and Path(found_lld).parent == bin_dir

    # Verify _konan_os_min_format and sdkVersion.<target> in update_konan_properties.
    assert skn._konan_os_min_format("13") == "13.0"
    assert skn._konan_os_min_format("13.0.0") == "13.0"
    assert skn._konan_os_min_format("14.2") == "14.2"

    fake_sdk = tmp_path / "MacOSX26.4.sdk"
    fake_sdk.mkdir()
    (fake_sdk / "SDKSettings.json").write_text('{"Version": "26.4"}', encoding="utf-8")
    props = tmp_path / "konan.properties"
    props.write_text("", encoding="utf-8")
    tc = tmp_path / "tc"
    tc.mkdir()
    skn.update_konan_properties(
        props,
        tc,
        ["macos_arm64"],
        sdk_paths={"macos_arm64": str(fake_sdk)},
        macos_deployment_target="14.0.0",
    )
    txt = props.read_text(encoding="utf-8")
    assert "osVersionMin.macos_arm64 = 14.0" in txt
    assert "sdkVersion.macos_arm64 = 26.4" in txt


def test_stage_apple_linux_toolchain_stages_clang_rt_includes_and_swift_libs(
    tmp_path: Path, monkeypatch
):
    konan_dist = tmp_path / "konan-dist"
    konan_dist.mkdir()

    # Fake Apple CLT layout: lib/clang/17/lib/darwin/libclang_rt.osx.a + include/stddef.h
    clt_clang = tmp_path / "clt" / "lib" / "clang" / "17"
    (clt_clang / "lib" / "darwin").mkdir(parents=True)
    (clt_clang / "include").mkdir(parents=True)
    rt_file = clt_clang / "lib" / "darwin" / "libclang_rt.osx.a"
    rt_file.write_bytes(b"!<arch>\n")
    (clt_clang / "include" / "stddef.h").write_text("typedef unsigned long size_t;\n", encoding="utf-8")

    swift_macosx = tmp_path / "clt" / "lib" / "swift" / "macosx"
    swift_macosx.mkdir(parents=True)
    (swift_macosx / "libswiftCore.tbd").write_text("--- !tapi-tbd\n", encoding="utf-8")

    monkeypatch.setenv("APPLE_SWIFT_LIB_DIR", str(swift_macosx))
    monkeypatch.setenv("APPLE_CLANG_INCLUDE_DIR", str(clt_clang / "include"))

    tc = skn.stage_apple_linux_toolchain(konan_dist, clang_rt_osx=str(rt_file))
    assert (tc / "bin" / "ld").is_file()
    assert (tc / "bin" / "ld64_wrapper.py").is_file()
    assert (tc / "lib" / "clang" / "17" / "lib" / "darwin" / "libclang_rt.osx.a").is_file()
    assert (tc / "lib" / "clang" / "17" / "include" / "stddef.h").is_file()
    assert (tc / "lib" / "swift" / "macosx" / "libswiftCore.tbd").is_file()


def test_ci_google_maven_central_gcs_mirror_priority_and_init_script_ordering(
    tmp_path: Path, monkeypatch
):
    import urllib.error

    gcs = "https://maven-central.storage-download.googleapis.com/maven2"
    repo1 = "https://repo1.maven.org/maven2"
    apache = "https://repo.maven.apache.org/maven2"

    # 1. Default non-CI order keeps repo1 first with GCS + Apache as failover.
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    assert skn.get_maven_central_mirrors() == (repo1, gcs, apache)

    # 2. CI=true or GITHUB_ACTIONS=true puts Google GCS mirror strictly at index 0.
    monkeypatch.setenv("CI", "true")
    assert skn.get_maven_central_mirrors() == (gcs, repo1, apache)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    assert skn.get_maven_central_mirrors() == (gcs, repo1, apache)

    # 3. _download_maven_artifact hits Google GCS first in CI and fails over to repo1 on error.
    monkeypatch.setattr(skn, "_PREFERRED_MAVEN_MIRROR", None)
    empty_gradle_home = tmp_path / "empty-gradle"
    empty_gradle_home.mkdir()
    attempted: list[str] = []

    def _fake_http(url, **kwargs):
        attempted.append(url)
        if url.startswith(gcs):
            raise urllib.error.HTTPError(url, 503, "Service Unavailable", hdrs=None, fp=None)
        if url.startswith(repo1):
            return io.BytesIO(b"PK\x05\x06" + b"\x00" * 18)
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(skn, "http_request_with_retry", _fake_http)
    dl = skn._download_maven_artifact(
        tmp_path / "dl",
        "org.jetbrains.kotlin",
        "kotlin-stdlib",
        "2.5.0",
        "jar",
        gradle_user_home=empty_gradle_home,
    )
    assert dl.is_file()
    assert attempted[0].startswith(gcs + "/")
    assert attempted[1].startswith(repo1 + "/")

    # 4. Generated kmp-macos-init.gradle adds Google GCS mirror when CI=true with duplicate guard,
    #    and places MacosCrossKotlinOverlay strictly at index 0 AFTER adding the GCS mirror.
    overlay_repo = tmp_path / "maven-overlay"
    overlay_repo.mkdir()
    init_script = tmp_path / "kmp-macos-init.gradle"
    skn.generate_gradle_init_script(overlay_repo, "2.5.0", init_script)
    text = init_script.read_text(encoding="utf-8")

    assert 'System.getenv("CI") == "true"' in text
    assert "maven-central.storage-download.googleapis.com" in text
    assert "GoogleMavenCentralMirror" in text
    gcs_add_idx = text.index("repositories.addFirst(gcsMirror)")
    overlay_add_idx = text.index("repositories.addFirst(repo)")
    assert gcs_add_idx < overlay_add_idx, (
        "MacosCrossKotlinOverlay must be moved to index 0 AFTER GoogleMavenCentralMirror"
    )
