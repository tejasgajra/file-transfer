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
from .transport import Adb, Endpoint, Local, Ssh, qpath, reachable, resolve

JOBS = STATE_DIR / "jobs"
PKG_PARENT = str(Path(__file__).resolve().parent.parent)
# --timeout: give up on a stalled connection after 60 s, so the retry below kicks in.
RSYNC = ["rsync", "-a", "-s", "--partial-dir=.ft-partial", "--info=progress2", "--no-inc-recursive",
         "--timeout=60"]
# How long to keep retrying a dropped Tailscale transfer (phone locked, on a call, out of range).
RETRY_FOR = float(os.environ.get("FT_RETRY_MINUTES", "30")) * 60
# Exit codes that mean "the connection broke": ssh 255; rsync 10/12/30/35 (socket, protocol, timeout).
NET_ERRORS = {255, 10, 12, 30, 35}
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


SCAN = "android.intent.action.MEDIA_SCANNER_SCAN_FILE"


def _android_finish(dst: Endpoint, final: str) -> list[str]:
    """Give the new file today's date and add it to Android's media index, so it shows
    at the top of Downloads in the Files app. Never fails the job."""
    q = qpath(final)
    return dst.argv(f"touch -c {q}; find {q} -type f | while IFS= read -r f; do "
                    f"am broadcast -a {SCAN} -d \"file://$f\"; done >/dev/null 2>&1; true")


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
            return [dst.argv(f"mkdir -p {qpath(dst_dir)}"), dst.base() + ["push", s, dst_dir.rstrip("/") + "/"],
                    _android_finish(dst, final)], watch
        if isinstance(dst, Ssh):
            cmds = [dst.argv(f"mkdir -p {qpath(dst_dir)}"),
                    RSYNC + ["-e", dst.ssh_cmd(), s, f"{dst.target}:{Ssh.rsync_path(dst_dir).rstrip('/')}/"]]
            if dst.dev.is_android:
                cmds.append(_android_finish(dst, final))
            return cmds, watch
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
    legs, nets = [], []
    net = lambda *eps: next((e.dev.name for e in eps if isinstance(e, Ssh)), None)
    if isinstance(src_ep, Local) or isinstance(dst_ep, Local):
        legs.append(_leg(src_ep, src_path, dst_ep, dst_dir))
        nets.append(net(src_ep, dst_ep))
    else:  # neither side is this machine: relay through here
        relay = str(STATE_DIR / "relay" / job_id)
        legs.append(_leg(src_ep, src_path, Local(), relay))
        legs.append(_leg(Local(), relay + "/" + os.path.basename(src_path.rstrip("/")), dst_ep, dst_dir))
        nets += [net(src_ep), net(dst_ep)]
    job = {
        "id": job_id, "status": "queued", "created": time.time(),
        "src": {"device": src_dev.name, "path": src_path, "via": src_ep.via},
        "dst": {"device": dst_dev.name, "dir": dst_dir, "via": dst_ep.via},
        "name": os.path.basename(src_path.rstrip("/")), "bytes_total": size, "is_dir": info["is_dir"],
        "legs": [{"cmds": c, "watch": w, "net": n} for (c, w), n in zip(legs, nets)], "leg": 0,
        "wake": sorted({n for n in nets if n and cfg.get(n).is_android}),
        "relay": str(STATE_DIR / "relay" / job_id) if len(legs) > 1 else None,
        "log": str(JOBS / f"{job_id}.log"),
        "cleanup": cleanup,
    }
    _save(job)
    p = subprocess.Popen([sys.executable, "-m", "ft", "_run", job_id], cwd=PKG_PARENT,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
    job["pid"] = p.pid
    _save_quiet(job_id, pid=p.pid)  # the runner may already have marked itself running
    return job


def _wake(cfg: Config, devices: list[str], on: bool) -> None:
    """Hold a Termux wake lock on Android devices for the length of the transfer, so the
    phone keeps sending while it is locked or in another app."""
    for name in devices:
        if not on and any(name in j.get("wake", []) for j in _running()):
            continue  # another transfer still needs it
        try:
            subprocess.run(Ssh(cfg.get(name)).argv("termux-wake-lock" if on else "termux-wake-unlock"),
                           stdin=subprocess.DEVNULL, capture_output=True, timeout=20)
        except (subprocess.TimeoutExpired, OSError, FtError):
            pass


def _running() -> list[dict]:
    out = []
    for p in JOBS.glob("*.json"):
        try:
            j = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        if j.get("status") == "running" and j.get("pid") != os.getpid() and _alive(j.get("pid")):
            out.append(j)
    return out


def _cancelled(job_id: str) -> bool:
    return load(job_id)["status"] == "cancelled"


def _wait_for(cfg: Config, job: dict, device: str, log) -> bool:
    """After a dropped connection: wait until the device answers again. False if we gave up
    or the transfer was cancelled."""
    dev = cfg.get(device)
    deadline = time.time() + RETRY_FOR
    job["attempts"] = job.get("attempts", 0) + 1
    _save_quiet(job["id"], waiting={"device": device, "since": time.time(), "attempt": job["attempts"]},
                attempts=job["attempts"])
    log.write(f"\n# connection to {device} lost; waiting for it to come back\n".encode())
    log.flush()
    while time.time() < deadline:
        if _cancelled(job["id"]):
            return False
        if reachable(dev):
            _save_quiet(job["id"], waiting=None)
            if dev.is_android:
                _wake(cfg, [device], True)  # Termux may have been restarted
            return True
        time.sleep(5)
    return False


def _run_legs(cfg: Config, job: dict) -> int:
    rc = 0
    with open(job["log"], "ab") as log:
        for i, leg in enumerate(job["legs"]):
            _save_quiet(job["id"], leg=i)
            for cmd in leg["cmds"]:
                while True:
                    log.write(f"\n$ {shlex.join(cmd)}\n".encode())
                    log.flush()
                    rc = subprocess.call(cmd, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
                    if rc == 0 or rc not in NET_ERRORS or not leg.get("net") or _cancelled(job["id"]):
                        break
                    if not _wait_for(cfg, job, leg["net"], log):
                        break  # gave up; rsync kept the partial file for a later resume
                if rc:
                    return rc
    return rc


def run(job_id: str) -> None:
    """Executed in the detached child."""
    cfg = Config()
    job = load(job_id)
    _save_quiet(job_id, status="running", started=time.time(), pid=os.getpid())

    def on_term(*_):  # ft cancel: stop, but still tidy up and release the wake lock
        raise SystemExit(143)
    signal.signal(signal.SIGTERM, on_term)
    try:
        _wake(cfg, job.get("wake", []), True)
        rc = _run_legs(cfg, job)
    except SystemExit:
        rc = 143
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    job = load(job_id)
    job.pop("waiting", None)
    if job["status"] != "cancelled":
        job["status"] = "done" if rc == 0 else "failed"
        if rc:
            job["error"] = _tail(job["log"])
    job["ended"] = time.time()
    if job.get("relay") and job["status"] in ("done", "cancelled"):
        subprocess.call(["rm", "-rf", job["relay"]])
    if job.get("cleanup") and job["status"] == "done":
        subprocess.call(["rm", "-rf", job["cleanup"]])
    _save(job)
    _wake(cfg, job.get("wake", []), False)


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
    if job["status"] == "running" and job.get("waiting"):  # don't probe a device that's away
        done = job.get("last_done")
    elif job["status"] == "running":
        w = job["legs"][job["leg"]]["watch"]
        ep = _ep_from(cfg, w["ep"])
        try:  # a sleeping phone would make each probe hang for the full ssh timeout
            sizes = [size_of(ep, p) for p in w["paths"]] if not isinstance(ep, Ssh) or reachable(ep.dev) else []
        except FtError:
            sizes = []
        done = max((s for s in sizes if s is not None), default=job.get("last_done") or 0)
        if done and done != job.get("last_done"):
            job["last_done"] = done
            _save_quiet(job_id, last_done=done)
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
        out["copied_bytes"], out["total_bytes"] = done, job["bytes_total"]
        t0 = job.get("started") or job["created"]
        el = (job.get("ended") or time.time()) - t0
        if el > 1 and done:
            rate = done / el
            out["speed"] = human(int(rate)) + "/s"
            if job["status"] == "running" and len(job["legs"]) == 1:
                out["eta_s"] = int((job["bytes_total"] - done) / rate)
    if job.get("waiting"):
        w = job["waiting"]
        out["waiting"] = f"reconnecting to {w['device']} ({int(time.time() - w['since'])}s)"
        out.pop("eta_s", None); out.pop("speed", None)
    if job.get("error"):
        out["error"] = job["error"]
    return out


def _save_quiet(job_id: str, **fields) -> None:
    """Merge fields into the job file without clobbering the runner's own updates."""
    try:
        j = load(job_id)
        j.update(fields)
        _save(j)
    except (FtError, OSError, ValueError):
        pass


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
