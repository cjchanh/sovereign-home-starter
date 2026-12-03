#!/usr/bin/env python3
"""Wire 6: Optional hardware BOM spend-tracking adapter for `spend-ledger-service` & `finance`.

Translates optional renter-safe Wave 3 hardware tiers (Tier A / B / C) into:
  1. `spend-ledger-service` `~/.spend-ledger-service/ledger.jsonl` records:
     - Unbought wishlist / planned BOM items emit ONLY `{"kind": "note", ...}`
       (NEVER `"kind": "charge"`), so planned hardware never inflates actual
       recorded spend in `spend-ledger-service`.
     - Confirmed purchased items (`purchased=True` with invoice/receipt evidence
       containing at least 1 Unicode letter/digit) emit `"kind": "charge"`
       matching `spend-ledger-service/README.md` (`usd`, `date`, `provider`, `item`,
       `confidence`, `evidence`).
  2. `inventory-service` `pal/1` `intent_seen` / `order_placed` candidate
     events linked to canonical Nomen coordinates.

Zero network calls. Zero automatic purchases. Zero reads of private finance files.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import stat
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    from .home_event_contract import NOMEN_COORD_RE, canonical_json
except ImportError:
    from home_event_contract import NOMEN_COORD_RE, canonical_json

DATE_RE = re.compile(r"\A\d{4}-\d{2}-\d{2}\Z")

# Canonical renter-safe Wave 3 hardware catalog (0 wall wiring, 0 drywall holes).
RENTER_BOM_CATALOG: tuple[dict[str, Any], ...] = (
    {
        "sku_id": "tier_a_ups_600va",
        "tier": "A",
        "item": "USB-HID UPS (~600VA, NUT compatible)",
        "est_usd": 70.00,
        "provider": "retail-tbd",
        "nomen_coordinate": "home.office.rack_b",
        "gated": False,
    },
    {
        "sku_id": "tier_a_zigbee_dongle",
        "tier": "A",
        "item": "Zigbee 3.0 coordinator + 50cm USB2 extension",
        "est_usd": 35.00,
        "provider": "retail-tbd",
        "nomen_coordinate": "home.office.rack_b",
        "gated": False,
    },
    {
        "sku_id": "tier_a_hailo8l_hat",
        "tier": "A",
        "item": "Raspberry Pi AI HAT+ (Hailo-8L, 13 TOPS) + 27W PSU",
        "est_usd": 70.00,
        "provider": "retail-tbd",
        "nomen_coordinate": "home.office.rack_b",
        "gated": False,
    },
    {
        "sku_id": "tier_b_zigbee_smoke",
        "tier": "B",
        "item": "Zigbee smoke sensor (independent P2S fire cutoff)",
        "est_usd": 30.00,
        "provider": "retail-tbd",
        "nomen_coordinate": "home.office.bambu_p2s",
        "gated": False,
    },
    {
        "sku_id": "tier_b_starkvind_carbon",
        "tier": "B",
        "item": "IKEA STARKVIND purifier + activated-carbon gas filter",
        "est_usd": 165.00,
        "provider": "IKEA",
        "nomen_coordinate": "home.office.bambu_p2s",
        "gated": False,
    },
    {
        "sku_id": "tier_b_airgradient_one",
        "tier": "B",
        "item": "AirGradient ONE indoor CO2/PM2.5/VOC monitor",
        "est_usd": 138.00,
        "provider": "AirGradient",
        "nomen_coordinate": "home.office.rack_b",
        "gated": False,
    },
    {
        "sku_id": "tier_b_inspelning_plug",
        "tier": "B",
        "item": "IKEA INSPELNING Zigbee 15A power-meter plug",
        "est_usd": 12.00,
        "provider": "IKEA",
        "nomen_coordinate": "home.office.bambu_p2s",
        "gated": False,
    },
    {
        "sku_id": "tier_c_switchbot_lock_pro",
        "tier": "C",
        "item": "SwitchBot Lock Pro (interior thumb-turn clamp, GATED)",
        "est_usd": 119.00,
        "provider": "SwitchBot",
        "nomen_coordinate": "home.exterior.camera_driveway",
        "gated": True,
    },
)


def _has_alnum_evidence(text: str) -> bool:
    """Match spend-ledger-service receipt-backed evidence rule (Unicode category L or N)."""
    return any(unicodedata.category(ch)[0] in {"L", "N"} for ch in text)


def build_honest_meter_row(
    *,
    item: str,
    usd: float,
    provider: str,
    tier: str,
    purchased: bool = False,
    purchase_date: str = "",
    evidence: str = "",
) -> dict[str, Any]:
    """Build an spend-ledger-service ledger.jsonl row.

    Unbought planned items emit `kind: "note"` so wishlist budgets never forge
    actual spend. Actual charges require `purchased=True`, valid YYYY-MM-DD
    date, finite non-negative `usd <= 1_000_000_000`, and receipt evidence.
    """
    if isinstance(usd, bool):
        raise ValueError(f"invalid_usd_amount:{usd!r}")
    amount = float(usd)
    if not math.isfinite(amount) or amount < 0 or amount > 1_000_000_000:
        raise ValueError(f"invalid_usd_amount:{usd!r}")

    if not purchased:
        return {
            "kind": "note",
            "text": (
                f"planned_bom tier={tier} item={item} est_usd={amount:.2f} "
                f"provider={provider} status=planned_not_purchased"
            ),
        }

    if not isinstance(purchase_date, str) or len(purchase_date) != 10 or not DATE_RE.match(purchase_date):
        raise ValueError(f"invalid_purchase_date:{purchase_date!r}")
    try:
        datetime.strptime(purchase_date, "%Y-%m-%d")
    except ValueError as exc:
        raise ValueError(f"invalid_purchase_date:{purchase_date!r}") from exc
    if not provider.strip() or not item.strip():
        raise ValueError("provider_and_item_required")
    if not _has_alnum_evidence(evidence):
        raise ValueError("purchased_charge_requires_alphanumeric_receipt_evidence")

    return {
        "kind": "charge",
        "usd": round(amount, 2),
        "date": purchase_date,
        "provider": provider.strip(),
        "item": f"[Home Tier {tier}] {item.strip()}",
        "confidence": "receipt",
        "evidence": evidence.strip(),
    }


def build_quartermaster_intent_event(
    *,
    sku_id: str,
    item: str,
    usd: float,
    provider: str,
    nomen_coordinate: str,
    purchased: bool = False,
    effective_at: str | None = None,
    evidence_ref: str = "sovereign-home-starter/PLAN.md#wave-3",
) -> dict[str, Any]:
    """Emit a Quartermaster `pal/1` candidate event (`intent_seen` or `order_placed`)."""
    if isinstance(usd, bool):
        raise ValueError(f"invalid_usd_amount:{usd!r}")
    amount = float(usd)
    if not math.isfinite(amount) or amount < 0 or amount > 1_000_000_000:
        raise ValueError(f"invalid_usd_amount:{usd!r}")
    if not isinstance(nomen_coordinate, str) or not NOMEN_COORD_RE.match(nomen_coordinate):
        raise ValueError(f"invalid_nomen_coordinate:{nomen_coordinate!r}")
    if purchased and (
        evidence_ref == "sovereign-home-starter/PLAN.md#wave-3"
        or not _has_alnum_evidence(evidence_ref)
    ):
        raise ValueError("purchased_order_requires_receipt_evidence_ref")
    ts = effective_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    payload = {
        "sku_id": sku_id,
        "name": item,
        "provider": provider,
        "nomen_coordinate": nomen_coordinate,
        "money": {
            "amount_minor": int(round(amount * 100)),
            "currency": "USD",
        },
        "purchased": bool(purchased),
    }
    raw_bytes = canonical_json(payload).encode("utf-8")
    digest = hashlib.sha256(raw_bytes).hexdigest()
    return {
        "schema_version": "pal/1",
        "source": "sovereign-home-starter",
        "record_key": f"home-bom:{sku_id}:{'order' if purchased else 'intent'}",
        "revision": None,
        "kind": "order_placed" if purchased else "intent_seen",
        "effective_at": ts,
        "precision": "second",
        "recorded_at": ts,
        "zone": nomen_coordinate,
        "subjects": {"nomen_coordinate": nomen_coordinate, "sku_id": sku_id},
        "payload": payload,
        "extractor": "sovereign-home.spend_ledger_adapter/1.0.0",
        "evidence": [
            {
                "sha256": digest,
                "bytes": len(raw_bytes),
                "media_type": "application/json",
                "source": "sovereign-home-starter",
                "record_ref": evidence_ref,
                "observed_at": ts,
                "received_at": ts,
                "sensitivity": "S2",
                "predecessor_sha256": None,
            }
        ],
    }


def append_jsonl_safe(out_path: Path, rows: list[dict[str, Any]]) -> Path:
    """Append JSONL records with O_NOFOLLOW and 0600 permissions."""
    if not out_path.name or out_path.name in (".", ".."):
        raise ValueError(f"invalid_output_filename:{out_path}")
    abs_parent = Path(os.path.abspath(os.fspath(out_path.parent)))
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
    target = real_parent / out_path.name
    if target.exists() or target.is_symlink():
        if stat.S_ISLNK(os.lstat(os.fspath(target)).st_mode):
            raise ValueError(f"symlink_output_refused:{target}")
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(os.fspath(target), flags, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"non_regular_output_refused:{target}")
        os.fchmod(fd, 0o600)
        for row in rows:
            data = (canonical_json(row) + "\n").encode("utf-8")
            view = memoryview(data)
            written = 0
            while written < len(data):
                n = os.write(fd, view[written:])
                if n <= 0:
                    raise OSError("short_write_to_jsonl")
                written += n
    finally:
        os.close(fd)
    return target


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Export planned or purchased home hardware rows to spend-ledger-service / Quartermaster JSONL"
    )
    parser.add_argument("--tier", choices=("A", "B", "C", "ALL"), default="ALL")
    parser.add_argument("--out-ledger", type=Path, default=None, help="Append spend-ledger-service JSONL")
    parser.add_argument("--out-pal", type=Path, default=None, help="Append Quartermaster pal/1 JSONL")
    args = parser.parse_args(argv)

    selected = [
        item for item in RENTER_BOM_CATALOG if args.tier == "ALL" or item["tier"] == args.tier
    ]
    ledger_rows = [
        build_honest_meter_row(
            item=e["item"],
            usd=e["est_usd"],
            provider=e["provider"],
            tier=e["tier"],
            purchased=False,
        )
        for e in selected
    ]
    pal_rows = [
        build_quartermaster_intent_event(
            sku_id=e["sku_id"],
            item=e["item"],
            usd=e["est_usd"],
            provider=e["provider"],
            nomen_coordinate=e["nomen_coordinate"],
            purchased=False,
        )
        for e in selected
    ]
    if args.out_ledger is not None:
        append_jsonl_safe(args.out_ledger, ledger_rows)
    if args.out_pal is not None:
        append_jsonl_safe(args.out_pal, pal_rows)
    print(json.dumps({"planned_items": len(selected), "charges_emitted": 0}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
