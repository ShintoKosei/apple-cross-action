# Changelog

All notable changes to `macos-cross-action` are documented in this file.

## [v1.1.0] - 2026-12-27

### English

#### Security
- **Zero-CLI Password Exposure (`src/codesign_shim.py`)**: Removed `--p12-password` CLI argument forwarding; passwords supplied via `MACOS_CROSS_P12_PASSWORD` are now masked via `::add-mask::`, written atomically (`0o600`) inside a `0o700` temporary directory, passed exclusively via `--p12-password-file`, registered for `post.mjs` scrubbing, and unconditionally deleted in `finally`.
- **Secret Masking, URL Redaction & HTTPS Enforcement (`src/common.py`, `src/fetch_apple_clt.py`, `src/package_macos.py`, `src/pkg_builder.py`)**: Added `mask_secret()`, `redact_url()` (stripping credentials, query strings, and fragments so presigned S3/R2 tokens never leak in logs), and `validate_https_url()` (rejecting `http://`, `file://`, and malformed `sdk-archive-url` inputs).

#### Added
- **Zero-SDK Binary & Bundle Verifier (`actions/verify`, `macos-cross verify`, `src/verify_artifacts.py`)**:
  - Pure-Python structural verification of `__LINKEDIT` trailing segment layout, `CS_SuperBlob` (`0xFADE0CC0`) + `CodeDirectory` (`0xFADE0C02`), embedded XML Entitlements (`CSSLOT_ENTITLEMENTS` `0xFADE7171` via `--check-entitlements` / `entitlements-path`), dynamic linkage & `@rpath` / `@executable_path` / `@loader_path` closure (`--check-linkage` rejecting hardcoded non-system paths and bundle escapes while allowing `LC_LOAD_WEAK_DYLIB`), recursive nested Mach-O bundle scanning (`--check-nested`), Flat `.pkg` (`xar!`/`BOMStore`/`PackageInfo`/`Payload`), and `.xcframework`/`.xcframework.zip` slices.
  - Wired `check-linkage` (default `"true"`) and post-sign entitlements verification directly into `actions/package`.
- **Universal Runtime Selection, Namespaced SDK Cache & Zig Export (`src/fetch_apple_clt.py`, `src/export_env.py`)**:
  - Added `inspect_archive_arches()` and made `sdk-major-version: "latest-universal"` the default selector, preferring the newest Apple CLT whose `libclang_rt.osx.a` contains both `arm64` and `x86_64` slices.
  - Isolated `sdk-cache-dir` under deterministic `sdk-v2/clt-<selector>` and `sdk-v2/url-<sha256[:16]>` namespaces to eliminate cross-selector cache collisions.
  - Exported `ZIG_MACOS_SDK_ARGS` across `$GITHUB_ENV` and `macos-cross env`.
- **CI Maven Central GCS Mirror Priority (`src/setup_kotlin_native.py`)**: On CI (`CI=true` / `GITHUB_ACTIONS=true`), `actions/setup-kotlin-native` now prioritizes Google's official Maven Central GCS mirror (`maven-central.storage-download.googleapis.com/maven2`) in both the Python artifact fetcher and generated `kmp-macos-init.gradle` (strictly behind local `overlayRepoUri` at index `0`), preventing transient `repo1.maven.org` `503`/timeout failures.
- **First-Class `ubuntu-24.04-arm` (`aarch64` Linux) Host Support & Smoke Lane 7**:
  - Audited `setup_tools.py`, `export_env.py`, `brew_deps.py`, `package_macos.py`, and `pkg_builder.py` for native `aarch64` Linux execution, added an explicit `ubuntu-24.04` x86_64 guard in `setup_kotlin_native.py`, and added live CI **Smoke Lane 7 (`smoke-arm64-linux-host`)** on `ubuntu-24.04-arm` building a Universal `arm64`+`x86_64` `@rpath` app (`tests/fixtures/arm64-rpath-app/`) with custom `entitlements.plist`, `.dmg`, Flat `.pkg`, and `actions/verify`.

