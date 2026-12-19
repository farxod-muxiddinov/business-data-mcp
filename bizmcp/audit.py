"""Append-only JSONL audit log: who called which tool, with what, and what happened."""
from __future__ import annotations

import json
import re
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+")
# International (+...) numbers, or the 3-3-4 North American shape. ISO dates (4-2-2) don't match.
_PHONE = re.compile(r"\+\d[\d\s().-]{8,}\d|\(?\b\d{3}\)?[\s.-]\d{3}[\s.-]\d{4}\b")


def redact(value: Any) -> Any:
    """Scrub emails and phone numbers from anything we are about to write to the log."""
    if isinstance(value, str):
        return _PHONE.sub("[phone]", _EMAIL.sub("[email]", value))[:500]
    if isinstance(value, dict):
        return {k: redact(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(v) for v in value]
    return value


class AuditLog:
    def __init__(self, path: str | Path | None, clock: Callable[[], datetime] | None = None):
        self.path = Path(path) if path else None
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.entries: list[dict] = []  # kept in memory too (tests, demo recorder)

    def write(self, **entry: Any) -> dict:
        entry = {"ts": self.clock().isoformat(timespec="seconds"), **redact(entry)}
        self.entries.append(entry)
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return entry
