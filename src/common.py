"""Shared utilities for GitHub Actions I/O, HTTP retries, hashing, and scrub tracking."""

from __future__ import annotations

import hashlib
import hmac
import http.client
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Iterable, Mapping, Sequence

APPLE_SDK_SLA_URL = "https://www.apple.com/legal/sla/docs/xcode.pdf"
DEFAULT_RETRY_STATUSES: tuple[int, ...] = (408, 429, 500, 502, 503, 504)
DEFAULT_USER_AGENT = "macos-cross-action/1.0"


def log_info(message: str) -> None:
    """Print an informational log line to stdout."""
    print(f"[macos-cross-action] {message}", flush=True)


def log_warn(message: str) -> None:
    """Print a warning log line to stderr."""
    print(f"[macos-cross-action] WARNING: {message}", file=sys.stderr, flush=True)


def log_error(message: str) -> None:
    """Print an error log line to stderr."""
    print(f"[macos-cross-action] ERROR: {message}", file=sys.stderr, flush=True)


def get_host_arch() -> str:
    """Return normalized host CPU architecture ('x86_64' or 'aarch64').

    Uses platform.machine().lower() rather than os.uname() for cross-platform
    portability across Linux, macOS, and Windows.
    """
    raw = platform.machine().lower().strip()
    if raw in ("x86_64", "amd64", "x64"):
        return "x86_64"
    if raw in ("aarch64", "arm64", "armv8l", "armv8"):
        return "aarch64"
    return raw


def get_input(name: str, default: str = "") -> str:
    """Read a GitHub Action input from environment variables.

    Checks both hyphenated (INPUT_<UPPER-HYPHEN>) and underscored
    (INPUT_<UPPER_UNDERSCORE>) variants for full compatibility with GitHub
    Actions runners and POSIX shell test harnesses.
    """
    normalized = name.strip()
    candidates = [
        f"INPUT_{normalized.upper()}",
        f"INPUT_{normalized.upper().replace('_', '-')}",
        f"INPUT_{normalized.upper().replace('-', '_')}",
    ]
    seen: set[str] = set()
    for env_key in candidates:
        if env_key in seen:
            continue
        seen.add(env_key)
        value = os.environ.get(env_key)
        if value is not None:
            stripped = value.strip()
            if stripped != "":
                return stripped
    return default


def get_bool_input(name: str, default: bool = False) -> bool:
    """Read a boolean GitHub Action input ('true'/'1'/'yes')."""
    raw = get_input(name, "true" if default else "false").lower()
    return raw in ("true", "1", "yes", "on")


def _format_github_file_entry(name: str, value: str) -> str:
    """Format a key/value entry for GITHUB_ENV, GITHUB_OUTPUT, or GITHUB_STATE."""
    if "\n" in value or "\r" in value:
        delimiter = f"__MACOS_CROSS_EOF_{uuid.uuid4().hex}__"
        return f"{name}<<{delimiter}\n{value}\n{delimiter}\n"
    return f"{name}={value}\n"


def append_github_env(name: str, value: str | Path) -> None:
    """Export an environment variable to the current process and $GITHUB_ENV."""
    str_val = str(value)
    os.environ[name] = str_val
    env_file = os.environ.get("GITHUB_ENV", "").strip()
    if env_file:
        with open(env_file, "a", encoding="utf-8") as fh:
            fh.write(_format_github_file_entry(name, str_val))


def append_github_path(dir_path: str | Path) -> None:
    """Prepend a directory to the current process PATH and append to $GITHUB_PATH."""
    str_path = str(dir_path)
    current_path = os.environ.get("PATH", "")
    parts = current_path.split(os.pathsep) if current_path else []
    if str_path not in parts:
        os.environ["PATH"] = (
            f"{str_path}{os.pathsep}{current_path}" if current_path else str_path
        )
    path_file = os.environ.get("GITHUB_PATH", "").strip()
    if path_file:
        with open(path_file, "a", encoding="utf-8") as fh:
            fh.write(f"{str_path}\n")


