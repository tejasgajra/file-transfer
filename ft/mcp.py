"""Minimal MCP server over stdio (JSON-RPC 2.0, newline-delimited). No dependencies."""
from __future__ import annotations

import json
import sys
import time
import traceback

from . import jobs, ops
from .config import KINDS, Config, FtError

VIA = {"type": "string", "enum": ["auto", "usb", "net"],
       "description": "auto (default): USB cable if the Android device is plugged in, else Tailscale. "
                      "usb: require the cable. net: force Tailscale."}

TOOLS = [
    {
        "name": "list_devices",
        "description": "List the user's devices (phone, tab, laptops), which one is this machine, "
                       "and whether each is reachable right now over USB and/or Tailscale. "
                       "Call this first if unsure what a device is called.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "find_files",
        "description": "Search a device for files by name words (any order, case-insensitive; "
                       "'interstellar 2014' matches 'Interstellar.2014.1080p.mkv') and/or by kind. "
                       "Newest first. Use this to get the exact path before transfer.",
        "inputSchema": {"type": "object", "properties": {
            "device": {"type": "string", "description": "Device name or alias, e.g. phone, tab, this"},
            "query": {"type": "string", "description": "Words in the file name; may be empty if kind is given"},
            "kind": {"type": "string", "description": f"Optional: {', '.join(KINDS)} or a bare extension"},
            "path": {"type": "string", "description": "Optional folder to search instead of the device's roots"},
            "limit": {"type": "integer", "default": 25},
            "via": VIA,
        }, "required": ["device"]},
    },
    {
        "name": "list_dir",
        "description": "List a folder on a device (folders first). Default: the device's main storage/home.",
        "inputSchema": {"type": "object", "properties": {
            "device": {"type": "string"}, "path": {"type": "string"}, "via": VIA,
        }, "required": ["device"]},
    },
    {
        "name": "transfer",
        "description": "Copy a file or folder from one device to another. Runs in the background and "
                       "survives this session; returns a job id. Waits up to wait_seconds and returns "
                       "final status if it finished by then, otherwise progress - then poll "
                       "transfer_status. Over Tailscale, re-running an interrupted transfer resumes it. "
                       "Destination defaults to the target device's Downloads folder.",
        "inputSchema": {"type": "object", "properties": {
            "from_device": {"type": "string"},
            "path": {"type": "string", "description": "Exact path on the source device (from find_files)"},
            "to_device": {"type": "string", "description": "Use 'this' for the machine you are running on"},
            "dest_dir": {"type": "string", "description": "Optional destination folder, e.g. ~/Videos. A device's extra drive can be named directly: 'hdd' or 'hdd/movies' (see list_devices drives)"},
            "via": VIA,
            "wait_seconds": {"type": "integer", "default": 15},
        }, "required": ["from_device", "path", "to_device"]},
    },
    {
        "name": "transfer_status",
        "description": "Progress/result of a transfer job, or the 10 most recent jobs if job_id is omitted.",
        "inputSchema": {"type": "object", "properties": {"job_id": {"type": "string"}}},
    },
    {
        "name": "cancel_transfer",
        "description": "Stop a running transfer.",
        "inputSchema": {"type": "object", "properties": {"job_id": {"type": "string"}}, "required": ["job_id"]},
    },
]


def call(name: str, a: dict):
    cfg = Config()
    via = a.get("via")
    if name == "list_devices":
        return {"this_device": cfg.self_name, "devices": ops.device_status(cfg)}
    if name == "find_files":
        return ops.find_files(cfg, a["device"], a.get("query", ""), a.get("kind"),
                              int(a.get("limit", 25)), via, a.get("path"))
    if name == "list_dir":
        return ops.list_dir(cfg, a["device"], a.get("path"), via)
    if name == "transfer":
        job = jobs.start(cfg, a["from_device"], a["path"], a["to_device"], a.get("dest_dir"), via)
        deadline = time.time() + min(int(a.get("wait_seconds", 15)), 50)
        st = jobs.status(cfg, job["id"])
        while st["status"] in ("queued", "running") and time.time() < deadline:
            time.sleep(1)
            st = jobs.status(cfg, job["id"])
        return st
    if name == "transfer_status":
        return jobs.status(cfg, a["job_id"]) if a.get("job_id") else jobs.recent(cfg)
    if name == "cancel_transfer":
        return jobs.cancel(a["job_id"])
    raise FtError(f"Unknown tool {name}")


def _reply(id_, result=None, error=None):
    msg = {"jsonrpc": "2.0", "id": id_}
    if error:
        msg["error"] = error
    else:
        msg["result"] = result
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()


def serve() -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except ValueError:
            _reply(None, error={"code": -32700, "message": "parse error"})
            continue
        method, id_, params = req.get("method"), req.get("id"), req.get("params") or {}
        if id_ is None:  # notification
            continue
        if method == "initialize":
            _reply(id_, {
                "protocolVersion": params.get("protocolVersion", "2025-06-18"),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "ft", "version": "0.1.0"},
                "instructions": "Move files between the user's Android phone/tab and Linux laptops. "
                                "Typical flow: find_files on the source device -> transfer the chosen "
                                "path -> transfer_status until done. 'this' means the current machine.",
            })
        elif method == "ping":
            _reply(id_, {})
        elif method == "tools/list":
            _reply(id_, {"tools": TOOLS})
        elif method == "tools/call":
            try:
                res = call(params.get("name"), params.get("arguments") or {})
                _reply(id_, {"content": [{"type": "text", "text": json.dumps(res, indent=1)}]})
            except FtError as e:
                _reply(id_, {"content": [{"type": "text", "text": f"Error: {e}"}], "isError": True})
            except Exception as e:  # noqa: BLE001
                _reply(id_, {"content": [{"type": "text", "text": f"Error: {e}\n{traceback.format_exc()[-800:]}"}],
                             "isError": True})
        else:
            _reply(id_, error={"code": -32601, "message": f"method not found: {method}"})
