#!/usr/bin/env bash
set -euo pipefail

# Idempotent setup script for an Ubuntu Azure VM running Jenkins.
echo "==> Installing system dependencies..."
sudo apt-get update -y
sudo apt-get install -y curl git build-essential pkg-config libssl-dev python3 ca-certificates

# Install Rust (rustup) if missing
if ! command -v cargo >/dev/null 2>&1; then
  echo "==> Installing Rust toolchain..."
  curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y --default-toolchain stable
fi

# Install Node 22 LTS into ~/.local/node if missing
if ! command -v node >/dev/null 2>&1; then
  echo "==> Installing Node.js 22 LTS..."
  ARCH="$(uname -m)"
  case "${ARCH}" in
    x86_64) NODE_ARCH="x64" ;;
    aarch64|arm64) NODE_ARCH="arm64" ;;
    *) echo "Unsupported arch: ${ARCH}" >&2; exit 1 ;;
  esac
  mkdir -p "${HOME}/.local/node"
  curl -fsSL "https://nodejs.org/dist/v22.14.0/node-v22.14.0-linux-${NODE_ARCH}.tar.gz" -o /tmp/node22.tar.gz
  tar -xzf /tmp/node22.tar.gz -C "${HOME}/.local/node" --strip-components=1
  rm -f /tmp/node22.tar.gz
fi

export PATH="${HOME}/.cargo/bin:${HOME}/.local/node/bin:${PATH}"

# Install competitor CLIs
echo "==> Installing agent-browser and @playwright/mcp..."
npm install -g agent-browser @playwright/mcp

# Install Google Chrome (Linux x64) if no Chromium binary is found
if ! command -v google-chrome >/dev/null 2>&1 && ! command -v chromium >/dev/null 2>&1 && ! command -v chromium-browser >/dev/null 2>&1; then
  echo "==> Installing Google Chrome..."
  curl -fsSL https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb -o /tmp/chrome.deb
  sudo apt-get install -y /tmp/chrome.deb || sudo apt-get -f install -y
  rm -f /tmp/chrome.deb
fi

echo "==> Setup complete!"
echo "Add to Jenkins shell/environment PATH: ${HOME}/.cargo/bin:${HOME}/.local/node/bin"
