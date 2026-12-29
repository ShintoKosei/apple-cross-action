# apple-cross-action

**跨宿主、零 Mac、零 Xcode 的 Apple 全链路交叉编译、签名、打包、验签与 TestFlight 交付基础设施（原生支持 Linux、WSL2、纯原生 Windows 与 Android Termux）**

[English](README.md) · **简体中文**

[![CI](https://img.shields.io/github/actions/workflow/status/ShintoKosei/apple-cross-action/ci.yml?branch=main&logo=githubactions&logoColor=white&label=CI)](https://github.com/ShintoKosei/apple-cross-action/actions/workflows/ci.yml)
[![Rust Core](https://img.shields.io/github/actions/workflow/status/ShintoKosei/apple-cross-action/rust-core.yml?branch=main&logo=rust&logoColor=white&label=Rust%20Core)](https://github.com/ShintoKosei/apple-cross-action/actions/workflows/rust-core.yml)
[![Marketplace](https://img.shields.io/badge/Marketplace-apple--cross--action-2563EB?logo=githubactions&logoColor=white)](https://github.com/marketplace/actions/macos-cross-compile-dmg-packager-linux)
[![Release](https://img.shields.io/github/v/release/ShintoKosei/apple-cross-action?display_name=tag&logo=github&logoColor=white&label=Release)](https://github.com/ShintoKosei/apple-cross-action/releases)
[![License: Apache-2.0](https://img.shields.io/badge/License-Apache--2.0-2563EB?logo=apache&logoColor=white)](LICENSE)

> GitHub Marketplace 注册名称为 **Apple Cross-Compile & DMG/IPA Packager (Linux)**（原名 **`ShintoKosei/macos-cross-action`** —— 永久 Git/Web `301` 重定向与 `apple-cross` / `macos-cross` 双 CLI 均完整兼容）。当前版本 **`v1.8.9`**（浮动标签 `@v1`，为 `v2.0` 前瞻架构与全生态能力就绪里程碑；`v2.0.0` 留待全量实机复核完成后发布）。零 npm 依赖（`runs.using: "node24"`）、零苹果专有二进制再分发，内置可选纯 Rust SIMD 内核 **`apple-cross-core`**（MSRV `rustc >= 1.85.0`）并支持 100% 纯 Python 透明回退（`APPLE_CROSS_DISABLE_RUST_CORE=1`）。

## 一、三层能力与凭据边界声明

| 能力层级 | 所需凭据 | 支持能力 | 明确边界 |
| --- | --- | --- | --- |
| **默认层级（零密钥）** | 无（`adhoc` 签名） | 合成五端 SDK（`schema=40`）、交叉编译 SwiftUI / Flutter / RN / KMP / Unity / Godot / Tauri / Rust / Go / C++ / Zig、8 字节对齐与 ad-hoc 签名、打包 `.dmg`/`.pkg`/`.ipa`/`.tipa`/`.xcframework`、反桩真 UI 校验与本地/`iDroid` 测试 | **不可**直接上传 App Store 或直装未越狱 iPhone（正式上架或直装需下游重签） |
| **可选第一层（证书签名）** | `.p12`（密码或 Windows 证书库）+ `.mobileprovision` | 正式 Developer ID 与 Apple Distribution / Ad-Hoc / Development 签名（支持多身份 `cert-sha1` 精确挑选）、实体 iPhone 安装、Gatekeeper 就绪 `.app`/`.dmg`/`.pkg` | 不含云端公证与 TestFlight 直传（需叠加第二层） |
| **可选第二层（ASC `.p8` API）** | App Store Connect API `.p8` 密钥（原生兼容 `APPSTORE_*` 别名） | macOS 公证与装订（支持 `notary-submission-id` 断点续公证）、免钥匙串自动签发描述文件（`actions/provision`）、并发分片直传 TestFlight / App Store（`actions/upload-testflight`）、无条件密钥覆写粉碎（`actions/cleanup-guard`） | 需具备有效 Apple Developer Program 会员资格 |

## 二、30 秒快速上手

### 零密钥 CI 构建与签名（在 `ubuntu-24.04` 直出 iOS `.ipa` 或 macOS `.dmg`）

```yaml
jobs:
  build-apple:
    runs-on: ubuntu-24.04
    steps:
      - uses: actions/checkout@v7
      - uses: ShintoKosei/apple-cross-action/actions/setup@v1
        with:
          accept-apple-sdk-license: "true"
          enable-ios: "true"
          install-swift: "true"
      - uses: ShintoKosei/apple-cross-action/actions/build-xcodeproj@v1
        with:
          project-path: MyApp.xcodeproj
          platform: ios          # 或设为 "macos" 直出并行 zlib-rs SIMD UDZO .dmg
          create-tipa: "true"
```

### 零 SDK 快路径（`<1s`）与四宿主本地 CLI

```bash
# 仅签名/打包/验签的 CI 作业可完全跳过 Apple CDN 下载（<1s）：
#   actions/setup@v1 传入 { skip-sdk: "true" }（或 sdk-mode: "minimal-stubs"）
#
# Linux / WSL2 / Android Termux 与纯原生 Windows（--native）统一本地 CLI：
./bin/apple-cross doctor
./bin/apple-cross setup --accept-apple-sdk-license --enable-ios --install-swift
eval "$(./bin/apple-cross env)"
./bin/apple-cross package-ipa --app-name MyApp --bundle-id com.example.myapp --arm64-binary build/MyApp
# 纯原生 Windows PowerShell（零 WSL2、免 UAC、NTFS ReparsePoint == 0）：
#   .\bin\apple-cross.ps1 --native setup --accept-apple-sdk-license --enable-ios
```

<details><summary><b>可选第二层：免钥匙串签发 -> 构建 -> 反桩真 UI 门禁 -> 直传 TestFlight + 无条件密钥粉碎</b></summary>

```yaml
jobs:
  release-testflight:
    runs-on: ubuntu-24.04
    steps:
      - uses: actions/checkout@v7
      - uses: ShintoKosei/apple-cross-action/actions/cleanup-guard@v1
        with:
          secret-paths: "${{ runner.temp }}/signing.p12,${{ runner.temp }}/AuthKey.p8"
          transient-dirs: "${{ runner.temp }}/apple-sdk-work"
      - uses: ShintoKosei/apple-cross-action/actions/setup@v1
        with: { accept-apple-sdk-license: "true", enable-ios: "true", install-swift: "true" }
      - uses: ShintoKosei/apple-cross-action/actions/provision@v1
        id: prov
        with:
          bundle-id: com.example.myapp
          profile-type: IOS_APP_STORE
          entitlements-in: ios/Runner/Runner.entitlements
          app-store-connect-key-id: ${{ secrets.ASC_KEY_ID }}
          app-store-connect-issuer-id: ${{ secrets.ASC_ISSUER_ID }}
          app-store-connect-private-key: ${{ secrets.ASC_PRIVATE_KEY_P8 }}
      - uses: ShintoKosei/apple-cross-action/actions/build-flutter-ios@v1
        id: build
        with:
          project-dir: .
          codesign-identity: "Apple Distribution"
          p12-base64: ${{ secrets.IOS_DIST_P12_BASE64 }}
          p12-password: ${{ secrets.IOS_DIST_P12_PASSWORD }}
          mobileprovision-file: ${{ steps.prov.outputs.mobileprovision-path }}
          entitlements-path: ${{ steps.prov.outputs.entitlements-path }}
      - uses: ShintoKosei/apple-cross-action/actions/verify@v1
        with:
          path: ${{ steps.build.outputs.ipa-path }}
          require-authentic-ui: "true"
          ui-stack: flutter
      - uses: ShintoKosei/apple-cross-action/actions/upload-testflight@v1
        with:
          artifact-path: ${{ steps.build.outputs.ipa-path }}
          auto-build-number: "true"
          testflight-groups: "Internal QA"
          app-store-connect-key-id: ${{ secrets.ASC_KEY_ID }}
          app-store-connect-issuer-id: ${{ secrets.ASC_ISSUER_ID }}
          app-store-connect-private-key: ${{ secrets.ASC_PRIVATE_KEY_P8 }}
```

</details>

## 三、核心能力流水线

```mermaid
flowchart LR
    S["1. Setup 环境装配<br/>schema=40 五端 SDK<br/>skip-sdk / minimal-stubs<br/>纯 Rust apple-cross-core"] --> B["2. 多生态构建引擎<br/>xcodeproj / SwiftPM / Flutter<br/>RN-Expo / KMP / Unity / Godot 4<br/>Tauri v2 / Bevy / Rust / Go / C++"]
    B --> P["3. 对齐、签名与封包<br/>8B LINKEDIT 对齐<br/>Entitlements 自动净化<br/>虚拟 Framework 软链<br/>NTFS 零符号链接封装"]
    P --> V["4. 免 SDK 深度核验<br/>Mach-O 与链接闭包审计<br/>反桩真 UI 真实性门禁<br/>UDZO / PKG / XCF 验签"]
    V --> D["5. 全格式交付<br/>UDZO .dmg / Flat .pkg<br/>.ipa / .tipa / .xcframework<br/>Apple 公证与 TestFlight"]
    D --> C["6. cleanup-guard<br/>Node 24 无条件<br/>密钥覆写粉碎与清理"]
```

| 管线阶段 | 对应子 Action / CLI 模块 | 核心净室技术能力 |
| --- | --- | --- |
| **1. SDK 免密装配** | `actions/setup`、`actions/setup-kotlin-native` | 流式拉取 Apple 公开免登录 CLT（`pbzx`/`cpio`/HTTP `206` 分片），现场合成五大 Apple 系统 + 模拟器 SDK（`schema=40`），移动 SDK 剥离全部 32 项 macOS 独占框架，并提供 `<1s` `skip-sdk` / `minimal-stubs` 快路径 |
| **2. 多生态构建** | `actions/build-xcodeproj`、`build-flutter-ios`、`build-rn-ios`、`build-unity-apple`、`build-godot-apple`、`build-tauri-ios` | 原生 SwiftUI `.xcodeproj`/SwiftPM（跨区 `shared-spm/` 共享池 + Swift 宏 + 纯 Python 资产编译器）、Flutter（AOT 与 Debug JIT + Cargokit）、RN/Expo（Prebuilt + Hermes `.hbc`）、KMP（`SwiftExport` 与 Compose Skiko Metal）、Unity、Godot 4、Tauri v2、Bevy、`.NET` NativeAOT `ilc` + `.podspec` `:http`、Rust、Go CGO、C/C++、Zig、小程序 |
| **3. 对齐、签名与封包** | `actions/package`、`actions/package-ipa`、`actions/package-miniapp` | 签前自动执行 8 字节 `LC_SYMTAB.stroff` + 16 字节 `LC_CODE_SIGNATURE` 对齐、纯 UIKit 无损 Scene 桥接、ad-hoc/描述文件 entitlements 自动净化、多身份 `.p12`（`cert-sha1`）、并行 `zlib-rs` SIMD `UDZO` `.dmg`、独立 CLI `binary` 与 NTFS 零软链虚拟 `0o120777` 框架软链封装（`ReparsePoint == 0`） |
| **4. 验签、直传与粉碎** | `actions/verify`、`actions/provision`、`actions/upload-testflight`、`actions/cleanup-guard` | 免 SDK 结构/链接/权限与反桩真 UI 门禁、断点续公证、单次构建 `app-store,developer-id` 双渠道导出、纯 HTTPS 并发分片 `v1/buildUploads` TestFlight 直传，以及 `node24` 无条件覆写粉碎 |

## 四、四宿主 × 五端系统兼容矩阵

| 原生运行宿主 | 目标 Apple 系统合成（`schema=40`） | 支持语言与生态工具链 | 权限需求 |
| --- | --- | --- | --- |
| **Linux（`x86_64` 与 `arm64`）**（`ubuntu-24.04`、`ubuntu-24.04-arm`、Docker） | `macOS`、`iOS`、`watchOS`、`tvOS`、`visionOS` + 模拟器 | Swift 6.4+、LLVM `21->18`、Rust、Go CGO、Zig、Flutter、RN/Expo（ARM64 自动源码编 `hermesc`）、KMP（`x86_64`）、Unity、Godot 4、Tauri v2、Electron、`.NET` NativeAOT | 零特权 |
| **Windows 10/11 + WSL2（`ext4`）** | 全部五端 + 模拟器 | 完整 Linux 工具链能力 + KMP + Swift 6.4+，成品直写 Windows 盘符 | 免 UAC |
| **纯原生 Windows（`--native`，NTFS）** | 全部五端 + 模拟器（`ReparsePoint == 0`、`0` CRLF `.tbd`） | Win64 LLVM + Rust/PE32+ `.exe` 垫片 + `@args.rsp`、Rust、Go CGO、Zig、RN/Expo、Unity、Godot 4、Electron（`.dmg`/`.zip` 虚拟 `0o120777` `.framework` 软链）、Avalonia、Windows 证书库 *（Swift 与 KMP 请走 WSL2）* | **免 UAC / 免开发者模式** |
| **Android Termux（`aarch64` Bionic）** | 全部五端 + 模拟器（Rust 8-SDK `17.59s`–`19.84s`） | Termux LLVM 21 + 10 个 ELF Rust 驱动、Rust、Go `1.27+` CGO、Swift 6.4 叠层、SDL3、Fyne、Dioxus、Toga、LocalSend Rust FFI、Expo *（缺 `aarch64` `konanc`/RoboVM）* | 免 Root 编译（仅本地推 `iDroid` 需 Root） |

- **五大目标系统全覆盖**：`macOS`（`arm64` / `x86_64` / Universal2 `.app`、`.dmg`、Flat `.pkg`、`.vst3`/`.clap`、独立 CLI `binary`）、`iOS` / `iPadOS`（`arm64` `.ipa`/`.tipa`、`iPhoneSimulator`）、`watchOS`（`Watch/*.app` + 模拟器）、`tvOS`（+ 模拟器）与 `visionOS`（`XROS` + 模拟器），同步输出多切片 `.xcframework.zip` 与 `.dSYM.zip`。
- **生产实证**：[`ShintoKosei/Opuix`](https://github.com/ShintoKosei/Opuix) 迁移至本方案在免费 `ubuntu-24.04` Runner 构建后，已签名原生 macOS `.dmg` 体积从 **`67.41 MiB`** 降至 **`10.89 MiB`**（`v1.8.9` 实测 macOS `11.06 MiB` + iOS `12.18 MiB` `.ipa`），macOS CI 账单彻底归零。

## 五、真实开源项目测试结果（`M1–M17`，统一 `L1–L6` 分级）

**分级标准**：`L1` 编译通过 -> `L2` 链接通过 -> `L3` 打包成成品 -> `L4` 签名 + 结构/8B 对齐/链接/反桩真 UI 校验全通过 -> `L5` 真机/容器安装注册（`dyld` 零报错）-> `L6` 实机拉起并完成活界面渲染核验（`0` 崩溃）。

| 开源项目 | 技术栈与 `v1.8.9` 构建形态 | `v1.8.9` 归档产物与实测体积 | `v1.8.9` 评级 | `v1.8.9` Android / `iDroid 27.2.1` 实机 | 历史 `v1.8.0` 基线 |
| --- | --- | --- | --- | --- | --- |
| **`M7` `ElementX`** | Xcode 26 JSONC，27 SPM + 3 Rust + 5 FW + 2 `.appex` | `ElementX-v200-arm64.ipa`（`120.71 MiB`） | **`L4`**（`8/8` 对齐、`AppServices=0`） | 待实机验证 | `L5 (iDroid)`（`0` `dyld` 错） |
| **`M6` `PeopleInSpace`** | Kotlin `2.5.0` SwiftExport（`116.94 MiB` `.a`）+ 上游全部 6 个 SwiftUI 文件 | `PeopleInSpace-v200-arm64.ipa`（`10.25 MiB`） | **`L4`**（`authentic_ui`，`27.24 MiB`） | 待实机验证 | `L6 (iDroid)`（`pid=333`） |
| **`M4` `LocalSend`** | Flutter `3.41.9`（Debug JIT）+ 23 插件 + Cargokit `79 MiB` Rust + Swift `AppDelegate` | `LocalSend-Flutter-DebugJIT-arm64.ipa`（`56.24 MiB`） | **`L4`**（`authentic_ui`、`flutter`） | 待实机验证 | `L6 (iDroid)`（WSL2 + Termux） |
| **`M9` `ExpoApp`** | Expo `54` + RN `0.81.5` Prebuilt + Hermes `.hbc`（`1.91 MB`） | `ExpoApp-arm64.ipa`（`9.00 MiB`） | **`L4`**（`authentic_ui`、`rn`、`>=6 MiB`） | 待实机验证 | `L6 (iDroid)`（`pid=231`） |
| **`M3` `DioxusTodoMVC`** | Rust Dioxus + 无损窗口收编 + `UILaunchScreen` + 局域网 ATS | `DioxusTodoMVC-v200-arm64.ipa`（`1.57 MiB`） | **`L4`**（无损桥接实测通过） | 待实机验证 | `L5 (iDroid)`（`WKWebView` 客体） |
| **`M12` Unity** | `StandaloneOSX` `.dmg` 与 `Unity-iPhone` IL2CPP `.ipa`（Win NTFS + WSL2） | 4 件产物（`10.6 KB`–`18.0 KB`） | **`L4`**（`ReparsePoint=0`、PCH+IL2CPP） | 待实机验证 | `v1.8.9` 新增 |
| **`M13` Godot 4** | `dodge_the_creeps` Universal `.dmg` + iOS `libgodot.a` + `MoltenVK` `.ipa` | `58.19 MiB` `.dmg` / `23.52 MiB` `.ipa` | **`L4`**（Universal + iOS `.pck`） | 待实机验证 | `v1.8.9` 新增 |
| **`M14` Bevy `v0.15.3`** | Metal Universal2 `.dmg`（`2d_shapes`）与 iOS `.ipa`（`examples/mobile`） | `34.09 MiB` `.dmg` / `23.75 MiB` `.ipa` | **`L4`**（Universal2 + Scene 桥） | 待实机验证 | `v1.8.9` 新增 |
| **`M15` Electron `v45.8.2`** | 4-Helper V8 JIT 自底向上签名 + 虚拟 `0o120777` `.framework` 软链（Win + WSL2） | `118.25 MiB` `.dmg` / `118.05 MiB` `.zip`（×2） | **`L4`**（`ReparsePoint=0`，15 条虚拟软链） | 待实机验证 | `v1.8.9` 新增 |
| **`M16` Tauri v2** | `tao 0.34.8` + `wry 0.53.5` 直出静态库（彻底绕开 `xcode-script`） | `1.57 MiB` `.ipa` / `0.51 MiB` `.dmg` | **`L4`**（iOS + macOS 双端） | 待实机验证 | `v1.8.9` 新增 |
| **`M17a` `clap-saw-demo`** | Universal2 `MH_BUNDLE` `.clap.zip` + Flat `.pkg`（`/Library/Audio/Plug-Ins/CLAP`） | `90,446 B` `.clap.zip` / `89,175 B` `.pkg` | **`L4`**（Universal2 + Flat `.pkg`） | 待实机验证 | `v1.8.9` 新增 |
| **`M17b` `Opuix`** | Kotlin `2.5.0` / CMP `1.13.0` / Skiko `0.150.2` Metal / Swift `6.4.4` | `11.06 MiB` `.dmg` / `12.18 MiB` `.ipa` | **`L4`**（零 JVM macOS + iOS） | 待实机验证 | 生产 macOS `.dmg` 已上线 |
| **`M1`/`M2`/`M5`/`M8`/`M10`/`M11`** | `SDL3`、`Fyne` Go CGO、`Toga` Py3.13、`VLC-iOS`（`:http`）、`LibGDX` JDK 21、`Avalonia` `.NET 11` | 四宿主基线全量产物（详见[兼容矩阵与实测表](docs/COMPATIBILITY-MATRIX.md)） | **`L4`**（基线已验证） | 待实机验证 | `M1`/`M2`/`M8` `L6`，`M5` `L5`，`M10`/`M11` `L4` |

> **如实说明**：（1）`v1.8.9` 的 Android Termux 与 OnePlus 15 `iDroid Beta 27.2.1` 实机复核明确标注为**待实机验证**（完整实机验收将作为后续 `v2.0.0` 正式大版本的发布门槛），不与历史 `v1.8.0` 实机结果混为一谈。（2）`iDroid` 是运行于 Android 上的用户态 Darwin 容器（`reims-vgpu` OpenGLES 渲染），在 `WKWebView` 多进程 XPC 与云端签发 App Group 行为上与实体 iPhone 存在差异；正式上架 App Store 前请使用第一/二层签名在实体 iPhone 上冒烟验证。（3）全程零修改上游项目源码，所传上游构建参数均如实记录：`LocalSend` 采用 Debug JIT（当前引擎 `42d3d75a56ef` 尚无预编译 Linux `gen_snapshot`）、`clap-saw-demo` 传入 `-DCSD_INCLUDE_GUI=FALSE`（上游 `vstgui` 在 Linux 交叉编译下触发 `X11` 探测）、`Bevy` 传入 `-A dangerous_implicit_autorefs`（Rust `1.94+` 命中上游 `bevy_mikktspace`）、`PeopleInSpace` 采用 `-target arm64-apple-ios18.0`（适配 Kotlin `2.5.0` SwiftExport 的 `Synchronization.Mutex`）。

## 六、内核架构与实测性能基准

可选纯 Rust 加速内核 **`apple-cross-core`**（`crates/apple-cross-core`，`edition = "2024"`，零 C 依赖，`zlib-rs` SIMD）全面加速 SDK 合成、编译器驱动、Mach-O 对齐验签、`UDZO` `.dmg` 压缩、PKZIP 虚拟框架软链与 LRU 缓存回收，并保持 100% 纯 Python 透明回退（`APPLE_CROSS_DISABLE_RUST_CORE=1`）。

- **Rust 内核 MSRV**：**`rustc >= 1.85.0`**（`Cargo.toml` 声明 `rust-version = "1.85"`，已在本地与 `.github/workflows/rust-core.yml` 通过 `cargo +1.85.0 test --release --locked` 双宿主验证：**26 passed，0 warnings**）。
- **云端 CI 工具链**：`rustc 1.101.0` + `1.85.0` MSRV 作业、Python `3.14`、Go `1.27.x`、Node `24`（`ubuntu-24.04`、`ubuntu-24.04-arm`、`windows-latest`）。
- **四宿主实测快照**：Windows / WSL2 采用 `rustc 1.101.0`（双宿主全量 `pytest` 均 **`264 passed, 0 skipped`**，Rust 开/关双通），Android Termux 采用 `rustc 1.100.1`、`Go 1.27.5`、`Clang/LLD 21.1.8`。
- **双模式一致性**：全部核心热路径均在 Rust 开启与 `APPLE_CROSS_DISABLE_RUST_CORE=1` 纯 Python 回退双模式下通过完整单测与集成测试。

| 真实 A/B 实测性能基准（完整保留 `v1.8.0` 实测数据） | Windows 32 核 NTFS（`ReparsePoint == 0`） | WSL2 Ubuntu 26.04（`ext4`） |
| --- | --- | --- |
| **8-SDK 冷合成**（五大 Apple OS + 模拟器） | Python 串行 `1382.653s` / 32 核 `233.941s` -> Rust **`68.196s`**（**`20.27x`** / **`3.43x`**） | Python `151.037s` -> Rust **`5.976s`**（**`25.27x`**） |
| **500 次编译器驱动调用**（端到端 + dry-run） | PE 垫片 `77.545s` -> Rust **`33.824s`**（**`2.29x`**，`12.605ms/次`） | Bash `7.461s` -> Rust **`4.999s`**（**`1.49x`**，**`0.491ms/次`**） |
| **`ElementX.app` 8 Mach-O（`260.3 MiB`）对齐 + 验签** | Python `355.83ms` -> Rust 墙钟 **`84.49ms`**（**`4.21x`**） | Python `253.07ms` -> Rust 墙钟 **`15.80ms`**（**`16.02x`**） |
| **`AvaloniaSimpleToDo` `128.16 MiB` ISO -> `UDZO` `.dmg`（`zlib-rs` SIMD）** | Python `1.701s` -> Rust **`0.151s`**（**`11.26x`**） | Python `3.161s` -> Rust **`0.140s`**（**`22.58x`**） |
| **跨工作区 `shared-spm/`（`Kingfisher` 100 Swift 文件）与 `cache-gc`** | `cache-gc` **`3.38ms`**（锁安全跳过） | 冷编 `30.433s` -> 跨区热命中 **`0.088s`**（**`345.83x`**）；`cache-gc` **`1.90ms`** |
| **Android Termux `aarch64` 8-SDK 冷合成**（OnePlus 15） | — | 既往 Python `73.0s` -> Rust **`17.59s`–`19.835s`**（**`3.68x`**；热命中 `0.0122s`） |

## 七、完整技术文档导航

- **[输入参数、输出与 CLI 全量参考](docs/INPUTS-AND-OUTPUTS.md)** — 全部 14 个 Action（含 `skip-sdk`、`minimal-stubs`、`info-plist-extra`、`;modulemap=`、`cert-sha1`、`notary-submission-id`、`channels`、反桩校验参数）及 `apple-cross` 本地 CLI 命令手册。
- **[多生态零 Mac 构建指南](docs/FLUTTER-RN-KMP-GUIDE.md)** — Flutter（AOT 与 Debug JIT）、React Native / Expo、KMP（`SwiftExport` 与 Compose Skiko Metal）、`.NET` NativeAOT `ilc` + `.podspec` `:http`、Unity、Godot 4、Tauri v2、Bevy、Electron 虚拟框架软链与音频插件。
- **[TestFlight 直传、自动签发、公证与安全清理指南](docs/TESTFLIGHT-AND-NOTARIZATION.md)** — 多身份 `.p12` 指纹筛选、ES256 JWT `actions/provision`、并发分片 `actions/upload-testflight`、外层 `.dmg` 签名、断点续公证、双渠道导出与 `actions/cleanup-guard`。
- **[兼容矩阵与 `M1–M17` 完整实测审计表](docs/COMPATIBILITY-MATRIX.md)** — 全部 23 件 `v1.8.9` 实测产物的精确字节大小、SHA-256、构建耗时、工具链版本对齐与诚实上游边界。
- **[底层 Darwin ABI 与跨宿主工程发现索引](docs/ENGINEERING-FINDINGS.md)** — 完整工程归档（根因分析、修复文件与回归测试用例）。
- **[版本更新日志](CHANGELOG.md)** — 完整中英双语发布历史（`v1.8.9` 至 `v1.0.0`）。

### 姊妹仓分工与开源许可

| 场景需求 | 推荐仓库 | 许可证 |
| --- | --- | --- |
| 零 Mac 五端编译、签名、公证、全格式打包（`.dmg`/`.pkg`/`.ipa`/`.tipa`/`.xcframework`）、反桩校验与 TestFlight 直传 | [**`ShintoKosei/apple-cross-action`**](https://github.com/ShintoKosei/apple-cross-action)（本仓） | `Apache-2.0` |
| 无头真 iOS / macOS 虚拟机启动、实时 UI 树/截屏/音频 E2E（`actions/boot-and-test@v1`）或 CocoaPods `xcodebuild` | [**`ShintoKosei/xcode-linux-arm-action`**](https://github.com/ShintoKosei/xcode-linux-arm-action) | `GPL-3.0-only` |

本项目基于 [`Apache-2.0`](LICENSE) 协议开源（详见 [`NOTICE`](NOTICE) 与 [`SECURITY.md`](SECURITY.md)）。设置 `accept-apple-sdk-license: "true"` 即表示确认接受 [Apple Xcode and Apple SDKs Agreement](https://www.apple.com/legal/sla/docs/xcode.pdf)；任务结束时 `dist/post.mjs` 与 `actions/cleanup-guard` 会无条件擦除临时 SDK 与全部签名密钥。
