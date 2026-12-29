# Inputs, Outputs & CLI Reference (`v1.8.9`)

[Back to README](../README.md) · [简体中文 README](../README.zh-CN.md)

This document lists every GitHub Action entrypoint (root `action.yml` + all 13 sub-actions under `actions/`), all `v1.8.9` inputs/outputs, environment variables, and local CLI (`apple-cross` / `macos-cross`) subcommands.

---

## 1. Action Entrypoints Overview (14 Actions Total)

All actions run on **`runs.using: "node24"`** with **zero npm dependencies** and unconditional teardown scrubbing (`dist/post.mjs` or `dist/cleanup-post.mjs`).

| Action Entrypoint | Role |
| --- | --- |
| `ShintoKosei/apple-cross-action@v1` | All-in-one root action: `setup` -> optional `build-command` -> optional `package` (`action.yml`) |
| `ShintoKosei/apple-cross-action/actions/setup@v1` | Stage 5-OS Apple SDK (`schema=40` / `skip-sdk` / `minimal-stubs`), Rust `apple-cross-core`, LLVM/Swift/Go/Zig wrappers, `rcodesign`, `nsh`, `brew-deps` |
| `ShintoKosei/apple-cross-action/actions/setup-kotlin-native@v1` | Linux `x86_64` Kotlin/Native bytecode overlay (`LINUX_X64`, Kotlin `2.5.0` / CMP `1.13.0`) |
| `ShintoKosei/apple-cross-action/actions/build-xcodeproj@v1` | Zero-secret pure SwiftUI `.xcodeproj` / `.xcworkspace` / `Package.swift` direct compiler -> `.ipa`/`.tipa`/`.dmg` |
| `ShintoKosei/apple-cross-action/actions/build-flutter-ios@v1` | Zero-Mac Flutter iOS compiler (Release/Profile AOT or Debug JIT, SwiftPM, podspec, Cargokit Rust FFI) -> `.ipa` |
| `ShintoKosei/apple-cross-action/actions/build-rn-ios@v1` | Zero-Mac React Native / Expo iOS compiler (Metro/Expo + Hermes `.hbc` + `React-Core-prebuilt` XCFrameworks + `RCTAppDelegate`) -> `.ipa` |
| `ShintoKosei/apple-cross-action/actions/build-unity-apple@v1` | Zero-Mac Unity `StandaloneOSX` (`.app` -> Hardened Runtime `.dmg`) & `Unity-iPhone` IL2CPP export -> `.ipa` |
| `ShintoKosei/apple-cross-action/actions/package@v1` | Package, strip, sign, notarize, and verify macOS `.app`, plugins (`.vst3`/`.clap`/`.component`), `.framework`, standalone CLI `binary`, `UDZO` `.dmg`, Flat `.pkg`, `.xcframework.zip`, `.dSYM.zip`, Homebrew Cask/Formula, and `.app.tar.gz` updaters |
| `ShintoKosei/apple-cross-action/actions/package-ipa@v1` | Assemble, strip, align, bottom-up sign, and verify iOS `.ipa` / `.tipa` + AltStore/SideStore JSON |
| `ShintoKosei/apple-cross-action/actions/package-miniapp@v1` | Package H5/WebView, FinClip (`FinApplet.xcframework`), or DCloud `uni-app` offline SDK -> `.ipa`/`.tipa` & optional `.dmg` |
| `ShintoKosei/apple-cross-action/actions/provision@v1` | Zero-Keychain App Store Connect API v1 provisioning profile fetch/create & entitlement whitelist alignment |
| `ShintoKosei/apple-cross-action/actions/upload-testflight@v1` | Pure-HTTPS concurrent chunked App Store Connect `v1/buildUploads` + `v1/buildUploadFiles` uploader for iOS `.ipa` & macOS `.pkg` |
| `ShintoKosei/apple-cross-action/actions/verify@v1` | Zero-SDK structural, Mach-O, `stroff % 8 == 0`, `@rpath`, Entitlements, Anti-Stub Authentic UI, `.dmg`, `.pkg`, and `.xcframework` verifier |
| `ShintoKosei/apple-cross-action/actions/cleanup-guard@v1` | Zero-dep `node24` unconditional secret overwrite-shredder (`.p12`/`.p8`/`.mobileprovision`/`.key`/`.pem`/`.pass`) & transient dir cleaner (`post-if: "always()"`) |

