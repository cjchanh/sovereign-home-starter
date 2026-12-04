# Phase 5 Design Spec — At-Home Flock, Chronicle Reels & Bounded RSI

**Status:** `DESIGN ONLY — BLOCKED ON SPRINT 1 + 48h REAL 2K CLIPS`
**Prerequisite:** Complete Sprint `1` (`Steps 1-6`) on `home-hub` and capture `48` hours of real `2K` Frigate clips on `/mnt/hdd` before writing any Phase `5` code.

---

## 1. Existing Assets Reused (Zero Parallel Frameworks)

- **Vehicle Re-ID (primary):** `vigil-pi-sync-full/inference/vehicle_reid.py` (`DINOv2` crop embedding, centroid cosine-match, `vehicle_identities` SQLite table, routine-cluster suppression threshold `0.95`, `min_cluster_size=5`, `min_timespan=6h`).
- **People & Wildlife Perception:** Chronicle Life (`facenet_vggface2_v2`, `animal_crop_siglip2`, `shot_vlm.py` on M4 Max Apple Silicon MLX).
- **Automated Video Editing & Reels:** Chronicle Life Reels (`chronicle_life_reel_pack`, `chronicle_life_reel_render`, `chronicle_life_reel_export` to `MP4`, `FCPXML`, `EDL`, and HyperFrames JSON).
- **Alert & Nudge Rails:** Loopback Mosquitto (`127.0.0.1:1883`), `wires/home_event_contract.py` (`home.event.v1`), `wires/nudge_budget.py` (`3/day` cap), `daily-digest-service` morning digest, and `temporal-memory-graph`.

---

## 2. Four Hard Guardrails

### Guardrail 1 — Re-ID First, Plate OCR Second (`100%` Local, Non-PRC)
- Wide-angle Tapo `2K` Wi-Fi lenses cannot read moving license plates reliably under night IR/headlight glare.
- Run **DINOv2 visual vehicle Re-ID** (`vehicle_reid.py`: shape, color, body embedding) on M4 Max as the primary vehicle identifier so known cars still match at night.
- Treat local non-PRC plate OCR strictly as a **daylight or parked bonus** (never let a blurry night plate turn a known car into an unknown alert).
- Keep all heavy vision, Re-ID, OCR, and reel rendering on the M4 Max (`128` GB RAM) — never on the `8` GB Pi `5`.

### Guardrail 2 — Zone + Dwell Alerting (Protect the `3/day` Nudge Cap)
Gate Home Assistant alerts by **zone + dwell time + `house_mode`**, never raw novelty:

| Event Class | Zone / Condition | Action |
|---|---|---|
| **Alley / street pass-through** | Outer transit zone | Silent log to Chronicle + `temporal-memory-graph` (`0` alerts). |
| **Known person or known car** | Matched opt-in profile while `house_mode == Home` | Quiet local cue (Govee pulse or soft Sonos announce; `0` push spam). |
| **Unknown loiter** | Tight driveway/door zone, dwell `> 20` s, OR any visit during `Away` / `Sleep` | Instant `ntfy` alert with cropped snapshot + coarse tag (`unknown_loiter`). |
| **Wildlife (`dog`, `cat`, `bird`, `bear`, etc.)** | Any exterior camera | Permanent archive to `wildlife/` + monthly Chronicle highlight reel (`0` urgent push unless flagged). |

- M4 Max publishes only **coarse identity tags** (`known_friend`, `known_delivery`, `unknown_loiter`, `wildlife_<species>`) over MQTT back to Home Assistant.

### Guardrail 3 — Bounded Human-in-the-Loop RSI (Zero Self-Blinding)
Run RSI strictly as **`propose -> 1-tap confirm -> shadow-test`** — never unsupervised threshold auto-mutation or LLM-driven deletion:
- **Nightly clustering proposals:** M4 Max clusters repeat unmatched vehicles/faces overnight and queues a compact `1`-tap prompt in `daily-digest-service` (e.g. `"Recurring vehicle #12 visited 6x — Neighbor / Delivery / Ignore?"`).
- **Operator-gated gallery updates:** Only explicit `1`-tap confirmation enrolls an identity into the known gallery or updates Frigate `0.18` custom state classifiers.
- **Shadow-eval before threshold change:** Any candidate `min_score`, `min_area`, or motion-mask tweak runs offline against saved `48h+` real clips first and requires fewer false alarms with `0` lost true detections before operator approval.
- **Deterministic non-LLM TTLs & privacy hygiene (LUKS `/mnt/archive-drive`):**
  - `wildlife/` and `incidents/` -> **keep forever** (feeds monthly Chronicle reels and case packs).
  - Routine `vehicles/` and `people/` clips -> **`90`-day rolling TTL** unless starred or linked to an incident.
  - Opt-in known profiles (owner, family, approved friends, owner vehicles) -> stored permanently on encrypted `/mnt/archive-drive`.
  - Unmatched passerby face and vehicle embeddings -> **auto-expire after `30` days** (`14`-`30` day hard window; no unbounded bystander database).

### Guardrail 4 — Minimal Pi `5` Change After Sprint `1` Soak
- Keep Pi `5` Frigate `0.18.3` on `/mnt/hdd` hot ring buffer (`3`-day motion, `14`-day objects, `0`-day continuous).
- Only **after** Sprint `1` proves stable on live metal, expand `objects.track` in `nvr/frigate.home-hub.yml` by adding valid COCO-`80` labels (`bird`, `truck`, `motorcycle`, `bicycle`, `bear`) at `0` extra Pi CPU (`YOLOv9-s` already scores all `80` classes per inference).

---

## 3. Three-Tier Storage & Intelligence Split

1. **Tier 1 — Pi `5` (`/mnt/hdd`, hot ring buffer):** Frigate `0.18.3` catches motion + COCO-`80` clips; auto-prunes at `3` d motion / `14` d objects.
2. **Tier 2 — `/mnt/archive-drive` (`7.5` TB LUKS, deterministic TTLs):** Nightly mount-guarded `rsync` sorts clips into `wildlife/`, `incidents/`, `vehicles/`, and `people/` with hard non-LLM TTLs.
3. **Tier 3 — M4 Max (`Chronicle` + `vehicle_reid.py` + `daily-digest-service`):** Reads archived clips read-only, runs DINOv2 + `facenet` + `animal_crop_siglip2`, publishes coarse MQTT tags to Home Assistant, queues `1`-tap confirmations in `daily-digest-service`, and renders on-demand/monthly Chronicle Reels.
