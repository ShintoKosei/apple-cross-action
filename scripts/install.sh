#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
REPO_ROOT="$(cd -- "${SCRIPT_DIR}/.." && pwd -P)"
PRIMARY_BIN="${REPO_ROOT}/bin/apple-cross"
LEGACY_BIN="${REPO_ROOT}/bin/macos-cross"
BIN_DIR="${XDG_BIN_HOME:-${HOME}/.local/bin}"
UNINSTALL=0

usage() {
  cat <<'EOF'
Usage: scripts/install.sh [--bin-dir DIR] [--uninstall]

Symlinks bin/apple-cross and bin/macos-cross into ~/.local/bin (or DIR) for
direct CLI usage on Linux and WSL2, and prints PATH instructions if needed.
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

PRIMARY_LINK="${BIN_DIR}/apple-cross"
LEGACY_LINK="${BIN_DIR}/macos-cross"

if [ "${UNINSTALL}" -eq 1 ]; then
  for _link in "${PRIMARY_LINK}" "${LEGACY_LINK}"; do
    if [ -L "${_link}" ] || [ -f "${_link}" ]; then
      rm -f "${_link}"
      echo "[apple-cross] Removed ${_link}"
    else
      echo "[apple-cross] Nothing to remove at ${_link}"
    fi
  done
  exit 0
fi

if [ ! -f "${PRIMARY_BIN}" ] || [ ! -f "${LEGACY_BIN}" ]; then
  echo "[apple-cross] ERROR: Missing launcher(s) under ${REPO_ROOT}/bin" >&2
  exit 1
fi

chmod +x "${PRIMARY_BIN}" "${LEGACY_BIN}"
mkdir -p "${BIN_DIR}"
ln -sfn "${PRIMARY_BIN}" "${PRIMARY_LINK}"
ln -sfn "${LEGACY_BIN}" "${LEGACY_LINK}"
echo "[apple-cross] Linked ${PRIMARY_LINK} -> ${PRIMARY_BIN}"
echo "[apple-cross] Linked ${LEGACY_LINK} -> ${LEGACY_BIN} (compatibility alias)"

case ":${PATH:-}:" in
  *":${BIN_DIR}:"*)
    echo "[apple-cross] '${BIN_DIR}' is already on PATH. Run 'apple-cross --help' to get started."
    ;;
  *)
    echo "[apple-cross] Add '${BIN_DIR}' to your PATH by adding this line to ~/.bashrc or ~/.zshrc:"
    echo "  export PATH=\"${BIN_DIR}:\$PATH\""
    ;;
esac
