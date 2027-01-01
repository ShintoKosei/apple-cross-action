# SPDX-License-Identifier: Apache-2.0
"""Automated documentation, link integrity, action metadata, and clean-room compliance gates."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]

_MD_LINK_RE = re.compile(r"(?<!!)\[[^\]]+\]\(([^)]+)\)")
_CRATE_RS_PATH_RE = re.compile(r"\b(crates/apple-cross-core/[A-Za-z0-9_./-]+\.rs)\b")
_FORBIDDEN_DEAD_REPO = "ShintoKosei/" + "dart-ios-" + "gen-snapshot"


def _iter_doc_markdown_files() -> list[Path]:
    files: list[Path] = []
    for name in ("README.md", "README.zh-CN.md", "CHANGELOG.md"):
        p = REPO_ROOT / name
        if p.is_file():
            files.append(p)
    docs_dir = REPO_ROOT / "docs"
    if docs_dir.is_dir():
        files.extend(sorted(p for p in docs_dir.glob("*.md") if p.is_file()))
    return files


def test_markdown_relative_links_resolve_to_existing_repo_targets() -> None:
    broken: list[str] = []
    for md_path in _iter_doc_markdown_files():
        text = md_path.read_text(encoding="utf-8")
        # Strip fenced code blocks so illustrative snippets are not misread as links
        cleaned = re.sub(r"```.*?```", "", text, flags=re.DOTALL)
        for m in _MD_LINK_RE.finditer(cleaned):
            raw_target = m.group(1).strip().strip("<>")
            if not raw_target:
                continue
            # Strip optional Markdown link title: (path "title")
            target = raw_target.split()[0]
            if target.startswith(("http://", "https://", "mailto:", "file://", "#")):
                continue
            target_no_frag = target.split("#", 1)[0].split("?", 1)[0]
            if not target_no_frag:
                continue
            resolved = (md_path.parent / target_no_frag).resolve()
            if not resolved.exists():
                broken.append(f"{md_path.relative_to(REPO_ROOT).as_posix()} -> {target}")
    assert broken == [], f"Broken relative Markdown links: {broken}"


def test_docs_referenced_rust_crate_paths_exist_on_disk() -> None:
    docs_dir = REPO_ROOT / "docs"
    missing: list[str] = []
    if docs_dir.is_dir():
        for md_path in sorted(docs_dir.glob("*.md")):
            text = md_path.read_text(encoding="utf-8")
            for m in _CRATE_RS_PATH_RE.finditer(text):
                rel_rs = m.group(1)
                if not (REPO_ROOT / rel_rs).is_file():
                    missing.append(f"{md_path.relative_to(REPO_ROOT).as_posix()} -> {rel_rs}")
    assert missing == [], f"Non-existent Rust crate paths referenced in docs/: {missing}"


def test_docs_directory_file_count_within_limit() -> None:
    docs_dir = REPO_ROOT / "docs"
    doc_files = sorted(p for p in docs_dir.rglob("*") if p.is_file()) if docs_dir.is_dir() else []
    assert len(doc_files) <= 2, f"Expected <= 2 files in docs/, found {len(doc_files)}: {[p.name for p in doc_files]}"


def test_all_14_action_yml_author_and_root_action_invariants() -> None:
    action_ymls = sorted([REPO_ROOT / "action.yml", *(REPO_ROOT / "actions").rglob("action.yml")])
    assert len(action_ymls) == 16, f"Expected 16 action.yml files, found {len(action_ymls)}"
    for yml_path in action_ymls:
        raw = yml_path.read_bytes()
        assert b"\r" not in raw, f"CR found in {yml_path}"
        data = yaml.safe_load(raw.decode("utf-8"))
        assert isinstance(data, dict)
        assert data.get("author") == "ShintoKosei", (
            f"{yml_path.relative_to(REPO_ROOT).as_posix()} missing author: 'ShintoKosei'"
        )

    root_data = yaml.safe_load((REPO_ROOT / "action.yml").read_text(encoding="utf-8"))
    assert root_data["name"] == "Apple Cross-Compile & DMG/IPA Packager (Linux)"
    desc = str(root_data.get("description") or "")
    assert 0 < len(desc) <= 125, f"Root action.yml description length {len(desc)} exceeds 125 chars"
    assert root_data["inputs"]["accept-apple-sdk-license"]["default"] == "false"


def test_zero_dead_dart_ios_gen_snapshot_references() -> None:
    scan_paths: list[Path] = []
    scan_paths.extend(sorted(REPO_ROOT.glob("README*.md")))
    if (REPO_ROOT / "docs").is_dir():
        scan_paths.extend(sorted((REPO_ROOT / "docs").glob("*.md")))
    if (REPO_ROOT / "CHANGELOG.md").is_file():
        scan_paths.append(REPO_ROOT / "CHANGELOG.md")
    scan_paths.extend(sorted((REPO_ROOT / "actions").rglob("action.yml")))
    scan_paths.extend(sorted((REPO_ROOT / "src").glob("*.py")))

    hits: list[str] = []
    for p in scan_paths:
        if _FORBIDDEN_DEAD_REPO in p.read_text(encoding="utf-8"):
            hits.append(p.relative_to(REPO_ROOT).as_posix())
    assert hits == [], f"Dead repository reference {_FORBIDDEN_DEAD_REPO!r} found in: {hits}"


def test_bilingual_readme_exact_line_count_symmetry() -> None:
    en_lines = (REPO_ROOT / "README.md").read_text(encoding="utf-8").splitlines()
    zh_lines = (REPO_ROOT / "README.zh-CN.md").read_text(encoding="utf-8").splitlines()
    assert len(en_lines) == len(zh_lines), (
        f"README line count mismatch: README.md={len(en_lines)} vs README.zh-CN.md={len(zh_lines)}"
    )
