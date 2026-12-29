# Security Policy

## Supported Versions

| Version | Supported |
| --- | --- |
| `v2` (floating major tag) / `2.0.x` | Yes |
| `v1` (floating legacy tag) / `1.8.x` | Security fixes |

## Reporting a Vulnerability

Please **do not** open a public GitHub issue for security vulnerabilities.

Instead, submit a confidential report using GitHub Private Vulnerability Reporting:

- **Report privately**: https://github.com/ShintoKosei/apple-cross-action/security/advisories/new

Please include:
- A clear description of the issue and potential impact (e.g., signing credential exposure, archive extraction path traversal, checksum bypass, or workflow injection).
- Steps to reproduce or a minimal proof-of-concept workflow/command.
- The affected tag or commit SHA and host platform across any of the **5 non-Mac host platforms (6 execution environments including Windows Native & WSL2)**: Linux (`ubuntu-24.04`, `ubuntu-24.04-arm`, Docker), Windows (Native NTFS or WSL2), Android Termux (`aarch64`), HarmonyOS 7 (`ohos-musl`), or `iOS/iPadOS a-Shell` / native iOS.

We aim to acknowledge reports within 72 hours and coordinate a fix and advisory before public disclosure.

## Security Design Highlights

- **Zero Redistribution**: No Apple proprietary binaries, SDK archives, `.tbd` stubs, or pre-patched third-party binaries are committed to this repository or attached to GitHub Releases (`assets: []`).
- **Pure-Rust `apple-cross-core` Engine**: Zero C build dependencies (`edition = "2024"`, `rustc >= 1.85.0`), providing native pure-Rust `codesign` (ASN.1 DER entitlements) and pure-Rust `asc-jwt` (ES256 via `p256`) without external `openssl` or untrusted signing daemons.
- **Unconditional Secret Shredding (`actions/cleanup-guard@v2` & `dist/post.mjs`)**: Zero-npm `node24` teardown runs unconditionally (`post-if: "always()"`) to overwrite-shred `.p12`, `.p8`, `.mobileprovision`, `.key`, `.pem`, and password files (cryptographic random pass + zero pass + `fsyncSync` + `ftruncateSync(0)` + `unlinkSync`) and remove temporary SDK staging directories while refusing to touch root, `$HOME`, `$GITHUB_WORKSPACE`, ancestor directories, or `$RUNNER_TEMP`.
- **Pinned Integrity Verification**: Optional external tools (e.g., `rcodesign`, `ShintoKosei/llvm-apple-wasi` WASI archives) are verified against pinned SHA-256 digests, and all `APPSTORE_*` / certificate secrets are masked via `::add-mask::` and passed via `0o600` files rather than CLI arguments.
- **Safe Archive Extraction & Zero-Symlink Guard**: All `xar`/`cpio` and tarball extractors reject absolute paths, `..` traversal components, and escaping symlink targets (including lexical cycle/boundary guards in WASI `synth-sdks`).
