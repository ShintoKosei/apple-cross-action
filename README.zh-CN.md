# apple-cross-action

**跨宿主、零 Mac、零 Xcode 的开源 Apple 工具链替代基础设施（原生支持 Linux、WSL2、纯原生 Windows 与 Android Termux）**

[English](README.md) · **简体中文**

一套基于 `Apache-2.0` 开源、全程零密钥的 **Apple 工具链替代方案（Apple Toolchain Alternative）**——内置可选、零 C 依赖的纯 Rust 加速内核 **`apple-cross-core`**（`edition = "2024"`、`rustc 1.101.0`、`zlib-rs` SIMD，100% 透明回退纯 Python：`APPLE_CROSS_DISABLE_RUST_CORE=1`）。覆盖 **五端 SDK 免密获取与现场合成（`schema=39`）**、**SwiftUI / Kotlin Multiplatform / Rust / Go / C++ / Objective-C / Zig / 小程序多语言编译**、**Mach-O 8 字节对齐与自底向上代码签名公证**、以及 **并行 SIMD `UDZO` `.dmg` / Flat `.pkg` / `.ipa` / `.tipa` / `.xcframework` 全格式封装与结构校验**。原生运行于 **四大宿主环境**（**Linux `x86_64`/`arm64`**、**Windows WSL2**、**纯原生 Windows `--native` 零 WSL2 / 免管理员模式**、**Android Termux `aarch64`**），**零苹果硬件**、**零苹果专有文件再分发**、**零 npm 依赖**（纯 `node24` 入口 + `post:` 无条件擦除临时 SDK 与签名密钥）。

