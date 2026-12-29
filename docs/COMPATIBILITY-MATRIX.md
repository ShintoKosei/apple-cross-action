# Compatibility Matrix, Toolchain Versions & Real-Project Results (`v1.8.9`)

[Back to README](../README.md) · [简体中文 README](../README.zh-CN.md) · [Engineering Findings](ENGINEERING-FINDINGS.md)

This document provides the complete **4-Host × 5-OS matrix**, **toolchain version reconciliation**, **full `M1–M17` real-project build audit with exact sizes, SHA-256 digests, build times, and `L1–L6` grades**, and **honest upstream/environment boundaries**.

---

## 1. Four-Host × Five-OS Compatibility Matrix

| Execution Host | Target OS Synthesis (`schema=40`) | Swift 6.4+ | C/C++/ObjC & CMake/Meson | Rust / Go CGO / Zig | KMP (`konanc`) | Flutter / RN / Unity / Godot / Tauri / Electron | Admin / Root Required |
| --- | --- | --- | --- | --- | --- | --- | --- |
| **Linux (`x86_64` & `arm64`)** (`ubuntu-24.04`, `ubuntu-24.04-arm`, Debian, Arch, Docker) | `macOS`, `iOS`, `watchOS`, `tvOS`, `visionOS` + Simulators | Native `swift.org` | Native LLVM `21 -> 18` | Native | `x86_64` only (`konanc` host limit) | Full (ARM64 `hermesc` auto source-build) | Zero |
| **Windows 10/11 + WSL2 (`ext4`)** | All 5 OS + Simulators | Native WSL2 `swift.org` | Native WSL2 LLVM | Native WSL2 | Full (`x86_64` WSL2) | Full (direct Windows drive writeback) | Zero UAC |
| **Pure Native Windows (`--native`, NTFS)** | All 5 OS + Simulators (`ReparsePoint == 0`, `0` CRLF `.tbd`) | Win32 Swift lacks Darwin cross driver (use WSL2 for Swift) | Win64 LLVM + Rust/PE32+ `.exe` shims + `@args.rsp` | Native Rust / Go CGO (`-B none`) / Zig | `mingw_x64` blocks Apple (use WSL2) | RN/Expo, Unity, Godot 4, Electron (virtual `0o120777` `.framework` symlinks), Avalonia, .NET NativeAOT | **Zero UAC / Zero Developer Mode** |
| **Android Termux (`aarch64` Bionic)** | All 5 OS + Simulators (`17.59s`–`19.84s` Rust 8-SDK) | Termux Swift 6.4 overlay (`2.18s` smoke; large cold modules mobile-CPU bound) | Termux LLVM 21 + 10 native ELF Rust drivers | Native Rust / Go `1.27+` CGO | No `aarch64` `konanc` | RN/Expo (ARM64 source `hermesc` or JSC), SDL3, Fyne, Dioxus, Toga, LocalSend Rust FFI | Unrooted build (`root` only for local `iDroid` deploy) |

---

## 2. Toolchain Version Reconciliation

| Dimension | Version / Policy | Verification Status |
| --- | --- | --- |
| **`apple-cross-core` Rust MSRV** | **`rustc >= 1.85.0`** (`edition = "2024"`, `Cargo.toml` `rust-version = "1.85"`) | Verified on both Windows & WSL2 via `cargo +1.85.0 test --release --locked` (**26 passed: 20 lib + 1 main + 5 CLI, 0 warnings**) and enforced in `.github/workflows/rust-core.yml` |
| **Cloud CI Toolchains (`ci.yml` / `rust-core.yml`)** | `rustc 1.101.0` + `1.85.0` MSRV job, Python `3.14`, Go `1.27.x`, Node `24` | Verified on `ubuntu-24.04`, `ubuntu-24.04-arm`, `windows-latest` |
| **Measured 4-Host Snapshots (`v1.8.9` / `v1.8.0`)** | Windows (`Python 3.15.0`, `rustc 1.101.0`, `Node v24.18.0`, `LLD 19.0.1`), WSL2 Ubuntu 26.04 (`Python 3.14.4`, `rustc 1.101.0`, `Swift 6.4.4`, `Node v22.14.0`), Android Termux `0.118.3` (`Python 3.14.11`, `rustc 1.100.1`, `Go 1.27.5`, `Clang/LLD 21.1.8`) | Dual-host `v1.8.9` `pytest` (**`264 passed, 0 skipped`** on both WSL2 & Windows, Rust ON and OFF) + `26/26` Rust tests |

---

## 3. Unified `L1–L6` Grading Rubric

