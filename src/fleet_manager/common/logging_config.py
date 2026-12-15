"""Structured JSONL logging configuration for Ollama Herd.

Outputs structured JSON log lines to ~/.fleet-manager/logs/ with daily rotation,
while keeping the pretty console output via Rich.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
from datetime import UTC, datetime
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path

from uvicorn.config import LOGGING_CONFIG

try:
    import fcntl
except ImportError:  # Windows: nothing there starts herd with a log file in logs/
    fcntl = None

logger = logging.getLogger(__name__)

# A plain output log (launchd's .out/.err, mlx_lm.server's) is cut back once it
# passes this, keeping this much of the newest output in ``<name>.1``.
OUTPUT_LOG_MAX_BYTES = 50 * 1024 * 1024


# uvicorn's default config gives its loggers their own stderr handler and stops
# there, so an uncaught exception in a route (a 500) never reached the JSONL log.
# Its own messages go to the root logger instead; the per-request access log
# keeps its stdout handler, out of the JSONL.  Pass this to every uvicorn server:
# uvicorn applies a log config when it starts, undoing any handler added earlier.
UVICORN_LOG_CONFIG: dict = {
    **LOGGING_CONFIG,
    "loggers": {
        **LOGGING_CONFIG["loggers"],
        "uvicorn": {"handlers": [], "level": "INFO", "propagate": True},
    },
}


class JSONLFormatter(logging.Formatter):
    """Formats log records as single-line JSON objects."""

    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "ts": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        if record.exc_info and record.exc_info[0]:
            entry["exception"] = self.formatException(record.exc_info)
        # Include extra fields if set (e.g., request_id, node_id)
        for key in ("request_id", "node_id", "model", "queue_key"):
            val = getattr(record, key, None)
            if val is not None:
                entry[key] = val
        return json.dumps(entry, default=str)


def _cap_output_log(path: Path) -> None:
    """Move the newest part of an oversized log to ``<name>.1`` and empty it.

    Emptied in place, not renamed: the writer holds the file open (launchd
    opened it, or it belongs to a child process) and would follow a rename.
    Safe only when the writer appends.  Lines written during the copy are lost.
    """
    size = path.stat().st_size
    if size <= OUTPUT_LOG_MAX_BYTES:
        return
    with open(path, "rb") as src, open(f"{path}.1", "wb") as dst:
        src.seek(size - OUTPUT_LOG_MAX_BYTES)
        src.readline()  # start on a whole line
        shutil.copyfileobj(src, dst, 1024 * 1024)
    os.truncate(path, 0)


def _cap_output_logs(log_dir: Path, log_name: str) -> None:
    """Cap this process's redirected stdout/stderr, and the node's MLX logs.

    Only files in ``log_dir`` are touched, so output someone redirected
    elsewhere stays theirs.
    """
    if fcntl is None:
        return
    own = []
    for fd in (1, 2):
        try:
            if fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_APPEND:
                own.append(os.fstat(fd))
        except OSError:  # closed
            continue
    for path in log_dir.iterdir():
        try:
            # MlxSupervisor opens these in append mode and never reopens them.
            is_mlx = log_name == "herd-node" and path.match("mlx-server*.log")
            if is_mlx or any(os.path.samestat(path.stat(), st) for st in own):
                _cap_output_log(path)
        except OSError as exc:
            logger.warning(f"Could not cap {path}: {exc}")


class _DailyLogHandler(TimedRotatingFileHandler):
    """The JSONL log's daily rotation, which also caps the plain output logs."""

    def __init__(self, log_dir: Path, log_name: str):
        super().__init__(
            str(log_dir / f"{log_name}.jsonl"),
            when="midnight",
            interval=1,
            backupCount=30,
            utc=True,
        )
        self._log_dir = log_dir
        self._log_name = log_name

    def doRollover(self) -> None:
        super().doRollover()
        _cap_output_logs(self._log_dir, self._log_name)


def configure_console_logging(level: str) -> None:
    """Plain one-line console logging for ``herd`` and ``herd-node``.

    Not Rich's handler: it lays out a table for every record, and with a few
    INFO lines per request that was most of the router's CPU (3.5 of 4.7 ms per
    request on an M-series Mac; on slower server cores it capped the router
    near 80 requests/s, fleet benchmark 2026-11-20).  The JSONL file log
    (``setup_logging``) is unchanged.
    """
    handler = logging.StreamHandler()
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s", "%H:%M:%S")
    )
    logging.basicConfig(level=getattr(logging, level.upper(), logging.INFO), handlers=[handler])


def setup_logging(
    data_dir: str = "~/.fleet-manager",
    log_level: str | None = None,
    console_level: str | None = None,
    log_name: str = "herd",
):
    """Configure root logger with JSONL file handler + console handler.

    Args:
        data_dir: Base directory for logs (logs/ subdirectory is created).
        log_level: Level for JSONL file output (default: DEBUG).
        console_level: Level for console output (default: INFO).
        log_name: Base filename (without extension).  Router uses ``"herd"``
            and node uses ``"herd-node"`` so each process owns its rotation.
            When both processes shared ``herd.jsonl`` (pre-2026-05-15), the
            two ``TimedRotatingFileHandler`` instances raced at UTC midnight:
            one would rename ``herd.jsonl`` → ``herd.jsonl.YYYY-MM-DD`` and
            the other would keep writing to the renamed file via its still-
            open file descriptor, so one day's file kept growing for days
            (observed: 131 MB on a day where peers were 6 MB).  Splitting
            the files eliminates the cross-process rotation race entirely.
    """
    log_dir = Path(data_dir).expanduser() / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)

    file_lvl_name = (log_level or os.getenv("FLEET_LOG_LEVEL", "DEBUG")).upper()
    con_lvl_name = (console_level or os.getenv("FLEET_CONSOLE_LOG_LEVEL", "INFO")).upper()
    file_level = getattr(logging, file_lvl_name)
    con_level = getattr(logging, con_lvl_name)

    root = logging.getLogger()
    # Don't add duplicate handlers if called more than once
    if any(isinstance(h, TimedRotatingFileHandler) for h in root.handlers):
        return

    root.setLevel(min(file_level, con_level))

    # --- JSONL file handler (daily rotation, keep 30 days) ---
    log_file = log_dir / f"{log_name}.jsonl"
    file_handler = _DailyLogHandler(log_dir, log_name)
    file_handler.suffix = "%Y-%m-%d"
    file_handler.setLevel(file_level)
    file_handler.setFormatter(JSONLFormatter())
    root.addHandler(file_handler)
    _cap_output_logs(log_dir, log_name)

    # Console handler is typically set up by Rich/uvicorn already,
    # so we just ensure the level is correct
    for handler in root.handlers:
        if isinstance(handler, logging.StreamHandler) and not isinstance(
            handler, TimedRotatingFileHandler
        ):
            handler.setLevel(con_level)

    # Silence noisy third-party loggers that flood the JSONL file.
    # httpcore + aiosqlite account for ~83% of all log lines at DEBUG level.
    for noisy_logger in ("httpcore", "aiosqlite", "httpx", "hpack"):
        logging.getLogger(noisy_logger).setLevel(logging.WARNING)

    logging.getLogger(__name__).debug(
        f"JSONL logging configured: {log_file} (level={logging.getLevelName(file_level)}, "
        f"rotation=daily, retention=30d)"
    )
