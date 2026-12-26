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

## Drop-files page

`ft web` serves a page where you drop files, pick a device, and press Send. Files go to that device's Downloads folder unless you type another folder.

- On the laptop running it: http://localhost:8484
- From your phone, tab or other laptop: `http://<laptop's tailscale name>:8484`, e.g. http://tejas-dell:8484

Files for the laptop itself are saved directly. For any other device the file is uploaded to the laptop, then sent with the usual ft transfer: USB if plugged in, otherwise Tailscale. Progress and speed show on the page.

Each device card shows its free space (the bar turns red under 10% free), and Send is blocked if the files won't fit. `ft devices` and the MCP `list_devices` tool report free space too.

**Extra drives.** List a device's other disks in `devices.toml`, e.g. `drives = { hdd = "/mnt/data" }` under `[devices.dell]`. ft then shows each drive's free space, searches it with `ft find`, and accepts the drive's name as a destination: `ft get tab <path> --to hdd/movies`, the page's **hdd** button, or "send it to the hdd movies folder" in Claude. A folder name that isn't a drive (e.g. `movies`) means a folder inside Downloads.

Install it as a login service with `./install.sh --web` (systemd user unit `ft-web`). Manage it with `systemctl --user status|restart|stop ft-web`.

The page listens only on localhost and the laptop's Tailscale addresses, not your Wi-Fi/LAN. There is no password, so any device on your tailnet can use it. Requests from other websites are refused (custom-header + Host checks).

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

**If a laptop runs Tailscale SSH** (`tailscale set --ssh`), it handles port 22 for tailnet connections itself, ignoring `authorized_keys`. Its default `"action": "check"` rule asks for a browser login, which a background transfer can't complete. Change that rule to `"action": "accept"` in the admin console (Access controls → `ssh`), or turn Tailscale SSH off on that laptop.

### Android (phone and tab): Termux
Wireless transfers need an SSH server on the device. Termux provides it.

1. Install **Termux** from F-Droid (the Play Store build is outdated).
2. In Termux:
   ```bash
   curl -fsSL https://raw.githubusercontent.com/tejasgajra/file-transfer/main/android/bootstrap.sh | sh -s phone   # or: sh -s tab
   ```
   This installs python/rsync/openssh, starts sshd on :8022, and trusts the laptops through the keys on github.com/tejasgajra.keys.
3. When Android asks, allow Termux **All files access**. Without it, Termux can't list PDFs and other documents.
4. Open Termux once after a reboot, or install Termux:Boot, so `sshd` is running.

**Keep transfers going while the phone is locked or you use other apps.** ft holds a Termux wake lock for
the length of each transfer. If the connection still drops (a call, walking out of Wi-Fi), it waits for
the device to come back and continues from where it stopped, for up to 30 minutes (`FT_RETRY_MINUTES`).
Android can still kill Termux outright, so set these once:
- Settings → Apps → Termux → Battery → **Unrestricted** (OnePlus: also allow background activity).
- In the app switcher, lock Termux (long-press its card → Lock) so clearing recents doesn't close it.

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
| SSH device → here, or here → SSH device | `rsync -a --partial-dir=.ft-partial` over `ssh` (resumes after a dropped connection) |
| A → B, neither is this machine | A → `~/.local/state/ft/relay/` → B |

Job state and logs are kept in `~/.local/state/ft/jobs/`. Files sent to Android get today's date and are
added to Android's media index, so they show up in Downloads in the Files app.