| Grade | Meaning |
| --- | --- |
| **`L1`** | Source compiled to target Darwin object / bitcode / archive |
| **`L2`** | Linked cleanly against synthesized Apple SDK (`ld64.lld`) |
| **`L3`** | Packaged into `.app`, `.ipa`/`.tipa`, `UDZO` `.dmg`, `.zip`, or Flat `.pkg` |
| **`L4`** | Code-signed (`rcodesign`), 8-byte `LC_SYMTAB.stroff` aligned, `ApplicationServices = 0`, zero unexpanded `$(...)` plist macros, deep `verify_artifact_path` + Anti-Stub UI gate passed |
| **`L5`** | Installed and registered on real/virtual iOS runtime (`dyld` zero errors) |
| **`L6`** | Launched via SpringBoard with live UI rendering verified (`0` crashes, screenshot/UI-tree captured) |

---

## 4. `v1.8.9` Real-Project Build Audit (`M1–M17`)

> **Strict Honesty Notice**: All **23 fresh `v1.8.9` artifacts** below (preserving exact on-disk filenames such as `*-v200-arm64.ipa` from the pre-release validation run so every filename and SHA-256 stays 100% matched to disk) were built and passed full `L4` structural, alignment, linkage, entitlement, and anti-stub verification on WSL2 Linux and/or Native Windows NTFS (`ReparsePoint == 0`). Because OnePlus 15 ADB / Android Termux & `iDroid Beta 27.2.1` live re-testing is deferred for this wave (gating future `v2.0.0`), the **`v1.8.9` Android / `iDroid` Live** column is explicitly marked **`Pending device verification` (`待实机验证`)** — historical `v1.8.0` real-device results are listed separately in the right-most column and are never conflated with `v1.8.9` builds.

### 4.1 Fresh `v1.8.9` Verified Artifacts (23 Artifacts across Core 5 + `M12–M17`)

