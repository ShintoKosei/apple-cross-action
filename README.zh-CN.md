# apple-cross-action

**在免费 Linux、WSL2 与 Windows PowerShell 上，零 Mac、零 Xcode 一站式交叉编译、签名与打包原生 macOS 与 iOS 应用**

[English](README.md) · **简体中文**

在免费的 `ubuntu-24.04` / `ubuntu-24.04-arm` Runner 或本地 Windows PowerShell / WSL2 与 Linux 工作站上，**同时零密钥直出原生 macOS**（`.app`、`.dmg`、Flat `.pkg`、`.xcframework`、`.dSYM`）**与原生 iOS**（`.ipa`、`.tipa`，基于 Apple 公开免密 CLT 现场约 6 秒合成 `iPhoneOS.sdk` + 官方 `libclang_rt.ios.a`，**零 Xcode、零 R2 私有桶、零秘钥、零 macOS 硬件**）——**零苹果文件再分发**、**零 npm 依赖**（纯 `node24` 入口 + `post:` 强制擦除 SDK 与密钥）。生产实证：[`ShintoKosei/Opuix`](https://github.com/ShintoKosei/Opuix) 迁移至本方案在 `ubuntu-24.04` 构建，签名原生 macOS `.dmg` 体积从 **`67.41 MiB`** 降至 **`10.89 MiB`** 且 macOS Runner 消耗归零。姊妹仓 [`ShintoKosei/xcode-linux-arm-action`](https://github.com/ShintoKosei/xcode-linux-arm-action) 负责**同样零密钥的无头真 iOS 27.2.1 / macOS 启动截屏验收**（`actions/boot-and-test@v1`、`actions/test-binary@v1`），以及纯 SwiftUI / Storyboard / CocoaPods `.xcodeproj` 的无头 `xcodebuild`。

[![CI](https://img.shields.io/github/actions/workflow/status/ShintoKosei/apple-cross-action/ci.yml?branch=main&logo=githubactions&logoColor=white&label=CI)](https://github.com/ShintoKosei/apple-cross-action/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/ShintoKosei/apple-cross-action?display_name=tag&logo=github&logoColor=white&label=Release)](https://github.com/ShintoKosei/apple-cross-action/releases)
[![License: Apache-2.0](https://img.shields.io/badge/License-Apache--2.0-2563EB?logo=apache&logoColor=white)](LICENSE)
[![Platform](https://img.shields.io/badge/Platform-ubuntu--24.04%20%7C%20WSL2%20%7C%20PowerShell-E95420?logo=ubuntu&logoColor=white)](#快速上手)
[![Targets](https://img.shields.io/badge/Targets-macOS%20(.dmg%2F.pkg)%20%7C%20iOS%20(.ipa%2F.tipa)-111827?logo=apple&logoColor=white)](#支持目标与产物)

> 原名 **`ShintoKosei/macos-cross-action`** —— 保留永久 Git/Web `301` 重定向，同时兼容 `apple-cross` 与 `macos-cross` 双 CLI。

---

## 支持目标与产物

![macOS](https://img.shields.io/badge/macOS-arm64%20%26%20x86__64%20(.app%2F.dmg%2F.pkg)-111827?logo=apple&logoColor=white)
![iOS](https://img.shields.io/badge/iOS-16--27%2B%20arm64%20(.ipa%2F.tipa)-111827?logo=apple&logoColor=white)
![小程序与 WebView](https://img.shields.io/badge/小程序%20%26%20WebView-H5%20%7C%20FinClip%20%7C%20uni--app-0F766E?logo=safari&logoColor=white)
![Ubuntu](https://img.shields.io/badge/Ubuntu-24.04%20x86__64%20%26%20ARM64-E95420?logo=ubuntu&logoColor=white)
![Windows WSL2](https://img.shields.io/badge/Windows-WSL2%20%2F%20PowerShell-0078D4?logo=windows&logoColor=white)

### 姊妹仓分工

| 场景需求 | 推荐仓库 | 许可证 |
| --- | --- | --- |
| 零密钥 **macOS** 交叉编译与打包（`.app`、`.dmg`、Flat `.pkg`、`.xcframework`、`.dSYM`、Homebrew Cask、苹果公证） | [**`ShintoKosei/apple-cross-action`**](https://github.com/ShintoKosei/apple-cross-action)（本仓） | `Apache-2.0` |
| 零 Xcode / 零密钥 **iOS** 交叉编译与 `.ipa` / `.tipa` 签名直出（纯 SwiftUI `.xcodeproj`、KMP/Compose、Rust/`nsh`、Go CGO、C/C++/ObjC、Zig） | [**`ShintoKosei/apple-cross-action`**](https://github.com/ShintoKosei/apple-cross-action)（本仓） | `Apache-2.0` |
| 零密钥无头真 **iOS 27.2.1 / macOS** 启动截屏验收与五端 E2E（`actions/boot-and-test@v1`、`actions/test-binary@v1`） | [**`ShintoKosei/xcode-linux-arm-action`**](https://github.com/ShintoKosei/xcode-linux-arm-action) | `GPL-3.0-only` |
| Storyboard/XIB / CoreData / Metal / CocoaPods `.xcodeproj` / Flutter / Unity / RN 的无头 `xcodebuild` | [**`ShintoKosei/xcode-linux-arm-action`**](https://github.com/ShintoKosei/xcode-linux-arm-action) | `GPL-3.0-only` |

---

## 快速上手

### 1. macOS `.dmg`（Rust -> `ubuntu-24.04`）

```yaml
jobs:
  build-macos:
    runs-on: ubuntu-24.04
    steps:
      - uses: actions/checkout@v7
      - uses: dtolnay/rust-toolchain@stable
        with: { targets: aarch64-apple-darwin }
      - uses: ShintoKosei/apple-cross-action/actions/setup@v1
        with: { accept-apple-sdk-license: "true" }
      - run: cargo build --release --target aarch64-apple-darwin
      - uses: ShintoKosei/apple-cross-action/actions/package@v1
        with:
          app-name: MyApp
          bundle-id: com.example.myapp
          arm64-binary: target/aarch64-apple-darwin/release/my-app
```

### 2. 零 Xcode / 零密钥 iOS `.ipa`（`ubuntu-24.04` -> 可选接二仓无头 iOS 27.2.1 截屏验收）

```yaml
jobs:
  build-ios:
    runs-on: ubuntu-24.04
    steps:
      - uses: actions/checkout@v7
      - uses: ShintoKosei/apple-cross-action/actions/setup@v1
        with: { accept-apple-sdk-license: "true", enable-ios: "true" }
      - run: ios-arm64-clang++ -std=c++20 -fobjc-arc main.mm -framework UIKit -framework Metal -o build/MyApp
      - uses: ShintoKosei/apple-cross-action/actions/package-ipa@v1
        with:
          app-name: MyApp
          bundle-id: com.example.myapp
          arm64-binary: build/MyApp
          scene-delegate-class: AppSceneDelegate   # iOS 27+ UIScene 生命周期必填
          package-format: both   # 同时产出已签名 .ipa + .tipa 并自动运行 actions/verify
      # 可选：零密钥接入二仓起无头真 iOS 27.2.1 启动截屏验收（ubuntu-24.04-arm）：
      # - uses: ShintoKosei/xcode-linux-arm-action/actions/boot-and-test@v1
      #   with:
      #     app-path: dist-ios/MyApp.app
      #     screenshot-path: artifacts/ios-launch.png
```

### 3. 零密钥纯 SwiftUI `.xcodeproj` -> iOS `.ipa` 与 macOS `.dmg`

```yaml
jobs:
  build-swiftui:
    runs-on: ubuntu-24.04
    steps:
      - uses: actions/checkout@v7
      - uses: ShintoKosei/apple-cross-action/actions/setup@v1
        with: { accept-apple-sdk-license: "true", enable-ios: "true", install-swift: "true" }
      - uses: ShintoKosei/apple-cross-action/actions/build-xcodeproj@v1
        with:
          project-path: MyApp.xcodeproj
          platform: ios          # 或 "macos" 直出签名 .dmg
          create-tipa: "true"
```

---

## 生态指南与参数速查

<details><summary><b>十大生态支持矩阵与 Action 入口总览</b></summary>

| 生态与框架 | 目标架构 | Linux / WSL2 自动提供的工具链 | 产物形态 |
| --- | --- | --- | --- |
| **Rust**（`Cargo`、`Tauri v2`、`NSH`、`GPUI`、`Dioxus`、`Slint`、`PyO3`、`napi-rs`） | `arm64`, `x86_64`, `aarch64-apple-ios` | `CARGO_TARGET_*_LINKER`、`ios-arm64-clang`、`CC_*`、`BINDGEN_EXTRA_CLANG_ARGS_*`、`codesign` 垫片 | `.app`、`.dmg`、`.pkg`、`.dSYM`、`.ipa`、`.tipa` |
| **Kotlin/Native 与 Compose Multiplatform**（`Kotlin 2.5.0` / `CMP 1.13.0` / `Gradle 9.9.4`） | `macosArm64`、旧版 `macosX64`（`<= 2.4.21`）、`iosArm64` | `actions/setup-kotlin-native`（仅解锁 `LINUX_X64` + `ld64_wrapper`）+ `ios-arm64-clang` | `< 22 MiB` 零 JVM `.dmg`、`.framework`、`.ipa`、`.tipa` |
| **JVM 桌面应用（`jlink`）**（`JDK 21` / `25`） | `arm64`, `x86_64` | 裁剪版 Temurin macOS JDK + 原生 Mach-O `JLI_Launch` C 启动器 | 独立 `.app` + `.dmg` |
| **Go**（`Go 1.26+`、`CGO_ENABLED=1`、`GOOS=ios`、`Wails`、`Fyne`） | `arm64`, `x86_64`, `ios/arm64` | `macos-go-arm64` / `macos-go-x64` / `ios-go-arm64`（自动 `-ldflags=-w` 保证 `__LINKEDIT` 末尾段） | 拆分架构或 Universal `.dmg`、`.ipa`、`.tipa` |
| **C / C++ / Objective-C**（`CMake 3.28`、`Meson`、`brew-deps`） | `arm64`, `x86_64`, `iosArm64` | LLVM `21 -> 18` 高版本优先包装（`ios-arm64-clang++`）、`$CMAKE_TOOLCHAIN_IOS_ARM64`、`$MESON_CROSS_IOS_ARM64`、GHCR 瓶装依赖 | `.app`、`.dmg`、`.pkg`、`.xcframework`、`.ipa`、`.tipa` |
| **Zig、SwiftPM 与纯 SwiftUI `.xcodeproj`** | `arm64`, `x86_64`, `aarch64-ios` | `$ZIG_*_SDK_ARGS`、`install-swift: "true"`（`ios-arm64-swiftc`）、`actions/build-xcodeproj@v1`、纯 Python `.xcassets`/`.xcstrings` | `.app`、`.dmg`、`.ipa`、`.tipa`、`.xcframework` |
| **游戏引擎与音视频插件**（`Unity`、`Godot 4`、`LÖVE`、`SDL2`、`VST3`、`CLAP`、`AU`、`OBS`） | `arm64`, `x86_64`, `iosArm64`（`Godot 4` / `SDL2`） | `bundle-type: "plugin"`（`MH_BUNDLE`/`MH_DYLIB`）、`ios-arm64-clang++`、自动 `0755` 修复与自底向上深签 | `.vst3`/`.plugin`/`.app` + `.pkg`/`.dmg`、`.ipa`、`.tipa` |
| **.NET 8/9/10 &amp; Avalonia、Electron、Bun / Deno** | `arm64`, `x86_64` | 预构建 `.app`（`app-bundle:`）或单文件 Mach-O 经 `rcodesign` 重签打包 | 签名 `.app` + `.dmg` + `.app.tar.gz` |

| 入口 | 用途 |
| --- | --- |
| `ShintoKosei/apple-cross-action@v1` | 一体化入口：`setup` -> 可选 `build-command` -> 可选 `package` |
| `ShintoKosei/apple-cross-action/actions/setup@v1` | 提取 Apple CLT SDK（默认 `latest-universal`、`sdk-v2/` 命名空间缓存）、可选零 Xcode `enable-ios: "true"`（合成 `iPhoneOS.sdk` / `iPhoneSimulator.sdk`）、LLVM `21 -> 18`、`rcodesign 0.29.0`、`dmg`、`codesign` 垫片、`nsh`、`brew-deps`（原生支持 `ubuntu-24.04` 与 `ubuntu-24.04-arm`） |
| `ShintoKosei/apple-cross-action/actions/setup-kotlin-native@v1` | 解锁 Linux `x86_64` Kotlin/Native 链接（不改 `MINGW_X64` 避免 `P2pKit#614` 元数据缺失） |
| `ShintoKosei/apple-cross-action/actions/package@v1` | 产出 `.app`、`.dmg`、Flat `.pkg`、`.xcframework`、`.dSYM`、Homebrew Cask/Formula、热更新包，默认执行 `check-linkage` 与 Entitlements 校验 |
| `ShintoKosei/apple-cross-action/actions/package-ipa@v1` | 零 Xcode iOS `.app` -> `.ipa` / `.tipa` 组装、`.icns`->`AppIcon.png`、`PrivacyInfo.xcprivacy`、自底向上 `rcodesign` 签名与 POSIX ZIP 权限封装 |
| `ShintoKosei/apple-cross-action/actions/build-xcodeproj@v1` | 零密钥纯 SwiftUI `.xcodeproj` / `.xcworkspace` / `Package.swift` 直编引擎（`.xcassets` / `.xcstrings` / iOS `.ipa`/`.tipa` / macOS `.dmg`） |
| `ShintoKosei/apple-cross-action/actions/verify@v1` | 免 SDK 零依赖二进制审计（`__LINKEDIT`、`CS_SuperBlob`、`@rpath` 闭包、Entitlements、`.ipa`/`.tipa`/`.dmg`/`.pkg`/`.xcframework`，支持 `ubuntu-24.04` 与 `ubuntu-24.04-arm`） |
| `ShintoKosei/apple-cross-action/.github/workflows/reusable-macos.yml@v1` | 开箱即用 `workflow_call` 复用流水线（含制品上传） |

</details>

<details><summary><b>零 Xcode 纯 Linux iOS 交叉编译与 .ipa / .tipa 直出（KMP / Rust / Go CGO / C++ / Zig）</b></summary>

设置 `enable-ios: "true"` 即可从 Apple 公开免登录 CLT 的 `MacOSX.sdk`（`System/iOSSupport`）与官方 `libclang_rt.ios.a` / `libclang_rt.iossim.a` 现场约 6 秒合成 `iPhoneOS.sdk` 与 `iPhoneSimulator.sdk`——**零 Xcode、零 R2 私有桶、零密钥、零 macOS Runner**。可搭配 `ShintoKosei/xcode-linux-arm-action/actions/boot-and-test@v1` 起零密钥无头 iOS 27.2.1 截屏验收：

```yaml
- uses: ShintoKosei/apple-cross-action/actions/setup@v1
  with: { accept-apple-sdk-license: "true", enable-ios: "true" }
- run: |
    # C/C++/ObjC/ObjC++: ios-arm64-clang++ -std=c++20 -fobjc-arc ...（或 -DCMAKE_TOOLCHAIN_FILE="$CMAKE_TOOLCHAIN_IOS_ARM64"）
    # Go 1.26+ CGO:      ios-go-arm64 build -o build/MyApp ./...
    # Rust:              cargo build --release --target aarch64-apple-ios
    # Zig:               zig build $ZIG_IOS_SDK_ARGS -Dtarget=aarch64-ios
    ios-arm64-clang++ -std=c++20 -fobjc-arc main.mm -framework UIKit -framework Metal -o build/MyApp
- uses: ShintoKosei/apple-cross-action/actions/package-ipa@v1
  with:
    app-name: MyApp
    bundle-id: com.example.myapp
    arm64-binary: build/MyApp
    icon-path: assets/AppIcon.icns
    package-format: both   # 同时生成 .ipa + .tipa 并自动运行 actions/verify 深度校验
```

</details>

<details><summary><b>小程序与 Hybrid WebView 一键直出（`actions/package-miniapp@v1`：H5 / FinClip / uni-app）</b></summary>

将前端 `dist/`（Taro H5 / uni-app H5 / Vite / Vue / React）、微信小程序（用户自备 `FinClip` `FinApplet.xcframework`）或 DCloud `uni-app` 离线 `App-iOS-SDK` 在零 Xcode Linux 上一键打包为已签名 **iOS `.ipa` / `.tipa`**、可选 **macOS `.dmg`** 及 **AltStore / SideStore 订阅源 JSON**（默认自带 `AppleCrossSceneDelegate`，原生兼容 iOS 16–27.2.1+）：

```yaml
# 1. 零 ObjC 纯前端 H5/WebView -> 双端 iOS .ipa/.tipa + macOS .dmg + SideStore/AltStore 源 JSON
- uses: ShintoKosei/apple-cross-action/actions/package-miniapp@v1
  with:
    engine: webview
    app-name: MyWebApp
    bundle-id: com.example.mywebapp
    www-dir: dist
    create-tipa: "true"
    build-macos-dmg: "true"
    altstore-source-out: dist-miniapp/altstore-source.json
    download-url: https://github.com/org/repo/releases/download/v1.0.0/MyWebApp-arm64.ipa
```

```yaml
# 2. FinClip（自备 FinApplet.xcframework）或 uni-app 离线 App-iOS-SDK -> 零排队直出 .ipa
- uses: ShintoKosei/apple-cross-action/actions/package-miniapp@v1
  with:
    engine: uniapp                   # 或：finclip（配合 sdk-path / finclip-sdk-key / applet-id）
    app-name: MyUniApp
    bundle-id: com.example.myuniapp
    uni-sdk-dir: /tmp/App-iOS-SDK
    www-dir: unpackage/resources/__UNI__DEMO/www
    dcloud-appkey: ${{ secrets.DCLOUD_APPKEY }}
```

| 特性 | 说明 |
| --- | --- |
| **国内 SDK 兼容（`.xcframework` / 胖 `.a`）** | 支持 `ios-arm64-clang -ObjC -xcframework Foo.xcframework`；自动切片 `0xcafebabe` 胖静态库（`libWeChatSDK.a`、`AlipaySDK`），动态库自动剥离 `Headers/`，静态 `.framework` 内嵌 `.bundle` 自动提取至 `.app` 根目录 |
| **国内镜像配置（`mirror-profile: "cn"`）** | 自动优先 Google GCS / 阿里云 Maven Central 与清华 TUNA / 中科大 USTC Homebrew Bottle 镜像 |
| **HTTP `Range` 断点续传** | 支持 `206` 断点续传与跨域重定向自动剥离 `Authorization` 头 |

</details>

<details><summary><b>Rust（edition 2024）、Native Shell（nsh.dev — TSX 与 Rust/nshm）及 Tauri v2 / GPUI</b></summary>

默认开启 `install-codesign-shim: "true"`，在 `PATH` 提供基于 `rcodesign` 的 `codesign` 兼容垫片（完整支持 `-f`、`-s`、`--entitlements`、`--options runtime`、`--verify --deep --strict`）；开启 `install-nsh: "true"` 或检测到 `nsh.json` 时自动将 `MACOSX_DEPLOYMENT_TARGET` 与 `min-macos-version` 提升至 `"14.0"`（满足 `AppKit` `NSView` DisplayLink 要求）。

```yaml
- uses: actions/checkout@v7
- uses: dtolnay/rust-toolchain@stable
  with: { targets: "aarch64-apple-darwin,x86_64-apple-darwin" }
- uses: ShintoKosei/apple-cross-action/actions/setup@v1
  with:
    accept-apple-sdk-license: "true"
    install-nsh: "true" # 可选：安装官方 nsh CLI 并完整保留同级 runtime/
- run: |
    cargo build --release --target aarch64-apple-darwin
    cargo build --release --target x86_64-apple-darwin
    # 纯 TSX NSH 应用：nsh build --release && nsh package --target macos --sign -
- uses: ShintoKosei/apple-cross-action/actions/package@v1
  with:
    app-name: MyRustApp
    bundle-id: com.example.myrustapp
    arm64-binary: target/aarch64-apple-darwin/release/my-app
    x64-binary: target/x86_64-apple-darwin/release/my-app
```

</details>

<details><summary><b>Kotlin/Native 与 Compose Multiplatform（Kotlin 2.5.0 + CMP 1.13.0 + Gradle 9.9.4）</b></summary>

需运行在 `ubuntu-24.04`（`x86_64`）。Kotlin `2.5.0` 与 CMP `1.11.0+` 已移除 `macosX64`（请求时会立即报错提示；如需旧版 Intel macOS 请锁定 Kotlin `<= 2.4.21`）。开箱即用 macOS 工作流见 [`examples/kmp-compose-macos.yml`](examples/kmp-compose-macos.yml)，完整双 Job KMP iOS `.framework` -> `.ipa` 接力见 [`xcode-linux-arm-action/examples/kmp-compose-ios-relay.yml`](https://github.com/ShintoKosei/xcode-linux-arm-action/blob/main/examples/kmp-compose-ios-relay.yml)，编译并送第二仓真系统无头单测见 [`examples/build-and-test-on-idroid.yml`](examples/build-and-test-on-idroid.yml)。

> 自 `v1.0.1+` 起，仅传 `--init-script "$KMP_MACOS_INIT_GRADLE"`（无需额外 `-P` 参数）同样完全等效：初始化脚本会在 `gradle.beforeSettings` 中将默认交叉编译属性注入 `settings.gradle.startParameter.projectProperties`，完整兼容 Gradle 8/9 的 `providers.gradleProperty(...)` 读取。

```yaml
- uses: actions/checkout@v7
- uses: actions/setup-java@v6
  with: { distribution: temurin, java-version: "21" }
- uses: gradle/actions/setup-gradle@v6
  with: { gradle-version: "9.9.4" }
- uses: ShintoKosei/apple-cross-action/actions/setup@v1
  with: { accept-apple-sdk-license: "true" }
- uses: ShintoKosei/apple-cross-action/actions/setup-kotlin-native@v1
  with:
    kotlin-version: "2.5.0"
    compose-version: "1.13.0"
    targets: "macos_arm64"
# v1.0.1+ 中直接单独传 `--init-script "$KMP_MACOS_INIT_GRADLE"`（无需额外 -P）同样完全支持。
- run: ./gradlew $KMP_MACOS_GRADLE_ARGS --no-daemon :linkReleaseExecutableMacosArm64
- uses: ShintoKosei/apple-cross-action/actions/package@v1
  with:
    app-name: MyComposeApp
    bundle-id: com.example.composeapp
    arm64-binary: build/bin/macosArm64/releaseExecutable/MyComposeApp.kexe
```

**零 Xcode KMP `iosArm64` `.framework` + 轻量 Objective-C `main.m` 宿主壳 -> `.ipa`：**

```yaml
- uses: ShintoKosei/apple-cross-action/actions/setup@v1
  with: { accept-apple-sdk-license: "true", enable-ios: "true" }
- uses: ShintoKosei/apple-cross-action/actions/setup-kotlin-native@v1
  with: { kotlin-version: "2.5.0", compose-version: "1.13.0", targets: "ios_arm64" }
- run: |
    ./gradlew $KMP_MACOS_GRADLE_ARGS --no-daemon :shared:linkReleaseFrameworkIosArm64
    ios-arm64-clang -fobjc-arc iosApp/main.m -F shared/build/bin/iosArm64/releaseFramework \
      -framework Shared -framework UIKit -Wl,-rpath,@executable_path/Frameworks -o build/MyKmpIosApp
- uses: ShintoKosei/apple-cross-action/actions/package-ipa@v1
  with:
    app-name: MyKmpIosApp
    bundle-id: com.example.kmpios
    arm64-binary: build/MyKmpIosApp
    frameworks-dir: shared/build/bin/iosArm64/releaseFramework/Shared.framework
    package-format: both
```

</details>

<details><summary><b>JVM 桌面应用（jlink 精简运行时 + 原生 Mach-O 启动器）</b></summary>

自动交叉 `jlink` 固定版 Temurin macOS JDK（`21` 或 `25`），裁剪运行时 `.dylib`、软链 `libjli.dylib` 并编译轻量原生 Mach-O `JLI_Launch` C 启动器后自底向上签名。

```yaml
- uses: actions/checkout@v7
- uses: actions/setup-java@v6
  with: { distribution: temurin, java-version: "25" }
- uses: ShintoKosei/apple-cross-action/actions/setup@v1
  with: { accept-apple-sdk-license: "true" }
- run: ./gradlew shadowJar
- uses: ShintoKosei/apple-cross-action/actions/package@v1
  with:
    app-name: MyJvmApp
    bundle-id: com.example.jvmapp
    jvm-jars-dir: build/libs
    main-class: com.example.MainKt
    jdk-version: "25"
    jvm-arch: "arm64"
```

</details>

<details><summary><b>Go（Go 1.26+ CGO_ENABLED=1 / Wails / Fyne）</b></summary>

`macos-go-arm64` 与 `macos-go-x64` 自动配置 `GOOS=darwin`、`CGO_ENABLED=1`、Mach-O 版 `strip`/`dsymutil` 拦截与 `-ldflags=-w`，确保产出二进制可直接通过 `rcodesign` 签名。

```yaml
- uses: actions/checkout@v7
- uses: actions/setup-go@v7
  with: { go-version: "1.26.x", cache: false }
- uses: ShintoKosei/apple-cross-action/actions/setup@v1
  with: { accept-apple-sdk-license: "true" }
- run: |
    macos-go-arm64 build -o dist/app-arm64 .
    macos-go-x64 build -o dist/app-x64 .
- uses: ShintoKosei/apple-cross-action/actions/package@v1
  with:
    app-name: MyGoApp
    bundle-id: com.example.goapp
    arm64-binary: dist/app-arm64
    x64-binary: dist/app-x64
```

</details>

<details><summary><b>C / C++ / Objective-C（CMake 3.28 &amp; Meson）与预编译 Homebrew 依赖直挂（brew-deps）</b></summary>

通过 `brew-deps` 直接从 GHCR 拉取校验过的公开 macOS Homebrew Bottle 预编译依赖，自动重写 `.pc` 路径与 Mach-O install name，无需在 CI 中从源码编译第三方 C 库。

```yaml
- uses: actions/checkout@v7
- uses: ShintoKosei/apple-cross-action/actions/setup@v1
  with:
    accept-apple-sdk-license: "true"
    brew-deps: "sdl3,zstd,freetype"
- run: |
    # CMake 3.28+：
    cmake -S . -B build-arm64 -DCMAKE_TOOLCHAIN_FILE="$CMAKE_TOOLCHAIN_MACOS_ARM64" -DCMAKE_BUILD_TYPE=Release
    cmake --build build-arm64 --parallel
    # 或 Meson：
    meson setup build-meson --cross-file "$MESON_CROSS_MACOS_ARM64" --buildtype=release
    meson compile -C build-meson
- uses: ShintoKosei/apple-cross-action/actions/package@v1
  with:
    app-name: NativeApp
    bundle-id: com.example.nativeapp
    arm64-binary: build-arm64/NativeApp
```

</details>

<details><summary><b>Zig（zig build + AppKit / Metal）与 SwiftPM（install-swift）</b></summary>

```yaml
- uses: actions/checkout@v7
- uses: ShintoKosei/apple-cross-action/actions/setup@v1
  with:
    accept-apple-sdk-license: "true"
    install-swift: "true" # 仅使用 SwiftPM 时开启
- run: |
    # Zig：
    zig build -Dtarget=aarch64-macos.<ver> -Doptimize=ReleaseFast -- $ZIG_MACOS_SDK_ARGS
    # 或 SwiftPM：
    swift build -c release --swift-sdk "$SWIFT_SDK_ARM64"
- uses: ShintoKosei/apple-cross-action/actions/package@v1
  with:
    app-name: MyNativeApp
    bundle-id: com.example.mynativeapp
    arm64-binary: zig-out/bin/my-app
```

</details>

<details><summary><b>游戏引擎（Unity / Godot 4 / LÖVE）与音视频插件（.vst3 / .clap / .component / OBS .plugin）</b></summary>

音视频/OBS 插件使用 `bundle-type: "plugin"`（支持 `MH_BUNDLE` / `MH_DYLIB`）；Unity（`StandaloneOSX`）、Godot 4、LÖVE 导出的 `.app` 直接传入 `app-bundle:`，自动补齐 `0755` 可执行权限并自底向上递归签完所有嵌套 `MonoBleedingEdge`/`.dylib`/`.bundle`，杜绝 Apple Silicon AMFI 报错「应用已损坏」。

```yaml
- uses: ShintoKosei/apple-cross-action/actions/package@v1
  with:
    app-name: MySynth
    bundle-id: com.example.mysynth.vst3
    bundle-type: "plugin"
    bundle-extension: ".vst3"
    arm64-binary: build-meson/libmysynth.dylib
    extract-dsym: "true"
    build-pkg: "true"
    pkg-install-location: "/Library/Audio/Plug-Ins/VST3"
```

```yaml
# Unity / Godot 4 / LÖVE 预导出 .app 直接深签并打包 .dmg：
- uses: ShintoKosei/apple-cross-action/actions/package@v1
  with:
    app-name: MyGame
    bundle-id: com.example.mygame
    app-bundle: build/StandaloneOSX/MyGame.app
    codesign-identity: "adhoc"
```

</details>

<details><summary><b>.NET 8/9/10 &amp; Avalonia UI、Electron、Bun / Deno、Python（PyO3 / maturin）与 napi-rs</b></summary>

```yaml
# .NET / Avalonia UI（osx-arm64）：
- run: dotnet publish -c Release -r osx-arm64 --self-contained -o out/osx-arm64
- uses: ShintoKosei/apple-cross-action/actions/package@v1
  with:
    app-name: MyAvaloniaApp
    bundle-id: com.example.avalonia
    arm64-binary: out/osx-arm64/MyAvaloniaApp
    resources-dir: out/osx-arm64
```

```yaml
# Electron / Bun / Deno / PyO3 maturin / napi-rs（接在 actions/setup@v1 之后）：
- run: |
    bun build --compile --target=bun-darwin-arm64 src/index.ts --outfile dist/my-cli
    # 或 Deno：    deno compile --target aarch64-apple-darwin -o dist/my-cli main.ts
    # 或 PyO3：    PYO3_NO_PYTHON=1 maturin build --release --target aarch64-apple-darwin
    # 或 napi-rs： npx napi build --platform --release --target aarch64-apple-darwin
- uses: ShintoKosei/apple-cross-action/actions/package@v1
  with:
    app-name: MyElectronOrJsApp
    bundle-id: com.example.jsapp
    app-bundle: dist/mac-arm64/MyElectronApp.app # 或 arm64-binary: dist/my-cli
```

</details>

<details><summary><b>Flat .pkg 安装包、.xcframework SDK、.dSYM 符号表、Homebrew Cask、热更新包与公证</b></summary>

```yaml
- uses: ShintoKosei/apple-cross-action/actions/package@v1
  with:
    app-name: MyApp
    bundle-id: com.example.myapp
    version: "1.0.0"
    arm64-binary: target/aarch64-apple-darwin/release/my-app
    x64-binary: target/x86_64-apple-darwin/release/my-app
    extract-dsym: "true"
    build-pkg: "true"
    build-xcframework: "false"
    generate-homebrew: "true"
    build-updater-archive: "true"
    codesign-identity: "Developer ID Application: Example Inc (TEAMID1234)"
    p12-base64: ${{ secrets.MACOS_P12_BASE64 }}
    p12-password: ${{ secrets.MACOS_P12_PASSWORD }}
    notarize: "true"
    app-store-connect-key-id: ${{ secrets.ASC_KEY_ID }}
    app-store-connect-issuer-id: ${{ secrets.ASC_ISSUER_ID }}
    app-store-connect-private-key: ${{ secrets.ASC_PRIVATE_KEY_P8 }}
```

</details>

<details><summary><b>Windows PowerShell（macos-cross.ps1）与 WSL2 / Linux 本地构建</b></summary>

SDK、`brew-deps`、`KONAN_DATA_DIR` 与构建缓存全部固定在 WSL2 原生 `ext4`（`~/.cache/macos-cross/`，二次 0 秒冷启动；自动隔离 `/mnt/*/*.exe` 宿主机 `PATH` 污染并拦截 DrvFS 缓存），成品 `.dmg`/`.pkg`/`.dSYM.zip` 直接回写至 Windows 目录。

```powershell
# Windows 10/11 PowerShell（免管理员权限）：
irm https://raw.githubusercontent.com/ShintoKosei/apple-cross-action/main/scripts/install.ps1 | iex
macos-cross setup --accept-apple-sdk-license --kotlin-native
macos-cross build -- cargo build --release --target aarch64-apple-darwin
macos-cross package --app-name MyApp --bundle-id com.example.myapp `
  --arm64-binary target\aarch64-apple-darwin\release\my-app `
  --dmg-out "$env:USERPROFILE\Desktop\MyApp-arm64.dmg"
# 一键触发云端免费 ubuntu-24.04-arm（iDroid）真系统测试工作流并回传截屏/音频/日志：
macos-cross remote-test --repo ShintoKosei/my-app --workflow build-and-test-on-idroid.yml --out-dir "$env:USERPROFILE\Desktop\e2e-results"
```

```bash
# Ubuntu 24.04 / WSL2 Bash：
./bin/macos-cross setup --accept-apple-sdk-license --kotlin-native
eval "$(./bin/macos-cross env --kotlin-native)"
CARGO_TARGET_DIR="$HOME/.cache/cargo-macos" cargo build --release --target aarch64-apple-darwin
./bin/macos-cross package --app-name MyApp --bundle-id com.example.myapp \
  --arm64-binary "$HOME/.cache/cargo-macos/aarch64-apple-darwin/release/my-app" \
  --dmg-out /mnt/d/Releases/MyApp-arm64.dmg
```

</details>

<details><summary><b>完整 Inputs / Outputs 与环境变量参数速查表</b></summary>

默认推荐拆分 `arm64` / `x64` 薄版 `.dmg`（体积减半、签名更快；如需合并胖二进制设 `universal: "true"`）。

| Action | 核心 Inputs（默认值） | 核心 Outputs / 导出变量 |
| --- | --- | --- |
| `actions/setup` | `accept-apple-sdk-license`（`"false"`）、`enable-ios`（`"false"`）、`ios-deployment-target`（`"16.0"`）、`sdk-major-version`（默认 `"latest-universal"`，亦支持 `"latest"` / `"26"`）、`sdk-cache-dir`（按 `sdk-v2/` 命名空间隔离）、`sdk-archive-url`（仅允许 HTTPS）、`local-sdk-path`、`deployment-target`（`"13.0"`）、`install-swift`（`"false"`）、`install-nsh`（`"false"`）、`nsh-version`、`install-codesign-shim`（`"true"`）、`brew-deps` | `sdk-path`、`ios-sdk-path`、`ios-simulator-sdk-path`、`clang-rt-path`、`clang-rt-ios-path`、`cmake-toolchain-{arm64,x64,ios-arm64}`、`meson-cross-{arm64,x64,ios-arm64}`、`rcodesign-path`、`dmg-path`、`nsh-path`、`codesign-shim-path`；环境变量：`SDKROOT`、`MACOSX_SDKROOT`、`IPHONEOS_SDKROOT`、`APPLE_CLANG_RT_{OSX,IOS,IOSSIM}`、`ZIG_{MACOS,IOS}_SDK_ARGS`、`CARGO_TARGET_*`、`CC_*` |
| `actions/setup-kotlin-native` | `kotlin-version`（`"2.5.0"`）、`compose-version`、`targets`（`"macos_arm64"`）、`konan-data-dir`、`sdk-path`、`ios-sdk-path`、`ios-simulator-sdk-path` | `init-script`（`KMP_MACOS_INIT_GRADLE`）、`gradle-args`（`KMP_MACOS_GRADLE_ARGS`）、`konan-dir`（`KONAN_DATA_DIR`）、`overlay-repo` |
| `actions/package` | `app-name`、`bundle-id`、`version`（`"1.0.0"`）、`min-macos-version`（`"13.0"`）、`bundle-type`（`"app"`\|`"plugin"`\|`"framework"`）、`bundle-extension`、`arm64-binary`、`x64-binary`、`universal`（`"false"`）、`app-bundle`、`jvm-jars-dir`、`main-class`、`jdk-version`（`"21"`）、`icon-path`、`strip-symbols`（`"true"`）、`extract-dsym`（`"false"`）、`check-linkage`（`"true"`）、`build-dmg`（`"true"`）、`dmg-out`、`build-pkg`（`"false"`）、`pkg-install-location`、`pkg-scripts-dir`、`installer-p12-*`、`build-xcframework`（`"false"`）、`xcframework-*`、`generate-homebrew`（`"false"`）、`homebrew-*`、`build-updater-archive`（`"false"`）、`codesign-identity`（`"adhoc"`）、`p12-base64`、`p12-password`、`entitlements-path`、`notarize`（`"false"`）、`app-store-connect-*` | `app-path`、`app-paths`、`dmg-paths`、`dmg-arm64-path`、`dmg-x64-path`、`dmg-universal-path`、`dsym-paths`、`pkg-paths`、`xcframework-path`、`xcframework-checksum`、`homebrew-path`、`updater-archive-paths` |
| `actions/package-ipa` | `app-name`、`bundle-id`、`display-name`、`version`（`"1"`）、`short-version`（`"1.0.0"`）、`min-ios-version`（`"16.0"`）、`arm64-binary`、`app-bundle`、`icon-path`（`.png`\|`.icns`）、`info-plist-path`、`privacy-manifest-path`、`resources-dir`、`frameworks-dir`、`strip-symbols`（`"true"`）、`extract-dsym`（`"false"`）、`codesign-identity`（`"adhoc"`）、`p12-*`、`mobileprovision-*`、`entitlements-path`、`package-format`（`"ipa"`\|`"tipa"`\|`"both"`）、`output-dir`（`"dist-ios"`）、`ipa-out`、`check-linkage`（`"true"`） | `app-path`、`ipa-path`、`tipa-path`、`dsym-paths` |
| `actions/verify` | `path`（必填：Mach-O、`.app`/插件、`.ipa`/`.tipa`、`.dmg`、`.pkg`、`.xcframework`/`.zip`）、`arches`（`""`）、`require-signed`（`"true"`）、`check-linkage`（`"true"`）、`check-nested`（`"true"`）、`entitlements-path`（`""`） | 免 SDK 结构审计（`__LINKEDIT`、`CS_SuperBlob`/`CodeDirectory`、`0xFADE7171` Entitlements、`@rpath` 闭包、`.ipa`/`.tipa` 元数据、UDIF `koly` v4、XAR/BOM `.pkg`、`.xcframework`），本地同步支持 `macos-cross verify <path>` |

</details>

---

## 许可与合规

本仓库采用 [`Apache-2.0`](LICENSE) 开源许可（详见 [`NOTICE`](NOTICE) 与 [`SECURITY.md`](SECURITY.md)），不提交、不镜像也不再分发任何 Apple 或 JetBrains 专有文件；传入 `accept-apple-sdk-license: "true"` 即表示你已阅读并接受 [Apple Xcode 与 SDK 许可协议](https://www.apple.com/legal/sla/docs/xcode.pdf)，作业结束时 `dist/post.mjs` 将无条件清理临时 SDK 与签名密钥。