def set_github_output(name: str, value: str | Path) -> None:
    """Write a step output to $GITHUB_OUTPUT."""
    str_val = str(value)
    output_file = os.environ.get("GITHUB_OUTPUT", "").strip()
    if output_file:
        with open(output_file, "a", encoding="utf-8") as fh:
            fh.write(_format_github_file_entry(name, str_val))


def get_scrub_manifest_path() -> Path:
    """Return the fallback scrub manifest file path shared with dist/post.mjs."""
    override = os.environ.get("MACOS_CROSS_SCRUB_MANIFEST", "").strip()
    if override:
        return Path(os.path.abspath(override))
    runner_temp = os.environ.get("RUNNER_TEMP", "").strip()
    base = Path(runner_temp) if runner_temp else Path(tempfile.gettempdir())
    return base / ".macos-cross-scrub-paths"


def register_scrub_path(path: str | Path) -> Path:
    """Register a temporary file or directory for unconditional cleanup by post.mjs.

    Writes the accumulated path list to both the fallback manifest file
    ($RUNNER_TEMP/.macos-cross-scrub-paths) and $GITHUB_STATE (SCRUB_PATHS).
    """
    abs_path = os.path.abspath(str(path))
    manifest_path = get_scrub_manifest_path()
    manifest_path.parent.mkdir(parents=True, exist_ok=True)

    existing: list[str] = []
    if manifest_path.exists():
        try:
            existing = [
                line.strip()
                for line in manifest_path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
        except OSError:
            existing = []

    if abs_path not in existing:
        existing.append(abs_path)

    manifest_path.write_text("\n".join(existing) + "\n", encoding="utf-8")

    state_file = os.environ.get("GITHUB_STATE", "").strip()
    if state_file:
        delimiter = f"__MACOS_CROSS_SCRUB_{uuid.uuid4().hex}__"
        with open(state_file, "a", encoding="utf-8") as fh:
            fh.write(f"SCRUB_MANIFEST_PATH={manifest_path}\n")
            fh.write(f"SCRUB_PATHS<<{delimiter}\n")
            fh.write("\n".join(existing) + "\n")
            fh.write(f"{delimiter}\n")

    return Path(abs_path)


def enforce_apple_sdk_license(accept_value: str, local_sdk_path: str = "") -> None:
    """Fail closed unless Apple SDK SLA acceptance is explicit or local-sdk-path is set."""
    if str(local_sdk_path).strip():
        return
    if str(accept_value).strip().lower() == "true":
        return

    log_error(
        "Apple SDK license acceptance is required before downloading or staging "
        "Apple Command Line Tools SDK components.\n"
        f"Review the Apple Xcode and Apple SDKs Agreement at: {APPLE_SDK_SLA_URL}\n"
        "Set `accept-apple-sdk-license: 'true'` if you accept these terms, or "
        "provide a pre-staged SDK directory via `local-sdk-path`."
    )
    raise SystemExit(1)


def http_request_with_retry(
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    timeout: float = 60.0,
    max_retries: int = 5,
    base_delay: float = 1.0,
    method: str = "GET",
    retry_statuses: Sequence[int] = DEFAULT_RETRY_STATUSES,
) -> http.client.HTTPResponse:
    """Open an HTTP(S) URL with exponential backoff on transient errors."""
    req_headers: dict[str, str] = {"User-Agent": DEFAULT_USER_AGENT}
    if headers:
        req_headers.update(headers)

    attempt = 0
    while True:
        req = urllib.request.Request(url, headers=req_headers, method=method)
        try:
            return urllib.request.urlopen(req, timeout=timeout)
        except urllib.error.HTTPError as err:
            should_retry = err.code in retry_statuses and attempt < max_retries
            if not should_retry:
                raise
            retry_after = err.headers.get("Retry-After") if err.headers else None
            delay = base_delay * (2**attempt)
            if retry_after and retry_after.isdigit():
                delay = min(max(float(retry_after), delay), 60.0)
            log_warn(
                f"HTTP {err.code} fetching {url}; retrying in {delay:.1f}s "
                f"(attempt {attempt + 1}/{max_retries})"
            )
            err.close()
            time.sleep(delay)
            attempt += 1
        except (urllib.error.URLError, TimeoutError, OSError) as err:
            if attempt >= max_retries:
                raise
            delay = base_delay * (2**attempt)
            log_warn(
                f"Network error ({err}) fetching {url}; retrying in {delay:.1f}s "
                f"(attempt {attempt + 1}/{max_retries})"
            )
            time.sleep(delay)
            attempt += 1


def verify_sha256(path: str | Path, expected_hex: str) -> str:
    """Verify the SHA-256 hex digest of a file, raising ValueError on mismatch."""
    file_path = Path(path)
    expected = expected_hex.strip().lower()
    if len(expected) != 64 or any(c not in "0123456789abcdef" for c in expected):
        raise ValueError(f"Invalid expected SHA-256 hex digest: {expected_hex!r}")

    hasher = hashlib.sha256()
    with open(file_path, "rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            hasher.update(chunk)

    actual = hasher.hexdigest().lower()
    if not hmac.compare_digest(actual, expected):
        raise ValueError(
            f"SHA-256 mismatch for {file_path}: expected {expected}, got {actual}"
        )
    return actual


def download_file(
    url: str,
    dest: str | Path,
    *,
    expected_sha256: str = "",
    headers: Mapping[str, str] | None = None,
    timeout: float = 300.0,
    max_retries: int = 5,
    base_delay: float = 1.0,
) -> Path:
    """Stream-download a URL to dest with retry and optional SHA-256 verification."""
    dest_path = Path(dest)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    part_path = dest_path.with_name(f"{dest_path.name}.part.{uuid.uuid4().hex[:8]}")

    attempt = 0
    while True:
        try:
            with http_request_with_retry(
                url,
                headers=headers,
                timeout=timeout,
                max_retries=max_retries,
                base_delay=base_delay,
            ) as resp:
                with open(part_path, "wb") as out:
                    shutil.copyfileobj(resp, out, length=1024 * 1024)
            break
        except (OSError, http.client.HTTPException) as err:
            if part_path.exists():
                part_path.unlink(missing_ok=True)
            if attempt >= max_retries:
                raise
            delay = base_delay * (2**attempt)
            log_warn(
                f"Stream error ({err}) downloading {url}; retrying in {delay:.1f}s "
                f"(attempt {attempt + 1}/{max_retries})"
            )
            time.sleep(delay)
            attempt += 1

    try:
        if expected_sha256.strip():
            verify_sha256(part_path, expected_sha256)
        os.replace(part_path, dest_path)
    except Exception:
        part_path.unlink(missing_ok=True)
        raise

    return dest_path


def get_work_dir(explicit: str = "", prefix: str = "macos-cross-") -> Path:
    """Create or reuse a working directory and register it for post-job scrubbing."""
    if explicit.strip():
        work = Path(os.path.abspath(explicit.strip()))
        work.mkdir(parents=True, exist_ok=True)
    else:
        base = os.environ.get("RUNNER_TEMP", "").strip() or tempfile.gettempdir()
        Path(base).mkdir(parents=True, exist_ok=True)
        work = Path(tempfile.mkdtemp(prefix=prefix, dir=base))
    register_scrub_path(work)
    return work


def run_cmd(
    args: Sequence[str],
    *,
    cwd: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    check: bool = True,
    capture_output: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Execute a subprocess command with clear error reporting."""
    return subprocess.run(
        list(args),
        cwd=str(cwd) if cwd is not None else None,
        env=dict(env) if env is not None else None,
        check=check,
        capture_output=capture_output,
        text=True,
    )


def ensure_executable(paths: Iterable[str | Path]) -> None:
    """Mark files as executable (chmod +x) on POSIX platforms."""
    if os.name == "nt":
        return
    for item in paths:
        p = Path(item)
        if p.exists():
            mode = p.stat().st_mode
            p.chmod(mode | 0o755)