---

## 2. Root Action (`action.yml`) & `actions/setup`

### Key Setup Inputs

| Input | Default | Description |
| --- | --- | --- |
| `accept-apple-sdk-license` | `"false"` | Fail-closed confirmation of the Apple Xcode and Apple SDKs Agreement before downloading Apple CLT SDK components. |
| `skip-sdk` | `"false"` | `<1s` fast path bypassing Apple SDK staging for sign/package/verify-only jobs (zero Apple CDN fetch; license gate exempt when no Apple download occurs). |
| `sdk-mode` | `"full"` | `"full"` (Apple CLT `MacOSX.sdk` + 5-OS synthesis) or `"minimal-stubs"` (Clean-Room zero-CDN minimal symbol stubs for fast offline/CI checks). |
| `sdk-archive-url` / `sdk-archive-sha256` | `""` | Optional HTTPS URL (and pinned SHA-256) to a user-provided `.tar.gz`/`.tar.xz`/`.tar.zst` macOS SDK archive (still enforces license gate). |
| `local-sdk-path` | `""` | Path to a pre-staged local `MacOSX*.sdk` directory. |
| `sdk-cache-dir` | `""` | Persistent cache directory (`sdk-v2/` namespaced) for cross-job `actions/cache` reuse. |
| `sdk-major-version` | `""` (root: `"latest-universal"`) | Apple Software Update CLT selector (`latest-universal`, `latest`, or major version e.g. `26`). |
| `deployment-target` | `"13.0"` | `MACOSX_DEPLOYMENT_TARGET` (automatically raised to `14.0` when `install-nsh: "true"` or `nsh.json` is detected). |
| `enable-ios` / `ios-deployment-target` | `"false"` / `"16.0"` | Synthesize zero-Xcode `iPhoneOS.sdk` & `iPhoneSimulator.sdk` (`schema=40`) and export `ios-arm64-*` toolchains. |
| `enable-watchos` / `watchos-deployment-target` | `"false"` / `"10.0"` | Synthesize `WatchOS.sdk` & `WatchSimulator.sdk`. |
| `enable-tvos` / `tvos-deployment-target` | `"false"` / `"17.0"` | Synthesize `AppleTVOS.sdk` & `AppleTVSimulator.sdk`. |
| `enable-visionos` / `visionos-deployment-target` | `"false"` / `"2.0"` | Synthesize `XROS.sdk` & `XRSimulator.sdk` (visionOS). |
| `enable-all-apple-sdks` | `"false"` | Synthesize iOS, watchOS, tvOS, and visionOS SDKs in a single step. |
| `mirror-profile` | `"auto"` | `"auto"` or `"cn"` (prioritize Google GCS, Aliyun Maven Central, and TUNA/USTC Homebrew mirrors). |
| `brew-deps` | `""` | Comma-separated Homebrew Core formulas staged from GHCR macOS bottles (`BREW_SYSROOT_{ARM64,X86_64}`). |
| `install-swift` / `swift-version` | `"false"` / `""` | Install matching `swift.org` toolchain + Darwin SDK bundle (`swift-version` auto-inferred from SDK `.swiftinterface` when omitted). |
| `install-nsh` / `nsh-version` | `"false"` / `""` | Install Native Shell (`nsh.dev`) preserving adjacent `runtime/`. |
| `install-codesign-shim` | `"true"` | Install cross-platform `codesign` CLI wrapper backed by `rcodesign` + `verify_artifacts`. |
| `work-dir` | `""` | Optional working directory scrubbed automatically during `post.mjs`. |

### Key Setup Outputs & Exported Environment Variables

