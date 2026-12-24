"""Drop-files web page: `ft web`. Upload from any browser on the tailnet, pick a device,
and the file lands in that device's Downloads (or a folder you type).

Listens only on localhost and this machine's Tailscale IP, never the LAN. There are no
accounts: anything on your tailnet can use it. Cross-site requests are refused: the API
needs a custom header (which forces a CORS preflight we never approve) and a known Host.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from . import jobs, ops
from .config import STATE_DIR, Config, FtError

PAGE = (Path(__file__).parent / "web.html").read_text()
UPLOADS = STATE_DIR / "uploads"
CHUNK = 1024 * 1024


class Server6(ThreadingHTTPServer):
    address_family = socket.AF_INET6


def tailscale_self() -> tuple[list[str], str | None]:
    """(Tailscale IPs [v4, v6], MagicDNS name) of this machine, if Tailscale is running."""
    try:
        out = subprocess.run(["tailscale", "status", "--json"], capture_output=True, text=True, timeout=5).stdout
        me = json.loads(out)["Self"]
        return list(me.get("TailscaleIPs", [])), (me.get("DNSName") or "").rstrip(".") or None
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired):
        return [], None


def safe_name(name: str) -> str:
    name = os.path.basename(name.replace("\\", "/")).strip()
    name = re.sub(r"[\x00-\x1f/]", "_", name)
    if name in ("", ".", ".."):
        raise FtError("bad file name")
    return name[:240]


def unique_path(folder: Path, name: str) -> Path:
    p = folder / name
    stem, ext = os.path.splitext(name)
    i = 1
    while p.exists():
        p = folder / f"{stem} ({i}){ext}"
        i += 1
    return p


class Handler(BaseHTTPRequestHandler):
    server_version = "ft-web"
    allowed_hosts: set[str] = set()

    def log_message(self, fmt, *args):  # quieter: one line per upload instead of every poll
        pass

    # ---- helpers ----
    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").lower()
        host = host.rsplit(":", 1)[0] if not host.startswith("[") else host.split("]")[0] + "]"
        return host in self.allowed_hosts

    def _api_ok(self) -> bool:
        if not self._host_ok():
            self._json({"error": "unknown host"}, 403)
            return False
        if self.command == "POST" and self.headers.get("X-FT") != "1":
            self._json({"error": "missing X-FT header"}, 403)
            return False
        return True

    # ---- routes ----
    def do_GET(self):
        url = urlparse(self.path)
        if not self._host_ok():
            return self._json({"error": "unknown host"}, 403)
        if url.path == "/":
            body = PAGE.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        elif url.path == "/api/devices":
            cfg = Config()
            self._json({"this": cfg.self_name, "devices": ops.device_status(cfg)})
        elif url.path == "/api/jobs":
            cfg = Config()
            ids = [i for i in parse_qs(url.query).get("ids", [""])[0].split(",") if re.fullmatch(r"[\w-]+", i)]
            out = {}
            for i in ids:
                try:
                    out[i] = jobs.status(cfg, i)
                except FtError as e:
                    out[i] = {"status": "failed", "error": str(e)}
            self._json(out)
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        if urlparse(self.path).path != "/api/upload":
            return self._json({"error": "not found"}, 404)
        if not self._api_ok():
            return
        try:
            cfg = Config()
            name = safe_name(unquote(self.headers.get("X-FT-Name", "")))
            dev = cfg.get(unquote(self.headers.get("X-FT-Device", "")))
            dest = unquote(self.headers.get("X-FT-Dest", "")).strip() or None
            length = int(self.headers.get("Content-Length", "-1"))
            if length < 0:
                raise FtError("Content-Length required")
            local = dev.name == cfg.self_name
            if local:
                folder = Path(os.path.expanduser(dest or dev.inbox))
                folder.mkdir(parents=True, exist_ok=True)
                final = unique_path(folder, name)
                tmp = folder / f".{final.name}.ft-upload"
            else:
                stage = UPLOADS / secrets.token_hex(6)
                stage.mkdir(parents=True)
                final = stage / name
                tmp = stage / f".{name}.ft-upload"
            self._receive(tmp, length)
            tmp.replace(final)
            print(f"ft web: {name} ({ops.human(length)}) -> {dev.name}", flush=True)
            if local:
                return self._json({"status": "done", "saved": str(final), "device": dev.name})
            job = jobs.start(cfg, cfg.self_name, str(final), dev.name, dest, cleanup=str(final.parent))
            self._json({"status": "sending", "job": job["id"], "device": dev.name,
                        "dest": job["dst"]["dir"], "via": job["dst"]["via"]})
        except FtError as e:
            self._json({"error": str(e)}, 400)
        except (ConnectionError, OSError) as e:
            self._json({"error": f"upload failed: {e}"}, 500)

    def _receive(self, tmp: Path, length: int) -> None:
        left = length
        try:
            with open(tmp, "wb") as f:
                while left > 0:
                    chunk = self.rfile.read(min(CHUNK, left))
                    if not chunk:
                        raise ConnectionError("browser disconnected mid-upload")
                    f.write(chunk)
                    left -= len(chunk)
        except BaseException:
            tmp.unlink(missing_ok=True)
            if tmp.parent.parent == UPLOADS:
                shutil.rmtree(tmp.parent, ignore_errors=True)
            raise


def serve(port: int = 8484, extra_hosts: list[str] | None = None) -> None:
    cfg = Config()
    ts_ips, ts_dns = tailscale_self()
    me = cfg.devices.get(cfg.self_name) if cfg.self_name else None
    hosts = {"localhost", "127.0.0.1", socket.gethostname().lower()}
    for h in (*ts_ips, *(f"[{a}]" for a in ts_ips if ":" in a), ts_dns, ts_dns.split(".")[0] if ts_dns else None, me.host if me else None, *(extra_hosts or [])):
        if h:
            hosts.add(h.lower())
    Handler.allowed_hosts = hosts

    if not ts_ips and os.environ.get("FT_WEB_REQUIRE_TAILSCALE"):
        raise FtError("Tailscale is not up yet")
    binds = ["127.0.0.1"] + ts_ips
    servers = []
    for addr in binds:
        try:
            servers.append((Server6 if ":" in addr else ThreadingHTTPServer)((addr, port), Handler))
        except OSError as e:
            for srv in servers:
                srv.server_close()
            raise FtError(f"can't listen on {addr}:{port}: {e.strerror} (try --port)")
    name = (ts_dns or "").split(".")[0] or (me.host if me else None)
    print(f"ft web on http://localhost:{port}" + (f"  and  http://{name}:{port} (tailnet)" if ts_ips else
          "  (Tailscale not running: local only)"), flush=True)
    for s in servers[1:]:
        threading.Thread(target=s.serve_forever, daemon=True).start()
    try:
        servers[0].serve_forever()
    except KeyboardInterrupt:
        pass
