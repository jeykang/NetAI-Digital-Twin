#!/usr/bin/env python3
"""Paired comparison of two policy runs over the SAME clips.

Unpaired means differ by slice as much as by model — on this data the slice effect
was ~7x the model effect — so any claim that model A beats model B must come from a
paired test on identical decisions within each clip, with a CI.

    python compare_runs.py a.parquet b.parquet

For partial overlap, pass the two files produced with run_eval.py --per-decision.
Clip aggregates can be compared when they record exactly the same scored episodes.
Both runs must come from the same version of the evaluation (evaluator.EVALUATOR_VERSION).
"""
import random
import statistics as st
import sys

import pyarrow.parquet as pq

N_BOOT = 10000
KEYS = ("mf_pdms", "nc", "ttc", "ep", "hc", "ec")


def load(p):
    rows = pq.read_table(p).to_pylist()
    by_clip = {}
    for row in rows:
        by_clip.setdefault(row["clip_id"], []).append(row)
    return by_clip, (rows[0]["policy"] if rows else p)


def version(row):
    """The evaluator.EVALUATOR_VERSION that scored a row; files from before it existed are 1."""
    return int(row.get("evaluator_version") or 1)


def paired_scores(a, b):
    """Take per-clip means over the same decisions in both files."""
    def settings(row):
        return (row.get("dataset"), row.get("horizon_s"), row.get("dt_s"), version(row))

    if "episode_id" in a[0] and "episode_id" in b[0]:
        left = {(row["episode_id"], settings(row)): row for row in a}
        right = {(row["episode_id"], settings(row)): row for row in b}
        if len(left) != len(a) or len(right) != len(b):
            raise ValueError("multiple scores for one decision in a run")
        matched = sorted(left.keys() & right.keys())
        if matched:
            return tuple({k: st.mean(scores[d][k] for d in matched) for k in KEYS}
                         for scores in (left, right))
    elif len(a) == len(b) == 1:
        ids_a, ids_b = a[0].get("decision_ids"), b[0].get("decision_ids")
        if ids_a and ids_b and sorted(ids_a) == sorted(ids_b) and settings(a[0]) == settings(b[0]):
            return a[0], b[0]
    return None


def boot_ci(diffs, n=N_BOOT, seed=0):
    rng = random.Random(seed)
    m = sorted(st.mean([rng.choice(diffs) for _ in diffs]) for _ in range(n))
    return m[int(0.025 * n)], m[int(0.975 * n)]


def main():
    (A, na), (B, nb) = load(sys.argv[1]), load(sys.argv[2])
    shared = sorted(A.keys() & B.keys())
    pairs = [pair for c in shared if (pair := paired_scores(A[c], B[c])) is not None]
    print(f"===== PAIRED: {na} vs {nb}  ({len(pairs)}/{len(shared)} shared clips matched) =====")
    if not pairs:
        va, vb = ({version(row) for rows in run.values() for row in rows} for run in (A, B))
        if not va & vb:
            print(f"The runs were scored by different versions of the evaluation ({sorted(va)} and "
                  f"{sorted(vb)}), so their scores say nothing about the policies. Run the older one "
                  "again with run_eval.py.")
        else:
            print("No verifiable paired decisions. Use per-decision files from both runs for partial windows.")
        return
    for k in KEYS:
        da = [a[k] for a, _ in pairs]
        db = [b[k] for _, b in pairs]
        diffs = [x - y for x, y in zip(da, db)]
        lo, hi = boot_ci(diffs)
        verdict = ("A better" if lo > 0 else "B better" if hi < 0 else "no difference")
        print(f"  {k:8s} {na[:14]:>14s}={st.mean(da):.3f}  {nb[:14]:>14s}={st.mean(db):.3f}  "
              f"diff={st.mean(diffs):+.3f}  95% CI [{lo:+.3f}, {hi:+.3f}]  {verdict}")
    wins = sum(a["mf_pdms"] > b["mf_pdms"] for a, b in pairs)
    ties = sum(a["mf_pdms"] == b["mf_pdms"] for a, b in pairs)
    print(f"\n  per-clip mf_pdms: {na} wins {wins}, {nb} wins {len(pairs)-wins-ties}, ties {ties}")


if __name__ == "__main__":
    main()
