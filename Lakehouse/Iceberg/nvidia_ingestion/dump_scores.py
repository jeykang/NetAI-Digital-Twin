"""Dump clip_scores (clip_id, difficulty_score) to a CSV for A/B Gold diffing."""
import argparse

from nvidia_ingestion.config import add_dataset_options, build_spark_session, dataset_config

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("out", nargs="?", default="/mnt/netai-e2e/_scores_dump.csv")
add_dataset_options(parser, files=False)
args = parser.parse_args()
cfg = dataset_config(args.dataset, files=False)
spark = build_spark_session(cfg)
df = spark.table(f"{cfg.spark_catalog_name}.{cfg.nvidia.namespace_gold}.clip_scores") \
    .select("clip_id", "difficulty_score", "perception_score", "sensor_covered")
rows = [(r["clip_id"], r["difficulty_score"], r["perception_score"], r["sensor_covered"])
        for r in df.collect()]
with open(args.out, "w") as f:
    for cid, d, p, sc in rows:
        f.write(f"{cid},{d},{p},{sc}\n")
print(f"dumped {len(rows)} clip scores -> {args.out}")
