# apple-cross-action

**The Host-Agnostic, Zero-Mac, Zero-Xcode Apple Toolchain Alternative for Linux, WSL2, Native Windows & Android Termux**

**English** · [简体中文](README.zh-CN.md)

An open-source (`Apache-2.0`), zero-secret **Apple Toolchain Alternative** — full-lifecycle Apple developer infrastructure backed by an optional zero-C-dependency pure-Rust (`edition = "2024"`, `rustc 1.101.0`, `zlib-rs` SIMD) core **`apple-cross-core`** with 100% transparent pure-Python fallback (`APPLE_CROSS_DISABLE_RUST_CORE=1`). Provision and synthesize 5-OS SDKs (`schema=39`), compile SwiftUI / Kotlin Multiplatform / Rust / Go / C++ / Objective-C / Zig / Mini-Programs, sign & notarize Mach-O bundles, and stream compressed `.dmg`, Flat `.pkg`, `.ipa`, `.tipa`, and `.xcframework` releases across **4 native host environments** (**Linux `x86_64`/`arm64`**, **Windows WSL2**, **Pure Native Windows (`--native`, zero-WSL2/zero-UAC)**, and **Android Termux `aarch64`**) with **zero Apple hardware**, **zero redistributed proprietary binaries**, and **zero npm dependencies** (`node24` with unconditional `post:` SDK/secret scrubbing).