- **Outputs**: `sdk-path`, `clang-rt-path`, `cmake-toolchain-{arm64,x64,ios-arm64}`, `meson-cross-{arm64,x64,ios-arm64}`, `rcodesign-path`, `dmg-path`, `nsh-path`, `codesign-shim-path`, `ios-sdk-path`, `ios-simulator-sdk-path`, `clang-rt-ios-path`, `watchos-sdk-path`, `tvos-sdk-path`, `visionos-sdk-path`.
- **Environment**: `SDKROOT`, `MACOSX_SDKROOT`, `IPHONEOS_SDKROOT`, `IPHONESIMULATOR_SDKROOT`, `APPLE_CLANG_RT_{OSX,IOS,IOSSIM}`, `APPLE_CROSS_RUST_CORE_BIN`, `APPLE_CROSS_IOS_SCENE_BRIDGE_{OBJ,DYLIB}`, `ZIG_{MACOS,IOS,TVOS,WATCHOS,VISIONOS}_SDK_ARGS`, `CARGO_TARGET_*_LINKER`, `CC_*`, `BINDGEN_EXTRA_CLANG_ARGS_*`, `PYO3_CROSS_MACOS_SDKROOT`.
- **Fallback / Tuning Controls**:
  - `APPLE_CROSS_DISABLE_RUST_CORE=1`: Force 100% pure-Python implementation across all modules.
  - `APPLE_CROSS_FLAT_SDK=1`: Force zero-symlink flattened SDK materialization (default on Windows NTFS).
  - `APPLE_CROSS_SYNTH_WORKERS=<N>`: Override multi-SDK synthesis worker count.

---

## 3. Packaging & Verification Actions

### `actions/package` (macOS `.app`, Plugins, Standalone CLI Binary, `.dmg`, `.pkg`, `.xcframework`)

| Input | Default | Description |
| --- | --- | --- |
| `app-name` / `bundle-id` | required | Display/bundle name and reverse-DNS `CFBundleIdentifier`. |
| `version` / `short-version` / `min-macos-version` | `"1.0.0"` / `""` / `"13.0"` | `CFBundleVersion`, `CFBundleShortVersionString`, `LSMinimumSystemVersion`. |
| `bundle-type` / `bundle-extension` | `"app"` / `""` | `"app"` (`.app`), `"plugin"` (`.vst3`/`.clap`/`.component`/`.plugin`/`.driver`/`.bundle`), `"framework"` (`.framework`), or **`"binary"`** (`<1s` standalone signed CLI Mach-O). |
| `arm64-binary` / `x64-binary` / `universal` | `""` / `""` / `"false"` | Native binary paths; split thin `.dmg`s are default (`universal: "true"` merges via `llvm-lipo`). |
| `app-bundle` | `""` | Pre-built `.app` directory (Electron 4-Helper auto-detection + V8 JIT Hardened Runtime entitlements + virtual Versioned `.framework` symlinks in `.dmg`/`.zip`, Unity, Godot 4, Avalonia). |
| `jvm-jars-dir` / `main-class` / `main-jar` / `jdk-version` / `jdk-modules` / `jvm-options` / `jvm-arch` | `""` / `"21"` / `"arm64"` | Self-contained `jlink` Temurin macOS JDK bundle + native `JLI_Launch` Mach-O launcher (zero-symlink on Windows NTFS). |
| `icon-path` / `info-plist-path` / `info-plist-extra` | `""` | `.png` (auto-converted to `.icns`) or `.icns`, custom `Info.plist`, and **`info-plist-extra`** (JSON object or `KEY=VALUE` lines merged into `Info.plist`). |
| `resources-dir` / `frameworks-dir` | `""` | Directories copied into `Contents/Resources/` and `Contents/Frameworks/`. |
| `strip-symbols` / `extract-dsym` / `check-linkage` | `"true"` / `"false"` / `"true"` | `llvm-strip -x`, `.dSYM.zip` extraction before strip, post-sign linkage & alignment audit. |
| `codesign-identity` / `p12-file` / `p12-base64` / `p12-password` | `"adhoc"` / `""` | Ad-hoc or Developer ID / Apple Distribution signing (also honors secret-masked `APPSTORE_CERTIFICATES_*` env vars). |
| `cert-sha1` | `""` | **New in `v1.8.9`**: 40-char SHA-1 thumbprint selecting a specific identity from a multi-identity `.p12`. |
| `windows-cert-thumbprint` | `""` | SHA-1 thumbprint in Windows `CurrentUser\My` store for native `rcodesign.exe`. |
| `entitlements-path` | `""` | Entitlements XML plist (auto-formatted with `main:` scope prefix on Windows drive paths). |
| `notarize` / `notary-submission-id` | `"false"` / `""` | Submit signed `.dmg`/`.pkg`/`.zip` to Apple Notary + staple; **`notary-submission-id`** resumes waiting/stapling without re-uploading. |
| `channels` | `""` | **New in `v1.8.9`**: Comma-separated channels (e.g. `"app-store,developer-id"`) exporting both `.pkg` and `.dmg` in a single build. |
| `app-store-connect-key-id` / `issuer-id` / `private-key` | `""` | ASC API credentials (also honors `APPSTORE_API_KEY_ID`, `APPSTORE_ISSUER_ID`, `APPSTORE_API_PRIVATE_KEY`). |
| `build-dmg` / `dmg-out` / `build-pkg` / `pkg-install-location` / `pkg-scripts-dir` / `installer-p12-*` | `"true"` / `""` / `"false"` / `"/Applications"` | `UDZO` `.dmg` and Apple Flat `.pkg` controls. |
| `build-xcframework` / `xcframework-name` / `xcframework-slices` / `xcframework-headers` / `xcframework-modulemap` | `"false"` / `""` | Pure-Linux multi-slice `.xcframework.zip` + SwiftPM checksum. **`xcframework-slices`** supports per-slice `;headers=<dir>` and `;modulemap=<file>` suffixes (e.g. `ios-arm64=/path/libfoo.a;headers=/path/inc;modulemap=/path/module.modulemap`). |
| `generate-homebrew` / `homebrew-url-{arm64,x64}` / `homebrew-homepage` / `homebrew-desc` / `build-updater-archive` | `"false"` / `""` | Homebrew Cask/Formula `.rb` and post-signing `.app.tar.gz` updater archive. |

