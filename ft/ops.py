"""Read-only operations on any device: find, list, stat."""
from __future__ import annotations

import glob
import os
import re
import shutil
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from .config import ANDROID_STORAGE, KINDS, Config, FtError
from .transport import Endpoint, Local, qpath, reachable, resolve, usb_serial

PRUNE = ["node_modules", "__pycache__", "site-packages", ".*",
         "$RECYCLE.BIN", "System Volume Information", "Config.Msi", "MSOCache", "steamapps"]  # Windows disks


def human(n: int | None) -> str:
    if n is None:
        return "?"
    f = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if f < 1024 or unit == "TB":
            return f"{f:.0f} {unit}" if unit == "B" else f"{f:.1f} {unit}"
        f /= 1024
    return str(n)


def _glob_escape(w: str) -> str:
    return re.sub(r"([*?\[\]\\])", r"\\\1", w)


def _parse_stat(out: str, with_mode: bool = False) -> list[dict]:
    rows = []
    for line in out.splitlines():
        parts = line.split(" ", 3 if with_mode else 2)
        if len(parts) < (4 if with_mode else 3) or not parts[0].isdigit():
            continue
        row = {"size": int(parts[0]), "mtime": int(parts[1].split(".")[0])}
        if with_mode:
            row["is_dir"] = parts[2].startswith("d")
            row["path"] = parts[3]
        else:
            row["path"] = parts[2]
        row["size_h"] = human(row["size"])
        row["modified"] = datetime.fromtimestamp(row["mtime"]).strftime("%Y-%m-%d %H:%M")
        rows.append(row)
    return rows


def find_files(cfg: Config, device: str, query: str = "", kind: str | None = None,
               limit: int = 25, via: str | None = None, path: str | None = None) -> dict:
    dev = cfg.get(device)
    ep = resolve(cfg, dev, via)
    roots = [path] if path else dev.roots
    words = [w for w in re.split(r"[\s._-]+", query or "") if w]
    tests = [f"-iname {qpath('*' + _glob_escape(w) + '*')}" for w in words]
    if kind:
        exts = KINDS.get(kind.lower(), [kind.lower().lstrip(".")])
        tests.append("\\( " + " -o ".join(f"-iname '*.{e}'" for e in exts) + " \\)")
    if not tests:
        raise FtError("Give a query and/or a kind (video, pdf, image, audio, doc, archive)")
    prune = " -o ".join(f"-name {qpath(p)}" for p in PRUNE)
    if dev.is_android:
        prune += f" -o -path {qpath(ANDROID_STORAGE + '/Android')}"
    cmd = (f"find {' '.join(qpath(r) for r in roots)} -mindepth 1 \\( {prune} \\) -prune -o "
           f"-type f {' '.join(tests)} -exec stat -c '%s %Y %n' {{}} + 2>/dev/null")
    rows = _parse_stat(ep.sh(cmd, timeout=120, allow_fail=True))
    rows.sort(key=lambda r: r["mtime"], reverse=True)
    return {"device": dev.name, "via": ep.via, "count": len(rows), "results": rows[:limit],
            "truncated": len(rows) > limit}


def list_dir(cfg: Config, device: str, path: str | None = None, via: str | None = None,
             show_hidden: bool = False) -> dict:
    dev = cfg.get(device)
    ep = resolve(cfg, dev, via)
    path = path or dev.roots[0]
    cmd = f"find {qpath(path)} -mindepth 1 -maxdepth 1 -exec stat -c '%s %Y %A %n' {{}} + 2>/dev/null"
    rows = _parse_stat(ep.sh(cmd, timeout=60, allow_fail=True), with_mode=True)
    if not show_hidden:
        rows = [r for r in rows if not os.path.basename(r["path"]).startswith(".")]
    rows.sort(key=lambda r: (not r["is_dir"], r["path"].lower()))
    return {"device": dev.name, "via": ep.via, "path": path, "entries": rows}


def stat_path(ep: Endpoint, path: str) -> dict:
    out = ep.sh(f"stat -c '%s %Y %A %n' {qpath(path)}", timeout=30, allow_fail=True)
    rows = _parse_stat(out, with_mode=True)
    if not rows:
        raise FtError(f"Not found: {path}")
    return rows[0]


def size_of(ep: Endpoint, path: str) -> int | None:
    """Bytes at path (file or directory), or None if it doesn't exist (yet).
    A path ending in ".*" is a glob (rsync temp files); the largest match counts."""
    is_glob = path.endswith(".*")
    if isinstance(ep, Local):
        p = os.path.expanduser(path)
        if is_glob:
            sizes = [os.path.getsize(m) for m in glob.glob(glob.escape(p[:-2]) + ".*") if os.path.isfile(m)]
            return max(sizes) if sizes else None
        if os.path.isfile(p):
            return os.path.getsize(p)
        if os.path.isdir(p):
            return sum(os.path.getsize(os.path.join(dp, f)) for dp, _, fs in os.walk(p) for f in fs
                       if os.path.isfile(os.path.join(dp, f)))
        return None
    try:
        target = qpath(path[:-2]) + ".*" if is_glob else qpath(path)
        out = ep.sh(f"du -sk {target} 2>/dev/null | sort -n | tail -1", timeout=15, allow_fail=True).split()
        return int(out[0]) * 1024 if out and out[0].isdigit() else None
    except FtError:
        return None


def disk_space(cfg: Config, dev) -> dict:
    """Free/total bytes on the device's main storage, plus each extra drive."""
    places = [("main", ANDROID_STORAGE if dev.is_android else "~")] + list(dev.drives.items())
    try:
        ep = resolve(cfg, dev)
        sizes = []
        if isinstance(ep, Local):
            for _, path in places:
                try:
                    u = shutil.disk_usage(os.path.expanduser(path))
                    sizes.append((u.free, u.total))
                except OSError:
                    sizes.append(None)  # drive not mounted
        else:
            cmd = "; ".join(f"df -Pk {qpath(p)} 2>/dev/null | tail -n 1 || echo -" for _, p in places)
            for line in ep.sh(cmd, timeout=10, allow_fail=True).splitlines():
                f = line.split()
                sizes.append((int(f[3]) * 1024, int(f[1]) * 1024) if len(f) >= 6 and f[1].isdigit() else None)
    except (FtError, OSError, ValueError):
        return {}
    out = {}
    if sizes and sizes[0]:
        free, total = sizes[0]
        out = {"free_bytes": free, "total_bytes": total, "free": human(free), "total": human(total)}
    drives = []
    for (name, path), sz in zip(places[1:], sizes[1:]):
        d = {"name": name, "path": path, "mounted": bool(sz)}
        if sz:
            d.update(free_bytes=sz[0], total_bytes=sz[1], free=human(sz[0]), total=human(sz[1]))
        drives.append(d)
    if drives:
        out["drives"] = drives
    return out


def device_status(cfg: Config, space: bool = True) -> list[dict]:
    def one(dev):
        row = {"name": dev.name, "kind": dev.kind, "host": dev.host, "aliases": dev.aliases, "inbox": dev.inbox}
        if cfg.self_name == dev.name:
            row.update(this_device=True, online=True, via=["local"])
        else:
            via = []
            if dev.is_android and usb_serial(cfg, dev):
                via.append("usb")
            if reachable(dev):
                via.append("tailscale")
            row.update(online=bool(via), via=via)
        if space and row["online"]:
            row.update(disk_space(cfg, dev))
        return row

    with ThreadPoolExecutor(max_workers=8) as ex:  # reachability checks run in parallel
        return list(ex.map(one, cfg.devices.values()))
