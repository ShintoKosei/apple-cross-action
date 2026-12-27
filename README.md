# apple-cross-action

**Zero-Mac, Zero-Xcode Cross-Compiler, Signer & Packager for Native macOS and iOS Apps on Linux & WSL2**

**English** · [简体中文](README.zh-CN.md)

Cross-compile, strip, sign, notarize, and package **both native macOS** (`.app`, `.dmg`, Flat `.pkg`, `.xcframework`, `.dSYM`) **and native iOS** (`.ipa`, `.tipa` — synthesized on the fly in ~6s from Apple's public login-free CLT `iPhoneOS.sdk` + official `libclang_rt.ios.a`, with **zero Xcode**, **zero private R2 bucket**, and **zero secrets**) directly on free `ubuntu-24.04` / `ubuntu-24.04-arm` runners or locally from Windows PowerShell / WSL2 and Linux — with **zero macOS hardware**, **zero redistributed Apple binaries**, and **zero npm dependencies** (`node24` with guaranteed `post:` SDK/secret scrubbing). In production, [`ShintoKosei/Opuix`](https://github.com/ShintoKosei/Opuix) migrated to `apple-cross-action` on `ubuntu-24.04`, shrinking its signed native macOS `.dmg` from **`67.41 MiB`** to **`10.89 MiB`** at zero macOS CI cost. Pair with [`ShintoKosei/xcode-linux-arm-action`](https://github.com/ShintoKosei/xcode-linux-arm-action) for **equally zero-secret headless real iOS 27.2.1 / macOS boot &amp; screenshot verification** (`actions/boot-and-test@v1`, `actions/test-binary@v1`), plus headless `xcodebuild` for pure SwiftUI / Storyboard / CocoaPods `.xcodeproj` projects.

[![CI](https://img.shields.io/github/actions/workflow/status/ShintoKosei/apple-cross-action/ci.yml?branch=main&logo=githubactions&logoColor=white&label=CI)](https://github.com/ShintoKosei/apple-cross-action/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/ShintoKosei/apple-cross-action?display_name=tag&logo=github&logoColor=white&label=Release)](https://github.com/ShintoKosei/apple-cross-action/releases)
[![License: Apache-2.0](https://img.shields.io/badge/License-Apache--2.0-2563EB?logo=apache&logoColor=white)](LICENSE)
[![Platform](https://img.shields.io/badge/Platform-ubuntu--24.04%20%7C%20WSL2%20%7C%20PowerShell-E95420?logo=ubuntu&logoColor=white)](#quickstart)
[![Targets](https://img.shields.io/badge/Targets-macOS%20(.dmg%2F.pkg)%20%7C%20iOS%20(.ipa%2F.tipa)-111827?logo=apple&logoColor=white)](#supported-targets)

> Formerly **`ShintoKosei/macos-cross-action`** — permanent Git/Web `301` redirect preserved; both `apple-cross` and `macos-cross` CLIs are supported.

---

## Supported Targets

![macOS](https://img.shields.io/badge/macOS-arm64%20%26%20x86__64%20(.app%2F.dmg%2F.pkg)-111827?logo=apple&logoColor=white)
![iOS](https://img.shields.io/badge/iOS-16--27%2B%20arm64%20(.ipa%2F.tipa)-111827?logo=apple&logoColor=white)
![Mini-Program & WebView](https://img.shields.io/badge/Mini--Program%20%26%20WebView-H5%20%7C%20FinClip%20%7C%20uni--app-0F766E?logo=safari&logoColor=white)
![Ubuntu](https://img.shields.io/badge/Ubuntu-24.04%20x86__64%20%26%20ARM64-E95420?logo=ubuntu&logoColor=white)
![Windows WSL2](https://img.shields.io/badge/Windows-WSL2%20%2F%20PowerShell-0078D4?logo=windows&logoColor=white)

### Companion Repository Split

| Need | Recommended Repository | License |
| --- | --- | --- |
| Zero-secret **macOS** cross-compile &amp; packaging (`.app`, `.dmg`, Flat `.pkg`, `.xcframework`, `.dSYM`, Homebrew Cask, Notary API) | [**`ShintoKosei/apple-cross-action`**](https://github.com/ShintoKosei/apple-cross-action) (this repo) | `Apache-2.0` |
| Zero-Xcode / zero-secret **iOS** cross-compile &amp; `.ipa` / `.tipa` signing (pure SwiftUI `.xcodeproj`, KMP/Compose, Rust/`nsh`, Go CGO, C/C++/ObjC, Zig) | [**`ShintoKosei/apple-cross-action`**](https://github.com/ShintoKosei/apple-cross-action) (this repo) | `Apache-2.0` |
| Zero-secret headless real **iOS 27.2.1 / macOS** boot &amp; screenshot/audio verification (`actions/boot-and-test@v1`, `actions/test-binary@v1`) | [**`ShintoKosei/xcode-linux-arm-action`**](https://github.com/ShintoKosei/xcode-linux-arm-action) | `GPL-3.0-only` |
| Headless `xcodebuild` for Storyboard/XIB / CoreData / Metal / CocoaPods `.xcodeproj` / Flutter / Unity / RN | [**`ShintoKosei/xcode-linux-arm-action`**](https://github.com/ShintoKosei/xcode-linux-arm-action) | `GPL-3.0-only` |

---

## Quickstart

### 1. macOS `.dmg` (Rust -> `ubuntu-24.04`)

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

### 2. Zero-Xcode / Zero-Secret iOS `.ipa` (`ubuntu-24.04` -> optional headless iOS 27.2.1 E2E)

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
          scene-delegate-class: AppSceneDelegate   # required for iOS 27+ UIScene lifecycle
          package-format: both   # emits signed .ipa + .tipa and runs actions/verify
      # Optional zero-secret headless real iOS 27.2.1 boot & screenshot check (ubuntu-24.04-arm):
      # - uses: ShintoKosei/xcode-linux-arm-action/actions/boot-and-test@v1
      #   with:
      #     app-path: dist-ios/MyApp.app
      #     screenshot-path: artifacts/ios-launch.png
```

### 3. Zero-Secret Pure SwiftUI `.xcodeproj` -> iOS `.ipa` &amp; macOS `.dmg`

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
          platform: ios          # or "macos" for signed .dmg
          create-tipa: "true"
```

---

## Ecosystem Guides & Reference

<details><summary><b>Ecosystem Support Matrix &amp; Action Entrypoints</b></summary>

| Ecosystem | Targets | Toolchain / Env Provided | Outputs |
| --- | --- | --- | --- |
| **Rust** (`Cargo`, `Tauri v2`, `NSH`, `GPUI`, `Dioxus`, `Slint`, `PyO3`, `napi-rs`) | `arm64`, `x86_64`, `aarch64-apple-ios` | `CARGO_TARGET_*_LINKER`, `ios-arm64-clang`, `CC_*`, `BINDGEN_EXTRA_CLANG_ARGS_*`, `codesign` shim | `.app`, `.dmg`, `.pkg`, `.dSYM`, `.ipa`, `.tipa` |
| **Kotlin/Native &amp; Compose Multiplatform** (`Kotlin 2.5.0` / `CMP 1.13.0` / `Gradle 9.9.4`) | `macosArm64`, legacy `macosX64` (`<= 2.4.21`), `iosArm64` | `actions/setup-kotlin-native` (Linux-only overlay + `ld64_wrapper`) + `ios-arm64-clang` | `< 22 MiB` zero-JVM `.dmg`, `.framework`, `.ipa`, `.tipa` |
| **JVM Desktop (`jlink`)** (`JDK 21` / `25`) | `arm64`, `x86_64` | Minimized Temurin macOS JDK + native Mach-O `JLI_Launch` launcher | Self-contained `.app` + `.dmg` |
| **Go** (`Go 1.26+`, `CGO_ENABLED=1`, `GOOS=ios`, `Wails`, `Fyne`) | `arm64`, `x86_64`, `ios/arm64` | `macos-go-arm64` / `macos-go-x64` / `ios-go-arm64` (auto `-ldflags=-w` `__LINKEDIT` hygiene) | Split thin or Universal `.dmg`, `.ipa`, `.tipa` |
| **C / C++ / Objective-C** (`CMake 3.28`, `Meson`, `brew-deps`) | `arm64`, `x86_64`, `iosArm64` | LLVM `21 -> 18` wrappers (`ios-arm64-clang++`), `$CMAKE_TOOLCHAIN_IOS_ARM64`, `$MESON_CROSS_IOS_ARM64`, GHCR bottles | `.app`, `.dmg`, `.pkg`, `.xcframework`, `.ipa`, `.tipa` |
| **Zig, SwiftPM &amp; Pure SwiftUI `.xcodeproj`** | `arm64`, `x86_64`, `aarch64-ios` | `$ZIG_*_SDK_ARGS`, `install-swift: "true"` (`ios-arm64-swiftc`), `actions/build-xcodeproj@v1`, pure-Python `.xcassets`/`.xcstrings` | `.app`, `.dmg`, `.ipa`, `.tipa`, `.xcframework` |
| **Game Engines &amp; Audio/Video Plugins** (`Unity`, `Godot 4`, `LÖVE`, `SDL2`, `VST3`, `CLAP`, `AU`, `OBS`) | `arm64`, `x86_64`, `iosArm64` (`Godot 4` / `SDL2`) | `bundle-type: "plugin"` (`MH_BUNDLE`/`MH_DYLIB`), `ios-arm64-clang++`, recursive `0755` &amp; bottom-up signing | `.vst3`/`.plugin`/`.app` + `.pkg`/`.dmg`, `.ipa`, `.tipa` |
| **.NET 8/9/10 &amp; Avalonia, Electron, Bun / Deno** | `arm64`, `x86_64` | Pre-built `.app` (`app-bundle:`) or single-file Mach-O re-signing via `rcodesign` | Signed `.app` + `.dmg` + `.app.tar.gz` |

| Entrypoint | Purpose |
| --- | --- |
| `ShintoKosei/apple-cross-action@v1` | All-in-one: `setup` -> optional `build-command` -> optional `package` |
| `ShintoKosei/apple-cross-action/actions/setup@v1` | Apple CLT SDK (`latest-universal` default, namespaced `sdk-v2/` cache), optional zero-Xcode `enable-ios: "true"` (`iPhoneOS.sdk` / `iPhoneSimulator.sdk`), LLVM `21 -> 18`, `rcodesign 0.29.0`, `dmg`, `codesign` shim, `nsh`, `brew-deps` (`ubuntu-24.04` &amp; `ubuntu-24.04-arm`) |
| `ShintoKosei/apple-cross-action/actions/setup-kotlin-native@v1` | Linux `x86_64` Kotlin/Native unlocker (`LINUX_X64` only, preserving `MINGW_X64` `P2pKit#614` metadata) |
| `ShintoKosei/apple-cross-action/actions/package@v1` | `.app`, `.dmg`, Flat `.pkg`, `.xcframework`, `.dSYM`, Homebrew Cask/Formula, updater `.app.tar.gz`, automatic `check-linkage` &amp; entitlements checks |
| `ShintoKosei/apple-cross-action/actions/package-ipa@v1` | Zero-Xcode iOS `.app` -> `.ipa` / `.tipa` assembler, `.icns`->`AppIcon.png`, `PrivacyInfo.xcprivacy`, bottom-up `rcodesign` signer, POSIX ZIP modes |
| `ShintoKosei/apple-cross-action/actions/build-xcodeproj@v1` | Zero-secret pure SwiftUI `.xcodeproj` / `.xcworkspace` / `Package.swift` direct compiler (`.xcassets`, `.xcstrings`, iOS `.ipa`/`.tipa`, macOS `.dmg`) |
| `ShintoKosei/apple-cross-action/actions/verify@v1` | Zero-SDK Mach-O/`__LINKEDIT`/`CS_SuperBlob`/`@rpath` closure/Entitlements/`.ipa`/`.tipa`/`.dmg`/`.pkg`/`.xcframework` verifier (`ubuntu-24.04` &amp; `ubuntu-24.04-arm`) |
| `ShintoKosei/apple-cross-action/.github/workflows/reusable-macos.yml@v1` | Turnkey `workflow_call` pipeline with artifact upload |

</details>

<details><summary><b>Zero-Xcode iOS Cross-Compile &amp; .ipa / .tipa Packaging (KMP, Rust/NSH, Go CGO, C++, Zig)</b></summary>

Setting `enable-ios: "true"` synthesizes `iPhoneOS.sdk` and `iPhoneSimulator.sdk` in ~6s from Apple's public login-free CLT `MacOSX.sdk` (`System/iOSSupport`) plus official `libclang_rt.ios.a` / `libclang_rt.iossim.a` — **zero Xcode, zero private R2 bucket, zero secrets, zero macOS runner**. Pair with `ShintoKosei/xcode-linux-arm-action/actions/boot-and-test@v1` for zero-secret headless iOS 27.2.1 boot &amp; screenshot E2E checks:

```yaml
- uses: ShintoKosei/apple-cross-action/actions/setup@v1
  with: { accept-apple-sdk-license: "true", enable-ios: "true" }
- run: |
    # C/C++/ObjC/ObjC++: ios-arm64-clang++ -std=c++20 -fobjc-arc ... (or -DCMAKE_TOOLCHAIN_FILE="$CMAKE_TOOLCHAIN_IOS_ARM64")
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

`install-codesign-shim: "true"` (default) places a Linux `codesign` wrapper backed by `rcodesign` (`--force`, `--sign`, `--entitlements`, `--options runtime`, `--verify --deep --strict`) on `PATH`. Setting `install-nsh: "true"` or having `nsh.json` in the workspace automatically raises `MACOSX_DEPLOYMENT_TARGET` and `min-macos-version` to `"14.0"` (`AppKit` `NSView` DisplayLink floor).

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

> In `v1.0.1+`, passing `--init-script "$KMP_MACOS_INIT_GRADLE"` standalone without extra `-P` flags is equally supported: the generated init script injects default cross-compilation properties into `settings.gradle.startParameter.projectProperties` inside `gradle.beforeSettings` for Gradle 8/9 `providers.gradleProperty(...)` visibility.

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
# Standalone `--init-script "$KMP_MACOS_INIT_GRADLE"` (without extra -P flags) is equally supported in v1.0.1+.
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

<details><summary><b>JVM Desktop (jlink Self-Contained .app + Native Mach-O Launcher)</b></summary>

Cross-`jlink`s a pinned Temurin macOS JDK (`21` or `25`), strips runtime `.dylib`s, symlinks `libjli.dylib`, compiles a compact Mach-O `JLI_Launch` C launcher (`-Os -Wl,-dead_strip`), and signs bottom-up.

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

<details><summary><b>Go (Go 1.26+ CGO_ENABLED=1 / Wails / Fyne)</b></summary>

`macos-go-arm64` and `macos-go-x64` wire `GOOS=darwin`, `CGO_ENABLED=1`, LLVM Mach-O `strip`/`dsymutil`, and `-ldflags=-w` so Go's Mach-O `__LINKEDIT` stays final for `rcodesign`.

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

<details><summary><b>C / C++ / Objective-C (CMake 3.28 &amp; Meson) + Prebuilt Homebrew Sysroot (brew-deps)</b></summary>

Pass `brew-deps` to mount verified unauthenticated macOS Homebrew bottles from GHCR directly into `<sysroot>` with rewritten `.pc` files and Mach-O install names — zero C dependency compilation.

```yaml
- uses: actions/checkout@v7
- uses: ShintoKosei/apple-cross-action/actions/setup@v1
  with:
    accept-apple-sdk-license: "true"
    brew-deps: "sdl3,zstd,freetype"
- run: |
    # CMake 3.28+:
    cmake -S . -B build-arm64 -DCMAKE_TOOLCHAIN_FILE="$CMAKE_TOOLCHAIN_MACOS_ARM64" -DCMAKE_BUILD_TYPE=Release
    cmake --build build-arm64 --parallel
    # Or Meson:
    meson setup build-meson --cross-file "$MESON_CROSS_MACOS_ARM64" --buildtype=release
    meson compile -C build-meson
- uses: ShintoKosei/apple-cross-action/actions/package@v1
  with:
    app-name: NativeApp
    bundle-id: com.example.nativeapp
    arm64-binary: build-arm64/NativeApp
```

</details>

<details><summary><b>Zig (zig build + AppKit / Metal) &amp; SwiftPM (install-swift)</b></summary>

```yaml
- uses: actions/checkout@v7
- uses: ShintoKosei/apple-cross-action/actions/setup@v1
  with:
    accept-apple-sdk-license: "true"
    install-swift: "true" # Optional: only needed for SwiftPM
- run: |
    # Zig:
    zig build -Dtarget=aarch64-macos.<ver> -Doptimize=ReleaseFast -- $ZIG_MACOS_SDK_ARGS
    # Or SwiftPM:
    swift build -c release --swift-sdk "$SWIFT_SDK_ARM64"
- uses: ShintoKosei/apple-cross-action/actions/package@v1
  with:
    app-name: MyNativeApp
    bundle-id: com.example.mynativeapp
    arm64-binary: zig-out/bin/my-app
```

</details>

<details><summary><b>Game Engines (Unity / Godot 4 / LÖVE) &amp; Audio/Video Plugins (.vst3 / .clap / .component / OBS)</b></summary>

Use `bundle-type: "plugin"` for `MH_BUNDLE`/`MH_DYLIB` audio/video plugins, or `app-bundle:` for pre-exported Unity (`StandaloneOSX`), Godot 4, or LÖVE `.app` bundles (automatically fixes missing `0755` bits and signs nested `MonoBleedingEdge`/`.dylib`/`.bundle` bottom-up so Apple Silicon AMFI never flags `"App is damaged"`).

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
# Unity / Godot 4 / LÖVE pre-exported .app -> signed .dmg:
- uses: ShintoKosei/apple-cross-action/actions/package@v1
  with:
    app-name: MyGame
    bundle-id: com.example.mygame
    app-bundle: build/StandaloneOSX/MyGame.app
    codesign-identity: "adhoc"
```

</details>

<details><summary><b>.NET 8/9/10 &amp; Avalonia UI, Electron, Bun / Deno, Python (PyO3 / maturin) &amp; napi-rs</b></summary>

```yaml
# .NET / Avalonia UI (osx-arm64):
- run: dotnet publish -c Release -r osx-arm64 --self-contained -o out/osx-arm64
- uses: ShintoKosei/apple-cross-action/actions/package@v1
  with:
    app-name: MyAvaloniaApp
    bundle-id: com.example.avalonia
    arm64-binary: out/osx-arm64/MyAvaloniaApp
    resources-dir: out/osx-arm64
```

```yaml
# Electron / Bun / Deno / PyO3 maturin / napi-rs (after actions/setup@v1):
- run: |
    bun build --compile --target=bun-darwin-arm64 src/index.ts --outfile dist/my-cli
    # Or Deno:    deno compile --target aarch64-apple-darwin -o dist/my-cli main.ts
    # Or PyO3:    PYO3_NO_PYTHON=1 maturin build --release --target aarch64-apple-darwin
    # Or napi-rs: npx napi build --platform --release --target aarch64-apple-darwin
- uses: ShintoKosei/apple-cross-action/actions/package@v1
  with:
    app-name: MyElectronOrJsApp
    bundle-id: com.example.jsapp
    app-bundle: dist/mac-arm64/MyElectronApp.app # Or arm64-binary: dist/my-cli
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
    p12-base64: ${{ secrets.MACOS_P12_BASE64 }}
    p12-password: ${{ secrets.MACOS_P12_PASSWORD }}
    notarize: "true"
    app-store-connect-key-id: ${{ secrets.ASC_KEY_ID }}
    app-store-connect-issuer-id: ${{ secrets.ASC_ISSUER_ID }}
    app-store-connect-private-key: ${{ secrets.ASC_PRIVATE_KEY_P8 }}
```

</details>

<details><summary><b>Local Build on Windows PowerShell (macos-cross.ps1) &amp; WSL2 / Linux</b></summary>

All SDKs, `brew-deps`, `KONAN_DATA_DIR`, and build caches stay on native WSL2 `ext4` (`~/.cache/macos-cross/`, 0s warm start; DrvFS `/mnt/*` is blocked for caches and `/mnt/*/*.exe` Windows `PATH` pollution is stripped automatically), while finished `.dmg`/`.pkg`/`.dSYM.zip` files write directly back to Windows.

```powershell
# Windows 10/11 PowerShell (zero UAC):
irm https://raw.githubusercontent.com/ShintoKosei/apple-cross-action/main/scripts/install.ps1 | iex
macos-cross setup --accept-apple-sdk-license --kotlin-native
macos-cross build -- cargo build --release --target aarch64-apple-darwin
macos-cross package --app-name MyApp --bundle-id com.example.myapp `
  --arm64-binary target\aarch64-apple-darwin\release\my-app `
  --dmg-out "$env:USERPROFILE\Desktop\MyApp-arm64.dmg"
# Dispatch remote real-Apple-OS test workflow on free cloud ubuntu-24.04-arm (iDroid) and pull screenshots/audio/logs:
macos-cross remote-test --repo ShintoKosei/my-app --workflow build-and-test-on-idroid.yml --out-dir "$env:USERPROFILE\Desktop\e2e-results"
```

```bash
# Native Ubuntu 24.04 / WSL2 Bash:
./bin/macos-cross setup --accept-apple-sdk-license --kotlin-native
eval "$(./bin/macos-cross env --kotlin-native)"
CARGO_TARGET_DIR="$HOME/.cache/cargo-macos" cargo build --release --target aarch64-apple-darwin
./bin/macos-cross package --app-name MyApp --bundle-id com.example.myapp \
  --arm64-binary "$HOME/.cache/cargo-macos/aarch64-apple-darwin/release/my-app" \
  --dmg-out /mnt/d/Releases/MyApp-arm64.dmg
```

</details>

<details><summary><b>Full Inputs, Outputs &amp; Environment Reference</b></summary>

Split thin `arm64` / `x64` `.dmg` releases are default (~50% smaller downloads &amp; faster signing than Universal fat binaries; set `universal: "true"` to merge via `llvm-lipo`).

| Action | Key Inputs (`default`) | Key Outputs / Exports |
| --- | --- | --- |
| `actions/setup` | `accept-apple-sdk-license` (`"false"`), `enable-ios` (`"false"`), `ios-deployment-target` (`"16.0"`), `sdk-major-version` (`"latest-universal"` default, or `"latest"` / `"26"`), `sdk-cache-dir` (isolated under `sdk-v2/`), `sdk-archive-url` (HTTPS only), `local-sdk-path`, `deployment-target` (`"13.0"`), `install-swift` (`"false"`), `install-nsh` (`"false"`), `nsh-version`, `install-codesign-shim` (`"true"`), `brew-deps` | `sdk-path`, `ios-sdk-path`, `ios-simulator-sdk-path`, `clang-rt-path`, `clang-rt-ios-path`, `cmake-toolchain-{arm64,x64,ios-arm64}`, `meson-cross-{arm64,x64,ios-arm64}`, `rcodesign-path`, `dmg-path`, `nsh-path`, `codesign-shim-path`; env: `SDKROOT`, `MACOSX_SDKROOT`, `IPHONEOS_SDKROOT`, `APPLE_CLANG_RT_{OSX,IOS,IOSSIM}`, `ZIG_{MACOS,IOS}_SDK_ARGS`, `CARGO_TARGET_*`, `CC_*` |
| `actions/setup-kotlin-native` | `kotlin-version` (`"2.5.0"`), `compose-version`, `targets` (`"macos_arm64"`), `konan-data-dir`, `sdk-path`, `ios-sdk-path`, `ios-simulator-sdk-path` | `init-script` (`KMP_MACOS_INIT_GRADLE`), `gradle-args` (`KMP_MACOS_GRADLE_ARGS`), `konan-dir` (`KONAN_DATA_DIR`), `overlay-repo` |
| `actions/package` | `app-name`, `bundle-id`, `version` (`"1.0.0"`), `min-macos-version` (`"13.0"`), `bundle-type` (`"app"`\|`"plugin"`\|`"framework"`), `bundle-extension`, `arm64-binary`, `x64-binary`, `universal` (`"false"`), `app-bundle`, `jvm-jars-dir`, `main-class`, `jdk-version` (`"21"`), `icon-path`, `strip-symbols` (`"true"`), `extract-dsym` (`"false"`), `check-linkage` (`"true"`), `build-dmg` (`"true"`), `dmg-out`, `build-pkg` (`"false"`), `pkg-install-location`, `pkg-scripts-dir`, `installer-p12-*`, `build-xcframework` (`"false"`), `xcframework-*`, `generate-homebrew` (`"false"`), `homebrew-*`, `build-updater-archive` (`"false"`), `codesign-identity` (`"adhoc"`), `p12-base64`, `p12-password`, `entitlements-path`, `notarize` (`"false"`), `app-store-connect-*` | `app-path`, `app-paths`, `dmg-paths`, `dmg-arm64-path`, `dmg-x64-path`, `dmg-universal-path`, `dsym-paths`, `pkg-paths`, `xcframework-path`, `xcframework-checksum`, `homebrew-path`, `updater-archive-paths` |
| `actions/package-ipa` | `app-name`, `bundle-id`, `display-name`, `version` (`"1"`), `short-version` (`"1.0.0"`), `min-ios-version` (`"16.0"`), `arm64-binary`, `app-bundle`, `icon-path` (`.png`\|`.icns`), `info-plist-path`, `privacy-manifest-path`, `resources-dir`, `frameworks-dir`, `strip-symbols` (`"true"`), `extract-dsym` (`"false"`), `codesign-identity` (`"adhoc"`), `p12-*`, `mobileprovision-*`, `entitlements-path`, `package-format` (`"ipa"`\|`"tipa"`\|`"both"`), `output-dir` (`"dist-ios"`), `ipa-out`, `check-linkage` (`"true"`) | `app-path`, `ipa-path`, `tipa-path`, `dsym-paths` |
| `actions/verify` | `path` (required: Mach-O, `.app`/plugin, `.ipa`/`.tipa`, `.dmg`, `.pkg`, `.xcframework`/`.zip`), `arches` (`""`), `require-signed` (`"true"`), `check-linkage` (`"true"`), `check-nested` (`"true"`), `entitlements-path` (`""`) | Zero-SDK structural audit (`__LINKEDIT`, `CS_SuperBlob`/`CodeDirectory`, `0xFADE7171` Entitlements, `@rpath` closure, `.ipa`/`.tipa` metadata, UDIF `koly` v4, XAR/BOM `.pkg`, `.xcframework`); also available locally via `macos-cross verify <path>` |

</details>

---

## License & Compliance

Licensed under [`Apache-2.0`](LICENSE) (see [`NOTICE`](NOTICE) and [`SECURITY.md`](SECURITY.md)). Zero Apple or JetBrains proprietary files are committed or redistributed; setting `accept-apple-sdk-license: "true"` confirms acceptance of the [Apple Xcode and Apple SDKs Agreement](https://www.apple.com/legal/sla/docs/xcode.pdf), and `dist/post.mjs` unconditionally wipes staged SDKs and signing secrets at job teardown.