### 简体中文

#### 安全加固
- **彻底消除命令行密码暴露（`src/codesign_shim.py`）**：移除 `--p12-password` 明文参数传递；通过 `MACOS_CROSS_P12_PASSWORD` 传入的密码现自动调用 `::add-mask::` 脱敏、在 `0o700` 临时目录内以 `0o600` 原子落盘并仅通过 `--p12-password-file` 传给 `rcodesign`，同时注册 `post.mjs` 清理并在 `finally` 中无条件删除。
- **密钥脱敏、URL 凭据清洗与强制 HTTPS（`src/common.py`、`src/fetch_apple_clt.py`、`src/package_macos.py`、`src/pkg_builder.py`）**：新增 `mask_secret()`、`redact_url()`（剥离 `user:pass@`、查询参数与片段以防 S3/R2 预签名令牌泄露）以及 `validate_https_url()`（拒绝 `http://`、`file://` 与非法 `sdk-archive-url`）。

#### 新增特性
- **免 SDK 二进制与包体审计动作（`actions/verify`、`macos-cross verify`、`src/verify_artifacts.py`）**：
  - 纯 Python 校验 `__LINKEDIT` 末尾段结构、`CS_SuperBlob`（`0xFADE0CC0`）与 `CodeDirectory`（`0xFADE0C02`）、内嵌 XML Entitlements（`0xFADE7171`）、动态链接与 `@rpath`/`@executable_path`/`@loader_path` 闭包（`--check-linkage` 拒绝非系统绝对路径与越界逃逸，并正确放行 `LC_LOAD_WEAK_DYLIB`）、嵌套 Mach-O 递归扫描（`--check-nested`）、Flat `.pkg` 以及 `.xcframework`/`.xcframework.zip`。
  - 在 `actions/package` 中默认启用 `check-linkage: "true"` 与签名后 Entitlements 自动校验。
- **通用运行库选择、命名空间 SDK 缓存与 Zig 导出（`src/fetch_apple_clt.py`、`src/export_env.py`）**：
  - 新增 `inspect_archive_arches()` 并将 `sdk-major-version` 默认设为 `"latest-universal"`，优先选取 `libclang_rt.osx.a` 同时包含 `arm64` 与 `x86_64` 切片的最新 Apple CLT。
  - 将 `sdk-cache-dir` 隔离至 `sdk-v2/clt-<selector>` 与 `sdk-v2/url-<sha256[:16]>` 命名空间，消除不同 SDK 选择器间的缓存冲突，并统一导出 `ZIG_MACOS_SDK_ARGS`。
- **CI 场景 Google Maven Central GCS 镜像优先（`src/setup_kotlin_native.py`）**：在 CI 环境（`CI=true` / `GITHUB_ACTIONS=true`）下，`actions/setup-kotlin-native` 在 Python 制品下载器与生成的 `kmp-macos-init.gradle` 中均优先走 Google 官方 Maven Central GCS 镜像（`maven-central.storage-download.googleapis.com/maven2`，且严格排在索引 `0` 的本地 `overlayRepoUri` 之后），规避 `repo1.maven.org` 偶发 `503`/超时故障。
- **一等 `ubuntu-24.04-arm`（`aarch64` Linux）宿主机支持与 Smoke Lane 7**：
  - 完成 `setup_tools.py`、`export_env.py`、`brew_deps.py`、`package_macos.py` 与 `pkg_builder.py` 的 ARM64 Linux 宿主机审计，在 `setup_kotlin_native.py` 中补充 `ubuntu-24.04` x86_64 友好前置提示，并在 CI 中新增运行于 `ubuntu-24.04-arm` 的 **Smoke Lane 7（`smoke-arm64-linux-host`）**，全链路实测 Universal `arm64`+`x86_64` `@rpath` 应用、自定义 `entitlements.plist`、`.dmg`、Flat `.pkg` 与 `actions/verify`。

## [v1.0.1]