| ID & Project | Stack / Upstream Notes | Artifact | Exact Size | Build Time | SHA-256 | `v1.8.9` Grade | `v1.8.9` Android / `iDroid` Live | Historical `v1.8.0` Baseline |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| **`M7` `ElementX`** | Xcode 26 JSONC `project.xcproj`, 27 SPM + 3 Rust + 5 FW + 2 `.appex`, sanitized `group.io.element` & `7J4U792NQT.io.element.elementx` | `ElementX-v200-arm64.ipa` | `126,576,293 B` (`120.71 MiB`) | `992.62s` | `211f0d9f562e37f63ab583e6328203cfd894c322354ffaf747ec67e7c71f954e` | **`L4`** (`8/8` `stroff%8==0`, `AppServices=0`) | Pending (`待实机验证`) | `L5 (iDroid)` (`0` `dyld` errors, entered `SwiftUI.App.main()`) |
| **`M6` `PeopleInSpace`** | All 6 upstream `PeopleInSpaceSwiftUI/*.swift` + Kotlin `2.5.0` SwiftExport `116.94 MiB` `libSwiftExportBinary.a` + 10 modules (`-target arm64-apple-ios18.0` for `Synchronization.Mutex`) | `PeopleInSpace-v200-arm64.ipa` | `10,748,140 B` (`10.25 MiB`) | `247.92s` Gradle + `6.26s` Swift/Link | `9f9bd1ee75cfddf971816226558bbc5f8c9aba1e5755041c3b39e2058c111eb2` | **`L4`** (`authentic_ui=true`, `swiftui`, `27.24 MiB` bin `>= 4 MiB`) | Pending (`待实机验证`) | `L6 (iDroid)` (`pid=333` live SwiftUI) |
| **`M4` `LocalSend`** | Flutter `3.41.9` (engine `42d3d75a56ef`), `app.dill` `111.55 MB`, GCS `Flutter.xcframework`, 23 plugins, Cargokit `79 MiB` Rust FFI, upstream `AppDelegate.swift` (Swift `6.4.4`), **Debug JIT** (`kernel_blob.bin`) | `LocalSend-Flutter-DebugJIT-arm64.ipa` | `58,968,922 B` (`56.24 MiB`) | `42.21s` Rust + `61.71s` Swift/Link | `3b79b1edf7266130f2dc2e110e4fcac503ad90609e1b34d636d929f312341707` | **`L4`** (`authentic_ui=true`, `flutter`, `3/3` `stroff%8==0`) | Pending (`待实机验证`) | `L6 (iDroid)` (WSL2 + Termux Rust FFI `1374796560`) |
| **`M9` `ExpoApp`** | Expo `54` + RN `0.81.5` Prebuilt + Hermes `.hbc` (`1,907,347 B`) + `RCTAppDelegate` | `ExpoApp-arm64.ipa` | `9,438,832 B` (`9.00 MiB`) | `38.66s` (Metro `2.4s`) | `a89c002a110c3b1ec7547b872e0ed9c74fe6edaccceeb0a41c3db509a4d8f18a` | **`L4`** (`authentic_ui=true`, `rn`, `>= 6 MiB`, `4/4` `stroff%8==0`) | Pending (`待实机验证`) | `L6 (iDroid)` (`pid=231` live) |
| **`M3` `DioxusTodoMVC`** | Rust `Dioxus` + lossless window adoption + `UILaunchScreen: {}` + `NSAllowsLocalNetworking=true` | `DioxusTodoMVC-v200-arm64.ipa` | `1,647,599 B` (`1.57 MiB`) | `25s` Cargo + `0.60s` pack | `95b945059ccc50ea442e1904a72e61702f8d20e0eaba7ab523e6e3fedd5ed250` | **`L4`** (`1/1` `stroff%8==0`, lossless bridge + ATS) | Pending (`待实机验证`) | `L5 (iDroid)` (`WKWebView` guest XPC boundary) |
| **`M12` Unity (Win)** | `StandaloneOSX` `.app` -> Hardened Runtime `UDZO` `.dmg` (`ReparsePoint == 0`) | `UnityDemo-StandaloneOSX-win-arm64.dmg` | `10,841 B` | `2.74s` | `b93307d2fa790d24821811a8cafac5f5291172d75be15a95b8f0b6cc66dc5f91` | **`L4`** (`0o755`, Hardened Runtime, `ReparsePoint=0`) | Pending (`待实机验证`) | New in `v1.8.9` |
| **`M12` Unity (Win)** | `Unity-iPhone` IL2CPP PCH + parallel C++/ObjC++ -> `.ipa` (`ReparsePoint == 0`) | `UnityIPhoneDemo-IL2CPP-win-arm64.ipa` | `12,391 B` | `2.82s` | `d78d3903128c3658f1c9926e3ed4439afc211b761561adf331fbca1c1fb2c225` | **`L4`** (`2/2` `stroff%8==0`, sanitized entitlements) | Pending (`待实机验证`) | New in `v1.8.9` |
| **`M12` Unity (WSL2)** | `StandaloneOSX` `.app` -> Hardened Runtime `UDZO` `.dmg` | `UnityDemo-StandaloneOSX-wsl2-arm64.dmg` | `10,655 B` | `1.57s` | `4b6f76a4571859459221f2c124f3c4a895f4b592c6d6f3a38f79d0043d4c08aa` | **`L4`** (Hardened Runtime) | Pending (`待实机验证`) | New in `v1.8.9` |
| **`M12` Unity (WSL2)** | `Unity-iPhone` IL2CPP -> `.ipa` | `UnityIPhoneDemo-IL2CPP-wsl2-arm64.ipa` | `18,004 B` | `2.81s` | `1780b728f8a67bab748da7687f99eb3da5c53e88746b3d10ad4b12fbbe068273` | **`L4`** (`2/2` `stroff%8==0`, Scene bridge) | Pending (`待实机验证`) | New in `v1.8.9` |
| **`M13` Godot 4** | `dodge_the_creeps` macOS Universal `arm64+x86_64` | `GodotDodgeTheCreeps-universal.dmg` | `61,015,692 B` (`58.19 MiB`) | export+pack | `6861f516dd92f5611fc2f2477142cfaaea7004c567e8bdb939828505fd832218` | **`L4`** (Universal `arm64+x86_64`) | Pending (`待实机验证`) | New in `v1.8.9` |
| **`M13` Godot 4** | `dodge_the_creeps` iOS `libgodot.a` + `MoltenVK` + `.pck` (`1,672,464 B`) | `GodotDodgeTheCreeps-arm64.ipa` | `24,658,300 B` (`23.52 MiB`) | `8.46s` link/pack | `49dfabeaf7b0b6297dde6b987de6da0edaafe520f5f8a2c551c450d906c158d1` | **`L4`** (`1/1` `stroff%8==0`, `AppServices=0`) | Pending (`待实机验证`) | New in `v1.8.9` |
| **`M14` Bevy `v0.15.3`** | `examples/2d/2d_shapes.rs` Metal Universal2 (`-A dangerous_implicit_autorefs` for `bevy_mikktspace`) | `Bevy2DShapes-macos-universal.dmg` | `35,743,552 B` (`34.09 MiB`) | `147.48s` + `138.17s` | `873b9b7cbdc73bf89d88d23aa5747ebd013f68b105b147a1ebebe059faa236d2` | **`L4`** (`2/2` `stroff%8==0`, `/Applications` SL) | Pending (`待实机验证`) | New in `v1.8.9` |
| **`M14` Bevy `v0.15.3`** | `examples/mobile` + `ios-src/main.m` | `BevyMobile-v200-arm64.ipa` | `24,908,077 B` (`23.75 MiB`) | `142.32s` + `0.94s` | `7396172fe2db1fadc3fb11230d2c5d31d2f4b074c3733187b1beb7adf83f8b2d` | **`L4`** (`1/1` `stroff%8==0`, Scene bridge) | Pending (`待实机验证`) | New in `v1.8.9` |
| **`M15` Electron `v45.8.2` (WSL2)** | `electron-quick-start`, 4-Helper V8 JIT bottom-up sign, 15 Rock Ridge virtual symlinks (`.dmg`) & 5 `Electron Framework` symlinks (`.zip`) | `ElectronQuickStart-wsl2-arm64.dmg` / `.zip` | `123,999,131 B` (`118.25 MiB`) / `123,788,165 B` (`118.05 MiB`) | `53.64s` (incl. download) | `c33fc1acf5b21ac464e1504d8a644ce0871192de7b586309ee912e65ec8f70b5` / `74ea59fbae0aa834952e59fdd1f17ae6c1a60c058d5bc1b212815abbaf4a26dd` | **`L4`** (`0o120777` virtual symlinks, `testzip=None`) | Pending (`待实机验证`) | New in `v1.8.9` |
| **`M15` Electron `v45.8.2` (Win NTFS)** | Native Windows direct absolute path signing, **`ReparsePoint == 0`** throughout, 15 Rock Ridge virtual symlinks (`.dmg`) & 5 `0o120777` symlinks (`.zip`) | `ElectronQuickStart-win-arm64.dmg` / `.zip` | `123,995,553 B` (`118.25 MiB`) / `123,786,457 B` (`118.05 MiB`) | `11.83s` | `98a2ebe76a5f156dd017b9575eafb514332852fc6082d6ef407d3f64f4a16fbd` / `0042eb7265ee549940a8c5bfe0f4e50c3c92f9bd4d0a6d007cd2c3ae5e1cf403` | **`L4`** (`ReparsePoint=0`, `0o120777` verified) | Pending (`待实机验证`) | New in `v1.8.9` |
| **`M16` Tauri v2** | `tao 0.34.8` + `wry 0.53.5`, direct `staticlib` bypassing `xcode-script` | `TauriV2-arm64.ipa` / `TauriV2-macos-arm64.dmg` | `1,644,532 B` (`1.57 MiB`) / `539,420 B` (`0.51 MiB`) | `12.37s` / `8.28s` | `cd4a19e1ca47261277f5e432624f986c88159cf9a274d74af0a4343edd1d242b` / `4cda4c2bbcb0b9186ee858a35ca974d11816373a3679cde9efb367a0c94e1007` | **`L4`** (`1/1` `stroff%8==0`, zero `xcode-script`) | Pending (`待实机验证`) | New in `v1.8.9` |
| **`M17a` Audio Plugin** | `surge-synthesizer/clap-saw-demo` Universal2 `MH_BUNDLE` (`-DCSD_INCLUDE_GUI=FALSE` due to upstream `vstgui` `find_package(X11)`) | `ClapSawDemo-macos-universal.clap.zip` / `.pkg` | `90,446 B` / `89,175 B` | `36.33s` | `0cc39c9ee3d248e4540957650f4575b7c2cb318a6bcaf6343464def715b69a7b` / `4f8b83b51f09a0c8049f5ecb6f5b54c971c37884427198f8ae0775e71dd92719` | **`L4`** (`2/2` `stroff%8==0`, `/Library/Audio/Plug-Ins/CLAP`) | Pending (`待实机验证`) | New in `v1.8.9` |
| **`M17b` Compose Skiko Metal** | `ShintoKosei/Opuix` (`Kotlin 2.5.0` / `CMP 1.13.0` / `Skiko 0.150.2` Metal / `Swift 6.4.4`) | `OpuixGallery-macos-arm64.dmg` / `OpuixGallery-v200-arm64.ipa` | `11,598,290 B` (`11.06 MiB`) / `12,767,716 B` (`12.18 MiB`) | `363.22s` / `315.89s`+`1.01s` | `c1dec723c87853b982a1c0277681e0ff82c9c6ef1108c375efc07a7a299f6e94` / `d6dcb2452673f165cd7d241b5b1d8d842bd93a4c1724b89803adc3d7c82a81b5` | **`L4`** (`2/2` `stroff%8==0`, `AppServices=0`) | Pending (`待实机验证`) | Production macOS `.dmg` verified |

