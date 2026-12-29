# Production Signing, Provisioning, Notarization & TestFlight (`v1.8.9`)

[Back to README](../README.md) · [简体中文 README](../README.zh-CN.md) · [Inputs & Outputs](INPUTS-AND-OUTPUTS.md)

`apple-cross-action` cleanly separates **zero-secret CI builds** from **optional production Apple distribution**. This guide covers Tier 1 (`.p12` + `.mobileprovision`) and Tier 2 (App Store Connect API `.p8`) workflows plus unconditional secret shredding via `actions/cleanup-guard`.

---

## 1. Three-Tier Security & Credential Model

| Tier | Credentials Required | Capabilities | Limitations |
| --- | --- | --- | --- |
| **Default (Zero-Secret)** | None (`codesign-identity: "adhoc"`) | Cross-compile all 5 Apple OS families, align Mach-O, ad-hoc sign, pack `.dmg`/`.pkg`/`.ipa`/`.tipa`/`.xcframework`, run `actions/verify` & headless `iDroid` E2E | Cannot upload to App Store / TestFlight or install directly on stock non-jailbroken iPhones without re-signing |
| **Tier 1 (Certificate Signing)** | `.p12` (+ password or Windows Cert Store thumbprint) & optional `.mobileprovision` | Formal Developer ID Application/Installer & Apple Distribution/Ad-Hoc/Development signing, physical iPhone install, Gatekeeper-ready `.app`/`.dmg`/`.pkg` | No cloud notarization or TestFlight upload without Tier 2 |
| **Tier 2 (ASC API `.p8`)** | App Store Connect API Key ID, Issuer UUID, `.p8` Private Key (`APPSTORE_*` aliases supported) | Zero-Keychain provisioning (`actions/provision`), Apple macOS Notarization + stapling, resumable notarization, direct chunked TestFlight / App Store upload (`actions/upload-testflight`) | Requires active Apple Developer Program membership |

> All `APPSTORE_API_KEY_ID`, `APPSTORE_ISSUER_ID`, `APPSTORE_API_PRIVATE_KEY`, `APPSTORE_CERTIFICATES_FILE_BASE64`, and `APPSTORE_CERTIFICATES_PASSWORD` environment variables are natively accepted, masked via `::add-mask::`, never passed as plaintext CLI flags (passwords use `0o700` dir + `0o600` `--p12-password-file`), and scrubbed at job teardown.

---

## 2. Multi-Identity `.p12` Inspection & SHA-1 Selection (`cert-sha1`)

When a single `.p12` bundle contains multiple certificates (e.g. both `Apple Development` and `Apple Distribution`, or renewed certificates sharing a Common Name), pass `cert-sha1` (40-hex SHA-1 thumbprint) to `actions/package` or `actions/package-ipa`:

- Powered by pure-Rust `apple-cross-core certs-inspect` (supporting both modern AES-256 PBES2 and legacy RC2/3DES SHA-1 `.p12` bags) with OpenSSL `-clcerts`/`-legacy` fallback.
- On **Native Windows**, you can alternatively omit `.p12` files altogether and pass `windows-cert-thumbprint: "<SHA1>"` to sign directly from the Windows `CurrentUser\My` certificate store via `rcodesign.exe`.

---

## 3. Zero-Keychain Provisioning & Entitlements Alignment (`actions/provision`)

`actions/provision` talks directly to Apple's App Store Connect REST API v1 using locally minted ES256 JWTs — zero macOS Keychain, zero Xcode:

1. Queries `v1/profiles` for an active matching profile (`reuse-existing-profile: "true"` default), or creates a new profile (`IOS_APP_STORE`, `IOS_APP_DEVELOPMENT`, `IOS_APP_ADHOC`, `MAC_APP_STORE`, `MAC_APP_DIRECT`), optionally registering `device-udid` and issuing a fresh RSA-2048 CSR + `.cer` + `.p12` (`create-certificate: "true"`).
2. Extracts the CMS-wrapped plist from `.mobileprovision` (`extract_mobileprovision_plist()`), extracts the real `TeamIdentifier`, expands `$(AppIdentifierPrefix)` / `$(CFBundleIdentifier)` in `entitlements-in`, and trims entitlements against the profile whitelist (`align_entitlements_with_profile()` / `entitlements-sanitize`).
3. Registers every materialized `.mobileprovision`, `.p12`, and `.p8` in the teardown scrub manifest.