- **Outputs**: `app-path`, `app-paths`, `dmg-paths`, `dmg-arm64-path`, `dmg-x64-path`, `dmg-universal-path`, `dsym-paths`, `pkg-paths`, `xcframework-path`, `xcframework-checksum`, `homebrew-path`, `updater-archive-paths`.

### `actions/package-ipa` (iOS `.ipa` / `.tipa`)

| New / Key Input | Default | Description |
| --- | --- | --- |
| `app-name` / `bundle-id` / `display-name` / `version` / `short-version` / `min-ios-version` | required / `"1"` / `"1.0.0"` / `"16.0"` | Flat iOS `.app` metadata. |
| `arm64-binary` / `app-bundle` / `icon-path` / `info-plist-path` / `privacy-manifest-path` | `""` | Executable or pre-assembled `.app`, icon, `Info.plist`, `PrivacyInfo.xcprivacy`. |
| `info-plist-extra` | `""` | **New in `v1.8.9`**: Extra `Info.plist` JSON object or `KEY=VALUE` lines merged before signing. |
| `allow-local-networking` | `"false"` | **New in `v1.8.9`**: Injects `NSAppTransportSecurity.NSAllowsLocalNetworking = true` (LAN / WebView dev servers). |
| `scene-delegate-class` | `""` | Optional `UIWindowSceneDelegate` class name (pure-UIKit apps auto-bridge lossless `__AppleCrossSceneBridgeDelegate`). |
| `resources-dir` / `frameworks-dir` / `bundles-dir` | `""` | Resources, dynamic/static `.framework`/`.xcframework`/`.dylib`, and `.bundle` assets. |
| `codesign-identity` / `p12-*` / `cert-sha1` / `windows-cert-thumbprint` / `mobileprovision-*` / `entitlements-path` | `"adhoc"` / `""` | Bottom-up signing for main `.app`, nested `.framework`s, and `.appex` extensions. |
| `preserve-raw-entitlements` | `"false"` | **New in `v1.8.9`**: Retain raw portal entitlements untouched instead of auto-expanding `$(AppIdentifierPrefix)`/`$(CFBundleIdentifier)` and sanitizing for ad-hoc/profile signing. |
| `package-format` / `output-dir` / `ipa-out` / `check-linkage` / `altstore-source-out` | `"ipa"` / `"dist-ios"` / `""` / `"true"` / `""` | Emit `.ipa`, `.tipa`, or `"both"` + AltStore/SideStore JSON feed. |