### 4.2 Existing `M1`, `M2`, `M5`, `M8`, `M10`, `M11` Baseline Projects

| ID & Project | Stack | Verified Hosts & Baseline Artifacts | `v1.8.9` Android / `iDroid` Live | Historical `v1.8.0` / `v1.7.1` Baseline |
| --- | --- | --- | --- | --- |
| **`M1` `SDL3`** | C / CMake (`SDL 3.4.22`) | Linux / WSL2 / Win NTFS / Termux (`6-Slice .xcframework` + `.ipa` + Universal2 `.dmg`) | Pending (`待实机验证`) | `L6 (iDroid)` (`pid=232`, Apple Metal snake live) |
| **`M2` `Fyne`** | Go `1.27+` CGO | Linux / WSL2 / Win NTFS / Termux (`.ipa` + Universal2 `.dmg`) | Pending (`待实机验证`) | `L6 (iDroid)` (`pid=234`, `GLKView` live) |
| **`M5` `Toga`** | Python `3.13` / PEP 730 | Linux / WSL2 / Win NTFS / Termux (`.ipa` + `.dmg`) | Pending (`待实机验证`) | `L5 (iDroid)` (embedded Python stdlib path boundary) |
| **`M8` `VLC-iOS`** | Xcode / ObjC (`AVKit` + `:http` `MobileVLCKit`) | Linux / WSL2 / Win NTFS / Termux (11 targets + ObjC `.a` + `AVKit` `.ipa`; `v1.8.9` adds `.podspec` `:http` fetcher) | Pending (`待实机验证`) | `L6 (iDroid)` (`pid=266`, `AVAudioSession` compat slice) |
| **`M10` `LibGDX`** | Java 21 `jlink` Mode 3 | Linux / WSL2 / Win NTFS / Termux (`macos-arm64.dmg` `30.27 MiB`, zero-symlink Temurin JDK 21) | Pending (`待实机验证`) | `L4` (macOS; RoboVM iOS requires macOS `xcode-select`) |
| **`M11` `Avalonia`** | `.NET 11.0` Mode 2 / NativeAOT `ilc` | Linux / WSL2 / Win NTFS (`universal.dmg`, 18 Universal2 Mach-O; `v1.8.9` adds `dotnet_ios_aot_builder.py` `ilc` path) | Pending (`待实机验证`) | `L4` (macOS; upstream `.NET` iOS workload `NETSDK1147` bypassed via direct `ilc`) |

