#!/usr/bin/env bash
set -euo pipefail
for rc in "$HOME/.superagent-secrets.env" "$HOME/.bashrc" "$HOME/.zshrc"; do
  if [ -f "$rc" ]; then
    # shellcheck disable=SC1090
    eval "$(grep -E '^[[:space:]]*export[[:space:]]+(DEEPSEEK_API_KEY|DSH_[A-Z0-9_]+|http_proxy|https_proxy|all_proxy|HTTP_PROXY|HTTPS_PROXY|ALL_PROXY|no_proxy|NO_PROXY)=' "$rc" || true)" >/dev/null 2>&1 || true
  fi
done
export PATH="$HOME/.local/bin:$HOME/.nvm/versions/node/v24.22.3/bin:$PATH"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec "$SCRIPT_DIR/.venv/bin/python" "$SCRIPT_DIR/server.py" --run-worker "$1"