生产实证：[`ShintoKosei/Opuix`](https://github.com/ShintoKosei/Opuix) 迁移至本方案在免费 `ubuntu-24.04` Runner 构建后，已签名原生 macOS `.dmg` 体积从 **`67.41 MiB`** 降至 **`10.89 MiB`**，macOS CI 账单彻底归零。搭配姊妹仓 [`ShintoKosei/xcode-linux-arm-action`](https://github.com/ShintoKosei/xcode-linux-arm-action) 可实现**同样零密钥的无头真 iOS 27.2.1 / macOS 启动截屏验收**（`actions/boot-and-test@v1`、`actions/test-binary@v1`），以及 CocoaPods 工作区或依赖闭源构建插件工程的无头 `xcodebuild`。

[![CI](https://img.shields.io/github/actions/workflow/status/ShintoKosei/apple-cross-action/ci.yml?branch=main&logo=githubactions&logoColor=white&label=CI)](https://github.com/ShintoKosei/apple-cross-action/actions/workflows/ci.yml)
[![Rust Core](https://img.shields.io/github/actions/workflow/status/ShintoKosei/apple-cross-action/rust-core.yml?branch=main&logo=rust&logoColor=white&label=Rust%20Core)](https://github.com/ShintoKosei/apple-cross-action/actions/workflows/rust-core.yml)
[![Marketplace](https://img.shields.io/badge/Marketplace-apple--cross--action-2563EB?logo=githubactions&logoColor=white)](https://github.com/marketplace/actions/macos-cross-compile-dmg-packager-linux)
[![Release](https://img.shields.io/github/v/release/ShintoKosei/apple-cross-action?display_name=tag&logo=github&logoColor=white&label=Release)](https://github.com/ShintoKosei/apple-cross-action/releases)
[![License: Apache-2.0](https://img.shields.io/badge/License-Apache--2.0-2563EB?logo=apache&logoColor=white)](LICENSE)
[![Hosts](https://img.shields.io/badge/Hosts-Linux%20%7C%20WSL2%20%7C%20Windows%20Native%20%7C%20Android%20Termux-E95420?logo=linux&logoColor=white)](#四端宿主矩阵与全栈架构)
[![Targets](https://img.shields.io/badge/Targets-macOS%20%7C%20iOS%20%7C%20watchOS%20%7C%20tvOS%20%7C%20visionOS-111827?logo=apple&logoColor=white)](#支持目标与姊妹仓分工)

> 原名 **`ShintoKosei/macos-cross-action`** —— 完整保留永久 Git/Web `301` 重定向与 [GitHub Marketplace 官方页面](https://github.com/marketplace/actions/macos-cross-compile-dmg-packager-linux)，同时兼容 `apple-cross` 与 `macos-cross` 双 CLI。

---

## 四端宿主矩阵与全栈架构

不同于仅封装编译器参数的脚本，`apple-cross-action` 用净室 Python + 可选纯 Rust `apple-cross-core` + LLVM/Swift + `rcodesign` 实现了完整的 Apple 构建与交付管线：

| 基础设施分层 | 净室核心引擎 | 零 Mac 关键技术突破 |
| --- | --- | --- |
| **1. 五大 Apple OS SDK 免密提取与合成** | `fetch_apple_clt.py` + `synthesize_ios_sdk.py`（`schema=39`）+ `dyld_tbd_extractor.py` + Rust `synth-sdks` | 流式解包 Apple 公开免密 CLT `MacOSX.sdk`，经 Rust `rayon` + `memchr` + `aho-corasick` 在 **`5.98s`（WSL2）** / **`68.2s`（Win 32 核 NTFS）** 现场合成 **五大 Apple 系统 8 套 SDK**，彻底剔除 **32 项 macOS 独占框架（`F25`）**（`ApplicationServices` 自动重映射为 `CoreGraphics`/`CoreText`/`ImageIO` + `-dead_strip_dylibs`），全量保证 `0` CRLF `.tbd` 与 Windows NTFS `0` `ReparsePoint` |
| **2. Swift 100% 全栈宏、`shared-spm/` 池与多 Target 驱动** | `swift_macro_plugin_server.py` + `apple_asset_compilers.py` + `bom_car_writer.py` + `swiftpm_dep_builder.py` + `xcodeproj_builder.py` + Rust `argv[0]` Multicall + `cache-gc` | 零 Xcode 原生支持 **Swift 100% 官方宏与 Swift 6 `Testing`**（含宿主 `SwiftSyntax` `.macro(...)` 插件）、纯 Python Storyboard/XIB、CoreData、Metal、CoreML、Siri Intents 与 `Assets.car`、**跨工作区 `shared-spm/` 共享编译池**（`Kingfisher` 热命中 **`345.83x`**）+ 锁感知 LRU `cache-gc`、**`<0.5ms` 原生 Rust Multicall 编译器/链接器驱动**（递归 `@rsp` 展开、胖 `.a` 拆薄、多 Rust `staticlib` 弱化）、自动注入 **纯 UIKit `__AppleCrossSceneBridgeDelegate`（`F23`）** 消除 iOS 27.2.1 `brk 0x1859b72d8` |
| **3. 并行 `zlib-rs` SIMD `UDZO` `.dmg` 与全格式封装** | `udif_dmg_writer.py` + Rust `udzo-compress`（`flate2 1.2.0` / `zlib-rs 0.6.10`）+ `pkg_builder.py` + `package_ios.py` | 零 C 编译、零外部工具流式生成 ISO9660 + Rock Ridge + 并行 SIMD `zlib-rs` `mish`（`0x80000005`）+ `koly` v4 压缩 `.dmg`（`128 MiB` 镜像仅 **`0.140s`–`0.151s`**，较纯 Python 提速 **`22.58x`** WSL2 / **`11.26x`** Windows），同步支持 Flat `.pkg`、`.ipa`、`.tipa`、`.xcframework` 与 AltStore/SideStore 订阅源 |
| **4. 8 字节对齐、免钥匙串签发与免 SDK 审计** | `macho_align.py` + Rust `macho-align`/`macho-verify` + `provision_and_sideload.py` + `rcodesign 0.29.0` + `verify_artifacts.py` | 签前自动完成 **64 位/Universal2 Mach-O 8 字节 `LC_SYMTAB.stroff` + 16 字节 `LC_CODE_SIGNATURE` 对齐（`F24`）** 与递归 `Info.plist` 宏清理，内置 **`apple-cross provision` / `sideload`**、原生脱敏兼容 `APPSTORE_*` 环境变量，并通过 `memmap2` 实现毫秒级结构与 `F25` 链接审计（`15.80ms` 验完 `260.3 MiB` 8-Mach-O `ElementX.app`） |

| 原生运行宿主 | 工具链与缓存机制 | 权限要求 | 本地 CLI 入口 |
| --- | --- | --- | --- |
| **Linux（`x86_64` &amp; `arm64`）**（`ubuntu-24.04`、`ubuntu-24.04-arm`、Debian、Arch、Docker） | 原生 LLVM `21 -> 18` + `swift.org` 6.4+ + `apple-cross-core` + 静态 musl `rcodesign` | 免特权（热缓存 `<3s`） | `./bin/apple-cross` |
| **Windows 10/11 + WSL2** | PowerShell -> WSL2 `ext4` 高速缓存桥接（自动剥离 `/mnt/*/*.exe` 污染，成品直写 Windows 盘符） | 免 UAC 管理员 | `.\bin\apple-cross.ps1` |
| **纯原生 Windows（`--native`，零 WSL2）** | 免符号链接扁平化 SDK（`ReparsePoint == 0`、`0` CRLF `.tbd`）+ `apple-cross-core.exe` / 2 KB PE32+ `.exe` 原生垫片 + `@response.rsp` + `rcodesign.exe` + Windows 证书库签名 | **免 UAC / 免开发者模式** | `.\bin\apple-cross.ps1 --native` |
| **Android Termux（`aarch64` Bionic）** | Termux `pkg` LLVM 21、`rustc`、Go `1.27.5`、Swift 6.4 原地挂载 + 原生 `aarch64-linux-android` `apple-cross-core`（10 个 ELF 驱动）+ `$PREFIX/etc/tls/cert.pem` + `deploy-idroid` | 免 Root 编译（仅本地直推 `iDroid` 容器需 Root） | `./bin/apple-cross` |

---

## 纯 Rust 加速内核 `apple-cross-core` 与四宿主 A/B 实测基准（`v1.8.0`）

宿主机存在 `cargo`/`rustc`（`>= 1.101.0`）时，`actions/setup` 会自动以 `--release --locked` 编译 `crates/apple-cross-core`（`edition = "2024"`、`Apache-2.0`、`codegen-units = 16`、`#[optimize(speed)]`、纯 Rust `zlib-rs 0.6.10` SIMD + `memchr 2.8.4` + `aho-corasick 1.1.5`，零 C 动态库）并按源码哈希缓存（二次命中 `0ms`）。无 Rust 环境或设置 `APPLE_CROSS_DISABLE_RUST_CORE=1` 时 100% 透明回退纯 Python——Windows、WSL2 与 Android Termux 均通过 **`16/16` `cargo test --release`** 与双宿主 **`219 passed` `pytest`**（Rust 开/关双通），并配备三端独立 CI（`.github/workflows/rust-core.yml`：`ubuntu-24.04`、`ubuntu-24.04-arm`、`windows-latest`）。

| 实测基准（`schema=39`，`rustc 1.101.0` / `edition = "2024"` / `zlib-rs` SIMD） | Windows 32 核 NTFS（`ReparsePoint == 0`） | WSL2 Ubuntu 26.04（`ext4`） |
| --- | --- | --- |
| **A/B 1：8-SDK 冷合成**（五端+模拟器，`0` CRLF `.tbd`，`0` `ApplicationServices`） | Python 串行 `1382.653s` / 32 核并行 `233.941s` -> Rust **`68.196s`**（**`20.27x`** 串行 / **`3.43x`** 并行） | Python `151.037s` -> Rust **`5.976s`**（**`25.27x`**） |
| **A/B 2：500 次编译器驱动调用**（端到端 `clang --version` + dry-run） | PE 垫片 `77.545s` -> Rust **`33.824s`**（**`2.29x`**；dry-run `12.605ms/次`） | Bash `7.461s` -> Rust **`4.999s`**（**`1.49x`**；dry-run **`0.491ms/次`**） |
| **A/B 3：`ElementX.app` 8 Mach-O（`260.3 MiB`）`macho-align` + `macho-verify`** | Python `355.83ms` -> Rust 墙钟 **`84.49ms`**（**`4.21x`**）/ 内部 **`56.83ms`**（**`6.26x`**） | Python `253.07ms` -> Rust 墙钟 **`15.80ms`**（**`16.02x`**）/ 内部 **`12.96ms`**（**`19.52x`**） |
| **A/B 4a：`AvaloniaSimpleToDo` `128.16 MiB` ISO -> `UDZO` `.dmg`（`zlib-rs` SIMD）** | Python `1.701s` -> Rust **`0.151s`**（**`11.26x`**，深度载荷校验通过） | Python `3.161s` -> Rust **`0.140s`**（**`22.58x`**，深度载荷校验通过） |
| **A/B 4b：跨工作区 `shared-spm/`（`Kingfisher` 100 Swift 文件）与 `cache-gc`** | `cache-gc` **`3.38ms`**（回收 `10.0 MiB`，跳过持锁单元） | 工作区 A 冷编 `30.433s` -> 工作区 B 命中 **`0.088s`**（**`345.83x`**）；`cache-gc` **`1.90ms`** |
| **真机 iOS 27.2.1 闭环（`F23` + `F24` + `F25`）** | `ExpoApp` 与 `LocalSend` 经 `__AppleCrossSceneBridgeDelegate` 零崩溃点亮 SpringBoard（`brk 0x1859b72d8` 彻底归零） | **`ElementX`（`120.71 MiB`，27 SPM + 3 Rust + 5 框架 + 2 `.appex`）**：`9/9` Mach-O `stroff % 8 == 0`、`0` macOS 独占框架、**`0` `dyld` 报错**跑入 `SwiftUI.App.main()`（止步于 ad-hoc 无 `group.io.element` 权限边界） |

---

## Android Termux `aarch64` 手机原生构建与同机 `iDroid Beta 27.2.1` 闭环实测

已在真实 **OnePlus 15（`PLK110`，Android 16 API 36，Termux `0.118.3` `aarch64`）** 上直接运行 `Python 3.14.11`、`Clang/LLD 21.1.8`、`rustc 1.100.1`、`Go 1.27.5`、`Swift 6.4.4` 与 `rcodesign 0.29.0` 完成全链路实测——**在手机本地原生编译签名 Apple `.ipa` 与 Universal2 `.dmg`，并在同一台手机的 `iDroid Beta 27.2.1`（`iPhone OS 27.2.1`）中闭环拉起点亮**：

- **手机原生 Rust 内核与 `schema=39` SDK 合成**：离线编出原生 `aarch64-linux-android` 版 `apple-cross-core`（`1.82 MiB`、`26.9s`–`27.6s`，`ldd` 仅 `libdl.so`/`libc.so`），通过 **`16/16` `cargo test`**；修复 `F26` Android Bionic 缺失 `os.link` 后 `tests/test_v180_rust_core_and_eco.py` **10 passed in 0.68s** 且全部 **10 个原生 ELF Rust Multicall 驱动激活**；手机端 `schema=39` 8-SDK 冷合成 **`17.59s`–`19.835s`**（较既往 Termux Python 并行 `73.0s` 提速 **`3.68x`**，热命中 `0.0122s`，`29,738` 个 `.tbd` 零 CRLF、零 `ApplicationServices`）。
- **手机原生重编 16 件新签名产物（`5` 件多栈冒烟 + `11` 件真实开源矩阵产物，零复用旧版本）与同机实机点亮**（结束后严格恢复真机容器基线：Bundle `55 -> 55`、Data `262 -> 262`，零残留）：

| 手机原生构建项目 | 工具链栈与实测签名产物（Termux `aarch64`） | 编译耗时 | 同机 `iDroid Beta 27.2.1` 闭环点亮 |
| --- | --- | --- | --- |
| **`M4_LocalSend`**（上游 `edition = "2024"`、`flutter_rust_bridge 2.12`、`tokio 1.53`） | 手机离线重编 `67.43 MB` Rust iOS 静态库（`130.9s`）-> `LocalSend-termux-arm64.ipa`（`11.34 MB`，`F23`+`F24`）+ `macos-universal.dmg`（`23.29 MB`） | `413.9s` | **实机存活渲染**（`pid=228`、`0` 崩溃、`brk 0x1859b72d8 = False`），实机 Rust FFI 渲染 `LocalSend Rust FFI Hash: 1374796560` |
| **`M1_SDL3`**（`SDL 3.4.22`） | `SDL3Snake-termux-ios-arm64.ipa`（`960 KB`）+ `macos-universal.dmg`（`2.42 MB`） | `2.7s` | **实机存活渲染**（`pid=232`、`0` 崩溃），`SDL_uikitmetalview` Apple Metal 实时渲染贪吃蛇 |
| **`M2_Fyne`**（`Go 1.27.5 CGO`） | `FyneDemo-termux-arm64.ipa`（`11.26 MB`）+ `macos-universal.dmg`（`24.28 MB`） | `62.1s` | **实机存活渲染**（`pid=234`、`0` 崩溃），`GLKView` 渲染完整 Fyne 演示界面 |
| **`M9_Expo`**（`Node v26.15.1` + `JavaScriptCore` 回退） | `ExpoApp-termux-arm64.ipa`（`15.3 KB`，`F23`+`F24`；完整 Hermes `.hbc` 已于 WSL2/Win 覆验） | `1.1s` | **实机存活渲染**（`pid=231`、`0` 崩溃、`brk 0x1859b72d8 = False`），JSC 交互计数器正常显示 |
| **`M8_VLCiOS`**（`AVFoundation`/`CoreMedia` 兼容切片） | `VLCiOSCompat-termux-arm64.ipa`（`12.6 KB`，`F23`+`F24`） | `2.3s` | **实机存活渲染**（`pid=266`、`0` 崩溃），`AVAudioSessionCategoryPlayback` 渲染通过 |
| **`M3_Dioxus`** 与 **`M5_Toga`** | `DioxusTodoMVC`（`1.90 MB`，`93.7s`，Rust `-Z build-std`）；`TogaDemo`（`2.77 MB` `.ipa` + `28.98 MB` `.dmg`，`17.3s`，Python 3.13） | `93.7s` / `17.3s` | 均 `install_ok`、`dyld_errs = 0`、`stroff % 8 == 0`、`brk 0x1859b72d8 = False`；如实记录客体边界（`WKWebView` 客体崩溃 / 内嵌 Python 标准库路径） |
| **多栈冒烟与 Swift `6.4.4`** | `TermuxUIKitV180`、`TermuxMacUniversalV180`、`TermuxGoCGOV180`（`.ipa`/`.dmg`）、`TermuxRustFFIV180` + `ios-arm64-swiftc`（`2.18s`）/ `macos-arm64-swiftc`（`23.85s`） | `1.0s`–`23.8s` | **3/3 实机存活渲染**（`pid=234/235/236`、`0` 崩溃，实机渲染 Rust FFI `0x18000C54` 与 Go CGO UI） |
| **Termux `aarch64` 如实上游宿主边界** | `M6_PeopleInSpace`（无 `aarch64` `konanc`）、`M7_ElementX`（`1,530` Swift 文件移动 CPU 冷模块缓存上限）、`M10_LibGDX`（无 `android-arm64` RoboVM）、`M11_Avalonia`（无 `android-arm64` `.NET` iOS workload） | — | 已于 WSL2/Windows 完成构建（且 `PeopleInSpace` 与 `ElementX` 均已在本机 OnePlus 15 实机复核） |

---

## 支持目标与姊妹仓分工

![macOS](https://img.shields.io/badge/macOS-arm64%20%26%20x86__64%20(.app%2F.dmg%2F.pkg)-111827?logo=apple&logoColor=white)
![iOS](https://img.shields.io/badge/iOS-16--27%2B%20arm64%20(.ipa%2F.tipa)-111827?logo=apple&logoColor=white)
![SwiftUI & Xcodeproj](https://img.shields.io/badge/SwiftUI-零密钥%20.xcodeproj%20%26%20SwiftPM-F05138?logo=swift&logoColor=white)
![小程序与 WebView](https://img.shields.io/badge/小程序%20%26%20WebView-H5%20%7C%20FinClip%20%7C%20uni--app-0F766E?logo=safari&logoColor=white)
![Windows & Android](https://img.shields.io/badge/四端原生宿主-Linux%20%7C%20Windows%20PE32%2B%20%7C%20Android%20Termux-0078D4?logo=windows&logoColor=white)

| 场景需求 | 推荐仓库 | 许可证 |
| --- | --- | --- |
| 零密钥 **macOS** 编译、签名、苹果公证与并行 `zlib-rs` SIMD `UDZO` `.dmg` / Flat `.pkg` / `.xcframework` / `.dSYM` / Homebrew Cask | [**`ShintoKosei/apple-cross-action`**](https://github.com/ShintoKosei/apple-cross-action)（本仓） | `Apache-2.0` |
| 零 Xcode / 零密钥 **五端**编译与 `.ipa` / `.tipa` / `.dmg` 签名直出（SwiftUI + **SwiftData** + **UIKit Storyboard/XIB** + **CoreData** + **Metal** + **CoreML** + **Intents** + **`Assets.car`** + **`.appex` 小组件** + Swift 6 **`Testing`**、KMP/Compose、Rust/`nsh`、Go CGO、C/C++/ObjC、Zig、小程序） | [**`ShintoKosei/apple-cross-action`**](https://github.com/ShintoKosei/apple-cross-action)（本仓） | `Apache-2.0` |
| 零密钥无头真 **iOS 27.2.1 / macOS** 启动、**成品 `.ipa`/`.tipa` 免改代码进程内 UI 树实时探测**（`wait-text`/`tap-text`）与视觉/音频 E2E（`actions/boot-and-test@v1`、`actions/test-binary@v1`） | [**`ShintoKosei/xcode-linux-arm-action`**](https://github.com/ShintoKosei/xcode-linux-arm-action) | `GPL-3.0-only` |
| CocoaPods 工作区、Flutter/Unity/RN 原生构建脚本或离线二进制 `.metallib` 的无头 `xcodebuild` | [**`ShintoKosei/xcode-linux-arm-action`**](https://github.com/ShintoKosei/xcode-linux-arm-action) | `GPL-3.0-only` |

---

## 快速上手

### 1. 零密钥纯 SwiftUI `.xcodeproj` -> iOS `.ipa`/`.tipa` 与 macOS `.dmg`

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
          platform: ios          # 或 "macos" 直出并行 zlib-rs SIMD / 纯 Python UDZO 签名 .dmg
          create-tipa: "true"
```

### 2. macOS `.dmg`（Rust -> `ubuntu-24.04`）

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

### 3. 零 Xcode / 零密钥 iOS `.ipa`（`ubuntu-24.04` -> 可选接二仓无头 iOS 27.2.1 截屏验收）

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
          # 纯 UIKit 应用已自动桥接 __AppleCrossSceneBridgeDelegate 适配 iOS 27+（亦可显式传入 scene-delegate-class）
          package-format: both   # 同时产出已签名 .ipa + .tipa 并自动运行 actions/verify
      # 可选：零密钥接入二仓起无头真 iOS 27.2.1 启动截屏验收（ubuntu-24.04-arm）：
      # - uses: ShintoKosei/xcode-linux-arm-action/actions/boot-and-test@v1
      #   with:
      #     app-path: dist-ios/MyApp.app
      #     screenshot-path: artifacts/ios-launch.png
```

---

## 多宿主本地构建与生态指南

<details><summary><b>纯原生 Windows (--native)、WSL2、Linux 与 Android Termux 本地构建指南</b></summary>

在任意宿主上均可先运行 `apple-cross doctor` 一键体检 LLVM/Swift 工具链、`apple-cross-core` 状态、符号链接模式（`symlink` 或 `flattened-copy` 免管理员扁平模式）、TLS 根证书及 `UDZO` 引擎状态。

**1. 纯原生 Windows 10/11（`--native`，零 WSL2、免 UAC 管理员、免开启开发者模式）：**

```powershell
# 前置依赖：Python 3.11+ 与原生 Win64 Swift/LLVM（`winget install Swift.Toolchain` 或 `winget install LLVM.LLVM`）
.\bin\apple-cross.ps1 --native doctor
.\bin\apple-cross.ps1 --native setup --accept-apple-sdk-license --enable-ios --install-swift
Invoke-Expression (& .\bin\apple-cross.ps1 --native env --shell powershell)

# 直接通过 Rust Multicall / 2 KB 原生 PE32+ .exe 垫片交叉编译 Mach-O arm64（超长参数自动溢出 @response.rsp）：
ios-arm64-clang.exe -fobjc-arc main.m -framework UIKit -framework Foundation -o build\MyApp
.\bin\apple-cross.ps1 --native package-ipa --app-name MyApp --bundle-id com.example.myapp `
  --arm64-binary build\MyApp --package-format both
# 可选调用 Windows 个人证书存储直接签名：追加 `--windows-cert-thumbprint <SHA1_指纹>`
```

**2. Windows PowerShell -> WSL2 `ext4` 高速桥接（适合 Kotlin/Native 与大型 Cargo 工程）：**

```powershell
irm https://raw.githubusercontent.com/ShintoKosei/apple-cross-action/main/scripts/install.ps1 | iex
apple-cross setup --accept-apple-sdk-license --enable-ios --kotlin-native
apple-cross build -- cargo build --release --target aarch64-apple-darwin
apple-cross package --app-name MyApp --bundle-id com.example.myapp `
  --arm64-binary target\aarch64-apple-darwin\release\my-app `
  --dmg-out "$env:USERPROFILE\Desktop\MyApp-arm64.dmg"
apple-cross remote-test --repo ShintoKosei/my-app --workflow build-and-test-on-idroid.yml --out-dir "$env:USERPROFILE\Desktop\e2e-results"
```

**3. 原生 Android Termux（`aarch64` Bionic —— 随身口袋 Apple 编译站与本地 `iDroid` 容器直推）：**

```bash
# 在 ARM64 安卓手机/平板 Termux 中执行（自动绑定 $PREFIX/etc/tls/cert.pem 并拦截 FUSE /sdcard 非可执行缓存）：
pkg install -y git python clang lld llvm swift rust golang ca-certificates
./bin/apple-cross doctor
./bin/apple-cross setup --accept-apple-sdk-license --enable-ios --install-swift
eval "$(./bin/apple-cross env)"

# 直接在安卓设备上把纯 SwiftUI .xcodeproj 或 C/ObjC/Rust/Go 工程编成已签名 iOS .ipa/.tipa 或 UDZO macOS .dmg：
./bin/apple-cross build-xcodeproj --project-path /sdcard/Projects/MyApp/MyApp.xcodeproj \
  --platform ios --create-tipa --ipa-out /sdcard/Download/MyApp.ipa

# 可选（Root 安卓设备本地运行 iDroid 容器）：一键解包重签并注入 MCMAppContainer
./bin/apple-cross deploy-idroid --ipa /sdcard/Download/MyApp.ipa --idroid-root /data/local/idroid
```

**4. 原生 Ubuntu 24.04 / Debian / Arch Linux Bash：**

```bash
./bin/apple-cross setup --accept-apple-sdk-license --enable-ios --install-swift
eval "$(./bin/apple-cross env)"
CARGO_TARGET_DIR="$HOME/.cache/cargo-macos" cargo build --release --target aarch64-apple-darwin
./bin/apple-cross package --app-name MyApp --bundle-id com.example.myapp \
  --arm64-binary "$HOME/.cache/cargo-macos/aarch64-apple-darwin/release/my-app" \
  --dmg-out ./dist/MyApp-arm64.dmg
```

</details>

<details><summary><b>十大生态支持矩阵与 Action 入口总览</b></summary>

| 生态与框架 | 目标架构 | 自动提供的工具链与环境 | 产物形态 |
| --- | --- | --- | --- |
| **纯 SwiftUI `.xcodeproj` 与 SwiftPM** | `ios/arm64`, `ios-sim/arm64`, `macos/arm64`, `macos/x86_64`, `tvos`, `watchos`, `visionos` | `actions/build-xcodeproj@v1`、`ios-arm64-swiftc`、`macos-arm64-swiftc`、`shared-spm/` 共享池、纯 Python `.xcassets` 与 `.xcstrings` | `.ipa`、`.tipa`、`.app`、`UDZO` `.dmg`、AltStore 源 |
| **Rust**（`Cargo`、`Tauri v2`、`NSH`、`GPUI`、`Dioxus`、`Slint`、`PyO3`、`napi-rs`） | `arm64`, `x86_64`, `aarch64-apple-ios` | `CARGO_TARGET_*_LINKER`、`ios-arm64-clang`、`CC_*`、`BINDGEN_EXTRA_CLANG_ARGS_*`、`codesign` 垫片 | `.app`、`.dmg`、`.pkg`、`.dSYM`、`.ipa`、`.tipa` |
| **Kotlin/Native 与 Compose Multiplatform**（`Kotlin 2.5.0` / `CMP 1.13.0` / `Gradle 9.9.4`） | `macosArm64`、旧版 `macosX64`（`<= 2.4.21`）、`iosArm64` | `actions/setup-kotlin-native`（仅解锁 `LINUX_X64` + `ld64_wrapper`）+ `ios-arm64-clang` | `< 22 MiB` 零 JVM `.dmg`、`.framework`、`.ipa`、`.tipa` |
| **JVM 桌面应用（`jlink`）**（`JDK 21` / `25`） | `arm64`, `x86_64` | 裁剪版 Temurin macOS JDK（NTFS 零软链复制）+ 原生 Mach-O `JLI_Launch` C 启动器 | 独立 `.app` + `.dmg` |
| **Go**（`Go 1.27+`、`CGO_ENABLED=1`、`GOOS=ios`、`Wails`、`Fyne`） | `arm64`, `x86_64`, `ios/arm64` | `macos-go-arm64` / `macos-go-x64` / `ios-go-arm64`（自动 `-ldflags=-w` 与 Windows `-B none` 加固） | 拆分架构或 Universal `.dmg`、`.ipa`、`.tipa` |
| **C / C++ / Objective-C**（`CMake 3.28+`、`Meson`、`brew-deps`） | `arm64`, `x86_64`, `iosArm64`, `tvos`, `watchos`, `visionos` | LLVM `21 -> 18` 高版本优先包装（`ios-arm64-clang++`）、`$CMAKE_TOOLCHAIN_IOS_ARM64`、`$MESON_CROSS_IOS_ARM64`、GHCR 瓶装依赖 | `.app`、`.dmg`、`.pkg`、`.xcframework`、`.ipa`、`.tipa` |
| **Zig**（`zig build` + `AppKit` / `UIKit` / `Metal`） | `macos`, `ios`, `tvos`, `watchos`, `visionos` | `$ZIG_{MACOS,IOS,TVOS,WATCHOS,VISIONOS}_SDK_ARGS` | `.app`、`.dmg`、`.ipa`、`.tipa` |
| **小程序与 Hybrid WebView**（`H5`、`FinClip`、`uni-app`） | `ios/arm64`, `macos/arm64` | `actions/package-miniapp@v1`、`AppleCrossSceneDelegate`（兼容 iOS 16–27.2.1+）、`-xcframework` 与胖 `.a` 自动切片 | `.ipa`、`.tipa`、`.dmg`、AltStore/SideStore 源 |
| **游戏引擎与音视频插件**（`Unity`、`Godot 4`、`LÖVE`、`SDL3`、`VST3`、`CLAP`、`AU`、`OBS`） | `arm64`, `x86_64`, `iosArm64` | `bundle-type: "plugin"`（`MH_BUNDLE`/`MH_DYLIB`）、自动 `0755` 修复与自底向上深签 | `.vst3`/`.plugin`/`.app` + `.pkg`/`.dmg`、`.ipa`、`.tipa` |
| **.NET 8/9/10/11 &amp; Avalonia、Electron、Bun / Deno** | `arm64`, `x86_64` | 预构建 `.app`（`app-bundle:`）或单文件 Mach-O 经 `rcodesign` 重签打包 | 签名 `.app` + `.dmg` + `.app.tar.gz` |

| 入口 | 用途 |
| --- | --- |
| `ShintoKosei/apple-cross-action@v1` | 一体化入口：`setup` -> 可选 `build-command` -> 可选 `package` |
| `ShintoKosei/apple-cross-action/actions/setup@v1` | 提取 Apple CLT SDK（默认 `latest-universal`、`sdk-v2/` 缓存）、可选 `enable-ios: "true"`（`schema=39` 五端合成）、可选 Rust `apple-cross-core`（支持 `APPLE_CROSS_DISABLE_RUST_CORE=1` 回退）、LLVM `21 -> 18`、`rcodesign 0.29.0`、`UDZO` `dmg` 垫片、`codesign` 垫片、`nsh`、`brew-deps` |
| `ShintoKosei/apple-cross-action/actions/setup-kotlin-native@v1` | 解锁 Linux `x86_64` Kotlin/Native 链接（不改 `MINGW_X64` 避免 `P2pKit#614` 元数据缺失） |
| `ShintoKosei/apple-cross-action/actions/build-xcodeproj@v1` | 零密钥纯 SwiftUI `.xcodeproj` / `.xcworkspace` / `Package.swift` 直编引擎（`shared-spm/`、`.xcassets` / `.xcstrings` / iOS `.ipa`/`.tipa` / macOS `UDZO` `.dmg`） |
| `ShintoKosei/apple-cross-action/actions/package@v1` | 产出 `.app`、`UDZO` `.dmg`、Flat `.pkg`、`.xcframework`、`.dSYM`、Homebrew Cask/Formula、热更新包，默认执行 `F24` 对齐、`check-linkage` 并兼容 `APPSTORE_*` 凭据 |
| `ShintoKosei/apple-cross-action/actions/package-ipa@v1` | 零 Xcode iOS `.app` -> `.ipa` / `.tipa` 组装、自动 `F23` `__AppleCrossSceneBridgeDelegate` 桥接、`F24` 对齐、`.icns`->`AppIcon.png`、`PrivacyInfo.xcprivacy`、自底向上 `rcodesign` 签名 |
| `ShintoKosei/apple-cross-action/actions/package-miniapp@v1` | 零 Xcode H5/WebView、FinClip 与 `uni-app` 离线 SDK 一键直出 `.ipa`/`.tipa`、`.dmg` 及 AltStore/SideStore 订阅源 |
| `ShintoKosei/apple-cross-action/actions/verify@v1` | 免 SDK 零依赖二进制审计（`__LINKEDIT`、`LC_SYMTAB.stroff % 8 == 0`、`CS_SuperBlob`、`F25` 32 项独占框架拦截、`@rpath` 闭包、Entitlements、`.ipa`/`.tipa`/深度 `UDZO` `.dmg`/`.pkg`/`.xcframework`） |
| `ShintoKosei/apple-cross-action/.github/workflows/reusable-macos.yml@v1` | 开箱即用 `workflow_call` 复用流水线（含制品上传） |

</details>

<details><summary><b>零 Xcode iOS 交叉编译与 .ipa / .tipa 直出（SwiftUI / KMP / Rust / Go CGO / C++ / Zig）</b></summary>

设置 `enable-ios: "true"` 即可从 Apple 公开免登录 CLT 的 `MacOSX.sdk`（`System/iOSSupport`）与官方 `libclang_rt.ios.a` / `libclang_rt.iossim.a` 现场合成 `iPhoneOS.sdk` 与 `iPhoneSimulator.sdk`（`schema=39`）——**零 Xcode、零 R2 私有桶、零密钥、零 macOS Runner**。可搭配 `ShintoKosei/xcode-linux-arm-action/actions/boot-and-test@v1` 起零密钥无头 iOS 27.2.1 截屏验收：

```yaml
- uses: ShintoKosei/apple-cross-action/actions/setup@v1
  with: { accept-apple-sdk-license: "true", enable-ios: "true" }
- run: |
    # C/C++/ObjC/ObjC++: ios-arm64-clang++ -std=c++20 -fobjc-arc ...（或 -DCMAKE_TOOLCHAIN_FILE="$CMAKE_TOOLCHAIN_IOS_ARM64"）
    # Go 1.27+ CGO:      ios-go-arm64 build -o build/MyApp ./...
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

将前端 `dist/`（Taro H5 / uni-app H5 / Vite / Vue / React）、微信小程序（用户自备 `FinClip` `FinApplet.xcframework`）或 DCloud `uni-app` 离线 `App-iOS-SDK` 在零 Xcode 环境下直接打包为已签名 **iOS `.ipa` / `.tipa`**、可选 **macOS `.dmg`** 及 **AltStore / SideStore 订阅源 JSON**（默认自带 `AppleCrossSceneDelegate`，原生兼容 iOS 16–27.2.1+）：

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

默认开启 `install-codesign-shim: "true"`，在 `PATH` 提供基于 `rcodesign` 的跨平台 `codesign` 兼容垫片（完整支持 `-f`、`-s`、`--entitlements`、`--options runtime`、`--verify --deep --strict`）；开启 `install-nsh: "true"` 或检测到 `nsh.json` 时自动将 `MACOSX_DEPLOYMENT_TARGET` 与 `min-macos-version` 提升至 `"14.0"`（满足 `AppKit` `NSView` DisplayLink 要求）。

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

<details><summary><b>JVM 桌面应用（jlink）、Go CGO、C/C++（CMake/Meson + brew-deps）与 Zig</b></summary>

```yaml
# C / C++ / Objective-C 直挂 GHCR 公开 macOS Homebrew Bottle 预编译依赖（零第三方 C 源码编译）：
- uses: ShintoKosei/apple-cross-action/actions/setup@v1
  with:
    accept-apple-sdk-license: "true"
    brew-deps: "sdl3,zstd,freetype"
- run: |
    cmake -S . -B build-arm64 -DCMAKE_TOOLCHAIN_FILE="$CMAKE_TOOLCHAIN_MACOS_ARM64" -DCMAKE_BUILD_TYPE=Release
    cmake --build build-arm64 --parallel
    # Go 1.27+ CGO: macos-go-arm64 build -o dist/app-arm64 .
    # Zig:          zig build -Dtarget=aarch64-macos.14.0 -Doptimize=ReleaseFast -- $ZIG_MACOS_SDK_ARGS
```

```yaml
# JVM 桌面应用（交叉 jlink 裁剪 Temurin macOS JDK 21/25 + 原生 Mach-O JLI_Launch C 启动器）：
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

<details><summary><b>游戏引擎（Unity / Godot 4 / LÖVE）、音视频插件（.vst3 / .clap）与 .NET / Electron / Bun</b></summary>

```yaml
# 音视频/OBS 插件（MH_BUNDLE / MH_DYLIB）-> 已签名 .vst3 + Flat .pkg 安装包：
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
# Unity / Godot 4 / LÖVE / Electron / .NET Avalonia 预导出 .app -> 自动补齐 0755 权限并自底向上深签 UDZO .dmg：
- uses: ShintoKosei/apple-cross-action/actions/package@v1
  with:
    app-name: MyGame
    bundle-id: com.example.mygame
    app-bundle: build/StandaloneOSX/MyGame.app
    codesign-identity: "adhoc"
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
    p12-base64: ${{ secrets.MACOS_P12_BASE64 }}            # 或环境变量：APPSTORE_CERTIFICATES_FILE_BASE64
    p12-password: ${{ secrets.MACOS_P12_PASSWORD }}        # 或环境变量：APPSTORE_CERTIFICATES_PASSWORD
    notarize: "true"
    app-store-connect-key-id: ${{ secrets.ASC_KEY_ID }}    # 或环境变量：APPSTORE_API_KEY_ID
    app-store-connect-issuer-id: ${{ secrets.ASC_ISSUER_ID }}  # 或环境变量：APPSTORE_ISSUER_ID
    app-store-connect-private-key: ${{ secrets.ASC_PRIVATE_KEY_P8 }}  # 或环境变量：APPSTORE_API_PRIVATE_KEY
```

</details>

<details><summary><b>完整 Inputs / Outputs 与环境变量参数速查表</b></summary>

默认推荐拆分 `arm64` / `x64` 薄版 `.dmg`（体积减半、签名更快；如需合并胖二进制设 `universal: "true"`）。设置 `APPLE_CROSS_DISABLE_RUST_CORE=1` 可在任意宿主强制切换为纯 Python 引擎。

| Action | 核心 Inputs（默认值） | 核心 Outputs / 导出变量 |
| --- | --- | --- |
| `actions/setup` | `accept-apple-sdk-license`（`"false"`）、`enable-ios`（`"false"`）、`ios-deployment-target`（`"16.0"`）、`sdk-major-version`（默认 `"latest-universal"`，亦支持 `"latest"` / `"26"`）、`sdk-cache-dir`（按 `sdk-v2/` 命名空间隔离）、`sdk-archive-url`（仅允许 HTTPS）、`local-sdk-path`、`deployment-target`（`"13.0"`）、`install-swift`（`"false"`）、`install-nsh`（`"false"`）、`nsh-version`、`install-codesign-shim`（`"true"`）、`brew-deps`、`mirror-profile`（`"auto"`\|`"cn"`） | `sdk-path`、`ios-sdk-path`、`ios-simulator-sdk-path`、`clang-rt-path`、`clang-rt-ios-path`、`cmake-toolchain-{arm64,x64,ios-arm64}`、`meson-cross-{arm64,x64,ios-arm64}`、`rcodesign-path`、`dmg-path`、`nsh-path`、`codesign-shim-path`；环境变量：`SDKROOT`、`MACOSX_SDKROOT`、`IPHONEOS_SDKROOT`、`APPLE_CLANG_RT_{OSX,IOS,IOSSIM}`、`APPLE_CROSS_RUST_CORE_BIN`、`APPLE_CROSS_IOS_SCENE_BRIDGE_{OBJ,DYLIB}`、`ZIG_{MACOS,IOS,TVOS,WATCHOS,VISIONOS}_SDK_ARGS`、`CARGO_TARGET_*`、`CC_*` |
| `actions/setup-kotlin-native` | `kotlin-version`（`"2.5.0"`）、`compose-version`、`targets`（`"macos_arm64"`）、`konan-data-dir`、`sdk-path`、`ios-sdk-path`、`ios-simulator-sdk-path` | `init-script`（`KMP_MACOS_INIT_GRADLE`）、`gradle-args`（`KMP_MACOS_GRADLE_ARGS`）、`konan-dir`（`KONAN_DATA_DIR`）、`overlay-repo` |
| `actions/build-xcodeproj` | `project-path`、`workspace-path`、`package-path`、`scheme`、`target`、`configuration`（`"Release"`）、`platform`（`"ios"`\|`"macos"`）、`bundle-id`、`deployment-target`、`create-tipa`（`"false"`）、`codesign-identity`（`"adhoc"`）、`p12-*`、`windows-cert-thumbprint`、`mobileprovision-*`、`entitlements-path`、`ipa-out`、`dmg-out`、`altstore-source-out` | `binary-path`、`app-path`、`ipa-path`、`tipa-path`、`dmg-path`、`altstore-source-path`（自动启用 `shared-spm/` 跨工作区复用与 `cache-gc`） |
| `actions/package` | `app-name`、`bundle-id`、`version`（`"1.0.0"`）、`min-macos-version`（`"13.0"`）、`bundle-type`（`"app"`\|`"plugin"`\|`"framework"`）、`bundle-extension`、`arm64-binary`、`x64-binary`、`universal`（`"false"`）、`app-bundle`、`jvm-jars-dir`、`main-class`、`jdk-version`（`"21"`）、`icon-path`、`strip-symbols`（`"true"`）、`extract-dsym`（`"false"`）、`check-linkage`（`"true"`）、`build-dmg`（`"true"`）、`dmg-out`、`build-pkg`（`"false"`）、`build-xcframework`（`"false"`）、`generate-homebrew`（`"false"`）、`build-updater-archive`（`"false"`）、`codesign-identity`（`"adhoc"`）、`p12-*`、`windows-cert-thumbprint`、`entitlements-path`、`notarize`（`"false"`）、`app-store-connect-*`（或 `APPSTORE_*` 环境变量） | `app-path`、`app-paths`、`dmg-paths`、`dmg-arm64-path`、`dmg-x64-path`、`dmg-universal-path`、`dsym-paths`、`pkg-paths`、`xcframework-path`、`xcframework-checksum`、`homebrew-path`、`updater-archive-paths` |
| `actions/package-ipa` | `app-name`、`bundle-id`、`display-name`、`version`（`"1"`）、`short-version`（`"1.0.0"`）、`min-ios-version`（`"16.0"`）、`arm64-binary`、`app-bundle`、`icon-path`（`.png`\|`.icns`）、`info-plist-path`、`privacy-manifest-path`、`resources-dir`、`frameworks-dir`、`scene-delegate-class`（可选；纯 UIKit 自动桥接 `__AppleCrossSceneBridgeDelegate`）、`strip-symbols`（`"true"`）、`codesign-identity`（`"adhoc"`）、`p12-*`、`windows-cert-thumbprint`、`mobileprovision-*`、`entitlements-path`、`package-format`（`"ipa"`\|`"tipa"`\|`"both"`）、`output-dir`（`"dist-ios"`）、`ipa-out`、`check-linkage`（`"true"`） | `app-path`、`ipa-path`、`tipa-path`、`dsym-paths`、`altstore-source-path` |
| `actions/verify` | `path`（必填：Mach-O、`.app`/插件、`.ipa`/`.tipa`、`.dmg`、`.pkg`、`.xcframework`/`.zip`）、`arches`（`""`）、`require-signed`（`"true"`）、`check-linkage`（`"true"`）、`check-nested`（`"true"`）、`entitlements-path`（`""`） | 免 SDK 结构审计（`__LINKEDIT`、`LC_SYMTAB.stroff % 8 == 0`、`CS_SuperBlob`/`CodeDirectory`、`0xFADE7171` Entitlements、`F25` 32 项独占框架拦截、`@rpath` 闭包、`.ipa`/`.tipa` 元数据、UDIF `koly` v4 + `UDZO` `mish`/Rock Ridge 载荷、XAR/BOM `.pkg`、`.xcframework`），本地同步支持 `apple-cross verify <path>` |

</details>

---

## 许可与合规

本仓库采用 [`Apache-2.0`](LICENSE) 开源许可（详见 [`NOTICE`](NOTICE) 与 [`SECURITY.md`](SECURITY.md)），不提交、不镜像也不再分发任何 Apple 或 JetBrains 专有文件；传入 `accept-apple-sdk-license: "true"` 即表示你已阅读并接受 [Apple Xcode 与 SDK 许可协议](https://www.apple.com/legal/sla/docs/xcode.pdf)，作业结束时 `dist/post.mjs` 将无条件清理临时 SDK 与签名密钥。
