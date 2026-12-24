# ft — file transfer between my devices

Move files between 2 Android devices (phone, tab) and 2 Linux laptops (Mint, Pop!_OS), from a CLI or by asking an AI agent over **MCP** ("transfer the Interstellar movie from my tab to this PC").

- **USB cable (adb)** is used automatically when an Android device is plugged in. Fastest for movies.
- **Tailscale (rsync over SSH)** is used otherwise. It works from anywhere, and **an interrupted transfer resumes** where it stopped.
- Transfers run as **background jobs**. They survive the terminal or agent session closing, and report progress, speed and ETA.
- Pure Python standard library (3.11+). No pip install needed, and the same code runs on Linux and in Termux.

```
ft devices                                  # who's reachable, and how
ft find tab interstellar 2014               # name words, any order
ft find phone -k pdf -n 10                  # latest 10 PDFs on the phone
ft ls tab /storage/emulated/0/Movies
ft get tab "/storage/emulated/0/Movies/Interstellar.2014.mkv" --to ~/Videos
ft send ~/notes.pdf phone                   # -> phone's Download folder
ft cp phone:/storage/emulated/0/Download/x.pdf pop:~/Documents   # neither side is this machine: relayed through here
ft jobs | ft status <id> | ft cancel <id>
```
Add `--via usb` or `--via net` to force a route. Add `-d` to start a transfer without watching it.

## Setup

### Linux laptops (both)
```bash
sudo apt install adb rsync openssh-server
git clone https://github.com/tejasgajra/file-transfer.git ~/file-transfer
~/file-transfer/install.sh --claude      # puts `ft` in ~/.local/bin, writes ~/.config/ft/devices.toml, registers MCP
```
Edit `~/.config/ft/devices.toml` so the `host` values match `tailscale status`. Use the same file on every device. Each device works out which one it is from its hostname.

The laptops reach each other over SSH. Do this once in each direction:
```bash
ssh-copy-id study-buddy
```

### Android (phone and tab): Termux
Wireless transfers need an SSH server on the device. Termux provides it.

1. Install **Termux** from F-Droid (the Play Store build is outdated).
2. In Termux:
   ```bash
   pkg install git && git clone https://github.com/tejasgajra/file-transfer.git ~/file-transfer
   ~/file-transfer/install.sh     # installs python/rsync/openssh, asks "phone" or "tab", starts sshd on :8022
   passwd                         # temporary, for copying keys
   ```
3. From each laptop:
   ```bash
   ssh-copy-id -p 8022 tejass-phone
   ```
4. Open Termux once after a reboot, or install Termux:Boot, so `sshd` is running.

**Sending a PDF from the phone:** Share → Termux → **Edit**. It asks which device and sends the file. From a Termux shell, `ft send file.pdf laptop` works too.

### USB (wired) mode
Turn on Developer options → **USB debugging**, plug in the device, and accept the "Allow USB debugging" prompt. ft works out which device is plugged in by matching its Android name to its Tailscale name. If that ever fails, run `ft link tab` once while only the tab is plugged in.

## MCP (Claude Code, Antigravity, anything that speaks MCP)

The server is `ft mcp` (stdio). Its tools are `list_devices`, `find_files`, `list_dir`, `transfer`, `transfer_status` and `cancel_transfer`.

- **Claude Code:** `claude mcp add --scope user ft -- ~/file-transfer/bin/ft mcp` (this is what `install.sh --claude` runs)
- **Antigravity / Gemini-style JSON config:**
  ```json
  { "mcpServers": { "ft": { "command": "/home/tejas/file-transfer/bin/ft", "args": ["mcp"] } } }
  ```

Then ask: *"transfer the Interstellar movie from my tab to this PC, I've plugged it in"*. The agent calls `find_files` on the tab, then `transfer` to `this` (over USB, since it's plugged in), then polls `transfer_status`.

## How it works
| from → to | command |
|---|---|
| Android (USB) → here | `adb pull -a` |
| here → Android (USB) | `adb push` |
| SSH device → here, or here → SSH device | `rsync -a --partial-dir=.ft-partial` over `ssh` (resumable) |
| A → B, neither is this machine | A → `~/.local/state/ft/relay/` → B |

Job state and logs are kept in `~/.local/state/ft/jobs/`.