```yaml
- uses: ShintoKosei/apple-cross-action/actions/provision@v1
  id: prov
  with:
    bundle-id: com.example.myapp
    profile-type: IOS_APP_STORE
    entitlements-in: ios/Runner/Runner.entitlements
    app-store-connect-key-id: ${{ secrets.ASC_KEY_ID }}
    app-store-connect-issuer-id: ${{ secrets.ASC_ISSUER_ID }}
    app-store-connect-private-key: ${{ secrets.ASC_PRIVATE_KEY_P8 }}
```

---

## 4. Direct TestFlight & App Store Upload (`actions/upload-testflight`)

`actions/upload-testflight` implements Apple's modern **App Store Connect `v1/buildUploads` + `v1/buildUploadFiles`** HTTPS protocol in pure Python (zero `xcrun altool`, zero Transporter, zero macOS runner):

- **Supports Both iOS `.ipa` (`IOS`) & macOS `.pkg` (`MAC_OS`)**: Auto-detects `platform`, `bundle-id`, `short-version`, and `build-number` from the archive when omitted.
- **Concurrent Chunked & Resumable**: Uploads parts concurrently (`concurrency: "4"`, `max-retries: "5"`) and outputs `upload-id` so interrupted workflows can resume by passing `upload-id: <previous-id>`.
- **Automatic Build Number Collision Protection**: Set `auto-build-number: "true"` to query ASC for the highest existing build number and incorporate `GITHUB_RUN_ATTEMPT` so retries never collide on duplicate `CFBundleVersion`.
- **Processing Poll & Beta Distribution**: Polls until `VALID` (`wait-for-processing: "true"`), attaches `testflight-groups` (names or IDs), and applies plain-text or multi-locale JSON `whats-new` release notes.

```yaml
- uses: ShintoKosei/apple-cross-action/actions/upload-testflight@v1
  with:
    artifact-path: dist-ios/MyApp-arm64.ipa
    auto-build-number: "true"
    testflight-groups: "Internal QA,Beta Testers"
    whats-new: '{"en-US":"Bug fixes and performance improvements.","zh-Hans":"性能优化与问题修复。"}'
    app-store-connect-key-id: ${{ secrets.ASC_KEY_ID }}
    app-store-connect-issuer-id: ${{ secrets.ASC_ISSUER_ID }}
    app-store-connect-private-key: ${{ secrets.ASC_PRIVATE_KEY_P8 }}
```

---

## 5. macOS Notarization, Outer `.dmg` Signing, Resumable Wait & Dual-Channel Export

`actions/package` supports complete Gatekeeper & Mac App Store production delivery on Linux/Windows:

- **Outer `.dmg` Developer ID Signing + RFC-3161 Timestamp**: `sign_dmg_artifact()` signs the compressed `UDZO` `.dmg` container itself with a secure timestamp in addition to bottom-up signing the inner `.app` and nested helpers.
- **Resumable Notarization (`notary-submission-id`)**: If a runner times out waiting for Apple's Notary service, re-run `actions/package` (or `apple-cross package`) with `notary-submission-id: "<UUID>"` to resume `notary-wait` and `staple` without re-uploading the artifact.
- **Staple-Free `.zip` Notarization**: Submitting `.zip` bundles notarizes cleanly via Apple Notary without invoking `staple` (since ZIP archives do not embed stapled tickets).
- **Single-Build Dual-Channel Export (`channels: "app-store,developer-id"`)**: Builds and signs both a Mac App Store Flat `.pkg` and a Developer ID signed + notarized `UDZO` `.dmg` from a single compilation pass.

---

## 6. Unconditional Secret Shredding (`actions/cleanup-guard`)

Add `actions/cleanup-guard@v1` early in any job that handles signing credentials. Implemented in zero-dependency `node24` with `post-if: "always()"`:

- Runs even if a previous step fails or the job is cancelled.
- Performs cryptographic random overwrite passes (`shred-passes`, default `1`), a final all-zero pass, `fsyncSync`, `ftruncateSync(0)`, and `unlinkSync` across every registered `.p12`, `.p8`, `.mobileprovision`, `.pass`, `.key`, and `.pem` file (proven by hardlink-inode overwrite tests).
- Recursively removes registered `transient-dirs` while strictly refusing to delete filesystem roots, `$HOME`, `$GITHUB_WORKSPACE`, ancestor directories, or `$RUNNER_TEMP` itself.

```yaml
steps:
  - uses: ShintoKosei/apple-cross-action/actions/cleanup-guard@v1
    with:
      secret-paths: |
        ${{ runner.temp }}/signing.p12
        ${{ runner.temp }}/AuthKey.p8
        ${{ runner.temp }}/profile.mobileprovision
      transient-dirs: |
        ${{ runner.temp }}/apple-sdk-work
```
