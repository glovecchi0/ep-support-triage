"""Timestamp parsing for node logs.

journald exports ("Mar 03 05:40:58.441993 host unit[pid]: msg") and klog
("E0610 17:25:49.229710 3531 file.go:104] msg") carry no year. We infer it by
walking the file backwards from the bundle creation date: the last line belongs
to the bundle's year (or the year before if its month is later), and the year
decreases each time the month jumps forward while going back in time.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

MONTHS = {m: i for i, m in enumerate(
    ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"], 1)}

JOURNAL_RE = re.compile(r"^(?P<mon>[A-Z][a-z]{2}) (?P<day>\d{2}) (?P<time>\d{2}:\d{2}:\d{2})(?:\.\d+)? (?P<rest>.*)$")
KLOG_RE = re.compile(r"^(?P<lvl>[IWEF])(?P<mm>\d{2})(?P<dd>\d{2}) (?P<time>\d{2}:\d{2}:\d{2})(?:\.\d+)?\s+\d+ (?P<rest>.*)$")
ISO_RE = re.compile(r"(?P<iso>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.\d+)?(?P<tz>Z|[+-]\d{2}:?\d{2})?")


@dataclass
class LogLine:
    text: str
    lineno: int
    year_inferred: bool = False
    # Either an already parsed timestamp or (year, month, day, "hh:mm:ss") to build lazily.
    _ts: datetime | None = None
    _parts: tuple[int, int, int, str] | None = None

    @property
    def ts(self) -> datetime | None:
        if self._ts is None and self._parts:
            y, mo, d, hms = self._parts
            try:
                h, mi, se = (int(x) for x in hms.split(":"))
                self._ts = datetime(y, mo, d, h, mi, se, tzinfo=timezone.utc)
            except ValueError:  # Feb 29 on a wrong year
                self._parts = None
        return self._ts


def _parse_prefix(line: str) -> tuple[int, int, str, str] | None:
    """Return (month, day, hh:mm:ss, rest) for journal or klog lines."""
    m = JOURNAL_RE.match(line)
    if m and m.group("mon") in MONTHS:
        return MONTHS[m.group("mon")], int(m.group("day")), m.group("time"), m.group("rest")
    m = KLOG_RE.match(line)
    if m:
        return int(m.group("mm")), int(m.group("dd")), m.group("time"), m.group("rest")
    return None


def _cheap_month(line: str) -> int | None:
    """Month of a journal/klog line without regex (fast path for lines we skip)."""
    m = MONTHS.get(line[:3])
    if m and line[3:4] == " ":
        return m
    if line[:1] in "IWEF" and line[1:5].isdigit() and line[5:6] == " ":
        mm = int(line[1:3])
        return mm if 1 <= mm <= 12 else None
    return None


def iter_lines(path: Path, anchor: datetime, wanted: set[int] | None = None,
               max_bytes: int = 300 * 1024 * 1024) -> Iterator[LogLine]:
    """Yield lines (only `wanted` line numbers if given) with best-effort UTC timestamps.

    The year is inferred walking backwards from `anchor` (bundle creation time);
    every line is looked at for month changes, but only wanted lines are parsed.
    """
    if path.stat().st_size > max_bytes:
        return
    with open(path, "r", errors="replace") as fh:
        lines = fh.read().splitlines()

    year = anchor.year
    prev_month: int | None = None
    out: list[LogLine] = []
    for idx in range(len(lines) - 1, -1, -1):
        line = lines[idx]
        lineno = idx + 1
        if wanted is not None and lineno not in wanted:
            month = _cheap_month(line)
            if month is None:
                if line[:2] in ("19", "20") and line[4:5] == "-" and line[10:11] == "T":
                    try:
                        year, prev_month = int(line[:4]), int(line[5:7])
                    except ValueError:
                        pass
                continue
            if prev_month is None:
                if month > anchor.month:
                    year -= 1
            elif month > prev_month:
                year -= 1
            prev_month = month
            continue

        pre = _parse_prefix(line)
        iso_m = ISO_RE.search(line[:200])
        if not pre:
            # Pod logs usually start with an RFC3339 timestamp.
            ts = None
            if iso_m and iso_m.start() < 5:
                try:
                    ts = datetime.fromisoformat(iso_m.group("iso")).replace(tzinfo=timezone.utc)
                    year, prev_month = ts.year, ts.month
                except ValueError:
                    ts = None
            out.append(LogLine(line, lineno, _ts=ts))
            continue
        month, day, hms, _ = pre
        # An embedded full date (e.g. rke2 time="2025-11-05T...") fixes the year exactly.
        if iso_m and iso_m.group("iso")[5:7] == f"{month:02d}":
            year, prev_month = int(iso_m.group("iso")[:4]), month
        elif prev_month is None:
            if month > anchor.month:
                year -= 1
        elif month > prev_month:
            year -= 1
        prev_month = month
        out.append(LogLine(line, lineno, year_inferred=True, _parts=(year, month, day, hms)))
    out.reverse()
    yield from out


def parse_k8s_time(value: object) -> datetime | None:
    if not value or not isinstance(value, str) or value == "null":
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None


def iso(ts: datetime | None) -> str:
    return ts.strftime("%Y-%m-%dT%H:%M:%SZ") if ts else ""
