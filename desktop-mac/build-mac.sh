#!/usr/bin/env bash
set -euo pipefail
# Run on macOS (Apple Silicon / Intel) with Rust & Node installed to produce native Agora.dmg (~10MB)
cd "$(dirname "$0")"
if ! command -v cargo >/dev/null 2>&1; then
  echo "Installing Rust toolchain..."
  curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y
  source "$HOME/.cargo/env"
fi
cargo install tauri-cli --version "^2" --locked || true
cargo tauri build
echo "Done! Find your native macOS .dmg under src-tauri/target/release/bundle/dmg/"