### English

#### Fixed
- **Standalone `--init-script "$KMP_MACOS_INIT_GRADLE"` Visibility on Gradle 8 & Gradle 9**: Injected default cross-compilation properties (`kotlin.native.home`, `kotlin.disableSwiftPMImport`, `kotlin.native.cacheKind`, `kotlin.native.binary.enableDebugTransparentStepping`) via `putIfAbsent` into `settings.gradle.startParameter.projectProperties` inside a top-level `gradle.beforeSettings` block in the generated `kmp-macos-init.gradle`, ensuring full Gradle 8/9 `providers.gradleProperty(...)` visibility even when callers invoke Gradle with `--init-script "$KMP_MACOS_INIT_GRADLE"` alone and no extra `-P` flags, while retaining `gradle.beforeProject` `extraProperties` as a compatibility fallback.

#### Improved
- **CI Fixture Verification**: Removed pre-hardcoded injected keys from `tests/fixtures/kmp-compose-app/gradle.properties` so Smoke Lane 4 end-to-end validates pure `--init-script` zero-`-P` passthrough on Gradle `9.9.4` + Kotlin `2.5.0` + Compose Multiplatform `1.13.0`.
- **Documentation & Examples**: Synchronized `README.md` and `README.zh-CN.md` and added [`examples/kmp-compose-macos.yml`](examples/kmp-compose-macos.yml) recommending `./gradlew $KMP_MACOS_GRADLE_ARGS --no-daemon :linkReleaseExecutableMacosArm64` while documenting standalone `--init-script "$KMP_MACOS_INIT_GRADLE"` equivalence in `v1.0.1+`.

### 简体中文

#### 修复
- **Gradle 8/9 单独传 `--init-script "$KMP_MACOS_INIT_GRADLE"` 属性可见性**：在生成的 `kmp-macos-init.gradle` 顶层新增 `gradle.beforeSettings` 钩子，通过 `putIfAbsent` 将默认交叉编译属性（`kotlin.native.home`、`kotlin.disableSwiftPMImport`、`kotlin.native.cacheKind`、`kotlin.native.binary.enableDebugTransparentStepping`）注入 `settings.gradle.startParameter.projectProperties`，确保仅传 `--init-script "$KMP_MACOS_INIT_GRADLE"`（无额外 `-P` 参数）时也能被 Gradle 8/9 的 `providers.gradleProperty(...)` 正常读取，同时保留 `gradle.beforeProject` 的 `extraProperties` 兼容兜底。

#### 改进
- **CI 端到端防遮蔽加固**：移除了 `tests/fixtures/kmp-compose-app/gradle.properties` 中预硬编码的注入键，使 Smoke Lane 4 在 Gradle `9.9.4` + Kotlin `2.5.0` + Compose Multiplatform `1.13.0` 上真实检验零 `-P` 纯 `--init-script` 透传链路。
- **文档与工作流示例**：同步更新 `README.md`、`README.zh-CN.md` 并新增 [`examples/kmp-compose-macos.yml`](examples/kmp-compose-macos.yml)，推荐使用 `./gradlew $KMP_MACOS_GRADLE_ARGS --no-daemon :linkReleaseExecutableMacosArm64`，并说明 `v1.0.1+` 下单独传递 `--init-script "$KMP_MACOS_INIT_GRADLE"` 完全等效。

## [v1.0.0]

### English

Initial `v1.0.0` Apache-2.0 clean-room release of `macos-cross-action` — build, strip, sign, notarize, and package native macOS `.app`, plugin bundles (`.vst3`/`.clap`/`.component`), compressed UDIF `.dmg`, Apple Flat `.pkg`, `.xcframework.zip`, `.dSYM.zip`, Homebrew Casks/Formulas, and auto-updater `.app.tar.gz` releases directly on Linux (`ubuntu-24.04`, `ubuntu-24.04-arm`) and Windows (PowerShell -> WSL2), with zero macOS runners and zero redistributed Apple binaries.

