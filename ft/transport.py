"""How to reach a device: this machine, USB (adb), or SSH over Tailscale."""
from __future__ import annotations

import shlex
import shutil
import socket
import subprocess

from .config import Config, Device, FtError, link_serial, norm, _linked_serials


def qpath(p: str) -> str:
    """Shell-quote a path but keep a leading ~ expandable."""
    if p == "~":
        return "~"
    if p.startswith("~/"):
        return "~/" + shlex.quote(p[2:])
    return shlex.quote(p)


class Endpoint:
    via = "?"

    def argv(self, cmd: str) -> list[str]:
        raise NotImplementedError

    def sh(self, cmd: str, timeout: float = 60, allow_fail: bool = False) -> str:
        try:
            r = subprocess.run(self.argv(cmd), capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise FtError(f"Timed out after {timeout}s talking to device via {self.via}")
        if r.returncode != 0:
            if allow_fail:  # e.g. find hitting unreadable dirs still prints results
                return r.stdout
            raise FtError((r.stderr or r.stdout).strip() or f"command failed ({r.returncode}) via {self.via}")
        return r.stdout


class Local(Endpoint):
    via = "local"

    def argv(self, cmd):
        return ["sh", "-c", cmd]


class Adb(Endpoint):
    via = "usb"

    def __init__(self, serial: str):
        self.serial = serial

    def base(self) -> list[str]:
        return ["adb", "-s", self.serial]

    def argv(self, cmd):
        return self.base() + ["shell", cmd]


class Ssh(Endpoint):
    via = "tailscale"

    def __init__(self, dev: Device):
        self.dev = dev
        self.target = f"{dev.ssh_user}@{dev.host}" if dev.ssh_user else dev.host
        self.port = dev.ssh_port

    def ssh_cmd(self) -> str:
        return (f"ssh -p {self.port} -o BatchMode=yes -o ConnectTimeout=8"
                " -o ServerAliveInterval=15 -o ServerAliveCountMax=4")

    def argv(self, cmd):
        return shlex.split(self.ssh_cmd()) + [self.target, cmd]

    @staticmethod
    def rsync_path(p: str) -> str:
        # rsync remote paths are relative to the login home, so "~/x" -> "x"
        return p[2:] if p.startswith("~/") else ("." if p == "~" else p)


# ---------- discovery ----------

def adb_devices() -> dict[str, str]:
    """serial -> state ("device", "unauthorized", ...)."""
    if not shutil.which("adb"):
        return {}
    try:
        out = subprocess.run(["adb", "devices"], capture_output=True, text=True, timeout=10).stdout
    except (subprocess.TimeoutExpired, OSError):
        return {}
    res = {}
    for line in out.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2:
            res[parts[0]] = parts[1]
    return res


def _adb_name(serial: str) -> str:
    try:
        r = subprocess.run(["adb", "-s", serial, "shell",
                            "settings get global device_name; getprop ro.product.model"],
                           capture_output=True, text=True, timeout=8)
        return r.stdout
    except (subprocess.TimeoutExpired, OSError):
        return ""


def usb_serial(cfg: Config, dev: Device) -> str | None:
    """Serial of `dev` if it is plugged in over USB. Auto-links by matching the
    Android device name to its Tailscale hostname (Tailscale derives one from the other)."""
    connected = {s for s, st in adb_devices().items() if st == "device"}
    if not connected:
        return None
    if dev.adb_serial:
        return dev.adb_serial if dev.adb_serial in connected else None
    taken = {d.adb_serial for d in cfg.devices.values() if d.adb_serial} | set(_linked_serials().values())
    wanted = {norm(dev.name)} | {norm(a) for a in dev.aliases}
    if dev.host:
        wanted.add(norm(dev.host.split(".")[0]))
    android_devs = [d for d in cfg.devices.values() if d.is_android]
    for s in connected - taken:
        names = {norm(x) for x in _adb_name(s).splitlines() if x.strip()}
        if names & wanted:
            link_serial(dev.name, s)
            dev.adb_serial = s
            return s
    # Only one Android device configured and one unknown phone plugged in: it's that one.
    free = connected - taken
    if len(android_devs) == 1 and len(free) == 1:
        s = free.pop()
        link_serial(dev.name, s)
        dev.adb_serial = s
        return s
    return None


def reachable(dev: Device, timeout: float = 2.5) -> bool:
    if not dev.host:
        return False
    try:
        with socket.create_connection((dev.host, dev.ssh_port), timeout=timeout):
            return True
    except OSError:
        return False


def resolve(cfg: Config, dev: Device, via: str | None = None) -> Endpoint:
    """via: None/"auto" (USB if plugged in, else Tailscale), "usb", or "net"."""
    via = None if via in (None, "", "auto") else via
    if cfg.self_name == dev.name:
        return Local()
    if dev.is_android and via != "net":
        s = usb_serial(cfg, dev)
        if s:
            return Adb(s)
        if via == "usb":
            hint = "" if shutil.which("adb") else " (adb is not installed: sudo apt install adb)"
            raise FtError(f"{dev.name} is not connected over USB with USB debugging allowed{hint}. "
                          f"If it is plugged in, run `ft link {dev.name}` once.")
    if via == "usb":
        raise FtError(f"{dev.name} has no USB mode; use via=net")
    if dev.host:
        return Ssh(dev)
    raise FtError(f"No way to reach {dev.name}: no USB connection and no host configured")
