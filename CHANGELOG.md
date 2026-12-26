# Changelog

All notable changes to `macos-cross-action` are documented in this file.

## [v0.1.0]

### English

Initial Apache-2.0 clean-room release of `macos-cross-action` — build, strip, sign, notarize, and package native macOS `.app` and compressed UDIF `.dmg` releases directly on Linux (`ubuntu-24.04`, `ubuntu-24.04-arm`) and Windows WSL2, with zero macOS runners and zero redistributed Apple binaries.

#### Added
- **Pure Node 24 ESM Action Harness (`runs.using: "node24"`)**: Zero npm dependencies with unconditional `dist/post.mjs` teardown scrubbing of temporary SDKs, staging directories, `.p12` certificates, `.p8` private keys, and password files.
- **Clean-Room Toolchain & SDK Provisioning (`actions/setup`)**:
  - Fail-closed `accept-apple-sdk-license` gate referencing the Apple Xcode and Apple SDKs Agreement.
  - Pure-Python Apple Software Update (`swscan.apple.com`) `xar`/`pbzx`/`cpio` ODC extractor staging `MacOSX.sdk`, `libclang_rt.osx.a`, and Swift macOS overlays on demand, plus `sdk-archive-url`, `local-sdk-path`, and `sdk-cache-dir` support for cross-job `actions/cache@v6` reuse.
  - LLVM 18 + LLD Mach-O wrappers (`macos-{arm64,x64}-clang{,++}`, `macos-ld64`, `macos-go-{arm64,x64}`), generated CMake toolchain files, Rust/Cargo/Bindgen exports, optional SwiftPM cross-SDK installation, pinned `rcodesign` 0.29.0 (SHA-256 verified), and pinned `libdmg-hfsplus`.
- **Kotlin/Native & Compose Multiplatform Linux Unlocker (`actions/setup-kotlin-native`)**:
  - Runtime 3-class upstream Kotlin overlay (`HostManager.kt`, `Apple.kt`, `ClangArgs.kt`) with `javap -p -s` ABI verification and `MINGW_X64` preservation (`P2pKit#614` metadata safety).
  - Supports Kotlin `2.5.0` + Compose Multiplatform `1.13.0` native `macosArm64` (and `iosArm64` `.framework` handoff to `ShintoKosei/xcode-linux-arm-action`), plus legacy `macosX64` on Kotlin `<= 2.4.21`.
  - Recursive `@responsefile` and `-filelist` `ld64_wrapper.py` + Gradle 8/9 compatible `--init-script`.
- **Universal `.app` / JVM `jlink` / Electron Packager & Verifier (`actions/package`, `src/verify_artifacts.py`)**:
  - Split thin `arm64`/`x64` `.dmg` releases by default (optional `universal: "true"` via `llvm-lipo-18`), pre-built `.app` bottom-up signing, JVM `jlink` runtime + native Mach-O C launcher, `1024x1024` PNG-to-`.icns` conversion, `rcodesign` signing & Apple Notary API stapling, and pure-Python Mach-O + UDIF `koly` v4 verification.
- **Local Windows (WSL2) & Linux CLI (`bin/macos-cross`)**:
  - Persistent native `ext4` caching (`~/.cache/macos-cross`) for 0-second repeat startup, automatic DrvFS `/mnt/*` protection, WSL `PATH` sanitization, `eval "$(./bin/macos-cross env)"`, and direct Windows drive `--dmg-out` export via `ext4` staging.
- **Reusable Workflow & 5-Lane Live `ubuntu-24.04` CI**:
  - Turnkey `.github/workflows/reusable-macos.yml` plus live integration verification across Rust, CMake Objective-C (`AppKit` + `Metal`), Go CGO, Kotlin `2.5.0` + Compose `1.13.0` (`< 22 MiB` `.dmg`), and nested Electron-style `.app` signing.

### 简体中文

`macos-cross-action` 首个 Apache-2.0 净室开源版本发布——直接在标准 Linux（`ubuntu-24.04`、`ubuntu-24.04-arm`）及 Windows WSL2 上完成原生 macOS `.app` 与压缩 UDIF `.dmg` 应用的交叉编译、符号剥离、签名、公证与打包，全程无需 macOS Runner 且零 Apple 专有文件再分发。

#### 新增特性
- **纯 Node 24 ESM 运行外壳（`runs.using: "node24"`）**：零 npm 依赖，配备无条件执行的 `dist/post.mjs` 清理钩子，Job 结束时自动擦除临时 SDK、工作目录、`.p12` 证书、`.p8` 私钥与密码临时文件。
- **净室工具链与 Apple SDK 按需装配（`actions/setup`）**：
  - 严格闭环 `accept-apple-sdk-license` 许可校验闸门。
  - 纯 Python 实现 Apple Software Update `xar`/`pbzx`/`cpio` 流式提取，支持 `sdk-archive-url`、`local-sdk-path` 与 `sdk-cache-dir`（跨 Job 共享 `actions/cache@v6` 缓存）。
  - 自动配置 LLVM 18 + LLD 包装脚本、CMake 工具链文件、Rust/Cargo/Bindgen、Go CGO、可选 SwiftPM、固定 SHA-256 校验的 `rcodesign` 0.29.0 与固定 Commit 构建的 `libdmg-hfsplus`。
- **Kotlin/Native 与 Compose Multiplatform Linux 链接解锁（`actions/setup-kotlin-native`）**：
  - 运行时编译上游 3 文件字节码覆盖层并通过 `javap -p -s` 校验 ABI，保持 `MINGW_X64` 完好（`P2pKit#614` 元数据安全）。
  - 支持 Kotlin `2.5.0` + Compose Multiplatform `1.13.0` 零 JVM 原生 `macosArm64` 与 `iosArm64` `.framework` 接力构建（衔接 `ShintoKosei/xcode-linux-arm-action`），同时兼容 Kotlin `<= 2.4.21` 的 `macosX64`。
- **多模式打包、自底向上签名与二进制校验（`actions/package`）**：
  - 默认输出拆分薄版 `arm64`/`x64` `.dmg`（可选 `universal: "true"`），支持预构建 Electron `.app` 深度签名、JVM `jlink` 精简运行时 + 原生 C 启动器、PNG 自动转 `.icns`、Apple Notary API 公证装订与纯 Python Mach-O / UDIF `koly` v4 校验。
- **Windows (WSL2) 与本地 Linux CLI（`bin/macos-cross`）**：
  - 原生 `ext4` 持久化缓存（二次 0 秒启动）、自动 DrvFS `/mnt/*` 防护、WSL `PATH` 净化、`eval "$(./bin/macos-cross env)"` 与 `--dmg-out` 直出 Windows 桌面。
- **可复用工作流与 5 路真实 `ubuntu-24.04` 集成 CI**：
  - 覆盖 Rust、CMake Objective-C、Go CGO、Kotlin 2.5.0 + Compose 1.13.0（`< 22 MiB` `.dmg`）与嵌套 Electron `.app` 实测验证。
