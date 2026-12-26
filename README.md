# macos-cross-action

[![CI](https://github.com/ShintoKosei/macos-cross-action/actions/workflows/ci.yml/badge.svg)](https://github.com/ShintoKosei/macos-cross-action/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/ShintoKosei/macos-cross-action?display_name=tag)](https://github.com/ShintoKosei/macos-cross-action/releases)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
[![Platform](https://img.shields.io/badge/platform-ubuntu--24.04%20%7C%20WSL2-brightgreen.svg)](#local-build-on-windows-wsl2--linux)

**English** | [简体中文](README.zh-CN.md)

Build, strip, code-sign, notarize, and package native **macOS** applications (`.app` and compressed UDIF `.dmg`) directly on standard Linux GitHub Actions runners (`ubuntu-24.04` and `ubuntu-24.04-arm`) **or locally on Windows (WSL2 Ubuntu 24.04) and Linux workstations** — with **zero macOS hardware**, **zero redistributed Apple binaries**, and **zero npm dependencies**.

> **Real-World Showcase**: [`ShintoKosei/Opuix`](https://github.com/ShintoKosei/Opuix) migrated its macOS desktop build to `macos-cross-action` on `ubuntu-24.04`, shrinking its signed native macOS `.dmg` installer from **`67.41 MiB`** down to **`10.89 MiB`** with zero macOS CI minutes.
>
> **Need iOS `.ipa` / headless `xcodebuild` on Linux ARM64 too?** Pair this repository with its companion project [**`ShintoKosei/xcode-linux-arm-action`**](https://github.com/ShintoKosei/xcode-linux-arm-action) (see the [2-Job KMP `iosArm64` `.framework` Handoff](#2-job-kmp-iosarm64-framework-handoff-macos-cross-action--xcode-linux-arm-action) below).

---

## Ecosystem Support Matrix

| # | Ecosystem / Frameworks | macOS Targets | Build Toolchain on Linux / WSL2 | Packaging & Signing |
| --- | --- | --- | --- | --- |
| 1 | **Rust** (`Cargo`, `Tauri v2`, `Native Shell (NSH)`, `GPUI`, `Dioxus`, `Slint`, `PyO3`, `napi-rs`) | `arm64`, `x86_64` | `CARGO_TARGET_*_LINKER` (`macos-{arm64,x64}-clang`), `CC_*`, `BINDGEN_EXTRA_CLANG_ARGS_*` | Split thin or Universal `.app` + `.dmg`, `rcodesign` + Notary API |
| 2 | **Kotlin/Native & Compose Multiplatform** | `macosArm64` (Kotlin `2.5.0` / CMP `1.13.0`), legacy `macosX64` (`<= 2.4.21`), `iosArm64` | `actions/setup-kotlin-native` (3-class overlay + `ld64_wrapper`) | Stripped `< 22 MiB` zero-JVM `.dmg` or `iosArm64` `.framework` relay |
| 3 | **JVM Desktop (`jlink`)** | `arm64`, `x86_64` | Temurin macOS JDK `jlink` + compact native Mach-O `JLI_Launch` C launcher | Self-contained `.app` + `.dmg` (all runtime `.dylib`s stripped & signed) |
| 4 | **Go** (`CGO_ENABLED=1`, `Wails`, `Fyne`) | `arm64`, `x86_64` | `macos-go-arm64` & `macos-go-x64` wrappers (auto `-w` Mach-O DWARF hygiene) | Split thin or Universal `.app` + `.dmg` |
| 5 | **C / C++ / Objective-C / CMake** | `arm64`, `x86_64` | `macos-{arm64,x64}-clang{,++}` & `$CMAKE_TOOLCHAIN_MACOS_{ARM64,X86_64}` | Native `.app` + `.dmg` (`AppKit`, `Metal`, `CoreFoundation`, `@available`) |
| 6 | **Zig** (`zig build` / `AppKit` / `Metal`) | `arm64`, `x86_64` | `zig build -Dtarget=aarch64-macos` + `$ZIG_MACOS_SDK_ARGS` | Native `.app` + `.dmg` |
| 7 | **SwiftPM** | `arm64`, `x86_64` | `install-swift: "true"` + matched official Swift SDK (`$SWIFT_SDK_{ARM64,X86_64}`) | Native `.app` + `.dmg` |
| 8 | **.NET 8/9/10 & Avalonia UI** | `osx-arm64`, `osx-x64` | `dotnet publish -c Release -r osx-arm64 --self-contained` | Native `.app` + `.dmg` (all bundled `.dylib`s signed bottom-up) |
| 9 | **Electron** (`electron-builder --mac --dir`) | `arm64`, `x86_64` | Pre-built `.app` mode (`app-bundle:`) | Strict bottom-up signing of helpers, `.framework`s, `.dylib`s + `.dmg` |
| 10 | **Bun & Deno** (`--compile` single-file Mach-O) | `arm64`, `x86_64` | `bun build --compile --target=bun-darwin-arm64` / `deno compile --target aarch64-apple-darwin` | Re-signed Mach-O `.app` + `.dmg` via `rcodesign` |

---

## Highlights

- **Full Native Toolchain on Linux**: Stages LLVM 18 (`clang-18`, `lld-18`, `llvm-strip-18`, `llvm-lipo-18`), `rcodesign` 0.29.0 (pinned SHA-256), and `libdmg-hfsplus` (pinned commit) on `ubuntu-24.04` (`x86_64`) and `ubuntu-24.04-arm` (`aarch64`).
- **On-Demand Clean-Room Apple SDK Acquisition**: Fetches `CLTools_macOSNMOS_SDK` and selective compiler runtime artifacts (`libclang_rt.osx.a` for `@available` / `___isPlatformVersionAtLeast` and `usr/lib/swift/macosx`) directly from Apple's official `swscan.apple.com` catalog (or your own `sdk-archive-url` / `local-sdk-path`) at job runtime.
- **Multi-Ecosystem Ready Out of the Box**:
  - **Rust** (Cargo, Tauri, GPUI, `cc` / `bindgen`)
  - **Go** (`CGO_ENABLED=1`, Wails, Fyne via `macos-go-arm64` & `macos-go-x64`)
  - **C / C++ / Objective-C** (generated CMake toolchain files & Clang wrappers)
  - **SwiftPM** (`install-swift: "true"` with matched official Swift Linux toolchain + macOS Swift SDK bundle)
  - **Kotlin/Native & Compose Multiplatform** (`actions/setup-kotlin-native` compiles zero-JVM native `macosArm64` apps — and `iosArm64` frameworks — directly on Linux `x86_64`)
  - **JVM Desktop (`jlink`)** (custom minimized macOS JDK runtime + lightweight native Mach-O C launcher)
  - **Electron / Pre-Built `.app`** (bottom-up Mach-O signing of nested helpers, `.framework` bundles, and `.dylib`s)
- **End-to-End Signing, Notarization & Packaging**: Ad-hoc or Developer ID Application (`.p12`) signing with Hardened Runtime via `rcodesign`, Apple Notary API submission + stapling via App Store Connect `.p8` key, automatic `1024x1024` PNG-to-`.icns` conversion, and UDIF `UDZO` (`koly` v4) `.dmg` creation.
- **Guaranteed Post-Job Cleanup**: Pure Node 24 ESM (`runs.using: "node24"`, zero npm packages) with an unconditional `post:` hook (`dist/post.mjs`) that removes all temporary SDKs, staging directories, `.p12` certificates, `.p8` private keys, and password files even if a job fails or is cancelled.

---

## Architecture

```text
ubuntu-24.04 / ubuntu-24.04-arm (Node 24 ESM harness -> Python 3.12 engine)
  |
  +--> actions/setup
  |      1. Fail-closed Apple SDK license gate (accept-apple-sdk-license == "true")
  |      2. Direct Apple swscan fetch (xar/pbzx/cpio) OR sdk-archive-url / local-sdk-path
  |      3. Install LLVM 18 + pinned rcodesign 0.29.0 + pinned libdmg-hfsplus
  |      4. Export SDKROOT, Clang/Go wrappers, Cargo/Bindgen env vars, CMake toolchains, Swift SDK
  |
  +--> actions/setup-kotlin-native (optional, x86_64 runner)
  |      1. Preflight host arch + Kotlin/Compose macosX64 compatibility guard
  |      2. Compile 3-class upstream Kotlin overlay (HostManager/Apple/ClangArgs) on-runner
  |      3. Install recursive @responsefile ld64 wrapper + emit Gradle init script
  |
  +--> Caller build step (cargo / cmake / go / swift / gradle / electron-builder)
  |
  +--> actions/package
  |      1. Assemble .app (Native thin/universal, Pre-built .app, or JVM jlink)
  |      2. Optional llvm-strip-18 -x + PNG -> .icns + Info.plist + PkgInfo
  |      3. Bottom-up rcodesign signing (adhoc or Developer ID .p12) + optional Notary API staple
  |      4. Build compressed UDIF UDZO .dmg (genisoimage + dmg build)
  |
  +--> dist/post.mjs (always runs)
         Unconditionally scrubs staged SDKs, work dirs, .p12, .p8, and password files
```

---

## Legal & Clean-Room Guarantees

1. **Zero Apple or JetBrains Binary Redistribution**: This repository contains **zero** Apple SDK headers, `.pkg` installers, `.tbd` stubs, `.dylib` libraries, or modified JetBrains JARs/binaries. All third-party binaries and SDK components are fetched or compiled dynamically at CI runtime from their official upstream origins or user-controlled storage.
2. **Explicit Apple License Gate (Fail-Closed)**: `actions/setup` and the root action refuse to run unless you explicitly pass `accept-apple-sdk-license: "true"`, confirming your organization has reviewed and accepted the [Apple Xcode and Apple SDKs Agreement](https://www.apple.com/legal/sla/docs/xcode.pdf). When omitted or `"false"`, the action exits non-zero immediately before performing any network download.
3. **Ephemeral Per-Job Scrubbing (`node24` `post:`)**: Every action registers its temporary SDK staging directory, working directory, decoded `.p12`, `.p8`, and temporary password files in `$GITHUB_STATE` and a runner-temp manifest. GitHub Actions always invokes `dist/post.mjs` at job teardown—even on failure or cancellation—to delete all staged SDK files and signing secrets from the runner.

---

## Action Overview & Contracts

| Entrypoint | Purpose |
| --- | --- |
| `ShintoKosei/macos-cross-action@v1` | All-in-one action: `setup` -> optional `build-command` -> optional `package` |
| `ShintoKosei/macos-cross-action/actions/setup@v1` | Stages macOS SDK, LLVM 18, `rcodesign`, `dmg`, Clang/CMake/Cargo/Go/Swift toolchains |
| `ShintoKosei/macos-cross-action/actions/setup-kotlin-native@v1` | Unlocks Kotlin/Native macOS (and optional iOS) compilation/linking on Linux `x86_64` |
| `ShintoKosei/macos-cross-action/actions/package@v1` | Bundles `.app`, strips symbols, signs bottom-up, notarizes, and builds `.dmg` |
| `ShintoKosei/macos-cross-action/.github/workflows/reusable-macos.yml@v1` | Turnkey `workflow_call` pipeline including artifact upload |

### `actions/setup` Inputs & Exports

| Input | Default | Description |
| --- | --- | --- |
| `accept-apple-sdk-license` | `"false"` | **Required (`"true"`)** to confirm acceptance of the Apple Xcode & SDKs Agreement |
| `sdk-archive-url` | `""` | Optional private `.tar.gz`/`.tar.xz`/`.tar.zst` URL containing `MacOSX*.sdk` (and optional `iPhoneOS*.sdk`) |
| `sdk-archive-sha256` | `""` | Optional SHA-256 verification digest for `sdk-archive-url` |
| `local-sdk-path` | `""` | Optional pre-staged local `MacOSX*.sdk` directory path |
| `sdk-major-version` | `""` | Optional macOS SDK major version filter when fetching from Apple Software Update |
| `deployment-target` | `"13.0"` | Sets `MACOSX_DEPLOYMENT_TARGET` and `-mmacosx-version-min` |
| `install-swift` | `"false"` | Installs official Swift Ubuntu 24.04 toolchain + generates macOS Swift SDK bundle |
| `swift-version` | `""` | Optional explicit Swift version (auto-matched to SDK `.swiftinterface` when empty) |
| `install-nsh` | `"false"` | Installs official [Native Shell (`nsh.dev`)](https://nsh.dev/) into cached `NSH_INSTALL_DIR` (preserving adjacent `runtime/`), adds `bin/nsh` to `PATH`, and auto-bumps `MACOSX_DEPLOYMENT_TARGET` to `"14.0"` |
| `nsh-version` | `""` | Optional Native Shell version pin (or `"nightly"`) when `install-nsh: "true"` |
| `install-codesign-shim` | `"true"` | Installs an executable `codesign` compatibility shim on `PATH` backed by `rcodesign` and `src.verify_artifacts` (`-f`, `-s`, `--entitlements`, `--options runtime`, `--timestamp`, `--verify --deep --strict`, `-d`) |
| `work-dir` | `""` | Custom working directory (automatically scrubbed by `post.mjs`) |
| `sdk-cache-dir` | `""` | Optional persistent cache directory shared across matrix jobs via `actions/cache@v6` / `actions/cache/restore@v6` (stages `MacOSX.sdk`, `clt-runtime`, `rcodesign`, and `dmg` without bypassing the `accept-apple-sdk-license` gate) |

**Exported Environment & Binaries on `PATH`**:
- Core SDK: `SDKROOT`, `MACOSX_SDKROOT`, `MACOSX_DEPLOYMENT_TARGET` (automatically bumped to `"14.0"` when `install-nsh: "true"` or `nsh.json` is detected, exporting `MACOS_CROSS_NSH_DETECTED="true"`), `APPLE_CLANG_RT_OSX`, `APPLE_SWIFT_LIB_DIR`, `APPLE_CXX_INCLUDE_DIR` (plus `IPHONEOS_SDKROOT` / `IPHONESIMULATOR_SDKROOT` when present in `sdk-archive-url`)
- Wrappers & Tools on `PATH`: `macos-arm64-clang`, `macos-arm64-clang++`, `macos-x64-clang`, `macos-x64-clang++`, `macos-ld64`, `macos-go-arm64`, `macos-go-x64`, `rcodesign`, `codesign` (when `install-codesign-shim: "true"`), `dmg`, and `nsh` (`NSH_INSTALL_DIR`, when `install-nsh: "true"`)
- CMake: `CMAKE_TOOLCHAIN_MACOS_ARM64`, `CMAKE_TOOLCHAIN_MACOS_X86_64`
- Rust / Cargo / Bindgen: `CARGO_TARGET_AARCH64_APPLE_DARWIN_LINKER`, `CARGO_TARGET_X86_64_APPLE_DARWIN_LINKER`, `CARGO_TARGET_*_RUSTFLAGS`, `CC_*`, `CXX_*`, `CFLAGS_*`, `OBJCFLAGS_*`, `BINDGEN_EXTRA_CLANG_ARGS_*`
- Zig & Python (`PyO3` / `maturin`): `ZIG_MACOS_SDK_ARGS`, `PYO3_CROSS_MACOS_SDKROOT`, `ARCHFLAGS_MACOS_ARM64`, `ARCHFLAGS_MACOS_X86_64`
- Swift (when `install-swift: "true"`): `SWIFT_SDK_ARM64`, `SWIFT_SDK_X86_64`

### `actions/setup-kotlin-native` Inputs & Exports

| Input | Default | Description |
| --- | --- | --- |
| `kotlin-version` | `"2.5.0"` | Target Kotlin version (pinned commits for `2.2.21`, `2.4.10`, `2.4.20`, `2.4.21`, `2.5.0`, plus dynamic `v<ver>` lookup for newer `2.5.x`) |
| `compose-version` | `""` | Optional Compose Multiplatform version for preflight `macosX64` compatibility checks |
| `targets` | `"macos_arm64"` | Comma-separated Apple targets (`macos_arm64`, `macos_x64` on Kotlin `<= 2.4.21`, `ios_arm64`, `ios_simulator_arm64`) |
| `konan-data-dir` | `""` | Custom `KONAN_DATA_DIR` location |
| `sdk-path` | `""` | Path to `MacOSX.sdk` (defaults to `$MACOSX_SDKROOT` / `$SDKROOT`) |
| `ios-sdk-path` | `""` | Path to `iPhoneOS.sdk` (defaults to `$IPHONEOS_SDKROOT`) |
| `ios-simulator-sdk-path` | `""` | Path to `iPhoneSimulator.sdk` (defaults to `$IPHONESIMULATOR_SDKROOT`) |

**Exported Environment & Outputs**: `KMP_MACOS_INIT_GRADLE` (`init-script`), `KMP_MACOS_GRADLE_ARGS` (`gradle-args`), `KONAN_DATA_DIR` (`konan-dir`), `overlay-repo`.

> **Important Kotlin/Native Compatibility Notes**:
> - **Host Architecture**: Requires `ubuntu-24.04` (`x86_64`), because JetBrains publishes `kotlin-native-prebuilt-linux-x86_64` only.
> - **`macosX64` Removal Guard**: JetBrains removed `MACOS_X64` in Kotlin `2.5.0` and stopped publishing `macosx64` Compose artifacts in Compose Multiplatform `1.11.0`. Requesting `macos_x64` on Kotlin `>= 2.5.0` or Compose `>= 1.11.0` fails fast with a clear diagnostic. Use Kotlin `<= 2.4.21` (and Compose `< 1.11.0` or non-Compose K/N) if you still need Intel macOS binaries.
> - **Host-Intersection Metadata Safety (`P2pKit#614`)**: The runtime overlay enables Apple targets exclusively on `KonanTarget.LINUX_X64` (never `MINGW_X64`), preserving Gradle Kotlin Multiplatform's cross-host target-intersection invariants.

### `actions/package` Inputs & Outputs

| Input | Default | Description |
| --- | --- | --- |
| `app-name` | *(required)* | App name (without `.app`) |
| `bundle-id` | *(required)* | Reverse-DNS `CFBundleIdentifier` |
| `version` / `short-version` | `"1.0.0"` / `""` | `CFBundleVersion` and `CFBundleShortVersionString` |
| `min-macos-version` | `"13.0"` | `LSMinimumSystemVersion` |
| `arm64-binary` / `x64-binary` | `""` | Native Mach-O binaries (produces split thin `.dmg`s by default) |
| `universal` | `"false"` | Set `"true"` to lipo into a single fat Universal binary |
| `app-bundle` | `""` | Pre-built `.app` path (e.g., Electron) for bottom-up signing & DMG packaging |
| `jvm-jars-dir`, `main-class`, `main-jar`, `jdk-version`, `jdk-modules`, `jvm-options`, `jvm-arch` | `""`, `""`, `""`, `"21"`, `"java.base,java.desktop,java.logging,jdk.unsupported"`, `""`, `"arm64"` | JVM `jlink` self-contained `.app` mode |
| `icon-path`, `info-plist-path`, `resources-dir`, `frameworks-dir` | `""` | Optional icon (`.png` auto-converted to `.icns` or existing `.icns`), custom `Info.plist`, resources, and frameworks |
| `strip-symbols` | `"true"` | Runs `llvm-strip-18 -x` before signing |
| `codesign-identity` | `"adhoc"` | `"adhoc"` (default) or Developer ID identity when paired with `p12-file` / `p12-base64` |
| `p12-file`, `p12-base64`, `p12-password`, `entitlements-path` | `""` | Developer ID signing certificate and entitlements |
| `notarize`, `app-store-connect-key-id`, `app-store-connect-issuer-id`, `app-store-connect-private-key` | `"false"`, `""`, `""`, `""` | Apple Notary API submission + ticket stapling |
| `output-dir` / `dmg-out` / `build-dmg` | `"dist-macos"` / `""` / `"true"` | Output directory, optional exact output `.dmg` file path (supports Windows `/mnt/*` paths on WSL2 via `ext4` staging), and `.dmg` toggle |

**Outputs**: `app-path`, `app-paths`, `dmg-paths`, `dmg-arm64-path`, `dmg-x64-path`, `dmg-universal-path`.

---

## Why Split Thin `arm64` / `x64` `.dmg` Releases Beat Fat Universal Binaries

By default (`universal: "false"`), `actions/package` emits separate thin release installers (`<App>-macos-arm64.dmg` and `<App>-macos-x64.dmg`) when both architectures are provided:

1. **~50% Smaller Downloads & Lower CDN Bandwidth**: Every Apple Silicon user downloads only `arm64` code, and Intel users download only `x86_64` code—avoiding shipping dead machine code that is never executed on the target Mac.
2. **Lower Disk Footprint & Faster Launch**: Smaller bundles reduce extraction time, Spotlight indexing overhead, and memory-mapped binary footprint on user machines.
3. **Aligned With Modern macOS Hardware & Toolchains**: Apple Silicon accounts for the overwhelming majority of active macOS desktops, while Intel Macs are sunsetting (Kotlin `2.5.0` and Compose Multiplatform `1.11+` have already dropped `macosX64`).
4. **Faster Signing & Notarization in CI**: Half the bytes hashed for `LC_CODE_SIGNATURE` code directories and half the upload payload to Apple's Notary API.

If your distribution channel strictly requires a single installer, set `universal: "true"` to combine both thin slices via `llvm-lipo-18 -create`.

---

## Workflow Recipes

### 1. Rust (Cargo / Tauri / GPUI)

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

      - name: Install Rust Darwin targets and build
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

### 2. Go (`CGO_ENABLED=1` / Wails / Fyne)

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

      - name: Build arm64 and x86_64 macOS binaries with CGO enabled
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

### 3. C / C++ / Objective-C (CMake)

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

      - name: Configure and build with generated CMake toolchains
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

### 4. SwiftPM (`install-swift: "true"`)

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

      - name: Cross-compile SwiftPM executable for macOS arm64
        run: |
          swift build -c release --swift-sdk "$SWIFT_SDK_ARM64"

      - uses: ShintoKosei/macos-cross-action/actions/package@v1
        with:
          app-name: "MySwiftApp"
          bundle-id: "com.example.myswiftapp"
          arm64-binary: ".build/arm64-apple-macosx/release/MySwiftApp"
```

### 5. Kotlin/Native & Compose Multiplatform

#### Modern Native `macosArm64` (Kotlin `2.5.0` + Compose Multiplatform `1.13.0`, Zero JVM, `< 22 MiB` DMG)

```yaml
name: Release macOS (Compose Multiplatform Native)

on:
  workflow_dispatch:

jobs:
  build-macos:
    runs-on: ubuntu-24.04 # x86_64 required by JetBrains prebuilt Kotlin/Native compiler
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

      - name: Link native macOS arm64 Compose binary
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

#### Legacy Intel `macosX64` Support (Kotlin `<= 2.4.21`)

If your project must still publish Intel `macosX64` binaries alongside `macosArm64`, pin Kotlin to `2.4.21` (and Compose Multiplatform `< 1.11.0`, or omit Compose):

```yaml
      - uses: ShintoKosei/macos-cross-action/actions/setup-kotlin-native@v1
        with:
          kotlin-version: "2.4.21"
          targets: "macos_arm64,macos_x64"
```

### 6. JVM Desktop (`jlink` Self-Contained `.app` + Native Mach-O Launcher)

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

      - name: Build application JARs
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

### 7. Electron `.app` Signing, Notarization & DMG Packaging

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

      - name: Build unpacked macOS arm64 Electron .app on Linux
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

### 8. Native Shell (`nsh.dev` — TSX & Rust / `nshm`)

`macos-cross-action` includes first-class support for [Native Shell (`nsh.dev`)](https://nsh.dev/):
- `install-nsh: "true"` installs `nsh` into a whole cached `NSH_INSTALL_DIR` (keeping `runtime/` intact beside `bin/nsh`).
- Detecting `install-nsh: "true"` or `nsh.json` automatically raises `MACOSX_DEPLOYMENT_TARGET` and `LSMinimumSystemVersion` to **`14.0`** (required by AppKit `NSView` DisplayLink in `longbridge/nsh`, while preserving higher explicit values such as `"15.0"`).
- The default `codesign` shim transparently handles `nsh package --target macos --sign -` and its post-sign `codesign --verify --deep --strict` check on Linux!

#### Pure TSX Native Shell App (`nsh build` + `nsh package`)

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

      - name: Build and package Native Shell macOS .app using codesign shim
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

#### Custom Rust / `nshm` Native Shell App (`arm64` & `x86_64`)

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
          # MACOSX_DEPLOYMENT_TARGET is automatically bumped to 14.0 for NSH DisplayLink

      - name: Cross-compile Rust nshm binary for arm64 and x86_64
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

### 9. Zig (`zig build` / AppKit / Metal)

```yaml
name: Release macOS (Zig)

on:
  workflow_dispatch:

jobs:
  build-zig:
    runs-on: ubuntu-24.04
    steps:
      - uses: actions/checkout@v7

      - name: Install Zig 0.14
        run: |
          curl -fsSL https://ziglang.org/download/0.14.0/zig-linux-x86_64-0.14.0.tar.xz | tar -xJ -C /tmp
          echo "/tmp/zig-linux-x86_64-0.14.0" >> "$GITHUB_PATH"

      - uses: ShintoKosei/macos-cross-action/actions/setup@v1
        with:
          accept-apple-sdk-license: "true"

      - name: Cross-compile Zig macOS arm64 executable linked against Apple SDK
        run: |
          zig build -Doptimize=ReleaseSafe -Dtarget=aarch64-macos \
            --sysroot "$SDKROOT" \
            -Dmacos-sdk-args="$ZIG_MACOS_SDK_ARGS"
          # Or for single-file zig cc / zig build-exe:
          # zig build-exe src/main.zig -target aarch64-macos -O ReleaseSafe $ZIG_MACOS_SDK_ARGS -framework AppKit -framework Metal

      - uses: ShintoKosei/macos-cross-action/actions/package@v1
        with:
          app-name: "MyZigApp"
          bundle-id: "com.example.myzigapp"
          arm64-binary: "zig-out/bin/my-zig-app"
          codesign-identity: "adhoc"
```

### 10. .NET 8/9/10 & Avalonia UI (`osx-arm64` / `osx-x64`)

```yaml
name: Release macOS (.NET / Avalonia UI)

on:
  workflow_dispatch:

jobs:
  build-avalonia:
    runs-on: ubuntu-24.04
    steps:
      - uses: actions/checkout@v7

      - name: Install .NET 9 SDK
        run: |
          curl -fsSL https://dot.net/v1/dotnet-install.sh | bash -s -- --channel 9.0
          echo "$HOME/.dotnet" >> "$GITHUB_PATH"

      - uses: ShintoKosei/macos-cross-action/actions/setup@v1
        with:
          accept-apple-sdk-license: "true"

      - name: Publish self-contained macOS arm64 Avalonia app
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

### 11. JS/TS Native Addons (`napi-rs`) & Single-File Executables (`Bun` / `Deno`)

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

      - name: Cross-compile napi-rs macOS arm64 addon (.darwin-arm64.node)
        run: |
          rustup target add aarch64-apple-darwin
          npm ci
          npx napi build --platform --release --target aarch64-apple-darwin

      - name: Compile standalone macOS arm64 executables with Bun or Deno
        run: |
          # Bun single-file Mach-O executable:
          curl -fsSL https://bun.sh/install | bash
          "$HOME/.bun/bin/bun" build ./src/index.ts --compile --target=bun-darwin-arm64 --outfile build/my-bun-app

          # Deno single-file Mach-O executable:
          # curl -fsSL https://deno.land/install.sh | sh
          # "$HOME/.deno/bin/deno" compile --allow-all --target aarch64-apple-darwin --output build/my-deno-app src/main.ts

      - uses: ShintoKosei/macos-cross-action/actions/package@v1
        with:
          app-name: "MyBunApp"
          bundle-id: "com.example.mybunapp"
          arm64-binary: "build/my-bun-app"
          strip-symbols: "false" # Preserve appended Bun/Deno JS payload trailer
          codesign-identity: "adhoc"
```

### 12. Python Rust/C Wheels (`PyO3` / `maturin`) & Rust UI (`Dioxus` / `Slint`)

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

      - name: Cross-build macOS arm64 Python wheel with maturin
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

> **Dioxus & Slint Desktop Apps**: Both [`Dioxus`](https://dioxuslabs.com/) (WebKit/Wry) and [`Slint`](https://slint.dev/) (FemtoVG / Skia / Software renderer) are standard Rust Cargo crates targeting `aarch64-apple-darwin` and `x86_64-apple-darwin`. Use the [Rust recipe](#1-rust-cargo--tauri--gpui) above directly with `cargo build --release --target aarch64-apple-darwin` and pass the compiled binary to `actions/package`—all `CARGO_TARGET_*_LINKER`, `CC_*`, `OBJCFLAGS_*`, and `BINDGEN_EXTRA_CLANG_ARGS_*` variables are already exported for Objective-C/AppKit/Metal sub-crates.

### 13. Reusable Workflow (`reusable-macos.yml`)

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

## Local Build on Windows (WSL2) & Linux

You can run the exact same cross-compilation and `.app`/`.dmg` packaging pipeline **locally on Windows 10/11 via WSL2 (Ubuntu 24.04)** or on any native **Ubuntu 24.04 Linux** machine using the included `bin/macos-cross` CLI.

- **Persistent Native `ext4` Cache (0s Warm Startup)**: Outside GitHub Actions, `bin/macos-cross setup` stages the Apple SDK, LLVM wrappers, `rcodesign`, `dmg`, and optional Kotlin/Native overlay under `~/.cache/macos-cross/` on Linux native `ext4` and reuses them instantaneously on repeat runs (only temporary signing `.p12`/`.p8` secret files are scrubbed).
- **WSL2 Safety Built In**:
  - **Automatic DrvFS / 9p Guard**: Passing a cache path on `/mnt/[a-z]/...` warns and automatically falls back to `~/.cache/macos-cross` on native `ext4` (or fails fast with `--strict-cache-dir`), preventing Windows NTFS case-insensitivity and Apple `.framework/Versions/Current` symlink corruption.
  - **WSL `PATH` Sanitization**: Automatically strips `/mnt/[a-z]/...` Windows `.exe` entries (such as `cmake.exe` or `java.exe` under paths containing spaces and `(x86)`) so only Linux native compilers, linkers, and JDK tools are invoked.
  - **Direct Windows Desktop `.dmg` Output**: When `--output-dir` or `--dmg-out` points to a Windows drive (e.g., `/mnt/c/Users/<you>/Desktop/MyApp-arm64.dmg`), intermediate `.app` assembly, `rcodesign` signing, and `genisoimage` `/Applications` symlink staging automatically happen on Linux `ext4` before copying the finished `.dmg` onto your Windows drive.

### Step 1: One-Time Setup on Ubuntu 24.04 (WSL2 or Native Linux)

```bash
git clone https://github.com/ShintoKosei/macos-cross-action.git ~/macos-cross-action
cd ~/macos-cross-action

# First-time setup (caches persistently in ~/.cache/macos-cross on native ext4):
./bin/macos-cross setup --accept-apple-sdk-license

# Add --kotlin-native if you also build Kotlin/Native or Compose Multiplatform:
./bin/macos-cross setup --accept-apple-sdk-license --kotlin-native \
  --kotlin-version 2.5.0 --compose-version 1.13.0 --targets macos_arm64
```

Subsequent runs of `./bin/macos-cross setup --accept-apple-sdk-license` detect `~/.cache/macos-cross/state.json` and finish in **0 seconds** (pass `--force` to rebuild the cache).

### Step 2: Load the Cross-Compilation Environment

```bash
# Standard C/C++/ObjC, Rust, Go, SwiftPM environment:
eval "$(~/macos-cross-action/bin/macos-cross env)"

# Include KONAN_DATA_DIR, KMP_MACOS_INIT_GRADLE, and KMP_MACOS_GRADLE_ARGS:
eval "$(~/macos-cross-action/bin/macos-cross env --kotlin-native)"
```

### WSL2 Filesystem & Build-Cache Tip

You can keep your source repository either in native WSL2 storage (`~/projects/myapp`) **or** on a Windows drive (`/mnt/c/projects/myapp`, `/mnt/a/projects/myapp`). When your source lives on `/mnt/*`, point heavy build outputs and caches to native WSL2 `ext4` (`~/.cache/...`) for full native Linux compile speed and intact `.framework/Versions/Current` symlinks:

```bash
export CARGO_TARGET_DIR="$HOME/.cache/cargo-macos-target"
export GRADLE_USER_HOME="$HOME/.cache/gradle"
```

### Local Build + Package Recipes (Output Straight to Windows Desktop)

#### 1. Rust (Local WSL2 / Linux)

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

#### 2. Go (`CGO_ENABLED=1`, Local WSL2 / Linux)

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

#### 3. C / C++ / Objective-C with CMake (Local WSL2 / Linux)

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

#### 4. Kotlin / Compose Multiplatform `macosArm64` (Local WSL2 / Linux)

```bash
eval "$(~/macos-cross-action/bin/macos-cross env --kotlin-native)"
export GRADLE_USER_HOME="$HOME/.cache/gradle"

# Keep Gradle's build directory on native ext4 if your project source sits under /mnt/*:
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

## 2-Job KMP `iosArm64` `.framework` Handoff (`macos-cross-action` + `xcode-linux-arm-action`)

Running Gradle/JVM Kotlin/Native compilation inside an ARM64 guest emulator is slow and hits missing `MAP_JIT` APRR hardware support on Linux Neoverse runners. Splitting the build into **two zero-Mac Linux jobs** solves this cleanly:

1. **Job 1 (`ubuntu-24.04` `x86_64`)**: Uses `ShintoKosei/macos-cross-action` (`actions/setup` + `actions/setup-kotlin-native` with `targets: "ios_arm64"`) to compile and link your KMP / Compose Multiplatform `iosArm64` `.framework` natively on Linux JVM at full speed.
2. **Job 2 (`ubuntu-24.04-arm` `aarch64`)**: Downloads the `.framework` artifact and invokes `ShintoKosei/xcode-linux-arm-action` to run headless `xcodebuild` on your iOS Xcode project inside `iDroid` and sign the final `.ipa` on Linux with `rcodesign`.

```yaml
name: KMP + Compose iOS IPA (Zero macOS Runners)

on:
  workflow_dispatch:

jobs:
  build-kmp-framework:
    name: Build iosArm64 Framework on Linux x86_64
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

      - name: Compile KMP iosArm64 release framework
        run: |
          gradle --init-script "$KMP_MACOS_INIT_GRADLE" --no-daemon :shared:linkReleaseFrameworkIosArm64

      - uses: actions/upload-artifact@v7
        with:
          name: kmp-ios-framework
          path: shared/build/bin/iosArm64/releaseFramework/shared.framework

  package-ios-ipa:
    name: Build & Sign iOS IPA on Linux ARM64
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

## License, Third-Party Attributions & Compliance

- **Repository License**: Licensed under the [Apache License 2.0](LICENSE). See [NOTICE](NOTICE) for full notices.
- **Third-Party Tools (Fetched / Built Dynamically on Runners)**:
  - [`rcodesign` (`indygreg/apple-platform-rs`)](https://github.com/indygreg/apple-platform-rs) — Mozilla Public License 2.0 (MPL-2.0), downloaded at pinned release `apple-codesign/0.29.0` with SHA-256 verification.
  - [`libdmg-hfsplus` (`fanquake/libdmg-hfsplus`)](https://github.com/fanquake/libdmg-hfsplus) — Built dynamically from pinned commit on the runner for UDIF `UDZO` `.dmg` creation.
  - **LLVM / Clang / LLD 18** — Apache-2.0 with LLVM Exception, installed from Ubuntu 24.04 APT repositories.
  - **JetBrains Kotlin Compiler Sources** — Apache-2.0; upstream `HostManager.kt`, `Apple.kt`, and `ClangArgs.kt` are fetched at pinned commits and compiled locally into a transient Gradle overlay repo at runtime.
- **Apple Xcode and Apple SDKs Agreement Compliance**:
  - Users are solely responsible for ensuring their usage complies with the [Apple Xcode and Apple SDKs Agreement](https://www.apple.com/legal/sla/docs/xcode.pdf) and applicable Apple Developer Program terms.
  - This project does not host, mirror, or redistribute Apple software; every runner fetches SDK materials directly on demand only after explicit opt-in (`accept-apple-sdk-license: "true"`) and automatically scrubs them upon job completion.
