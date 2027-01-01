# apple-cross-action

**零 Mac、零 Xcode、零密钥 —— 在 5 大非 Mac 宿主平台上完成五大 Apple 系统的编译、签名、打包、验签与 TestFlight 交付。**

[English](README.md) · **简体中文**

| 徽标分类 | 构建状态与异构加速能力矩阵 |
| :--- | :--- |
| **持续集成与发版** | [![CI](https://img.shields.io/github/actions/workflow/status/ShintoKosei/apple-cross-action/ci.yml?branch=main&logo=githubactions&logoColor=white&label=CI)](https://github.com/ShintoKosei/apple-cross-action/actions/workflows/ci.yml) [![Rust Core](https://img.shields.io/github/actions/workflow/status/ShintoKosei/apple-cross-action/rust-core.yml?branch=main&logo=rust&logoColor=white&label=Rust%20Core)](https://github.com/ShintoKosei/apple-cross-action/actions/workflows/rust-core.yml) [![Release](https://img.shields.io/github/v/release/ShintoKosei/apple-cross-action?display_name=tag&logo=github&logoColor=white&label=Release)](https://github.com/ShintoKosei/apple-cross-action/releases) [![Marketplace](https://img.shields.io/badge/Marketplace-apple--cross--action-2563EB?logo=githubactions&logoColor=white)](https://github.com/marketplace/actions/macos-cross-compile-dmg-packager-linux) [![License: Apache-2.0](https://img.shields.io/badge/License-Apache--2.0-2563EB?logo=apache&logoColor=white)](LICENSE) |
| **GPU 与 WASI 引擎** | [![CUDA PTX64](https://img.shields.io/badge/GPU-CUDA%20PTX64-76B900?logo=nvidia&logoColor=white)](docs/REFERENCE.md) [![Vulkan SPIR-V + UMA](https://img.shields.io/badge/GPU-Vulkan%20SPIR--V%20%2B%20UMA-AC162C?logo=vulkan&logoColor=white)](docs/REFERENCE.md) [![Apple Metal 3.1](https://img.shields.io/badge/GPU-Metal%203.1%20UMA-1D1D1F?logo=apple&logoColor=white)](docs/REFERENCE.md) [![WASI simd128](https://img.shields.io/badge/WASI-simd128-654FF0?logo=webassembly&logoColor=white)](https://github.com/ShintoKosei/llvm-apple-wasi) |
| **NPU / TPU 与形式化** | [![xpu-cc ONNX Opset 18](https://img.shields.io/badge/NPU-ONNX%20Opset%2018%20%7C%20HVX-0F766E)](https://github.com/ShintoKosei/xpu-cc) [![Ascend Da Vinci Cube](https://img.shields.io/badge/Ascend-Cube%2016x16-C2410C)](https://github.com/ShintoKosei/xpu-cc) [![Cloud TPU Pallas](https://img.shields.io/badge/TPU-Pallas%20MXU-1D4ED8)](https://github.com/ShintoKosei/xpu-cc) [![Lean 4 bv_decide](https://img.shields.io/badge/Formal-Lean%204%20bv__decide-4F46E5)](formal/VerifiedBackend.lean) |

直接在 **Linux、Windows、Android、HarmonyOS、iPhone/iPad，以及原生 GitHub `macos-14`/`macos-15` Runner（原生点亮 Apple Metal 3.1 UMA 硬件级 GPU 加速）** 上，将 **30 门代表语言 + 通用 `Wasm2C` 原生 AOT**（实现六大编译范式全覆盖：**Apple 原生、LLVM 直出、C99 转译、原生控件集、托管虚拟机/BEAM、函数式与科学计算**）编译、签名并打包为可安装的 **macOS（`.dmg`/`.pkg`）**、**iOS/iPadOS（`.ipa`/`.tipa`）** 及 **watchOS / tvOS / visionOS** 产物；默认零账号零证书开箱出包，按需填入 `.p12`/`.p8` 即可正式签名、公证与直传 TestFlight。

> **5 大非 Mac 宿主平台 + 原生 `macos-14`/`15` 硬件 GPU 模式**（`Linux` · `Windows（原生与 WSL2）` · `Android Termux` · `HarmonyOS 7` · `📱 iOS/iPadOS a-Shell` · **`🍎 macOS Apple Silicon Metal 3.1 UMA`**）× **五大 Apple 目标系统**（`macOS` · `iOS/iPadOS` · `watchOS` · `tvOS` · `visionOS`）× **30 门编程语言 + `Wasm2C` 全语言长尾闭环** —— 由纯 Rust 内核 **`apple-cross-core`** 驱动（`v3.0.0` / `@v3` 与 `@v2`，**`55` 项子命令**、**`16` 个 Action**）。

## 一、核心管线与五宿主 × 五端矩阵

```mermaid
flowchart LR
    S["1. Setup 环境装配<br/>五端 SDK (schema=40)<br/>skip-sdk / Rust 内核"] --> B["2. 30 门语言 + Wasm2C + GPU<br/>CUDA/Vulkan/Metal Mega-Batch 与热守护<br/>Swift / Lean 4 / MoonBit / Elixir / Rust..."]
    B --> P["3. 零 lld 内存直链与封包<br/>MH_EXECUTE / .dylib / .framework / dyld3+4<br/>纯 Rust codesign · WASI batch · .dmg"]
    P --> V["4. 验签与交付<br/>8 门 DMG 与反桩 UI<br/>公证与 TestFlight<br/>cleanup-guard 粉碎"]
```

| 宿主平台（5 大非 Mac + 原生 Mac GPU） | 目标 Apple 系统（`schema=40`） | 核心工具链、SDK 合规性与硬件级 GPU 加速亮点 | 权限需求 |
| :--- | :--- | :--- | :---: |
| **🐧 Linux（`x86_64` 与 `arm64`）** | 全部五端 + 模拟器 | 30 门语言 + Wasm2C 全量能力（含 Lean 4、MoonBit、Nim、Odin、Elixir BEAM、Haskell、OCaml）：Swift 6.4+、LLVM `21->18`、Flutter、RN/Expo、KMP、`.NET`、Godot、Unity、Electron | 零特权 |
| **🪟 Windows（原生 NTFS 与 WSL2）** | 全部五端 + 模拟器（`ReparsePoint == 0`） | **原生（`--native`）**：Win64 LLVM + Rust/PE `.exe` 垫片、Windows 证书库、虚拟 `.framework` 软链；**WSL2（`ext4`）**：完整 Linux 能力（Swift 6.4+、KMP、Flutter） | **免 UAC / 免开发者模式** |
| **🤖 Android Termux（`aarch64`）** | 全部五端 + 模拟器（冷合成 `17.6s`） | Termux LLVM 21 + Rust 驱动、**Turnip/Adreno/Mali Vulkan `0x07` UMA + ARMv8 SHA2/NEON**、Go/Swift/Expo/Godot + **ARM64 KMP 桥接（`LINUX_ARM64`）** | 免 Root 编译 |
| **🏵️ HarmonyOS 7 PC 与手机（`ohos-musl`）** | 全部五端 + 模拟器（冷 `30.1s` / 热 `0.02s`） | 动态 `musl` Rust、Harmonybrew LLVM 23 + `ld64.lld`、**移动端 Vulkan `0x07` UMA + ARMv8 SHA2/NEON**；自动回退 `wasmtime` WASI | 零 Root |
| **📱 iOS/iPadOS a-Shell（双轨模式）** | 全部五端 + 模拟器 | **轨道 A（App Store WASI）**：`+simd128` 16B DFA + `clang-apple.wasm`/`ld64-lld.wasm`；**轨道 B（原生）**：**`ios-metal` 零拷贝 UMA + ARMv8 SHA2** | 应用沙盒 / SSH |
| **🍎 macOS Runner（`macos-14`/`15` M1–M4）** | 全部五端 + 模拟器（`0s` 原生 SDK） | **零 SDK 合规顾虑**（`0 B` 下载，直接复用预装 Xcode 五端 SDK，免设 `accept-apple-sdk-license`）+ **`macos-metal` Metal 3.1 UMA 硬件 GPU**、零 `lld` `Universal2`（`39.2x`）、免钥匙串 `codesign` 与免挂载 `.dmg`（告别 `hdiutil` 卡死，比官方 Action 更快更稳） | 原生 Mac 许可 |

- **全目标覆盖与 HomeView**：输出 `macOS`（`arm64`/`x86_64`/Universal2 `.app`/`.dmg`/Flat `.pkg`/`.clap`/`.vst3`/`.component`/独立 CLI `binary`）、`iOS`/`iPadOS`、`watchOS`、`tvOS`、`visionOS` 与多切片 `.xcframework`。产出的 iOS `27.2+` WidgetKit `.appex` 小组件与音视频包原生支持 **Apple HomeView**（无需额外独立 SDK）。
- **生产实证**：[`ShintoKosei/Opuix`](https://github.com/ShintoKosei/Opuix) 迁移至免费 `ubuntu-24.04` Runner 后，已签名原生 macOS `.dmg` 体积从 **`67.41 MiB`** 降至 **`10.89 MiB`**（实测 macOS `11.06 MiB` + iOS `12.12 MiB` `.ipa`），macOS CI 费用彻底归零。

## 二、30 门语言（+ `Wasm2C` 长尾闭环）`macOS (.dmg / .pkg)` 与 `iOS (.ipa)` 全宿主支持总表

**状态图例**：**`🟢 已点亮`**（实机冷启真 UI 零崩溃）· **`✅ 真仓已验`**（真实上游开源仓全量编译过 8 门禁）· **`🧪 SDK真链·锁真仓门禁`**（沙盒已过 `MacOSX.sdk`/`iPhoneOS.sdk` 真链与 8 门禁，绑定 `verify-polyglot-oss` `--strict-real-project` 群蜂真仓发版硬门禁）· **`🧬 桥接直出`**（`arm64-kmp-bridge` 或 WASI 重链）。*（🍎 `macos-14`/`15` 原生支持全部 30 门语言 + Metal 3.1 GPU。）*

| 编程语言与代表开源项目（`.dmg` / `.pkg` / `.ipa`） | 🐧 Linux | 🪟 Windows（原生 / WSL2） | 🤖 Android Termux | 📱 iOS/iPadOS（a-Shell / 原生 Shell） |
| :--- | :---: | :---: | :---: | :---: |
| **🧡 Swift** — `SwiftFormat` · `Element X` · `WatchNotes` *(`.dmg` / `.ipa` / watchOS)* | 🟢 `.dmg` · ✅ `.ipa` | 🧬 `.bc` / ✅ WSL2 | ✅ 原生 Swift 6 | 🧬 a-Shell `.bc` / ✅ 原生 |
| **💙 Objective-C** — `KnockKnock` · `VLCPlayer (MobileVLCKit 3.7)` *(`.dmg` / `.ipa`)* | 🟢 `.dmg` & `.ipa` | 🟢 原生 & WSL2 | 🟢 `.dmg` & `.ipa` | ✅ a-Shell WASI & 原生 |
| **⚙️ C (CMake)** — `SDL3 Snake` *(五端 `.ipa` · `Universal2 .dmg` · `6-Slice .xcframework`)* | 🟢 五端全通 | 🟢 原生 & WSL2 | 🟢 五端全通 | 🟢 a-Shell WASI & 原生 |
| **🎮 C++ / ObjC++** — `Dear ImGui Metal` · `DISTRHO / CLAP` *(`.dmg` / `.pkg` / `.vst3` / `.clap`)* | ✅ `.dmg` & `.pkg` | ✅ 原生 & WSL2 | ✅ `.dmg` & `.pkg` | ✅ a-Shell WASI & 原生 |
| **🦀 Rust** — `Dioxus TodoMVC` · `Tauri v2` · `Bevy 2D` *(`Universal2 .dmg` / `.ipa`)* | 🟢 `.dmg` & `.ipa` | 🟢 原生 & WSL2 | 🟢 `.dmg` & `.ipa` | 🧬 a-Shell `.bc` / ✅ 原生 |
| **⚡ Zig** — `ZLS` · `PacmanZig (Sokol Metal)` *(`Universal2 .dmg` / `.ipa`)* | 🟢 `.dmg` & `.ipa` | 🟢 原生 & WSL2 | 🟢 `.dmg` & `.ipa` | 🧬 a-Shell `.bc` / ✅ 原生 |
| **🐹 Go (CGO)** — `Fyne Demo` *(`Universal2 .dmg` / `.ipa`)* | 🟢 `.dmg` & `.ipa` | 🟢 原生 & WSL2 | 🟢 `.dmg` & `.ipa` | 🧬 a-Shell `.a` / ✅ 原生 |
| **💜 Kotlin / KMP & CMP** — `Opuix Gallery` · `PeopleInSpace` *(`.dmg` / `.ipa`)* | 🟢 x64 · 🧬 ARM64 | 🧬 `.bc` / 🟢 WSL2 | 🧬 ARM64 KMP 桥接 | 🧬 a-Shell `.bc` & 桥接 |
| **☕ Java 21 (`jlink`)** — `LibGDX SuperJumper` *(30-Mach-O `.dmg` / Flat `.pkg`)* | ✅ `.dmg` & `.pkg` | ✅ 原生 & WSL2 | ✅ OpenJDK 21 `jlink` | 🧬 a-Shell JLI 桥接 |
| **🟣 C# / F# (.NET 11)** — `Avalonia SimpleToDo` *(18-Mach-O `Universal2 .dmg` / AOT `.ipa`)* | ✅ `.dmg` & `.ipa` | ✅ 原生 & WSL2 | ✅ ARM64 AOT 出包 | 🧬 a-Shell AOT 桥接 |
| **🌐 TypeScript / JS** — `Expo RN` · `Electron` · `Bun` · `2048` *(`.dmg` / `.pkg` / `.ipa`)* | 🟢 `.dmg` / `.pkg` / `.ipa` | 🟢 原生 & WSL2 | 🟢 `2048` · ✅ Expo | ✅ 小程序 · 🧬 RN 桥接 |
| **🐍 Python 3.13** — `BeeWare Toga` *(88-Mach-O `Universal2 .dmg` / `.ipa`)* | ✅ `.dmg` & `.ipa` | ✅ 原生 & WSL2 | ✅ Python 3.13 封包 | 🧬 a-Shell Py3.13 桥接 |
| **🐦 Dart / Flutter** — `LocalSend` · `Autonitor (AOT + hook/build.dart + iOS 26 SwiftUI)` *(`.dmg` / `.ipa`)* | 🟢 `.dmg` & `.ipa` | ✅ `.dmg` / 🟢 WSL2 | 🟢 `.dmg` & `.ipa` | 🧬 a-Shell / ✅ 原生 |
| **🤖 Godot 4 & 🕹️ Unity 6** — `Dodge the Creeps` · `Daggerfall` · `Unity 6000` *(`.dmg` / `.ipa`)* | 🟢 `.dmg` & `.ipa` | ✅ 原生 / 🟢 WSL2 | ✅ 模板导出 & IL2CPP | 🧬 a-Shell `.pck` / IL2CPP |
| **∀ Lean 4 + 🦀 SIMD Rust** — `TelegramSyncCore` · `SyncVault` *(`.dmg` / `.ipa` / `.xcframework`)* | ✅ `41.1x` 零 `lld` | ✅ 原生 & WSL2 | ✅ 原生 C99 + SIMD | ✅ a-Shell WASI & 原生 |
| **🌙 Lua 5.4 / Luau** — `Stabyourself/mari0` · `love2d/love` *(`13.4 MiB .dmg` · `125 KB .ipa`)* | ✅ `.dmg` & `.ipa` | ✅ `.dmg` / ✅ WSL2 | 🧪 `.love` + 零 `lld` | ✅ a-Shell WASI & 原生 |
| **🥮 MoonBit** — `moonbit-community/cmark.mbt` *(零 Clang 双端 C99 `Universal2 .dmg` / `.ipa`)* | ✅ `.dmg` (`3.50x`/`5.74x`) | 🧪 原生 & ✅ WSL2 | 🧪 C99 + 零 `lld` | ✅ a-Shell WASI `Universal2` |
| **👑 Nim** — `treeform/jsony` · `nimble` *(`--mm:orc` 4.79万行 Auto-PCH `nimcache` `.dmg`)* | ✅ `.dmg` (`1.84x`/`21.5x`) | 🧪 原生 & ✅ WSL2 | 🧪 原生 Nim C99 | ✅ a-Shell WASI `Universal2` |
| **🔷 V (`vlang`)** — `vlang/v` · `vlang/ui` *(`v -os macos` 503KB Darwin C99 `Universal2 .dmg`)* | ✅ `.dmg` (`1.90x`/`23.2x`) | 🧪 原生 & ✅ WSL2 | 🧪 原生 V C99 | ✅ a-Shell WASI `Universal2` |
| **🔱 Odin** — `odin-lang/examples` *(108-Obj `darwin_arm64/amd64` `Universal2 .dmg`)* | ✅ `.dmg` (`1.40x`/`1.69x`) | 🧪 原生 & ✅ WSL2 | 🧬 LLVM `.bc`/`.o` | 🧬 a-Shell `.bc` / 🧪 原生 |
| **🔴 D (`LDC2`) & 💎 Crystal** — `dlang/undeaD` · `Dplug` *(零 Clang `-betterC` `Universal2 .dmg`)* | ✅ `.dmg` (`2.63x`/`4.86x`) | 🧪 原生 & ✅ WSL2 | 🧬 LDC2 LLVM `.o` | 🧬 a-Shell `.bc` 重链 |
| **♦️ Ruby / mruby** — `mruby/mruby` · `Taylor` *(`mrbc` RiteVM `RITE0300` 零 Clang `Universal2 .dmg`)* | ✅ `.dmg` (`2.72x`/`5.72x`) | 🧪 原生 & ✅ WSL2 | 🧪 原生 `mrbc` C99 | ✅ a-Shell WASI `Universal2` |
| **🐘 PHP** — `crazywhalecc/static-php-cli` · `NativePHP` *(`182 KB` PHAR + `micro.sfx` Flat `.pkg`)* | ✅ `.pkg` (`1.76x`/`3.58x`) | 🧪 原生 & ✅ WSL2 | 🧪 `spc` PHAR 封包 | ✅ a-Shell WASI 封包 |
| **💎 Scala 3 & Clojure** — `scala/scala3-example-project` *(`scalac 3.10` + 零 `lld` JLI `.pkg`)* | ✅ `.pkg` (`1.34x`/`4.20x`) | 🧪 原生 & ✅ WSL2 | 🧪 OpenJDK 21 JAR | 🧬 a-Shell JLI 桥接 |
| **💧 Elixir / Erlang & Gleam** — `elixir-plug/plug_crypto` *(6 `.beam` + NIF `.so` + `allow-jit` `.dmg`)* | ✅ `.dmg` (`1.31x`/`3.39x`) | 🧪 原生 & ✅ WSL2 | 🧪 BEAM + NIF `.so` | ✅ a-Shell BEAM 封包 |
| **λ Haskell (GHC)** — `haskell/filepath` · `shellcheck` *(GHC `-fllvm` + SDK `libiconv` `.dmg`)* | ✅ `.dmg` (`1.13x`/`1.97x`) | 🧬 `.bc` / ✅ WSL2 | 🧬 LLVM `.bc` + RTS | 🧬 a-Shell `.bc` 重链 |
| **🏛️ FreePascal (Lazarus)** — `Xor-el/HashLib4Pascal` · `lazpaint` *(`fpc` Mach-O + `Cocoa` `.dmg`)* | ✅ `.dmg` (`Cocoa` 8/8) | 🧪 原生 & ✅ WSL2 | 🧬 FPC `.o` + `ld64` | 🧬 a-Shell `.bc` 重链 |
| **🐫 OCaml & λ Scheme** — `bcpierce00/unison` · `gambit/gambit` *(零 Clang `-output-obj` 与 `gsc` `.dmg`)* | ✅ `.dmg` (`3.26x`/`5.49x`) | 🧪 原生 & ✅ WSL2 | 🧪 C99 & `Caml1999X` | ✅ a-Shell WASI `Universal2` |
| **📐 Fortran / Julia / R** — `Reference-LAPACK/lapack` *(9-TU 双端 BLAS + `Accelerate` `.dmg`)* | ✅ `.dmg` (`6.66x`/`8.67x`) | 🧪 原生 & ✅ WSL2 | 🧪 `f2c`/`flang` BLAS | ✅ a-Shell C99 BLAS |
| **🕸️ Wasm2C 原生 AOT** — `WebAssembly/wabt` *(零 Clang 双端 `.wasm -> C99` `.dmg` / `.ipa`)* | ✅ `.dmg` (`3.19x`) & `.ipa` | 🧪 原生 & ✅ WSL2 | 🧪 `wasm2c` + 零 `lld` | ✅ a-Shell WASI `Universal2` |
| **🛡️ 加密混淆加固栈** — `adamyaxley/Obfuscate` *(LLVM `-fpass-plugin` + `__DATA,__enc_vault`)* | ✅ `.dmg` & `.ipa` (零明文) | ✅ 原生 & WSL2 | ✅ 段流加密深签 | ✅ a-Shell WASI & 原生 |

<details><summary><b>展开查看：各项目实测包体积、架构切片、HarmonyOS 7 台账与 8 门禁 / 实机 UI 审计明细（29 件 macOS .dmg/.pkg + 18 项 iOS/watchOS/音频目标）</b></summary>

- **🍎 macOS 8/8 免挂载深度门禁台账（`29` 件独立 SHA-256 `.dmg` / Flat `.pkg` 产物）**：`SwiftFormat`（`Universal2` `3.33 MiB`）、`KnockKnock`（`Universal2` `3.05 MiB`，`54` 个 `.m`）、`SDL3 Snake`（`Universal2` `2.29 MiB`，Linux/WSL2/鸿蒙 7/`a-Shell` 全通）、`Dear ImGui Metal`（`Universal2` `1.20 MiB`）、`Dioxus TodoMVC`（`3.79 MiB`）/ `Bevy 2D`（`34.09 MiB`）/ `Tauri v2`（`0.52 MiB`）、`ZLS`（`2.66 MiB`）/ `PacmanZig`（`0.62 MiB`）、`Fyne Demo`（`22.86–23.21 MiB`）、`Opuix Gallery`（`11.06 MiB` CMP Skiko Metal）、`LibGDX SuperJumper`（`34.80 MiB`，`30` Mach-O 深签）、`Avalonia SimpleToDo`（`52.17 MiB`，`18` 个 Universal2 Mach-O）、`Electron Quick Start`（`118.25 MiB`，`14` 条虚拟软链 `ReparsePoint == 0`）/ `Bun 1.5 Marked`（`67.90 MiB` `.dmg` + Flat `.pkg`，`__BUN` 零截断）/ `nsh-miuix`（`20.18 MiB`）/ `Game 2048`（`0.65 MiB`）、`BeeWare Toga`（`28.94 MiB`，`88` Mach-O）、`LocalSend`（`22.12 MiB`）/ `Godot 4 Dodge the Creeps`（`58.19 MiB`）、`Daggerfall Unity`（`50.49 MiB`）/ `UltraStar Play`（`218.27 MiB`）/ `Mari0 LÖVE`（`13.44 MiB`）、`DISTRHO / ClapSawDemo`（`.clap` `90 KB` / `.vst3` `62 KB` / `.component` `49 KB` Flat `.pkg`）及 `TelegramSyncCore / SyncVaultCore`（零 `lld` `Universal2` `26.5 KB` `.dmg` + `272 KB` 五端 6 切片 `.xcframework`）。
- **📱 iOS / watchOS / HarmonyOS 7 实机矩阵（ARM64 iOS `27.2.1` 实机冷启 `14/18` 真 UI 点亮 `🟢`，`0` 崩溃）**：`LocalSend`（`35.66 MiB` AOT `.ipa`，Linux/WSL2/Termux/**HarmonyOS 7** 全绿 `🟢`）、`Opuix`（`12.12 MiB` `.ipa` `🟢` + ARM64 KMP 桥接 `🧬`）、`PeopleInSpace`（`10.28 MiB` `.ipa` `🟢` + ARM64 KMP 桥接 `🧬`）、`ExpoNavigation`（`7.32 MiB` 3-Tab `.ipa`，Linux/Win `🟢`，Termux/鸿蒙 `F51` `✅`）、`Tauri v2`（`1.59 MiB` `.ipa`，Termux/HarmonyOS 7 `🟢`）、`Dioxus TodoMVC`（`1.60 MiB` `.ipa`，Termux/HarmonyOS 7 `🟢`）、`Godot 4 Demo`（`23.58 MiB` `.ipa`，Linux/WSL2 `🟢`，移动端 `F50` 场景桥）、`SDL3`（含 **HarmonyOS 7** 与 **`a-Shell` WASI** 全五宿主 `🟢`）、`Fyne`（Linux/Win/Termux `🟢`）、`PacmanZig`（`319 KB` `.ipa`，Termux/HarmonyOS 7 `🟢`）、`VLCPlayer`（`16.46 MiB` 真 `MobileVLCKit 3.7.5`，Termux/HarmonyOS 7 `🟢`）、`Game 2048`（`712 KB` `.ipa`，Termux/HarmonyOS 7 `🟢`）、`Unity 6000 RealGame`（`25.81 MiB` `.ipa`，**`~48 FPS`** 3D + 触控 `🟢`）、`Bevy 2D Shapes`（`16.09 MiB` `.ipa` `🟢`）、`Element X`（`120.51 MiB` `.ipa`，`27` SPM + `2` `.appex` `✅`）与 `WatchNotes`（`3.10 MiB` watchOS 10 `Assets.car` `✅`）。
- **🧬 手机端破壁王牌（第 50 项子命令 `mobile-bridge` 与 `APPLE_CROSS_KMP_ARM64_BRIDGE=1`）**：在 `HostManager.kt` 中同步解锁 `LINUX_ARM64`（严守 `MINGW_X64` `P2pKit#614` 交集契约），通过进程外 `box64`/`qemu-x86_64` 驱动 `konanc` 前端并交由原生 `aarch64` `ld64.lld` 极速出包；同时提供单实例 WASI/原生 `.bc`/`.o`/运行时宿主合成引擎，在未越狱 `a-Shell` 内零子进程直出通过 8 门禁的 `.dmg`、Flat `.pkg` 与 `.ipa`。完整 SHA-256 台账归档于 [docs/ENGINEERING-NOTES.md](docs/ENGINEERING-NOTES.md)；正式上架前请在实体 iPhone 证书签名冒烟。

</details>

## 三、快速上手

```yaml
jobs:
  build-apple:
    runs-on: ubuntu-24.04
    steps:
      - uses: actions/checkout@v7
      - uses: ShintoKosei/apple-cross-action/actions/setup@v2
        with:
          accept-apple-sdk-license: "true"
          enable-ios: "true"
          install-swift: "true"
      - uses: ShintoKosei/apple-cross-action/actions/build-xcodeproj@v2
        with:
          project-path: MyApp.xcodeproj
          platform: ios          # 或设为 "macos" 直出并行 zlib-rs SIMD UDZO .dmg
          create-tipa: "true"
# 提示：若彻底不想纠结 SDK 合规且追求硬件 GPU 极速构建，只需改为 `runs-on: macos-15`（无需 `accept-apple-sdk-license`，
# 自动零下载复用 Runner 预装官方 Xcode SDK，并触发 Apple Metal 3.1 UMA 硬件 GPU + 零 lld 直链 + 免挂载极速 .dmg！）。
```

```bash
# 本机统一 CLI（Linux、Windows/WSL2、Android Termux、HarmonyOS 7）：
./bin/apple-cross doctor
./bin/apple-cross setup --accept-apple-sdk-license --enable-ios --install-swift
eval "$(./bin/apple-cross env)"
./bin/apple-cross package-ipa --app-name MyApp --bundle-id com.example.myapp --arm64-binary build/MyApp
# 纯原生 Windows PowerShell（零 WSL2、免 UAC、NTFS ReparsePoint == 0）：
#   .\bin\apple-cross.ps1 --native setup --accept-apple-sdk-license --enable-ios
```

<details><summary><b>可选第二层工作流：自动签发 -> Flutter iOS 构建 -> 反桩真 UI 校验 -> 直传 TestFlight + 密钥粉碎</b></summary>

```yaml
jobs:
  release-testflight:
    runs-on: ubuntu-24.04
    steps:
      - uses: actions/checkout@v7
      - uses: ShintoKosei/apple-cross-action/actions/cleanup-guard@v2
        with:
          secret-paths: "${{ runner.temp }}/signing.p12,${{ runner.temp }}/AuthKey.p8"
          transient-dirs: "${{ runner.temp }}/apple-sdk-work"
      - uses: ShintoKosei/apple-cross-action/actions/setup@v2
        with: { accept-apple-sdk-license: "true", enable-ios: "true", install-swift: "true" }
      - uses: ShintoKosei/apple-cross-action/actions/provision@v2
        id: prov
        with:
          bundle-id: com.example.myapp
          profile-type: IOS_APP_STORE
          entitlements-in: ios/Runner/Runner.entitlements
          app-store-connect-key-id: ${{ secrets.ASC_KEY_ID }}
          app-store-connect-issuer-id: ${{ secrets.ASC_ISSUER_ID }}
          app-store-connect-private-key: ${{ secrets.ASC_PRIVATE_KEY_P8 }}
      - uses: ShintoKosei/apple-cross-action/actions/build-flutter-ios@v2
        id: build
        with:
          project-dir: .
          codesign-identity: "Apple Distribution"
          p12-base64: ${{ secrets.IOS_DIST_P12_BASE64 }}
          p12-password: ${{ secrets.IOS_DIST_P12_PASSWORD }}
          mobileprovision-file: ${{ steps.prov.outputs.mobileprovision-path }}
          entitlements-path: ${{ steps.prov.outputs.entitlements-path }}
      - uses: ShintoKosei/apple-cross-action/actions/verify@v2
        with: { path: "${{ steps.build.outputs.ipa-path }}", require-authentic-ui: "true", ui-stack: flutter }
      - uses: ShintoKosei/apple-cross-action/actions/upload-testflight@v2
        with:
          artifact-path: ${{ steps.build.outputs.ipa-path }}
          auto-build-number: "true"
          testflight-groups: "Internal QA"
          app-store-connect-key-id: ${{ secrets.ASC_KEY_ID }}
          app-store-connect-issuer-id: ${{ secrets.ASC_ISSUER_ID }}
          app-store-connect-private-key: ${{ secrets.ASC_PRIVATE_KEY_P8 }}
```

</details>

## 四、Action 可用参数一览（`@v2`）

全部 16 个 Action 统一基于零 npm 依赖 `node24` 运行时（`@v1` 继续保留兼容 `v1.8.x`），完整输入、输出与环境变量详见[全量参考手册](docs/REFERENCE.md)：

<details><summary><b>展开查看：全部 16 个 @v2 Action 核心参数与默认值速查表</b></summary>

| Action 分组 | 核心可用参数与默认值 | 作用说明 |
| :--- | :--- | :--- |
| **`actions/setup@v2`**（及根 `@v2`） | `accept-apple-sdk-license`（`"false"`）、`skip-sdk`（`"false"`）、`sdk-mode`（`"full"` \| `"minimal-stubs"`）、`sdk-cache-dir`、`sdk-major-version`（自动最新）、`deployment-target`（`"13.0"`）、`enable-ios`（`"false"`）、`enable-watchos` / `enable-tvos` / `enable-visionos` / `enable-all-apple-sdks`、`install-swift` / `swift-version`、`brew-deps`、`mirror-profile`（`"auto"` \| `"cn"`） | 装配并缓存五端 SDK（`schema=40`）或 `<1s` 免 CDN 路径、纯 Rust 核心、LLVM/Swift/Go/Zig 包装器与 Homebrew 依赖瓶 |
| **`actions/package@v2`**（macOS） | `app-name`、`bundle-id`、`version`（`"1.0.0"`）、`bundle-type`（`"app"` \| `"plugin"` \| `"framework"` \| `"binary"`）、`arm64-binary` / `x64-binary` / `universal`（`"false"`）、`app-bundle`、`icon-path`、`info-plist-extra`、`codesign-identity`（`"adhoc"`）、`p12-base64` / `p12-password` / `cert-sha1` / `windows-cert-thumbprint`、`entitlements-path`、`build-dmg`（`"true"`）、`build-pkg`、`build-xcframework`、`channels`（如 `"app-store,developer-id"`）、`notarize` / `notary-submission-id` | 剥离、对齐、签名、公证并打包 macOS `.app`、`.dmg`、Flat `.pkg`、`.clap`/`.vst3`/`.component`、`.xcframework.zip`、`.dSYM.zip`、CLI `binary` 与 Homebrew Cask |
| **`actions/package-ipa@v2`**（iOS） | `app-name`、`bundle-id`、`min-ios-version`（`"16.0"`）、`arm64-binary` / `app-bundle`、`icon-path`（自动生成不透明 RGB `@2x`/`@3x` 与 `CFBundleIcons`）、`info-plist-extra`、`allow-local-networking`（`"false"`）、`scene-delegate-class`、`resources-dir` / `frameworks-dir`、`codesign-identity`（`"adhoc"`）、`p12-*` / `cert-sha1` / `mobileprovision-*` / `entitlements-path` / `preserve-raw-entitlements`、`package-format`（`"ipa"` \| `"tipa"` \| `"both"`） | 组装、8B `stroff` 对齐、注入全尺寸不透明桌面图标与 Scene 桥接、自底向上签名并输出 `.ipa` / `.tipa` |
| **生态构建器**（`build-xcodeproj`、`build-flutter-ios`、`build-rn-ios`、`build-unity-apple`、`build-lean-rust`、`build-polyglot`、`setup-kotlin-native`、`package-miniapp`） | `project-path` / `project-dir`、`platform`（全部五端）、`arch`（`"arm64"` \| `"x86_64"` \| `"universal"`）、`runtime-profile`（`"auto"` \| `"turbo"` \| `"nano"` \| `"none"`）、`stack`（`"lean-rust"` \| `"lean-only"` \| `"rust-only"`）、`output-format`（`"xcframework"` \| `"dylib"` \| `"framework"` \| `"dmg"` \| `"ipa"`）、`build-mode`、`enable-native-assets`（`"true"`）、`auto-build-gen-snapshot`（`"auto"`）、`use-pch`、`kotlin-version`（`"2.5.0"`）、`engine` | 零 Mac 端到端构建 SwiftUI/SwiftPM、**Lean 4 + `#![no_std]` SIMD Rust**、Flutter（开箱即用 Release AOT + `hook/build.dart` + iOS 26+ SwiftUI）、RN/Expo、Unity、KMP 与小程序 |
| **验签、直传与粉碎**（`verify`、`provision`、`upload-testflight`、`cleanup-guard`） | `path`、`arches`、`require-signed`（`"true"`）、`require-authentic-ui`（`"false"`）、`ui-stack`；`bundle-id`、`profile-type`（`"IOS_APP_STORE"`）、`app-store-connect-key-id` / `issuer-id` / `private-key`；`artifact-path`、`auto-build-number`、`testflight-groups`、`whats-new`；`secret-paths`、`transient-dirs`、`shred-passes`（`"1"`） | 免 SDK 结构与反桩真 UI 校验、免钥匙串 ASC 自动签发、并发分片直传 TestFlight 以及 `node24` 无条件密钥覆写粉碎 |

</details>

## 五、🦀 全链路纯 Rust 核心（`v3.0.0`、`55` 子命令）、零 `lld` `Universal2` 直链引擎与 `Lean 4 + Rust` 零拷贝融合栈

`crates/apple-cross-core` 是**零 C 构建依赖、零外部 FFI crate** 的 5 成员纯 Rust 微工作区（`edition = "2024"`、**`rustc >= 1.85.0`** MSRV），内嵌 **7 颗免 `nvcc` CUDA / Vulkan / Apple Metal 3.1 硬件计算核函数**（桌面锁页显存 + **移动端零拷贝统一内存 `0x07` / `StorageModeShared` 与 ARMv8 `FEAT_SHA256` 硬件指令**）：**三级火箭 `Mega-Batch` GPU 编译器**（`sdk-symtab`、`-O1` 窥孔优化减 `12.1%` 指令，**`zlib`、`cJSON` 与 3.3 万行 `gumbo-parser` 100% 纯 GPU 直通**、`SDL3` `141/247` 文件 `48.4 万` IR）、**零 `.o` 落盘零 `ld64.lld` 内存直出 `MH_EXECUTE` 直链器（`gpu-direct-link` / `--direct-link`）**、**4 路一致 `gpu-prelink`**、**亚毫秒 `TCP_NODELAY` `gpu-daemon`**、**`lsp-bsp`** 零 Mac IDE 补全及 **6 链路着色器管线**：

```bash
# 1. 三目标构建：本机原生（Linux / Win 原生与 WSL2 / Termux / HarmonyOS 7）· WASI (+simd128, a-Shell) · iOS 原生 Mach-O
cargo build --release --manifest-path crates/apple-cross-core/Cargo.toml
RUSTFLAGS="-C target-feature=+simd128" cargo build --release --target wasm32-wasip1 --manifest-path crates/apple-cross-core/Cargo.toml
cargo build --release --target aarch64-apple-ios --manifest-path crates/apple-cross-core/Cargo.toml

# 2. 运行 71 项工作区单测、零 lld 内存直链对照构建、SourceKit-LSP/clangd 补全生成与 6 链路着色器自检
cargo test --workspace --release --locked --manifest-path crates/apple-cross-core/Cargo.toml
./crates/apple-cross-core/target/release/apple-cross-core gpu-build-project --spec project.json --ab-compare --direct-link
./crates/apple-cross-core/target/release/apple-cross-core lsp-bsp --project-dir . --platform ios --deployment-target 17.0
./crates/apple-cross-core/target/release/apple-cross-core shader-matrix --run-self-test
```

- **发版门禁快照（`v3.0.0`）**：5 成员纯 Rust + Lean 4 形式化验证工作区共 **`55` 项子命令** 与 **`16` 个 Action**（WASI `apple-cross-core.wasm` **`4.87 MiB` / `5,105,545 B`**；**物理 RTX 4090 路线 A 零 Clang `Universal2 .dmg`**：128-TU **WSL2 冷构建 `242.62 ms`** / **增量 `187.35 ms`**（Win NTFS `404.13 ms`，双端逐字节一致 `19,401 B` `8/8` 门禁），**400-TU 零 `lld` 直链 Win 墙钟 `178.43 ms`（内核 `54.77 ms` / 直链 `0.26 ms`）**；**三级火箭 + `rust-gpu-cc`（`rustc 1.101.0`）**：Lean 4 `bv_decide` `formal-verify`（`725,525` 用例）+ `LoongArch64`/`RISC-V 64` `ELF64` + **华为昇腾 Cube `16x16`** + **`xpu-cc` ONNX Opset 18（DirectML `88.96 MiB/s` `14.60x` / CUDA 13 `79.75 MiB/s` `12.62x` 零误差）** + **`rust-gpu-cc`（WSL2 阶段 B `15.05 ms` / A+B `36.11 ms`，Win 较 `cargo` 快 `4.12x`、省磁盘 `102x–165x`）**；**Rust `71 passed` 零告警**，`pytest` **`412 passed`（共 `414` 项、`0 failed`）**）。

### 🛡️ GitHub Actions Runner 与全宿主硬件级 GPU 加速及 SDK 合规支持矩阵

| Runner / 宿主机层级 | SDK 来源与合规性姿态 | 激活的硬件计算后端（`runner-probe`） | 对比官方 Action 的实测 / 预计加速优势 |
| :--- | :--- | :--- | :--- |
| **🍎 `macos-14` / `macos-15` 及本地 Mac（Apple Silicon M1–M4）** | **100% 复用预装官方 Xcode SDK（`0 B` 下载、免填 `accept-apple-sdk-license`、原生 Apple 宿主许可零顾虑）** | **`macos-metal` Apple Metal 3.1 零拷贝统一内存（`MTLStorageModeShared`）** + ARMv8 `FEAT_SHA256` | **零 `lld` `Universal2` 直链快 `39.21x`** *（沙盒实测）* · **零 `hdiutil`/钥匙串卡死** · **UMA GPU 核函数卸载快 `3x–8x`** *（预计）* |
| **🐧 `ubuntu-24.04` / `ubuntu-24.04-arm` 与 `windows-latest`（免费 CPU）** | 按需拉取官方 CLT（`accept-apple-sdk-license: "true"`，结束自动擦除）或 **`minimal-stubs` / `skip-sdk`** | 自动过滤软件模拟 Mesa `llvmpipe` Vulkan -> **`cpu-simd` 锁步指令集（`AVX-512`/`AVX2`+`SHA-NI` / `NEON`+`FEAT_SHA256`）** | **`0` macOS CI 账单（省 `10x` 计费倍率）** · **`SHA-NI` 签名快 `6.49x`** · **免挂载 8 门禁 `.dmg` 深验快 `31.62x`** *（沙盒实测）* |
| **🚀 Larger GPU Runner（`T4`/`L4`）与独显工作站（`RTX 4090`）** | 按需 CLT、`local-sdk-path` 或 `minimal-stubs` | **`linux-cuda` / `win-cuda` / `wsl2-cuda`（`PTX64 sm_75` 免 `nvcc`）** + **`ONNX CUDA 13 / DirectML`** | **第三级 `.c -> .dmg` 快 `6.30x–109.4x`** · **热显存改 1 行内核 `0.262 ms`（墙钟 `3.21 ms`）** · **DFA `2.35 GiB/s` & GPU SHA-256 `3.94 GiB/s`（CPU SHA-NI `27.32 GiB/s`）** *（RTX 4090 `1+5` 轮中位数）* |
| **🤖 Termux · 🏵️ 鸿蒙 7 · 📱 iOS/iPadOS `a-Shell`** | 端侧 `.sdk-shared-pool` 硬链池（省 `75%`；**Droidmony `1,674.6x`** `35.09 s -> 20.95 ms`）或 WASI sysroot | **`android-termux-vulkan`（`Adreno 840` `0x07` UMA）** · **`npu-qnn-hvx`（`vlut32`）** · **`ios-metal` UMA** + WASI `+simd128` | **`Adreno 840` DFA `0.3578 GiB/s`（较手机 CPU `2.54x` / 较桌面 PCIe Vulkan `26.50x`）** · **`128-TU` `.dmg` `70.63 ms` / `.ipa` `77.02 ms`** · **iDroid `27.2.1` `0` 崩溃且 `__enc_vault` `vault:OK`** *（一加 15 `SM8850` `1+5` 轮实测）* |

### ⚡ 整项目 GPU 关闭 vs GPU 开启构建速度对比（物理 NVIDIA RTX 4090 双端实测）

| 真实工程 / 构建管线阶段 | 关闭加速基线（GPU OFF） | 无独显 CPU SIMD / 多核 | 物理 **RTX 4090** 开启加速（`cuda` / `vulkan`） | 实测加速比 |
| :--- | :---: | :---: | :--- | :---: |
| **第三级 `0-.o` `0-lld` `.c → .dmg`（`Gumbo` / `400-TU`）** | `Gumbo-12` `429.62 ms`（`400-TU` `5,581 ms`） | **`400-TU` 内核 `54.77 ms`**（Win 墙钟 `178.43 ms`） | **RTX 4090 `wsl2-cuda` `Gumbo-12` `67.55 ms`（`6.30x`）** · **内存零 `lld` 直链 `0.26–0.30 ms`** | **🚀 `6.30x`–`109.4x`** |
| **`TCP_NODELAY` `gpu-daemon` 亚毫秒级增量重编** | `159.19–2,326 ms`（冷启） | **WSL2 内核 `0.262 ms`**（CLI 墙钟 `3.21 ms`） | **WSL2 心跳 `1.06 ms` / 改 1 行墙钟 `3.21 ms`** · **Win NTFS 内核 `4.91 ms`（墙钟 `30.04 ms`）** | **🚀 `20.8x`–`70.8x`** |
| **`rust-gpu-cc`（`rustc 1.101.0` MIR → `Universal2 .dmg`）** | `cargo --release`：Win `508.91 ms` / WSL2 `54.66 ms` | **WSL2 阶段 B `15.05 ms`**（Termux `SM8850` `18.12 ms`） | **A+B WSL2 `36.11 ms`（`1.51x`）/ Win `123.39 ms`（`4.12x`，阶段 B `13.11x`）** · **省磁盘 `102x–165x`** | **🚀 `1.51x`–`13.11x`** |
| **L1 4 MiB DFA + 16 MiB `codesign` 与 ONNX 双 EP** | ORT CPU `228.8–236.1 ms`（49 文件真实 C99） | **i9-13900KF `SHA-NI` `27.32 GiB/s`**（`0.57 ms`） | **RTX 4090 `win-cuda` DFA `1.66 ms`（`2.347 GiB/s`，`2.29x` CPU）** · **ONNX DirectML `15.67 ms`（`14.60x`）/ CUDA `18.71 ms`（`12.62x`）** | **🚀 `2.29x`–`14.60x`** |
| **8-SDK 冷合成、L2 机器码编码与 Swift DAG** | `2m 31s`（`2 GiB` 爆盘） | **Droidmony 8-SDK `35.09 s -> 20.95 ms`（`1,674.6x`）** | **RTX 4090 `wsl2-cuda` L2 `9,362.5 TU/s`（`1.86M ops/s`）** · **128 文件 Swift DAG WSL2 `0.38 ms` / Win `0.59 ms`** | **🚀 `20x`–`1,674.6x`** |

<details><summary><b>展开查看：独立全平台 GPU 与着色器编译能力矩阵（macOS Apple Silicon · Linux · Windows Native · WSL2 · Android · HarmonyOS · iOS）</b></summary>

| 着色器 / GPU 编译链路 | 🍎 macOS (`macos-14`/`15` M1–M4) | 🐧 Linux (`x86_64`/`arm64`) | 🪟 Windows Native (`MSVC`) | 🐧 WSL2 (`GPU-PV`) | 🤖 Android (`Termux`) | 🏵️ HarmonyOS 7 (`musl`) | 📱 iOS/iPadOS (`a-Shell` WASI / 原生) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **`GLSL -> SPIR-V` (`0x07230203`)** | ✅ 内置纯 Rust + MoltenVK / `glslc` | ✅ 内置纯 Rust + `glslc` + **Vulkan 实跑** | ✅ 内置纯 Rust + `glslc` + **`win-vulkan` 实跑** | ✅ 内置纯 Rust + `glslc` + Vulkan | ✅ 内置纯 Rust + `libvulkan.so` 实跑 | ✅ 内置纯 Rust + `libvulkan.so` 实跑 | ✅ 内置 WASI 纯 Rust（`0.80 ms` 零子进程） |
| **`HLSL -> SPIR-V` (`[numthreads]` CS 6.0)** | ✅ 内置纯 Rust + `dxc` / Metal 转换器 | ✅ 内置纯 Rust + `dxc` + **Vulkan 实跑** | ✅ 内置纯 Rust + `dxc` + **`win-vulkan` 实跑** | ✅ 内置纯 Rust + `dxc` + Vulkan | ✅ 内置纯 Rust + `libvulkan.so` 实跑 | ✅ 内置纯 Rust + `libvulkan.so` 实跑 | ✅ 内置 WASI 纯 Rust（`0.04 ms` 零子进程） |
| **`SPIR-V -> MSL`（Apple Metal 3.1 `.metal`）** | ✅ 内置纯 Rust SSA + 原生 Metal 3.1 | ✅ 内置纯 Rust SSA 反编译 + `spirv-cross` | ✅ 内置纯 Rust SSA 反编译 + `spirv-cross` | ✅ 内置纯 Rust SSA 反编译 + `spirv-cross` | ✅ 内置纯 Rust Metal 3.1 生成器 | ✅ 内置纯 Rust Metal 3.1 生成器 | ✅ 内置 WASI 纯 Rust（`0.10 ms` 零子进程） |
| **`MSL -> AIR`（Darwin `0x0B17C0DE` `.air`）** | ✅ **原生 `xcrun metal`** + 内置 `air64` | ✅ `llvm-as` `air64` 位码（`2.2 KB`）+ 内置 | ✅ 自动探测官方 `metal.exe` + `llvm-as` `air64` | ✅ 跨 `/mnt/c` 调 `metal.exe` + `llvm-as` `air64` | ✅ Termux `llvm-as` `air64` + 内置位码 | ✅ Harmonybrew `llvm-as` `air64` + 内置 | ✅ 内置 WASI 纯 Rust `0x0B17C0DE` 位码合成 |
| **`AIR -> metallib`（Apple `MTLB` `.metallib`）** | ✅ **原生 `xcrun metallib`** + 纯 Rust `MTLB` | ✅ 内置纯 Rust `MTLB` 封包器（含 `SHA-256`） | ✅ 自动探测 `metallib.exe` + 内置 `MTLB` 封包 | ✅ 跨 `/mnt/c` `metallib.exe` + 内置 `MTLB` | ✅ 内置纯 Rust `MTLB` 封包 + 运行时桥接 | ✅ 内置纯 Rust `MTLB` 封包 + 运行时桥接 | ✅ 内置 WASI `MTLB` 封包 + `MTLDevice` 桥接 |
| **`CUDA (.cu) -> PTX`（免 `nvcc` `sm_75`）** | ✅ 免 `nvcc` Clang `nvptx64` + 内置纯 Rust | ✅ 免 `nvcc` `clang -x cuda` + 内置纯 Rust | ✅ 免 `nvcc` Win Clang `nvptx64` + 内置纯 Rust | ✅ 免 `nvcc` Clang `nvptx64` + 内置纯 Rust | ✅ Termux Clang `nvptx64` + 内置纯 Rust | ✅ Harmonybrew Clang `nvptx64` + 内置纯 Rust | ✅ 内置 WASI 纯 Rust PTX64 生成（`0.07 ms`） |
| **`三级火箭零 lld 直链 + 7 颗 GPU 核函数`** | ✅ **`macos-metal` Metal 3.1 UMA** + `FEAT_SHA256` | ✅ `cuda` / `vulkan` / `cpu-simd` | ✅ **RTX 4090 `win-cuda` + Winsock** | ✅ **RTX 4090 `wsl2-cuda`（`2.25 ms`）** | ✅ **`Adreno 840` UMA（`0.3578 GiB/s`）+ SHA2（`4.27 GiB/s`）** | ✅ `harmonyos-vulkan` UMA（无头安全守卫）+ SHA2 | ✅ **`ios-metal` UMA** + WASI `simd128` |

</details>
## 六、三层能力与凭据边界声明

| 能力层级 | 所需凭据 | 支持能力 | 明确边界 |
| :--- | :--- | :--- | :--- |
| **默认层级（零密钥）** | 无（纯 Rust `codesign` 自签名） | 30 门语言 + Wasm2C 原生 AOT五端编译、自签名、打包 `.dmg`/`.pkg`/`.ipa`/`.tipa`/`.xcframework`、8 门 DMG 与反桩真 UI 校验 | **不可**直接上传 App Store 或直装未越狱实体 iPhone（需经 AltStore/SideStore 或第一层重签） |
| **可选第一层（证书签名）** | `.p12`（密码或 Windows 证书库）+ `.mobileprovision` | 正式 Developer ID 与 Apple Distribution / Ad-Hoc / Development 签名（`cert-sha1`）、实体 iPhone 安装、Gatekeeper 就绪 `.app`/`.dmg`/`.pkg` | 不含云端公证与 TestFlight 直传（需叠加第二层） |
| **可选第二层（ASC `.p8` API）** | App Store Connect API `.p8` 密钥（兼容 `APPSTORE_*` 别名） | 纯 Rust `asc-jwt`、macOS 公证与装订（`notary-submission-id`）、免钥匙串自动签发描述文件（`actions/provision`）、并发直传 TestFlight（`actions/upload-testflight`）、无条件密钥粉碎（`actions/cleanup-guard`） | 需具备有效 Apple Developer Program 会员资格 |

## 七、完整文档、姊妹仓与开源许可

- **[全量参考手册](docs/REFERENCE.md)** — 全部 16 个 Action（`@v2`，兼容 `@v1`）输入输出、`apple-cross` 与纯 Rust `apple-cross-core` CLI、5 大非 Mac 宿主平台（含 Windows 原生与 WSL2 双轨共 6 种运行环境，覆盖 `🏵️ HarmonyOS 7 PC 与手机` 与双轨 `📱 iOS/iPadOS a-Shell`）、多生态构建与 TestFlight / 公证 / `cleanup-guard`。
- **[工程发现与实测台账](docs/ENGINEERING-NOTES.md)** — 全量工程发现归档、容器运行环境边界说明、HarmonyOS 7 与 `📱 iOS/iPadOS a-Shell` 双轨实机审计及完整 25 项（28 件独立 SHA-256）`.dmg` 与 iOS/watchOS/音频产物 SHA-256 台账。
- **[版本更新日志](CHANGELOG.md)** — 完整中英双语发布历史（`v3.0.0` 至 `v1.0.0`）。

| 场景需求 | 推荐仓库 | 许可证 |
| :--- | :--- | :---: |
| 零 Mac 五端编译、签名、公证、全格式打包、8 门 DMG/反桩校验与 TestFlight 直传 | [**`ShintoKosei/apple-cross-action`**](https://github.com/ShintoKosei/apple-cross-action)（本仓） | `Apache-2.0` |
| 面向 `📱 iOS/iPadOS a-Shell` 与 WASI 的精简 LLVM/Clang/LLD `wasm32-wasip1` 工具链 | [**`ShintoKosei/llvm-apple-wasi`**](https://github.com/ShintoKosei/llvm-apple-wasi) | `Apache-2.0 WITH LLVM-exception` |
| 无头真 iOS / macOS 虚拟机启动、实时 UI 树/截屏/音频 E2E 或 CocoaPods `xcodebuild` | [**`ShintoKosei/xcode-linux-arm-action`**](https://github.com/ShintoKosei/xcode-linux-arm-action) | `GPL-3.0-only` |

> **兼容性与开源许可**：GitHub Marketplace 注册名称为 **Apple Cross-Compile & DMG/IPA Packager (Linux)**（原名 `ShintoKosei/macos-cross-action`，永久 `301` 重定向、`macos-cross` CLI 与 `@v1` 浮动标签与 `@v2` 同步保留可用）。零 npm 依赖（`runs.using: "node24"`）、零苹果专有二进制再分发，统一由纯 Rust + WASI 核心引擎（`crates/apple-cross-core` `v3.0.0`）驱动。本项目基于 [`Apache-2.0`](LICENSE) 协议开源（[`NOTICE`](NOTICE) · [`SECURITY.md`](SECURITY.md)）。设置 `accept-apple-sdk-license: "true"` 即表示确认接受 [Apple Xcode and Apple SDKs Agreement](https://www.apple.com/legal/sla/docs/xcode.pdf)；任务结束时 `dist/post.mjs` 与 `actions/cleanup-guard` 会无条件擦除临时 SDK 与全部签名密钥。
