# AGENTS.md — Repository Governance, Local Preflight & Cross-Repo Workflow

This document defines mandatory contributor and AI agent engineering rules for `ShintoKosei/apple-cross-action`.

## 1. Branching & Pull Request Policy (No Direct Push to `main`)

- Never push commits directly to `main`, never use `git checkout --orphan`, and never force-push `main`.
- All changes must be developed on short-lived topic branches named `feat/<topic>`, `fix/<topic>`, `ci/<topic>`, `docs/<topic>`, or `chore/<topic>` and merged through Pull Requests targeting `main`.
- Published release tags (`v1`, `v2`, `v2.1.1`, `v3.2.0`, `v3.2.1`, `v3.2.2`, and floating tag `v3`) are immutable historical records unless advancing the floating major tag (`v3`) during an authorized semantic version release via `.github/workflows/release.yml`.
- All commits and release tags must be GPG-signed (`git commit -S`, `git tag -s`) and use pure LF (`\n`) line endings (`CR == 0`).
- Keep `docs/` strictly limited to at most two Markdown manuals (`docs/ENGINEERING-NOTES.md` and `docs/REFERENCE.md`). Governance files such as `AGENTS.md` live at the repository root.

## 2. Single-Batch Local Preflight Check

Before pushing any branch or opening a Pull Request, execute the full offline preflight suite in a single batch using an out-of-tree Cargo target directory (so `target/` and `__pycache__/` never pollute the working tree):

```bash
export CARGO_TARGET_DIR="/tmp/ac_target"
export PYTHONDONTWRITEBYTECODE=1

# 1. Rust workspace lint, release build, and unit/integration tests
cargo clippy --workspace --manifest-path crates/apple-cross-core/Cargo.toml --all-targets --locked -- -D warnings
cargo build --release --locked --manifest-path crates/apple-cross-core/Cargo.toml
cargo test --workspace --release --locked --manifest-path crates/apple-cross-core/Cargo.toml

# 2. Frozen 16-Action schema, README 1:1 line symmetry, and version contract check
"$CARGO_TARGET_DIR/release/apple-cross-core" release-gate --target-tag v3.2.2 --floating-tag v3

# 3. Python test suite in both Rust-enabled and pure-Python modes
APPLE_CROSS_RUST_CORE_BIN="$CARGO_TARGET_DIR/release/apple-cross-core" pytest -q
APPLE_CROSS_DISABLE_RUST_CORE=1 pytest -q
```

All checks must pass with zero warnings, zero failed assertions, `README.md` line count equal to `README.zh-CN.md`, valid YAML across `.github/workflows/*.yml` and `action.yml` / `actions/*/action.yml`, and `Linguist Rust >= 80.5%`.

## 3. Cross-Repo GitHub Action Zero Ping-Pong Protocol

When validating an `apple-cross-action` fix against a downstream consumer repository (such as `ShintoKosei/autonitor`), never cut speculative patch releases on `main` to test intermediate iterations:

1. Push the candidate fix to a Pull Request branch `fix/<topic>` in `ShintoKosei/apple-cross-action`.
2. On a corresponding Pull Request branch in the downstream repository, temporarily point the workflow step to `ShintoKosei/apple-cross-action/actions/<name>@fix/<topic>` (or the exact commit SHA on `fix/<topic>`).
3. Iterate on the PR branches until both the upstream `apple-cross-action` PR checks (`CI` and `Rust Core`) and the downstream consumer PR workflow checks pass completely.
4. Squash-merge the upstream `apple-cross-action` PR into `main` as one atomic, GPG-signed commit.
5. Cut a new semantic version tag (and advance floating `@v3`) only when publishing a formal release; avoid bumping versions for non-release maintenance commits.
6. Update the downstream consumer PR workflow back to `@v3`, verify CI passes, and Squash-merge the downstream PR.

## 4. Bilingual `fastfetch`-Style Release Notes Standard

Every release section `## [vX.Y.Z] - YYYY-MM-DD` in `CHANGELOG.md` must present `### English` followed by `### 简体中文` using the four-section `fastfetch` structure:

- **English (`### English`)**:
  - `Highlights:` — 3 to 5 concise single-line `* ...` bullets (`<= 15` words each, no file paths).
  - `Changes:` — architectural, schema, workflow, or deprecation updates.
  - `Features:` — standalone single-line `* ...` bullets, or one plain topic bullet with 2 to 4 indented `  * ...` sub-bullets for multi-part capabilities.
  - `Bugfixes:` — every bullet starts directly with `* Fixed ...` (no bold title prefix), stating trigger/symptom and resolution in one sentence with a trailing parenthesized scope tag such as `(Flutter / Native Assets, Linux)` or `(#3, CMake, macOS / iOS / HarmonyOS)`.
  - Footer: `SHA256 checksums for release assets are verified in CI and recorded in SHA256SUMS.txt.`
- **Simplified Chinese (`### 简体中文`)**:
  - `核心亮点：` (`<= 30` characters per bullet, no file paths), `变更：`, `新增特性：`, and `问题修复：` (every bullet starts directly with `* 修复 ...` with no bold title prefix and ends with a parenthesized scope tag), followed by `发布资产的 SHA256 校验和已在 CI 中完成校验并记录于 SHA256SUMS.txt。`
- **Tone & Terminology**: Use precise, objective engineering language (`修复`, `回退机制`, `校验`, `预检`, `CI 检查全部通过`). Do not use informal slang, internal project codenames, or marketing superlatives anywhere in `CHANGELOG.md`, `README.md`, `README.zh-CN.md`, `docs/*.md`, or `AGENTS.md`.
