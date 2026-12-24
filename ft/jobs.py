"""Transfers run as detached background jobs so a 4 GB movie survives the
CLI or MCP client going away. State lives in ~/.local/state/ft/jobs/<id>.json."""
from __future__ import annotations

import json
import os
import secrets
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path

from .config import STATE_DIR, Config, FtError
from .ops import human, size_of, stat_path
from .transport import Adb, Endpoint, Local, Ssh, qpath, resolve

JOBS = STATE_DIR / "jobs"
PKG_PARENT = str(Path(__file__).resolve().parent.parent)
RSYNC = ["rsync", "-a", "-s", "--partial-dir=.ft-partial", "--info=progress2", "--no-inc-recursive"]
if os.environ.get("FT_BWLIMIT"):  # KB/s, handy for testing or to keep the network usable
    RSYNC.append("--bwlimit=" + os.environ["FT_BWLIMIT"])


def _save(job: dict) -> None:
    JOBS.mkdir(parents=True, exist_ok=True)
    tmp = JOBS / f".{job['id']}.tmp"
    tmp.write_text(json.dumps(job, indent=2))
    tmp.replace(JOBS / f"{job['id']}.json")


def load(job_id: str) -> dict:
    p = JOBS / f"{job_id}.json"
    if not p.exists():
        raise FtError(f"No job {job_id}")
    return json.loads(p.read_text())


def _ep_spec(ep: Endpoint) -> dict:
    if isinstance(ep, Adb):
        return {"t": "adb", "serial": ep.serial}
    if isinstance(ep, Ssh):
        return {"t": "ssh", "device": ep.dev.name}
    return {"t": "local"}


def _ep_from(cfg: Config, spec: dict) -> Endpoint:
    if spec["t"] == "adb":
        return Adb(spec["serial"])
    if spec["t"] == "ssh":
        return Ssh(cfg.get(spec["device"]))
    return Local()


def _leg(src: Endpoint, src_path: str, dst: Endpoint, dst_dir: str) -> tuple[list[list[str]], dict]:
    """Commands to copy src_path into dst_dir, where one side is this machine.
    Returns (commands, watch) where watch says where the bytes land, for progress."""
    name = os.path.basename(src_path.rstrip("/"))
    final = dst_dir.rstrip("/") + "/" + name
    watch = {"ep": _ep_spec(dst), "paths": [final, dst_dir.rstrip("/") + "/.ft-partial/" + name,
                                                    dst_dir.rstrip("/") + "/." + name + ".*"]}
    if isinstance(dst, Local):
        d = os.path.expanduser(dst_dir)
        pre = [["mkdir", "-p", d]]
        watch["paths"] = [os.path.join(d, name), os.path.join(d, ".ft-partial", name),
                          os.path.join(d, "." + name + ".*")]  # rsync's in-flight temp file
        if isinstance(src, Adb):
            return pre + [src.base() + ["pull", "-a", src_path, d]], watch
        if isinstance(src, Ssh):
            return pre + [RSYNC + ["-e", src.ssh_cmd(), f"{src.target}:{Ssh.rsync_path(src_path)}", d + "/"]], watch
        return pre + [RSYNC + [os.path.expanduser(src_path), d + "/"]], watch
    if isinstance(src, Local):
        s = os.path.expanduser(src_path)
        if isinstance(dst, Adb):
            return [dst.argv(f"mkdir -p {qpath(dst_dir)}"), dst.base() + ["push", s, dst_dir.rstrip("/") + "/"]], watch
        if isinstance(dst, Ssh):
            return [dst.argv(f"mkdir -p {qpath(dst_dir)}"),
                    RSYNC + ["-e", dst.ssh_cmd(), s, f"{dst.target}:{Ssh.rsync_path(dst_dir).rstrip('/')}/"]], watch
    raise FtError("internal: leg needs a local side")