In production, [`ShintoKosei/Opuix`](https://github.com/ShintoKosei/Opuix) migrated to `apple-cross-action` on free `ubuntu-24.04` runners, shrinking its signed native macOS `.dmg` from **`67.41 MiB`** to **`10.89 MiB`** while eliminating macOS CI minutes entirely. Pair with [`ShintoKosei/xcode-linux-arm-action`](https://github.com/ShintoKosei/xcode-linux-arm-action) for **equally zero-secret headless real iOS 27.2.1 / macOS boot &amp; screenshot verification** (`actions/boot-and-test@v1`, `actions/test-binary@v1`), plus headless `xcodebuild` for CocoaPods workspaces or proprietary closed-source build plugins.

[![CI](https://img.shields.io/github/actions/workflow/status/ShintoKosei/apple-cross-action/ci.yml?branch=main&logo=githubactions&logoColor=white&label=CI)](https://github.com/ShintoKosei/apple-cross-action/actions/workflows/ci.yml)
[![Rust Core](https://img.shields.io/github/actions/workflow/status/ShintoKosei/apple-cross-action/rust-core.yml?branch=main&logo=rust&logoColor=white&label=Rust%20Core)](https://github.com/ShintoKosei/apple-cross-action/actions/workflows/rust-core.yml)
[![Marketplace](https://img.shields.io/badge/Marketplace-apple--cross--action-2563EB?logo=githubactions&logoColor=white)](https://github.com/marketplace/actions/macos-cross-compile-dmg-packager-linux)
[![Release](https://img.shields.io/github/v/release/ShintoKosei/apple-cross-action?display_name=tag&logo=github&logoColor=white&label=Release)](https://github.com/ShintoKosei/apple-cross-action/releases)
[![License: Apache-2.0](https://img.shields.io/badge/License-Apache--2.0-2563EB?logo=apache&logoColor=white)](LICENSE)
[![Hosts](https://img.shields.io/badge/Hosts-Linux%20%7C%20WSL2%20%7C%20Windows%20Native%20%7C%20Android%20Termux-E95420?logo=linux&logoColor=white)](#host-matrix--architecture)
[![Targets](https://img.shields.io/badge/Targets-macOS%20%7C%20iOS%20%7C%20watchOS%20%7C%20tvOS%20%7C%20visionOS-111827?logo=apple&logoColor=white)](#supported-targets--companion-split)

> Formerly **`ShintoKosei/macos-cross-action`** — permanent Git/Web `301` redirect and [GitHub Marketplace listing](https://github.com/marketplace/actions/macos-cross-compile-dmg-packager-linux) preserved; both `apple-cross` and `macos-cross` CLIs remain 100% compatible.

---

## Host Matrix & Architecture

Unlike single-purpose cross-compiler scripts, `apple-cross-action` provides every stage of the Apple build pipeline in clean-room Python + optional pure-Rust `apple-cross-core` + LLVM/Swift + `rcodesign`:

| Pipeline Layer | Clean-Room Engine | Key Zero-Mac Breakthroughs |
| --- | --- | --- |
| **1. 5-OS SDK Provisioning &amp; Synthesis** | `fetch_apple_clt.py` + `synthesize_ios_sdk.py` (`schema=39`) + `dyld_tbd_extractor.py` + Rust `synth-sdks` | Streams Apple's login-free public CLT `MacOSX.sdk` (`pbzx`/`cpio`), synthesizes **all 5 Apple OS families** (`MacOSX`, `iPhoneOS`, `WatchOS`, `AppleTVOS`, `XROS`/`visionOS` + Simulators) in **`5.98s` (WSL2)** / **`68.2s` (Windows 32-core NTFS)** via Rust `rayon` + `memchr` + `aho-corasick`, strips all **32 macOS-only frameworks** (`F25`, `ApplicationServices` remapped to `CoreGraphics`/`CoreText`/`ImageIO` + `-dead_strip_dylibs`), enforces `0` CRLF `.tbd` and `0` NTFS `ReparsePoint` |
| **2. Swift 100% Macro Engine, `shared-spm/` Pool &amp; Multi-Target Driver** | `swift_macro_plugin_server.py` + `apple_asset_compilers.py` + `bom_car_writer.py` + `swiftpm_dep_builder.py` + `xcodeproj_builder.py` + Rust `argv[0]` Multicall Driver + `cache-gc` | Zero-Xcode **Swift 100% Macro &amp; Testing Suite** (`@Observable`, `#Predicate`, **SwiftData**, Swift 6 `import Testing`, host `SwiftSyntax` `.macro(...)` plugins), pure-Python Storyboard/XIB, CoreData, Metal, CoreML, Siri Intents &amp; `Assets.car`, **cross-workspace `shared-spm/` build pool** (`345.83x` warm hit on `Kingfisher`) + lock-aware LRU `cache-gc`, **`<0.5ms` native Rust multicall compiler/linker driver** (recursive `@rsp` expansion, fat `.a` slicing, multi-Rust `staticlib` `N_WEAK_DEF` weakening), automatic **pure-UIKit `__AppleCrossSceneBridgeDelegate` (`F23`)** eliminating iOS 27.2.1 `brk 0x1859b72d8`, Win64 PE32+ shims, and Termux Bionic overlay |
| **3. Parallel `zlib-rs` SIMD `UDZO` `.dmg` &amp; Packaging** | `udif_dmg_writer.py` + Rust `udzo-compress` (`flate2 1.2.0` / `zlib-rs 0.6.10`) + `pkg_builder.py` + `package_ios.py` | Zero-C streaming ISO9660 + Rock Ridge (`SL` `/Applications`, `PX` `0755`, `NM` long names) + parallel SIMD `zlib-rs` `mish` (`0x80000005`) + `koly` v4 `.dmg` writer (`0.140s`–`0.151s` for `128 MiB` ISO, **`22.58x`** WSL2 / **`11.26x`** Windows vs pure Python), plus Flat `.pkg`, `.ipa`, `.tipa`, `.xcframework`, and AltStore/SideStore JSON |
| **4. Provisioning, 8-Byte Alignment, Signing &amp; Audit** | `macho_align.py` + Rust `macho-align`/`macho-verify` + `provision_and_sideload.py` + `rcodesign 0.29.0` + `verify_artifacts.py` | Automatic **8-byte `LC_SYMTAB.stroff` + 16-byte `LC_CODE_SIGNATURE` alignment (`F24`)** &amp; recursive `Info.plist` placeholder expansion before bottom-up `rcodesign` signing, **`apple-cross provision` / `sideload`**, native secret-masked `APPSTORE_*` env compatibility, and `memmap2` structural/linkage/`F25` verification (`15.80ms` for 8 Mach-O `260.3 MiB` `ElementX.app`) |

| Execution Host | Toolchain Mode | Admin / Privilege Needed | Local CLI Entrypoint |
| --- | --- | --- | --- |
| **Linux (`x86_64` &amp; `arm64`)** (`ubuntu-24.04`, `ubuntu-24.04-arm`, Debian, Arch, Docker) | Native LLVM `21 -> 18` + `swift.org` 6.4+ + `apple-cross-core` + static musl `rcodesign` | Zero (`<3s` warm cache) | `./bin/apple-cross` |
| **Windows 10/11 + WSL2** | PowerShell -> WSL2 `ext4` cache bridge (`DrvFS` `/mnt/*` isolation, direct Windows artifact writeback) | Zero UAC | `.\bin\apple-cross.ps1` |
| **Pure Native Windows (`--native`, Zero-WSL2)** | Flattened zero-symlink SDK (`ReparsePoint == 0`, `0` CRLF `.tbd`) + `apple-cross-core.exe` / 2 KB PE32+ `.exe` shims + `@response.rsp` + `rcodesign.exe` + Windows Cert Store | **Zero UAC / Zero Developer Mode** | `.\bin\apple-cross.ps1 --native` |
| **Android Termux (`aarch64` Bionic)** | Termux `pkg` LLVM 21, `rustc`, Go `1.27.5`, Swift 6.4 overlay + native `aarch64-linux-android` `apple-cross-core` (10 ELF drivers) + `$PREFIX/etc/tls/cert.pem` + `deploy-idroid` | Unrooted build (`root` only for local `iDroid` deploy) | `./bin/apple-cross` |

---

## Pure-Rust `apple-cross-core` Engine & Four-Host Benchmarks (`v1.8.0`)

When `cargo`/`rustc` (`>= 1.101.0`) is present on the host, `actions/setup` automatically compiles `crates/apple-cross-core` (`edition = "2024"`, `Apache-2.0`, `codegen-units = 16`, `#[optimize(speed)]`, pure-Rust `zlib-rs 0.6.10` SIMD + `memchr 2.8.4` + `aho-corasick 1.1.5`, zero C dynlibs) and caches it by source hash (`0ms` warm hit). Setting `APPLE_CROSS_DISABLE_RUST_CORE=1` (or running without Rust) falls back 100% transparently to pure Python — verified by dual-mode `219 passed` `pytest` (Rust ON &amp; OFF) and `16/16 passed` `cargo test --release --locked` on Windows, WSL2, and Android Termux, plus 3-host CI (`.github/workflows/rust-core.yml` on `ubuntu-24.04`, `ubuntu-24.04-arm`, `windows-latest`).

| Benchmark (`schema=39`, `rustc 1.101.0` / `edition = "2024"` / `zlib-rs` SIMD) | Windows 32-Core NTFS (`ReparsePoint == 0`) | WSL2 Ubuntu 26.04 (`ext4`) |
| --- | --- | --- |
| **A/B 1: 8-SDK Cold Synthesis** (`5-OS` + Simulators, `0` CRLF `.tbd`, `0` `ApplicationServices`) | Python serial `1382.653s` / 32-core parallel `233.941s` -> Rust **`68.196s`** (**`20.27x`** serial / **`3.43x`** parallel) | Python `151.037s` -> Rust **`5.976s`** (**`25.27x`**) |
| **A/B 2: 500x Compiler Driver Invocations** (end-to-end `clang --version` + dry-run) | PE Shim `77.545s` -> Rust **`33.824s`** (**`2.29x`**; dry-run `12.605ms/call`) | Bash `7.461s` -> Rust **`4.999s`** (**`1.49x`**; dry-run **`0.491ms/call`**) |
| **A/B 3: `ElementX.app` 8 Mach-O (`260.3 MiB`) `macho-align` + `macho-verify`** | Python `355.83ms` -> Rust **`84.49ms`** wall (**`4.21x`**) / **`56.83ms`** internal (**`6.26x`**) | Python `253.07ms` -> Rust **`15.80ms`** wall (**`16.02x`**) / **`12.96ms`** internal (**`19.52x`**) |
| **A/B 4a: `AvaloniaSimpleToDo` `128.16 MiB` ISO -> `UDZO` `.dmg` (`zlib-rs` SIMD)** | Python `1.701s` -> Rust **`0.151s`** (**`11.26x`**, deep-payload verified) | Python `3.161s` -> Rust **`0.140s`** (**`22.58x`**, deep-payload verified) |
| **A/B 4b: Cross-Workspace `shared-spm/` (`Kingfisher` 100 Swift files) &amp; `cache-gc`** | `cache-gc` **`3.38ms`** (reclaimed `10.0 MiB`, skipped locked unit) | Workspace A cold `30.433s` -> Workspace B hit **`0.088s`** (**`345.83x`**); `cache-gc` **`1.90ms`** |
| **Real iOS 27.2.1 Device Closure (`F23` + `F24` + `F25`)** | `ExpoApp` &amp; `LocalSend` (`__AppleCrossSceneBridgeDelegate`) live on SpringBoard (`0` crashes, `brk 0x1859b72d8` eliminated) | **`ElementX` (`120.71 MiB`, 27 SPM + 3 Rust + 5 FW + 2 `.appex`)**: `9/9` Mach-O `stroff % 8 == 0`, `0` macOS-only frameworks, **`0` `dyld` errors** entering `SwiftUI.App.main()` (ad-hoc App Group `group.io.element` boundary) |

---

## Android Termux `aarch64` Native Build & Same-Device `iDroid Beta 27.2.1` Loopback

Verified end-to-end directly on a real **OnePlus 15 (`PLK110`, Android 16 API 36, Termux `0.118.3` `aarch64`)** running `Python 3.14.11`, `Clang/LLD 21.1.8`, `rustc 1.100.1`, `Go 1.27.5`, `Swift 6.4.4`, and `rcodesign 0.29.0` — compiling signed Apple `.ipa` and Universal2 `.dmg` releases **on the phone itself** and launching them live inside **same-device `iDroid Beta 27.2.1` (`iPhone OS 27.2.1`)**:

- **On-Device Native Rust Core &amp; `schema=39` SDK Synthesis**: Offline `aarch64-linux-android` release build of `apple-cross-core` (`1.82 MiB`, `26.9s`–`27.6s`, `ldd` only `libdl.so`/`libc.so`) passed **`16/16` `cargo test`**, enabled all **10 native ELF Rust multicall drivers** after the `F26` Android Bionic `os.link` fallback fix (`tests/test_v180_rust_core_and_eco.py`: `10 passed in 0.68s`), and synthesized all 8 `schema=39` Apple SDKs in **`17.59s`–`19.835s`** (`3.68x` faster than prior `73.0s` Termux Python parallel, `0.0122s` warm, `0/29,738` CRLF `.tbd`, `0` `ApplicationServices`).
- **16 Fresh Signed Artifacts Built Directly on OnePlus 15 (`5` multi-stack smoke + `11` real open-source artifacts, zero `v1.7.1` reuse)** &amp; **Same-Device Live Loopback** (strict baseline restoration: Bundle `55 -> 55`, Data `262 -> 262`, `0` leftover containers):

| On-Device Built Project | Stack &amp; Signed Artifacts (Termux `aarch64`) | Build Time | Same-Device `iDroid Beta 27.2.1` Loopback |
| --- | --- | --- | --- |
| **`M4_LocalSend`** (upstream `edition = "2024"`, `flutter_rust_bridge 2.12`, `tokio 1.53`) | Offline on-device `67.43 MB` Rust iOS staticlib (`130.9s`) -> `LocalSend-termux-arm64.ipa` (`11.34 MB`, `F23`+`F24`) + `macos-universal.dmg` (`23.29 MB`) | `413.9s` | **PASS LIVE** (`pid=228`, `0` crashes, `brk 0x1859b72d8 = False`), live Rust FFI `LocalSend Rust FFI Hash: 1374796560` |
| **`M1_SDL3`** (`SDL 3.4.22`) | `SDL3Snake-termux-ios-arm64.ipa` (`960 KB`) + `macos-universal.dmg` (`2.42 MB`) | `2.7s` | **PASS LIVE** (`pid=232`, `0` crashes), `SDL_uikitmetalview` Apple Metal snake rendered |
| **`M2_Fyne`** (`Go 1.27.5 CGO`) | `FyneDemo-termux-arm64.ipa` (`11.26 MB`) + `macos-universal.dmg` (`24.28 MB`) | `62.1s` | **PASS LIVE** (`pid=234`, `0` crashes), `GLKView` + full Fyne UI rendered |
| **`M9_Expo`** (`Node v26.15.1` + `JavaScriptCore` fallback) | `ExpoApp-termux-arm64.ipa` (`15.3 KB`, `F23`+`F24`; full Hermes `.hbc` verified on WSL2/Win) | `1.1s` | **PASS LIVE** (`pid=231`, `0` crashes, `brk 0x1859b72d8 = False`), interactive JSC counter rendered |
| **`M8_VLCiOS`** (`AVFoundation`/`CoreMedia` compat slice) | `VLCiOSCompat-termux-arm64.ipa` (`12.6 KB`, `F23`+`F24`) | `2.3s` | **PASS LIVE** (`pid=266`, `0` crashes), `AVAudioSessionCategoryPlayback` rendered |
| **`M3_Dioxus`** &amp; **`M5_Toga`** | `DioxusTodoMVC` (`1.90 MB`, `93.7s`, Rust `-Z build-std`); `TogaDemo` (`2.77 MB` `.ipa` + `28.98 MB` `.dmg`, `17.3s`, Python 3.13) | `93.7s` / `17.3s` | Both `install_ok`, `dyld_errs = 0`, `stroff % 8 == 0`, `brk 0x1859b72d8 = False`; guest boundaries noted (`WKWebView` runtime / embedded Python stdlib path) |
| **Multi-Stack Smoke &amp; Swift `6.4.4`** | `TermuxUIKitV180`, `TermuxMacUniversalV180`, `TermuxGoCGOV180` (`.ipa`/`.dmg`), `TermuxRustFFIV180` + `ios-arm64-swiftc` (`2.18s`) / `macos-arm64-swiftc` (`23.85s`) | `1.0s`–`23.8s` | **3/3 PASS LIVE** (`pid=234/235/236`, `0` crashes, live Rust FFI `0x18000C54` &amp; Go CGO UI) |
| **Honest Termux `aarch64` Upstream Boundaries** | `M6_PeopleInSpace` (no `aarch64` `konanc`), `M7_ElementX` (`1,530` Swift files cold `.swiftinterface` mobile CPU scale), `M10_LibGDX` (no `android-arm64` RoboVM), `M11_Avalonia` (no `android-arm64` `.NET` iOS workload) | — | Verified on WSL2/Windows (and `PeopleInSpace`/`ElementX` live-verified on this same OnePlus 15) |

---

## Supported Targets & Companion Split

![macOS](https://img.shields.io/badge/macOS-arm64%20%26%20x86__64%20(.app%2F.dmg%2F.pkg)-111827?logo=apple&logoColor=white)
![iOS](https://img.shields.io/badge/iOS-16--27%2B%20arm64%20(.ipa%2F.tipa)-111827?logo=apple&logoColor=white)
![SwiftUI & Xcodeproj](https://img.shields.io/badge/SwiftUI-Zero--Secret%20.xcodeproj%20%26%20SwiftPM-F05138?logo=swift&logoColor=white)
![Mini-Program & WebView](https://img.shields.io/badge/Mini--Program%20%26%20WebView-H5%20%7C%20FinClip%20%7C%20uni--app-0F766E?logo=safari&logoColor=white)
![Windows & Android](https://img.shields.io/badge/Native%20Hosts-Linux%20%7C%20Windows%20PE32%2B%20%7C%20Android%20Termux-0078D4?logo=windows&logoColor=white)

| Need | Recommended Repository | License |
| --- | --- | --- |
| Zero-secret **macOS** build, signing, notarization &amp; parallel `zlib-rs` SIMD `UDZO` `.dmg` / Flat `.pkg` / `.xcframework` / `.dSYM` / Homebrew Cask | [**`ShintoKosei/apple-cross-action`**](https://github.com/ShintoKosei/apple-cross-action) (this repo) | `Apache-2.0` |
| Zero-Xcode / zero-secret **5-OS** build &amp; `.ipa` / `.tipa` / `.dmg` signing (SwiftUI + **SwiftData** + **UIKit Storyboard/XIB** + **CoreData** + **Metal** + **CoreML** + **Intents** + **`Assets.car`** + **`.appex` Widgets** + Swift 6 **`Testing`**, KMP/Compose, Rust/`nsh`, Go CGO, C/C++/ObjC, Zig, Mini-Programs) | [**`ShintoKosei/apple-cross-action`**](https://github.com/ShintoKosei/apple-cross-action) (this repo) | `Apache-2.0` |
| Zero-secret headless real **iOS 27.2.1 / macOS** boot, **zero-code-change `.ipa`/`.tipa` live UI tree probing** (`wait-text`/`tap-text`) &amp; visual/audio E2E (`actions/boot-and-test@v1`, `actions/test-binary@v1`) | [**`ShintoKosei/xcode-linux-arm-action`**](https://github.com/ShintoKosei/xcode-linux-arm-action) | `GPL-3.0-only` |
| Headless `xcodebuild` for CocoaPods workspaces, Flutter/Unity/RN Xcode post-scripts, or offline GPU binary `.metallib` archives | [**`ShintoKosei/xcode-linux-arm-action`**](https://github.com/ShintoKosei/xcode-linux-arm-action) | `GPL-3.0-only` |

---

## Quickstart

### 1. Zero-Secret Pure SwiftUI `.xcodeproj` -> iOS `.ipa`/`.tipa` &amp; macOS `.dmg`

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
          platform: ios          # or "macos" for parallel zlib-rs SIMD / pure-Python UDZO signed .dmg
          create-tipa: "true"
```

### 2. macOS `.dmg` (Rust -> `ubuntu-24.04`)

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

### 3. Zero-Xcode / Zero-Secret iOS `.ipa` (`ubuntu-24.04` -> optional headless iOS 27.2.1 E2E)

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
          # Pure-UIKit apps auto-bridge __AppleCrossSceneBridgeDelegate for iOS 27+ (or set scene-delegate-class explicitly)
          package-format: both   # emits signed .ipa + .tipa and runs actions/verify
      # Optional zero-secret headless real iOS 27.2.1 boot & screenshot check (ubuntu-24.04-arm):
      # - uses: ShintoKosei/xcode-linux-arm-action/actions/boot-and-test@v1
      #   with:
      #     app-path: dist-ios/MyApp.app
      #     screenshot-path: artifacts/ios-launch.png
```

---

## Ecosystem & Multi-Host Guides

<details><summary><b>Local Builds on Pure Native Windows (--native), WSL2, Linux &amp; Android Termux</b></summary>

Run `apple-cross doctor` on any host to inspect detected LLVM/Swift binaries, `apple-cross-core` readiness, symlink mode (`symlink` vs `flattened-copy`), TLS CA bundle, and `UDZO` DMG readiness.

**1. Pure Native Windows 10/11 (`--native`, Zero-WSL2, Zero-UAC, Zero Developer Mode):**

```powershell
# Prerequisite: Python 3.11+ and Win64 Swift/LLVM (`winget install Swift.Toolchain` or `winget install LLVM.LLVM`)
.\bin\apple-cross.ps1 --native doctor
.\bin\apple-cross.ps1 --native setup --accept-apple-sdk-license --enable-ios --install-swift
Invoke-Expression (& .\bin\apple-cross.ps1 --native env --shell powershell)

# Compile Mach-O arm64 directly via Rust multicall / 2 KB PE32+ .exe shims (automatic @response.rsp > 7,000 chars):
ios-arm64-clang.exe -fobjc-arc main.m -framework UIKit -framework Foundation -o build\MyApp
.\bin\apple-cross.ps1 --native package-ipa --app-name MyApp --bundle-id com.example.myapp `
  --arm64-binary build\MyApp --package-format both
# Optional Windows Certificate Store signing: add `--windows-cert-thumbprint <SHA1_THUMBPRINT>`
```

**2. Windows PowerShell -> WSL2 `ext4` Bridge (best for Kotlin/Native &amp; Cargo heavy I/O):**

```powershell
irm https://raw.githubusercontent.com/ShintoKosei/apple-cross-action/main/scripts/install.ps1 | iex
apple-cross setup --accept-apple-sdk-license --enable-ios --kotlin-native
apple-cross build -- cargo build --release --target aarch64-apple-darwin
apple-cross package --app-name MyApp --bundle-id com.example.myapp `
  --arm64-binary target\aarch64-apple-darwin\release\my-app `
  --dmg-out "$env:USERPROFILE\Desktop\MyApp-arm64.dmg"
apple-cross remote-test --repo ShintoKosei/my-app --workflow build-and-test-on-idroid.yml --out-dir "$env:USERPROFILE\Desktop\e2e-results"
```

**3. Native Android Termux (`aarch64` Bionic — Pocket iOS/macOS Build Station &amp; Local `iDroid` Bridge):**

```bash
# Inside Termux on ARM64 Android (auto-wires $PREFIX/etc/tls/cert.pem & guards against FUSE /sdcard caches):
pkg install -y git python clang lld llvm swift rust golang ca-certificates
./bin/apple-cross doctor
./bin/apple-cross setup --accept-apple-sdk-license --enable-ios --install-swift
eval "$(./bin/apple-cross env)"

# Build pure SwiftUI .xcodeproj or C/ObjC/Rust/Go apps -> signed iOS .ipa/.tipa & UDZO macOS .dmg directly on Android:
./bin/apple-cross build-xcodeproj --project-path /sdcard/Projects/MyApp/MyApp.xcodeproj \
  --platform ios --create-tipa --ipa-out /sdcard/Download/MyApp.ipa

# Optional (rooted Android running local iDroid container): stage & re-sign directly into MCMAppContainer
./bin/apple-cross deploy-idroid --ipa /sdcard/Download/MyApp.ipa --idroid-root /data/local/idroid
```

**4. Native Ubuntu 24.04 / Debian / Arch Linux Bash:**

```bash
./bin/apple-cross setup --accept-apple-sdk-license --enable-ios --install-swift
eval "$(./bin/apple-cross env)"
CARGO_TARGET_DIR="$HOME/.cache/cargo-macos" cargo build --release --target aarch64-apple-darwin
./bin/apple-cross package --app-name MyApp --bundle-id com.example.myapp \
  --arm64-binary "$HOME/.cache/cargo-macos/aarch64-apple-darwin/release/my-app" \
  --dmg-out ./dist/MyApp-arm64.dmg
```

</details>

<details><summary><b>Ecosystem Support Matrix &amp; Action Entrypoints</b></summary>

| Ecosystem | Targets | Toolchain / Env Provided | Outputs |
| --- | --- | --- | --- |
| **Pure SwiftUI `.xcodeproj` &amp; SwiftPM** | `ios/arm64`, `ios-sim/arm64`, `macos/arm64`, `macos/x86_64`, `tvos`, `watchos`, `visionos` | `actions/build-xcodeproj@v1`, `ios-arm64-swiftc`, `macos-arm64-swiftc`, `shared-spm/` pool, pure-Python `.xcassets` &amp; `.xcstrings` | `.ipa`, `.tipa`, `.app`, `UDZO` `.dmg`, AltStore JSON |
| **Rust** (`Cargo`, `Tauri v2`, `NSH`, `GPUI`, `Dioxus`, `Slint`, `PyO3`, `napi-rs`) | `arm64`, `x86_64`, `aarch64-apple-ios` | `CARGO_TARGET_*_LINKER`, `ios-arm64-clang`, `CC_*`, `BINDGEN_EXTRA_CLANG_ARGS_*`, `codesign` shim | `.app`, `.dmg`, `.pkg`, `.dSYM`, `.ipa`, `.tipa` |
| **Kotlin/Native &amp; Compose Multiplatform** (`Kotlin 2.5.0` / `CMP 1.13.0` / `Gradle 9.9.4`) | `macosArm64`, legacy `macosX64` (`<= 2.4.21`), `iosArm64` | `actions/setup-kotlin-native` (Linux-only overlay + `ld64_wrapper`) + `ios-arm64-clang` | `< 22 MiB` zero-JVM `.dmg`, `.framework`, `.ipa`, `.tipa` |
| **JVM Desktop (`jlink`)** (`JDK 21` / `25`) | `arm64`, `x86_64` | Minimized Temurin macOS JDK (zero-symlink NTFS copy) + native Mach-O `JLI_Launch` launcher | Self-contained `.app` + `.dmg` |
| **Go** (`Go 1.27+`, `CGO_ENABLED=1`, `GOOS=ios`, `Wails`, `Fyne`) | `arm64`, `x86_64`, `ios/arm64` | `macos-go-arm64` / `macos-go-x64` / `ios-go-arm64` (auto `-ldflags=-w` &amp; Windows `-B none` hygiene) | Split thin or Universal `.dmg`, `.ipa`, `.tipa` |
| **C / C++ / Objective-C** (`CMake 3.28+`, `Meson`, `brew-deps`) | `arm64`, `x86_64`, `iosArm64`, `tvos`, `watchos`, `visionos` | LLVM `21 -> 18` wrappers (`ios-arm64-clang++`), `$CMAKE_TOOLCHAIN_IOS_ARM64`, `$MESON_CROSS_IOS_ARM64`, GHCR bottles | `.app`, `.dmg`, `.pkg`, `.xcframework`, `.ipa`, `.tipa` |
| **Zig** (`zig build` + `AppKit` / `UIKit` / `Metal`) | `macos`, `ios`, `tvos`, `watchos`, `visionos` | `$ZIG_{MACOS,IOS,TVOS,WATCHOS,VISIONOS}_SDK_ARGS` | `.app`, `.dmg`, `.ipa`, `.tipa` |
| **Mini-Programs &amp; Hybrid WebView** (`H5`, `FinClip`, `uni-app`) | `ios/arm64`, `macos/arm64` | `actions/package-miniapp@v1`, `AppleCrossSceneDelegate` (iOS 16–27.2.1+), `-xcframework` &amp; fat `.a` auto-slicing | `.ipa`, `.tipa`, `.dmg`, AltStore/SideStore JSON |
| **Game Engines &amp; Audio/Video Plugins** (`Unity`, `Godot 4`, `LÖVE`, `SDL3`, `VST3`, `CLAP`, `AU`, `OBS`) | `arm64`, `x86_64`, `iosArm64` | `bundle-type: "plugin"` (`MH_BUNDLE`/`MH_DYLIB`), recursive `0755` &amp; bottom-up signing | `.vst3`/`.plugin`/`.app` + `.pkg`/`.dmg`, `.ipa`, `.tipa` |
| **.NET 8/9/10/11 &amp; Avalonia, Electron, Bun / Deno** | `arm64`, `x86_64` | Pre-built `.app` (`app-bundle:`) or single-file Mach-O re-signing via `rcodesign` | Signed `.app` + `.dmg` + `.app.tar.gz` |

| Entrypoint | Purpose |
| --- | --- |
| `ShintoKosei/apple-cross-action@v1` | All-in-one: `setup` -> optional `build-command` -> optional `package` |
| `ShintoKosei/apple-cross-action/actions/setup@v1` | Apple CLT SDK (`latest-universal` default, `sdk-v2/` cache), optional `enable-ios: "true"` (`schema=39` 5-OS synthesis), optional Rust `apple-cross-core` (`APPLE_CROSS_DISABLE_RUST_CORE=1` fallback), LLVM `21 -> 18`, `rcodesign 0.29.0`, `UDZO` `dmg` shim, `codesign` shim, `nsh`, `brew-deps` |
| `ShintoKosei/apple-cross-action/actions/setup-kotlin-native@v1` | Linux `x86_64` Kotlin/Native unlocker (`LINUX_X64` only, preserving `MINGW_X64` `P2pKit#614` metadata) |
| `ShintoKosei/apple-cross-action/actions/build-xcodeproj@v1` | Zero-secret pure SwiftUI `.xcodeproj` / `.xcworkspace` / `Package.swift` direct compiler (`shared-spm/`, `.xcassets`, `.xcstrings`, iOS `.ipa`/`.tipa`, macOS `UDZO` `.dmg`) |
| `ShintoKosei/apple-cross-action/actions/package@v1` | `.app`, `UDZO` `.dmg`, Flat `.pkg`, `.xcframework`, `.dSYM`, Homebrew Cask/Formula, updater `.app.tar.gz`, automatic `F24` alignment, `check-linkage` &amp; `APPSTORE_*` credential support |
| `ShintoKosei/apple-cross-action/actions/package-ipa@v1` | Zero-Xcode iOS `.app` -> `.ipa` / `.tipa` assembler, automatic `F23` `__AppleCrossSceneBridgeDelegate` bridge, `F24` alignment, `.icns`->`AppIcon.png`, `PrivacyInfo.xcprivacy`, bottom-up `rcodesign` signer |
| `ShintoKosei/apple-cross-action/actions/package-miniapp@v1` | Zero-Xcode H5/WebView, FinClip, and `uni-app` offline SDK packager -> `.ipa`/`.tipa`, `.dmg`, and AltStore/SideStore JSON |
| `ShintoKosei/apple-cross-action/actions/verify@v1` | Zero-SDK Mach-O/`__LINKEDIT`/`stroff % 8 == 0`/`CS_SuperBlob`/`F25` macOS-only guard/`@rpath` closure/Entitlements/`.ipa`/`.tipa`/deep `UDZO` `.dmg`/`.pkg`/`.xcframework` verifier |
| `ShintoKosei/apple-cross-action/.github/workflows/reusable-macos.yml@v1` | Turnkey `workflow_call` pipeline with artifact upload |

</details>

<details><summary><b>Zero-Xcode iOS Cross-Compile &amp; .ipa / .tipa Packaging (SwiftUI, KMP, Rust/NSH, Go CGO, C++, Zig)</b></summary>

Setting `enable-ios: "true"` synthesizes `iPhoneOS.sdk` and `iPhoneSimulator.sdk` (`schema=39`) from Apple's public login-free CLT `MacOSX.sdk` (`System/iOSSupport`) plus official `libclang_rt.ios.a` / `libclang_rt.iossim.a` — **zero Xcode, zero private R2 bucket, zero secrets, zero macOS runner**. Pair with `ShintoKosei/xcode-linux-arm-action/actions/boot-and-test@v1` for zero-secret headless iOS 27.2.1 boot &amp; screenshot E2E checks:

```yaml
- uses: ShintoKosei/apple-cross-action/actions/setup@v1
  with: { accept-apple-sdk-license: "true", enable-ios: "true" }
- run: |
    # C/C++/ObjC/ObjC++: ios-arm64-clang++ -std=c++20 -fobjc-arc ... (or -DCMAKE_TOOLCHAIN_FILE="$CMAKE_TOOLCHAIN_IOS_ARM64")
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
    package-format: both   # emits .ipa + .tipa and runs deep actions/verify automatically
```

</details>

<details><summary><b>Mini-Programs &amp; Hybrid WebView Packager (`actions/package-miniapp@v1`: H5 / FinClip / uni-app)</b></summary>

Turn frontend `dist/` (Taro H5 / uni-app H5 / Vite / Vue / React), WeChat Mini-Programs (`FinClip` `FinApplet.xcframework`), or DCloud `uni-app` offline `App-iOS-SDK` projects into signed **iOS `.ipa` / `.tipa`**, optional **macOS `.dmg`**, and **AltStore / SideStore source JSON** — all zero-Xcode and shipping `AppleCrossSceneDelegate` (iOS 16–27.2.1+ ready):

```yaml
# 1. Zero-ObjC H5 / WebView -> dual iOS .ipa/.tipa + macOS .dmg + SideStore/AltStore JSON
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
# 2. FinClip (user-supplied FinApplet.xcframework) or uni-app offline App-iOS-SDK -> .ipa
- uses: ShintoKosei/apple-cross-action/actions/package-miniapp@v1
  with:
    engine: uniapp                   # or: finclip (with sdk-path / finclip-sdk-key / applet-id)
    app-name: MyUniApp
    bundle-id: com.example.myuniapp
    uni-sdk-dir: /tmp/App-iOS-SDK
    www-dir: unpackage/resources/__UNI__DEMO/www
    dcloud-appkey: ${{ secrets.DCLOUD_APPKEY }}
```

| Capability | Details |
| --- | --- |
| **Domestic SDKs (`.xcframework` / fat `.a`)** | `ios-arm64-clang -ObjC -xcframework Foo.xcframework`; auto-thins `0xcafebabe` fat static archives (`libWeChatSDK.a`, `AlipaySDK`), strips `Headers/` from embedded dylibs, extracts static `.framework/*.bundle` to `.app` root |
| **CN Mirror Profile (`mirror-profile: "cn"`)** | Prioritizes Google GCS / Aliyun Maven Central &amp; Tsinghua TUNA / USTC Homebrew bottle mirrors |
| **Resumable Downloads** | HTTP `Range: bytes=...` `206` resume across `IncompleteRead` / timeouts + cross-origin redirect `Authorization` stripping |

</details>

<details><summary><b>Rust (edition 2024), Native Shell (nsh.dev — TSX &amp; Rust/nshm) &amp; Tauri v2 / GPUI</b></summary>

`install-codesign-shim: "true"` (default) places a cross-platform `codesign` wrapper backed by `rcodesign` (`--force`, `--sign`, `--entitlements`, `--options runtime`, `--verify --deep --strict`) on `PATH`. Setting `install-nsh: "true"` or having `nsh.json` in the workspace automatically raises `MACOSX_DEPLOYMENT_TARGET` and `min-macos-version` to `"14.0"` (`AppKit` `NSView` DisplayLink floor).

```yaml
- uses: actions/checkout@v7
- uses: dtolnay/rust-toolchain@stable
  with: { targets: "aarch64-apple-darwin,x86_64-apple-darwin" }
- uses: ShintoKosei/apple-cross-action/actions/setup@v1
  with:
    accept-apple-sdk-license: "true"
    install-nsh: "true" # Optional: installs nsh.dev CLI & keeps runtime/ intact
- run: |
    cargo build --release --target aarch64-apple-darwin
    cargo build --release --target x86_64-apple-darwin
    # Pure TSX NSH apps: nsh build --release && nsh package --target macos --sign -
- uses: ShintoKosei/apple-cross-action/actions/package@v1
  with:
    app-name: MyRustApp
    bundle-id: com.example.myrustapp
    arm64-binary: target/aarch64-apple-darwin/release/my-app
    x64-binary: target/x86_64-apple-darwin/release/my-app
```

</details>

<details><summary><b>Kotlin/Native &amp; Compose Multiplatform (Kotlin 2.5.0 + CMP 1.13.0 + Gradle 9.9.4)</b></summary>

Requires `ubuntu-24.04` (`x86_64`). JetBrains removed `macosX64` in Kotlin `2.5.0` and CMP `1.11.0` (guard fails fast; pin Kotlin `<= 2.4.21` for legacy Intel macOS). Ready-to-use workflow: [`examples/kmp-compose-macos.yml`](examples/kmp-compose-macos.yml). Full 2-job KMP iOS `.framework` -> `.ipa` relay: [`xcode-linux-arm-action/examples/kmp-compose-ios-relay.yml`](https://github.com/ShintoKosei/xcode-linux-arm-action/blob/main/examples/kmp-compose-ios-relay.yml). Real-OS test relay: [`examples/build-and-test-on-idroid.yml`](examples/build-and-test-on-idroid.yml).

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

**Zero-Xcode KMP `iosArm64` `.framework` + lightweight ObjC `main.m` shell -> `.ipa`:**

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

<details><summary><b>JVM Desktop (jlink Self-Contained .app), Go CGO, C/C++ (CMake/Meson + brew-deps) &amp; Zig</b></summary>

```yaml
# C / C++ / Objective-C with prebuilt GHCR Homebrew sysroot bottles (zero C dependency compile):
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
# JVM Desktop (jlink minimized Temurin macOS JDK 21/25 + native Mach-O JLI_Launch C launcher):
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

<details><summary><b>Game Engines (Unity / Godot 4 / LÖVE), Audio/Video Plugins (.vst3 / .clap) &amp; .NET / Electron / Bun</b></summary>

```yaml
# Audio/Video Plugins (MH_BUNDLE / MH_DYLIB) -> signed .vst3 + Flat .pkg:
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
# Unity / Godot 4 / LÖVE / Electron / .NET Avalonia pre-exported .app -> recursive 0755 + bottom-up signed UDZO .dmg:
- uses: ShintoKosei/apple-cross-action/actions/package@v1
  with:
    app-name: MyGame
    bundle-id: com.example.mygame
    app-bundle: build/StandaloneOSX/MyGame.app
    codesign-identity: "adhoc"
```

</details>

<details><summary><b>Flat .pkg Installers, .xcframework SDKs, .dSYM Symbols, Homebrew Cask, Updaters &amp; Notarization</b></summary>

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
    p12-base64: ${{ secrets.MACOS_P12_BASE64 }}            # or env: APPSTORE_CERTIFICATES_FILE_BASE64
    p12-password: ${{ secrets.MACOS_P12_PASSWORD }}        # or env: APPSTORE_CERTIFICATES_PASSWORD
    notarize: "true"
    app-store-connect-key-id: ${{ secrets.ASC_KEY_ID }}    # or env: APPSTORE_API_KEY_ID
    app-store-connect-issuer-id: ${{ secrets.ASC_ISSUER_ID }}  # or env: APPSTORE_ISSUER_ID
    app-store-connect-private-key: ${{ secrets.ASC_PRIVATE_KEY_P8 }}  # or env: APPSTORE_API_PRIVATE_KEY
```

</details>

<details><summary><b>Full Inputs, Outputs &amp; Environment Reference</b></summary>

Split thin `arm64` / `x64` `.dmg` releases are default (~50% smaller downloads &amp; faster signing than Universal fat binaries; set `universal: "true"` to merge via `llvm-lipo`). Set `APPLE_CROSS_DISABLE_RUST_CORE=1` to force the pure-Python engine on any host.

| Action | Key Inputs (`default`) | Key Outputs / Exports |
| --- | --- | --- |
| `actions/setup` | `accept-apple-sdk-license` (`"false"`), `enable-ios` (`"false"`), `ios-deployment-target` (`"16.0"`), `sdk-major-version` (`"latest-universal"` default, or `"latest"` / `"26"`), `sdk-cache-dir` (isolated under `sdk-v2/`), `sdk-archive-url` (HTTPS only), `local-sdk-path`, `deployment-target` (`"13.0"`), `install-swift` (`"false"`), `install-nsh` (`"false"`), `nsh-version`, `install-codesign-shim` (`"true"`), `brew-deps`, `mirror-profile` (`"auto"`\|`"cn"`) | `sdk-path`, `ios-sdk-path`, `ios-simulator-sdk-path`, `clang-rt-path`, `clang-rt-ios-path`, `cmake-toolchain-{arm64,x64,ios-arm64}`, `meson-cross-{arm64,x64,ios-arm64}`, `rcodesign-path`, `dmg-path`, `nsh-path`, `codesign-shim-path`; env: `SDKROOT`, `MACOSX_SDKROOT`, `IPHONEOS_SDKROOT`, `APPLE_CLANG_RT_{OSX,IOS,IOSSIM}`, `APPLE_CROSS_RUST_CORE_BIN`, `APPLE_CROSS_IOS_SCENE_BRIDGE_{OBJ,DYLIB}`, `ZIG_{MACOS,IOS,TVOS,WATCHOS,VISIONOS}_SDK_ARGS`, `CARGO_TARGET_*`, `CC_*` |
| `actions/setup-kotlin-native` | `kotlin-version` (`"2.5.0"`), `compose-version`, `targets` (`"macos_arm64"`), `konan-data-dir`, `sdk-path`, `ios-sdk-path`, `ios-simulator-sdk-path` | `init-script` (`KMP_MACOS_INIT_GRADLE`), `gradle-args` (`KMP_MACOS_GRADLE_ARGS`), `konan-dir` (`KONAN_DATA_DIR`), `overlay-repo` |
| `actions/build-xcodeproj` | `project-path`, `workspace-path`, `package-path`, `scheme`, `target`, `configuration` (`"Release"`), `platform` (`"ios"`\|`"macos"`), `bundle-id`, `deployment-target`, `create-tipa` (`"false"`), `codesign-identity` (`"adhoc"`), `p12-*`, `windows-cert-thumbprint`, `mobileprovision-*`, `entitlements-path`, `ipa-out`, `dmg-out`, `altstore-source-out` | `binary-path`, `app-path`, `ipa-path`, `tipa-path`, `dmg-path`, `altstore-source-path` (`shared-spm/` cross-workspace reuse + `cache-gc` automatic) |
| `actions/package` | `app-name`, `bundle-id`, `version` (`"1.0.0"`), `min-macos-version` (`"13.0"`), `bundle-type` (`"app"`\|`"plugin"`\|`"framework"`), `bundle-extension`, `arm64-binary`, `x64-binary`, `universal` (`"false"`), `app-bundle`, `jvm-jars-dir`, `main-class`, `jdk-version` (`"21"`), `icon-path`, `strip-symbols` (`"true"`), `extract-dsym` (`"false"`), `check-linkage` (`"true"`), `build-dmg` (`"true"`), `dmg-out`, `build-pkg` (`"false"`), `build-xcframework` (`"false"`), `generate-homebrew` (`"false"`), `build-updater-archive` (`"false"`), `codesign-identity` (`"adhoc"`), `p12-*`, `windows-cert-thumbprint`, `entitlements-path`, `notarize` (`"false"`), `app-store-connect-*` (or `APPSTORE_*` env vars) | `app-path`, `app-paths`, `dmg-paths`, `dmg-arm64-path`, `dmg-x64-path`, `dmg-universal-path`, `dsym-paths`, `pkg-paths`, `xcframework-path`, `xcframework-checksum`, `homebrew-path`, `updater-archive-paths` |
| `actions/package-ipa` | `app-name`, `bundle-id`, `display-name`, `version` (`"1"`), `short-version` (`"1.0.0"`), `min-ios-version` (`"16.0"`), `arm64-binary`, `app-bundle`, `icon-path` (`.png`\|`.icns`), `info-plist-path`, `privacy-manifest-path`, `resources-dir`, `frameworks-dir`, `scene-delegate-class` (optional; pure-UIKit auto-bridges `__AppleCrossSceneBridgeDelegate`), `strip-symbols` (`"true"`), `codesign-identity` (`"adhoc"`), `p12-*`, `windows-cert-thumbprint`, `mobileprovision-*`, `entitlements-path`, `package-format` (`"ipa"`\|`"tipa"`\|`"both"`), `output-dir` (`"dist-ios"`), `ipa-out`, `check-linkage` (`"true"`) | `app-path`, `ipa-path`, `tipa-path`, `dsym-paths`, `altstore-source-path` |
| `actions/verify` | `path` (required: Mach-O, `.app`/plugin, `.ipa`/`.tipa`, `.dmg`, `.pkg`, `.xcframework`/`.zip`), `arches` (`""`), `require-signed` (`"true"`), `check-linkage` (`"true"`), `check-nested` (`"true"`), `entitlements-path` (`""`) | Zero-SDK structural audit (`__LINKEDIT`, `LC_SYMTAB.stroff % 8 == 0`, `CS_SuperBlob`/`CodeDirectory`, `0xFADE7171` Entitlements, `F25` non-macOS 32-framework guard, `@rpath` closure, `.ipa`/`.tipa` metadata, UDIF `koly` v4 + `UDZO` `mish`/Rock Ridge payload, XAR/BOM `.pkg`, `.xcframework`); also available locally via `apple-cross verify <path>` |

</details>

---

## License & Compliance

Licensed under [`Apache-2.0`](LICENSE) (see [`NOTICE`](NOTICE) and [`SECURITY.md`](SECURITY.md)). Zero Apple or JetBrains proprietary files are committed or redistributed; setting `accept-apple-sdk-license: "true"` confirms acceptance of the [Apple Xcode and Apple SDKs Agreement](https://www.apple.com/legal/sla/docs/xcode.pdf), and `dist/post.mjs` unconditionally wipes staged SDKs and signing secrets at job teardown.
