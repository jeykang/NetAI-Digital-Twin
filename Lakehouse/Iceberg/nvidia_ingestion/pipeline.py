"""
Unified medallion pipeline: Bronze → Silver → Gold.

Under the redefined architecture:
  Bronze = register all data as-is via Iceberg add_files()
  Silver = exclude broken/unusable data (quality checks)
  Gold   = curated edge-case subset (AV model scoring)

Gold selects clips by difficulty signals that the programs in planning/ write next to the
dataset (planning/README.md). Before the first run of those programs, only Bronze and Silver
can be built: without a signal for any clip the Gold stage stops with an error.

Usage:
    # Full pipeline with metadata scoring (no GPU needed)
    python -m nvidia_ingestion.pipeline --all

    # Bronze only (re-registration)
    python -m nvidia_ingestion.pipeline --bronze

    # Silver quality checks only
    python -m nvidia_ingestion.pipeline --silver

    # Gold scoring only (requires Silver to exist)
    python -m nvidia_ingestion.pipeline --gold --backend metadata --top-pct 10

    # Full pipeline with BEVFusion (GPU)
    python -m nvidia_ingestion.pipeline --all --backend bevfusion --gpu 0

    # Another dataset, into <dataset>_bronze, _silver and _gold. Its Bronze comes from the files
    # that `python -m nvidia_ingestion.common_tables` has written on the host
    python -m nvidia_ingestion.pipeline --all --dataset my_dataset --root /data/my_dataset
"""

import argparse
import json
import time
from dataclasses import replace
from typing import Any, Dict

from .config import (
    DEFAULT_FUSE_ROOT, FAILURES_PCT, NVIDIA, NvidiaPipelineConfig, add_dataset_options, dataset_config,
)


def _nvidia_bronze(config: NvidiaPipelineConfig, bronze_mode: str, fuse_root: str) -> Dict[str, int]:
    """Register NVIDIA's files and build the common tables from them."""
    from .register_bronze import run_fuse_registration, run_nfs_registration
    from .benchmark import BenchmarkTracker

    from .canonical_bronze import run_canonical_build
    from .aux_registration import run_aux_registration

    tracker = BenchmarkTracker("bronze-registration")
    # Raw egomotion/lidar and canonical EgoMotion/Lidar must remain distinct
    # even on a catalog that resolves identifiers case-insensitively.
    raw_ns = config.nvidia.namespace_bronze + "_raw"
    raw_config = replace(config, nvidia=replace(config.nvidia, namespace_bronze=raw_ns))
    if bronze_mode == "nfs":
        raw = run_nfs_registration(config=raw_config, tracker=tracker)
    else:
        raw = run_fuse_registration(config=raw_config, tracker=tracker, fuse_root=fuse_root)
    canonical = run_canonical_build(config=config, tracker=tracker, raw_namespace=raw_ns)
    auxiliary = run_aux_registration(config=config, tracker=tracker,
                                     fuse_root=fuse_root if bronze_mode == "fuse" else None)
    tracker.print_summary()
    return {**{f"{raw_ns}.{k}": v for k, v in raw.items()}, **canonical, **auxiliary}


