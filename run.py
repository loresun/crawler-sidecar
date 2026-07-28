"""启动器 —— 先清端口再起 uvicorn（对齐 f2-sidecar / 8305 的 run.py）。"""
from __future__ import annotations

import os
import signal
import subprocess

import uvicorn

from app.config import get_settings


def kill_process_on_port(port: int) -> None:
    try:
        out = subprocess.run(["lsof", "-ti", f"tcp:{port}"],
                             capture_output=True, text=True, check=False)
        for pid in out.stdout.split():
            try:
                os.kill(int(pid), signal.SIGTERM)
            except (ProcessLookupError, ValueError):
                pass
    except FileNotFoundError:
        pass


if __name__ == "__main__":
    s = get_settings()
    kill_process_on_port(s.port)
    uvicorn.run("app.main:app", host=s.host, port=s.port,
                reload=s.reload, log_config=None)
