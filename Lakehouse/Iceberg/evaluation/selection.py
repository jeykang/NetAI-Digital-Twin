"""Clip selection shared by the evaluator and its materializer."""
import random


def select_clips(args, default_clips=None):
    if args.clips_file:
        with open(args.clips_file) as source:
            ids = [line.strip().split(",")[0] for line in source if line.strip()]
    elif args.clips_from_parquet:
        import pyarrow.parquet as pq
        columns = ["clip_id"] + ([args.rank_col] if args.rank_col else [])
        data = pq.read_table(args.clips_from_parquet, columns=columns).to_pydict()
        ids = data["clip_id"]
        if args.rank_col:
            scores = data[args.rank_col]
            def rank(i):
                value = scores[i]
                return float("-inf") if value is None or value != value else value
            ids = [ids[i] for i in sorted(range(len(ids)), key=rank, reverse=True)]
        if args.top_frac:
            ids = ids[:max(1, int(len(ids) * args.top_frac))]
    else:
        ids = list(default_clips())
    if getattr(args, "shuffle", False):
        random.Random(args.seed).shuffle(ids)
    return ids[:args.limit] if args.limit else ids
