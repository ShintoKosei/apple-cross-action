#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
REPO_ROOT="$(cd -- "${SCRIPT_DIR}/.." && pwd -P)"
SOURCE_BIN="${REPO_ROOT}/bin/macos-cross"
BIN_DIR="${XDG_BIN_HOME:-${HOME}/.local/bin}"
UNINSTALL=0

usage() {
  cat <<'EOF'
Usage: scripts/install.sh [--bin-dir DIR] [--uninstall]

Symlinks bin/macos-cross into ~/.local/bin (or DIR) for direct CLI usage on
Linux and WSL2, and prints PATH instructions if DIR is not already on PATH.
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --bin-dir)
      if [ "$#" -lt 2 ]; then
        echo "[macos-cross] ERROR: --bin-dir requires a directory argument" >&2
        exit 2
      fi
      BIN_DIR="$2"
      shift 2
      ;;
    --bin-dir=*)
      BIN_DIR="${1#--bin-dir=}"
      shift
      ;;
    --uninstall)
      UNINSTALL=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "[macos-cross] ERROR: Unknown argument: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

TARGET_LINK="${BIN_DIR}/macos-cross"

if [ "${UNINSTALL}" -eq 1 ]; then
  if [ -L "${TARGET_LINK}" ] || [ -f "${TARGET_LINK}" ]; then
    rm -f "${TARGET_LINK}"
    echo "[macos-cross] Removed ${TARGET_LINK}"
  else
    echo "[macos-cross] Nothing to remove at ${TARGET_LINK}"
  fi
  exit 0
fi

if [ ! -f "${SOURCE_BIN}" ]; then
  echo "[macos-cross] ERROR: Missing launcher at ${SOURCE_BIN}" >&2
  exit 1
fi

chmod +x "${SOURCE_BIN}"
mkdir -p "${BIN_DIR}"
ln -sfn "${SOURCE_BIN}" "${TARGET_LINK}"
echo "[macos-cross] Linked ${TARGET_LINK} -> ${SOURCE_BIN}"

case ":${PATH:-}:" in
  *":${BIN_DIR}:"*)
    echo "[macos-cross] '${BIN_DIR}' is already on PATH. Run 'macos-cross --help' to get started."
    ;;
  *)
    echo "[macos-cross] Add '${BIN_DIR}' to your PATH by adding this line to ~/.bashrc or ~/.zshrc:"
    echo "  export PATH=\"${BIN_DIR}:\$PATH\""
    ;;
esac
