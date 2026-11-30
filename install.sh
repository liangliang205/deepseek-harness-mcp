#!/usr/bin/env bash
# One-command installer for deepseek-harness-mcp (Linux / macOS / WSL2).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
chmod +x "$SCRIPT_DIR/run_mcp.sh" "$SCRIPT_DIR/server.py"

echo "=== 1. Checking uv ==="
export PATH="$HOME/.local/bin:$PATH"
if ! command -v uv >/dev/null 2>&1; then
  echo "Installing uv..."
  curl -LsSf https://astral.sh/uv/install.sh | sh
  export PATH="$HOME/.local/bin:$PATH"
fi
uv --version

echo "=== 2. Checking Node.js (>=24.9.0) & DeepSeek Harness (dsh) ==="
export NVM_DIR="${NVM_DIR:-$HOME/.nvm}"

node_is_supported() {
  command -v node >/dev/null 2>&1 &&
    node -e 'const [major, minor] = process.versions.node.split(".").map(Number); process.exit(major > 24 || (major === 24 && minor >= 9) ? 0 : 1)'
}

if ! node_is_supported; then
  if [ ! -s "$NVM_DIR/nvm.sh" ]; then
    echo "Installing nvm..."
    curl -fsSL https://raw.githubusercontent.com/nvm-sh/nvm/v0.40.1/install.sh | bash
  fi
  # shellcheck disable=SC1091
  . "$NVM_DIR/nvm.sh"
  echo "Installing Node.js 24..."
  nvm install 24
  nvm alias default 24
  nvm use 24
elif [ -s "$NVM_DIR/nvm.sh" ]; then
  # shellcheck disable=SC1091
  . "$NVM_DIR/nvm.sh" --no-use
fi

if ! command -v dsh >/dev/null 2>&1; then
  echo "Installing @deepseek-ai/dsh@latest..."
  npm install -g @deepseek-ai/dsh@latest
fi
node --version
echo "dsh path: $(command -v dsh)"
dsh --version

echo "=== 3. Syncing Python MCP dependencies ==="
cd "$SCRIPT_DIR"
uv sync

echo "=== 4. Installing Agent Skill to ~/.agents/skills/ (optional) ==="
SKILL_DEST="$HOME/.agents/skills/deepseek-harness-orchestrator"
mkdir -p "$SKILL_DEST"
cp "$SCRIPT_DIR/skills/deepseek-harness-orchestrator/SKILL.md" "$SKILL_DEST/SKILL.md"
echo "Installed skill to: $SKILL_DEST"

echo ""
echo "============================================================"
echo " Installation complete!"
echo "============================================================"
echo ""
echo "1) Set your DeepSeek API key in ~/.bashrc (or ~/.zshrc):"
echo '   echo '\''export DEEPSEEK_API_KEY="sk-your-key"'\'' >> ~/.bashrc'
echo ""
echo "2) Add to your MCP client config:"
echo ""
echo "--- Linux / macOS / WSL2 (JSON: Antigravity / Claude Desktop) ---"
cat << EOF
{
  "mcpServers": {
    "deepseek-harness": {
      "command": "$SCRIPT_DIR/run_mcp.sh",
      "args": []
    }
  }
}
EOF
echo ""
echo "--- Codex CLI (~/.codex/config.toml) ---"
cat << EOF
[mcp_servers.deepseek-harness]
command = "$SCRIPT_DIR/run_mcp.sh"
args = []
EOF
echo ""
echo "--- Windows host bridging into WSL2 (Antigravity / Codex on Windows) ---"
cat << EOF
{
  "mcpServers": {
    "deepseek-harness": {
      "command": "wsl.exe",
      "args": ["-d", "Ubuntu-22.04", "--", "$SCRIPT_DIR/run_mcp.sh"]
    }
  }
}
EOF
