# Security Policy

## Supported Versions

| Version | Supported |
| --- | --- |
| `v1` (floating major tag) | Yes |
| `v0.1.x` | Yes |

## Reporting a Vulnerability

Please **do not** open a public GitHub issue for security vulnerabilities.

Instead, submit a confidential report using GitHub Private Vulnerability Reporting:

- **Report privately**: https://github.com/ShintoKosei/macos-cross-action/security/advisories/new

Please include:
- A clear description of the issue and potential impact (e.g., signing credential exposure, archive extraction path traversal, checksum bypass, or workflow injection).
- Steps to reproduce or a minimal proof-of-concept workflow/command.
- The affected tag or commit SHA and runner/OS environment (`ubuntu-24.04`, `ubuntu-24.04-arm`, or WSL2).

We aim to acknowledge reports within 72 hours and coordinate a fix and advisory before public disclosure.

## Security Design Highlights

- **Zero Redistribution**: No Apple binaries, SDK archives, or pre-patched JetBrains binaries are committed to this repository.
- **Pinned Integrity Verification**: `rcodesign` binaries are verified against pinned SHA-256 digests, and `libdmg-hfsplus` and upstream Kotlin patch sources are pinned by exact commit SHA.
- **Unconditional Teardown Scrubbing**: On GitHub Actions, `dist/post.mjs` runs unconditionally (even on job failure or cancellation) to remove temporary SDK directories, staging directories, `.p12` certificates, `.p8` keys, and password files.
- **Safe Archive Extraction**: All `xar`/`cpio` and tarball extractors reject absolute paths, `..` traversal components, and unsafe symlink targets.
