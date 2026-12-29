# apple-cross-action

**Zero-Mac, Zero-Xcode Apple Cross-Compilation, Signing, Packaging, Verification & TestFlight Infrastructure for Linux, WSL2, Native Windows & Android Termux**

**English** · [简体中文](README.zh-CN.md)

[![CI](https://img.shields.io/github/actions/workflow/status/ShintoKosei/apple-cross-action/ci.yml?branch=main&logo=githubactions&logoColor=white&label=CI)](https://github.com/ShintoKosei/apple-cross-action/actions/workflows/ci.yml)
[![Rust Core](https://img.shields.io/github/actions/workflow/status/ShintoKosei/apple-cross-action/rust-core.yml?branch=main&logo=rust&logoColor=white&label=Rust%20Core)](https://github.com/ShintoKosei/apple-cross-action/actions/workflows/rust-core.yml)
[![Marketplace](https://img.shields.io/badge/Marketplace-apple--cross--action-2563EB?logo=githubactions&logoColor=white)](https://github.com/marketplace/actions/macos-cross-compile-dmg-packager-linux)
[![Release](https://img.shields.io/github/v/release/ShintoKosei/apple-cross-action?display_name=tag&logo=github&logoColor=white&label=Release)](https://github.com/ShintoKosei/apple-cross-action/releases)
[![License: Apache-2.0](https://img.shields.io/badge/License-Apache--2.0-2563EB?logo=apache&logoColor=white)](LICENSE)

> Listed on GitHub Marketplace as **Apple Cross-Compile & DMG/IPA Packager (Linux)** (formerly **`ShintoKosei/macos-cross-action`** — permanent Git/Web `301` redirect and dual `apple-cross` / `macos-cross` CLIs preserved). Current release **`v1.8.9`** (floating `@v1`, the `v2.0` pre-release facade & full-ecosystem architecture readiness milestone; `v2.0.0` is reserved for after full device verification). Zero npm dependencies (`runs.using: "node24"`), zero redistributed Apple proprietary binaries, and optional pure-Rust SIMD engine **`apple-cross-core`** (`rustc >= 1.85.0` MSRV) with 100% pure-Python fallback (`APPLE_CROSS_DISABLE_RUST_CORE=1`).

## 1. Capability & Credential Boundary

| Tier | Credentials Needed | What You Can Do | Explicit Boundary |
| --- | --- | --- | --- |
| **Default (Zero-Secret)** | None (`adhoc` signing) | Synthesize 5-OS SDKs (`schema=40`), cross-compile SwiftUI / Flutter / RN / KMP / Unity / Godot / Tauri / Rust / Go / C++ / Zig, align & ad-hoc sign, pack `.dmg`/`.pkg`/`.ipa`/`.tipa`/`.xcframework`, run anti-stub verification & local/`iDroid` testing | **Not** for App Store upload or direct install on stock non-jailbroken iPhones (downstream re-signing required) |
| **Optional Tier 1** | `.p12` (+ password or Windows Cert Store) + `.mobileprovision` | Formal Developer ID & Apple Distribution / Ad-Hoc / Development signing (including multi-identity `cert-sha1`), physical iPhone install, Gatekeeper-ready `.app`/`.dmg`/`.pkg` | No Apple Notary or TestFlight upload without Tier 2 |
| **Optional Tier 2** | App Store Connect `.p8` API key (`APPSTORE_*` aliases supported) | macOS notarization & stapling (with resumable `notary-submission-id`), zero-Keychain provisioning (`actions/provision`), concurrent chunked TestFlight / App Store uploads (`actions/upload-testflight`), unconditional secret shredding (`actions/cleanup-guard`) | Requires Apple Developer Program membership |

## 2. 30-Second Quickstart

### Zero-Secret CI Build & Sign (macOS `.dmg` or iOS `.ipa` on `ubuntu-24.04`)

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
          platform: ios          # or "macos" for parallel zlib-rs SIMD UDZO .dmg
          create-tipa: "true"
```

### Zero-SDK Fast Path (`<1s`) & Multi-Host Local CLI

```bash
# Sign/verify-only CI jobs can bypass Apple CDN downloads entirely (<1s):
#   actions/setup@v1 with { skip-sdk: "true" }   (or sdk-mode: "minimal-stubs")
#
# Local CLI across Linux, WSL2, Android Termux, and Pure Native Windows (--native):
./bin/apple-cross doctor
./bin/apple-cross setup --accept-apple-sdk-license --enable-ios --install-swift
eval "$(./bin/apple-cross env)"
./bin/apple-cross package-ipa --app-name MyApp --bundle-id com.example.myapp --arm64-binary build/MyApp
# Windows PowerShell (zero-WSL2, zero-UAC, NTFS ReparsePoint == 0):
#   .\bin\apple-cross.ps1 --native setup --accept-apple-sdk-license --enable-ios
```

<details><summary><b>Optional Tier 2: Zero-Keychain Provision -> Build -> Anti-Stub Verify -> TestFlight + Unconditional Shred</b></summary>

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

## 3. Core Capability Pipeline

```mermaid
flowchart LR
    S["1. Setup<br/>schema=40 5-OS SDK<br/>skip-sdk / minimal-stubs<br/>Rust apple-cross-core"] --> B["2. Multi-Ecosystem Builders<br/>xcodeproj / SwiftPM / Flutter<br/>RN-Expo / KMP / Unity / Godot 4<br/>Tauri v2 / Bevy / Rust / Go / C++"]
    B --> P["3. Align, Sign & Pack<br/>8B LINKEDIT Alignment<br/>Entitlements Sanitization<br/>Virtual Framework Symlinks<br/>Zero-Symlink NTFS Packing"]
    P --> V["4. Zero-SDK Verify<br/>Mach-O & Linkage Audit<br/>Anti-Stub Authentic UI Gate<br/>Deep UDZO / PKG / XCF"]
    V --> D["5. Distribution<br/>UDZO .dmg / Flat .pkg<br/>.ipa / .tipa / .xcframework<br/>Apple Notary & TestFlight"]
    D --> C["6. cleanup-guard<br/>Unconditional Node 24<br/>Overwrite-Shred & Purge"]
```

| Pipeline Stage | Sub-Actions / CLI Modules | Key Clean-Room Capabilities |
| --- | --- | --- |
| **1. SDK Provisioning** | `actions/setup`, `actions/setup-kotlin-native` | Streams Apple public login-free CLT (`pbzx`/`cpio`/HTTP `206` Range), synthesizes all 5 Apple OS families + Simulators (`schema=40`), strips 32 macOS-only frameworks on mobile SDKs, and supports `<1s` `skip-sdk` / `minimal-stubs` fast paths |
| **2. Ecosystem Builders** | `actions/build-xcodeproj`, `build-flutter-ios`, `build-rn-ios`, `build-unity-apple`, `build-godot-apple`, `build-tauri-ios` | Native SwiftUI `.xcodeproj`/SwiftPM (`shared-spm/` pool + Swift macros + pure-Python asset compilers), Flutter (AOT & Debug JIT + Cargokit), RN/Expo (Prebuilt + Hermes `.hbc`), KMP (`SwiftExport` + Compose Skiko Metal), Unity, Godot 4, Tauri v2, Bevy, `.NET` NativeAOT `ilc` + `.podspec` `:http`, Rust, Go CGO, C/C++, Zig, Mini-Programs |
| **3. Align, Sign & Pack** | `actions/package`, `actions/package-ipa`, `actions/package-miniapp` | Automatic 8-byte `LC_SYMTAB.stroff` + 16-byte `LC_CODE_SIGNATURE` alignment, lossless pure-UIKit Scene bridging, profile/ad-hoc entitlements sanitization, multi-identity `.p12` (`cert-sha1`), parallel `zlib-rs` SIMD `UDZO` `.dmg`, standalone CLI `binary`, and in-memory `0o120777` virtual framework symlinks on NTFS (`ReparsePoint == 0`) |
| **4. Verify, Ship & Shred** | `actions/verify`, `actions/provision`, `actions/upload-testflight`, `actions/cleanup-guard` | Zero-SDK structural/linkage/entitlements & Anti-Stub Authentic UI gate, resumable Apple Notarization, dual-channel `app-store,developer-id` export, concurrent chunked `v1/buildUploads` TestFlight delivery, and unconditional `node24` overwrite-shredding |

## 4. 4-Host × 5-OS Compatibility Matrix

| Execution Host | Target Apple OSes (`schema=40`) | Supported Languages & Toolchains | Privilege |
| --- | --- | --- | --- |
| **Linux (`x86_64` & `arm64`)** (`ubuntu-24.04`, `ubuntu-24.04-arm`, Docker) | `macOS`, `iOS`, `watchOS`, `tvOS`, `visionOS` + Simulators | Swift 6.4+, LLVM `21->18`, Rust, Go CGO, Zig, Flutter, RN/Expo (ARM64 `hermesc` auto-build), KMP (`x86_64`), Unity, Godot 4, Tauri v2, Electron, `.NET` NativeAOT | Zero |
| **Windows 10/11 + WSL2 (`ext4`)** | All 5 OS + Simulators | Full Linux toolchain parity + KMP + Swift 6.4+ with direct Windows drive artifact writeback | Zero UAC |
| **Native Windows (`--native`, NTFS)** | All 5 OS + Simulators (`ReparsePoint == 0`, `0` CRLF `.tbd`) | Win64 LLVM + Rust/PE32+ `.exe` shims + `@args.rsp`, Rust, Go CGO, Zig, RN/Expo, Unity, Godot 4, Electron (virtual `0o120777` `.framework` symlinks), Avalonia, Windows Cert Store *(use WSL2 for Swift & KMP)* | **Zero UAC / Zero Dev Mode** |
| **Android Termux (`aarch64` Bionic)** | All 5 OS + Simulators (`17.59s`–`19.84s` Rust 8-SDK) | Termux LLVM 21 + 10 ELF Rust drivers, Rust, Go `1.27+` CGO, Swift 6.4 overlay, SDL3, Fyne, Dioxus, Toga, LocalSend Rust FFI, Expo *(no `aarch64` `konanc`/RoboVM)* | Unrooted build (`root` only for local `iDroid`) |

- **5-OS Target Coverage**: `macOS` (`arm64` / `x86_64` / Universal2 `.app`, `.dmg`, Flat `.pkg`, `.vst3`/`.clap`, standalone CLI `binary`), `iOS` / `iPadOS` (`arm64` `.ipa`/`.tipa`, `iPhoneSimulator`), `watchOS` (`Watch/*.app` + Simulator), `tvOS` (+ Simulator), and `visionOS` (`XROS` + Simulator), plus multi-slice `.xcframework.zip` + `.dSYM.zip`.
- **Production Proof**: [`ShintoKosei/Opuix`](https://github.com/ShintoKosei/Opuix) migrated to `apple-cross-action` on free `ubuntu-24.04` runners, shrinking its signed native macOS `.dmg` from **`67.41 MiB`** to **`10.89 MiB`** (`11.06 MiB` in `v1.8.9` alongside a `12.18 MiB` iOS `.ipa`) while eliminating macOS CI minutes entirely.

## 5. Real Project Test Results (`M1–M17`, Unified `L1–L6` Grading)

**Grading Rubric**: `L1` Compile -> `L2` Link -> `L3` Package -> `L4` Signed + Structural/Alignment/Linkage/Anti-Stub Gate -> `L5` Installed/Registered (`dyld` zero errors) -> `L6` Launched & Live UI Verified (`0` crashes).

| Project | Stack / Format (`v1.8.9`) | `v1.8.9` Artifact & Verified Size | `v1.8.9` Grade | `v1.8.9` Android / `iDroid 27.2.1` Live | Historical `v1.8.0` Baseline |
| --- | --- | --- | --- | --- | --- |
| **`M7` `ElementX`** | Xcode 26 JSONC, 27 SPM + 3 Rust + 5 FW + 2 `.appex` | `ElementX-v200-arm64.ipa` (`120.71 MiB`) | **`L4`** (`8/8` aligned, `AppServices=0`) | Pending | `L5 (iDroid)` (`0` `dyld` errs) |
| **`M6` `PeopleInSpace`** | Kotlin `2.5.0` SwiftExport (`116.94 MiB` `.a`) + 6 upstream SwiftUI files | `PeopleInSpace-v200-arm64.ipa` (`10.25 MiB`) | **`L4`** (`authentic_ui`, `27.24 MiB` bin) | Pending | `L6 (iDroid)` (`pid=333`) |
| **`M4` `LocalSend`** | Flutter `3.41.9` (Debug JIT) + 23 plugins + Cargokit `79 MiB` Rust + Swift `AppDelegate` | `LocalSend-Flutter-DebugJIT-arm64.ipa` (`56.24 MiB`) | **`L4`** (`authentic_ui`, `flutter`) | Pending | `L6 (iDroid)` (WSL2 + Termux) |
| **`M9` `ExpoApp`** | Expo `54` + RN `0.81.5` Prebuilt + Hermes `.hbc` (`1.91 MB`) | `ExpoApp-arm64.ipa` (`9.00 MiB`) | **`L4`** (`authentic_ui`, `rn`, `>=6 MiB`) | Pending | `L6 (iDroid)` (`pid=231`) |
| **`M3` `DioxusTodoMVC`** | Rust Dioxus + lossless window adoption + `UILaunchScreen` + local ATS | `DioxusTodoMVC-v200-arm64.ipa` (`1.57 MiB`) | **`L4`** (lossless bridge verified) | Pending | `L5 (iDroid)` (`WKWebView` guest) |
| **`M12` Unity** | `StandaloneOSX` `.dmg` & `Unity-iPhone` IL2CPP `.ipa` (Win NTFS + WSL2) | 4 artifacts (`10.6 KB`–`18.0 KB`) | **`L4`** (`ReparsePoint=0`, PCH+IL2CPP) | Pending | New in `v1.8.9` |
| **`M13` Godot 4** | `dodge_the_creeps` Universal `.dmg` + iOS `libgodot.a` + `MoltenVK` `.ipa` | `58.19 MiB` `.dmg` / `23.52 MiB` `.ipa` | **`L4`** (Universal + iOS `.pck`) | Pending | New in `v1.8.9` |
| **`M14` Bevy `v0.15.3`** | Metal Universal2 `.dmg` (`2d_shapes`) & iOS `.ipa` (`examples/mobile`) | `34.09 MiB` `.dmg` / `23.75 MiB` `.ipa` | **`L4`** (Universal2 + Scene bridge) | Pending | New in `v1.8.9` |
| **`M15` Electron `v45.8.2`** | 4-Helper V8 JIT bottom-up sign + virtual `0o120777` `.framework` symlinks (Win + WSL2) | `118.25 MiB` `.dmg` / `118.05 MiB` `.zip` (×2) | **`L4`** (`ReparsePoint=0`, 15 virtual SL) | Pending | New in `v1.8.9` |
| **`M16` Tauri v2** | `tao 0.34.8` + `wry 0.53.5` direct staticlib (zero `xcode-script`) | `1.57 MiB` `.ipa` / `0.51 MiB` `.dmg` | **`L4`** (iOS + macOS) | Pending | New in `v1.8.9` |
| **`M17a` `clap-saw-demo`** | Universal2 `MH_BUNDLE` `.clap.zip` + Flat `.pkg` (`/Library/Audio/Plug-Ins/CLAP`) | `90,446 B` `.clap.zip` / `89,175 B` `.pkg` | **`L4`** (Universal2 + Flat `.pkg`) | Pending | New in `v1.8.9` |
| **`M17b` `Opuix`** | Kotlin `2.5.0` / CMP `1.13.0` / Skiko `0.150.2` Metal / Swift `6.4.4` | `11.06 MiB` `.dmg` / `12.18 MiB` `.ipa` | **`L4`** (zero-JVM macOS + iOS) | Pending | Production macOS `.dmg` |
| **`M1`/`M2`/`M5`/`M8`/`M10`/`M11`** | `SDL3`, `Fyne` Go CGO, `Toga` Py3.13, `VLC-iOS` (`:http`), `LibGDX` JDK 21, `Avalonia` `.NET 11` | Baseline 4-host matrix artifacts (see [Compatibility Matrix](docs/COMPATIBILITY-MATRIX.md)) | **`L4`** (baseline verified) | Pending | `M1`/`M2`/`M8` `L6`, `M5` `L5`, `M10`/`M11` `L4` |

> **Honest Notes**: (1) `v1.8.9` Android Termux & OnePlus 15 `iDroid Beta 27.2.1` live re-verification is explicitly **Pending** (full device verification gates the future `v2.0.0` release) and is never conflated with historical `v1.8.0` results. (2) `iDroid` is an Android-hosted Darwin container (`reims-vgpu` OpenGLES) differing from stock physical iPhones in `WKWebView` XPC multi-process handling and cloud-signed App Groups; always smoke-test App Store submissions on physical devices. (3) Zero upstream source edits were applied; build switches used were `LocalSend` Debug JIT (awaiting prebuilt Linux `gen_snapshot` for engine `42d3d75a56ef`), `clap-saw-demo` `-DCSD_INCLUDE_GUI=FALSE` (upstream `vstgui` probes `X11` on Linux), `Bevy` `-A dangerous_implicit_autorefs` (Rust `1.94+` lint on upstream `bevy_mikktspace`), and `PeopleInSpace` `-target arm64-apple-ios18.0` (`Synchronization.Mutex` in Kotlin `2.5.0` SwiftExport).

## 6. Architecture & Performance Benchmarks

Optional pure-Rust **`apple-cross-core`** (`crates/apple-cross-core`, `edition = "2024"`, zero C build deps, `zlib-rs` SIMD) accelerates SDK synthesis, compiler driving, Mach-O alignment/verification, `UDZO` `.dmg` compression, PKZIP virtual framework symlinks, and LRU cache GC — with 100% transparent pure-Python fallback (`APPLE_CROSS_DISABLE_RUST_CORE=1`).

- **Rust Core MSRV**: **`rustc >= 1.85.0`** (`Cargo.toml` `rust-version = "1.85"`, verified locally and in `.github/workflows/rust-core.yml` via `cargo +1.85.0 test --release --locked`: **26 passed, 0 warnings** on both Windows & WSL2).
- **Cloud CI Toolchains**: `rustc 1.101.0` + `1.85.0` MSRV job, Python `3.14`, Go `1.27.x`, Node `24` (`ubuntu-24.04`, `ubuntu-24.04-arm`, `windows-latest`).
- **4-Host Measured Snapshots**: Windows/WSL2 (`rustc 1.101.0`, **`264 passed, 0 skipped`** `pytest` Rust ON & OFF on both hosts) and Android Termux (`rustc 1.100.1`, `Go 1.27.5`, `Clang/LLD 21.1.8`).
- **Dual-Mode Parity**: Every hot path carries deterministic unit and integration coverage with both Rust enabled and `APPLE_CROSS_DISABLE_RUST_CORE=1` pure-Python fallback active.

| Verified A/B Benchmark Workload (`v1.8.0` Measured Baseline) | Windows 32-Core NTFS (`ReparsePoint == 0`) | WSL2 Ubuntu 26.04 (`ext4`) |
| --- | --- | --- |
| **8-SDK Cold Synthesis** (5 Apple OS + Simulators) | Python serial `1382.653s` / 32-core `233.941s` -> Rust **`68.196s`** (**`20.27x`** / **`3.43x`**) | Python `151.037s` -> Rust **`5.976s`** (**`25.27x`**) |
| **500x Compiler Driver Invocations** (end-to-end + dry-run) | PE shim `77.545s` -> Rust **`33.824s`** (**`2.29x`**, `12.605ms/call`) | Bash `7.461s` -> Rust **`4.999s`** (**`1.49x`**, **`0.491ms/call`**) |
| **`ElementX.app` 8 Mach-O (`260.3 MiB`) Align + Verify** | Python `355.83ms` -> Rust **`84.49ms`** wall (**`4.21x`**) | Python `253.07ms` -> Rust **`15.80ms`** wall (**`16.02x`**) |
| **`AvaloniaSimpleToDo` `128.16 MiB` ISO -> `UDZO` `.dmg` (`zlib-rs` SIMD)** | Python `1.701s` -> Rust **`0.151s`** (**`11.26x`**) | Python `3.161s` -> Rust **`0.140s`** (**`22.58x`**) |
| **Cross-Workspace `shared-spm/` (`Kingfisher` 100 Swift files) & `cache-gc`** | `cache-gc` **`3.38ms`** (lock-safe) | Cold `30.433s` -> warm hit **`0.088s`** (**`345.83x`**); `cache-gc` **`1.90ms`** |
| **Android Termux `aarch64` 8-SDK Cold Synthesis** (OnePlus 15) | — | Prior Python `73.0s` -> Rust **`17.59s`–`19.835s`** (**`3.68x`**; `0.0122s` warm) |

## 7. Full Technical Documentation

- **[Inputs, Outputs & CLI Reference](docs/INPUTS-AND-OUTPUTS.md)** — Complete specs for all 14 Actions (`skip-sdk`, `minimal-stubs`, `info-plist-extra`, `;modulemap=`, `cert-sha1`, `notary-submission-id`, `channels`, anti-stub flags) and `apple-cross` CLI subcommands.
- **[Multi-Ecosystem Zero-Mac Guide](docs/FLUTTER-RN-KMP-GUIDE.md)** — Flutter (AOT & Debug JIT), React Native / Expo, KMP (`SwiftExport` & Compose Skiko Metal), `.NET` NativeAOT `ilc` + `.podspec` `:http`, Unity, Godot 4, Tauri v2, Bevy, Electron virtual framework symlinks, and Audio plugins.
- **[TestFlight, Provisioning, Notarization & Cleanup Guard](docs/TESTFLIGHT-AND-NOTARIZATION.md)** — Multi-identity `.p12`, ES256 JWT `actions/provision`, chunked `actions/upload-testflight`, outer `.dmg` signing, resumable notarization, dual-channel export, and `actions/cleanup-guard`.
- **[Compatibility Matrix & Full `M1–M17` Audit](docs/COMPATIBILITY-MATRIX.md)** — Exact sizes, SHA-256 digests, build times, toolchain reconciliation, and honest upstream/runtime boundaries.
- **[Engineering Findings Archive](docs/ENGINEERING-FINDINGS.md)** — Low-level Darwin ABI & cross-host engineering findings index (root causes, fixes, and regression tests).
- **[Changelog](CHANGELOG.md)** — Full bilingual release history (`v1.8.9` down to `v1.0.0`).

### Companion Repository Split & License

| Need | Recommended Repository | License |
| --- | --- | --- |
| Zero-Mac 5-OS build, signing, notarization, packaging (`.dmg`/`.pkg`/`.ipa`/`.tipa`/`.xcframework`), anti-stub verify & TestFlight upload | [**`ShintoKosei/apple-cross-action`**](https://github.com/ShintoKosei/apple-cross-action) (this repo) | `Apache-2.0` |
| Headless real iOS / macOS VM boot, live UI-tree/screenshot/audio E2E (`actions/boot-and-test@v1`), or CocoaPods `xcodebuild` | [**`ShintoKosei/xcode-linux-arm-action`**](https://github.com/ShintoKosei/xcode-linux-arm-action) | `GPL-3.0-only` |

Licensed under [`Apache-2.0`](LICENSE) ([`NOTICE`](NOTICE) · [`SECURITY.md`](SECURITY.md)). Setting `accept-apple-sdk-license: "true"` confirms acceptance of the [Apple Xcode and Apple SDKs Agreement](https://www.apple.com/legal/sla/docs/xcode.pdf); `dist/post.mjs` and `actions/cleanup-guard` unconditionally wipe staged SDKs and signing secrets at teardown.
