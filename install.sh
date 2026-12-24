#!/usr/bin/env sh
# Install ft on this device (Linux or Termux on Android).
#   ./install.sh                 install the `ft` command + config
#   ./install.sh --claude        also register the MCP server with Claude Code (user scope)
set -e
ROOT=$(cd "$(dirname "$0")" && pwd)
CONF="$HOME/.config/ft"
mkdir -p "$CONF"

if [ -n "$PREFIX" ] && echo "$PREFIX" | grep -q com.termux; then
    BIN="$PREFIX/bin"
    pkg install -y python rsync openssh >/dev/null
    [ -d "$HOME/storage" ] || termux-setup-storage
    mkdir -p "$HOME/bin"
    ln -sf "$ROOT/android/termux-file-editor" "$HOME/bin/termux-file-editor"
    if [ ! -f "$CONF/self" ]; then
        printf "Which device is this (e.g. phone, tab)? "; read -r me; echo "$me" > "$CONF/self"
    fi
    pgrep sshd >/dev/null || sshd
    echo "sshd on port 8022. Add your laptops' public keys to ~/.ssh/authorized_keys."
    grep -q "pgrep sshd" "$HOME/.bashrc" 2>/dev/null || echo 'pgrep sshd >/dev/null || sshd' >> "$HOME/.bashrc"
else
    BIN="$HOME/.local/bin"
    command -v adb >/dev/null || echo "note: adb not found - for USB transfers run: sudo apt install adb"
fi

mkdir -p "$BIN"
ln -sf "$ROOT/bin/ft" "$BIN/ft"
[ -f "$CONF/devices.toml" ] || cp "$ROOT/devices.example.toml" "$CONF/devices.toml"
echo "ft -> $BIN/ft ; config: $CONF/devices.toml"

if [ "$1" = "--claude" ]; then
    claude mcp add --scope user ft -- "$ROOT/bin/ft" mcp
fi
