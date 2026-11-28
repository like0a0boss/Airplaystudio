"""Centralized rotating file + in-memory ring logger for AirPlay Studio Pro."""

from __future__ import annotations

import collections
import logging
import os
import sys
import threading
from logging.handlers import RotatingFileHandler
from typing import Any, Deque, Dict, List

if getattr(sys, "frozen", False):
    _ROOT_DIR = os.path.dirname(sys.executable)
else:
    _ROOT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_LOG_DIR = os.path.join(_ROOT_DIR, "data", "logs")
os.makedirs(_LOG_DIR, exist_ok=True)
LOG_FILE_PATH = os.path.join(_LOG_DIR, "airplay_studio.log")

_RING_LOCK = threading.Lock()
_LOG_RING: Deque[Dict[str, Any]] = collections.deque(maxlen=400)
_INITIALIZED = False


class _RingBufferHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
            entry = {
                "ts": self.formatter.formatTime(record, "%H:%M:%S") if self.formatter else "",
                "level": record.levelname,
                "logger": record.name,
                "message": msg,
            }
            with _RING_LOCK:
                _LOG_RING.append(entry)
        except Exception:
            pass


def setup_logging() -> None:
    global _INITIALIZED
    if _INITIALIZED:
        return
    _INITIALIZED = True

    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s", "%H:%M:%S")
    ring_fmt = logging.Formatter("%(message)s", "%H:%M:%S")

    file_handler = RotatingFileHandler(
        LOG_FILE_PATH, maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8"
    )
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(fmt)

    ring_handler = _RingBufferHandler()
    ring_handler.setLevel(logging.INFO)
    ring_handler.setFormatter(ring_fmt)

    console_handler = logging.StreamHandler()
    console_handler.setLevel(logging.INFO)
    console_handler.setFormatter(fmt)

    # Capture AirPlayStudio + pyatv + aiohttp logs into file & ring buffer
    for name in ("AirPlayStudio", "pyatv"):
        lg = logging.getLogger(name)
        lg.setLevel(logging.DEBUG if name == "AirPlayStudio" else logging.INFO)
        lg.propagate = False
        lg.addHandler(file_handler)
        lg.addHandler(ring_handler)
        if name == "AirPlayStudio":
            lg.addHandler(console_handler)


def get_app_logger(subname: str) -> logging.Logger:
    setup_logging()
    return logging.getLogger(f"AirPlayStudio.{subname}")


def get_recent_logs(limit: int = 200) -> List[Dict[str, Any]]:
    with _RING_LOCK:
        items = list(_LOG_RING)
    return items[-limit:]


def clear_recent_logs() -> None:
    with _RING_LOCK:
        _LOG_RING.clear()