def run_pipeline(
    stages: Dict[str, bool],
    config: NvidiaPipelineConfig,
    backend_name: str = "metadata",
    gpu_id: int = 0,
    top_pct: float = 10.0,
    failures_pct: float = FAILURES_PCT,
    score_limit: int = 0,
    bronze_mode: str = "nfs",
    fuse_root: str = DEFAULT_FUSE_ROOT,
    backend_kwargs: Dict[str, Any] = None,
) -> Dict[str, Any]:
    """Run the specified pipeline stages.

    Args:
        stages: dict of {stage_name: enabled}
        config: pipeline configuration
        backend_name: AV model backend for Gold scoring
        gpu_id: GPU device ID
        top_pct: % of hardest clips for Gold
        failures_pct: % of Gold, at most, for clips that only the failure of a policy brings in
        score_limit: max clips to score (0 = all)
        fuse_root: FUSE mount root (Bronze registration)
        backend_kwargs: extra kwargs for model backend

    Returns:
        Dict with timing and result summaries per stage.
    """
    report: Dict[str, Any] = {
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "stages": {},
    }
    t_total = time.time()

    # ── BRONZE ────────────────────────────────────────────────────────
    if stages.get("bronze", False):
        print(f"\n{'='*70}")
        print("STAGE 1: BRONZE — Register all data as-is")
        print(f"{'='*70}\n")
        t0 = time.time()

        if config.nvidia.dataset in NVIDIA:
            bronze_results = _nvidia_bronze(config, bronze_mode, fuse_root)
        else:
            from .load_common_tables import run_load

            bronze_results = run_load(config)

        elapsed = time.time() - t0
        report["stages"]["bronze"] = {
            "elapsed_s": round(elapsed, 2),
            "tables": {k: v for k, v in bronze_results.items()},
            "total_rows": sum(v for v in bronze_results.values() if v > 0),
        }
        print(f"\nBronze complete: {elapsed:.1f}s, "
              f"{sum(1 for v in bronze_results.values() if v > 0)} tables registered")

    # ── SILVER ────────────────────────────────────────────────────────
    if stages.get("silver", False):
        print(f"\n{'='*70}")
        print("STAGE 2: SILVER — Quality filtering")
        print(f"{'='*70}\n")
        t0 = time.time()

        from .quality_checks import run_quality_pipeline

        report_df, view_counts = run_quality_pipeline(
            config=config, build_views=True)

        elapsed = time.time() - t0
        report["stages"]["silver"] = {
            "elapsed_s": round(elapsed, 2),
            "views": {k: v for k, v in view_counts.items()},
            "total_views": len(view_counts),
        }
        print(f"\nSilver complete: {elapsed:.1f}s, "
              f"{len(view_counts)} quality-filtered views")

    # ── GOLD ──────────────────────────────────────────────────────────
    if stages.get("gold", False):
        print(f"\n{'='*70}")
        print(f"STAGE 3: GOLD — Edge-case scoring ({backend_name})")
        print(f"{'='*70}\n")
        t0 = time.time()

        from .edge_case_scorer import run_gold_scoring

        scores_df, gold_results = run_gold_scoring(
            config=config,
            backend_name=backend_name,
            gpu_id=gpu_id,
            top_pct=top_pct,
            failures_pct=failures_pct,
            limit=score_limit,
            backend_kwargs=backend_kwargs or {},
        )

        elapsed = time.time() - t0
        report["stages"]["gold"] = {
            "elapsed_s": round(elapsed, 2),
            "backend": backend_name,
            "gpu_id": gpu_id,
            "top_pct": top_pct,
            "failures_pct": failures_pct,
            "tables": {k: v for k, v in gold_results.items()},
        }
        print(f"\nGold complete: {elapsed:.1f}s, "
              f"{len(gold_results)} Gold views created")

    # ── SUMMARY ───────────────────────────────────────────────────────
    total_elapsed = time.time() - t_total
    report["total_elapsed_s"] = round(total_elapsed, 2)

    print(f"\n{'='*70}")
    print("PIPELINE SUMMARY")
    print(f"{'='*70}")
    for stage, data in report["stages"].items():
        print(f"  {stage.upper()}: {data['elapsed_s']:.1f}s")
    print(f"  TOTAL: {total_elapsed:.1f}s ({total_elapsed/60:.1f} min)")

    # Save report
    report_path = f"/tmp/{config.nvidia.dataset}_pipeline_report.json"
    with open(report_path, "w") as f:
        json.dump(report, f, indent=2, default=str)
    print(f"\nReport saved → {report_path}")

    return report


def main():
    parser = argparse.ArgumentParser(
        description="Medallion pipeline: Bronze → Silver → Gold, for NVIDIA PhysicalAI or another dataset"
    )
    # Stage selection
    parser.add_argument("--all", action="store_true", help="Run all stages")
    parser.add_argument("--bronze", action="store_true", help="Run Bronze registration")
    parser.add_argument("--silver", action="store_true", help="Run Silver quality checks")
    parser.add_argument("--gold", action="store_true", help="Run Gold scoring")

    # Gold options
    parser.add_argument("--backend", default="metadata",
                        help="Scoring backend (metadata, bevfusion, dummy)")
    parser.add_argument("--gpu", type=int, default=0, help="GPU device ID")
    parser.add_argument("--top-pct", type=float, default=10.0,
                        help="Top %% hardest clips for Gold")
    parser.add_argument("--failures-pct", type=float, default=FAILURES_PCT,
                        help="Largest share of Gold, in %%, for clips that only the failure of a driving policy brings in "
                             "(evaluation/failures.py; default: %(default)g, 0 for none)")
    parser.add_argument("--score-limit", type=int, default=0,
                        help="Max clips to score (0 = all)")

    # Bronze options
    parser.add_argument("--bronze-mode", default="nfs", choices=["nfs", "fuse"],
                        help="Bronze registration source (default: nfs)")
    parser.add_argument("--fuse-root", default=DEFAULT_FUSE_ROOT,
                        help="FUSE mount root for Bronze registration (fuse mode only)")

    # BEVFusion options
    parser.add_argument("--bevfusion-config", default=None)
    parser.add_argument("--bevfusion-checkpoint", default=None)

    add_dataset_options(parser)
    args = parser.parse_args()

    # Determine stages
    if args.all:
        stages = {"bronze": True, "silver": True, "gold": True}
    else:
        stages = {
            "bronze": args.bronze,
            "silver": args.silver,
            "gold": args.gold,
        }
    if not any(stages.values()):
        parser.error("Specify at least one stage: --all, --bronze, --silver, --gold")

    config = dataset_config(args.dataset, args.root)

    backend_kwargs = {}
    if args.backend == "bevfusion":
        backend_kwargs = {
            "config_path": args.bevfusion_config,
            "checkpoint_path": args.bevfusion_checkpoint,
        }

    run_pipeline(
        stages=stages,
        config=config,
        backend_name=args.backend,
        gpu_id=args.gpu,
        top_pct=args.top_pct,
        failures_pct=args.failures_pct,
        score_limit=args.score_limit,
        bronze_mode=args.bronze_mode,
        fuse_root=args.fuse_root,
        backend_kwargs=backend_kwargs,
    )


if __name__ == "__main__":
    main()