#### Added
- **Pure Node 24 ESM Action Harness (`runs.using: "node24"`)**: Zero npm dependencies with unconditional `dist/post.mjs` teardown scrubbing of temporary SDKs, staging directories, `.p12` certificates, `.p8` private keys, and password files, plus full GitHub Marketplace metadata.
- **Modernized Clean-Room Toolchain & SDK Provisioning (`actions/setup`)**:
  - Fail-closed `accept-apple-sdk-license` gate referencing the Apple Xcode and Apple SDKs Agreement.
  - Descending LLVM probe (`21 -> 20 -> 19 -> 18 -> unversioned`), Python 3.12–3.14 safe `tarfile.extractall(..., filter=...)`, and pure-Python Apple Software Update (`swscan.apple.com`) `xar`/`pbzx`/`cpio` ODC extraction with automatic `.tbd` v4/v5 `arm64e.x1-*` compatibility sanitization.
  - `sdk-cache-dir` for cross-job `actions/cache@v6` reuse, plus `brew-deps` prebuilt public Homebrew macOS bottle sysroot fetching from GHCR with SHA-256 verification and rewritten `.pc`/`.cmake`/Mach-O install names (`BREW_SYSROOT_{ARM64,X86_64}`).
  - Generated CMake `3.28+` toolchains (`CMAKE_TOOLCHAIN_MACOS_*`), Meson cross files (`MESON_CROSS_MACOS_*`), LLVM/Clang/LLD/Go `1.26` wrappers, Rust `edition 2024` / Cargo / Bindgen exports, Zig (`ZIG_MACOS_SDK_ARGS`), Python `PyO3`/`maturin` (`PYO3_CROSS_MACOS_SDKROOT`, `_PYTHON_HOST_PLATFORM`, `ARCHFLAGS_MACOS_*`), optional SwiftPM SDK bundles, pinned `rcodesign` 0.29.0 (SHA-256 verified), and pinned `libdmg-hfsplus`.
- **Native Shell (`nsh.dev`) First-Class Support & macOS `codesign` Shim**:
  - `install-nsh` / `nsh-version` installing official `nsh` into a whole cached `NSH_INSTALL_DIR` (preserving adjacent `runtime/`), automatic macOS `14.0` minimum deployment target (`MACOSX_DEPLOYMENT_TARGET` & `LSMinimumSystemVersion`) for AppKit `NSView` DisplayLink, and default-enabled macOS `codesign` compatibility shim (`src/codesign_shim.py`) backed by `rcodesign` and `src.verify_artifacts`.
- **Kotlin/Native & Compose Multiplatform Linux Unlocker (`actions/setup-kotlin-native`)**:
  - Runtime 3-class upstream Kotlin overlay (`HostManager.kt`, `Apple.kt`, `ClangArgs.kt`) with POM transitive runtime classpath resolution, `javap -p -s` ABI verification, `MINGW_X64` preservation (`P2pKit#614`), automatic `kotlin.disableSwiftPMImport=true` for Kotlin `2.5.0`, Gradle `9.9.4` Configuration Cache compatibility, and multi-mirror Maven Central failover.
  - Supports Kotlin `2.5.0` + Compose Multiplatform `1.13.0` native `macosArm64` (and `iosArm64` `.framework` handoff to `ShintoKosei/xcode-linux-arm-action`), plus legacy `macosX64` on Kotlin `<= 2.4.21`.
