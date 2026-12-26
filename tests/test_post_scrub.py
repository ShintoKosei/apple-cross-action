"""Integration tests running real Node 24 `dist/post.mjs` unconditional scrubber."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.common import register_scrub_path

POST_SCRIPT = REPO_ROOT / "dist" / "post.mjs"


def test_post_mjs_scrubs_sdk_dir_and_secret_files_via_manifest_and_state(
    tmp_path: Path, monkeypatch
) -> None:
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    github_state = tmp_path / "github-state"
    github_state.write_text("", encoding="utf-8")

    # Stage fake temporary SDK dir, .p12 certificate, .p8 key, and password file
    sdk_dir = runner_temp / "macos-cross-work" / "MacOSX.sdk"
    (sdk_dir / "usr" / "lib").mkdir(parents=True)
    (sdk_dir / "usr" / "lib" / "libSystem.tbd").write_text("stub", encoding="utf-8")

    secrets_dir = runner_temp / "secrets"
    secrets_dir.mkdir()
    p12_file = secrets_dir / "cert.p12"
    p8_file = secrets_dir / "AuthKey.p8"
    pw_file = secrets_dir / "p12.pass"
    p12_file.write_bytes(b"fake-p12")
    p8_file.write_text("-----BEGIN PRIVATE KEY-----\nfake\n", encoding="utf-8")
    pw_file.write_text("super-secret", encoding="utf-8")

    state_only_file = runner_temp / "state-only.p8"
    state_only_file.write_text("state-only-key", encoding="utf-8")

    monkeypatch.setenv("RUNNER_TEMP", str(runner_temp))
    monkeypatch.setenv("GITHUB_STATE", str(github_state))
    monkeypatch.delenv("MACOS_CROSS_SCRUB_MANIFEST", raising=False)

    register_scrub_path(sdk_dir.parent)
    register_scrub_path(p12_file)
    register_scrub_path(p8_file)
    register_scrub_path(pw_file)

    manifest_file = runner_temp / ".macos-cross-scrub-paths"
    assert manifest_file.is_file()
    state_text = github_state.read_text(encoding="utf-8")
    assert "SCRUB_PATHS<<" in state_text

    env = dict(os.environ)
    env["RUNNER_TEMP"] = str(runner_temp)
    env["STATE_SCRUB_PATHS"] = f"{state_only_file}\n{runner_temp / 'does-not-exist.p12'}"

    proc = subprocess.run(
        ["node", str(POST_SCRIPT)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert proc.returncode == 0, proc.stderr
    assert not sdk_dir.parent.exists()
    assert not p12_file.exists()
    assert not p8_file.exists()
    assert not pw_file.exists()
    assert not state_only_file.exists()
    assert not manifest_file.exists()
    # RUNNER_TEMP itself must remain intact
    assert runner_temp.is_dir()


def test_post_mjs_handles_json_state_and_missing_paths_exiting_zero(
    tmp_path: Path,
) -> None:
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    extra_secret = runner_temp / "ephemeral.p12"
    extra_secret.write_bytes(b"secret")

    env = dict(os.environ)
    env["RUNNER_TEMP"] = str(runner_temp)
    env["STATE_SCRUB_PATHS"] = json.dumps(
        [
            str(extra_secret),
            str(runner_temp / "already-deleted-dir"),
            str(runner_temp),  # Protected dir: must be skipped, not deleted
        ]
    )

    proc = subprocess.run(
        ["node", str(POST_SCRIPT)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert proc.returncode == 0, proc.stderr
    assert not extra_secret.exists()
    assert runner_temp.is_dir()
