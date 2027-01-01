# apple-cross-action

**Zero Mac, Zero Xcode, Zero Secrets — Build, Sign, Package, Verify & Ship Apps for All 5 Apple OSes Across 5 Non-Mac Host Platforms.**

**English** · [简体中文](README.zh-CN.md)

| Category | Status & Supported Acceleration Backends |
| :--- | :--- |
| **CI & Release** | [![CI](https://img.shields.io/github/actions/workflow/status/ShintoKosei/apple-cross-action/ci.yml?branch=main&logo=githubactions&logoColor=white&label=CI)](https://github.com/ShintoKosei/apple-cross-action/actions/workflows/ci.yml) [![Rust Core](https://img.shields.io/github/actions/workflow/status/ShintoKosei/apple-cross-action/rust-core.yml?branch=main&logo=rust&logoColor=white&label=Rust%20Core)](https://github.com/ShintoKosei/apple-cross-action/actions/workflows/rust-core.yml) [![Release](https://img.shields.io/github/v/release/ShintoKosei/apple-cross-action?display_name=tag&logo=github&logoColor=white&label=Release)](https://github.com/ShintoKosei/apple-cross-action/releases) [![Marketplace](https://img.shields.io/badge/Marketplace-apple--cross--action-2563EB?logo=githubactions&logoColor=white)](https://github.com/marketplace/actions/macos-cross-compile-dmg-packager-linux) [![License: Apache-2.0](https://img.shields.io/badge/License-Apache--2.0-2563EB?logo=apache&logoColor=white)](LICENSE) |
| **GPU & WASI** | [![CUDA PTX64](https://img.shields.io/badge/GPU-CUDA%20PTX64-76B900?logo=nvidia&logoColor=white)](docs/REFERENCE.md) [![Vulkan SPIR-V + UMA](https://img.shields.io/badge/GPU-Vulkan%20SPIR--V%20%2B%20UMA-AC162C?logo=vulkan&logoColor=white)](docs/REFERENCE.md) [![Apple Metal 3.1](https://img.shields.io/badge/GPU-Metal%203.1%20UMA-1D1D1F?logo=apple&logoColor=white)](docs/REFERENCE.md) [![WASI simd128](https://img.shields.io/badge/WASI-simd128-654FF0?logo=webassembly&logoColor=white)](https://github.com/ShintoKosei/llvm-apple-wasi) |
| **NPU / TPU / Formal** | [![xpu-cc ONNX Opset 18](https://img.shields.io/badge/NPU-ONNX%20Opset%2018%20%7C%20HVX-0F766E)](https://github.com/ShintoKosei/xpu-cc) [![Ascend Da Vinci Cube](https://img.shields.io/badge/Ascend-Cube%2016x16-C2410C)](https://github.com/ShintoKosei/xpu-cc) [![Cloud TPU Pallas](https://img.shields.io/badge/TPU-Pallas%20MXU-1D4ED8)](https://github.com/ShintoKosei/xpu-cc) [![Lean 4 bv_decide](https://img.shields.io/badge/Formal-Lean%204%20bv__decide-4F46E5)](formal/VerifiedBackend.lean) |

Compile, sign, and package **30 languages + Universal `Wasm2C` AOT** (covering all 6 compilation paradigms: **Swift/Clang, LLVM Native, C99 Transpilers, Native Widgetsets, Managed VMs/BEAM, and Functional/Scientific**) into installable **macOS (`.dmg`/`.pkg`)**, **iOS/iPadOS (`.ipa`/`.tipa`)**, and **watchOS / tvOS / visionOS** artifacts directly on **Linux, Windows, Android, HarmonyOS, iPhone/iPad, or native GitHub `macos-14`/`macos-15` Runners (with Apple Metal 3.1 UMA Hardware GPU acceleration)** — works out of the box with zero Apple account/certificates, or optional `.p12`/`.p8` for signing, notarization, and TestFlight.

> **5 Non-Mac Host Platforms + Native `macos-14`/`15` Hardware GPU Mode** (`Linux` · `Windows (Native & WSL2)` · `Android Termux` · `HarmonyOS 7` · `📱 iOS/iPadOS a-Shell` · **`🍎 macOS Apple Silicon Metal 3.1 UMA`**) × **5 Apple Targets** (`macOS` · `iOS/iPadOS` · `watchOS` · `tvOS` · `visionOS`) × **30 Languages + `Wasm2C` Long-Tail Closure** — powered by pure-Rust **`apple-cross-core`** (`v3.0.0` / `@v3` & `@v2`, **`55` subcommands**, **`16` Actions**).

## 1. Core Pipeline & Five-Host × Five-OS Matrix

```mermaid
flowchart LR
    S["1. Setup<br/>5-OS SDK (schema=40)<br/>skip-sdk / Rust Core"] --> B["2. 30-Lang + Wasm2C + GPU<br/>CUDA/Vulkan/Metal Mega-Batch & Daemon<br/>Swift / Lean 4 / MoonBit / Elixir / Rust..."]
    B --> P["3. Zero-lld Direct Link & Pack<br/>MH_EXECUTE / .dylib / .framework / dyld3+4<br/>Pure-Rust codesign · WASI batch · .dmg"]
    P --> V["4. Verify & Ship<br/>8-Gate DMG & Anti-Stub UI<br/>Notary & TestFlight<br/>cleanup-guard Shred"]
```

| Host Platform (5 Non-Mac + Native Mac GPU) | Target Apple OSes (`schema=40`) | Key Toolchain, SDK Compliance & Hardware GPU Highlights | Privilege |
| :--- | :--- | :--- | :---: |
| **🐧 Linux (`x86_64` & `arm64`)** | All 5 OS + Simulators | Full 30-language + Wasm2C parity (incl. Lean 4, MoonBit, Nim, Odin, Elixir BEAM, Haskell, OCaml): Swift 6.4+, LLVM `21->18`, Flutter, RN/Expo, KMP, `.NET`, Godot, Unity, Electron | Zero |
| **🪟 Windows (Native NTFS & WSL2)** | All 5 OS + Simulators (`ReparsePoint == 0`) | **Native (`--native`)**: Win64 LLVM + Rust/PE `.exe` shims, Cert Store, virtual `.framework` symlinks; **WSL2 (`ext4`)**: full Linux parity (Swift 6.4+, KMP, Flutter) | **Zero UAC / Zero Dev Mode** |
| **🤖 Android Termux (`aarch64`)** | All 5 OS + Simulators (`17.6s` cold) | Termux LLVM 21 + Rust drivers, **Turnip/Adreno/Mali Vulkan `0x07` UMA + ARMv8 SHA2/NEON**, Go/Swift/Expo/Godot *(no `aarch64` KMP)* | Unrooted build |
| **🏵️ HarmonyOS 7 PC & Phone (`ohos-musl`)** | All 5 OS + Simulators (`30.1s` cold / `0.02s` warm) | Dynamic `musl` Rust, Harmonybrew LLVM 23 + `ld64.lld`, **Mobile Vulkan `0x07` UMA + ARMv8 SHA2/NEON**; auto `wasmtime` WASI fallback | Zero Root |
| **📱 iOS/iPadOS a-Shell (Dual-Track)** | All 5 OS + Simulators | **Track A (App Store WASI)**: `+simd128` 16B DFA + `clang-apple.wasm`/`ld64-lld.wasm`; **Track B (Native)**: **`ios-metal` Zero-Copy UMA + ARMv8 SHA2** | App Sandbox / SSH |
| **🍎 macOS Runner (`macos-14`/`15` M1–M4)** | All 5 OS + Simulators (`0s` native SDK) | **Zero SDK Compliance Worry** (`0 B` CDN fetch; reuses pre-installed Xcode SDKs without `accept-apple-sdk-license`) + **`macos-metal` Metal 3.1 UMA Hardware GPU**, Zero-`lld` `Universal2` (`39.2x`), zero-Keychain `codesign` & mountless `.dmg` (no `hdiutil` hangs — faster than official actions) | Native Mac EULA |

- **All 5 Apple Targets + HomeView**: Produces `macOS` (`arm64`/`x86_64`/Universal2 `.app`/`.dmg`/Flat `.pkg`/`.clap`/`.vst3`/`.component`/CLI `binary`), `iOS`/`iPadOS`, `watchOS`, `tvOS`, `visionOS`, and multi-slice `.xcframework`. Generated iOS `27.2+` WidgetKit `.appex` extensions and audio/video bundles natively support **Apple HomeView** with zero additional SDK required.
- **Production Proof**: [`ShintoKosei/Opuix`](https://github.com/ShintoKosei/Opuix) migrated to free `ubuntu-24.04` runners, cutting its signed native macOS `.dmg` from **`67.41 MiB`** to **`10.89 MiB`** (`11.06 MiB` macOS `.dmg` + `12.12 MiB` iOS `.ipa`) with zero macOS CI minutes.

## 2. Unified 30-Language (+ `Wasm2C` Long-Tail) `macOS (.dmg / .pkg)` & `iOS (.ipa)` Support Matrix

**Legend**: **`🟢 Verified`** (live UI pixel-verified, `0` crashes) · **`✅ Native`** (real upstream repo compiled & 8/8 deep-gate pass) · **`🧪 SDK-Gate`** (`MacOSX.sdk`/`iPhoneOS.sdk` + 8-gate verified in sandbox; locked to real upstream repo gate `verify-polyglot-oss --strict-real-project`) · **`🧬 Bridge`** (`arm64-kmp-bridge` or WASI `mobile-bridge` relink). *(🍎 `macos-14`/`15` supports all 30 natively w/ Metal 3.1 GPU.)*

| Language & Representative Projects (`.dmg` / `.pkg` / `.ipa`) | 🐧 Linux | 🪟 Windows (Native / WSL2) | 🤖 Android Termux | 📱 iOS/iPadOS (a-Shell / Native Shell) |
| :--- | :---: | :---: | :---: | :---: |
| **🧡 Swift** — `SwiftFormat` · `Element X` · `WatchNotes` *(`.dmg` / `.ipa` / watchOS)* | 🟢 `.dmg` · ✅ `.ipa` | 🧬 `.bc` / ✅ WSL2 | ✅ Native Swift 6 | 🧬 a-Shell `.bc` / ✅ Native |
| **💙 Objective-C** — `KnockKnock` · `VLCPlayer (MobileVLCKit 3.7)` *(`.dmg` / `.ipa`)* | 🟢 `.dmg` & `.ipa` | 🟢 Native & WSL2 | 🟢 `.dmg` & `.ipa` | ✅ a-Shell WASI & Native |
| **⚙️ C (CMake)** — `SDL3 Snake` *(5-OS `.ipa` · `Universal2 .dmg` · `6-Slice .xcframework`)* | 🟢 5-OS All Pass | 🟢 Native & WSL2 | 🟢 5-OS All Pass | 🟢 a-Shell WASI & Native |
| **🎮 C++ / ObjC++** — `Dear ImGui Metal` · `DISTRHO / CLAP` *(`.dmg` / `.pkg` / `.vst3` / `.clap`)* | ✅ `.dmg` & `.pkg` | ✅ Native & WSL2 | ✅ `.dmg` & `.pkg` | ✅ a-Shell WASI & Native |
| **🦀 Rust** — `Dioxus TodoMVC` · `Tauri v2` · `Bevy 2D` *(`Universal2 .dmg` / `.ipa`)* | 🟢 `.dmg` & `.ipa` | 🟢 Native & WSL2 | 🟢 `.dmg` & `.ipa` | 🧬 a-Shell `.bc` / ✅ Native |
| **⚡ Zig** — `ZLS` · `PacmanZig (Sokol Metal)` *(`Universal2 .dmg` / `.ipa`)* | 🟢 `.dmg` & `.ipa` | 🟢 Native & WSL2 | 🟢 `.dmg` & `.ipa` | 🧬 a-Shell `.bc` / ✅ Native |
| **🐹 Go (CGO)** — `Fyne Demo` *(`Universal2 .dmg` / `.ipa`)* | 🟢 `.dmg` & `.ipa` | 🟢 Native & WSL2 | 🟢 `.dmg` & `.ipa` | 🧬 a-Shell `.a` / ✅ Native |
| **💜 Kotlin / KMP & CMP** — `Opuix Gallery` · `PeopleInSpace` *(`.dmg` / `.ipa`)* | 🟢 x64 · 🧬 ARM64 | 🧬 `.bc` / 🟢 WSL2 | 🧬 ARM64 KMP Bridge | 🧬 a-Shell `.bc` & Bridge |
| **☕ Java 21 (`jlink`)** — `LibGDX SuperJumper` *(30-Mach-O `.dmg` / Flat `.pkg`)* | ✅ `.dmg` & `.pkg` | ✅ Native & WSL2 | ✅ OpenJDK 21 `jlink` | 🧬 a-Shell JLI Bridge |
| **🟣 C# / F# (.NET 11)** — `Avalonia SimpleToDo` *(18-Mach-O `Universal2 .dmg` / AOT `.ipa`)* | ✅ `.dmg` & `.ipa` | ✅ Native & WSL2 | ✅ ARM64 AOT Pack | 🧬 a-Shell AOT Bridge |
| **🌐 TypeScript / JS** — `Expo RN` · `Electron` · `Bun` · `2048` *(`.dmg` / `.pkg` / `.ipa`)* | 🟢 `.dmg` / `.pkg` / `.ipa` | 🟢 Native & WSL2 | 🟢 `2048` · ✅ Expo | ✅ MiniApp · 🧬 RN Bridge |
| **🐍 Python 3.13** — `BeeWare Toga` *(88-Mach-O `Universal2 .dmg` / `.ipa`)* | ✅ `.dmg` & `.ipa` | ✅ Native & WSL2 | ✅ Python 3.13 Pack | 🧬 a-Shell Py3.13 Bridge |
| **🐦 Dart / Flutter** — `LocalSend` · `Autonitor (AOT + hook/build.dart + iOS 26 SwiftUI)` *(`.dmg` / `.ipa`)* | 🟢 `.dmg` & `.ipa` | ✅ `.dmg` / 🟢 WSL2 | 🟢 `.dmg` & `.ipa` | 🧬 a-Shell / ✅ Native |
| **🤖 Godot 4 & 🕹️ Unity 6** — `Dodge the Creeps` · `Daggerfall` · `Unity 6000` *(`.dmg` / `.ipa`)* | 🟢 `.dmg` & `.ipa` | ✅ Native / 🟢 WSL2 | ✅ Template & IL2CPP | 🧬 a-Shell `.pck` / IL2CPP |
| **∀ Lean 4 + 🦀 SIMD Rust** — `TelegramSyncCore` · `SyncVault` *(`.dmg` / `.ipa` / `.xcframework`)* | ✅ `41.1x` Zero-`lld` | ✅ Native & WSL2 | ✅ Native C99 + SIMD | ✅ a-Shell WASI & Native |
| **🌙 Lua 5.4 / Luau** — `Stabyourself/mari0` · `love2d/love` *(`13.4 MiB .dmg` · `125 KB .ipa`)* | ✅ `.dmg` & `.ipa` | ✅ `.dmg` / ✅ WSL2 | 🧪 `.love` + Zero-`lld` | ✅ a-Shell WASI & Native |
| **🥮 MoonBit** — `moonbit-community/cmark.mbt` *(Zero-Clang Dual-IR C99 `Universal2 .dmg` / `.ipa`)* | ✅ `.dmg` (`3.50x`/`5.74x`) | 🧪 Native & ✅ WSL2 | 🧪 C99 + Zero-`lld` | ✅ a-Shell WASI `Universal2` |
| **👑 Nim** — `treeform/jsony` · `nimble` *(`--mm:orc` 47.9K-line Auto-PCH `nimcache` `.dmg`)* | ✅ `.dmg` (`1.84x`/`21.5x`) | 🧪 Native & ✅ WSL2 | 🧪 Native Nim C99 | ✅ a-Shell WASI `Universal2` |
| **🔷 V (`vlang`)** — `vlang/v` · `vlang/ui` *(`v -os macos` 503KB Darwin C99 `Universal2 .dmg`)* | ✅ `.dmg` (`1.90x`/`23.2x`) | 🧪 Native & ✅ WSL2 | 🧪 Native V C99 | ✅ a-Shell WASI `Universal2` |
| **🔱 Odin** — `odin-lang/examples` *(108-Obj `darwin_arm64/amd64` `Universal2 .dmg`)* | ✅ `.dmg` (`1.40x`/`1.69x`) | 🧪 Native & ✅ WSL2 | 🧬 LLVM `.bc`/`.o` | 🧬 a-Shell `.bc` / 🧪 Native |
| **🔴 D (`LDC2`) & 💎 Crystal** — `dlang/undeaD` · `Dplug` *(Zero-Clang `-betterC` `Universal2 .dmg`)* | ✅ `.dmg` (`2.63x`/`4.86x`) | 🧪 Native & ✅ WSL2 | 🧬 LDC2 LLVM `.o` | 🧬 a-Shell `.bc` Relink |
| **♦️ Ruby / mruby** — `mruby/mruby` · `Taylor` *(`mrbc` RiteVM `RITE0300` Zero-Clang `Universal2 .dmg`)* | ✅ `.dmg` (`2.72x`/`5.72x`) | 🧪 Native & ✅ WSL2 | 🧪 Native `mrbc` C99 | ✅ a-Shell WASI `Universal2` |
| **🐘 PHP** — `crazywhalecc/static-php-cli` · `NativePHP` *(`182 KB` PHAR + `micro.sfx` Flat `.pkg`)* | ✅ `.pkg` (`1.76x`/`3.58x`) | 🧪 Native & ✅ WSL2 | 🧪 `spc` PHAR Pack | ✅ a-Shell WASI Pack |
| **💎 Scala 3 & Clojure** — `scala/scala3-example-project` *(`scalac 3.10` + Zero-`lld` JLI `.pkg`)* | ✅ `.pkg` (`1.34x`/`4.20x`) | 🧪 Native & ✅ WSL2 | 🧪 OpenJDK 21 JAR | 🧬 a-Shell JLI Bridge |
| **💧 Elixir / Erlang & Gleam** — `elixir-plug/plug_crypto` *(6 `.beam` + NIF `.so` + `allow-jit` `.dmg`)* | ✅ `.dmg` (`1.31x`/`3.39x`) | 🧪 Native & ✅ WSL2 | 🧪 BEAM + NIF `.so` | ✅ a-Shell BEAM Pack |
| **λ Haskell (GHC)** — `haskell/filepath` · `shellcheck` *(GHC `-fllvm` + SDK `libiconv` `.dmg`)* | ✅ `.dmg` (`1.13x`/`1.97x`) | 🧬 `.bc` / ✅ WSL2 | 🧬 LLVM `.bc` + RTS | 🧬 a-Shell `.bc` Relink |
| **🏛️ FreePascal (Lazarus)** — `Xor-el/HashLib4Pascal` · `lazpaint` *(`fpc` Mach-O + `Cocoa` `.dmg`)* | ✅ `.dmg` (`Cocoa` 8/8) | 🧪 Native & ✅ WSL2 | 🧬 FPC `.o` + `ld64` | 🧬 a-Shell `.bc` Relink |
| **🐫 OCaml & λ Scheme** — `bcpierce00/unison` · `gambit/gambit` *(Zero-Clang `-output-obj` & `gsc` `.dmg`)* | ✅ `.dmg` (`3.26x`/`5.49x`) | 🧪 Native & ✅ WSL2 | 🧪 C99 & `Caml1999X` | ✅ a-Shell WASI `Universal2` |
| **📐 Fortran / Julia / R** — `Reference-LAPACK/lapack` *(9-TU Dual-IR BLAS + `Accelerate` `.dmg`)* | ✅ `.dmg` (`6.66x`/`8.67x`) | 🧪 Native & ✅ WSL2 | 🧪 `f2c`/`flang` BLAS | ✅ a-Shell C99 BLAS |
| **🕸️ Wasm2C Native AOT** — `WebAssembly/wabt` *(Zero-Clang Dual-IR `.wasm -> C99` `.dmg` / `.ipa`)* | ✅ `.dmg` (`3.19x`) & `.ipa` | 🧪 Native & ✅ WSL2 | 🧪 `wasm2c` + Zero-`lld` | ✅ a-Shell WASI `Universal2` |
| **🛡️ Hardened & Obfuscated** — `adamyaxley/Obfuscate` *(LLVM `-fpass-plugin` + `__DATA,__enc_vault`)* | ✅ `.dmg` & `.ipa` (`0` leak) | ✅ Native & WSL2 | ✅ Section Cipher | ✅ a-Shell WASI & Native |

<details><summary><b>Expand: Verified Artifact Sizes, Arch Slices, HarmonyOS 7 Ledger & 8-Gate / Live UI Audit Notes (29 macOS .dmg/.pkg + 18 iOS/watchOS/Audio Targets)</b></summary>

- **🍎 macOS 8/8 Mountless Deep-Gate Ledger (`29` Unique SHA-256 `.dmg` / Flat `.pkg` Artifacts)**: `SwiftFormat` (`Universal2` `3.33 MiB`), `KnockKnock` (`Universal2` `3.05 MiB`, `54` `.m`), `SDL3 Snake` (`Universal2` `2.29 MiB`, built on Linux/WSL2/HarmonyOS 7/`a-Shell`), `Dear ImGui Metal` (`Universal2` `1.20 MiB`), `Dioxus TodoMVC` (`3.79 MiB`) / `Bevy 2D` (`34.09 MiB`) / `Tauri v2` (`0.52 MiB`), `ZLS` (`2.66 MiB`) / `PacmanZig` (`0.62 MiB`), `Fyne Demo` (`22.86–23.21 MiB`), `Opuix Gallery` (`11.06 MiB` CMP Skiko Metal), `LibGDX SuperJumper` (`34.80 MiB`, `30` Mach-Os), `Avalonia SimpleToDo` (`52.17 MiB`, `18` Universal2 Mach-Os), `Electron Quick Start` (`118.25 MiB`, `14` virtual `.framework` symlinks `ReparsePoint == 0`) / `Bun 1.5 Marked` (`67.90 MiB` `.dmg` + Flat `.pkg`, `__BUN` zero-truncation) / `nsh-miuix` (`20.18 MiB`) / `Game 2048` (`0.65 MiB`), `BeeWare Toga` (`28.94 MiB`, `88` Mach-Os), `LocalSend` (`22.12 MiB`) / `Godot 4 Dodge the Creeps` (`58.19 MiB`), `Daggerfall Unity` (`50.49 MiB`) / `UltraStar Play` (`218.27 MiB`) / `Mari0 LÖVE` (`13.44 MiB`), `DISTRHO / ClapSawDemo` (`.clap` `90 KB` / `.vst3` `62 KB` / `.component` `49 KB` Flat `.pkg`), and `TelegramSyncCore / SyncVaultCore` (Zero-`lld` `Universal2` `26.5 KB` `.dmg` + `272 KB` 5-OS 6-Slice `.xcframework`).
- **📱 iOS / watchOS / HarmonyOS 7 (`14/18` Live Cold-Boot UI `🟢 Verified` on ARM64 iOS `27.2.1`, `0` Crashes)**: `LocalSend` (`35.66 MiB` AOT `.ipa`, Linux/WSL2/Termux/**HarmonyOS 7** `🟢`), `Opuix` (`12.12 MiB` `.ipa` `🟢` + ARM64 KMP Bridge `🧬`), `PeopleInSpace` (`10.28 MiB` `.ipa` `🟢` + ARM64 KMP Bridge `🧬`), `ExpoNavigation` (`7.32 MiB` 3-Tab `.ipa`, Linux/Win `🟢`, Termux/OHOS `F51` `✅`), `Tauri v2` (`1.59 MiB` `.ipa`, Termux/HarmonyOS 7 `🟢`), `Dioxus TodoMVC` (`1.60 MiB` `.ipa`, Termux/HarmonyOS 7 `🟢`), `Godot 4 Demo` (`23.58 MiB` `.ipa`, Linux/WSL2 `🟢`, `F50` mobile SceneBridge), `SDL3` (all 5 hosts incl. **HarmonyOS 7** & **`a-Shell` WASI** `🟢`), `Fyne` (Linux/Win/Termux `🟢`), `PacmanZig` (`319 KB` `.ipa`, Termux/HarmonyOS 7 `🟢`), `VLCPlayer` (`16.46 MiB` real `MobileVLCKit 3.7.5`, Termux/HarmonyOS 7 `🟢`), `Game 2048` (`712 KB` `.ipa`, Termux/HarmonyOS 7 `🟢`), `Unity 6000 RealGame` (`25.81 MiB` `.ipa`, **`~48 FPS`** live 3D + touch `🟢`), `Bevy 2D Shapes` (`16.09 MiB` `.ipa` `🟢`), `Element X` (`120.51 MiB` `.ipa`, `27` SPM + `2` `.appex` `✅`), and `WatchNotes` (`3.10 MiB` watchOS 10 `Assets.car` `✅`).
- **🧬 Mobile Bridge (`mobile-bridge` #50 & `APPLE_CROSS_KMP_ARM64_BRIDGE=1`)**: Unlocks `LINUX_ARM64` in `HostManager.kt` (preserving `MINGW_X64` `P2pKit#614` metadata intersection) with out-of-process `box64`/`qemu-x86_64` `konanc` + native `aarch64` `ld64.lld`, and adds single-instance WASI/native `.bc`/`.o`/runtime-launcher synthesis producing 8-gate-verified `.dmg`, Flat `.pkg`, and `.ipa` directly inside unjailbroken `a-Shell`. Full SHA-256 ledger in [docs/ENGINEERING-NOTES.md](docs/ENGINEERING-NOTES.md); always smoke-test App Store builds on a physical iPhone with certificate signing.

</details>

## 3. Quickstart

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
          platform: ios          # or "macos" for parallel zlib-rs SIMD UDZO .dmg
          create-tipa: "true"
# Tip: Prefer zero SDK compliance questions + hardware GPU? Switch to `runs-on: macos-15` (omit `accept-apple-sdk-license` —
# natively reuses GitHub's pre-installed Xcode SDKs + lights up Apple Metal 3.1 UMA GPU, Zero-lld link & mountless UDZO .dmg!).
```

```bash
# Local CLI (Linux, Windows/WSL2, Android Termux, HarmonyOS 7):
./bin/apple-cross doctor
./bin/apple-cross setup --accept-apple-sdk-license --enable-ios --install-swift
eval "$(./bin/apple-cross env)"
./bin/apple-cross package-ipa --app-name MyApp --bundle-id com.example.myapp --arm64-binary build/MyApp
# Pure Native Windows PowerShell (zero WSL2, zero UAC, NTFS ReparsePoint == 0):
#   .\bin\apple-cross.ps1 --native setup --accept-apple-sdk-license --enable-ios
```

<details><summary><b>Optional Tier 2 Workflow: Provision -> Flutter iOS Build -> Anti-Stub Verify -> TestFlight + Cleanup Guard</b></summary>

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

## 4. Action Inputs & Parameters (`@v2`)

All 16 actions expose consistent inputs (`runs.using: "node24"`, zero npm dependencies; `@v1` remains available for `v1.8.x`). Full input, output, and environment variable specs live in [Complete Reference](docs/REFERENCE.md):

<details><summary><b>Expand: All 16 @v2 Actions Key Inputs & Defaults Table</b></summary>

| Action Group | Key Inputs & Defaults | Purpose |
| :--- | :--- | :--- |
| **`actions/setup@v2`** (and root `@v2`) | `accept-apple-sdk-license` (`"false"`), `skip-sdk` (`"false"`), `sdk-mode` (`"full"` \| `"minimal-stubs"`), `sdk-cache-dir`, `sdk-major-version` (auto-latest), `deployment-target` (`"13.0"`), `enable-ios` (`"false"`), `enable-watchos` / `enable-tvos` / `enable-visionos` / `enable-all-apple-sdks`, `install-swift` / `swift-version`, `brew-deps`, `mirror-profile` (`"auto"` \| `"cn"`) | Stage & cache 5-OS SDKs (`schema=40`) or `<1s` zero-CDN mode, Rust core, LLVM/Swift/Go/Zig wrappers, Homebrew bottles |
| **`actions/package@v2`** (macOS) | `app-name`, `bundle-id`, `version` (`"1.0.0"`), `bundle-type` (`"app"` \| `"plugin"` \| `"framework"` \| `"binary"`), `arm64-binary` / `x64-binary` / `universal` (`"false"`), `app-bundle`, `icon-path`, `info-plist-extra`, `codesign-identity` (`"adhoc"`), `p12-base64` / `p12-password` / `cert-sha1` / `windows-cert-thumbprint`, `entitlements-path`, `build-dmg` (`"true"`), `build-pkg`, `build-xcframework`, `channels` (e.g. `"app-store,developer-id"`), `notarize` / `notary-submission-id` | Strip, align, sign, notarize & pack macOS `.app`, `.dmg`, Flat `.pkg`, `.clap`/`.vst3`/`.component`, `.xcframework.zip`, `.dSYM.zip`, CLI `binary`, Homebrew Cask |
| **`actions/package-ipa@v2`** (iOS) | `app-name`, `bundle-id`, `min-ios-version` (`"16.0"`), `arm64-binary` / `app-bundle`, `icon-path` (auto opaque RGB `@2x`/`@3x` + `CFBundleIcons`), `info-plist-extra`, `allow-local-networking` (`"false"`), `scene-delegate-class`, `resources-dir` / `frameworks-dir`, `codesign-identity` (`"adhoc"`), `p12-*` / `cert-sha1` / `mobileprovision-*` / `entitlements-path` / `preserve-raw-entitlements`, `package-format` (`"ipa"` \| `"tipa"` \| `"both"`) | Assemble, align (`stroff % 8 == 0`), inject opaque RGB SpringBoard icons & Scene bridge, bottom-up sign & pack `.ipa` / `.tipa` |
| **Builders** (`build-xcodeproj`, `build-flutter-ios`, `build-rn-ios`, `build-unity-apple`, `build-lean-rust`, `build-polyglot`, `setup-kotlin-native`, `package-miniapp`) | `project-path` / `project-dir`, `platform` (all 5 OSes), `arch` (`"arm64"` \| `"x86_64"` \| `"universal"`), `runtime-profile` (`"auto"` \| `"turbo"` \| `"nano"` \| `"none"`), `stack` (`"lean-rust"` \| `"lean-only"` \| `"rust-only"`), `output-format` (`"xcframework"` \| `"dylib"` \| `"framework"` \| `"dmg"` \| `"ipa"`), `build-mode`, `enable-native-assets` (`"true"`), `auto-build-gen-snapshot` (`"auto"`), `use-pch`, `kotlin-version` (`"2.5.0"`), `engine` | End-to-end zero-Mac compilation for SwiftUI/SwiftPM, **Lean 4 + `#![no_std]` SIMD Rust**, Flutter (out-of-the-box Release AOT + `hook/build.dart` + iOS 26+ SwiftUI), RN/Expo, Unity, KMP, and Mini-Programs |
| **Verify, Ship & Shred** (`verify`, `provision`, `upload-testflight`, `cleanup-guard`) | `path`, `arches`, `require-signed` (`"true"`), `require-authentic-ui` (`"false"`), `ui-stack`; `bundle-id`, `profile-type` (`"IOS_APP_STORE"`), `app-store-connect-key-id` / `issuer-id` / `private-key`; `artifact-path`, `auto-build-number`, `testflight-groups`, `whats-new`; `secret-paths`, `transient-dirs`, `shred-passes` (`"1"`) | Zero-SDK structural/anti-stub verification, zero-Keychain ASC provisioning, concurrent chunked TestFlight upload & unconditional `node24` secret shredding |

</details>

## 5. 🦀 Pure-Rust Core (`v3.0.0`, `55` Subcommands), Zero-`lld` `Universal2` Linker & `Lean 4 + Rust` Zero-Copy Fusion

`crates/apple-cross-core` is a **zero-C-dependency, zero-FFI-crate** 5-member pure-Rust workspace (`edition = "2024"`, **`rustc >= 1.85.0`** MSRV) embedding **7 zero-`nvcc` CUDA / Vulkan / Apple Metal 3.1 compute kernels** (desktop pinned VRAM + **Mobile Zero-Copy Unified Memory `0x07` / `StorageModeShared` & ARMv8 `FEAT_SHA256`**): a **3-Stage Rocket `Mega-Batch` GPU Compiler** (`sdk-symtab`, `-O1` IR peephole `-12.1%` ops, **100% pure-GPU on `zlib`, `cJSON` & 33K-LOC `gumbo-parser`**, `141/247` `SDL3` `484K` IR ops), an **In-Memory Zero-`.o` Zero-`ld64.lld` Direct `MH_EXECUTE` Linker (`gpu-direct-link` / `--direct-link`)**, **4-Way Byte-Identical `gpu-prelink`**, **Sub-ms `TCP_NODELAY` `gpu-daemon`**, **`lsp-bsp`** IDE config, and a **6-Chain Shader/CUDA Pipeline**:

```bash
# 1. Three-target build: Native host (Linux / Win Native & WSL2 / Termux / HarmonyOS 7) · WASI (+simd128, a-Shell) · iOS Native Mach-O
cargo build --release --manifest-path crates/apple-cross-core/Cargo.toml
RUSTFLAGS="-C target-feature=+simd128" cargo build --release --target wasm32-wasip1 --manifest-path crates/apple-cross-core/Cargo.toml
cargo build --release --target aarch64-apple-ios --manifest-path crates/apple-cross-core/Cargo.toml

# 2. Run 71 workspace tests, zero-lld direct-link A/B build, SourceKit-LSP/clangd BSP & 6-chain shader self-test
cargo test --workspace --release --locked --manifest-path crates/apple-cross-core/Cargo.toml
./crates/apple-cross-core/target/release/apple-cross-core gpu-build-project --spec project.json --ab-compare --direct-link
./crates/apple-cross-core/target/release/apple-cross-core lsp-bsp --project-dir . --platform ios --deployment-target 17.0
./crates/apple-cross-core/target/release/apple-cross-core shader-matrix --run-self-test
```

- **Release Gate Snapshot (`v3.0.0`)**: 5-member pure-Rust + Lean-4-verified workspace exposing **`55` subcommands** & **`16` Actions** (WASI `apple-cross-core.wasm` **`4.87 MiB` / `5,105,545 B`**; **Physical RTX 4090 Route A Zero-Clang `Universal2 .dmg`**: 128-TU **`242.62 ms` WSL2 Cold** / **`187.35 ms` Incremental** (`404.13 ms` Win NTFS, byte-identical `19,401 B` `8/8` gates), **400-TU Zero-`lld` `178.43 ms` Win wall (`54.77 ms` core / `0.26 ms` link)**; **Rocket Stages 1–3 + `rust-gpu-cc` (`rustc 1.101.0`)**: Lean 4 `bv_decide` `formal-verify` (`725,525` cases) + `LoongArch64`/`RISC-V 64` `ELF64` + **Huawei Ascend Cube `16x16`** + **`xpu-cc` ONNX Opset 18 (`88.96 MiB/s` DirectML `14.60x` / `79.75 MiB/s` CUDA 13 `12.62x`, `0` bit errors)** + **`rust-gpu-cc` (`15.05 ms` WSL2 Stage B / `36.11 ms` A+B, `4.12x` Win vs `cargo`, `102x–165x` less disk)**; **Rust `71 passed, 0 warnings`**, `pytest` **`412 passed` (`414` total, `0 failed`)**).

### 🛡️ GitHub Actions Runner & Host Hardware GPU Acceleration + SDK Compliance Support Matrix

| Runner / Host Tier | SDK Source & Compliance Posture | Active Hardware Compute Backend (`runner-probe`) | Verified / Expected Acceleration vs Official Actions |
| :--- | :--- | :--- | :--- |
| **🍎 `macos-14` / `macos-15` & Local Mac (Apple Silicon M1–M4)** | **100% Native Xcode SDK (`0 B` download, no `accept-apple-sdk-license` needed, native Apple EULA)** | **`macos-metal` Apple Metal 3.1 Zero-Copy UMA (`MTLStorageModeShared`)** + ARMv8 `FEAT_SHA256` | **`39.21x` Zero-`lld` `Universal2` link** *(Measured)* · **Zero `hdiutil`/Keychain hangs** · **`3x–8x` UMA GPU kernel offload** *(Estimated)* |
| **🐧 `ubuntu-24.04` / `ubuntu-24.04-arm` & `windows-latest` (Free CPU)** | On-demand Apple CLT (`accept-apple-sdk-license: "true"`, post-job wiped) or **`minimal-stubs` / `skip-sdk`** | Auto-filters software Mesa `llvmpipe` Vulkan -> **`cpu-simd` Lockstep (`AVX-512`/`AVX2`+`SHA-NI` / `NEON`+`FEAT_SHA256`)** | **`0` macOS CI minute cost (`10x` cheaper)** · **`6.49x` `SHA-NI` `codesign`** · **`31.62x` mountless 8-gate `.dmg` verify** *(Measured)* |
| **🚀 Larger GPU Runners (`T4`/`L4`) & Workstations (`RTX 4090`)** | On-demand Apple CLT, `local-sdk-path`, or `minimal-stubs` | **`linux-cuda` / `win-cuda` / `wsl2-cuda` (`PTX64 sm_75`, zero `nvcc`)** + **`ONNX CUDA 13 / DirectML`** | **`6.30x–109.4x` Stage 3 `.c -> .dmg`** · **`0.262 ms` kernel (`3.21 ms` wall) 1-line VRAM rebuild** · **`2.35 GiB/s` DFA & `3.94 GiB/s` GPU SHA-256 (`27.32 GiB/s` CPU SHA-NI)** *(Measured on RTX 4090, 1+5 runs)* |
| **🤖 Termux · 🏵️ HarmonyOS 7 · 📱 iOS/iPadOS `a-Shell`** | On-device `.sdk-shared-pool` CAS (`-75%` disk; **Droidmony `1,674.6x`** `35.09 s -> 20.95 ms`) or WASI sysroot | **`android-termux-vulkan` (`Adreno 840` `0x07` UMA)** · **`npu-qnn-hvx` (`vlut32`)** · **`ios-metal` UMA** + WASI `+simd128` | **`Adreno 840` DFA `0.3578 GiB/s` (`2.54x` phone CPU / `26.50x` desktop PCIe Vulkan)** · **`128-TU` `.dmg` `70.63 ms` / `.ipa` `77.02 ms`** · **iDroid `27.2.1` `0` crashes & `__enc_vault` `vault:OK`** *(Measured on OnePlus 15 `SM8850`, 1+5 runs)* |

### ⚡ Whole-Project GPU OFF vs GPU ON Speed Comparison (Dual-Host Physical NVIDIA RTX 4090)

| Workload / Pipeline Stage | GPU OFF Baseline | CPU SIMD / Multi-Core | Physical **RTX 4090** GPU ON (`cuda` / `vulkan`) | Speedup |
| :--- | :---: | :---: | :--- | :---: |
| **Stage 3 `0-.o` `0-lld` `.c → .dmg` (`Gumbo` / `400-TU`)** | `429.62 ms` `Gumbo-12` (`400-TU` `5,581 ms`) | **`54.77 ms` `400-TU` core** (`178.43 ms` Win wall) | **RTX 4090 `wsl2-cuda` `Gumbo-12` `67.55 ms` (`6.30x`)** · **In-Memory Direct Link `0.26–0.30 ms`** | **🚀 `6.30x`–`109.4x`** |
| **Resident `TCP_NODELAY` `gpu-daemon` Incremental** | `159.19–2,326 ms` (cold) | **`0.262 ms` WSL2 kernel** (`3.21 ms` CLI wall) | **WSL2 Ping `1.06 ms` / 1-line `3.21 ms` wall** · **Win NTFS `4.91 ms` kernel (`30.04 ms` wall)** | **🚀 `20.8x`–`70.8x`** |
| **`rust-gpu-cc` (`rustc 1.101.0` MIR → `Universal2 .dmg`)** | `cargo --release`: `508.91 ms` Win / `54.66 ms` WSL2 | **Stage B `15.05 ms` WSL2** (`18.12 ms` Termux `SM8850`) | **A+B `36.11 ms` WSL2 (`1.51x`) / `123.39 ms` Win (`4.12x`, Stage B `13.11x`)** · **`102x–165x` less disk** | **🚀 `1.51x`–`13.11x`** |
| **L1 4 MiB DFA + 16 MiB `codesign` & ONNX Multi-EP** | ORT CPU `228.8–236.1 ms` (`real_c99` 49-file) | **i9-13900KF `SHA-NI` `27.32 GiB/s`** (`0.57 ms`) | **RTX 4090 `win-cuda` DFA `1.66 ms` (`2.347 GiB/s`, `2.29x` CPU)** · **ONNX DirectML `15.67 ms` (`14.60x`) / CUDA `18.71 ms` (`12.62x`)** | **🚀 `2.29x`–`14.60x`** |
| **8-SDK Cold Synthesis, L2 Codegen & Swift DAG** | `2m 31s` (`2 GiB` `ENOSPC`) | **Droidmony 8-SDK `35.09 s -> 20.95 ms` (`1,674.6x`)** | **RTX 4090 `wsl2-cuda` L2 `9,362.5 TU/s` (`1.86M ops/s`)** · **128-file Swift DAG `0.38 ms` WSL2 / `0.59 ms` Win** | **🚀 `20x`–`1,674.6x`** |

<details><summary><b>Expand: Standalone All-Platform GPU & Shader Compilation Matrix (macOS Apple Silicon · Linux · Windows Native · WSL2 · Android · HarmonyOS · iOS)</b></summary>

| Shader / GPU Compilation Chain | 🍎 macOS (`macos-14`/`15` M1–M4) | 🐧 Linux (`x86_64`/`arm64`) | 🪟 Windows Native (`MSVC`) | 🐧 WSL2 (`GPU-PV`) | 🤖 Android (`Termux`) | 🏵️ HarmonyOS 7 (`musl`) | 📱 iOS/iPadOS (`a-Shell` WASI / Native) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **`GLSL -> SPIR-V` (`0x07230203`)** | ✅ Built-in Rust + MoltenVK / `glslc` | ✅ Built-in Rust + `glslc` + **Live Vulkan** | ✅ Built-in Rust + `glslc` + **Live `win-vulkan`** | ✅ Built-in Rust + `glslc` + Vulkan | ✅ Built-in Rust + `libvulkan.so` dispatch | ✅ Built-in Rust + `libvulkan.so` dispatch | ✅ Built-in WASI Pure-Rust (`0.80 ms`, 0-proc) |
| **`HLSL -> SPIR-V` (`[numthreads]` CS 6.0)** | ✅ Built-in Rust + `dxc` / Metal Converter | ✅ Built-in Rust + `dxc` + **Live Vulkan** | ✅ Built-in Rust + `dxc` + **Live `win-vulkan`** | ✅ Built-in Rust + `dxc` + Vulkan | ✅ Built-in Rust + `libvulkan.so` dispatch | ✅ Built-in Rust + `libvulkan.so` dispatch | ✅ Built-in WASI Pure-Rust (`0.04 ms`, 0-proc) |
| **`SPIR-V -> MSL` (Apple Metal 3.1 `.metal`)** | ✅ Built-in Rust SSA + Native Metal 3.1 | ✅ Built-in Rust SSA decoder + `spirv-cross` | ✅ Built-in Rust SSA decoder + `spirv-cross` | ✅ Built-in Rust SSA decoder + `spirv-cross` | ✅ Built-in Rust Metal 3.1 emitter | ✅ Built-in Rust Metal 3.1 emitter | ✅ Built-in WASI Pure-Rust (`0.10 ms`, 0-proc) |
| **`MSL -> AIR` (Darwin `0x0B17C0DE` `.air`)** | ✅ **Native `xcrun metal`** + Built-in `air64` | ✅ `llvm-as` `air64` bitcode (`2.2 KB`) + Built-in | ✅ Auto BYO `metal.exe` + `llvm-as` `air64` | ✅ WSL2 `/mnt/c` `metal.exe` + `llvm-as` `air64` | ✅ Termux `llvm-as` `air64` + Built-in | ✅ Harmonybrew `llvm-as` `air64` + Built-in | ✅ Built-in WASI Pure-Rust `0x0B17C0DE` bitcode |
| **`AIR -> metallib` (Apple `MTLB` `.metallib`)** | ✅ **Native `xcrun metallib`** + Pure-Rust `MTLB` | ✅ Built-in Pure-Rust `MTLB` packager (`SHA-256`) | ✅ Auto BYO `metallib.exe` + Built-in `MTLB` | ✅ WSL2 `/mnt/c` `metallib.exe` + Built-in `MTLB` | ✅ Built-in `MTLB` packager + runtime shim | ✅ Built-in `MTLB` packager + runtime shim | ✅ Built-in WASI `MTLB` + `MTLDevice` bridge |
| **`CUDA (.cu) -> PTX` (Zero-`nvcc` `sm_75`)** | ✅ Zero-`nvcc` Clang `nvptx64` + Built-in Rust | ✅ Zero-`nvcc` `clang -x cuda` + Built-in Rust | ✅ Zero-`nvcc` Win Clang `nvptx64` + Built-in | ✅ Zero-`nvcc` Clang `nvptx64` + Built-in | ✅ Termux Clang `nvptx64` + Built-in Rust | ✅ Harmonybrew Clang `nvptx64` + Built-in | ✅ Built-in WASI Pure-Rust PTX64 (`0.07 ms`) |
| **`Rocket-3 Zero-lld + 7 GPU Kernels`** | ✅ **`macos-metal` Metal 3.1 UMA** + `FEAT_SHA256` | ✅ `cuda` / `vulkan` / `cpu-simd` | ✅ **RTX 4090 `win-cuda` + Winsock** | ✅ **RTX 4090 `wsl2-cuda` (`2.25 ms`)** | ✅ **`Adreno 840` UMA (`0.3578 GiB/s`) + SHA2 (`4.27 GiB/s`)** | ✅ `harmonyos-vulkan` UMA (headless-safe) + SHA2 | ✅ **`ios-metal` UMA** + WASI `simd128` |

</details>
## 6. Capability & Credential Boundaries

| Tier | Credentials Needed | What You Can Do | Explicit Boundary |
| :--- | :--- | :--- | :--- |
| **Default (Zero-Secret)** | None (pure-Rust ad-hoc `codesign`) | Compile 30 languages + Wasm2C AOT for all 5 Apple OSes, ad-hoc sign, pack `.dmg`/`.pkg`/`.ipa`/`.tipa`/`.xcframework`, run 8-gate DMG & anti-stub verification | **Not** for App Store upload or direct install on stock non-jailbroken iPhones (re-sign via AltStore/SideStore/Tier 1 first) |
| **Optional Tier 1** | `.p12` (+ password or Windows Cert Store) + `.mobileprovision` | Formal Developer ID & Apple Distribution / Ad-Hoc / Development signing (`cert-sha1`), physical iPhone install, Gatekeeper-ready `.app`/`.dmg`/`.pkg` | No Apple Notary or TestFlight upload without Tier 2 |
| **Optional Tier 2** | App Store Connect `.p8` API key (`APPSTORE_*` aliases supported) | Pure-Rust `asc-jwt`, macOS notarization & stapling (`notary-submission-id`), zero-Keychain provisioning (`actions/provision`), concurrent TestFlight upload (`actions/upload-testflight`), unconditional secret shredding (`actions/cleanup-guard`) | Requires Apple Developer Program membership |

## 7. Documentation, Companion Repositories & License

- **[Complete Reference](docs/REFERENCE.md)** — Full inputs/outputs for all 16 Actions (`@v2`, `@v1` compatible), local `apple-cross` & pure-Rust `apple-cross-core` CLIs, 5 non-Mac host platforms (6 execution environments incl. `🏵️ HarmonyOS 7 PC & Phone` & dual-track `📱 iOS/iPadOS a-Shell`), multi-ecosystem builders, and TestFlight / Notarization / `cleanup-guard`.
- **[Engineering Notes & Artifact Ledger](docs/ENGINEERING-NOTES.md)** — Complete engineering findings archive, container runtime verification notes, HarmonyOS 7 & `📱 iOS/iPadOS a-Shell` dual-track audits, and full 25-entry (28 unique SHA-256) `.dmg` + iOS/watchOS/Audio SHA-256 artifact ledger.
- **[Changelog](CHANGELOG.md)** — Full bilingual release history (`v3.0.0` down to `v1.0.0`).

| Need | Recommended Repository | License |
| :--- | :--- | :---: |
| Zero-Mac 5-OS build, signing, notarization, packaging, 8-gate DMG/anti-stub verify & TestFlight upload | [**`ShintoKosei/apple-cross-action`**](https://github.com/ShintoKosei/apple-cross-action) (this repo) | `Apache-2.0` |
| Streamlined LLVM/Clang/LLD `wasm32-wasip1` toolchains for `📱 iOS/iPadOS a-Shell` & WASI | [**`ShintoKosei/llvm-apple-wasi`**](https://github.com/ShintoKosei/llvm-apple-wasi) | `Apache-2.0 WITH LLVM-exception` |
| Headless real iOS / macOS VM boot, live UI-tree/screenshot/audio E2E, or CocoaPods `xcodebuild` | [**`ShintoKosei/xcode-linux-arm-action`**](https://github.com/ShintoKosei/xcode-linux-arm-action) | `GPL-3.0-only` |

> **Compatibility & License**: Listed on GitHub Marketplace as **Apple Cross-Compile & DMG/IPA Packager (Linux)** (formerly `ShintoKosei/macos-cross-action`; `301` redirect, `macos-cross` CLI alias, and floating `@v1` legacy tag preserved alongside `@v2`). Zero npm dependencies (`runs.using: "node24"`), zero redistributed Apple proprietary binaries, powered by a unified pure-Rust + WASI core engine (`crates/apple-cross-core` `v3.0.0`). Licensed under [`Apache-2.0`](LICENSE) ([`NOTICE`](NOTICE) · [`SECURITY.md`](SECURITY.md)). Setting `accept-apple-sdk-license: "true"` confirms acceptance of the [Apple Xcode and Apple SDKs Agreement](https://www.apple.com/legal/sla/docs/xcode.pdf); `dist/post.mjs` and `actions/cleanup-guard` unconditionally wipe staged SDKs and signing secrets at teardown.
