# Multi-Ecosystem Zero-Mac Build Guide (`v1.8.9`)

[Back to README](../README.md) · [简体中文 README](../README.zh-CN.md) · [Inputs & Outputs](INPUTS-AND-OUTPUTS.md)

This guide covers end-to-end zero-Mac build flows across **Flutter**, **React Native / Expo**, **Kotlin Multiplatform (SwiftExport & Compose Skiko Metal)**, **.NET 9/10/11 NativeAOT + CocoaPods `:http`**, **Unity**, **Godot 4**, **Tauri v2**, **Bevy**, **Electron**, and **Audio Plugins (`.clap` / `.vst3`)**.

---

## 1. Flutter iOS (`actions/build-flutter-ios`, `src/flutter_ios_builder.py`)

`actions/build-flutter-ios` compiles real upstream Flutter iOS apps directly on Linux, WSL2, or Windows NTFS with zero Xcode and zero stub shells:

1. **Engine & `Flutter.xcframework` Caching**: Reads `bin/internal/engine.version` from the host Flutter SDK, fetches and caches Google GCS `Flutter.xcframework` for `ios-release`, `ios-profile`, or `ios` (Debug) with zero-symlink extraction and `0o755` permissions.
2. **Dart Frontend & Asset Pipeline**: Invokes host `frontend_server.dart.snapshot` (producing `app.dill`), `font-subset` (when `tree-shake-icons: "true"`), and `impellerc` shader compilation when available.
3. **Two Honest Execution Modes**:
   - **Release / Profile AOT**: Uses a host-executable iOS ARM64 `gen_snapshot` (`ios-gen-snapshot`, `gen-snapshot-url` + `gen-snapshot-sha256`, or engine-pinned `BSD-3-Clause` companion `ShintoKosei/dart-ios-gen-snapshot` / ARM64 `ikernel` -> `gen_snapshot_arm64` -> `snapshot_assembly.S` -> `App.framework` with 8-byte `stroff` alignment).
   - **Debug JIT (`build-mode: "debug"`)**: Packages full `kernel_blob.bin` inside `App.framework` alongside Debug `Flutter.xcframework` — ideal when an engine commit has no prebuilt Linux `gen_snapshot` yet, while preserving the real Flutter engine, real plugins, and real `AppDelegate.swift`.
4. **Native Plugin Discovery & Cargokit**: Automatically discovers Flutter 3.44+ `FlutterGeneratedPluginSwiftPackage` SwiftPM plugins, legacy `.podspec` plugins, and **Cargokit** Rust FFI libraries (`librust_lib_*.a` linked via `-Wl,-force_load`), emits `GeneratedPluginRegistrant.{h,m}`, compiles upstream `ios/Runner/AppDelegate.swift` via Swift 6.4+, and packages via `package_ios` with anti-stub verification (`ui_stack="flutter"`).

```yaml
- uses: ShintoKosei/apple-cross-action/actions/setup@v1
  with: { accept-apple-sdk-license: "true", enable-ios: "true", install-swift: "true" }
- uses: ShintoKosei/apple-cross-action/actions/build-flutter-ios@v1
  with:
    project-dir: app
    build-mode: release          # or "debug" for Debug JIT (kernel_blob.bin)
    app-name: LocalSend
    bundle-id: org.localsend.localsendApp
```

---

## 2. React Native & Expo iOS (`actions/build-rn-ios`, `src/rn_expo_ios_builder.py`)

`actions/build-rn-ios` targets React Native 0.81+ and Expo 54+ with zero CocoaPods on macOS:

