#!/usr/bin/env python3
"""Choose an evaluation slice and emit a manifest — runs locally, needs NO dataset.

The NVIDIA dataset is published on HuggingFace as one ZIP per (sensor, chunk), not
per clip, so a slice is selected at CHUNK granularity: pulling a chunk costs ~5.5 GB
(4 cameras + labels) and yields ~100 clips. That is why this picks a few clips from
each of several chunks rather than N clips at random — a random draw over 33k clips
would touch ~60 different chunks and cost ~330 GB for 60 clips.

Spreading across several chunks matters for representativeness: a chunk is one
collection batch, so a single-chunk slice is correlated in place and time. It is fine
for comparing models on identical clips, and NOT a random sample of the cohort — say
so when reporting.

Uses only the cached clip index (`planning/cosmos3_reason/.clip_index.json`), so it
works while the NFS mount is down. The cache has one entry per copy of the dataset;
`--dataset-root` chooses one when there are several. It lists the files on disk, and the
local copy holds clips that are not part of the published dataset any more: those on
`nvidia_ingestion/withdrawn_clips.csv` are never picked, nor those on the lists that an
audit wrote under `<root>/.withdrawn`, which only the mounted dataset can show.

    python plan_slice.py --chunks 6 --per-chunk 10 --out slice_manifest.json
"""
from __future__ import annotations

import argparse
import collections
import json
import os
import random
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
INDEX = os.path.join(HERE, "..", "..", "planning", "cosmos3_reason", ".clip_index.json")
REPO = os.path.abspath(os.path.join(HERE, "..", ".."))
if REPO not in sys.path:
    sys.path.append(REPO)       # nvidia_ingestion.withdrawn: plain Python, no Spark
from nvidia_ingestion.withdrawn import withdrawn_clip_ids  # noqa: E402
CAM4 = ["camera_cross_left_120fov", "camera_front_wide_120fov",
        "camera_cross_right_120fov", "camera_front_tele_30fov"]
CAM7 = CAM4 + ["camera_rear_left_70fov", "camera_rear_right_70fov",
               "camera_rear_tele_30fov"]


def read_index(path, dataset_root):
    """(clip_id -> path of its front-wide video, dataset root) from the clip index that
    planning/cosmos3_reason/cosmos3_scorer.py writes: {"<dataset root>": {clip_id: path}}."""
    with open(path) as fh:
        idx = json.load(fh)
    if not all(isinstance(entry, dict) for entry in idx.values()):
        print(f"[plan] WARNING: {path} does not say which copy of the dataset it lists (an older "
              "form); a run of cosmos3_scorer.py with the dataset mounted replaces it")
        return idx, dataset_root
    root = os.path.realpath(dataset_root) if dataset_root else None
    if root is None and len(idx) == 1:
        root = next(iter(idx))
    if root not in idx:
        raise SystemExit(f"{path} lists the clips of {', '.join(idx) or 'no dataset'}; "
                         + (f"{root} is not among them" if root else "choose one with --dataset-root"))
    return idx[root], root


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--chunks", type=int, default=6)
    ap.add_argument("--per-chunk", type=int, default=10)
    ap.add_argument("--cameras", type=int, choices=(4, 7), default=4)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--index", default=INDEX)
    ap.add_argument("--out", default=os.path.join(HERE, "slice_manifest.json"))
    ap.add_argument("--dataset-root", default=None,
                    help="the copy of the dataset to plan for, if the index lists several; its "
                         "lists under <root>/.withdrawn are applied too (needs the mount)")
    a = ap.parse_args()

    idx, root = read_index(a.index, a.dataset_root)
    blocked = withdrawn_clip_ids(root)
    left_out = sorted(set(idx) & blocked)
    if left_out:
        print(f"[plan] left out {len(left_out)} clip(s) on disk that are not part of the "
              "published dataset")
    by_chunk = collections.defaultdict(list)
    for cid, path in idx.items():
        if cid not in blocked:
            by_chunk[path.split("chunk_")[1][:4]].append(cid)

    # prefer well-populated chunks, then spread the picks evenly across the dataset
    dense = sorted((c for c in by_chunk if len(by_chunk[c]) >= a.per_chunk), key=int)
    if not dense:
        raise SystemExit("no chunk holds enough clips")
    step = max(1, len(dense) // a.chunks)
    chosen = dense[::step][:a.chunks]

    rng = random.Random(a.seed)
    clips, per = [], {}
    for ch in chosen:
        pool = sorted(by_chunk[ch])
        rng.shuffle(pool)
        picked = sorted(pool[:a.per_chunk])
        per[ch] = picked
        clips += picked

    cams = CAM4 if a.cameras == 4 else CAM7
    est = len(chosen) * (1.35 * len(cams) + 0.08)
    man = {"chunks": chosen, "clips_by_chunk": per, "clips": sorted(clips),
           "cameras": cams, "estimated_download_gb": round(est, 1)}
    json.dump(man, open(a.out, "w"), indent=1)
    print(f"[plan] {len(clips)} clips across {len(chosen)} chunks "
          f"(of {len(dense)} eligible) -> {a.out}")
    print(f"[plan] chunks: {', '.join(chosen)}")
    print(f"[plan] estimated download ~{est:.0f} GB ({len(cams)} cameras + labels)")
    print(f"[plan] NOTE chunk-clustered, not a random cohort sample — see docstring")


if __name__ == "__main__":
    main()
