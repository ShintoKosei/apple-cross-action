# Changelog

All notable changes to `macos-cross-action` are documented in this file.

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
