"""Device registry: reads ~/.config/ft/devices.toml (stdlib tomllib)."""
from __future__ import annotations

import json
import os
import re
import socket
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

HOME = Path.home()
CONFIG_PATH = Path(os.environ.get("FT_CONFIG", HOME / ".config/ft/devices.toml"))
STATE_DIR = Path(os.environ.get("FT_STATE", HOME / ".local/state/ft"))
IS_TERMUX = "com.termux" in os.environ.get("PREFIX", "")

ANDROID_STORAGE = "/storage/emulated/0"

KINDS = {
    "video": ["mp4", "mkv", "avi", "mov", "webm", "m4v", "ts", "wmv", "flv"],
    "pdf": ["pdf"],
    "image": ["jpg", "jpeg", "png", "webp", "heic", "gif"],
    "audio": ["mp3", "m4a", "flac", "wav", "ogg", "opus", "aac"],
    "doc": ["pdf", "doc", "docx", "odt", "txt", "md", "epub", "xls", "xlsx", "ppt", "pptx", "csv"],
    "archive": ["zip", "tar", "gz", "7z", "rar", "apk"],
}


class FtError(Exception):
    pass


@dataclass
class Device:
    name: str
    kind: str                      # "android" | "linux"
    host: str | None = None        # Tailscale MagicDNS name or 100.x IP
    ssh_user: str | None = None
    ssh_port: int = 22
    adb_serial: str | None = None
    roots: list[str] = field(default_factory=list)
    inbox: str = ""
    aliases: list[str] = field(default_factory=list)
    drives: dict[str, str] = field(default_factory=dict)  # extra disks, name -> mount path

    @property
    def is_android(self) -> bool:
        return self.kind == "android"

    def dest(self, d: str | None) -> str:
        """Destination folder: empty -> inbox; "hdd" or "hdd/movies" -> that drive's path."""
        if not d:
            return self.inbox
        head, _, rest = d.strip().strip("/").partition("/") if not d.startswith(("/", "~")) else ("", "", "")
        if head.lower() == "downloads" and not rest:
            return self.inbox
        for name, path in self.drives.items():
            if head.lower() == name.lower():
                return path.rstrip("/") + ("/" + rest if rest else "")
        if not d.startswith(("/", "~")):  # "movies" -> a folder inside Downloads, never the cwd
            return self.inbox.rstrip("/") + "/" + d.strip().strip("/")
        return d


def norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


class Config:
    def __init__(self, path: Path = CONFIG_PATH):
        if not path.exists():
            raise FtError(f"No config at {path}. Copy devices.example.toml there (or run ./install.sh).")
        data = tomllib.loads(path.read_text())
        self.path = path
        self.devices: dict[str, Device] = {}
        for name, d in data.get("devices", {}).items():
            kind = d.get("kind", "linux")
            android = kind == "android"
            drives = {k: str(v) for k, v in (d.get("drives") or {}).items()}
            self.devices[name] = Device(
                name=name,
                kind=kind,
                host=d.get("host"),
                ssh_user=d.get("ssh_user"),
                ssh_port=int(d.get("ssh_port", 8022 if android else 22)),
                adb_serial=d.get("adb_serial") or _linked_serials().get(name),
                roots=d.get("roots") or ([ANDROID_STORAGE] if android else ["~"]) + list(drives.values()),
                inbox=d.get("inbox") or (f"{ANDROID_STORAGE}/Download" if android else "~/Downloads"),
                aliases=d.get("aliases", []),
                drives=drives,
            )
        self_file = path.parent / "self"  # per-device override, so devices.toml can be identical everywhere
        file_self = self_file.read_text().strip() if self_file.exists() else None
        self.self_name = os.environ.get("FT_SELF") or file_self or data.get("self") or self._guess_self()

    def _guess_self(self) -> str | None:
        hn = norm(socket.gethostname())
        for d in self.devices.values():
            cands = {norm(d.name)} | ({norm(d.host.split(".")[0])} if d.host else set())
            if hn and hn in cands:
                return d.name
        return None

    def get(self, name: str) -> Device:
        key = name.strip().lower()
        if key in ("this", "here", "local", "me", "self") and self.self_name:
            return self.devices[self.self_name]
        for d in self.devices.values():
            if key == d.name.lower() or key in (a.lower() for a in d.aliases) or (d.host and key == d.host.lower()):
                return d
        raise FtError(f"Unknown device '{name}'. Known: {', '.join(self.devices)}")

    @property
    def me(self) -> Device:
        if not self.self_name or self.self_name not in self.devices:
            raise FtError("Can't tell which device this is. Set `self = \"<name>\"` in the config or FT_SELF.")
        return self.devices[self.self_name]


# adb serials linked with `ft link <device>`, kept outside the shared config file
def _serials_file() -> Path:
    return STATE_DIR / "adb_serials.json"


def _linked_serials() -> dict[str, str]:
    try:
        return json.loads(_serials_file().read_text())
    except (OSError, ValueError):
        return {}


def link_serial(device: str, serial: str) -> None:
    m = _linked_serials()
    m[device] = serial
    _serials_file().parent.mkdir(parents=True, exist_ok=True)
    _serials_file().write_text(json.dumps(m, indent=2))