def start(cfg: Config, src_device: str, src_path: str, dst_device: str, dst_dir: str | None = None,
          via: str | None = None, cleanup: str | None = None) -> dict:
    """cleanup: a path to delete once the transfer is done (e.g. a staged upload)."""
    src_dev, dst_dev = cfg.get(src_device), cfg.get(dst_device)
    if src_dev.name == dst_dev.name:
        raise FtError("Source and destination are the same device")
    src_ep = resolve(cfg, src_dev, via if src_dev.is_android else None)
    dst_ep = resolve(cfg, dst_dev, via if dst_dev.is_android else None)
    info = stat_path(src_ep, src_path)
    size = info["size"]
    if info["is_dir"]:
        size = size_of(src_ep, src_path) or 0
    dst_dir = dst_dir or dst_dev.inbox
    job_id = time.strftime("%m%d") + "-" + secrets.token_hex(3)
    legs = []
    if isinstance(src_ep, Local) or isinstance(dst_ep, Local):
        legs.append(_leg(src_ep, src_path, dst_ep, dst_dir))
    else:  # neither side is this machine: relay through here
        relay = str(STATE_DIR / "relay" / job_id)
        legs.append(_leg(src_ep, src_path, Local(), relay))
        legs.append(_leg(Local(), relay + "/" + os.path.basename(src_path.rstrip("/")), dst_ep, dst_dir))
    job = {
        "id": job_id, "status": "queued", "created": time.time(),
        "src": {"device": src_dev.name, "path": src_path, "via": src_ep.via},
        "dst": {"device": dst_dev.name, "dir": dst_dir, "via": dst_ep.via},
        "name": os.path.basename(src_path.rstrip("/")), "bytes_total": size, "is_dir": info["is_dir"],
        "legs": [{"cmds": c, "watch": w} for c, w in legs], "leg": 0,
        "relay": str(STATE_DIR / "relay" / job_id) if len(legs) > 1 else None,
        "log": str(JOBS / f"{job_id}.log"),
        "cleanup": cleanup,
    }
    _save(job)
    p = subprocess.Popen([sys.executable, "-m", "ft", "_run", job_id], cwd=PKG_PARENT,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
    job["pid"] = p.pid
    _save(job)
    return job


def run(job_id: str) -> None:
    """Executed in the detached child."""
    job = load(job_id)
    job.update(status="running", started=time.time(), pid=os.getpid())
    _save(job)
    rc = 0
    with open(job["log"], "ab") as log:
        for i, leg in enumerate(job["legs"]):
            job["leg"] = i
            _save(job)
            for cmd in leg["cmds"]:
                log.write(f"\n$ {shlex.join(cmd)}\n".encode())
                log.flush()
                rc = subprocess.call(cmd, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
                if rc:
                    break
            if rc:
                break
    job = load(job_id)
    if job["status"] != "cancelled":
        job["status"] = "done" if rc == 0 else "failed"
        if rc:
            job["error"] = _tail(job["log"])
    job["ended"] = time.time()
    if job.get("relay") and (job["status"] == "done" or job["status"] == "cancelled"):
        subprocess.call(["rm", "-rf", job["relay"]])
    if job.get("cleanup") and job["status"] == "done":
        subprocess.call(["rm", "-rf", job["cleanup"]])
    _save(job)


def _tail(path: str, n: int = 6) -> str:
    try:
        lines = Path(path).read_text(errors="replace").replace("\r", "\n").splitlines()
        return "\n".join(l for l in lines if l.strip())[-1500:] if lines else ""
    except OSError:
        return ""


def _alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    try:  # zombie check
        return Path(f"/proc/{pid}/stat").read_text().split()[2] != "Z"
    except (OSError, IndexError):
        return True


def status(cfg: Config, job_id: str) -> dict:
    job = load(job_id)
    if job["status"] in ("queued", "running") and not _alive(job.get("pid")) and time.time() - job["created"] > 5:
        job["status"], job["error"] = "failed", "runner died: " + _tail(job["log"])
        _save(job)
    done = None
    if job["status"] == "running":
        w = job["legs"][job["leg"]]["watch"]
        ep = _ep_from(cfg, w["ep"])
        sizes = [size_of(ep, p) for p in w["paths"]]
        done = max((s for s in sizes if s is not None), default=0)
    elif job["status"] == "done":
        done = job["bytes_total"]
    out = {
        "id": job["id"], "status": job["status"], "name": job["name"],
        "from": f"{job['src']['device']} ({job['src']['via']})",
        "to": f"{job['dst']['device']}:{job['dst']['dir']} ({job['dst']['via']})",
        "size": human(job["bytes_total"]),
    }
    if len(job["legs"]) > 1:
        out["step"] = f"{job['leg'] + 1}/{len(job['legs'])} (relaying through this machine)"
    if done is not None and job["bytes_total"]:
        out["progress"] = f"{min(100, 100 * done // job['bytes_total'])}%"
        out["copied"] = human(done)
        t0 = job.get("started") or job["created"]
        el = (job.get("ended") or time.time()) - t0
        if el > 1 and done:
            rate = done / el
            out["speed"] = human(int(rate)) + "/s"
            if job["status"] == "running" and len(job["legs"]) == 1:
                out["eta_s"] = int((job["bytes_total"] - done) / rate)
    if job.get("error"):
        out["error"] = job["error"]
    return out


def cancel(job_id: str) -> dict:
    job = load(job_id)
    if job["status"] not in ("queued", "running"):
        return {"id": job_id, "status": job["status"], "note": "not running"}
    job["status"] = "cancelled"
    _save(job)
    try:
        os.killpg(job["pid"], signal.SIGTERM)
    except (OSError, KeyError, TypeError):
        pass
    return {"id": job_id, "status": "cancelled",
            "note": "partial data kept in .ft-partial; re-running the same transfer resumes (Tailscale/rsync)"}


def recent(cfg: Config, n: int = 10) -> list[dict]:
    if not JOBS.exists():
        return []
    files = sorted(JOBS.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)[:n]
    return [status(cfg, p.stem) for p in files]