---

## 5. Honest Environment & Upstream Notes

- **`iDroid Beta 27.2.1` Container vs Physical iPhone**: Historical `L5`/`L6 (iDroid)` results run inside an Android-hosted `iDroid` user-space Darwin container (`reims-vgpu` OpenGLES / Metal translation). Certain guest subsystems differ from stock physical iPhones — notably `WKWebView` XPC multi-process web content processes (`DioxusTodoMVC`) and cloud-signed Apple App Groups (`group.io.element` under ad-hoc sideloading). Formal TestFlight / App Store releases should be smoke-tested on a physical iPhone via Tier 1/Tier 2 signing.
- **Upstream Build Switches Used (Zero Upstream Source Edits)**:
  - `LocalSend`: Built in **Debug JIT** (`kernel_blob.bin`) because engine `42d3d75a56ef` did not yet have a prebuilt Linux `dart-ios-gen-snapshot` asset at test time; Release AOT is supported whenever a matching `gen_snapshot` binary is supplied.
  - `clap-saw-demo`: Configured with `-DCSD_INCLUDE_GUI=FALSE` because upstream `libs/vstgui/vstgui/CMakeLists.txt:55` probes `find_package(X11)` when cross-compiling from Linux.
  - `Bevy v0.15.3`: Built with `RUSTFLAGS="-A dangerous_implicit_autorefs"` because Rust `1.94+` elevated that lint to deny-by-default on upstream `bevy_mikktspace/src/generated.rs:759`.
  - `PeopleInSpace`: Compiled SwiftExport modules with `-package-name Shared -target arm64-apple-ios18.0` to match Kotlin `2.5.0` `KotlinCoroutineSupport.swift`'s use of iOS 18 `Synchronization.Mutex`.
