#!/usr/bin/env python3
"""Wire 5: Temporal Memory Sink (`home.event.v1` -> `TemporalFact` v1.0).

Emits Frigate, Home Assistant mode, Bambu P2S, recovery band, and home fault
events directly into the `contract-registry/contracts/TEMPORAL_MEMORY_GRAPH.md`
v1.0 `TemporalFact` + `EvidenceRef` format consumed by `temporal-memory-graph`.

Replaces any separate `SQLite-vec` home memory store with zero duplicate databases.

Enforces Forbidden Surfaces F-01..F-08 fail-closed:
- F-01: Zero raw private corpus text in fact payloads.
- F-02: Zero raw personal handles (email, phone, full_name, address).
- F-03: Zero remote model calls (100% deterministic local Python stdlib).
- F-04/F-05: Zero personality scoring or relationship ranking fields.
- F-06: Zero automatic identity merges.
- F-07: Every fact carries >= 1 `EvidenceRef` with SHA-256 `content_hash`.
- F-08: Explicit `valid_from_utc` / `valid_to_utc` / `superseded_by` intervals.
"""

from __future__ import annotations

import argparse
import json
import os
import stat
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    from .home_event_contract import (
        EventContractError,
        canonical_json,
        event_content_sha256,
        validate_home_event,
    )
    from .id_map import CanonicalIdMap
except ImportError:
    from home_event_contract import (
        EventContractError,
        canonical_json,
        event_content_sha256,
        validate_home_event,
    )
    from id_map import CanonicalIdMap

PRODUCER_REPO = "sovereign-home-starter"
REDACTION_PROFILE_ID = "home-event-metadata-v1"
REDACTION_PROFILE_VERSION = "1.0.0"

_TMG_NAMESPACE = uuid.UUID("3f5a9d0e-90b7-4e72-9d71-54e92cb8a621")

# Producer child-spec predicate registry (closed set).
KIND_TO_PREDICATE: dict[str, str] = {
    "frigate.event": "home.frigate.detection",
    "p2s.status": "home.p2s.status",
    "ha.house_mode": "home.ha.house_mode",
    "home.fault": "home.watchdog.fault",
    "body.recovery_band": "home.body.recovery_band",
}
ALLOWED_PREDICATES = frozenset(KIND_TO_PREDICATE.values())
ALLOWED_CLAIM_LEVELS = frozenset({"OBSERVED", "VERIFIED", "INFERRED_BY_RULE"})
ALLOWED_REF_KINDS = frozenset(
    {
        "evidence_envelope",
        "receipt_hash",
        "git_sha",
        "test_output",
        "wiki_staging_proof",
        "queue_run_envelope",
        "verification_gate_receipt",
    }
)
REQUIRED_FORBIDDEN_INFERENCES = [
    "identity_merge",
    "personality_scoring",
    "relationship_ranking",
]
FORBIDDEN_SURFACE_KEYS = frozenset(
    {
        "email",
        "phone",
        "full_name",
        "address",
        "raw_text",
        "warmth",
        "agreeableness",
        "closeness",
        "importance_rank",
        "identity_merge",
    }
)


class TemporalFactError(ValueError):
    """Raised when a TemporalFact violates TEMPORAL_MEMORY_GRAPH v1.0 invariants."""


def _parse_utc(ts: str) -> datetime:
    norm = ts.strip()
    if norm.endswith("Z"):
        norm = norm[:-1] + "+00:00"
    dt = datetime.fromisoformat(norm)
    if dt.tzinfo is None:
        raise TemporalFactError(f"missing_timezone:{ts}")
    return dt.astimezone(timezone.utc)


def _scan_forbidden_surfaces(obj: Any) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            low = str(k).strip().lower()
            if low in FORBIDDEN_SURFACE_KEYS:
                raise TemporalFactError(f"forbidden_surface_violation:{low}")
            _scan_forbidden_surfaces(v)
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            _scan_forbidden_surfaces(item)


def redaction_profile_record() -> dict[str, Any]:
    """Return the declared RedactionProfile v1.0 for sovereign-home-starter."""
    return {
        "profile_id": REDACTION_PROFILE_ID,
        "profile_version": REDACTION_PROFILE_VERSION,
        "forbidden_raw_fields": sorted(FORBIDDEN_SURFACE_KEYS),
        "coverage_counts": {},
        "export_safe_aliases": {
            "email": "drop",
            "phone": "drop",
            "full_name": "drop",
            "address": "drop",
            "raw_text": "sha256_prefix_8",
        },
        "last_audited_utc": "2026-12-03T00:00:00Z",
    }


