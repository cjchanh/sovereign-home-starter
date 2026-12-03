#!/usr/bin/env python3
"""Wire 2: Single shared 3-nudges/day budget ledger across ALL home channels.

Counts every proactive daily interruption in ONE place so `digest` (daily-digest-service /
08:00 summary), `sonos`, `govee`, and `watch` share the exact same hard daily
cap (`MAX_DAILY_NUDGES = 3`, strictly within Buddy OS's `MAX_DAILY_PROMPTS = 4`).

Also writes a single deterministic JSON summary feed for `daily-digest-service` so home
health merges into Owner's existing morning brief instead of firing a competing
08:00 digest.
"""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import tempfile
import threading
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

MAX_DAILY_NUDGES = 3
ALLOWED_CHANNELS = frozenset({"digest", "sonos", "govee", "watch"})
ALLOWED_PRIVACY_CLASSES = frozenset(
    {"internal", "private", "restricted", "food_media", "clinical_phi"}
)


@dataclass(frozen=True)
class BudgetDecision:
    allowed: bool
    day_key: str
    channel: str
    nudge_id: str
    used_today: int
    remaining: int
    daily_cap: int
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _assert_safe_output_path(path: Path) -> Path:
    """Reject symlinks at target or user-owned parent directories (L4-safe)."""
    if not path.name or path.name in (".", ".."):
        raise ValueError(f"invalid_output_filename:{path}")
    abs_parent = Path(os.path.abspath(os.fspath(path.parent)))
    cur = Path(abs_parent.anchor)
    for part in abs_parent.parts[1:]:
        cur = cur / part
        try:
            pst = os.lstat(os.fspath(cur))
        except FileNotFoundError:
            break
        if stat.S_ISLNK(pst.st_mode) and pst.st_uid != 0:
            raise ValueError(f"symlink_parent_refused:{cur}")
    real_parent = Path(os.path.realpath(os.fspath(abs_parent)))
    real_parent.mkdir(parents=True, exist_ok=True)
    target = real_parent / path.name
    if target.exists() or target.is_symlink():
        st = os.lstat(os.fspath(target))
        if stat.S_ISLNK(st.st_mode):
            raise ValueError(f"symlink_output_refused:{target}")
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"non_regular_output_refused:{target}")
    return target


def prepare_private_sqlite_path(db_path: Path) -> Path:
    """Validate parent chain and pre-create private 0600 SQLite file fail-closed."""
    safe_path = _assert_safe_output_path(db_path)
    raw_target = os.fspath(safe_path)
    try:
        st = os.lstat(raw_target)
    except FileNotFoundError:
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(raw_target, flags, 0o600)
            try:
                os.fchmod(fd, 0o600)
            finally:
                os.close(fd)
        except FileExistsError:
            st = os.lstat(raw_target)
        else:
            st = None
    if st is not None:
        if stat.S_ISLNK(st.st_mode):
            raise PermissionError(f"symlink_output_refused:{safe_path}")
        if not stat.S_ISREG(st.st_mode):
            raise PermissionError(f"non_regular_db_refused:{safe_path}")
        if st.st_mode & 0o022:
            raise PermissionError(f"insecure_db_permissions:{safe_path}")
    return safe_path


