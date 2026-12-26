"""ft - move files between your devices over USB or Tailscale."""
from __future__ import annotations

import argparse
import json
import sys
import time

from . import jobs, ops
from .config import Config, FtError
from .transport import adb_devices, _adb_name
from .config import link_serial


def _follow(cfg: Config, job_id: str) -> int:
    try:
        while True:
            st = jobs.status(cfg, job_id)
            copied = f"{st['copied']}/" if "copied" in st else ""
            line = f"\r{st['status']:<9} {st.get('progress', ''):>4}  {copied}{st['size']}  {st.get('speed', '')}"
            if "eta_s" in st:
                line += f"  eta {st['eta_s'] // 60}m{st['eta_s'] % 60:02d}s"
            if "waiting" in st:
                line += f"  {st['waiting']}"
            print(line.ljust(70), end="", flush=True)
            if st["status"] not in ("queued", "running"):
                print()
                if st.get("error"):
                    print(st["error"], file=sys.stderr)
                return 0 if st["status"] == "done" else 1
            time.sleep(1)
    except KeyboardInterrupt:
        print(f"\nStill running in the background. `ft status {job_id}` / `ft cancel {job_id}`")
        return 0


def _split(spec: str) -> tuple[str, str | None]:
    dev, _, path = spec.partition(":")
    return dev, (path or None)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="ft", description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("devices", help="show devices and how they're reachable")
    f = sub.add_parser("find", help="find files on a device")
    f.add_argument("device"); f.add_argument("query", nargs="*")
    f.add_argument("-k", "--kind"); f.add_argument("-n", "--limit", type=int, default=25)
    f.add_argument("--in", dest="path"); f.add_argument("--via")
    l = sub.add_parser("ls", help="list a folder on a device")
    l.add_argument("device"); l.add_argument("path", nargs="?"); l.add_argument("--via")
    c = sub.add_parser("cp", help="copy DEVICE:PATH DEVICE[:DIR]")
    c.add_argument("src"); c.add_argument("dst"); c.add_argument("--via"); c.add_argument("-d", "--detach", action="store_true")
    g = sub.add_parser("get", help="copy DEVICE PATH to this machine")
    g.add_argument("device"); g.add_argument("path"); g.add_argument("--to"); g.add_argument("--via")
    g.add_argument("-d", "--detach", action="store_true")
    s = sub.add_parser("send", help="send a local PATH to DEVICE")
    s.add_argument("path"); s.add_argument("device"); s.add_argument("--to"); s.add_argument("--via")
    s.add_argument("-d", "--detach", action="store_true")
    sub.add_parser("jobs", help="recent transfers")
    st = sub.add_parser("status"); st.add_argument("job_id")
    ca = sub.add_parser("cancel"); ca.add_argument("job_id")
    lk = sub.add_parser("link", help="remember which USB-connected Android device is DEVICE")
    lk.add_argument("device")
    sub.add_parser("mcp", help="run the MCP server on stdio")
    w = sub.add_parser("web", help="drag-and-drop page on http://localhost:8484 and your tailnet")
    w.add_argument("--port", type=int, default=8484)
    sub.add_parser("_run").add_argument("job_id")
    a = p.parse_args(argv)

    if a.cmd == "mcp":
        from .mcp import serve
        serve()
        return 0
    if a.cmd == "web":
        from .web import serve
        try:
            serve(a.port)
        except FtError as e:
            print(f"ft: {e}", file=sys.stderr)
            return 2
        return 0
    if a.cmd == "_run":
        jobs.run(a.job_id)
        return 0
    try:
        cfg = Config()
        if a.cmd == "devices":
            for d in ops.device_status(cfg):
                mark = "*" if d.get("this_device") else " "
                via = ", ".join(d["via"]) or "unreachable"
                free = f"{d['free']} free of {d['total']}" if "free" in d else ""
                print(f"{mark} {d['name']:<10} {d['kind']:<8} {via:<16} {d['host'] or '':<18} {free}")
                for dr in d.get("drives", []):
                    sp = f"{dr['free']} free of {dr['total']}" if dr["mounted"] else "not mounted"
                    print(f"{'':<38} {dr['name'] + ':':<18} {sp}  ({dr['path']})")
            return 0
        if a.cmd == "find":
            r = ops.find_files(cfg, a.device, " ".join(a.query), a.kind, a.limit, a.via, a.path)
            for row in r["results"]:
                print(f"{row['size_h']:>9}  {row['modified']}  {row['path']}")
            print(f"-- {r['count']} match(es) on {r['device']} via {r['via']}", file=sys.stderr)
            return 0
        if a.cmd == "ls":
            r = ops.list_dir(cfg, a.device, a.path, a.via)
            for row in r["entries"]:
                print(f"{'<dir>' if row['is_dir'] else row['size_h']:>9}  {row['modified']}  {row['path']}")
            return 0
        if a.cmd in ("cp", "get", "send"):
            if a.cmd == "cp":
                (sd, sp), (dd, ddir) = _split(a.src), _split(a.dst)
                if not sp:
                    raise FtError("source must be DEVICE:PATH")
            elif a.cmd == "get":
                sd, sp, dd, ddir = a.device, a.path, cfg.me.name, a.to
            else:
                sd, sp, dd, ddir = cfg.me.name, a.path, a.device, a.to
            job = jobs.start(cfg, sd, sp, dd, ddir, a.via)
            print(f"job {job['id']}: {job['name']} ({ops.human(job['bytes_total'])}) "
                  f"{job['src']['device']} [{job['src']['via']}] -> {job['dst']['device']}:{job['dst']['dir']} [{job['dst']['via']}]")
            return 0 if a.detach else _follow(cfg, job["id"])
        if a.cmd == "jobs":
            for j in jobs.recent(cfg):
                print(f"{j['id']}  {j['status']:<9} {j.get('progress', ''):>4}  {j['size']:>9}  {j['name']}  -> {j['to']}")
            return 0
        if a.cmd == "status":
            print(json.dumps(jobs.status(cfg, a.job_id), indent=1))
            return 0
        if a.cmd == "cancel":
            print(json.dumps(jobs.cancel(a.job_id), indent=1))
            return 0
        if a.cmd == "link":
            dev = cfg.get(a.device)
            known = {d.adb_serial for d in cfg.devices.values() if d.adb_serial and d.name != dev.name}
            cands = [s for s, stt in adb_devices().items() if stt == "device" and s not in known]
            if len(cands) != 1:
                raise FtError(f"Plug in only {dev.name} (USB debugging on, allow the prompt). Found: {cands or 'none'}")
            link_serial(dev.name, cands[0])
            print(f"linked {dev.name} -> {cands[0]} ({' / '.join(_adb_name(cands[0]).split())})")
            return 0
    except FtError as e:
        print(f"ft: {e}", file=sys.stderr)
        return 2
    return 1
