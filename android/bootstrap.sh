#!/data/data/com.termux/files/usr/bin/sh
# One-shot Termux setup:  curl -fsSL https://raw.githubusercontent.com/tejasgajra/file-transfer/main/android/bootstrap.sh | sh -s phone
set -e
export DEBIAN_FRONTEND=noninteractive
pkg update -y -o Dpkg::Options::=--force-confnew
pkg install -y -o Dpkg::Options::=--force-confnew git
if [ -d "$HOME/file-transfer/.git" ]; then git -C "$HOME/file-transfer" pull -q; else git clone -q https://github.com/tejasgajra/file-transfer "$HOME/file-transfer"; fi
FT_GITHUB_USER="${FT_GITHUB_USER:-tejasgajra}" FT_DEVICE="$1" sh "$HOME/file-transfer/install.sh"
echo "FT-SETUP-DONE"