- **Outputs**: `app-path`, `ipa-path`, `tipa-path`, `dsym-paths`, `altstore-source-path`.

### `actions/verify` (Zero-SDK Structural & Anti-Stub Gate)

| Input | Default | Description |
| --- | --- | --- |
| `path` | required | Path to Mach-O, `.app`/plugin/framework, `.ipa`/`.tipa`, `.dmg`, Flat `.pkg`, or `.xcframework(.zip)`. |
| `arches` | `""` | Expected CPU architectures (`arm64`, `x86_64`, `arm64,x86_64`, `universal`). |
| `require-signed` / `check-linkage` / `check-nested` | `"true"` | Enforce `LC_CODE_SIGNATURE` SuperBlob, `@rpath` closure + 32 non-macOS framework guard, `LC_SYMTAB.stroff % 8 == 0`, and recursive nested binary audit. |
| `entitlements-path` | `""` | Verify embedded `CSSLOT_ENTITLEMENTS` (`0xFADE7171`) matches expected plist. |
| `require-authentic-ui` | `"false"` | **New in `v1.8.9`**: Anti-stub UI authenticity gate rejecting synthetic placeholders and validating real framework/runtime payloads. |
| `ui-stack` | `"auto"` | Target UI stack for authenticity gate (`auto`, `flutter`, `rn`, `expo`, `kmp`, `swiftui`, `uikit`, `dioxus`). |
| `min-bytes` | `""` | Optional minimum executable/payload byte threshold (defaults: `>= 6 MiB` RN/Expo, `>= 4 MiB` KMP SwiftUI/SwiftExport). |
| `ui-tree-path` | `""` | Optional captured runtime UI hierarchy JSON/text dump verified for authentic runtime view nodes (`FlutterView`, `RCT*`, etc.). |

---

## 4. Dedicated Ecosystem Builders

### `actions/build-flutter-ios`

- **Key Inputs**: `project-dir` (`"."`), `flutter-sdk`, `build-mode` (`"release"` | `"profile"` | `"debug"`), `target` (`"lib/main.dart"`), `app-name`, `bundle-id`, `version`, `short-version`, `min-ios-version` (`"16.0"`), `ios-gen-snapshot`, `gen-snapshot-url`, `gen-snapshot-sha256`, `gen-snapshot-repo` (`"ShintoKosei/dart-ios-gen-snapshot"`), `flutter-storage-base-url`, `tool-cache-dir`, `dart-defines`, `tree-shake-icons` (`"true"`), `strip-symbols` (`"true"`), signing (`codesign-identity`, `p12-*`, `windows-cert-thumbprint`, `mobileprovision-*`, `entitlements-path`), `output-dir` (`"dist-flutter-ios"`), `ipa-out`, `check-linkage` (`"true"`).
- **Outputs**: `ipa-path`, `app-path`, `engine-version`, `build-mode`, `flutter-xcframework-path`, `app-framework-path`, `plugins-count`.

### `actions/build-rn-ios`

- **Key Inputs**: `project-dir` (`"."`), `entry-file`, `app-name`, `bundle-id`, `version` (`"1"`), `short-version` (`"1.0.0"`), `min-ios-version` (`"16.0"`), `build-mode` (`"release"` | `"debug"`), `react-native-version`, `hermes-version`, `hermesc-path`, `allow-hermesc-source-build` (`"true"` — auto-builds MIT `facebook/hermes` on ARM64 Linux/Termux when npm `hermesc` arch mismatches), `prebuilt-xcframeworks-dir`, `prebuilt-manifest-json`, `tool-cache-dir`, `skip-js-bundle` (`"false"`), `js-bundle-path`, `strip-symbols` (`"true"`), signing inputs, `output-dir` (`"dist-rn-ios"`), `ipa-out`, `check-linkage` (`"true"`).
- **Outputs**: `ipa-path`, `app-path`, `js-bundle-path`, `hermesc-path`, `react-xcframework-dir`.