class NudgeBudgetLedger:
    """Single atomic SQLite counter shared by digest, Sonos, Govee, and Watch."""

    def __init__(
        self,
        db_path: Path | None = None,
        *,
        max_daily_nudges: int = MAX_DAILY_NUDGES,
        clock: Any = time.time,
    ) -> None:
        if max_daily_nudges < 1 or max_daily_nudges > MAX_DAILY_NUDGES:
            raise ValueError(f"max_daily_nudges must be between 1 and {MAX_DAILY_NUDGES}")
        self._cap = int(max_daily_nudges)
        self._clock = clock
        self._lock = threading.Lock()
        if db_path is not None:
            safe_path = prepare_private_sqlite_path(db_path)
            target = os.fspath(safe_path)
        else:
            safe_path = None
            target = ":memory:"
        self._conn = sqlite3.connect(target, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS nudge_spends ("
            "  nudge_id TEXT NOT NULL,"
            "  day_key TEXT NOT NULL,"
            "  channel TEXT NOT NULL,"
            "  privacy_class TEXT NOT NULL,"
            "  spent_at REAL NOT NULL,"
            "  PRIMARY KEY (day_key, nudge_id)"
            ")"
        )
        self._conn.commit()

    @property
    def daily_cap(self) -> int:
        return self._cap

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def resolve_day_key(self, day_key: str = "") -> str:
        if day_key:
            if not isinstance(day_key, str) or len(day_key) != 10:
                raise ValueError(f"invalid_day_key:{day_key!r}")
            try:
                datetime.strptime(day_key, "%Y-%m-%d")
            except ValueError as exc:
                raise ValueError(f"invalid_day_key:{day_key!r}") from exc
            return day_key
        return datetime.fromtimestamp(float(self._clock()), tz=timezone.utc).strftime("%Y-%m-%d")

    def count_used(self, day_key: str = "") -> int:
        dk = self.resolve_day_key(day_key)
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM nudge_spends WHERE day_key = ?", (dk,)
            ).fetchone()
            return int(row[0]) if row else 0

    def spend(
        self,
        *,
        channel: str,
        nudge_id: str,
        day_key: str = "",
        privacy_class: str = "internal",
    ) -> BudgetDecision:
        """Atomically spend 1 slot from today's single 3/day budget."""
        chan = channel.strip().lower()
        if chan not in ALLOWED_CHANNELS:
            raise ValueError(f"unknown_nudge_channel:{channel!r}")
        if privacy_class not in ALLOWED_PRIVACY_CLASSES:
            raise ValueError(f"unknown_privacy_class:{privacy_class!r}")
        if not nudge_id or not nudge_id.strip():
            raise ValueError("nudge_id_required")
        dk = self.resolve_day_key(day_key)

        with self._lock:
            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            try:
                existing = cur.execute(
                    "SELECT channel FROM nudge_spends WHERE day_key = ? AND nudge_id = ?",
                    (dk, nudge_id),
                ).fetchone()
                used = int(
                    cur.execute(
                        "SELECT COUNT(*) FROM nudge_spends WHERE day_key = ?", (dk,)
                    ).fetchone()[0]
                )
                if existing is not None:
                    self._conn.commit()
                    return BudgetDecision(
                        allowed=False,
                        day_key=dk,
                        channel=chan,
                        nudge_id=nudge_id,
                        used_today=used,
                        remaining=max(0, self._cap - used),
                        daily_cap=self._cap,
                        reason="duplicate_nudge_id",
                    )
                if used >= self._cap:
                    self._conn.commit()
                    return BudgetDecision(
                        allowed=False,
                        day_key=dk,
                        channel=chan,
                        nudge_id=nudge_id,
                        used_today=used,
                        remaining=0,
                        daily_cap=self._cap,
                        reason="daily_nudge_cap_reached",
                    )
                cur.execute(
                    "INSERT INTO nudge_spends (nudge_id, day_key, channel, privacy_class, spent_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (nudge_id, dk, chan, privacy_class, float(self._clock())),
                )
                used += 1
                self._conn.commit()
                return BudgetDecision(
                    allowed=True,
                    day_key=dk,
                    channel=chan,
                    nudge_id=nudge_id,
                    used_today=used,
                    remaining=max(0, self._cap - used),
                    daily_cap=self._cap,
                    reason="allowed",
                )
            except Exception:
                self._conn.rollback()
                raise

    def summary(self, day_key: str = "") -> dict[str, Any]:
        dk = self.resolve_day_key(day_key)
        with self._lock:
            rows = self._conn.execute(
                "SELECT channel, COUNT(*) FROM nudge_spends WHERE day_key = ? GROUP BY channel",
                (dk,),
            ).fetchall()
        by_channel = {ch: 0 for ch in sorted(ALLOWED_CHANNELS)}
        total = 0
        for ch, cnt in rows:
            by_channel[str(ch)] = int(cnt)
            total += int(cnt)
        return {
            "schema": "home.nudge_budget.v1",
            "day_key": dk,
            "daily_cap": self._cap,
            "used_today": total,
            "remaining": max(0, self._cap - total),
            "by_channel": by_channel,
        }


def write_day_atlas_home_digest(
    out_path: Path,
    *,
    day_key: str,
    house_mode: str,
    cameras_fps: dict[str, float],
    p2s_state: str,
    unavailable_entities: int,
    open_faults: list[str],
    budget_summary: dict[str, Any],
) -> Path:
    """Atomically write one metadata-only JSON home digest for daily-digest-service consumption."""
    safe_target = _assert_safe_output_path(out_path)
    payload = {
        "schema": "day_atlas.home_health.v1",
        "producer": "sovereign-home-starter",
        "day_key": day_key,
        "house_mode": house_mode,
        "cameras_fps": {str(k): float(v) for k, v in sorted(cameras_fps.items())},
        "p2s_state": str(p2s_state),
        "unavailable_entities": int(unavailable_entities),
        "open_fault_count": len(open_faults),
        "open_fault_codes": sorted(set(str(f) for f in open_faults)),
        "nudge_budget": budget_summary,
    }
    encoded = json.dumps(payload, indent=2, sort_keys=True, allow_nan=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(dir=os.fspath(safe_target.parent), prefix=".home_digest_")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fd = -1
            fh.write(encoded)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, safe_target)
    except Exception:
        if fd >= 0:
            os.close(fd)
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return safe_target