- **Full-Spectrum Packaging, Plugins, Installers & Last-Mile Distribution (`actions/package`)**:
  - Split thin `arm64`/`x64` `.dmg` releases by default (optional `universal: "true"`), Game Engine & pre-built `.app` mode (Unity `StandaloneOSX` Mono, Godot 4, LÖVE, Electron with automatic `0o755` `Contents/MacOS/` fix + recursive bottom-up signing), Audio/Video plugin bundles (`bundle-type: "plugin"`, `MH_BUNDLE` `.vst3`/`.clap`/`.component`), and JVM `jlink` + native `JLI_Launch` launcher.
  - Crash symbolication `.dSYM.zip` extraction (`extract-dsym: "true"`), pure-Linux Apple Flat `.pkg` builder (`src/pkg_builder.py` with `xar!` + ODC `Payload` + `BOMStore` v1 + `PackageInfo` + optional `Scripts` & Developer ID Installer signing), pure-Linux `.xcframework.zip` builder + SwiftPM SHA-256 checksum (`src/xcframework_builder.py`), Homebrew Cask/Formula generation, and signed `.app.tar.gz` updater archives (`src/dist_generators.py`) for Tauri v2 / NSH / Sparkle 2.
- **Windows PowerShell -> WSL2 Workstation Bridge & Local CLI (`bin/macos-cross`, `bin/macos-cross.ps1`)**:
  - Zero-UAC `scripts/install.ps1` and `scripts/install.sh`, persistent native `ext4` caching (`~/.cache/macos-cross`), `macos-cross build` automatic `ext4` workspace cache pinning from `/mnt/*`, `macos-cross remote-test` cloud E2E artifact retrieval, WSL `PATH` sanitization, and direct Windows drive `--dmg-out` output.
- **3-Layer Companion Routing & 6-Lane Live `ubuntu-24.04` CI**:
  - Smart companion signposting (`src/signpost.py`), `examples/build-and-test-on-idroid.yml` (fast `ubuntu-24.04` build -> `ShintoKosei/xcode-linux-arm-action/actions/test-binary@v1` headless real-OS execution), and 6-lane CI verifying Rust `2024`, CMake `3.28` ObjC, Go `1.26` CGO, Kotlin `2.5.0` + Compose `1.13.0` + Gradle `9.9.4` (`< 22 MiB` `.dmg`), nested Electron `.app` + live `codesign` shim, and Meson VST3 + `.dSYM.zip` + Flat `.pkg` + `.xcframework.zip` + Homebrew + updater archive.

### 简体中文

`macos-cross-action` 首个 `v1.0.0` Apache-2.0 净室开源正式版本发布——直接在标准 Linux（`ubuntu-24.04`、`ubuntu-24.04-arm`）及 Windows（PowerShell -> WSL2）上完成原生 macOS `.app`、音视频插件包（`.vst3`/`.clap`/`.component`）、压缩 UDIF `.dmg`、Apple Flat `.pkg`、`.xcframework.zip`、`.dSYM.zip`、Homebrew Cask/Formula 与热更新 `.app.tar.gz` 的编译、签名、公证与打包，全程无需 macOS Runner 且零 Apple 专有文件再分发。

#### 新增特性
- **纯 Node 24 ESM 运行外壳（`runs.using: "node24"`）**：零 npm 依赖，配备无条件执行的 `dist/post.mjs` 清理钩子，Job 结束时自动擦除临时 SDK、工作目录、`.p12` 证书、`.p8` 私钥与密码临时文件，并完整适配 GitHub Marketplace 规范。
- **现代化净室工具链与 Apple SDK 按需装配（`actions/setup`）**：
  - 严格闭环 `accept-apple-sdk-license` 许可校验闸门。
  - 按降序自动探测最新 LLVM（`21 -> 20 -> 19 -> 18`）、全量适配 Python 3.12–3.14 `tarfile.extractall(..., filter=...)`，纯 Python 提取 Apple Software Update 并内置 `.tbd` v4/v5 `arm64e.x1-*` 兼容净化器。
  - 支持 `sdk-cache-dir`（跨 Job `actions/cache@v6` 缓存共享）与 `brew-deps` 预编译公开 Homebrew macOS Bottle Sysroot（匿名拉取 GHCR、校验 SHA-256 并自动重写 `.pc`/`.cmake`/install-name）。
  - 自动生成 CMake `3.28+` 与 Meson 交叉编译配置、LLVM/Clang/LLD/Go `1.26` 包装脚本、Rust `edition 2024` / Cargo / Bindgen、Zig（`ZIG_MACOS_SDK_ARGS`）、Python `PyO3`/`maturin`（`PYO3_CROSS_MACOS_SDKROOT`、`_PYTHON_HOST_PLATFORM`、`ARCHFLAGS_MACOS_*`）、可选 SwiftPM、固定 SHA-256 校验的 `rcodesign` 0.29.0 与固定 Commit 构建的 `libdmg-hfsplus`。