### `actions/build-unity-apple`

- **Key Inputs**: `platform` (`"ios"` | `"macos"`), `project-dir` (required: `StandaloneOSX` `.app` or `-buildTarget iOS` export dir), `app-name`, `bundle-id`, `version` (`"1"`), `short-version` (`"1.0.0"`), `min-macos-version` (`"13.0"`), `min-ios-version` (`"16.0"`), `jobs` (`"0"` auto CPU count), `use-pch` (`"true"`), `strip-symbols` (`"true"`), signing inputs, `entitlements-path`, `preserve-raw-entitlements` (`"false"`), `output-dir` (`"dist-unity-apple"`), `dmg-out`, `ipa-out`, `check-linkage` (`"true"`).
- **Outputs**: `app-path`, `dmg-path`, `ipa-path`, `entitlements-path`, `compiled-units`.

### `actions/build-xcodeproj`, `actions/setup-kotlin-native`, `actions/package-miniapp`

- **`actions/build-xcodeproj`**: `project-path`, `workspace-path`, `package-path`, `scheme`, `target`, `configuration` (`"Release"`), `platform` (`"ios"` | `"macos"` | `"watchos"` | `"tvos"` | `"visionos"`), `arch` (`"arm64"` | `"x86_64"` | `"universal"`), `bundle-id`, `version`, `short-version`, `deployment-target`, `scene-delegate-class`, `allow-skip-proprietary-assets`, signing inputs, `output-dir`, `ipa-out`, `create-tipa`, `dmg-out`, `altstore-source-out`, `check-linkage`. Outputs: `binary-path`, `app-path`, `ipa-path`, `tipa-path`, `dmg-path`, `altstore-source-path`.
- **`actions/setup-kotlin-native`**: `kotlin-version` (`"2.5.0"`), `compose-version`, `targets` (`"macos_arm64"`), `konan-data-dir`, `sdk-path`, `ios-sdk-path`, `ios-simulator-sdk-path`, `mirror-profile`. Outputs: `init-script`, `gradle-args`, `konan-dir`, `overlay-repo`.
- **`actions/package-miniapp`**: `engine` (`"webview"` | `"finclip"` | `"uniapp"`), `app-name`, `bundle-id`, `www-dir`, `respect-safe-area`, `build-macos-dmg`, FinClip inputs (`sdk-path`, `sdk-url`, `sdk-sha256`, `ext-sdk-*`, `miniapp-*`, `applet-id`, `finclip-sdk-key/secret`, `crypt-type`), uni-app inputs (`uni-sdk-dir`, `uni-appid`, `dcloud-appkey`, `dcloud-uniplugins`), signing & AltStore inputs. Outputs: `app-path`, `ipa-path`, `tipa-path`, `dmg-arm64-path`, `altstore-source-path`.

---

## 5. Production Provisioning, TestFlight & Cleanup Guard

### `actions/provision`

- **Inputs**: `bundle-id` (required), `app-store-connect-key-id`, `app-store-connect-issuer-id`, `app-store-connect-private-key` (fall back to `APPSTORE_*`), `profile-type` (`"IOS_APP_STORE"` default; also `IOS_APP_DEVELOPMENT`, `IOS_APP_ADHOC`, `MAC_APP_STORE`, `MAC_APP_DIRECT`), `profile-name`, `certificate-type` (`"IOS_DISTRIBUTION"`), `device-udid`, `device-name`, `p12-password`, `reuse-existing-profile` (`"true"`), `create-certificate` (`"false"`), `entitlements-in`, `entitlements-out`, `preserve-raw-entitlements` (`"false"`), `output-dir`.
- **Outputs**: `mobileprovision-path`, `entitlements-path`, `team-id`, `profile-uuid`, `profile-name`, `p12-path`, `certificate-id`.

### `actions/upload-testflight`

