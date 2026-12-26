# macos-cross-action

[![CI](https://github.com/ShintoKosei/macos-cross-action/actions/workflows/ci.yml/badge.svg)](https://github.com/ShintoKosei/macos-cross-action/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/ShintoKosei/macos-cross-action?display_name=tag)](https://github.com/ShintoKosei/macos-cross-action/releases)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
[![Platform](https://img.shields.io/badge/platform-ubuntu--24.04%20%7C%20WSL2-brightgreen.svg)](#在-windows-wsl2-与本地-linux-上直接构建)

[English](README.md) | **简体中文**

直接在标准 Linux GitHub Actions Runner（`ubuntu-24.04` 与 `ubuntu-24.04-arm`）或**本地 Windows (WSL2 Ubuntu 24.04) / Linux 开发机**上完成原生 **macOS** 应用（`.app` 与压缩 UDIF `.dmg`）的交叉编译、符号剥离、代码签名、公证与打包——**无需 macOS 硬件或 Runner**、**零 Apple 专有文件再分发**、**零 npm 依赖**。

> **真实项目实测**：[`ShintoKosei/Opuix`](https://github.com/ShintoKosei/Opuix) 在 `ubuntu-24.04` 上切换至 `macos-cross-action` 后，签名版 macOS `.dmg` 安装包体积从 **`67.41 MiB`** 骤降至 **`10.89 MiB`**，全程零 macOS Runner 消耗。
>
> **同样需要无 Mac 的 iOS `.ipa` / 无头 `xcodebuild`？** 搭配姊妹仓库 [**`ShintoKosei/xcode-linux-arm-action`**](https://github.com/ShintoKosei/xcode-linux-arm-action) 即可打通全链路（详见下方[双 Job KMP `iosArm64` `.framework` 接力流水线](#双-job-kmp-iosarm64-framework-接力流水线搭配-xcode-linux-arm-action)）。

---

## 十大生态支持矩阵

| # | 生态 / 框架 | macOS 目标架构 | Linux / WSL2 交叉编译工具链 | 打包与签名方式 |
| --- | --- | --- | --- | --- |
| 1 | **Rust**（`Cargo`、`Tauri v2`、`Native Shell (NSH)`、`GPUI`、`Dioxus`、`Slint`、`PyO3`、`napi-rs`） | `arm64`、`x86_64` | `CARGO_TARGET_*_LINKER`（`macos-{arm64,x64}-clang`）、`CC_*`、`BINDGEN_EXTRA_CLANG_ARGS_*` | 拆分薄版或 Universal `.app` + `.dmg`，`rcodesign` + Notary API |
| 2 | **Kotlin/Native 与 Compose Multiplatform** | `macosArm64`（Kotlin `2.5.0` / CMP `1.13.0`）、旧版 `macosX64`（`<= 2.4.21`）、`iosArm64` | `actions/setup-kotlin-native`（3 类字节码覆盖层 + `ld64_wrapper`） | 剥离后 `< 22 MiB` 零 JVM `.dmg` 或 `iosArm64` `.framework` 接力 |
| 3 | **JVM 桌面应用（`jlink`）** | `arm64`、`x86_64` | Temurin macOS JDK `jlink` + 轻量原生 Mach-O `JLI_Launch` C 启动器 | 自包含 `.app` + `.dmg`（运行库 `.dylib` 全部剥离并签名） |
| 4 | **Go**（`CGO_ENABLED=1`、`Wails`、`Fyne`） | `arm64`、`x86_64` | `macos-go-arm64` 与 `macos-go-x64`（内置 `-w` Mach-O DWARF 防护） | 拆分薄版或 Universal `.app` + `.dmg` |
| 5 | **C / C++ / Objective-C / CMake** | `arm64`、`x86_64` | `macos-{arm64,x64}-clang{,++}` 与 `$CMAKE_TOOLCHAIN_MACOS_{ARM64,X86_64}` | 原生 `.app` + `.dmg`（支持 `AppKit`、`Metal`、`@available`） |
| 6 | **Zig**（`zig build` / `AppKit` / `Metal`） | `arm64`、`x86_64` | `zig build -Dtarget=aarch64-macos` + `$ZIG_MACOS_SDK_ARGS` | 原生 `.app` + `.dmg` |
| 7 | **SwiftPM** | `arm64`、`x86_64` | `install-swift: "true"` + 官方匹配 Swift SDK（`$SWIFT_SDK_{ARM64,X86_64}`） | 原生 `.app` + `.dmg` |
| 8 | **.NET 8/9/10 与 Avalonia UI** | `osx-arm64`、`osx-x64` | `dotnet publish -c Release -r osx-arm64 --self-contained` | 原生 `.app` + `.dmg`（所有随包 `.dylib` 自底向上签名） |
| 9 | **Electron**（`electron-builder --mac --dir`） | `arm64`、`x86_64` | 预构建 `.app` 模式（`app-bundle:`） | 嵌套 Helper、`.framework`、`.dylib` 自底向上签名 + `.dmg` |
| 10 | **Bun 与 Deno**（`--compile` 单文件 Mach-O） | `arm64`、`x86_64` | `bun build --compile --target=bun-darwin-arm64` / `deno compile --target aarch64-apple-darwin` | 通过 `rcodesign` 重新签名打包为 `.app` + `.dmg` |

---

## 核心特性

- **Linux 原生完整工具链**：在 `ubuntu-24.04`（`x86_64`）和 `ubuntu-24.04-arm`（`aarch64`）上自动装配 LLVM 18（`clang-18`、`lld-18`、`llvm-strip-18`、`llvm-lipo-18`）、固定 SHA-256 校验的 `rcodesign` 0.29.0 以及固定 Commit 构建的 `libdmg-hfsplus`。
- **按需净室拉取 Apple SDK**：运行时直接从 Apple 官方 `swscan.apple.com` 目录按需提取 `CLTools_macOSNMOS_SDK` 与精选编译器运行库（用于 `@available` / `___isPlatformVersionAtLeast` 的 `libclang_rt.osx.a` 以及 `usr/lib/swift/macosx`），亦支持使用你自己的 `sdk-archive-url` 或 `local-sdk-path`。
- **开箱即用覆盖主流生态**：
  - **Rust**（Cargo、Tauri、GPUI、`cc` / `bindgen`）
  - **Go**（`CGO_ENABLED=1`、Wails、Fyne，内置 `macos-go-arm64` 与 `macos-go-x64` 包装命令）
  - **C / C++ / Objective-C**（自动生成 CMake Toolchain 文件与 Clang 包装脚本）
  - **SwiftPM**（`install-swift: "true"` 自动匹配官方 Swift Ubuntu 24.04 工具链并生成 macOS Swift SDK Bundle）
  - **Kotlin/Native 与 Compose Multiplatform**（`actions/setup-kotlin-native` 直接在 Linux `x86_64` 上编译链接零 JVM 的原生 `macosArm64` 桌面应用及 `iosArm64` `.framework`）
  - **JVM 桌面应用（`jlink`）**（自动裁剪 macOS JDK 运行时并编译轻量原生 Mach-O C 启动器）
  - **Electron / 预构建 `.app`**（自底向上签名所有嵌套 Helper、`.framework` 与 `.dylib`）
- **端到端签名、公证与打包**：通过 `rcodesign` 支持 Ad-hoc 或 Developer ID Application（`.p12` + Hardened Runtime）签名、通过 App Store Connect `.p8` 私钥提交 Apple Notary API 并装订票据（Staple）、自动将 `1024x1024` PNG 转换为多尺寸 `.icns`，并生成标准 UDIF `UDZO`（`koly` v4）`.dmg` 安装镜像。
- **可靠的 Job 后置清理**：纯 Node 24 ESM 入口（`runs.using: "node24"`，零 `node_modules`），注册无条件执行的 `post:` 钩子（`dist/post.mjs`），无论 Job 成功、失败还是被取消，都会彻底擦除临时 SDK 目录、工作目录、`.p12` 证书、`.p8` 私钥与密码临时文件。

---

## 架构总览

```text
ubuntu-24.04 / ubuntu-24.04-arm（Node 24 ESM 入口 -> Python 3.12 核心引擎）
  |
  +--> actions/setup
  |      1. 严格闭环 Apple SDK 许可闸门（必须显式 accept-apple-sdk-license: "true"）
  |      2. 直连 Apple swscan 提取（xar/pbzx/cpio）或加载 sdk-archive-url / local-sdk-path
  |      3. 安装 LLVM 18 + 校验固定 SHA-256 的 rcodesign 0.29.0 + 构建固定 SHA 的 libdmg-hfsplus
  |      4. 导出 SDKROOT、Clang/Go 包装器、Cargo/Bindgen 变量、CMake 工具链与可选 Swift SDK
  |
  +--> actions/setup-kotlin-native（可选，需 x86_64 Runner）
  |      1. 宿主机架构检查与 Kotlin/Compose macosX64 兼容性前置校验
  |      2. 运行时拉取上游 3 个 Kotlin 源码文件编译本地字节码覆盖层（HostManager/Apple/ClangArgs）
  |      3. 安装支持递归 @responsefile 的 ld64 包装器并生成 Gradle init script
  |
  +--> 用户项目构建步骤（cargo / cmake / go / swift / gradle / electron-builder）
  |
  +--> actions/package
  |      1. 组装 .app（原生拆分/Universal 二进制、预构建 .app 或 JVM jlink）
  |      2. 可选 llvm-strip-18 -x 符号剥离 + PNG 转 .icns + 生成 Info.plist / PkgInfo
  |      3. 自底向上 rcodesign 签名（adhoc 或 Developer ID .p12）+ 可选 Notary API 公证装订
  |      4. 生成压缩 UDIF UDZO .dmg（genisoimage + dmg build）
  |
  +--> dist/post.mjs（始终执行）
         无条件擦除临时 SDK、工作目录、.p12、.p8 与密码文件
```

---

## 合规与净室保障

1. **零 Apple / JetBrains 专有二进制再分发**：本仓库**不包含**任何 Apple SDK 头文件、`.pkg` 安装包、`.tbd` 存根、`.dylib` 动态库或修改后的 JetBrains 二进制 JAR。所有 SDK 与工具链文件均在 CI 运行时从上游官方源或用户自有存储动态获取与构建。
2. **强制显式许可确认（Fail-Closed）**：除非明确配置 `accept-apple-sdk-license: "true"`，确认你已阅读并接受 [Apple Xcode and Apple SDKs Agreement](https://www.apple.com/legal/sla/docs/xcode.pdf)，否则 `actions/setup` 与根 Action 会在发起任何网络请求前立即非零退出。
3. **单次 Job 临时驻留与强制擦除（`node24` `post:`）**：所有临时 SDK 目录、工作目录、解码后的 `.p12`、`.p8` 与临时密码文件均会写入 `$GITHUB_STATE` 与 Runner 临时清单。GitHub Actions 在 Job 结束时（包括失败或取消）都会自动执行 `dist/post.mjs`，彻底清理 Runner 上的临时 SDK 与签名凭据。

---

## Action 清单与接口说明

| 入口 | 用途 |
| --- | --- |
| `ShintoKosei/macos-cross-action@v1` | 一体化根 Action：串行执行 `setup` -> 可选 `build-command` -> 可选 `package` |
| `ShintoKosei/macos-cross-action/actions/setup@v1` | 装配 macOS SDK、LLVM 18、`rcodesign`、`dmg` 及各语言交叉编译环境 |
| `ShintoKosei/macos-cross-action/actions/setup-kotlin-native@v1` | 在 Linux `x86_64` 上解锁 Kotlin/Native macOS（及可选 iOS）编译与链接 |
| `ShintoKosei/macos-cross-action/actions/package@v1` | 打包 `.app`、剥离符号、自底向上签名、公证并构建 `.dmg` |
| `ShintoKosei/macos-cross-action/.github/workflows/reusable-macos.yml@v1` | 开箱即用的 `workflow_call` 可复用工作流（含构建产物上传） |

### `actions/setup` 输入与导出环境

| 输入 | 默认值 | 说明 |
| --- | --- | --- |
| `accept-apple-sdk-license` | `"false"` | **必填（`"true"`）**，确认接受 Apple Xcode & SDKs 许可协议 |
| `sdk-archive-url` | `""` | 可选，指向自有 `.tar.gz`/`.tar.xz`/`.tar.zst` SDK 压缩包（支持同时包含 `MacOSX*.sdk` 与 `iPhoneOS*.sdk`） |
| `sdk-archive-sha256` | `""` | 可选，`sdk-archive-url` 的 SHA-256 校验值 |
| `local-sdk-path` | `""` | 可选，Runner 本地已就绪的 `MacOSX*.sdk` 目录路径 |
| `sdk-major-version` | `""` | 可选，从 Apple Software Update 拉取时指定的 macOS SDK 主版本 |
| `deployment-target` | `"13.0"` | 设置 `MACOSX_DEPLOYMENT_TARGET` 与最低支持版本 |
| `install-swift` | `"false"` | 是否安装官方 Swift Ubuntu 24.04 工具链并生成 macOS Swift SDK Bundle |
| `swift-version` | `""` | 可选，显式指定 Swift 工具链版本（留空时自动匹配 SDK `.swiftinterface`） |
| `install-nsh` | `"false"` | 是否安装官方 [Native Shell (`nsh.dev`)](https://nsh.dev/) 至缓存目录 `NSH_INSTALL_DIR`（完整保留相邻 `runtime/`），将 `bin/nsh` 加入 `PATH`，并自动将 `MACOSX_DEPLOYMENT_TARGET` 提升至 `"14.0"` |
| `nsh-version` | `""` | 可选，`install-nsh: "true"` 时固定 Native Shell 版本号（或 `"nightly"`） |
| `install-codesign-shim` | `"true"` | 默认在 `PATH` 上安装由 `rcodesign` 与 `src.verify_artifacts` 驱动的 macOS `codesign` 兼容层（支持 `-f`、`-s`、`--entitlements`、`--options runtime`、`--timestamp`、`--verify --deep --strict`、`-d`） |
| `work-dir` | `""` | 自定义临时工作目录（结束时自动由 `post.mjs` 擦除） |
| `sdk-cache-dir` | `""` | 可选，配合 `actions/cache@v6` / `actions/cache/restore@v6` 在多 Job 间共享已装配的 `MacOSX.sdk`、`clt-runtime`、`rcodesign` 与 `dmg` 缓存目录（仍强制执行 `accept-apple-sdk-license` 许可校验） |

**导出的环境变量与 `PATH` 命令**：
- 核心 SDK：`SDKROOT`、`MACOSX_SDKROOT`、`MACOSX_DEPLOYMENT_TARGET`（检测到 `install-nsh: "true"` 或 `nsh.json` 时自动提升至 `"14.0"` 并导出 `MACOS_CROSS_NSH_DETECTED="true"`）、`APPLE_CLANG_RT_OSX`、`APPLE_SWIFT_LIB_DIR`、`APPLE_CXX_INCLUDE_DIR`（若压缩包内含 iOS SDK，同时导出 `IPHONEOS_SDKROOT` / `IPHONESIMULATOR_SDKROOT`）
- `PATH` 工具与包装器：`macos-arm64-clang`、`macos-arm64-clang++`、`macos-x64-clang`、`macos-x64-clang++`、`macos-ld64`、`macos-go-arm64`、`macos-go-x64`、`rcodesign`、`codesign`（`install-codesign-shim: "true"`）、`dmg`，以及 `nsh`（`NSH_INSTALL_DIR`，`install-nsh: "true"`）
- CMake 工具链文件：`CMAKE_TOOLCHAIN_MACOS_ARM64`、`CMAKE_TOOLCHAIN_MACOS_X86_64`
- Rust / Cargo / Bindgen：`CARGO_TARGET_AARCH64_APPLE_DARWIN_LINKER`、`CARGO_TARGET_X86_64_APPLE_DARWIN_LINKER`、`CARGO_TARGET_*_RUSTFLAGS`、`CC_*`、`CXX_*`、`CFLAGS_*`、`OBJCFLAGS_*`、`BINDGEN_EXTRA_CLANG_ARGS_*`
- Zig 与 Python（`PyO3` / `maturin`）：`ZIG_MACOS_SDK_ARGS`、`PYO3_CROSS_MACOS_SDKROOT`、`ARCHFLAGS_MACOS_ARM64`、`ARCHFLAGS_MACOS_X86_64`
- Swift（启用 `install-swift: "true"` 时）：`SWIFT_SDK_ARM64`、`SWIFT_SDK_X86_64`

### `actions/setup-kotlin-native` 输入与注意事项

| 输入 | 默认值 | 说明 |
| --- | --- | --- |
| `kotlin-version` | `"2.5.0"` | 目标 Kotlin 版本（内置 `2.2.21`、`2.4.10`、`2.4.20`、`2.4.21`、`2.5.0` 固定 Commit，更新的 `2.5.x` 自动按 tag 适配） |
| `compose-version` | `""` | 可选，Compose Multiplatform 版本（用于前置 `macosX64` 兼容性校验） |
| `targets` | `"macos_arm64"` | 逗号分隔目标列表（`macos_arm64`、Kotlin `<= 2.4.21` 下的 `macos_x64`、`ios_arm64`、`ios_simulator_arm64`） |
| `konan-data-dir` | `""` | 自定义 `KONAN_DATA_DIR` 路径 |
| `sdk-path` / `ios-sdk-path` / `ios-simulator-sdk-path` | `""` | 显式 SDK 路径（默认自动继承 `actions/setup` 导出的环境变量） |

**导出变量与输出**：`KMP_MACOS_INIT_GRADLE`（`init-script`）、`KMP_MACOS_GRADLE_ARGS`（`gradle-args`）、`KONAN_DATA_DIR`（`konan-dir`）、`overlay-repo`。

> **重要兼容性提示**：
> - **宿主机架构限制**：必须在 `ubuntu-24.04`（`x86_64`）上运行，因为 JetBrains 仅发布 `kotlin-native-prebuilt-linux-x86_64`。
> - **`macosX64` 废弃守卫**：JetBrains 已在 Kotlin `2.5.0` 中移除 `MACOS_X64`，并在 Compose Multiplatform `1.11.0` 起停止发布 `macosx64` 制品。在 Kotlin `>= 2.5.0` 或 Compose `>= 1.11.0` 时请求 `macos_x64` 会立即报错提示；如需发布 Intel macOS 版本，请使用 Kotlin `<= 2.4.21`（且 Compose `< 1.11.0` 或纯 Kotlin/Native）。
> - **跨平台元数据交集安全（`P2pKit#614`）**：补丁仅向 `KonanTarget.LINUX_X64` 注入 Apple 目标，绝不修改 `MINGW_X64`，确保 KGP 的宿主机目标交集推导不被破坏。

---

## 为什么默认推荐使用拆分架构的薄版 `.dmg` 而非 Universal 胖二进制

当同时提供 `arm64-binary` 与 `x64-binary` 时，`actions/package` 默认（`universal: "false"`）分别生成 `<App>-macos-arm64.dmg` 与 `<App>-macos-x64.dmg`：

1. **下载体积减半、节省 CDN 带宽**：Apple Silicon 用户只下载 `arm64` 指令，Intel 用户只下载 `x86_64` 指令，避免每次发布都携带 50% 永远不会被执行的死代码。
2. **更低的磁盘与内存占用**：更小的可执行镜像可显著降低解压时间、磁盘占用以及冷启动时的页缓存压力。
3. **顺应 Apple Silicon 主流趋势与生态演进**：当前 macOS 装机量已以 Apple Silicon 为绝对主力，Intel Mac 处于逐步退场阶段（Kotlin `2.5.0` 与 Compose Multiplatform `1.11+` 已率先移除 `macosX64`）。
4. **更快的 CI 签名与公证速度**：代码目录 SHA-256 哈希计算量与 Apple Notary API 上传体积减少一半。

如果你的分发渠道明确要求单一通用包，只需设置 `universal: "true"` 即可自动通过 `llvm-lipo-18 -create` 合并为 Universal 二进制。

---

## 各生态直接可用 Workflow 示例

### 1. Rust（Cargo / Tauri / GPUI）

```yaml
name: Release macOS (Rust)

on:
  push:
    tags: ["v*"]

jobs:
  build-macos:
    runs-on: ubuntu-24.04
    steps:
      - uses: actions/checkout@v7

      - uses: ShintoKosei/macos-cross-action/actions/setup@v1
        with:
          accept-apple-sdk-license: "true"
          deployment-target: "13.0"

      - name: 编译 arm64 与 x86_64 macOS 产物
        run: |
          rustup target add aarch64-apple-darwin x86_64-apple-darwin
          cargo build --release --target aarch64-apple-darwin
          cargo build --release --target x86_64-apple-darwin

      - uses: ShintoKosei/macos-cross-action/actions/package@v1
        with:
          app-name: "MyRustApp"
          bundle-id: "com.example.myrustapp"
          version: "${{ github.ref_name }}"
          arm64-binary: "target/aarch64-apple-darwin/release/my-rust-app"
          x64-binary: "target/x86_64-apple-darwin/release/my-rust-app"
          icon-path: "assets/icon-1024.png"
          codesign-identity: "Developer ID Application"
          p12-base64: ${{ secrets.MACOS_P12_BASE64 }}
          p12-password: ${{ secrets.MACOS_P12_PASSWORD }}
          notarize: "true"
          app-store-connect-key-id: ${{ secrets.ASC_KEY_ID }}
          app-store-connect-issuer-id: ${{ secrets.ASC_ISSUER_ID }}
          app-store-connect-private-key: ${{ secrets.ASC_PRIVATE_KEY }}

      - uses: actions/upload-artifact@v7
        with:
          name: macos-rust-dmgs
          path: dist-macos/*.dmg
```

### 2. Go（`CGO_ENABLED=1` / Wails / Fyne）

```yaml
name: Release macOS (Go CGO)

on:
  workflow_dispatch:

jobs:
  build-macos:
    runs-on: ubuntu-24.04
    steps:
      - uses: actions/checkout@v7

      - uses: actions/setup-go@v7
        with:
          go-version: "1.23"

      - uses: ShintoKosei/macos-cross-action/actions/setup@v1
        with:
          accept-apple-sdk-license: "true"

      - name: 启用 CGO 交叉编译 Go macOS 二进制
        run: |
          mkdir -p build
          macos-go-arm64 build -trimpath -ldflags="-s -w" -o build/myapp-arm64 .
          macos-go-x64   build -trimpath -ldflags="-s -w" -o build/myapp-x64   .

      - uses: ShintoKosei/macos-cross-action/actions/package@v1
        with:
          app-name: "MyGoApp"
          bundle-id: "com.example.mygoapp"
          arm64-binary: "build/myapp-arm64"
          x64-binary: "build/myapp-x64"
          codesign-identity: "adhoc"
```

### 3. C / C++ / Objective-C（CMake）

```yaml
name: Release macOS (CMake)

on:
  workflow_dispatch:

jobs:
  build-macos:
    runs-on: ubuntu-24.04
    steps:
      - uses: actions/checkout@v7

      - uses: ShintoKosei/macos-cross-action/actions/setup@v1
        with:
          accept-apple-sdk-license: "true"
          deployment-target: "13.0"

      - name: 使用自动生成的 CMake 工具链文件编译
        run: |
          cmake -S . -B build-arm64 -DCMAKE_TOOLCHAIN_FILE="$CMAKE_TOOLCHAIN_MACOS_ARM64" -DCMAKE_BUILD_TYPE=Release
          cmake --build build-arm64 --parallel
          cmake -S . -B build-x64 -DCMAKE_TOOLCHAIN_FILE="$CMAKE_TOOLCHAIN_MACOS_X86_64" -DCMAKE_BUILD_TYPE=Release
          cmake --build build-x64 --parallel

      - uses: ShintoKosei/macos-cross-action/actions/package@v1
        with:
          app-name: "MyNativeApp"
          bundle-id: "com.example.mynativeapp"
          arm64-binary: "build-arm64/MyNativeApp"
          x64-binary: "build-x64/MyNativeApp"
```

### 4. SwiftPM（`install-swift: "true"`）

```yaml
name: Release macOS (SwiftPM)

on:
  workflow_dispatch:

jobs:
  build-macos:
    runs-on: ubuntu-24.04
    steps:
      - uses: actions/checkout@v7

      - uses: ShintoKosei/macos-cross-action/actions/setup@v1
        with:
          accept-apple-sdk-license: "true"
          install-swift: "true"

      - name: 交叉编译 SwiftPM macOS arm64 应用
        run: |
          swift build -c release --swift-sdk "$SWIFT_SDK_ARM64"

      - uses: ShintoKosei/macos-cross-action/actions/package@v1
        with:
          app-name: "MySwiftApp"
          bundle-id: "com.example.myswiftapp"
          arm64-binary: ".build/arm64-apple-macosx/release/MySwiftApp"
```

### 5. Kotlin/Native 与 Compose Multiplatform

#### 现代原生 `macosArm64`（Kotlin `2.5.0` + Compose Multiplatform `1.13.0`，零 JVM，`< 22 MiB` DMG）

```yaml
name: Release macOS (Compose Multiplatform Native)

on:
  workflow_dispatch:

jobs:
  build-macos:
    runs-on: ubuntu-24.04 # JetBrains 仅发布 linux-x86_64 预编译工具链
    steps:
      - uses: actions/checkout@v7

      - uses: actions/setup-java@v6
        with:
          distribution: "temurin"
          java-version: "21"

      - uses: gradle/actions/setup-gradle@v6
        with:
          gradle-version: "9.3.1"

      - uses: ShintoKosei/macos-cross-action/actions/setup@v1
        with:
          accept-apple-sdk-license: "true"

      - uses: ShintoKosei/macos-cross-action/actions/setup-kotlin-native@v1
        with:
          kotlin-version: "2.5.0"
          compose-version: "1.13.0"
          targets: "macos_arm64"

      - name: 编译并链接原生 macOS arm64 Compose 可执行文件
        run: |
          gradle --init-script "$KMP_MACOS_INIT_GRADLE" --no-daemon :linkReleaseExecutableMacosArm64

      - uses: ShintoKosei/macos-cross-action/actions/package@v1
        with:
          app-name: "MyComposeApp"
          bundle-id: "com.example.mycomposeapp"
          arm64-binary: "build/bin/macosArm64/releaseExecutable/MyComposeApp.kexe"
          strip-symbols: "true"
          codesign-identity: "adhoc"
```

#### 兼容旧版 Intel `macosX64`（Kotlin `<= 2.4.21`）

如仍需发布 Intel `macosX64` 产物，请将 Kotlin 固定至 `2.4.21`（且 Compose Multiplatform `< 1.11.0` 或不使用 Compose）：

```yaml
      - uses: ShintoKosei/macos-cross-action/actions/setup-kotlin-native@v1
        with:
          kotlin-version: "2.4.21"
          targets: "macos_arm64,macos_x64"
```

### 6. JVM 桌面应用（`jlink` 精简运行时 + 原生 Mach-O 启动器）

```yaml
name: Release macOS (JVM jlink)

on:
  workflow_dispatch:

jobs:
  build-macos:
    runs-on: ubuntu-24.04
    steps:
      - uses: actions/checkout@v7

      - uses: actions/setup-java@v6
        with:
          distribution: "temurin"
          java-version: "21"

      - name: 构建应用依赖 JAR
        run: ./gradlew installDist

      - uses: ShintoKosei/macos-cross-action/actions/setup@v1
        with:
          accept-apple-sdk-license: "true"

      - uses: ShintoKosei/macos-cross-action/actions/package@v1
        with:
          app-name: "MyJvmDesktopApp"
          bundle-id: "com.example.myjvmapp"
          jvm-jars-dir: "build/install/app/lib"
          main-class: "com.example.MainKt"
          jdk-version: "21"
          jdk-modules: "java.base,java.desktop,java.logging,java.net.http,jdk.unsupported"
          jvm-options: "-Xmx512m -Xdock:name=MyJvmDesktopApp"
          jvm-arch: "arm64"
          icon-path: "assets/icon-1024.png"
          codesign-identity: "adhoc"
```

### 7. Electron `.app` 深度签名、公证与 DMG 打包

```yaml
name: Release macOS (Electron)

on:
  workflow_dispatch:

jobs:
  build-macos:
    runs-on: ubuntu-24.04
    steps:
      - uses: actions/checkout@v7

      - uses: actions/setup-node@v7
        with:
          node-version: "24"

      - name: 在 Linux 上生成未签名 macOS arm64 Electron .app
        run: |
          npm ci
          npx electron-builder --mac --arm64 --dir

      - uses: ShintoKosei/macos-cross-action/actions/setup@v1
        with:
          accept-apple-sdk-license: "true"

      - uses: ShintoKosei/macos-cross-action/actions/package@v1
        with:
          app-name: "MyElectronApp"
          bundle-id: "com.example.myelectronapp"
          app-bundle: "dist/mac-arm64/MyElectronApp.app"
          entitlements-path: "build/entitlements.mac.plist"
          codesign-identity: "Developer ID Application"
          p12-base64: ${{ secrets.MACOS_P12_BASE64 }}
          p12-password: ${{ secrets.MACOS_P12_PASSWORD }}
          notarize: "true"
          app-store-connect-key-id: ${{ secrets.ASC_KEY_ID }}
          app-store-connect-issuer-id: ${{ secrets.ASC_ISSUER_ID }}
          app-store-connect-private-key: ${{ secrets.ASC_PRIVATE_KEY }}
```

### 8. Native Shell（`nsh.dev` — TSX 与 Rust / `nshm`）

`macos-cross-action` 原生一等支持 [Native Shell (`nsh.dev`)](https://nsh.dev/)：
- 设置 `install-nsh: "true"` 即可将官方 `nsh` 完整安装至缓存目录 `NSH_INSTALL_DIR`（保留与 `bin/nsh` 相邻的 `runtime/` 运行时目录）。
- 当启用 `install-nsh: "true"` 或仓库根目录存在 `nsh.json` 时，自动将 `MACOSX_DEPLOYMENT_TARGET` 与 `LSMinimumSystemVersion` 提升至 **`14.0`**（满足 `longbridge/nsh` 中 AppKit `NSView` DisplayLink 对 macOS 14+ 的最低要求，同时保留更高的显式版本号）。
- 默认安装的 `codesign` 兼容层可在 Linux 上无缝承接 `nsh package --target macos --sign -` 及其签名后的 `codesign --verify --deep --strict` 校验！

#### 纯 TSX Native Shell 应用（`nsh build` + `nsh package`）

```yaml
name: Release macOS (Native Shell TSX)

on:
  workflow_dispatch:

jobs:
  build-nsh-tsx:
    runs-on: ubuntu-24.04
    steps:
      - uses: actions/checkout@v7

      - uses: ShintoKosei/macos-cross-action/actions/setup@v1
        with:
          accept-apple-sdk-license: "true"
          install-nsh: "true"

      - name: 通过内置 codesign 兼容层构建并签名 Native Shell macOS .app
        run: |
          nsh build --target macos
          nsh package --target macos --sign -

      - uses: ShintoKosei/macos-cross-action/actions/package@v1
        with:
          app-name: "MyNshApp"
          bundle-id: "com.example.mynshapp"
          app-bundle: "dist/MyNshApp.app"
          codesign-identity: "adhoc"

      - uses: actions/upload-artifact@v7
        with:
          name: nsh-macos-dmg
          path: dist-macos/*.dmg
```

#### 自定义 Rust / `nshm` Native Shell 应用（`arm64` 与 `x86_64`）

```yaml
name: Release macOS (Native Shell Rust / nshm)

on:
  workflow_dispatch:

jobs:
  build-nsh-rust:
    runs-on: ubuntu-24.04
    steps:
      - uses: actions/checkout@v7

      - uses: ShintoKosei/macos-cross-action/actions/setup@v1
        with:
          accept-apple-sdk-license: "true"
          install-nsh: "true"
          # 自动将 MACOSX_DEPLOYMENT_TARGET 提升至 14.0 以满足 NSH DisplayLink 要求

      - name: 交叉编译 Rust nshm 双架构 macOS 二进制
        run: |
          rustup target add aarch64-apple-darwin x86_64-apple-darwin
          cargo build --release --target aarch64-apple-darwin
          cargo build --release --target x86_64-apple-darwin

      - uses: ShintoKosei/macos-cross-action/actions/package@v1
        with:
          app-name: "MyNshRustApp"
          bundle-id: "com.example.mynshrustapp"
          arm64-binary: "target/aarch64-apple-darwin/release/my-nsh-app"
          x64-binary: "target/x86_64-apple-darwin/release/my-nsh-app"
          codesign-identity: "adhoc"
```

### 9. Zig（`zig build` / AppKit / Metal）

```yaml
name: Release macOS (Zig)

on:
  workflow_dispatch:

jobs:
  build-zig:
    runs-on: ubuntu-24.04
    steps:
      - uses: actions/checkout@v7

      - name: 安装 Zig 0.14
        run: |
          curl -fsSL https://ziglang.org/download/0.14.0/zig-linux-x86_64-0.14.0.tar.xz | tar -xJ -C /tmp
          echo "/tmp/zig-linux-x86_64-0.14.0" >> "$GITHUB_PATH"

      - uses: ShintoKosei/macos-cross-action/actions/setup@v1
        with:
          accept-apple-sdk-license: "true"

      - name: 链接 Apple SDK 交叉编译 Zig macOS arm64 应用
        run: |
          zig build -Doptimize=ReleaseSafe -Dtarget=aarch64-macos \
            --sysroot "$SDKROOT" \
            -Dmacos-sdk-args="$ZIG_MACOS_SDK_ARGS"
          # 单文件编译示例：
          # zig build-exe src/main.zig -target aarch64-macos -O ReleaseSafe $ZIG_MACOS_SDK_ARGS -framework AppKit -framework Metal

      - uses: ShintoKosei/macos-cross-action/actions/package@v1
        with:
          app-name: "MyZigApp"
          bundle-id: "com.example.myzigapp"
          arm64-binary: "zig-out/bin/my-zig-app"
          codesign-identity: "adhoc"
```

### 10. .NET 8/9/10 与 Avalonia UI（`osx-arm64` / `osx-x64`）

```yaml
name: Release macOS (.NET / Avalonia UI)

on:
  workflow_dispatch:

jobs:
  build-avalonia:
    runs-on: ubuntu-24.04
    steps:
      - uses: actions/checkout@v7

      - name: 安装 .NET 9 SDK
        run: |
          curl -fsSL https://dot.net/v1/dotnet-install.sh | bash -s -- --channel 9.0
          echo "$HOME/.dotnet" >> "$GITHUB_PATH"

      - uses: ShintoKosei/macos-cross-action/actions/setup@v1
        with:
          accept-apple-sdk-license: "true"

      - name: 发布独立运行版 macOS arm64 Avalonia 应用
        run: |
          dotnet publish src/MyAvaloniaApp/MyAvaloniaApp.csproj \
            -c Release \
            -r osx-arm64 \
            --self-contained true \
            -p:PublishSingleFile=false \
            -o publish-osx-arm64

      - uses: ShintoKosei/macos-cross-action/actions/package@v1
        with:
          app-name: "MyAvaloniaApp"
          bundle-id: "com.example.myavaloniaapp"
          arm64-binary: "publish-osx-arm64/MyAvaloniaApp"
          resources-dir: "publish-osx-arm64"
          codesign-identity: "adhoc"

      - uses: actions/upload-artifact@v7
        with:
          name: avalonia-macos-dmg
          path: dist-macos/*.dmg
```

### 11. JS/TS 原生扩展（`napi-rs`）与单文件可执行程序（`Bun` / `Deno`）

```yaml
name: Release macOS (napi-rs / Bun / Deno)

on:
  workflow_dispatch:

jobs:
  build-js-native:
    runs-on: ubuntu-24.04
    steps:
      - uses: actions/checkout@v7

      - uses: actions/setup-node@v7
        with:
          node-version: "24"

      - uses: ShintoKosei/macos-cross-action/actions/setup@v1
        with:
          accept-apple-sdk-license: "true"

      - name: 交叉编译 napi-rs macOS arm64 原生扩展（.darwin-arm64.node）
        run: |
          rustup target add aarch64-apple-darwin
          npm ci
          npx napi build --platform --release --target aarch64-apple-darwin

      - name: 使用 Bun 或 Deno 生成独立 macOS arm64 Mach-O 可执行文件
        run: |
          # Bun 单文件 Mach-O 可执行程序：
          curl -fsSL https://bun.sh/install | bash
          "$HOME/.bun/bin/bun" build ./src/index.ts --compile --target=bun-darwin-arm64 --outfile build/my-bun-app

          # Deno 单文件 Mach-O 可执行程序：
          # curl -fsSL https://deno.land/install.sh | sh
          # "$HOME/.deno/bin/deno" compile --allow-all --target aarch64-apple-darwin --output build/my-deno-app src/main.ts

      - uses: ShintoKosei/macos-cross-action/actions/package@v1
        with:
          app-name: "MyBunApp"
          bundle-id: "com.example.mybunapp"
          arm64-binary: "build/my-bun-app"
          strip-symbols: "false" # 保留 Bun/Deno 尾部附加的 JS 载荷
          codesign-identity: "adhoc"
```

### 12. Python Rust/C Wheel（`PyO3` / `maturin`）与 Rust UI（`Dioxus` / `Slint`）

```yaml
name: Release macOS Wheels (PyO3 / maturin)

on:
  workflow_dispatch:

jobs:
  build-pyo3-wheel:
    runs-on: ubuntu-24.04
    steps:
      - uses: actions/checkout@v7

      - uses: actions/setup-python@v7
        with:
          python-version: "3.12"

      - uses: ShintoKosei/macos-cross-action/actions/setup@v1
        with:
          accept-apple-sdk-license: "true"

      - name: 使用 maturin 交叉构建 macOS arm64 Python Wheel
        env:
          ARCHFLAGS: ${{ env.ARCHFLAGS_MACOS_ARM64 }}
        run: |
          rustup target add aarch64-apple-darwin
          python3 -m pip install maturin
          maturin build --release --target aarch64-apple-darwin --compatibility macosx

      - uses: actions/upload-artifact@v7
        with:
          name: macos-arm64-wheels
          path: target/wheels/*.whl
```

> **Dioxus 与 Slint 桌面应用**：[`Dioxus`](https://dioxuslabs.com/)（WebKit/Wry）与 [`Slint`](https://slint.dev/)（FemtoVG / Skia / Software 渲染器）均属于标准 Rust Cargo 工程。直接沿用上方 [Rust 示例](#1-rustcargo--tauri--gpui) 执行 `cargo build --release --target aarch64-apple-darwin` 并将产物交给 `actions/package` 即可——`CARGO_TARGET_*_LINKER`、`CC_*`、`OBJCFLAGS_*` 与 `BINDGEN_EXTRA_CLANG_ARGS_*` 已自动为底层 Objective-C/AppKit/Metal 依赖就绪。

### 13. 可复用工作流（`reusable-macos.yml`）

```yaml
name: Release via Reusable Workflow

on:
  push:
    tags: ["v*"]

jobs:
  macos-release:
    uses: ShintoKosei/macos-cross-action/.github/workflows/reusable-macos.yml@v1
    with:
      accept-apple-sdk-license: true
      build-command: |
        rustup target add aarch64-apple-darwin x86_64-apple-darwin
        cargo build --release --target aarch64-apple-darwin
        cargo build --release --target x86_64-apple-darwin
      app-name: "MyApp"
      bundle-id: "com.example.myapp"
      version: "1.0.0"
      arm64-binary: "target/aarch64-apple-darwin/release/myapp"
      x64-binary: "target/x86_64-apple-darwin/release/myapp"
      codesign-identity: "Developer ID Application"
      notarize: true
      app-store-connect-key-id: ${{ vars.ASC_KEY_ID }}
      app-store-connect-issuer-id: ${{ vars.ASC_ISSUER_ID }}
    secrets:
      p12_base64: ${{ secrets.MACOS_P12_BASE64 }}
      p12_password: ${{ secrets.MACOS_P12_PASSWORD }}
      app_store_connect_private_key: ${{ secrets.ASC_PRIVATE_KEY }}
```

---

## 在 Windows (WSL2) 与本地 Linux 上直接构建

除了 GitHub Actions，你还可以使用内置的 `bin/macos-cross` 命令行工具，直接在 **Windows 10/11 的 WSL2（Ubuntu 24.04）** 或原生 **Ubuntu 24.04 Linux** 开发机上完成本地交叉编译与 `.app`/`.dmg` 打包。

- **原生 `ext4` 持久化缓存（二次启动 0 秒就绪）**：在 GitHub Actions 之外，`bin/macos-cross setup` 会将 Apple SDK、LLVM 包装器、`rcodesign`、`dmg` 及可选 Kotlin/Native 覆盖层持久化缓存在 Linux 原生 `ext4` 的 `~/.cache/macos-cross/` 目录下，重复执行无需重新下载或编译（仅临时签名凭据 `.p12`/`.p8` 会被立即清理）。
- **内置 WSL2 专项保护**：
  - **自动 DrvFS / 9p 路径防护**：若缓存目录位于 `/mnt/[a-z]/...`，工具会输出清晰告警并自动回落到原生 `ext4` 的 `~/.cache/macos-cross`（传入 `--strict-cache-dir` 则直接报错），彻底避免 Windows NTFS 大小写不敏感与 Apple `.framework/Versions/Current` 符号链接损坏问题。
  - **WSL `PATH` 自动净化**：自动过滤 `/mnt/[a-z]/...` 下的 Windows `.exe` 路径（包括包含空格和 `(x86)` 括号的目录，如 `cmake.exe`、`java.exe`），确保始终调用原生 Linux 工具链。
  - **直出 Windows 桌面 `.dmg`**：当 `--output-dir` 或 `--dmg-out` 指向 Windows 磁盘（例如 `/mnt/c/Users/<you>/Desktop/MyApp-arm64.dmg`）时，中间 `.app` 组装、`rcodesign` 签名与 `genisoimage` `/Applications` 符号链接打包均自动在 Linux `ext4` 临时目录中完成，构建完成后再将最终 `.dmg` 拷贝至 Windows 磁盘。

### 第一步：在 Ubuntu 24.04（WSL2 或本地 Linux）完成首次初始化

```bash
git clone https://github.com/ShintoKosei/macos-cross-action.git ~/macos-cross-action
cd ~/macos-cross-action

# 首次初始化（持久化缓存至原生 ext4 目录 ~/.cache/macos-cross）：
./bin/macos-cross setup --accept-apple-sdk-license

# 如需本地编译 Kotlin/Native 或 Compose Multiplatform，追加 --kotlin-native：
./bin/macos-cross setup --accept-apple-sdk-license --kotlin-native \
  --kotlin-version 2.5.0 --compose-version 1.13.0 --targets macos_arm64
```

后续再次执行 `./bin/macos-cross setup --accept-apple-sdk-license` 会直接复用 `~/.cache/macos-cross/state.json`，实现 **0 秒冷启动**（如需强制刷新可附加 `--force`）。

### 第二步：在当前 Shell 中注入交叉编译环境

```bash
# 加载 C/C++/ObjC、Rust、Go、SwiftPM 环境：
eval "$(~/macos-cross-action/bin/macos-cross env)"

# 同时导出 KONAN_DATA_DIR、KMP_MACOS_INIT_GRADLE 与 KMP_MACOS_GRADLE_ARGS：
eval "$(~/macos-cross-action/bin/macos-cross env --kotlin-native)"
```

### WSL2 源码与构建缓存最佳实践

你的源码既可以放在 WSL2 原生目录（`~/projects/myapp`），也可以继续保留在 Windows 磁盘（`/mnt/c/projects/myapp` 或 `/mnt/a/projects/myapp`）。若源码位于 `/mnt/*`，建议将高 I/O 构建产物和缓存目录显式指向 WSL2 原生 `ext4`（`~/.cache/...`），以获得满速 Linux 编译体验并保证 `.framework/Versions/Current` 符号链接完好：

```bash
export CARGO_TARGET_DIR="$HOME/.cache/cargo-macos-target"
export GRADLE_USER_HOME="$HOME/.cache/gradle"
```

### 本地编译与打包直接可用示例（成品直出 Windows 桌面）

#### 1. Rust（本地 WSL2 / Linux）

```bash
eval "$(~/macos-cross-action/bin/macos-cross env)"
export CARGO_TARGET_DIR="$HOME/.cache/cargo-macos-target"

rustup target add aarch64-apple-darwin x86_64-apple-darwin
cargo build --release --target aarch64-apple-darwin
cargo build --release --target x86_64-apple-darwin

~/macos-cross-action/bin/macos-cross package \
  --app-name "MyRustApp" \
  --bundle-id "com.example.myrustapp" \
  --version "1.0.0" \
  --arm64-binary "$CARGO_TARGET_DIR/aarch64-apple-darwin/release/my-rust-app" \
  --dmg-out "/mnt/c/Users/<you>/Desktop/MyRustApp-macos-arm64.dmg"
```

#### 2. Go（`CGO_ENABLED=1`，本地 WSL2 / Linux）

```bash
eval "$(~/macos-cross-action/bin/macos-cross env)"
mkdir -p "$HOME/.cache/go-macos-build"

macos-go-arm64 build -trimpath -ldflags="-s -w" -o "$HOME/.cache/go-macos-build/myapp-arm64" .
macos-go-x64   build -trimpath -ldflags="-s -w" -o "$HOME/.cache/go-macos-build/myapp-x64"   .

~/macos-cross-action/bin/macos-cross package \
  --app-name "MyGoApp" \
  --bundle-id "com.example.mygoapp" \
  --version "1.0.0" \
  --arm64-binary "$HOME/.cache/go-macos-build/myapp-arm64" \
  --dmg-out "/mnt/c/Users/<you>/Desktop/MyGoApp-macos-arm64.dmg"
```

#### 3. C / C++ / Objective-C（CMake，本地 WSL2 / Linux）

```bash
eval "$(~/macos-cross-action/bin/macos-cross env)"
BUILD_DIR="$HOME/.cache/cmake-macos-arm64"

cmake -S . -B "$BUILD_DIR" \
  -DCMAKE_TOOLCHAIN_FILE="$CMAKE_TOOLCHAIN_MACOS_ARM64" \
  -DCMAKE_BUILD_TYPE=Release
cmake --build "$BUILD_DIR" --parallel

~/macos-cross-action/bin/macos-cross package \
  --app-name "MyNativeApp" \
  --bundle-id "com.example.mynativeapp" \
  --version "1.0.0" \
  --arm64-binary "$BUILD_DIR/MyNativeApp" \
  --dmg-out "/mnt/c/Users/<you>/Desktop/MyNativeApp-macos-arm64.dmg"
```

#### 4. Kotlin / Compose Multiplatform `macosArm64`（本地 WSL2 / Linux）

```bash
eval "$(~/macos-cross-action/bin/macos-cross env --kotlin-native)"
export GRADLE_USER_HOME="$HOME/.cache/gradle"

# 若项目源码位于 /mnt/*，将 Gradle buildDir 指向原生 ext4 目录：
gradle --init-script "$KMP_MACOS_INIT_GRADLE" \
  -PbuildDir="$HOME/.cache/kmp-compose-build" \
  --no-daemon \
  :linkReleaseExecutableMacosArm64

~/macos-cross-action/bin/macos-cross package \
  --app-name "MyComposeApp" \
  --bundle-id "com.example.mycomposeapp" \
  --version "1.0.0" \
  --arm64-binary "$HOME/.cache/kmp-compose-build/bin/macosArm64/releaseExecutable/MyComposeApp.kexe" \
  --dmg-out "/mnt/c/Users/<you>/Desktop/MyComposeApp-macos-arm64.dmg"
```

---

## 双 Job KMP `iosArm64` `.framework` 接力流水线（搭配 `xcode-linux-arm-action`）

在 ARM64 用户态兼容层内直接运行 JVM/Gradle 编译 Kotlin/Native 会受限于 Linux Neoverse 处理器缺少 Apple Silicon `MAP_JIT` APRR 寄存器。将其拆分为**两个纯 Linux Job** 即可实现全程零 Mac Runner 高速交付 iOS `.ipa`：

1. **Job 1（`ubuntu-24.04` `x86_64`）**：调用 `ShintoKosei/macos-cross-action`（`actions/setup` + `actions/setup-kotlin-native`，`targets: "ios_arm64"`），在原生 Linux JVM 上满速编译并链接 KMP / Compose Multiplatform `iosArm64` `.framework`，随后上传为制品。
2. **Job 2（`ubuntu-24.04-arm` `aarch64`）**：下载 `.framework` 制品，调用 `ShintoKosei/xcode-linux-arm-action` 在 `iDroid` 内执行无头 `xcodebuild` 构建 `iosApp.xcodeproj`，并由 Linux 侧 `rcodesign` 完成 `.ipa` 签名打包。

```yaml
name: KMP + Compose iOS IPA (Zero macOS Runners)

on:
  workflow_dispatch:

jobs:
  build-kmp-framework:
    name: 在 Linux x86_64 编译 iosArm64 Framework
    runs-on: ubuntu-24.04
    steps:
      - uses: actions/checkout@v7

      - uses: actions/setup-java@v6
        with:
          distribution: "temurin"
          java-version: "21"

      - uses: gradle/actions/setup-gradle@v6
        with:
          gradle-version: "9.3.1"

      - uses: ShintoKosei/macos-cross-action/actions/setup@v1
        with:
          accept-apple-sdk-license: "true"
          sdk-archive-url: ${{ secrets.APPLE_SDKS_ARCHIVE_URL }}
          sdk-archive-sha256: ${{ secrets.APPLE_SDKS_ARCHIVE_SHA256 }}

      - uses: ShintoKosei/macos-cross-action/actions/setup-kotlin-native@v1
        with:
          kotlin-version: "2.5.0"
          compose-version: "1.13.0"
          targets: "ios_arm64"

      - name: 编译 KMP iosArm64 Release Framework
        run: |
          gradle --init-script "$KMP_MACOS_INIT_GRADLE" --no-daemon :shared:linkReleaseFrameworkIosArm64

      - uses: actions/upload-artifact@v7
        with:
          name: kmp-ios-framework
          path: shared/build/bin/iosArm64/releaseFramework/shared.framework

  package-ios-ipa:
    name: 在 Linux ARM64 构建并签名 iOS IPA
    runs-on: ubuntu-24.04-arm
    needs: build-kmp-framework
    steps:
      - uses: actions/checkout@v7

      - uses: actions/download-artifact@v8
        with:
          name: kmp-ios-framework
          path: iosApp/Frameworks/shared.framework

      - uses: ShintoKosei/xcode-linux-arm-action@v1
        with:
          accept-apple-license: "true"
          toolchain-mode: "url"
          xcode-archive-url: ${{ secrets.XCODE_ARCHIVE_URL }}
          xcode-archive-sha256: ${{ secrets.XCODE_ARCHIVE_SHA256 }}
          command: |
            xcodebuild -project iosApp/iosApp.xcodeproj \
              -scheme iosApp \
              -sdk iphoneos \
              -configuration Release \
              -derivedDataPath build/DerivedData \
              -skipMacroValidation \
              -skipPackagePluginValidation \
              CODE_SIGNING_ALLOWED=NO \
              CODE_SIGNING_REQUIRED=NO \
              CODE_SIGN_IDENTITY="" \
              build
          app-path: "build/DerivedData/Build/Products/Release-iphoneos/iosApp.app"
          ipa-output-path: "dist-ios/iosApp.ipa"
          signer: "rcodesign"
          p12-base64: ${{ secrets.IOS_P12_BASE64 }}
          p12-password: ${{ secrets.IOS_P12_PASSWORD }}
          mobileprovision-base64: ${{ secrets.IOS_MOBILEPROVISION_BASE64 }}

      - uses: actions/upload-artifact@v7
        with:
          name: ios-ipa
          path: dist-ios/iosApp.ipa
```

---

## 开源许可、第三方工具声明与合规说明

- **本仓库许可**：基于 [Apache License 2.0](LICENSE) 开源，详见 [NOTICE](NOTICE)。
- **运行时按需获取或构建的第三方工具**：
  - [`rcodesign`（`indygreg/apple-platform-rs`）](https://github.com/indygreg/apple-platform-rs) — Mozilla Public License 2.0（MPL-2.0），按固定版本 `apple-codesign/0.29.0` 下载并做 SHA-256 校验。
  - [`libdmg-hfsplus`（`fanquake/libdmg-hfsplus`）](https://github.com/fanquake/libdmg-hfsplus) — 在 Runner 上按固定 Commit 现场编译，用于生成 UDIF `UDZO` `.dmg`。
  - **LLVM / Clang / LLD 18** — Apache-2.0 with LLVM Exception，来自 Ubuntu 24.04 官方 APT 源。
  - **JetBrains Kotlin 编译器源码** — Apache-2.0；运行时按固定 Commit 拉取 `HostManager.kt`、`Apple.kt` 与 `ClangArgs.kt` 在本地即时编译为临时覆盖层仓库。
- **Apple Xcode 与 SDKs 许可协议说明**：
  - 使用者需自行确认其 CI 用途符合 [Apple Xcode and Apple SDKs Agreement](https://www.apple.com/legal/sla/docs/xcode.pdf) 及 Apple Developer Program 相关条款。
  - 本项目不托管、镜像或再分发任何 Apple 专有文件；所有 SDK 仅在用户显式启用 `accept-apple-sdk-license: "true"` 后于当次 Job 按需提取，并在 Job 结束时自动擦除。
