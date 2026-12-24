#!/usr/bin/env sh
# Install ft on this device (Linux or Termux on Android).
#   ./install.sh                 install the `ft` command + config
#   ./install.sh --claude        also register the MCP server with Claude Code (user scope)
#   ./install.sh --web           also run the drop-files page at login (systemd user service, Linux)
set -e
ROOT=$(cd "$(dirname "$0")" && pwd)
CONF="$HOME/.config/ft"
mkdir -p "$CONF"

if [ -n "$PREFIX" ] && echo "$PREFIX" | grep -q com.termux; then
    BIN="$PREFIX/bin"
    pkg install -y -o Dpkg::Options::=--force-confnew python rsync openssh procps >/dev/null
    [ -d "$HOME/storage" ] || termux-setup-storage
    mkdir -p "$HOME/bin"
    ln -sf "$ROOT/android/termux-file-editor" "$HOME/bin/termux-file-editor"
    if [ ! -f "$CONF/self" ]; then
        me="$FT_DEVICE"
        [ -n "$me" ] || { printf "Which device is this (e.g. phone, tab)? "; read -r me; }
        echo "$me" > "$CONF/self"
    fi
    mkdir -p "$HOME/.ssh"
    [ -f "$HOME/.ssh/id_ed25519" ] || ssh-keygen -q -t ed25519 -N '' -f "$HOME/.ssh/id_ed25519"
    if [ -n "$FT_GITHUB_USER" ]; then  # trust the laptops via the keys on your GitHub account
        curl -fsSL "https://github.com/$FT_GITHUB_USER.keys" >> "$HOME/.ssh/authorized_keys"
        sort -u -o "$HOME/.ssh/authorized_keys" "$HOME/.ssh/authorized_keys"
    fi
    pgrep sshd >/dev/null || sshd
    echo "sshd on port 8022. This device's key (add it to the laptops' ~/.ssh/authorized_keys to send from here):"
    cat "$HOME/.ssh/id_ed25519.pub"
    grep -q "pgrep sshd" "$HOME/.bashrc" 2>/dev/null || echo 'pgrep sshd >/dev/null || sshd' >> "$HOME/.bashrc"
else
    BIN="$HOME/.local/bin"
    command -v adb >/dev/null || echo "note: adb not found - for USB transfers run: sudo apt install adb"
fi

mkdir -p "$BIN"
ln -sf "$ROOT/bin/ft" "$BIN/ft"
[ -f "$CONF/devices.toml" ] || cp "$ROOT/devices.example.toml" "$CONF/devices.toml"
echo "ft -> $BIN/ft ; config: $CONF/devices.toml"

for arg in "$@"; do
    case "$arg" in
        --claude) claude mcp add --scope user ft -- "$ROOT/bin/ft" mcp ;;
        --web)
            mkdir -p "$HOME/.config/systemd/user"
            ln -sf "$ROOT/systemd/ft-web.service" "$HOME/.config/systemd/user/ft-web.service"
            systemctl --user daemon-reload
            systemctl --user enable --now ft-web.service
            systemctl --user restart ft-web.service
            echo "drop page: http://localhost:8484  (from other devices: http://$(hostname):8484)" ;;
    esac
done