1. **Metro / Expo Bundling & Hermes `.hbc` Compilation**: Bundles JS/TS via Metro/Expo and compiles `main.jsbundle` to Hermes bytecode (`.hbc`), verifying the 64-bit big-endian magic (`0x1f1903c103bc1fc6` / `>Q` `0xc61fbc03c103191f`).
2. **Host-Architecture `hermesc` Resolution & ARM64 Source Fallback**: `resolve_or_build_hermesc()` inspects ELF/PE/Mach-O headers of npm-bundled `hermesc`, rejects architecture-mismatched binaries (e.g. `x86_64` npm `hermesc` on `linux-arm64` / Termux `aarch64`), and automatically builds MIT `facebook/hermes` from source via `cmake` (`-DCMAKE_POLICY_VERSION_MINIMUM=3.5` for CMake 4.x compatibility) + `ninja` cached in `tool-cache-dir`.
3. **Prebuilt `React-Core` & `Hermes` XCFrameworks**: Stages and SHA-256-verifies `React.xcframework`, `ReactNativeDependencies.xcframework`, `ReactNativeHeaders.xcframework`, and `hermes.xcframework` with zero-symlink tar extraction (skipping root `.` entries) and case-normalized `Headers/React/*.h` + `Headers/yoga/` overlays.
4. **Native Host & Authenticity Gate**: Compiles upstream `RCTAppDelegate` / `RCTReactNativeFactory` Objective-C host + native modules and runs `verify_rn_ipa_authenticity()` (enforcing `>= 6 MiB`, valid `.hbc`, real `React` linkage, and `ui_stack="rn"`).

```yaml
- uses: ShintoKosei/apple-cross-action/actions/setup@v1
  with: { accept-apple-sdk-license: "true", enable-ios: "true" }
- uses: ShintoKosei/apple-cross-action/actions/build-rn-ios@v1
  with:
    project-dir: .
    app-name: ExpoApp
    bundle-id: com.example.expoapp
```

---

## 3. Kotlin Multiplatform (`SwiftExport` & Compose Skiko Metal)

`actions/setup-kotlin-native` unlocks `macos_arm64`, `ios_arm64`, and `ios_simulator_arm64` on Linux `x86_64` / WSL2 (`Kotlin 2.5.0`, `Compose Multiplatform 1.13.0`, `Skiko 0.150.2`, `Gradle 9.9.4`):

- **Path A — Kotlin 2.5.0 `SwiftExport` + Upstream SwiftUI (`PeopleInSpace`)**:
  - Builds `:ios-export:linkSwiftExportBinaryReleaseStaticIosArm64` (`libSwiftExportBinary.a` + SwiftExport modules), compiles all upstream SwiftUI sources with `-package-name Shared -target arm64-apple-ios18.0` (required for `Synchronization.Mutex` and `package` visibility in Kotlin 2.5.0 `KotlinCoroutineSupport.swift`), and packages a real SwiftUI `.ipa` passing `require-authentic-ui: "true"` (`ui-stack: "swiftui"`, `>= 4 MiB`).
- **Path B — Compose Multiplatform Skiko Metal (`ShintoKosei/Opuix`)**:
  - Builds both native macOS (`:linkReleaseExecutableMacosArm64` -> `OpuixGallery-macos-arm64.dmg`) and iOS (`:linkReleaseFrameworkIosArm64` -> linked with upstream `iosApp/main.m` + fonts/resources -> `OpuixGallery-v200-arm64.ipa`) with zero JVM runtime.

---

## 4. `.NET 9/10/11` NativeAOT (`ilc`) & CocoaPods `:http` (`src/dotnet_ios_aot_builder.py`)

`src/dotnet_ios_aot_builder.py` bridges two classic non-macOS boundaries:

- **Direct `ilc` NativeAOT Bypass**: Runs MSBuild up to managed IL compilation with `build_msbuild_bypass_args()`, emits pure-LF `@ilc.rsp` for `ilc` (`arm64` Apple Darwin object code), and links natively via `ios-arm64-clang` / `ld64.lld` (`build_ld64_lld_link_command()`), avoiding MSBuild's macOS pairing check (`NETSDK1147`).
- **CocoaPods `.podspec` `:http` / `:sha256` Fetcher**: `fetch_podspec_http_framework()` parses Ruby `.podspec` files (handling balanced `#{s.version}` interpolation, strict HTTPS validation, SHA-256 verification, and zero-symlink NTFS extraction) to stage binary vendor XCFrameworks such as VideoLAN's `MobileVLCKit.xcframework` without running `pod install` on macOS.

---

## 5. Unity (`actions/build-unity-apple`, `src/unity_apple_builder.py`)

Supports both Apple desktop and mobile Unity exports on Windows NTFS (`ReparsePoint == 0`) and Linux/WSL2:

