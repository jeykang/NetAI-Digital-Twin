# Medallion Lakehouse — Progress Index

NVIDIA PhysicalAI medallion pipeline (Apache Iceberg + Polaris + MinIO + Spark).
**Owner**: jeykang · **Last updated**: 2026-06-26

Detailed progress logs are split by month under [`progress/`](progress/) (this file
was getting unwieldy as one scroll). Companion reference docs:
- **Architecture**: [`../ARCHITECTURE_2026-06.md`](../ARCHITECTURE_2026-06.md) (current) · [`../ARCHITECTURE_2026-03.md`](../ARCHITECTURE_2026-03.md) (baseline)
- **Current-state synthesis**: [`PROGRESS_REPORT_2026-06.md`](PROGRESS_REPORT_2026-06.md) · meeting facts: [`MEETING_FACTSHEET_2026-06.md`](MEETING_FACTSHEET_2026-06.md)
- **Validation methodology + findings**: [`VALIDITY_BATTERY_FINDINGS.md`](VALIDITY_BATTERY_FINDINGS.md)

## Current status (2026-06)
Medallion tiers are **curation tiers**: **Bronze** (full dataset registered as-is,
zero-copy via `add_files()`) → **Silver** (quality-filtered views, exclude FAIL
clips) → **Gold** (hardest edge-case clips). Built over a **~13.5 TB on-disk
sample** (~32,986 canonical clips) of the NVIDIA PhysicalAI dataset.

Gold difficulty is a **validated noisy-OR union** of a behavioral axis
(traffic conflict from `obstacle.offline`) and a perceptual axis (darkness / low
detection confidence), scoped to the sensor-covered sample → **Gold = 3,176 clips**.
The earlier metadata-weighted composite was found anti-aligned with human-hard
labels (OOD AUC 0.450) and re-architected. Full detail: [`progress/2026-06.md`](progress/2026-06.md).

## Iceberg namespaces (catalog `iceberg`)
| Namespace | Content |
|---|---|
| `nvidia_bronze` | raw sensor data registered via `add_files()` |
| `nvidia_silver` | quality-filtered views (exclude FAIL clips from `quality_report`) |
| `nvidia_gold` | edge-case views (top-N% hardest, and clips in which driving policies failed) + `clip_scores`; `release` + `release_clip`: Gold kept under a name |

## Monthly progress log
- **[2026-04 — Foundational build](progress/2026-04.md)** — Bronze/Silver/Gold
  setup, NFS lidar/radar recovery (~10.85 TB re-download), canonical schema
  migration, perception integration v3–v5, known issues, benchmarks.
- **[2026-05 — Perception scoring](progress/2026-05.md)** — BEVFusion multimodal
  perception made operational (mmdet3d); sampling-adequacy verdict (N=20).
- **[2026-06 — Difficulty metric + validation](progress/2026-06.md)** —
  driving-difficulty roadmap + gate, traffic conflict from `obstacle.offline`,
  validity battery (refuted the old composite), noisy-OR union re-architecture,
  repo cleanup, **+ figures**; then (§17–§20) **camera-only perceptual axis**
  (consumer's endgame), **dual Gold** (camera + lidar difficulty), and the
  **Cosmos-Transfer augmentation** pipeline — day→night/rain/fog on the A100
  cluster, label-preserving, with interaction-window selection + a hallucination gate.

## How to run (quick reference)
- **Pipeline / tiers**: see [`progress/2026-04.md`](progress/2026-04.md) §2–§3
  (`register_bronze.py`, `quality_checks.py`, `pipeline.py`).
- **Gold difficulty scoring**: `run_gold_scoring` in `edge_case_scorer.py` (metadata
  backend) after `planning/conflict_runner.py` writes `.conflict/`, `behavioral_runner.py`
  writes `.behavioral/`, and `camera_perception_runner.py` + `write_camera_gated.py` write
  `.camera_perception/`. Emits dual `difficulty_camera`/`difficulty_lidar`
  (`run_gold_score.py --gold-axis camera|lidar`).
- **Failures of driving policies**: `evaluation/failures.py` writes `.failures/`, and the next Gold scoring gives these
  clips places of their own, at most `--failures-pct` of Gold ([`../evaluation/README.md`](../evaluation/README.md)).
- **Gold release**: every scoring run replaces Gold; `python -m nvidia_ingestion.release_gold make NAME`
  keeps it under a name that suites and results cite ([`../evaluation/README.md`](../evaluation/README.md)).
- **Validation**: `validity_battery.py` / `union_validate.py`.
- **Cosmos augmentation** (A100 cluster, one node): `cosmos_augmentation/select_easy_clips.py`
  → `stage_batch.py` → `cosmos_batch.sbatch` → `apply_hallucination_gate.py`. Setup/creds
  in `cosmos_augmentation/FINDINGS.md` + memory `a100-cluster-access`.
