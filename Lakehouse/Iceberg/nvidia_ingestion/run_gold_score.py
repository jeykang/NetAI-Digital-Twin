"""Thin launcher for Gold edge-case scoring under spark-submit."""
import argparse
import sys

from nvidia_ingestion.config import FAILURES_PCT, add_dataset_options, dataset_config
from nvidia_ingestion.edge_case_scorer import run_gold_scoring


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--backend", default="metadata")
    p.add_argument("--top-pct", type=float, default=10.0)
    p.add_argument("--failures-pct", type=float, default=FAILURES_PCT,
                   help="largest share of Gold, in percent, for clips that only the failure of a driving policy brings in "
                        "(evaluation/failures.py; default: %(default)g, 0 for none)")
    p.add_argument("--limit", type=int, default=0)
    p.add_argument("--gold-axis", default="camera", choices=["camera", "lidar"],
                   help="Which difficulty drives the Gold views (both stored in clip_scores)")
    add_dataset_options(p)
    args = p.parse_args()

    scores_df, gold_results = run_gold_scoring(
        config=dataset_config(args.dataset, args.root),
        backend_name=args.backend,
        top_pct=args.top_pct,
        failures_pct=args.failures_pct,
        limit=args.limit,
        gold_axis=args.gold_axis,
    )
    sys.exit(0)