- **`platform: "macos"` (`StandaloneOSX` `.app` -> `.dmg`)**: Restores NTFS-lost `0o755` executable bits across `Contents/MacOS/*`, `MonoBleedingEdge/**`, `UnityPlayer.dylib`, `GameAssembly.dylib`, and `Contents/Plugins/*.bundle`, merges Unity Hardened Runtime entitlements (`allow-jit`, `allow-unsigned-executable-memory`, `disable-library-validation`), bottom-up signs, and writes a compressed `UDZO` `.dmg`.
- **`platform: "ios"` (`Unity-iPhone` IL2CPP export -> `.ipa`)**: Parses `Unity-iPhone.xcodeproj`, precompiles Objective-C++ PCH headers (`-c`), compiles `Classes/*.{m,mm}` and `Il2CppOutputProject/Source/il2cppOutput/*.cpp` in parallel (`ThreadPoolExecutor`), links `UnityFramework.framework` + `Unity-iPhone`, aligns `stroff % 8 == 0`, sanitizes entitlements, and emits a signed `.ipa`.

---

## 6. Godot 4 (`apple-cross build-godot-apple`, `src/godot_apple_builder.py`)

- Fetches and caches official `godotengine/godot` CLI + `export_templates.tpz` (zero symlinks on NTFS).
- **macOS Universal `.dmg`**: Exports headless Universal `arm64+x86_64` `.app`, restores `0o755`, bottom-up signs, and packs `UDZO` `.dmg`.
- **iOS `.ipa`**: Exports headless `.pck`, extracts `libgodot.ios.template_release.arm64.a` + `MoltenVK.xcframework`, supplies `__attribute__((weak))` C++ `godot_ios_plugins_{initialize,deinitialize}()` hooks for Godot 4.4+ built-in `main()`, links `Metal`/`AudioToolbox`/`GameController`/`QuartzCore`/`-weak_framework MetalFX`, and packs a signed `.ipa`.

---

## 7. Tauri v2 (`apple-cross build-tauri-ios`, `src/tauri_ios_builder.py`)

- Bypasses `cargo tauri ios build`'s macOS-only `xcode-script` callback loop by invoking `cargo rustc --target aarch64-apple-ios --lib --crate-type staticlib` directly.
- Compiles the `src-tauri/gen/apple` Swift/ObjC host alongside `tao`/`wry`, links `WebKit`/`UIKit`/`Metal` + lossless Scene bridge + automatic `UILaunchScreen: {}`, and signs `.ipa`; also builds Tauri v2 macOS `.dmg` (`arm64`/`x86_64`/`universal`).

---

## 8. Bevy, Electron & Audio Plugins (`.clap` / `.vst3`)

- **Bevy (Rust Metal)**: Cross-compile macOS Universal2 (`aarch64-apple-darwin` + `x86_64-apple-darwin` -> `actions/package` with `universal: "true"`) and iOS `aarch64-apple-ios` staticlib linked with `ios-src/main.m`. Note: for Bevy `v0.15.3` on Rust `1.94+`, pass `RUSTFLAGS="-A dangerous_implicit_autorefs"` for upstream `bevy_mikktspace`.
- **Electron (`v45.8.2`+, Windows NTFS & Linux/WSL2)**: Pass the extracted `Electron.app` to `actions/package` (`app-bundle:`). `package_macos.py` automatically detects Electron apps, signs strictly bottom-up (`Versions/A/{Libraries/*.dylib, Helpers/chrome_crashpad_handler}` -> `Electron Framework.framework` -> all 4 Helper `.app`s: `Helper`, `GPU`, `Renderer`, `Plugin` -> outer `.app`) with V8 JIT Hardened Runtime entitlements, and invokes Rust `framework-symlinks` + `udzo-compress` / `zip-pack` to emit real POSIX `0o120777` virtual framework symlinks inside `.dmg` (Rock Ridge `SL`+`PX`) and `.zip` (`create_system=3`) while keeping Windows NTFS disk **`ReparsePoint == 0`**.
- **Audio Plugins (`.clap` / `.vst3` / `.component`)**: Build Universal2 `MH_BUNDLE` with `CMAKE_TOOLCHAIN_MACOS_{ARM64,X64}` and package via `actions/package` with `bundle-type: "plugin"`, `bundle-extension: ".clap"` (or `".vst3"`), `build-pkg: "true"`, and `pkg-install-location: "/Library/Audio/Plug-Ins/CLAP"`. Note: for `surge-synthesizer/clap-saw-demo` on Linux hosts, pass `-DCSD_INCLUDE_GUI=FALSE` to bypass upstream `vstgui`'s `find_package(X11)` probe.
