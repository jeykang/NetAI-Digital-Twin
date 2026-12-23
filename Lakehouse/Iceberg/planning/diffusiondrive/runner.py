#!/usr/bin/env python3
"""Rung-1 driving-difficulty scorer: DiffusionDrive trajectory-mode spread.

For each lidar-covered clip, runs DiffusionDrive (NAVSIM/Transfuser) once and
emits planning_score from the spatial diversity of its 20 candidate trajectories
(mode_spread) — a transfer-robust scene-ambiguity signal (gate: discriminative,
~75% independent of ego_dynamics). Writes per-shard parquet matching the rung-0
contract so it drops into edge_case_scorer._load_planning_scores.

Output (staging): <out>/planning_shard_NN_of_MM.parquet
  clip_id, planning_score in [0,1], mode_spread, mode_entropy, plan_endpoint_m, scored_at

Sharded across GPUs (no flash-attn => any GPU). Resumable (--resume): clips already scored
with the current inputs (test_one_clip.INPUTS_VERSION) are left alone.

Clips withdrawn upstream, or on disk without an index entry, are not read
(nvidia_ingestion/withdrawn.py). Run it from the checkout for that, as run_full.sh does.
"""
import argparse, collections, glob, hashlib, math, os, sys, time
import numpy as np, torch
import pyarrow as pa, pyarrow.parquet as pq

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_one_clip import CKPT, INPUTS_VERSION, LIDAR, features

_REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _REPO not in sys.path:
    sys.path.append(_REPO)
try:
    from nvidia_ingestion.withdrawn import withdrawn_clip_ids
except ImportError as error:
    sys.exit(f"[dd] the list of withdrawn clips is missing ({error}): mount Lakehouse/Iceberg and "
             "run planning/diffusiondrive/runner.py from there, as run_full.sh does")


def build_agent():
    sd = torch.load(CKPT, map_location="cpu")["state_dict"]
    sd = {k.replace("agent.", ""): v for k, v in sd.items()}
    np.save("/tmp/plan_anchor.npy", sd["_transfuser_model._trajectory_head.plan_anchor"].cpu().numpy())
    from navsim.agents.diffusiondrive.transfuser_config import TransfuserConfig
    from navsim.agents.diffusiondrive.transfuser_agent import TransfuserAgent
    cfg = TransfuserConfig(); cfg.plan_anchor_path = "/tmp/plan_anchor.npy"
    agent = TransfuserAgent(cfg, lr=1e-4, checkpoint_path=CKPT); agent.eval().cuda()
    cap = {}
    for mod in agent.modules():
        if type(mod).__name__ == "DiffMotionPlanningRefinementModule":
            mod.register_forward_hook(lambda m, i, o: cap.update(reg=o[0].detach(), cls=o[1].detach()))
    return agent, cap


def score_clip(agent, cap, root, clip, scale):
    feats = {k: v[None].cuda() for k, v in features(root, clip).items()}
    with torch.no_grad():
        out = agent.forward(feats)
    reg = cap["reg"][0].float().cpu().numpy()            # (20,8,3)
    cls = cap["cls"][0].float().cpu()
    p = torch.softmax(cls, dim=-1).numpy()
    ent = float(-(p * np.log(p + 1e-9)).sum() / np.log(len(p)))
    ends = reg[:, -1, :2]
    spread = float(np.sqrt(((ends - ends.mean(0)) ** 2).sum(1).mean()))
    traj = out["trajectory"][0].float().cpu().numpy()
    endpt = float(np.hypot(traj[-1, 0], traj[-1, 1]))
    score = float(min(1.0, max(0.0, (spread - 5.0) / 10.0)))   # [5,15]m -> [0,1]
    return score, spread, ent, endpt


def save(rows, path):
    """Replace the file only when the new one is complete: it holds all earlier scores."""
    pq.write_table(pa.Table.from_pylist(list(rows.values())), path + ".tmp")
    os.replace(path + ".tmp", path)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--output-dir", required=True)
    ap.add_argument("--nfs-root", default="/mnt/netai-e2e/nvidia-physicalai-av-subset")
    ap.add_argument("--shard-id", type=int, default=0)
    ap.add_argument("--n-shards", type=int, default=1)
    ap.add_argument("--scale", type=float, default=10.0)
    ap.add_argument("--max-clips", type=int, default=0)
    ap.add_argument("--resume", action=argparse.BooleanOptionalAction, default=True)
    args = ap.parse_args()

    blocked = withdrawn_clip_ids(args.nfs_root)
    on_disk = sorted(os.path.basename(p).split(".", 1)[0]
                     for p in glob.glob(f"{args.nfs_root}/lidar/{LIDAR}/*/*.parquet"))
    clips = [c for c in on_disk if c not in blocked]
    if len(clips) != len(on_disk):
        print(f"[dd] skipping {len(on_disk) - len(clips)} clip(s) withdrawn upstream or not in "
              "the local clip index", flush=True)
    clips = [c for c in clips
             if int(hashlib.md5(c.encode()).hexdigest()[:4], 16) % args.n_shards == args.shard_id]
    if args.max_clips:
        clips = clips[:args.max_clips]
    print(f"[dd] shard {args.shard_id}/{args.n_shards}: {len(clips):,} clips", flush=True)

    os.makedirs(args.output_dir, exist_ok=True)
    out = os.path.join(args.output_dir, f"planning_shard_{args.shard_id:02d}_of_{args.n_shards:02d}.parquet")
    rows, done = {}, set()
    if args.resume and os.path.exists(out):
        # a score made with other inputs stays until the clip has been scored again
        rows = {r["clip_id"]: {**r, "inputs_version": r.get("inputs_version") or 1}
                for r in pq.read_table(out).to_pylist() if r["clip_id"] not in blocked}
        done = {c for c, r in rows.items() if r["inputs_version"] == INPUTS_VERSION}
        print(f"[dd] resume: {len(done):,} already scored, {len(rows) - len(done):,} with other "
              "inputs to score again", flush=True)

    agent, cap = build_agent()
    print("[dd] model loaded", flush=True)
    t0 = time.time(); n = 0
    missing = collections.Counter()
    for i, c in enumerate(clips):
        if c in done:
            continue
        try:
            score, spread, ent, endpt = score_clip(agent, cap, args.nfs_root, c, args.scale)
        except SystemExit as e:
            missing[str(e)] += 1; continue               # no front camera, say -> rung-0 fallback covers it
        except Exception as e:
            print(f"  [WARN] {c[:8]}: {e}", flush=True); continue
        rows[c] = {"clip_id": c, "planning_score": score, "mode_spread": spread,
                   "mode_entropy": ent, "plan_endpoint_m": endpt,
                   "scored_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                   "inputs_version": INPUTS_VERSION}
        n += 1
        if n % 50 == 0:
            save(rows, out)
            print(f"[dd] {i+1}/{len(clips)} scored={n} ({n/(time.time()-t0):.2f}/s)", flush=True)
    save(rows, out)
    if missing:
        print(f"[dd] {sum(missing.values()):,} clip(s) not scored: "
              + ", ".join(f"{what} ({k:,})" for what, k in missing.most_common()), flush=True)
    print(f"[dd] DONE shard {args.shard_id}: wrote {len(rows)} rows to {out}", flush=True)


if __name__ == "__main__":
    main()
