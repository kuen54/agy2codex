#!/usr/bin/env bash
set -euo pipefail

# Resolve repository root reliably even if install.sh is invoked via symlink.
SOURCE="${BASH_SOURCE[0]}"
while [ -L "$SOURCE" ]; do
  DIR="$(cd -P "$(dirname "$SOURCE")" >/dev/null 2>&1 && pwd)"
  TARGET="$(readlink "$SOURCE")"
  case "$TARGET" in
    /*) SOURCE="$TARGET" ;;
    *) SOURCE="$DIR/$TARGET" ;;
  esac
done
REPO_DIR="$(cd -P "$(dirname "$SOURCE")" >/dev/null 2>&1 && pwd)"

BIN_DIR="${HOME}/.local/bin"
SKILLS_DIR="${HOME}/.gemini/config/skills"
SKILL_DEST="${SKILLS_DIR}/codex-worker"
SKILL_SRC="${REPO_DIR}/skills/codex-worker"
ENTRY_SRC="${REPO_DIR}/bin/agy2codex"
BACKUP_ROOT="${XDG_STATE_HOME:-${HOME}/.local/state}/agy2codex/backups"
CHATGPT_CODEX="/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"

chmod +x "${ENTRY_SRC}" "${REPO_DIR}/src/agy2codex.py"

mkdir -p "${BIN_DIR}" "${SKILLS_DIR}"

# 1. Install primary CLI and backwards-compatible delegate-codex alias
ln -sfn "${ENTRY_SRC}" "${BIN_DIR}/agy2codex"
ln -sfn "${ENTRY_SRC}" "${BIN_DIR}/delegate-codex"

# 2. Link Antigravity codex-worker skill cleanly (repo is the single source of truth)
if [ -L "${SKILL_DEST}" ]; then
  rm -f "${SKILL_DEST}"
elif [ -e "${SKILL_DEST}" ]; then
  mkdir -p "${BACKUP_ROOT}"
  STAMP="$(date +%Y%m%d-%H%M%S)"
  BACKUP_PATH="${BACKUP_ROOT}/codex-worker.${STAMP}"
  mv "${SKILL_DEST}" "${BACKUP_PATH}"
  echo "Backed up previous non-symlink skill directory to: ${BACKUP_PATH}"
fi
ln -s "${SKILL_SRC}" "${SKILL_DEST}"

# 3. Convenience symlink for macOS ChatGPT.app bundled Codex CLI if codex is missing
if ! command -v codex >/dev/null 2>&1 && [ ! -e "${BIN_DIR}/codex" ] && [ -x "${CHATGPT_CODEX}" ]; then
  ln -sfn "${CHATGPT_CODEX}" "${BIN_DIR}/codex"
  echo "Linked bundled Codex CLI: ${BIN_DIR}/codex -> ${CHATGPT_CODEX}"
fi

echo "Installed agy2codex from ${REPO_DIR}:"
echo "  CLI   : ${BIN_DIR}/agy2codex -> ${ENTRY_SRC}"
echo "  Alias : ${BIN_DIR}/delegate-codex -> ${ENTRY_SRC}"
echo "  Skill : ${SKILL_DEST} -> ${SKILL_SRC}"

case ":${PATH}:" in
  *":${BIN_DIR}:"*) ;;
  *)
    echo ""
    echo "Note: ${BIN_DIR} is not currently in PATH. Add this to your shell profile:"
    echo "  export PATH=\"\${HOME}/.local/bin:\${PATH}\""
    ;;
esac
