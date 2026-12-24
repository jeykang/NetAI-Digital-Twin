#!/usr/bin/env bash
# Wait for both BEVFusion validation shards to finish, merge per-N shard
# parquets, then run the sampling-adequacy analysis. Idempotent. When a step
# fails, it exits with 1 and VERDICT.txt stays as it was.
set -u
cd "$(dirname "${BASH_SOURCE[0]}")/../.." || exit 1   # -> Lakehouse/Iceberg
ROOT="$PWD"
VAL="$ROOT/bevfusion/validation"

fail () { echo "[finish] $1 (see above); $VAL/VERDICT.txt is not from this run" >&2; exit 1; }
shards_done () {
  grep -q ALL_DONE_SHARD_0 /tmp/val_gpu0.log && grep -q ALL_DONE_SHARD_1 /tmp/val_gpu1.log
}

echo "[finish] waiting for both shards (ALL_DONE markers) ..."
for _ in $(seq 1 600); do          # up to ~5h
  shards_done 2>/dev/null && break
  sleep 30
done
shards_done || fail "the shards have not finished"
echo "[finish] both shards done"

echo "[finish] merging shard parquets per N ..."
python3 - <<'PY' || fail "merging failed"
import glob, os
import pyarrow as pa, pyarrow.parquet as pq
val = os.path.join(os.getcwd(), "bevfusion/validation")
os.makedirs(os.path.join(val, "merged"), exist_ok=True)
for N in (10, 20, 40):
    fs = sorted(glob.glob(os.path.join(val, f"n{N}", "*.parquet")))
    if not fs:
        raise SystemExit(f"  N={N}: NO shard parquets found")
    tabs = [pq.read_table(f) for f in fs]
    out = os.path.join(val, "merged", f"n{N}.parquet")
    pq.write_table(pa.concat_tables(tabs), out)
    print(f"  N={N}: merged {len(fs)} shards -> {sum(t.num_rows for t in tabs)} rows")
PY

echo "[finish] running sampling-adequacy analysis ..."
docker run --rm -v "$VAL:/work/validation" \
  --entrypoint python netai/bevfusion-runner:latest \
  /workspace/validate_sampling.py \
    --scores-10 /work/validation/merged/n10.parquet \
    --scores-20 /work/validation/merged/n20.parquet \
    --scores-40 /work/validation/merged/n40.parquet \
  | tee "$VAL/VERDICT.tmp"
# Its exit code does not tell: that is 1 for the verdict "insufficient" as well.
grep -q '^VERDICT:' "$VAL/VERDICT.tmp" || { rm -f "$VAL/VERDICT.tmp"; fail "the analysis gave no verdict"; }
mv "$VAL/VERDICT.tmp" "$VAL/VERDICT.txt" || fail "the verdict could not be written"
echo "[finish] verdict written to $VAL/VERDICT.txt"
