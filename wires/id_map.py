#!/usr/bin/env python3
"""Wire 3: Canonical 4-way ID map lookup and fail-closed validator.

Single source of truth joining:
  1. `nomen_coordinate`  (e.g. `home.office.bambu_p2s`)
  2. `ha_entity_id`      (e.g. `sensor.bambu_p2s_state`, or null for passive bins)
  3. `quartermaster_bin` (e.g. `qm.bin.office_p2s_filaments` / `qm.asset.bambu_p2s`)
  4. `floorplan_zone`    (e.g. `zone:office.p2s_filaments` -> `data-zone` in Quartermaster SVG)

Enforces renter portability: ZERO `(x, y, z)` coordinates permitted on any entry.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

DEFAULT_MAP_PATH = Path(__file__).resolve().parent / "canonical_id_map.json"
HA_ENTITY_RE = re.compile(r"\A[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*\Z")
NOMEN_RE = re.compile(r"\Ahome\.[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*\Z")
QM_BIN_RE = re.compile(r"\Aqm\.(bin|asset)\.[a-z][a-z0-9_]*\Z")
FLOORPLAN_ZONE_RE = re.compile(r"\Azone:[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*\Z")
FORBIDDEN_COORD_KEYS = frozenset({"x", "y", "z", "coords", "coordinates", "xyz"})


class IdMapError(ValueError):
    """Raised when `canonical_id_map.json` fails structural or uniqueness checks."""


class CanonicalIdMap:
    """Indexed 4-way lookup across Nomen, Home Assistant, Quartermaster, and Floorplan."""

    def __init__(self, doc: dict[str, Any]) -> None:
        self._doc = validate_id_map(doc)
        self._by_nomen: dict[str, dict[str, Any]] = {}
        self._by_ha: dict[str, dict[str, Any]] = {}
        self._by_qm: dict[str, dict[str, Any]] = {}
        self._by_zone: dict[str, dict[str, Any]] = {}
        for entry in self._doc["entries"]:
            self._by_nomen[entry["nomen_coordinate"]] = entry
            self._by_qm[entry["quartermaster_bin"]] = entry
            self._by_zone[entry["floorplan_zone"]] = entry
            if entry["ha_entity_id"] is not None:
                self._by_ha[entry["ha_entity_id"]] = entry

    @classmethod
    def load(cls, path: Path = DEFAULT_MAP_PATH) -> "CanonicalIdMap":
        return cls(json.loads(path.read_text(encoding="utf-8")))

    @property
    def entries(self) -> list[dict[str, Any]]:
        return list(self._doc["entries"])

    def by_nomen(self, coord: str) -> dict[str, Any] | None:
        return self._by_nomen.get(coord)

    def by_ha_entity(self, entity_id: str) -> dict[str, Any] | None:
        return self._by_ha.get(entity_id)

    def by_quartermaster_bin(self, bin_id: str) -> dict[str, Any] | None:
        return self._by_qm.get(bin_id)

    def by_floorplan_zone(self, zone: str) -> dict[str, Any] | None:
        return self._by_zone.get(zone)

    def lookup(self, identifier: str) -> dict[str, Any] | None:
        """Resolve any of the 4 ID namespaces to its canonical row."""
        return (
            self.by_nomen(identifier)
            or self.by_ha_entity(identifier)
            or self.by_quartermaster_bin(identifier)
            or self.by_floorplan_zone(identifier)
        )


def validate_id_map(doc: dict[str, Any]) -> dict[str, Any]:
    """Validate canonical ID map invariants fail-closed."""
    if not isinstance(doc, dict):
        raise IdMapError("id_map_must_be_object")
    if doc.get("schema") != "home.canonical_id_map.v1":
        raise IdMapError(f"unexpected_schema:{doc.get('schema')!r}")
    if doc.get("inventory_owner") != "inventory-service":
        raise IdMapError("inventory_owner_must_be_inventory-service")

    for pat_key in ("nomen_pattern", "quartermaster_bin_pattern", "floorplan_zone_pattern"):
        if not isinstance(doc.get(pat_key), str) or not doc[pat_key].strip():
            raise IdMapError(f"missing_pattern:{pat_key}")
    nomen_re = NOMEN_RE
    qm_re = QM_BIN_RE
    zone_re = FLOORPLAN_ZONE_RE

    entries = doc.get("entries")
    if not isinstance(entries, list) or not entries:
        raise IdMapError("entries_missing")

    seen_nomen: set[str] = set()
    seen_ha: set[str] = set()
    seen_qm: set[str] = set()
    seen_zone: set[str] = set()

    for idx, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise IdMapError(f"entry_not_object:{idx}")
        stack: list[Any] = [entry]
        while stack:
            node = stack.pop()
            if isinstance(node, dict):
                for k, v in node.items():
                    if str(k).strip().lower() in FORBIDDEN_COORD_KEYS:
                        raise IdMapError(f"forbidden_xyz_coordinate_key:{k}@{idx}")
                    stack.append(v)
            elif isinstance(node, (list, tuple)):
                stack.extend(node)

        coord = str(entry.get("nomen_coordinate", ""))
        if not nomen_re.match(coord):
            raise IdMapError(f"invalid_nomen_coordinate:{coord!r}")
        if coord in seen_nomen:
            raise IdMapError(f"duplicate_nomen_coordinate:{coord}")
        seen_nomen.add(coord)

        qm_bin = str(entry.get("quartermaster_bin", ""))
        if not qm_re.match(qm_bin):
            raise IdMapError(f"invalid_quartermaster_bin:{qm_bin!r}")
        if qm_bin in seen_qm:
            raise IdMapError(f"duplicate_quartermaster_bin:{qm_bin}")
        seen_qm.add(qm_bin)

        zone = str(entry.get("floorplan_zone", ""))
        if not zone_re.match(zone):
            raise IdMapError(f"invalid_floorplan_zone:{zone!r}")
        if zone in seen_zone:
            raise IdMapError(f"duplicate_floorplan_zone:{zone}")
        seen_zone.add(zone)

        ha_id = entry.get("ha_entity_id")
        if ha_id is not None:
            if not isinstance(ha_id, str) or not HA_ENTITY_RE.match(ha_id):
                raise IdMapError(f"invalid_ha_entity_id:{ha_id!r}")
            if ha_id in seen_ha:
                raise IdMapError(f"duplicate_ha_entity_id:{ha_id}")
            seen_ha.add(ha_id)

        owner_repo = entry.get("owner_repo")
        if not isinstance(owner_repo, str) or not owner_repo.strip():
            raise IdMapError(f"owner_repo_missing:{coord}")
        floorplan_section = entry.get("floorplan_section")
        if not isinstance(floorplan_section, str) or not floorplan_section.strip():
            raise IdMapError(f"floorplan_section_missing:{coord}")

    enums = doc.get("enums")
    if not isinstance(enums, dict):
        raise IdMapError("enums_missing_or_invalid")
    enum_coords = enums.get("nomen_coordinates")
    if not isinstance(enum_coords, list) or not all(isinstance(c, str) for c in enum_coords):
        raise IdMapError("enums_nomen_coordinates_invalid")
    if len(enum_coords) != len(seen_nomen) or set(enum_coords) != seen_nomen:
        raise IdMapError("enums_nomen_coordinates_drift")

    return doc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate or query the canonical 4-way home ID map")
    parser.add_argument("--map", type=Path, default=DEFAULT_MAP_PATH)
    parser.add_argument("--check", action="store_true", help="Validate map invariants and exit")
    parser.add_argument("--lookup", help="Resolve a Nomen, HA, Quartermaster, or floorplan ID")
    args = parser.parse_args(argv)

    id_map = CanonicalIdMap.load(args.map)
    if args.check:
        print(json.dumps({"ok": True, "entries": len(id_map.entries)}))
        return 0
    if args.lookup:
        hit = id_map.lookup(args.lookup)
        if hit is None:
            print(json.dumps({"found": False, "query": args.lookup}), file=sys.stderr)
            return 1
        print(json.dumps({"found": True, "entry": hit}, indent=2, sort_keys=True))
        return 0
    print(json.dumps({"ok": True, "entries": len(id_map.entries)}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