def home_event_to_temporal_fact(
    event: dict[str, Any],
    *,
    id_map: CanonicalIdMap | None = None,
    evidence_path: str | None = None,
    valid_to_utc: str | None = None,
    superseded_by: str | None = None,
    claim_level: str = "OBSERVED",
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Convert one `home.event.v1` envelope into `(TemporalFact, EvidenceRef)`."""
    ev = validate_home_event(event)
    kind = ev["kind"]
    predicate = KIND_TO_PREDICATE.get(kind)
    if predicate is None:
        raise EventContractError(f"unmapped_kind:{kind}")

    observed_at = ev["emitted_at_utc"]
    valid_from = observed_at
    content_hash = event_content_sha256(ev)

    coord = ev.get("nomen_coordinate")
    subject_seed = coord or f"{ev['producer']}:{ev['topic']}"
    subject_id = str(uuid.uuid5(_TMG_NAMESPACE, f"subject:{subject_seed}"))
    evidence_id = str(uuid.uuid5(_TMG_NAMESPACE, f"evidence:{ev['event_id']}:{content_hash}"))
    fact_id = str(uuid.uuid5(_TMG_NAMESPACE, f"fact:{subject_id}:{predicate}:{ev['event_id']}"))

    evidence_ref: dict[str, Any] = {
        "evidence_id": evidence_id,
        "ref_kind": "receipt_hash",
        "ref_id": f"home-event:{ev['event_id']}",
        "repo": PRODUCER_REPO,
        "path": evidence_path,
        "content_hash": content_hash,
    }

    obj: dict[str, Any] = {
        "event_id": ev["event_id"],
        "topic": ev["topic"],
        "producer": ev["producer"],
        "privacy_class": ev["privacy_class"],
        "nomen_coordinate": coord,
        "payload": ev["payload"],
    }
    if id_map is not None and coord:
        mapped = id_map.by_nomen(coord)
        if mapped is not None:
            obj["ha_entity_id"] = mapped.get("ha_entity_id")
            obj["quartermaster_bin"] = mapped.get("quartermaster_bin")
            obj["floorplan_zone"] = mapped.get("floorplan_zone")

    fact: dict[str, Any] = {
        "fact_id": fact_id,
        "subject_id": subject_id,
        "subject_kind": "node",
        "predicate": predicate,
        "object": obj,
        "object_json": canonical_json(obj),
        "observed_at_utc": observed_at,
        "valid_from_utc": valid_from,
        "valid_to_utc": valid_to_utc,
        "source_artifact": f"mqtt://home-hub/{ev['topic']}/{ev['event_id']}",
        "source_record_id": ev["event_id"],
        "evidence_refs": [evidence_ref],
        "evidence_ref_count": 1,
        "primary_evidence_id": evidence_id,
        "claim_level": claim_level,
        "inference_rule": None,
        "forbidden_inference": list(REQUIRED_FORBIDDEN_INFERENCES),
        "forbidden_inference_json": canonical_json(REQUIRED_FORBIDDEN_INFERENCES),
        "superseded_by": superseded_by,
        "producer_repo": PRODUCER_REPO,
        "redaction_profile": REDACTION_PROFILE_ID,
    }
    validate_temporal_fact(fact)
    return fact, evidence_ref


def validate_temporal_fact(fact: dict[str, Any]) -> dict[str, Any]:
    """Verify TEMPORAL_MEMORY_GRAPH v1.0 contract hooks (F-01..F-08, AC-05)."""
    required = {
        "fact_id",
        "subject_id",
        "predicate",
        "object",
        "observed_at_utc",
        "valid_from_utc",
        "valid_to_utc",
        "source_artifact",
        "evidence_refs",
        "claim_level",
        "forbidden_inference",
        "superseded_by",
        "producer_repo",
        "redaction_profile",
    }
    missing = sorted(required - set(fact.keys()))
    if missing:
        raise TemporalFactError(f"missing_fact_fields:{','.join(missing)}")

    for uid_field in ("fact_id", "subject_id"):
        try:
            uuid.UUID(str(fact[uid_field]))
        except ValueError as exc:
            raise TemporalFactError(f"invalid_uuid:{uid_field}") from exc
    if fact["superseded_by"] is not None:
        try:
            uuid.UUID(str(fact["superseded_by"]))
        except ValueError as exc:
            raise TemporalFactError("invalid_uuid:superseded_by") from exc

    if fact["predicate"] not in ALLOWED_PREDICATES:
        raise TemporalFactError(f"unknown_predicate:{fact['predicate']}")
    if fact["claim_level"] not in ALLOWED_CLAIM_LEVELS:
        raise TemporalFactError(f"invalid_claim_level:{fact['claim_level']}")
    if fact["redaction_profile"] != REDACTION_PROFILE_ID:
        raise TemporalFactError(f"unknown_redaction_profile:{fact['redaction_profile']}")

    _scan_forbidden_surfaces(fact["object"])

    refs = fact["evidence_refs"]
    if not isinstance(refs, list) or len(refs) < 1:
        raise TemporalFactError("F-07_evidence_refs_required")
    for ref in refs:
        if not isinstance(ref, dict):
            raise TemporalFactError("invalid_evidence_ref_object")
        if ref.get("ref_kind") not in ALLOWED_REF_KINDS:
            raise TemporalFactError(f"invalid_ref_kind:{ref.get('ref_kind')!r}")
        chash = str(ref.get("content_hash") or "")
        if len(chash) != 64 or any(c not in "0123456789abcdef" for c in chash):
            raise TemporalFactError("invalid_evidence_content_hash")

    try:
        obs_dt = _parse_utc(str(fact["observed_at_utc"]))
        vf_dt = _parse_utc(str(fact["valid_from_utc"]))
    except ValueError as exc:
        raise TemporalFactError(f"invalid_timestamp:{exc}") from exc
    if vf_dt > obs_dt:
        raise TemporalFactError("valid_from_after_observed_at")
    if fact["valid_to_utc"] is not None:
        try:
            vt_dt = _parse_utc(str(fact["valid_to_utc"]))
        except ValueError as exc:
            raise TemporalFactError(f"invalid_valid_to_utc:{exc}") from exc
        if vt_dt <= vf_dt:
            raise TemporalFactError("valid_to_not_after_valid_from")

    forbidden_inf = fact["forbidden_inference"]
    if not isinstance(forbidden_inf, list):
        raise TemporalFactError("forbidden_inference_must_be_list")
    for req_forbid in REQUIRED_FORBIDDEN_INFERENCES:
        if req_forbid not in forbidden_inf:
            raise TemporalFactError(f"missing_forbidden_inference:{req_forbid}")

    return fact


def _assert_safe_parent_dir(dir_path: Path) -> Path:
    abs_dir = Path(os.path.abspath(os.fspath(dir_path)))
    cur = Path(abs_dir.anchor)
    for part in abs_dir.parts[1:]:
        cur = cur / part
        try:
            pst = os.lstat(os.fspath(cur))
        except FileNotFoundError:
            break
        if stat.S_ISLNK(pst.st_mode) and pst.st_uid != 0:
            raise TemporalFactError(f"symlink_parent_refused:{cur}")
    real_dir = Path(os.path.realpath(os.fspath(abs_dir)))
    real_dir.mkdir(parents=True, exist_ok=True)
    return real_dir


def _safe_append_jsonl(path: Path, record: dict[str, Any]) -> Path:
    real_parent = _assert_safe_parent_dir(path.parent)
    target = real_parent / path.name
    if target.exists() or target.is_symlink():
        if stat.S_ISLNK(os.lstat(os.fspath(target)).st_mode):
            raise TemporalFactError(f"symlink_output_refused:{target}")
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(os.fspath(target), flags, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise TemporalFactError(f"non_regular_output_refused:{target}")
        os.fchmod(fd, 0o600)
        data = (canonical_json(record) + "\n").encode("utf-8")
        view = memoryview(data)
        written = 0
        while written < len(data):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError("short_write_to_temporal_jsonl")
            written += n
    finally:
        os.close(fd)
    return target


def write_temporal_bundle(
    events: list[dict[str, Any]],
    out_dir: Path,
    *,
    id_map: CanonicalIdMap | None = None,
) -> dict[str, Any]:
    """Append `facts.jsonl` and `evidence.jsonl` consumable by temporal-memory-graph."""
    real_dir = _assert_safe_parent_dir(out_dir)
    facts_path = real_dir / "facts.jsonl"
    evidence_path = real_dir / "evidence.jsonl"

    pairs = [
        home_event_to_temporal_fact(
            ev, id_map=id_map, evidence_path=os.fspath(evidence_path)
        )
        for ev in events
    ]
    written_facts = 0
    for fact, ev_ref in pairs:
        # Append backing evidence BEFORE the fact referencing it (F-07 integrity).
        _safe_append_jsonl(evidence_path, ev_ref)
        _safe_append_jsonl(facts_path, fact)
        written_facts += 1

    return {
        "facts_written": written_facts,
        "facts_path": os.fspath(facts_path),
        "evidence_path": os.fspath(evidence_path),
        "redaction_profile": REDACTION_PROFILE_ID,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Emit home.event.v1 JSONL into TemporalFact v1.0 JSONL for temporal-memory-graph"
    )
    parser.add_argument("--input-jsonl", type=Path, required=True)
    parser.add_argument("--out-dir", type=Path, required=True)
    args = parser.parse_args(argv)

    events = [
        json.loads(line)
        for line in args.input_jsonl.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    res = write_temporal_bundle(events, args.out_dir, id_map=CanonicalIdMap.load())
    print(json.dumps(res, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
