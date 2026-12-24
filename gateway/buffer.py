"""Disk buffer between the DAS reader and the database.

Every new reading is appended to one small file per site (JSON lines) before the
database is touched. After the ingester has committed them, the file is emptied. If
the database is down, or the collector restarts in between, the readings wait in the
file and are saved on the next successful cycle.

    .runtime/buffer/<site_id>.jsonl

The file is normally empty. It only grows while the database is unavailable (about
1 MB per day for a 7-channel site) and is capped by age: readings older than
``max_days`` are dropped with a warning, so it can never fill the disk.

A value the DAS keeps showing (the same 1-minute value is read every poll) is added
once, not on every poll.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timedelta
from pathlib import Path

from gateway.contract import PERIOD_1MIN, Reading

log = logging.getLogger("buffer")


class ReadingBuffer:
    def __init__(self, path, max_days: float = 7.0):
        self.path = Path(path)
        self.max_age = timedelta(days=float(max_days))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._last: dict = {}      # reading key -> signature of the last reading added
        self._count = 0
        self._oldest = None        # start of the oldest reading in the file
        self.dropped = 0           # readings dropped for age since start (for the log / UI)
        for r in self._load():
            self._last[r.key()] = self._signature(r)
            self._count += 1
            self._oldest = r.start if self._oldest is None else min(self._oldest, r.start)

    @staticmethod
    def _signature(r: Reading) -> tuple:
        # A 1-minute value is identified by its minute; a 15-minute / hourly value can be
        # revised by the DAS within its period, so its value and flag count too.
        if r.period == PERIOD_1MIN:
            return (r.start,)
        return (r.start, r.value, r.flag)

    def _load(self) -> list:
        if not self.path.exists():
            return []
        out = []
        with self.path.open("r", encoding="utf-8") as f:
            for n, line in enumerate(f, start=1):
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(Reading.from_dict(json.loads(line)))
                except Exception as exc:     # a torn last line after a power cut
                    log.warning("buffer %s line %d unreadable, skipped: %s", self.path.name, n, exc)
        return out

    def __len__(self) -> int:
        return self._count

    def add(self, readings: list, now: datetime | None = None) -> int:
        """Append readings that are new. Returns how many were added."""
        new = []
        for r in readings:
            sig = self._signature(r)
            if self._last.get(r.key()) == sig:
                continue
            self._last[r.key()] = sig
            new.append(r)
        if new:
            with self.path.open("a", encoding="utf-8") as f:
                for r in new:
                    f.write(json.dumps(r.to_dict(), default=str) + "\n")
                f.flush()
                os.fsync(f.fileno())
            self._count += len(new)
            oldest = min(r.start for r in new)
            self._oldest = oldest if self._oldest is None else min(self._oldest, oldest)
        if now is not None:
            self._drop_old(now)
        return len(new)

    def pending(self) -> list:
        """Readings waiting for the database, oldest first (stable within a time)."""
        return sorted(self._load(), key=lambda r: r.start)

    def clear(self) -> None:
        """Empty the file after the database has committed everything in it."""
        with self.path.open("w", encoding="utf-8") as f:
            f.flush()
            os.fsync(f.fileno())
        self._count = 0
        self._oldest = None

    def _drop_old(self, now: datetime) -> None:
        if self._count == 0 or self._oldest is None or now - self._oldest <= self.max_age:
            return
        rows = self._load()
        keep = [r for r in rows if now - r.start <= self.max_age]
        if len(keep) == len(rows):
            return
        dropped = len(rows) - len(keep)
        self.dropped += dropped
        log.warning("buffer %s: dropped %d reading(s) older than %s (database unavailable too long)",
                    self.path.name, dropped, self.max_age)
        tmp = self.path.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as f:
            for r in keep:
                f.write(json.dumps(r.to_dict(), default=str) + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)
        self._count = len(keep)
        self._oldest = min((r.start for r in keep), default=None)


def buffer_path(buffer_dir, site_id: str, device: str | None = None) -> Path:
    """<site>.jsonl for a site with one DAS (the name it always had, so nothing waiting is
    lost); <site>__<device>.jsonl for each DAS of a site with several."""
    name = f"{site_id}__{device}" if device else site_id
    return Path(buffer_dir) / f"{name}.jsonl"


def buffer_size(buffer_dir, site_id: str, device: str | None = None) -> int:
    """Readings waiting in a buffer file (for the UI); 0 when there is none."""
    p = buffer_path(buffer_dir, site_id, device)
    if not p.exists():
        return 0
    with p.open("r", encoding="utf-8") as f:
        return sum(1 for line in f if line.strip())
