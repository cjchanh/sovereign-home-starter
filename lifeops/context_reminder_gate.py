#!/usr/bin/env python3
"""Buddy OS context-gated quick-reminder dispatcher with hard 3-nudges/day ceiling.

Holds non-urgent Watch/iOS quick captures until Home Assistant reports:
  1. `house_mode == "Home"` (never interrupts Sleep, Away, Guest, or Vacation),
  2. `mac_mic_active == False` (never interrupts calls or deep-work recordings),
  3. optional `required_room` matches current room (when specified), AND
  4. daily proactive nudges sent today < 3 (hard cap preventing ADHD alert fatigue).

Privacy contract:
- Validates every reminder's `privacy_class` against Buddy OS `PRIVACY_CLASSES`.
- Strips `title` from minimized outward projections for `restricted` or `clinical_phi`
  items (emits opaque `reminder_id` + generic `label` only).
- Persists pending queue and per-day nudge counts in SQLite (survives restarts).
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import threading
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_WIRES_DIR = Path(__file__).resolve().parent.parent / "wires"
if str(_WIRES_DIR) not in sys.path:
    sys.path.insert(0, str(_WIRES_DIR))

from nudge_budget import (  # noqa: E402
    ALLOWED_CHANNELS,
    MAX_DAILY_NUDGES,
    NudgeBudgetLedger,
    prepare_private_sqlite_path,
)

PRIVACY_CLASSES = frozenset(
    {"internal", "private", "restricted", "food_media", "clinical_phi"}
)
MINIMIZE_TITLE_CLASSES = frozenset({"restricted", "clinical_phi"})
MAX_DAILY_PROACTIVE_NUDGES = MAX_DAILY_NUDGES


@dataclass(frozen=True)
class ContextSnapshot:
    house_mode: str
    mac_mic_active: bool
    current_room: str = ""
    day_key: str = ""  # YYYY-MM-DD local date; defaults to UTC date if omitted


@dataclass(frozen=True)
class DeliveryResult:
    delivered: list[dict[str, Any]]
    held: list[dict[str, str]]
    nudges_used_today: int
    daily_cap: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class ContextReminderGate:
    """SQLite-backed context gate delegating daily counting to ONE NudgeBudgetLedger."""

    def __init__(
        self,
        db_path: Path | None = None,
        *,
        max_daily_nudges: int = MAX_DAILY_PROACTIVE_NUDGES,
        clock: Any = time.time,
        budget_ledger: NudgeBudgetLedger | None = None,
    ) -> None:
        if max_daily_nudges < 1 or max_daily_nudges > MAX_DAILY_PROACTIVE_NUDGES:
            raise ValueError(f"max_daily_nudges must be between 1 and {MAX_DAILY_PROACTIVE_NUDGES}")
        self._max_daily = int(max_daily_nudges)
        self._clock = clock
        self._lock = threading.Lock()
        self._owns_budget = budget_ledger is None
        if budget_ledger is not None:
            self._budget = budget_ledger
            self._max_daily = budget_ledger.daily_cap
        else:
            budget_db = None if db_path is None else db_path
            self._budget = NudgeBudgetLedger(
                budget_db, max_daily_nudges=self._max_daily, clock=clock
            )
        if db_path is not None:
            safe_db = prepare_private_sqlite_path(db_path)
            target = os.fspath(safe_db)
        else:
            target = ":memory:"
        self._conn = sqlite3.connect(target, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS reminders ("
            "  reminder_id TEXT PRIMARY KEY,"
            "  title TEXT NOT NULL,"
            "  label TEXT NOT NULL,"
            "  privacy_class TEXT NOT NULL,"
            "  required_room TEXT NOT NULL DEFAULT '',"
            "  channel TEXT NOT NULL DEFAULT 'watch',"
            "  status TEXT NOT NULL DEFAULT 'pending',"
            "  created_at REAL NOT NULL,"
            "  delivered_at REAL"
            ")"
        )
        # Migrate legacy reminder tables created before the shared-channel column.
        cols = {
            row[1]
            for row in self._conn.execute("PRAGMA table_info(reminders)").fetchall()
        }
        if "channel" not in cols:
            self._conn.execute(
                "ALTER TABLE reminders ADD COLUMN channel TEXT NOT NULL DEFAULT 'watch'"
            )
        self._conn.commit()

    @property
    def budget_ledger(self) -> NudgeBudgetLedger:
        return self._budget

    def close(self) -> None:
        with self._lock:
            self._conn.close()
        if self._owns_budget:
            self._budget.close()

    def _resolve_day_key(self, ctx: ContextSnapshot) -> str:
        return self._budget.resolve_day_key(ctx.day_key)

    def enqueue(
        self,
        *,
        reminder_id: str,
        title: str,
        label: str = "quick_reminder",
        privacy_class: str = "internal",
        required_room: str = "",
        channel: str = "watch",
    ) -> None:
        """Add a quick-captured reminder fail-closed on unknown privacy_class or channel."""
        if privacy_class not in PRIVACY_CLASSES:
            raise ValueError(f"unknown privacy_class: {privacy_class!r}")
        chan = channel.strip().lower()
        if chan not in ALLOWED_CHANNELS:
            raise ValueError(f"unknown nudge channel: {channel!r}")
        if not reminder_id or not title:
            raise ValueError("reminder_id and title are required")
        with self._lock:
            self._conn.execute(
                "INSERT INTO reminders "
                "(reminder_id, title, label, privacy_class, required_room, channel, status, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)",
                (
                    reminder_id,
                    title,
                    label,
                    privacy_class,
                    required_room.strip().lower(),
                    chan,
                    float(self._clock()),
                ),
            )
            self._conn.commit()

    def mark_done(self, reminder_id: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE reminders SET status = 'done' WHERE reminder_id = ?",
                (reminder_id,),
            )
            self._conn.commit()

    def evaluate_pending(self, ctx: ContextSnapshot) -> DeliveryResult:
        """Release eligible pending reminders subject to context and shared <=3/day cap."""
        day_key = self._resolve_day_key(ctx)
        current_room = ctx.current_room.strip().lower()
        delivered: list[dict[str, Any]] = []
        held: list[dict[str, str]] = []

        with self._lock:
            pending = self._conn.execute(
                "SELECT reminder_id, title, label, privacy_class, required_room, channel "
                "FROM reminders WHERE status = 'pending' ORDER BY created_at ASC"
            ).fetchall()

            for rid, title, label, pclass, req_room, chan in pending:
                if pclass not in PRIVACY_CLASSES:
                    held.append({"reminder_id": rid, "reason": "unknown_privacy_class"})
                    continue
                if ctx.house_mode != "Home":
                    held.append({"reminder_id": rid, "reason": f"house_mode_{ctx.house_mode.lower()}"})
                    continue
                if ctx.mac_mic_active:
                    held.append({"reminder_id": rid, "reason": "mac_mic_active"})
                    continue
                if req_room and current_room != req_room:
                    held.append({"reminder_id": rid, "reason": f"waiting_for_room:{req_room}"})
                    continue

                # Atomically claim the pending row BEFORE spending from the shared budget
                # so concurrent mark_done() or another evaluator cannot double-deliver.
                claim = self._conn.execute(
                    "UPDATE reminders SET status = 'claiming' "
                    "WHERE reminder_id = ? AND status = 'pending'",
                    (rid,),
                )
                self._conn.commit()
                if claim.rowcount != 1:
                    continue

                decision = self._budget.spend(
                    channel=chan,
                    nudge_id=f"reminder:{rid}",
                    day_key=day_key,
                    privacy_class=pclass,
                )
                if not decision.allowed:
                    self._conn.execute(
                        "UPDATE reminders SET status = 'pending' "
                        "WHERE reminder_id = ? AND status = 'claiming'",
                        (rid,),
                    )
                    self._conn.commit()
                    held.append({"reminder_id": rid, "reason": decision.reason})
                    continue

                self._conn.execute(
                    "UPDATE reminders SET status = 'delivered', delivered_at = ? "
                    "WHERE reminder_id = ? AND status = 'claiming'",
                    (float(self._clock()), rid),
                )
                self._conn.commit()

                # Privacy minimization: restricted/clinical_phi never emit raw titles outward.
                out_item: dict[str, Any] = {
                    "reminder_id": rid,
                    "label": label,
                    "privacy_class": pclass,
                    "channel": chan,
                }
                if pclass not in MINIMIZE_TITLE_CLASSES:
                    out_item["title"] = title
                delivered.append(out_item)

        used_today = self._budget.count_used(day_key)
        return DeliveryResult(
            delivered=delivered,
            held=held,
            nudges_used_today=used_today,
            daily_cap=self._max_daily,
        )


if __name__ == "__main__":
    print(json.dumps({"max_daily_proactive_nudges": MAX_DAILY_PROACTIVE_NUDGES}))
