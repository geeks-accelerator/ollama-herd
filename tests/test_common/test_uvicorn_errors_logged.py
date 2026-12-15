"""A 500 from an uncaught exception must be findable in the JSONL log."""

from __future__ import annotations

import json
import subprocess
import sys

CHILD = """
import asyncio, socket, sys
import httpx, uvicorn
from fastapi import FastAPI
from fleet_manager.common.logging_config import (
    UVICORN_LOG_CONFIG, configure_console_logging, setup_logging)

configure_console_logging("info")
setup_logging(data_dir=sys.argv[1], log_name="herd-node")  # before uvicorn, as the node does
app = FastAPI()

@app.get("/boom")
async def boom():
    raise RuntimeError("kaboom")

async def main():
    sock = socket.socket(); sock.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(app, log_config=UVICORN_LOG_CONFIG))
    task = asyncio.create_task(server.serve(sockets=[sock]))
    while not server.started:
        await asyncio.sleep(0.01)
    async with httpx.AsyncClient() as c:
        r = await c.get(f"http://127.0.0.1:{sock.getsockname()[1]}/boom")
    assert r.status_code == 500
    server.should_exit = True
    await task

asyncio.run(main())
"""


def test_uncaught_exception_reaches_the_jsonl_once(tmp_path):
    proc = subprocess.run(
        [sys.executable, "-c", CHILD, str(tmp_path)], capture_output=True, text=True, check=True
    )
    lines = (tmp_path / "logs" / "herd-node.jsonl").read_text().splitlines()
    entries = [json.loads(line) for line in lines]
    errors = [e for e in entries if e["level"] == "ERROR"]
    assert len(errors) == 1
    assert "kaboom" in errors[0]["exception"]
    # Still on the console, once; the access line stays on stdout, out of the JSONL.
    assert proc.stderr.count("Exception in ASGI application") == 1
    assert "GET /boom" in proc.stdout
    assert not any("GET /boom" in e["msg"] for e in entries)
