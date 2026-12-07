#!/usr/bin/env bash
# Clean stdio launcher for DeepSeek Harness MCP Server (Linux / macOS / WSL2).
# IMPORTANT: Nothing may write to stdout before the MCP server starts.
set -euo pipefail

# 1. Silently extract relevant env exports from shell rc / secret files if not already set
for rc in "$HOME/.superagent-secrets.env" "$HOME/.bashrc" "$HOME/.zshrc"; do
  if [ -f "$rc" ]; then
    # shellcheck disable=SC1090
    eval "$(grep -E '^[[:space:]]*export[[:space:]]+(DEEPSEEK_API_KEY|DSH_[A-Z0-9_]+|http_proxy|https_proxy|all_proxy|HTTP_PROXY|HTTPS_PROXY|ALL_PROXY|no_proxy|NO_PROXY)=' "$rc" || true)" >/dev/null 2>&1 || true
  fi
done

# 2. Ensure ~/.local/bin (uv) is on PATH
export PATH="$HOME/.local/bin:$PATH"

# 3. Auto-discover Node (>=24.9.0) / dsh via nvm when needed
node_is_supported() {
  command -v node >/dev/null 2>&1 &&
    node -e 'const [major, minor] = process.versions.node.split(".").map(Number); process.exit(major > 24 || (major === 24 && minor >= 9) ? 0 : 1)'
}

if ! command -v dsh >/dev/null 2>&1 || ! node_is_supported; then
  export NVM_DIR="${NVM_DIR:-$HOME/.nvm}"
  if [ -s "$NVM_DIR/nvm.sh" ]; then
    # shellcheck disable=SC1091
    . "$NVM_DIR/nvm.sh" --no-use >/dev/null 2>&1 || true
    for version in default node 24; do
      nvm use "$version" >/dev/null 2>&1 || continue
      if command -v dsh >/dev/null 2>&1 && node_is_supported; then
        break
      fi
    done
  fi
fi

if ! node_is_supported; then
  echo "Error: Node.js >=24.9.0 not found. Run install.sh first." >&2
  exit 1
fi

if ! command -v dsh >/dev/null 2>&1; then
  echo "Error: 'dsh' not found in PATH or an installed nvm Node version. Run install.sh first." >&2
  exit 1
fi

UV_BIN="$(command -v uv || true)"
if [ -z "$UV_BIN" ]; then
  echo "Error: 'uv' not found in PATH or ~/.local/bin. Run install.sh first." >&2
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec "$UV_BIN" run --directory "$SCRIPT_DIR" python "$SCRIPT_DIR/server.py"