- **Inputs**: `artifact-path` (required: `.ipa` or `.pkg`), `platform` (`"auto"` | `"IOS"` | `"MAC_OS"`), `app-id`, `bundle-id`, `short-version`, `build-number`, `auto-build-number` (`"false"` — queries ASC highest build number + `GITHUB_RUN_ATTEMPT` collision protection), `upload-id` (resume interrupted upload), ASC API credentials, `concurrency` (`"4"`), `max-retries` (`"5"`), `wait-for-processing` (`"true"`), `poll-timeout-seconds` (`"900"`), `poll-interval-seconds` (`"15"`), `testflight-groups`, `whats-new` (plain text or JSON locale map), `locale` (`"en-US"`).
- **Outputs**: `upload-id`, `upload-file-id`, `build-id`, `build-number`, `processing-state`, `platform`, `sha256`, `testflight-groups-attached`.

### `actions/cleanup-guard`

- **Inputs**: `secret-paths` (newline/comma-separated files or dirs: `.p12`, `.p8`, `.mobileprovision`, `.pass`, `.key`, `.pem`), `transient-dirs` (newline/comma-separated working/SDK dirs; rejects root/home/workspace/ancestor/`RUNNER_TEMP`), `scrub-manifest-path` (defaults to `RUNNER_TEMP/.macos-cross-scrub-paths`), `shred-passes` (`"1"` cryptographic random overwrite pass + final zero pass + `fsyncSync` + `ftruncateSync` + `unlinkSync`).
- **Outputs**: `manifest-path`, `registered-secret-count`, `registered-transient-count`.

---

## 6. Local CLI (`apple-cross` / `macos-cross`) & `src.cli` Modes

Both `./bin/apple-cross` (Linux/WSL2/Termux) and `.\bin\apple-cross.ps1 [--native]` (Windows) expose the unified CLI (`bin/macos-cross*` kept as 100% compatible aliases):

| Subcommand | Description |
| --- | --- |
| `setup` / `env` / `build` | Stage/reuse persistent local cache, print shell exports (`bash`/`powershell`), run commands under cross env. |
| `doctor` | Inspect host capabilities, Rust core status, NTFS symlink mode, TLS CA bundle, and emit `--github-annotations` / `--json` diagnostics. |
| `package` / `package-ipa` / `miniapp` | Package macOS `.app`/`.dmg`/`.pkg`/`.xcframework`/`binary`, iOS `.ipa`/`.tipa`, or H5/FinClip/uni-app bundles. |
| `xcodebuild` (`build-xcodeproj`) / `build-swiftpm` | Direct `.xcodeproj`/`.xcworkspace`/`Package.swift` compilation to `.ipa`/`.tipa`/`.dmg`. |
| `build-flutter-ios` / `build-rn-ios` / `build-unity-apple` | Dedicated zero-Mac Flutter, React Native/Expo, and Unity Apple builders (same engine as the sub-actions). |
| `build-godot-apple` / `build-tauri-ios` | Headless Godot 4 (macOS Universal `.dmg` + iOS `.ipa`) and Tauri v2 (direct `staticlib` iOS `.ipa` bypassing `xcode-script` + macOS `.dmg`). |
| `provision` / `upload-testflight` / `sideload` | ASC API v1 provisioning, concurrent chunked TestFlight uploads, and SideStore/AltStore/USB-WiFi sideloading. |
| `verify` / `extract-tbd` / `deploy-idroid` / `remote-test` | Zero-SDK verification (`--require-authentic-ui`, `--ui-stack`, `--min-bytes`), Clean-Room TBD v4 extraction, local `iDroid` staging, and remote E2E dispatch. |

### `apple-cross-core` Native Rust Subcommands (12 Functional + `version`)

`version`, `synth-sdks`, `driver` (`argv[0]` multicall), `macho-align`, `macho-verify`, `udzo-compress`, `cache-gc`, `entitlements-sanitize`, `certs-inspect`, `fetch-clt-range`, `doctor`, `framework-symlinks`, `zip-pack`. (Run `apple-cross-core version` to inspect build metadata and active subcommands.)