- **Native Shell（`nsh.dev`）原生支持与 macOS `codesign` 兼容层**：
  - 支持 `install-nsh` / `nsh-version`（完整保留 `NSH_INSTALL_DIR` 及相邻 `runtime/`），检测到 NSH 时自动将最低版本提升至 macOS `14.0`，并默认安装由 `rcodesign` 与 `src.verify_artifacts` 驱动的 `codesign` 兼容层（`src/codesign_shim.py`）。
- **Kotlin/Native 与 Compose Multiplatform Linux 链接解锁（`actions/setup-kotlin-native`）**：
  - 运行时编译上游 3 文件字节码覆盖层并通过 `javap -p -s` 校验 ABI，保持 `MINGW_X64` 完好（`P2pKit#614`），内置 Kotlin `2.5.0` `kotlin.disableSwiftPMImport=true` 与 Gradle `9.9.4` 兼容及多镜像 Maven Central 容灾。
  - 支持 Kotlin `2.5.0` + Compose Multiplatform `1.13.0` 零 JVM 原生 `macosArm64` 与 `iosArm64` `.framework` 接力构建（衔接 `ShintoKosei/xcode-linux-arm-action`），同时兼容 Kotlin `<= 2.4.21` 的 `macosX64`。
- **全场景打包、插件、安装包与最后一公里分发（`actions/package`）**：
  - 默认输出拆分薄版 `arm64`/`x64` `.dmg`（可选 `universal: "true"`），支持游戏引擎（Unity `StandaloneOSX` Mono、Godot 4、LÖVE）与 Electron `.app` 自动修复 `0o755` 权限并递归自底向上签名、音视频 `MH_BUNDLE` 插件（`.vst3`/`.clap`/`.component`）以及 JVM `jlink` + 原生 `JLI_Launch` 启动器。
  - 支持崩溃符号化 `.dSYM.zip` 提取（`extract-dsym: "true"`）、纯 Linux 构建标准 Apple Flat `.pkg` 安装包（`src/pkg_builder.py`）、纯 Linux 构建多切片 `.xcframework.zip` + SwiftPM 校验和（`src/xcframework_builder.py`）、自动生成 Homebrew Cask/Formula 与 Tauri v2 / NSH / Sparkle 2 热更新 `.app.tar.gz`（`src/dist_generators.py`）。
- **Windows PowerShell -> WSL2 工作站桥接与本地 CLI（`bin/macos-cross`、`bin/macos-cross.ps1`）**：
  - 提供免 UAC 安装脚本 `scripts/install.ps1` 与 `scripts/install.sh`、原生 `ext4` 持久化缓存、`macos-cross build` 自动 `ext4` 工作区缓存隔离、`macos-cross remote-test` 云端拉取真机测试证据、WSL `PATH` 净化与 `--dmg-out` 直出 Windows 磁盘。
- **三层姊妹仓智能指路与 6 路真实 `ubuntu-24.04` 集成 CI**：
  - 内置 `src/signpost.py` 智能指路与 `examples/build-and-test-on-idroid.yml` 示例，并配备覆盖 Rust `2024`、CMake `3.28` ObjC、Go `1.26` CGO、Kotlin `2.5.0` + Compose `1.13.0` + Gradle `9.9.4`（`< 22 MiB` `.dmg`）、嵌套 Electron `.app` + `codesign` 兼容层以及 Meson VST3 + `.dSYM.zip` + Flat `.pkg` + `.xcframework.zip` + Homebrew + 热更新包的 6 路实测 CI。
